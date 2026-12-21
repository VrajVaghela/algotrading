"""Compare as-of histories on ordinary and adversarial extensions."""

from copy import deepcopy
from numbers import Integral, Real

import numpy as np
import pandas as pd


def _prefix(data, n):
    if isinstance(data, (pd.DataFrame, pd.Series)):
        return data.iloc[:n].copy(deep=True)
    return deepcopy(data[:n])


def _shock(data, n):
    """Perturb future observations and session boundaries, never the prefix."""
    shocked = deepcopy(data)
    if isinstance(data, (pd.DataFrame, pd.Series)):
        frame = shocked.to_frame() if isinstance(data, pd.Series) else shocked
        for name in frame:
            col = frame[name].copy()
            if name == "date" or pd.api.types.is_datetime64_any_dtype(col):
                col.iloc[n:] = pd.to_datetime(col.iloc[n:]) + pd.Timedelta(days=7)
            elif pd.api.types.is_numeric_dtype(col) and not pd.api.types.is_bool_dtype(col):
                col.iloc[n:] *= 17
            frame[name] = col
        if isinstance(frame.index, pd.DatetimeIndex):
            frame.index = frame.index[:n].append(frame.index[n:] + pd.Timedelta(days=7))
        return frame.iloc[:, 0].rename(data.name) if isinstance(data, pd.Series) else frame
    for i in range(n, len(data)):
        shocked[i] = data[i] * 17 + 1
    return shocked


def _compare(a, b, path):
    if isinstance(a, dict):
        assert a.keys() == b.keys(), path
        for k in a:
            _compare(a[k], b[k], f"{path}.{k}")
    elif isinstance(a, (list, tuple, np.ndarray)):
        assert len(a) == len(b), path
        for i, (x, y) in enumerate(zip(a, b)):
            _compare(x, y, f"{path}[{i}]")
    elif isinstance(a, (pd.DataFrame, pd.Series)):
        check = pd.testing.assert_frame_equal if isinstance(a, pd.DataFrame) else pd.testing.assert_series_equal
        check(a, b, atol=1e-6, rtol=0, check_freq=False, obj=path)
    elif isinstance(a, Real) and not isinstance(a, Integral):
        np.testing.assert_allclose(a, b, atol=1e-6, rtol=0, err_msg=path)
    else:
        assert a == b, f"{path}: {a!r} != {b!r}"


def assert_prefix_invariant(run, inputs, cutoffs, *, adversary=_shock, prefix=_prefix):
    """`run` returns one record per observation, without synthetic liquidation.

    Cutoffs are prefix lengths. Supply an adversary for domain-specific inputs
    (e.g. additional instruments); the prefix function slices inputs only.
    """
    full = run(deepcopy(inputs))
    for n in cutoffs:
        assert 0 < n < len(full), f"invalid cutoff: {n}"
        actual = run(prefix(inputs, n))
        assert len(actual) == n, f"expected {n} as-of records"
        _compare(actual, _prefix(full, n), f"full@{n}")
        extended = run(adversary(deepcopy(inputs), n))
        _compare(actual, _prefix(extended, n), f"adversarial@{n}")
