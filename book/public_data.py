"""Public daily bars for research and backtests.  The live runner never uses
this module: live decisions are made on broker data only.

Bars come from the Yahoo Finance chart endpoint, are adjusted for splits and
dividends, and are cached on disk as one JSON file per symbol so that a
backtest can be repeated without touching the network.

Adjusted prices suit the indicators but not the universe floors: a stock that
split later shows a historical price far below what it traded at.  So each
frame also carries ``raw_close``, the price the share actually traded at that
day, and ``split_factor``, the product of numerator / denominator over every
split effective after that day.  The source's own close and volume are
split-adjusted, so the day's traded dollar volume is
``raw_close / split_factor * volume`` (the source's close times its volume);
``book.indicators.avg_dollar_volume`` uses exactly that when the columns are
present.
"""

from __future__ import annotations

import json
import time
import urllib.request
from pathlib import Path
from typing import Any, Mapping, Sequence

import pandas as pd

from .models import BAR_COLUMNS, NEW_YORK, RAW_COLUMNS

CHART_URL = ("https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
             "?interval=1d&period1=0&period2=9999999999&events=div%2Csplits")
USER_AGENT = "Mozilla/5.0"
PAUSE_SECONDS = 0.5          # polite gap between requests
ATTEMPTS = 4
TIMEOUT_SECONDS = 40


def parse_chart(payload: Mapping[str, Any]) -> pd.DataFrame:
    """Turn a chart payload (the full response or its first result) into bars.

    The columns are ``BAR_COLUMNS`` followed by ``RAW_COLUMNS``.  Open, high,
    low and close are scaled by ``adjclose / close`` so that the whole bar is
    adjusted for dividends as well as splits; volume is kept as reported.
    ``split_factor`` multiplies the split events dated after each row (a split
    effective on day D applies to the bars before D) and ``raw_close`` is the
    source's close times that factor.  Rows without a complete bar are
    dropped, and when a date appears twice (the provider can repeat the
    current session) the last row wins.  The index holds New York session
    dates, tz-naive.
    """
    result = payload["chart"]["result"][0] if "chart" in payload else payload
    quote = result["indicators"]["quote"][0]
    frame = pd.DataFrame({column: quote.get(column) for column in BAR_COLUMNS},
                         index=_session_dates(result.get("timestamp") or []), dtype=float)
    frame["split_factor"] = 1.0
    for split in ((result.get("events") or {}).get("splits") or {}).values():
        effective = _session_dates([split["date"]])[0]
        frame.loc[frame.index < effective, "split_factor"] *= (
            float(split["numerator"]) / float(split["denominator"]))
    frame["raw_close"] = frame["close"] * frame["split_factor"]
    adjusted = result["indicators"].get("adjclose")
    if adjusted:
        factor = pd.Series(adjusted[0]["adjclose"], index=frame.index, dtype=float) / frame["close"]
        for column in ("open", "high", "low", "close"):
            frame[column] = frame[column] * factor
    frame = frame[[*BAR_COLUMNS, *RAW_COLUMNS]].dropna()
    frame = frame[(frame[["open", "high", "low", "close"]] > 0).all(axis=1)]
    frame = frame[~frame.index.duplicated(keep="last")].sort_index()
    frame.index.name = None
    return frame


def _session_dates(stamps: Sequence[float]) -> pd.DatetimeIndex:
    """Unix timestamps as tz-naive New York session dates."""
    moments = pd.to_datetime(list(stamps), unit="s", utc=True)
    return moments.tz_convert(NEW_YORK).tz_localize(None).normalize()


def _download(symbol: str) -> dict[str, Any]:
    """Fetch one symbol's chart result, retrying with a growing pause."""
    # The data source writes share classes with a dash (BRK-B); the broker uses a dot.
    request = urllib.request.Request(CHART_URL.format(symbol=symbol.replace(".", "-")),
                                     headers={"User-Agent": USER_AGENT})
    for attempt in range(ATTEMPTS):
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
                return json.load(response)["chart"]["result"][0]
        except Exception:   # noqa: BLE001 - network, HTTP and payload errors all retry
            if attempt == ATTEMPTS - 1:
                raise
            time.sleep(2.0 * (attempt + 1))
    raise AssertionError("unreachable")


def load_daily(symbols: Sequence[str], cache_dir: str | Path, *,
               refresh: bool = False) -> dict[str, pd.DataFrame]:
    """Return symbol -> adjusted daily bars in the book's bar format.

    A symbol is read from ``<cache_dir>/<SYMBOL>.json`` when that file exists
    and ``refresh`` is false; otherwise it is downloaded and the cache file is
    written atomically.  A symbol whose download fails is absent from the
    result, mirroring ``MarketData.daily_bars``.
    """
    cache = Path(cache_dir)
    out: dict[str, pd.DataFrame] = {}
    for symbol in symbols:
        path = cache / f"{symbol}.json"
        if path.exists() and not refresh:
            out[symbol] = parse_chart(json.loads(path.read_text(encoding="utf-8")))
            continue
        try:
            result = _download(symbol)
            frame = parse_chart(result)
        except Exception:   # noqa: BLE001 - research data: skip the symbol, keep going
            continue
        cache.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(result), encoding="utf-8")
        temporary.replace(path)
        out[symbol] = frame
        time.sleep(PAUSE_SECONDS)
    return out
