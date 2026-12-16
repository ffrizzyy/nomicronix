"""Run one paper-trading cycle: backfill, mark, scan, deliver, retry, readiness.

This is operational glue, not a new module. It calls the same CLIs documented in
the README, in a causal order:

1. `market-data backfill` refreshes stored candles.
2. `signal-delivery tick` marks open paper trades at the latest closed candle.
3. `strategy-engine scan` proposes signals from the candle that just closed.
4. `signal-delivery deliver` risk-checks them, alerts and opens paper trades.
5. `signal-delivery retry` retries pending or failed outbox rows with bounded
   exponential backoff.
6. `signal-delivery readiness` reports the promotion gate.

Marking before delivery means a trade opened this cycle is never stopped or
targeted on the same candle that created it. A `deliver` step that exits `2`
because a sink failed is deferred to the retry step; if retry still leaves a row
failed, the cycle stops with exit `2` instead of running readiness.

The scan window is one candle by design. `--since` widens the scan window for
research, but `tick` marks at the latest closed candle, so signals created
before the risk engine's signal-age limit are rejected as stale and never open
a trade. That is not a paper-ledger replay and must not be used to seed the
promotion gate.

Scheduling is the owner's job. One run does one cycle; a scheduler (cron, Task
Scheduler, a timer unit) decides how often. A readiness failure is reported but
does not fail the cycle, because the gate is expected to stay red while the
record accumulates.

A live cycle holds an advisory single-instance lock (`--lock-file`, default
`data/paper-cycle.lock`) for its whole run. If another cycle already holds it,
the new invocation prints `skipped: another paper cycle is already running` and
exits `0` without touching any database or result file. `--dry-run` never takes
the lock.

Usage, from the repository root:

    uv run python scripts/paper_cycle.py
    uv run python scripts/paper_cycle.py --dry-run
"""

from __future__ import annotations

import argparse
import importlib
import math
import os
import shlex
import sqlite3
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, BinaryIO

from nomicronix.market_data.models import Timeframe, is_stale
from nomicronix.market_data.store import SqliteStore

ROOT = Path(__file__).resolve().parents[1]

# The paper basket, fixed before the first trade (see tasks/todo-execution.md).
# `config/risk.toml` must allow every symbol here; a test guards the drift.
DEFAULT_SYMBOLS = (
    "BTC/USDT",
    "ETH/USDT",
    "SOL/USDT",
    "BNB/USDT",
    "XRP/USDT",
    "ADA/USDT",
)
DEFAULT_RISK_CONFIG = ROOT / "config" / "risk.toml"


def _lock(handle: BinaryIO) -> None:
    if os.name == "nt":
        msvcrt: Any = importlib.import_module("msvcrt")
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        fcntl: Any = importlib.import_module("fcntl")
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock(handle: BinaryIO) -> None:
    if os.name == "nt":
        msvcrt: Any = importlib.import_module("msvcrt")
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        fcntl: Any = importlib.import_module("fcntl")
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


