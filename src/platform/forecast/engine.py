"""Daily forecast sizing and shared simulation clock. No broker dependencies."""

from copy import deepcopy
from dataclasses import asdict
import math
from numbers import Integral, Real

import pandas as pd

from ...backtest_engine import Position, Trade
from ...strategy import Signal
from .. import limits
from ..data.panel import Panel
from ..dsl_strategy import DSLReplay, predicate_values
from ..marketdata.base import IST
from ..portfolio_risk.cppi import WARNING as CPPI_WARNING
from ..portfolio_risk.protection import Protection
from ..risk import RiskConfig
from ..sizing import DEFAULT_FORECAST_AVG_ABS, MAX_IDM, daily_cash_vol_target
from ..web import json_safe
from .combine import combine
from .vol import ewma_vol


def round_block(value):
    """Nearest whole block, including symmetric ties away from zero."""
    return int(math.copysign(math.floor(abs(value)+.5), value))


def basket_target(weights, prices, budget, *, long_only=False):
    """One gross budget for both sides. Never volatility-scale individual legs."""
    if (not _finite(budget) or budget < 0 or not weights or
            any(not _finite(prices.get(s)) or prices[s] <= 0 for s in weights) or
            not all(_finite(w) for w in weights.values()) or
            (min(weights.values()) < 0 if long_only else abs(math.fsum(weights.values())) > 1e-9)):
        raise ValueError("Expected valid basket weights, positive prices and a finite gross budget")
    gross = math.fsum(abs(w) for w in weights.values())
    if gross and not math.isclose(gross,1.):
        raise ValueError("Basket must be flat or have unit gross")
    targets = {s:round_block(w*budget/prices[s]) for s,w in weights.items()}
    residual = math.fsum(q*prices[s] for s,q in targets.items())
    tolerance = max((prices[s] for s,w in weights.items() if w),default=0.)
    accepted = not gross or (min(targets.values()) < 0 < max(targets.values())
                             and abs(residual) <= tolerance+1e-9)
    if long_only:
        accepted = not gross or any(targets.values())
    return {"accepted":accepted, "targets":targets, "residual":residual, "tolerance":tolerance}


def trade_delta(target, position, inertia=.10):
    if not 0 <= inertia < 1:
        raise ValueError("Inertia must be a fraction in [0,1)")
    delta = target-position
    return delta if abs(delta) > inertia*abs(target) else 0


def _finite(value):
    return isinstance(value, Real) and not isinstance(value, bool) and math.isfinite(value)


def target_position(*, capital, annual_target, price, sigma, forecast, position=0,
                    max_leverage=1., instrument_weight=1., idm=1., allow_short=False,
                    force_flat=False, inertia=.10, cash=None):
    """INR equity, annual fractional target, daily fractional σ, one share per block.

    `cash` is available incremental buying power before costs. Recheck fees and
    gaps against actual cash at execution; leverage and force-flat override inertia.
    """
    if (not isinstance(position, Integral) or isinstance(position, bool)
            or type(force_flat) is not bool or type(allow_short) is not bool):
        raise ValueError("Expected a whole position and boolean direction/flat controls")
    if (not all(_finite(v) for v in (capital, annual_target, max_leverage, instrument_weight, idm, inertia))
            or not 0 <= annual_target <= 1 or not 0 <= instrument_weight <= 1
            or not 1 <= idm <= MAX_IDM or max_leverage < 0 or not 0 <= inertia < 1
            or cash is not None and (not _finite(cash) or cash < 0)):
        raise ValueError("Invalid volatility, capital, leverage, weight, IDM, inertia or cash")
    detail = dict(capital=capital, annual_target=annual_target, price=price, sigma=sigma,
                  forecast=forecast, position=position, weight=instrument_weight, idm=idm,
                  max_leverage=max_leverage, inertia=inertia, cash=cash, allow_short=allow_short)
    if force_flat or capital <= 0 or (position < 0 and not allow_short):
        return dict(**detail, target=0, delta=-position, reason="forced_flat")
    if not all(_finite(v) for v in (price, sigma, forecast)) or price <= 0 or sigma <= 0:
        return dict(**detail, target=position, delta=0, reason="blocked")
    daily_cash = daily_cash_vol_target(capital, annual_target)
    icv = price*sigma
    scalar = daily_cash/icv
    subsystem = max(-20., min(20., forecast)) * scalar / DEFAULT_FORECAST_AVG_ABS
    desired = subsystem * instrument_weight * idm
    if not allow_short:
        desired = max(0., desired)
    bound = math.floor(capital * max_leverage / price)
    upper = bound if cash is None else min(bound, max(0, position) + math.floor(cash/price))
    target = max(-bound, min(upper, round_block(desired)))
    if abs(position) > bound:
        reason, delta = "leverage_limit", target-position
    else:
        delta = trade_delta(target, position, inertia)
        reason = ("flat" if target == 0 else "sign_flip" if target*position < 0
                  else "inertia" if not delta else "rebalance")
    return dict(**detail, daily_cash_vol=daily_cash, icv=icv, scalar=scalar, subsystem=subsystem,
                desired=desired, leverage_limit=bound, target=target, delta=delta, reason=reason)


