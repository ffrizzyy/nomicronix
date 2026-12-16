import json
import sqlite3
from decimal import Decimal

import pytest

from nomicronix.risk_engine.models import (
    Approval,
    Fill,
    FillAction,
    RejectReason,
    RiskLimits,
)
from nomicronix.risk_engine.service import RiskService
from nomicronix.risk_engine.state import RESUME_PHRASE, PortfolioState
from nomicronix.risk_engine.store import ApprovalError, RiskStateStore, StoreError
from tests.risk_engine.fakes import NOW_MS, make_instrument, make_proposal


def make_service(path, *, cash: str = "1000") -> tuple[RiskStateStore, RiskService]:
    store = RiskStateStore(path)
    service = RiskService(
        store,
        RiskLimits(),
        initial_cash=Decimal(cash),
        clock=lambda: NOW_MS,
    )
    return store, service


def open_fill(price: str = "100", quantity: str = "1", fee: str = "0") -> Fill:
    return Fill(
        FillAction.OPEN, "BTC/USDT", Decimal(quantity), Decimal(price), Decimal(fee), NOW_MS
    )


def close_fill(price: str = "110", quantity: str = "1", fee: str = "0") -> Fill:
    return Fill(
        FillAction.CLOSE, "BTC/USDT", Decimal(quantity), Decimal(price), Decimal(fee), NOW_MS + 1
    )


def test_check_persists_decision_and_approval(tmp_path) -> None:
    store, service = make_service(str(tmp_path / "risk.sqlite"))
    try:
        decision = service.check(make_proposal(), make_instrument())
        assert decision.approved
        assert store.decision_count() == 1
        approval = store.load_approval("sig-1")
        assert isinstance(approval, Approval)
        assert approval.quantity == Decimal("1")
        assert approval.stop_price == Decimal("95")
        assert approval.target_price == Decimal("115")
        assert approval.consumed_at_ms is None
    finally:
        store.close()


def test_reapproving_the_same_signal_id_is_a_clean_error(tmp_path) -> None:
    store, service = make_service(str(tmp_path / "risk.sqlite"))
    try:
        assert service.check(make_proposal(), make_instrument()).approved

        with pytest.raises(ApprovalError, match="already has an approval"):
            service.check(make_proposal(), make_instrument())

        assert store.decision_count() == 1
        approval = store.load_approval("sig-1")
        assert approval is not None
        assert approval.filled_quantity == Decimal("0")
        assert approval.consumed_at_ms is None
    finally:
        store.close()


def test_rejected_check_is_journaled_without_an_approval(tmp_path) -> None:
    store, service = make_service(str(tmp_path / "risk.sqlite"))
    try:
        decision = service.check(make_proposal(target="105"), make_instrument())
        assert not decision.approved
        assert store.decision_count() == 1
        assert store.load_approval("sig-1") is None
        rows = store.decisions_for("sig-1")
        payload = json.loads(rows[0]["decision_json"])
        assert "reward_risk_too_low" in payload["reasons"]
    finally:
        store.close()


def test_approval_is_single_use_and_fill_updates_state(tmp_path) -> None:
    store, service = make_service(str(tmp_path / "risk.sqlite"))
    try:
        service.check(make_proposal(), make_instrument())
        state = service.record_fill("sig-1", open_fill(fee="0.1"))
        assert "BTC/USDT" in state.positions
        assert store.load_approval("sig-1").consumed_at_ms is not None

        with pytest.raises(ApprovalError):
            service.record_fill("sig-1", open_fill())

        status = service.status()
        assert status.open_positions == 1

        service.record_fill("sig-1", close_fill(fee="0.11"))
        assert service.status().open_positions == 0
    finally:
        store.close()


def test_unknown_fill_is_rejected(tmp_path) -> None:
    store, service = make_service(str(tmp_path / "risk.sqlite"))
    try:
        with pytest.raises(ApprovalError):
            service.record_fill("missing", open_fill())
    finally:
        store.close()


def test_restart_preserves_kill_switch_and_resume(tmp_path) -> None:
    path = str(tmp_path / "risk.sqlite")
    store, service = make_service(path)
    service.engage_kill_switch("manual stop")
    store.close()

    store2, service2 = make_service(path)
    try:
        status = service2.status()
        assert status.kill_switch is not None
        assert status.trading_allowed is False
        service2.resume("RESUME TRADING")
        assert service2.status().kill_switch is None
    finally:
        store2.close()


