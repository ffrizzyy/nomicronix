"""Compare the local journal with the exchange and the risk book.

Reconciliation is mandatory before a live submission. It is deliberately
strict: an order or balance that cannot be explained by the journal blocks new
orders until the owner resolves it. There is no "ignore" switch.
"""

from __future__ import annotations

from decimal import Decimal

from nomicronix.execution.adapter import ExchangeAdapter
from nomicronix.execution.fills import FillReporter, split_fee
from nomicronix.execution.models import (
    EventType,
    ExchangeError,
    ExchangeOrder,
    IntentState,
    OrderEvent,
    OrderIntent,
    Reconciliation,
)
from nomicronix.execution.store import ExecutionStore
from nomicronix.risk_engine.service import RiskService
from nomicronix.risk_engine.store import ApprovalError

_QUOTE_ASSETS = frozenset({"USDT", "USDC", "FDUSD", "BUSD", "TUSD", "DAI"})
_TOLERANCE = Decimal("0.00000001")
_MISMATCH_CODES = frozenset(
    {"wrong_order", "overfilled", "fill_regressed", "bad_fill", "unsupported_fee_currency"}
)


def _quoted_symbol(asset: str) -> str:
    return f"{asset}/USDT"


def _order_mismatch(intent: OrderIntent, order: ExchangeOrder) -> str | None:
    if order.client_order_id != intent.intent_id:
        return f"client order id {order.client_order_id} does not match intent {intent.intent_id}"
    if order.symbol != intent.symbol:
        return f"symbol {order.symbol} does not match intent symbol {intent.symbol}"
    if order.side != intent.side:
        return f"side {order.side} does not match intent side {intent.side}"
    if order.quantity != intent.quantity:
        return f"quantity {order.quantity} does not match intent quantity {intent.quantity}"
    if intent.exchange_order_id is not None and order.exchange_order_id != intent.exchange_order_id:
        return (
            f"exchange order id {order.exchange_order_id} does not match "
            f"intent exchange order id {intent.exchange_order_id}"
        )
    try:
        split_fee(order)
    except ExchangeError as exc:
        return str(exc)
    return None


