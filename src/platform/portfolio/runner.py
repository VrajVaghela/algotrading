"""Shared daily decision clock for portfolio backtests and leased paper sessions."""

import math
from dataclasses import dataclass

from ...backtest_engine import Position
from .. import limits
from ..dsl_strategy import _compute_indicators, predicate_values
from ..forecast.combine import combine
from ..forecast.engine import round_block, sizing_capital, target_position, trade_delta
from ..forecast.spec import basket_rule, gap_rule, spread_rule
from ..forecast.vol import ewma_vol
from ..risk import RiskConfig
from ..web import json_safe
from .book import PortfolioBook
from .checks import check_target
from .grouped import Basket
from .idm import idm
from .intraday import IntradayReplay
from .spec import PortfolioSpec
from .spread import Spread
from .weights import check_portfolio_work, fit_schedule, subsystem_returns


def _fits(panel, config):
    names = sorted(panel.symbols)
    if config.method in ("explicit", "equal") and config.idm != "auto":
        weights = config.weights or dict.fromkeys(names, 1 / len(names))
        return [
            {
                "source": "fixed",
                "as_of": panel.index[0],
                "symbols": names,
                "weights": weights,
                "idm": config.idm,
                "warnings": [],
            }
        ] * len(panel.index)
    rules = config.spec["forecast"]["rules"]
    returns = subsystem_returns(
        panel,
        config.spec,
        initial_capital=config.initial_capital,
        commission=config.commission,
        slippage=config.slippage,
    )
    prices = panel.close.where(panel.tradable).pct_change(fill_method=None)
    fits = fit_schedule(
        returns,
        prices,
        method="equal" if config.weights else config.method,
        seed=config.seed,
        static=len(rules) == 1 and rules[0]["type"] == "no_rule_long",
        industries={s: r.get("group", "") for s, r in config.instruments.items()},
    )
    for date, fit in zip(panel.index, fits):
        if date != fit["as_of"]:
            continue
        if config.weights:
            fit.update(
                method="explicit",
                weights=config.weights,
                idm=idm([config.weights[s] for s in names], fit["correlations"]),
            )
        if config.idm != "auto":
            fit["idm"] = config.idm
    return fits


@dataclass
class PortfolioResult:
    history: list
    fills: list
    trades: list
    refits: list
    checks: dict
    warnings: list


