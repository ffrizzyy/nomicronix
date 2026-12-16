from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace

import pytest

from nomicronix.execution.models import (
    EventType,
    ExchangeError,
    ExchangeOrder,
    IntentError,
    IntentState,
    OrderStatus,
    SymbolFilters,
    intent_id_for,
)
from nomicronix.risk_engine.models import Fill, FillAction
from tests.execution.fakes import NOW_MS, make_intent, make_order
from tests.execution.harness import build, live_config
from tests.signal_delivery.fakes import make_candidate


def filled_harness():
    harness = build(config=live_config())
    signal = make_candidate()
    intent = harness.service.shadow(signal, now_ms=NOW_MS)
    harness.service.submit(intent.intent_id, "PLACE ORDER", live=True)
    harness.adapter.balance_map = {"BTC": Decimal("1")}
    return harness, signal, intent


def test_flatten_requires_the_exact_phrase() -> None:
    harness, _, _ = filled_harness()
    try:
        with pytest.raises(IntentError, match="FLATTEN NOW"):
            harness.service.flatten("flatten now")
        assert len(harness.risk.positions()) == 1
    finally:
        harness.close()


def test_flatten_cancels_an_open_order_and_expires_the_remainder() -> None:
    harness = build(config=live_config(order_timeout_ms=3, poll_interval_ms=1))
    try:
        signal = make_candidate()
        intent = harness.service.shadow(signal, now_ms=NOW_MS)
        harness.adapter.queue(
            intent.intent_id,
            make_order(
                client_order_id=intent.intent_id,
                status=OrderStatus.OPEN,
                raw_status="NEW",
            ),
        )
        result = harness.service.submit(intent.intent_id, "PLACE ORDER", live=True)
        assert result.intent.state is IntentState.SUBMITTED

        flattened = harness.service.flatten("FLATTEN NOW")

        assert flattened.canceled == (intent.intent_id,)
        assert flattened.closed == ()
        stored = harness.store.get_intent(intent.intent_id)
        assert stored is not None and stored.state is IntentState.CANCELED
        approval = harness.risk_store.load_approval(signal.signal_id)
        assert approval is not None and approval.consumed_at_ms is not None
        assert harness.risk.positions() == ()
    finally:
        harness.close()


def test_flatten_sells_the_open_position_and_reports_the_close() -> None:
    harness, signal, intent = filled_harness()
    try:
        flattened = harness.service.flatten("FLATTEN NOW")

        assert flattened.canceled == ()
        assert len(flattened.closed) == 1
        closed = flattened.closed[0]
        assert closed.signal_id == signal.signal_id
        assert closed.filled_quantity == Decimal("1")
        assert closed.average_price == Decimal("100")
        assert harness.risk.positions() == ()
        assert harness.adapter.create_calls[-1] == (
            signal.symbol,
            "sell",
            Decimal("1"),
            intent_id_for(f"flatten:{signal.signal_id}:0"),
        )
        events = harness.store.events_for(intent.intent_id)
        assert str(events[-1].event_type) == "flattened"
    finally:
        harness.close()


def test_flatten_counts_a_base_asset_fee_as_part_of_the_close() -> None:
    harness, signal, intent = filled_harness()
    try:
        client_id = intent_id_for(f"flatten:{signal.signal_id}:0")
        harness.adapter.queue(
            client_id,
            make_order(
                client_order_id=client_id,
                exchange_order_id="ex-sell-base-fee",
                side="sell",
                status=OrderStatus.CLOSED,
                quantity="1",
                filled_quantity="0.99",
                average_price="100",
                fee="0.01",
                fee_currency="BTC",
                raw_status="closed",
            ),
        )

        flattened = harness.service.flatten("FLATTEN NOW")

        assert flattened.errors == ()
        assert flattened.skipped == ()
        assert flattened.timed_out == ()
        assert len(flattened.closed) == 1
        closed = flattened.closed[0]
        assert closed.requested_quantity == Decimal("1")
        assert closed.filled_quantity == Decimal("0.99")
        assert closed.base_fee == Decimal("0.01")
        assert harness.risk.positions() == ()
        events = harness.store.events_for(intent.intent_id)
        assert events[-1].payload["base_fee"] == "0.01"
    finally:
        harness.close()


def test_flatten_works_while_the_kill_switch_is_engaged() -> None:
    harness, _, _ = filled_harness()
    try:
        harness.risk.engage_kill_switch("owner panic", now_ms=NOW_MS)
        flattened = harness.service.flatten("FLATTEN NOW")
        assert len(flattened.closed) == 1
        assert harness.risk.positions() == ()
    finally:
        harness.close()


def test_a_partial_flatten_leaves_the_remainder_open() -> None:
    harness, signal, _ = filled_harness()
    try:
        client_id = intent_id_for(f"flatten:{signal.signal_id}:0")
        harness.adapter.queue(
            client_id,
            make_order(
                client_order_id=client_id,
                exchange_order_id="ex-flat-1",
                side="sell",
                status=OrderStatus.CANCELED,
                filled_quantity="0.5",
                average_price="100",
                raw_status="CANCELED",
            ),
        )

        flattened = harness.service.flatten("FLATTEN NOW")

        assert flattened.closed[0].filled_quantity == Decimal("0.5")
        positions = harness.risk.positions()
        assert len(positions) == 1
        assert positions[0].quantity == Decimal("0.5")

        second_id = intent_id_for(f"flatten:{signal.signal_id}:1")
        harness.adapter.queue(
            second_id,
            make_order(
                client_order_id=second_id,
                exchange_order_id="ex-flat-2",
                side="sell",
                status=OrderStatus.CLOSED,
                quantity="0.5",
                filled_quantity="0.5",
                average_price="90",
                raw_status="FILLED",
            ),
        )
        second = harness.service.flatten("FLATTEN NOW")

        assert second.closed[0].filled_quantity == Decimal("0.5")
        assert harness.risk.positions() == ()
        assert [call[3] for call in harness.adapter.create_calls[-2:]] == [client_id, second_id]
    finally:
        harness.close()


def test_a_paper_position_without_exchange_balance_is_skipped() -> None:
    harness, signal, _ = filled_harness()
    try:
        harness.adapter.balance_map = {}
        before = len(harness.adapter.create_calls)
        flattened = harness.service.flatten("FLATTEN NOW")

        assert flattened.closed == ()
        assert flattened.skipped == (signal.signal_id,)
        assert flattened.skipped_reasons == ((signal.signal_id, "no_exchange_balance"),)
        assert len(harness.adapter.create_calls) == before
        assert len(harness.risk.positions()) == 1
        events = harness.store.events_for(intent_id_for(signal.signal_id))
        assert events[-1].payload["reason"] == "no_exchange_balance"
    finally:
        harness.close()


