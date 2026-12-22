"""Private journal, exports and readiness evidence."""
from flask import Blueprint, Response, g, jsonify, request

from ..db import JournalEntry
from ..journal import service, checklists
from .. import limits
from ..ops import reconcile
from ..web import auth_required, json_error, rate_limited

journal_bp = Blueprint("journal", __name__, url_prefix="/journal")


@journal_bp.before_request
def same_origin():
    if request.method not in ("GET", "HEAD") and request.origin and request.origin.rstrip("/") != request.host_url.rstrip("/"):
        return json_error("Cross-origin changes are not allowed", 403)


@journal_bp.after_request
def private(response):
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@journal_bp.errorhandler(ValueError)
def invalid(error):
    return json_error(error)


@journal_bp.route("", methods=["GET", "POST"])
@journal_bp.route("/<int:entry_id>", methods=["PUT", "DELETE"])
@auth_required
@rate_limited
def timeline(entry_id=None):
    uid, db = g.user.id, g.db
    if request.method in ("GET", "HEAD"):
        query = service.entries(db, uid, request.args.get("period"), request.args.get("kind"),
                                request.args.get("source"))
        offset = int(request.args.get("offset", 0))
        if not 0 <= offset <= 1000000:
            raise ValueError("Invalid offset")
        rows = query.offset(offset).limit(101).all()
        return jsonify(success=True, entries=[service.item(r) for r in rows[:100]], more=len(rows) > 100)
    row = None
    if entry_id is not None:
        row = db.query(JournalEntry).filter_by(user_id=uid, id=entry_id).with_for_update().first()
        if not row:
            return json_error("Entry unavailable", 404)
        if row.kind != "note":
            return json_error("Recorded events are immutable", 403)
        if request.method == "DELETE":
            db.delete(row)
            db.commit()
            return jsonify(success=True)
    return jsonify(success=True, entry=service.note(db, uid, request.get_json(silent=True), row))


@journal_bp.get("/report")
@auth_required
@rate_limited
def period_report():
    data = service.report(g.db, g.user.id, request.args.get("period"))
    fmt = request.args.get("format", "json")
    if fmt == "html":
        response = Response(service.html_report(data), mimetype="text/html")
        response.headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'"
    elif fmt == "json":
        response = jsonify(success=True, **data)
    else:
        raise ValueError("Choose html or json")
    response.headers["Content-Disposition"] = f'attachment; filename="journal-{data["period"]}.{fmt}"'
    return response


@journal_bp.post("/fit-questionnaire")
@auth_required
@rate_limited
def fit_questionnaire():
    data = request.get_json(silent=True)
    result = checklists.fit(data)
    row = JournalEntry(user_id=g.user.id, kind="checklist", ref_kind="fit", title="Strategy fit",
                       body=result["assumptions"], detail_json=service.encode(result))
    g.db.add(row)
    g.db.commit()
    return jsonify(success=True, **result)


@journal_bp.route("/go-live-checklist", methods=["GET", "POST"])
@auth_required
@rate_limited
@limits.bounded
def readiness():
    data = request.get_json(silent=True) if request.method == "POST" else request.args
    if not data or "session_id" not in data:
        return json_error("Provide a session ID")
    try:
        sid = data["session_id"] if request.method == "POST" else int(data["session_id"])
        row = reconcile.owned(g.db, g.user.id, sid)
    except LookupError:
        return json_error("Session unavailable", 404)
    if request.method == "POST":
        checklists.save_review(g.db, row, data)
    result = checklists.evaluate(g.db, g.user, row)
    return jsonify(success=True, **result)
