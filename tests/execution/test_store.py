from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from decimal import Decimal

import pytest

from nomicronix.execution.models import (
    EventType,
    IntentState,
    OrderEvent,
    OrderStatus,
    StoreError,
    intent_id_for,
)
from nomicronix.execution.store import ExecutionStore
from tests.execution.fakes import NOW_MS, make_intent, make_order


@contextmanager
def _sqlite(path):
    conn = sqlite3.connect(str(path))
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def created(intent_id: str = intent_id_for("sig-1")) -> OrderEvent:
    return OrderEvent(intent_id, EventType.INTENT_CREATED, NOW_MS, {"source": "test"})


def open_store(tmp_path) -> ExecutionStore:
    return ExecutionStore(tmp_path / "execution.sqlite")


def test_create_intent_journals_the_creation_event(tmp_path) -> None:
    store = open_store(tmp_path)
    try:
        intent = make_intent()
        assert store.create_intent(intent, event=created(intent.intent_id)) is True
        assert store.get_intent(intent.intent_id) == intent
        assert [event.event_type for event in store.events_for(intent.intent_id)] == [
            EventType.INTENT_CREATED
        ]
        assert store.event_count() == 1
    finally:
        store.close()


def test_a_duplicate_intent_is_a_no_op(tmp_path) -> None:
    store = open_store(tmp_path)
    try:
        intent = make_intent()
        assert store.create_intent(intent, event=created(intent.intent_id)) is True
        assert store.create_intent(intent, event=created(intent.intent_id)) is False
        assert store.event_count() == 1
        assert len(store.list_intents()) == 1
    finally:
        store.close()


def test_intents_and_events_survive_a_reopen(tmp_path) -> None:
    path = tmp_path / "execution.sqlite"
    store = ExecutionStore(path)
    try:
        intent = make_intent()
        store.create_intent(intent, event=created(intent.intent_id))
        store.update_intent(
            intent.intent_id,
            state=IntentState.AWAITING_APPROVAL,
            event=OrderEvent(intent.intent_id, EventType.SHADOWED, NOW_MS + 1, {"ask": "100.5"}),
        )
    finally:
        store.close()

    reopened = ExecutionStore(path)
    try:
        loaded = reopened.get_intent(intent.intent_id)
        assert loaded is not None
        assert loaded.state is IntentState.AWAITING_APPROVAL
        assert [event.event_type for event in reopened.events_for(intent.intent_id)] == [
            EventType.INTENT_CREATED,
            EventType.SHADOWED,
        ]
        assert reopened.events_for(intent.intent_id)[1].payload == {"ask": "100.5"}
    finally:
        reopened.close()


def test_update_is_atomic_with_its_event(tmp_path) -> None:
    store = open_store(tmp_path)
    try:
        intent = make_intent()
        store.create_intent(intent, event=created(intent.intent_id))
        with pytest.raises(StoreError):
            store.update_intent(
                "nx-missing",
                state=IntentState.SUBMITTED,
                event=OrderEvent("nx-missing", EventType.SUBMITTED, NOW_MS),
            )
        assert store.event_count() == 1
    finally:
        store.close()


def test_unknown_persisted_state_is_a_store_error(tmp_path) -> None:
    path = tmp_path / "execution.sqlite"
    store = ExecutionStore(path)
    store.create_intent(make_intent())
    store.close()

    with _sqlite(path) as conn:
        conn.execute("UPDATE intents SET state = 'teleported'")
    reopened = ExecutionStore(path)
    try:
        with pytest.raises(StoreError, match="unknown state"):
            reopened.list_intents()
    finally:
        reopened.close()


def test_unknown_event_type_is_a_store_error(tmp_path) -> None:
    path = tmp_path / "execution.sqlite"
    store = ExecutionStore(path)
    store.create_intent(make_intent(), event=created())
    store.close()

    with _sqlite(path) as conn:
        conn.execute("UPDATE events SET event_type = 'teleported'")
    reopened = ExecutionStore(path)
    try:
        with pytest.raises(StoreError, match="unknown type"):
            reopened.events_for(intent_id_for("sig-1"))
    finally:
        reopened.close()


@pytest.mark.parametrize("value", ["oops", 0])
def test_corrupt_event_timestamp_is_a_store_error(tmp_path, value: object) -> None:
    path = tmp_path / "execution.sqlite"
    store = ExecutionStore(path)
    store.create_intent(make_intent(), event=created())
    store.close()

    with _sqlite(path) as conn:
        conn.execute("UPDATE events SET at_ms = ?", (value,))
    reopened = ExecutionStore(path)
    try:
        with pytest.raises(StoreError, match="corrupt"):
            reopened.events_for(intent_id_for("sig-1"))
    finally:
        reopened.close()