class CycleLock:
    """Advisory single-instance lock; the OS releases it if the process dies."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._handle: BinaryIO | None = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            handle = self.path.open("r+b")
        except FileNotFoundError:
            handle = self.path.open("w+b")
        try:
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            _lock(handle)
        except OSError:
            handle.close()
            return False
        self._handle = handle
        return True

    def release(self) -> None:
        handle = self._handle
        self._handle = None
        if handle is None:
            return
        try:
            handle.seek(0)
            _unlock(handle)
        finally:
            handle.close()


@dataclass(frozen=True, slots=True)
class Step:
    """One CLI invocation, without the Python executable."""

    name: str
    args: tuple[str, ...]

    def command(self) -> str:
        return " ".join(shlex.quote(part) for part in ("python", *self.args))


@dataclass(frozen=True, slots=True)
class CyclePlan:
    symbols: tuple[str, ...]
    exchange: str
    timeframe: str
    since: str
    backfill_since: str
    until_ms: int
    strategy: str
    params: tuple[str, ...]
    min_confidence: str
    ttl: str
    market_db: str
    delivery_db: str
    risk_db: str
    results_dir: str
    jsonl: str
    cash: str
    sinks: tuple[str, ...]
    prices: tuple[tuple[str, str], ...] = ()
    api_url: str | None = None
    risk_config: str | None = None
    retry_max_attempts: int = 3
    retry_backoff_ms: int = 1000


def live_window(now_ms: int, timeframe: Timeframe) -> tuple[str, int]:
    """Signal window for one live cycle: exactly the candle that just closed.

    Returns `(since, until)` as the scan CLI takes them: `since` is epoch
    milliseconds, `until` is exclusive. Warm-up candles are loaded by the
    scanner itself, so one candle is enough to evaluate a cross.
    """
    until_ms = now_ms // timeframe.ms * timeframe.ms
    return str(until_ms - timeframe.ms), until_ms


def _slug(symbol: str) -> str:
    return symbol.replace("/", "").replace(":", "").replace("-", "")


def build_steps(plan: CyclePlan) -> list[Step]:
    """Build the cycle in order. Pure, so the plan is testable without a network."""
    steps = [
        Step(
            name="backfill",
            args=(
                "-m",
                "nomicronix.market_data",
                "backfill",
                "--symbols",
                ",".join(plan.symbols),
                "--timeframes",
                plan.timeframe,
                "--exchange",
                plan.exchange,
                "--since",
                plan.backfill_since,
                "--db",
                plan.market_db,
                *(("--api-url", plan.api_url) if plan.api_url else ()),
            ),
        )
    ]

    if plan.prices:
        steps.append(
            Step(
                name="tick",
                args=(
                    "-m",
                    "nomicronix.signal_delivery",
                    "tick",
                    "--delivery-db",
                    plan.delivery_db,
                    "--risk-db",
                    plan.risk_db,
                    "--cash",
                    plan.cash,
                    "--at",
                    str(plan.until_ms),
                    *(("--risk-config", plan.risk_config) if plan.risk_config else ()),
                    *(
                        argument
                        for symbol, price in plan.prices
                        for argument in ("--price", f"{symbol}={price}")
                    ),
                ),
            )
        )

    signal_files: list[tuple[str, str]] = []
    for symbol in plan.symbols:
        destination = str(Path(plan.results_dir) / f"paper-{_slug(symbol)}-signals.json")
        signal_files.append((symbol, destination))
        steps.append(
            Step(
                name=f"scan {symbol}",
                args=(
                    "-m",
                    "nomicronix.strategy_engine",
                    "scan",
                    "--db",
                    plan.market_db,
                    "--exchange",
                    plan.exchange,
                    "--symbol",
                    symbol,
                    "--timeframe",
                    plan.timeframe,
                    "--since",
                    plan.since,
                    "--until",
                    str(plan.until_ms),
                    "--strategy",
                    plan.strategy,
                    *(argument for param in plan.params for argument in ("--param", param)),
                    "--min-confidence",
                    plan.min_confidence,
                    "--ttl",
                    plan.ttl,
                    "--out",
                    destination,
                    "--force",
                ),
            )
        )

    for symbol, destination in signal_files:
        steps.append(
            Step(
                name=f"deliver {symbol}",
                args=(
                    "-m",
                    "nomicronix.signal_delivery",
                    "deliver",
                    "--signals",
                    destination,
                    "--delivery-db",
                    plan.delivery_db,
                    "--risk-db",
                    plan.risk_db,
                    "--cash",
                    plan.cash,
                    *(("--risk-config", plan.risk_config) if plan.risk_config else ()),
                    *(argument for sink in plan.sinks for argument in ("--sink", sink)),
                    "--jsonl",
                    plan.jsonl,
                ),
            )
        )

    steps.append(
        Step(
            name="retry",
            args=(
                "-m",
                "nomicronix.signal_delivery",
                "retry",
                "--delivery-db",
                plan.delivery_db,
                "--risk-db",
                plan.risk_db,
                "--cash",
                plan.cash,
                *(("--risk-config", plan.risk_config) if plan.risk_config else ()),
                *(argument for sink in plan.sinks for argument in ("--sink", sink)),
                "--jsonl",
                plan.jsonl,
                "--max-attempts",
                str(plan.retry_max_attempts),
                "--backoff-ms",
                str(plan.retry_backoff_ms),
            ),
        )
    )

    steps.append(
        Step(
            name="readiness",
            args=(
                "-m",
                "nomicronix.signal_delivery",
                "readiness",
                "--delivery-db",
                plan.delivery_db,
                "--risk-db",
                plan.risk_db,
                "--cash",
                plan.cash,
            ),
        )
    )
    return steps


def execute(steps: Sequence[Step], runner: Callable[[Step], int]) -> int:
    """Run every step; stop on a failure.

    A `deliver` sink failure (exit `2`) is deferred to the retry step. Readiness
    may report not-ready (exit `2`) without failing the cycle.
    """
    for step in steps:
        code = runner(step)
        if step.name == "readiness" and code in (0, 2):
            if code == 2:
                print("readiness: still accumulating paper evidence (exit 2)")
            continue
        if step.name.startswith("deliver ") and code == 2:
            print(f"deferred: {step.name} failed with exit 2; the retry step will resend")
            continue
        if code != 0:
            print(f"stopped: {step.name} failed with exit {code}")
            return code
    return 0


def run_cycle(
    plan: CyclePlan,
    *,
    runner: Callable[[Step], int],
    price_resolver: Callable[[], tuple[tuple[str, str], ...]],
) -> int:
    """Run the cycle, resolving the tick mark only after the backfill succeeds."""
    if plan.prices:
        return execute(build_steps(plan), runner)
    initial_steps = build_steps(plan)
    code = execute(initial_steps[:1], runner)
    if code != 0:
        return code
    prices = price_resolver()
    if not prices:
        print("note: no stored prices yet; the tick step runs from the next cycle")
        return execute(initial_steps[1:], runner)
    plan = replace(plan, prices=prices)
    return execute(build_steps(plan)[1:], runner)


def latest_prices(
    market_db: str,
    exchange: str,
    symbols: Sequence[str],
    timeframe: str,
    *,
    now_ms: int,
    until_ms: int | None = None,
) -> tuple[tuple[str, str], ...]:
    """Latest closed candle close per symbol, skipping stale series.

    `until_ms` caps which candles may be used so a cycle never marks with a
    candle that closed after its scan window.
    """
    if not Path(market_db).exists():
        return ()
    step_ms = Timeframe(timeframe).ms
    cutoff_ms = (now_ms if until_ms is None else until_ms) // step_ms * step_ms
    start_ms = max(0, cutoff_ms - 3 * step_ms)
    store = SqliteStore(market_db, exchange)
    try:
        prices: list[tuple[str, str]] = []
        for symbol in symbols:
            candles = store.get_candles(symbol, timeframe, start_ms, cutoff_ms)
            candle = candles[-1] if candles else None
            if candle is not None and not is_stale(candle, now_ms):
                prices.append((symbol, str(candle.close)))
        return tuple(prices)
    finally:
        store.close()


def _resolve_path(value: str) -> str:
    path = Path(value)
    return str(path if path.is_absolute() else ROOT / path)


def _manual_prices(values: Sequence[str]) -> tuple[tuple[str, str], ...]:
    prices: list[tuple[str, str]] = []
    for value in values:
        symbol, separator, price = value.partition("=")
        if not separator or not symbol or not price:
            raise ValueError(f"expected SYMBOL=PRICE, got {value!r}")
        prices.append((symbol, price))
    return tuple(prices)


def _runner(*, dry_run: bool, timeout: float) -> Callable[[Step], int]:
    def run(step: Step) -> int:
        print(f"==> {step.name}")
        print(f"    {step.command()}", flush=True)
        if dry_run:
            return 0
        try:
            completed = subprocess.run(
                [sys.executable, *step.args],
                cwd=ROOT,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            print(f"error: {step.name} exceeded {timeout:.0f}s")
            return 1
        return completed.returncode

    return run


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python scripts/paper_cycle.py",
        description="Run one paper-trading cycle and report readiness.",
    )
    parser.add_argument("--symbols", default=",".join(DEFAULT_SYMBOLS))
    parser.add_argument("--exchange", default="binance")
    parser.add_argument("--timeframe", default="1h", choices=[item.value for item in Timeframe])
    parser.add_argument(
        "--since",
        default=None,
        help=(
            "UTC date to start the scan window earlier (research); signals older "
            "than the risk signal-age limit are rejected as stale"
        ),
    )
    parser.add_argument(
        "--lookback-days",
        type=int,
        default=120,
        help="days of history to backfill for indicator warm-up (not the signal window)",
    )
    parser.add_argument("--strategy", default="examples.strategy_models:SmaCross")
    parser.add_argument(
        "--param",
        action="append",
        default=None,
        help="strategy parameter KEY=VALUE, repeatable; default fast=20 slow=50",
    )
    parser.add_argument("--min-confidence", default="0.5")
    parser.add_argument("--ttl", default="5m")
    parser.add_argument(
        "--api-url",
        default=None,
        help=(
            "market-data spot base URL (binance only), e.g. https://data-api.binance.vision/api/v3"
        ),
    )
    parser.add_argument("--market-db", default="data/market.sqlite")
    parser.add_argument("--delivery-db", default="data/delivery.sqlite")
    parser.add_argument("--risk-db", default="data/risk.sqlite")
    parser.add_argument(
        "--risk-config",
        default=str(DEFAULT_RISK_CONFIG),
        help="risk limits TOML; must allow every symbol in the basket",
    )
    parser.add_argument("--results-dir", default="results")
    parser.add_argument("--jsonl", default="data/deliveries.jsonl")
    parser.add_argument("--cash", default="1000")
    parser.add_argument(
        "--sink",
        action="append",
        default=None,
        choices=["console", "jsonl", "telegram"],
        help="repeatable; default console and jsonl",
    )
    parser.add_argument(
        "--price",
        action="append",
        default=None,
        metavar="SYMBOL=PRICE",
        help="override the tick mark; repeatable; default: latest stored candle close",
    )
    parser.add_argument(
        "--retry-max-attempts",
        type=int,
        default=3,
        help="attempts per pending/failed outbox row in the retry step",
    )
    parser.add_argument(
        "--retry-backoff-ms",
        type=int,
        default=1000,
        help="base exponential backoff for the retry step",
    )
    parser.add_argument("--timeout", type=float, default=1800.0, help="seconds per step")
    parser.add_argument(
        "--lock-file",
        default="data/paper-cycle.lock",
        help="single-instance lock for live cycles; ignored with --dry-run",
    )
    parser.add_argument("--dry-run", action="store_true", help="print the commands only")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        timeframe = Timeframe(args.timeframe)
        if args.since is not None and args.since.isdigit():
            raise ValueError("--since must be a UTC date (YYYY-MM-DD)")
        if args.retry_max_attempts < 1:
            raise ValueError("--retry-max-attempts must be positive")
        if args.retry_backoff_ms < 0:
            raise ValueError("--retry-backoff-ms must not be negative")
        if args.lookback_days < 0:
            raise ValueError("--lookback-days must not be negative")
        if not math.isfinite(args.timeout) or args.timeout <= 0:
            raise ValueError("--timeout must be a positive finite number")
        now = datetime.now(UTC)
        now_ms = int(now.timestamp() * 1000)
        live_since, until_ms = live_window(now_ms, timeframe)
        scan_since = args.since or live_since
        backfill_since = args.since or (now.date() - timedelta(days=args.lookback_days)).isoformat()
        if args.since:
            print(
                "note: --since widens the scan window; historical signals older "
                "than the signal-age limit are rejected as stale, so this is not a replay"
            )
        symbols = tuple(item.strip() for item in args.symbols.split(",") if item.strip())
        if not symbols:
            raise ValueError("at least one symbol is required")
        params = tuple(args.param) if args.param else ("fast=20", "slow=50")
        prices = _manual_prices(args.price) if args.price else ()
        plan = CyclePlan(
            symbols=symbols,
            exchange=args.exchange,
            timeframe=timeframe.value,
            since=scan_since,
            backfill_since=backfill_since,
            until_ms=until_ms,
            strategy=args.strategy,
            params=params,
            min_confidence=args.min_confidence,
            ttl=args.ttl,
            market_db=_resolve_path(args.market_db),
            delivery_db=_resolve_path(args.delivery_db),
            risk_db=_resolve_path(args.risk_db),
            results_dir=_resolve_path(args.results_dir),
            jsonl=_resolve_path(args.jsonl),
            cash=args.cash,
            sinks=tuple(args.sink) if args.sink else ("console", "jsonl"),
            prices=prices,
            api_url=args.api_url,
            risk_config=(None if args.risk_config is None else _resolve_path(args.risk_config)),
            retry_max_attempts=args.retry_max_attempts,
            retry_backoff_ms=args.retry_backoff_ms,
        )
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    lock_path = Path(_resolve_path(args.lock_file))
    lock = CycleLock(lock_path)
    if not args.dry_run:
        try:
            acquired = lock.acquire()
        except OSError as exc:
            print(f"error: cannot open lock {lock_path}: {exc}", file=sys.stderr)
            return 1
        if not acquired:
            print(f"skipped: another paper cycle is already running ({lock_path})")
            return 0
    try:
        try:
            return run_cycle(
                plan,
                runner=_runner(dry_run=args.dry_run, timeout=args.timeout),
                price_resolver=(
                    (lambda: ())
                    if args.dry_run
                    else lambda: latest_prices(
                        plan.market_db,
                        args.exchange,
                        symbols,
                        timeframe.value,
                        now_ms=now_ms,
                        until_ms=plan.until_ms,
                    )
                ),
            )
        except (OSError, ValueError, ArithmeticError, sqlite3.Error) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
    finally:
        if not args.dry_run:
            lock.release()


if __name__ == "__main__":
    raise SystemExit(main())
