from __future__ import annotations

import subprocess
import sys
from decimal import Decimal

import ccxt
import pytest

from nomicronix.execution.adapter import (
    CcxtAdapter,
    _redact,
    build_adapter,
    credentials_from_env,
    make_adapter,
    masked_key,
)
from nomicronix.execution.config import ExecutionConfig
from nomicronix.execution.models import (
    CredentialError,
    ExchangeError,
    OrderStatus,
    SymbolFilters,
    utc_now_ms,
)
from tests.execution.fakes import NOW_MS, FakeAdapter, make_order


class FakeClient:
    """The subset of the ccxt interface the adapter is allowed to use."""

    def __init__(self) -> None:
        self.orders: dict[str, dict[str, object]] = {}
        self.calls: list[tuple[object, ...]] = []
        self.raise_on: dict[str, Exception] = {}
        self.permissions_supported = True
        self.permissions: set[str] = {"spot", "withdraw"}
        self.account_restrictions: dict[str, object] | None = None
        self.options: dict[str, object] = {"defaultType": "spot"}
        self.time_ms: int | None = NOW_MS
        self.markets: dict[str, dict[str, object]] = {
            "BTC/USDT": {
                "symbol": "BTC/USDT",
                "info": {
                    "filters": [
                        {
                            "filterType": "LOT_SIZE",
                            "minQty": "0.00001",
                            "maxQty": "9000",
                            "stepSize": "0.00001",
                        },
                        {
                            "filterType": "MARKET_LOT_SIZE",
                            "minQty": "0",
                            "maxQty": "120",
                            "stepSize": "0",
                        },
                        {
                            "filterType": "PRICE_FILTER",
                            "minPrice": "0.01",
                            "maxPrice": "1000000",
                            "tickSize": "0.01",
                        },
                        {
                            "filterType": "NOTIONAL",
                            "minNotional": "10",
                            "applyMinToMarket": True,
                        },
                    ]
                },
            }
        }
        self.balance = {
            "BTC": {"free": 0.5, "used": 0.0, "total": 0.5},
            "USDT": {"free": 400.0, "used": 0.0, "total": 400.0},
        }

    def _raise(self, name: str) -> None:
        failure = self.raise_on.get(name)
        if failure is not None:
            raise failure

    def fetch_ticker(self, symbol: str) -> dict[str, object]:
        self._raise("fetch_ticker")
        self.calls.append(("fetch_ticker", symbol))
        return {
            "symbol": symbol,
            "bid": 100.1,
            "ask": 100.2,
            "last": 100.15,
            "timestamp": NOW_MS,
        }

    def create_order(
        self,
        symbol: str,
        type: str,
        side: str,
        amount: str,
        price: float | None = None,
        params: dict[str, str] | None = None,
    ) -> dict[str, object]:
        self._raise("create_order")
        self.calls.append(("create_order", symbol, type, side, amount, params))
        client_id = (params or {}).get("newClientOrderId", "")
        order: dict[str, object] = {
            "id": "ex-1",
            "clientOrderId": client_id,
            "symbol": symbol,
            "side": side,
            "status": "closed",
            "amount": amount,
            "filled": amount,
            "average": 100.2,
            "fee": {"cost": 0.1, "currency": "USDT"},
            "timestamp": NOW_MS,
            "info": {"status": "FILLED"},
        }
        self.orders["ex-1"] = order
        return order

    def fetch_order(
        self,
        order_id: str | None,
        symbol: str,
        params: dict[str, str] | None = None,
    ) -> dict[str, object]:
        self._raise("fetch_order")
        self.calls.append(("fetch_order", order_id, symbol, params))
        if order_id is None:
            client_id = (params or {}).get("origClientOrderId")
            for order in self.orders.values():
                if order.get("clientOrderId") == client_id and order.get("symbol") == symbol:
                    return order
            raise ccxt.OrderNotFound("order does not exist")
        if order_id not in self.orders:
            raise ccxt.OrderNotFound("order does not exist")
        return self.orders[order_id]

    def cancel_order(self, order_id: str, symbol: str) -> dict[str, object]:
        self._raise("cancel_order")
        self.calls.append(("cancel_order", order_id, symbol))
        order = dict(self.orders[order_id])
        order["status"] = "canceled"
        self.orders[order_id] = order
        return order

    def fetch_open_orders(self, symbol: str | None = None) -> list[dict[str, object]]:
        self._raise("fetch_open_orders")
        self.calls.append(("fetch_open_orders", symbol))
        return [
            order
            for order in self.orders.values()
            if order["status"] == "open" and (symbol is None or order["symbol"] == symbol)
        ]

    def fetch_balance(self) -> dict[str, object]:
        self._raise("fetch_balance")
        self.calls.append(("fetch_balance",))
        return {
            "total": {asset: values["total"] for asset, values in self.balance.items()},
            "free": {asset: values["free"] for asset, values in self.balance.items()},
            "used": {asset: values["used"] for asset, values in self.balance.items()},
        }

    def fetch_permissions(self) -> dict[str, object]:
        if not self.permissions_supported:
            raise ccxt.NotSupported("permissions are not exposed")
        self._raise("fetch_permissions")
        return {"permissions": sorted(self.permissions)}

    def sapi_get_account_apirestrictions(self) -> dict[str, object]:
        self._raise("account_restrictions")
        if self.account_restrictions is None:
            raise ccxt.NotSupported("account restrictions are not exposed")
        return {"info": dict(self.account_restrictions)}

    def fetch_time(self) -> int:
        self._raise("fetch_time")
        if self.time_ms is None:
            raise ccxt.NotSupported("time is not exposed")
        return self.time_ms

    def load_markets(self) -> dict[str, dict[str, object]]:
        self._raise("load_markets")
        self.calls.append(("load_markets",))
        return self.markets


