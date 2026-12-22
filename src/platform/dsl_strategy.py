"""Execute Strategy Specs via the existing BaseStrategy interface."""

from __future__ import annotations

import ast
from dataclasses import asdict
from functools import lru_cache
import math
import operator
import re
from typing import Any, Dict

import pandas as pd

from ..indicators import TechnicalIndicators
from ..strategy import BaseStrategy, Signal
from .analytics.costs_india import IndiaLedger, WARNING as FEE_WARNING
from .dsl import LEGACY_WARNING, fill_timing, validate_spec


_OPS = {
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.Mod: operator.mod,
}


def _normalize_bool_expr(expr: str) -> str:
    text = str(expr).strip()
    text = re.sub(r"\bAND\b", "and", text, flags=re.IGNORECASE)
    text = re.sub(r"\bOR\b", "or", text, flags=re.IGNORECASE)
    text = re.sub(r"\bNOT\b", "not", text, flags=re.IGNORECASE)
    return text


@lru_cache(maxsize=256)
def _predicate(expr):
    return ast.parse(_normalize_bool_expr(expr), mode="eval")


def _eval_scalar(expr: str, env: Dict[str, Any]) -> bool:
    if not expr:
        return False
    tree = _predicate(expr)

    def _eval(node):
        if isinstance(node, ast.Expression):
            return _eval(node.body)
        if isinstance(node, ast.BoolOp):
            vals = (_eval(v) for v in node.values)
            return all(vals) if isinstance(node.op, ast.And) else any(vals)
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            return not _eval(node.operand)
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
            return -_eval(node.operand)
        if isinstance(node, ast.BinOp):
            return _OPS[type(node.op)](_eval(node.left), _eval(node.right))
        if isinstance(node, ast.Compare):
            left = _eval(node.left)
            for op, comparator in zip(node.ops, node.comparators):
                right = _eval(comparator)
                if not _OPS[type(op)](left, right):
                    return False
                left = right
            return True
        if isinstance(node, ast.Name):
            if node.id in ("true", "True"):
                return True
            if node.id in ("false", "False"):
                return False
            return env[node.id]
        if isinstance(node, ast.Constant):
            return node.value
        raise ValueError(f"Unsupported node {type(node)}")

    try:
        value = _eval(tree)
    except ZeroDivisionError:
        return False
    return bool(value) and not pd.isna(value)


def _compute_indicators(df: pd.DataFrame, spec: Dict[str, Any]) -> pd.DataFrame:
    ti = TechnicalIndicators
    out = df.copy()
    inputs = [name for name in ("open", "high", "low", "close", "volume") if name in out]
    if "tradable" in df:
        out[inputs] = out[inputs].where(df["tradable"].fillna(False), axis=0)
    for ind in spec.get("indicators") or []:
        iid = ind["id"]
        itype = ind["type"]
        params = ind.get("params") or {}
        period = int(params.get("period", 14))
        source = params.get("source", "close")
        series = out[source] if source in out.columns else out["close"]

        if itype == "sma":
            out[iid] = ti.sma(series, period)
        elif itype == "ema":
            out[iid] = ti.ema(series, period)
        elif itype == "rsi":
            out[iid] = ti.rsi(series, period)
        elif itype == "vwap":
            if "volume" in out.columns:
                out[iid] = ti.vwap(out["high"], out["low"], out["close"], out["volume"])
            else:
                out[iid] = ti.sma(out["close"], period)
        elif itype == "atr":
            out[iid] = ti.atr(out["high"], out["low"], out["close"], period)
        elif itype == "adx":
            out[iid] = ti.adx(out["high"], out["low"], out["close"], period)
        elif itype == "obv":
            vol = out["volume"] if "volume" in out.columns else pd.Series(0, index=out.index)
            out[iid] = ti.obv(out["close"], vol)
        elif itype == "stoch":
            k, d = ti.stochastic(out["high"], out["low"], out["close"], period)
            out[iid] = k
            out[f"{iid}_d"] = d
        elif itype == "macd":
            fast = int(params.get("fast", 12))
            slow = int(params.get("slow", 26))
            signal_p = int(params.get("signal", 9))
            macd_line, sig_line, hist = ti.macd(series, fast, slow, signal_p)
            component = params.get("component", "macd")
            out[iid] = {"signal": sig_line, "hist": hist}.get(component, macd_line)
        elif itype == "bollinger":
            upper, mid, lower = ti.bollinger_bands(
                series, period, float(params.get("std_dev", 2.0))
            )
            band = params.get("band", "middle")
            out[iid] = {"upper": upper, "lower": lower}.get(band, mid)
        else:
            raise ValueError(f"Unsupported indicator type: {itype}")
    # Keep the observed prices for marks and audit, not as indicator inputs.
    if "tradable" in df:
        out[inputs] = df[inputs]
    return out


