"""Cancel every open order and close every open position: the panic button.

Flatten only reduces exposure. It works even while the kill switch is engaged
and it never opens, increases or re-sizes a position. Every fill it causes is
reported through ``RiskService.record_fill`` as a CLOSE.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal

from nomicronix.execution.adapter import ExchangeAdapter
from nomicronix.execution.config import ExecutionConfig
from nomicronix.execution.fills import FillReporter, split_fee
from nomicronix.execution.models import (
    EventType,
    ExchangeError,
    ExchangeOrder,
    IntentError,
    OrderEvent,
    OrderStatus,
    intent_id_for,
)
from nomicronix.execution.store import ExecutionStore
from nomicronix.risk_engine.models import Fill, FillAction, Position
from nomicronix.risk_engine.service import RiskService
from nomicronix.risk_engine.sizing import floor_to_step
from nomicronix.risk_engine.store import ApprovalError

FLATTEN_PHRASE = "FLATTEN NOW"


@dataclass(frozen=True, slots=True)
class ClosedPosition:
    signal_id: str
    symbol: str
    requested_quantity: Decimal
    filled_quantity: Decimal
    average_price: Decimal | None
    fee: Decimal
    base_fee: Decimal = Decimal("0")


@dataclass(frozen=True, slots=True)
class FlattenError:
    subject: str
    stage: str
    code: str
    message: str


@dataclass(frozen=True, slots=True)
class FlattenResult:
    canceled: tuple[str, ...]
    closed: tuple[ClosedPosition, ...]
    timed_out: tuple[str, ...]
    skipped: tuple[str, ...] = ()
    skipped_reasons: tuple[tuple[str, str], ...] = ()
    errors: tuple[FlattenError, ...] = ()


def _skip(
    store: ExecutionStore,
    now: int,
    position: Position,
    skipped: list[str],
    skipped_reasons: list[tuple[str, str]],
    reason: str,
    payload: dict[str, object],
) -> None:
    skipped.append(position.signal_id)
    skipped_reasons.append((position.signal_id, reason))
    store.append_event(
        OrderEvent(
            intent_id_for(position.signal_id),
            EventType.FLATTENED,
            now,
            {"action": "skip", "reason": reason, **payload},
        )
    )


def _unresolved_sell_events(store: ExecutionStore) -> list[OrderEvent]:
    events = store.events_by_type(EventType.FLATTENED)
    resolved = {
        str(event.payload.get("client_order_id"))
        for event in events
        if event.payload.get("action") in {"close", "sell_missing"}
        and event.payload.get("client_order_id")
    }
    return [
        event
        for event in events
        if event.payload.get("action") == "sell"
        and str(event.payload.get("client_order_id") or "") not in resolved
    ]


def _signal_id_for_event(
    store: ExecutionStore, event: OrderEvent, positions: tuple[Position, ...]
) -> str | None:
    raw = event.payload.get("signal_id")
    if isinstance(raw, str) and raw:
        return raw
    for position in positions:
        if intent_id_for(position.signal_id) == event.intent_id:
            return position.signal_id
    for intent in store.list_intents():
        if intent.intent_id == event.intent_id:
            return intent.signal_id
    return None


def _event_positive_decimal(payload: dict[str, object], key: str) -> Decimal:
    raw = payload.get(key)
    if not isinstance(raw, str):
        raise ExchangeError(f"flatten sell event has an invalid {key}", code="bad_event")
    try:
        value = Decimal(raw)
    except ArithmeticError as exc:
        raise ExchangeError(f"flatten sell event has an invalid {key}", code="bad_event") from exc
    if not value.is_finite() or value <= 0:
        raise ExchangeError(f"flatten sell event has a non-positive {key}", code="bad_event")
    return value


def _validate_order_identity(
    order: ExchangeOrder,
    *,
    client_order_id: str,
    exchange_order_id: str | None,
    symbol: str,
    side: str,
    context: str,
) -> None:
    if order.client_order_id != client_order_id:
        raise ExchangeError(f"{context} does not belong to this attempt", code="wrong_order")
    if exchange_order_id is not None and order.exchange_order_id != exchange_order_id:
        raise ExchangeError(f"{context} exchange id does not match the attempt", code="wrong_order")
    if order.symbol != symbol:
        raise ExchangeError(f"{context} symbol does not match the position", code="wrong_order")
    if order.side != side:
        raise ExchangeError(f"{context} side {order.side!r} is not {side}", code="wrong_order")


def _validate_order_quantity(order: ExchangeOrder, expected: Decimal, *, context: str) -> None:
    if order.quantity != expected:
        raise ExchangeError(
            f"{context} quantity {order.quantity} does not match the attempt quantity {expected}",
            code="wrong_order",
        )


def _recover_flatten_sells(
    risk: RiskService,
    store: ExecutionStore,
    adapter: ExchangeAdapter,
    now: int,
    *,
    errors: list[FlattenError],
    closed: list[ClosedPosition],
) -> set[str]:
    """Resolve sell attempts journaled by a previous flatten that crashed.

    A sell event is written before the exchange call, so an attempt without a
    matching close or ``sell_missing`` event may already have reached the
    exchange. Look it up by client id, cancel any resting remainder, and apply
    the fill through risk with the same deterministic fill key.
    """
    blocked: set[str] = set()
    for event in _unresolved_sell_events(store):
        raw_client_id = event.payload.get("client_order_id")
        client_order_id = raw_client_id if isinstance(raw_client_id, str) else ""
        positions = risk.positions(now_ms=now)
        signal_id = _signal_id_for_event(store, event, positions)
        raw_symbol = event.payload.get("symbol")
        symbol = raw_symbol if isinstance(raw_symbol, str) else ""
        if signal_id is None:
            _error(
                store,
                now,
                errors,
                event_intent_id=event.intent_id,
                subject=client_order_id or event.intent_id,
                stage="recover",
                exc=ExchangeError(
                    "flatten recovery cannot identify the position signal",
                    code="unknown_signal",
                ),
                payload={"client_order_id": client_order_id, "symbol": symbol},
            )
            continue
        event_intent_id = intent_id_for(signal_id)
        if not symbol:
            position = next((p for p in positions if p.signal_id == signal_id), None)
            symbol = "" if position is None else position.symbol
        if not client_order_id or not symbol:
            _error(
                store,
                now,
                errors,
                event_intent_id=event_intent_id,
                subject=signal_id,
                stage="recover",
                exc=ExchangeError(
                    "flatten sell event has no client order id or symbol", code="bad_event"
                ),
                payload={"client_order_id": client_order_id, "symbol": symbol},
            )
            blocked.add(signal_id)
            continue

        try:
            expected_quantity = _event_positive_decimal(event.payload, "quantity")
        except ExchangeError as exc:
            _error(
                store,
                now,
                errors,
                event_intent_id=event_intent_id,
                subject=signal_id,
                stage="recover",
                exc=exc,
                payload={"client_order_id": client_order_id, "symbol": symbol},
            )
            blocked.add(signal_id)
            continue

        try:
            order = adapter.fetch_order_by_client_id(symbol, client_order_id)
        except ExchangeError as exc:
            if exc.code == "unknown_order":
                store.append_event(
                    OrderEvent(
                        event_intent_id,
                        EventType.FLATTENED,
                        now,
                        {
                            "action": "sell_missing",
                            "client_order_id": client_order_id,
                            "symbol": symbol,
                            "signal_id": signal_id,
                        },
                    )
                )
                continue
            _error(
                store,
                now,
                errors,
                event_intent_id=event_intent_id,
                subject=signal_id,
                stage="recover",
                exc=exc,
                payload={
                    "client_order_id": client_order_id,
                    "symbol": symbol,
                    "phase": "lookup",
                },
            )
            blocked.add(signal_id)
            continue

        try:
            _validate_order_identity(
                order,
                client_order_id=client_order_id,
                exchange_order_id=None,
                symbol=symbol,
                side="sell",
                context="recovered flatten order",
            )
            if order.status is OrderStatus.OPEN:
                _validate_order_quantity(
                    order, expected_quantity, context="recovered flatten order"
                )
        except ExchangeError as exc:
            _error(
                store,
                now,
                errors,
                event_intent_id=event_intent_id,
                subject=signal_id,
                stage="recover",
                exc=exc,
                payload={
                    "client_order_id": client_order_id,
                    "exchange_order_id": order.exchange_order_id,
                    "symbol": symbol,
                    "status": str(order.status),
                    "filled_quantity": str(order.filled_quantity),
                },
            )
            blocked.add(signal_id)
            continue

        if order.status is OrderStatus.OPEN:
            try:
                canceled = adapter.cancel_order(order.exchange_order_id, order.symbol)
            except ExchangeError as exc:
                _error(
                    store,
                    now,
                    errors,
                    event_intent_id=event_intent_id,
                    subject=signal_id,
                    stage="recover_cancel",
                    exc=exc,
                    payload={
                        "client_order_id": client_order_id,
                        "exchange_order_id": order.exchange_order_id,
                        "symbol": symbol,
                    },
                )
                blocked.add(signal_id)
                continue
            try:
                _validate_order_identity(
                    canceled,
                    client_order_id=client_order_id,
                    exchange_order_id=order.exchange_order_id,
                    symbol=symbol,
                    side="sell",
                    context="recovered flatten order",
                )
                _validate_order_quantity(
                    canceled, expected_quantity, context="recovered flatten order"
                )
            except ExchangeError as exc:
                _error(
                    store,
                    now,
                    errors,
                    event_intent_id=event_intent_id,
                    subject=signal_id,
                    stage="recover_cancel",
                    exc=exc,
                    payload={
                        "client_order_id": client_order_id,
                        "exchange_order_id": order.exchange_order_id,
                        "symbol": symbol,
                    },
                )
                blocked.add(signal_id)
                continue
            if canceled.status is OrderStatus.OPEN:
                _error(
                    store,
                    now,
                    errors,
                    event_intent_id=event_intent_id,
                    subject=signal_id,
                    stage="recover_cancel",
                    exc=ExchangeError(
                        "flatten sell is still open after recovery cancel",
                        code="still_open",
                    ),
                    payload={
                        "client_order_id": client_order_id,
                        "exchange_order_id": canceled.exchange_order_id,
                        "symbol": symbol,
                    },
                )
                blocked.add(signal_id)
                continue
            order = canceled

        try:
            _validate_order_identity(
                order,
                client_order_id=client_order_id,
                exchange_order_id=None,
                symbol=symbol,
                side="sell",
                context="recovered flatten order",
            )
            filled = order.filled_quantity
            quote_fee, base_fee = split_fee(order)
            if filled == 0 and (quote_fee > 0 or base_fee > 0):
                raise ExchangeError(
                    "recovered flatten sell reported a fee without a fill", code="bad_fill"
                )
            reduction = filled + base_fee
            position = next(
                (p for p in risk.positions(now_ms=now) if p.signal_id == signal_id), None
            )
            fill: Fill | None = None
            fill_key: str | None = None
            if filled > 0:
                if order.average_price is None:
                    raise ExchangeError(
                        "recovered flatten sell reported a fill without an average price",
                        code="bad_fill",
                    )
                fill = Fill(
                    action=FillAction.CLOSE,
                    symbol=symbol,
                    quantity=filled,
                    price=order.average_price,
                    fee=quote_fee,
                    filled_at_ms=now,
                    base_fee=base_fee,
                )
                fill_key = f"flatten:{order.exchange_order_id}:{filled}"
            if position is not None and reduction > position.quantity:
                already_committed = False
                if fill is not None and fill_key is not None:
                    try:
                        already_committed = risk.fill_recorded(fill_key, signal_id, fill)
                    except ApprovalError as exc:
                        raise ExchangeError(
                            f"recovered flatten fill conflicts with risk: {exc}",
                            code="risk_refused",
                        ) from exc
                if not already_committed:
                    raise ExchangeError(
                        "recovered flatten sell filled more than the open position",
                        code="overfilled",
                    )
            _validate_order_quantity(order, expected_quantity, context="recovered flatten order")
            if fill is not None and fill_key is not None:
                try:
                    risk.record_fill(
                        signal_id,
                        fill,
                        now_ms=now,
                        fill_key=fill_key,
                    )
                except (ApprovalError, ValueError) as exc:
                    raise ExchangeError(
                        f"recovered flatten fill was refused by risk: {exc}",
                        code="risk_refused",
                    ) from exc
            requested_raw = event.payload.get("requested_quantity")
            if requested_raw is not None:
                requested = _event_positive_decimal(event.payload, "requested_quantity")
            elif position is not None:
                requested = position.quantity
            else:
                requested = filled
            closed.append(
                ClosedPosition(
                    signal_id=signal_id,
                    symbol=symbol,
                    requested_quantity=requested,
                    filled_quantity=filled,
                    average_price=order.average_price,
                    fee=order.fee,
                    base_fee=base_fee,
                )
            )
            store.append_event(
                OrderEvent(
                    event_intent_id,
                    EventType.FLATTENED,
                    now,
                    {
                        "action": "close",
                        "recovered": True,
                        "client_order_id": client_order_id,
                        "exchange_order_id": order.exchange_order_id,
                        "status": str(order.status),
                        "requested_quantity": str(requested),
                        "filled_quantity": str(filled),
                        "average_price": (
                            None if order.average_price is None else str(order.average_price)
                        ),
                        "fee": str(order.fee),
                        "fee_currency": order.fee_currency,
                        "quote_fee": str(quote_fee),
                        "base_fee": str(base_fee),
                    },
                )
            )
        except ExchangeError as exc:
            _error(
                store,
                now,
                errors,
                event_intent_id=event_intent_id,
                subject=signal_id,
                stage="recover",
                exc=exc,
                payload={
                    "client_order_id": client_order_id,
                    "exchange_order_id": order.exchange_order_id,
                    "symbol": symbol,
                    "status": str(order.status),
                    "filled_quantity": str(order.filled_quantity),
                },
            )
            blocked.add(signal_id)
    return blocked


def _fill_error(exc: Exception) -> ExchangeError:
    if isinstance(exc, ExchangeError):
        return exc
    if isinstance(exc, ApprovalError):
        return ExchangeError(f"flatten fill was refused by risk: {exc}", code="risk_refused")
    return ExchangeError(f"flatten fill was refused: {exc}", code="bad_fill")


def _error(
    store: ExecutionStore,
    now: int,
    errors: list[FlattenError],
    *,
    event_intent_id: str,
    subject: str,
    stage: str,
    exc: ExchangeError,
    payload: dict[str, object] | None = None,
) -> None:
    errors.append(FlattenError(subject=subject, stage=stage, code=exc.code, message=str(exc)))
    event_payload: dict[str, object] = {
        "action": "error",
        "subject": subject,
        "stage": stage,
        "code": exc.code,
        "message": str(exc),
    }
    if payload is not None:
        event_payload.update(payload)
    store.append_event(OrderEvent(event_intent_id, EventType.FLATTENED, now, event_payload))


def _poll(
    adapter: ExchangeAdapter,
    order: ExchangeOrder,
    config: ExecutionConfig,
    *,
    client_order_id: str,
    symbol: str,
    quantity: Decimal,
    clock: Callable[[], int],
    sleep: Callable[[float], None],
) -> tuple[ExchangeOrder, bool]:
    deadline = clock() + config.order_timeout_ms
    max_attempts = max(1, config.order_timeout_ms // config.poll_interval_ms)
    exchange_order_id = order.exchange_order_id

    def validate(snapshot: ExchangeOrder) -> None:
        _validate_order_identity(
            snapshot,
            client_order_id=client_order_id,
            exchange_order_id=exchange_order_id,
            symbol=symbol,
            side="sell",
            context="flatten order",
        )
        _validate_order_quantity(snapshot, quantity, context="flatten order")

    latest = order
    attempts = 0
    while not latest.terminal and attempts < max_attempts:
        if clock() >= deadline:
            break
        sleep(config.poll_interval_ms / 1000)
        attempts += 1
        fetched = adapter.fetch_order(exchange_order_id, symbol)
        validate(fetched)
        latest = fetched
    return latest, not latest.terminal


def flatten(
    risk: RiskService,
    store: ExecutionStore,
    adapter: ExchangeAdapter,
    config: ExecutionConfig,
    confirmation: str,
    *,
    clock: Callable[[], int],
    sleep: Callable[[float], None] = time.sleep,
) -> FlattenResult:
    if confirmation != FLATTEN_PHRASE:
        raise IntentError(f'flatten requires the exact phrase "{FLATTEN_PHRASE}"')

    now = clock()
    reporter = FillReporter(risk, store)
    canceled: list[str] = []
    timed_out: list[str] = []
    skipped: list[str] = []
    skipped_reasons: list[tuple[str, str]] = []
    errors: list[FlattenError] = []
    closed: list[ClosedPosition] = []

    try:
        open_orders = adapter.open_orders()
    except ExchangeError as exc:
        _error(
            store,
            now,
            errors,
            event_intent_id="nx-flatten",
            subject="open_orders",
            stage="open_orders",
            exc=exc,
        )
        open_orders = []

    for order in open_orders:
        intent = store.get_intent(order.client_order_id)
        event_intent_id = (
            order.client_order_id if intent is not None else f"nx-unknown-{order.client_order_id}"
        )
        try:
            canceled_order = adapter.cancel_order(order.exchange_order_id, order.symbol)
        except ExchangeError as exc:
            _error(
                store,
                now,
                errors,
                event_intent_id=event_intent_id,
                subject=order.client_order_id,
                stage="cancel",
                exc=exc,
                payload={
                    "client_order_id": order.client_order_id,
                    "exchange_order_id": order.exchange_order_id,
                    "symbol": order.symbol,
                },
            )
            continue
        try:
            _validate_order_identity(
                canceled_order,
                client_order_id=order.client_order_id,
                exchange_order_id=order.exchange_order_id,
                symbol=order.symbol,
                side=order.side,
                context="canceled order",
            )
            _validate_order_quantity(canceled_order, order.quantity, context="canceled order")
        except ExchangeError as exc:
            _error(
                store,
                now,
                errors,
                event_intent_id=event_intent_id,
                subject=order.client_order_id,
                stage="cancel_apply",
                exc=exc,
                payload={
                    "client_order_id": order.client_order_id,
                    "exchange_order_id": order.exchange_order_id,
                    "symbol": order.symbol,
                },
            )
            continue
        if canceled_order.status is OrderStatus.OPEN:
            _error(
                store,
                now,
                errors,
                event_intent_id=event_intent_id,
                subject=order.client_order_id,
                stage="cancel_apply",
                exc=ExchangeError(
                    "open order is still open after cancel",
                    code="still_open",
                ),
                payload={
                    "client_order_id": order.client_order_id,
                    "exchange_order_id": order.exchange_order_id,
                    "symbol": order.symbol,
                },
            )
            continue
        canceled.append(order.client_order_id)
        if intent is not None:
            try:
                reporter.apply(intent, canceled_order, now_ms=now)
            except (ExchangeError, ApprovalError, ValueError) as exc:
                _error(
                    store,
                    now,
                    errors,
                    event_intent_id=event_intent_id,
                    subject=order.client_order_id,
                    stage="cancel_apply",
                    exc=_fill_error(exc),
                    payload={
                        "client_order_id": order.client_order_id,
                        "exchange_order_id": order.exchange_order_id,
                        "symbol": order.symbol,
                    },
                )
        else:
            store.append_event(
                OrderEvent(
                    f"nx-unknown-{order.client_order_id}",
                    EventType.FLATTENED,
                    now,
                    {
                        "action": "cancel",
                        "client_order_id": order.client_order_id,
                        "exchange_order_id": order.exchange_order_id,
                    },
                )
            )

    blocked_signals = _recover_flatten_sells(
        risk,
        store,
        adapter,
        now,
        errors=errors,
        closed=closed,
    )
    try:
        balances = adapter.balances()
    except ExchangeError as exc:
        _error(
            store,
            now,
            errors,
            event_intent_id="nx-flatten",
            subject="balances",
            stage="balances",
            exc=exc,
        )
        return FlattenResult(
            canceled=tuple(canceled),
            closed=tuple(closed),
            timed_out=tuple(timed_out),
            skipped=tuple(skipped),
            skipped_reasons=tuple(skipped_reasons),
            errors=tuple(errors),
        )
    for position in risk.positions(now_ms=now):
        if position.signal_id in blocked_signals:
            _skip(
                store,
                now,
                position,
                skipped,
                skipped_reasons,
                "recovery_failed",
                {"risk_quantity": str(position.quantity)},
            )
            continue
        base = position.symbol.split("/")[0]
        available = balances.get(base, Decimal(0))
        quantity = min(position.quantity, available)
        if quantity <= 0:
            _skip(
                store,
                now,
                position,
                skipped,
                skipped_reasons,
                "no_exchange_balance",
                {
                    "risk_quantity": str(position.quantity),
                    "exchange_quantity": str(available),
                },
            )
            continue

        try:
            filters = adapter.fetch_symbol_filters(position.symbol)
        except ExchangeError as exc:
            _skip(
                store,
                now,
                position,
                skipped,
                skipped_reasons,
                "symbol_filters",
                {
                    "detail": exc.code,
                    "risk_quantity": str(position.quantity),
                    "exchange_quantity": str(available),
                },
            )
            continue

        sellable = quantity
        if filters.max_quantity is not None:
            sellable = min(sellable, filters.max_quantity)
        sellable = floor_to_step(sellable, filters.quantity_step)
        if sellable <= 0:
            _skip(
                store,
                now,
                position,
                skipped,
                skipped_reasons,
                "min_quantity",
                {
                    "reasons": ["min_quantity"],
                    "risk_quantity": str(position.quantity),
                    "exchange_quantity": str(available),
                    "sell_quantity": str(sellable),
                    "quantity_step": str(filters.quantity_step),
                    "min_quantity": str(filters.min_quantity),
                    "max_quantity": (
                        None if filters.max_quantity is None else str(filters.max_quantity)
                    ),
                    "min_notional": str(filters.min_notional),
                },
            )
            continue

        try:
            ticker = adapter.fetch_ticker(position.symbol)
        except ExchangeError as exc:
            _skip(
                store,
                now,
                position,
                skipped,
                skipped_reasons,
                "market_price",
                {
                    "detail": exc.code,
                    "risk_quantity": str(position.quantity),
                    "exchange_quantity": str(available),
                    "sell_quantity": str(sellable),
                },
            )
            continue
        reference_price = ticker.bid
        if reference_price <= 0:
            _skip(
                store,
                now,
                position,
                skipped,
                skipped_reasons,
                "market_price",
                {
                    "detail": "non_positive_price",
                    "risk_quantity": str(position.quantity),
                    "exchange_quantity": str(available),
                    "sell_quantity": str(sellable),
                    "reference_price": str(reference_price),
                    "ticker_at_ms": ticker.at_ms,
                },
            )
            continue

        reasons = filters.quantity_violations(sellable, reference_price)
        if reasons:
            _skip(
                store,
                now,
                position,
                skipped,
                skipped_reasons,
                reasons[0],
                {
                    "reasons": list(reasons),
                    "risk_quantity": str(position.quantity),
                    "exchange_quantity": str(available),
                    "sell_quantity": str(sellable),
                    "reference_price": str(reference_price),
                    "reference_source": "ticker_bid",
                    "ticker_at_ms": ticker.at_ms,
                    "quantity_step": str(filters.quantity_step),
                    "min_quantity": str(filters.min_quantity),
                    "max_quantity": (
                        None if filters.max_quantity is None else str(filters.max_quantity)
                    ),
                    "min_notional": str(filters.min_notional),
                },
            )
            continue
        quantity = sellable
        attempt = sum(
            1
            for event in store.events_for(intent_id_for(position.signal_id))
            if event.event_type == EventType.FLATTENED and event.payload.get("action") == "sell"
        )
        client_order_id = intent_id_for(f"flatten:{position.signal_id}:{attempt}")
        store.append_event(
            OrderEvent(
                intent_id_for(position.signal_id),
                EventType.FLATTENED,
                now,
                {
                    "action": "sell",
                    "client_order_id": client_order_id,
                    "symbol": position.symbol,
                    "quantity": str(quantity),
                    "attempt": attempt,
                    "signal_id": position.signal_id,
                    "requested_quantity": str(position.quantity),
                },
            )
        )
        position_intent_id = intent_id_for(position.signal_id)
        try:
            order = adapter.create_market_order(position.symbol, "sell", quantity, client_order_id)
        except ExchangeError as exc:
            try:
                order = adapter.fetch_order_by_client_id(position.symbol, client_order_id)
            except ExchangeError as lookup_exc:
                _error(
                    store,
                    now,
                    errors,
                    event_intent_id=position_intent_id,
                    subject=position.signal_id,
                    stage="sell",
                    exc=exc,
                    payload={
                        "client_order_id": client_order_id,
                        "symbol": position.symbol,
                        "lookup_code": lookup_exc.code,
                        "lookup_message": str(lookup_exc),
                    },
                )
                continue
            try:
                _validate_order_identity(
                    order,
                    client_order_id=client_order_id,
                    exchange_order_id=None,
                    symbol=position.symbol,
                    side="sell",
                    context="recovered flatten order",
                )
                _validate_order_quantity(order, quantity, context="recovered flatten order")
            except ExchangeError as validation_exc:
                _error(
                    store,
                    now,
                    errors,
                    event_intent_id=position_intent_id,
                    subject=position.signal_id,
                    stage="sell",
                    exc=validation_exc,
                    payload={
                        "client_order_id": client_order_id,
                        "exchange_order_id": order.exchange_order_id,
                        "symbol": position.symbol,
                    },
                )
                continue
            store.append_event(
                OrderEvent(
                    position_intent_id,
                    EventType.FLATTENED,
                    now,
                    {
                        "action": "sell_recovered",
                        "client_order_id": client_order_id,
                        "exchange_order_id": order.exchange_order_id,
                        "create_code": exc.code,
                        "create_message": str(exc),
                    },
                )
            )
        try:
            order, is_open = _poll(
                adapter,
                order,
                config,
                client_order_id=client_order_id,
                symbol=position.symbol,
                quantity=quantity,
                clock=clock,
                sleep=sleep,
            )
        except ExchangeError as exc:
            _error(
                store,
                now,
                errors,
                event_intent_id=position_intent_id,
                subject=position.signal_id,
                stage="poll",
                exc=exc,
                payload={
                    "client_order_id": client_order_id,
                    "exchange_order_id": order.exchange_order_id,
                    "symbol": position.symbol,
                },
            )
            if exc.code == "wrong_order":
                continue
            is_open = True
        else:
            if is_open:
                timed_out.append(position.signal_id)
        if is_open:
            try:
                canceled_order = adapter.cancel_order(order.exchange_order_id, order.symbol)
            except ExchangeError as exc:
                _error(
                    store,
                    now,
                    errors,
                    event_intent_id=position_intent_id,
                    subject=position.signal_id,
                    stage="sell_cancel",
                    exc=exc,
                    payload={
                        "client_order_id": client_order_id,
                        "exchange_order_id": order.exchange_order_id,
                        "symbol": position.symbol,
                    },
                )
                continue
            try:
                _validate_order_identity(
                    canceled_order,
                    client_order_id=client_order_id,
                    exchange_order_id=order.exchange_order_id,
                    symbol=position.symbol,
                    side="sell",
                    context="flatten order",
                )
                _validate_order_quantity(canceled_order, quantity, context="flatten order")
            except ExchangeError as exc:
                _error(
                    store,
                    now,
                    errors,
                    event_intent_id=position_intent_id,
                    subject=position.signal_id,
                    stage="sell_cancel",
                    exc=exc,
                    payload={
                        "client_order_id": client_order_id,
                        "exchange_order_id": order.exchange_order_id,
                        "symbol": position.symbol,
                    },
                )
                continue
            if canceled_order.status is OrderStatus.OPEN:
                _error(
                    store,
                    now,
                    errors,
                    event_intent_id=position_intent_id,
                    subject=position.signal_id,
                    stage="sell_cancel",
                    exc=ExchangeError(
                        "flatten sell is still open after cancel",
                        code="still_open",
                    ),
                    payload={
                        "client_order_id": client_order_id,
                        "exchange_order_id": order.exchange_order_id,
                        "symbol": position.symbol,
                    },
                )
                continue
            order = canceled_order

        try:
            _validate_order_identity(
                order,
                client_order_id=client_order_id,
                exchange_order_id=None,
                symbol=position.symbol,
                side="sell",
                context="flatten order",
            )
            filled = order.filled_quantity
            quote_fee, base_fee = split_fee(order)
            if filled == 0 and (quote_fee > 0 or base_fee > 0):
                raise ExchangeError("flatten sell reported a fee without a fill", code="bad_fill")
            reduction = filled + base_fee
            if reduction > position.quantity:
                raise ExchangeError(
                    "flatten sell filled more than the open position", code="overfilled"
                )
            _validate_order_quantity(order, quantity, context="flatten order")
            if filled > 0:
                if order.average_price is None:
                    raise ExchangeError(
                        "flatten sell reported a fill without an average price",
                        code="bad_fill",
                    )
                risk.record_fill(
                    position.signal_id,
                    Fill(
                        action=FillAction.CLOSE,
                        symbol=position.symbol,
                        quantity=filled,
                        price=order.average_price,
                        fee=quote_fee,
                        filled_at_ms=now,
                        base_fee=base_fee,
                    ),
                    now_ms=now,
                    fill_key=f"flatten:{order.exchange_order_id}:{filled}",
                )
            closed.append(
                ClosedPosition(
                    signal_id=position.signal_id,
                    symbol=position.symbol,
                    requested_quantity=position.quantity,
                    filled_quantity=filled,
                    average_price=order.average_price,
                    fee=order.fee,
                    base_fee=base_fee,
                )
            )
            store.append_event(
                OrderEvent(
                    position_intent_id,
                    EventType.FLATTENED,
                    now,
                    {
                        "action": "close",
                        "client_order_id": client_order_id,
                        "exchange_order_id": order.exchange_order_id,
                        "status": str(order.status),
                        "requested_quantity": str(position.quantity),
                        "filled_quantity": str(filled),
                        "average_price": (
                            None if order.average_price is None else str(order.average_price)
                        ),
                        "fee": str(order.fee),
                        "fee_currency": order.fee_currency,
                        "quote_fee": str(quote_fee),
                        "base_fee": str(base_fee),
                    },
                )
            )
        except ExchangeError as exc:
            _error(
                store,
                now,
                errors,
                event_intent_id=position_intent_id,
                subject=position.signal_id,
                stage="sell",
                exc=exc,
                payload={
                    "client_order_id": client_order_id,
                    "exchange_order_id": order.exchange_order_id,
                    "symbol": position.symbol,
                    "status": str(order.status),
                    "filled_quantity": str(order.filled_quantity),
                },
            )
        except (ApprovalError, ValueError) as exc:
            _error(
                store,
                now,
                errors,
                event_intent_id=position_intent_id,
                subject=position.signal_id,
                stage="sell",
                exc=_fill_error(exc),
                payload={
                    "client_order_id": client_order_id,
                    "exchange_order_id": order.exchange_order_id,
                    "symbol": position.symbol,
                    "status": str(order.status),
                    "filled_quantity": str(order.filled_quantity),
                },
            )

    return FlattenResult(
        canceled=tuple(canceled),
        closed=tuple(closed),
        timed_out=tuple(timed_out),
        skipped=tuple(skipped),
        skipped_reasons=tuple(skipped_reasons),
        errors=tuple(errors),
    )
