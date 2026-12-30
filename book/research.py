"""The research loop: test a family of rule variants without fooling yourself.

A *grid* is one research question written down before it is run: a rule
template (a sleeve kind), the instruments, a small set of parameter variants
and two date windows.  ``sweep`` then does four things in a fixed order:

1. It back-tests every variant alone, through the same sleeves, planner and
   cost model as the trader (``run_backtest``).
2. It picks one variant on the in-sample window only: the highest alpha
   t-statistic against the benchmark among the variants with enough trades.
3. It tests that one variant on the holdout window, which played no part in
   the choice, and turns the holdout alpha t-statistic into a one-sided
   p-value.
4. It charges the test to the false-discovery budget (LORD++, the same
   procedure as the analyst's hypothesis registry) and appends it to the
   ledger, whatever the outcome.

Every grid costs exactly one budgeted test, however many variants it holds,
because the variants compete on data the test never sees.  A grid without an
in-sample window holds one fixed variant and is tested as it stands.  A grid
that was tested once is refused a second time: the ledger records that its
holdout has been looked at.

Results are files: one JSON per grid, the ledger and a generated summary.
Research only.  Nothing here changes ``config.yaml`` or the running book; a
person decides whether a result earns a sleeve.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import math
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

import pandas as pd

from .backtest import BacktestResult, run_backtest
from .config import (Config, ConfigError, SleeveConfig, UniverseConfig, _load_stocks_file,
                     validate)
from .edges import _cut, _plain
from .models import Group, Side, SleeveStatus, to_jsonable
from .stats import TRADING_DAYS, LordPlusPlus, newey_west_alpha
from .version import code_version

ALPHA = 0.05                      # false-discovery rate over the whole ledger
MAX_VARIANTS = 24
INITIAL_EQUITY = 1_000_000.0      # large enough that whole-share rounding does not matter
COST_STRESS = 3.0
CANDIDATE_T = 1.0
DEFAULT_STOCKS_FILE = "universe/stocks_2016.csv"
LEDGER_FILE = "ledger.jsonl"
SUMMARY_FILE = "SUMMARY.md"

# The rule templates a grid may use: the side each kind trades, what the rule
# does, and the range every parameter must stay inside.  The ranges are wide
# enough for honest exploration and narrow enough that a grid cannot ask for
# nonsense; the sleeve itself validates the combination.
TEMPLATES: dict[str, dict[str, Any]] = {
    "dip_buy": {
        "side": "long", "about": "Buy RSI below a threshold while above a long average; "
        "sell on a close above a short average or after a maximum holding time.",
        "params": {"rsi_period": (2, 14), "rsi_below": (2, 40), "trend_sma": (50, 300),
                   "exit_sma": (3, 20), "max_hold_days": (2, 30)}},
    "rally_fade": {
        "side": "short", "about": "Short RSI above a threshold while below a long average; "
        "cover on a close below a short average or after a maximum holding time.",
        "params": {"rsi_period": (2, 14), "rsi_above": (60, 98), "trend_sma": (50, 300),
                   "exit_sma": (3, 20), "max_hold_days": (2, 30)}},
    "weak_close": {
        "side": "long", "about": "Buy a close near the day's low (internal bar strength "
        "below a threshold); sell a fixed number of sessions after the last signal.",
        "params": {"ibs_below": (0.05, 0.5), "max_hold_days": (1, 10), "trend_sma": (0, 300)}},
    "down_streak": {
        "side": "long", "about": "Buy a run of consecutive lower closes while above a long "
        "average; sell on a close above a short average or after a maximum holding time.",
        "params": {"down_days": (2, 8), "trend_sma": (50, 300), "exit_sma": (3, 20),
                   "max_hold_days": (2, 30)}},
    "trend_follow": {
        "side": "long", "about": "Hold while the return over a lookback is positive and the "
        "close is above a long average; sell on a close below that average.",
        "params": {"lookback_days": (20, 300), "trend_sma": (50, 300)}},
    "breakout": {
        "side": "long", "about": "Buy a new closing high of the last entry_days sessions; "
        "sell at a new closing low of the last exit_days sessions.",
        "params": {"entry_days": (10, 300), "exit_days": (5, 150), "max_hold_days": (0, 300)}},
    "breakdown": {
        "side": "short", "about": "Short a new closing low of the last entry_days sessions; "
        "cover at a new closing high of the last exit_days sessions.",
        "params": {"entry_days": (10, 300), "exit_days": (5, 150), "max_hold_days": (0, 300)}},
    "turn_of_month": {
        "side": "long", "about": "Buy in the last weekdays of a month; sell on an early "
        "session of the next month.",
        "params": {"enter_days_before_end": (1, 6), "exit_trading_day": (1, 8)}},
    "xs_reversal": {
        "side": "long", "about": "Weekly: buy the weakest and short the strongest names by "
        "recent return (long_only 1 leaves the shorts out). Stocks only.",
        "params": {"lookback_days": (2, 21), "names_per_side": (2, 30),
                   "sector_neutral": (0, 1), "long_only": (0, 1)}},
    "xs_momentum": {
        "side": "long", "about": "Monthly: buy the strongest and short the weakest names by "
        "return from lookback_days ago to skip_days ago (long_only 1 leaves the shorts out).",
        "params": {"lookback_days": (21, 300), "skip_days": (0, 42), "names_per_side": (1, 30),
                   "sector_neutral": (0, 1), "long_only": (0, 1)}},
}
SPEC_KEYS = {"id", "title", "rationale", "kind", "groups", "size_multiplier",
             "event_gap_filter", "universe", "fixed", "grid", "in_sample", "holdout",
             "min_trades_in_sample", "origin"}


def default_windows(groups: Sequence[Group], today: date) -> dict[str, list[str]]:
    """The windows a grid gets when its author may not choose them (model
    proposals).  ETF grids are chosen on 2003 to 2015 and tested from 2016;
    stock grids start in 2016, the vintage of the research stock list, so
    they are chosen on 2016 to 2020 and tested from 2021."""
    if Group.STOCK in groups:
        return {"in_sample": ["2016-01-04", "2020-12-31"],
                "holdout": ["2021-01-04", today.isoformat()]}
    return {"in_sample": ["2003-01-02", "2015-12-31"],
            "holdout": ["2016-01-04", today.isoformat()]}


class ResearchError(ValueError):
    """A grid that cannot be run, or a ledger that refuses it."""


@dataclass(frozen=True)
class Grid:
    """One validated research question (see the module docstring)."""

    id: str
    title: str
    rationale: str
    kind: str
    groups: tuple[Group, ...]
    variants: tuple[dict[str, float], ...]
    holdout: tuple[date, date]
    in_sample: tuple[date, date] | None = None
    size_multiplier: float = 1.0
    event_gap_filter: bool = False
    extra_etfs: Mapping[str, str] = field(default_factory=dict)
    stocks_file: str = DEFAULT_STOCKS_FILE
    min_trades_in_sample: int = 30
    origin: str = "human"
    raw: Mapping[str, Any] = field(default_factory=dict)

    @property
    def side(self) -> Side:
        return Side(TEMPLATES[self.kind]["side"])

    @property
    def sha256(self) -> str:
        payload = json.dumps(_plain(self.raw), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(payload.encode()).hexdigest()

    @property
    def window(self) -> tuple[date, date]:
        starts = [self.holdout[0]] + ([self.in_sample[0]] if self.in_sample else [])
        ends = [self.holdout[1]] + ([self.in_sample[1]] if self.in_sample else [])
        return min(starts), max(ends)


# --------------------------------------------------------------------------
# Grid files
# --------------------------------------------------------------------------

def _window(value: Any, where: str) -> tuple[date, date]:
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise ResearchError(f"{where} must be [start, end]")
    days = []
    for item in value:
        try:
            days.append(item if isinstance(item, date) and not isinstance(item, datetime)
                        else date.fromisoformat(str(item)))
        except ValueError as exc:
            raise ResearchError(f"{where}: {item!r} is not a date (YYYY-MM-DD)") from exc
    if days[1] <= days[0]:
        raise ResearchError(f"{where}: the end must be after the start")
    return days[0], days[1]


def _number(value: Any, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ResearchError(f"{where} must be a number")
    return float(value)


def grid_from_mapping(raw: Mapping[str, Any]) -> Grid:
    """Validate a grid specification; raises ``ResearchError`` on any problem."""
    if not isinstance(raw, Mapping):
        raise ResearchError("a grid must be a mapping")
    unknown = sorted(set(raw) - SPEC_KEYS)
    if unknown:
        raise ResearchError(f"unknown key(s) {', '.join(unknown)}")
    for key in ("id", "title", "rationale", "kind", "groups", "holdout"):
        if key not in raw:
            raise ResearchError(f"missing {key}")
    ident = raw["id"]
    if not isinstance(ident, str) or not ident or not all(
            ch.isalnum() or ch == "_" for ch in ident) or len(ident) > 60:
        raise ResearchError("id must use letters, digits and underscores only (60 at most)")
    for key, limit in (("title", 200), ("rationale", 2000)):
        if not isinstance(raw[key], str) or not raw[key].strip() or len(raw[key]) > limit:
            raise ResearchError(f"{key} must be text of at most {limit} characters")
    kind = raw["kind"]
    if kind not in TEMPLATES:
        raise ResearchError(f"kind must be one of {', '.join(TEMPLATES)}")
    try:
        groups = tuple(Group(item) for item in raw["groups"])
    except (TypeError, ValueError) as exc:
        raise ResearchError(f"groups: {exc}") from exc
    if not groups:
        raise ResearchError("groups must not be empty")
    bounds = TEMPLATES[kind]["params"]

    def checked(name: Any, value: Any) -> float:
        if name not in bounds:
            raise ResearchError(f"{kind} has no parameter {name}")
        number = _number(value, f"parameter {name}")
        low, high = bounds[name]
        if not low <= number <= high:
            raise ResearchError(f"parameter {name}={number:g} is outside {low:g} to {high:g}")
        return number

    fixed_raw, grid_raw = raw.get("fixed") or {}, raw.get("grid") or {}
    if not isinstance(fixed_raw, Mapping) or not isinstance(grid_raw, Mapping):
        raise ResearchError("fixed and grid must be mappings")
    fixed = {str(name): checked(name, value) for name, value in fixed_raw.items()}
    axes: dict[str, list[float]] = {}
    for name, values in grid_raw.items():
        if name in fixed:
            raise ResearchError(f"parameter {name} is both fixed and in the grid")
        if not isinstance(values, (list, tuple)) or not values:
            raise ResearchError(f"grid.{name} must be a non-empty list")
        axes[str(name)] = [checked(name, value) for value in values]
        if len(set(axes[str(name)])) != len(axes[str(name)]):
            raise ResearchError(f"grid.{name} repeats a value")
    variants = tuple({**fixed, **dict(zip(axes, combo))}
                     for combo in itertools.product(*axes.values()))
    if len(variants) > MAX_VARIANTS:
        raise ResearchError(f"{len(variants)} variants; a grid holds {MAX_VARIANTS} at most")
    holdout = _window(raw["holdout"], "holdout")
    in_sample = _window(raw["in_sample"], "in_sample") if raw.get("in_sample") else None
    if in_sample is None and len(variants) != 1:
        raise ResearchError("a grid without an in_sample window must hold exactly one variant")
    if in_sample is not None and not (in_sample[1] < holdout[0] or holdout[1] < in_sample[0]):
        raise ResearchError("in_sample and holdout overlap")
    universe = raw.get("universe") or {}
    if not isinstance(universe, Mapping) or set(universe) - {"extra_etfs", "stocks_file"}:
        raise ResearchError("universe takes extra_etfs and stocks_file only")
    extra = universe.get("extra_etfs") or {}
    if not isinstance(extra, Mapping) or not all(
            isinstance(key, str) and isinstance(value, str) for key, value in extra.items()):
        raise ResearchError("universe.extra_etfs must map symbols to labels")
    multiplier = _number(raw.get("size_multiplier", 1.0), "size_multiplier")
    if not 0 < multiplier <= 1:
        raise ResearchError("size_multiplier must be in (0, 1]")
    minimum = raw.get("min_trades_in_sample", 30)
    if isinstance(minimum, bool) or not isinstance(minimum, int) or minimum < 1:
        raise ResearchError("min_trades_in_sample must be a whole number of at least 1")
    origin = raw.get("origin", "human")
    if origin not in ("human", "model", "baseline"):
        raise ResearchError("origin must be human, model or baseline")
    gap = raw.get("event_gap_filter", False)
    if not isinstance(gap, bool):
        raise ResearchError("event_gap_filter must be true or false")
    return Grid(id=ident, title=raw["title"].strip(), rationale=raw["rationale"].strip(),
                kind=kind, groups=groups, variants=variants, holdout=holdout,
                in_sample=in_sample, size_multiplier=multiplier, event_gap_filter=gap,
                extra_etfs=dict(extra),
                stocks_file=str(universe.get("stocks_file", DEFAULT_STOCKS_FILE)),
                min_trades_in_sample=minimum, origin=origin, raw=dict(raw))


def load_grid(path: Path | str) -> Grid:
    """Read a grid file (YAML or JSON)."""
    import yaml
    file = Path(path)
    try:
        raw = yaml.safe_load(file.read_text(encoding="utf-8"))
        return grid_from_mapping(raw)
    except ResearchError as exc:
        raise ResearchError(f"{file}: {exc}") from exc
    except (OSError, yaml.YAMLError) as exc:
        raise ResearchError(f"{file}: cannot read ({exc})") from exc


# --------------------------------------------------------------------------
# One variant as a one-sleeve book
# --------------------------------------------------------------------------

def research_universe(config: Config, grid: Grid, base: Path) -> UniverseConfig:
    """The instruments of a grid: the configured ETFs, the grid's extra ETFs
    (traded in the sector-ETF group) and, for a stock grid, its stock list."""
    stocks: dict[str, str] = {}
    if Group.STOCK in grid.groups:
        path = Path(grid.stocks_file)
        try:
            stocks = _load_stocks_file(path if path.is_absolute() else base / path)
        except ConfigError as exc:
            raise ResearchError(str(exc)) from exc
    clash = sorted(set(grid.extra_etfs) & (set(config.universe.index_etfs)
                                           | set(config.universe.sector_etfs) | set(stocks)))
    if clash:
        raise ResearchError(f"extra_etfs already in the universe: {', '.join(clash)}")
    return UniverseConfig(index_etfs=config.universe.index_etfs,
                          sector_etfs=config.universe.sector_etfs,
                          extra_etfs=dict(grid.extra_etfs), stocks_file=None, stocks=stocks,
                          filters=config.universe.filters)


def traded_symbols(config: Config, grid: Grid, base: Path) -> list[str]:
    """The symbols a grid may trade."""
    universe = research_universe(config, grid, base).groups()
    return sorted(symbol for symbol, (group, _) in universe.items() if group in grid.groups)


def symbols(config: Config, grid: Grid, base: Path) -> list[str]:
    """Every symbol a grid needs bars for, the benchmark included."""
    return sorted({*traded_symbols(config, grid, base), config.evaluation.benchmark})


def variant_config(config: Config, grid: Grid, params: Mapping[str, float],
                   base: Path) -> Config:
    """The configuration that trades one variant and nothing else."""
    sleeve = SleeveConfig(name=grid.id, kind=grid.kind, side=grid.side, groups=grid.groups,
                          status=SleeveStatus.PROBATIONARY,
                          size_multiplier=grid.size_multiplier, priority=10,
                          params=dict(params), event_gap_filter=grid.event_gap_filter,
                          include_extra_etfs=bool(grid.extra_etfs))
    universe = research_universe(config, grid, base)
    kept = {symbol: info for symbol, info in universe.groups().items()
            if info[0] in grid.groups}
    universe = replace(
        universe,
        # The benchmark stays in the universe (the configuration requires it);
        # a sleeve only trades its own groups.
        index_etfs=tuple(s for s in universe.index_etfs
                         if s in kept or s == config.evaluation.benchmark),
        sector_etfs={s: label for s, label in universe.sector_etfs.items() if s in kept},
        extra_etfs={s: label for s, label in universe.extra_etfs.items() if s in kept})
    try:
        return validate(replace(config, universe=universe, sleeves=(sleeve,)))
    except ConfigError as exc:
        raise ResearchError(f"{grid.id} {dict(params)}: {exc}") from exc


# --------------------------------------------------------------------------
# Statistics of one window
# --------------------------------------------------------------------------

def p_one_sided(t: float | None) -> float:
    """P(Z >= t) for a standard normal; 1.0 when the statistic is undefined."""
    if t is None or not math.isfinite(t):
        return 1.0
    return 0.5 * math.erfc(t / math.sqrt(2.0))


def window_stats(result: BacktestResult, benchmark_close: pd.Series,
                 window: tuple[date, date]) -> dict[str, Any]:
    """Statistics of the sessions in ``window`` (returns) and of the trades
    opened in it.  Alpha and beta come from a regression of the daily returns
    on the benchmark's, with a Newey-West t-statistic (lag 5)."""
    start, end = pd.Timestamp(window[0]), pd.Timestamp(window[1])
    equity = result.equity
    returns = (equity / equity.shift(1).fillna(result.initial_equity) - 1.0).loc[start:end]
    nan = float("nan")
    out: dict[str, Any] = {"start": window[0].isoformat(), "end": window[1].isoformat(),
                           "sessions": len(returns)}
    if len(returns) < 3:
        return {**out, "alpha_annual": nan, "alpha_t": nan, "trades": {"n": 0}}
    growth = float((1.0 + returns).prod())
    path = (1.0 + returns).cumprod()
    deviation = float(returns.std(ddof=1))
    market = benchmark_close.pct_change().reindex(returns.index)
    try:
        regression = newey_west_alpha(returns, market, lag=5)
    except ValueError:
        regression = {"alpha_annual": nan, "beta": nan, "t_alpha": nan}
    exposure = result.exposure.loc[start:end]
    trades = result.trades
    if len(trades):
        opened = pd.to_datetime(trades["entry_date"])
        trades = trades[(opened >= start) & (opened <= end)]
    years = len(returns) / TRADING_DAYS
    return {
        **out,
        "cagr": growth ** (1.0 / years) - 1.0 if growth > 0 else -1.0,
        "annual_vol": deviation * math.sqrt(TRADING_DAYS),
        "sharpe": (float(returns.mean()) / deviation * math.sqrt(TRADING_DAYS)
                   if deviation > 0 else nan),
        "max_drawdown": float((path / path.cummax().clip(lower=1.0) - 1.0).min()),
        "beta": regression["beta"], "alpha_annual": regression["alpha_annual"],
        "alpha_t": regression["t_alpha"],
        "avg_long_exposure": float(exposure["long"].mean()),
        "avg_short_exposure": float(exposure["short"].mean()),
        "trades": _cut(trades),
    }