def adapter(client: FakeClient | None = None) -> CcxtAdapter:
    return CcxtAdapter("binance", client=client or FakeClient())


def test_the_fake_satisfies_the_protocol() -> None:
    from nomicronix.execution.adapter import ExchangeAdapter

    assert isinstance(FakeAdapter(), ExchangeAdapter)


def test_domain_import_does_not_load_ccxt() -> None:
    code = (
        "import sys; "
        "import nomicronix.execution.models, nomicronix.execution.store, "
        "nomicronix.execution.config, nomicronix.execution.service, "
        "nomicronix.execution.shadow, nomicronix.execution.submit, "
        "nomicronix.execution.fills, nomicronix.execution.reconcile, "
        "nomicronix.execution.flatten; "
        "assert 'ccxt' not in sys.modules, 'domain imported ccxt'"
    )
    subprocess.run([sys.executable, "-c", code], check=True)


def test_market_type_is_spot() -> None:
    assert adapter().market_type() == "spot"


def test_ticker_is_converted_to_decimal() -> None:
    ticker = adapter().fetch_ticker("BTC/USDT")
    assert ticker.symbol == "BTC/USDT"
    assert ticker.bid == Decimal("100.1")
    assert ticker.ask == Decimal("100.2")
    assert ticker.last == Decimal("100.15")
    assert ticker.at_ms == NOW_MS


def test_symbol_filters_are_read_from_exchange_info() -> None:
    filters = adapter().fetch_symbol_filters("BTC/USDT")
    assert filters == SymbolFilters(
        symbol="BTC/USDT",
        quantity_step=Decimal("0.00001"),
        min_quantity=Decimal("0.00001"),
        max_quantity=Decimal("120"),
        min_notional=Decimal("10"),
        price_step=Decimal("0.01"),
        min_price=Decimal("0.01"),
        max_price=Decimal("1000000"),
    )


def test_a_positive_market_lot_step_takes_precedence() -> None:
    client = FakeClient()
    client.markets["BTC/USDT"] = {
        "info": {
            "filters": [
                {
                    "filterType": "LOT_SIZE",
                    "minQty": "0.001",
                    "maxQty": "9000",
                    "stepSize": "0.001",
                },
                {
                    "filterType": "MARKET_LOT_SIZE",
                    "minQty": "0.005",
                    "maxQty": "500",
                    "stepSize": "0.005",
                },
            ]
        }
    }
    filters = adapter(client).fetch_symbol_filters("BTC/USDT")
    assert filters.quantity_step == Decimal("0.005")
    assert filters.min_quantity == Decimal("0.005")
    assert filters.max_quantity == Decimal("500")
    assert filters.min_notional == Decimal("0")


def test_symbol_filters_fail_closed_when_missing_or_malformed() -> None:
    missing_market = FakeClient()
    missing_market.markets = {}
    with pytest.raises(ExchangeError) as caught:
        adapter(missing_market).fetch_symbol_filters("BTC/USDT")
    assert caught.value.code == "unknown_symbol"

    missing_filters = FakeClient()
    missing_filters.markets["BTC/USDT"] = {"info": {"filters": []}}
    with pytest.raises(ExchangeError) as caught:
        adapter(missing_filters).fetch_symbol_filters("BTC/USDT")
    assert caught.value.code == "bad_market_filters"

    bad_decimal = FakeClient()
    bad_decimal.markets["BTC/USDT"] = {
        "info": {
            "filters": [
                {"filterType": "LOT_SIZE", "stepSize": "not-a-number"},
            ]
        }
    }
    with pytest.raises(ExchangeError) as caught:
        adapter(bad_decimal).fetch_symbol_filters("BTC/USDT")
    assert caught.value.code == "bad_market_filters"

    contradictory = FakeClient()
    contradictory.markets["BTC/USDT"] = {
        "info": {
            "filters": [
                {"filterType": "LOT_SIZE", "minQty": "5", "maxQty": "1", "stepSize": "1"},
            ]
        }
    }
    with pytest.raises(ExchangeError) as caught:
        adapter(contradictory).fetch_symbol_filters("BTC/USDT")
    assert caught.value.code == "bad_market_filters"


def test_symbol_filter_load_errors_are_mapped() -> None:
    client = FakeClient()
    client.raise_on["load_markets"] = ccxt.NetworkError("offline")
    with pytest.raises(ExchangeError) as caught:
        adapter(client).fetch_symbol_filters("BTC/USDT")
    assert caught.value.code == "network_error"


def test_fake_adapter_reports_default_filters_and_records_the_call() -> None:
    fake = FakeAdapter()
    filters = fake.fetch_symbol_filters("BTC/USDT")
    assert filters.quantity_step == Decimal("0.00001")
    assert fake.public_calls == ["fetch_symbol_filters:BTC/USDT"]


