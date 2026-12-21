"""Natural language → Strategy DSL compiler.

Uses deterministic pattern rules by default. Optional LLM refinement when
OPENAI_API_KEY (or LLM_API_KEY) is set.
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

from .dsl import default_spec, humanize_spec, validate_spec, DSLValidationError


def _extract_int(text: str, patterns: List[str], default: int) -> int:
    for pat in patterns:
        m = re.search(pat, text, re.IGNORECASE)
        if m:
            return int(m.group(1))
    return default


def _extract_float(text: str, patterns: List[str], default: float) -> float:
    for pat in patterns:
        m = re.search(pat, text, re.IGNORECASE)
        if m:
            return float(m.group(1))
    return default


def _detect_symbols(text: str) -> List[str]:
    known = ["BANKNIFTY", "NIFTY", "FINNIFTY", "SENSEX", "RELIANCE", "TCS", "INFY", "HDFCBANK"]
    found = []
    upper = text.upper()
    for sym in known:
        if sym in upper:
            found.append(sym)
    return found or ["BANKNIFTY"]


def compile_nl_rules(text: str) -> Tuple[Dict[str, Any], List[str], str]:
    """Rule-based NL → Spec. Returns (spec, warnings, explanation)."""
    warnings: List[str] = []
    t = (text or "").strip()
    if not t:
        raise ValueError("Natural language strategy text is empty")

    lower = t.lower()
    symbols = _detect_symbols(t)
    if re.search(r"\bbuy[- ]on[- ]gap\b|\bopening[- ](?:gap|momentum)\b", lower):
        from .library import get_builtin

        kind = "buy_on_gap" if "buy" in lower else "opening_momentum"
        spec = get_builtin("builtin_"+kind)["spec"]
        recognized = [s for s in symbols if re.search(rf"\b{s}\b", t.upper())]
        if recognized:
            spec["universe"]["symbols"] = recognized
        spec["constraints"]["allow_short"] = kind == "opening_momentum" and bool(re.search(r"\bshort\b", lower))
        warnings.append("60m simulated MIS. Verify symbols, impact and deadline. Entry uses a later bar close.")
        return validate_spec(spec), warnings, humanize_spec(spec)
    if re.search(r"\bmomentum\b", lower) and not re.search(r"\b(rsi|macd|ewmac)\b", lower):
        from .library import get_builtin

        xs = bool(re.search(r"cross[- ]sectional|\bxs\b|\bbasket\b", lower))
        spec = get_builtin("builtin_xs_momentum" if xs else "builtin_ts_momentum")["spec"]
        recognized = [s for s in symbols if re.search(rf"\b{s}\b", t.upper())]
        if recognized:
            spec["universe"]["symbols"] = recognized if xs else recognized[:1]
        params = spec["forecast"]["rules"][0]["params"]
        if xs:
            params.update(count=_extract_int(lower, [r"top\s+(\d+)"], 1),
                          skip=_extract_int(lower, [r"skip\s+(\d+)"], 21))
        else:
            params.update(lookback=_extract_int(lower, [r"lookback\s+(\d+)"], 250),
                          hold=_extract_int(lower, [r"hold\s+(\d+)"], 25))
        if re.search(r"\bshort\b", lower) and not re.search(r"\bno shorts?\b", lower):
            spec["constraints"]["allow_short"] = True
            spec["execution"]["product"] = "SIMULATED_BORROW"
        warnings.append("Verify symbols and momentum parameters. Daily simulation only; no live orders.")
        return validate_spec(spec), warnings, humanize_spec(spec)
    if re.search(r"\b(pairs?|triplet|kalman|johansen)\b", lower):
        from .library import get_builtin

        ordered = re.findall(r"\b(?:" + "|".join(symbols) + r")\b", t.upper())
        if len(ordered) not in (2,3) or ("triplet" in lower and len(ordered) != 3):
            raise ValueError("Name two or three recognized symbols, response first")
        if "raw" in lower:
            raise ValueError("Raw Kalman is a diagnostic only")
        method = next((m for m in ("kalman","johansen","ratio") if m in lower), "ols")
        transform = "log" if re.search(r"\blog\b",lower) else "ratio" if "ratio" in lower else "price"
        spec = get_builtin("builtin_pair_kalman")["spec"]
        spec["name"] = f"{method.upper()} {transform} spread · " + " / ".join(ordered)
        spec["universe"]["symbols"] = ordered
        spec["forecast"]["rules"][0]["params"].update(method=method, transform=transform)
        warnings.append("Verify leg order. Uses 60 prior sessions, simulated borrow and next-open fills.")
        return validate_spec(spec), warnings, humanize_spec(spec)
    if re.search(r"\bmean[- ]reversion\b|\bz[- ]?score\b", lower) and not re.search(r"\brsi\b",lower):
        from .library import get_builtin

        basket = bool(re.search(r"cross[- ]sectional|basket|market[- ]neutral", lower))
        kind = "xs_linear_mr" if basket else "bollinger_mr" if "bollinger" in lower else "zscore_mr"
        spec = get_builtin("builtin_"+kind)["spec"]
        recognized = [s for s in symbols if re.search(rf"\b{s}\b", t.upper())]
        if basket:
            if len(recognized) == 1:
                raise ValueError("Name at least two symbols for a neutral basket")
            if recognized:
                spec["universe"]["symbols"] = recognized
            warnings.append("Simulated borrow, 80% gross. Verify the selected basket before replay.")
        else:
            if recognized:
                spec["universe"]["symbols"] = recognized[:1]
            params = spec["forecast"]["rules"][0]["params"]
            params["lookback"] = ("half_life" if re.search(r"half[- ]life", lower) else
                                  _extract_int(lower, [r"(\d+)[- ](?:day|bar)", r"lookback\s+(\d+)"],20))
            warnings.append("Daily long-only template, first recognized symbol. Inspect settings before replay.")
        return validate_spec(spec), warnings, humanize_spec(spec)
    if "ewmac" in lower:
        from .library import get_builtin
        suffix = "breakout_combo" if "breakout" in lower else "trend"
        spec = get_builtin("builtin_ewmac_"+suffix)["spec"]
        spec["universe"]["symbols"] = symbols[:1]
        warnings.append("EWMAC template: first recognized symbol, daily, long-only at 20% annual volatility. "
                        "Inspect the Spec for assumptions before simulation.")
        return spec, warnings, humanize_spec(spec)
    indicators: List[Dict[str, Any]] = []
    entry_long_parts: List[str] = []
    exit_long_parts: List[str] = []
    name_bits: List[str] = []

    # RSI
    if "rsi" in lower:
        period = _extract_int(lower, [r"rsi\s*(?:period|of|len(?:gth)?)?\s*[:=]?\s*(\d+)", r"(\d+)\s*period\s*rsi"], 14)
        oversold = _extract_int(
            lower,
            [
                r"oversold(?:\s*(?:at|below|under|=))?\s*(\d+)",
                r"rsi\s*(?:is\s+)?(?:<|below|under|<=)\s*(\d+)",
                r"rsi\s*(?:period|of|len(?:gth)?)?\s*[:=]?\s*\d+.*?below\s*(\d+)",
            ],
            30,
        )
        overbought = _extract_int(
            lower,
            [
                r"overbought(?:\s*(?:at|above|over|=))?\s*(\d+)",
                r"rsi\s*(?:is\s+)?(?:>|above|over|>=)\s*(\d+)",
            ],
            70,
        )
        indicators.append({"id": "rsi", "type": "rsi", "params": {"period": period}})
        if re.search(r"exit(?:s)?\s+oversold|leaves\s+oversold|cross(?:es)?\s+above\s+oversold|rsi\s+bounce", lower):
            entry_long_parts.append(f"rsi > {oversold}")
            warnings.append("Interpreted RSI exit-oversold entry as rsi > oversold threshold.")
        elif re.search(r"rsi\s*(?:is\s+)?(?:<|below|under|<=)", lower) or "oversold" in lower:
            entry_long_parts.append(f"rsi < {oversold}")
        if "overbought" in lower or re.search(r"rsi\s*(?:is\s+)?(?:>|above|over|>=)", lower):
            exit_long_parts.append(f"rsi > {overbought}")
        name_bits.append("RSI")

    # MA / EMA crossover
    if re.search(r"\b(ma|sma|ema|moving average|crossover|golden cross|death cross)\b", lower):
        fast = _extract_int(lower, [r"fast(?:\s*(?:ma|ema|sma|period))?\s*[:=]?\s*(\d+)", r"(\d+)\s*/\s*\d+"], 10)
        slow = _extract_int(lower, [r"slow(?:\s*(?:ma|ema|sma|period))?\s*[:=]?\s*(\d+)", r"\d+\s*/\s*(\d+)"], 50)
        use_ema = "ema" in lower or "exponential" in lower
        itype = "ema" if use_ema else "sma"
        indicators.append({"id": "fast_ma", "type": itype, "params": {"period": fast, "source": "close"}})
        indicators.append({"id": "slow_ma", "type": itype, "params": {"period": slow, "source": "close"}})
        if "death cross" in lower:
            entry_long_parts.append("fast_ma < slow_ma")
            exit_long_parts.append("fast_ma > slow_ma")
        else:
            entry_long_parts.append("fast_ma > slow_ma")
            exit_long_parts.append("fast_ma < slow_ma")
        name_bits.append(f"{itype.upper()} Cross")

    # MACD
    if "macd" in lower:
        indicators.append({
            "id": "macd",
            "type": "macd",
            "params": {"fast": 12, "slow": 26, "signal": 9},
        })
        indicators.append({
            "id": "macd_signal",
            "type": "macd_signal",
            "params": {"fast": 12, "slow": 26, "signal": 9},
        })
        # macd_signal as type is not in allowlist — use macd line vs signal via ids from bollinger-style
        # Fix: store as macd histogram components with allowed types only
        indicators = [i for i in indicators if i["id"] not in ("macd", "macd_signal")]
        indicators.append({"id": "macd_line", "type": "macd", "params": {"fast": 12, "slow": 26, "signal": 9, "component": "macd"}})
        indicators.append({"id": "macd_sig", "type": "macd", "params": {"fast": 12, "slow": 26, "signal": 9, "component": "signal"}})
        entry_long_parts.append("macd_line > macd_sig")
        exit_long_parts.append("macd_line < macd_sig")
        name_bits.append("MACD")

    # Bollinger
    if "bollinger" in lower or re.search(r"\bbb\b", lower):
        period = _extract_int(lower, [r"bollinger(?:\s*period)?\s*[:=]?\s*(\d+)", r"bb\s*period\s*[:=]?\s*(\d+)"], 20)
        std = _extract_float(lower, [r"std(?:dev)?\s*[:=]?\s*(\d+(?:\.\d+)?)", r"(\d+(?:\.\d+)?)\s*std"], 2.0)
        indicators.append({"id": "bb_lower", "type": "bollinger", "params": {"period": period, "std_dev": std, "band": "lower"}})
        indicators.append({"id": "bb_upper", "type": "bollinger", "params": {"period": period, "std_dev": std, "band": "upper"}})
        entry_long_parts.append("close < bb_lower")
        exit_long_parts.append("close > bb_upper")
        name_bits.append("Bollinger")

    # VWAP
    if "vwap" in lower:
        indicators.append({"id": "vwap", "type": "vwap", "params": {}})
        if "above vwap" in lower or "crosses above vwap" in lower:
            entry_long_parts.append("close > vwap")
            exit_long_parts.append("close < vwap")
        else:
            entry_long_parts.append("close > vwap")
            exit_long_parts.append("close < vwap")
        name_bits.append("VWAP")

    # Stop loss
    stop = _extract_float(lower, [r"stop(?:\s*-?\s*loss)?\s*(?:of|at|=)?\s*(\d+(?:\.\d+)?)\s*%", r"(\d+(?:\.\d+)?)\s*%\s*stop"], 0)
    if stop > 0:
        exit_long_parts.append(f"stop_pct >= {stop}")

    # Deduplicate indicators by id
    seen = set()
    uniq_inds = []
    for ind in indicators:
        if ind["id"] in seen:
            continue
        seen.add(ind["id"])
        uniq_inds.append(ind)

    if not uniq_inds:
        # Fallback: classic RSI mean reversion
        uniq_inds = [{"id": "rsi", "type": "rsi", "params": {"period": 14}}]
        entry_long_parts = ["rsi < 30"]
        exit_long_parts = ["rsi > 70"]
        name_bits = ["RSI Fallback"]
        warnings.append("Could not detect a clear strategy pattern; defaulted to RSI 30/70 mean reversion.")

    if not entry_long_parts:
        entry_long_parts = ["rsi < 30"] if any(i["id"] == "rsi" for i in uniq_inds) else ["close > open"]
        warnings.append("Entry rule inferred with a fallback condition.")
    if not exit_long_parts:
        exit_long_parts = ["rsi > 70"] if any(i["id"] == "rsi" for i in uniq_inds) else ["close < open"]
        warnings.append("Exit rule inferred with a fallback condition.")

    # Join with AND (common for combined strategies)
    joiner = " AND " if " and " in lower or len(entry_long_parts) > 1 else " AND "
    entry_expr = joiner.join(f"({p})" if " " in p else p for p in entry_long_parts)
    # Simplify: don't over-paren single tokens
    entry_expr = " AND ".join(entry_long_parts)
    exit_expr = " OR ".join(exit_long_parts) if len(exit_long_parts) > 1 else exit_long_parts[0]

    timeframe = "5m" if re.search(r"\b5\s*m|5-?min", lower) else (
        "1m" if re.search(r"\b1\s*m|1-?min|minute", lower) else (
            "1h" if re.search(r"\b1\s*h|hourly", lower) else "1d"
        )
    )

    spec = default_spec(
        execution={"fill": "next_open"},
        name=" ".join(name_bits) + " Strategy" if name_bits else "NL Strategy",
        universe={"symbols": symbols, "timeframe": timeframe, "market": "IN"},
        indicators=uniq_inds,
        entry={"long": entry_expr},
        exit={"long": exit_expr},
    )

    # Fix MACD indicator type allowlist — macd is allowed once; components via params
    try:
        spec = validate_spec(spec)
    except DSLValidationError as e:
        # Strip invalid and retry with RSI fallback pieces if needed
        warnings.append(f"Validation tweaks: {e}")
        # Remove duplicate macd issues by keeping single macd ids of type macd
        fixed_inds = []
        for ind in uniq_inds:
            if ind["type"] not in ("sma", "ema", "rsi", "macd", "bollinger", "vwap", "atr", "adx", "stoch", "obv"):
                continue
            fixed_inds.append(ind)
        spec["indicators"] = fixed_inds or [{"id": "rsi", "type": "rsi", "params": {"period": 14}}]
        # Rebuild known expression if ids removed
        try:
            spec = validate_spec(spec)
        except DSLValidationError:
            spec = default_spec(name="NL RSI Strategy", execution={"fill": "next_open"})
            warnings.append("Fell back to default RSI Spec after validation failures.")

    explanation = humanize_spec(spec)
    return spec, warnings, explanation


MAX_NL_CHARS = 4000
MAX_LLM_DRAFT_CHARS = 8000


def _llm_refine(text: str, draft: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Optional LLM refinement. Caller must gate auth / opt-in before invoking."""
    api_key = os.environ.get("OPENAI_API_KEY") or os.environ.get("LLM_API_KEY")
    if not api_key:
        return None
    model = os.environ.get("LLM_MODEL", "gpt-4o-mini")
    base = os.environ.get("LLM_API_BASE", "https://api.openai.com/v1")
    safe_text = (text or "")[:MAX_NL_CHARS]
    safe_draft = json.dumps(draft)[:MAX_LLM_DRAFT_CHARS]
    prompt = {
        "model": model,
        "temperature": 0,
        "response_format": {"type": "json_object"},
        "messages": [
            {
                "role": "system",
                "content": (
                    "Convert trading strategy English into a JSON Strategy Spec with keys: "
                    "version,name,universe,indicators,entry,exit,sizing,constraints. "
                    "Indicator types allowlist: sma,ema,rsi,macd,bollinger,vwap,atr,adx,stoch,obv. "
                    "Expressions may use indicator ids, open/high/low/close/volume, stop_pct, AND/OR. "
                    "Return JSON only."
                ),
            },
            {
                "role": "user",
                "content": f"Text:\n{safe_text}\n\nDraft Spec:\n{safe_draft}",
            },
        ],
    }
    req = urllib.request.Request(
        f"{base.rstrip('/')}/chat/completions",
        data=json.dumps(prompt).encode(),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=45) as resp:
            body = json.loads(resp.read().decode())
        content = body["choices"][0]["message"]["content"]
        return json.loads(content)
    except (urllib.error.URLError, KeyError, json.JSONDecodeError, TimeoutError):
        return None


