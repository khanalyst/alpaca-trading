"""Statistics: hand-computed cases and properties."""

from __future__ import annotations

import json
import math

import numpy as np
import pandas as pd
import pytest

from book.stats import (LordPlusPlus, block_bootstrap_ci, cluster_t, newey_west_alpha,
                        sign_flip_pvalue)


# --------------------------------------------------------------------------
# cluster_t
# --------------------------------------------------------------------------

def test_cluster_t_hand_computed():
    # Mean 2.5; residuals -1.5, -0.5, 0.5, 1.5; cluster sums -2 and 2.
    # Variance = 2 / 1 * (4 + 4) / 16 = 1, so t = 2.5.
    mean, t, groups = cluster_t([1.0, 2.0, 3.0, 4.0], ["a", "a", "b", "b"])
    assert (mean, groups) == (2.5, 2)
    assert t == pytest.approx(2.5)


def test_cluster_t_with_one_observation_per_cluster_is_the_ordinary_t_test():
    values = [1.0, 2.0, 3.0, 4.0]
    mean, t, groups = cluster_t(values, range(4))
    expected = np.mean(values) / (np.std(values, ddof=1) / math.sqrt(4))
    assert groups == 4 and t == pytest.approx(expected)


def test_cluster_t_accepts_tuple_labels_and_is_wider_for_correlated_clusters():
    weeks = [(2024, 1), (2024, 1), (2024, 2), (2024, 2), (2025, 1), (2025, 1)]
    values = [2.0, 2.0, -1.0, -1.0, 3.0, 3.0]
    mean, clustered, groups = cluster_t(values, weeks)
    _, naive, _ = cluster_t(values, range(6))
    assert groups == 3 and mean == pytest.approx(4.0 / 3.0)
    assert abs(clustered) < abs(naive)


def test_cluster_t_degenerate_inputs():
    mean, t, groups = cluster_t([1.0, 3.0], ["w", "w"])
    assert (mean, groups) == (2.0, 1) and math.isnan(t)
    mean, t, groups = cluster_t([], [])
    assert math.isnan(mean) and math.isnan(t) and groups == 0
    assert math.isnan(cluster_t([2.0, 2.0], ["a", "b"])[1])       # no variation
    with pytest.raises(ValueError):
        cluster_t([1.0], ["a", "b"])


# --------------------------------------------------------------------------
# newey_west_alpha
# --------------------------------------------------------------------------

def _reference_nw(y: np.ndarray, m: np.ndarray, lag: int) -> tuple[float, float, float]:
    """A deliberately plain re-derivation: loops instead of matrix products."""
    n = len(y)
    x = np.column_stack([np.ones(n), m])
    beta = np.linalg.solve(x.T @ x, x.T @ y)
    e = y - x @ beta
    meat = np.zeros((2, 2))
    for t in range(n):
        for s in range(n):
            gap = abs(t - s)
            if gap <= lag:
                meat += (1 - gap / (lag + 1)) * e[t] * e[s] * np.outer(x[t], x[s])
    bread = np.linalg.inv(x.T @ x)
    cov = bread @ meat @ bread
    return beta[0], beta[1], beta[0] / math.sqrt(cov[0, 0])


@pytest.mark.parametrize("lag", [0, 1, 5])
def test_newey_west_alpha_matches_a_plain_reference_implementation(lag):
    rng = np.random.default_rng(1)
    market = rng.normal(0.0004, 0.01, 60)
    noise = rng.normal(0, 0.004, 60)
    noise[1:] += 0.6 * noise[:-1]                      # autocorrelated residuals
    y = 0.0005 + 0.7 * market + noise
    out = newey_west_alpha(y, market, lag=lag)
    alpha, beta, t = _reference_nw(y, market, lag)
    assert out["alpha_daily"] == pytest.approx(alpha)
    assert out["beta"] == pytest.approx(beta)
    assert out["t_alpha"] == pytest.approx(t)
    assert out["alpha_annual"] == pytest.approx(alpha * 252)


def test_newey_west_alpha_recovers_known_coefficients_and_aligns_series():
    index = pd.bdate_range("2024-01-01", periods=300)
    rng = np.random.default_rng(2)
    market = pd.Series(rng.normal(0, 0.01, 300), index=index)
    returns = 0.001 + 0.5 * market + rng.normal(0, 0.0005, 300)
    # The benchmark arrives in another order, with extra days and one gap.
    shuffled = market.sample(frac=1.0, random_state=3)
    shuffled.loc[pd.Timestamp("2030-01-01")] = 0.5
    returns.iloc[10] = np.nan
    out = newey_west_alpha(returns, shuffled)
    assert out["beta"] == pytest.approx(0.5, abs=0.02)
    assert out["alpha_daily"] == pytest.approx(0.001, abs=0.0002)
    assert out["t_alpha"] > 10


def test_newey_west_alpha_needs_data():
    with pytest.raises(ValueError):
        newey_west_alpha([0.1, 0.2], [0.1, 0.3])


# --------------------------------------------------------------------------
# Resampling
# --------------------------------------------------------------------------

def test_sign_flip_pvalue_for_uniformly_positive_clusters_is_near_the_exact_value():
    # All five positive: only the unflipped arrangement reaches the total, 1 in 32.
    p = sign_flip_pvalue([1.0, 2.0, 3.0, 4.0, 5.0], n_perm=20000, seed=1)
    assert p == pytest.approx(1 / 32, abs=0.005)