def test_flatten_quantizes_a_sell_down_to_the_exchange_step() -> None:
    harness, signal, _ = filled_harness()
    try:
        harness.adapter.symbol_filters[signal.symbol] = SymbolFilters(
            symbol=signal.symbol,
            quantity_step=Decimal("0.3"),
            min_quantity=Decimal("0.1"),
            min_notional=Decimal("0"),
        )
        flattened = harness.service.flatten("FLATTEN NOW")

        assert len(flattened.closed) == 1
        assert flattened.closed[0].requested_quantity == Decimal("1")
        assert flattened.closed[0].filled_quantity == Decimal("0.9")
        assert harness.adapter.create_calls[-1][2] == Decimal("0.9")
        positions = harness.risk.positions()
        assert len(positions) == 1
        assert positions[0].quantity == Decimal("0.1")
    finally:
        harness.close()


def test_flatten_caps_a_sell_at_the_exchange_max_quantity() -> None:
    harness, signal, _ = filled_harness()
    try:
        harness.adapter.symbol_filters[signal.symbol] = SymbolFilters(
            symbol=signal.symbol,
            quantity_step=Decimal("0.1"),
            min_quantity=Decimal("0.1"),
            max_quantity=Decimal("0.8"),
            min_notional=Decimal("10"),
        )
        flattened = harness.service.flatten("FLATTEN NOW")

        assert len(flattened.closed) == 1
        assert flattened.closed[0].filled_quantity == Decimal("0.8")
        assert harness.adapter.create_calls[-1][2] == Decimal("0.8")
        positions = harness.risk.positions()
        assert len(positions) == 1
        assert positions[0].quantity == Decimal("0.2")
    finally:
        harness.close()


def test_flatten_skips_dust_below_the_exchange_minimum_quantity() -> None:
    harness, signal, _ = filled_harness()
    try:
        harness.adapter.balance_map = {"BTC": Decimal("0.000001")}
        before = len(harness.adapter.create_calls)
        flattened = harness.service.flatten("FLATTEN NOW")

        assert flattened.closed == ()
        assert flattened.skipped == (signal.signal_id,)
        assert flattened.skipped_reasons == ((signal.signal_id, "min_quantity"),)
        assert len(harness.adapter.create_calls) == before
        assert len(harness.risk.positions()) == 1
        events = harness.store.events_for(intent_id_for(signal.signal_id))
        payload = events[-1].payload
        assert payload["action"] == "skip"
        assert payload["reason"] == "min_quantity"
        assert Decimal(str(payload["sell_quantity"])) == 0
    finally:
        harness.close()


def test_flatten_skips_a_sell_below_minimum_notional() -> None:
    harness, signal, _ = filled_harness()
    try:
        harness.adapter.balance_map = {"BTC": Decimal("0.05")}
        before = len(harness.adapter.create_calls)
        flattened = harness.service.flatten("FLATTEN NOW")

        assert flattened.closed == ()
        assert flattened.skipped == (signal.signal_id,)
        assert flattened.skipped_reasons == ((signal.signal_id, "min_notional"),)
        assert len(harness.adapter.create_calls) == before
        assert len(harness.risk.positions()) == 1
        events = harness.store.events_for(intent_id_for(signal.signal_id))
        payload = events[-1].payload
        assert payload["action"] == "skip"
        assert payload["reason"] == "min_notional"
        assert "min_notional" in payload["reasons"]
    finally:
        harness.close()


def test_flatten_uses_the_live_bid_for_the_minimum_notional_check() -> None:
    harness, signal, _ = filled_harness()
    try:
        harness.adapter.balance_map = {"BTC": Decimal("0.05")}
        harness.adapter.set_ticker(signal.symbol, bid="300", ask="300.1", at_ms=NOW_MS)
        flattened = harness.service.flatten("FLATTEN NOW")

        assert len(flattened.closed) == 1
        assert flattened.closed[0].filled_quantity == Decimal("0.05")
        assert harness.adapter.create_calls[-1][2] == Decimal("0.05")
        positions = harness.risk.positions()
        assert len(positions) == 1
        assert positions[0].quantity == Decimal("0.95")
    finally:
        harness.close()


def test_flatten_skips_a_sell_below_minimum_notional_at_the_live_bid() -> None:
    harness, signal, _ = filled_harness()
    try:
        harness.adapter.balance_map = {"BTC": Decimal("0.15")}
        harness.adapter.set_ticker(signal.symbol, bid="50", ask="50.1", at_ms=NOW_MS)
        before = len(harness.adapter.create_calls)
        flattened = harness.service.flatten("FLATTEN NOW")

        assert flattened.closed == ()
        assert flattened.skipped == (signal.signal_id,)
        assert flattened.skipped_reasons == ((signal.signal_id, "min_notional"),)
        assert len(harness.adapter.create_calls) == before
        assert len(harness.risk.positions()) == 1
        events = harness.store.events_for(intent_id_for(signal.signal_id))
        payload = events[-1].payload
        assert payload["reason"] == "min_notional"
        assert payload["reference_price"] == "50"
        assert payload["reference_source"] == "ticker_bid"
    finally:
        harness.close()


def test_flatten_skips_when_the_ticker_cannot_be_fetched() -> None:
    harness, signal, _ = filled_harness()
    try:
        harness.adapter.failures["fetch_ticker"] = ExchangeError("offline", code="network_error")
        before = len(harness.adapter.create_calls)
        flattened = harness.service.flatten("FLATTEN NOW")

        assert flattened.closed == ()
        assert flattened.skipped == (signal.signal_id,)
        assert flattened.skipped_reasons == ((signal.signal_id, "market_price"),)
        assert len(harness.adapter.create_calls) == before
        assert len(harness.risk.positions()) == 1
        events = harness.store.events_for(intent_id_for(signal.signal_id))
        payload = events[-1].payload
        assert payload["action"] == "skip"
        assert payload["reason"] == "market_price"
        assert payload["detail"] == "network_error"
    finally:
        harness.close()


def test_flatten_skips_a_non_positive_live_bid() -> None:
    harness, signal, _ = filled_harness()
    try:
        harness.adapter.fetch_ticker = lambda symbol: SimpleNamespace(  # type: ignore[method-assign]
            bid=Decimal("0"), at_ms=NOW_MS
        )
        before = len(harness.adapter.create_calls)
        flattened = harness.service.flatten("FLATTEN NOW")

        assert flattened.closed == ()
        assert flattened.skipped == (signal.signal_id,)
        assert flattened.skipped_reasons == ((signal.signal_id, "market_price"),)
        assert len(harness.adapter.create_calls) == before
        events = harness.store.events_for(intent_id_for(signal.signal_id))
        payload = events[-1].payload
        assert payload["detail"] == "non_positive_price"
    finally:
        harness.close()


