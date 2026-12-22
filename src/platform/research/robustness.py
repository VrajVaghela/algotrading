"""Owner-scoped trial accounting and immutable market snapshots."""

import ast
import hashlib
import json

import pandas as pd
from sqlalchemy.exc import IntegrityError

from .. import limits
from ..db import ResearchHoldout, ResearchTrial
from ..dsl_strategy import _normalize_bool_expr
from ..web import json_safe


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

    return digest({side: {k: rule(v) for k, v in spec[side].items()
                          if k in ("long", "short") and v} for side in ("entry", "exit")})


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
