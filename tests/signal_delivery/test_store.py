from decimal import Decimal
from pathlib import Path

import pytest

from nomicronix.signal_delivery.models import (
    DeliveryRecord,
    DeliveryStatus,
    DeliveryTotals,
    PaperTrade,
    PendingExit,
    PendingOpen,
    StoreError,
)
from nomicronix.signal_delivery.render import render_json
from nomicronix.signal_delivery.store import DeliveryStore
from tests.signal_delivery.fakes import make_candidate, make_notification


def make_record(
    status: DeliveryStatus = DeliveryStatus.DELIVERED, *, signal_id: str | None = None
) -> DeliveryRecord:
    notification = make_notification()
    return DeliveryRecord(
        signal_id=signal_id or notification.signal_id,
        status=status,
        payload_json=render_json(notification),
        recorded_at_ms=notification.created_at_ms,
    )


def make_trade(*, closed: bool = False) -> PaperTrade:
    signal = make_candidate()
    if not closed:
        return PaperTrade(
            signal_id=signal.signal_id,
            symbol=signal.symbol,
            quantity=Decimal("1"),
            entry_price=signal.entry_price,
            stop_price=signal.stop_price,
            target_price=signal.target_price,
            opened_at_ms=signal.created_at_ms,
        )
    return PaperTrade(
        signal_id=signal.signal_id,
        symbol=signal.symbol,
        quantity=Decimal("1"),
        entry_price=signal.entry_price,
        stop_price=signal.stop_price,
        target_price=signal.target_price,
        opened_at_ms=signal.created_at_ms,
        closed_at_ms=signal.created_at_ms + 60_000,
        exit_price=Decimal("115"),
        exit_reason="target",
        realized_pnl=Decimal("15"),
    )


def test_delivery_round_trip() -> None:
    store = DeliveryStore(":memory:")
    try:
        record = make_record()
        store.put_delivery(record)
        assert store.get_delivery(record.signal_id) == record
        assert store.all_deliveries() == [record]
    finally:
        store.close()


def test_delivery_upsert_does_not_duplicate() -> None:
    store = DeliveryStore(":memory:")
    try:
        record = make_record(DeliveryStatus.PENDING)
        store.put_delivery(record)
        store.mark_status(
            record.signal_id,
            DeliveryStatus.FAILED,
            recorded_at_ms=record.recorded_at_ms,
            error="sink down",
        )
        updated = store.get_delivery(record.signal_id)
        assert updated is not None
        assert updated.status is DeliveryStatus.FAILED
        assert updated.error == "sink down"
        assert len(store.all_deliveries()) == 1
    finally:
        store.close()


def test_missing_delivery_status_update_raises() -> None:
    store = DeliveryStore(":memory:")
    try:
        with pytest.raises(StoreError):
            store.mark_status("missing", DeliveryStatus.DELIVERED, recorded_at_ms=1)
    finally:
        store.close()


def test_delivery_totals_group_by_status() -> None:
    store = DeliveryStore(":memory:")
    try:
        store.put_delivery(make_record(DeliveryStatus.DELIVERED, signal_id="a"))
        store.put_delivery(make_record(DeliveryStatus.REJECTED, signal_id="b"))
        store.put_delivery(make_record(DeliveryStatus.FAILED, signal_id="c"))
        assert store.delivery_totals() == DeliveryTotals(
            total=3, delivered=1, rejected=1, pending=0, failed=1
        )
    finally:
        store.close()


def test_open_trade_round_trip_and_close() -> None:
    store = DeliveryStore(":memory:")
    try:
        trade = make_trade()
        store.put_trade(trade)
        assert store.get_trade(trade.signal_id) == trade
        assert store.open_trades() == [trade]

        store.close_trade(
            trade.signal_id,
            exit_price=Decimal("115"),
            exit_reason="target",
            closed_at_ms=trade.opened_at_ms + 60_000,
            realized_pnl=Decimal("15"),
        )
        closed = store.get_trade(trade.signal_id)
        assert closed is not None
        assert not closed.is_open
        assert closed.exit_reason == "target"
        assert closed.realized_pnl == Decimal("15")
        assert store.open_trades() == []
        assert store.all_trades() == [closed]
    finally:
        store.close()


def test_closing_an_already_closed_trade_fails() -> None:
    store = DeliveryStore(":memory:")
    try:
        trade = make_trade(closed=True)
        store.put_trade(trade)
        with pytest.raises(StoreError):
            store.close_trade(
                trade.signal_id,
                exit_price=Decimal("115"),
                exit_reason="target",
                closed_at_ms=trade.opened_at_ms + 120_000,
                realized_pnl=Decimal("15"),
            )
    finally:
        store.close()


