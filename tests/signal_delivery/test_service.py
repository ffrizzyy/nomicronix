from decimal import Decimal
from pathlib import Path

import pytest

from nomicronix.signal_delivery.models import (
    DeliveryAction,
    DeliveryError,
    DeliveryStatus,
    Notification,
)
from tests.signal_delivery.fakes import Harness, make_candidate


def test_approved_signal_is_delivered_and_opened(harness: Harness) -> None:
    signal = make_candidate()

    outcome = harness.service.deliver(signal)

    assert outcome.action is DeliveryAction.DELIVERED
    assert outcome.record.status is DeliveryStatus.DELIVERED
    assert harness.sinks[0].sent[0].signal_id == signal.signal_id
    assert harness.sinks[0].sent[0].approved
    trade = harness.delivery_store.get_trade(signal.signal_id)
    assert trade is not None
    assert trade.is_open
    assert trade.quantity == Decimal("1")
    assert harness.risk.status().open_positions == 1
    assert harness.delivery_store.delivery_totals().delivered == 1


def test_rejected_signal_is_recorded_but_not_sent(harness: Harness) -> None:
    signal = make_candidate(stop="97", target="103")

    outcome = harness.service.deliver(signal)

    assert outcome.action is DeliveryAction.REJECTED
    assert outcome.record.status is DeliveryStatus.REJECTED
    assert harness.sinks[0].sent == []
    assert harness.delivery_store.get_trade(signal.signal_id) is None
    assert "reward_risk_too_low" in outcome.record.payload_json
    assert harness.risk.status().open_positions == 0


def test_second_run_skips_an_already_delivered_signal(harness: Harness) -> None:
    signal = make_candidate()
    first = harness.service.deliver(signal)
    second = harness.service.deliver(signal)

    assert first.action is DeliveryAction.DELIVERED
    assert second.action is DeliveryAction.SKIPPED
    assert len(harness.sinks[0].sent) == 1
    assert len(harness.delivery_store.all_trades()) == 1


def test_failed_sink_is_retried_from_the_outbox(harness: Harness) -> None:
    signal = make_candidate()
    harness.sinks[0].fail = True

    with pytest.raises(DeliveryError, match="fake sink failed"):
        harness.service.deliver(signal)

    failed = harness.delivery_store.get_delivery(signal.signal_id)
    assert failed is not None
    assert failed.status is DeliveryStatus.FAILED
    assert len(harness.delivery_store.all_trades()) == 1

    harness.sinks[0].fail = False
    outcome = harness.service.deliver(signal)

    assert outcome.action is DeliveryAction.RETRIED
    assert outcome.record.status is DeliveryStatus.DELIVERED
    assert len(harness.sinks[0].sent) == 1
    assert len(harness.delivery_store.all_trades()) == 1


def test_duplicate_symbol_is_rejected_by_risk(harness: Harness) -> None:
    first = make_candidate(0)
    second = make_candidate(1)
    assert harness.service.deliver(first).action is DeliveryAction.DELIVERED

    outcome = harness.service.deliver(second)

    assert outcome.action is DeliveryAction.REJECTED
    assert "duplicate_position" in outcome.record.payload_json
    assert harness.delivery_store.get_trade(second.signal_id) is None
    assert len(harness.delivery_store.all_trades()) == 1


def test_a_second_allowed_symbol_can_open(harness: Harness) -> None:
    btc = make_candidate(0)
    eth = make_candidate(1, symbol="ETH/USDT")

    assert harness.service.deliver(btc).action is DeliveryAction.DELIVERED
    assert harness.service.deliver(eth).action is DeliveryAction.DELIVERED
    assert harness.risk.status().open_positions == 2


def test_a_signal_checked_late_is_stale(harness: Harness) -> None:
    signal = make_candidate()
    outcome = harness.service.deliver(signal, now_ms=signal.created_at_ms + 600_000)
    assert outcome.action is DeliveryAction.REJECTED
    assert "stale_signal" in outcome.record.payload_json


def test_deliver_uses_a_later_risk_mark_when_it_is_within_the_clock(harness: Harness) -> None:
    signal = make_candidate()
    marked_at = signal.created_at_ms + 60_000
    harness.service.tick({"BTC/USDT": Decimal("105")}, now_ms=marked_at)

    outcome = harness.service.deliver(signal)

    assert outcome.action is DeliveryAction.DELIVERED
    assert harness.risk.status(now_ms=marked_at).last_mark_ms == marked_at


def test_deliver_rejects_a_signal_that_is_stale_at_a_later_risk_mark(harness: Harness) -> None:
    signal = make_candidate()
    marked_at = signal.created_at_ms + 600_000
    harness.service.tick({"BTC/USDT": Decimal("105")}, now_ms=marked_at)

    outcome = harness.service.deliver(signal)

    assert outcome.action is DeliveryAction.REJECTED
    assert "stale_signal" in outcome.record.payload_json
    assert harness.risk.status(now_ms=marked_at).last_mark_ms == marked_at
    assert harness.delivery_store.get_trade(signal.signal_id) is None


