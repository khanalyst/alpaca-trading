"""Indicator tests with hand-computed expected values."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from book import indicators as ind


def _index(n: int) -> pd.DatetimeIndex:
    return pd.bdate_range("2024-01-02", periods=n)


def _frame(close, *, high=None, low=None, volume=None) -> pd.DataFrame:
    close = np.asarray(close, dtype=float)
    return pd.DataFrame({
        "open": close,
        "high": close if high is None else np.asarray(high, dtype=float),
        "low": close if low is None else np.asarray(low, dtype=float),
        "close": close,
        "volume": np.full(len(close), 1000.0) if volume is None else np.asarray(volume, float),
    }, index=_index(len(close)))


def test_sma_includes_today_and_is_nan_on_short_history():
    out = ind.sma(pd.Series([1.0, 2.0, 3.0, 4.0], index=_index(4)), 3)
    assert np.isnan(out.iloc[0]) and np.isnan(out.iloc[1])
    assert out.iloc[2] == pytest.approx(2.0)
    assert out.iloc[3] == pytest.approx(3.0)


def test_rsi_matches_hand_computed_wilder_values():
    # Changes: +1, -1, +2, -3.
    # Seed (row 2): avg gain 0.5, avg loss 0.5 -> RSI 50.
    # Row 3: gain (0.5 + 2) / 2 = 1.25, loss 0.5 / 2 = 0.25 -> 100 * 1.25 / 1.5.
    # Row 4: gain 1.25 / 2 = 0.625, loss (0.25 + 3) / 2 = 1.625 -> 100 * 0.625 / 2.25.
    close = pd.Series([10.0, 11.0, 10.0, 12.0, 9.0], index=_index(5))
    out = ind.rsi(close, 2)
    assert out.iloc[:2].isna().all()
    assert out.iloc[2] == pytest.approx(50.0)
    assert out.iloc[3] == pytest.approx(250.0 / 3.0)
    assert out.iloc[4] == pytest.approx(62.5 / 2.25)


def test_rsi_period_three_seed_and_first_smoothed_value():
    # Changes: +1, +1, -1, +3.  Seed (row 3): gain 2/3, loss 1/3 -> 66.67.
    # Row 4: gain (2/3 * 2 + 3) / 3 = 13/9, loss (1/3 * 2) / 3 = 2/9 -> 100 * 13 / 15.
    close = pd.Series([10.0, 11.0, 12.0, 11.0, 14.0], index=_index(5))
    out = ind.rsi(close, 3)
    assert out.iloc[:3].isna().all()
    assert out.iloc[3] == pytest.approx(200.0 / 3.0)
    assert out.iloc[4] == pytest.approx(1300.0 / 15.0)


def test_rsi_extremes_flat_series_and_short_input():
    rising = ind.rsi(pd.Series([1.0, 2.0, 3.0, 4.0], index=_index(4)), 2)
    assert rising.iloc[-1] == pytest.approx(100.0)
    falling = ind.rsi(pd.Series([4.0, 3.0, 2.0, 1.0], index=_index(4)), 2)
    assert falling.iloc[-1] == pytest.approx(0.0)
    flat = ind.rsi(pd.Series([5.0] * 6, index=_index(6)), 2)
    assert flat.iloc[-1] == pytest.approx(50.0)
    assert ind.rsi(pd.Series([1.0, 2.0], index=_index(2)), 2).isna().all()


def test_ibs_hand_values_and_zero_range():
    df = _frame([9.0, 10.0, 8.5, 7.0], high=[10.0, 10.0, 9.0, 7.0], low=[8.0, 8.0, 8.0, 7.0])
    out = ind.ibs(df)
    assert out.tolist() == pytest.approx([0.5, 1.0, 0.5, 0.5])   # last row: high == low
    assert ind.ibs(_frame([8.0], high=[10.0], low=[8.0])).iloc[0] == pytest.approx(0.0)


def test_avg_dollar_volume_is_the_rolling_mean_of_close_times_volume():
    df = _frame([10.0, 20.0, 30.0], volume=[100.0, 100.0, 200.0])
    out = ind.avg_dollar_volume(df, 2)
    assert np.isnan(out.iloc[0])
    assert out.iloc[1] == pytest.approx(1500.0)
    assert out.iloc[2] == pytest.approx(4000.0)


def test_lookback_return():
    out = ind.lookback_return(pd.Series([100.0, 110.0, 121.0], index=_index(3)), 2)
    assert out.iloc[:2].isna().all()
    assert out.iloc[2] == pytest.approx(0.21)


def _calm(n: int = 30) -> tuple[list[float], list[float]]:
    """Closes alternating by 1% with steady volume: a quiet baseline."""
    close = [100.0]
    for i in range(1, n):
        close.append(close[-1] * (1.01 if i % 2 else 1 / 1.01))
    return close, [1000.0] * n


def test_event_gap_flags_the_shock_session_and_the_next_one_only():
    close, volume = _calm()
    close[25] = close[24] * 1.05          # 5% move against a 1% baseline
    for i in range(26, 30):               # keep later moves small again
        close[i] = close[i - 1] * (1.001 if i % 2 else 1 / 1.001)
    volume[25] = 3000.0                   # 3 times the baseline volume
    flags = ind.event_gap(_frame(close, volume=volume))
    assert flags.dtype == bool
    assert flags.iloc[25] and flags.iloc[26]
    assert not flags.iloc[24] and not flags.iloc[27]
    assert not flags.iloc[:25].any()


@pytest.mark.parametrize("move, volume", [(1.05, 2000.0), (1.02, 3000.0)])
def test_event_gap_needs_both_the_return_and_the_volume_condition(move, volume):
    close, volumes = _calm()
    close[25] = close[24] * move
    volumes[25] = volume
    for i in range(26, 30):
        close[i] = close[i - 1]
    assert not ind.event_gap(_frame(close, volume=volumes)).any()


def test_event_gap_needs_a_full_baseline():
    close, volume = _calm(21)
    close[20] = close[19] * 1.10
    volume[20] = 9000.0
    # Row 20 has only 19 earlier returns (rows 1 to 19), one short of the baseline.
    assert not ind.event_gap(_frame(close, volume=volume)).any()


def test_indicators_are_causal():
    rng = np.random.default_rng(7)
    close = 100 * np.exp(np.cumsum(rng.normal(0, 0.02, 120)))
    df = _frame(close, high=close * 1.01, low=close * 0.99,
                volume=rng.uniform(500, 5000, 120))
    cut = df.iloc[:80]
    for full, part in ((ind.sma(df["close"], 10), ind.sma(cut["close"], 10)),
                       (ind.rsi(df["close"], 2), ind.rsi(cut["close"], 2)),
                       (ind.ibs(df), ind.ibs(cut)),
                       (ind.avg_dollar_volume(df), ind.avg_dollar_volume(cut)),
                       (ind.event_gap(df), ind.event_gap(cut)),
                       (ind.lookback_return(df["close"], 5), ind.lookback_return(cut["close"], 5))):
        assert full.index.equals(df.index)
        pd.testing.assert_series_equal(full.iloc[:80], part)
