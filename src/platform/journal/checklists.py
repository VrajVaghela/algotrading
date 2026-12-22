"""Readiness is evidence for one owner, strategy, instrument and broker account."""
from datetime import date, datetime, timedelta, timezone
import json
import math
import os

import pandas as pd

from ..db import JournalEntry, PaperSession, ResearchHoldout
from ..dsl import fill_timing
from ..forecast.vol import ewma_vol
from ..ops import audit, divergence, reconcile
from ..portfolio.checks import feasibility
from ..portfolio_risk import policies
from ..portfolio_risk.advisor import advice
from ..research.robustness import digest
from .. import limits, paper
from ..risk import RiskConfig
from ..broker.base import BrokerError
from .service import IST, encode

ACKS = ("broker_terms", "connectivity", "backup", "recovery", "discipline")


def fit(data):
    if not isinstance(data, dict):
        raise ValueError("Expected a questionnaire")
    hours, capital, tolerance, icv, sr = (data.get(k) for k in (
        "hours_per_day", "capital", "drawdown_tolerance", "daily_icv", "expected_sr"))
    if any(type(v) not in (int, float) or not math.isfinite(v) or v <= 0
           for v in (hours, capital, tolerance, icv, sr)) or hours > 24 or tolerance > 1:
        raise ValueError("Enter positive hours (up to 24), INR capital, drawdown fraction, daily INR risk and expected Sharpe")
    skills, goal = data.get("skills"), data.get("goal")
    if skills not in ("beginner", "intermediate", "advanced") or goal not in ("growth", "preservation", "research"):
        raise ValueError("Select experience and goal")
    profile = "allocator" if goal == "preservation" else "semi_auto" if hours <= 1 or skills == "beginner" else "systematic"
    band = advice(sr, profile, personal_cap=tolerance)
    guideline = feasibility(icv=icv, weight=1, idm=1, target=band["target"],
                            cost_sr=0, capital=capital, expected_sr=sr,
                            preset={"allocator":"asset_allocator", "systematic":"dynamic"}.get(profile, profile))
    choices = ["End-of-day trend", "Daily mean reversion"]
    if profile == "allocator":
        choices.insert(0, "Weekly asset allocation")
    elif skills == "advanced" and hours >= 2 and goal == "research":
        choices.append("Pairs research in simulation")
    return {"cadence": "weekly" if profile == "allocator" else "end_of_day",
            "families": choices, "template": "builtin_ema_trend", "band": band,
            "minimum_capital": guideline["minimum_capital"], "warnings": guideline["warnings"],
            "assumptions": "One instrument, weight and IDM 1. Tolerance caps illustrative annual volatility. Drawdown can exceed it. Costs require a separate review."}


def bind_account(uid, broker):
    for name in (("kite", "angel") if broker in (None, "auto") else (broker,)):
        if name in ("kite", "angel") and os.getenv(f"{name.upper()}_OWNER_ID") == str(uid):
            key = audit.account_key(name)
            if key:
                return name, key
    return None, None


def binding(row):
    meta = row.meta()
    return {"spec_hash": digest(json.loads(row.spec_json)), "symbol": meta.get("symbol"),
            "account": meta.get("account_key") or meta.get("evidence_account"),
            "broker": meta.get("broker") or meta.get("evidence_broker"),
            "initial_capital": row.initial_capital, "commission": row.commission,
            "slippage": row.slippage, "half_spread": meta.get("half_spread", 0)}


def save_review(db, row, data):
    if set(data) - {"session_id", "acknowledge_significance", "reason", *ACKS}:
        raise ValueError("Unknown review field")
    answers = {key: data.get(key, False) for key in (*ACKS, "acknowledge_significance")}
    reason = data.get("reason", "")
    if not isinstance(reason, str) or len(reason) > 500 or not all(type(v) is bool for v in answers.values()):
        raise ValueError("Use boolean answers and a reason of at most 500 characters")
    override = answers["acknowledge_significance"]
    if override and not reason.strip():
        raise ValueError("Document why significance is being acknowledged")
    answers["binding"] = binding(row)
    db.add(JournalEntry(user_id=row.user_id, kind="checklist", ref_kind="review", ref_id=row.id,
                        title="Operating readiness review", body=reason.strip(), detail_json=encode(answers),
                        tags_json=encode(["override"] if override else [])))
    db.commit()