def test_deliver_fails_closed_when_the_risk_mark_is_in_the_future(harness: Harness) -> None:
    signal = make_candidate()
    future_mark = harness.clock.now + 600_000
    harness.risk.mark({"BTC/USDT": Decimal("105")}, now_ms=future_mark)

    outcome = harness.service.deliver(signal)

    assert outcome.action is DeliveryAction.REJECTED
    assert "stale_state" in outcome.record.payload_json
    assert harness.risk.status(now_ms=future_mark).last_mark_ms == future_mark
    assert harness.delivery_store.get_trade(signal.signal_id) is None


def test_tick_closes_a_gap_through_the_stop_at_the_worse_price(harness: Harness) -> None:
    signal = make_candidate()
    harness.service.deliver(signal)

    result = harness.service.tick({"BTC/USDT": Decimal("94")}, now_ms=signal.created_at_ms + 60_000)

    assert len(result.closed) == 1
    closed = result.closed[0]
    assert closed.exit_reason == "stop"
    assert closed.exit_price == Decimal("94")
    assert closed.realized_pnl == Decimal("-6")
    assert result.still_open == ()
    assert harness.risk.status().open_positions == 0


def test_tick_closes_at_the_target(harness: Harness) -> None:
    signal = make_candidate()
    harness.service.deliver(signal)

    result = harness.service.tick(
        {"BTC/USDT": Decimal("116")}, now_ms=signal.created_at_ms + 60_000
    )

    assert len(result.closed) == 1
    assert result.closed[0].exit_reason == "target"
    assert result.closed[0].exit_price == Decimal("115")
    assert result.closed[0].realized_pnl == Decimal("15")


def test_tick_keeps_a_trade_open_between_the_levels(harness: Harness) -> None:
    signal = make_candidate()
    harness.service.deliver(signal)

    result = harness.service.tick(
        {"BTC/USDT": Decimal("105")}, now_ms=signal.created_at_ms + 60_000
    )

    assert result.closed == ()
    assert len(result.still_open) == 1


def test_tick_ignores_symbols_without_a_price(harness: Harness) -> None:
    signal = make_candidate()
    harness.service.deliver(signal)

    result = harness.service.tick({"ETH/USDT": Decimal("50")}, now_ms=signal.created_at_ms + 60_000)

    assert result.closed == ()
    assert len(result.still_open) == 1


def test_tick_rejects_empty_or_invalid_prices(harness: Harness) -> None:
    with pytest.raises(ValueError, match="at least one price"):
        harness.service.tick({})
    with pytest.raises(ValueError, match="positive"):
        harness.service.tick({"BTC/USDT": Decimal("0")})


def test_service_requires_a_sink(harness: Harness) -> None:
    from nomicronix.signal_delivery.models import InstrumentRules
    from nomicronix.signal_delivery.service import DeliveryService

    with pytest.raises(ValueError, match="sink"):
        DeliveryService(
            harness.risk,
            harness.delivery_store,
            [],
            InstrumentRules(),
        )


def test_a_corrupt_outbox_payload_is_marked_failed(harness: Harness) -> None:
    from nomicronix.signal_delivery.models import DeliveryRecord

    signal = make_candidate()
    harness.delivery_store.put_delivery(
        DeliveryRecord(
            signal_id=signal.signal_id,
            status=DeliveryStatus.PENDING,
            payload_json="[]",
            recorded_at_ms=signal.created_at_ms,
        )
    )

    with pytest.raises(DeliveryError, match="stored notification is invalid"):
        harness.service.deliver(signal)

    record = harness.delivery_store.get_delivery(signal.signal_id)
    assert record is not None
    assert record.status is DeliveryStatus.FAILED
    assert harness.sinks[0].sent == []
    assert harness.delivery_store.get_trade(signal.signal_id) is None


def test_an_unexpected_sink_error_is_wrapped(harness: Harness) -> None:
    class ExplodingSink:
        name = "exploding"

        def send(self, notification: object) -> None:
            raise RuntimeError("boom")

    from nomicronix.signal_delivery.models import InstrumentRules
    from nomicronix.signal_delivery.service import DeliveryService

    service = DeliveryService(
        harness.risk,
        harness.delivery_store,
        [ExplodingSink()],
        InstrumentRules(),
        clock=harness.clock,
    )
    signal = make_candidate()

    with pytest.raises(DeliveryError, match="exploding sink failed: boom"):
        service.deliver(signal)

    record = harness.delivery_store.get_delivery(signal.signal_id)
    assert record is not None
    assert record.status is DeliveryStatus.FAILED
    assert record.error == "exploding sink failed: boom"


