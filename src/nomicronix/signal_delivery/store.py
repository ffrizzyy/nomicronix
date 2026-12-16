"""SQLite outbox and paper-trade ledger."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path

from nomicronix.signal_delivery.models import (
    DeliveryRecord,
    DeliveryStatus,
    DeliveryTotals,
    PaperTrade,
    PendingExit,
    PendingOpen,
    StoreError,
)

_BUSY_TIMEOUT_MS = 30_000

_SCHEMA = """
CREATE TABLE IF NOT EXISTS deliveries (
    signal_id      TEXT PRIMARY KEY,
    status         TEXT NOT NULL,
    payload_json   TEXT NOT NULL,
    recorded_at_ms INTEGER NOT NULL,
    error          TEXT
);

CREATE INDEX IF NOT EXISTS deliveries_status_idx ON deliveries (status);

CREATE TABLE IF NOT EXISTS paper_trades (
    signal_id      TEXT PRIMARY KEY,
    symbol         TEXT NOT NULL,
    quantity       TEXT NOT NULL,
    entry_price    TEXT NOT NULL,
    stop_price     TEXT NOT NULL,
    target_price   TEXT NOT NULL,
    opened_at_ms   INTEGER NOT NULL,
    closed_at_ms   INTEGER,
    exit_price     TEXT,
    exit_reason    TEXT,
    realized_pnl   TEXT
);

CREATE INDEX IF NOT EXISTS paper_trades_open_idx ON paper_trades (closed_at_ms);

