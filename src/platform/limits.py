"""Shared synchronous request budgets. Nested fits/reads inherit one deadline."""

from contextvars import ContextVar
from functools import wraps
import math
import time

MAX_PANEL_SYMBOLS = 25
MAX_PANEL_BARS = 5000
MAX_GRID = 50
MAX_FOLDS = 12
MAX_MC = MAX_BOOTSTRAP = 500
MAX_EVALUATIONS = 500_000
DEADLINE_SECONDS = 45

_deadline = ContextVar("deadline", default=None)


class LimitExceeded(RuntimeError):
    status = 413


class ProviderUnavailable(RuntimeError):
    status = 503


class InsufficientData(RuntimeError):
    status = 422


def bounded_int(value, name, maximum):
    if not str(value).isascii() or not str(value).isdigit() or int(value) < 1:
        raise ValueError(f"{name} must be a positive integer")
    if int(value) > maximum:
        raise LimitExceeded(f"Reduce {name} to {maximum} or less.")
    return int(value)


def check_work(*dimensions):
    if math.prod(dimensions) > MAX_EVALUATIONS:
        raise LimitExceeded(f"Reduce bars, symbols or iterations to at most {MAX_EVALUATIONS} evaluations.")


def remaining():
    end = _deadline.get()
    seconds = DEADLINE_SECONDS if end is None else end - time.monotonic()
    if seconds <= 0:
        raise ProviderUnavailable("Request deadline exceeded; reduce history or work and retry.")
    return seconds


def bounded(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        token = None
        if _deadline.get() is None:
            token = _deadline.set(time.monotonic() + DEADLINE_SECONDS)
        try:
            remaining()
            result = fn(*args, **kwargs)
            remaining()
            return result
        finally:
            if token is not None:
                _deadline.reset(token)
    return wrapper
