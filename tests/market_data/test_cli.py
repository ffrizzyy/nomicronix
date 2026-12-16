from pathlib import Path

import pytest

from nomicronix.market_data.__main__ import main, parse_since
from nomicronix.market_data.adapter import AdapterError
from nomicronix.market_data.backfill import BackfillConfig
from nomicronix.market_data.models import Candle
from nomicronix.market_data.store import SqliteStore
from tests.market_data.fakes import (
    JAN_1_2025_MS,
    Clock,
    FakeExchangeAdapter,
    make_candles,
    stop_after,
)

HOUR_MS = 3_600_000
NOW_MS = JAN_1_2025_MS + 50 * HOUR_MS


def make_config() -> BackfillConfig:
    return BackfillConfig(sleep=lambda _: None, now_ms=lambda: NOW_MS)


def open_store(db: Path) -> SqliteStore:
    return SqliteStore(db, "fake", now_ms=lambda: NOW_MS)


def test_parse_since_reads_an_iso_date_as_utc_midnight() -> None:
    assert parse_since("2025-01-01") == JAN_1_2025_MS


def test_parse_since_rejects_garbage() -> None:
    with pytest.raises(ValueError):
        parse_since("last tuesday")


def test_backfill_command_stores_candles_and_exits_zero(tmp_path: Path) -> None:
    db = tmp_path / "market.sqlite"
    adapter = FakeExchangeAdapter(make_candles(JAN_1_2025_MS, 50))

    code = main(
        [
            "backfill",
            "--exchange",
            "fake",
            "--symbols",
            "BTC/USDT",
            "--timeframes",
            "1h",
            "--since",
            "2025-01-01",
            "--db",
            str(db),
        ],
        adapter=adapter,
        config=make_config(),
    )

    assert code == 0
    stored = open_store(db).get_candles("BTC/USDT", "1h", 0, JAN_1_2025_MS + 1000 * HOUR_MS)
    assert len(stored) == 50


def test_backfill_command_handles_several_symbols_and_timeframes(tmp_path: Path) -> None:
    db = tmp_path / "market.sqlite"
    adapter = FakeExchangeAdapter(
        make_candles(JAN_1_2025_MS, 50, symbol="BTC/USDT", timeframe="1h")
        + make_candles(JAN_1_2025_MS, 50, symbol="ETH/USDT", timeframe="1h")
        + make_candles(JAN_1_2025_MS, 200, symbol="BTC/USDT", timeframe="15m")
        + make_candles(JAN_1_2025_MS, 200, symbol="ETH/USDT", timeframe="15m")
    )

    code = main(
        [
            "backfill",
            "--exchange",
            "fake",
            "--symbols",
            "BTC/USDT,ETH/USDT",
            "--timeframes",
            "1h,15m",
            "--since",
            "2025-01-01",
            "--db",
            str(db),
        ],
        adapter=adapter,
        config=make_config(),
    )

    store = open_store(db)
    end = JAN_1_2025_MS + 1000 * HOUR_MS
    assert code == 0
    assert len(store.get_candles("ETH/USDT", "1h", 0, end)) == 50
    assert len(store.get_candles("BTC/USDT", "15m", 0, end)) == 200


def test_backfill_command_exits_non_zero_when_a_series_fails_but_keeps_the_rest(
    tmp_path: Path,
) -> None:
    db = tmp_path / "market.sqlite"
    adapter = FakeExchangeAdapter(
        make_candles(JAN_1_2025_MS, 50, symbol="BTC/USDT")
        + make_candles(JAN_1_2025_MS, 50, symbol="ETH/USDT")
    )
    adapter.fail_next(AdapterError("bad symbol"))

    code = main(
        [
            "backfill",
            "--exchange",
            "fake",
            "--symbols",
            "BTC/USDT,ETH/USDT",
            "--timeframes",
            "1h",
            "--since",
            "2025-01-01",
            "--db",
            str(db),
        ],
        adapter=adapter,
        config=make_config(),
    )

    store = open_store(db)
    assert code == 1
    assert store.latest_candle("BTC/USDT", "1h") is None
    assert store.latest_candle("ETH/USDT", "1h") is not None