def test_create_market_order_uses_the_client_order_id() -> None:
    client = FakeClient()
    order = adapter(client).create_market_order("BTC/USDT", "buy", Decimal("0.5"), "nx-sig-1")

    assert client.calls[0] == (
        "create_order",
        "BTC/USDT",
        "market",
        "buy",
        "0.5",
        {"newClientOrderId": "nx-sig-1"},
    )
    assert order.client_order_id == "nx-sig-1"
    assert order.exchange_order_id == "ex-1"
    assert order.status is OrderStatus.CLOSED
    assert order.filled_quantity == Decimal("0.5")
    assert order.average_price == Decimal("100.2")
    assert order.fee == Decimal("0.1")
    assert order.raw_status == "FILLED"


@pytest.mark.parametrize(
    ("quantity", "expected"),
    [
        ("0.1234567890123456789012345678", "0.1234567890123456789012345678"),
        ("0.00000001", "0.00000001"),
        ("1E-18", "0.000000000000000001"),
    ],
)
def test_create_market_order_passes_the_exact_decimal_amount(quantity: str, expected: str) -> None:
    client = FakeClient()
    order = adapter(client).create_market_order("BTC/USDT", "buy", Decimal(quantity), "nx-sig-1")

    amount = client.calls[0][4]
    assert isinstance(amount, str)
    assert amount == expected
    assert Decimal(amount) == Decimal(quantity)
    assert order.quantity == Decimal(quantity)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("open", OrderStatus.OPEN),
        ("closed", OrderStatus.CLOSED),
        ("canceled", OrderStatus.CANCELED),
        ("cancelled", OrderStatus.CANCELED),
        ("rejected", OrderStatus.REJECTED),
        ("expired", OrderStatus.EXPIRED),
    ],
)
def test_every_terminal_status_maps(raw: str, expected: OrderStatus) -> None:
    client = FakeClient()
    client.orders["ex-1"] = {
        "id": "ex-1",
        "clientOrderId": "nx-sig-1",
        "symbol": "BTC/USDT",
        "side": "buy",
        "status": raw,
        "amount": 1.0,
        "filled": 0.0,
        "average": None,
        "fee": None,
        "timestamp": NOW_MS,
        "info": {"status": raw.upper()},
    }
    assert adapter(client).fetch_order("ex-1", "BTC/USDT").status is expected


def test_an_unknown_status_fails_closed() -> None:
    client = FakeClient()
    client.orders["ex-1"] = {
        "id": "ex-1",
        "clientOrderId": "nx-sig-1",
        "symbol": "BTC/USDT",
        "side": "buy",
        "status": "teleported",
        "amount": 1.0,
        "filled": 0.0,
        "average": None,
        "fee": None,
        "timestamp": NOW_MS,
        "info": {},
    }
    with pytest.raises(ExchangeError) as caught:
        adapter(client).fetch_order("ex-1", "BTC/USDT")
    assert caught.value.code == "unknown_order_status"


def test_fetch_order_by_client_id_queries_orig_client_order_id() -> None:
    client = FakeClient()
    client.orders["ex-1"] = raw_order(clientOrderId="nx-sig-1")

    order = adapter(client).fetch_order_by_client_id("BTC/USDT", "nx-sig-1")

    assert order.exchange_order_id == "ex-1"
    assert order.client_order_id == "nx-sig-1"
    assert client.calls[-1] == (
        "fetch_order",
        None,
        "BTC/USDT",
        {"origClientOrderId": "nx-sig-1"},
    )


def test_unknown_orders_map_to_a_stable_code() -> None:
    client = FakeClient()
    with pytest.raises(ExchangeError) as caught:
        adapter(client).fetch_order_by_client_id("BTC/USDT", "nx-missing")
    assert caught.value.code == "unknown_order"

    with pytest.raises(ExchangeError) as caught:
        adapter(client).fetch_order("ex-missing", "BTC/USDT")
    assert caught.value.code == "unknown_order"


def test_network_errors_map_to_a_stable_code() -> None:
    client = FakeClient()
    client.raise_on["fetch_ticker"] = ccxt.NetworkError("socket closed")
    with pytest.raises(ExchangeError) as caught:
        adapter(client).fetch_ticker("BTC/USDT")
    assert caught.value.code == "network_error"
    assert caught.value.exit_code == 3


def test_rate_limits_map_to_a_stable_code() -> None:
    client = FakeClient()
    client.raise_on["create_order"] = ccxt.RateLimitExceeded("slow down")
    with pytest.raises(ExchangeError) as caught:
        adapter(client).create_market_order("BTC/USDT", "buy", Decimal("1"), "nx-1")
    assert caught.value.code == "rate_limit"


def test_exchange_errors_are_redacted() -> None:
    client = FakeClient()
    client.raise_on["create_order"] = ccxt.AuthenticationError(
        "bad request https://api.binance.com/order?api_key=SECRETKEY&signature=SIGNED"
    )
    with pytest.raises(ExchangeError) as caught:
        adapter(client).create_market_order("BTC/USDT", "buy", Decimal("1"), "nx-1")
    message = str(caught.value)
    assert caught.value.code == "authentication_error"
    assert "SECRETKEY" not in message
    assert "SIGNED" not in message
    assert "***" in message


