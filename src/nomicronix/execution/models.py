"""Domain types for order execution.

Money is ``Decimal``; time is UTC epoch milliseconds. The domain never imports an
exchange library: only ``adapter.py`` may do that, lazily.
"""

from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum


def utc_now_ms() -> int:
    """Current UTC time in epoch milliseconds."""
    return time.time_ns() // 1_000_000


class ExecutionError(RuntimeError):
    """Base error with a stable code and the CLI exit code it maps to."""

    code = "execution_error"
    exit_code = 1

    def __init__(self, message: str, *, code: str | None = None, exit_code: int | None = None):
        super().__init__(message)
        if code is not None:
            self.code = code
        if exit_code is not None:
            self.exit_code = exit_code


class ConfigError(ExecutionError):
    """Execution configuration is missing, malformed or unsafe."""

    code = "config_error"
    exit_code = 1


class CredentialError(ExecutionError):
    """Exchange credentials are missing or malformed."""

    code = "credential_error"
    exit_code = 1


class StoreError(ExecutionError):
    """The execution journal is missing, corrupt or inconsistent."""

    code = "store_error"
    exit_code = 1


class IntentError(ExecutionError):
    """An intent is unknown or is not in a state that allows the command."""

    code = "intent_error"
    exit_code = 1


class RiskRejected(ExecutionError):
    """Risk refused the signal or the order submission."""

    code = "risk_rejected"
    exit_code = 2


class ExchangeError(ExecutionError):
    """The exchange failed or returned something that cannot be trusted."""

    code = "exchange_error"
    exit_code = 3


class ReconciliationError(ExchangeError):
    """Local and exchange books do not agree; trading is blocked."""

    code = "reconciliation_error"
    exit_code = 3


class LiveDisabled(ExecutionError):
    """Live submission is disabled by the stage, the config or the missing flag."""

    code = "live_disabled"
    exit_code = 4


class IntentState(StrEnum):
    SHADOW = "shadow"
    AWAITING_APPROVAL = "awaiting_approval"
    SUBMITTED = "submitted"
    FILLED = "filled"
    CANCELED = "canceled"
    REJECTED = "rejected"
    FAILED = "failed"


class OrderStatus(StrEnum):
    OPEN = "open"
    CLOSED = "closed"
    CANCELED = "canceled"
    REJECTED = "rejected"
    EXPIRED = "expired"

    @property
    def terminal(self) -> bool:
        return self is not OrderStatus.OPEN


class EventType(StrEnum):
    INTENT_CREATED = "intent_created"
    SHADOWED = "shadowed"
    APPROVED = "approved"
    SUBMITTED = "submitted"
    PARTIALLY_FILLED = "partially_filled"
    FILLED = "filled"
    CANCELED = "canceled"
    REJECTED = "rejected"
    FAILED = "failed"
    REFUSED = "refused"
    RECONCILED = "reconciled"
    FLATTENED = "flattened"


TERMINAL_STATES = frozenset(
    {IntentState.FILLED, IntentState.CANCELED, IntentState.REJECTED, IntentState.FAILED}
)


def intent_id_for(signal_id: str) -> str:
    """A deterministic Binance-safe client order id derived from the signal id.

    Binance accepts at most 36 characters for ``newClientOrderId``. Signal ids
    contain a strategy, symbol, timeframe and timestamp, so embedding them
    directly can exceed that limit. A truncated SHA-256 digest keeps the id
    deterministic, unique in practice and valid for every supported symbol.
    """
    digest = hashlib.sha256(signal_id.encode("utf-8")).hexdigest()
    return f"nx-{digest[:32]}"


def _finite(name: str, value: Decimal) -> None:
    if not isinstance(value, Decimal):
        raise ValueError(f"{name} must be a Decimal")
    if not value.is_finite():
        raise ValueError(f"{name} must be finite, got {value}")


def _positive(name: str, value: Decimal) -> None:
    _finite(name, value)
    if value <= 0:
        raise ValueError(f"{name} must be finite and positive, got {value}")


def _non_negative(name: str, value: Decimal) -> None:
    _finite(name, value)
    if value < 0:
        raise ValueError(f"{name} must not be negative, got {value}")


def _string(name: str, value: object) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must not be empty")


def _integer(name: str, value: object) -> None:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer")