def test_sign_flip_pvalue_is_one_sided_reproducible_and_never_zero():
    assert sign_flip_pvalue([-1.0, -2.0, -3.0, -4.0, -5.0]) == pytest.approx(1.0)
    balanced = sign_flip_pvalue([1.0, -1.0, 2.0, -2.0, 0.5, -0.5], seed=4)
    assert 0.4 < balanced < 0.75
    assert sign_flip_pvalue([3.0] * 40, n_perm=1000) == pytest.approx(1 / 1001)
    assert sign_flip_pvalue([1.0, -0.5, 2.0], seed=7) == sign_flip_pvalue([1.0, -0.5, 2.0],
                                                                         seed=7)
    assert math.isnan(sign_flip_pvalue([]))


def test_block_bootstrap_ci_brackets_the_mean_with_the_expected_width():
    rng = np.random.default_rng(5)
    data = rng.normal(0.001, 0.01, 1000)
    mean, lower, upper = block_bootstrap_ci(data, block=5, n=2000, seed=1)
    assert mean == pytest.approx(data.mean())
    assert lower < mean < upper
    # For independent draws the interval is close to +/- 1.96 standard errors.
    assert upper - lower == pytest.approx(2 * 1.96 * 0.01 / math.sqrt(1000), rel=0.2)
    assert block_bootstrap_ci(data, seed=3) == block_bootstrap_ci(data, seed=3)


def test_block_bootstrap_ci_widens_for_positively_autocorrelated_returns():
    rng = np.random.default_rng(6)
    noise = rng.normal(0, 0.01, 2000)
    sticky = np.convolve(noise, np.ones(5) / math.sqrt(5), mode="valid")   # same variance
    _, low_1, high_1 = block_bootstrap_ci(sticky, block=1, n=1000)
    _, low_10, high_10 = block_bootstrap_ci(sticky, block=10, n=1000)
    assert high_10 - low_10 > 1.5 * (high_1 - low_1)


def test_block_bootstrap_ci_edge_cases():
    assert block_bootstrap_ci([0.01] * 7) == pytest.approx((0.01, 0.01, 0.01))
    assert all(math.isnan(value) for value in block_bootstrap_ci([]))
    mean, lower, upper = block_bootstrap_ci([0.0, 1.0], block=5, n=200)
    assert 0.0 <= lower <= mean <= upper <= 1.0


# --------------------------------------------------------------------------
# LORD++
# --------------------------------------------------------------------------

SERIES_SUM = 12.64510787288


def gamma(j: int) -> float:
    return math.log(max(j, 2)) / (j * math.exp(math.sqrt(math.log(j)))) / SERIES_SUM


def test_lord_levels_follow_the_published_formula():
    state = LordPlusPlus()
    assert (state.alpha, state.initial_wealth) == (0.05, 0.025)
    # Test 1: W0 * gamma(1) = 0.025 * ln 2 / 12.645... = 0.00137.
    assert state.next_level() == pytest.approx(0.025 * math.log(2) / SERIES_SUM)
    assert state.record(0.5) is False
    assert state.next_level() == pytest.approx(0.025 * gamma(2))
    assert state.record(0.0001) is True                       # first discovery at test 2
    assert state.next_level() == pytest.approx(0.025 * gamma(3) + 0.025 * gamma(1))
    assert state.record(0.0001) is True                       # second discovery at test 3
    assert state.next_level() == pytest.approx(
        0.025 * gamma(4) + 0.025 * gamma(2) + 0.05 * gamma(1))
    assert state.record(0.9) is False
    assert state.next_level() == pytest.approx(
        0.025 * gamma(5) + 0.025 * gamma(3) + 0.05 * gamma(2))
    assert state.rejections == [False, True, True, False]


def test_lord_rejects_exactly_at_the_level_and_validates_p_values():
    state = LordPlusPlus()
    level = state.next_level()
    assert state.record(level) is True
    other = LordPlusPlus()
    assert other.record(level * 1.0001) is False
    for bad in (-0.1, 1.1, float("nan"), "0.01"):
        with pytest.raises(ValueError):
            other.record(bad)
    assert len(other.p_values) == 1
    with pytest.raises(ValueError):
        LordPlusPlus(alpha=0.0)


def test_lord_never_spends_more_than_its_wealth():
    # Without a discovery the levels sum to less than W0; the sequence is
    # normalised to just under one.
    assert sum(gamma(j) for j in range(1, 200_000)) < 1.0
    state = LordPlusPlus()
    for _ in range(500):
        state.record(1.0)
    assert sum(state.levels) < state.initial_wealth
    assert all(a > b for a, b in zip(state.levels[2:], state.levels[3:]))
    # With discoveries, total spending stays below W0 + (alpha - W0) + alpha * (R - 1).
    rng = np.random.default_rng(8)
    busy = LordPlusPlus()
    for _ in range(400):
        busy.record(float(rng.choice([1e-6, 0.3, 0.8])))
    found = sum(busy.rejections)
    assert found > 2
    assert sum(busy.levels) <= 0.025 + 0.025 + 0.05 * (found - 1)
    assert max(busy.levels) <= 0.05


def test_lord_json_round_trip_and_tamper_check():
    state = LordPlusPlus()
    for p_value in (0.2, 0.0005, 0.04, 0.001, 0.6):
        state.record(p_value)
    text = state.to_json()
    restored = LordPlusPlus.from_json(text)
    assert restored.p_values == state.p_values
    assert restored.rejections == state.rejections
    assert restored.next_level() == state.next_level()
    assert restored.to_json() == text
    raw = json.loads(text)
    raw["rejections"][0] = True                     # claim a discovery that never happened
    with pytest.raises(ValueError):
        LordPlusPlus.from_json(json.dumps(raw))
    with pytest.raises(ValueError):
        LordPlusPlus.from_json(json.dumps({"method": "something_else"}))