@pytest.mark.parametrize(
    "message,secret",
    [
        ("apiKey=SECRET", "SECRET"),
        ("apiSecret=SECRET", "SECRET"),
        ('{"apiKey": "SECRET"}', "SECRET"),
        ("signature: SECRET", "SECRET"),
        ("token=SECRET&x=1", "SECRET"),
    ],
)
def test_credential_shapes_are_redacted(message: str, secret: str) -> None:
    redacted = _redact(message)
    assert secret not in redacted
    assert "***" in redacted


def test_open_orders_and_cancel() -> None:
    client = FakeClient()
    client.orders["ex-1"] = {
        "id": "ex-1",
        "clientOrderId": "nx-sig-1",
        "symbol": "BTC/USDT",
        "side": "buy",
        "status": "open",
        "amount": 1.0,
        "filled": 0.0,
        "average": None,
        "fee": None,
        "timestamp": NOW_MS,
        "info": {"status": "NEW"},
    }
    exchange = adapter(client)
    assert [order.exchange_order_id for order in exchange.open_orders()] == ["ex-1"]
    canceled = exchange.cancel_order("ex-1", "BTC/USDT")
    assert canceled.status is OrderStatus.CANCELED


def test_balances_are_decimal() -> None:
    balances = adapter().balances()
    assert balances["BTC"] == Decimal("0.5")
    assert balances["USDT"] == Decimal("400.0")


def test_permissions_are_lowercased_and_optional() -> None:
    assert adapter().fetch_permissions() == {"spot", "withdraw"}
    client = FakeClient()
    client.permissions_supported = False
    assert adapter(client).fetch_permissions() == set()


def test_fake_adapter_submit_is_idempotent() -> None:
    fake = FakeAdapter()
    first = fake.create_market_order("BTC/USDT", "buy", Decimal("1"), "nx-sig-1")
    second = fake.create_market_order("BTC/USDT", "buy", Decimal("1"), "nx-sig-1")
    assert first == second
    assert len(fake.create_calls) == 2
    assert len(fake.orders) == 1


def test_fake_adapter_can_script_every_terminal_status() -> None:
    fake = FakeAdapter()
    fake.set_ticker("BTC/USDT")
    queued = make_order(
        status=OrderStatus.CANCELED,
        filled_quantity="0.4",
        average_price="100",
        raw_status="canceled",
    )
    fake.queue("nx-sig-1", queued)
    created = fake.create_market_order("BTC/USDT", "buy", Decimal("1"), "nx-sig-1")
    assert created.status is OrderStatus.CANCELED
    assert created.filled_quantity == Decimal("0.4")


def raw_order(**overrides: object) -> dict[str, object]:
    order: dict[str, object] = {
        "id": "ex-1",
        "clientOrderId": "nx-sig-1",
        "symbol": "BTC/USDT",
        "side": "buy",
        "status": "open",
        "amount": 1.0,
        "filled": 0.0,
        "average": None,
        "fee": None,
        "timestamp": NOW_MS,
        "info": {"status": "NEW"},
    }
    order.update(overrides)
    return order


def test_market_type_falls_back_to_spot_without_options() -> None:
    class Bare:
        def fetch_ticker(self, symbol: str) -> dict[str, object]:
            return {}

    assert CcxtAdapter("binance", client=Bare()).market_type() == "spot"


def test_a_ticker_missing_a_side_fails_closed() -> None:
    client = FakeClient()
    client.fetch_ticker = lambda symbol: {"bid": 1, "ask": 2, "last": None}  # type: ignore[method-assign]
    with pytest.raises(ExchangeError) as caught:
        adapter(client).fetch_ticker("BTC/USDT")
    assert caught.value.code == "bad_ticker"


def test_a_non_positive_ticker_fails_closed() -> None:
    client = FakeClient()
    client.fetch_ticker = lambda symbol: {"bid": 0, "ask": 2, "last": 1}  # type: ignore[method-assign]
    with pytest.raises(ExchangeError) as caught:
        adapter(client).fetch_ticker("BTC/USDT")
    assert caught.value.code == "bad_ticker"


def test_ticker_uses_the_local_clock_when_timestamp_is_absent() -> None:
    client = FakeClient()

    def ticker(symbol: str) -> dict[str, object]:
        return {"symbol": symbol, "bid": 1, "ask": 2, "last": 1.5}

    client.fetch_ticker = ticker  # type: ignore[method-assign]
    assert adapter(client).fetch_ticker("BTC/USDT").at_ms > 0


def test_ticker_uses_the_requested_symbol_when_exchange_omits_it() -> None:
    client = FakeClient()

    def ticker(symbol: str) -> dict[str, object]:
        return {"bid": 1, "ask": 2, "last": 1.5, "timestamp": NOW_MS}

    client.fetch_ticker = ticker  # type: ignore[method-assign]
    assert adapter(client).fetch_ticker("BTC/USDT").symbol == "BTC/USDT"


@pytest.mark.parametrize("symbol", ["ETH/USDT", "", 123, True])
def test_a_ticker_with_a_mismatched_or_malformed_symbol_fails_closed(symbol: object) -> None:
    client = FakeClient()
    client.fetch_ticker = lambda requested: {  # type: ignore[method-assign]
        "symbol": symbol,
        "bid": 1,
        "ask": 2,
        "last": 1,
        "timestamp": NOW_MS,
    }
    with pytest.raises(ExchangeError) as caught:
        adapter(client).fetch_ticker("BTC/USDT")
    assert caught.value.code == "bad_ticker"


