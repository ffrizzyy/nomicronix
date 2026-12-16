from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location("paper_cycle", ROOT / "scripts" / "paper_cycle.py")
assert _SPEC is not None and _SPEC.loader is not None
paper_cycle = importlib.util.module_from_spec(_SPEC)
sys.modules["paper_cycle"] = paper_cycle
_SPEC.loader.exec_module(paper_cycle)


def plan(**overrides: object) -> object:
    values: dict[str, object] = {
        "symbols": ("BTC/USDT", "ETH/USDT"),
        "exchange": "binance",
        "timeframe": "1h",
        "since": "2026-01-01",
        "backfill_since": "2026-01-01",
        "until_ms": 1_735_689_600_000,
        "strategy": "examples.strategy_models:SmaCross",
        "params": ("fast=20", "slow=50"),
        "min_confidence": "0.5",
        "ttl": "5m",
        "market_db": "data/market.sqlite",
        "delivery_db": "data/delivery.sqlite",
        "risk_db": "data/risk.sqlite",
        "results_dir": "results",
        "jsonl": "data/deliveries.jsonl",
        "cash": "1000",
        "sinks": ("console", "jsonl"),
        "prices": (("BTC/USDT", "100"),),
        "risk_config": "config/risk.toml",
    }
    values.update(overrides)
    return paper_cycle.CyclePlan(**values)


def names(steps: list[object]) -> list[str]:
    return [step.name for step in steps]


def test_steps_run_in_a_causal_order() -> None:
    steps = paper_cycle.build_steps(plan())

    assert names(steps) == [
        "backfill",
        "tick",
        "scan BTC/USDT",
        "scan ETH/USDT",
        "deliver BTC/USDT",
        "deliver ETH/USDT",
        "retry",
        "readiness",
    ]


def test_tick_is_omitted_without_a_price() -> None:
    steps = paper_cycle.build_steps(plan(prices=()))

    assert "tick" not in names(steps)
    assert names(steps)[0] == "backfill"


def test_backfill_carries_the_optional_api_url() -> None:
    steps = paper_cycle.build_steps(plan(api_url="https://data-api.binance.vision/api/v3"))
    backfill = next(step for step in steps if step.name == "backfill")

    assert backfill.args[-2:] == ("--api-url", "https://data-api.binance.vision/api/v3")


def test_backfill_omits_the_api_url_when_unset() -> None:
    steps = paper_cycle.build_steps(plan())

    assert "--api-url" not in next(step for step in steps if step.name == "backfill").args


def test_scan_and_deliver_carry_the_shared_databases() -> None:
    steps = paper_cycle.build_steps(plan())
    scan = next(step for step in steps if step.name == "scan BTC/USDT")
    deliver = next(step for step in steps if step.name == "deliver BTC/USDT")

    assert "--until" in scan.args
    assert str(1_735_689_600_000) in scan.args
    assert scan.args.count("--param") == 2
    assert "--force" in scan.args
    assert deliver.args.count("--sink") == 2
    assert "data/delivery.sqlite" in deliver.args
    assert "data/risk.sqlite" in deliver.args


def test_tick_runs_at_the_scanned_candle_close() -> None:
    steps = paper_cycle.build_steps(plan())
    tick = next(step for step in steps if step.name == "tick")

    index = tick.args.index("--at")
    assert tick.args[index + 1] == "1735689600000"


def test_tick_and_deliver_carry_the_risk_config() -> None:
    steps = paper_cycle.build_steps(plan(risk_config="config/risk.toml"))
    tick = next(step for step in steps if step.name == "tick")
    deliver = next(step for step in steps if step.name == "deliver BTC/USDT")

    for step in (tick, deliver):
        index = step.args.index("--risk-config")
        assert step.args[index + 1] == "config/risk.toml"


def test_deliver_omits_the_risk_config_when_unset() -> None:
    steps = paper_cycle.build_steps(plan(risk_config=None))
    deliver = next(step for step in steps if step.name == "deliver BTC/USDT")

    assert "--risk-config" not in deliver.args


