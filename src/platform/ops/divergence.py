"""As-of counterfactuals from recorded observations, never today's provider history."""

import json
import math
from collections import defaultdict
from itertools import zip_longest

import pandas as pd

from ...backtest_engine import BacktestEngine, Position
from .. import limits, paper
from ..broker.service import quantity_from_notional
from ..data.panel import align_panel
from ..db import OrderAudit
from ..dsl_strategy import DSLStrategy, _compute_indicators
from ..portfolio.runner import PortfolioSpec, replay_for
from ..portfolio_risk.limits import Gate
from ..risk import RiskConfig
from ..web import json_safe


def _frame(rows):
    frame = pd.DataFrame(rows)
    frame["date"] = pd.to_datetime(frame.date)
    if frame.date.dt.tz is not None:
        frame["date"] = frame.date.dt.tz_convert("Asia/Kolkata")
    return frame


def _panel(meta):
    config = PortfolioSpec(**meta["portfolio_config"])
    rows = meta["engine_state"]["observations"]
    frames = {s: _frame(values) for s, values in rows.items() if values}
    index = pd.DatetimeIndex(sorted({t for frame in frames.values() for t in frame.date}))
    info = {s: {"timeframe": config.spec["universe"]["timeframe"]} for s in rows}
    return replay_for(align_panel(sorted(rows), index, frames, info), config)


def _single(row, meta):
    strategy = DSLStrategy(spec=json.loads(row.spec_json))
    data = _frame(meta.get("audit_observations") or meta["engine_state"]["observations"])
    risk = RiskConfig.from_spec(strategy.spec)
    risk.bind_frame_cadence(
        data, meta=meta, spec=strategy.spec, request_timeframe=meta.get("explicit_timeframe")
    )
    size, stop = risk.execution_hooks(data)
    book = BacktestEngine(
        initial_capital=row.initial_capital,
        commission=row.commission,
        slippage=row.slippage,
        position_size=risk.position_size,
        allow_short=risk.allow_short,
        stop_loss_pct=risk.stop_loss_pct,
        take_profit_pct=risk.take_profit_pct,
        max_drawdown_pct=risk.max_drawdown_pct,
        share_sizer=size,
        stop_distance_fn=stop,
        half_spread=meta.get("half_spread", 0),
    )
    return strategy.prepare_replay(book, data)


def replay(row):
    meta = row.meta()
    if not row.bar_index:
        return [], [], row.initial_capital, None
    if meta.get("audit_incomplete") or not meta.get("audit_limits"):
        raise limits.InsufficientData("No complete as-of snapshot for this session")
    limits.bounded_int(row.bar_index, "audit bars", limits.MAX_PANEL_BARS)
    portfolio = "portfolio_config" in meta
    sim = _panel(meta) if portfolio else _single(row, meta)
    clock = sim.book if portfolio else sim
    versions = {v["start"]: v["policy"] for v in meta["audit_limits"]}
    history = []
    fills = []
    for i in range(row.bar_index):
        limits.remaining()
        if i in versions:
            state = clock.gate.state if clock.gate else None
            clock.gate = Gate(versions[i], row.initial_capital, state) if versions[i] else None
            if portfolio:
                clock._event_index = 0
        point = sim.step(i)
        history.append(json_safe(point))
        fills.extend(point.get("fills", []))
    if portfolio:
        return history, fills, sim.book.state["cash"], sim.book.positions
    if row.status == "completed" and sim.legacy and sim.engine.position:
        sim.finish_legacy()
    return history, sim.fills, sim.engine.cash, paper._serialize_position(sim.engine.position)


def _fees(fill):
    return sum(v for k, v in fill.get("costs", {}).items() if k not in ("half_spread", "slippage"))