def test_data_survives_reopen(tmp_path: Path) -> None:
    path = tmp_path / "delivery.sqlite"
    store = DeliveryStore(path)
    record = make_record()
    trade = make_trade()
    store.put_delivery(record)
    store.put_trade(trade)
    store.close()

    reopened = DeliveryStore(path)
    try:
        assert reopened.get_delivery(record.signal_id) == record
        assert reopened.get_trade(trade.signal_id) == trade
    finally:
        reopened.close()


def test_file_database_uses_wal_and_a_busy_timeout(tmp_path: Path) -> None:
    path = tmp_path / "delivery.sqlite"
    store = DeliveryStore(path)
    try:
        mode = store._conn.execute("PRAGMA journal_mode").fetchone()[0]
        timeout_ms = store._conn.execute("PRAGMA busy_timeout").fetchone()[0]
    finally:
        store.close()

    assert str(mode).lower() == "wal"
    assert timeout_ms == 30_000


def test_readonly_store_reads_records_without_writing(tmp_path: Path) -> None:
    path = tmp_path / "delivery.sqlite"
    store = DeliveryStore(path)
    record = make_record()
    trade = make_trade()
    store.put_delivery(record)
    store.put_trade(trade)
    store.close()
    before = path.read_bytes()

    readonly = DeliveryStore(path, readonly=True)
    try:
        assert readonly.all_deliveries() == [record]
        assert readonly.all_trades() == [trade]
    finally:
        readonly.close()

    assert path.read_bytes() == before


def test_readonly_store_refuses_a_missing_database_without_creating_it(
    tmp_path: Path,
) -> None:
    path = tmp_path / "missing" / "delivery.sqlite"
    with pytest.raises(StoreError, match="does not exist"):
        DeliveryStore(path, readonly=True)
    assert not path.exists()
    assert not path.parent.exists()


def test_readonly_store_does_not_initialize_an_empty_database(tmp_path: Path) -> None:
    path = tmp_path / "delivery.sqlite"
    path.touch()
    with pytest.raises(StoreError, match="not initialized"):
        DeliveryStore(path, readonly=True)
    assert path.read_bytes() == b""


def test_readonly_store_requires_the_pending_exits_table(tmp_path: Path) -> None:
    path = tmp_path / "delivery.sqlite"
    store = DeliveryStore(path)
    store._conn.execute("DROP TABLE pending_exits")
    store.close()
    with pytest.raises(StoreError, match="pending_exits"):
        DeliveryStore(path, readonly=True)


def test_corrupt_delivery_row_raises_store_error() -> None:
    store = DeliveryStore(":memory:")
    try:
        store._conn.execute(
            "INSERT INTO deliveries (signal_id, status, payload_json, recorded_at_ms, error)"
            " VALUES ('bad', 'mystery', '{}', 1, NULL)"
        )
        with pytest.raises(StoreError, match="corrupt"):
            store.get_delivery("bad")
        with pytest.raises(StoreError, match="corrupt"):
            store.all_deliveries()
        with pytest.raises(StoreError, match="corrupt"):
            store.delivery_totals()
    finally:
        store.close()


def test_corrupt_paper_trade_row_raises_store_error() -> None:
    store = DeliveryStore(":memory:")
    try:
        store._conn.execute(
            "INSERT INTO paper_trades (signal_id, symbol, quantity, entry_price, stop_price,"
            " target_price, opened_at_ms) VALUES ('bad', 'BTC/USDT', 'NaN', '100', '95',"
            " '115', 1)"
        )
        with pytest.raises(StoreError, match="corrupt"):
            store.get_trade("bad")
        with pytest.raises(StoreError, match="corrupt"):
            store.open_trades()
        with pytest.raises(StoreError, match="corrupt"):
            store.all_trades()
    finally:
        store.close()