def test_flatten_skips_when_symbol_filters_cannot_be_fetched() -> None:
    harness, signal, _ = filled_harness()
    try:
        harness.adapter.failures["fetch_symbol_filters"] = ExchangeError(
            "offline", code="network_error"
        )
        before = len(harness.adapter.create_calls)
        flattened = harness.service.flatten("FLATTEN NOW")

        assert flattened.closed == ()
        assert flattened.skipped == (signal.signal_id,)
        assert flattened.skipped_reasons == ((signal.signal_id, "symbol_filters"),)
        assert len(harness.adapter.create_calls) == before
        assert len(harness.risk.positions()) == 1
        events = harness.store.events_for(intent_id_for(signal.signal_id))
        payload = events[-1].payload
        assert payload["action"] == "skip"
        assert payload["reason"] == "symbol_filters"
        assert payload["detail"] == "network_error"
    finally:
        harness.close()


def test_a_flatten_sell_is_capped_to_the_exchange_balance() -> None:
    harness, signal, _ = filled_harness()
    try:
        harness.adapter.balance_map = {"BTC": Decimal("0.4")}
        flattened = harness.service.flatten("FLATTEN NOW")

        assert len(flattened.closed) == 1
        assert flattened.closed[0].filled_quantity == Decimal("0.4")
        assert flattened.closed[0].requested_quantity == Decimal("1")
        assert harness.adapter.create_calls[-1][2] == Decimal("0.4")
        positions = harness.risk.positions()
        assert len(positions) == 1
        assert positions[0].quantity == Decimal("0.6")
    finally:
        harness.close()


def test_flatten_is_empty_when_there_is_nothing_to_do() -> None:
    harness = build(config=live_config())
    try:
        flattened = harness.service.flatten("FLATTEN NOW")
        assert flattened.canceled == ()
        assert flattened.closed == ()
        assert flattened.timed_out == ()
        assert flattened.errors == ()
    finally:
        harness.close()


def test_a_failed_cancel_does_not_stop_the_position_close() -> None:
    harness, _, _ = filled_harness()
    try:
        ghost = make_order(
            client_order_id="nx-ghost",
            exchange_order_id="ex-ghost",
            status=OrderStatus.OPEN,
        )
        harness.adapter.orders["nx-ghost"] = ghost
        harness.adapter.by_exchange_id["ex-ghost"] = ghost
        harness.adapter.failures["cancel_order"] = ExchangeError("offline", code="network_error")

        flattened = harness.service.flatten("FLATTEN NOW")

        assert flattened.canceled == ()
        assert flattened.closed[0].filled_quantity == Decimal("1")
        assert harness.risk.positions() == ()
        assert len(flattened.errors) == 1
        error = flattened.errors[0]
        assert error.subject == "nx-ghost"
        assert error.stage == "cancel"
        assert error.code == "network_error"
        events = harness.store.events_for("nx-unknown-nx-ghost")
        assert events[-1].payload["action"] == "error"
        assert events[-1].payload["stage"] == "cancel"
    finally:
        harness.close()


def test_a_failed_open_order_probe_is_reported_and_positions_still_close() -> None:
    harness, _, _ = filled_harness()
    try:
        harness.adapter.failures["open_orders"] = ExchangeError("offline", code="network_error")

        flattened = harness.service.flatten("FLATTEN NOW")

        assert len(flattened.closed) == 1
        assert harness.risk.positions() == ()
        assert len(flattened.errors) == 1
        assert flattened.errors[0].stage == "open_orders"
        assert flattened.errors[0].code == "network_error"
    finally:
        harness.close()


def test_a_failed_balance_probe_is_reported_without_closing_positions() -> None:
    harness, _, _ = filled_harness()
    try:
        harness.adapter.failures["balances"] = ExchangeError("offline", code="network_error")

        flattened = harness.service.flatten("FLATTEN NOW")

        assert flattened.closed == ()
        assert len(harness.risk.positions()) == 1
        assert len(flattened.errors) == 1
        error = flattened.errors[0]
        assert error.subject == "balances"
        assert error.stage == "balances"
        assert error.code == "network_error"
        events = harness.store.events_for("nx-flatten")
        assert events[-1].payload["action"] == "error"
        assert events[-1].payload["stage"] == "balances"
    finally:
        harness.close()


def test_a_failed_sell_for_one_position_does_not_stop_closing_the_next() -> None:
    harness = build(config=live_config())
    try:
        btc_signal = make_candidate()
        eth_signal = make_candidate(symbol="ETH/USDT")
        harness.adapter.set_ticker("ETH/USDT", bid="100", ask="100.1", at_ms=NOW_MS)
        btc_intent = harness.service.shadow(btc_signal, now_ms=NOW_MS)
        eth_intent = harness.service.shadow(eth_signal, now_ms=NOW_MS)
        harness.service.submit(btc_intent.intent_id, "PLACE ORDER", live=True)
        harness.adapter.balance_map = {"BTC": Decimal("1")}
        harness.service.submit(eth_intent.intent_id, "PLACE ORDER", live=True)
        harness.adapter.balance_map = {"BTC": Decimal("1"), "ETH": Decimal("1")}

        original_create = harness.adapter.create_market_order

        def create_market_order(symbol: str, side: str, quantity: Decimal, client_order_id: str):
            if symbol == "BTC/USDT":
                raise ExchangeError("offline", code="network_error")
            return original_create(symbol, side, quantity, client_order_id)

        harness.adapter.create_market_order = create_market_order  # type: ignore[method-assign]

        flattened = harness.service.flatten("FLATTEN NOW")

        assert len(flattened.errors) == 1
        error = flattened.errors[0]
        assert error.subject == btc_signal.signal_id
        assert error.stage == "sell"
        assert error.code == "network_error"
        assert len(flattened.closed) == 1
        assert flattened.closed[0].signal_id == eth_signal.signal_id
        positions = harness.risk.positions()
        assert len(positions) == 1
        assert positions[0].symbol == "BTC/USDT"
        btc_events = harness.store.events_for(btc_intent.intent_id)
        assert btc_events[-1].payload["action"] == "error"
    finally:
        harness.close()


