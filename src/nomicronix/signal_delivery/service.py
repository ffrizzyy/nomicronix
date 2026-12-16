"""Risk-gated delivery, outbox retries and paper-trade tracking."""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal
from pathlib import Path

from nomicronix.risk_engine.models import (
    Approval,
    Fill,
    FillAction,
    RiskDecision,
    Side,
    TradeProposal,
    utc_now_ms,
)
from nomicronix.risk_engine.service import RiskService
from nomicronix.risk_engine.store import ApprovalError
from nomicronix.signal_delivery.models import (
    DeliveryAction,
    DeliveryError,
    DeliveryOutcome,
    DeliveryRecord,
    DeliveryStatus,
    InstrumentRules,
    Notification,
    PaperTrade,
    PendingExit,
    PendingOpen,
    RetryOutcome,
    StoreError,
    TickResult,
)
from nomicronix.signal_delivery.render import (
    notification_from_payload,
    render_json,
)
from nomicronix.signal_delivery.signals import load_signals
from nomicronix.signal_delivery.sinks import Sink
from nomicronix.signal_delivery.store import DeliveryStore
from nomicronix.strategy_engine.models import SignalCandidate


class DeliveryService:
    """The only object that turns an approved candidate into an alert and trade."""

    def __init__(
        self,
        risk: RiskService,
        store: DeliveryStore,
        sinks: Sequence[Sink],
        instrument_rules: InstrumentRules,
        *,
        clock: Callable[[], int] = utc_now_ms,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if not sinks:
            raise ValueError("at least one sink is required")
        self._risk = risk
        self._store = store
        self._sinks = tuple(sinks)
        self._instrument_rules = instrument_rules
        self._clock = clock
        self._sleep = sleep

    def _notification(self, signal: SignalCandidate, decision: RiskDecision) -> Notification:
        return Notification(
            signal_id=signal.signal_id,
            strategy_id=signal.strategy_id,
            symbol=signal.symbol,
            timeframe=signal.timeframe,
            side=signal.side.value,
            entry_price=signal.entry_price,
            stop_price=signal.stop_price,
            target_price=signal.target_price,
            confidence=signal.confidence,
            rationale=signal.rationale,
            created_at_ms=signal.created_at_ms,
            expires_at_ms=signal.expires_at_ms,
            approved=decision.approved,
            approved_quantity=decision.approved_quantity,
            approved_notional=decision.approved_notional,
            risk_amount=decision.risk_amount,
            reward_risk=decision.reward_risk,
            reasons=tuple(str(reason.value) for reason in decision.reasons),
        )

    def _send(self, record: DeliveryRecord, action: DeliveryAction) -> DeliveryOutcome:
        try:
            payload = json.loads(record.payload_json)
            if not isinstance(payload, dict):
                raise ValueError("payload must be an object")
            notification = notification_from_payload(payload)
        except (json.JSONDecodeError, KeyError, TypeError, ValueError, ArithmeticError) as exc:
            message = f"stored notification is invalid: {exc}"
            self._store.mark_status(
                record.signal_id,
                DeliveryStatus.FAILED,
                recorded_at_ms=record.recorded_at_ms,
                error=message,
            )
            raise DeliveryError(message) from exc

        for sink in self._sinks:
            try:
                sink.send(notification)
            except DeliveryError as exc:
                self._store.mark_status(
                    record.signal_id,
                    DeliveryStatus.FAILED,
                    recorded_at_ms=record.recorded_at_ms,
                    error=str(exc),
                )
                raise
            except Exception as exc:  # noqa: BLE001 - a sink must never fake delivery
                message = f"{sink.name} sink failed: {exc}"
                self._store.mark_status(
                    record.signal_id,
                    DeliveryStatus.FAILED,
                    recorded_at_ms=record.recorded_at_ms,
                    error=message,
                )
                raise DeliveryError(message) from exc

        self._store.mark_status(
            record.signal_id,
            DeliveryStatus.DELIVERED,
            recorded_at_ms=record.recorded_at_ms,
        )
        updated = self._store.get_delivery(record.signal_id)
        if updated is None:
            raise DeliveryError(f"delivery row disappeared for {record.signal_id}")
        return DeliveryOutcome(record=updated, action=action)

    def _recover_pending_for_send(self, signal_id: str) -> None:
        pending = self._store.get_pending_open(signal_id)
        if pending is None:
            return
        now = self._clock()
        last_mark_ms = self._risk.status(now_ms=now).last_mark_ms
        if now < last_mark_ms:
            raise StoreError(f"pending open {signal_id} cannot recover before the last risk mark")
        self._recover_pending_open(pending, now=now)

    def deliver(self, signal: SignalCandidate, *, now_ms: int | None = None) -> DeliveryOutcome:
        existing = self._store.get_delivery(signal.signal_id)
        if existing is not None:
            if existing.status in {DeliveryStatus.DELIVERED, DeliveryStatus.REJECTED}:
                return DeliveryOutcome(record=existing, action=DeliveryAction.SKIPPED)
            self._recover_pending_for_send(signal.signal_id)
            return self._send(existing, DeliveryAction.RETRIED)

        clock_ms = self._clock()
        if now_ms is None:
            now = min(signal.created_at_ms, clock_ms)
        else:
            now = now_ms
        approval = self._risk.approval(signal.signal_id)
        if approval is None:
            last_mark_ms = self._risk.status(now_ms=now).last_mark_ms
            if now < last_mark_ms <= clock_ms:
                now = last_mark_ms
            if now >= last_mark_ms:
                self._risk.mark({signal.symbol: signal.entry_price}, now_ms=now)
            proposal = TradeProposal(
                signal_id=signal.signal_id,
                strategy_id=signal.strategy_id,
                symbol=signal.symbol,
                side=Side.BUY,
                entry_price=signal.entry_price,
                stop_price=signal.stop_price,
                target_price=signal.target_price,
                confidence=signal.confidence,
                created_at_ms=signal.created_at_ms,
            )
            decision = self._risk.check(
                proposal,
                self._instrument_rules.for_symbol(signal.symbol),
                now_ms=now,
            )
        else:
            stored = self._risk.decision(signal.signal_id)
            if stored is None:
                raise StoreError(
                    f"signal {signal.signal_id} has an approval but no stored risk decision"
                )
            self._validate_recovery(signal, approval, stored)
            decision = stored
        notification = self._notification(signal, decision)
        payload = render_json(notification)

        if not decision.approved:
            record = DeliveryRecord(
                signal_id=signal.signal_id,
                status=DeliveryStatus.REJECTED,
                payload_json=payload,
                recorded_at_ms=now,
            )
            self._store.put_delivery(record)
            return DeliveryOutcome(record=record, action=DeliveryAction.REJECTED)

        if approval is None or approval.filled_quantity == 0:
            self._store.put_pending_open(
                PendingOpen(
                    signal_id=signal.signal_id,
                    payload_json=payload,
                    opened_at_ms=now,
                )
            )
            fill = Fill(
                action=FillAction.OPEN,
                symbol=signal.symbol,
                quantity=decision.approved_quantity,
                price=signal.entry_price,
                fee=Decimal(0),
                filled_at_ms=now,
            )
            self._risk.record_fill(
                signal.signal_id,
                fill,
                now_ms=now,
                fill_key=f"delivery-open:{signal.signal_id}",
            )
        self._validate_open_state(signal, decision, now)

        existing_trade = self._store.get_trade(signal.signal_id)
        if existing_trade is not None:
            if (
                existing_trade.symbol != signal.symbol
                or existing_trade.quantity != decision.approved_quantity
                or existing_trade.entry_price != signal.entry_price
                or existing_trade.stop_price != signal.stop_price
                or existing_trade.target_price != signal.target_price
            ):
                raise StoreError(f"paper trade for {signal.signal_id} does not match the signal")
            trade = existing_trade
        else:
            trade = PaperTrade(
                signal_id=signal.signal_id,
                symbol=signal.symbol,
                quantity=decision.approved_quantity,
                entry_price=signal.entry_price,
                stop_price=signal.stop_price,
                target_price=signal.target_price,
                opened_at_ms=now,
            )
        self._store.put_trade(trade)
        record = DeliveryRecord(
            signal_id=signal.signal_id,
            status=DeliveryStatus.PENDING,
            payload_json=payload,
            recorded_at_ms=now,
        )
        self._store.put_delivery(record)
        self._store.delete_pending_open(signal.signal_id)
        return self._send(record, DeliveryAction.DELIVERED)

    def _validate_recovery(
        self, signal: SignalCandidate, approval: Approval, decision: RiskDecision
    ) -> None:
        if not decision.approved:
            raise StoreError(
                f"signal {signal.signal_id} has an approval but its decision is rejected"
            )
        if (
            decision.signal_id != signal.signal_id
            or approval.symbol != signal.symbol
            or approval.stop_price != signal.stop_price
            or approval.target_price != signal.target_price
            or approval.quantity != decision.approved_quantity
            or approval.notional != decision.approved_notional
            or approval.notional != signal.entry_price * approval.quantity
        ):
            raise StoreError(f"stored approval for {signal.signal_id} does not match the signal")
        if approval.filled_quantity not in (Decimal(0), approval.quantity):
            raise StoreError(
                f"approval for {signal.signal_id} has a partial fill that delivery cannot recover"
            )
        if approval.consumed_at_ms is None and approval.filled_quantity != 0:
            raise StoreError(f"approval for {signal.signal_id} has an inconsistent fill state")
        if approval.consumed_at_ms is not None and approval.filled_quantity != approval.quantity:
            raise StoreError(f"approval for {signal.signal_id} is consumed without a full fill")

    def _validate_open_state(
        self, signal: SignalCandidate, decision: RiskDecision, now: int
    ) -> None:
        approval = self._risk.approval(signal.signal_id)
        if (
            approval is None
            or approval.consumed_at_ms is None
            or approval.filled_quantity != approval.quantity
        ):
            raise StoreError(f"risk fill for {signal.signal_id} did not consume the approval")
        position = next(
            (
                item
                for item in self._risk.positions(now_ms=now)
                if item.signal_id == signal.signal_id
            ),
            None,
        )
        if (
            position is None
            or position.symbol != signal.symbol
            or position.quantity != decision.approved_quantity
            or position.entry_price != signal.entry_price
            or position.stop_price != signal.stop_price
            or position.target_price != signal.target_price
        ):
            raise StoreError(f"risk book has no matching position for {signal.signal_id}")

    def _recover_pending_opens(self, now: int) -> None:
        for pending in self._store.list_pending_opens():
            self._recover_pending_open(pending, now=now)

    def _recover_pending_open(self, pending: PendingOpen, *, now: int) -> None:
        if pending.opened_at_ms > now:
            raise StoreError(f"pending open {pending.signal_id} is in the future")
        try:
            payload = json.loads(pending.payload_json)
            if not isinstance(payload, dict):
                raise ValueError("payload must be an object")
            notification = notification_from_payload(payload)
        except (json.JSONDecodeError, KeyError, TypeError, ValueError, ArithmeticError) as exc:
            raise StoreError(
                f"pending open {pending.signal_id} has an invalid notification payload: {exc}"
            ) from exc
        if notification.signal_id != pending.signal_id:
            raise StoreError(f"pending open {pending.signal_id} payload signal id does not match")
        if not notification.approved:
            raise StoreError(f"pending open {pending.signal_id} payload is not approved")
        approval = self._risk.approval(pending.signal_id)
        if approval is None:
            raise StoreError(f"pending open {pending.signal_id} has no approval")
        if (
            approval.symbol != notification.symbol
            or approval.stop_price != notification.stop_price
            or approval.target_price != notification.target_price
            or approval.quantity != notification.approved_quantity
            or approval.notional != notification.approved_notional
            or approval.notional != notification.entry_price * approval.quantity
        ):
            raise StoreError(f"pending open {pending.signal_id} does not match its approval")
        if approval.filled_quantity not in (Decimal(0), approval.quantity):
            raise StoreError(
                f"pending open {pending.signal_id} has a partial fill that delivery cannot recover"
            )
        if approval.consumed_at_ms is None and approval.filled_quantity != 0:
            raise StoreError(f"pending open {pending.signal_id} has an inconsistent fill state")
        if approval.consumed_at_ms is not None and approval.filled_quantity != approval.quantity:
            raise StoreError(f"pending open {pending.signal_id} is consumed without a full fill")
        trade = PaperTrade(
            signal_id=pending.signal_id,
            symbol=notification.symbol,
            quantity=approval.quantity,
            entry_price=notification.entry_price,
            stop_price=notification.stop_price,
            target_price=notification.target_price,
            opened_at_ms=pending.opened_at_ms,
        )
        existing_trade = self._store.get_trade(pending.signal_id)
        if existing_trade is not None:
            if not existing_trade.is_open:
                raise StoreError(f"paper trade for {pending.signal_id} is already closed")
            if (
                existing_trade.symbol != trade.symbol
                or existing_trade.quantity != trade.quantity
                or existing_trade.entry_price != trade.entry_price
                or existing_trade.stop_price != trade.stop_price
                or existing_trade.target_price != trade.target_price
                or existing_trade.opened_at_ms != trade.opened_at_ms
            ):
                raise StoreError(
                    f"paper trade for {pending.signal_id} does not match the pending open"
                )
            trade = existing_trade
        if approval.filled_quantity == 0:
            try:
                self._risk.record_fill(
                    pending.signal_id,
                    Fill(
                        action=FillAction.OPEN,
                        symbol=trade.symbol,
                        quantity=trade.quantity,
                        price=trade.entry_price,
                        fee=Decimal(0),
                        filled_at_ms=trade.opened_at_ms,
                    ),
                    now_ms=now,
                    fill_key=f"delivery-open:{pending.signal_id}",
                )
            except (ApprovalError, ValueError) as exc:
                raise StoreError(
                    f"risk fill for pending open {pending.signal_id} failed: {exc}"
                ) from exc
        approval = self._risk.approval(pending.signal_id)
        if (
            approval is None
            or approval.consumed_at_ms is None
            or approval.filled_quantity != approval.quantity
        ):
            raise StoreError(f"risk fill for {pending.signal_id} did not consume the approval")
        position = next(
            (
                item
                for item in self._risk.positions(now_ms=now)
                if item.signal_id == pending.signal_id
            ),
            None,
        )
        if (
            position is None
            or position.symbol != trade.symbol
            or position.quantity != trade.quantity
            or position.entry_price != trade.entry_price
            or position.stop_price != trade.stop_price
            or position.target_price != trade.target_price
        ):
            raise StoreError(f"risk book has no matching position for {pending.signal_id}")
        existing_delivery = self._store.get_delivery(pending.signal_id)
        if existing_delivery is not None:
            if existing_delivery.payload_json != pending.payload_json:
                raise StoreError(
                    f"delivery payload for {pending.signal_id} does not match the pending open"
                )
            if existing_delivery.status not in {DeliveryStatus.PENDING, DeliveryStatus.FAILED}:
                raise StoreError(
                    f"delivery for {pending.signal_id} has unexpected status "
                    f"{existing_delivery.status}"
                )
        trade_opened = existing_trade is None
        if trade_opened:
            self._store.put_trade(trade)
        if existing_delivery is None:
            self._store.put_delivery(
                DeliveryRecord(
                    signal_id=pending.signal_id,
                    status=DeliveryStatus.PENDING,
                    payload_json=pending.payload_json,
                    recorded_at_ms=pending.opened_at_ms,
                )
            )
        self._store.delete_pending_open(pending.signal_id)

    def deliver_file(self, path: str | Path) -> list[DeliveryOutcome]:
        outcomes: list[DeliveryOutcome] = []
        failures: list[str] = []
        for signal in load_signals(path):
            try:
                outcomes.append(self.deliver(signal))
            except DeliveryError as exc:
                failures.append(f"{signal.signal_id}: {exc}")
        if failures:
            raise DeliveryError(
                f"{len(failures)} signal delivery(s) failed; rows are queued for retry: "
                + "; ".join(failures)
            )
        return outcomes

    def retry_outbox(
        self, *, max_attempts: int = 3, backoff_ms: int = 1000
    ) -> tuple[RetryOutcome, ...]:
        """Retry pending or failed outbox rows with bounded exponential backoff."""
        if isinstance(max_attempts, bool) or not isinstance(max_attempts, int):
            raise ValueError("max_attempts must be an integer")
        if max_attempts < 1:
            raise ValueError("max_attempts must be positive")
        if isinstance(backoff_ms, bool) or not isinstance(backoff_ms, int):
            raise ValueError("backoff_ms must be an integer")
        if backoff_ms < 0:
            raise ValueError("backoff_ms must not be negative")
        outcomes: list[RetryOutcome] = []
        for record in self._store.all_deliveries():
            if record.status not in {DeliveryStatus.PENDING, DeliveryStatus.FAILED}:
                continue
            self._recover_pending_for_send(record.signal_id)
            attempts = 0
            while attempts < max_attempts:
                attempts += 1
                try:
                    sent = self._send(record, DeliveryAction.RETRIED)
                except DeliveryError as exc:
                    if attempts >= max_attempts:
                        outcomes.append(
                            RetryOutcome(
                                signal_id=record.signal_id,
                                status=DeliveryStatus.FAILED,
                                attempts=attempts,
                                error=str(exc),
                            )
                        )
                        break
                    delay_ms = backoff_ms * (2 ** (attempts - 1))
                    if delay_ms:
                        self._sleep(delay_ms / 1000)
                    continue
                outcomes.append(
                    RetryOutcome(
                        signal_id=sent.record.signal_id,
                        status=sent.record.status,
                        attempts=attempts,
                    )
                )
                break
        return tuple(outcomes)

    def tick(self, prices: Mapping[str, Decimal], *, now_ms: int | None = None) -> TickResult:
        if not prices:
            raise ValueError("at least one price is required")
        for symbol, price in prices.items():
            if not isinstance(symbol, str):
                raise ValueError("price symbol must be a string")
            if not symbol.strip():
                raise ValueError("price symbol must not be empty")
            if not isinstance(price, Decimal):
                raise ValueError(f"price for {symbol} must be a Decimal")
            if not price.is_finite():
                raise ValueError(f"price for {symbol} must be finite")
            if price <= 0:
                raise ValueError(f"price for {symbol} must be positive")

        now = self._clock() if now_ms is None else now_ms
        if isinstance(now, bool) or not isinstance(now, int):
            raise ValueError("tick time must be an integer")
        if now <= 0:
            raise ValueError("tick time must be positive")
        last_mark_ms = self._risk.status(now_ms=now).last_mark_ms
        if now < last_mark_ms:
            raise ValueError(f"tick time {now} is earlier than the last mark {last_mark_ms}")
        self._recover_pending_opens(now)
        closed: list[PaperTrade] = []
        for trade in self._store.open_trades():
            pending = self._store.get_pending_exit(trade.signal_id)
            if pending is None:
                mark = prices.get(trade.symbol)
                if mark is None:
                    continue
                if mark <= trade.stop_price:
                    exit_price = min(trade.stop_price, mark)
                    reason = "stop"
                elif mark >= trade.target_price:
                    exit_price = trade.target_price
                    reason = "target"
                else:
                    continue
                pending = PendingExit(
                    signal_id=trade.signal_id,
                    exit_price=exit_price,
                    exit_reason=reason,
                    closed_at_ms=now,
                    realized_pnl=trade.pnl_at(exit_price),
                )
                self._store.put_pending_exit(pending)
            self._validate_pending_exit(trade, pending, now_ms=now)

            self._risk.record_fill(
                trade.signal_id,
                Fill(
                    action=FillAction.CLOSE,
                    symbol=trade.symbol,
                    quantity=trade.quantity,
                    price=pending.exit_price,
                    fee=Decimal(0),
                    filled_at_ms=pending.closed_at_ms,
                ),
                now_ms=pending.closed_at_ms,
                fill_key=f"delivery-exit:{trade.signal_id}",
            )
            self._store.close_trade(
                trade.signal_id,
                exit_price=pending.exit_price,
                exit_reason=pending.exit_reason,
                closed_at_ms=pending.closed_at_ms,
                realized_pnl=pending.realized_pnl,
            )
            updated = self._store.get_trade(trade.signal_id)
            if updated is not None:
                closed.append(updated)

        self._risk.mark(prices, now_ms=now)
        return TickResult(closed=tuple(closed), still_open=tuple(self._store.open_trades()))

    def _validate_pending_exit(
        self, trade: PaperTrade, pending: PendingExit, *, now_ms: int
    ) -> None:
        if pending.signal_id != trade.signal_id:
            raise StoreError(f"pending exit signal {pending.signal_id} does not match the trade")
        if pending.closed_at_ms <= trade.opened_at_ms:
            raise StoreError(f"pending exit for {trade.signal_id} is not after the trade opened")
        if pending.closed_at_ms > now_ms:
            raise StoreError(f"pending exit for {trade.signal_id} is in the future")
        if pending.exit_reason == "stop":
            if pending.exit_price > trade.stop_price:
                raise StoreError(f"pending stop exit for {trade.signal_id} is above the stop")
        elif pending.exit_price != trade.target_price:
            raise StoreError(f"pending target exit for {trade.signal_id} is not at the target")
        if pending.realized_pnl != trade.pnl_at(pending.exit_price):
            raise StoreError(f"pending exit pnl for {trade.signal_id} does not match the trade")