def test_permissions_return_an_empty_set_when_absent_or_malformed() -> None:
    client = FakeClient()
    client.fetch_permissions = None  # type: ignore[assignment]
    assert adapter(client).fetch_permissions() == set()

    malformed = FakeClient()
    malformed.fetch_permissions = lambda: {"permissions": "spot"}  # type: ignore[method-assign]
    assert adapter(malformed).fetch_permissions() == set()

    coerced = FakeClient()
    coerced.fetch_permissions = lambda: {"permissions": ["spot", 123]}  # type: ignore[method-assign]
    assert adapter(coerced).fetch_permissions() == set()


def test_permission_probe_errors_fail_closed() -> None:
    client = FakeClient()
    client.raise_on["fetch_permissions"] = ccxt.NetworkError("offline")
    with pytest.raises(ExchangeError) as caught:
        adapter(client).fetch_permissions()
    assert caught.value.code == "network_error"


def test_binance_dashboard_restrictions_verify_a_trade_only_key() -> None:
    client = FakeClient()
    client.fetch_permissions = None  # type: ignore[assignment]
    client.account_restrictions = {
        "ipRestrict": True,
        "enableReading": True,
        "enableSpotAndMarginTrading": True,
        "enableWithdrawals": False,
    }

    assert adapter(client).fetch_permissions() == {"read", "spot-and-margin"}


def test_a_withdrawal_switch_in_the_dashboard_restrictions_blocks() -> None:
    client = FakeClient()
    client.fetch_permissions = None  # type: ignore[assignment]
    client.account_restrictions = {"enableReading": True, "enableWithdrawals": True}

    assert "withdraw" in adapter(client).fetch_permissions()


def test_dashboard_restriction_strings_are_interpreted() -> None:
    client = FakeClient()
    client.fetch_permissions = None  # type: ignore[assignment]
    client.account_restrictions = {
        "enableReading": "true",
        "enableWithdrawals": "true",
        "enableSpotAndMarginTrading": "false",
        "enableMargin": "TRUE",
    }

    permissions = adapter(client).fetch_permissions()
    assert permissions == {"withdraw", "read", "margin"}


def test_a_restrictions_probe_error_is_not_reported_as_unverifiable() -> None:
    client = FakeClient()
    client.fetch_permissions = None  # type: ignore[assignment]
    client.raise_on["account_restrictions"] = ccxt.NetworkError("offline")

    with pytest.raises(ExchangeError) as caught:
        adapter(client).fetch_permissions()
    assert caught.value.code == "network_error"


def test_ip_restriction_is_read_from_dashboard_restrictions() -> None:
    for raw, expected in ((True, True), (False, False), ("true", True), ("false", False)):
        client = FakeClient()
        client.account_restrictions = {"ipRestrict": raw}
        assert adapter(client).fetch_ip_restriction() is expected

    missing = FakeClient()
    missing.account_restrictions = {"enableReading": True}
    assert adapter(missing).fetch_ip_restriction() is None

    malformed = FakeClient()
    malformed.account_restrictions = {"ipRestrict": "sometimes"}
    assert adapter(malformed).fetch_ip_restriction() is None

    client = FakeClient()
    assert adapter(client).fetch_ip_restriction() is None

    class NoRestrictions:
        pass

    assert CcxtAdapter("binance", client=NoRestrictions()).fetch_ip_restriction() is None


def test_ip_restriction_probe_errors_fail_closed() -> None:
    client = FakeClient()
    client.raise_on["account_restrictions"] = ccxt.NetworkError("offline")
    with pytest.raises(ExchangeError) as caught:
        adapter(client).fetch_ip_restriction()
    assert caught.value.code == "network_error"


def test_every_adapter_operation_maps_network_errors() -> None:
    client = FakeClient()
    client.raise_on.update(
        {
            "fetch_order": ccxt.NetworkError("offline"),
            "cancel_order": ccxt.NetworkError("offline"),
            "fetch_open_orders": ccxt.NetworkError("offline"),
            "fetch_balance": ccxt.NetworkError("offline"),
        }
    )
    exchange = adapter(client)
    for call in (
        lambda: exchange.fetch_order("ex-1", "BTC/USDT"),
        lambda: exchange.fetch_order_by_client_id("BTC/USDT", "nx-sig-1"),
        lambda: exchange.cancel_order("ex-1", "BTC/USDT"),
        lambda: exchange.open_orders(),
        lambda: exchange.balances(),
    ):
        with pytest.raises(ExchangeError) as caught:
            call()
        assert caught.value.code == "network_error"


def test_authentication_and_permission_errors_get_their_own_codes() -> None:
    client = FakeClient()
    client.raise_on["fetch_balance"] = ccxt.AuthenticationError("requires secret credential")
    with pytest.raises(ExchangeError) as caught:
        adapter(client).balances()
    assert caught.value.code == "authentication_error"

    denied = FakeClient()
    denied.raise_on["fetch_open_orders"] = ccxt.PermissionDenied("IP not whitelisted")
    with pytest.raises(ExchangeError) as caught:
        adapter(denied).open_orders()
    assert caught.value.code == "permission_denied"