def test_an_ambiguous_sell_create_is_recovered_by_client_order_id() -> None:
    harness, signal, intent = filled_harness()
    try:
        original_create = harness.adapter.create_market_order

        def create_market_order(symbol: str, side: str, quantity: Decimal, client_order_id: str):
            original_create(symbol, side, quantity, client_order_id)
            raise ExchangeError("timeout after send", code="network_error")

        harness.adapter.create_market_order = create_market_order  # type: ignore[method-assign]

        flattened = harness.service.flatten("FLATTEN NOW")

        assert flattened.errors == ()
        assert len(flattened.closed) == 1
        assert flattened.closed[0].filled_quantity == Decimal("1")
        assert harness.risk.positions() == ()
        events = harness.store.events_for(intent.intent_id)
        recovered = [event for event in events if event.payload.get("action") == "sell_recovered"]
        assert len(recovered) == 1
        assert recovered[0].payload["create_code"] == "network_error"
        assert recovered[0].payload["client_order_id"] == intent_id_for(
            f"flatten:{signal.signal_id}:0"
        )
    finally:
        harness.close()


def test_flatten_journals_an_unknown_exchange_order() -> None:
    harness = build(config=live_config())
    try:
        ghost = make_order(
            client_order_id="nx-ghost",
            exchange_order_id="ex-ghost",
            status=OrderStatus.OPEN,
        )
        harness.adapter.orders["nx-ghost"] = ghost
        harness.adapter.by_exchange_id["ex-ghost"] = ghost

        flattened = harness.service.flatten("FLATTEN NOW")

        assert flattened.canceled == ("nx-ghost",)
        events = harness.store.events_for("nx-unknown-nx-ghost")
        assert [str(event.event_type) for event in events] == ["flattened"]
    finally:
        harness.close()


def test_a_flatten_sell_that_never_terminal_finishes_is_canceled() -> None:
    harness, signal, _ = filled_harness()
    try:
        client_id = intent_id_for(f"flatten:{signal.signal_id}:0")
        harness.adapter.queue(
            client_id,
            make_order(
                client_order_id=client_id,
                exchange_order_id="ex-flat-open",
                side="sell",
                status=OrderStatus.OPEN,
            ),
        )
        flattened = harness.service.flatten("FLATTEN NOW")
        assert flattened.timed_out == (signal.signal_id,)
        assert flattened.closed[0].filled_quantity == Decimal("0")
        assert len(harness.risk.positions()) == 1
        assert flattened.errors == ()
        assert "cancel_order:ex-flat-open" in harness.adapter.private_calls
        assert harness.adapter.open_orders() == []
    finally:
        harness.close()


def test_a_timed_out_sell_uses_the_late_fill_from_the_cancel_snapshot() -> None:
    harness, signal, _ = filled_harness()
    try:
        client_id = intent_id_for(f"flatten:{signal.signal_id}:0")
        harness.adapter.queue(
            client_id,
            make_order(
                client_order_id=client_id,
                exchange_order_id="ex-late-fill",
                side="sell",
                status=OrderStatus.OPEN,
                filled_quantity="0.2",
                average_price="100",
            ),
        )
        cancel_calls: list[tuple[str, str]] = []

        def cancel_order(order_id: str, symbol: str):
            cancel_calls.append((order_id, symbol))
            return make_order(
                client_order_id=client_id,
                exchange_order_id=order_id,
                symbol=symbol,
                side="sell",
                status=OrderStatus.CANCELED,
                quantity="1",
                filled_quantity="0.7",
                average_price="99",
                raw_status="CANCELED",
            )

        harness.adapter.cancel_order = cancel_order  # type: ignore[method-assign]

        flattened = harness.service.flatten("FLATTEN NOW")

        assert cancel_calls == [("ex-late-fill", "BTC/USDT")]
        assert flattened.closed[0].filled_quantity == Decimal("0.7")
        assert flattened.closed[0].average_price == Decimal("99")
        assert flattened.errors == ()
        positions = harness.risk.positions()
        assert len(positions) == 1
        assert positions[0].quantity == Decimal("0.3")
    finally:
        harness.close()


def test_a_timed_out_sell_cancel_failure_leaves_the_sell_unresolved_for_recovery() -> None:
    harness, signal, _ = filled_harness()
    try:
        client_id = intent_id_for(f"flatten:{signal.signal_id}:0")
        harness.adapter.queue(
            client_id,
            make_order(
                client_order_id=client_id,
                exchange_order_id="ex-partial-open",
                side="sell",
                status=OrderStatus.OPEN,
                filled_quantity="0.4",
                average_price="98",
                raw_status="PARTIALLY_FILLED",
            ),
        )
        harness.adapter.failures["cancel_order"] = ExchangeError("offline", code="network_error")

        flattened = harness.service.flatten("FLATTEN NOW")

        assert flattened.timed_out == (signal.signal_id,)
        assert flattened.closed == ()
        positions = harness.risk.positions()
        assert len(positions) == 1
        assert positions[0].quantity == Decimal("1")
        assert len(flattened.errors) == 1
        error = flattened.errors[0]
        assert error.subject == signal.signal_id
        assert error.stage == "sell_cancel"
        assert error.code == "network_error"
        assert _flatten_actions(harness, signal) == ["sell", "error"]

        del harness.adapter.failures["cancel_order"]
        recovered = harness.service.flatten("FLATTEN NOW")

        assert recovered.errors == ()
        assert [closed.filled_quantity for closed in recovered.closed] == [
            Decimal("0.4"),
            Decimal("0.6"),
        ]
        assert harness.risk.positions() == ()
        assert _flatten_actions(harness, signal) == [
            "sell",
            "error",
            "close",
            "sell",
            "close",
        ]
    finally:
        harness.close()


def test_a_sell_cancel_that_returns_still_open_is_unresolved_and_reported() -> None:
    harness, signal, _ = filled_harness()
    try:
        client_id = intent_id_for(f"flatten:{signal.signal_id}:0")
        open_order = make_order(
            client_order_id=client_id,
            exchange_order_id="ex-still-open",
            side="sell",
            status=OrderStatus.OPEN,
            filled_quantity="0.2",
            average_price="100",
            raw_status="PARTIALLY_FILLED",
        )
        harness.adapter.queue(client_id, open_order)

        def cancel_still_open(order_id: str, symbol: str):
            return make_order(
                client_order_id=client_id,
                exchange_order_id=order_id,
                symbol=symbol,
                side="sell",
                status=OrderStatus.OPEN,
                quantity="1",
                filled_quantity="0.2",
                average_price="100",
                raw_status="PARTIALLY_FILLED",
            )

        harness.adapter.cancel_order = cancel_still_open  # type: ignore[method-assign]

        flattened = harness.service.flatten("FLATTEN NOW")

        assert flattened.closed == ()
        assert len(flattened.errors) == 1
        error = flattened.errors[0]
        assert error.subject == signal.signal_id
        assert error.stage == "sell_cancel"
        assert error.code == "still_open"
        positions = harness.risk.positions()
        assert len(positions) == 1
        assert positions[0].quantity == Decimal("1")
        assert _flatten_actions(harness, signal) == ["sell", "error"]
    finally:
        harness.close()