def test_corrupt_pending_exit_row_raises_store_error() -> None:
    store = DeliveryStore(":memory:")
    try:
        store._conn.execute(
            "INSERT INTO pending_exits (signal_id, exit_price, exit_reason, closed_at_ms,"
            " realized_pnl) VALUES ('bad', '115', 'mystery', 1, '15')"
        )
        with pytest.raises(StoreError, match="corrupt"):
            store.get_pending_exit("bad")
        with pytest.raises(StoreError, match="corrupt"):
            store.list_pending_exits()
    finally:
        store.close()


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("status", b"DELIVERED"),
        ("payload_json", b"{}"),
        ("recorded_at_ms", b"1"),
        ("error", b"boom"),
        ("status", "mystery"),
    ],
)
def test_corrupt_delivery_field_types_raise_store_error(column: str, value: object) -> None:
    store = DeliveryStore(":memory:")
    try:
        record = make_record()
        store.put_delivery(record)
        store._conn.execute(
            f"UPDATE deliveries SET {column} = ? WHERE signal_id = ?",
            (value, record.signal_id),
        )
        with pytest.raises(StoreError, match="corrupt"):
            store.get_delivery(record.signal_id)
        with pytest.raises(StoreError, match="corrupt"):
            store.all_deliveries()
    finally:
        store.close()


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("symbol", b"BTC/USDT"),
        ("quantity", b"1"),
        ("entry_price", b"100"),
        ("opened_at_ms", b"1"),
        ("closed_at_ms", b"1"),
        ("exit_price", b"115"),
        ("exit_reason", b"target"),
        ("realized_pnl", b"15"),
    ],
)
def test_corrupt_paper_trade_field_types_raise_store_error(column: str, value: object) -> None:
    store = DeliveryStore(":memory:")
    try:
        trade = make_trade(closed=True)
        store.put_trade(trade)
        store._conn.execute(
            f"UPDATE paper_trades SET {column} = ? WHERE signal_id = ?",
            (value, trade.signal_id),
        )
        with pytest.raises(StoreError, match="corrupt"):
            store.get_trade(trade.signal_id)
        with pytest.raises(StoreError, match="corrupt"):
            store.all_trades()
    finally:
        store.close()


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("exit_price", b"115"),
        ("exit_reason", b"target"),
        ("closed_at_ms", b"1"),
        ("realized_pnl", b"15"),
    ],
)
def test_corrupt_pending_exit_field_types_raise_store_error(column: str, value: object) -> None:
    store = DeliveryStore(":memory:")
    try:
        pending = PendingExit(
            signal_id="sig-pending",
            exit_price=Decimal("115"),
            exit_reason="target",
            closed_at_ms=1_000,
            realized_pnl=Decimal("15"),
        )
        store.put_pending_exit(pending)
        store._conn.execute(
            f"UPDATE pending_exits SET {column} = ? WHERE signal_id = ?",
            (value, pending.signal_id),
        )
        with pytest.raises(StoreError, match="corrupt"):
            store.get_pending_exit(pending.signal_id)
        with pytest.raises(StoreError, match="corrupt"):
            store.list_pending_exits()
    finally:
        store.close()


def test_pending_open_round_trip_upsert_and_delete_is_idempotent() -> None:
    store = DeliveryStore(":memory:")
    try:
        first = PendingOpen(signal_id="sig-2", payload_json='{"v": 1}', opened_at_ms=2_000)
        second = PendingOpen(signal_id="sig-1", payload_json='{"v": 2}', opened_at_ms=1_000)
        updated = PendingOpen(signal_id="sig-2", payload_json='{"v": 3}', opened_at_ms=3_000)
        store.put_pending_open(first)
        store.put_pending_open(second)
        store.put_pending_open(updated)

        assert store.get_pending_open("sig-2") == updated
        assert store.get_pending_open("missing") is None
        assert store.list_pending_opens() == [second, updated]

        store.delete_pending_open("sig-2")
        store.delete_pending_open("sig-2")
        assert store.get_pending_open("sig-2") is None
        assert store.list_pending_opens() == [second]
    finally:
        store.close()


def test_corrupt_pending_open_row_raises_store_error() -> None:
    store = DeliveryStore(":memory:")
    try:
        store._conn.execute(
            "INSERT INTO pending_opens (signal_id, payload_json, opened_at_ms)"
            " VALUES ('bad', '', 1)"
        )
        with pytest.raises(StoreError, match="corrupt"):
            store.get_pending_open("bad")
        with pytest.raises(StoreError, match="corrupt"):
            store.list_pending_opens()
    finally:
        store.close()


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("payload_json", b"{}"),
        ("opened_at_ms", b"1"),
        ("opened_at_ms", "oops"),
    ],
)
def test_corrupt_pending_open_field_types_raise_store_error(column: str, value: object) -> None:
    store = DeliveryStore(":memory:")
    try:
        pending = PendingOpen(signal_id="sig-open", payload_json="{}", opened_at_ms=1_000)
        store.put_pending_open(pending)
        store._conn.execute(
            f"UPDATE pending_opens SET {column} = ? WHERE signal_id = ?",
            (value, pending.signal_id),
        )
        with pytest.raises(StoreError, match="corrupt"):
            store.get_pending_open(pending.signal_id)
        with pytest.raises(StoreError, match="corrupt"):
            store.list_pending_opens()
    finally:
        store.close()


def test_readonly_store_without_pending_opens_table_reports_none(tmp_path: Path) -> None:
    path = tmp_path / "delivery.sqlite"
    store = DeliveryStore(path)
    store._conn.execute("DROP TABLE pending_opens")
    store.close()

    readonly = DeliveryStore(path, readonly=True)
    try:
        assert readonly.list_pending_opens() == []
        assert readonly.get_pending_open("sig-1") is None
    finally:
        readonly.close()