def test_an_order_without_amount_uses_the_filled_quantity() -> None:
    client = FakeClient()
    client.orders["ex-1"] = raw_order(amount=None, filled=1.0, average=100.0, status="closed")
    order = adapter(client).fetch_order("ex-1", "BTC/USDT")
    assert order.quantity == Decimal("1.0")


def test_an_order_without_quantity_fails_closed() -> None:
    client = FakeClient()
    client.orders["ex-1"] = raw_order(amount=None, filled=0.0)
    with pytest.raises(ExchangeError) as caught:
        adapter(client).fetch_order("ex-1", "BTC/USDT")
    assert caught.value.code == "bad_order"


def test_an_order_filled_beyond_its_amount_fails_closed() -> None:
    client = FakeClient()
    client.orders["ex-1"] = raw_order(amount=1.0, filled=2.0, average=100.0)
    with pytest.raises(ExchangeError) as caught:
        adapter(client).fetch_order("ex-1", "BTC/USDT")
    assert caught.value.code == "bad_order"


def test_average_is_derived_from_cost_when_missing() -> None:
    client = FakeClient()
    client.orders["ex-1"] = raw_order(
        filled=2.0, amount=2.0, average=None, price=None, cost=200.0, status="closed"
    )
    order = adapter(client).fetch_order("ex-1", "BTC/USDT")
    assert order.average_price == Decimal("100")


def test_a_fill_without_any_price_fails_closed() -> None:
    client = FakeClient()
    client.orders["ex-1"] = raw_order(
        filled=1.0, amount=1.0, average=None, price=None, cost=None, status="closed"
    )
    with pytest.raises(ExchangeError) as caught:
        adapter(client).fetch_order("ex-1", "BTC/USDT")
    assert caught.value.code == "unknown_order_fill"


def test_fee_lists_are_summed() -> None:
    client = FakeClient()
    client.orders["ex-1"] = raw_order(
        filled=1.0,
        amount=1.0,
        average=100.0,
        status="closed",
        fee=[{"cost": 0.1}, {"cost": 0.2}, {"currency": "USDT"}, "junk"],
    )
    order = adapter(client).fetch_order("ex-1", "BTC/USDT")
    assert order.fee == Decimal("0.3")
    assert order.fee_currency == "USDT"


def test_fee_falls_back_to_the_fees_array_when_fee_is_missing() -> None:
    client = FakeClient()
    client.orders["ex-1"] = raw_order(
        filled=1.0,
        amount=1.0,
        average=100.0,
        status="closed",
        fee=None,
        fees=[{"cost": 0.1, "currency": "USDT"}, {"cost": 0.2, "currency": "USDT"}],
    )
    order = adapter(client).fetch_order("ex-1", "BTC/USDT")
    assert order.fee == Decimal("0.3")
    assert order.fee_currency == "USDT"


def test_mixed_fee_currencies_in_the_fees_array_fail_closed() -> None:
    client = FakeClient()
    client.orders["ex-1"] = raw_order(
        filled=1.0,
        amount=1.0,
        average=100.0,
        status="closed",
        fee=None,
        fees=[
            {"cost": 0.1, "currency": "USDT"},
            {"cost": 0.01, "currency": "BTC"},
        ],
    )
    with pytest.raises(ExchangeError) as caught:
        adapter(client).fetch_order("ex-1", "BTC/USDT")
    assert caught.value.code == "unsupported_fee_currency"


def test_a_base_asset_fee_currency_is_parsed() -> None:
    client = FakeClient()
    client.orders["ex-1"] = raw_order(
        filled=1.0,
        amount=1.0,
        average=100.0,
        status="closed",
        fee={"cost": 0.01, "currency": "btc"},
    )
    order = adapter(client).fetch_order("ex-1", "BTC/USDT")
    assert order.fee == Decimal("0.01")
    assert order.fee_currency == "BTC"


def test_mixed_fee_currencies_fail_closed() -> None:
    client = FakeClient()
    client.orders["ex-1"] = raw_order(
        filled=1.0,
        amount=1.0,
        average=100.0,
        status="closed",
        fee=[
            {"cost": 0.1, "currency": "USDT"},
            {"cost": 0.01, "currency": "BTC"},
        ],
    )
    with pytest.raises(ExchangeError) as caught:
        adapter(client).fetch_order("ex-1", "BTC/USDT")
    assert caught.value.code == "unsupported_fee_currency"


def test_an_order_without_an_exchange_id_fails_closed() -> None:
    client = FakeClient()
    client.orders["ex-1"] = raw_order(id=None)
    with pytest.raises(ExchangeError) as caught:
        adapter(client).fetch_order("ex-1", "BTC/USDT")
    assert caught.value.code == "bad_order"


def test_an_order_without_any_client_id_fails_closed() -> None:
    client = FakeClient()
    client.orders["ex-1"] = raw_order(clientOrderId=None, info={})
    with pytest.raises(ExchangeError) as caught:
        adapter(client).fetch_order("ex-1", "BTC/USDT")
    assert caught.value.code == "bad_order"


def test_client_id_can_come_from_info_and_timestamp_from_the_last_trade() -> None:
    client = FakeClient()
    client.orders["ex-1"] = raw_order(
        clientOrderId=None,
        timestamp=None,
        lastTradeTimestamp=NOW_MS + 5,
        info={"status": "NEW", "clientOrderId": "nx-from-info"},
    )
    order = adapter(client).fetch_order("ex-1", "BTC/USDT")
    assert order.client_order_id == "nx-from-info"
    assert order.updated_at_ms == NOW_MS + 5
    assert order.raw_status == "NEW"