def test_backfill_command_rejects_an_unsupported_timeframe(tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        main(
            [
                "backfill",
                "--exchange",
                "fake",
                "--symbols",
                "BTC/USDT",
                "--timeframes",
                "2h",
                "--since",
                "2025-01-01",
                "--db",
                str(tmp_path / "m.sqlite"),
            ],
            adapter=FakeExchangeAdapter([]),
            config=make_config(),
        )


@pytest.mark.parametrize("command", ["backfill", "live", "verify"])
@pytest.mark.parametrize("flag", ["--symbols", "--timeframes"])
def test_series_commands_reject_empty_series_lists(tmp_path: Path, command: str, flag: str) -> None:
    argv = [
        command,
        "--exchange",
        "fake",
        "--symbols",
        "BTC/USDT",
        "--timeframes",
        "1h",
        "--db",
        str(tmp_path / "m.sqlite"),
    ]
    if command == "backfill":
        argv.extend(["--since", "2025-01-01"])
    argv[argv.index(flag) + 1] = " , , "
    with pytest.raises(SystemExit) as caught:
        main(argv, adapter=FakeExchangeAdapter([]), config=make_config())
    assert caught.value.code == 2


# --- verify command -------------------------------------------------------------------------


def seed(db: Path, candles: list[Candle]) -> None:
    store = open_store(db)
    store.upsert_candles(candles)
    store.close()


def verify_args(db: Path, *extra: str) -> list[str]:
    return [
        "verify",
        "--exchange",
        "fake",
        "--symbols",
        "BTC/USDT",
        "--timeframes",
        "1h",
        "--db",
        str(db),
        *extra,
    ]


def test_verify_command_exits_zero_for_a_clean_series(tmp_path: Path) -> None:
    db = tmp_path / "market.sqlite"
    seed(db, make_candles(JAN_1_2025_MS, 10))

    assert main(verify_args(db)) == 0


def test_verify_command_exits_non_zero_when_gaps_are_found(tmp_path: Path) -> None:
    db = tmp_path / "market.sqlite"
    candles = make_candles(JAN_1_2025_MS, 10)
    seed(db, [c for i, c in enumerate(candles) if i not in (4, 5)])

    assert main(verify_args(db)) == 1


def test_verify_command_exits_non_zero_when_nothing_is_stored(tmp_path: Path) -> None:
    assert main(verify_args(tmp_path / "market.sqlite")) == 1


def test_verify_command_with_refill_repairs_gaps_and_exits_zero(tmp_path: Path) -> None:
    db = tmp_path / "market.sqlite"
    candles = make_candles(JAN_1_2025_MS, 10)
    seed(db, [c for i, c in enumerate(candles) if i not in (4, 5)])

    code = main(
        verify_args(db, "--refill"),
        adapter=FakeExchangeAdapter(candles),
        config=make_config(),
    )

    assert code == 0
    assert len(open_store(db).get_candles("BTC/USDT", "1h", 0, JAN_1_2025_MS + 100 * HOUR_MS)) == 10


def test_verify_command_without_refill_never_calls_the_exchange(tmp_path: Path) -> None:
    db = tmp_path / "market.sqlite"
    candles = make_candles(JAN_1_2025_MS, 10)
    seed(db, [c for i, c in enumerate(candles) if i not in (4, 5)])
    adapter = FakeExchangeAdapter(candles)

    main(verify_args(db), adapter=adapter, config=make_config())

    assert adapter.calls == []


# --- live command ---------------------------------------------------------------------------


def test_live_command_stores_new_candles_and_exits_zero_when_stopped(tmp_path: Path) -> None:
    db = tmp_path / "market.sqlite"
    clock = Clock(JAN_1_2025_MS + 5 * HOUR_MS + 10_000)
    adapter = FakeExchangeAdapter(make_candles(JAN_1_2025_MS, 30), clock=clock)

    code = main(
        [
            "live",
            "--exchange",
            "fake",
            "--symbols",
            "BTC/USDT",
            "--timeframes",
            "1h",
            "--db",
            str(db),
        ],
        adapter=adapter,
        config=BackfillConfig(sleep=clock.sleep, now_ms=clock),
        should_stop=stop_after(2),
    )

    stored = open_store(db).get_candles("BTC/USDT", "1h", 0, JAN_1_2025_MS + 1000 * HOUR_MS)
    assert code == 0
    assert [(c.open_time_ms - JAN_1_2025_MS) // HOUR_MS for c in stored] == [4, 5]


def test_live_command_exits_cleanly_on_ctrl_c(tmp_path: Path) -> None:
    clock = Clock(JAN_1_2025_MS + 5 * HOUR_MS + 10_000)

    def ctrl_c() -> bool:
        raise KeyboardInterrupt

    code = main(
        [
            "live",
            "--exchange",
            "fake",
            "--symbols",
            "BTC/USDT",
            "--timeframes",
            "1h",
            "--db",
            str(tmp_path / "market.sqlite"),
        ],
        adapter=FakeExchangeAdapter([], clock=clock),
        config=BackfillConfig(sleep=clock.sleep, now_ms=clock),
        should_stop=ctrl_c,
    )

    assert code == 0


def test_api_url_flag_is_forwarded_when_the_cli_builds_the_adapter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import nomicronix.market_data.__main__ as market_main

    captured: dict[str, object] = {}

    class CapturingAdapter:
        def __init__(self, exchange_id: str, *, public_data_url: str | None = None) -> None:
            captured["exchange_id"] = exchange_id
            captured["public_data_url"] = public_data_url
            self.name = exchange_id

    monkeypatch.setattr(market_main, "CcxtAdapter", CapturingAdapter)

    code = main(
        [
            "verify",
            "--symbols",
            "BTC/USDT",
            "--timeframes",
            "1h",
            "--refill",
            "--api-url",
            "https://data-api.binance.vision/api/v3",
            "--db",
            str(tmp_path / "market.sqlite"),
        ],
        config=make_config(),
    )

    assert code == 1  # nothing is stored yet; the point is how the adapter was built
    assert captured == {
        "exchange_id": "binance",
        "public_data_url": "https://data-api.binance.vision/api/v3",
    }


@pytest.mark.parametrize(
    "error",
    [
        AdapterError("bad exchange"),
        ImportError("ccxt is not installed"),
        AttributeError("no such exchange"),
        TypeError("unexpected argument"),
        ValueError("public_data_url is supported for binance only"),
    ],
)
def test_adapter_setup_failure_returns_one_without_a_traceback(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
) -> None:
    import nomicronix.market_data.__main__ as market_main

    def broken_adapter(*args: object, **kwargs: object) -> object:
        raise error

    monkeypatch.setattr(market_main, "CcxtAdapter", broken_adapter)

    code = main(
        [
            "backfill",
            "--exchange",
            "missing",
            "--symbols",
            "BTC/USDT",
            "--timeframes",
            "1h",
            "--since",
            "2025-01-01",
            "--db",
            str(tmp_path / "market.sqlite"),
        ],
        config=make_config(),
    )

    captured = capsys.readouterr()
    assert code == 1
    assert "error: could not create exchange adapter:" in captured.err
    assert str(error) in captured.err
    assert "Traceback" not in captured.err


def test_verify_refill_adapter_setup_failure_returns_one(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import nomicronix.market_data.__main__ as market_main

    def broken_adapter(*args: object, **kwargs: object) -> object:
        raise ValueError("bad adapter configuration")

    monkeypatch.setattr(market_main, "CcxtAdapter", broken_adapter)

    code = main(verify_args(tmp_path / "market.sqlite", "--refill"), config=make_config())

    captured = capsys.readouterr()
    assert code == 1
    assert "error: could not create exchange adapter:" in captured.err
    assert "bad adapter configuration" in captured.err
    assert "Traceback" not in captured.err


def test_database_error_returns_one_without_a_traceback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "market.sqlite"
    db.mkdir()

    assert main(verify_args(db)) == 1
    err = capsys.readouterr().err
    assert "error:" in err
    assert "Traceback" not in err


def test_backfill_runtime_error_returns_one_without_a_traceback(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import nomicronix.market_data.__main__ as market_main

    def broken_backfill(*args: object, **kwargs: object) -> object:
        raise AdapterError("exchange went away")

    monkeypatch.setattr(market_main, "run_backfill", broken_backfill)

    code = main(
        [
            "backfill",
            "--exchange",
            "fake",
            "--symbols",
            "BTC/USDT",
            "--timeframes",
            "1h",
            "--since",
            "2025-01-01",
            "--db",
            str(tmp_path / "market.sqlite"),
        ],
        adapter=FakeExchangeAdapter([]),
        config=make_config(),
    )
    err = capsys.readouterr().err
    assert code == 1
    assert "exchange went away" in err
    assert "Traceback" not in err
