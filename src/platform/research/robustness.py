"""Owner-scoped trial accounting and immutable market snapshots."""

import ast
import hashlib
import json
import math

import numpy as np
import pandas as pd
from sqlalchemy.exc import IntegrityError

from .. import limits
from ..db import ResearchHoldout, ResearchTrial
from ..dsl_strategy import _normalize_bool_expr
from ..optimize import _apply_param_overrides, expand_grid
from ..sizing import CadenceError
from ..web import json_safe
from .objectives import OBJECTIVES, score
from .walkforward import evaluate, validate_grid


def canonical(value):
    return json.dumps(json_safe(value), sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def family_hash(spec):
    """Group by rule structure, not display names, indicator aliases or tuning knobs."""
    types = {i["id"]: i["type"] for i in spec["indicators"]}

    def rule(expr):
        tree = ast.parse(_normalize_bool_expr(expr), mode="eval")
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and node.id in types:
                node.id = "indicator_" + types[node.id]
        return ast.dump(tree)

    structure = {side: {k: rule(v) for k, v in spec[side].items()
                        if k in ("long", "short") and v} for side in ("entry", "exit")}
    if "forecast" in spec:
        structure["forecast"] = sorted({r["type"] for r in spec["forecast"]["rules"]})
    return digest(structure)


def snapshot(df):
    frame = df[["open", "high", "low", "close"]].astype(float).copy()
    frame["volume"] = df.volume.astype(float) if "volume" in df else float("nan")
    dates = pd.DatetimeIndex(df.date)
    dates = dates.tz_localize("Asia/Kolkata") if dates.tz is None else dates.tz_convert("Asia/Kolkata")
    frame["date"] = dates.map(pd.Timestamp.isoformat)
    bars = json_safe(frame.to_dict("records"))
    return digest(bars), {"bars": bars, "tradable": df.tradable.tolist() if "tradable" in df else True}


def restore(lock):
    saved = json.loads(lock.snapshot_json)
    df = pd.DataFrame(saved["bars"])
    df["volume"] = df.volume.astype(float)
    df["date"] = pd.to_datetime(df.date, utc=True).dt.tz_convert("Asia/Kolkata")
    df["tradable"] = saved["tradable"]
    return df


def _first_reserved_bar(db, owner, families, saved):
    """Shortening a lookback must not reveal reserved observations."""
    rows = {bar["date"]: (i, bar) for i, bar in enumerate(saved["bars"])}
    cutoff = len(rows)
    locks = db.query(ResearchHoldout).filter_by(user_id=owner).filter(
        ResearchHoldout.family_hash.in_(families))
    for lock in locks.yield_per(10):
        limits.remaining()
        for bar in json.loads(lock.snapshot_json)["bars"][lock.cutoff:]:
            if bar["date"] in rows:
                i, candidate = rows[bar["date"]]
                if candidate == bar:
                    cutoff = min(cutoff, i)
                    break
    return cutoff


def lock_dataset(db, owner, spec, df):
    dataset, saved = snapshot(df)
    key = dict(user_id=owner, family_hash=family_hash(spec), dataset_id=dataset)
    query = db.query(ResearchHoldout).filter_by(**key)
    lock = query.first()
    if lock is None:
        if _first_reserved_bar(db, owner, [key["family_hash"]], saved) < len(df):
            raise ValueError("This history overlaps a reserved holdout; use its original data range")
        # A prior full-series preview is not a pristine blind test.
        seen = db.query(ResearchTrial.id).filter_by(
            user_id=owner, spec_hash=key["family_hash"], dataset_id=dataset, oos_used=True).first()
        lock = ResearchHoldout(**key, cutoff=len(df)*4//5, snapshot_json=canonical(saved),
                               state="contaminated" if seen else "locked")
        db.add(lock)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            lock = query.one()
    return lock


def _owner_reserved_cutoff(db, owner, saved):
    """Any owner lock can reserve bars, even when the caller omits a spec."""
    rows = {bar["date"]: (i, bar) for i, bar in enumerate(saved["bars"])}
    cutoff = len(rows)
    for lock in db.query(ResearchHoldout).filter_by(user_id=owner).yield_per(10):
        limits.remaining()
        for bar in json.loads(lock.snapshot_json)["bars"][lock.cutoff:]:
            if bar["date"] in rows:
                i, candidate = rows[bar["date"]]
                if candidate == bar:
                    cutoff = min(cutoff, i)
                    break
    return cutoff


def development(db, user, df, specs):
    """Apply an existing lock to matching backtests, charts and legacy searches."""
    if not user:
        return df, None
    dataset, saved = snapshot(df)
    families = [family_hash(spec) for spec in specs if spec]
    if families:
        lock = db.query(ResearchHoldout).filter_by(user_id=user.id, dataset_id=dataset).filter(
            ResearchHoldout.family_hash.in_(families)).first()
        cutoff = lock.cutoff if lock else _first_reserved_bar(db, user.id, families, saved)
    else:
        cutoff = _owner_reserved_cutoff(db, user.id, saved)
    if not cutoff:
        raise limits.InsufficientData("All requested bars are reserved for a holdout")
    if cutoff < len(df):
        return df.iloc[:cutoff].copy(), dataset
    return df, dataset


def add_trial(db, owner, family, dataset, kind, objective, row, *, exposed=False):
    db.add(ResearchTrial(user_id=owner, spec_hash=family, dataset_id=dataset,
                         kind=kind, objective=objective,
                         params_json=canonical({"fold": row.get("fold"), **row.get("params", {})}),
                         value=json_safe(row.get("objective_value")), error=row.get("error"),
                         oos_used=exposed))


def trial_summary(db, owner, family):
    count = db.query(ResearchTrial).filter_by(user_id=owner, spec_hash=family).count()
    return {"trial_count": count, "warnings": [
        "More than 20 family trials. This is a policy warning, not a significance correction."
    ] if count > 20 else []}


def neighborhood(matrix, selection):
    """Row-major tie breaks. Local smoothing includes the center; plateau excludes it."""
    if selection not in ("best", "smooth"):
        raise ValueError("Choose best or smooth selection")
    cells = {(i,j): value for i, row in enumerate(matrix) for j, value in enumerate(row)
             if value is not None and math.isfinite(value)}
    if not cells:
        raise limits.InsufficientData("No defined training scores")

    def around(key):
        i, j = key
        return [p for p in cells if abs(p[0]-i) <= 1 and abs(p[1]-j) <= 1]

    def local(key):
        return np.mean([cells[p] for p in around(key)])

    peak = max(cells, key=cells.get)
    adjacent = [cells[k] for k in around(peak) if k != peak]
    plateau = float(np.mean(adjacent)/cells[peak]) if adjacent and cells[peak] > 0 else None
    label = ("undefined" if plateau is None else "stable" if plateau >= .8
             else "spike" if plateau < .5 else "mixed")
    chosen = peak if selection == "best" else max(cells, key=local)
    return dict(peak=list(peak), selected=list(chosen), plateau=plateau, label=label,
                local_mean=float(local(chosen)), neighbors=[list(p) for p in around(chosen)])


def _direction(result):
    """Unit target at the decision close, not realized returns or dollar P&L."""
    targets = []
    for mark in result.equity_curve.itertuples():
        if mark.pending_intent:
            targets.append({"BUY": 1., "SHORT": -1., "SELL": 0., "COVER": 0.}[mark.pending_intent["action"]])
        else:
            targets.append(float(np.sign(mark.position_value)))
    return targets


def sensitivity_grid(frame, spec, grid, *, train_bars=None, selection="best", ensemble=False,
                     objective="net_sr", penalty=1., record=None, **execution):
    validate_grid(spec, grid)
    if not grid or len(grid) > 2 or type(ensemble) is not bool:
        raise ValueError("Use one or two parameter arrays and a boolean ensemble")
    if selection not in ("best", "smooth") or objective not in OBJECTIVES or not math.isfinite(penalty) or penalty < 0:
        raise ValueError("Invalid selection, objective or penalty")
    if any(not isinstance(axis, list) or not axis for axis in grid.values()):
        raise ValueError("Each axis must be a nonempty list")
    combos = expand_grid(grid)
    for axis in grid.values():
        if (any(type(x) not in (int, float) or not math.isfinite(x) for x in axis)
                or sorted(set(axis)) != axis):
            raise ValueError("Axis values must be finite, unique and increasing")
    n = len(frame)
    train = n*4//5 if train_bars is None else limits.bounded_int(train_bars, "train_bars", limits.MAX_PANEL_BARS)
    if train < 2 or train >= n:
        raise limits.InsufficientData("Reserve at least one development bar after training")
    limits.check_work(train*len(combos) + n*(min(len(combos), 9) if ensemble else 1))
    width = len(list(grid.values())[-1])
    values, candidates, errors = [], {}, []
    for idx, params in enumerate(combos):
        row = {"params": params, "objective_value": None}
        try:
            candidate = _apply_param_overrides(spec, params)
            result = evaluate(frame.iloc[:train], candidate, **execution)
            _, value = score(result, objective, penalty)
            if value is None or not math.isfinite(value):
                raise ValueError("Undefined training objective")
            row["objective_value"] = value
            candidates[divmod(idx, width)] = (candidate, params)
        except CadenceError:
            raise
        except (ValueError, TypeError, KeyError, ArithmeticError) as exc:
            row["error"] = str(exc)
            errors.append(row)
        if record:
            record(row)
        values.append(row["objective_value"])
    matrix = [values[i:i+width] for i in range(0, len(values), width)]
    stats = neighborhood(matrix, selection)
    chosen = stats["neighbors"] if ensemble else [stats["selected"]]
    members, series = [], []
    for index in chosen:
        candidate, params = candidates[tuple(index)]
        members.append(params)
        series.append(_direction(evaluate(frame, candidate, warmup=train, liquidate=False, **execution)))
    forecast = [{"date": str(date), "forecast": value}
                for date, value in zip(frame.date.iloc[train:], np.mean(series, axis=0))]
    return dict(axes=[{"key": k, "values": v} for k, v in grid.items()], matrix=matrix, **stats,
                selection=selection, selected_params=candidates[tuple(stats["selected"])][1],
                ensemble=ensemble, members=members, forecast=forecast, objective=objective,
                train_bars=train, errors=errors, candidates_tested=len(values),
                assumptions=["Training grid only; smoothing selects a single center.",
                             "Forecast is the mean of aligned unit directions, not averaged realized returns."])
