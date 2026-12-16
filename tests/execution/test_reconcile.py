from __future__ import annotations

from decimal import Decimal

import pytest

from nomicronix.execution.models import (
    ExchangeError,
    IntentState,
    OrderStatus,
    ReconciliationError,
)
from nomicronix.risk_engine.models import Fill, FillAction
from tests.execution.fakes import NOW_MS, make_intent, make_order
from tests.execution.harness import build, live_config
from tests.signal_delivery.fakes import make_candidate


def filled_harness():
    harness = build(config=live_config())
    signal = make_candidate()
    intent = harness.service.shadow(signal, now_ms=NOW_MS)
    harness.service.submit(intent.intent_id, "PLACE ORDER", live=True)
    return harness, signal, intent


def test_a_clean_book_reconciles_without_journaling() -> None:
    harness, _, _ = filled_harness()
    try:
        harness.adapter.balance_map = {
            "BTC": Decimal("1"),
            "USDT": Decimal("899"),
        }
        before = harness.store.event_count()
        report = harness.service.reconcile()
        assert report.clean is True
        assert report.matched == ()
        assert harness.store.event_count() == before
    finally:
        harness.close()


def test_a_matched_open_submission_is_clean() -> None:
    harness = build(config=live_config(order_timeout_ms=3, poll_interval_ms=1))
    try:
        signal = make_candidate()
        intent = harness.service.shadow(signal, now_ms=NOW_MS)
        harness.adapter.queue(
            intent.intent_id,
            make_order(
                client_order_id=intent.intent_id,
                status=OrderStatus.OPEN,
                raw_status="NEW",
            ),
        )
        result = harness.service.submit(intent.intent_id, "PLACE ORDER", live=True)
        assert result.intent.state is IntentState.SUBMITTED

        report = harness.service.reconcile()
        assert report.clean is True
        assert report.matched == (intent.intent_id,)
    finally:
        harness.close()


def test_a_missing_local_order_is_reported() -> None:
    harness = build(config=live_config())
    try:
        missing = make_intent(
            signal_id="sig-missing",
            state=IntentState.SUBMITTED,
            exchange_order_id="ex-missing",
        )
        harness.store.create_intent(missing)

        report = harness.service.reconcile()
        assert report.clean is False
        assert report.missing_orders == (missing.intent_id,)
        assert any("missing_order" in line for line in report.detail)
    finally:
        harness.close()


def test_a_submitted_intent_without_an_exchange_id_is_attached_by_client_id() -> None:
    harness = build(config=live_config())
    try:
        intent = make_intent(signal_id="sig-reattach", state=IntentState.SUBMITTED)
        harness.store.create_intent(intent)
        order = make_order(
            client_order_id=intent.intent_id,
            exchange_order_id="ex-reattach",
            status=OrderStatus.OPEN,
        )
        harness.adapter.orders[intent.intent_id] = order
        harness.adapter.by_exchange_id["ex-reattach"] = order

        report = harness.service.reconcile()
        assert report.clean is True
        assert report.matched == (intent.intent_id,)
        stored = harness.store.get_intent(intent.intent_id)
        assert stored is not None
        assert stored.exchange_order_id == "ex-reattach"
        events = harness.store.events_for(intent.intent_id)
        assert [str(event.event_type) for event in events] == ["reconciled"]
        assert events[0].payload == {"attached_exchange_order_id": "ex-reattach"}
    finally:
        harness.close()


def test_an_unknown_exchange_order_is_reported_and_journaled() -> None:
    harness = build(config=live_config())
    try:
        ghost = make_order(
            client_order_id="nx-ghost",
            exchange_order_id="ex-ghost",
            status=OrderStatus.OPEN,
        )
        harness.adapter.orders["nx-ghost"] = ghost
        harness.adapter.by_exchange_id["ex-ghost"] = ghost

        report = harness.service.reconcile()
        assert report.clean is False
        assert report.unknown_orders == ("nx-ghost",)
        journaled = harness.store.events_for("nx-ghost")
        assert [str(event.event_type) for event in journaled] == ["reconciled"]
    finally:
        harness.close()


def test_an_unknown_exchange_position_is_reported() -> None:
    harness = build(config=live_config())
    try:
        harness.adapter.balance_map = {"ETH": Decimal("2")}
        report = harness.service.reconcile()
        assert report.clean is False
        assert report.unknown_positions == ("ETH/USDT",)
        assert any("unknown_position" in line for line in report.detail)
    finally:
        harness.close()


