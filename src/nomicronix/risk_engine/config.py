"""Load and validate risk limits from TOML."""

from __future__ import annotations

import tomllib
from decimal import Decimal
from pathlib import Path
from typing import Any

from nomicronix.risk_engine.models import RiskLimits

DEFAULT_CONFIG_PATH = Path("config/risk.toml")
_RISK_KEYS = frozenset(
    {
        "risk_per_trade_pct",
        "max_daily_loss_pct",
        "max_drawdown_pct",
        "max_concurrent_positions",
        "max_position_notional_pct",
        "max_total_exposure_pct",
        "max_open_risk_pct",
        "min_reward_risk",
        "min_notional_usdt",
        "max_signal_age_ms",
        "allowed_symbols",
    }
)


class ConfigError(ValueError):
    """The risk configuration is missing, malformed or outside safe bounds."""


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


def _int(section: dict[str, Any], key: str, default: int) -> int:
    raw = section.get(key, default)
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ConfigError(f"{key} must be an integer")
    return raw


def _symbols(section: dict[str, Any], default: frozenset[str]) -> frozenset[str]:
    raw = section.get("allowed_symbols", sorted(default))
    if not isinstance(raw, list) or not all(isinstance(symbol, str) for symbol in raw):
        raise ConfigError("allowed_symbols must be a list of strings")
    if any(not symbol.strip() for symbol in raw):
        raise ConfigError("allowed_symbols must not contain empty symbols")
    return frozenset(raw)


def load_limits(path: str | Path | None = None) -> RiskLimits:
    config_path = DEFAULT_CONFIG_PATH if path is None else Path(path)
    if not config_path.exists():
        if path is None:
            return RiskLimits()
        raise ConfigError(f"risk config not found: {config_path}")

    try:
        data = tomllib.loads(config_path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"invalid TOML in {config_path}: {exc}") from exc

    section = data.get("risk")
    if not isinstance(section, dict):
        raise ConfigError("config must contain a [risk] table")
    unknown_tables = set(data) - {"risk"}
    if unknown_tables:
        raise ConfigError(f"unknown config tables: {sorted(unknown_tables)}")
    unknown_keys = set(section) - _RISK_KEYS
    if unknown_keys:
        raise ConfigError(f"unknown risk keys: {sorted(unknown_keys)}")

    default = RiskLimits()
    try:
        return RiskLimits(
            risk_per_trade_pct=_decimal(section, "risk_per_trade_pct", default.risk_per_trade_pct),
            max_daily_loss_pct=_decimal(section, "max_daily_loss_pct", default.max_daily_loss_pct),
            max_drawdown_pct=_decimal(section, "max_drawdown_pct", default.max_drawdown_pct),
            max_concurrent_positions=_int(
                section, "max_concurrent_positions", default.max_concurrent_positions
            ),
            max_position_notional_pct=_decimal(
                section, "max_position_notional_pct", default.max_position_notional_pct
            ),
            max_total_exposure_pct=_decimal(
                section, "max_total_exposure_pct", default.max_total_exposure_pct
            ),
            max_open_risk_pct=_decimal(section, "max_open_risk_pct", default.max_open_risk_pct),
            min_reward_risk=_decimal(section, "min_reward_risk", default.min_reward_risk),
            min_notional_usdt=_decimal(section, "min_notional_usdt", default.min_notional_usdt),
            max_signal_age_ms=_int(section, "max_signal_age_ms", default.max_signal_age_ms),
            allowed_symbols=_symbols(section, default.allowed_symbols),
        )
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"invalid risk config in {config_path}: {exc}") from exc