def _daily_panel(frame, symbol):
    """The replay already has quality flags. Never reload, sort or drop a bar."""
    limits.bounded_int(len(frame), "daily bars", limits.MAX_PANEL_BARS)
    df = frame.copy()
    index = pd.DatetimeIndex(df.date)
    index = index.tz_localize(IST) if index.tz is None else index.tz_convert(IST)
    if index.hasnans or not index.is_monotonic_increasing or index.normalize().has_duplicates:
        raise ValueError("Expected ordered daily bars, one per session")
    df["date"] = index
    if "tradable" not in df:
        df["tradable"] = True
    def column(name):
        return pd.DataFrame({symbol:df[name].to_numpy()}, index=index)
    fields = {k:column(k) for k in ("open","high","low","close","volume")}
    return Panel([symbol], index, **fields, meta={symbol:{}}, available=fields["close"].notna(),
                 tradable=column("tradable").eq(True), _observed={symbol:df})


def signed_shares(position):
    if position is None:
        return 0
    return int(position.shares) * (1 if position.side == "LONG" else -1)


def sizing_capital(mode, initial, equity, net_flows=0.):
    """Track net deposits separately from trading gains; no client-supplied book overrides."""
    funded = initial + net_flows
    if mode == "compounding":
        return equity
    if mode == "loss_only":
        return min(funded, equity)
    if mode == "fixed":
        return funded
    raise ValueError("Unknown capital mode")


