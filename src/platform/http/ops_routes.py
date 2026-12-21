"""Authorization and redacted errors for owner-only operations."""

from flask import Blueprint, g, jsonify, request
from requests import RequestException

from .. import limits
from ..broker.base import BrokerError
from ..broker.factory import user_authorized_for_live
from ..ops import divergence, reconcile
from ..paper import StepLeaseLost
from ..web import auth_required, json_error, rate_limited

ops_bp = Blueprint("ops", __name__, url_prefix="/ops")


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
            if request.origin and request.origin.rstrip("/") != request.host_url.rstrip("/"):
                return json_error("Cross-origin changes are not allowed", 403)
            data = request.get_json()
            fields = {"session_id", "confirm_cancel"} if order_id else {"session_id"}
            if not isinstance(data, dict) or set(data) != fields:
                return json_error("Expected session ID and explicit confirmation for cancellation")
            session_id = data["session_id"]
        row = reconcile.owned(g.db, g.user.id, session_id)
        if request.method == "GET":
            result = divergence.report(g.db, row)
        elif (order_id or row.meta().get("execution_mode") == "live") and not user_authorized_for_live(
            g.user
        ):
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