def test_corrupt_decimal_is_a_store_error(tmp_path) -> None:
    path = tmp_path / "execution.sqlite"
    store = ExecutionStore(path)
    store.create_intent(make_intent())
    store.close()

    with _sqlite(path) as conn:
        conn.execute("UPDATE intents SET quantity = 'not-a-number'")
    reopened = ExecutionStore(path)
    try:
        with pytest.raises(StoreError, match="corrupt"):
            reopened.list_intents()
    finally:
        reopened.close()


def test_list_intents_can_filter_by_state(tmp_path) -> None:
    store = open_store(tmp_path)
    try:
        shadow = make_intent(signal_id="sig-1", state=IntentState.SHADOW)
        approved = make_intent(signal_id="sig-2", state=IntentState.AWAITING_APPROVAL)
        store.create_intent(shadow)
        store.create_intent(approved)

        assert store.list_intents([IntentState.SHADOW]) == [shadow]
        assert len(store.list_intents()) == 2
    finally:
        store.close()


def test_orders_round_trip_and_open_filter(tmp_path) -> None:
    store = open_store(tmp_path)
    try:
        opened = make_order()
        filled = make_order(
            client_order_id=intent_id_for("sig-2"),
            exchange_order_id="ex-2",
            status=OrderStatus.CLOSED,
            filled_quantity="1",
            average_price="101",
            fee="0.01",
            fee_currency="BTC",
            raw_status="closed",
        )
        store.put_order(opened)
        store.put_order(filled)

        assert store.get_order(opened.client_order_id) == opened
        stored_filled = store.get_order(filled.client_order_id)
        assert stored_filled is not None and stored_filled.fee_currency == "BTC"
        assert [order.client_order_id for order in store.open_orders()] == [opened.client_order_id]
        assert len(store.list_orders()) == 2

        store.put_order(
            make_order(
                status=OrderStatus.CLOSED,
                filled_quantity="1",
                average_price="100",
                raw_status="closed",
            )
        )
        assert store.open_orders() == []
    finally:
        store.close()


def test_intent_id_must_be_derived_from_the_signal_id() -> None:
    with pytest.raises(ValueError, match="derived"):
        make_intent().__class__(
            intent_id="nx-other",
            signal_id="sig-1",
            symbol="BTC/USDT",
            side="buy",
            quantity=Decimal("1"),
            entry_price=Decimal("100"),
            stop_price=Decimal("95"),
            target_price=Decimal("115"),
            approved_notional=Decimal("100"),
            created_at_ms=NOW_MS,
            expires_at_ms=NOW_MS + 1,
            state=IntentState.SHADOW,
        )


def test_payload_of_filters_by_event_type(tmp_path) -> None:
    store = open_store(tmp_path)
    try:
        intent = make_intent()
        store.create_intent(intent)
        store.append_event(OrderEvent(intent.intent_id, EventType.SHADOWED, NOW_MS, {"a": "1"}))
        store.append_event(OrderEvent(intent.intent_id, EventType.FILLED, NOW_MS, {"b": "2"}))
        assert store.payload_of(intent.intent_id, EventType.SHADOWED) == [{"a": "1"}]
        assert store.payload_of(intent.intent_id, EventType.FILLED) == [{"b": "2"}]
    finally:
        store.close()


def test_open_orders_can_be_filtered_by_symbol(tmp_path) -> None:
    store = open_store(tmp_path)
    try:
        store.put_order(make_order())
        store.put_order(
            make_order(
                client_order_id=intent_id_for("sig-2"),
                exchange_order_id="ex-2",
                symbol="ETH/USDT",
            )
        )
        assert len(store.open_orders()) == 2
        assert [order.symbol for order in store.open_orders("ETH/USDT")] == ["ETH/USDT"]
    finally:
        store.close()


def test_update_without_fields_is_a_store_error(tmp_path) -> None:
    store = open_store(tmp_path)
    try:
        with pytest.raises(StoreError, match="at least one field"):
            store.update_intent(intent_id_for("sig-1"))
    finally:
        store.close()


def test_a_corrupt_order_is_a_store_error(tmp_path) -> None:
    path = tmp_path / "execution.sqlite"
    store = ExecutionStore(path)
    store.put_order(make_order())
    store.close()

    with _sqlite(path) as conn:
        conn.execute("UPDATE orders SET filled_quantity = 'not-a-number'")
    reopened = ExecutionStore(path)
    try:
        with pytest.raises(StoreError, match="corrupt"):
            reopened.list_orders()
    finally:
        reopened.close()