def test_a_risk_refusal_during_cancel_apply_is_reported_and_positions_still_close() -> None:
    harness = build(config=live_config())
    try:
        signal = make_candidate()
        intent = harness.service.shadow(signal, now_ms=NOW_MS)
        harness.risk.record_fill(
            signal.signal_id,
            Fill(
                FillAction.OPEN,
                signal.symbol,
                Decimal("0.4"),
                Decimal("100"),
                Decimal("0"),
                NOW_MS,
            ),
            now_ms=NOW_MS,
        )
        harness.risk.expire_approval(signal.signal_id, now_ms=NOW_MS)
        partial = make_order(
            client_order_id=intent.intent_id,
            exchange_order_id="ex-open-partial",
            symbol=signal.symbol,
            status=OrderStatus.OPEN,
            filled_quantity="0.6",
            average_price="100",
            raw_status="PARTIALLY_FILLED",
        )
        harness.adapter.orders[intent.intent_id] = partial
        harness.adapter.by_exchange_id["ex-open-partial"] = partial
        harness.adapter.balance_map = {"BTC": Decimal("0.4")}
        harness.store.update_intent(
            intent.intent_id,
            state=IntentState.SUBMITTED,
            exchange_order_id="ex-open-partial",
        )

        flattened = harness.service.flatten("FLATTEN NOW")

        cancel_errors = [error for error in flattened.errors if error.stage == "cancel_apply"]
        assert len(cancel_errors) == 1
        assert cancel_errors[0].code == "risk_refused"
        assert len(flattened.closed) == 1
        assert flattened.closed[0].filled_quantity == Decimal("0.4")
        assert harness.risk.positions() == ()
    finally:
        harness.close()


def test_a_risk_refusal_during_a_close_is_reported_and_the_next_position_still_sells() -> None:
    harness = build(config=live_config())
    try:
        btc_signal = make_candidate()
        eth_signal = make_candidate(symbol="ETH/USDT")
        harness.adapter.set_ticker("ETH/USDT", bid="100", ask="100.1", at_ms=NOW_MS)
        btc_intent = harness.service.shadow(btc_signal, now_ms=NOW_MS)
        eth_intent = harness.service.shadow(eth_signal, now_ms=NOW_MS)
        harness.service.submit(btc_intent.intent_id, "PLACE ORDER", live=True)
        harness.adapter.balance_map = {"BTC": Decimal("1")}
        harness.service.submit(eth_intent.intent_id, "PLACE ORDER", live=True)
        harness.adapter.balance_map = {"BTC": Decimal("1"), "ETH": Decimal("1")}

        original = harness.risk.record_fill

        def refuse_btc_close(signal_id: str, fill: Fill, *args: object, **kwargs: object):
            if fill.action is FillAction.CLOSE and signal_id == btc_signal.signal_id:
                raise ValueError("risk refused the close")
            return original(signal_id, fill, *args, **kwargs)  # type: ignore[arg-type]

        harness.risk.record_fill = refuse_btc_close  # type: ignore[method-assign]

        flattened = harness.service.flatten("FLATTEN NOW")

        assert len(flattened.errors) == 1
        error = flattened.errors[0]
        assert error.subject == btc_signal.signal_id
        assert error.stage == "sell"
        assert error.code == "bad_fill"
        assert len(flattened.closed) == 1
        assert flattened.closed[0].signal_id == eth_signal.signal_id
        positions = harness.risk.positions()
        assert len(positions) == 1
        assert positions[0].symbol == "BTC/USDT"
        assert _flatten_actions(harness, btc_signal) == ["sell", "error"]
    finally:
        harness.close()


def test_a_poll_failure_is_reported_and_the_sell_is_canceled() -> None:
    harness, signal, _ = filled_harness()
    try:
        client_id = intent_id_for(f"flatten:{signal.signal_id}:0")
        harness.adapter.queue(
            client_id,
            make_order(
                client_order_id=client_id,
                exchange_order_id="ex-poll-fail",
                side="sell",
                status=OrderStatus.OPEN,
            ),
        )
        harness.adapter.failures["fetch_order"] = ExchangeError("offline", code="network_error")

        flattened = harness.service.flatten("FLATTEN NOW")

        assert len(flattened.errors) == 1
        assert flattened.errors[0].stage == "poll"
        assert flattened.errors[0].code == "network_error"
        assert len(flattened.closed) == 1
        assert flattened.closed[0].filled_quantity == Decimal("0")
        assert len(harness.risk.positions()) == 1
        assert "cancel_order:ex-poll-fail" in harness.adapter.private_calls
    finally:
        harness.close()


def test_a_flatten_sell_cannot_fill_more_than_the_position() -> None:
    harness, signal, _ = filled_harness()
    try:
        client_id = intent_id_for(f"flatten:{signal.signal_id}:0")
        harness.adapter.queue(
            client_id,
            make_order(
                client_order_id=client_id,
                side="sell",
                status=OrderStatus.CLOSED,
                quantity="2",
                filled_quantity="2",
                average_price="100",
            ),
        )
        flattened = harness.service.flatten("FLATTEN NOW")
        assert flattened.closed == ()
        assert len(flattened.errors) == 1
        error = flattened.errors[0]
        assert error.subject == signal.signal_id
        assert error.stage == "sell"
        assert error.code == "overfilled"
        assert len(harness.risk.positions()) == 1
    finally:
        harness.close()


def test_cancel_refuses_an_unknown_terminal_or_unjournaled_intent() -> None:
    harness, _, intent = filled_harness()
    try:
        with pytest.raises(IntentError, match="unknown intent"):
            harness.service.cancel("nx-missing")
        with pytest.raises(IntentError, match="cannot be canceled"):
            harness.service.cancel(intent.intent_id)

        awaiting = make_intent(signal_id="sig-await", state=IntentState.AWAITING_APPROVAL)
        harness.store.create_intent(awaiting)
        with pytest.raises(IntentError, match="no exchange order"):
            harness.service.cancel(awaiting.intent_id)
    finally:
        harness.close()


def test_cancel_closes_one_open_order() -> None:
    harness = build(config=live_config(order_timeout_ms=3, poll_interval_ms=1))
    try:
        signal = make_candidate()
        intent = harness.service.shadow(signal, now_ms=NOW_MS)
        harness.adapter.queue(
            intent.intent_id,
            make_order(
                client_order_id=intent.intent_id,
                status=OrderStatus.OPEN,
                raw_status="NEW",
            ),
        )
        harness.service.submit(intent.intent_id, "PLACE ORDER", live=True)

        canceled = harness.service.cancel(intent.intent_id)

        assert canceled.state is IntentState.CANCELED
        approval = harness.risk_store.load_approval(signal.signal_id)
        assert approval is not None and approval.consumed_at_ms is not None
    finally:
        harness.close()


