from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import pytest

import nomicronix.execution.__main__ as cli
from nomicronix.execution.config import ExecutionConfig
from nomicronix.execution.models import (
    ExchangeError,
    IntentState,
    OrderStatus,
    Reconciliation,
    utc_now_ms,
)
from nomicronix.execution.preflight import FAIL, PASS, WARN
from nomicronix.execution.preflight import evaluate_preflight as _evaluate_preflight
from nomicronix.execution.store import ExecutionStore
from nomicronix.risk_engine.config import load_limits
from nomicronix.risk_engine.models import KillSwitch, RiskStatus
from nomicronix.risk_engine.service import RiskService
from nomicronix.risk_engine.store import RiskStateStore
from nomicronix.signal_delivery.readiness import (
    CriterionResult,
    PromotionCriteria,
    ReadinessReport,
)
from nomicronix.signal_delivery.store import DeliveryStore
from tests.execution.fakes import NOW_MS, FakeAdapter, make_intent, make_order
from tests.signal_delivery.fakes import make_candidate

CRITERIA = (
    ("closed-trades", "closed paper trades"),
    ("track-record-days", "track record days"),
    ("net-expectancy", "expectancy after costs"),
    ("paper-drawdown", "paper max drawdown"),
    ("delivery-health", "failed or pending deliveries"),
    ("ledger-integrity", "delivered alerts vs paper trades"),
)

LIVE_CONFIG = """
[execution]
exchange = "binance"
market_type = "spot"
dry_run = false
allow_live = true
stage = "approved"
require_readiness = true
"""


def ready_report(*failing: str) -> ReadinessReport:
    criteria = tuple(
        CriterionResult(
            key=key,
            label=label,
            passed=key not in failing,
            actual="30",
            required=">= 30",
        )
        for key, label in CRITERIA
    )
    return ReadinessReport(
        ready=not failing,
        closed_trades=30,
        track_record_days=Decimal("30"),
        gross_pnl=Decimal("100"),
        net_pnl=Decimal("80"),
        expectancy=Decimal("2.666"),
        max_drawdown_pct=Decimal("0.01"),
        costs=Decimal("20"),
        criteria=criteria,
    )


def ready_risk_status(**overrides: object) -> RiskStatus:
    values: dict[str, object] = {
        "equity": Decimal("1000"),
        "peak_equity": Decimal("1000"),
        "drawdown_pct": Decimal("0"),
        "day_start_equity": Decimal("1000"),
        "daily_pnl": Decimal("0"),
        "daily_loss_pct": Decimal("0"),
        "open_positions": 0,
        "open_risk": Decimal("0"),
        "exposure": Decimal("0"),
        "trading_allowed": True,
        "kill_switch": None,
        "last_mark_ms": NOW_MS,
    }
    values.update(overrides)
    return RiskStatus(**values)  # type: ignore[arg-type]


def evaluate_preflight(config: ExecutionConfig, **kwargs: object):
    kwargs.setdefault("risk_status", ready_risk_status())
    kwargs.setdefault("max_mark_age_ms", 300_000)
    kwargs.setdefault("reconciliation", Reconciliation())
    return _evaluate_preflight(config, **kwargs)  # type: ignore[arg-type]


def live_config() -> ExecutionConfig:
    return ExecutionConfig(dry_run=False, allow_live=True, stage="approved")


def check_status(report, name: str) -> str:
    return next(check.status for check in report.checks if check.name == name)


def test_every_gate_passes() -> None:
    adapter = FakeAdapter(permissions={"read", "spot"})
    report = evaluate_preflight(
        live_config(),
        key_present=True,
        key_hint="***1234",
        adapter=adapter,
        readiness=ready_report(),
        now_ms=NOW_MS,
    )

    assert report.ready is True
    assert {check.status for check in report.checks} == {PASS}
    assert "READY" in report.render()


def test_live_switches_block_by_default() -> None:
    report = evaluate_preflight(
        ExecutionConfig(),
        key_present=True,
        key_hint="***1234",
        adapter=FakeAdapter(permissions={"read"}),
        readiness=ready_report(),
        now_ms=NOW_MS,
    )

    assert report.ready is False
    assert check_status(report, "live-switches") == FAIL
    assert "dry_run = true" in report.render()


