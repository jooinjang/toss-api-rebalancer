"""Portfolio target configuration (portfolio.yaml) schema and loader.

Weights are percents that must sum to exactly 100, including an explicit
"cash" entry. All numbers become Decimal before any arithmetic — YAML floats
are converted via str() immediately so float noise never reaches the math.
"""

import re
from decimal import Decimal, InvalidOperation
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, field_validator, model_validator

CASH_KEY = "cash"

# US tickers only for v1: amount-based (fractional) orders are US-only on Toss.
_US_SYMBOL_RE = re.compile(r"^[A-Z][A-Z0-9.]{0,9}$")
_KR_SYMBOL_RE = re.compile(r"^\d{6}$")


# Not a ValueError subclass: pydantic swallows ValueError from validators and
# re-raises it as ValidationError, which would hide our message-specific type.
class ConfigError(Exception):
    """Invalid portfolio configuration."""


def _to_decimal(value: object, where: str) -> Decimal:
    if isinstance(value, float):
        value = str(value)
    try:
        return Decimal(str(value))
    except InvalidOperation as exc:
        raise ConfigError(f"{where}: {value!r} is not a valid number") from exc


class RebalanceSettings(BaseModel):
    model_config = ConfigDict(frozen=True)

    min_order_krw: Decimal = Decimal("10000")
    band_pct: Decimal = Decimal("0.5")
    max_order_krw: Decimal | None = None
    max_turnover_pct: Decimal | None = None

    @field_validator("min_order_krw", "band_pct", "max_order_krw", "max_turnover_pct", mode="before")
    @classmethod
    def _decimalize(cls, v: object) -> object:
        if v is None:
            return None
        return _to_decimal(v, "settings")

    @model_validator(mode="after")
    def _check_ranges(self) -> "RebalanceSettings":
        if self.min_order_krw < 0:
            raise ConfigError("settings.min_order_krw must be >= 0")
        if self.band_pct < 0:
            raise ConfigError("settings.band_pct must be >= 0")
        if self.max_order_krw is not None and self.max_order_krw <= 0:
            raise ConfigError("settings.max_order_krw must be > 0")
        if self.max_turnover_pct is not None and not (0 < self.max_turnover_pct <= 100):
            raise ConfigError("settings.max_turnover_pct must be in (0, 100]")
        return self


class PortfolioConfig(BaseModel):
    model_config = ConfigDict(frozen=True)

    targets: dict[str, Decimal]
    settings: RebalanceSettings = RebalanceSettings()

    @field_validator("targets", mode="before")
    @classmethod
    def _decimalize_targets(cls, raw: object) -> dict[str, Decimal]:
        if not isinstance(raw, dict) or not raw:
            raise ConfigError("targets must be a non-empty mapping of symbol -> weight")
        return {str(k): _to_decimal(v, f"targets.{k}") for k, v in raw.items()}

    @model_validator(mode="after")
    def _validate_targets(self) -> "PortfolioConfig":
        if CASH_KEY not in self.targets:
            raise ConfigError('targets must include an explicit "cash" weight')
        for symbol, weight in self.targets.items():
            if weight < 0:
                raise ConfigError(f"targets.{symbol}: weight must be >= 0, got {weight}")
            if symbol == CASH_KEY:
                continue
            if _KR_SYMBOL_RE.match(symbol):
                raise ConfigError(
                    f"targets.{symbol}: KR symbols are not supported in v1 "
                    "(amount-based orders are US-only)"
                )
            if not _US_SYMBOL_RE.match(symbol):
                raise ConfigError(f"targets.{symbol}: not a valid US ticker symbol")
        total = sum(self.targets.values(), Decimal(0))
        if total != 100:
            raise ConfigError(f"targets must sum to exactly 100, got {total}")
        return self

    @property
    def cash_pct(self) -> Decimal:
        return self.targets[CASH_KEY]

    @property
    def stock_targets(self) -> dict[str, Decimal]:
        return {s: w for s, w in self.targets.items() if s != CASH_KEY}


def load_config(path: Path | str) -> PortfolioConfig:
    path = Path(path)
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigError(f"config file not found: {path}") from None
    except yaml.YAMLError as exc:
        raise ConfigError(f"invalid YAML in {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: top level must be a mapping")
    return PortfolioConfig.model_validate(raw)
