"""Timestamped NSE opening observations and precommitted simulated MIS exits."""

import math

import pandas as pd

from .. import limits
from ..forecast.spec import gap_rule
from ..risk import RiskConfig
from ..strategies.mean_reversion import buy_on_gap, gap_ranks
from ..strategies.momentum import opening_momentum
from ..web import json_safe
from .book import PortfolioBook

OPEN = 9 * 60 + 15
CLOSE = 15 * 60 + 30


def validate_panel(panel, config):
    tf = config.spec["universe"]["timeframe"]
    minutes = int(tf[:-1])
    time = panel.index
    offset = time.hour * 60 + time.minute - OPEN
    if (
        panel.shared_series
        or sorted(panel.symbols) != sorted(config.instruments)
        or not len(time)
        or not time.is_monotonic_increasing
        or not time.is_unique
        or str(time.tz) != "Asia/Kolkata"
        or (offset < 0).any()
        or (offset >= CLOSE - OPEN).any()
        or (offset % minutes != 0).any()
        or (time != time.floor("min")).any()
    ):
        raise ValueError("Expected independent timestamped NSE intraday bars starting at 09:15 IST")
    for meta in panel.meta.values():
        if (meta.get("dataset_timeframe") or meta.get("timeframe")) != tf:
            raise ValueError("Intraday cadence does not match the data")
    limits.bounded_int(len(time), "intraday bars", limits.MAX_PANEL_BARS)
    limits.check_work(len(time), len(panel.symbols))
    return minutes


def _prior(frame, days, minutes):
    """Shift a full session before exposing any of its high, low, close or quality."""
    by_day = frame.groupby(frame.index.normalize())
    session = by_day.agg(
        high=("high", "max"),
        low=("low", "min"),
        close=("close", "last"),
        count=("close", "size"),
        clean=("tradable", "all"),
    ).reindex(days)
    valid = session["count"].eq(math.ceil((CLOSE - OPEN) / minutes)) & session.clean.eq(True)
    prior = session[["high", "low", "close"]].where(valid).shift()
    prior["ma"] = prior.close.rolling(20).mean()
    prior["sigma"] = prior.close.pct_change(fill_method=None).rolling(90).std()
    return prior