def test_retry_carries_the_outbox_stack_and_bounded_options() -> None:
    steps = paper_cycle.build_steps(
        plan(retry_max_attempts=4, retry_backoff_ms=250, risk_config="config/risk.toml")
    )
    retry = next(step for step in steps if step.name == "retry")

    assert retry.args[:3] == ("-m", "nomicronix.signal_delivery", "retry")
    assert retry.args[retry.args.index("--delivery-db") + 1] == "data/delivery.sqlite"
    assert retry.args[retry.args.index("--risk-db") + 1] == "data/risk.sqlite"
    assert retry.args[retry.args.index("--cash") + 1] == "1000"
    assert retry.args[retry.args.index("--risk-config") + 1] == "config/risk.toml"
    assert retry.args.count("--sink") == 2
    assert retry.args[retry.args.index("--jsonl") + 1] == "data/deliveries.jsonl"
    assert retry.args[retry.args.index("--max-attempts") + 1] == "4"
    assert retry.args[retry.args.index("--backoff-ms") + 1] == "250"


def test_retry_runs_after_every_deliver_and_before_readiness() -> None:
    names_list = names(paper_cycle.build_steps(plan()))
    assert names_list.index("retry") > max(
        index for index, name in enumerate(names_list) if name.startswith("deliver ")
    )
    assert names_list.index("retry") < names_list.index("readiness")


def test_the_shipped_risk_config_allows_every_default_symbol() -> None:
    from nomicronix.risk_engine.config import load_limits

    limits = load_limits(ROOT / "config" / "risk.toml")

    assert set(paper_cycle.DEFAULT_SYMBOLS) <= limits.allowed_symbols


def test_the_cycle_defaults_to_the_whole_basket_and_the_repo_risk_config() -> None:
    args = paper_cycle._build_parser().parse_args([])

    assert tuple(args.symbols.split(",")) == paper_cycle.DEFAULT_SYMBOLS
    assert Path(args.risk_config) == ROOT / "config" / "risk.toml"
    assert args.retry_max_attempts == 3
    assert args.retry_backoff_ms == 1000
    assert args.lock_file == "data/paper-cycle.lock"


def test_the_cycle_lock_refuses_a_second_holder(tmp_path: Path) -> None:
    path = tmp_path / "paper-cycle.lock"
    first = paper_cycle.CycleLock(path)
    second = paper_cycle.CycleLock(path)
    assert first.acquire()
    try:
        assert second.acquire() is False
    finally:
        first.release()
    try:
        assert second.acquire() is True
    finally:
        second.release()


def test_an_overlapping_live_cycle_is_skipped_without_running_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    path = tmp_path / "paper-cycle.lock"
    holder = paper_cycle.CycleLock(path)
    assert holder.acquire()
    called: list[str] = []
    monkeypatch.setattr(
        paper_cycle,
        "run_cycle",
        lambda *args, **kwargs: called.append("ran") or 0,
    )
    try:
        code = paper_cycle.main(["--symbols", "BTC/USDT", "--lock-file", str(path)])
    finally:
        holder.release()

    assert code == 0
    assert called == []
    assert "skipped: another paper cycle is already running" in capsys.readouterr().out


def test_a_live_cycle_releases_the_lock_after_returning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "paper-cycle.lock"
    monkeypatch.setattr(
        paper_cycle,
        "run_cycle",
        lambda *args, **kwargs: 0,
    )

    assert paper_cycle.main(["--symbols", "BTC/USDT", "--lock-file", str(path)]) == 0

    probe = paper_cycle.CycleLock(path)
    assert probe.acquire()
    probe.release()


def test_dry_run_does_not_create_or_take_the_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    path = tmp_path / "paper-cycle.lock"
    holder = paper_cycle.CycleLock(path)
    assert holder.acquire()
    try:
        code = paper_cycle.main(
            [
                "--dry-run",
                "--symbols",
                "BTC/USDT",
                "--since",
                "2026-01-01",
                "--lock-file",
                str(path),
            ]
        )
    finally:
        holder.release()

    assert code == 0
    assert "nomicronix.market_data backfill" in capsys.readouterr().out


def test_invalid_retry_flags_are_rejected(capsys) -> None:
    assert paper_cycle.main(["--dry-run", "--retry-max-attempts", "0"]) == 1
    assert "positive" in capsys.readouterr().err
    assert paper_cycle.main(["--dry-run", "--retry-backoff-ms", "-1"]) == 1
    assert "negative" in capsys.readouterr().err