def test_an_unknown_order_status_is_a_store_error(tmp_path) -> None:
    path = tmp_path / "execution.sqlite"
    store = ExecutionStore(path)
    store.put_order(make_order())
    store.close()

    with _sqlite(path) as conn:
        conn.execute("UPDATE orders SET status = 'teleported'")
    reopened = ExecutionStore(path)
    try:
        with pytest.raises(StoreError, match="unknown status"):
            reopened.list_orders()
    finally:
        reopened.close()


def test_file_database_uses_wal_and_a_busy_timeout(tmp_path) -> None:
    path = tmp_path / "execution.sqlite"
    store = ExecutionStore(path)
    try:
        mode = store._conn.execute("PRAGMA journal_mode").fetchone()[0]
        timeout_ms = store._conn.execute("PRAGMA busy_timeout").fetchone()[0]
    finally:
        store.close()

    assert str(mode).lower() == "wal"
    assert timeout_ms == 30_000


def test_readonly_store_reads_an_existing_database(tmp_path) -> None:
    path = tmp_path / "execution.sqlite"
    store = ExecutionStore(path)
    intent = make_intent()
    store.create_intent(intent, event=created(intent.intent_id))
    store.put_order(make_order())
    store.close()

    readonly = ExecutionStore(path, readonly=True)
    try:
        assert readonly.get_intent(intent.intent_id) == intent
        assert len(readonly.list_orders()) == 1
        assert readonly.event_count() == 1
        with pytest.raises(sqlite3.OperationalError):
            readonly.put_order(make_order(client_order_id="nx-other"))
    finally:
        readonly.close()


def test_readonly_store_fails_closed_when_missing_and_creates_nothing(tmp_path) -> None:
    path = tmp_path / "execution.sqlite"
    with pytest.raises(StoreError, match="does not exist"):
        ExecutionStore(path, readonly=True)
    assert not path.exists()


def test_readonly_store_fails_closed_on_an_uninitialized_database(tmp_path) -> None:
    path = tmp_path / "execution.sqlite"
    with _sqlite(path) as conn:
        conn.execute("CREATE TABLE unrelated (id INTEGER)")

    with pytest.raises(StoreError, match="not initialized"):
        ExecutionStore(path, readonly=True)


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("symbol", b"BTC/USDT"),
        ("side", b"buy"),
        ("quantity", b"1"),
        ("quantity", "NaN"),
        ("entry_price", b"100"),
        ("approved_notional", b"100"),
        ("created_at_ms", b"1"),
        ("expires_at_ms", b"1"),
        ("state", b"SHADOW"),
        ("filled_quantity", b"0"),
        ("average_fill_price", b"100"),
        ("exchange_order_id", b"ex-1"),
    ],
)
def test_corrupt_intent_field_types_are_store_errors(tmp_path, column: str, value: object) -> None:
    store = open_store(tmp_path)
    try:
        intent = make_intent()
        store.create_intent(intent)
        store._conn.execute(f"UPDATE intents SET {column} = ?", (value,))
        with pytest.raises(StoreError, match="corrupt"):
            store.list_intents()
    finally:
        store.close()


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("exchange_order_id", b"ex-1"),
        ("symbol", b"BTC/USDT"),
        ("side", b"buy"),
        ("status", b"OPEN"),
        ("quantity", b"1"),
        ("quantity", "NaN"),
        ("filled_quantity", b"0"),
        ("average_price", b"100"),
        ("fee", b"0"),
        ("fee", "Infinity"),
        ("updated_at_ms", b"1"),
        ("raw_status", b"open"),
        ("fee_currency", b"BTC"),
    ],
)
def test_corrupt_order_field_types_are_store_errors(tmp_path, column: str, value: object) -> None:
    store = open_store(tmp_path)
    try:
        store.put_order(make_order())
        store._conn.execute(f"UPDATE orders SET {column} = ?", (value,))
        with pytest.raises(StoreError, match="corrupt"):
            store.list_orders()
    finally:
        store.close()


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("intent_id", b"nx-intent"),
        ("event_type", b"SHADOWED"),
        ("at_ms", b"1"),
        ("payload_json", b"{}"),
    ],
)
def test_corrupt_event_field_types_are_store_errors(tmp_path, column: str, value: object) -> None:
    store = open_store(tmp_path)
    try:
        intent = make_intent()
        store.create_intent(intent, event=created(intent.intent_id))
        store._conn.execute(f"UPDATE events SET {column} = ?", (value,))
        with pytest.raises(StoreError, match="corrupt"):
            if column == "intent_id":
                store.events_by_type(EventType.INTENT_CREATED)
            else:
                store.events_for(intent.intent_id)
    finally:
        store.close()