class IntradayReplay:
    def __init__(self, panel, config, state=None):
        self.minutes = validate_panel(panel, config)
        self.panel = panel
        self.config = config
        self.book = PortfolioBook(config, state)
        self.risk = RiskConfig.from_spec(config.spec)
        self.kind = gap_rule(config.spec)["type"]
        hour, minute = map(int, config.spec["execution"]["deadline"].split(":"))
        # Last scheduled bar end strictly before the deadline, known at the open.
        self.exit_minute = OPEN + (hour * 60 + minute - OPEN - 1) // self.minutes * self.minutes
        self.frames = {s: panel.frame(s).set_index("date") for s in self.book.names}
        days = panel.index.normalize().unique()
        self.prior = {s: _prior(frame, days, self.minutes) for s, frame in self.frames.items()}
        self.book.state.setdefault("alerts", [])

    def _observe(self, ts, i):
        book = self.book
        state = book.state
        detail = {}
        scores = {}
        day = ts.date().isoformat()
        for s, frame in self.frames.items():
            # Read the opening field directly. A full-bar OHLC/volume mask at
            # this point would silently let the end of this bar choose entries.
            opening = float(frame.at[ts, "open"]) if ts in frame.index else math.nan
            prior = self.prior[s].loc[ts.normalize()]
            row = detail[s] = {"open": opening, "prior": prior.to_dict(), "reason": "ineligible"}
            if (
                not math.isfinite(opening)
                or opening <= 0
                or not self.config.active(s, day)
                or prior.isna().any()
                or not 0.8 <= opening / prior.close <= 1.2
            ):
                continue
            if self.kind == "buy_on_gap":
                score = buy_on_gap(opening, prior.low, prior.sigma, prior.ma)
            else:
                score = opening_momentum(opening, prior.high, prior.low, prior.sigma, self.risk.allow_short)
            row.update(score=score, reason="not_selected")
            if score:
                scores[s] = score
        selected = gap_ranks(scores) if self.kind == "buy_on_gap" else sorted(scores)
        if state["halted"] or state["alerts"] or any(book.positions.values()):
            return detail
        cutoff = (ts.normalize() + pd.Timedelta(minutes=self.exit_minute)).isoformat()
        for rank, s in enumerate(selected, 1):
            direction = 1 if self.kind == "buy_on_gap" else scores[s]
            shares = math.floor(book.equity() * self.risk.position_size / len(selected) / detail[s]["open"])
            detail[s].update(rank=rank, reason="entry" if shares else "below_block")
            if shares:
                state["pending"][s] = {
                    "decision_date": ts.isoformat(),
                    "decision_bar": i,
                    "target": direction * shares,
                    "exit_at": cutoff,
                    "reason": self.kind,
                    "product": "MIS",
                    "rank": rank,
                }
        return detail

    def _unresolved(self, s):
        state = self.book.state
        state["alerts"].append(f"Unresolved MIS exposure: {s} had no executable exit; entries blocked")
        state["halted"] = True
        state["pending"].pop(s, None)

    def step(self, i):
        limits.remaining()
        book = self.book
        state = book.state
        if i != state["bar_index"]:
            raise ValueError("Unexpected intraday clock")
        pending = state["pending"]
        ts = self.panel.index[i]
        minute = ts.hour * 60 + ts.minute
        end = ts + pd.Timedelta(minutes=min(self.minutes, CLOSE - minute))
        date = end.isoformat()
        session = self.config.review(ts.date())
        for s, p in list(pending.items()):
            if date > p["exit_at"]:
                if book.positions[s]:
                    self._unresolved(s)
                else:
                    pending.pop(s)
        opening = session and minute == OPEN
        detail = self._observe(ts, i) if opening else {}
        if opening and book.gate and pending and not any(book.positions.values()):
            for s in pending:
                book.marks[s] = detail[s]["open"]
            book.check_intents(ts.isoformat(),detail)
        # Only now is the completed bar available for marks and *older* orders.
        executable = set()
        for s in book.names:
            if session and self.panel.tradable[s].iat[i]:
                book.marks[s] = float(self.panel.close[s].iat[i])
                if self.panel.high[s].iat[i] > self.panel.low[s].iat[i] and self.panel.volume[s].iat[i] > 0:
                    executable.add(s)
        targets = {}
        for s, p in list(pending.items()):
            if p["decision_bar"] >= i:
                continue
            if not book.positions[s]:
                if date >= p["exit_at"] or state["halted"]:
                    pending.pop(s)
                elif s in executable:
                    targets[s] = p["target"]
            elif date == p["exit_at"] or p.get("early"):
                if s in executable:
                    targets[s] = 0
                elif date == p["exit_at"]:
                    self._unresolved(s)
        stale = any(q and s not in executable for s, q in book.positions.items())
        reductions, increases, scale = book.batch(targets, date, 1.0, freeze=stale or state["halted"])
        if not book.approved("execution",date,reductions,increases):
            reductions, increases, scale = {}, {}, 0.
        fills = []
        for s in targets:
            intent = pending[s]
            delta = reductions.get(s, 0) + increases.get(s, 0)
            if not delta:
                if book.positions[s]:
                    self._unresolved(s)
                else:
                    pending.pop(s)
                continue
            fill = book.fill(s, delta, date, intent)
            fills.append(fill)
            if fill["trade"]:
                trade = fill["trade"]
                trade["gross_return"] = trade["gross_pnl"] / (trade["entry_price"] * trade["quantity"])
                pending.pop(s)
            else:
                pending[s] = {**intent, "target": 0, "reason": "precommitted_exit"}
        equity = book.equity()
        state["peak"] = max(state["peak"], equity)
        dd = 100 * (1 - equity / state["peak"])
        if equity <= 0 or (self.risk.max_drawdown_pct is not None and dd >= self.risk.max_drawdown_pct):
            state["halted"] = True
        for s, q in book.positions.items():
            attr = state["attribution"][s]
            attr["pnl"] = attr["cash_flow"] + q * book.marks[s]
            if q and s in pending and not pending[s].get("early"):
                move = math.copysign(100, q) * (book.marks[s] / state["basis"][s]["price"] - 1)
                if (
                    state["halted"]
                    or self.risk.stop_loss_pct is not None
                    and move <= -self.risk.stop_loss_pct
                    or self.risk.take_profit_pct is not None
                    and move >= self.risk.take_profit_pct
                ):
                    pending[s].update(early=True, decision_bar=i, decision_date=date, reason="risk_exit")
        state["bar_index"] += 1
        gross = sum(abs(q) * book.marks[s] for s, q in book.positions.items())
        return json_safe(
            {
                "date": date,
                "bar_index": i,
                "review": opening,
                "observation": ts.isoformat() if opening else None,
                "equity": equity,
                "cash": state["cash"],
                "positions": book.positions,
                "marks": book.marks,
                "attribution": state["attribution"],
                "gross_exposure": gross / equity if equity > 0 else None,
                "drawdown_pct": dd,
                "halted": state["halted"],
                "alerts": state["alerts"],
                "detail": detail,
                "pending_intent": pending,
                **book.risk_detail(date),
                "fills": fills,
                "fill_scale": scale,
            }
        )
