"""Durable account and estimator checkpoints for paper-only panel sessions."""

import json
from dataclasses import asdict

import pandas as pd

from .. import limits
from ..data.panel import align_panel
from ..forecast.spec import gap_rule
from ..ops.audit import policy_change
from ..portfolio_risk.policies import session_gate, checkpoint as save_limits
from ..web import json_safe
from .book import PortfolioBook
from .intraday import validate_panel
from .runner import PortfolioSpec, replay_for
from .weights import check_portfolio_work


def initialize(meta, panel, config):
    if config.spec["execution"]["capital_mode"] == "fixed":
        raise ValueError("fixed capital is for research only")
    if sorted(panel.symbols) != sorted(config.instruments) or panel.shared_series:
        raise ValueError("Expected independent series per instrument")
    check_portfolio_work(panel, config.method, len(config.spec["forecast"]["rules"]))
    if gap_rule(config.spec):
        validate_panel(panel, config)
        meta.update(execution_session="intraday_open_close", alerts=[], scheduled_eligible=False)
    book = PortfolioBook(config)
    meta.update(
        portfolio_config=asdict(config),
        engine_state={"book": book.state, "observations": {}},
        bars=len(panel.index),
        pending_intent={},
        fill=config.spec["execution"]["fill"],
    )


def _restore(panel, checkpoint):
    """Never replace consumed observations with a revised rolling provider window."""
    observations = checkpoint["observations"]
    if not observations:
        if checkpoint["book"]["bar_index"]:
            raise ValueError("Missing paper history")
        return panel
    watermark = pd.Timestamp(checkpoint["last_bar"])
    observed = {}
    index = None
    for s in panel.symbols:
        rows = panel.frame(s)
        prefix = pd.DataFrame(observations[s])
        fresh = rows.loc[rows.date > watermark]
        if not prefix.empty:
            prefix["date"] = pd.to_datetime(prefix.date).dt.tz_convert(panel.index.tz)
            rows = pd.concat([prefix, fresh], ignore_index=True)
        else:
            rows = fresh.reset_index(drop=True)
        observed[s] = rows
        dates = pd.DatetimeIndex(rows.date)
        index = dates if index is None else index.union(dates)
    limits.bounded_int(len(index), "paper bars", limits.MAX_PANEL_BARS)
    if (index <= watermark).sum() != checkpoint["book"]["bar_index"]:
        raise ValueError("Inconsistent paper observation count")
    return align_panel(panel.symbols, index.sort_values(), observed, panel.meta)


@limits.bounded
def step_owned(db, session, panel, bars, exhaust_completes, lease):
    from ..paper import bar_is_complete, commit_owned_session, session_to_dict

    meta = session.meta()
    config = PortfolioSpec(**meta["portfolio_config"])
    checkpoint = meta["engine_state"]
    state = checkpoint["book"]
    if (
        state["bar_index"] != session.bar_index
        or state["cash"] != session.cash
        or state["pending"] != meta["pending_intent"]
        or config.spec != json.loads(session.spec_json)
        or config.spec["execution"]["capital_mode"] == "fixed"
        or session.bar_index
        and state["positions"] != json.loads(session.position_json)
    ):
        raise ValueError("Inconsistent portfolio checkpoint")
    panel = _restore(panel, checkpoint)
    total = len(panel.index)
    end = min(total, session.bar_index + bars)
    if not exhaust_completes:
        timeframe = config.spec["universe"].get("timeframe", "1d")
        while end > session.bar_index and not bar_is_complete(panel.index[end - 1], timeframe):
            end -= 1
    history = json.loads(session.equity_json)
    fills = json.loads(session.fills_json)
    waiting = end == session.bar_index
    if not waiting:
        replay = replay_for(panel, config, state)
        replay.book.gate = session_gate(db,session,meta,config.spec)
        policy_change(meta, replay.book.gate, session.bar_index)
        for i in range(session.bar_index, end):
            point = replay.step(i)
            history.append(point)
            fills.extend(point["fills"])
        save_limits(db,session,meta,replay.book.gate)
        last = panel.index[end - 1]
        checkpoint["last_bar"] = last.isoformat()
        for s in panel.symbols:
            frame = panel.frame(s)
            checkpoint["observations"][s] = json_safe(frame.loc[frame.date <= last].to_dict("records"))
    meta.update(
        pending_intent=state["pending"], bars=total, peak_equity=state["peak"], halted=state["halted"]
    )
    if gap_rule(config.spec):
        meta["alerts"] = list(state.get("alerts", []))
        if exhaust_completes and end == total and any(state["positions"].values()) and not meta["alerts"]:
            meta["alerts"].append("Open MIS exposure at sample end; scheduled exit not observed")
    limits.remaining()
    commit_owned_session(
        db,
        session,
        lease,
        {
            "meta_json": json.dumps(json_safe(meta), allow_nan=False),
            "cash": state["cash"],
            "bar_index": end,
            "equity": history[-1]["equity"] if history else session.initial_capital,
            "position_json": json.dumps(state["positions"]),
            "fills_json": json.dumps(fills),
            "equity_json": json.dumps(history),
            "step_lease": None,
            "status": "completed" if exhaust_completes and end == total else "active",
        },
    )
    return {**session_to_dict(session, total_bars=total), "waiting_for_bar": waiting}
