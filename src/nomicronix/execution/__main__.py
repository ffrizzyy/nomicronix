"""Command line entry point: python -m nomicronix.execution <command>."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from decimal import Decimal

from nomicronix.execution.adapter import (
    API_KEY_ENV,
    API_SECRET_ENV,
    ExchangeAdapter,
    build_adapter,
    credentials_from_env,
    make_adapter,
    masked_key,
)
from nomicronix.execution.config import load_execution_config
from nomicronix.execution.models import (
    ExecutionError,
    OrderIntent,
    Reconciliation,
    StoreError,
    utc_now_ms,
)
from nomicronix.execution.preflight import evaluate_preflight
from nomicronix.execution.reconcile import reconcile
from nomicronix.execution.service import ExecutionService
from nomicronix.execution.store import ExecutionStore
from nomicronix.risk_engine.config import ConfigError as RiskConfigError
from nomicronix.risk_engine.config import load_limits
from nomicronix.risk_engine.models import RiskStatus
from nomicronix.risk_engine.service import RiskService
from nomicronix.risk_engine.store import RiskStateStore
from nomicronix.risk_engine.store import StoreError as RiskStoreError
from nomicronix.signal_delivery.config import load_promotion_criteria
from nomicronix.signal_delivery.models import StoreError as DeliveryStoreError
from nomicronix.signal_delivery.readiness import (
    ReadinessReport,
    evaluate_readiness,
    unavailable_readiness,
)
from nomicronix.signal_delivery.store import DeliveryStore


def _add_storage(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--execution-db", default="data/execution.sqlite")
    parser.add_argument(
        "--risk-db",
        default="data/risk.sqlite",
        help="risk database; shared with signal-delivery by default",
    )
    parser.add_argument(
        "--delivery-db",
        default="data/delivery.sqlite",
        help="signal-delivery database used by the readiness gate",
    )
    parser.add_argument(
        "--delivery-config",
        default=None,
        help="TOML delivery config supplying the [promotion] gate thresholds",
    )
    parser.add_argument("--risk-config", default=None)
    parser.add_argument("--config", default=None, help="TOML execution config")
    parser.add_argument("--cash", default="1000", help="initial paper cash for a fresh risk DB")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m nomicronix.execution")
    commands = parser.add_subparsers(dest="command", required=True)

    shadow = commands.add_parser("shadow", help="build intents from a signal file")
    _add_storage(shadow)
    shadow.add_argument("--signals", required=True, help="strategy-engine result JSON")

    status = commands.add_parser("status", help="journal and stage summary")
    _add_storage(status)
    status.add_argument("--json", action="store_true", help="machine-readable output")

    show = commands.add_parser("show", help="one intent and its journal")
    _add_storage(show)
    show.add_argument("--intent", required=True)
    show.add_argument("--json", action="store_true", help="machine-readable output")

    submit = commands.add_parser("submit", help="submit one approved intent")
    _add_storage(submit)
    submit.add_argument("--intent", required=True)
    submit.add_argument("--confirm", required=True)
    submit.add_argument("--live", action="store_true", help="required with dry_run = false")
    submit.add_argument("--json", action="store_true", help="machine-readable output")

    cancel = commands.add_parser("cancel", help="cancel one open order")
    _add_storage(cancel)
    cancel.add_argument("--intent", required=True)
    cancel.add_argument("--json", action="store_true", help="machine-readable output")

    reconcile = commands.add_parser("reconcile", help="compare local and exchange books")
    _add_storage(reconcile)
    reconcile.add_argument("--json", action="store_true", help="machine-readable output")

    panic = commands.add_parser("flatten", help="cancel orders and close positions")
    _add_storage(panic)
    panic.add_argument("--confirm", required=True)
    panic.add_argument("--json", action="store_true", help="machine-readable output")

    preflight = commands.add_parser("preflight", help="read-only live-readiness checks")
    _add_storage(preflight)
    preflight.add_argument("--json", action="store_true", help="machine-readable output")

    return parser


def _load_readiness(args: argparse.Namespace) -> ReadinessReport:
    """Read the paper ledger without creating, migrating or writing it."""

    criteria = load_promotion_criteria(args.delivery_config)
    delivery = DeliveryStore(args.delivery_db, readonly=True)
    try:
        return evaluate_readiness(
            delivery,
            criteria,
            initial_cash=Decimal(args.cash),
        )
    finally:
        delivery.close()


def _readiness_checker(args: argparse.Namespace) -> Callable[[], ReadinessReport]:
    """Read the paper record lazily, only if a live submit reaches the gate."""

    def check() -> ReadinessReport:
        try:
            return _load_readiness(args)
        except (
            DeliveryStoreError,
            OSError,
            sqlite3.Error,
            ValueError,
            ArithmeticError,
        ) as exc:
            return unavailable_readiness(str(exc))

    return check


@contextmanager
def _stack(args: argparse.Namespace, *, private: bool) -> Iterator[ExecutionService]:
    config = load_execution_config(args.config)
    if private:
        api_key, _ = credentials_from_env()
        print(
            f"exchange key {masked_key(api_key)}: trade-only, withdrawals must be disabled",
            file=sys.stderr,
        )
    adapter = build_adapter(config, require_private=private)
    risk_store = RiskStateStore(args.risk_db)
    try:
        store = ExecutionStore(args.execution_db)
        try:
            risk = RiskService(
                risk_store,
                load_limits(args.risk_config),
                initial_cash=Decimal(args.cash),
            )
            yield ExecutionService(
                risk,
                store,
                adapter,
                config,
                readiness=_readiness_checker(args),
            )
        finally:
            store.close()
    finally:
        risk_store.close()


def _intent_line(intent: OrderIntent) -> str:
    return (
        f"{intent.state}: {intent.intent_id} "
        f"{intent.symbol} qty={intent.quantity} "
        f"filled={intent.filled_quantity} order={intent.exchange_order_id}"
    )


def _run_shadow(args: argparse.Namespace) -> int:
    with _stack(args, private=False) as service:
        intents = service.shadow_file(args.signals)
        for intent in intents:
            print(_intent_line(intent))
        return 0


def _run_status(args: argparse.Namespace) -> int:
    with _stack(args, private=False) as service:
        payload = service.status()
    if args.json:
        print(json.dumps(payload, sort_keys=True, indent=2))
        return 0
    print(f"stage: {payload['stage']} | dry_run: {payload['dry_run']}")
    print(f"intents: {payload['intents']} | open orders: {payload['open_orders']}")
    by_state = payload["by_state"]
    assert isinstance(by_state, dict)
    print(" ".join(f"{state}={count}" for state, count in by_state.items()))
    return 0


def _run_show(args: argparse.Namespace) -> int:
    with _stack(args, private=False) as service:
        intent, events = service.show(args.intent)
        summary = service.summary(intent)
    payload = {
        "intent": summary,
        "events": [
            {
                "type": str(event.event_type),
                "at_ms": event.at_ms,
                "payload": event.payload,
            }
            for event in events
        ],
    }
    if args.json:
        print(json.dumps(payload, sort_keys=True, indent=2))
        return 0
    for key, value in summary.items():
        print(f"{key}: {value}")
    print("events:")
    for event in events:
        print(f"  {event.at_ms} {event.event_type} {json.dumps(event.payload, sort_keys=True)}")
    return 0


def _run_submit(args: argparse.Namespace) -> int:
    with _stack(args, private=True) as service:
        result = service.submit(args.intent, args.confirm, live=args.live)
        summary = service.summary(result.intent)
    payload = {
        "intent": summary,
        "timed_out": result.timed_out,
        "order": None
        if result.order is None
        else {
            "exchange_order_id": result.order.exchange_order_id,
            "status": str(result.order.status),
            "filled_quantity": str(result.order.filled_quantity),
            "average_price": (
                None if result.order.average_price is None else str(result.order.average_price)
            ),
            "fee": str(result.order.fee),
        },
    }
    if args.json:
        print(json.dumps(payload, sort_keys=True, indent=2))
    else:
        print(_intent_line(result.intent))
        if result.timed_out:
            print("warning: order is still open; run reconcile before anything else")
    return 0


def _run_cancel(args: argparse.Namespace) -> int:
    with _stack(args, private=True) as service:
        intent = service.cancel(args.intent)
        summary = service.summary(intent)
    if args.json:
        print(json.dumps(summary, sort_keys=True, indent=2))
    else:
        print(_intent_line(intent))
    return 0


def _run_reconcile(args: argparse.Namespace) -> int:
    with _stack(args, private=True) as service:
        report = service.reconcile()
    payload = {
        "clean": report.clean,
        "matched": list(report.matched),
        "unknown_orders": list(report.unknown_orders),
        "missing_orders": list(report.missing_orders),
        "mismatched_orders": list(report.mismatched_orders),
        "unknown_positions": list(report.unknown_positions),
        "detail": list(report.detail),
    }
    if args.json:
        print(json.dumps(payload, sort_keys=True, indent=2))
    else:
        print("clean" if report.clean else "not clean")
        for line in report.detail:
            print(f"  {line}")
    return 0 if report.clean else 3


def _run_flatten(args: argparse.Namespace) -> int:
    with _stack(args, private=True) as service:
        result = service.flatten(args.confirm)
    payload = {
        "canceled": list(result.canceled),
        "closed": [
            {
                "signal_id": closed.signal_id,
                "symbol": closed.symbol,
                "requested_quantity": str(closed.requested_quantity),
                "filled_quantity": str(closed.filled_quantity),
                "average_price": (
                    None if closed.average_price is None else str(closed.average_price)
                ),
                "fee": str(closed.fee),
                "base_fee": str(closed.base_fee),
            }
            for closed in result.closed
        ],
        "timed_out": list(result.timed_out),
        "skipped": list(result.skipped),
        "skipped_reasons": dict(result.skipped_reasons),
        "errors": [
            {
                "subject": error.subject,
                "stage": error.stage,
                "code": error.code,
                "message": error.message,
            }
            for error in result.errors
        ],
    }
    if args.json:
        print(json.dumps(payload, sort_keys=True, indent=2))
    else:
        for client_order_id in result.canceled:
            print(f"canceled: {client_order_id}")
        for closed in result.closed:
            print(
                f"closed: {closed.signal_id} {closed.symbol} "
                f"{closed.filled_quantity}/{closed.requested_quantity} "
                f"at {closed.average_price}"
            )
        for signal_id in result.timed_out:
            print(f"still open: {signal_id}")
        reason_by_id = dict(result.skipped_reasons)
        for signal_id in result.skipped:
            print(f"skipped: {signal_id} ({reason_by_id.get(signal_id, 'unknown')})")
        for error in result.errors:
            print(f"error: {error.subject} ({error.stage}, {error.code}): {error.message}")
    incomplete = (
        bool(result.errors)
        or bool(result.timed_out)
        or bool(result.skipped)
        or any(
            closed.filled_quantity + closed.base_fee < closed.requested_quantity
            for closed in result.closed
        )
    )
    return 3 if incomplete else 0


def _preflight_risk_status(
    args: argparse.Namespace, now_ms: int
) -> tuple[RiskStatus | None, str | None, int]:
    limits = load_limits(args.risk_config)
    initial_cash = Decimal(args.cash)
    try:
        risk_store = RiskStateStore(args.risk_db, readonly=True)
    except (RiskStoreError, OSError, sqlite3.Error, ValueError) as exc:
        return None, str(exc), limits.max_signal_age_ms
    try:
        risk = RiskService(risk_store, limits, initial_cash=initial_cash, clock=lambda: now_ms)
        return risk.status(now_ms=now_ms), None, limits.max_signal_age_ms
    except (RiskStoreError, sqlite3.Error, ValueError, ArithmeticError) as exc:
        return None, str(exc), limits.max_signal_age_ms
    finally:
        risk_store.close()


def _preflight_reconcile(
    args: argparse.Namespace,
    adapter: ExchangeAdapter,
    now_ms: int,
    *,
    key_present: bool,
) -> tuple[Reconciliation | None, str | None]:
    if not key_present:
        return None, "credentials are missing"
    try:
        limits = load_limits(args.risk_config)
        risk_store = RiskStateStore(args.risk_db, readonly=True)
    except (RiskConfigError, RiskStoreError, OSError, sqlite3.Error, ValueError) as exc:
        return None, str(exc)
    try:
        try:
            execution_store = ExecutionStore(args.execution_db, readonly=True)
        except (StoreError, OSError, sqlite3.Error, ValueError) as exc:
            return None, str(exc)
        try:
            risk = RiskService(
                risk_store,
                limits,
                initial_cash=Decimal(args.cash),
                clock=lambda: now_ms,
            )
            report = reconcile(
                risk,
                execution_store,
                adapter,
                now_ms,
                journal_mismatches=False,
                apply=False,
            )
            return report, None
        finally:
            execution_store.close()
    except (
        ExecutionError,
        StoreError,
        RiskStoreError,
        OSError,
        sqlite3.Error,
        ValueError,
        ArithmeticError,
    ) as exc:
        return None, str(exc)
    finally:
        risk_store.close()


def _run_preflight(args: argparse.Namespace) -> int:
    config = load_execution_config(args.config)
    now_ms = utc_now_ms()
    api_key = os.environ.get(API_KEY_ENV, "").strip()
    secret = os.environ.get(API_SECRET_ENV, "").strip()
    key_present = bool(api_key and secret)
    adapter = make_adapter(config, (api_key, secret) if key_present else None)
    risk_status, risk_error, max_mark_age_ms = _preflight_risk_status(args, now_ms)
    reconciliation, reconcile_error = _preflight_reconcile(
        args, adapter, now_ms, key_present=key_present
    )
    try:
        readiness = _load_readiness(args)
        readiness_error = None
    except (
        DeliveryStoreError,
        OSError,
        sqlite3.Error,
        ValueError,
        ArithmeticError,
    ) as exc:
        readiness = unavailable_readiness(str(exc))
        readiness_error = str(exc)
    report = evaluate_preflight(
        config,
        key_present=key_present,
        key_hint=masked_key(api_key) if key_present else None,
        adapter=adapter,
        readiness=readiness,
        reconciliation=reconciliation,
        reconcile_error=reconcile_error,
        readiness_error=readiness_error,
        risk_status=risk_status,
        max_mark_age_ms=max_mark_age_ms,
        risk_error=risk_error,
        now_ms=now_ms,
    )
    if args.json:
        print(json.dumps(report.payload(), sort_keys=True, indent=2))
    else:
        print(report.render())
    return 0 if report.ready else 2


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        if args.command == "shadow":
            return _run_shadow(args)
        if args.command == "status":
            return _run_status(args)
        if args.command == "show":
            return _run_show(args)
        if args.command == "submit":
            return _run_submit(args)
        if args.command == "cancel":
            return _run_cancel(args)
        if args.command == "reconcile":
            return _run_reconcile(args)
        if args.command == "preflight":
            return _run_preflight(args)
        return _run_flatten(args)
    except ExecutionError as exc:
        print(f"execution error: {exc}", file=sys.stderr)
        return exc.exit_code
    except (
        RiskConfigError,
        RiskStoreError,
        ImportError,
        ValueError,
        OSError,
        sqlite3.Error,
        ArithmeticError,
    ) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
