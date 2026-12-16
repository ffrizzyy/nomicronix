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
    intent_id_for,
)
from nomicronix.execution.store import ExecutionStore
from nomicronix.risk_engine.models import Fill, FillAction, Position
from nomicronix.risk_engine.service import RiskService
from nomicronix.risk_engine.sizing import floor_to_step

FLATTEN_PHRASE = "FLATTEN NOW"


@dataclass(frozen=True, slots=True)
class ClosedPosition:
    signal_id: str
    symbol: str
    requested_quantity: Decimal
    filled_quantity: Decimal
    average_price: Decimal | None
    fee: Decimal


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
    clock: Callable[[], int],
    sleep: Callable[[float], None],
) -> tuple[ExchangeOrder, bool]:
    deadline = clock() + config.order_timeout_ms
    max_attempts = max(1, config.order_timeout_ms // config.poll_interval_ms)
    latest = order
    attempts = 0
    while not latest.terminal and attempts < max_attempts:
        if clock() >= deadline:
            break
        sleep(config.poll_interval_ms / 1000)
        attempts += 1
        latest = adapter.fetch_order(order.exchange_order_id, order.symbol)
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
        canceled.append(order.client_order_id)
        if intent is not None:
            try:
                reporter.apply(intent, canceled_order, now_ms=now)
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

    closed: list[ClosedPosition] = []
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
            closed=(),
            timed_out=tuple(timed_out),
            skipped=tuple(skipped),
            skipped_reasons=tuple(skipped_reasons),
            errors=tuple(errors),
        )
    for position in risk.positions(now_ms=now):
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
            order, is_open = _poll(adapter, order, config, clock=clock, sleep=sleep)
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
            is_open = True
        else:
            if is_open:
                timed_out.append(position.signal_id)
        if is_open:
            try:
                order = adapter.cancel_order(order.exchange_order_id, order.symbol)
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

        try:
            if order.client_order_id != client_order_id:
                raise ExchangeError(
                    "flatten order does not belong to this attempt", code="wrong_order"
                )
            if order.symbol != position.symbol:
                raise ExchangeError(
                    "flatten order symbol does not match the position", code="wrong_order"
                )
            if order.side != "sell":
                raise ExchangeError(
                    f"flatten order side {order.side!r} is not sell", code="wrong_order"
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

    return FlattenResult(
        canceled=tuple(canceled),
        closed=tuple(closed),
        timed_out=tuple(timed_out),
        skipped=tuple(skipped),
        skipped_reasons=tuple(skipped_reasons),
        errors=tuple(errors),
    )