class PortfolioReplay:
    def __init__(self, panel, config: PortfolioSpec, state=None):
        self.config = config
        self.spec = config.spec
        self.execution = self.spec["execution"]
        self.book = PortfolioBook(config, state)
        self.names = self.book.names
        self.risk = RiskConfig.from_spec(self.spec)
        self.panel = panel
        if (
            sorted(panel.symbols) != self.names
            or panel.shared_series
            or not len(panel.index)
            or not panel.index.is_monotonic_increasing
            or panel.index.normalize().has_duplicates
        ):
            raise ValueError("Expected independent daily instruments matching the portfolio")
        limits.bounded_int(len(panel.index), "panel bars", limits.MAX_PANEL_BARS)
        settings = self.spec["forecast"]
        check_portfolio_work(panel, config.method, len(settings["rules"]))
        self.filters = {}
        rule = basket_rule(self.spec)
        self.group = Basket(panel, config, rule) if rule else None
        if spread := spread_rule(self.spec):
            self.group = Spread(panel, config, spread)
        if self.group:
            self.fits = [
                {
                    "source": self.group.source,
                    "as_of": ts,
                    "warnings": [],
                    "symbols": self.names,
                    "idm": 1.0,
                    "observations": 1,
                    "fit_end": ts,
                }
                for ts in panel.index
            ]
            return
        self.fits = _fits(panel, config)
        self.forecasts = combine(panel, settings)
        self.sigma = ewma_vol(panel.close.where(panel.tradable), settings.get("vol_span", 36))
        if self.spec["entry"] or self.spec["exit"]:
            for s in self.names:
                self.filters[s] = _compute_indicators(panel.frame(s), self.spec).set_index("date")

    def _execute(self, i, date):
        book = self.book
        pending = book.state["pending"]
        opening = self.execution["fill"] == "next_open"
        prices = self.panel.open if opening else self.panel.close
        eligible = {}
        stale = False
        for s in self.names:
            price = prices[s].iat[i]
            if not (math.isfinite(price) and price > 0 and (opening or self.panel.tradable[s].iat[i])):
                stale |= bool(book.positions[s])
                continue
            book.marks[s] = float(price)
            if s in pending:
                intent = pending[s]
                if i <= intent["decision_bar"] or date <= intent["decision_date"]:
                    raise ValueError("A fill must follow its decision")
                eligible[s] = intent["target"] if self.config.active(s, date[:10]) else 0
        if self.group:
            reductions, increases, factor = self.group.executable(
                book, eligible, date, self.risk.max_leverage
            )
        else:
            reductions, increases, factor = book.batch(
                eligible, date, self.risk.max_leverage, freeze=stale or book.state["halted"]
            )
            reserved = {s: p["target"] - book.positions[s] for s, p in pending.items() if s not in eligible}
            if not book.approved("execution", date, reductions, increases, reserved=reserved):
                reductions, increases, factor = {}, {}, 0.0
        fills = []
        for orders in (reductions, increases):
            for s, delta in orders.items():
                fills.append(book.fill(s, delta, date, pending[s]))
        for s in eligible:
            del pending[s]
        return fills, factor

    def _exit(self, s, ts, forecast):
        book = self.book
        if book.state["halted"]:
            return "MAX_DD"
        if not self.config.active(s, ts.date().isoformat()):
            return "outside_membership"
        qty = book.positions[s]
        position = None
        if qty:
            entry = book.state["basis"][s]
            position = Position(entry["date"], entry["price"], abs(qty), "LONG" if qty > 0 else "SHORT")
            move = 100 * (book.marks[s] / entry["price"] - 1) * (1 if qty > 0 else -1)
            if self.risk.stop_loss_pct is not None and move <= -self.risk.stop_loss_pct:
                return "STOP_LOSS"
            if self.risk.take_profit_pct is not None and move >= self.risk.take_profit_pct:
                return "TAKE_PROFIT"
        if self.filters:
            flags = predicate_values(self.spec, self.filters[s].loc[ts], position)
            short = forecast < 0 or (not math.isfinite(forecast) and qty < 0)
            side = "short" if short else "long"
            if flags["COVER" if short else "SELL"] or (
                self.spec["entry"].get(side) and not flags["SHORT" if short else "BUY"]
            ):
                return "filter"

    def step(self, i):
        limits.remaining()
        book = self.book
        state = book.state
        if i != state["bar_index"]:
            raise ValueError("Unexpected portfolio clock")
        ts = self.panel.index[i]
        date = ts.isoformat()
        session = ts.weekday() < 5 and date[:10] not in self.config.holidays
        review = self.config.review(ts.date())
        fills, scale = self._execute(i, date) if session else ([], 1.0)
        valid = {s for s in self.names if session and self.panel.tradable[s].iat[i]}
        stale = any(book.positions[s] and s not in valid for s in self.names)
        for s in self.names:
            if s in valid:
                book.marks[s] = float(self.panel.close[s].iat[i])
            attr = state["attribution"][s]
            attr["pnl"] = attr["cash_flow"] + book.positions[s] * book.marks[s]
        equity = book.equity()
        state["peak"] = max(state["peak"], equity)
        dd = 100 * (1 - equity / state["peak"])
        if equity <= 0 or (self.risk.max_drawdown_pct is not None and dd >= self.risk.max_drawdown_pct):
            state["halted"] = True
            state["pending"].clear()
        capital = sizing_capital(self.execution["capital_mode"], self.config.initial_capital, equity)
        fit = self.fits[i]
        if self.group:
            details = self.group.decide(self, i, valid, capital, review)
            fit["weights"] = {s: d["weight"] for s, d in details.items()}
            point = self._record(i, review, equity, capital, dd, details, fills, scale, 1.0, None)
            if isinstance(self.group, Basket) and self.group.seasonal_signal:
                point["seasonal"] = self.group.seasonal_signal
            return point
        details, targets = {}, {}
        for s in self.names:
            old = book.positions[s]
            forecast = self.forecasts.combined[s].iat[i]
            reason = self._exit(s, ts, forecast) if s in valid else ("MAX_DD" if state["halted"] else None)
            detail = target_position(
                capital=capital,
                annual_target=self.risk.target_annual_vol,
                price=book.marks[s],
                sigma=self.sigma[s].iat[i],
                forecast=forecast,
                position=old,
                instrument_weight=fit["weights"][s],
                idm=fit["idm"],
                max_leverage=self.risk.max_leverage,
                force_flat=bool(reason),
                inertia=self.execution["inertia"],
                allow_short=self.risk.allow_short,
            )
            if not reason and (s not in valid or not review or s in state["pending"]):
                detail.update(
                    delta=0,
                    target=old,
                    reason="ineligible"
                    if s not in valid
                    else "awaiting_fill"
                    if s in state["pending"]
                    else "between_reviews",
                )
            elif reason:
                state["pending"].pop(s, None)
                detail["reason"] = reason
            details[s] = detail
        # Scale the entire unconstrained book, not just new buys. Otherwise a
        # fully invested allocator could never rotate into a lower-volatility name.
        desired = sum(abs(d.get("desired", 0)) * d["price"] for d in details.values())
        reserved = sum(
            abs(d["position"]) * d["price"]
            for d in details.values()
            if d["reason"] in ("blocked", "ineligible")
        )
        capacity = max(0.0, equity * self.risk.max_leverage - reserved)
        risk_scale = min(1.0, capacity / desired) if desired and review else 1.0
        for s, detail in details.items():
            if review and s in valid and s not in state["pending"] and "desired" in detail:
                requested = round_block(detail["desired"])
                target = round_block(detail["desired"] * risk_scale)
                old = detail["position"]
                delta = trade_delta(target, old, self.execution["inertia"])
                if abs(old) > detail["leverage_limit"]:
                    delta = target - old
                detail.update(requested=requested, target=target, delta=delta)
                if target != requested:
                    detail["reason"] = "risk_scaled" if delta else "inertia"
            else:
                detail["requested"] = detail["target"]
            if detail["delta"]:
                targets[s] = detail["target"]
        reductions, increases, decision_scale = book.batch(
            targets, date, self.risk.max_leverage, freeze=stale
        )
        for s in targets:
            detail = details[s]
            delta = reductions.get(s, 0) + increases.get(s, 0)
            if delta != detail["delta"]:
                detail["reason"] = "stale_mark" if stale else "cash_or_leverage"
            detail.update(delta=delta, target=book.positions[s] + delta)
            if delta:
                state["pending"][s] = {
                    "decision_date": date,
                    "decision_bar": i,
                    "target": detail["target"],
                    "reason": detail["reason"],
                    "product": self.execution["product"],
                }
        return self._record(
            i, review, equity, capital, dd, details, fills, scale, risk_scale * decision_scale, desired
        )

    def _record(self, i, review, equity, capital, dd, details, fills, scale, decision_scale, desired):
        book = self.book
        state = book.state
        state["bar_index"] = i + 1
        date = self.panel.index[i].isoformat()
        book.check_intents(date, details)
        if book.gate:
            for symbol, row in details.items():
                if row["reason"] == "STOP_LOSS":
                    book.gate.event("stop_hit", date, symbol=symbol)
        gross = sum(abs(qty) * book.marks[s] for s, qty in book.positions.items())
        planned = sum(abs(d["position"] + d["delta"]) * d["price"] for d in details.values())
        return json_safe(
            {
                "bar_index": i,
                "date": self.panel.index[i].isoformat(),
                "review": review,
                "positions": book.positions,
                "equity": equity,
                "capital": capital,
                "cash": state["cash"],
                "marks": book.marks,
                "gross_exposure": gross / equity if equity > 0 else None,
                "drawdown_pct": dd,
                "halted": state["halted"],
                "requested_risk": None if self.group else self.risk.target_annual_vol,
                "effective_target": self.risk.target_annual_vol * min(1.0, planned / desired)
                if desired
                else None
                if self.group
                else 0.0,
                "detail": details,
                "fit_date": self.fits[i]["as_of"],
                "fills": fills,
                "pending_intent": state["pending"],
                **book.risk_detail(date),
                "fill_scale": scale,
                "decision_scale": decision_scale,
                "attribution": state["attribution"],
            }
        )