def test_drawdown_check_persists_the_kill_switch(tmp_path) -> None:
    path = str(tmp_path / "risk.sqlite")
    store, service = make_service(path)
    try:
        state = PortfolioState.new(Decimal("1000"), NOW_MS)
        state.cash = Decimal("800")
        store.save_state(state, NOW_MS)

        decision = service.check(make_proposal(), make_instrument())

        assert RejectReason.MAX_DRAWDOWN in decision.reasons
        assert service.status().kill_switch is not None
    finally:
        store.close()

    store2, service2 = make_service(path)
    try:
        assert service2.status().kill_switch is not None
    finally:
        store2.close()


def test_a_future_risk_mark_is_not_fresh(tmp_path) -> None:
    store, service = make_service(str(tmp_path / "risk.sqlite"))
    try:
        state = PortfolioState.new(Decimal("1000"), NOW_MS + 1_000)
        store.save_state(state, NOW_MS + 1_000)

        status = service.status(now_ms=NOW_MS)

        assert status.last_mark_ms == NOW_MS + 1_000
        assert status.trading_allowed is False
    finally:
        store.close()


def test_stale_state_rejects_a_check(tmp_path) -> None:
    store, service = make_service(str(tmp_path / "risk.sqlite"))
    try:
        state = PortfolioState.new(Decimal("1000"), NOW_MS - 600_000)
        store.save_state(state, NOW_MS - 600_000)
        decision = service.check(make_proposal(), make_instrument())
        assert RejectReason.STALE_STATE in decision.reasons
    finally:
        store.close()


def test_mark_round_trips_through_sqlite(tmp_path) -> None:
    path = str(tmp_path / "risk.sqlite")
    store, service = make_service(path)
    try:
        service.check(make_proposal(), make_instrument())
        service.record_fill("sig-1", open_fill())
        status = service.mark({"BTC/USDT": Decimal("110")})
        assert status.equity == Decimal("1010")
    finally:
        store.close()

    store2, service2 = make_service(path)
    try:
        assert service2.status().equity == Decimal("1010")
    finally:
        store2.close()


def test_file_database_uses_wal_and_a_busy_timeout(tmp_path) -> None:
    path = tmp_path / "risk.sqlite"
    store = RiskStateStore(path)
    try:
        mode = store._conn.execute("PRAGMA journal_mode").fetchone()[0]
        timeout_ms = store._conn.execute("PRAGMA busy_timeout").fetchone()[0]
    finally:
        store.close()

    assert str(mode).lower() == "wal"
    assert timeout_ms == 30_000

    reopened = RiskStateStore(path)
    try:
        assert str(reopened._conn.execute("PRAGMA busy_timeout").fetchone()[0]) == "30000"
    finally:
        reopened.close()


def test_readonly_store_reads_state_without_mutating(tmp_path) -> None:
    path = tmp_path / "risk.sqlite"
    store, service = make_service(str(path))
    try:
        service.mark({"BTC/USDT": Decimal("110")})
    finally:
        store.close()

    readonly = RiskStateStore(path, readonly=True)
    try:
        state = readonly.load_state(NOW_MS, Decimal("1000"))
        assert state.cash == Decimal("1000")
        assert state.last_mark_ms == NOW_MS
    finally:
        readonly.close()


def test_readonly_store_refuses_a_missing_database(tmp_path) -> None:
    path = tmp_path / "missing.sqlite"
    with pytest.raises(StoreError, match="does not exist"):
        RiskStateStore(path, readonly=True)
    assert not path.exists()


def test_readonly_store_does_not_initialize_an_empty_database(tmp_path) -> None:
    path = tmp_path / "empty.sqlite"
    store = RiskStateStore(path)
    store.close()
    readonly = RiskStateStore(path, readonly=True)
    try:
        with pytest.raises(StoreError, match="not initialized"):
            readonly.load_state(NOW_MS, Decimal("1000"))
    finally:
        readonly.close()


def test_rechecking_an_approved_signal_id_rejects_any_new_decision(tmp_path) -> None:
    store, service = make_service(str(tmp_path / "risk.sqlite"))
    try:
        assert service.check(make_proposal(), make_instrument()).approved

        with pytest.raises(ApprovalError, match="already has an approval"):
            service.check(make_proposal(target="105"), make_instrument())

        assert store.decision_count() == 1
        approval = store.load_approval("sig-1")
        assert approval is not None
        assert approval.quantity == Decimal("1")
    finally:
        store.close()


