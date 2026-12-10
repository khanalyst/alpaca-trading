"""Statistics for judging the book: robust t-statistics, alpha, resampling
tests and online false-discovery control.

Trades of one rule overlap in time and daily returns are serially correlated,
so none of the tests here assumes independent observations: trade means are
clustered (by ISO week of entry in the backtest), alpha uses Newey-West
standard errors, and the resampling tests move whole clusters or blocks.
"""

from __future__ import annotations

import json
import math
from typing import Any, Sequence

import numpy as np
import pandas as pd

TRADING_DAYS = 252


def cluster_t(values: Sequence[float], clusters: Sequence[Any]) -> tuple[float, float, int]:
    """Mean of ``values`` with a cluster-robust t-statistic.

    Returns (mean, t, number of clusters).  The variance is the CR1 sandwich
    for a regression on a constant: ``G / (G - 1) * sum(u_g ** 2) / N ** 2``
    with ``u_g`` the summed residuals of cluster ``g``.  With fewer than two
    clusters, or no variation between them, t is NaN.
    """
    data = np.asarray(values, dtype=float)
    if len(data) != len(clusters):
        raise ValueError("values and clusters must have the same length")
    if len(data) == 0:
        return float("nan"), float("nan"), 0
    mean = float(data.mean())
    keys = pd.Series(list(clusters), dtype=object)      # keeps tuple labels whole
    sums = pd.Series(data - mean).groupby(keys, dropna=False).sum().to_numpy()
    groups = len(sums)
    if groups < 2:
        return mean, float("nan"), groups
    variance = groups / (groups - 1) * float((sums ** 2).sum()) / len(data) ** 2
    return mean, (mean / math.sqrt(variance) if variance > 0 else float("nan")), groups


def newey_west_alpha(returns: Sequence[float], benchmark_returns: Sequence[float],
                     lag: int = 5) -> dict[str, float]:
    """Regress daily returns on the benchmark's and test the intercept.

    Returns ``alpha_daily``, ``alpha_annual`` (times 252), ``beta`` and
    ``t_alpha``.  The standard error is Newey-West (Bartlett weights up to
    ``lag``, no small-sample correction), which stays valid when the residuals
    are heteroskedastic and autocorrelated over a trading week.  Two Series
    are aligned on their index; rows with a missing value are dropped.
    """
    frame = pd.concat([pd.Series(returns), pd.Series(benchmark_returns)], axis=1).dropna()
    y, market = frame.iloc[:, 0].to_numpy(float), frame.iloc[:, 1].to_numpy(float)
    n = len(y)
    if n < 3:
        raise ValueError("at least three paired returns are needed")
    x = np.column_stack([np.ones(n), market])
    bread = np.linalg.pinv(x.T @ x)
    coefficients = bread @ x.T @ y
    scores = x * (y - x @ coefficients)[:, None]
    meat = scores.T @ scores
    for step in range(1, min(lag, n - 1) + 1):
        cross = scores[step:].T @ scores[:-step]
        meat += (1.0 - step / (lag + 1.0)) * (cross + cross.T)
    variance = float((bread @ meat @ bread)[0, 0])
    alpha, beta = float(coefficients[0]), float(coefficients[1])
    return {"alpha_daily": alpha, "alpha_annual": alpha * TRADING_DAYS, "beta": beta,
            "t_alpha": alpha / math.sqrt(variance) if variance > 0 else float("nan")}


def sign_flip_pvalue(cluster_sums: Sequence[float], n_perm: int = 10000, seed: int = 0) -> float:
    """One-sided p-value that the clusters' mean is positive.

    Under the null of a symmetric distribution around zero each cluster's
    sign is arbitrary, so the observed total is compared with totals obtained
    by flipping the sign of whole clusters at random.  The observed total
    counts as one of the permutations, so the result is never zero.
    """
    sums = np.asarray(cluster_sums, dtype=float)
    if len(sums) == 0:
        return float("nan")
    observed = float(sums.sum())
    rng = np.random.default_rng(seed)
    signs = rng.integers(0, 2, size=(n_perm, len(sums)), dtype=np.int8) * 2 - 1
    totals = signs @ sums
    tolerance = 1e-12 * float(np.abs(sums).sum())
    return (1 + int((totals >= observed - tolerance).sum())) / (n_perm + 1)