def test_a_risk_position_missing_at_the_exchange_is_reported() -> None:
    harness, _, _ = filled_harness()
    try:
        harness.adapter.balance_map = {"BTC": Decimal("0.5")}
        report = harness.service.reconcile()
        assert report.clean is False
        assert report.unknown_positions == ("BTC/USDT",)
        assert any("risk holds 1" in line for line in report.detail)
    finally:
        harness.close()


def test_reconciliation_failure_blocks_submission_with_exit_three() -> None:
    harness = build(config=live_config())
    try:
        awaiting = make_intent(signal_id="sig-2", state=IntentState.AWAITING_APPROVAL)
        harness.store.create_intent(awaiting)
        ghost = make_order(
            client_order_id="nx-ghost",
            exchange_order_id="ex-ghost",
            status=OrderStatus.OPEN,
        )
        harness.adapter.orders["nx-ghost"] = ghost
        harness.adapter.by_exchange_id["ex-ghost"] = ghost

        with pytest.raises(ReconciliationError) as caught:
            harness.service.submit(awaiting.intent_id, "PLACE ORDER", live=True)
        assert caught.value.exit_code == 3
        assert harness.adapter.create_calls == []
    finally:
        harness.close()


def test_a_network_error_during_reconciliation_is_not_swallowed() -> None:
    harness = build(config=live_config())
    try:
        harness.adapter.failures["open_orders"] = ExchangeError("offline", code="network_error")
        with pytest.raises(ExchangeError) as caught:
            harness.service.reconcile()
        assert caught.value.code == "network_error"
    finally:
        harness.close()


def test_a_terminal_exchange_snapshot_is_applied_to_the_journal_and_risk_book() -> None:
    harness = build(config=live_config())
    try:
        signal = make_candidate()
        intent = harness.service.shadow(signal, now_ms=signal.created_at_ms)
        harness.store.update_intent(
            intent.intent_id,
            state=IntentState.SUBMITTED,
            exchange_order_id="ex-filled",
        )
        order = make_order(
            client_order_id=intent.intent_id,
            exchange_order_id="ex-filled",
            status=OrderStatus.CLOSED,
            quantity=str(intent.quantity),
            filled_quantity=str(intent.quantity),
            average_price="100.5",
            fee="0.1",
            raw_status="FILLED",
        )
        harness.adapter.orders[intent.intent_id] = order
        harness.adapter.by_exchange_id["ex-filled"] = order
        harness.adapter.balance_map = {"BTC": intent.quantity, "USDT": Decimal("899")}

        report = harness.service.reconcile()

        assert report.clean is True
        assert report.matched == (intent.intent_id,)
        stored = harness.store.get_intent(intent.intent_id)
        assert stored is not None
        assert stored.state is IntentState.FILLED
        assert stored.filled_quantity == intent.quantity
        positions = harness.risk.positions()
        assert len(positions) == 1
        assert positions[0].quantity == intent.quantity
    finally:
        harness.close()


def test_a_terminal_canceled_snapshot_expires_the_remainder() -> None:
    harness = build(config=live_config())
    try:
        signal = make_candidate()
        intent = harness.service.shadow(signal, now_ms=signal.created_at_ms)
        harness.store.update_intent(
            intent.intent_id,
            state=IntentState.SUBMITTED,
            exchange_order_id="ex-canceled",
        )
        order = make_order(
            client_order_id=intent.intent_id,
            exchange_order_id="ex-canceled",
            status=OrderStatus.CANCELED,
            quantity=str(intent.quantity),
            filled_quantity="0",
            raw_status="CANCELED",
        )
        harness.adapter.by_exchange_id["ex-canceled"] = order

        report = harness.service.reconcile()

        assert report.clean is True
        assert report.matched == (intent.intent_id,)
        stored = harness.store.get_intent(intent.intent_id)
        assert stored is not None
        assert stored.state is IntentState.CANCELED
        approval = harness.risk_store.load_approval(signal.signal_id)
        assert approval is not None
        assert approval.consumed_at_ms is not None
    finally:
        harness.close()