def test_a_withdrawal_key_blocks() -> None:
    report = evaluate_preflight(
        live_config(),
        key_present=True,
        key_hint="***1234",
        adapter=FakeAdapter(permissions={"read", "withdraw"}),
        readiness=ready_report(),
        now_ms=NOW_MS,
    )

    assert report.ready is False
    assert check_status(report, "key-permissions") == FAIL


def test_an_unrestricted_key_blocks() -> None:
    report = evaluate_preflight(
        live_config(),
        key_present=True,
        key_hint="***1234",
        adapter=FakeAdapter(permissions={"read"}, ip_restricted=False),
        readiness=ready_report(),
        now_ms=NOW_MS,
    )

    assert report.ready is False
    assert check_status(report, "ip-restriction") == FAIL
    assert "not IP restricted" in report.render()


def test_unknown_ip_restriction_only_warns() -> None:
    report = evaluate_preflight(
        live_config(),
        key_present=True,
        key_hint="***1234",
        adapter=FakeAdapter(permissions={"read"}, ip_restricted=None),
        readiness=ready_report(),
        now_ms=NOW_MS,
    )

    assert report.ready is True
    assert check_status(report, "ip-restriction") == WARN


def test_an_ip_restriction_probe_error_blocks() -> None:
    adapter = FakeAdapter(permissions={"read"})
    adapter.failures["fetch_ip_restriction"] = ExchangeError(
        "fetch_permissions failed: offline", code="network_error"
    )

    report = evaluate_preflight(
        live_config(),
        key_present=True,
        key_hint="***1234",
        adapter=adapter,
        readiness=ready_report(),
        now_ms=NOW_MS,
    )

    assert report.ready is False
    detail = next(check.detail for check in report.checks if check.name == "ip-restriction")
    assert check_status(report, "ip-restriction") == FAIL
    assert "network_error" in detail


def test_unreported_permissions_only_warn() -> None:
    report = evaluate_preflight(
        live_config(),
        key_present=True,
        key_hint="***1234",
        adapter=FakeAdapter(permissions=set()),
        readiness=ready_report(),
        now_ms=NOW_MS,
    )

    assert report.ready is True
    assert check_status(report, "key-permissions") == WARN


def test_a_skewed_clock_blocks() -> None:
    report = evaluate_preflight(
        live_config(),
        key_present=True,
        key_hint="***1234",
        adapter=FakeAdapter(permissions={"read"}),
        readiness=ready_report(),
        now_ms=NOW_MS + 10_000,
    )

    assert report.ready is False
    assert check_status(report, "clock-skew") == FAIL


def test_an_unreachable_trading_api_is_named_in_the_clock_check() -> None:
    adapter = FakeAdapter(permissions={"read"})

    def unreachable() -> int:
        raise ExchangeError("fetch_time failed: offline", code="network_error")

    adapter.server_time_ms = unreachable  # type: ignore[method-assign]

    report = evaluate_preflight(
        live_config(),
        key_present=True,
        key_hint="***1234",
        adapter=adapter,
        readiness=ready_report(),
        now_ms=NOW_MS,
    )

    detail = next(check.detail for check in report.checks if check.name == "clock-skew")
    assert check_status(report, "clock-skew") == FAIL
    assert "unreachable" in detail
    assert "network_error" in detail


def test_an_unverifiable_key_blocks_instead_of_warning() -> None:
    adapter = FakeAdapter(permissions=set())
    adapter.failures["fetch_permissions"] = ExchangeError(
        "fetch_permissions failed: offline", code="network_error"
    )

    report = evaluate_preflight(
        live_config(),
        key_present=True,
        key_hint="***1234",
        adapter=adapter,
        readiness=ready_report(),
        now_ms=NOW_MS,
    )

    assert report.ready is False
    assert check_status(report, "key-permissions") == FAIL


def test_missing_server_time_only_warns() -> None:
    adapter = FakeAdapter(permissions={"read"})
    adapter.server_time_ms = lambda: None  # type: ignore[method-assign]

    report = evaluate_preflight(
        live_config(),
        key_present=True,
        key_hint="***1234",
        adapter=adapter,
        readiness=ready_report(),
        now_ms=NOW_MS,
    )

    assert report.ready is True
    assert check_status(report, "clock-skew") == WARN


def test_a_failing_readiness_record_blocks() -> None:
    report = evaluate_preflight(
        live_config(),
        key_present=True,
        key_hint="***1234",
        adapter=FakeAdapter(permissions={"read"}),
        readiness=ready_report("closed-trades"),
        now_ms=NOW_MS,
    )

    assert report.ready is False
    assert check_status(report, "readiness") == FAIL
    assert "failing readiness criteria" in report.render()