def block_bootstrap_ci(returns: Sequence[float], block: int = 5, n: int = 5000,
                       seed: int = 0) -> tuple[float, float, float]:
    """Mean return with a 95% confidence interval: (mean, lower, upper).

    Circular block bootstrap: resamples are built from runs of ``block``
    consecutive observations (wrapping round the end), which keeps short-run
    autocorrelation and volatility clustering intact.  The interval is the
    2.5th to 97.5th percentile of the resampled means.
    """
    data = np.asarray(returns, dtype=float)
    size = len(data)
    if size == 0:
        return float("nan"), float("nan"), float("nan")
    rng = np.random.default_rng(seed)
    blocks = math.ceil(size / block)
    offsets = np.arange(block)
    means = np.empty(n)
    batch = 250                      # bounds memory for long return series
    for start in range(0, n, batch):
        count = min(batch, n - start)
        starts = rng.integers(0, size, size=(count, blocks))
        index = (starts[:, :, None] + offsets).reshape(count, -1)[:, :size] % size
        means[start:start + count] = data[index].mean(axis=1)
    lower, upper = np.percentile(means, [2.5, 97.5])
    return float(data.mean()), float(lower), float(upper)


# Sum over j >= 1 of log(max(j, 2)) / (j * exp(sqrt(log j))): the direct sum
# to 2e7 plus the closed-form tail integral 2 * exp(-a) * (a^3 + 3a^2 + 6a + 6),
# a = sqrt(log N), with Euler-Maclaurin corrections gives 12.645107872871751.
# Rounded up, so the normalised sequence sums to just under one.
_GAMMA_SERIES_SUM = 12.64510787288


def _gamma(index: int) -> float:
    """Normalised weight of the ``index``-th test after a reference point."""
    if index < 1:
        return 0.0
    return (math.log(max(index, 2)) / (index * math.exp(math.sqrt(math.log(index))))
            / _GAMMA_SERIES_SUM)


class LordPlusPlus:
    """Online false-discovery-rate control (LORD++, Ramdas et al. 2017).

    Hypotheses are tested one at a time, in the order they are registered, and
    each gets its own significance level.  With ``tau_j`` the index of the
    j-th discovery so far and ``W0 = alpha / 2``, the level for test ``t`` is
    ``W0 * gamma(t) + (alpha - W0) * gamma(t - tau_1) + alpha * sum(gamma(t - tau_j), j >= 2)``:
    every discovery earns back testing budget.  The false-discovery rate over
    the whole sequence stays at or below ``alpha`` however many ideas are
    tried, provided every test is recorded, including the failures.
    """

    def __init__(self, alpha: float = 0.05) -> None:
        if not 0 < alpha < 1:
            raise ValueError("alpha must be between 0 and 1")
        self.alpha = alpha
        self.initial_wealth = alpha / 2
        self.p_values: list[float] = []
        self.levels: list[float] = []
        self.rejections: list[bool] = []

    def next_level(self) -> float:
        """Significance level the next recorded test will be held to."""
        index = len(self.p_values) + 1
        level = self.initial_wealth * _gamma(index)
        discoveries = [i for i, hit in enumerate(self.rejections, start=1) if hit]
        for count, found in enumerate(discoveries):
            reward = self.alpha - self.initial_wealth if count == 0 else self.alpha
            level += reward * _gamma(index - found)
        return min(self.alpha, level)

    def record(self, p_value: float) -> bool:
        """Record the next test's p-value; True when it is a discovery."""
        if not (isinstance(p_value, (int, float)) and 0.0 <= p_value <= 1.0):
            raise ValueError("p_value must be a number between 0 and 1")
        level = self.next_level()
        rejected = p_value <= level
        self.p_values.append(float(p_value))
        self.levels.append(level)
        self.rejections.append(rejected)
        return rejected

    def to_json(self) -> str:
        return json.dumps({"method": "lord_plus_plus", "alpha": self.alpha,
                           "initial_wealth": self.initial_wealth, "p_values": self.p_values,
                           "levels": self.levels, "rejections": self.rejections})

    @classmethod
    def from_json(cls, text: str) -> "LordPlusPlus":
        """Rebuild the state by replaying the stored p-values.

        The levels and decisions are recomputed, and a stored record that does
        not match them is refused: an edited history cannot buy extra budget.
        """
        raw = json.loads(text)
        if raw.get("method") != "lord_plus_plus":
            raise ValueError("not a LORD++ record")
        state = cls(alpha=float(raw["alpha"]))
        for p_value in raw["p_values"]:
            state.record(p_value)
        if state.rejections != list(raw["rejections"]) or not np.allclose(
                state.levels, raw["levels"], rtol=1e-9, atol=0.0):
            raise ValueError("stored LORD++ history does not replay to the same decisions")
        return state
