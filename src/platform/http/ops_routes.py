"""Authorization and redacted errors for owner-only operations."""

import hmac
import os

from flask import Blueprint, g, jsonify, request
from requests import RequestException

from .. import limits
from ..broker.base import BrokerError
from ..broker.factory import user_authorized_for_live
from ..db import require_session_storage
from ..ops import alerts, daily, divergence, execute, reconcile
from ..paper import StepLeaseLost
from ..web import auth_required, json_error, rate_limited, with_db

ops_bp = Blueprint("ops", __name__, url_prefix="/ops")


@ops_bp.after_request
def no_cache(response):
    response.headers["Cache-Control"] = "private, no-store"
    return response


def cron_authorized():
    secret = os.getenv("CRON_SECRET", "")
    return bool(secret.strip()) and hmac.compare_digest(
        request.headers.get("Authorization", "").encode(), f"Bearer {secret}".encode()
    )


@ops_bp.get("/cron/daily")
@ops_bp.get("/cron/execute")
@with_db
def daily_cron():
    if request.method != "GET" or not cron_authorized():
        return json_error("Unauthorized", 401)
    require_session_storage(g.db, live=True)
    if request.path.endswith("/execute"):
        return jsonify(success=True, **execute.scheduled(g.db))
    return jsonify(success=True, **daily.scheduled(g.db))


@ops_bp.get("/runs")
@ops_bp.get("/runs/<int:run_id>")
@ops_bp.post("/daily-run")
@ops_bp.route("/alerts", methods=["GET", "POST"])
@ops_bp.post("/tickets/<int:run_id>/approve", defaults={"approve": True})
@ops_bp.post("/tickets/<int:run_id>/reject", defaults={"approve": False})
@ops_bp.post("/tickets/<int:run_id>/execute", defaults={"approve": None})
@ops_bp.post("/arm")
@auth_required
@rate_limited
def plans(run_id=None, approve=None):
    db, uid = g.db, g.user.id
    try:
        data = None
        if request.method == "POST":
            if request.origin and request.origin.rstrip("/") != request.host_url.rstrip(
                "/"
            ):
                return json_error("Cross-origin changes are not allowed", 403)
            data = request.get_json(silent=True)
            if not isinstance(data, dict):
                return json_error("Expected JSON object")
        if request.path.endswith("/alerts"):
            return jsonify(success=True, alerts=alerts.inbox(db, uid, data))
        if request.path.endswith("/arm"):
            return jsonify(success=True, **execute.arm(db, g.user, data))
        if run_id is not None:
            if request.path.endswith("/execute"):
                return jsonify(success=True, **execute.execute(db, g.user, run_id, data))
            if data:
                return json_error("Ticket terms are immutable")
            run = (
                daily.describe(db, uid, run_id)
                if approve is None
                else daily.decide(db, uid, run_id, approve)
            )
            return jsonify(success=True, run=run)
        if data is None:
            return jsonify(success=True, **daily.history(db, uid))
        return jsonify(success=True, **daily.run(db, g.user, data))
    except LookupError:
        return json_error("Record unavailable", 404)
    except (BrokerError, RequestException, TimeoutError, limits.ProviderUnavailable):
        return json_error("Account unavailable; reconcile before trading", 503)
    except StepLeaseLost:
        return json_error("Session is busy; reconcile again", 409)
    except ValueError as exc:
        return json_error(exc)


@ops_bp.get("/health")
@ops_bp.get("/divergence/<int:session_id>")
@ops_bp.post("/reconcile")
@ops_bp.post("/orders/<order_id>/cancel")
@auth_required
@rate_limited
def operations(session_id=None, order_id=None):
    try:
        if request.method == "GET" and session_id is None:
            return jsonify(success=True, **reconcile.health(g.user))
        if request.method == "POST":
            if request.origin and request.origin.rstrip("/") != request.host_url.rstrip(
                "/"
            ):
                return json_error("Cross-origin changes are not allowed", 403)
            data = request.get_json()
            fields = {"session_id", "confirm_cancel"} if order_id else {"session_id"}
            if not isinstance(data, dict) or set(data) != fields:
                return json_error(
                    "Expected session ID and explicit confirmation for cancellation"
                )
            session_id = data["session_id"]
        row = reconcile.owned(g.db, g.user.id, session_id)
        if request.method == "GET":
            result = divergence.report(g.db, row)
        elif (
            order_id or row.meta().get("execution_mode") == "live"
        ) and not user_authorized_for_live(g.user):
            return json_error("Broker authorization required", 403)
        elif order_id:
            if data["confirm_cancel"] is not True:
                return json_error("Confirm cancellation explicitly")
            result = reconcile.cancel(g.db, g.user, row, order_id)
        else:
            result = reconcile.reconcile(g.db, g.user, row)
        return jsonify(success=True, **result)
    except (BrokerError, RequestException, TimeoutError, limits.ProviderUnavailable):
        return json_error("Account unavailable; reconcile before trading", 503)
    except StepLeaseLost:
        return json_error("Session is busy; reconcile again", 409)
    except LookupError:
        return json_error("Session unavailable", 404)
    except (ValueError, limits.LimitExceeded, limits.InsufficientData) as exc:
        return json_error(exc)