def test_an_unreadable_readiness_record_blocks_with_the_reason() -> None:
    report = evaluate_preflight(
        live_config(),
        key_present=True,
        key_hint="***1234",
        adapter=FakeAdapter(permissions={"read"}),
        readiness=ready_report(),
        readiness_error="delivery database missing.sqlite does not exist",
        now_ms=NOW_MS,
    )

    assert report.ready is False
    assert check_status(report, "readiness") == FAIL
    detail = next(check.detail for check in report.checks if check.name == "readiness")
    assert "not checked" in detail
    assert "delivery database missing.sqlite does not exist" in detail


def test_a_missing_reconciliation_report_blocks() -> None:
    report = evaluate_preflight(
        live_config(),
        key_present=True,
        key_hint="***1234",
        adapter=FakeAdapter(permissions={"read"}),
        readiness=ready_report(),
        reconciliation=None,
        now_ms=NOW_MS,
    )

    assert report.ready is False
    assert check_status(report, "reconcile") == FAIL
    detail = next(check.detail for check in report.checks if check.name == "reconcile")
    assert "not checked" in detail


def test_an_unreadable_reconciliation_blocks_with_the_reason() -> None:
    report = evaluate_preflight(
        live_config(),
        key_present=True,
        key_hint="***1234",
        adapter=FakeAdapter(permissions={"read"}),
        readiness=ready_report(),
        reconciliation=None,
        reconcile_error="execution database missing.sqlite does not exist",
        now_ms=NOW_MS,
    )

    assert report.ready is False
    assert check_status(report, "reconcile") == FAIL
    detail = next(check.detail for check in report.checks if check.name == "reconcile")
    assert "execution database missing.sqlite does not exist" in detail


def test_an_unclean_reconciliation_blocks() -> None:
    report = evaluate_preflight(
        live_config(),
        key_present=True,
        key_hint="***1234",
        adapter=FakeAdapter(permissions={"read"}),
        readiness=ready_report(),
        reconciliation=Reconciliation(
            unknown_orders=("nx-ghost",),
            detail=("unknown_order: nx-ghost (ex-ghost)",),
        ),
        now_ms=NOW_MS,
    )

    assert report.ready is False
    assert check_status(report, "reconcile") == FAIL
    detail = next(check.detail for check in report.checks if check.name == "reconcile")
    assert "1 unknown order(s)" in detail
    assert "unknown_order: nx-ghost (ex-ghost)" in detail


def test_a_pending_terminal_reconciliation_update_blocks() -> None:
    report = evaluate_preflight(
        live_config(),
        key_present=True,
        key_hint="***1234",
        adapter=FakeAdapter(permissions={"read"}),
        readiness=ready_report(),
        reconciliation=Reconciliation(
            detail=("pending_order_update: nx-1 is CANCELED at the exchange",)
        ),
        now_ms=NOW_MS,
    )

    assert report.ready is False
    assert check_status(report, "reconcile") == FAIL
    detail = next(check.detail for check in report.checks if check.name == "reconcile")
    assert "pending_order_update" in detail
    assert "run reconcile" in detail


def test_missing_credentials_and_adapter_block() -> None:
    report = evaluate_preflight(
        live_config(),
        key_present=False,
        key_hint=None,
        adapter=None,
        readiness=ready_report(),
        now_ms=NOW_MS,
    )

    assert report.ready is False
    for name in (
        "credentials",
        "spot-market",
        "key-permissions",
        "ip-restriction",
        "clock-skew",
    ):
        assert check_status(report, name) == FAIL


def test_an_engaged_kill_switch_blocks() -> None:
    report = evaluate_preflight(
        live_config(),
        key_present=True,
        key_hint="***1234",
        adapter=FakeAdapter(permissions={"read"}),
        readiness=ready_report(),
        risk_status=ready_risk_status(
            trading_allowed=False,
            kill_switch=KillSwitch("manual stop", NOW_MS, "owner"),
        ),
        now_ms=NOW_MS,
    )

    assert report.ready is False
    assert check_status(report, "risk") == FAIL
    detail = next(check.detail for check in report.checks if check.name == "risk")
    assert "kill switch engaged (manual stop)" in detail