def test_deliver_file_reads_a_strategy_engine_result(harness: Harness, tmp_path: Path) -> None:
    from tests.signal_delivery.fakes import write_signals

    path = write_signals(tmp_path / "signals.json", [make_candidate(), make_candidate(1)])
    outcomes = harness.service.deliver_file(path)
    assert [outcome.action for outcome in outcomes] == [
        DeliveryAction.DELIVERED,
        DeliveryAction.REJECTED,
    ]


def test_deliver_file_keeps_processing_later_signals_after_a_sink_failure(
    harness: Harness, tmp_path: Path
) -> None:
    from nomicronix.signal_delivery.models import InstrumentRules
    from nomicronix.signal_delivery.service import DeliveryService
    from tests.signal_delivery.fakes import write_signals

    class FailOnceSink:
        name = "fail-once"

        def __init__(self) -> None:
            self.failed = False
            self.sent: list[Notification] = []

        def send(self, notification: Notification) -> None:
            if not self.failed:
                self.failed = True
                raise DeliveryError("sink down once")
            self.sent.append(notification)

    sink = FailOnceSink()
    service = DeliveryService(
        harness.risk,
        harness.delivery_store,
        [sink],
        InstrumentRules(),
        clock=harness.clock,
    )
    first = make_candidate(0)
    second = make_candidate(1)
    path = write_signals(tmp_path / "signals.json", [first, second])

    with pytest.raises(DeliveryError, match="1 signal delivery"):
        service.deliver_file(path)

    first_record = harness.delivery_store.get_delivery(first.signal_id)
    second_record = harness.delivery_store.get_delivery(second.signal_id)
    assert first_record is not None and first_record.status is DeliveryStatus.FAILED
    assert second_record is not None and second_record.status is DeliveryStatus.REJECTED
    assert "duplicate_position" in second_record.payload_json
    assert sink.sent == []
    assert len(harness.delivery_store.all_trades()) == 1

    retried = service.retry_outbox(max_attempts=1)
    assert [item.signal_id for item in retried] == [first.signal_id]
    assert [item.signal_id for item in sink.sent] == [first.signal_id]
    totals = harness.delivery_store.delivery_totals()
    assert totals.delivered == 1
    assert totals.rejected == 1


