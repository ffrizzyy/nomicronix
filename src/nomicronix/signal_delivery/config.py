"""Load and validate delivery defaults from TOML."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from nomicronix.signal_delivery.models import ConfigError, InstrumentRules
from nomicronix.signal_delivery.readiness import PromotionCriteria

DEFAULT_CONFIG_PATH = Path("config/delivery.toml")
KNOWN_SINKS = frozenset({"console", "jsonl", "telegram"})
_TABLE_NAMES = {"delivery", "promotion"}
_DELIVERY_KEYS = frozenset({"sinks", "jsonl_path", "quantity_step", "min_quantity", "min_notional"})
_PROMOTION_KEYS = frozenset(
    {
        "min_closed_trades",
        "min_days",
        "assumed_round_trip_cost_pct",
        "max_paper_drawdown_pct",
    }
)


def _reject_unknown_tables(data: dict[str, Any]) -> None:
    unknown_tables = set(data) - _TABLE_NAMES
    if unknown_tables:
        raise ConfigError(f"unknown config tables: {sorted(unknown_tables)}")


def _reject_unknown_keys(section: dict[str, Any], allowed: frozenset[str], label: str) -> None:
    unknown_keys = set(section) - allowed
    if unknown_keys:
        raise ConfigError(f"unknown {label} keys: {sorted(unknown_keys)}")


@dataclass(frozen=True, slots=True)
class DeliveryDefaults:
    sinks: tuple[str, ...] = ("console",)
    jsonl_path: str = "data/deliveries.jsonl"
    quantity_step: Decimal = Decimal("0.00001")
    min_quantity: Decimal = Decimal("0.00001")
    min_notional: Decimal = Decimal("10")

    def __post_init__(self) -> None:
        if not isinstance(self.sinks, tuple) or not all(
            isinstance(sink, str) for sink in self.sinks
        ):
            raise ConfigError("sinks must be a tuple of strings")
        if not self.sinks:
            raise ConfigError("at least one delivery sink is required")
        if len(set(self.sinks)) != len(self.sinks):
            raise ConfigError("delivery sinks must not repeat")
        unknown = set(self.sinks) - KNOWN_SINKS
        if unknown:
            raise ConfigError(f"unknown delivery sinks: {sorted(unknown)}")
        if not isinstance(self.jsonl_path, str) or not self.jsonl_path.strip():
            raise ConfigError("jsonl_path must be a string and not empty")
        try:
            InstrumentRules(
                quantity_step=self.quantity_step,
                min_quantity=self.min_quantity,
                min_notional=self.min_notional,
            )
        except ValueError as exc:
            raise ConfigError(str(exc)) from exc

    def instrument_rules(self) -> InstrumentRules:
        return InstrumentRules(
            quantity_step=self.quantity_step,
            min_quantity=self.min_quantity,
            min_notional=self.min_notional,
        )


def _sinks(section: dict[str, Any], default: tuple[str, ...]) -> tuple[str, ...]:
    raw = section.get("sinks", list(default))
    if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
        raise ConfigError("sinks must be a list of strings")
    return tuple(raw)


def _decimal(section: dict[str, Any], key: str, default: Decimal) -> Decimal:
    raw = section.get(key)
    if raw is None:
        return default
    if not isinstance(raw, str):
        raise ConfigError(f"{key} must be a decimal string")
    try:
        value = Decimal(raw)
    except ArithmeticError as exc:
        raise ConfigError(f"{key} must be a decimal number") from exc
    if not value.is_finite():
        raise ConfigError(f"{key} must be finite")
    return value


def _str(section: dict[str, Any], key: str, default: str) -> str:
    raw = section.get(key, default)
    if not isinstance(raw, str):
        raise ConfigError(f"{key} must be a string")
    return raw


def load_delivery_defaults(path: str | Path | None = None) -> DeliveryDefaults:
    config_path = DEFAULT_CONFIG_PATH if path is None else Path(path)
    if not config_path.exists():
        if path is None:
            return DeliveryDefaults()
        raise ConfigError(f"delivery config not found: {config_path}")

    try:
        data = tomllib.loads(config_path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"invalid TOML in {config_path}: {exc}") from exc

    section = data.get("delivery")
    if not isinstance(section, dict):
        raise ConfigError("config must contain a [delivery] table")
    _reject_unknown_tables(data)
    _reject_unknown_keys(section, _DELIVERY_KEYS, "delivery")

    default = DeliveryDefaults()
    try:
        return DeliveryDefaults(
            sinks=_sinks(section, default.sinks),
            jsonl_path=_str(section, "jsonl_path", default.jsonl_path),
            quantity_step=_decimal(section, "quantity_step", default.quantity_step),
            min_quantity=_decimal(section, "min_quantity", default.min_quantity),
            min_notional=_decimal(section, "min_notional", default.min_notional),
        )
    except (ConfigError, TypeError, ValueError, ArithmeticError) as exc:
        raise ConfigError(f"invalid delivery config in {config_path}: {exc}") from exc


def _int(section: dict[str, Any], key: str, default: int) -> int:
    raw = section.get(key, default)
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ConfigError(f"{key} must be an integer")
    return raw


def load_promotion_criteria(path: str | Path | None = None) -> PromotionCriteria:
    """Load the `[promotion]` table, falling back to the spec thresholds."""
    config_path = DEFAULT_CONFIG_PATH if path is None else Path(path)
    if not config_path.exists():
        if path is None:
            return PromotionCriteria()
        raise ConfigError(f"delivery config not found: {config_path}")

    try:
        data = tomllib.loads(config_path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"invalid TOML in {config_path}: {exc}") from exc

    section = data.get("promotion")
    if section is None:
        _reject_unknown_tables(data)
        return PromotionCriteria()
    if not isinstance(section, dict):
        raise ConfigError("[promotion] must be a table")
    _reject_unknown_tables(data)
    _reject_unknown_keys(section, _PROMOTION_KEYS, "promotion")

    default = PromotionCriteria()
    try:
        return PromotionCriteria(
            min_closed_trades=_int(section, "min_closed_trades", default.min_closed_trades),
            min_days=_int(section, "min_days", default.min_days),
            assumed_round_trip_cost_pct=_decimal(
                section,
                "assumed_round_trip_cost_pct",
                default.assumed_round_trip_cost_pct,
            ),
            max_paper_drawdown_pct=_decimal(
                section, "max_paper_drawdown_pct", default.max_paper_drawdown_pct
            ),
        )
    except (ConfigError, TypeError, ValueError, ArithmeticError) as exc:
        raise ConfigError(f"invalid promotion config in {config_path}: {exc}") from exc