def fee_card(broker, today):
    """Only an operator-verified, dated per-side upper bound counts. Never use research presets."""
    try:
        data = json.loads(os.environ.get("CNC_FEE_LIMITS_JSON", "{}"))[broker]
        rate = data["max_side_rate"]
        if (data["verified"] is True and data["version"] and data["source"]
                and date.fromisoformat(data["effective"]) <= today <= date.fromisoformat(data["expires"])
                and type(rate) in (float, int) and 0 < rate < 1):
            return rate
    except (KeyError, TypeError, ValueError):
        pass
    return None


def forward_days(db, row, key, now):
    # An old bar processed today is a replay, even when its provider is live.
    stamps = db.query(JournalEntry).filter_by(user_id=row.user_id, ref_kind="checkpoint", ref_id=row.id).filter(
        JournalEntry.created_at <= now, JournalEntry.created_at >= now-timedelta(days=45))
    dates = set()
    for entry in stamps:
        point = json.loads(entry.detail_json)
        observed = entry.created_at.replace(tzinfo=timezone.utc).astimezone(IST)
        if (point.get("mode") == "paper" and point.get("source") == "live"
                and point.get("date") == observed.date().isoformat()
                and (observed.hour, observed.minute) >= (15, 30)
                and point.get("spec_hash") == key["spec_hash"] and point.get("account") == key["account"]):
            dates.add(observed.date())
    return sorted(dates)


def cost_checks(row, rate):
    if not row or not rate:
        return {}
    frame = pd.DataFrame(json.loads(row.equity_json))
    if len(frame) < 20 or "close" not in frame or "position_value" not in frame and "shares" not in frame:
        return {}
    close = frame.close.astype(float)
    price = close.iat[-1]
    sigma = ewma_vol(close).iat[-1]
    if not math.isfinite(sigma) or sigma <= 0 or not math.isfinite(price) or price <= 0:
        return {}
    shares = frame.shares if "shares" in frame else frame.position_value / close
    held = shares.abs().mean()
    if not held or not math.isfinite(held):
        return {}
    fills = json.loads(row.fills_json)
    turns = sum(abs(f["quantity"]) for f in fills) * 252 / (2 * len(frame) * held)
    sizing = json.loads(row.spec_json)["sizing"]
    target = RiskConfig.from_spec(json.loads(row.spec_json)).target_annual_vol if sizing["mode"] == "volatility_target" else .10
    cost = 2 * (rate + row.slippage + row.meta().get("half_spread", 0)) / (16 * sigma)
    if not target:
        return {}
    result = feasibility(icv=price*sigma, weight=1, idm=1, target=target, cost_sr=cost,
                         capital=row.initial_capital, preset="dynamic" if "forecast" in json.loads(row.spec_json) else "semi_auto")
    result.update(round_trips=turns, annual_target=target)
    return result