def reconcile(
    risk: RiskService,
    store: ExecutionStore,
    adapter: ExchangeAdapter,
    now_ms: int,
    *,
    journal_mismatches: bool = True,
    apply: bool = True,
) -> Reconciliation:
    matched: list[str] = []
    missing: list[str] = []
    unknown: list[str] = []
    mismatched: list[str] = []
    unknown_positions: list[str] = []
    detail: list[str] = []
    reporter = FillReporter(risk, store)

    open_orders = adapter.open_orders()
    open_by_client = {order.client_order_id: order for order in open_orders}

    def apply_snapshot(intent: OrderIntent, order: ExchangeOrder) -> None:
        if not apply:
            mismatch = _order_mismatch(intent, order)
            if mismatch is not None:
                mismatched.append(intent.intent_id)
                detail.append(f"mismatched_order: {intent.intent_id} {mismatch}")
                return
            try:
                split_fee(order)
            except ExchangeError as exc:
                mismatched.append(intent.intent_id)
                detail.append(f"mismatched_order: {intent.intent_id} {exc}")
                return
            if order.terminal:
                detail.append(
                    f"pending_order_update: {intent.intent_id} is {order.status} at the exchange"
                )
            else:
                matched.append(intent.intent_id)
            return
        try:
            reporter.apply(intent, order, now_ms=now_ms)
        except ExchangeError as exc:
            if exc.code not in _MISMATCH_CODES:
                raise
            mismatched.append(intent.intent_id)
            detail.append(f"mismatched_order: {intent.intent_id} {exc}")
            return
        except ApprovalError as exc:
            mismatched.append(intent.intent_id)
            detail.append(f"mismatched_order: {intent.intent_id} risk fill refused: {exc}")
            return
        matched.append(intent.intent_id)

    submitted = store.list_intents([IntentState.SUBMITTED])
    for intent in submitted:
        if intent.exchange_order_id is None:
            matched_order = open_by_client.get(intent.intent_id)
            if matched_order is None:
                try:
                    matched_order = adapter.fetch_order_by_client_id(
                        intent.symbol, intent.intent_id
                    )
                except ExchangeError as exc:
                    if exc.code != "unknown_order":
                        raise
                    matched_order = None
            if matched_order is None:
                missing.append(intent.intent_id)
                detail.append(f"missing_order: {intent.intent_id} has no exchange order id")
                continue
            mismatch = _order_mismatch(intent, matched_order)
            if mismatch is not None:
                mismatched.append(intent.intent_id)
                detail.append(f"mismatched_order: {intent.intent_id} {mismatch}")
                continue
            if apply:
                store.update_intent(
                    intent.intent_id,
                    exchange_order_id=matched_order.exchange_order_id,
                    event=OrderEvent(
                        intent.intent_id,
                        EventType.RECONCILED,
                        now_ms,
                        {"attached_exchange_order_id": matched_order.exchange_order_id},
                    ),
                )
            apply_snapshot(intent, matched_order)
            continue
        try:
            order = adapter.fetch_order(intent.exchange_order_id, intent.symbol)
        except ExchangeError as exc:
            if exc.code != "unknown_order":
                raise
            missing.append(intent.intent_id)
            detail.append(f"missing_order: {intent.intent_id} is not at the exchange")
            continue
        mismatch = _order_mismatch(intent, order)
        if mismatch is not None:
            mismatched.append(intent.intent_id)
            detail.append(f"mismatched_order: {intent.intent_id} {mismatch}")
            continue
        apply_snapshot(intent, order)

    submitted_ids = {intent.intent_id for intent in submitted}
    for order in open_orders:
        if order.client_order_id not in submitted_ids:
            unknown.append(order.client_order_id)
            detail.append(f"unknown_order: {order.client_order_id} ({order.exchange_order_id})")

    balances = adapter.balances()
    for asset, amount in balances.items():
        if not isinstance(amount, Decimal) or not amount.is_finite() or amount < 0:
            raise ExchangeError(
                f"exchange reported an invalid balance for {asset}", code="bad_balance"
            )
    positions = risk.positions(now_ms=now_ms)
    position_bases = {position.symbol.split("/")[0] for position in positions}
    for position in positions:
        base = position.symbol.split("/")[0]
        held = balances.get(base, Decimal(0))
        if held + _TOLERANCE < position.quantity:
            unknown_positions.append(position.symbol)
            detail.append(
                f"unknown_position: {position.symbol} risk holds {position.quantity} "
                f"but the exchange holds {held}"
            )
        elif held > position.quantity + _TOLERANCE:
            unknown_positions.append(position.symbol)
            detail.append(
                f"unknown_position: {position.symbol} risk holds {position.quantity} "
                f"but the exchange holds {held} (balance exceeds the risk position)"
            )
    for asset, amount in sorted(balances.items()):
        if asset in _QUOTE_ASSETS or amount <= _TOLERANCE:
            continue
        if asset not in position_bases:
            unknown_positions.append(_quoted_symbol(asset))
            detail.append(
                f"unknown_position: exchange holds {amount} {asset} with no risk position"
            )

    report = Reconciliation(
        matched=tuple(matched),
        unknown_orders=tuple(unknown),
        missing_orders=tuple(missing),
        mismatched_orders=tuple(mismatched),
        unknown_positions=tuple(unknown_positions),
        detail=tuple(detail),
    )

    if journal_mismatches and apply and not report.clean:
        _journal(store, report, now_ms)

    return report


def _journal(store: ExecutionStore, report: Reconciliation, now_ms: int) -> None:
    payload: dict[str, object] = {
        "clean": report.clean,
        "matched": list(report.matched),
        "unknown_orders": list(report.unknown_orders),
        "missing_orders": list(report.missing_orders),
        "mismatched_orders": list(report.mismatched_orders),
        "unknown_positions": list(report.unknown_positions),
        "detail": list(report.detail),
    }
    targets = list(report.missing_orders) + list(report.unknown_orders) + list(
        report.mismatched_orders
    ) or ["nx-reconcile"]
    for target in targets:
        intent_id = target if target.startswith("nx-") else f"nx-unknown-{target}"
        store.append_event(OrderEvent(intent_id, EventType.RECONCILED, now_ms, payload))
