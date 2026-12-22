"""Owner diary. Transactional source events use a unique identity across retries."""
from collections import Counter
from datetime import datetime, timedelta, timezone
from html import escape
import json
import re

import pandas as pd
from sqlalchemy import event
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from ..analytics.tearsheet import summary
from ..db import (JournalEntry, OrderAudit, RiskEvent, StrategyRecord, ResearchRun,
                  ResearchHoldout, OpsTicket, PaperSession, Portfolio, OpsRun, OpsTarget)
from ..research.robustness import digest
from ..web import json_safe

IST = timezone(timedelta(hours=5, minutes=30))


def encode(value):
    return json.dumps(json_safe(value), ensure_ascii=False, allow_nan=False)


def record(conn, uid, source, ref, title, detail, *, key=None, tags=(), body=""):
    """Use the source transaction. Ignore only the same owner's identical event key."""
    insert = sqlite_insert if conn.dialect.name == "sqlite" else pg_insert
    stmt = insert(JournalEntry.__table__).values(
        user_id=uid, kind="auto", ref_kind=source, ref_id=ref, title=title[:160],
        source_key=key or f"{source}:{ref}", tags_json=encode(tags),
        detail_json=encode(detail), body=body)
    conn.execute(stmt.on_conflict_do_nothing(index_elements=["user_id", "source_key"]))


@event.listens_for(StrategyRecord, "after_insert")
@event.listens_for(StrategyRecord, "after_update")
@event.listens_for(Portfolio, "after_insert")
@event.listens_for(Portfolio, "after_update")
def _spec(mapper, conn, row):
    kind = "portfolio" if isinstance(row, Portfolio) else "strategy"
    version = digest(json.loads(row.spec_json))
    removed = bool(getattr(row, "deleted_at", None))
    record(conn, row.user_id, kind, row.id, f"{'Archived' if removed else 'Saved'} {row.name}",
           {"spec_hash": version, "archived": removed},
           key=f"{kind}:{row.id}:{version}:{removed}")


@event.listens_for(PaperSession, "after_insert")
def _session(mapper, conn, row):
    meta = row.meta()
    record(conn, row.user_id, "session", row.id, f"Started {row.strategy_name}",
           {"mode": meta.get("execution_mode"), "spec_hash": digest(json.loads(row.spec_json)),
            "session_id": row.id, "capital": row.initial_capital, "source": meta.get("resolved_source")})


@event.listens_for(ResearchHoldout, "after_insert")
def _lock(mapper, conn, row):
    record(conn, row.user_id, "holdout_lock", row.id, "Reserved holdout",
           {"dataset": row.dataset_id, "family": row.family_hash, "cutoff": row.cutoff})


@event.listens_for(ResearchRun, "after_insert")
def _research(mapper, conn, row):
    params, result = json.loads(row.params_json), json.loads(row.result_json)
    from .checklists import bind_account
    broker, account = bind_account(row.user_id, "auto")
    data = {"spec_hash": row.spec_hash, "account": account, "broker": broker}
    tags = []
    if row.kind == "holdout":
        data.update(holdout_id=params.get("holdout_id"), state=result.get("state"),
                    metrics=result.get("metrics"), reason=params.get("reason"))
        if params.get("rerun"):
            tags.append("override")
    elif row.kind == "tearsheet":
        data.update(session_id=params.get("paper_session_id"), benchmark=result.get("benchmark"),
                    risk=result.get("risk"), warnings=result.get("warnings"), monthly=result.get("monthly"))
    elif row.kind == "significance":
        data["gaussian"] = result.get("gaussian")
    record(conn, row.user_id, row.kind, row.id, f"Saved {row.kind} research", data, tags=tags)


@event.listens_for(OrderAudit, "after_insert")
def _order(mapper, conn, row):
    data = {"session_id": row.session_id, "mode": row.mode, "intent": row.intent_id,
            "symbol": row.symbol, "side": row.side, "requested": row.qty,
            "filled_delta": row.filled_delta, "price": row.fill_price, "status": row.status,
            "decision": {k: v for k, v in json.loads(row.detail_json).items() if k != "observations"}}
    record(conn, row.user_id, "order", row.id, f"{row.mode} · {row.symbol} · {row.side} · {row.status}", data)