@pytest.mark.parametrize(
    "overrides",
    [
        {"symbol": "ETH/USDT"},
        {"side": "sell"},
        {"client_order_id": "nx-other"},
        {"quantity": "2"},
    ],
)
def test_an_order_mismatch_is_reported_and_not_applied(overrides: dict[str, str]) -> None:
    harness = build(config=live_config())
    try:
        intent = make_intent(
            signal_id="sig-mismatch",
            state=IntentState.SUBMITTED,
            exchange_order_id="ex-mismatch",
        )
        harness.store.create_intent(intent)
        fields: dict[str, object] = {
            "client_order_id": intent.intent_id,
            "exchange_order_id": "ex-mismatch",
            "status": OrderStatus.CLOSED,
            "quantity": str(intent.quantity),
            "filled_quantity": str(intent.quantity),
            "average_price": "100",
            "raw_status": "FILLED",
        }
        fields.update(overrides)
        order = make_order(**fields)  # type: ignore[arg-type]
        harness.adapter.by_exchange_id["ex-mismatch"] = order

        report = harness.service.reconcile()

        assert report.clean is False
        assert report.mismatched_orders == (intent.intent_id,)
        assert any("mismatched_order" in line for line in report.detail)
        stored = harness.store.get_intent(intent.intent_id)
        assert stored is not None
        assert stored.state is IntentState.SUBMITTED
        journaled = harness.store.events_for(intent.intent_id)
        assert any(
            event.payload.get("mismatched_orders") == [intent.intent_id] for event in journaled
        )
    finally:
        harness.close()


def test_an_unconfirmed_filled_intent_is_recovered_by_client_id() -> None:
    harness = build(config=live_config())
    try:
        signal = make_candidate()
        intent = harness.service.shadow(signal, now_ms=signal.created_at_ms)
        harness.store.update_intent(intent.intent_id, state=IntentState.SUBMITTED)
        order = make_order(
            client_order_id=intent.intent_id,
            exchange_order_id="ex-late",
            status=OrderStatus.CLOSED,
            quantity=str(intent.quantity),
            filled_quantity=str(intent.quantity),
            average_price="100",
            raw_status="FILLED",
        )
        harness.adapter.orders[intent.intent_id] = order
        harness.adapter.by_exchange_id["ex-late"] = order
        harness.adapter.balance_map = {
            "BTC": intent.quantity,
            "USDT": Decimal("900"),
        }

        report = harness.service.reconcile()

        assert report.clean is True
        assert report.matched == (intent.intent_id,)
        stored = harness.store.get_intent(intent.intent_id)
        assert stored is not None
        assert stored.exchange_order_id == "ex-late"
        assert stored.state is IntentState.FILLED
        positions = harness.risk.positions()
        assert len(positions) == 1
        assert positions[0].quantity == intent.quantity
        events = harness.store.events_for(intent.intent_id)
        assert any(event.payload.get("attached_exchange_order_id") == "ex-late" for event in events)
    finally:
        harness.close()


def test_an_unconfirmed_intent_missing_at_the_exchange_is_reported() -> None:
    harness = build(config=live_config())
    try:
        intent = make_intent(signal_id="sig-unconfirmed", state=IntentState.SUBMITTED)
        harness.store.create_intent(intent)

        report = harness.service.reconcile()

        assert report.clean is False
        assert report.missing_orders == (intent.intent_id,)
        assert "fetch_order_by_client_id:nx-" in " ".join(harness.adapter.private_calls)
    finally:
        harness.close()


def test_an_exchange_balance_exceeding_the_risk_position_is_reported() -> None:
    harness, _, _ = filled_harness()
    try:
        harness.adapter.balance_map = {"BTC": Decimal("2")}

        report = harness.service.reconcile()

        assert report.clean is False
        assert report.unknown_positions == ("BTC/USDT",)
        assert any("balance exceeds the risk position" in line for line in report.detail)
    finally:
        harness.close()


def test_a_read_only_reconcile_does_not_attach_or_journal() -> None:
    from nomicronix.execution.reconcile import reconcile

    harness = build(config=live_config())
    try:
        intent = make_intent(signal_id="sig-readonly", state=IntentState.SUBMITTED)
        harness.store.create_intent(intent)
        order = make_order(
            client_order_id=intent.intent_id,
            exchange_order_id="ex-readonly",
            symbol=intent.symbol,
            side=intent.side,
            status=OrderStatus.OPEN,
            quantity=str(intent.quantity),
        )
        harness.adapter.orders[intent.intent_id] = order
        before = harness.store.event_count()

        report = reconcile(
            harness.risk,
            harness.store,
            harness.adapter,
            NOW_MS,
            journal_mismatches=False,
            apply=False,
        )

        assert report.clean is True
        assert report.matched == (intent.intent_id,)
        stored = harness.store.get_intent(intent.intent_id)
        assert stored is not None
        assert stored.exchange_order_id is None
        assert harness.store.event_count() == before
    finally:
        harness.close()


