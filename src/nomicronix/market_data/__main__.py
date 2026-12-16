"""Command line entry point: python -m nomicronix.market_data <command> ..."""

import argparse
import logging
import sqlite3
import sys
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from itertools import product

from nomicronix.market_data.adapter import AdapterError, CcxtAdapter, ExchangeAdapter
from nomicronix.market_data.backfill import BackfillConfig, run_backfill
from nomicronix.market_data.live import LiveConfig, run_live
from nomicronix.market_data.models import Timeframe
from nomicronix.market_data.store import SqliteStore
from nomicronix.market_data.verify import format_report, verify_series


def parse_since(value: str) -> int:
    """'2025-01-01' -> UTC epoch milliseconds. Raises ValueError for anything else."""
    parsed = datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=UTC)
    return int(parsed.timestamp() * 1000)


def _csv(value: str) -> list[str]:
    items = [item.strip() for item in value.split(",") if item.strip()]
    if not items:
        raise argparse.ArgumentTypeError("must contain at least one value")
    return items


def _timeframes(value: str) -> list[str]:
    return [Timeframe(item).value for item in _csv(value)]  # ValueError if unsupported


def _add_series_args(command: argparse.ArgumentParser) -> None:
    command.add_argument("--exchange", default="binance")
    command.add_argument("--symbols", type=_csv, required=True, help="e.g. BTC/USDT,ETH/USDT")
    command.add_argument("--timeframes", type=_timeframes, required=True, help="e.g. 1h,15m")
    command.add_argument("--db", default="data/market.sqlite")
    command.add_argument(
        "--api-url",
        default=None,
        help=(
            "override the spot public API base URL (binance only); use "
            "https://data-api.binance.vision/api/v3 where api.binance.com is blocked"
        ),
    )


def _make_adapter(args: argparse.Namespace) -> ExchangeAdapter:
    return CcxtAdapter(args.exchange, public_data_url=getattr(args, "api_url", None))


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m nomicronix.market_data")
    commands = parser.add_subparsers(dest="command", required=True)

    backfill = commands.add_parser("backfill", help="download historical candles")
    _add_series_args(backfill)
    backfill.add_argument("--since", type=parse_since, required=True, help="UTC date, YYYY-MM-DD")

    live = commands.add_parser("live", help="keep candles current (runs until Ctrl-C)")
    _add_series_args(live)

    verify = commands.add_parser("verify", help="report gaps in stored candles")
    _add_series_args(verify)
    verify.add_argument("--since", type=parse_since, help="also check from this UTC date")
    verify.add_argument("--refill", action="store_true", help="try to fill gaps from the exchange")
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    adapter: ExchangeAdapter | None = None,
    config: BackfillConfig | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> int:
    """Run a command and return the process exit code.

    `adapter`, `config` and `should_stop` exist so tests can inject fakes.
    """
    args = _build_parser().parse_args(argv)
    config = config or BackfillConfig()
    selected = adapter
    try:
        needs_adapter = args.command in {"backfill", "live"} or (
            args.command == "verify" and args.refill
        )
        if needs_adapter and selected is None:
            selected = _make_adapter(args)
    except (AdapterError, AttributeError, ImportError, TypeError, ValueError) as exc:
        print(f"error: could not create exchange adapter: {exc}", file=sys.stderr)
        return 1
    try:
        if args.command == "backfill":
            assert selected is not None
            return _backfill(args, selected, config)
        if args.command == "live":
            assert selected is not None
            return _live(args, selected, config, should_stop)
        return _verify(args, selected, config)
    except (AdapterError, ArithmeticError, OSError, ValueError, sqlite3.Error) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


def _backfill(args: argparse.Namespace, adapter: ExchangeAdapter, config: BackfillConfig) -> int:
    store = SqliteStore(args.db, adapter.name)
    try:
        summary = run_backfill(
            adapter, store, args.symbols, args.timeframes, args.since, config=config
        )
    finally:
        store.close()
    for (symbol, timeframe), count in summary.stored.items():
        print(f"{symbol} {timeframe}: {count} candles written")
    for failure in summary.failures:
        print(f"{failure.symbol} {failure.timeframe}: FAILED: {failure.error}", file=sys.stderr)
    return 1 if summary.failures else 0


def _live(
    args: argparse.Namespace,
    adapter: ExchangeAdapter,
    config: BackfillConfig,
    should_stop: Callable[[], bool] | None,
) -> int:
    store = SqliteStore(args.db, adapter.name)
    try:
        run_live(
            adapter,
            store,
            args.symbols,
            args.timeframes,
            config=LiveConfig(backfill=config),
            should_stop=should_stop or (lambda: False),
        )
    except KeyboardInterrupt:
        print("stopped")
    finally:
        store.close()
    return 0


def _verify(
    args: argparse.Namespace, adapter: ExchangeAdapter | None, config: BackfillConfig
) -> int:
    refill_adapter = adapter if args.refill else None
    store = SqliteStore(args.db, adapter.name if adapter else args.exchange)
    all_ok = True
    try:
        for symbol, timeframe in product(args.symbols, args.timeframes):
            report = verify_series(
                store,
                symbol,
                timeframe,
                since_ms=args.since,
                adapter=refill_adapter,
                config=config,
            )
            print(format_report(report))
            all_ok = all_ok and report.ok
    finally:
        store.close()
    return 0 if all_ok else 1


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    raise SystemExit(main())