@dataclass(frozen=True, slots=True)
class OrderIntent:
    """One approved signal expressed as a proposed spot order."""

    intent_id: str
    signal_id: str
    symbol: str
    side: str
    quantity: Decimal
    entry_price: Decimal
    stop_price: Decimal
    target_price: Decimal
    approved_notional: Decimal
    created_at_ms: int
    expires_at_ms: int
    state: IntentState
    filled_quantity: Decimal = Decimal(0)
    average_fill_price: Decimal | None = None
    exchange_order_id: str | None = None

    def __post_init__(self) -> None:
        _string("signal_id", self.signal_id)
        _string("intent_id", self.intent_id)
        if self.intent_id != intent_id_for(self.signal_id):
            raise ValueError("intent_id must be derived from signal_id")
        _string("symbol", self.symbol)
        if not isinstance(self.side, str) or self.side != "buy":
            raise ValueError("execution supports buy intents only")
        if not isinstance(self.state, IntentState):
            raise ValueError("state must be an IntentState")
        _non_negative("quantity", self.quantity)
        if self.quantity == 0 and self.state is not IntentState.REJECTED:
            raise ValueError("a submittable intent needs a positive quantity")
        _positive("entry_price", self.entry_price)
        _positive("stop_price", self.stop_price)
        _positive("target_price", self.target_price)
        if not self.stop_price < self.entry_price < self.target_price:
            raise ValueError("intent requires stop < entry < target")
        _non_negative("approved_notional", self.approved_notional)
        _integer("created_at_ms", self.created_at_ms)
        _integer("expires_at_ms", self.expires_at_ms)
        if self.created_at_ms <= 0:
            raise ValueError("created_at_ms must be positive")
        if self.expires_at_ms <= self.created_at_ms:
            raise ValueError("expires_at_ms must be after created_at_ms")
        _finite("filled_quantity", self.filled_quantity)
        if not Decimal(0) <= self.filled_quantity <= self.quantity:
            raise ValueError("filled_quantity must be inside [0, quantity]")
        if self.average_fill_price is not None:
            _finite("average_fill_price", self.average_fill_price)
        if self.filled_quantity > 0:
            if self.average_fill_price is None or self.average_fill_price <= 0:
                raise ValueError("a filled intent needs a positive average fill price")
        elif self.average_fill_price is not None:
            raise ValueError("an unfilled intent must not carry an average fill price")
        if self.exchange_order_id is not None:
            _string("exchange_order_id", self.exchange_order_id)

    @property
    def terminal(self) -> bool:
        return self.state in TERMINAL_STATES

    @property
    def remaining_quantity(self) -> Decimal:
        return self.quantity - self.filled_quantity


@dataclass(frozen=True, slots=True)
class Ticker:
    """Best bid/ask for one symbol, already converted to Decimal."""

    symbol: str
    bid: Decimal
    ask: Decimal
    last: Decimal
    at_ms: int

    def __post_init__(self) -> None:
        _string("ticker symbol", self.symbol)
        _positive("bid", self.bid)
        _positive("ask", self.ask)
        _positive("last", self.last)
        if self.bid > self.ask:
            raise ValueError("ticker bid must not exceed ask")
        _integer("at_ms", self.at_ms)
        if self.at_ms <= 0:
            raise ValueError("ticker timestamp must be positive")


@dataclass(frozen=True, slots=True)
class SymbolFilters:
    """Exchange trading rules for one symbol, validated before a live order."""

    symbol: str
    quantity_step: Decimal
    min_quantity: Decimal
    max_quantity: Decimal | None = None
    min_notional: Decimal = Decimal(0)
    price_step: Decimal | None = None
    min_price: Decimal | None = None
    max_price: Decimal | None = None

    def __post_init__(self) -> None:
        _string("filters symbol", self.symbol)
        for name in ("quantity_step", "min_quantity", "min_notional"):
            _finite(name, getattr(self, name))
        _positive("quantity_step", self.quantity_step)
        if self.min_quantity < 0:
            raise ValueError("min_quantity must not be negative")
        if self.min_notional < 0:
            raise ValueError("min_notional must not be negative")
        if self.max_quantity is not None:
            _positive("max_quantity", self.max_quantity)
            if self.max_quantity < self.min_quantity:
                raise ValueError("max_quantity must not be below min_quantity")
        for name in ("price_step", "min_price", "max_price"):
            value = getattr(self, name)
            if value is None:
                continue
            _positive(name, value)
        if (
            self.min_price is not None
            and self.max_price is not None
            and self.max_price < self.min_price
        ):
            raise ValueError("max_price must not be below min_price")

    def quantity_violations(self, quantity: Decimal, price: Decimal) -> tuple[str, ...]:
        reasons: list[str] = []
        if quantity < self.min_quantity:
            reasons.append("min_quantity")
        if self.max_quantity is not None and quantity > self.max_quantity:
            reasons.append("max_quantity")
        if quantity % self.quantity_step != 0:
            reasons.append("quantity_step")
        if self.min_notional > 0 and quantity * price < self.min_notional:
            reasons.append("min_notional")
        return tuple(reasons)

    def price_violations(self, price: Decimal) -> tuple[str, ...]:
        reasons: list[str] = []
        if self.price_step is not None and price % self.price_step != 0:
            reasons.append("price_step")
        if self.min_price is not None and price < self.min_price:
            reasons.append("min_price")
        if self.max_price is not None and price > self.max_price:
            reasons.append("max_price")
        return tuple(reasons)

    def violations(self, quantity: Decimal, price: Decimal) -> tuple[str, ...]:
        return self.quantity_violations(quantity, price) + self.price_violations(price)


