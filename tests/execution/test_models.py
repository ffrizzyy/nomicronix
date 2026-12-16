from __future__ import annotations

from dataclasses import replace
from decimal import Decimal

import pytest

from nomicronix.execution.models import (
    EventType,
    FillReport,
    OrderEvent,
    OrderStatus,
    Reconciliation,
    Ticker,
    intent_id_for,
)
from tests.execution.fakes import NOW_MS, make_intent, make_order


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("signal_id", ""),
        ("intent_id", "nx-other"),
        ("symbol", ""),
        ("side", "sell"),
        ("quantity", Decimal("-1")),
        ("quantity", Decimal("0")),
        ("quantity", Decimal("NaN")),
        ("quantity", Decimal("Infinity")),
        ("entry_price", Decimal("0")),
        ("entry_price", Decimal("NaN")),
        ("stop_price", Decimal("0")),
        ("stop_price", Decimal("-Infinity")),
        ("target_price", Decimal("0")),
        ("target_price", Decimal("NaN")),
        ("stop_price", Decimal("100")),
        ("target_price", Decimal("100")),
        ("approved_notional", Decimal("-1")),
        ("approved_notional", Decimal("NaN")),
        ("approved_notional", Decimal("Infinity")),
        ("created_at_ms", 0),
        ("expires_at_ms", NOW_MS),
        ("filled_quantity", Decimal("2")),
        ("filled_quantity", Decimal("1")),
        ("filled_quantity", Decimal("NaN")),
    ],
)
def test_invalid_intents_are_refused(field: str, value: object) -> None:
    intent = make_intent()
    with pytest.raises(ValueError):
        replace(intent, **{field: value})


def test_a_zero_quantity_intent_is_only_valid_when_rejected() -> None:
    from nomicronix.execution.models import IntentState

    rejected = make_intent(state=IntentState.REJECTED, quantity="0")
    assert rejected.quantity == 0
    assert rejected.terminal is True


def test_an_intent_requires_an_average_price_after_a_fill() -> None:
    with pytest.raises(ValueError, match="average fill price"):
        make_intent(filled_quantity="0.5")
    filled = make_intent(filled_quantity="0.5", average_fill_price="100")
    assert filled.remaining_quantity == Decimal("0.5")


def test_intent_id_is_a_valid_deterministic_client_order_id() -> None:
    first = intent_id_for("sig-1")
    assert first == intent_id_for("sig-1")
    assert first.startswith("nx-")
    assert len(first) <= 36
    assert first != intent_id_for("sig-2")
    assert set(first) <= set("abcdefghijklmnopqrstuvwxyz0123456789-")
    long_signal = "sma-cross:BTC/USDT:1h:1735776000000"
    assert len(intent_id_for(long_signal)) <= 36


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("client_order_id", ""),
        ("exchange_order_id", ""),
        ("symbol", ""),
        ("quantity", Decimal("0")),
        ("quantity", Decimal("NaN")),
        ("filled_quantity", Decimal("2")),
        ("filled_quantity", Decimal("NaN")),
        ("average_price", None),
        ("average_price", Decimal("NaN")),
        ("fee", Decimal("-1")),
        ("fee", Decimal("NaN")),
        ("fee", Decimal("Infinity")),
        ("updated_at_ms", 0),
    ],
)
def test_invalid_orders_are_refused(field: str, value: object) -> None:
    order = make_order(status=OrderStatus.CLOSED, filled_quantity="1", average_price="100")
    with pytest.raises(ValueError):
        replace(order, **{field: value})


def test_an_unfilled_order_must_not_carry_an_average_price() -> None:
    with pytest.raises(ValueError, match="must not carry"):
        make_order(status=OrderStatus.OPEN, average_price="100")


@pytest.mark.parametrize(
    ("bid", "ask", "last"),
    [
        ("0", "1", "1"),
        ("1", "0", "1"),
        ("1", "1", "0"),
        ("2", "1", "1"),
        ("NaN", "1", "1"),
        ("1", "Infinity", "1"),
        ("1", "1", "NaN"),
    ],
)
def test_invalid_tickers_are_refused(bid: str, ask: str, last: str) -> None:
    with pytest.raises(ValueError):
        Ticker(
            symbol="BTC/USDT",
            bid=Decimal(bid),
            ask=Decimal(ask),
            last=Decimal(last),
            at_ms=NOW_MS,
        )


