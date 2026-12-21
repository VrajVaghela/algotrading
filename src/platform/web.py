"""Shared HTTP boundary for platform blueprints."""

from functools import wraps
import math

from flask import g, jsonify, request
from flask.json.provider import DefaultJSONProvider
import numpy as np
import pandas as pd

from .auth import get_bearer_user
from .db import get_session, require_session_storage
from .rate_limit import BACKTEST_LIMITER, client_key


def json_safe(value):
    if isinstance(value, dict):
        return {k: json_safe(v) for k, v in value.items()}
    if isinstance(value, (tuple, list, np.ndarray)):
        return [json_safe(v) for v in value]
    if value is pd.NA or value is pd.NaT:
        return None
    if isinstance(value, (float, np.floating)):
        return float(value) if math.isfinite(value) else None
    if isinstance(value, np.generic):
        return value.item()
    if isinstance(value, pd.Timestamp):
        return value.isoformat()
    return value


class SafeJSONProvider(DefaultJSONProvider):
    def dumps(self, obj, **kwargs):
        return super().dumps(json_safe(obj), **kwargs)


def json_error(error, status=None):
    return jsonify(success=False, error=str(error)), status or getattr(error, "status", 400)


def with_db(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        with get_session() as db:
            g.db = db
            if request.endpoint in ("platform.api_register", "platform.api_login"):
                require_session_storage(db)
            return fn(*args, **kwargs)
    return wrapper


def auth_required(fn):
    @wraps(fn)
    @with_db
    def wrapper(*args, **kwargs):
        require_session_storage(g.db)
        g.user = get_bearer_user(g.db)
        if not g.user:
            return json_error("Authentication required", 401)
        return fn(*args, **kwargs)
    return wrapper


def optional_auth(fn):
    @wraps(fn)
    @with_db
    def wrapper(*args, **kwargs):
        g.user = get_bearer_user(g.db)
        if g.user:
            require_session_storage(g.db)
        return fn(*args, **kwargs)
    return wrapper


def rate_limited(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        user = getattr(g, "user", None)
        scope = f"user:{user.id}" if user else f"ip:{client_key()}"
        if not BACKTEST_LIMITER.allow(f"{request.endpoint}:{scope}"):
            return json_error("Too many requests; try again shortly.", 429)
        return fn(*args, **kwargs)
    return wrapper