@dataclass(frozen=True, slots=True)
class ExchangeOrder:
    """The exchange's view of one order."""

    client_order_id: str
    exchange_order_id: str
    symbol: str
    side: str
    status: OrderStatus
    quantity: Decimal
    filled_quantity: Decimal
    average_price: Decimal | None
    fee: Decimal
    updated_at_ms: int
    raw_status: str
    fee_currency: str | None = None

    def __post_init__(self) -> None:
        _string("client_order_id", self.client_order_id)
        _string("exchange_order_id", self.exchange_order_id)
        _string("symbol", self.symbol)
        if not isinstance(self.side, str) or self.side not in {"buy", "sell"}:
            raise ValueError("side must be buy or sell")
        if not isinstance(self.status, OrderStatus):
            raise ValueError("status must be an OrderStatus")
        _positive("quantity", self.quantity)
        _finite("filled_quantity", self.filled_quantity)
        if not Decimal(0) <= self.filled_quantity <= self.quantity:
            raise ValueError("filled_quantity must be inside [0, quantity]")
        if self.average_price is not None:
            _finite("average_price", self.average_price)
        if self.filled_quantity > 0:
            if self.average_price is None or self.average_price <= 0:
                raise ValueError("a filled order needs a positive average price")
        elif self.average_price is not None:
            raise ValueError("an unfilled order must not carry an average price")
        _non_negative("fee", self.fee)
        if self.fee_currency is not None:
            _string("fee_currency", self.fee_currency)
        _integer("updated_at_ms", self.updated_at_ms)
        if self.updated_at_ms <= 0:
            raise ValueError("updated_at_ms must be positive")
        if not isinstance(self.raw_status, str):
            raise ValueError("raw_status must be a string")

    @property
    def terminal(self) -> bool:
        return self.status.terminal


@dataclass(frozen=True, slots=True)
class OrderEvent:
    """One append-only journal row."""

    intent_id: str
    event_type: EventType
    at_ms: int
    payload: dict[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        _string("intent_id", self.intent_id)
        if not isinstance(self.event_type, EventType):
            raise ValueError("event_type must be an EventType")
        _integer("at_ms", self.at_ms)
        if self.at_ms <= 0:
            raise ValueError("at_ms must be positive")
        if not isinstance(self.payload, dict):
            raise ValueError("payload must be a mapping")


@dataclass(frozen=True, slots=True)
class Reconciliation:
    """The result of comparing the journal with the exchange."""

    matched: tuple[str, ...] = ()
    unknown_orders: tuple[str, ...] = ()
    missing_orders: tuple[str, ...] = ()
    mismatched_orders: tuple[str, ...] = ()
    unknown_positions: tuple[str, ...] = ()
    detail: tuple[str, ...] = ()

    @property
    def clean(self) -> bool:
        return not (
            self.unknown_orders
            or self.missing_orders
            or self.mismatched_orders
            or self.unknown_positions
        )


@dataclass(frozen=True, slots=True)
class FillReport:
    """Aggregated exchange fills for one intent."""

    intent_id: str
    filled_quantity: Decimal
    average_price: Decimal | None
    fee: Decimal
    complete: bool

    def __post_init__(self) -> None:
        _string("intent_id", self.intent_id)
        _non_negative("filled_quantity", self.filled_quantity)
        _non_negative("fee", self.fee)
        if self.average_price is not None:
            _finite("average_price", self.average_price)
        if self.filled_quantity > 0:
            if self.average_price is None or self.average_price <= 0:
                raise ValueError("a filled report needs a positive average price")
        elif self.average_price is not None:
            raise ValueError("an unfilled report must not carry an average price")
        if not isinstance(self.complete, bool):
            raise ValueError("complete must be a boolean")