def test_an_empty_ticker_symbol_is_refused() -> None:
    with pytest.raises(ValueError):
        Ticker(symbol="", bid=Decimal("1"), ask=Decimal("1"), last=Decimal("1"), at_ms=NOW_MS)


@pytest.mark.parametrize(
    ("filled", "average", "fee"),
    [
        ("-1", None, "0"),
        ("1", None, "0"),
        ("NaN", None, "0"),
        ("Infinity", None, "0"),
        ("0", "100", "0"),
        ("1", "NaN", "0"),
        ("1", "Infinity", "0"),
        ("1", "100", "-1"),
        ("0", None, "NaN"),
    ],
)
def test_invalid_fill_reports_are_refused(filled: str, average: str | None, fee: str) -> None:
    with pytest.raises(ValueError):
        FillReport(
            intent_id="nx-sig-1",
            filled_quantity=Decimal(filled),
            average_price=None if average is None else Decimal(average),
            fee=Decimal(fee),
            complete=False,
        )


def test_order_events_need_an_intent_and_a_time() -> None:
    with pytest.raises(ValueError):
        OrderEvent("", EventType.FILLED, NOW_MS)
    with pytest.raises(ValueError):
        OrderEvent("nx-sig-1", EventType.FILLED, 0)


def test_reconciliation_clean_means_no_mismatches() -> None:
    assert Reconciliation().clean is True
    assert Reconciliation(matched=("nx-a",)).clean is True
    assert Reconciliation(unknown_orders=("nx-a",)).clean is False
    assert Reconciliation(missing_orders=("nx-a",)).clean is False
    assert Reconciliation(mismatched_orders=("nx-a",)).clean is False
    assert Reconciliation(unknown_positions=("BTC/USDT",)).clean is False


def test_exchange_error_codes_have_stable_exit_codes() -> None:
    from nomicronix.execution.models import (
        ConfigError,
        CredentialError,
        ExchangeError,
        IntentError,
        LiveDisabled,
        ReconciliationError,
        RiskRejected,
        StoreError,
    )

    assert ConfigError("x").exit_code == 1
    assert CredentialError("x").exit_code == 1
    assert StoreError("x").exit_code == 1
    assert IntentError("x").exit_code == 1
    assert RiskRejected("x").exit_code == 2
    assert ExchangeError("x").exit_code == 3
    assert ReconciliationError("x").exit_code == 3
    assert LiveDisabled("x").exit_code == 4
    assert ExchangeError("x", code="custom", exit_code=9).code == "custom"


def test_ticker_rejects_non_decimal_and_non_integer_fields() -> None:
    with pytest.raises(ValueError, match="Decimal"):
        Ticker(symbol="BTC/USDT", bid="1", ask=Decimal("1"), last=Decimal("1"), at_ms=NOW_MS)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="integer"):
        Ticker(
            symbol="BTC/USDT",
            bid=Decimal("1"),
            ask=Decimal("1"),
            last=Decimal("1"),
            at_ms=True,  # type: ignore[arg-type]
        )


def test_exchange_order_rejects_wrong_types_and_unknown_side() -> None:
    order = make_order(status=OrderStatus.OPEN)
    with pytest.raises(ValueError, match="side"):
        replace(order, side="short")
    with pytest.raises(ValueError, match="OrderStatus"):
        replace(order, status="open")
    with pytest.raises(ValueError, match="integer"):
        replace(order, updated_at_ms=True)
    with pytest.raises(ValueError, match="raw_status"):
        replace(order, raw_status=None)
    with pytest.raises(ValueError, match="fee_currency"):
        replace(order, fee_currency=" ")


def test_order_event_and_fill_report_reject_wrong_types() -> None:
    with pytest.raises(ValueError, match="EventType"):
        OrderEvent("nx-sig-1", "filled", NOW_MS)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="mapping"):
        OrderEvent("nx-sig-1", EventType.FILLED, NOW_MS, [])  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="intent_id"):
        FillReport("", Decimal("0"), None, Decimal("0"), False)
    with pytest.raises(ValueError, match="boolean"):
        FillReport("nx-sig-1", Decimal("0"), None, Decimal("0"), "yes")  # type: ignore[arg-type]


def test_intent_rejects_wrong_state_and_timestamp_types() -> None:
    with pytest.raises(ValueError, match="IntentState"):
        replace(make_intent(), state="shadow")
    with pytest.raises(ValueError, match="integer"):
        replace(make_intent(), created_at_ms=True)
    with pytest.raises(ValueError, match="exchange_order_id"):
        replace(make_intent(), exchange_order_id="")
