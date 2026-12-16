"""Read and validate a strategy-engine signal result file."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

from nomicronix.market_data.models import Timeframe
from nomicronix.signal_delivery.models import SignalFileError
from nomicronix.strategy_engine.models import Side, SignalCandidate


def _text(raw: dict[str, Any], key: str) -> str:
    value = raw[key]
    if not isinstance(value, str):
        raise SignalFileError(f"{key} must be a string")
    return value


def _integer(raw: dict[str, Any], key: str) -> int:
    value = raw[key]
    if isinstance(value, bool) or not isinstance(value, int):
        raise SignalFileError(f"{key} must be an integer")
    return value


def _number(raw: dict[str, Any], key: str) -> float:
    value = raw[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SignalFileError(f"{key} must be a number")
    return float(value)


def _features(raw: Any) -> dict[str, str]:
    if not isinstance(raw, dict):
        raise SignalFileError("signal features must be an object")
    features: dict[str, str] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not isinstance(value, str):
            raise SignalFileError("signal features must map strings to strings")
        features[key] = value
    return features


def _candidate(raw: Any, symbol: str, timeframe: str) -> SignalCandidate:
    if not isinstance(raw, dict):
        raise SignalFileError("each signal must be a JSON object")
    try:
        features_raw = raw.get("features", {})
        candidate = SignalCandidate(
            signal_id=_text(raw, "signal_id"),
            strategy_id=_text(raw, "strategy_id"),
            symbol=_text(raw, "symbol"),
            timeframe=_text(raw, "timeframe"),
            side=Side(_text(raw, "side")),
            entry_price=Decimal(_text(raw, "entry_price")),
            stop_price=Decimal(_text(raw, "stop_price")),
            target_price=Decimal(_text(raw, "target_price")),
            confidence=_number(raw, "confidence"),
            rationale=_text(raw, "rationale"),
            features=_features(features_raw),
            created_at_ms=_integer(raw, "created_at_ms"),
            expires_at_ms=_integer(raw, "expires_at_ms"),
            candle_open_time_ms=_integer(raw, "candle_open_time_ms"),
        )
    except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
        raise SignalFileError(f"invalid signal: {exc}") from exc

    if candidate.symbol != symbol or candidate.timeframe != timeframe:
        raise SignalFileError(f"signal {candidate.signal_id} does not match {symbol} {timeframe}")
    return candidate


def load_signals(path: str | Path) -> list[SignalCandidate]:
    """Load a `schema_version = 1`, `kind = "signals"` file."""
    source = Path(path)
    try:
        data = json.loads(source.read_text(encoding="utf-8"))
    except OSError as exc:
        raise SignalFileError(f"cannot read {source}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise SignalFileError(f"invalid JSON in {source}: {exc}") from exc

    if not isinstance(data, dict):
        raise SignalFileError("signal file must contain a JSON object")
    version = data.get("schema_version")
    if (
        isinstance(version, bool)
        or not isinstance(version, int)
        or version != 1
        or data.get("kind") != "signals"
    ):
        raise SignalFileError("signal file must be schema_version 1 and kind 'signals'")

    config = data.get("config")
    if not isinstance(config, dict):
        raise SignalFileError("signal file is missing its config object")
    symbol = config.get("symbol")
    timeframe = config.get("timeframe")
    if (
        not isinstance(symbol, str)
        or not symbol.strip()
        or not isinstance(timeframe, str)
        or not timeframe
    ):
        raise SignalFileError("signal config needs a symbol and timeframe")
    try:
        Timeframe(timeframe)
    except ValueError as exc:
        raise SignalFileError(f"unsupported signal config timeframe: {timeframe}") from exc

    signals = data.get("signals")
    if not isinstance(signals, list):
        raise SignalFileError("signal file is missing its signals list")

    return [_candidate(raw, symbol, timeframe) for raw in signals]