class TargetPositionEngine(DSLReplay):
    """Decision quantities are frozen; only the fill event can reduce them."""

    def __init__(self, engine, data, spec, state):
        if len(spec["universe"]["symbols"]) != 1:
            raise ValueError("Multi-symbol forecasts require a portfolio panel")
        super().__init__(engine, data, spec, state)
        self.symbol = spec["universe"]["symbols"][0]
        self.execution = spec["execution"]
        if not (0 <= engine.slippage < 1 - engine.half_spread):
            raise ValueError("Invalid spread or slippage")
        self.risk = RiskConfig.from_spec(spec)
        panel = _daily_panel(data, self.symbol)
        self.forecasts = combine(panel, spec["forecast"])
        self.sigma = ewma_vol(panel.close.where(panel.tradable), spec["forecast"].get("vol_span",36))
        self.warnings.extend(b.warning for b in self.forecasts.rules.values() if b.warning)
        self.detail = None
        self.protection = None
        if "protection" in spec:
            self.protection = Protection(spec["protection"], state.get("engine_state", {}).get("protection"))
            if self.protection.cppi is not None:
                self.warnings.append(CPPI_WARNING)
            if self.protection.x:
                self.warnings.append("Trailing stops trigger at the close and can gap before execution.")

    def _capital(self, price):
        equity = self.engine._calculate_equity(price)
        return sizing_capital(self.execution["capital_mode"], self.engine.initial_capital, equity)

    def _decide(self, row, risk_reason, closed):
        book = self.engine
        i = book._bar_iloc
        forecast = self.forecasts.combined[self.symbol].iat[i]
        position = signed_shares(book.position)
        side = "short" if forecast < 0 or (not _finite(forecast) and position < 0) else "long"
        entry, exit_ = ("SHORT", "COVER") if side == "short" else ("BUY", "SELL")
        predicates = predicate_values(self.spec, row, book.position)
        filtered = predicates[exit_] or (bool(self.spec["entry"].get(side)) and not predicates[entry])
        reason = risk_reason or ("halted" if book.halted else "filter" if filtered else None)
        price = float(row["close"])
        equity = book._calculate_equity(price)
        self.detail = target_position(
            price=price, position=position, sigma=self.sigma[self.symbol].iat[i], forecast=forecast,
            annual_target=self.risk.target_annual_vol, capital=self._capital(price),
            max_leverage=self.risk.max_leverage, allow_short=self.shorts,
            force_flat=bool(reason) or equity <= 0, inertia=self.execution["inertia"], cash=max(0.,book.cash),
        )
        # Fixed risk budgets do not exempt an account from actual equity limits.
        bound = max(0, math.floor(equity * self.risk.max_leverage / price))
        if abs(self.detail["target"]) > bound or abs(position) > bound:
            target = max(-bound, min(bound, self.detail["target"]))
            delta = (target-position if abs(position) > bound else
                     trade_delta(target, position, self.execution["inertia"]))
            self.detail.update(target=target, delta=delta, reason="leverage_limit")
        if self.protection:
            self.protection.constrain(self.detail, row, book.peak_equity, equity)
        if reason:
            self.detail["reason"] = reason
        delta = self.detail["delta"]
        if delta > 0:
            return "BUY" if position >= 0 else "COVER"
        if delta < 0:
            return "SELL" if position > 0 else "SHORT"

    def _intent(self, action, date, price, i, reason):
        extra = {}
        if self.protection:
            if self.protection.vix:
                extra["vix_status"] = self.protection.state["vix"]["status"]
            if self.protection.x and (action in ("BUY", "SHORT") or
                                      self.detail["position"] * self.detail["target"] < 0):
                extra["entry_sigma"] = float(self.detail["sigma"]) * price
        return dict(action=action, decision_date=str(date), decision_price=price, decision_bar=i,
                    target=self.detail["target"], quantity=abs(self.detail["delta"]),
                    product=self.execution["product"], reason=self.detail["reason"], **extra)

    def _fill(self, intent, action, qty, price, date, i):
        book = self.engine
        buy = action in ("BUY", "COVER")
        side = "BUY" if buy else "SELL"
        fill = price * (1 + (1 if buy else -1)*book._fill_impact())
        old = book.position
        entering = action in ("BUY","SHORT")
        if entering:
            if book.halted or (not buy and not self.shorts):
                return
            if self.protection and not self.protection.permits(date, intent, self.timing == "next_open"):
                self.warnings.append("VIX publication or freshness blocked a queued increase")
                return
            equity = book._calculate_equity(price)
            # Check collateral and exposure including fees and the opening gap.
            def fits(n):
                cost = (sum(deepcopy(book.cost_ledger).charge(side,fill,n,date,intent["decision_date"]).values())
                        if book.cost_ledger else n*fill*book.commission)
                net = equity - cost - n*abs(fill-price)
                gross = (abs(signed_shares(old))+n)*price
                budget = max(0.,net)*self.risk.max_leverage
                if self.protection and self.protection.cppi is not None:
                    budget = self.protection.budget(net, book.peak_equity, self.risk.max_leverage)["exposure"]
                return (gross <= budget
                        and (not buy or n*fill+cost <= book.cash))
            low, high = 0, qty
            while low < high:
                mid = (low+high+1)//2
                if fits(mid):
                    low = mid
                else:
                    high = mid-1
            qty = low
            if not qty:
                self.warnings.append("Queued increase blocked by execution cash or leverage")
                return
        costs = (book.cost_ledger.charge(side, fill, qty, date, intent["decision_date"])
                 if book.cost_ledger else {"commission":qty*fill*book.commission})
        book.cash += (-1 if buy else 1)*qty*fill - sum(costs.values())
        if entering:
            if old:
                old.entry_price = (old.entry_price*old.shares+fill*qty)/(old.shares+qty)
                old.shares += qty
            else:
                book.position = Position(date, fill, qty, "LONG" if buy else "SHORT")
                if self.protection and self.protection.x:
                    self.protection.state = {"entry":dict(sigma=intent["entry_sigma"],
                        close_date=str(date) if self.timing == "next_close" else None)}
        else:
            book.trades.append(Trade(old.entry_date, old.entry_price, date, fill, qty, old.side))
            old.shares -= qty
            if not old.shares:
                book.position = None
                if self.protection:
                    self.protection.state = {}
        costs.update(slippage=price*qty*book.slippage, half_spread=price*qty*book.half_spread)
        pos = book.position
        self.fills.append({
            **intent, "action":action, "quantity":qty, "date":str(date), "bar_index":i,
            "price":fill, "close":price, "signal":Signal[action].value, "timing":self.timing,
            "cash":book.cash, "equity":book._calculate_equity(price), "costs":costs,
            "position":{**asdict(pos), "entry_date":str(pos.entry_date)} if pos else None,
        })

    def _execute(self, date, price, i):
        intent = self.pending
        if pd.Timestamp(date) <= pd.Timestamp(intent["decision_date"]) or not _finite(price) or price <= 0:
            raise ValueError("Expected a later valid execution event")
        self.pending = None
        current = signed_shares(self.engine.position)
        target = intent.get("target", 0)  # scheduled fold liquidation
        # A reversal must close the old side before checking collateral for the new side.
        if current and (current*target <= 0 or abs(target) < abs(current)):
            close = abs(current) if current*target <= 0 else abs(current-target)
            self._fill(intent, "SELL" if current > 0 else "COVER", close, price, date, i)
        remaining = target - signed_shares(self.engine.position)
        if remaining:
            self._fill(intent, "BUY" if remaining > 0 else "SHORT", abs(remaining), price, date, i)
        return current != 0 and current*target <= 0

    def step(self, i):
        limits.remaining()
        self.detail = None
        point = super().step(i)
        shares = signed_shares(self.engine.position)
        detail = self.detail or dict(reason="ineligible", target=shares, delta=0,
                                     capital=self._capital(point["close"]), forecast=None)
        detail.update(inputs=self.forecasts.detail(self.symbol,i), capital_mode=self.execution["capital_mode"])
        point.update(detail=json_safe(detail), shares=shares)
        return point