def replay_for(panel, config, state=None):
    cls = IntradayReplay if gap_rule(config.spec) else PortfolioReplay
    return cls(panel, config, state)


@limits.bounded
def run_portfolio(panel, config):
    replay = replay_for(panel, config)
    history = [replay.step(i) for i in range(len(panel.index))]
    fills = [fill for point in history for fill in point["fills"]]
    if isinstance(replay, IntradayReplay):
        from ..analytics.costs_india import WARNING

        checks = {s: {"warnings": []} for s in panel.symbols}
        warnings = [
            WARNING,
            "Simulated MIS: later bar closes only, no guaranteed exit",
            *history[-1]["alerts"],
        ]
        if any(history[-1]["positions"].values()) and not history[-1]["alerts"]:
            warnings.append("Open MIS exposure at sample end; scheduled exit not observed")
        return PortfolioResult(
            history, fills, [f["trade"] for f in fills if f["trade"]], [], checks, warnings
        )
    fits = [fit for ts, fit in zip(panel.index, replay.fits) if ts == fit["as_of"]]
    warnings = list(dict.fromkeys(w for fit in fits for w in fit["warnings"]))
    if replay.book.ledger:
        from ..analytics.costs_india import WARNING

        warnings.append(WARNING)
    if config.preset == "asset_allocator" and not config.holidays:
        warnings.append("Weekday calendar only; supply known exchange holidays for shortened weeks")
    latest = next((point for point in reversed(history) if point["review"]), history[-1])
    if replay.group:
        warnings.append(replay.group.warning)
        if isinstance(replay.group, Basket) and replay.group.seasonal and not config.holidays:
            warnings.append("Weekdays only; supply known exchange holidays to identify month-end closes")
        checks = {s: {"warnings": []} for s in panel.symbols}
    else:
        checks = {s: check_target(d, config) for s, d in latest["detail"].items()}
    return PortfolioResult(
        history, fills, [f["trade"] for f in fills if f["trade"]], json_safe(fits), checks, warnings
    )