class DSLStrategy(BaseStrategy):
    """Strategy driven entirely by a validated Spec."""

    def __init__(self, spec: Dict[str, Any] = None, **kwargs):
        self.spec = validate_spec(spec or {})
        super().__init__(
            name=self.spec.get("name", "DSL Strategy"),
            params={"spec": self.spec},
            data_timeframe=kwargs.get("data_timeframe")
            or (self.spec.get("universe") or {}).get("timeframe"),
        )

    def generate_signals(self, df: pd.DataFrame) -> pd.DataFrame:
        """Standalone preview uses the same book as a backtest, not a shadow position."""
        from ..backtest_engine import run_backtest
        from .risk import RiskConfig
        risk = RiskConfig.from_spec(self.spec, timeframe=self.data_timeframe)
        return run_backtest(df, self, risk=risk).signals_df

    def prepare_replay(self, engine, df, state=None):
        if "forecast" in self.spec:
            from .forecast.engine import TargetPositionEngine
            return TargetPositionEngine(engine, _compute_indicators(df, self.spec), self.spec, state or {})
        return DSLReplay(engine, _compute_indicators(df, self.spec), self.spec, state or {})


def predicate_values(spec, row, position):
    """Compute position-sensitive rules only after the scheduled fill."""
    env = {k: float(row[k]) for k in ("open", "high", "low", "close")}
    env["volume"] = float(row.get("volume", 0.0))
    for indicator in spec["indicators"]:
        name = indicator["id"]
        env[name] = float(row[name])
    move = 0.0
    if position is not None:
        move = (env["close"] - position.entry_price) * 100 / position.entry_price
        if position.side == "SHORT":
            move = -move
    env.update(stop_pct=max(-move, 0.), take_pct=max(move, 0.))
    return {
        name: _eval_scalar(spec[group].get(side), env)
        for name, group, side in (("BUY", "entry", "long"), ("SELL", "exit", "long"),
                                  ("SHORT", "entry", "short"), ("COVER", "exit", "short"))
    }