def test_execute_stops_on_a_failed_step() -> None:
    steps = [
        paper_cycle.Step("backfill", ("-m",)),
        paper_cycle.Step("scan BTC/USDT", ("-m",)),
        paper_cycle.Step("readiness", ("-m",)),
    ]
    seen: list[str] = []

    def runner(step: object) -> int:
        seen.append(step.name)
        return 1 if step.name == "scan BTC/USDT" else 0

    assert paper_cycle.execute(steps, runner) == 1
    assert seen == ["backfill", "scan BTC/USDT"]


def test_a_deliver_sink_failure_is_deferred_to_retry(capsys) -> None:
    steps = [
        paper_cycle.Step("deliver BTC/USDT", ("-m",)),
        paper_cycle.Step("deliver ETH/USDT", ("-m",)),
        paper_cycle.Step("retry", ("-m",)),
        paper_cycle.Step("readiness", ("-m",)),
    ]
    seen: list[str] = []

    def runner(step: object) -> int:
        seen.append(step.name)
        if step.name == "deliver BTC/USDT":
            return 2
        if step.name == "readiness":
            return 2
        return 0

    assert paper_cycle.execute(steps, runner) == 0
    assert seen == ["deliver BTC/USDT", "deliver ETH/USDT", "retry", "readiness"]
    assert "deferred" in capsys.readouterr().out


def test_a_failed_retry_stops_the_cycle_before_readiness(capsys) -> None:
    steps = [
        paper_cycle.Step("deliver BTC/USDT", ("-m",)),
        paper_cycle.Step("retry", ("-m",)),
        paper_cycle.Step("readiness", ("-m",)),
    ]
    seen: list[str] = []

    def runner(step: object) -> int:
        seen.append(step.name)
        if step.name == "deliver BTC/USDT":
            return 2
        if step.name == "retry":
            return 2
        return 0

    assert paper_cycle.execute(steps, runner) == 2
    assert seen == ["deliver BTC/USDT", "retry"]
    out = capsys.readouterr().out
    assert "deferred" in out
    assert "stopped: retry" in out


def test_a_deliver_input_error_still_stops_immediately() -> None:
    steps = [
        paper_cycle.Step("deliver BTC/USDT", ("-m",)),
        paper_cycle.Step("retry", ("-m",)),
    ]
    seen: list[str] = []

    def runner(step: object) -> int:
        seen.append(step.name)
        return 1

    assert paper_cycle.execute(steps, runner) == 1
    assert seen == ["deliver BTC/USDT"]


def test_execute_treats_readiness_two_as_a_report(capsys) -> None:
    steps = [paper_cycle.Step("readiness", ("-m",))]

    assert paper_cycle.execute(steps, lambda step: 2) == 0
    assert "still accumulating" in capsys.readouterr().out


def test_execute_fails_on_a_broken_readiness_command() -> None:
    steps = [paper_cycle.Step("readiness", ("-m",))]

    assert paper_cycle.execute(steps, lambda step: 1) == 1


def test_dry_run_prints_commands_without_writing(capsys) -> None:
    code = paper_cycle.main(["--dry-run", "--symbols", "BTC/USDT", "--since", "2026-01-01"])

    out = capsys.readouterr().out
    assert code == 0
    assert "nomicronix.market_data backfill" in out
    assert "nomicronix.strategy_engine scan" in out
    assert "nomicronix.signal_delivery retry" in out
    assert "nomicronix.signal_delivery readiness" in out


def test_a_bad_manual_price_is_rejected(capsys) -> None:
    code = paper_cycle.main(["--dry-run", "--price", "BTCUSDT"])

    assert code == 1
    assert "SYMBOL=PRICE" in capsys.readouterr().err


def test_an_unsupported_timeframe_is_rejected() -> None:
    with pytest.raises(SystemExit) as exit_code:
        paper_cycle.main(["--dry-run", "--timeframe", "3m"])

    assert exit_code.value.code == 2


def test_live_window_is_exactly_the_last_closed_candle() -> None:
    timeframe = paper_cycle.Timeframe("1h")
    candle_open = 1_735_689_600_000
    now_ms = candle_open + 3_600_000 + 120_000  # two minutes into the next candle

    since, until = paper_cycle.live_window(now_ms, timeframe)

    assert until == candle_open + 3_600_000
    assert since == str(candle_open)