def test_an_empty_mark_is_rejected_without_refreshing_the_clock(tmp_path) -> None:
    store, service = make_service(str(tmp_path / "risk.sqlite"))
    try:
        before = service.status(now_ms=NOW_MS)
        with pytest.raises(ValueError, match="at least one price"):
            service.mark({}, now_ms=NOW_MS + 5_000)
        after = service.status(now_ms=NOW_MS + 5_000)
        assert after.last_mark_ms == before.last_mark_ms == NOW_MS
    finally:
        store.close()


@pytest.mark.parametrize("price", ["nan", "inf", "-inf"])
def test_a_non_finite_mark_is_rejected_without_changing_state(tmp_path, price: str) -> None:
    store, service = make_service(str(tmp_path / "risk.sqlite"))
    try:
        service.check(make_proposal(), make_instrument())
        service.record_fill("sig-1", open_fill())
        before = service.status(now_ms=NOW_MS)

        with pytest.raises(ValueError, match="finite"):
            service.mark({"BTC/USDT": Decimal(price)}, now_ms=NOW_MS + 5_000)

        after = service.status(now_ms=NOW_MS + 5_000)
        assert after.last_mark_ms == before.last_mark_ms
        assert after.exposure == before.exposure
    finally:
        store.close()


def _execute(path, sql: str, params: tuple[object, ...] = ()) -> None:
    conn = sqlite3.connect(str(path))
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("cash", "NaN"),
        ("cash", "oops"),
        ("cash", "-1"),
        ("cash", b"1000"),
        ("peak_equity", "Infinity"),
        ("peak_equity", "0"),
        ("peak_equity", b"1000.0"),
        ("day_start_equity", "-5"),
        ("realized_pnl_today", "NaN"),
        ("day_utc", "not-a-date"),
        ("day_utc", b"20250101"),
        ("kill_switch_json", "{bad json"),
        ("kill_switch_json", "[]"),
        ("kill_switch_json", b"{}"),
        (
            "kill_switch_json",
            '{"reason": 1, "engaged_at_ms": 1, "engaged_by": "test"}',
        ),
        (
            "kill_switch_json",
            '{"reason": "stop", "engaged_at_ms": "1", "engaged_by": "test"}',
        ),
        (
            "kill_switch_json",
            '{"reason": "stop", "engaged_at_ms": true, "engaged_by": "test"}',
        ),
        (
            "kill_switch_json",
            '{"reason": "stop", "engaged_at_ms": 1, "engaged_by": 3}',
        ),
        ("last_mark_ms", "oops"),
        ("last_mark_ms", b"123"),
    ],
)
def test_corrupt_risk_state_rows_fail_closed(tmp_path, column: str, value: object) -> None:
    path = tmp_path / "risk.sqlite"
    store, service = make_service(str(path))
    try:
        service.status()
    finally:
        store.close()
    _execute(path, f"UPDATE risk_state SET {column} = ? WHERE id = 1", (value,))

    reopened = RiskStateStore(path)
    try:
        with pytest.raises(StoreError):
            reopened.load_state(NOW_MS, Decimal("1000"))
    finally:
        reopened.close()


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("quantity", "NaN"),
        ("quantity", "0"),
        ("quantity", b"1"),
        ("entry_price", "oops"),
        ("stop_price", "-1"),
        ("current_price", "Infinity"),
        ("entry_fee", "-0.1"),
        ("opened_at_ms", "oops"),
        ("opened_at_ms", b"123"),
    ],
)
def test_corrupt_position_rows_fail_closed(tmp_path, column: str, value: object) -> None:
    path = tmp_path / "risk.sqlite"
    store, service = make_service(str(path))
    try:
        service.check(make_proposal(), make_instrument())
        service.record_fill("sig-1", open_fill())
    finally:
        store.close()
    _execute(path, f"UPDATE positions SET {column} = ? WHERE symbol = 'BTC/USDT'", (value,))

    reopened = RiskStateStore(path)
    try:
        with pytest.raises(StoreError):
            reopened.load_state(NOW_MS, Decimal("1000"))
    finally:
        reopened.close()


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("quantity", "NaN"),
        ("quantity", "0"),
        ("quantity", b"1"),
        ("symbol", b"BTC/USDT"),
        ("notional", "oops"),
        ("stop_price", "Infinity"),
        ("target_price", "-1"),
        ("created_at_ms", "oops"),
        ("created_at_ms", b"123"),
        ("consumed_at_ms", "oops"),
        ("filled_quantity", "-1"),
        ("filled_quantity", "NaN"),
        ("filled_notional", "Infinity"),
        ("filled_quote_fee", "oops"),
        ("filled_base_fee", "-0.1"),
    ],
)
def test_corrupt_approval_rows_fail_closed(tmp_path, column: str, value: object) -> None:
    path = tmp_path / "risk.sqlite"
    store, service = make_service(str(path))
    try:
        service.check(make_proposal(), make_instrument())
    finally:
        store.close()
    _execute(path, f"UPDATE approvals SET {column} = ? WHERE signal_id = 'sig-1'", (value,))

    reopened = RiskStateStore(path)
    try:
        with pytest.raises(StoreError):
            reopened.load_approval("sig-1")
    finally:
        reopened.close()