def test_service_properties_expose_the_wiring() -> None:
    harness = build(config=live_config())
    try:
        assert harness.service.config is harness.config
        assert harness.service.store is harness.store
        assert harness.service.adapter is harness.adapter
        assert harness.service.risk is harness.risk
    finally:
        harness.close()


def test_a_flatten_order_with_the_wrong_side_is_rejected() -> None:
    harness, signal, _ = filled_harness()
    try:
        client_id = intent_id_for(f"flatten:{signal.signal_id}:0")
        harness.adapter.queue(
            client_id,
            make_order(
                client_order_id=client_id,
                side="buy",
                status=OrderStatus.CLOSED,
                quantity="1",
                filled_quantity="1",
                average_price="100",
                raw_status="FILLED",
            ),
        )
        flattened = harness.service.flatten("FLATTEN NOW")
        assert flattened.closed == ()
        assert len(flattened.errors) == 1
        error = flattened.errors[0]
        assert error.subject == signal.signal_id
        assert error.stage == "sell"
        assert error.code == "wrong_order"
        assert len(harness.risk.positions()) == 1
    finally:
        harness.close()


def _flatten_actions(harness, signal) -> list[object]:
    return [
        event.payload.get("action")
        for event in harness.store.events_for(intent_id_for(signal.signal_id))
        if event.event_type == EventType.FLATTENED
    ]


def test_a_crash_after_journaling_a_sell_before_the_exchange_call_is_retried(
    monkeypatch,
) -> None:
    harness, signal, _ = filled_harness()
    try:

        def crash(*args: object, **kwargs: object) -> object:
            raise RuntimeError("simulated crash before the exchange call")

        with monkeypatch.context() as patch:
            patch.setattr(harness.adapter, "create_market_order", crash)
            with pytest.raises(RuntimeError, match="simulated crash"):
                harness.service.flatten("FLATTEN NOW")

        assert harness.adapter.create_calls[1:] == []
        assert len(harness.risk.positions()) == 1
        assert _flatten_actions(harness, signal) == ["sell"]

        flattened = harness.service.flatten("FLATTEN NOW")

        assert flattened.errors == ()
        assert flattened.skipped == ()
        assert len(flattened.closed) == 1
        assert flattened.closed[0].filled_quantity == Decimal("1")
        assert harness.risk.positions() == ()
        assert harness.adapter.create_calls[-1][3] == intent_id_for(f"flatten:{signal.signal_id}:1")
        assert _flatten_actions(harness, signal) == ["sell", "sell_missing", "sell", "close"]
    finally:
        harness.close()


def test_a_crash_after_the_exchange_fill_before_risk_is_recovered(monkeypatch) -> None:
    harness, signal, _ = filled_harness()
    try:

        def crash(*args: object, **kwargs: object) -> object:
            raise RuntimeError("simulated crash before risk")

        with monkeypatch.context() as patch:
            patch.setattr(harness.risk, "record_fill", crash)
            with pytest.raises(RuntimeError, match="simulated crash"):
                harness.service.flatten("FLATTEN NOW")

        assert len(harness.adapter.create_calls) == 2
        assert len(harness.risk.positions()) == 1

        flattened = harness.service.flatten("FLATTEN NOW")

        assert flattened.errors == ()
        assert len(flattened.closed) == 1
        assert flattened.closed[0].filled_quantity == Decimal("1")
        assert harness.risk.positions() == ()
        assert len(harness.adapter.create_calls) == 2
        events = [
            event
            for event in harness.store.events_for(intent_id_for(signal.signal_id))
            if event.event_type == EventType.FLATTENED
        ]
        assert [event.payload.get("action") for event in events] == ["sell", "close"]
        assert events[-1].payload["recovered"] is True
    finally:
        harness.close()


def test_a_crash_after_the_risk_commit_replays_the_close_idempotently(
    monkeypatch,
) -> None:
    harness, signal, _ = filled_harness()
    try:
        original = harness.risk.record_fill

        def commit_then_crash(*args: object, **kwargs: object) -> object:
            original(*args, **kwargs)  # type: ignore[arg-type]
            raise RuntimeError("simulated crash after the risk commit")

        with monkeypatch.context() as patch:
            patch.setattr(harness.risk, "record_fill", commit_then_crash)
            with pytest.raises(RuntimeError, match="simulated crash"):
                harness.service.flatten("FLATTEN NOW")

        assert harness.risk.positions() == ()

        flattened = harness.service.flatten("FLATTEN NOW")

        assert flattened.errors == ()
        assert len(flattened.closed) == 1
        assert flattened.closed[0].filled_quantity == Decimal("1")
        assert len(harness.adapter.create_calls) == 2
        assert _flatten_actions(harness, signal) == ["sell", "close"]
    finally:
        harness.close()


def test_a_crashed_partial_close_replays_after_the_risk_commit(monkeypatch) -> None:
    harness, signal, _ = filled_harness()
    try:
        client_id = intent_id_for(f"flatten:{signal.signal_id}:0")
        harness.adapter.queue(
            client_id,
            make_order(
                client_order_id=client_id,
                exchange_order_id="ex-partial-commit",
                side="sell",
                status=OrderStatus.CLOSED,
                quantity="1",
                filled_quantity="0.6",
                average_price="100",
                raw_status="FILLED",
            ),
        )
        original = harness.risk.record_fill

        def commit_then_crash(*args: object, **kwargs: object) -> object:
            original(*args, **kwargs)  # type: ignore[arg-type]
            raise RuntimeError("simulated crash after the risk commit")

        with monkeypatch.context() as patch:
            patch.setattr(harness.risk, "record_fill", commit_then_crash)
            with pytest.raises(RuntimeError, match="simulated crash"):
                harness.service.flatten("FLATTEN NOW")

        positions = harness.risk.positions()
        assert len(positions) == 1
        assert positions[0].quantity == Decimal("0.4")

        flattened = harness.service.flatten("FLATTEN NOW")

        assert flattened.errors == ()
        assert [closed.filled_quantity for closed in flattened.closed] == [
            Decimal("0.6"),
            Decimal("0.4"),
        ]
        assert harness.risk.positions() == ()
        assert _flatten_actions(harness, signal) == ["sell", "close", "sell", "close"]
    finally:
        harness.close()


