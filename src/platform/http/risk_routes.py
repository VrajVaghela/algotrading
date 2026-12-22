"""Read-only capital scenarios. Never mutate strategies or submit orders."""

import numpy as np
from flask import Blueprint, g, jsonify, request

from .. import limits
from ..portfolio_risk.allocator import scenario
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
