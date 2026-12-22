"""Carver, Systematic Trading, ch. 4: hierarchical Table 8 and Table 12 adjustments."""

from itertools import combinations, permutations
import math

import numpy as np

from .. import limits


TABLE_8 = {
    (0,.5,0): (30,40,30), (0,.9,0): (27,46,27), (.5,0,.5): (37,26,37),
    (0,.5,.9): (45,45,10), (.9,0,.9): (39,22,39), (.5,.9,.5): (29,42,29),
    (.9,.5,.9): (42,16,42),
}
DIFFERENCES = [-.5,-.4,-.3,-.25,-.2,-.15,-.1,-.05,0,.05,.1,.15,.2,.25,.3,.4,.5]
TABLE_12 = {
    "A": [.32,.42,.55,.60,.66,.77,.85,.94,1,1.11,1.19,1.30,1.37,1.48,1.56,1.72,1.83],
    "B": [.65,.75,.83,.85,.88,.92,.95,.98,1,1.03,1.06,1.09,1.13,1.15,1.17,1.25,1.35],
    "C": [1.] * len(DIFFERENCES),
}


def sr_factor(difference, mode):
    if mode not in TABLE_12 or not math.isfinite(difference):
        raise ValueError("Expected finite Sharpe difference and adjustment A, B or C")
    return float(np.interp(difference, DIFFERENCES, TABLE_12[mode]))


def correlations(values):
    matrix = np.asarray(values)
    if (matrix.ndim != 2 or matrix.shape[0] != matrix.shape[1] or not len(matrix)
            or matrix.dtype.kind not in "iuf" or not np.isfinite(matrix).all()
            or (np.abs(matrix) > 1).any() or not np.allclose(matrix, matrix.T, rtol=0, atol=1e-10)
            or not np.allclose(np.diag(matrix), 1, rtol=0, atol=1e-10)):
        raise ValueError("Expected a finite symmetric correlation matrix in [-1,1] with unit diagonal")
    limits.bounded_int(len(matrix), "matrix size", limits.MAX_GRID)
    return matrix.astype(float).clip(0, 1)


def _lookup(matrix):
    """Permutation maps table labels to input positions, never reorder the returned assets."""
    n = len(matrix)
    grid = np.array([0., .5, .9])
    rounded = grid[np.abs(matrix[...,None] - grid).argmin(axis=-1)]
    np.fill_diagonal(rounded, 1.)
    if n <= 2 or np.ptp(rounded[np.triu_indices(n, 1)]) == 0:
        return np.full(n, 1/n), rounded
    for a, b, c in permutations(range(3)):
        key = rounded[a,b], rounded[a,c], rounded[b,c]
        if key in TABLE_8:
            weights = np.empty(3)
            weights[[a,b,c]] = np.array(TABLE_8[key])/100
            return weights, rounded
    raise ValueError("Unexpected three-asset correlations")


def handcraft(corr, *, groups=None, sharpes=None, known_cost=False, years=0.):
    matrix = correlations(corr)
    n = len(matrix)
    if type(known_cost) is not bool or type(years) not in (int, float) or not math.isfinite(years) or years < 0:
        raise ValueError("Use a boolean known_cost and nonnegative years")
    mode = "A" if known_cost else "B" if years > 10 else "C"
    if sharpes is not None:
        sharpes = np.asarray(sharpes)
        if sharpes.shape != (n,) or sharpes.dtype.kind not in "iuf" or not np.isfinite(sharpes).all():
            raise ValueError("Expected one finite Sharpe per asset")
    if groups is not None:
        if (not isinstance(groups, list) or not all(isinstance(g, list) and g for g in groups)
                or any(type(i) is not int for g in groups for i in g)
                or sorted(i for g in groups for i in g) != list(range(n))):
            raise ValueError("Groups must partition all zero-based indices exactly once")
    redundant = [[i,j] for i,j in combinations(range(n), 2) if matrix[i,j] > .95]
    detail = []

    def mean_pair(left, right):
        return matrix[np.ix_(left, right)].mean()

    def allocate(parts):
        # Each part holds original indices and the weights already assigned within it.
        m = len(parts)
        h = np.eye(m)
        for i,j in combinations(range(m), 2):
            h[i,j] = h[j,i] = mean_pair(parts[i][0], parts[j][0])
        if m > 3 and np.ptp(h[np.triu_indices(m, 1)]) > 1e-12:
            # Average linkage with stable input-order tie breaking.
            i,j = max(combinations(range(m), 2), key=lambda ij: h[ij])
            merged = allocate([parts[i], parts[j]])
            return allocate([merged if k == i else p for k,p in enumerate(parts) if k != j])
        base, rounded = _lookup(h)
        factors = np.ones(m)
        if sharpes is not None:
            estimates = np.array([sharpes[ids] @ w for ids, w in parts])
            factors = np.array([sr_factor(d, mode) for d in estimates-estimates.mean()])
        weights = base * factors
        weights /= weights.sum()
        detail.append(dict(groups=[ids for ids, _ in parts], correlations=h.tolist(), lookup=rounded.tolist(),
                           base=base.tolist(), factors=factors.tolist(), weights=weights.tolist()))
        return ([k for ids, _ in parts for k in ids],
                np.concatenate([w * local for w, (_, local) in zip(weights, parts)]))

    leaves = [([i], np.ones(1)) for i in range(n)]
    if groups:
        leaves = [allocate([leaves[i] for i in group]) for group in groups]
    indices, weights = allocate(leaves)
    return dict(weights=weights[np.argsort(indices)].tolist(), detail=detail, adjustment=mode,
                redundant_pairs=redundant,
                warnings=["Correlation above 0.95: check for redundant exposures."] if redundant else [])