def test_a_crashed_partial_sell_is_closed_and_the_remainder_is_sold(monkeypatch) -> None:
    harness, signal, _ = filled_harness()
    try:
        client_id = intent_id_for(f"flatten:{signal.signal_id}:0")
        harness.adapter.queue(
            client_id,
            make_order(
                client_order_id=client_id,
                exchange_order_id="ex-flat-open",
                side="sell",
                status=OrderStatus.OPEN,
                filled_quantity="0.4",
                average_price="100",
                raw_status="PARTIALLY_FILLED",
            ),
        )

        def crash(*args: object, **kwargs: object) -> object:
            raise RuntimeError("simulated crash while polling")

        with monkeypatch.context() as patch:
            patch.setattr(harness.adapter, "fetch_order", crash)
            with pytest.raises(RuntimeError, match="simulated crash"):
                harness.service.flatten("FLATTEN NOW")

        assert len(harness.risk.positions()) == 1

        flattened = harness.service.flatten("FLATTEN NOW")

        assert flattened.errors == ()
        assert [closed.filled_quantity for closed in flattened.closed] == [
            Decimal("0.4"),
            Decimal("0.6"),
        ]
        assert harness.risk.positions() == ()
        assert [call[3] for call in harness.adapter.create_calls[1:]] == [
            client_id,
            intent_id_for(f"flatten:{signal.signal_id}:1"),
        ]
        events = [
            event
            for event in harness.store.events_for(intent_id_for(signal.signal_id))
            if event.event_type == EventType.FLATTENED
        ]
        assert [event.payload.get("action") for event in events] == [
            "sell",
            "close",
            "sell",
            "close",
        ]
        assert events[1].payload["recovered"] is True
    finally:
        harness.close()


def test_a_failed_recovery_lookup_blocks_a_new_sell_until_the_next_run(
    monkeypatch,
) -> None:
    harness, signal, _ = filled_harness()
    try:

        def crash(*args: object, **kwargs: object) -> object:
            raise RuntimeError("simulated crash before the exchange call")

        with monkeypatch.context() as patch:
            patch.setattr(harness.adapter, "create_market_order", crash)
            with pytest.raises(RuntimeError, match="simulated crash"):
                harness.service.flatten("FLATTEN NOW")

        harness.adapter.failures["fetch_order_by_client_id"] = ExchangeError(
            "exchange unavailable", code="network_error"
        )
        blocked = harness.service.flatten("FLATTEN NOW")

        assert blocked.closed == ()
        assert blocked.skipped == (signal.signal_id,)
        assert blocked.skipped_reasons == ((signal.signal_id, "recovery_failed"),)
        assert len(blocked.errors) == 1
        assert blocked.errors[0].stage == "recover"
        assert blocked.errors[0].code == "network_error"
        assert harness.adapter.create_calls[1:] == []
        assert len(harness.risk.positions()) == 1

        del harness.adapter.failures["fetch_order_by_client_id"]
        retried = harness.service.flatten("FLATTEN NOW")

        assert retried.errors == ()
        assert len(retried.closed) == 1
        assert harness.risk.positions() == ()
    finally:
        harness.close()


def test_a_recovery_cancel_failure_keeps_the_position_and_reports_it(monkeypatch) -> None:
    harness, signal, _ = filled_harness()
    try:
        client_id = intent_id_for(f"flatten:{signal.signal_id}:0")
        harness.adapter.queue(
            client_id,
            make_order(
                client_order_id=client_id,
                exchange_order_id="ex-flat-open",
                side="sell",
                status=OrderStatus.OPEN,
                filled_quantity="0.4",
                average_price="100",
                raw_status="PARTIALLY_FILLED",
            ),
        )

        def crash(*args: object, **kwargs: object) -> object:
            raise RuntimeError("simulated crash while polling")

        with monkeypatch.context() as patch:
            patch.setattr(harness.adapter, "fetch_order", crash)
            with pytest.raises(RuntimeError, match="simulated crash"):
                harness.service.flatten("FLATTEN NOW")

        harness.adapter.failures["cancel_order"] = ExchangeError(
            "cancel refused", code="exchange_rejected"
        )
        blocked = harness.service.flatten("FLATTEN NOW")

        assert [error.stage for error in blocked.errors] == ["cancel", "recover_cancel"]
        assert blocked.skipped_reasons == ((signal.signal_id, "recovery_failed"),)
        assert blocked.closed == ()
        assert len(harness.risk.positions()) == 1
        assert [call[3] for call in harness.adapter.create_calls[1:]] == [client_id]
    finally:
        harness.close()


def test_a_recovered_order_with_the_wrong_side_is_refused(monkeypatch) -> None:
    harness, signal, _ = filled_harness()
    try:
        client_id = intent_id_for(f"flatten:{signal.signal_id}:0")
        harness.adapter.queue(
            client_id,
            make_order(
                client_order_id=client_id,
                exchange_order_id="ex-flat-buy",
                side="buy",
                status=OrderStatus.OPEN,
                filled_quantity="0.4",
                average_price="100",
                raw_status="PARTIALLY_FILLED",
            ),
        )

        def crash(*args: object, **kwargs: object) -> object:
            raise RuntimeError("simulated crash while polling")

        with monkeypatch.context() as patch:
            patch.setattr(harness.adapter, "fetch_order", crash)
            with pytest.raises(RuntimeError, match="simulated crash"):
                harness.service.flatten("FLATTEN NOW")

        blocked = harness.service.flatten("FLATTEN NOW")

        assert len(blocked.errors) == 1
        assert blocked.errors[0].stage == "recover"
        assert blocked.errors[0].code == "wrong_order"
        assert blocked.skipped_reasons == ((signal.signal_id, "recovery_failed"),)
        assert len(harness.risk.positions()) == 1
    finally:
        harness.close()


def test_a_cancel_snapshot_with_a_wrong_identity_is_not_applied() -> None:
    harness = build(config=live_config(order_timeout_ms=3, poll_interval_ms=1))
    try:
        signal = make_candidate()
        intent = harness.service.shadow(signal, now_ms=NOW_MS)
        open_order = make_order(
            client_order_id=intent.intent_id,
            exchange_order_id="ex-open",
            status=OrderStatus.OPEN,
            raw_status="NEW",
        )
        harness.adapter.queue(intent.intent_id, open_order)
        harness.service.submit(intent.intent_id, "PLACE ORDER", live=True)

        def cancel_order(order_id: str, symbol: str):
            return make_order(
                client_order_id="nx-stranger",
                exchange_order_id=order_id,
                symbol=symbol,
                side="buy",
                status=OrderStatus.CANCELED,
                quantity="1",
                raw_status="CANCELED",
            )

        harness.adapter.cancel_order = cancel_order  # type: ignore[method-assign]
        flattened = harness.service.flatten("FLATTEN NOW")

        assert flattened.canceled == ()
        assert len(flattened.errors) == 1
        assert flattened.errors[0].stage == "cancel_apply"
        assert flattened.errors[0].code == "wrong_order"
        stored = harness.store.get_intent(intent.intent_id)
        assert stored is not None and stored.state is IntentState.SUBMITTED
    finally:
        harness.close()


