"""Typed configuration for the daily book runner.

``load_config`` reads a YAML (or JSON) file, rejects unknown keys and
out-of-range values, and returns frozen dataclasses.  Secrets never live in
this file: broker keys, alert tokens and the LLM key come from the
environment of the service that needs them.
"""

from __future__ import annotations

import csv
import hashlib
import json
import math
from dataclasses import dataclass, field, fields, is_dataclass
from pathlib import Path
from typing import Any, Mapping

from .models import Group, Side, SleeveStatus, to_jsonable


class ConfigError(ValueError):
    """Raised for any invalid or inconsistent configuration."""


SLEEVE_KINDS = ("dip_buy", "weak_close", "rally_fade", "xs_reversal", "trend_follow", "breakout",
                "breakdown", "down_streak", "turn_of_month", "xs_momentum")


@dataclass(frozen=True)
class UniverseFilters:
    min_price: float = 10.0
    min_dollar_volume_20d: float = 100_000_000.0   # applied to stocks only
    min_history_bars: int = 260


@dataclass(frozen=True)
class UniverseConfig:
    index_etfs: tuple[str, ...] = ("SPY", "QQQ", "IWM", "DIA")
    sector_etfs: Mapping[str, str] = field(default_factory=dict)   # symbol -> sector
    # Other ETFs (bonds, gold, commodities, international), symbol -> label.  They are
    # sized, capped and costed as sector ETFs, and only a sleeve with
    # ``include_extra_etfs`` trades them.
    extra_etfs: Mapping[str, str] = field(default_factory=dict)
    stocks_file: str | None = "universe/stocks.csv"                # columns: symbol,sector
    stocks: Mapping[str, str] = field(default_factory=dict)        # filled from stocks_file
    filters: UniverseFilters = field(default_factory=UniverseFilters)

    def groups(self) -> dict[str, tuple[Group, str]]:
        """symbol -> (group, sector) for the whole configured universe."""
        out: dict[str, tuple[Group, str]] = {}
        for symbol in self.index_etfs:
            out[symbol] = (Group.INDEX_ETF, "")
        for symbol, sector in self.sector_etfs.items():
            out[symbol] = (Group.SECTOR_ETF, sector)
        for symbol, label in self.extra_etfs.items():
            out[symbol] = (Group.SECTOR_ETF, label)
        for symbol, sector in self.stocks.items():
            out[symbol] = (Group.STOCK, sector)
        return out


@dataclass(frozen=True)
class SleeveConfig:
    name: str
    kind: str                                   # one of SLEEVE_KINDS
    side: Side
    groups: tuple[Group, ...]
    status: SleeveStatus = SleeveStatus.CORE
    size_multiplier: float = 1.0                # applied to the group's position size
    priority: int = 100                         # lower number is funded first
    params: Mapping[str, float] = field(default_factory=dict)
    event_gap_filter: bool = False              # skip entries after a news-like shock
    include_extra_etfs: bool = False            # also trade universe.extra_etfs

    @property
    def enabled(self) -> bool:
        return self.status is not SleeveStatus.DISABLED


@dataclass(frozen=True)
class PositionSizes:
    """Target position size as a fraction of equity, before the sleeve multiplier."""

    index_etf: float = 0.10
    sector_etf: float = 0.10
    stock_long: float = 0.04
    stock_short: float = 0.03


@dataclass(frozen=True)
class Caps:
    """Exposure limits as fractions of equity."""

    index_etf_gross: float = 0.30
    sector_etf_gross: float = 0.40
    per_stock_sector_gross: float = 0.15
    per_symbol_gross: float = 0.12
    long_gross: float = 0.60
    short_gross: float = 0.30
    gross: float = 0.80
    max_positions: int = 40


@dataclass(frozen=True)
class PortfolioConfig:
    sizes: PositionSizes = field(default_factory=PositionSizes)
    caps: Caps = field(default_factory=Caps)
    min_order_notional: float = 200.0           # smaller entries are skipped


@dataclass(frozen=True)
class CatastropheExit:
    """Adverse move from entry that forces an exit; ``None`` switches it off."""

    index_etf: float | None = None
    sector_etf: float | None = None
    stock_long: float | None = 0.15
    stock_short: float | None = 0.15