def test_backfill_and_scan_keep_separate_windows() -> None:
    steps = paper_cycle.build_steps(plan(backfill_since="2026-07-30", since="1795752000000"))
    backfill = next(step for step in steps if step.name == "backfill")
    scan = next(step for step in steps if step.name == "scan BTC/USDT")

    assert "2026-07-30" in backfill.args
    assert "1795752000000" in scan.args


def test_an_explicit_since_warns_that_it_is_not_a_replay(capsys) -> None:
    code = paper_cycle.main(["--dry-run", "--symbols", "BTC/USDT", "--since", "2026-01-01"])

    assert code == 0
    out = capsys.readouterr().out
    assert "not a replay" in out
    assert "stale" in out


def test_an_epoch_since_is_rejected(capsys) -> None:
    code = paper_cycle.main(["--dry-run", "--since", "1795752000000"])

    assert code == 1
    assert "YYYY-MM-DD" in capsys.readouterr().err


def test_latest_prices_are_resolved_after_the_backfill() -> None:
    seen: list[str] = []
    resolved: list[str] = []

    def runner(step: object) -> int:
        seen.append(step.name)
        return 0

    def resolver() -> tuple[tuple[str, str], ...]:
        resolved.append("called")
        assert seen == ["backfill"]
        return (("BTC/USDT", "123"),)

    code = paper_cycle.run_cycle(plan(prices=()), runner=runner, price_resolver=resolver)

    assert code == 0
    assert resolved == ["called"]
    assert seen == [
        "backfill",
        "tick",
        "scan BTC/USDT",
        "scan ETH/USDT",
        "deliver BTC/USDT",
        "deliver ETH/USDT",
        "retry",
        "readiness",
    ]


def test_a_failed_backfill_never_resolves_prices() -> None:
    resolved: list[str] = []

    code = paper_cycle.run_cycle(
        plan(prices=()),
        runner=lambda step: 1,
        price_resolver=lambda: resolved.append("called") or (),  # type: ignore[func-returns-value]
    )

    assert code == 1
    assert resolved == []


def test_manual_prices_skip_the_resolver() -> None:
    resolved: list[str] = []

    code = paper_cycle.run_cycle(
        plan(prices=(("BTC/USDT", "100"),)),
        runner=lambda step: 0,
        price_resolver=lambda: resolved.append("called") or (),  # type: ignore[func-returns-value]
    )

    assert code == 0
    assert resolved == []


def test_main_resolves_relative_paths_against_the_repo_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[object] = []
    monkeypatch.setattr(
        paper_cycle,
        "run_cycle",
        lambda plan, **kwargs: captured.append(plan) or 0,
    )

    code = paper_cycle.main(["--dry-run", "--symbols", "BTC/USDT", "--since", "2026-01-01"])

    assert code == 0
    resolved = captured[0]
    assert Path(resolved.market_db) == ROOT / "data" / "market.sqlite"
    assert Path(resolved.delivery_db) == ROOT / "data" / "delivery.sqlite"
    assert Path(resolved.risk_db) == ROOT / "data" / "risk.sqlite"
    assert Path(resolved.results_dir) == ROOT / "results"
    assert Path(resolved.jsonl) == ROOT / "data" / "deliveries.jsonl"
    assert Path(resolved.risk_config) == ROOT / "config" / "risk.toml"


def test_dry_run_never_reads_the_market_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(*args: object, **kwargs: object) -> object:
        raise AssertionError("latest_prices must not run during --dry-run")

    monkeypatch.setattr(paper_cycle, "latest_prices", fail)

    assert paper_cycle.main(["--dry-run", "--symbols", "BTC/USDT", "--since", "2026-01-01"]) == 0


def test_latest_prices_skips_stale_series(tmp_path: Path) -> None:
    from decimal import Decimal

    from nomicronix.market_data.models import Candle
    from nomicronix.market_data.store import SqliteStore

    hour = paper_cycle.Timeframe("1h").ms
    now_ms = 100 * hour
    market_db = tmp_path / "market.sqlite"
    store = SqliteStore(market_db, "binance", now_ms=lambda: now_ms)
    try:
        store.upsert_candles(
            [
                Candle(
                    symbol="BTC/USDT",
                    timeframe="1h",
                    open_time_ms=now_ms - hour,
                    open=Decimal("100"),
                    high=Decimal("110"),
                    low=Decimal("90"),
                    close=Decimal("105"),
                    volume=Decimal("1"),
                ),
                Candle(
                    symbol="ETH/USDT",
                    timeframe="1h",
                    open_time_ms=now_ms - 4 * hour,
                    open=Decimal("10"),
                    high=Decimal("11"),
                    low=Decimal("9"),
                    close=Decimal("10"),
                    volume=Decimal("1"),
                ),
            ]
        )
    finally:
        store.close()

    prices = paper_cycle.latest_prices(
        str(market_db),
        "binance",
        ("BTC/USDT", "ETH/USDT"),
        "1h",
        now_ms=now_ms,
    )

    assert prices == (("BTC/USDT", "105"),)