def test_a_poll_snapshot_for_a_different_order_is_not_used() -> None:
    harness, signal, _ = filled_harness()
    try:
        client_id = intent_id_for(f"flatten:{signal.signal_id}:0")
        harness.adapter.queue(
            client_id,
            make_order(
                client_order_id=client_id,
                exchange_order_id="ex-poll-wrong",
                side="sell",
                status=OrderStatus.OPEN,
                raw_status="PARTIALLY_FILLED",
            ),
            make_order(
                client_order_id="nx-stranger",
                exchange_order_id="ex-poll-wrong",
                side="sell",
                status=OrderStatus.CLOSED,
                quantity="1",
                filled_quantity="1",
                average_price="100",
                raw_status="FILLED",
            ),
        )

        flattened = harness.service.flatten("FLATTEN NOW")

        assert flattened.closed == ()
        assert len(flattened.errors) == 1
        assert flattened.errors[0].stage == "poll"
        assert flattened.errors[0].code == "wrong_order"
        assert len(harness.risk.positions()) == 1
        assert "cancel_order:ex-poll-wrong" not in harness.adapter.private_calls
    finally:
        harness.close()


def test_a_flatten_order_with_the_wrong_quantity_is_rejected() -> None:
    harness, signal, _ = filled_harness()
    try:
        client_id = intent_id_for(f"flatten:{signal.signal_id}:0")
        harness.adapter.queue(
            client_id,
            make_order(
                client_order_id=client_id,
                exchange_order_id="ex-wrong-qty",
                side="sell",
                status=OrderStatus.CLOSED,
                quantity="2",
                filled_quantity="0.5",
                average_price="100",
                raw_status="FILLED",
            ),
        )

        flattened = harness.service.flatten("FLATTEN NOW")

        assert flattened.closed == ()
        assert len(flattened.errors) == 1
        assert flattened.errors[0].stage == "sell"
        assert flattened.errors[0].code == "wrong_order"
        assert len(harness.risk.positions()) == 1
    finally:
        harness.close()


def test_a_recovered_order_with_the_wrong_quantity_is_refused_without_canceling(
    monkeypatch,
) -> None:
    harness, signal, _ = filled_harness()
    try:
        client_id = intent_id_for(f"flatten:{signal.signal_id}:0")

        def crash(*args: object, **kwargs: object) -> object:
            raise RuntimeError("simulated crash before the exchange call")

        with monkeypatch.context() as patch:
            patch.setattr(harness.adapter, "create_market_order", crash)
            with pytest.raises(RuntimeError, match="simulated crash"):
                harness.service.flatten("FLATTEN NOW")

        wrong = make_order(
            client_order_id=client_id,
            exchange_order_id="ex-recovered-wrong-qty",
            side="sell",
            status=OrderStatus.OPEN,
            quantity="2",
            filled_quantity="0.5",
            average_price="100",
            raw_status="PARTIALLY_FILLED",
        )
        harness.adapter.orders[client_id] = wrong
        harness.adapter.by_exchange_id[wrong.exchange_order_id] = wrong
        harness.adapter.open_orders = lambda symbol=None: []  # type: ignore[method-assign]

        blocked = harness.service.flatten("FLATTEN NOW")

        assert blocked.closed == ()
        assert len(blocked.errors) == 1
        assert blocked.errors[0].stage == "recover"
        assert blocked.errors[0].code == "wrong_order"
        assert blocked.skipped_reasons == ((signal.signal_id, "recovery_failed"),)
        assert "cancel_order:ex-recovered-wrong-qty" not in harness.adapter.private_calls
        assert len(harness.risk.positions()) == 1
    finally:
        harness.close()


def test_a_recovery_cancel_snapshot_for_another_order_is_refused(monkeypatch) -> None:
    harness, signal, _ = filled_harness()
    try:
        client_id = intent_id_for(f"flatten:{signal.signal_id}:0")
        open_order = make_order(
            client_order_id=client_id,
            exchange_order_id="ex-recover-cancel",
            side="sell",
            status=OrderStatus.OPEN,
            filled_quantity="0.4",
            average_price="100",
            raw_status="PARTIALLY_FILLED",
        )
        harness.adapter.queue(client_id, open_order)

        def crash(*args: object, **kwargs: object) -> object:
            raise RuntimeError("simulated crash while polling")

        with monkeypatch.context() as patch:
            patch.setattr(harness.adapter, "fetch_order", crash)
            with pytest.raises(RuntimeError, match="simulated crash"):
                harness.service.flatten("FLATTEN NOW")

        def cancel_order(order_id: str, symbol: str):
            return make_order(
                client_order_id=client_id,
                exchange_order_id="ex-other",
                symbol=symbol,
                side="sell",
                status=OrderStatus.CANCELED,
                quantity="1",
                filled_quantity="0.4",
                average_price="100",
                raw_status="CANCELED",
            )

        harness.adapter.cancel_order = cancel_order  # type: ignore[method-assign]
        harness.adapter.open_orders = lambda symbol=None: []  # type: ignore[method-assign]
        blocked = harness.service.flatten("FLATTEN NOW")

        assert blocked.closed == ()
        assert len(blocked.errors) == 1
        assert blocked.errors[0].stage == "recover_cancel"
        assert blocked.errors[0].code == "wrong_order"
        assert blocked.skipped_reasons == ((signal.signal_id, "recovery_failed"),)
        assert len(harness.risk.positions()) == 1
    finally:
        harness.close()


def test_cancel_fails_when_the_exchange_still_reports_the_order_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = build(config=live_config(order_timeout_ms=3, poll_interval_ms=1))
    try:
        signal = make_candidate()
        intent = harness.service.shadow(signal, now_ms=NOW_MS)
        harness.adapter.queue(
            intent.intent_id,
            make_order(
                client_order_id=intent.intent_id,
                status=OrderStatus.OPEN,
                raw_status="NEW",
            ),
        )
        harness.service.submit(intent.intent_id, "PLACE ORDER", live=True)

        def still_open(order_id: str, symbol: str) -> ExchangeOrder:
            return make_order(
                client_order_id=intent.intent_id,
                exchange_order_id=order_id,
                symbol=symbol,
                status=OrderStatus.OPEN,
                raw_status="NEW",
            )

        monkeypatch.setattr(harness.adapter, "cancel_order", still_open)
        with pytest.raises(ExchangeError, match="still") as caught:
            harness.service.cancel(intent.intent_id)

        assert caught.value.code == "still_open"
        stored = harness.store.get_intent(intent.intent_id)
        assert stored is not None
        assert stored.state is IntentState.SUBMITTED
    finally:
        harness.close()
