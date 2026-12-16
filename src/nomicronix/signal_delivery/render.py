"""Deterministic notification rendering for every delivery sink."""

from __future__ import annotations

import json
import math
from decimal import Decimal
from typing import Any

from nomicronix.signal_delivery.models import Notification
from nomicronix.strategy_engine.models import decimal_text


def notification_payload(notification: Notification) -> dict[str, Any]:
    """A complete, JSON-safe payload that can rebuild the notification."""
    return {
        "schema_version": 1,
        "kind": "signal-notification",
        "signal_id": notification.signal_id,
        "strategy_id": notification.strategy_id,
        "symbol": notification.symbol,
        "timeframe": notification.timeframe,
        "side": notification.side,
        "entry_price": decimal_text(notification.entry_price),
        "stop_price": decimal_text(notification.stop_price),
        "target_price": decimal_text(notification.target_price),
        "confidence": notification.confidence,
        "rationale": notification.rationale,
        "created_at_ms": notification.created_at_ms,
        "expires_at_ms": notification.expires_at_ms,
        "approved": notification.approved,
        "approved_quantity": decimal_text(notification.approved_quantity),
        "approved_notional": decimal_text(notification.approved_notional),
        "risk_amount": decimal_text(notification.risk_amount),
        "reward_risk": decimal_text(notification.reward_risk),
        "reasons": list(notification.reasons),
    }


def _payload_text(payload: dict[str, Any], key: str) -> str:
    value = payload[key]
    if not isinstance(value, str):
        raise ValueError(f"notification {key} must be a string")
    return value


def _payload_decimal(payload: dict[str, Any], key: str) -> Decimal:
    raw = _payload_text(payload, key)
    try:
        value = Decimal(raw)
    except ArithmeticError as exc:
        raise ValueError(f"notification {key} must be a decimal string") from exc
    if not value.is_finite():
        raise ValueError(f"notification {key} must be finite")
    return value


def _payload_integer(payload: dict[str, Any], key: str) -> int:
    value = payload[key]
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"notification {key} must be an integer")
    return value


def _payload_confidence(payload: dict[str, Any]) -> float:
    raw = payload["confidence"]
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ValueError("notification confidence must be a number")
    try:
        value = float(raw)
    except OverflowError as exc:
        raise ValueError("notification confidence must be finite") from exc
    if not math.isfinite(value):
        raise ValueError("notification confidence must be finite")
    return value


def notification_from_payload(payload: object) -> Notification:
    """Rebuild a notification from an outbox row, validating it again."""
    if not isinstance(payload, dict):
        raise ValueError("notification payload must be an object")
    reasons = payload.get("reasons", [])
    if not isinstance(reasons, list) or not all(isinstance(reason, str) for reason in reasons):
        raise ValueError("notification reasons must be a list of strings")
    approved = payload["approved"]
    if not isinstance(approved, bool):
        raise ValueError("notification approved must be a boolean")
    return Notification(
        signal_id=_payload_text(payload, "signal_id"),
        strategy_id=_payload_text(payload, "strategy_id"),
        symbol=_payload_text(payload, "symbol"),
        timeframe=_payload_text(payload, "timeframe"),
        side=_payload_text(payload, "side"),
        entry_price=_payload_decimal(payload, "entry_price"),
        stop_price=_payload_decimal(payload, "stop_price"),
        target_price=_payload_decimal(payload, "target_price"),
        confidence=_payload_confidence(payload),
        rationale=_payload_text(payload, "rationale"),
        created_at_ms=_payload_integer(payload, "created_at_ms"),
        expires_at_ms=_payload_integer(payload, "expires_at_ms"),
        approved=approved,
        approved_quantity=_payload_decimal(payload, "approved_quantity"),
        approved_notional=_payload_decimal(payload, "approved_notional"),
        risk_amount=_payload_decimal(payload, "risk_amount"),
        reward_risk=_payload_decimal(payload, "reward_risk"),
        reasons=tuple(reasons),
    )


def render_json(notification: Notification) -> str:
    """One compact, sorted-key JSON object, without a trailing newline."""
    return json.dumps(
        notification_payload(notification),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )


def render_text(notification: Notification) -> str:
    """A stable human-readable message for console and Telegram."""
    lines = [
        f"[SIGNAL {notification.status_text.upper()}] {notification.signal_id}",
        f"strategy {notification.strategy_id} | {notification.side} "
        f"{notification.symbol} {notification.timeframe}",
        f"entry {decimal_text(notification.entry_price)} | "
        f"stop {decimal_text(notification.stop_price)} | "
        f"target {decimal_text(notification.target_price)} | "
        f"confidence {notification.confidence:.2f}",
    ]
    if notification.approved:
        lines.append(
            f"qty {decimal_text(notification.approved_quantity)} | "
            f"notional {decimal_text(notification.approved_notional)} | "
            f"risk {decimal_text(notification.risk_amount)} | "
            f"R:R {decimal_text(notification.reward_risk)}"
        )
    else:
        lines.append(f"reasons: {', '.join(notification.reasons)}")
    lines.append(f"candle {notification.created_at_ms} | expires {notification.expires_at_ms}")
    lines.append(f"why: {notification.rationale}")
    return "\n".join(lines)