def compile_natural_language(text: str, use_llm: bool = False) -> Dict[str, Any]:
    """Compile NL to validated Spec + metadata.

    LLM refinement is opt-in. Callers must require authentication before setting
    use_llm=True so API credits cannot be spent anonymously.
    """
    text = (text or "").strip()
    if len(text) > MAX_NL_CHARS:
        raise ValueError(f"Natural language text exceeds {MAX_NL_CHARS} characters")
    spec, warnings, explanation = compile_nl_rules(text)
    source = "rules"
    llm_disclosure = None
    if use_llm and "forecast" not in spec:
        llm_disclosure = (
            "When LLM refinement is enabled, strategy text is sent to the configured "
            "OpenAI-compatible provider. Do not include personal or confidential data."
        )
        refined = _llm_refine(text, spec)
        if refined:
            try:
                candidate = validate_spec(refined)
                candidate.setdefault("execution", {})["fill"] = "next_open"
                spec = candidate
                source = "llm"
                explanation = humanize_spec(spec)
            except DSLValidationError as e:
                warnings.append(f"LLM Spec rejected ({e}); kept rules-based Spec.")
        elif not (os.environ.get("OPENAI_API_KEY") or os.environ.get("LLM_API_KEY")):
            warnings.append("LLM refinement skipped (no API key configured); used rules compiler.")
    return {
        "spec": spec,
        "warnings": warnings,
        "explanation": explanation,
        "compiler": source,
        "natural_language": text,
        "llm_disclosure": llm_disclosure,
        "python_stub": None,  # filled by caller if requested
    }