def test_balances_require_a_total_map_and_skip_nulls() -> None:
    client = FakeClient()
    client.fetch_balance = lambda: {}  # type: ignore[method-assign]
    with pytest.raises(ExchangeError) as caught:
        adapter(client).balances()
    assert caught.value.code == "bad_balance"

    client.fetch_balance = lambda: {"total": {"BTC": 0.5, "ETH": None}}  # type: ignore[method-assign]
    assert adapter(client).balances() == {"BTC": Decimal("0.5")}


def test_server_time_handles_missing_method_and_not_supported() -> None:
    class NoTime:
        pass

    assert CcxtAdapter("binance", client=NoTime()).server_time_ms() is None

    client = FakeClient()
    client.time_ms = None
    assert adapter(client).server_time_ms() is None


def test_server_time_errors_are_mapped() -> None:
    client = FakeClient()
    client.raise_on["fetch_time"] = ccxt.NetworkError("offline")
    with pytest.raises(ExchangeError) as caught:
        adapter(client).server_time_ms()
    assert caught.value.code == "network_error"


@pytest.mark.parametrize("value", ["123", True, 0, -1, float("nan"), float("inf")])
def test_malformed_server_time_fails_closed(value: object) -> None:
    client = FakeClient()
    client.time_ms = value  # type: ignore[assignment]
    with pytest.raises(ExchangeError) as caught:
        adapter(client).server_time_ms()
    assert caught.value.code == "bad_time"