def evaluate(db, user, row):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    today = now.replace(tzinfo=timezone.utc).astimezone(IST).date()
    key = binding(row)
    uid, spec = user.id, json.loads(row.spec_json)
    if row.user_id != uid:
        raise LookupError("Session unavailable")
    meta = row.meta()
    broker, account = bind_account(uid, key["broker"])
    bound = bool(account and account == key["account"] and broker == key["broker"])
    eligible = not (row.portfolio_id or meta.get("portfolio_config") or spec.get("constraints", {}).get("allow_short"))
    eligible = eligible and spec["universe"]["symbols"] == [key["symbol"]] and fill_timing(spec) == "next_open"
    eligible = eligible and meta.get("timeframe") == "1d" and meta.get("resolved_source") == "live"
    try:
        paper.require_live_sizing(spec, meta)
        paper.require_live_market(meta)
    except (ValueError, BrokerError):
        eligible = False
    review = {}
    papers = db.query(PaperSession).filter_by(user_id=uid).order_by(PaperSession.id.desc()).limit(100)
    evidence, dates = None, []
    if eligible and bound:
        for candidate in papers:
            info = candidate.meta()
            if (info.get("execution_mode") != "paper" or info.get("resolved_source") != "live"
                    or info.get("timeframe") != "1d" or info.get("basis") == "adjusted"
                    or candidate.portfolio_id or "portfolio_config" in info or binding(candidate) != key):
                continue
            observed = forward_days(db, candidate, key, now)
            if len(observed) > len(dates):
                evidence, dates = candidate, observed
        reviews = db.query(JournalEntry).filter_by(user_id=uid, ref_kind="review").filter(
            JournalEntry.created_at <= now).order_by(JournalEntry.id.desc()).limit(100)
        for entry in reviews:
            answers = json.loads(entry.detail_json)
            if answers.get("binding") == key:
                review = answers
                break
    four_weeks = bool(dates and (today - dates[-1]).days <= 5 and (today - dates[0]).days >= 28
                      and all(any(i*7 <= (today-d).days < (i+1)*7 for d in dates) for i in range(4)))
    clean = False
    if evidence and four_weeks and not evidence.meta().get("reconciliation_required"):
        try:
            clean = divergence.report(db, evidence)["matched"]
        except (ValueError, KeyError, limits.InsufficientData):
            pass
    holdout = significance = None
    if bound:
        research = db.query(JournalEntry).filter_by(user_id=uid).filter(
            JournalEntry.ref_kind.in_(("holdout", "significance")), JournalEntry.created_at <= now)
        for entry in research.order_by(JournalEntry.id.desc()).limit(500):
            details = json.loads(entry.detail_json)
            if details.get("account") != account or details.get("spec_hash") != key["spec_hash"]:
                continue
            if entry.ref_kind == "holdout" and details.get("state") == "used" and not holdout:
                holdout = db.query(ResearchHoldout.id).filter_by(
                    id=details["holdout_id"], user_id=uid, chosen_spec_hash=key["spec_hash"],
                    state="used").filter(ResearchHoldout.used_at <= now).first()
            elif entry.ref_kind == "significance" and not significance:
                significance = entry.ref_id
            if holdout and significance:
                break
    rate = fee_card(broker, today)
    costs = cost_checks(evidence, rate)
    try:
        configured = bool(policies.resolve(db, uid, row if row.id else None, live=True, custom=spec.get("risk_limits")))
    except ValueError:
        configured = False
    healthy = bound and reconcile.health(user)["brokers"].get(broker, {}).get("ok") is True
    checks = {
        "eligible_daily_CNC": bool(eligible), "account_binding": bound,
        "four_weeks_forward_paper": four_weeks, "clean_divergence": clean,
        "one_clean_holdout": bool(holdout), "significance_review": bool(significance or review.get("acknowledge_significance")),
        "current_costs": bool(rate and row.commission >= rate),
        "speed_limit": bool(costs and costs["round_trips"] <= costs["max_round_trips"]
                            and not any("Semi-auto" in w for w in costs["warnings"])),
        "minimum_capital": bool(costs and row.initial_capital >= costs["minimum_capital"]),
        "risk_limits": configured, "broker_health": bool(healthy),
        **{name: review.get(name) is True for name in ACKS},
    }
    gaps = [name for name, passed in checks.items() if not passed]
    return {"ready": not gaps, "gaps": gaps, "checks": checks, "spec_hash": key["spec_hash"],
            "as_of": now.isoformat()+"Z", "forward_days": len(dates), "feasibility": costs,
            "paper_session_id": evidence.id if evidence else None, "holdout_id": holdout[0] if holdout else None,
            "significance_run_id": significance}


def strict():
    return os.getenv("REQUIRE_GO_LIVE_CHECKLIST") == "1"


def enforce(db, user, row):
    if strict():
        result = evaluate(db, user, row)
        if result["gaps"]:
            raise ValueError("Readiness gaps: " + ", ".join(result["gaps"]))
