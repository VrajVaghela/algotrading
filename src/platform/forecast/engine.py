"""Pure target calculation at a completed close. Nothing here places an order."""

import math
from numbers import Integral, Real

from ..sizing import DEFAULT_FORECAST_AVG_ABS, MAX_IDM, daily_cash_vol_target


def round_block(value):
    """Nearest whole block, including symmetric ties away from zero."""
    return int(math.copysign(math.floor(abs(value)+.5), value))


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