@event.listens_for(RiskEvent, "after_insert")
def _risk(mapper, conn, row):
    data = json.loads(row.detail_json)
    tags = ["emergency"] if row.kind == "kill_switch" else []
    if data.get("follow_up"):
        tags.append("follow-up")
    record(conn, row.user_id, "risk", row.id, f"Risk · {row.kind}", data, tags=tags)


@event.listens_for(OpsRun, "after_update")
def _daily(mapper, conn, row):
    if not row.finished_at:
        return
    session = conn.scalar(OpsTarget.__table__.select().with_only_columns(OpsTarget.session_id)
                          .where(OpsTarget.id == row.target_id, OpsTarget.user_id == row.user_id))
    data = {"session_id": session, "day": row.session_date, "status": row.status,
            "steps": json.loads(row.steps_json), "result": json.loads(row.detail_json)}
    record(conn, row.user_id, "daily", row.id, f"{row.phase} · {row.session_date} · {row.status}", data)


@event.listens_for(OpsTicket, "after_insert")
@event.listens_for(OpsTicket, "after_update")
def _ticket(mapper, conn, row):
    ticket(conn, row.user_id, row.run_id, row.status, json.loads(row.intent_json))


def ticket(conn, uid, run_id, status, intent):
    record(conn, uid, "ticket", run_id, f"Ticket {run_id} · {status}",
           {"status": status, "intent": {k: v for k, v in intent.items() if k != "observations"}}, key=f"ticket:{run_id}:{status}")


def checkpoint(db, session, values):
    """Record immutable marks only after the lease comparison succeeded."""
    if "equity_json" not in values:
        return
    points = json.loads(values["equity_json"])
    if not points:
        return
    last = points[-1]
    meta = session.meta()
    spec_hash = digest(json.loads(session.spec_json))
    day = str(last["date"])[:10]
    detail = {"session_id": session.id, "spec_hash": spec_hash, "date": day,
              "equity": last["equity"], "capital": session.initial_capital,
              "mode": meta.get("execution_mode"), "source": meta.get("resolved_source"),
              "signal": last.get("signal"), "decision": last.get("detail"),
              "intent": last.get("pending_intent"), "close": last.get("close"),
              "account": meta.get("evidence_account"), "bar_index": last.get("bar_index")}
    record(db.connection(), session.user_id, "checkpoint", session.id, f"Session {session.id} · {day}",
           detail, key=f"mark:{session.id}:{last['date']}:{last.get('bar_index')}")


def period_bounds(period):
    match = re.fullmatch(r"(\d{4})-(0[1-9]|1[0-2]|Q[1-4])", period or "")
    if not match or not 1900 <= int(match[1]) <= 9998:
        raise ValueError("Use YYYY-MM or YYYY-Q1 through YYYY-Q4")
    q = match[2].startswith("Q")
    month = 3 * int(match[2][-1]) - 2 if q else int(match[2])
    start = datetime(int(match[1]), month, 1, tzinfo=IST)
    end = (start.replace(day=28) + timedelta(days=68 if q else 4)).replace(day=1)
    return tuple(x.astimezone(timezone.utc).replace(tzinfo=None) for x in (start, end))


def item(row):
    return {"id": row.id, "kind": row.kind, "source": row.ref_kind, "ref_id": row.ref_id,
            "title": row.title, "body": row.body, "tags": json.loads(row.tags_json),
            "detail": json.loads(row.detail_json), "created_at": row.created_at.isoformat() + "Z"}


def entries(db, uid, period=None, kind=None, source=None):
    query = db.query(JournalEntry).filter_by(user_id=uid)
    if period:
        start, end = period_bounds(period)
        query = query.filter(JournalEntry.created_at >= start, JournalEntry.created_at < end)
    if kind:
        query = query.filter_by(kind=kind)
    if source:
        query = query.filter_by(ref_kind=source)
    return query.order_by(JournalEntry.created_at.desc(), JournalEntry.id.desc())


