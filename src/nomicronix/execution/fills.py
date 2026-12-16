"""Aggregate exchange fills and report them to the risk engine exactly once.

Spot market orders can fill in pieces, and a canceled order can leave a partial
position behind. ``risk-engine`` v1.1 accepts one positive piece at a time and
consumes the approval only when the pieces add up to the approved quantity, so
this module reports the *increment* on every exchange update, never the
cumulative quantity twice.
"""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal

from nomicronix.execution.models import (
    TERMINAL_STATES,
    EventType,
    ExchangeError,
    ExchangeOrder,
    IntentState,
    OrderEvent,
    OrderIntent,
    OrderStatus,
)
from nomicronix.execution.store import ExecutionStore
from nomicronix.risk_engine.models import Fill, FillAction
from nomicronix.risk_engine.service import RiskService

_ZERO = Decimal(0)


def _symbol_assets(symbol: str) -> tuple[str, str]:
    if "/" not in symbol:
        raise ExchangeError(
            f"symbol {symbol!r} has no quote asset for fee accounting",
            code="unsupported_fee_currency",
        )
    base, quote = symbol.split("/", 1)
    base = base.strip().upper()
    quote = quote.split(":", 1)[0].strip().upper()
    if not base or not quote:
        raise ExchangeError(
            f"symbol {symbol!r} has no quote asset for fee accounting",
            code="unsupported_fee_currency",
        )
    return base, quote


def _fee_currency(order: ExchangeOrder) -> str:
    _, quote = _symbol_assets(order.symbol)
    return (order.fee_currency or quote).strip().upper()


def split_fee(order: ExchangeOrder) -> tuple[Decimal, Decimal]:
    """Split an exchange fee into (quote-asset fee, base-asset fee).

    A missing fee currency keeps the historical behaviour and means the quote
    asset. Any other asset is refused rather than silently valued as quote.
    """
    if order.fee == _ZERO:
        return _ZERO, _ZERO
    base, quote = _symbol_assets(order.symbol)
    currency = _fee_currency(order)
    if currency == quote:
        return order.fee, _ZERO
    if currency == base:
        return _ZERO, order.fee
    raise ExchangeError(
        f"fee currency {currency} is neither {base} nor {quote} for {order.symbol}",
        code="unsupported_fee_currency",
    )


def expire_unconsumed_approval(risk: RiskService, signal_id: str, now_ms: int) -> bool:
    """Void an approval once its execution path is terminally rejected or failed."""
    approval = risk.approval(signal_id)
    if approval is None or approval.consumed_at_ms is not None:
        return False
    risk.expire_approval(signal_id, now_ms=now_ms)
    return True


def _event(
    intent: OrderIntent, event_type: EventType, now_ms: int, payload: dict[str, object]
) -> OrderEvent:
    return OrderEvent(intent.intent_id, event_type, now_ms, payload)