def test_a_read_only_reconcile_does_not_journal_an_unknown_order() -> None:
    from nomicronix.execution.reconcile import reconcile

    harness = build(config=live_config())
    try:
        ghost = make_order(
            client_order_id="nx-ghost",
            exchange_order_id="ex-ghost",
            status=OrderStatus.OPEN,
        )
        harness.adapter.orders["nx-ghost"] = ghost
        before = harness.store.event_count()

        report = reconcile(
            harness.risk,
            harness.store,
            harness.adapter,
            NOW_MS,
            journal_mismatches=False,
            apply=False,
        )

        assert report.clean is False
        assert report.unknown_orders == ("nx-ghost",)
        assert harness.store.event_count() == before
    finally:
        harness.close()


def test_a_read_only_reconcile_reports_a_pending_terminal_update_without_applying() -> None:
    from nomicronix.execution.reconcile import reconcile

    harness = build(config=live_config())
    try:
        signal = make_candidate()
        intent = harness.service.shadow(signal, now_ms=signal.created_at_ms)
        harness.store.update_intent(
            intent.intent_id,
            state=IntentState.SUBMITTED,
            exchange_order_id="ex-filled",
        )
        order = make_order(
            client_order_id=intent.intent_id,
            exchange_order_id="ex-filled",
            symbol=intent.symbol,
            side=intent.side,
            status=OrderStatus.CLOSED,
            quantity=str(intent.quantity),
            filled_quantity=str(intent.quantity),
            average_price="100",
            raw_status="FILLED",
        )
        harness.adapter.by_exchange_id["ex-filled"] = order
        before = harness.store.event_count()

        report = reconcile(
            harness.risk,
            harness.store,
            harness.adapter,
            NOW_MS,
            journal_mismatches=False,
            apply=False,
        )

        assert any(line.startswith("pending_order_update:") for line in report.detail)
        stored = harness.store.get_intent(intent.intent_id)
        assert stored is not None
        assert stored.state is IntentState.SUBMITTED
        assert harness.risk.positions() == ()
        assert harness.store.event_count() == before
    finally:
        harness.close()


def test_a_risk_state_conflict_is_reported_as_a_mismatch() -> None:
    harness = build(config=live_config())
    try:
        first = make_candidate()
        second = make_candidate(strategy_id="ema-cross")
        harness.service.shadow(first, now_ms=NOW_MS)
        second_intent = harness.service.shadow(second, now_ms=NOW_MS)
        harness.risk.record_fill(
            first.signal_id,
            Fill(
                FillAction.OPEN,
                first.symbol,
                Decimal("1"),
                Decimal("100"),
                Decimal("0"),
                NOW_MS,
            ),
            now_ms=NOW_MS,
        )
        harness.store.update_intent(
            second_intent.intent_id,
            state=IntentState.SUBMITTED,
            exchange_order_id="ex-conflict",
        )
        order = make_order(
            client_order_id=second_intent.intent_id,
            exchange_order_id="ex-conflict",
            status=OrderStatus.CLOSED,
            quantity=str(second_intent.quantity),
            filled_quantity=str(second_intent.quantity),
            average_price="100",
            raw_status="FILLED",
        )
        harness.adapter.by_exchange_id["ex-conflict"] = order
        harness.adapter.balance_map = {"BTC": Decimal("1"), "USDT": Decimal("900")}

        report = harness.service.reconcile()

        assert report.clean is False
        assert report.mismatched_orders == (second_intent.intent_id,)
        assert any("risk engine refused fill" in line for line in report.detail)
        stored = harness.store.get_intent(second_intent.intent_id)
        assert stored is not None
        assert stored.state is IntentState.SUBMITTED
        positions = harness.risk.positions()
        assert len(positions) == 1
        assert positions[0].signal_id == first.signal_id
    finally:
        harness.close()


@pytest.mark.parametrize("amount", [Decimal("NaN"), Decimal("Infinity"), Decimal("-1")])
def test_an_invalid_exchange_balance_fails_closed(amount: Decimal) -> None:
    harness = build(config=live_config())
    try:
        harness.adapter.balance_map = {"BTC": amount}
        with pytest.raises(ExchangeError) as caught:
            harness.service.reconcile()
        assert caught.value.code == "bad_balance"
    finally:
        harness.close()