class DSLReplay:
    """One simulation clock shared by stepped paper sessions and batch replay."""

    def __init__(self, engine, data, spec, state):
        self.engine = engine
        self.spec = spec
        self.data = data
        self.data["signal"] = 0
        self.timing = fill_timing(spec)
        self.legacy = self.timing == "same_close"
        self.warnings = [LEGACY_WARNING] if self.legacy else []
        preset = spec.get("execution", {}).get("cost_preset")
        if preset:
            if not (engine.slippage >= 0 and engine.slippage + engine.half_spread < 1):
                raise ValueError("Expected slippage and half-spread summing to less than one")
            engine.cost_ledger = IndiaLedger(preset, state.get("fee_state"))
            self.warnings.append(FEE_WARNING)
        self.pending = state.get("pending_intent")
        self.edges = state.get("predicate_edges", {})
        self.fills = []
        self.shorts = engine.allow_short and spec["constraints"].get("allow_short") is True
        self.last_mark = state.get("last_mark")
        self.last_dd = float(state.get("last_dd") or 0.0)
        self.gate = None
        if "risk_limits" in spec:
            from .portfolio_risk.limits import Gate, PRESET
            self.gate = Gate({**PRESET, **spec["risk_limits"]}, engine.initial_capital)

    def _approved(self, stage, date, price):
        if not self.gate:
            return True
        from copy import deepcopy
        book = self.engine
        intent = self.pending
        symbol = self.spec["universe"]["symbols"][0]
        pos = book.position
        old = pos.shares * (1 if pos.side == "LONG" else -1) if pos else 0
        if "target" in intent:
            delta = intent["target"] - old
        else:
            qty = intent.get("quantity")
            if qty is None:  # legacy same-close quantity
                if book.share_sizer:
                    qty = book.share_sizer(book.cash, price, book._bar_iloc)
                else:
                    impact = book._fill_impact() * (1 if intent["action"] == "BUY" else -1)
                    qty = book.cash * book.position_size * (1-book.commission_rate) / (price*(1+impact))
            if not qty:
                return False
            delta = qty if intent["action"] in ("BUY", "COVER") else -qty
        deltas = [-old, old+delta] if old*(old+delta)<0 else [delta]
        orders = []
        ledger = deepcopy(book.cost_ledger)
        for change in deltas:
            fill = price*(1+math.copysign(book._fill_impact(), change))
            side = "BUY" if change>0 else "SELL"
            costs = (sum(ledger.charge(side,fill,abs(change),date,intent["decision_date"]).values())
                     if ledger else abs(change)*fill*book.commission_rate)
            orders.append({"symbol":symbol, "quantity":change, "price":price,
                           "cost":costs+abs(fill-price)*abs(change)})
        return self.gate.check(stage,date,orders,{symbol:old},{symbol:price},book.cash)

    def _decide(self, row, risk_reason, closed):
        engine = self.engine
        pos = engine.position
        now = predicate_values(self.spec, row, pos)
        before, self.edges = self.edges, now
        if pos is not None:
            action = "SELL" if pos.side == "LONG" else "COVER"
            expr = self.spec["exit"].get(pos.side.lower()) or ""
            level = "stop_pct" in expr or "take_pct" in expr
            if risk_reason or (now[action] and (level or not before.get(action))):
                return action
        else:
            # An exit condition while flat cannot consume the next position's exit.
            if not self.legacy:
                self.edges["SELL"] = self.edges["COVER"] = False
            if closed or engine.halted:
                return None
            if now["BUY"] and now["SHORT"]:
                return None
            if now["BUY"] and not before.get("BUY"):
                return "BUY"
            if self.shorts and now["SHORT"] and not before.get("SHORT"):
                return "SHORT"
        return None

    def _intent(self, action, date, price, i, reason):
        engine = self.engine
        intent = {"action": action, "decision_date": str(date), "decision_price": price,
                  "decision_bar": i, "reason": reason or "RULE"}
        if action in ("SHORT", "COVER"):
            intent["product"] = "SIMULATED_BORROW"
        if engine.position is not None:
            intent["quantity"] = engine.position.shares
        elif not self.legacy:
            equity = engine._calculate_equity(price)
            if engine.share_sizer is None:
                qty = equity * engine.position_size / (price * (1 + engine.commission_rate))
            else:
                qty = engine.share_sizer(equity, price, i)
            if not math.isfinite(qty) or qty <= 0:
                return None
            intent["quantity"] = float(qty)
            if engine.stop_distance_fn and not engine.stop_loss_pct:
                distance = engine.stop_distance_fn(price, i)
                if distance is None or not math.isfinite(distance) or distance <= 0:
                    return None
                intent["stop_distance"] = float(distance)
        return intent

    def _execute(self, date, price, i):
        if not self.pending:
            return False
        intent = self.pending
        action = intent["action"]
        if action not in ("BUY", "SHORT", "SELL", "COVER"):
            raise ValueError("Unknown simulated order side")
        engine = self.engine
        if not math.isfinite(price) or price <= 0:
            raise ValueError("Invalid simulated execution price")
        if not self.legacy and pd.Timestamp(date) <= pd.Timestamp(intent["decision_date"]):
            raise ValueError("A queued fill requires a later bar")
        self.pending = None
        cash_before = engine.cash
        closing = action in ("SELL", "COVER")
        if closing:
            side = "LONG" if action == "SELL" else "SHORT"
            if not engine.position or engine.position.side != side:
                raise ValueError("Exit does not match the simulated book")
            qty = engine.position.shares
            engine._close_position(date, price)
            fill = engine.trades[-1].exit_price
        else:
            if engine.position or engine.halted or (action == "SHORT" and not self.shorts):
                raise ValueError("Entry does not match the simulated book")
            side = "LONG" if action == "BUY" else "SHORT"
            if not engine._open_position(date, price, side, frozen=None if self.legacy else intent):
                return False
            qty, fill = engine.position.shares, engine.position.entry_price
        if engine.cost_ledger is not None:
            # One independent account and instrument per DSL simulation. Each
            # intent is a fully filled order; spread and slippage are in fill.
            side = "BUY" if action in ("BUY", "COVER") else "SELL"
            costs = engine.cost_ledger.charge(side, fill, qty, date, intent["decision_date"])
            engine.cash -= sum(costs.values())
        else:
            # Legacy percent sizing charged commission on allocated cash, not
            # on the reduced notional. Use the actual cash movement in both cases.
            flow = (-1 if action in ("BUY", "COVER") else 1) * qty * fill
            costs = {"commission": max(0., cash_before + flow - engine.cash)}
        costs.update(slippage=price * qty * max(0., engine.slippage),
                     half_spread=price * qty * engine.half_spread)
        pos = engine.position
        snapshot = {**asdict(pos), "entry_date": str(pos.entry_date)} if pos else None
        self.fills.append({
            **intent, "costs": costs, "date": str(date), "bar_index": i, "price": fill, "quantity": qty,
            "action": "STOP" if self.legacy and intent["reason"] == "STOP" else action,
            "signal": Signal[action].value, "position": snapshot, "cash": engine.cash,
            "equity": engine._calculate_equity(price), "close": price, "timing": self.timing,
        })
        return closing

    def finish_fold(self):
        """A pre-scheduled flatten at the fold close, independent of its signal."""
        self.pending = None
        pos = self.engine.position
        if pos:
            i = len(self.data) - 1
            price = float(self.data.close.iat[i])
            date = self.data.date.iat[i]
            if "tradable" in self.data.columns:
                eligible = self.data.loc[self.data["tradable"].fillna(False).astype(bool)]
                if eligible.empty:
                    return
                i = int(self.data.index.get_loc(eligible.index[-1]))
                price = float(eligible.close.iloc[-1])
                date = eligible.date.iloc[-1]
            self.pending = {"action": "SELL" if pos.side == "LONG" else "COVER",
                            "reason": "FOLD_END", "decision_date": str(self.data.date.iat[max(i - 1, 0)])}
            self._execute(date, price, i)
            self.fills[-1]["timing"] = "fold_close"

    def finish_legacy(self):
        """Record legacy end liquidation without rewriting the last decision mark."""
        pos = self.engine.position
        i = len(self.data) - 1
        price = float(self.data.close.iat[i])
        date = self.data.date.iat[i]
        if "tradable" in self.data.columns:
            eligible = self.data.loc[self.data["tradable"].fillna(False).astype(bool)]
            if not eligible.empty:
                i = int(self.data.index.get_loc(eligible.index[-1]))
                price = float(eligible.close.iloc[-1])
                date = eligible.date.iloc[-1]
        elif self.last_mark is not None:
            price = float(self.last_mark)
        self.pending = {"action": "SELL" if pos.side == "LONG" else "COVER", "reason": "EOD_FLAT"}
        self._execute(date, price, i)
        self.fills[-1]["action"] = "EOD_FLAT"
        return self.fills[-1]

    def step(self, i):
        engine = self.engine
        engine._bar_iloc = i
        date = self.data["date"].iat[i]
        before = len(self.gate.events) if self.gate else 0
        # No current-bar high/low/close, volume or completed-bar flags at the open.
        row = self.data.iloc[i]
        close = float(row["close"])
        tradable = True if "tradable" not in row or pd.isna(row.get("tradable")) else bool(row["tradable"])
        closed = False
        if self.pending and not self.legacy:
            if self.timing == "next_open":
                price = float(self.data["open"].iat[i])
                if self._approved("execution", date, price):
                    closed = self._execute(date, price, i)
                else:
                    self.pending = None
            elif tradable:
                if self._approved("execution", date, close):
                    closed = self._execute(date, close, i)
                else:
                    self.pending = None
        signal = Signal.HOLD.value
        if tradable:
            self.last_mark = close
            dd, reason = engine.risk_decision(close)
            self.last_dd = dd
            action = self._decide(row, reason, closed)
            if action:
                self.pending = self._intent(action, date, close, i, reason)
                if self.gate and self.pending:
                    why = self.pending.get("reason")
                    if why in ("STOP", "STOP_LOSS", "vol_stop", "MAX_DD"):
                        self.gate.event("dd_halt" if why=="MAX_DD" else "stop_hit",date,reason=why)
                    if not self._approved("intent",date,close) or (
                        self.legacy and not self._approved("execution",date,close)):
                        self.pending = None
                        if getattr(self,"detail",None):
                            self.detail.update(reason="limit_block",delta=0)
                if self.pending:
                    signal = Signal[action].value
                    self.data.iat[i, self.data.columns.get_loc("signal")] = signal
                    if self.legacy:
                        self._execute(date, close, i)
        else:
            dd = self.last_dd
        mark = self.last_mark if self.last_mark is not None else close
        equity = engine.cash if engine.position is None else engine._calculate_equity(mark)
        extra = {}
        if self.gate:
            self.gate.mark(date, equity)
            extra["risk_events"] = self.gate.events[before:]
        return {"date": date, "equity": equity, "cash": engine.cash, "position_value": equity-engine.cash,
                "close": close, "mark": mark, "tradable": tradable, "halted": engine.halted,
                "drawdown_pct": dd, "signal": signal, "bar_index": i, "pending_intent": self.pending,
                "last_mark": self.last_mark, "last_dd": self.last_dd, **extra}