CREATE TABLE IF NOT EXISTS pending_exits (
    signal_id      TEXT PRIMARY KEY,
    exit_price     TEXT NOT NULL,
    exit_reason    TEXT NOT NULL,
    closed_at_ms   INTEGER NOT NULL,
    realized_pnl   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS pending_opens (
    signal_id      TEXT PRIMARY KEY,
    payload_json   TEXT NOT NULL,
    opened_at_ms   INTEGER NOT NULL
);
"""


def _text(raw: object, field: str) -> str:
    if not isinstance(raw, str):
        raise ValueError(f"{field} must be text")
    return raw


def _decimal(raw: object, field: str) -> Decimal:
    if not isinstance(raw, str):
        raise ValueError(f"{field} must be decimal text")
    value = Decimal(raw)
    if not value.is_finite():
        raise ValueError(f"{field} must be finite")
    return value


def _integer(raw: object, field: str) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ValueError(f"{field} must be an integer")
    return raw


def _trade_from_row(row: sqlite3.Row) -> PaperTrade:
    try:
        signal_id = _text(row["signal_id"], "signal_id")
        symbol = _text(row["symbol"], "symbol")
        quantity = _decimal(row["quantity"], "quantity")
        entry_price = _decimal(row["entry_price"], "entry_price")
        stop_price = _decimal(row["stop_price"], "stop_price")
        target_price = _decimal(row["target_price"], "target_price")
        opened_at_ms = _integer(row["opened_at_ms"], "opened_at_ms")
        closed_at_ms = (
            None if row["closed_at_ms"] is None else _integer(row["closed_at_ms"], "closed_at_ms")
        )
        exit_price = (
            None if row["exit_price"] is None else _decimal(row["exit_price"], "exit_price")
        )
        exit_reason = (
            None if row["exit_reason"] is None else _text(row["exit_reason"], "exit_reason")
        )
        realized_pnl = (
            None if row["realized_pnl"] is None else _decimal(row["realized_pnl"], "realized_pnl")
        )
        return PaperTrade(
            signal_id=signal_id,
            symbol=symbol,
            quantity=quantity,
            entry_price=entry_price,
            stop_price=stop_price,
            target_price=target_price,
            opened_at_ms=opened_at_ms,
            closed_at_ms=closed_at_ms,
            exit_price=exit_price,
            exit_reason=exit_reason,
            realized_pnl=realized_pnl,
        )
    except (ArithmeticError, TypeError, ValueError) as exc:
        raise StoreError(f"paper trade {row['signal_id']} is corrupt: {exc}") from exc


def _pending_exit_from_row(row: sqlite3.Row) -> PendingExit:
    try:
        return PendingExit(
            signal_id=_text(row["signal_id"], "signal_id"),
            exit_price=_decimal(row["exit_price"], "exit_price"),
            exit_reason=_text(row["exit_reason"], "exit_reason"),
            closed_at_ms=_integer(row["closed_at_ms"], "closed_at_ms"),
            realized_pnl=_decimal(row["realized_pnl"], "realized_pnl"),
        )
    except (ArithmeticError, TypeError, ValueError) as exc:
        raise StoreError(f"pending exit {row['signal_id']} is corrupt: {exc}") from exc


def _delivery_from_row(row: sqlite3.Row) -> DeliveryRecord:
    try:
        raw_status = _text(row["status"], "status")
        return DeliveryRecord(
            signal_id=_text(row["signal_id"], "signal_id"),
            status=DeliveryStatus(raw_status),
            payload_json=_text(row["payload_json"], "payload_json"),
            recorded_at_ms=_integer(row["recorded_at_ms"], "recorded_at_ms"),
            error=None if row["error"] is None else _text(row["error"], "error"),
        )
    except (ArithmeticError, TypeError, ValueError) as exc:
        raise StoreError(f"delivery {row['signal_id']} is corrupt: {exc}") from exc


def _pending_open_from_row(row: sqlite3.Row) -> PendingOpen:
    try:
        return PendingOpen(
            signal_id=_text(row["signal_id"], "signal_id"),
            payload_json=_text(row["payload_json"], "payload_json"),
            opened_at_ms=_integer(row["opened_at_ms"], "opened_at_ms"),
        )
    except (ArithmeticError, TypeError, ValueError) as exc:
        raise StoreError(f"pending open {row['signal_id']} is corrupt: {exc}") from exc


class DeliveryStore:
    """One SQLite database for the outbox and the paper ledger."""

    def __init__(self, path: str | Path, *, readonly: bool = False) -> None:
        self._readonly = readonly
        if readonly:
            resolved = Path(path).resolve()
            if not resolved.is_file():
                raise StoreError(f"delivery database {path} does not exist")
            try:
                self._conn = sqlite3.connect(
                    f"{resolved.as_uri()}?mode=ro",
                    uri=True,
                    isolation_level=None,
                    timeout=_BUSY_TIMEOUT_MS / 1000,
                )
                self._conn.row_factory = sqlite3.Row
                self._conn.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS}")
                tables = {
                    str(row["name"])
                    for row in self._conn.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'table'"
                    )
                }
            except sqlite3.Error as exc:
                raise StoreError(
                    f"delivery database {path} cannot be opened read-only: {exc}"
                ) from exc
            missing = {"deliveries", "paper_trades", "pending_exits"} - tables
            if missing:
                self._conn.close()
                raise StoreError(
                    f"delivery database {path} is not initialized "
                    f"(missing {', '.join(sorted(missing))})"
                )
            self._pending_opens_present = "pending_opens" in tables
            return
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(
            str(path), isolation_level=None, timeout=_BUSY_TIMEOUT_MS / 1000
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS}")
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(_SCHEMA)
        self._pending_opens_present = True

    def close(self) -> None:
        self._conn.close()

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield self._conn
        except BaseException:
            self._conn.rollback()
            raise
        else:
            self._conn.commit()

    def put_delivery(self, record: DeliveryRecord) -> None:
        with self._transaction() as conn:
            conn.execute(
                """
                INSERT INTO deliveries
                    (signal_id, status, payload_json, recorded_at_ms, error)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (signal_id) DO UPDATE SET
                    status = excluded.status,
                    payload_json = excluded.payload_json,
                    recorded_at_ms = excluded.recorded_at_ms,
                    error = excluded.error
                """,
                (
                    record.signal_id,
                    str(record.status),
                    record.payload_json,
                    record.recorded_at_ms,
                    record.error,
                ),
            )

    def mark_status(
        self,
        signal_id: str,
        status: DeliveryStatus,
        *,
        recorded_at_ms: int,
        error: str | None = None,
    ) -> None:
        with self._transaction() as conn:
            cursor = conn.execute(
                "UPDATE deliveries SET status = ?, recorded_at_ms = ?, error = ?"
                " WHERE signal_id = ?",
                (str(status), recorded_at_ms, error, signal_id),
            )
            if cursor.rowcount != 1:
                raise StoreError(f"no delivery row for signal {signal_id}")

    def get_delivery(self, signal_id: str) -> DeliveryRecord | None:
        row = self._conn.execute(
            "SELECT * FROM deliveries WHERE signal_id = ?", (signal_id,)
        ).fetchone()
        if row is None:
            return None
        return _delivery_from_row(row)

    def all_deliveries(self) -> list[DeliveryRecord]:
        rows = self._conn.execute(
            "SELECT * FROM deliveries ORDER BY recorded_at_ms, signal_id"
        ).fetchall()
        return [_delivery_from_row(row) for row in rows]

    def delivery_totals(self) -> DeliveryTotals:
        rows = self._conn.execute(
            "SELECT status, COUNT(*) AS n FROM deliveries GROUP BY status"
        ).fetchall()
        counts: dict[DeliveryStatus, int] = {}
        for row in rows:
            raw_status = row["status"]
            if not isinstance(raw_status, str):
                raise StoreError(f"delivery status {raw_status!r} is corrupt")
            try:
                status = DeliveryStatus(raw_status)
            except ValueError as exc:
                raise StoreError(f"delivery status {raw_status!r} is corrupt") from exc
            count = row["n"]
            if isinstance(count, bool) or not isinstance(count, int):
                raise StoreError("delivery totals are corrupt")
            counts[status] = counts.get(status, 0) + count
        return DeliveryTotals(
            total=sum(counts.values()),
            delivered=counts.get(DeliveryStatus.DELIVERED, 0),
            rejected=counts.get(DeliveryStatus.REJECTED, 0),
            pending=counts.get(DeliveryStatus.PENDING, 0),
            failed=counts.get(DeliveryStatus.FAILED, 0),
        )

    def put_trade(self, trade: PaperTrade) -> None:
        with self._transaction() as conn:
            conn.execute(
                """
                INSERT INTO paper_trades
                    (signal_id, symbol, quantity, entry_price, stop_price,
                     target_price, opened_at_ms, closed_at_ms, exit_price,
                     exit_reason, realized_pnl)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (signal_id) DO UPDATE SET
                    symbol = excluded.symbol,
                    quantity = excluded.quantity,
                    entry_price = excluded.entry_price,
                    stop_price = excluded.stop_price,
                    target_price = excluded.target_price,
                    opened_at_ms = excluded.opened_at_ms,
                    closed_at_ms = excluded.closed_at_ms,
                    exit_price = excluded.exit_price,
                    exit_reason = excluded.exit_reason,
                    realized_pnl = excluded.realized_pnl
                """,
                (
                    trade.signal_id,
                    trade.symbol,
                    str(trade.quantity),
                    str(trade.entry_price),
                    str(trade.stop_price),
                    str(trade.target_price),
                    trade.opened_at_ms,
                    trade.closed_at_ms,
                    None if trade.exit_price is None else str(trade.exit_price),
                    trade.exit_reason,
                    None if trade.realized_pnl is None else str(trade.realized_pnl),
                ),
            )

    def put_pending_exit(self, pending: PendingExit) -> None:
        with self._transaction() as conn:
            conn.execute(
                """
                INSERT INTO pending_exits
                    (signal_id, exit_price, exit_reason, closed_at_ms, realized_pnl)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (signal_id) DO UPDATE SET
                    exit_price = excluded.exit_price,
                    exit_reason = excluded.exit_reason,
                    closed_at_ms = excluded.closed_at_ms,
                    realized_pnl = excluded.realized_pnl
                """,
                (
                    pending.signal_id,
                    str(pending.exit_price),
                    pending.exit_reason,
                    pending.closed_at_ms,
                    str(pending.realized_pnl),
                ),
            )

    def get_pending_exit(self, signal_id: str) -> PendingExit | None:
        row = self._conn.execute(
            "SELECT * FROM pending_exits WHERE signal_id = ?", (signal_id,)
        ).fetchone()
        if row is None:
            return None
        return _pending_exit_from_row(row)

    def list_pending_exits(self) -> list[PendingExit]:
        rows = self._conn.execute("SELECT * FROM pending_exits ORDER BY signal_id").fetchall()
        return [_pending_exit_from_row(row) for row in rows]

    def put_pending_open(self, pending: PendingOpen) -> None:
        with self._transaction() as conn:
            conn.execute(
                """
                INSERT INTO pending_opens (signal_id, payload_json, opened_at_ms)
                VALUES (?, ?, ?)
                ON CONFLICT (signal_id) DO UPDATE SET
                    payload_json = excluded.payload_json,
                    opened_at_ms = excluded.opened_at_ms
                """,
                (pending.signal_id, pending.payload_json, pending.opened_at_ms),
            )

    def get_pending_open(self, signal_id: str) -> PendingOpen | None:
        if not self._pending_opens_present:
            return None
        row = self._conn.execute(
            "SELECT * FROM pending_opens WHERE signal_id = ?", (signal_id,)
        ).fetchone()
        return None if row is None else _pending_open_from_row(row)

    def list_pending_opens(self) -> list[PendingOpen]:
        if not self._pending_opens_present:
            return []
        rows = self._conn.execute(
            "SELECT * FROM pending_opens ORDER BY opened_at_ms, signal_id"
        ).fetchall()
        return [_pending_open_from_row(row) for row in rows]

    def delete_pending_open(self, signal_id: str) -> None:
        with self._transaction() as conn:
            conn.execute("DELETE FROM pending_opens WHERE signal_id = ?", (signal_id,))

    def close_trade(
        self,
        signal_id: str,
        *,
        exit_price: Decimal,
        exit_reason: str,
        closed_at_ms: int,
        realized_pnl: Decimal,
    ) -> None:
        with self._transaction() as conn:
            cursor = conn.execute(
                """
                UPDATE paper_trades
                SET closed_at_ms = ?, exit_price = ?, exit_reason = ?, realized_pnl = ?
                WHERE signal_id = ? AND closed_at_ms IS NULL
                """,
                (closed_at_ms, str(exit_price), exit_reason, str(realized_pnl), signal_id),
            )
            if cursor.rowcount != 1:
                raise StoreError(f"no open paper trade for signal {signal_id}")
            conn.execute("DELETE FROM pending_exits WHERE signal_id = ?", (signal_id,))

    def get_trade(self, signal_id: str) -> PaperTrade | None:
        row = self._conn.execute(
            "SELECT * FROM paper_trades WHERE signal_id = ?", (signal_id,)
        ).fetchone()
        return None if row is None else _trade_from_row(row)

    def open_trades(self) -> list[PaperTrade]:
        rows = self._conn.execute(
            "SELECT * FROM paper_trades WHERE closed_at_ms IS NULL ORDER BY opened_at_ms, signal_id"
        ).fetchall()
        return [_trade_from_row(row) for row in rows]

    def all_trades(self) -> list[PaperTrade]:
        rows = self._conn.execute(
            "SELECT * FROM paper_trades ORDER BY opened_at_ms, signal_id"
        ).fetchall()
        return [_trade_from_row(row) for row in rows]