def note(db, uid, data, row=None):
    if not isinstance(data, dict) or set(data) - {"title", "body", "tags"}:
        raise ValueError("Only title, body and tags may be edited")
    if row is None:
        row = JournalEntry(user_id=uid, kind="note", ref_kind="note", tags_json="[]")
    title, body = data.get("title", row.title or "Note"), data.get("body", row.body)
    tags = data.get("tags", json.loads(row.tags_json))
    if not isinstance(title, str) or not title.strip() or len(title) > 160:
        raise ValueError("Use a title up to 160 characters")
    if not isinstance(body, str) or not body.strip() or len(body) > 8000:
        raise ValueError("Write a note up to 8000 characters")
    if not isinstance(tags, list) or len(tags) > 12 or any(
            not isinstance(t, str) or not 0 < len(t.strip()) <= 40 for t in tags):
        raise ValueError("Use up to 12 tags of 1–40 characters")
    row.title, row.body, row.tags_json = title.strip(), body.strip(), encode(tags)
    db.add(row)
    db.commit()
    return item(row)


def period_performance(db, uid, start, rows):
    """One closing mark per session and IST day. Never read a later mutable book."""
    sessions = {}
    for entry in rows:
        if entry["source"] != "checkpoint":
            continue
        point = entry["detail"]
        date = datetime.fromisoformat(entry["created_at"]).astimezone(IST).date().isoformat()
        if point["date"] == date and point["source"] == "live":
            sessions.setdefault(point["session_id"], {}).setdefault(date, point["equity"])
    result = []
    for sid, marks in sessions.items():
        prior = db.query(JournalEntry).filter_by(user_id=uid, ref_kind="checkpoint", ref_id=sid).filter(
            JournalEntry.created_at < start).order_by(JournalEntry.created_at.desc(), JournalEntry.id.desc()).first()
        frame = pd.DataFrame(sorted(marks.items()), columns=["date", "equity"])
        base = json.loads(prior.detail_json)["equity"] if prior else frame.equity.iat[0]
        if base <= 0 or (frame.equity.iloc[:-1] <= 0).any():
            result.append({"session_id": sid, "warning": "Capital exhausted"})
            continue
        if not prior:
            frame = frame.iloc[1:]
        result.append({"session_id": sid, "opening_equity": base, "observations": len(frame),
                       "basis": "Last prior mark or first observed close; assumed annual cash rate 5%",
                       "return": frame.equity.iat[-1] / base - 1 if len(frame) else None,
                       "risk": summary(frame, base) if len(frame) else None})
    return json_safe(result)


def report(db, uid, period):
    start, _ = period_bounds(period)
    rows = [item(r) for r in entries(db, uid, period).limit(10001)]
    if len(rows) > 10000:
        raise ValueError("Choose a shorter reporting period")
    sheets = [r for r in rows if r["source"] == "tearsheet"]
    return {"period": period, "timezone": "Asia/Kolkata",
            "basis": "Events recorded in this period. Saved tearsheets cover their own simulation dates.",
            "counts": dict(Counter(r["source"] for r in rows)),
            "forward": period_performance(db, uid, start, rows),
            "performance": [dict(run_id=r["ref_id"], **r["detail"]) for r in sheets],
            "highlights": [r["id"] for r in rows if "highlight" in r["tags"]],
            "overrides": [r["id"] for r in rows if {"override", "emergency"}.intersection(r["tags"])],
            "entries": rows}


def html_report(data):
    sections = []
    for r in data["entries"]:
        sections.append(f'<article><h3>#{r["id"]} {escape(r["title"])}</h3>'
                        f'<small>{escape(r["created_at"])} · {escape(", ".join(r["tags"]))}</small>'
                        f'<p>{escape(r["body"])}</p><pre>{escape(json.dumps(r["detail"], ensure_ascii=False, indent=2))}</pre></article>')
    return ('<!doctype html><meta charset="utf-8"><title>Trading diary</title>'
            '<style>body{font:16px system-ui;max-width:900px;margin:auto}article{border-top:1px solid #ccc}'
            'pre,p{white-space:pre-wrap;overflow-wrap:anywhere}</style>'
            f'<h1>Trading diary · {escape(data["period"])}</h1><p>{escape(data["basis"])}</p>'
            f'<h2>Forward performance</h2><pre>{escape(json.dumps(data["forward"], indent=2))}</pre>'
            f'<h2>Recorded events</h2><pre>{escape(encode(data["counts"]))}</pre>'
            f'<p>Highlights {data["highlights"]} · Overrides and stops {data["overrides"]}</p>'  + ''.join(sections))