@dataclass(frozen=True)
class RiskConfig:
    daily_loss_stop_pct: float = 0.02           # blocks entries for the session
    drawdown_pause_pct: float = 0.10            # blocks entries until resumed
    catastrophe_exit: CatastropheExit = field(default_factory=CatastropheExit)
    require_easy_to_borrow: bool = True


@dataclass(frozen=True)
class ExecutionConfig:
    style: str = "moc"                          # "moc" | "limit_near_close"
    decision_minutes_before_close: int = 16
    moc_cutoff_minutes_before_close: int = 11   # must be submitted before this
    limit_minutes_before_close: int = 5         # used by limit_near_close and as the fallback
    limit_offset_bps: float = 5.0               # marketable limit through the quote
    reconcile_minutes_after_close: int = 20
    max_spread_bps: float = 30.0                # entries are skipped above this quoted spread
    max_orders_per_run: int = 60


@dataclass(frozen=True)
class DataConfig:
    feed: str = "iex"                           # live quotes and the latest minutes
    history_feed: str = "sip"                   # completed bars (15-minute delayed on the free plan)
    history_bars: int = 300
    delayed_minutes: int = 16
    max_quote_age_seconds: int = 120


@dataclass(frozen=True)
class CostConfig:
    """Assumed one-way cost in basis points, used by the backtest and as the
    yardstick for measured slippage."""

    index_etf: float = 2.0
    sector_etf: float = 2.0
    stock: float = 3.0


@dataclass(frozen=True)
class ScheduleConfig:
    monitor_interval_seconds: int = 300
    heartbeat_stale_seconds: int = 900


@dataclass(frozen=True)
class EvaluationConfig:
    """The decide-once performance test (see ``book.report``)."""

    benchmark: str = "SPY"
    horizons_months: tuple[int, ...] = (6, 12)
    alpha_spend: tuple[float, ...] = (0.01, 0.04)   # one-sided, per horizon
    fidelity_review_sessions: int = 20


@dataclass(frozen=True)
class LLMConfig:
    """The analyst service.  It holds no broker credentials and cannot place,
    change or block an order."""

    enabled: bool = False
    provider: str = "anthropic"                 # "anthropic" | "openai"
    model: str = "claude-opus-5-5"
    max_output_tokens: int = 2000
    timeout_seconds: int = 60
    daily_token_budget: int = 400_000
    daily_cost_budget_usd: float = 5.0
    input_usd_per_mtok: float = 4.0             # claude-opus-5-5 list price
    output_usd_per_mtok: float = 20.0
    digest: bool = True                         # tier 1
    trade_review: bool = True                   # tier 1
    log_triage: bool = True                     # tier 1
    event_risk_observe: bool = True             # tier 2, observe only
    hypothesis_proposals: bool = False          # tier 3, run on demand
    news_items_per_symbol: int = 5


@dataclass(frozen=True)
class PathsConfig:
    runtime_dir: str = "runtime"

    def runtime(self, base: Path | None = None) -> Path:
        path = Path(self.runtime_dir)
        return path if path.is_absolute() or base is None else base / path


