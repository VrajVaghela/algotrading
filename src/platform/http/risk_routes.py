"""Read-only capital scenarios. Never mutate strategies or submit orders."""

import json

import numpy as np
from flask import Blueprint, g, jsonify, request

from .. import limits
from ..db import ResearchRun
from ..portfolio_risk.advisor import advice
from ..portfolio_risk.allocator import scenario
from ..portfolio_risk.cppi import preview
from ..web import json_error, optional_auth, rate_limited
from .analytics_routes import save_research

risk_bp = Blueprint("risk", __name__, url_prefix="/risk")


@risk_bp.post("/kelly", defaults={"kind": "kelly"})
@risk_bp.post("/allocate", defaults={"kind": "allocate"})
@risk_bp.post("/leverage", defaults={"kind": "leverage"})
@optional_auth
@rate_limited
@limits.bounded
def risk_scenario(kind):
    data = request.get_json()
    if not isinstance(data, dict):
        return json_error("Expected a risk scenario object")
    try:
        with np.errstate(over="raise", divide="raise", invalid="raise"):
            report = scenario(kind, data)
        if g.user:
            limits.remaining()
            params = data.copy()
            if "returns" in params:
                params["train_bars"] = report["train_bars"]
                params["returns"] = params["returns"][: report["train_bars"]]
            report["run_id"] = save_research(kind, params, params, report)
        return jsonify(success=True, **report)
    except (ValueError, TypeError, ArithmeticError, np.linalg.LinAlgError) as exc:
        return json_error(exc)


@risk_bp.post("/vol-target-advice", defaults={"kind": "vol_target"})
@risk_bp.post("/cppi-preview", defaults={"kind": "cppi"})
@optional_auth
@rate_limited
@limits.bounded
def protection_scenario(kind):
    data = request.get_json()
    if not isinstance(data, dict):
        return json_error("Expected an object")
    try:
        if kind == "cppi":
            report = preview(**data)
        else:
            params = data.copy()
            if "significance_id" in params:
                if not g.user:
                    return json_error("Authentication required", 401)
                if "expected_sr" in params:
                    return json_error("Use an explicit Sharpe or a saved significance report")
                key = params.pop("significance_id")
                if type(key) is not int or not 0 < key < 2**63:
                    return json_error("Invalid report ID")
                run = (
                    g.db.query(ResearchRun)
                    .filter_by(id=key, user_id=g.user.id, kind="significance")
                    .first()
                )
                if not run:
                    return json_error("Significance report not found", 404)
                method = params.pop("shrinkage", "single_is")
                source = json.loads(run.result_json)["shrinkage"].get(method)
                if not source:
                    return json_error("Unknown Table 14 shrinkage method")
                report = advice(expected_sr=source["annual_sr"], **params)
                report["adjustments"].insert(
                    0, f"Table 14: {method} × {source['factor']} applied to net Sharpe."
                )
            else:
                report = advice(**params)
        if g.user:
            report["run_id"] = save_research(kind, data, data, report)
        return jsonify(success=True, **report)
    except (ValueError, TypeError, ArithmeticError) as exc:
        return json_error(exc)