class FillReporter:
    """Turn exchange order updates into risk fills and journal transitions."""

    def __init__(self, risk: RiskService, store: ExecutionStore) -> None:
        self._risk = risk
        self._store = store

    def _terminal_state_and_event(
        self, order: ExchangeOrder, filled: Decimal
    ) -> tuple[IntentState, EventType]:
        if order.status is OrderStatus.REJECTED:
            if filled == 0:
                return IntentState.REJECTED, EventType.REJECTED
            return IntentState.FAILED, EventType.FAILED
        if order.status in (OrderStatus.CANCELED, OrderStatus.EXPIRED):
            return IntentState.CANCELED, EventType.CANCELED
        # A closed order with a short fill is a canceled remainder in disguise.
        return IntentState.CANCELED, EventType.CANCELED

    def apply(self, intent: OrderIntent, order: ExchangeOrder, *, now_ms: int) -> OrderIntent:
        """Apply one exchange snapshot. Safe to call with an unchanged snapshot."""
        if order.client_order_id != intent.intent_id:
            raise ExchangeError("exchange order does not belong to this intent", code="wrong_order")
        if order.symbol != intent.symbol:
            raise ExchangeError("exchange order symbol mismatch", code="wrong_order")
        if order.side != intent.side:
            raise ExchangeError(
                f"exchange order side {order.side!r} does not match intent side {intent.side!r}",
                code="wrong_order",
            )
        if order.quantity != intent.quantity:
            if order.quantity > intent.quantity:
                raise ExchangeError(
                    "exchange order quantity exceeds the approved quantity",
                    code="overfilled",
                )
            raise ExchangeError(
                "exchange order quantity is below the approved quantity",
                code="wrong_order",
            )
        if (
            intent.exchange_order_id is not None
            and order.exchange_order_id != intent.exchange_order_id
        ):
            raise ExchangeError("exchange order id does not match the intent", code="wrong_order")

        previous_order = self._store.get_order(intent.intent_id)
        filled = order.filled_quantity
        if filled < intent.filled_quantity:
            raise ExchangeError(
                "exchange reported a fill below the journaled quantity",
                code="fill_regressed",
            )
        if filled > intent.quantity:
            raise ExchangeError(
                "exchange reported more than the approved quantity", code="overfilled"
            )
        quote_fee, base_fee = split_fee(order)
        if previous_order is None:
            previous_quote_fee = _ZERO
            previous_base_fee = _ZERO
        else:
            if previous_order.fee > _ZERO and _fee_currency(previous_order) != _fee_currency(order):
                raise ExchangeError("exchange fee currency changed", code="bad_fill")
            previous_quote_fee, previous_base_fee = split_fee(previous_order)
        if quote_fee < previous_quote_fee or base_fee < previous_base_fee:
            raise ExchangeError("exchange fee went backwards", code="bad_fill")

        current = intent
        increment = filled - intent.filled_quantity
        approval = self._risk.approval(intent.signal_id)
        risk_filled = intent.filled_quantity
        if approval is not None:
            if approval.symbol != intent.symbol or approval.quantity != intent.quantity:
                raise ExchangeError(
                    "approval does not match the intent symbol and quantity",
                    code="bad_fill",
                )
            risk_filled = approval.filled_quantity
            if risk_filled < intent.filled_quantity:
                raise ExchangeError(
                    "risk approval filled quantity is behind the execution journal",
                    code="bad_fill",
                )
            if risk_filled > filled:
                raise ExchangeError(
                    "exchange reported a fill below the risk-committed quantity",
                    code="fill_regressed",
                )
        risk_increment = filled - risk_filled
        if increment > 0:
            if order.average_price is None:
                raise ExchangeError(
                    "exchange reported a fill without an average price",
                    code="bad_fill",
                )
            previous_average = intent.average_fill_price or _ZERO
            journal_notional = (
                filled * order.average_price - intent.filled_quantity * previous_average
            )
            journal_incremental_price = journal_notional / increment
            if journal_incremental_price <= 0:
                raise ExchangeError("exchange reported a non-positive fill price", code="bad_fill")
            if risk_increment > 0:
                if approval is None:
                    risk_incremental_price = journal_incremental_price
                    quote_fee_increment = quote_fee - previous_quote_fee
                    base_fee_increment = base_fee - previous_base_fee
                else:
                    if (
                        approval.filled_notional is None
                        or approval.filled_quote_fee is None
                        or approval.filled_base_fee is None
                    ):
                        raise ExchangeError(
                            "approval has incomplete legacy fill accounting",
                            code="bad_fill",
                        )
                    risk_notional = filled * order.average_price - approval.filled_notional
                    risk_incremental_price = risk_notional / risk_increment
                    if risk_incremental_price <= 0:
                        raise ExchangeError(
                            "exchange reported a non-positive fill price", code="bad_fill"
                        )
                    quote_fee_increment = quote_fee - approval.filled_quote_fee
                    base_fee_increment = base_fee - approval.filled_base_fee
                if quote_fee_increment < _ZERO or base_fee_increment < _ZERO:
                    raise ExchangeError("exchange fee went backwards", code="bad_fill")
                fee_increment = quote_fee_increment + base_fee_increment
                if base_fee_increment >= risk_increment:
                    raise ExchangeError(
                        "exchange base-asset fee consumed the whole fill increment",
                        code="bad_fill",
                    )
                try:
                    self._risk.record_fill(
                        intent.signal_id,
                        Fill(
                            action=FillAction.OPEN,
                            symbol=intent.symbol,
                            quantity=risk_increment,
                            price=risk_incremental_price,
                            fee=quote_fee_increment,
                            filled_at_ms=now_ms,
                            base_fee=base_fee_increment,
                        ),
                        now_ms=now_ms,
                        fill_key=f"{intent.intent_id}:{filled}",
                    )
                except ValueError as exc:
                    raise ExchangeError(
                        f"risk engine refused fill: {exc}",
                        code="bad_fill",
                    ) from exc
            else:
                quote_fee_increment = _ZERO
                base_fee_increment = _ZERO
                fee_increment = _ZERO
            complete = filled == intent.quantity
            state = IntentState.FILLED if complete else IntentState.SUBMITTED
            event_type = EventType.FILLED if complete else EventType.PARTIALLY_FILLED
            payload: dict[str, object] = {
                "filled_quantity": str(filled),
                "increment_quantity": str(increment),
                "increment_price": str(journal_incremental_price),
                "average_price": str(order.average_price),
                "fee": str(order.fee),
                "fee_currency": order.fee_currency,
                "fee_increment": str(fee_increment),
                "quote_fee_increment": str(quote_fee_increment),
                "base_fee_increment": str(base_fee_increment),
            }
            if risk_filled != intent.filled_quantity:
                payload["recovered_from_risk"] = True
                payload["risk_filled_baseline"] = str(risk_filled)
                payload["risk_increment_quantity"] = str(risk_increment)
                if risk_increment > 0:
                    payload["risk_increment_price"] = str(risk_incremental_price)
            event = _event(intent, event_type, now_ms, payload)
            self._store.update_intent(
                intent.intent_id,
                state=state,
                filled_quantity=filled,
                average_fill_price=order.average_price,
                event=event,
            )
            current = replace(
                intent,
                state=state,
                filled_quantity=filled,
                average_fill_price=order.average_price,
            )

        if order.terminal and current.state not in TERMINAL_STATES:
            state, event_type = self._terminal_state_and_event(order, filled)
            remainder = intent.quantity - filled
            terminal_payload: dict[str, object] = {
                "status": str(order.status),
                "raw_status": order.raw_status,
                "filled_quantity": str(filled),
                "remaining_quantity": str(remainder),
            }
            if remainder > 0:
                # No later fill may use the canceled remainder. The approval may
                # already be expired if a previous replay crashed after expiry
                # but before this terminal update.
                approval = self._risk.approval(intent.signal_id)
                if approval is None or approval.consumed_at_ms is None:
                    self._risk.expire_approval(intent.signal_id, now_ms=now_ms)
                    terminal_payload["expired_quantity"] = str(remainder)
            event = _event(intent, event_type, now_ms, terminal_payload)
            self._store.update_intent(
                intent.intent_id,
                state=state,
                event=event,
            )
            current = replace(current, state=state)

        self._store.put_order(order)
        return current