@dataclass(frozen=True)
class Config:
    mode: str = "paper"                         # only "paper" is accepted
    universe: UniverseConfig = field(default_factory=UniverseConfig)
    sleeves: tuple[SleeveConfig, ...] = ()
    portfolio: PortfolioConfig = field(default_factory=PortfolioConfig)
    risk: RiskConfig = field(default_factory=RiskConfig)
    execution: ExecutionConfig = field(default_factory=ExecutionConfig)
    data: DataConfig = field(default_factory=DataConfig)
    costs: CostConfig = field(default_factory=CostConfig)
    schedule: ScheduleConfig = field(default_factory=ScheduleConfig)
    evaluation: EvaluationConfig = field(default_factory=EvaluationConfig)
    llm: LLMConfig = field(default_factory=LLMConfig)
    paths: PathsConfig = field(default_factory=PathsConfig)

    def enabled_sleeves(self) -> tuple[SleeveConfig, ...]:
        return tuple(item for item in self.sleeves if item.enabled)

    def fingerprint(self) -> str:
        """Stable hash of the trading-relevant configuration, for the journal."""
        payload = json.dumps(to_jsonable(self), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(payload.encode()).hexdigest()[:16]


# --------------------------------------------------------------------------
# Loading and validation
# --------------------------------------------------------------------------

def _require_mapping(value: Any, where: str) -> Mapping[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ConfigError(f"{where} must be a mapping")
    return value


def _build(cls: type, raw: Any, where: str) -> Any:
    """Build a flat dataclass from a mapping, rejecting unknown keys."""
    data = _require_mapping(raw, where)
    known = {item.name: item for item in fields(cls)}
    unknown = sorted(set(data) - set(known))
    if unknown:
        raise ConfigError(f"{where}: unknown key(s) {', '.join(unknown)}")
    kwargs: dict[str, Any] = {}
    for name, value in data.items():
        nested = _NESTED.get(cls, {}).get(name)
        default = known[name].default
        if nested is not None:
            kwargs[name] = _build(nested, value, f"{where}.{name}")
            continue
        if isinstance(value, list):
            value = tuple(value)
        if value is None and "None" in str(known[name].type):
            kwargs[name] = None      # an optional field explicitly switched off
            continue
        if isinstance(default, bool):
            ok = isinstance(value, bool)
        elif isinstance(default, int):
            ok = isinstance(value, int) and not isinstance(value, bool)
        elif isinstance(default, float):
            ok = isinstance(value, (int, float)) and not isinstance(value, bool)
            value = float(value) if ok else value
        elif isinstance(default, str):
            ok = isinstance(value, str)
        elif isinstance(default, tuple):
            ok = isinstance(value, tuple)
        else:   # optional numeric fields (default None)
            ok = value is None or (isinstance(value, (int, float, str))
                                   and not isinstance(value, bool))
        if not ok:
            raise ConfigError(f"{where}.{name}: wrong type {type(value).__name__}")
        kwargs[name] = value
    try:
        return cls(**kwargs)
    except TypeError as exc:   # pragma: no cover - defensive
        raise ConfigError(f"{where}: {exc}") from exc


_NESTED: dict[type, dict[str, type]] = {
    PortfolioConfig: {"sizes": PositionSizes, "caps": Caps},
    RiskConfig: {"catastrophe_exit": CatastropheExit},
}


def _symbol(value: Any, where: str) -> str:
    text = str(value).strip().upper()
    if not text or not all(ch.isalnum() or ch == "." for ch in text) or len(text) > 8:
        raise ConfigError(f"{where}: invalid symbol {value!r}")
    return text


def _load_stocks_file(path: Path) -> dict[str, str]:
    if not path.exists():
        raise ConfigError(f"universe.stocks_file not found: {path}")
    out: dict[str, str] = {}
    with path.open(newline="", encoding="utf-8") as handle:
        for row in csv.DictReader(line for line in handle if not line.startswith("#")):
            symbol = _symbol(row.get("symbol", ""), str(path))
            sector = (row.get("sector") or "").strip()
            if not sector:
                raise ConfigError(f"{path}: {symbol} has no sector")
            if symbol in out:
                raise ConfigError(f"{path}: duplicate symbol {symbol}")
            out[symbol] = sector
    return out


def _universe(raw: Any, base: Path) -> UniverseConfig:
    data = dict(_require_mapping(raw, "universe"))
    unknown = sorted(set(data) - {"index_etfs", "sector_etfs", "extra_etfs", "stocks_file",
                                  "stocks", "filters"})
    if unknown:
        raise ConfigError(f"universe: unknown key(s) {', '.join(unknown)}")
    defaults = UniverseConfig()
    index_etfs = tuple(_symbol(item, "universe.index_etfs")
                       for item in data.get("index_etfs", defaults.index_etfs))
    sector_etfs = {_symbol(key, "universe.sector_etfs"): str(value)
                   for key, value in _require_mapping(data.get("sector_etfs"),
                                                      "universe.sector_etfs").items()}
    extra_etfs = {_symbol(key, "universe.extra_etfs"): str(value)
                  for key, value in _require_mapping(data.get("extra_etfs"),
                                                     "universe.extra_etfs").items()}
    stocks = {_symbol(key, "universe.stocks"): str(value)
              for key, value in _require_mapping(data.get("stocks"), "universe.stocks").items()}
    stocks_file = data.get("stocks_file", defaults.stocks_file if not stocks else None)
    if stocks_file:
        path = Path(stocks_file)
        stocks = {**_load_stocks_file(path if path.is_absolute() else base / path), **stocks}
    seen: set[str] = set()
    for symbol in (*index_etfs, *sector_etfs, *extra_etfs, *stocks):
        if symbol in seen:
            raise ConfigError(f"universe: {symbol} appears in more than one group")
        seen.add(symbol)
    return UniverseConfig(index_etfs=index_etfs, sector_etfs=sector_etfs,
                          extra_etfs=extra_etfs, stocks_file=stocks_file, stocks=stocks,
                          filters=_build(UniverseFilters, data.get("filters"), "universe.filters"))


def _sleeve(raw: Any, index: int) -> SleeveConfig:
    where = f"sleeves[{index}]"
    data = dict(_require_mapping(raw, where))
    unknown = sorted(set(data) - {item.name for item in fields(SleeveConfig)})
    if unknown:
        raise ConfigError(f"{where}: unknown key(s) {', '.join(unknown)}")
    for key in ("name", "kind", "side", "groups"):
        if key not in data:
            raise ConfigError(f"{where}: missing {key}")
    if data["kind"] not in SLEEVE_KINDS:
        raise ConfigError(f"{where}: kind must be one of {', '.join(SLEEVE_KINDS)}")
    try:
        side = Side(data["side"])
        groups = tuple(Group(item) for item in data["groups"])
        status = SleeveStatus(data.get("status", "core"))
    except ValueError as exc:
        raise ConfigError(f"{where}: {exc}") from exc
    if not groups:
        raise ConfigError(f"{where}: groups must not be empty")
    multiplier = data.get("size_multiplier", 1.0)
    if isinstance(multiplier, bool) or not isinstance(multiplier, (int, float)) \
            or not 0 < multiplier <= 1:
        raise ConfigError(f"{where}: size_multiplier must be a number in (0, 1]")
    priority = data.get("priority", 100)
    if isinstance(priority, bool) or not isinstance(priority, int):
        raise ConfigError(f"{where}: priority must be a whole number")
    gap_filter = data.get("event_gap_filter", False)
    if not isinstance(gap_filter, bool):
        raise ConfigError(f"{where}: event_gap_filter must be true or false")
    extras = data.get("include_extra_etfs", False)
    if not isinstance(extras, bool):
        raise ConfigError(f"{where}: include_extra_etfs must be true or false")
    if extras and Group.SECTOR_ETF not in groups:
        raise ConfigError(f"{where}: include_extra_etfs needs the sector_etf group")
    params: dict[str, float] = {}
    for key, value in _require_mapping(data.get("params"), f"{where}.params").items():
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ConfigError(f"{where}.params.{key} must be a number")
        params[str(key)] = float(value)
    name = data["name"]
    if not isinstance(name, str) or not name or not all(
            ch.isalnum() or ch == "_" for ch in name):
        raise ConfigError(f"{where}: name must use letters, digits and underscores only")
    return SleeveConfig(name=name, kind=data["kind"], side=side, groups=groups,
                        status=status, size_multiplier=float(multiplier),
                        priority=priority, params=params, event_gap_filter=gap_filter,
                        include_extra_etfs=extras)


def _fraction(value: float | None, where: str, *, upper: float = 1.0,
              allow_none: bool = False) -> None:
    if value is None:
        if allow_none:
            return
        raise ConfigError(f"{where} must be set")
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value <= upper:
        raise ConfigError(f"{where} must be a number in (0, {upper}]")


def _number(value: Any, where: str, low: float, *, above: bool = False,
            whole: bool = False) -> None:
    """A finite number at or above ``low`` (strictly above with ``above``),
    and a whole number with ``whole``."""
    ok = (not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)
          and (value > low if above else value >= low)
          and (not whole or float(value).is_integer()))
    if not ok:
        raise ConfigError(f"{where} must be a {'whole ' if whole else ''}number "
                          f"{'above' if above else 'of at least'} {low:g}")


def _ranges(config: Config) -> None:
    """Every numeric setting that is not checked elsewhere, so that a negative,
    zero, NaN or non-numeric value cannot load."""
    filters = config.universe.filters
    _number(filters.min_price, "universe.filters.min_price", 0, above=True)
    _number(filters.min_history_bars, "universe.filters.min_history_bars", 1, whole=True)
    _number(filters.min_dollar_volume_20d, "universe.filters.min_dollar_volume_20d", 0)
    _number(config.portfolio.min_order_notional, "portfolio.min_order_notional", 0)
    for item in fields(config.costs):
        _number(getattr(config.costs, item.name), f"costs.{item.name}", 0)
    data = config.data
    _number(data.delayed_minutes, "data.delayed_minutes", 15 if data.history_feed == "sip" else 0,
            whole=True)
    _number(data.max_quote_age_seconds, "data.max_quote_age_seconds", 0, above=True)
    ex = config.execution
    _number(ex.max_spread_bps, "execution.max_spread_bps", 0, above=True)
    _number(ex.limit_offset_bps, "execution.limit_offset_bps", 0)
    _number(ex.max_orders_per_run, "execution.max_orders_per_run", 1, whole=True)
    _number(ex.reconcile_minutes_after_close, "execution.reconcile_minutes_after_close", 0,
            whole=True)
    schedule = config.schedule
    _number(schedule.monitor_interval_seconds, "schedule.monitor_interval_seconds", 0, above=True)
    _number(schedule.heartbeat_stale_seconds, "schedule.heartbeat_stale_seconds",
            schedule.monitor_interval_seconds, above=True)
    ev = config.evaluation
    for months in ev.horizons_months:
        _number(months, "evaluation.horizons_months", 1, whole=True)
    for spend in ev.alpha_spend:
        _number(spend, "evaluation.alpha_spend", 0, above=True)
    _number(ev.fidelity_review_sessions, "evaluation.fidelity_review_sessions", 1, whole=True)
    llm = config.llm
    for name in ("max_output_tokens", "daily_token_budget"):
        _number(getattr(llm, name), f"llm.{name}", 1, whole=True)
    for name in ("timeout_seconds", "daily_cost_budget_usd"):
        _number(getattr(llm, name), f"llm.{name}", 0, above=True)
    for name in ("input_usd_per_mtok", "output_usd_per_mtok"):
        _number(getattr(llm, name), f"llm.{name}", 0)
    _number(llm.news_items_per_symbol, "llm.news_items_per_symbol", 0, whole=True)


def _sleeve_params(config: Config) -> None:
    """Build every configured sleeve, disabled ones included, so that a bad
    parameter fails at load time and not on the day someone enables it."""
    from .sleeves import SLEEVE_CLASSES     # imported here: the sleeves import this module
    for item in config.sleeves:
        SLEEVE_CLASSES[item.kind](item, config.universe.filters,
                                  require_easy_to_borrow=config.risk.require_easy_to_borrow)


def validate(config: Config) -> Config:
    if config.mode != "paper":
        raise ConfigError("mode must be 'paper'; this build has no live-trading path")
    _ranges(config)
    names = [item.name for item in config.sleeves]
    if len(set(names)) != len(names):
        raise ConfigError("sleeve names must be unique")
    for item in config.sleeves:
        if item.kind == "xs_reversal" and item.groups != (Group.STOCK,):
            raise ConfigError(f"{item.name}: xs_reversal trades the stock group only")
    sizes, caps = config.portfolio.sizes, config.portfolio.caps
    for name in ("index_etf", "sector_etf", "stock_long", "stock_short"):
        _fraction(getattr(sizes, name), f"portfolio.sizes.{name}", upper=0.25)
    for name in ("index_etf_gross", "sector_etf_gross", "per_stock_sector_gross",
                 "per_symbol_gross", "long_gross", "short_gross", "gross"):
        _fraction(getattr(caps, name), f"portfolio.caps.{name}", upper=1.5)
    if caps.gross > caps.long_gross + caps.short_gross + 1e-12:
        raise ConfigError("portfolio.caps.gross cannot exceed long_gross + short_gross")
    if caps.max_positions < 1:
        raise ConfigError("portfolio.caps.max_positions must be at least 1")
    _fraction(config.risk.daily_loss_stop_pct, "risk.daily_loss_stop_pct", upper=0.2)
    _fraction(config.risk.drawdown_pause_pct, "risk.drawdown_pause_pct", upper=0.5)
    for name in ("index_etf", "sector_etf", "stock_long", "stock_short"):
        _fraction(getattr(config.risk.catastrophe_exit, name),
                  f"risk.catastrophe_exit.{name}", upper=0.5, allow_none=True)
    ex = config.execution
    if ex.style not in ("moc", "limit_near_close"):
        raise ConfigError("execution.style must be 'moc' or 'limit_near_close'")
    if not ex.decision_minutes_before_close > ex.moc_cutoff_minutes_before_close > 0:
        raise ConfigError("execution: decision time must precede the MOC cutoff")
    if not ex.moc_cutoff_minutes_before_close > ex.limit_minutes_before_close > 0:
        raise ConfigError("execution: the limit fallback must fall after the MOC cutoff")
    if config.data.feed not in ("iex", "sip") or config.data.history_feed not in ("iex", "sip"):
        raise ConfigError("data feeds must be 'iex' or 'sip'")
    if config.data.history_bars < config.universe.filters.min_history_bars:
        raise ConfigError("data.history_bars must cover universe.filters.min_history_bars")
    ev = config.evaluation
    if len(ev.horizons_months) != len(ev.alpha_spend) or sum(ev.alpha_spend) > 0.05 + 1e-12:
        raise ConfigError("evaluation: one alpha per horizon, summing to at most 0.05")
    if ev.benchmark not in config.universe.groups():
        raise ConfigError("evaluation.benchmark must be part of the universe")
    if config.llm.provider not in ("anthropic", "openai"):
        raise ConfigError("llm.provider must be 'anthropic' or 'openai'")
    _sleeve_params(config)
    return config


def from_mapping(raw: Mapping[str, Any], *, base: Path | None = None) -> Config:
    base = base or Path.cwd()
    data = dict(_require_mapping(raw, "config"))
    unknown = sorted(set(data) - {item.name for item in fields(Config)})
    if unknown:
        raise ConfigError(f"config: unknown key(s) {', '.join(unknown)}")
    sleeves_raw = data.get("sleeves") or []
    if not isinstance(sleeves_raw, list):
        raise ConfigError("sleeves must be a list")
    config = Config(
        mode=str(data.get("mode", "paper")),
        universe=_universe(data.get("universe"), base),
        sleeves=tuple(_sleeve(item, index) for index, item in enumerate(sleeves_raw)),
        portfolio=_build(PortfolioConfig, data.get("portfolio"), "portfolio"),
        risk=_build(RiskConfig, data.get("risk"), "risk"),
        execution=_build(ExecutionConfig, data.get("execution"), "execution"),
        data=_build(DataConfig, data.get("data"), "data"),
        costs=_build(CostConfig, data.get("costs"), "costs"),
        schedule=_build(ScheduleConfig, data.get("schedule"), "schedule"),
        evaluation=_build(EvaluationConfig, data.get("evaluation"), "evaluation"),
        llm=_build(LLMConfig, data.get("llm"), "llm"),
        paths=_build(PathsConfig, data.get("paths"), "paths"),
    )
    return validate(config)


def runtime_dir(config: Config, env: Mapping[str, str], config_path: str | Path) -> Path:
    """The trader's runtime directory, resolved the same way by every process:
    ``BOOK_RUNTIME_DIR`` when set, else ``paths.runtime_dir`` relative to the
    directory of the config file (not the working directory)."""
    if env.get("BOOK_RUNTIME_DIR"):
        return Path(env["BOOK_RUNTIME_DIR"])
    return config.paths.runtime(Path(config_path).resolve().parent)


def load_config(path: str | Path = "config.yaml") -> Config:
    path = Path(path)
    if not path.exists():
        raise ConfigError(f"config file not found: {path}")
    text = path.read_text(encoding="utf-8")
    try:
        import yaml
        raw = yaml.safe_load(text)
    except Exception as exc:   # noqa: BLE001 - any parse failure is a config error
        raise ConfigError(f"{path}: cannot parse ({exc})") from exc
    return from_mapping(raw or {}, base=path.resolve().parent)