def test_a_corrupt_risk_state_blocks_risk_status(tmp_path) -> None:
    path = tmp_path / "risk.sqlite"
    store, service = make_service(str(path))
    try:
        service.status()
    finally:
        store.close()
    _execute(path, "UPDATE risk_state SET cash = 'NaN' WHERE id = 1")

    reopened, reopened_service = make_service(str(path))
    try:
        with pytest.raises(StoreError, match="finite"):
            reopened_service.status()
    finally:
        reopened.close()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("approved", "false"),
        ("signal_id", "other"),
        ("signal_id", 123),
        ("approved_quantity", "NaN"),
        ("approved_quantity", 100),
        ("approved_quantity", True),
        ("approved_notional", "Infinity"),
        ("risk_amount", "oops"),
        ("reward_risk", "-Infinity"),
        ("reasons", "reward_risk_too_low"),
        ("reasons", [1]),
        ("reasons", None),
        ("rule_trace", "checked limits"),
        ("rule_trace", [1]),
    ],
)
def test_corrupt_stored_decisions_fail_closed(tmp_path, field: str, value: object) -> None:
    path = tmp_path / "risk.sqlite"
    store, service = make_service(str(path))
    try:
        assert service.check(make_proposal(), make_instrument()).approved
        rows = store.decisions_for("sig-1")
        payload = json.loads(str(rows[-1]["decision_json"]))
        assert payload["approved"] is True
    finally:
        store.close()
    payload[field] = value
    _execute(
        path,
        "UPDATE decisions SET decision_json = ? WHERE signal_id = 'sig-1'",
        (json.dumps(payload),),
    )

    reopened, reopened_service = make_service(str(path))
    try:
        with pytest.raises(StoreError, match="corrupt"):
            reopened_service.decision("sig-1")
    finally:
        reopened.close()


@pytest.mark.parametrize("cash", ["1000", 1000, True])
def test_risk_service_rejects_non_decimal_initial_cash(cash: object) -> None:
    store = RiskStateStore(":memory:")
    try:
        with pytest.raises(ValueError, match="initial_cash"):
            RiskService(store, RiskLimits(), initial_cash=cash)  # type: ignore[arg-type]
    finally:
        store.close()


def test_risk_service_rejects_wrongly_typed_inputs(tmp_path) -> None:
    store, service = make_service(str(tmp_path / "risk.sqlite"))
    try:
        with pytest.raises(ValueError, match="integer"):
            service.status(now_ms=True)
        with pytest.raises(ValueError, match="Decimal"):
            service.mark({"BTC/USDT": "100"}, now_ms=NOW_MS)  # type: ignore[dict-item]
        with pytest.raises(ValueError, match="positive"):
            service.resume(RESUME_PHRASE, now_ms=0)

        bad_fill = Fill(
            FillAction.OPEN,
            "BTC/USDT",
            "1",  # type: ignore[arg-type]
            Decimal("100"),
            Decimal("0"),
            NOW_MS,
        )
        with pytest.raises(ApprovalError, match="Decimal"):
            service.record_fill("sig-1", bad_fill)
        bad_time = Fill(
            FillAction.OPEN,
            "BTC/USDT",
            Decimal("1"),
            Decimal("100"),
            Decimal("0"),
            True,  # type: ignore[arg-type]
        )
        with pytest.raises(ApprovalError, match="integer"):
            service.record_fill("sig-1", bad_time)
    finally:
        store.close()
