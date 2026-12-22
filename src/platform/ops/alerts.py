"""In-app alerts commit with the source transition. Optional hooks carry no account data."""

import os

import requests

from .. import limits
from ..db import OpsAlert


def emit(db, run, message, severity="info"):
    db.add(
        OpsAlert(
            user_id=run.user_id,
            event_key=f"daily:{run.id}",
            severity=severity,
            message=f"Run {run.id} · {run.session_date}: {message}",
        )
    )


def notify(status):
    url = os.getenv("OPS_WEBHOOK_URL", "")
    if url.startswith("https://"):
        try:
            requests.post(
                url,
                json={"event": "daily_plan", "status": status},
                allow_redirects=False,
                timeout=min(2, limits.remaining()),
            )
        except (requests.RequestException, limits.ProviderUnavailable):
            pass  # Best effort only. The inbox is authoritative.


def inbox(db, uid, data=None):
    query = db.query(OpsAlert).filter_by(user_id=uid)
    if data is not None:
        if (
            not isinstance(data, dict)
            or set(data) != {"alert_id"}
            or type(data["alert_id"]) is not int
            or not 0 < data["alert_id"] < 2**63
        ):
            raise ValueError("Expected alert ID")
        if not query.filter_by(id=data["alert_id"]).update({"acknowledged": True}):
            raise LookupError
        db.commit()
    return [
        {
            "id": a.id,
            "severity": a.severity,
            "message": a.message,
            "acknowledged": a.acknowledged,
        }
        for a in query.order_by(OpsAlert.id.desc()).limit(100)
    ]