def test_a_stale_risk_mark_blocks() -> None:
    report = evaluate_preflight(
        live_config(),
        key_present=True,
        key_hint="***1234",
        adapter=FakeAdapter(permissions={"read"}),
        readiness=ready_report(),
        risk_status=ready_risk_status(
            trading_allowed=False,
            last_mark_ms=NOW_MS - 600_000,
        ),
        now_ms=NOW_MS,
    )

    assert report.ready is False
    assert check_status(report, "risk") == FAIL
    detail = next(check.detail for check in report.checks if check.name == "risk")
    assert "risk mark is stale" in detail


def test_a_stale_risk_mark_blocks_even_when_trading_is_allowed() -> None:
    report = evaluate_preflight(
        live_config(),
        key_present=True,
        key_hint="***1234",
        adapter=FakeAdapter(permissions={"read"}),
        readiness=ready_report(),
        risk_status=ready_risk_status(
            trading_allowed=True,
            last_mark_ms=NOW_MS - 600_000,
        ),
        now_ms=NOW_MS,
    )

    assert report.ready is False
    assert check_status(report, "risk") == FAIL
    detail = next(check.detail for check in report.checks if check.name == "risk")
    assert "risk mark is stale" in detail


def test_a_future_risk_mark_blocks() -> None:
    report = evaluate_preflight(
        live_config(),
        key_present=True,
        key_hint="***1234",
        adapter=FakeAdapter(permissions={"read"}),
        readiness=ready_report(),
        risk_status=ready_risk_status(trading_allowed=True, last_mark_ms=NOW_MS + 1_000),
        now_ms=NOW_MS,
    )

    assert report.ready is False
    assert check_status(report, "risk") == FAIL
    detail = next(check.detail for check in report.checks if check.name == "risk")
    assert "risk mark is in the future" in detail


def test_a_risk_loss_limit_blocks() -> None:
    report = evaluate_preflight(
        live_config(),
        key_present=True,
        key_hint="***1234",
        adapter=FakeAdapter(permissions={"read"}),
        readiness=ready_report(),
        risk_status=ready_risk_status(
            trading_allowed=False,
            daily_loss_pct=Decimal("0.04"),
            drawdown_pct=Decimal("0.11"),
        ),
        now_ms=NOW_MS,
    )

    assert report.ready is False
    assert check_status(report, "risk") == FAIL
    detail = next(check.detail for check in report.checks if check.name == "risk")
    assert "daily loss 0.04" in detail
    assert "drawdown 0.11" in detail


def test_a_missing_risk_state_blocks() -> None:
    report = evaluate_preflight(
        live_config(),
        key_present=True,
        key_hint="***1234",
        adapter=FakeAdapter(permissions={"read"}),
        readiness=ready_report(),
        risk_status=None,
        risk_error="risk database missing.sqlite does not exist",
        now_ms=NOW_MS,
    )

    assert report.ready is False
    assert check_status(report, "risk") == FAIL
    detail = next(check.detail for check in report.checks if check.name == "risk")
    assert "risk database missing.sqlite does not exist" in detail


class CurrentClockFake(FakeAdapter):
    """A fake whose server time is the real local clock."""

    def server_time_ms(self) -> int | None:
        return utc_now_ms()


def storage(tmp_path: Path) -> list[str]:
    return [
        "--delivery-db",
        str(tmp_path / "delivery.sqlite"),
        "--risk-db",
        str(tmp_path / "risk.sqlite"),
        "--execution-db",
        str(tmp_path / "execution.sqlite"),
        "--cash",
        "1000",
    ]


def install_adapter(
    monkeypatch: pytest.MonkeyPatch,
    adapter: FakeAdapter | None = None,
) -> FakeAdapter:
    fake = adapter or CurrentClockFake(permissions={"read"})
    monkeypatch.setattr(cli, "make_adapter", lambda config, credentials=None: fake)
    return fake


def seed_risk_db(path: Path, *, engage_kill: bool = False) -> None:
    store = RiskStateStore(path)
    try:
        now_ms = utc_now_ms()
        risk = RiskService(
            store,
            load_limits(),
            initial_cash=Decimal("1000"),
            clock=lambda: now_ms,
        )
        risk.mark({"BTC/USDT": Decimal("100")}, now_ms=now_ms)
        if engage_kill:
            risk.engage_kill_switch("manual stop", now_ms=now_ms)
    finally:
        store.close()


def seed_delivery_db(path: Path) -> None:
    store = DeliveryStore(path)
    store.close()