def _paper(row):
    history, expected, cash, position = replay(row)
    actual = json.loads(row.fills_json)
    points = json.loads(row.equity_json)
    issues = set()
    if row.meta().get("audit_revised"):
        issues.add("data_or_action")
    output = []
    for old, new in zip_longest(history, points):
        if not old or not new:
            issues.add("data_or_action")
            continue
        if (
            pd.Timestamp(old["date"]) != pd.Timestamp(new["date"])
            or old.get("close") != new.get("close")
            or old.get("marks") != new.get("marks")
        ):
            issues.add("data_or_action")
        if old.get("signal") != new.get("signal") or old.get("pending_intent") != new.get("pending_intent"):
            issues.add("signal")
        output.append(
            {
                "date": old["date"],
                "expected": old.get("pending_intent"),
                "signal": old.get("signal"),
                "equity": old["equity"],
                "difference": new["equity"] - old["equity"],
            }
        )
    fills = []
    attributed = 0.0
    for plan, fill in zip_longest(expected, actual):
        if not plan or not fill:
            issues.add("missing_fill" if plan else "extra_fill")
            continue
        if fill["action"] != plan["action"] or fill.get("symbol") != plan.get("symbol"):
            issues.add("signal")
        if fill["quantity"] != plan["quantity"]:
            issues.add("partial_fill")
        if pd.Timestamp(fill["date"]) != pd.Timestamp(plan["date"]):
            issues.add("execution_timing")
        slip = (fill["price"] / plan["price"] - 1) * 10000
        fee = _fees(fill) - _fees(plan)
        if abs(slip) > 1e-6:
            issues.add("slippage")
        if abs(fee) > 1e-6:
            issues.add("fees")
        sign = -1 if fill["action"] in ("BUY", "COVER") else 1
        attributed += sign * fill["quantity"] * (fill["price"] - plan["price"]) - fee
        fills.append(
            {
                "date": fill["date"],
                "slippage_bps": slip,
                "fee_delta": fee,
                "expected_quantity": plan["quantity"],
                "quantity": fill["quantity"],
            }
        )
    if position != json.loads(row.position_json):
        issues.add("positions")
    if history and history[-1].get("pending_intent") != row.meta().get("pending_intent"):
        issues.add("signal")
    residual = row.cash - cash - attributed
    equity = history[-1]["equity"] if history else row.initial_capital
    if expected and expected[-1].get("action") == "EOD_FLAT":
        equity = cash
    if abs(residual) > 1e-6 or abs(equity - row.equity) > 1e-6:
        issues.add("residual_pnl")
    return issues, output, fills, residual


def _live(db, row):
    """Replay each intent from the exact pre-decision book and warmed bar window."""
    spec = json.loads(row.spec_json)
    risk = RiskConfig.from_spec(spec)
    grouped = defaultdict(list)
    query = db.query(OrderAudit).filter_by(user_id=row.user_id, session_id=row.id, mode="live")
    for event in query.order_by(OrderAudit.id):
        grouped[event.intent_id].append(event)
    issues = set()
    history, fills = [], []
    cash = row.initial_capital
    work = 0
    for events in grouped.values():
        first = events[0]
        detail = json.loads(first.detail_json)
        if not detail.get("observations"):
            issues.add("data_or_action")
            continue
        work += len(detail["observations"])
        limits.check_work(work)
        limits.remaining()
        last = _compute_indicators(_frame(detail["observations"]), spec).iloc[-1]
        close = float(last.close)
        book = BacktestEngine(
            initial_capital=row.initial_capital, position_size=risk.position_size, commission=row.commission
        )
        book.cash = detail["cash"]
        if detail["position"]:
            book.position = Position(**{k:v for k,v in detail["position"].items() if k != "stop_distance"})
        enter, leave = paper._live_predicates(last, spec, book.position)
        reason, _ = paper._risk_exit_reason(book, risk, close, detail["peak"])
        side, qty = None, 0
        if book.position and (reason or leave):
            side, qty = "SELL", book.position.shares
        elif not book.position and enter and not reason:
            side = "BUY"
            qty = quantity_from_notional(
                cash=book.cash, price=close, position_size=book.position_size, commission=book.commission
            )
        if side != first.side or qty != first.qty:
            issues.add("signal")
        if close != detail.get("decision_price", first.intended_price) or paper._bar_key(last.date) != detail["bar"]:
            issues.add("data_or_action")
        history.append(
            {"date": detail["bar"], "signal": side, "expected": qty, "difference": first.qty - qty}
        )
        filled = sum(e.filled_delta for e in events)
        if filled != qty:
            issues.add("partial_fill" if filled else "missing_fill")
        for event in events:
            if not event.filled_delta:
                continue
            slip = (event.fill_price / close - 1) * 10000
            if abs(slip) > 1e-6:
                issues.add("slippage")
            cash += (
                event.filled_delta
                * event.fill_price
                * ((1 if event.side == "SELL" else -1) - row.commission)
            )
            fills.append(
                {
                    "date": detail["bar"],
                    "quantity": event.filled_delta,
                    "slippage_bps": slip,
                    "expected_quantity": qty,
                    "fee_estimate": event.filled_delta * event.fill_price * row.commission,
                }
            )
    residual = row.cash - cash
    if not math.isclose(residual, 0, abs_tol=1e-6):
        issues.add("residual_pnl")
    return issues, history, fills, residual


@limits.bounded
def report(db, row):
    live = paper._execution_mode(row.meta()) == "live"
    issues, history, fills, residual = _live(db, row) if live else _paper(row)
    return {
        "mode": "live" if live else "paper",
        "matched": not issues,
        "issues": sorted(issues),
        "history": history,
        "fills": fills,
        "residual_pnl": residual,
        "hypotheses": ["Liquidity, data snooping or a regime change are possible, not established causes."]
        if issues
        else [],
    }