def test_replay_after_a_crash_before_the_risk_fill_recovers_the_delivery(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    signal = make_candidate()

    def crash(*args: object, **kwargs: object) -> None:
        raise RuntimeError("simulated crash before the risk fill")

    monkeypatch.setattr(harness.risk, "record_fill", crash)
    with pytest.raises(RuntimeError, match="simulated crash"):
        harness.service.deliver(signal)
    monkeypatch.undo()

    approval = harness.risk.approval(signal.signal_id)
    assert approval is not None
    assert approval.filled_quantity == 0
    assert approval.consumed_at_ms is None
    assert harness.delivery_store.get_trade(signal.signal_id) is None
    assert harness.delivery_store.get_delivery(signal.signal_id) is None

    outcome = harness.service.deliver(signal)

    assert outcome.action is DeliveryAction.DELIVERED
    assert len(harness.sinks[0].sent) == 1
    assert len(harness.risk.positions()) == 1
    assert len(harness.delivery_store.all_trades()) == 1
    assert harness.delivery_store.delivery_totals().delivered == 1


def test_replay_after_a_crash_before_the_paper_trade_recovers(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    signal = make_candidate()

    def crash(trade: object) -> None:
        raise RuntimeError("simulated crash before the paper trade")

    monkeypatch.setattr(harness.delivery_store, "put_trade", crash)
    with pytest.raises(RuntimeError, match="simulated crash"):
        harness.service.deliver(signal)
    monkeypatch.undo()

    approval = harness.risk.approval(signal.signal_id)
    assert approval is not None
    assert approval.consumed_at_ms is not None
    assert len(harness.risk.positions()) == 1
    assert harness.delivery_store.get_trade(signal.signal_id) is None
    assert harness.delivery_store.get_delivery(signal.signal_id) is None

    outcome = harness.service.deliver(signal)

    assert outcome.action is DeliveryAction.DELIVERED
    assert len(harness.sinks[0].sent) == 1
    assert len(harness.risk.positions()) == 1
    assert len(harness.delivery_store.all_trades()) == 1
    assert harness.delivery_store.delivery_totals().delivered == 1


def test_replay_after_a_crash_before_the_outbox_row_recovers(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    signal = make_candidate()

    def crash(record: object) -> None:
        raise RuntimeError("simulated crash before the outbox row")

    monkeypatch.setattr(harness.delivery_store, "put_delivery", crash)
    with pytest.raises(RuntimeError, match="simulated crash"):
        harness.service.deliver(signal)
    monkeypatch.undo()

    assert harness.delivery_store.get_trade(signal.signal_id) is not None
    assert harness.delivery_store.get_delivery(signal.signal_id) is None

    outcome = harness.service.deliver(signal)

    assert outcome.action is DeliveryAction.DELIVERED
    assert len(harness.sinks[0].sent) == 1
    assert len(harness.risk.positions()) == 1
    assert len(harness.delivery_store.all_trades()) == 1


def test_recovery_fails_closed_when_the_approval_is_inconsistent(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    from nomicronix.signal_delivery.models import StoreError

    signal = make_candidate()

    def crash(*args: object, **kwargs: object) -> None:
        raise RuntimeError("simulated crash before the risk fill")

    monkeypatch.setattr(harness.risk, "record_fill", crash)
    with pytest.raises(RuntimeError, match="simulated crash"):
        harness.service.deliver(signal)
    monkeypatch.undo()
    harness.risk.expire_approval(signal.signal_id, now_ms=signal.created_at_ms + 1)

    with pytest.raises(StoreError, match="consumed without a full fill"):
        harness.service.deliver(signal)

    assert harness.risk.positions() == ()
    assert harness.delivery_store.get_trade(signal.signal_id) is None
    assert harness.delivery_store.get_delivery(signal.signal_id) is None
    assert harness.sinks[0].sent == []


def test_recovery_fails_closed_when_the_signal_entry_changed_after_approval(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    from nomicronix.signal_delivery.models import StoreError

    signal = make_candidate()

    def crash(*args: object, **kwargs: object) -> None:
        raise RuntimeError("simulated crash before the risk fill")

    monkeypatch.setattr(harness.risk, "record_fill", crash)
    with pytest.raises(RuntimeError, match="simulated crash"):
        harness.service.deliver(signal)
    monkeypatch.undo()

    changed = make_candidate(entry="101")
    with pytest.raises(StoreError, match="does not match the signal"):
        harness.service.deliver(changed)

    assert harness.risk.positions() == ()
    assert harness.delivery_store.get_trade(signal.signal_id) is None
    assert harness.delivery_store.get_delivery(signal.signal_id) is None
    assert harness.sinks[0].sent == []


def test_delivery_fails_closed_when_the_risk_position_does_not_match_the_signal(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    from nomicronix.risk_engine.models import Position
    from nomicronix.signal_delivery.models import StoreError

    signal = make_candidate()

    def misplaced(*args: object, **kwargs: object) -> tuple[Position, ...]:
        return (
            Position(
                symbol=signal.symbol,
                quantity=Decimal("1"),
                entry_price=Decimal("99"),
                stop_price=signal.stop_price,
                target_price=signal.target_price,
                current_price=signal.entry_price,
                opened_at_ms=signal.created_at_ms,
                signal_id=signal.signal_id,
            ),
        )

    monkeypatch.setattr(harness.risk, "positions", misplaced)
    with pytest.raises(StoreError, match="no matching position"):
        harness.service.deliver(signal)

    assert harness.delivery_store.get_trade(signal.signal_id) is None
    assert harness.delivery_store.get_delivery(signal.signal_id) is None
    assert harness.sinks[0].sent == []


def test_tick_replay_after_a_crash_before_closing_the_trade_is_safe(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    signal = make_candidate()
    harness.service.deliver(signal)
    close_at = signal.created_at_ms + 60_000

    def crash(*args: object, **kwargs: object) -> None:
        raise RuntimeError("simulated crash before closing the trade")

    monkeypatch.setattr(harness.delivery_store, "close_trade", crash)
    with pytest.raises(RuntimeError, match="simulated crash"):
        harness.service.tick({"BTC/USDT": Decimal("116")}, now_ms=close_at)
    monkeypatch.undo()

    assert harness.risk.status().open_positions == 0
    trade = harness.delivery_store.get_trade(signal.signal_id)
    assert trade is not None
    assert trade.is_open

    result = harness.service.tick({"BTC/USDT": Decimal("116")}, now_ms=close_at)

    assert len(result.closed) == 1
    assert result.closed[0].exit_reason == "target"
    assert len(harness.risk.positions()) == 0
    assert harness.delivery_store.get_pending_exit(signal.signal_id) is None


def test_tick_replay_after_a_crash_uses_the_persisted_exit_if_the_mark_changes(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    signal = make_candidate()
    harness.service.deliver(signal)
    close_at = signal.created_at_ms + 60_000

    def crash(*args: object, **kwargs: object) -> None:
        raise RuntimeError("simulated crash before closing the trade")

    monkeypatch.setattr(harness.delivery_store, "close_trade", crash)
    with pytest.raises(RuntimeError, match="simulated crash"):
        harness.service.tick({"BTC/USDT": Decimal("94")}, now_ms=close_at)
    monkeypatch.undo()

    assert harness.risk.status().open_positions == 0
    pending = harness.delivery_store.get_pending_exit(signal.signal_id)
    assert pending is not None
    assert pending.exit_price == Decimal("94")
    assert pending.exit_reason == "stop"

    result = harness.service.tick({"BTC/USDT": Decimal("105")}, now_ms=close_at + 60_000)

    assert len(result.closed) == 1
    closed = result.closed[0]
    assert closed.exit_reason == "stop"
    assert closed.exit_price == Decimal("94")
    assert closed.closed_at_ms == close_at
    assert closed.realized_pnl == Decimal("-6")
    assert harness.risk.positions() == ()
    assert harness.delivery_store.get_pending_exit(signal.signal_id) is None


def test_tick_replay_after_a_crash_before_the_risk_fill_uses_the_persisted_exit(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    signal = make_candidate()
    harness.service.deliver(signal)
    close_at = signal.created_at_ms + 60_000

    def crash(*args: object, **kwargs: object) -> None:
        raise RuntimeError("simulated crash before the risk fill")

    monkeypatch.setattr(harness.risk, "record_fill", crash)
    with pytest.raises(RuntimeError, match="simulated crash"):
        harness.service.tick({"BTC/USDT": Decimal("94")}, now_ms=close_at)
    monkeypatch.undo()

    assert harness.risk.status().open_positions == 1
    trade = harness.delivery_store.get_trade(signal.signal_id)
    assert trade is not None and trade.is_open
    pending = harness.delivery_store.get_pending_exit(signal.signal_id)
    assert pending is not None
    assert pending.exit_price == Decimal("94")

    result = harness.service.tick({"BTC/USDT": Decimal("105")}, now_ms=close_at + 60_000)

    assert len(result.closed) == 1
    assert result.closed[0].exit_price == Decimal("94")
    assert result.closed[0].exit_reason == "stop"
    assert harness.risk.positions() == ()
    assert harness.delivery_store.get_pending_exit(signal.signal_id) is None


class _FlakySink:
    def __init__(self, outcomes: list[bool]) -> None:
        self.name = "flaky"
        self.outcomes = outcomes
        self.sent: list[object] = []

    def send(self, notification: object) -> None:
        if not self.outcomes.pop(0):
            raise DeliveryError("temporary outage")
        self.sent.append(notification)


def test_retry_outbox_recovers_after_a_transient_sink_failure() -> None:
    from tests.signal_delivery.fakes import build_harness

    sink = _FlakySink([False, False, True])
    harness = build_harness(sinks=(sink,))  # type: ignore[arg-type]
    try:
        signal = make_candidate()
        with pytest.raises(DeliveryError, match="temporary outage"):
            harness.service.deliver(signal)
        assert harness.delivery_store.get_delivery(signal.signal_id).status is DeliveryStatus.FAILED

        outcomes = harness.service.retry_outbox(max_attempts=3, backoff_ms=500)

        assert len(outcomes) == 1
        assert outcomes[0].signal_id == signal.signal_id
        assert outcomes[0].status is DeliveryStatus.DELIVERED
        assert outcomes[0].attempts == 2
        assert outcomes[0].error is None
        assert harness.sleep_calls == [0.5]
        assert len(sink.sent) == 1
        delivery = harness.delivery_store.get_delivery(signal.signal_id)
        assert delivery is not None
        assert delivery.status is DeliveryStatus.DELIVERED
    finally:
        harness.close()


def test_retry_outbox_is_bounded_and_uses_exponential_backoff(harness: Harness) -> None:
    signal = make_candidate()
    harness.sinks[0].fail = True
    with pytest.raises(DeliveryError, match="fake sink failed"):
        harness.service.deliver(signal)
    harness.sleep_calls.clear()

    outcomes = harness.service.retry_outbox(max_attempts=3, backoff_ms=100)

    assert len(outcomes) == 1
    assert outcomes[0].status is DeliveryStatus.FAILED
    assert outcomes[0].attempts == 3
    assert outcomes[0].error == "fake sink failed"
    assert harness.sleep_calls == [0.1, 0.2]
    assert harness.sinks[0].sent == []
    delivery = harness.delivery_store.get_delivery(signal.signal_id)
    assert delivery is not None
    assert delivery.status is DeliveryStatus.FAILED


def test_retry_outbox_skips_terminal_rows_and_keeps_going_after_a_failure(
    harness: Harness,
) -> None:
    from dataclasses import replace

    from nomicronix.signal_delivery.models import DeliveryRecord
    from nomicronix.signal_delivery.render import render_json
    from tests.signal_delivery.fakes import make_notification

    class _SelectiveSink:
        name = "selective"

        def __init__(self) -> None:
            self.sent: list[object] = []

        def send(self, notification: Notification) -> None:
            if notification.signal_id == "sig-fail":
                raise DeliveryError("still down")
            self.sent.append(notification)

    signal = make_candidate()
    harness.service.deliver(signal)
    rejected_signal = make_candidate(1, symbol="ETH/USDT", stop="97", target="103")
    harness.service.deliver(rejected_signal)
    notification = make_notification()
    for signal_id, status, at_ms in (
        ("sig-fail", DeliveryStatus.PENDING, 1),
        ("sig-ok", DeliveryStatus.PENDING, 2),
    ):
        harness.delivery_store.put_delivery(
            DeliveryRecord(
                signal_id=signal_id,
                status=status,
                payload_json=render_json(replace(notification, signal_id=signal_id)),
                recorded_at_ms=at_ms,
            )
        )
    selective = _SelectiveSink()
    from nomicronix.signal_delivery.models import InstrumentRules
    from nomicronix.signal_delivery.service import DeliveryService

    service = DeliveryService(
        harness.risk,
        harness.delivery_store,
        [selective],
        InstrumentRules(),
        clock=harness.clock,
        sleep=lambda seconds: harness.sleep_calls.append(seconds),
    )
    harness.sleep_calls.clear()

    outcomes = service.retry_outbox(max_attempts=2, backoff_ms=0)

    by_signal = {outcome.signal_id: outcome for outcome in outcomes}
    assert set(by_signal) == {"sig-fail", "sig-ok"}
    assert by_signal["sig-fail"].status is DeliveryStatus.FAILED
    assert by_signal["sig-fail"].attempts == 2
    assert by_signal["sig-ok"].status is DeliveryStatus.DELIVERED
    assert by_signal["sig-ok"].attempts == 1
    assert harness.sleep_calls == []
    assert len(selective.sent) == 1
    assert harness.delivery_store.get_delivery(signal.signal_id).status is DeliveryStatus.DELIVERED
    assert (
        harness.delivery_store.get_delivery(rejected_signal.signal_id).status
        is DeliveryStatus.REJECTED
    )


def test_retry_outbox_rejects_invalid_parameters(harness: Harness) -> None:
    with pytest.raises(ValueError, match="max_attempts"):
        harness.service.retry_outbox(max_attempts=0)
    with pytest.raises(ValueError, match="backoff_ms"):
        harness.service.retry_outbox(backoff_ms=-1)


def test_a_future_dated_signal_is_rejected_by_risk(harness: Harness) -> None:
    from tests.signal_delivery.fakes import HOUR_MS

    signal = make_candidate(start_ms=harness.clock.now + HOUR_MS)

    outcome = harness.service.deliver(signal)

    assert outcome.action is DeliveryAction.REJECTED
    assert "stale_signal" in outcome.record.payload_json
    assert harness.sinks[0].sent == []
    assert harness.delivery_store.get_trade(signal.signal_id) is None
    assert harness.risk.status().open_positions == 0


def test_tick_rejects_a_backward_time_before_mutating(harness: Harness) -> None:
    signal = make_candidate()
    harness.service.deliver(signal)
    at_ms = signal.created_at_ms + 60_000
    harness.service.tick({"BTC/USDT": Decimal("105")}, now_ms=at_ms)

    with pytest.raises(ValueError, match="earlier than the last mark"):
        harness.service.tick({"BTC/USDT": Decimal("94")}, now_ms=at_ms - 30_000)

    trade = harness.delivery_store.get_trade(signal.signal_id)
    assert trade is not None and trade.is_open
    assert harness.delivery_store.get_pending_exit(signal.signal_id) is None
    assert harness.risk.status().open_positions == 1


@pytest.mark.parametrize("price", ["nan", "inf", "-inf"])
def test_tick_rejects_non_finite_prices_without_mutating(harness: Harness, price: str) -> None:
    signal = make_candidate()
    harness.service.deliver(signal)

    with pytest.raises(ValueError, match="finite"):
        harness.service.tick({"BTC/USDT": Decimal(price)}, now_ms=signal.created_at_ms + 60_000)

    trade = harness.delivery_store.get_trade(signal.signal_id)
    assert trade is not None and trade.is_open
    assert harness.delivery_store.get_pending_exit(signal.signal_id) is None
    assert harness.risk.status().open_positions == 1


def test_tick_and_retry_reject_wrongly_typed_arguments(harness: Harness) -> None:
    with pytest.raises(ValueError, match="Decimal"):
        harness.service.tick({"BTC/USDT": "100"})  # type: ignore[dict-item]
    with pytest.raises(ValueError, match="integer"):
        harness.service.tick({"BTC/USDT": Decimal("100")}, now_ms=True)
    with pytest.raises(ValueError, match="integer"):
        harness.service.retry_outbox(max_attempts=True)
    with pytest.raises(ValueError, match="integer"):
        harness.service.retry_outbox(backoff_ms="100")  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("exit_price", "exit_reason", "closed_at_ms", "realized_pnl", "message"),
    [
        ("115", "target", None, "999", "pnl"),
        ("115", "target", 1, "15", "opened"),
        ("110", "target", None, "10", "target"),
        ("96", "stop", None, "-4", "stop"),
    ],
)
def test_tick_fails_closed_on_an_inconsistent_pending_exit(
    harness: Harness,
    exit_price: str,
    exit_reason: str,
    closed_at_ms: int | None,
    realized_pnl: str,
    message: str,
) -> None:
    from nomicronix.signal_delivery.models import PendingExit, StoreError

    signal = make_candidate()
    harness.service.deliver(signal)
    at_ms = signal.created_at_ms + 60_000
    pending = PendingExit(
        signal_id=signal.signal_id,
        exit_price=Decimal(exit_price),
        exit_reason=exit_reason,
        closed_at_ms=at_ms if closed_at_ms is None else closed_at_ms,
        realized_pnl=Decimal(realized_pnl),
    )
    harness.delivery_store.put_pending_exit(pending)

    with pytest.raises(StoreError, match=message):
        harness.service.tick({"BTC/USDT": Decimal("105")}, now_ms=at_ms)

    trade = harness.delivery_store.get_trade(signal.signal_id)
    assert trade is not None and trade.is_open
    assert harness.risk.status().open_positions == 1


def test_tick_fails_closed_on_a_future_dated_pending_exit(harness: Harness) -> None:
    from nomicronix.signal_delivery.models import PendingExit, StoreError

    signal = make_candidate()
    harness.service.deliver(signal)
    at_ms = signal.created_at_ms + 60_000
    pending = PendingExit(
        signal_id=signal.signal_id,
        exit_price=Decimal("115"),
        exit_reason="target",
        closed_at_ms=at_ms + 1,
        realized_pnl=Decimal("15"),
    )
    harness.delivery_store.put_pending_exit(pending)

    with pytest.raises(StoreError, match="future"):
        harness.service.tick({"BTC/USDT": Decimal("105")}, now_ms=at_ms)

    trade = harness.delivery_store.get_trade(signal.signal_id)
    assert trade is not None and trade.is_open
    assert harness.risk.status().open_positions == 1


def test_tick_recovers_a_pending_open_after_a_crash_before_the_risk_fill(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    signal = make_candidate()

    def crash(*args: object, **kwargs: object) -> None:
        raise RuntimeError("simulated crash before the risk fill")

    monkeypatch.setattr(harness.risk, "record_fill", crash)
    with pytest.raises(RuntimeError, match="simulated crash"):
        harness.service.deliver(signal)
    monkeypatch.undo()

    assert harness.risk.positions() == ()
    assert harness.delivery_store.get_trade(signal.signal_id) is None
    assert harness.delivery_store.get_delivery(signal.signal_id) is None
    assert [item.signal_id for item in harness.delivery_store.list_pending_opens()] == [
        signal.signal_id
    ]

    at_ms = signal.created_at_ms + 60_000
    result = harness.service.tick({"BTC/USDT": Decimal("105")}, now_ms=at_ms)

    assert result.closed == ()
    assert len(result.still_open) == 1
    assert result.still_open[0].signal_id == signal.signal_id
    assert harness.delivery_store.list_pending_opens() == []
    assert harness.delivery_store.get_trade(signal.signal_id) is not None
    record = harness.delivery_store.get_delivery(signal.signal_id)
    assert record is not None
    assert record.status is DeliveryStatus.PENDING
    assert harness.risk.status(now_ms=at_ms).open_positions == 1

    retried = harness.service.retry_outbox()
    assert [item.signal_id for item in retried] == [signal.signal_id]
    assert [item.signal_id for item in harness.sinks[0].sent] == [signal.signal_id]
    assert harness.delivery_store.delivery_totals().delivered == 1


def test_tick_recovers_a_pending_open_before_the_trade_and_closes_on_the_same_tick(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    signal = make_candidate()

    def crash(trade: object) -> None:
        raise RuntimeError("simulated crash before the paper trade")

    monkeypatch.setattr(harness.delivery_store, "put_trade", crash)
    with pytest.raises(RuntimeError, match="simulated crash"):
        harness.service.deliver(signal)
    monkeypatch.undo()

    assert harness.delivery_store.get_trade(signal.signal_id) is None
    assert harness.delivery_store.get_delivery(signal.signal_id) is None
    assert len(harness.delivery_store.list_pending_opens()) == 1

    at_ms = signal.created_at_ms + 60_000
    result = harness.service.tick({"BTC/USDT": Decimal("94")}, now_ms=at_ms)

    assert len(result.closed) == 1
    assert result.closed[0].exit_reason == "stop"
    assert result.closed[0].exit_price == Decimal("94")
    assert result.still_open == ()
    assert harness.delivery_store.list_pending_opens() == []
    assert harness.risk.status(now_ms=at_ms).open_positions == 0
    trade = harness.delivery_store.get_trade(signal.signal_id)
    assert trade is not None and not trade.is_open
    record = harness.delivery_store.get_delivery(signal.signal_id)
    assert record is not None
    assert record.status is DeliveryStatus.PENDING
    assert harness.sinks[0].sent == []

    harness.service.retry_outbox()
    assert [item.signal_id for item in harness.sinks[0].sent] == [signal.signal_id]


def test_tick_recovers_a_pending_open_after_a_crash_before_the_outbox_row(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    signal = make_candidate()

    def crash(record: object) -> None:
        raise RuntimeError("simulated crash before the outbox row")

    monkeypatch.setattr(harness.delivery_store, "put_delivery", crash)
    with pytest.raises(RuntimeError, match="simulated crash"):
        harness.service.deliver(signal)
    monkeypatch.undo()

    assert harness.delivery_store.get_trade(signal.signal_id) is not None
    assert harness.delivery_store.get_delivery(signal.signal_id) is None
    assert len(harness.delivery_store.list_pending_opens()) == 1

    at_ms = signal.created_at_ms + 60_000
    result = harness.service.tick({"BTC/USDT": Decimal("105")}, now_ms=at_ms)

    assert result.closed == ()
    assert harness.delivery_store.list_pending_opens() == []
    assert len(harness.delivery_store.all_trades()) == 1
    record = harness.delivery_store.get_delivery(signal.signal_id)
    assert record is not None
    assert record.status is DeliveryStatus.PENDING
    assert harness.risk.status(now_ms=at_ms).open_positions == 1

    harness.service.retry_outbox()
    assert [item.signal_id for item in harness.sinks[0].sent] == [signal.signal_id]
    assert len(harness.delivery_store.all_trades()) == 1


def test_replay_after_a_crash_before_clearing_the_pending_open_recovers_it(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    signal = make_candidate()

    def crash(signal_id: str) -> None:
        raise RuntimeError("simulated crash before clearing the marker")

    monkeypatch.setattr(harness.delivery_store, "delete_pending_open", crash)
    with pytest.raises(RuntimeError, match="simulated crash"):
        harness.service.deliver(signal)
    monkeypatch.undo()

    record = harness.delivery_store.get_delivery(signal.signal_id)
    assert record is not None
    assert record.status is DeliveryStatus.PENDING
    assert len(harness.delivery_store.list_pending_opens()) == 1

    outcome = harness.service.deliver(signal)

    assert outcome.action is DeliveryAction.RETRIED
    assert harness.delivery_store.list_pending_opens() == []
    assert [item.signal_id for item in harness.sinks[0].sent] == [signal.signal_id]
    assert len(harness.delivery_store.all_trades()) == 1


def test_retry_outbox_recovers_a_pending_open_before_sending(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    signal = make_candidate()

    def crash(signal_id: str) -> None:
        raise RuntimeError("simulated crash before clearing the marker")

    monkeypatch.setattr(harness.delivery_store, "delete_pending_open", crash)
    with pytest.raises(RuntimeError, match="simulated crash"):
        harness.service.deliver(signal)
    monkeypatch.undo()

    assert len(harness.delivery_store.list_pending_opens()) == 1
    outcomes = harness.service.retry_outbox(max_attempts=1)

    assert [outcome.status for outcome in outcomes] == [DeliveryStatus.DELIVERED]
    assert harness.delivery_store.list_pending_opens() == []
    assert [item.signal_id for item in harness.sinks[0].sent] == [signal.signal_id]
    assert harness.service.tick(
        {"BTC/USDT": Decimal("105")}, now_ms=signal.created_at_ms + 60_000
    ).still_open
    assert len(harness.delivery_store.all_trades()) == 1
    assert harness.risk.status(now_ms=signal.created_at_ms + 60_000).open_positions == 1


def test_tick_fails_closed_on_a_corrupt_pending_open(harness: Harness) -> None:
    from nomicronix.signal_delivery.models import PendingOpen, StoreError

    signal = make_candidate()
    harness.delivery_store.put_pending_open(
        PendingOpen(
            signal_id=signal.signal_id,
            payload_json="[]",
            opened_at_ms=signal.created_at_ms,
        )
    )

    with pytest.raises(StoreError, match="invalid notification payload"):
        harness.service.tick({"BTC/USDT": Decimal("105")}, now_ms=signal.created_at_ms + 60_000)

    assert len(harness.delivery_store.list_pending_opens()) == 1
    assert harness.risk.positions() == ()
    assert harness.sinks[0].sent == []


def test_replay_fails_closed_on_a_future_pending_open(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    from nomicronix.signal_delivery.models import StoreError

    signal = make_candidate()

    def crash(signal_id: str) -> None:
        raise RuntimeError("simulated crash before clearing the marker")

    monkeypatch.setattr(harness.delivery_store, "delete_pending_open", crash)
    with pytest.raises(RuntimeError, match="simulated crash"):
        harness.service.deliver(signal)
    monkeypatch.undo()

    future = harness.clock.now + 60_000
    harness.delivery_store._conn.execute(
        "UPDATE pending_opens SET opened_at_ms = ? WHERE signal_id = ?",
        (future, signal.signal_id),
    )
    harness.delivery_store._conn.commit()

    with pytest.raises(StoreError, match="future"):
        harness.service.deliver(signal)

    assert len(harness.delivery_store.list_pending_opens()) == 1
    record = harness.delivery_store.get_delivery(signal.signal_id)
    assert record is not None
    assert record.status is DeliveryStatus.PENDING
    assert harness.sinks[0].sent == []