def seed_execution_db(path: Path) -> None:
    store = ExecutionStore(path)
    store.close()


def test_cli_preflight_is_ready_exit_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    config = tmp_path / "execution.toml"
    config.write_text(LIVE_CONFIG, encoding="utf-8")
    fake = install_adapter(monkeypatch)
    monkeypatch.setenv("NOMICRONIX_BINANCE_API_KEY", "test-key-1234")
    monkeypatch.setenv("NOMICRONIX_BINANCE_API_SECRET", "test-secret")
    monkeypatch.setattr(cli, "evaluate_readiness", lambda *a, **k: ready_report())
    seed_risk_db(tmp_path / "risk.sqlite")
    seed_delivery_db(tmp_path / "delivery.sqlite")
    seed_execution_db(tmp_path / "execution.sqlite")

    code = cli.main(
        [
            "preflight",
            *storage(tmp_path),
            "--config",
            str(config),
            "--json",
        ]
    )

    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ready"] is True
    assert payload["kind"] == "execution-preflight"
    assert {check["status"] for check in payload["checks"]} == {PASS}
    assert fake.private_calls == [
        "open_orders:*",
        "balances",
        "fetch_permissions",
        "fetch_ip_restriction",
    ]


def test_cli_preflight_blocks_on_the_kill_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    config = tmp_path / "execution.toml"
    config.write_text(LIVE_CONFIG, encoding="utf-8")
    install_adapter(monkeypatch)
    monkeypatch.setenv("NOMICRONIX_BINANCE_API_KEY", "test-key-1234")
    monkeypatch.setenv("NOMICRONIX_BINANCE_API_SECRET", "test-secret")
    monkeypatch.setattr(cli, "evaluate_readiness", lambda *a, **k: ready_report())
    seed_risk_db(tmp_path / "risk.sqlite", engage_kill=True)

    code = cli.main(["preflight", *storage(tmp_path), "--config", str(config), "--json"])

    payload = json.loads(capsys.readouterr().out)
    assert code == 2
    assert payload["ready"] is False
    risk = next(check for check in payload["checks"] if check["name"] == "risk")
    assert risk["status"] == FAIL
    assert "kill switch engaged" in risk["detail"]


def test_cli_preflight_missing_risk_db_fails_closed_without_creating_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    config = tmp_path / "execution.toml"
    config.write_text(LIVE_CONFIG, encoding="utf-8")
    install_adapter(monkeypatch)
    monkeypatch.setenv("NOMICRONIX_BINANCE_API_KEY", "test-key-1234")
    monkeypatch.setenv("NOMICRONIX_BINANCE_API_SECRET", "test-secret")
    monkeypatch.setattr(cli, "evaluate_readiness", lambda *a, **k: ready_report())
    risk_path = tmp_path / "risk.sqlite"

    code = cli.main(["preflight", *storage(tmp_path), "--config", str(config), "--json"])

    payload = json.loads(capsys.readouterr().out)
    assert code == 2
    risk = next(check for check in payload["checks"] if check["name"] == "risk")
    assert risk["status"] == FAIL
    assert not risk_path.exists()