def test_the_constructor_can_build_the_real_client(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    def factory(options: dict[str, object]) -> FakeClient:
        captured.update(options)
        return FakeClient()

    monkeypatch.setattr(ccxt, "binance", factory, raising=False)
    exchange = CcxtAdapter("binance")
    assert exchange.market_type() == "spot"
    assert captured["options"] == {"defaultType": "spot"}


def test_credentials_are_read_only_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NOMICRONIX_BINANCE_API_KEY", "abcd1234")
    monkeypatch.setenv("NOMICRONIX_BINANCE_API_SECRET", "shh")
    assert credentials_from_env() == ("abcd1234", "shh")
    assert masked_key("abcd1234") == "***1234"
    assert masked_key("abc") == "***"


def test_missing_credentials_are_a_credential_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("NOMICRONIX_BINANCE_API_KEY", raising=False)
    monkeypatch.delenv("NOMICRONIX_BINANCE_API_SECRET", raising=False)
    with pytest.raises(CredentialError, match="missing exchange credentials"):
        credentials_from_env()


def install_exchange(monkeypatch: pytest.MonkeyPatch, client: FakeClient) -> dict[str, object]:
    captured: dict[str, object] = {}

    def factory(options: dict[str, object]) -> FakeClient:
        captured.update(options)
        return client

    monkeypatch.setattr(ccxt, "binance", factory, raising=False)
    return captured


def test_build_adapter_requires_spot(monkeypatch: pytest.MonkeyPatch) -> None:
    client = FakeClient()
    client.options = {"defaultType": "future"}
    install_exchange(monkeypatch, client)
    config = ExecutionConfig()
    with pytest.raises(ExchangeError) as caught:
        build_adapter(config, require_private=False)
    assert caught.value.code == "non_spot_market"


def test_build_adapter_rejects_a_key_that_can_withdraw(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NOMICRONIX_BINANCE_API_KEY", "abcd1234")
    monkeypatch.setenv("NOMICRONIX_BINANCE_API_SECRET", "shh")
    client = FakeClient()
    install_exchange(monkeypatch, client)
    with pytest.raises(CredentialError, match="trade-only"):
        build_adapter(ExecutionConfig(), require_private=True)


def test_build_adapter_rejects_a_key_without_ip_restriction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NOMICRONIX_BINANCE_API_KEY", "abcd1234")
    monkeypatch.setenv("NOMICRONIX_BINANCE_API_SECRET", "shh")
    client = FakeClient()
    client.permissions = {"spot"}
    client.account_restrictions = {
        "ipRestrict": False,
        "enableReading": True,
        "enableSpotAndMarginTrading": True,
        "enableWithdrawals": False,
    }
    install_exchange(monkeypatch, client)
    with pytest.raises(CredentialError, match="IP"):
        build_adapter(ExecutionConfig(), require_private=True)


def test_build_adapter_passes_keys_and_checks_the_clock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NOMICRONIX_BINANCE_API_KEY", "abcd1234")
    monkeypatch.setenv("NOMICRONIX_BINANCE_API_SECRET", "shh")
    client = FakeClient()
    client.permissions = {"spot"}
    client.time_ms = utc_now_ms() + 10_000
    captured = install_exchange(monkeypatch, client)

    with pytest.raises(ExchangeError) as caught:
        build_adapter(ExecutionConfig(), require_private=True)
    assert caught.value.code == "clock_skew"
    assert captured["apiKey"] == "abcd1234"
    assert captured["secret"] == "shh"


def test_make_adapter_puts_the_secret_where_ccxt_reads_it() -> None:
    """ccxt ignores "apiSecret", so a signed call would have no secret at all."""

    exchange = make_adapter(ExecutionConfig(), ("abcd1234", "shh"))

    assert exchange._client.apiKey == "abcd1234"
    assert exchange._client.secret == "shh"


def test_make_adapter_reports_a_missing_ccxt_dependency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "ccxt", None)
    with pytest.raises(ExchangeError) as caught:
        make_adapter(ExecutionConfig())
    assert caught.value.code == "adapter_unavailable"


def test_make_adapter_wraps_constructor_errors_without_leaking_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def factory(options: dict[str, object]) -> FakeClient:
        raise RuntimeError("init failed apiKey=abcd1234&secret=shh")

    monkeypatch.setattr(ccxt, "binance", factory, raising=False)
    with pytest.raises(ExchangeError) as caught:
        make_adapter(ExecutionConfig(), ("abcd1234", "shh"))
    assert caught.value.code == "adapter_unavailable"
    message = str(caught.value)
    assert "abcd1234" not in message
    assert "shh" not in message
    assert "***" in message


def test_build_adapter_returns_a_spot_adapter(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NOMICRONIX_BINANCE_API_KEY", "abcd1234")
    monkeypatch.setenv("NOMICRONIX_BINANCE_API_SECRET", "shh")
    client = FakeClient()
    client.permissions = {"spot"}
    client.time_ms = utc_now_ms()
    install_exchange(monkeypatch, client)
    exchange = build_adapter(ExecutionConfig(), require_private=True)
    assert exchange.market_type() == "spot"


def test_build_adapter_rejects_an_unknown_exchange(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ccxt, "not-an-exchange", None, raising=False)
    with pytest.raises(ExchangeError) as caught:
        build_adapter(ExecutionConfig(exchange="not-an-exchange"), require_private=False)
    assert caught.value.code == "unknown_exchange"


@pytest.mark.parametrize(
    "raw",
    [
        {"bid": "not-a-number", "ask": 2, "last": 1},
        {"bid": 1, "ask": "NaN", "last": 1},
        {"bid": 1, "ask": 2, "last": "Infinity"},
        {"bid": 1, "ask": 2, "last": 1, "timestamp": "not-a-time"},
        {"bid": 1, "ask": 2, "last": 1, "timestamp": "123"},
        {"bid": 1, "ask": 2, "last": 1, "timestamp": True},
        {"bid": 1, "ask": 2, "last": 1, "timestamp": float("nan")},
        {"bid": 1, "ask": 2, "last": 1, "timestamp": float("inf")},
    ],
)
def test_malformed_or_non_finite_tickers_fail_closed(raw: dict[str, object]) -> None:
    client = FakeClient()
    client.fetch_ticker = lambda symbol: raw  # type: ignore[method-assign]
    with pytest.raises(ExchangeError) as caught:
        adapter(client).fetch_ticker("BTC/USDT")
    assert caught.value.code == "bad_ticker"


def test_a_non_mapping_ticker_fails_closed() -> None:
    client = FakeClient()
    client.fetch_ticker = lambda symbol: None  # type: ignore[method-assign]
    with pytest.raises(ExchangeError) as caught:
        adapter(client).fetch_ticker("BTC/USDT")
    assert caught.value.code == "bad_ticker"


@pytest.mark.parametrize(
    "overrides",
    [
        {"amount": "not-a-number"},
        {"filled": "NaN"},
        {"amount": 1.0, "filled": 1.0, "average": "Infinity", "status": "closed"},
        {"fee": {"cost": "bad", "currency": "USDT"}},
        {"fee": {"cost": "NaN", "currency": "USDT"}},
        {"fee": {"cost": -0.1, "currency": "USDT"}},
        {"timestamp": "not-a-time"},
        {"timestamp": "123"},
        {"timestamp": True},
        {"timestamp": float("nan")},
        {"symbol": 123},
        {"side": 123},
        {"id": 123},
        {"clientOrderId": 123},
        {"status": 123},
        {"status": ""},
    ],
)
def test_malformed_or_non_finite_order_numbers_fail_closed(
    overrides: dict[str, object],
) -> None:
    client = FakeClient()
    client.orders["ex-1"] = raw_order(**overrides)
    with pytest.raises(ExchangeError) as caught:
        adapter(client).fetch_order("ex-1", "BTC/USDT")
    assert caught.value.code in {"bad_order", "unknown_order_status"}


def test_a_non_mapping_order_fails_closed() -> None:
    client = FakeClient()
    client.orders["ex-1"] = []  # type: ignore[assignment]
    with pytest.raises(ExchangeError) as caught:
        adapter(client).fetch_order("ex-1", "BTC/USDT")
    assert caught.value.code == "bad_order"

    client.fetch_open_orders = lambda symbol=None: None  # type: ignore[method-assign]
    with pytest.raises(ExchangeError) as caught:
        adapter(client).open_orders()
    assert caught.value.code == "bad_order"


@pytest.mark.parametrize("total", ["not-a-number", "NaN", "Infinity", -0.5])
def test_malformed_or_negative_balances_fail_closed(total: object) -> None:
    client = FakeClient()
    client.balance["BTC"]["total"] = total  # type: ignore[assignment]
    with pytest.raises(ExchangeError) as caught:
        adapter(client).balances()
    assert caught.value.code == "bad_balance"