def test_latest_prices_never_uses_a_candle_after_the_cycle_window(tmp_path: Path) -> None:
    from decimal import Decimal

    from nomicronix.market_data.models import Candle
    from nomicronix.market_data.store import SqliteStore

    hour = paper_cycle.Timeframe("1h").ms
    cycle_until = 100 * hour
    market_db = tmp_path / "market.sqlite"
    store = SqliteStore(market_db, "binance", now_ms=lambda: 200 * hour)
    try:
        store.upsert_candles(
            [
                Candle(
                    symbol="BTC/USDT",
                    timeframe="1h",
                    open_time_ms=cycle_until - hour,
                    open=Decimal("100"),
                    high=Decimal("110"),
                    low=Decimal("90"),
                    close=Decimal("105"),
                    volume=Decimal("1"),
                ),
                Candle(
                    symbol="BTC/USDT",
                    timeframe="1h",
                    open_time_ms=cycle_until,
                    open=Decimal("105"),
                    high=Decimal("130"),
                    low=Decimal("100"),
                    close=Decimal("120"),
                    volume=Decimal("1"),
                ),
            ]
        )
    finally:
        store.close()

    prices = paper_cycle.latest_prices(
        str(market_db),
        "binance",
        ("BTC/USDT",),
        "1h",
        now_ms=cycle_until + hour,
        until_ms=cycle_until,
    )

    assert prices == (("BTC/USDT", "105"),)


@pytest.mark.parametrize(
    ("flag", "value", "message"),
    [
        ("--lookback-days", "-1", "lookback-days"),
        ("--timeout", "0", "timeout"),
        ("--timeout", "-1", "timeout"),
        ("--timeout", "nan", "timeout"),
        ("--timeout", "inf", "timeout"),
    ],
)
def test_invalid_cycle_flags_are_rejected(
    capsys: pytest.CaptureFixture[str], flag: str, value: str, message: str
) -> None:
    assert paper_cycle.main(["--dry-run", flag, value]) == 1
    assert message in capsys.readouterr().err


def test_main_bounds_resolved_prices_to_the_cycle_until(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, object] = {}

    def fake_run_cycle(plan: object, *, runner: object, price_resolver: object) -> int:
        captured["plan"] = plan
        captured["prices"] = price_resolver()  # type: ignore[operator]
        return 0

    def fake_latest_prices(
        market_db: str,
        exchange: str,
        symbols: object,
        timeframe: str,
        *,
        now_ms: int,
        until_ms: int | None = None,
    ) -> tuple[tuple[str, str], ...]:
        captured["until_ms"] = until_ms
        captured["now_ms"] = now_ms
        return ()

    monkeypatch.setattr(paper_cycle, "run_cycle", fake_run_cycle)
    monkeypatch.setattr(paper_cycle, "latest_prices", fake_latest_prices)

    code = paper_cycle.main(
        ["--symbols", "BTC/USDT", "--lock-file", str(tmp_path / "paper-cycle.lock")]
    )

    assert code == 0
    plan = captured["plan"]
    assert captured["until_ms"] == plan.until_ms
    assert isinstance(captured["now_ms"], int)
    assert captured["prices"] == ()


def test_run_cycle_errors_return_one_without_a_traceback(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import sqlite3

    def broken_run_cycle(*args: object, **kwargs: object) -> int:
        raise sqlite3.OperationalError("market database is locked")

    monkeypatch.setattr(paper_cycle, "run_cycle", broken_run_cycle)

    assert paper_cycle.main(["--dry-run", "--symbols", "BTC/USDT"]) == 1
    err = capsys.readouterr().err
    assert "market database is locked" in err
    assert "Traceback" not in err