def test_cli_preflight_reports_an_unrestricted_key_exit_two(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    config = tmp_path / "execution.toml"
    config.write_text(LIVE_CONFIG, encoding="utf-8")
    fake = install_adapter(monkeypatch, CurrentClockFake(permissions={"read"}, ip_restricted=False))
    monkeypatch.setenv("NOMICRONIX_BINANCE_API_KEY", "test-key-1234")
    monkeypatch.setenv("NOMICRONIX_BINANCE_API_SECRET", "test-secret")
    monkeypatch.setattr(cli, "evaluate_readiness", lambda *a, **k: ready_report())

    code = cli.main(["preflight", *storage(tmp_path), "--config", str(config), "--json"])

    payload = json.loads(capsys.readouterr().out)
    assert code == 2
    assert payload["ready"] is False
    check = next(item for item in payload["checks"] if item["name"] == "ip-restriction")
    assert check["status"] == FAIL
    assert fake.private_calls == ["fetch_permissions", "fetch_ip_restriction"]


def test_cli_preflight_without_credentials_exits_two(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    config = tmp_path / "execution.toml"
    config.write_text(LIVE_CONFIG, encoding="utf-8")
    fake = install_adapter(monkeypatch)
    monkeypatch.delenv("NOMICRONIX_BINANCE_API_KEY", raising=False)
    monkeypatch.delenv("NOMICRONIX_BINANCE_API_SECRET", raising=False)
    monkeypatch.setattr(cli, "evaluate_readiness", lambda *a, **k: ready_report())

    code = cli.main(["preflight", *storage(tmp_path), "--config", str(config)])

    out = capsys.readouterr().out
    assert code == 2
    assert "NOT READY" in out
    assert "credentials: set NOMICRONIX_BINANCE_API_KEY" in out
    assert fake.private_calls == []


def test_cli_preflight_reports_a_blocked_paper_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    config = tmp_path / "execution.toml"
    config.write_text(LIVE_CONFIG, encoding="utf-8")
    install_adapter(monkeypatch)
    monkeypatch.setenv("NOMICRONIX_BINANCE_API_KEY", "test-key-1234")
    monkeypatch.setenv("NOMICRONIX_BINANCE_API_SECRET", "test-secret")
    monkeypatch.setattr(
        cli,
        "evaluate_readiness",
        lambda *a, **k: ready_report("closed-trades"),
    )
    seed_delivery_db(tmp_path / "delivery.sqlite")

    code = cli.main(["preflight", *storage(tmp_path), "--config", str(config), "--json"])

    payload = json.loads(capsys.readouterr().out)
    assert code == 2
    assert payload["ready"] is False
    readiness = next(check for check in payload["checks"] if check["name"] == "readiness")
    assert readiness["status"] == FAIL
    assert "closed paper trades" in readiness["detail"]


def test_cli_preflight_missing_delivery_db_fails_closed_without_creating_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    config = tmp_path / "execution.toml"
    config.write_text(LIVE_CONFIG, encoding="utf-8")
    install_adapter(monkeypatch)
    monkeypatch.setenv("NOMICRONIX_BINANCE_API_KEY", "test-key-1234")
    monkeypatch.setenv("NOMICRONIX_BINANCE_API_SECRET", "test-secret")
    seed_risk_db(tmp_path / "risk.sqlite")
    delivery_path = tmp_path / "delivery.sqlite"

    code = cli.main(["preflight", *storage(tmp_path), "--config", str(config), "--json"])

    payload = json.loads(capsys.readouterr().out)
    assert code == 2
    assert payload["ready"] is False
    readiness = next(check for check in payload["checks"] if check["name"] == "readiness")
    assert readiness["status"] == FAIL
    assert "not checked" in readiness["detail"]
    assert "does not exist" in readiness["detail"]
    assert not delivery_path.exists()


def test_cli_preflight_uses_delivery_config_promotion_criteria(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    config = tmp_path / "execution.toml"
    config.write_text(LIVE_CONFIG, encoding="utf-8")
    delivery_config = tmp_path / "delivery.toml"
    delivery_config.write_text("[promotion]\nmin_closed_trades = 77\nmin_days = 45\n")
    install_adapter(monkeypatch)
    monkeypatch.setenv("NOMICRONIX_BINANCE_API_KEY", "test-key-1234")
    monkeypatch.setenv("NOMICRONIX_BINANCE_API_SECRET", "test-secret")
    seen: list[PromotionCriteria] = []

    def fake_readiness(store, criteria, *, initial_cash):
        seen.append(criteria)
        return ready_report()

    monkeypatch.setattr(cli, "evaluate_readiness", fake_readiness)
    seed_risk_db(tmp_path / "risk.sqlite")
    seed_delivery_db(tmp_path / "delivery.sqlite")
    seed_execution_db(tmp_path / "execution.sqlite")

    code = cli.main(
        [
            "preflight",
            *storage(tmp_path),
            "--config",
            str(config),
            "--delivery-config",
            str(delivery_config),
            "--json",
        ]
    )

    assert code == 0
    assert seen == [PromotionCriteria(min_closed_trades=77, min_days=45)]


def test_cli_preflight_missing_delivery_config_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    config = tmp_path / "execution.toml"
    config.write_text(LIVE_CONFIG, encoding="utf-8")
    install_adapter(monkeypatch)
    monkeypatch.setenv("NOMICRONIX_BINANCE_API_KEY", "test-key-1234")
    monkeypatch.setenv("NOMICRONIX_BINANCE_API_SECRET", "test-secret")
    seed_risk_db(tmp_path / "risk.sqlite")
    seed_delivery_db(tmp_path / "delivery.sqlite")

    code = cli.main(
        [
            "preflight",
            *storage(tmp_path),
            "--config",
            str(config),
            "--delivery-config",
            str(tmp_path / "missing-delivery.toml"),
            "--json",
        ]
    )

    payload = json.loads(capsys.readouterr().out)
    assert code == 2
    readiness = next(check for check in payload["checks"] if check["name"] == "readiness")
    assert readiness["status"] == FAIL
    assert "not found" in readiness["detail"]


def test_cli_preflight_blocks_on_an_unknown_exchange_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    config = tmp_path / "execution.toml"
    config.write_text(LIVE_CONFIG, encoding="utf-8")
    fake = install_adapter(monkeypatch)
    fake.orders["nx-ghost"] = make_order(
        client_order_id="nx-ghost",
        exchange_order_id="ex-ghost",
        status=OrderStatus.OPEN,
    )
    monkeypatch.setenv("NOMICRONIX_BINANCE_API_KEY", "test-key-1234")
    monkeypatch.setenv("NOMICRONIX_BINANCE_API_SECRET", "test-secret")
    monkeypatch.setattr(cli, "evaluate_readiness", lambda *a, **k: ready_report())
    seed_risk_db(tmp_path / "risk.sqlite")
    seed_delivery_db(tmp_path / "delivery.sqlite")
    seed_execution_db(tmp_path / "execution.sqlite")

    code = cli.main(["preflight", *storage(tmp_path), "--config", str(config), "--json"])

    payload = json.loads(capsys.readouterr().out)
    assert code == 2
    assert payload["ready"] is False
    check = next(item for item in payload["checks"] if item["name"] == "reconcile")
    assert check["status"] == FAIL
    assert "1 unknown order(s)" in check["detail"]
    assert "nx-ghost" in check["detail"]


def test_cli_preflight_missing_execution_db_fails_closed_without_creating_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    config = tmp_path / "execution.toml"
    config.write_text(LIVE_CONFIG, encoding="utf-8")
    install_adapter(monkeypatch)
    monkeypatch.setenv("NOMICRONIX_BINANCE_API_KEY", "test-key-1234")
    monkeypatch.setenv("NOMICRONIX_BINANCE_API_SECRET", "test-secret")
    monkeypatch.setattr(cli, "evaluate_readiness", lambda *a, **k: ready_report())
    seed_risk_db(tmp_path / "risk.sqlite")
    seed_delivery_db(tmp_path / "delivery.sqlite")
    execution_path = tmp_path / "execution.sqlite"

    code = cli.main(["preflight", *storage(tmp_path), "--config", str(config), "--json"])

    payload = json.loads(capsys.readouterr().out)
    assert code == 2
    check = next(item for item in payload["checks"] if item["name"] == "reconcile")
    assert check["status"] == FAIL
    assert "does not exist" in check["detail"]
    assert not execution_path.exists()


def test_cli_preflight_reconcile_is_read_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    config = tmp_path / "execution.toml"
    config.write_text(LIVE_CONFIG, encoding="utf-8")
    fake = install_adapter(monkeypatch)
    signal = make_candidate()
    intent = make_intent(signal_id=signal.signal_id, state=IntentState.SUBMITTED)
    fake.orders[intent.intent_id] = make_order(
        client_order_id=intent.intent_id,
        exchange_order_id="ex-open",
        symbol=intent.symbol,
        side=intent.side,
        status=OrderStatus.OPEN,
        quantity=str(intent.quantity),
    )
    monkeypatch.setenv("NOMICRONIX_BINANCE_API_KEY", "test-key-1234")
    monkeypatch.setenv("NOMICRONIX_BINANCE_API_SECRET", "test-secret")
    monkeypatch.setattr(cli, "evaluate_readiness", lambda *a, **k: ready_report())
    seed_risk_db(tmp_path / "risk.sqlite")
    seed_delivery_db(tmp_path / "delivery.sqlite")
    execution_path = tmp_path / "execution.sqlite"
    store = ExecutionStore(execution_path)
    store.create_intent(intent)
    store.close()

    code = cli.main(["preflight", *storage(tmp_path), "--config", str(config), "--json"])

    assert code == 0
    reopened = ExecutionStore(execution_path, readonly=True)
    try:
        stored = reopened.get_intent(intent.intent_id)
        assert stored is not None
        assert stored.exchange_order_id is None
        assert reopened.event_count() == 0
    finally:
        reopened.close()
