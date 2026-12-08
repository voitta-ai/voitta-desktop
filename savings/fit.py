"""Converting content sizes to tokens, fitted on billed usage.

On an ordinary request (cache hit, nothing trimmed, one billed reply appended)
the prompt grows by exactly the appended messages, so

    billed prompt − previous billed prompt
        = a·chars + b·pixels + α·reply tokens + θ·reply thinking tokens + c

where the right side uses the sizes of the appended messages. Fitting a, b, α,
θ, c per model by least squares gives the conversion the ledger uses, and
their covariance gives the uncertainty of every figure built on them.

A coefficient the data can't determine (no images seen yet, say) is left
undetermined, and any figure that needs it is not made. The one exception is
images: Anthropic documents their cost as width × height / 750 tokens, and
that rule is used, and named, until enough images have been seen to fit it.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

FEATURES = ("chars", "pixels", "out", "think", "rounds")
DOCUMENTED_PIXELS = 1 / 750          # tokens per pixel, Anthropic's vision docs
MIN_ROWS = 30                        # ordinary requests needed before a model is sized
MIN_FEATURE_ROWS = 10                # rows where a feature is non-zero, to fit it


@dataclass
class Fit:
    model: str
    n: int                                     # rows used
    coef: list[float | None]                   # per FEATURES; None = undetermined
    cov: list[list[float]]                     # over FEATURES (0 for undetermined/documented)
    documented: set[str] = field(default_factory=set)
    rel_error: float = 0.0                     # residual RMS / mean growth
    residual_rms: float = 0.0
    dropped: int = 0                           # outliers left out of the fit

    def tokens(self, v) -> float | None:
        """Tokens for a units vector, or None if it needs an undetermined coefficient."""
        total = 0.0
        for x, c in zip(v, self.coef):
            if x:
                if c is None:
                    return None
                total += c * x
        return total

    def variance(self, g) -> float:
        """Variance of Σ g_k·coef_k."""
        return sum(g[i] * self.cov[i][j] * g[j] for i in range(5) for j in range(5) if g[i] and g[j])


def _solve(A: list[list[float]], y: list[float]) -> list[float] | None:
    """Solve A x = y (small, symmetric positive definite); None if singular."""
    n = len(A)
    M = [row[:] + [y[i]] for i, row in enumerate(A)]
    for col in range(n):
        piv = max(range(col, n), key=lambda r: abs(M[r][col]))
        if abs(M[piv][col]) < 1e-12 * max(1.0, max(abs(M[r][col]) for r in range(n))):
            return None
        M[col], M[piv] = M[piv], M[col]
        for r in range(n):
            if r != col:
                k = M[r][col] / M[col][col]
                for c in range(col, n + 1):
                    M[r][c] -= k * M[col][c]
    return [M[i][n] / M[i][i] for i in range(n)]


def _inverse(A: list[list[float]]) -> list[list[float]] | None:
    n = len(A)
    cols = []
    for i in range(n):
        e = [1.0 if j == i else 0.0 for j in range(n)]
        x = _solve(A, e)
        if x is None:
            return None
        cols.append(x)
    return [[cols[j][i] for j in range(n)] for i in range(n)]


def _ols(X: list[list[float]], y: list[float]):
    k = len(X[0])
    # Scale columns so chars (~1e4) and the constant (1) are comparable.
    scale = [max(1.0, max(abs(r[j]) for r in X)) for j in range(k)]
    Xs = [[r[j] / scale[j] for j in range(k)] for r in X]
    XtX = [[sum(r[i] * r[j] for r in Xs) for j in range(k)] for i in range(k)]
    Xty = [sum(r[i] * yy for r, yy in zip(Xs, y)) for i in range(k)]
    beta_s = _solve(XtX, Xty)
    if beta_s is None:
        return None
    inv = _inverse(XtX)
    if inv is None:
        return None
    beta = [b / s for b, s in zip(beta_s, scale)]
    resid = [yy - sum(b * x for b, x in zip(beta, r)) for r, yy in zip(X, y)]
    dof = max(1, len(y) - k)
    s2 = sum(e * e for e in resid) / dof
    cov = [[s2 * inv[i][j] / (scale[i] * scale[j]) for j in range(k)] for i in range(k)]
    return beta, cov, resid


def fit_model(model: str, rows: list[dict]) -> Fit | None:
    """Fit one model's conversion from its calibration rows (``calib`` set)."""
    data = []
    for r in rows:
        y = (r["input"] + r["read"] + r["w1h"] + r["w5m"]) - r["p_prev"]
        data.append(([r["g_chars"], r["g_pixels"], r["g_out"], r["g_think"], 1.0], y))
    if len(data) < MIN_ROWS:
        return None
    used = [j for j in range(5)
            if j == 4 or sum(1 for x, _ in data if x[j]) >= MIN_FEATURE_ROWS]
    documented = set()
    if 1 not in used:
        documented.add("pixels")

    def run(points):
        X = [[x[j] for j in used] for x, _ in points]
        y = [yy - (x[1] * DOCUMENTED_PIXELS if "pixels" in documented else 0) for x, yy in points]
        return _ols(X, y)

    res = run(data)
    if res is None:
        return None
    # One pass of outlier removal: requests whose growth the sizes don't explain
    # (a cache entry from elsewhere, a client-side change the hashes missed).
    beta, cov, resid = res
    med = sorted(abs(e) for e in resid)[len(resid) // 2]
    cut = max(50.0, 8 * 1.4826 * med)
    kept = [p for p, e in zip(data, resid) if abs(e) <= cut]
    dropped = len(data) - len(kept)
    if dropped and len(kept) >= MIN_ROWS:
        res = run(kept)
        if res is None:
            return None
        beta, cov, resid = res
    else:
        kept = data
        dropped = 0

    coef: list[float | None] = [None] * 5
    full_cov = [[0.0] * 5 for _ in range(5)]
    for a, j in enumerate(used):
        coef[j] = beta[a]
        for b, k in enumerate(used):
            full_cov[j][k] = cov[a][b]
    if "pixels" in documented:
        coef[1] = DOCUMENTED_PIXELS
    rms = math.sqrt(sum(e * e for e in resid) / len(resid))
    mean_growth = sum(abs(y) for _, y in kept) / len(kept)
    return Fit(model=model, n=len(kept), coef=coef, cov=full_cov, documented=documented,
               rel_error=rms / mean_growth if mean_growth else 0.0, residual_rms=rms, dropped=dropped)