# --------------------------------------------------------------------------
# The ledger: one budgeted test per grid, in the order they were run
# --------------------------------------------------------------------------

class Ledger:
    """Append-only list of the tests that have been run (JSON lines)."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)

    def entries(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        return [json.loads(line) for line in self.path.read_text(encoding="utf-8").splitlines()
                if line.strip()]

    def _replay(self) -> LordPlusPlus:
        budget = LordPlusPlus(ALPHA)
        for entry in self.entries():
            budget.record(entry["p_value"])
        return budget

    def tested(self, grid_id: str) -> bool:
        return any(entry["id"] == grid_id for entry in self.entries())

    def next_level(self) -> float:
        return self._replay().next_level()

    def charge(self, entry: Mapping[str, Any]) -> tuple[int, float, bool]:
        """Record a test; returns (its index, the level it was held to, discovery)."""
        if self.tested(entry["id"]):
            raise ResearchError(f"{entry['id']} is already in the ledger; its holdout "
                                "has been looked at. A changed idea needs a new id.")
        budget = self._replay()
        level = budget.next_level()
        discovery = budget.record(entry["p_value"])
        index = len(budget.p_values)
        line = {"index": index, **entry, "level": level, "discovery": discovery}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(_plain(line), sort_keys=True) + "\n")
        return index, level, discovery


# --------------------------------------------------------------------------
# The sweep
# --------------------------------------------------------------------------

def _select(grid: Grid, rows: Sequence[Mapping[str, Any]]) -> int | None:
    """The variant chosen on the in-sample window, or None when none qualifies."""
    if grid.in_sample is None:
        return 0
    best, best_t = None, 0.0
    for number, row in enumerate(rows):
        stats = row["in_sample"]
        t = stats.get("alpha_t")
        enough = stats["trades"].get("n", 0) >= grid.min_trades_in_sample
        if enough and t is not None and math.isfinite(t) and t > best_t:
            best, best_t = number, t
    return best


def _verdict(grid: Grid, discovery: bool, chosen: Mapping[str, Any] | None,
             stressed: Mapping[str, Any] | None) -> str:
    if chosen is None:
        return "rejected"
    if discovery:
        return "confirmed"

    def t_of(stats: Mapping[str, Any] | None) -> float:
        value = (stats or {}).get("alpha_t")
        return value if value is not None and math.isfinite(value) else float("-inf")

    held = t_of(chosen["holdout"]) >= CANDIDATE_T
    fitted = grid.in_sample is None or t_of(chosen["in_sample"]) >= CANDIDATE_T
    def positive(value: Any) -> bool:
        return value is not None and math.isfinite(value) and value > 0

    # At three times the cost it must still show alpha and still make money per trade.
    survives = positive((stressed or {}).get("alpha_annual")) and positive(
        ((stressed or {}).get("trades") or {}).get("mean_pnl_bps"))
    return "candidate" if held and fitted and survives else "rejected"


def sweep(config: Config, grid: Grid, bars: Mapping[str, pd.DataFrame], ledger: Ledger | None,
          *, base: Path, now: datetime | None = None) -> dict[str, Any]:
    """Run a grid.  With a ledger, the holdout is tested and charged; with
    ``ledger`` None only the in-sample window is run and nothing is recorded
    (a look at the idea that does not spend its holdout)."""
    if ledger is not None and ledger.tested(grid.id):
        raise ResearchError(f"{grid.id} is already in the ledger; its holdout has been "
                            "looked at. A changed idea needs a new id.")
    if ledger is None and grid.in_sample is None:
        raise ResearchError(f"{grid.id} has no in_sample window, so there is nothing to "
                            "look at without spending its test")
    benchmark = config.evaluation.benchmark
    if benchmark not in bars:
        raise ResearchError(f"no bars for the benchmark {benchmark}")
    close = bars[benchmark]["close"]
    traded = traded_symbols(config, grid, base)
    start, end = grid.window if ledger is not None else grid.in_sample  # type: ignore[misc]

    def run(params: Mapping[str, float], cost_multiplier: float = 1.0) -> BacktestResult:
        return run_backtest(variant_config(config, grid, params, base), bars, start=start,
                            end=end, initial_equity=INITIAL_EQUITY,
                            cost_multiplier=cost_multiplier)

    rows: list[dict[str, Any]] = []
    for params in grid.variants:
        result = run(params)
        row: dict[str, Any] = {"params": dict(params)}
        if grid.in_sample is not None:
            row["in_sample"] = window_stats(result, close, grid.in_sample)
        if ledger is not None:
            row["holdout"] = window_stats(result, close, grid.holdout)
        rows.append(row)
    chosen = _select(grid, rows)
    stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    record: dict[str, Any] = {
        "id": grid.id, "title": grid.title, "rationale": grid.rationale,
        "origin": grid.origin, "generated_at": stamp.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "code_version": code_version(), "spec": dict(grid.raw), "spec_sha256": grid.sha256,
        "simulation": {
            "kind": grid.kind, "side": grid.side.value,
            "groups": [group.value for group in grid.groups],
            "symbols": traded,
            "symbols_with_data": sum(1 for symbol in traded if symbol in bars),
            "in_sample": [day.isoformat() for day in grid.in_sample] if grid.in_sample else None,
            "holdout": [day.isoformat() for day in grid.holdout],
            "fills": "at the session close, worsened by the one-way cost",
            "one_way_cost_bps": to_jsonable(config.costs), "initial_equity": INITIAL_EQUITY,
            "size_multiplier": grid.size_multiplier, "benchmark": benchmark,
            "portfolio": to_jsonable(config.portfolio),
        },
        "selection": {
            "rule": ("fixed variant, no selection" if grid.in_sample is None else
                     "highest in-sample alpha t-statistic among variants with at least "
                     f"{grid.min_trades_in_sample} in-sample trades; it must be positive"),
            "selected": chosen,
            "selected_params": rows[chosen]["params"] if chosen is not None else None,
            "variants_positive_in_sample": (
                None if grid.in_sample is None else sum(
                    1 for row in rows if (row["in_sample"].get("alpha_t") or 0) > 0)),
        },
        "variants": rows,
    }
    if ledger is None:
        record["test"] = None
        return record
    picked = rows[chosen] if chosen is not None else None
    t = picked["holdout"].get("alpha_t") if picked else None
    p_value = p_one_sided(t) if picked else 1.0
    stressed = (window_stats(run(picked["params"], COST_STRESS), close, grid.holdout)
                if picked else None)
    index, level, discovery = ledger.charge({
        "id": grid.id, "kind": grid.kind, "origin": grid.origin, "spec_sha256": grid.sha256,
        "variants": len(rows), "selected_params": picked["params"] if picked else None,
        "holdout_alpha_t": t, "p_value": p_value,
        "tested_at": record["generated_at"], "code_version": record["code_version"]})
    record["test"] = {
        "index": index, "metric": "holdout alpha t-statistic against the benchmark, one-sided",
        "alpha_t": t, "p_value": p_value, "level": level, "discovery": discovery,
        "cost_stress": {"cost_multiplier": COST_STRESS, **{
            key: (stressed or {}).get(key) for key in ("alpha_annual", "alpha_t", "cagr")},
            "mean_pnl_bps": ((stressed or {}).get("trades") or {}).get("mean_pnl_bps")},
        "verdict": _verdict(grid, discovery, picked, stressed),
    }
    return record


# --------------------------------------------------------------------------
# Files
# --------------------------------------------------------------------------

def write_record(record: Mapping[str, Any], folder: Path | str) -> Path:
    target = Path(folder) / "results"
    target.mkdir(parents=True, exist_ok=True)
    path = target / f"{record['id']}.json"
    path.write_text(json.dumps(_plain(record), indent=2) + "\n", encoding="utf-8")
    return path


def _cell(value: Any, pattern: str = "{:.1f}", scale: float = 1.0) -> str:
    if value is None or (isinstance(value, float) and not math.isfinite(value)):
        return "n/a"
    return pattern.format(value * scale)


def _params(params: Mapping[str, float] | None) -> str:
    if not params:
        return "none"
    return ", ".join(f"{name} {value:g}" for name, value in params.items())


def summary_markdown(folder: Path | str) -> str:
    """The generated overview of every tested grid, in ledger order."""
    target = Path(folder)
    ledger = Ledger(target / LEDGER_FILE)
    entries = ledger.entries()
    lines = [
        "# Research results",
        "",
        "Generated by `python -m book research`. Do not edit by hand.",
        "",
        "Each row is one grid: a rule template, its instruments and a handful of parameter "
        "variants. One variant is chosen on the in-sample window only and then tested once "
        "on the holdout window. \"Fixed\" rows hold a single variant and no selection. "
        "The test is the holdout alpha against SPY (t-statistic, one-sided). Every test is "
        f"charged to one false-discovery budget of {ALPHA:.0%} (LORD++), so the level a test "
        "must beat depends on how many came before it.",
        "",
        "Verdicts: **confirmed** beat its level. **candidate** did not, but alpha has a "
        f"t-statistic of at least {CANDIDATE_T:g} in both windows, and at {COST_STRESS:g} times "
        "the cost it still shows positive alpha and a positive mean trade. **rejected** is "
        "everything else.",
        "",
        f"Tests so far: {len(entries)}. Discoveries: "
        f"{sum(1 for entry in entries if entry['discovery'])}. "
        f"Level of the next test: {ledger.next_level():.4f}.",
        "",
        "| # | Grid | Rule | Variants | Chosen parameters | In-sample alpha % (t) | "
        "Holdout alpha % (t) | p | Level | Holdout trades | Mean bps | Sharpe | Max DD % | "
        "Verdict |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for entry in entries:
        path = target / "results" / f"{entry['id']}.json"
        record = json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
        chosen = None
        if record and record["selection"]["selected"] is not None:
            chosen = record["variants"][record["selection"]["selected"]]
        inside = (chosen or {}).get("in_sample") or {}
        held = (chosen or {}).get("holdout") or {}
        trades = held.get("trades") or {}
        if inside:
            fitted = (f"{_cell(inside.get('alpha_annual'), '{:.2f}', 100)} "
                      f"({_cell(inside.get('alpha_t'), '{:.2f}')})")
        elif record and record["simulation"]["in_sample"]:
            fitted = "none positive"
        else:
            fitted = "fixed"
        lines.append("| " + " | ".join([
            str(entry["index"]), f"`{entry['id']}`", entry["kind"], str(entry["variants"]),
            _params(entry.get("selected_params")) if entry.get("selected_params")
            else "none chosen", fitted,
            f"{_cell(held.get('alpha_annual'), '{:.2f}', 100)} "
            f"({_cell(held.get('alpha_t'), '{:.2f}')})",
            _cell(entry["p_value"], "{:.4f}"), _cell(entry["level"], "{:.4f}"),
            str(trades.get("n", 0)), _cell(trades.get("mean_pnl_bps")),
            _cell(held.get("sharpe"), "{:.2f}"), _cell(held.get("max_drawdown"), "{:.1f}", 100),
            f"**{record['test']['verdict']}**" if record and record.get("test") else "n/a",
        ]) + " |")
    lines += ["", "One JSON file per grid in `results/` holds the specification, every "
              "variant's figures in both windows, the choice and the test.", ""]
    return "\n".join(lines)


def write_summary(folder: Path | str) -> Path:
    path = Path(folder) / SUMMARY_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(summary_markdown(folder), encoding="utf-8")
    return path


def templates_markdown() -> str:
    """The rule templates and their parameter ranges, for people and for the model."""
    lines = ["| Rule | Side | Parameters (allowed range) | What it does |", "|---|---|---|---|"]
    for kind, item in TEMPLATES.items():
        ranges = ", ".join(f"{name} {low:g} to {high:g}"
                           for name, (low, high) in item["params"].items())
        lines.append(f"| `{kind}` | {item['side']} | {ranges} | {item['about']} |")
    return "\n".join(lines) + "\n"
