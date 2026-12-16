"""SQLite persistence for risk state, approvals and the decision journal."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict
from datetime import date
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import Any

from nomicronix.risk_engine.models import (
    Approval,
    Fill,
    FillAction,
    KillSwitch,
    Position,
    RiskDecision,
    TradeProposal,
)
from nomicronix.risk_engine.state import PortfolioState

_BUSY_TIMEOUT_MS = 30_000

_SCHEMA = """
CREATE TABLE IF NOT EXISTS risk_state (
    id                   INTEGER PRIMARY KEY CHECK (id = 1),
    cash                 TEXT    NOT NULL,
    peak_equity          TEXT    NOT NULL,
    day_start_equity     TEXT    NOT NULL,
    day_utc              TEXT    NOT NULL,
    realized_pnl_today   TEXT    NOT NULL,
    kill_switch_json     TEXT,
    last_mark_ms         INTEGER NOT NULL,
    updated_at_ms        INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS positions (
    symbol         TEXT PRIMARY KEY,
    quantity       TEXT NOT NULL,
    entry_price    TEXT NOT NULL,
    stop_price     TEXT NOT NULL,
    target_price   TEXT NOT NULL,
    current_price  TEXT NOT NULL,
    opened_at_ms   INTEGER NOT NULL,
    signal_id      TEXT NOT NULL UNIQUE,
    entry_fee      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS approvals (
    signal_id      TEXT PRIMARY KEY,
    symbol         TEXT NOT NULL,
    quantity       TEXT NOT NULL,
    notional       TEXT NOT NULL,
    stop_price     TEXT NOT NULL,
    target_price   TEXT NOT NULL,
    created_at_ms  INTEGER NOT NULL,
    consumed_at_ms INTEGER,
    filled_quantity TEXT NOT NULL DEFAULT '0',
    filled_notional TEXT,
    filled_quote_fee TEXT,
    filled_base_fee TEXT
);

CREATE TABLE IF NOT EXISTS decisions (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_ms          INTEGER NOT NULL,
    signal_id      TEXT NOT NULL,
    approved       INTEGER NOT NULL,
    proposal_json  TEXT NOT NULL,
    decision_json  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS fill_keys (
    fill_key       TEXT PRIMARY KEY,
    signal_id      TEXT NOT NULL,
    recorded_at_ms INTEGER NOT NULL,
    payload_fingerprint TEXT
);

CREATE INDEX IF NOT EXISTS decisions_signal_idx ON decisions (signal_id);
"""


class StoreError(RuntimeError):
    """Persisted state is missing, corrupt or inconsistent."""


class ApprovalError(StoreError):
    """An approval is missing, already consumed or does not match the fill."""


def _json_default(value: object) -> str:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, Enum):
        return str(value.value)
    raise TypeError(f"cannot serialize {type(value).__name__}")


def _json(value: object) -> str:
    return json.dumps(value, default=_json_default, sort_keys=True)


def _kill_from_json(raw: object) -> KillSwitch | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise StoreError("risk state kill switch is corrupt: expected text")
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("kill switch must be an object")
        reason = data["reason"]
        engaged_at_ms = data["engaged_at_ms"]
        engaged_by = data["engaged_by"]
        if not isinstance(reason, str) or not isinstance(engaged_by, str):
            raise ValueError("kill switch text fields must be strings")
        if isinstance(engaged_at_ms, bool) or not isinstance(engaged_at_ms, int):
            raise ValueError("kill switch engaged_at_ms must be an integer")
        return KillSwitch(
            reason=reason,
            engaged_at_ms=engaged_at_ms,
            engaged_by=engaged_by,
        )
    except (ArithmeticError, KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise StoreError(f"risk state kill switch is corrupt: {exc}") from exc


def _text(raw: object, *, field: str) -> str:
    if not isinstance(raw, str):
        raise StoreError(f"{field} is corrupt: expected text")
    return raw


def _decimal(
    raw: object, *, field: str, positive: bool = False, non_negative: bool = False
) -> Decimal:
    if not isinstance(raw, str):
        raise StoreError(f"{field} is corrupt: expected decimal text")
    try:
        value = Decimal(raw)
    except ArithmeticError as exc:
        raise StoreError(f"{field} is corrupt: {exc}") from exc
    if not value.is_finite():
        raise StoreError(f"{field} must be finite")
    if positive and value <= 0:
        raise StoreError(f"{field} must be positive")
    if non_negative and value < 0:
        raise StoreError(f"{field} must not be negative")
    return value


def _integer(raw: object, *, field: str) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise StoreError(f"{field} is corrupt: expected an integer")
    return raw


def _load_position(row: sqlite3.Row) -> Position:
    symbol = _text(row["symbol"], field="position symbol")
    signal_id = _text(row["signal_id"], field=f"position {symbol} signal_id")
    prefix = f"position {symbol} ({signal_id})"
    return Position(
        symbol=symbol,
        quantity=_decimal(row["quantity"], field=f"{prefix} quantity", positive=True),
        entry_price=_decimal(row["entry_price"], field=f"{prefix} entry_price", positive=True),
        stop_price=_decimal(row["stop_price"], field=f"{prefix} stop_price", positive=True),
        target_price=_decimal(row["target_price"], field=f"{prefix} target_price", positive=True),
        current_price=_decimal(
            row["current_price"], field=f"{prefix} current_price", positive=True
        ),
        opened_at_ms=_integer(row["opened_at_ms"], field=f"{prefix} opened_at_ms"),
        signal_id=signal_id,
        entry_fee=_decimal(row["entry_fee"], field=f"{prefix} entry_fee", non_negative=True),
    )


def _decimal_text(value: Decimal) -> str:
    if value == 0:
        return "0"
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _fill_fingerprint(signal_id: str, fill: Fill) -> str:
    return _json(
        {
            "signal_id": signal_id,
            "action": fill.action.value,
            "symbol": fill.symbol,
            "quantity": _decimal_text(fill.quantity),
            "price": _decimal_text(fill.price),
            "fee": _decimal_text(fill.fee),
            "base_fee": _decimal_text(fill.base_fee),
        }
    )


class RiskStateStore:
    """One SQLite database for one risk account.

    All mutations go through a transaction. The decision journal is append-only.
    """

    def __init__(self, path: str | Path, *, readonly: bool = False) -> None:
        self._readonly = readonly
        if readonly:
            resolved = Path(path).resolve()
            if not resolved.is_file():
                raise StoreError(f"risk database {path} does not exist")
            try:
                self._conn = sqlite3.connect(
                    f"{resolved.as_uri()}?mode=ro",
                    uri=True,
                    isolation_level=None,
                    timeout=_BUSY_TIMEOUT_MS / 1000,
                )
                self._conn.row_factory = sqlite3.Row
                self._conn.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS}")
                self._conn.execute("PRAGMA foreign_keys=ON")
                table = self._conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'risk_state'"
                ).fetchone()
            except sqlite3.Error as exc:
                raise StoreError(f"risk database {path} cannot be opened read-only: {exc}") from exc
            if table is None:
                self._conn.close()
                raise StoreError(f"risk database {path} has no risk_state table")
            return
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(
            str(path), isolation_level=None, timeout=_BUSY_TIMEOUT_MS / 1000
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS}")
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.executescript(_SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        """Add v1.1 columns to databases created by v1."""
        columns = {str(row["name"]) for row in self._conn.execute("PRAGMA table_info(approvals)")}
        if "filled_quantity" not in columns:
            self._conn.execute(
                "ALTER TABLE approvals ADD COLUMN filled_quantity TEXT NOT NULL DEFAULT '0'"
            )
        for column in ("filled_notional", "filled_quote_fee", "filled_base_fee"):
            if column not in columns:
                self._conn.execute(f"ALTER TABLE approvals ADD COLUMN {column} TEXT")
        # Databases that only ever recorded an unfilled approval have complete
        # zero metadata. A legacy partial fill cannot be reconstructed, so its
        # metadata stays NULL and a later fill fails closed instead of guessing.
        self._conn.execute(
            """
            UPDATE approvals
               SET filled_notional = COALESCE(filled_notional, '0'),
                   filled_quote_fee = COALESCE(filled_quote_fee, '0'),
                   filled_base_fee = COALESCE(filled_base_fee, '0')
             WHERE filled_quantity = '0'
            """
        )
        fill_columns = {
            str(row["name"]) for row in self._conn.execute("PRAGMA table_info(fill_keys)")
        }
        if "payload_fingerprint" not in fill_columns:
            self._conn.execute("ALTER TABLE fill_keys ADD COLUMN payload_fingerprint TEXT")

    def close(self) -> None:
        self._conn.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield self._conn
        except BaseException:
            self._conn.rollback()
            raise
        else:
            self._conn.commit()

    def load_state(self, now_ms: int, initial_cash: Decimal) -> PortfolioState:
        row = self._conn.execute("SELECT * FROM risk_state WHERE id = 1").fetchone()
        if row is None:
            if self._readonly:
                raise StoreError("risk state is not initialized")
            state = PortfolioState.new(initial_cash, now_ms)
            self.save_state(state, now_ms)
            return state

        positions: dict[str, Position] = {}
        for r in self._conn.execute("SELECT * FROM positions"):
            position = _load_position(r)
            positions[position.symbol] = position
        day_utc_text = _text(row["day_utc"], field="risk state day_utc")
        try:
            day_utc = date.fromisoformat(day_utc_text)
        except ValueError as exc:
            raise StoreError(f"risk state day_utc is corrupt: {exc}") from exc
        return PortfolioState(
            cash=_decimal(row["cash"], field="risk state cash", non_negative=True),
            positions=positions,
            peak_equity=_decimal(row["peak_equity"], field="risk state peak_equity", positive=True),
            day_start_equity=_decimal(
                row["day_start_equity"], field="risk state day_start_equity", positive=True
            ),
            day_utc=day_utc,
            realized_pnl_today=_decimal(row["realized_pnl_today"], field="risk state pnl"),
            kill_switch=_kill_from_json(row["kill_switch_json"]),
            last_mark_ms=_integer(row["last_mark_ms"], field="risk state last_mark_ms"),
        )

    def save_state(self, state: PortfolioState, now_ms: int) -> None:
        with self.transaction() as conn:
            self._save_state(conn, state, now_ms)

    def _save_state(
        self,
        conn: sqlite3.Connection,
        state: PortfolioState,
        now_ms: int,
    ) -> None:
        conn.execute(
            """
            INSERT INTO risk_state
                (id, cash, peak_equity, day_start_equity, day_utc,
                 realized_pnl_today, kill_switch_json, last_mark_ms, updated_at_ms)
            VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (id) DO UPDATE SET
                cash = excluded.cash,
                peak_equity = excluded.peak_equity,
                day_start_equity = excluded.day_start_equity,
                day_utc = excluded.day_utc,
                realized_pnl_today = excluded.realized_pnl_today,
                kill_switch_json = excluded.kill_switch_json,
                last_mark_ms = excluded.last_mark_ms,
                updated_at_ms = excluded.updated_at_ms
            """,
            (
                str(state.cash),
                str(state.peak_equity),
                str(state.day_start_equity),
                state.day_utc.isoformat(),
                str(state.realized_pnl_today),
                None if state.kill_switch is None else _json(asdict(state.kill_switch)),
                state.last_mark_ms,
                now_ms,
            ),
        )
        conn.execute("DELETE FROM positions")
        for position in state.positions.values():
            conn.execute(
                """
                INSERT INTO positions
                    (symbol, quantity, entry_price, stop_price, target_price,
                     current_price, opened_at_ms, signal_id, entry_fee)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    position.symbol,
                    str(position.quantity),
                    str(position.entry_price),
                    str(position.stop_price),
                    str(position.target_price),
                    str(position.current_price),
                    position.opened_at_ms,
                    position.signal_id,
                    str(position.entry_fee),
                ),
            )

    def persist_check(
        self,
        state: PortfolioState,
        decision: RiskDecision,
        proposal: TradeProposal,
        now_ms: int,
    ) -> None:
        with self.transaction() as conn:
            existing = conn.execute(
                "SELECT 1 FROM approvals WHERE signal_id = ?", (decision.signal_id,)
            ).fetchone()
            if existing is not None:
                raise ApprovalError(
                    f"signal {decision.signal_id} already has an approval; use a new signal_id"
                )
            self._save_state(conn, state, now_ms)
            conn.execute(
                """
                INSERT INTO decisions
                    (ts_ms, signal_id, approved, proposal_json, decision_json)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    now_ms,
                    decision.signal_id,
                    int(decision.approved),
                    _json(asdict(proposal)),
                    _json(asdict(decision)),
                ),
            )
            if decision.approved:
                conn.execute(
                    """
                    INSERT INTO approvals
                        (signal_id, symbol, quantity, notional, stop_price,
                         target_price, created_at_ms, consumed_at_ms,
                         filled_quantity, filled_notional, filled_quote_fee,
                         filled_base_fee)
                    VALUES (?, ?, ?, ?, ?, ?, ?, NULL, '0', '0', '0', '0')
                    """,
                    (
                        decision.signal_id,
                        proposal.symbol,
                        str(decision.approved_quantity),
                        str(decision.approved_notional),
                        str(proposal.stop_price),
                        str(proposal.target_price),
                        now_ms,
                    ),
                )

    def load_approval(self, signal_id: str) -> Approval | None:
        row = self._conn.execute(
            "SELECT * FROM approvals WHERE signal_id = ?", (signal_id,)
        ).fetchone()
        if row is None:
            return None
        prefix = f"approval {signal_id}"
        stored_signal_id = _text(row["signal_id"], field=f"{prefix} signal_id")
        if stored_signal_id != signal_id:
            raise StoreError(f"{prefix} signal_id is corrupt")
        return Approval(
            signal_id=stored_signal_id,
            symbol=_text(row["symbol"], field=f"{prefix} symbol"),
            quantity=_decimal(row["quantity"], field=f"{prefix} quantity", positive=True),
            notional=_decimal(row["notional"], field=f"{prefix} notional", positive=True),
            stop_price=_decimal(row["stop_price"], field=f"{prefix} stop_price", positive=True),
            target_price=_decimal(
                row["target_price"], field=f"{prefix} target_price", positive=True
            ),
            created_at_ms=_integer(row["created_at_ms"], field=f"{prefix} created_at_ms"),
            consumed_at_ms=(
                None
                if row["consumed_at_ms"] is None
                else _integer(row["consumed_at_ms"], field=f"{prefix} consumed_at_ms")
            ),
            filled_quantity=_decimal(
                row["filled_quantity"], field=f"{prefix} filled_quantity", non_negative=True
            ),
            filled_notional=(
                None
                if row["filled_notional"] is None
                else _decimal(
                    row["filled_notional"], field=f"{prefix} filled_notional", non_negative=True
                )
            ),
            filled_quote_fee=(
                None
                if row["filled_quote_fee"] is None
                else _decimal(
                    row["filled_quote_fee"], field=f"{prefix} filled_quote_fee", non_negative=True
                )
            ),
            filled_base_fee=(
                None
                if row["filled_base_fee"] is None
                else _decimal(
                    row["filled_base_fee"], field=f"{prefix} filled_base_fee", non_negative=True
                )
            ),
        )

    def expire_approval(self, signal_id: str, now_ms: int) -> None:
        """Void the unfilled remainder of an approval, e.g. after a cancel."""
        with self.transaction() as conn:
            cursor = conn.execute(
                "UPDATE approvals SET consumed_at_ms = ?"
                " WHERE signal_id = ? AND consumed_at_ms IS NULL",
                (now_ms, signal_id),
            )
            if cursor.rowcount != 1:
                raise ApprovalError(f"approval {signal_id} is missing or already consumed")

    def persist_fill(
        self,
        state: PortfolioState,
        signal_id: str,
        fill: Fill,
        now_ms: int,
        *,
        approval: Approval | None = None,
        fill_key: str | None = None,
    ) -> bool:
        fingerprint = _fill_fingerprint(signal_id, fill)
        with self.transaction() as conn:
            if fill_key is not None:
                existing = conn.execute(
                    "SELECT signal_id, payload_fingerprint FROM fill_keys WHERE fill_key = ?",
                    (fill_key,),
                ).fetchone()
                if existing is not None:
                    self._check_fill_key_row(existing, fill_key, signal_id, fingerprint)
                    return False
                conn.execute(
                    "INSERT INTO fill_keys"
                    " (fill_key, signal_id, recorded_at_ms, payload_fingerprint)"
                    " VALUES (?, ?, ?, ?)",
                    (fill_key, signal_id, now_ms, fingerprint),
                )
            if fill.action is FillAction.OPEN:
                if approval is None:
                    raise ApprovalError("an OPEN fill requires an approval")
                if (
                    approval.filled_notional is None
                    or approval.filled_quote_fee is None
                    or approval.filled_base_fee is None
                ):
                    raise ApprovalError(
                        f"approval {signal_id} has incomplete legacy fill accounting"
                    )
                filled = approval.filled_quantity + fill.quantity
                filled_notional = approval.filled_notional + fill.quantity * fill.price
                filled_quote_fee = approval.filled_quote_fee + fill.fee
                filled_base_fee = approval.filled_base_fee + fill.base_fee
                consumed_at = now_ms if filled == approval.quantity else None
                cursor = conn.execute(
                    """
                    UPDATE approvals
                       SET filled_quantity = ?,
                           filled_notional = ?,
                           filled_quote_fee = ?,
                           filled_base_fee = ?,
                           consumed_at_ms = ?
                     WHERE signal_id = ?
                       AND consumed_at_ms IS NULL
                       AND filled_quantity = ?
                       AND filled_notional = ?
                       AND filled_quote_fee = ?
                       AND filled_base_fee = ?
                    """,
                    (
                        str(filled),
                        str(filled_notional),
                        str(filled_quote_fee),
                        str(filled_base_fee),
                        consumed_at,
                        signal_id,
                        str(approval.filled_quantity),
                        str(approval.filled_notional),
                        str(approval.filled_quote_fee),
                        str(approval.filled_base_fee),
                    ),
                )
                if cursor.rowcount != 1:
                    raise ApprovalError(
                        f"approval {signal_id} is missing, already consumed or changed"
                    )
            self._save_state(conn, state, now_ms)
            return True

    def _check_fill_key_row(
        self,
        row: sqlite3.Row,
        fill_key: str,
        signal_id: str,
        fingerprint: str,
    ) -> None:
        stored = row["payload_fingerprint"]
        if stored is None:
            raise ApprovalError(
                f"fill key {fill_key} has no stored payload fingerprint; refusing to replay"
            )
        stored_signal_id = row["signal_id"]
        if not isinstance(stored_signal_id, str) or not isinstance(stored, str):
            raise StoreError(f"fill key {fill_key} is corrupt")
        if stored_signal_id != signal_id or stored != fingerprint:
            raise ApprovalError(f"fill key {fill_key} was already used for a different fill")

    def verify_fill_key(self, fill_key: str, signal_id: str, fill: Fill) -> bool:
        row = self._conn.execute(
            "SELECT signal_id, payload_fingerprint FROM fill_keys WHERE fill_key = ?",
            (fill_key,),
        ).fetchone()
        if row is None:
            return False
        self._check_fill_key_row(row, fill_key, signal_id, _fill_fingerprint(signal_id, fill))
        return True

    def has_fill_key(self, fill_key: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM fill_keys WHERE fill_key = ?", (fill_key,)
        ).fetchone()
        return row is not None

    def decision_count(self) -> int:
        row = self._conn.execute("SELECT COUNT(*) AS n FROM decisions").fetchone()
        return int(row["n"])

    def decisions_for(self, signal_id: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM decisions WHERE signal_id = ? ORDER BY id", (signal_id,)
        )
        return [dict(row) for row in rows]
