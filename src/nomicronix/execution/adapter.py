"""Exchange access for execution.

Only this module may import ``ccxt``, and only lazily. The domain and the tests
never touch the network. API keys are read from the environment and never
appear in an error message.
"""

from __future__ import annotations

import math
import os
import re
from decimal import Decimal
from typing import Any, Protocol, runtime_checkable

from nomicronix.execution.config import ExecutionConfig
from nomicronix.execution.models import (
    CredentialError,
    ExchangeError,
    ExchangeOrder,
    OrderStatus,
    SymbolFilters,
    Ticker,
    utc_now_ms,
)

API_KEY_ENV = "NOMICRONIX_BINANCE_API_KEY"
API_SECRET_ENV = "NOMICRONIX_BINANCE_API_SECRET"

_REDACT = re.compile(
    r"\b(api[_-]?key|api[_-]?secret|signature|secret|token)['\"]?\s*[=:]\s*['\"]?([^&,\s}\"']+)",
    re.IGNORECASE,
)


def _redact(message: str) -> str:
    return _REDACT.sub(r"\1=***", message)


def _parse_decimal(value: Any, *, field: str, code: str) -> Decimal:
    try:
        parsed = Decimal(str(value))
    except (ArithmeticError, TypeError, ValueError) as exc:
        raise ExchangeError(f"{field} is not a valid decimal", code=code) from exc
    if not parsed.is_finite():
        raise ExchangeError(f"{field} must be finite", code=code)
    return parsed


def _optional_decimal(value: Any, *, field: str, code: str) -> Decimal | None:
    return None if value is None else _parse_decimal(value, field=field, code=code)


def _timestamp_ms(value: Any, *, field: str, code: str) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ExchangeError(f"{field} is invalid", code=code)
    if isinstance(value, float) and not math.isfinite(value):
        raise ExchangeError(f"{field} is invalid", code=code)
    timestamp = int(value)
    if timestamp <= 0:
        raise ExchangeError(f"{field} must be positive", code=code)
    return timestamp


@runtime_checkable
class ExchangeAdapter(Protocol):
    """The narrow exchange surface execution is allowed to use."""

    def market_type(self) -> str: ...

    def fetch_ticker(self, symbol: str) -> Ticker: ...

    def fetch_symbol_filters(self, symbol: str) -> SymbolFilters: ...

    def fetch_permissions(self) -> set[str]: ...

    def fetch_ip_restriction(self) -> bool | None: ...

    def create_market_order(
        self, symbol: str, side: str, quantity: Decimal, client_order_id: str
    ) -> ExchangeOrder: ...

    def fetch_order(self, order_id: str, symbol: str) -> ExchangeOrder: ...

    def fetch_order_by_client_id(self, symbol: str, client_order_id: str) -> ExchangeOrder: ...

    def cancel_order(self, order_id: str, symbol: str) -> ExchangeOrder: ...

    def open_orders(self, symbol: str | None = None) -> list[ExchangeOrder]: ...

    def balances(self) -> dict[str, Decimal]: ...

    def server_time_ms(self) -> int | None: ...


class CcxtAdapter:
    """ExchangeAdapter backed by ccxt. Spot only; no withdrawal method exists."""

    def __init__(self, exchange_id: str = "binance", client: Any = None) -> None:
        self.name = exchange_id
        if client is None:
            import ccxt

            client = getattr(ccxt, exchange_id)(
                {"enableRateLimit": True, "options": {"defaultType": "spot"}}
            )
        self._client = client

    def market_type(self) -> str:
        options = getattr(self._client, "options", None)
        if isinstance(options, dict):
            return str(options.get("defaultType", "spot"))
        return "spot"

    def server_time_ms(self) -> int | None:
        method = getattr(self._client, "fetch_time", None)
        if method is None:
            return None
        try:
            raw = method()
        except Exception as exc:  # mapped below
            import ccxt

            if isinstance(exc, ccxt.NotSupported):
                return None
            raise _map_error(exc, "fetch_time") from exc
        return _timestamp_ms(raw, field="exchange server time", code="bad_time")

    def fetch_ticker(self, symbol: str) -> Ticker:
        try:
            raw = self._client.fetch_ticker(symbol)
        except Exception as exc:
            raise _map_error(exc, "fetch_ticker") from exc
        if not isinstance(raw, dict):
            raise ExchangeError(f"ticker for {symbol} is not a mapping", code="bad_ticker")
        raw_symbol = raw.get("symbol")
        if raw_symbol is None:
            ticker_symbol = symbol
        elif not isinstance(raw_symbol, str) or not raw_symbol.strip():
            raise ExchangeError(f"ticker for {symbol} has an invalid symbol", code="bad_ticker")
        elif raw_symbol != symbol:
            raise ExchangeError(
                f"ticker symbol {raw_symbol!r} does not match request {symbol!r}",
                code="bad_ticker",
            )
        else:
            ticker_symbol = raw_symbol
        raw_timestamp = raw.get("timestamp")
        if raw_timestamp is None or raw_timestamp == "":
            at_ms = utc_now_ms()
        else:
            at_ms = _timestamp_ms(
                raw_timestamp, field=f"ticker for {symbol} timestamp", code="bad_ticker"
            )
        bid = _optional_decimal(raw.get("bid"), field="ticker bid", code="bad_ticker")
        ask = _optional_decimal(raw.get("ask"), field="ticker ask", code="bad_ticker")
        last = _optional_decimal(raw.get("last"), field="ticker last", code="bad_ticker")
        if bid is None or ask is None or last is None:
            raise ExchangeError(
                f"ticker for {symbol} is missing bid, ask or last", code="bad_ticker"
            )
        try:
            return Ticker(
                symbol=ticker_symbol,
                bid=bid,
                ask=ask,
                last=last,
                at_ms=at_ms,
            )
        except (ArithmeticError, TypeError, ValueError) as exc:
            raise ExchangeError(
                f"ticker for {symbol} is invalid: {exc}", code="bad_ticker"
            ) from exc

    def fetch_symbol_filters(self, symbol: str) -> SymbolFilters:
        """Read the exchange's quantity and price rules for one symbol.

        Binance exposes them in ``info.filters`` (``LOT_SIZE``,
        ``MARKET_LOT_SIZE``, ``PRICE_FILTER`` and ``NOTIONAL``). A market with
        no usable filters fails closed instead of guessing.
        """
        try:
            load_markets = getattr(self._client, "load_markets", None)
            markets = (
                load_markets() if callable(load_markets) else getattr(self._client, "markets", None)
            )
        except Exception as exc:
            raise _map_error(exc, "load_markets") from exc
        market = markets.get(symbol) if isinstance(markets, dict) else None
        if not isinstance(market, dict):
            raise ExchangeError(f"exchange has no market {symbol!r}", code="unknown_symbol")
        return _filters_from_market(symbol, market)

    def fetch_permissions(self) -> set[str]:
        """Report what the key may do, so a withdrawal key is refused outright.

        Tries the generic ccxt probe first. Binance does not implement it, so the
        fallback reads the dashboard switches from the signed account
        restrictions endpoint (`enableWithdrawals` and friends). An empty set
        means the exchange exposes neither: the caller warns and the trade-only
        rule stays a manual dashboard check. A probe that *fails* raises, because
        an unverified key must not be trusted with an order.
        """
        permissions = self._ccxt_permissions()
        if permissions:
            return permissions
        return self._dashboard_permissions()

    def _ccxt_permissions(self) -> set[str]:
        method = getattr(self._client, "fetch_permissions", None)
        if method is None:
            return set()
        try:
            raw = method()
        except Exception as exc:
            import ccxt

            if isinstance(exc, ccxt.NotSupported):
                return set()
            raise _map_error(exc, "fetch_permissions") from exc
        values = raw.get("permissions") if isinstance(raw, dict) else raw
        if not isinstance(values, (list, tuple, set)):
            return set()
        if any(not isinstance(value, str) or not value.strip() for value in values):
            return set()
        return {value.strip().lower() for value in values}

    def _dashboard_restrictions(self) -> dict[str, Any] | None:
        method = _restriction_method(self._client)
        if method is None:
            return None
        try:
            raw = method()
        except Exception as exc:
            import ccxt

            if isinstance(exc, ccxt.NotSupported):
                return None
            raise _map_error(exc, "account_restrictions") from exc
        if not isinstance(raw, dict):
            return None
        data = raw.get("info")
        return data if isinstance(data, dict) else raw

    def _dashboard_permissions(self) -> set[str]:
        data = self._dashboard_restrictions()
        return set() if data is None else _permissions_from_restrictions(data)

    def fetch_ip_restriction(self) -> bool | None:
        """Whether the key is IP-restricted, or None if the exchange omits it."""
        data = self._dashboard_restrictions()
        if data is None:
            return None
        return _bool_from_restriction(data.get("ipRestrict"))

    def create_market_order(
        self, symbol: str, side: str, quantity: Decimal, client_order_id: str
    ) -> ExchangeOrder:
        try:
            raw = self._client.create_order(
                symbol,
                "market",
                side,
                format(quantity, "f"),
                None,
                {"newClientOrderId": client_order_id},
            )
        except Exception as exc:
            raise _map_error(exc, "create_order") from exc
        return _order_from_ccxt(raw, fallback_client_id=client_order_id)

    def fetch_order(self, order_id: str, symbol: str) -> ExchangeOrder:
        try:
            raw = self._client.fetch_order(order_id, symbol)
        except Exception as exc:
            raise _map_error(exc, "fetch_order") from exc
        return _order_from_ccxt(raw)

    def fetch_order_by_client_id(self, symbol: str, client_order_id: str) -> ExchangeOrder:
        try:
            raw = self._client.fetch_order(None, symbol, {"origClientOrderId": client_order_id})
        except Exception as exc:
            raise _map_error(exc, "fetch_order_by_client_id") from exc
        return _order_from_ccxt(raw)

    def cancel_order(self, order_id: str, symbol: str) -> ExchangeOrder:
        try:
            raw = self._client.cancel_order(order_id, symbol)
        except Exception as exc:
            raise _map_error(exc, "cancel_order") from exc
        return _order_from_ccxt(raw)

    def open_orders(self, symbol: str | None = None) -> list[ExchangeOrder]:
        try:
            raw = self._client.fetch_open_orders(symbol)
        except Exception as exc:
            raise _map_error(exc, "fetch_open_orders") from exc
        if not isinstance(raw, (list, tuple)):
            raise ExchangeError("open orders payload is not a list", code="bad_order")
        return [_order_from_ccxt(order) for order in raw]

    def balances(self) -> dict[str, Decimal]:
        try:
            raw = self._client.fetch_balance()
        except Exception as exc:
            raise _map_error(exc, "fetch_balance") from exc
        totals = raw.get("total") if isinstance(raw, dict) else None
        if not isinstance(totals, dict):
            raise ExchangeError("exchange balance has no total map", code="bad_balance")
        balances: dict[str, Decimal] = {}
        for asset, value in totals.items():
            if value is None:
                continue
            amount = _parse_decimal(value, field=f"balance for {asset}", code="bad_balance")
            if amount < 0:
                raise ExchangeError(
                    f"exchange reported a negative balance for {asset}", code="bad_balance"
                )
            balances[str(asset)] = amount
        return balances


_STATUS = {
    "open": OrderStatus.OPEN,
    "closed": OrderStatus.CLOSED,
    "canceled": OrderStatus.CANCELED,
    "cancelled": OrderStatus.CANCELED,
    "rejected": OrderStatus.REJECTED,
    "expired": OrderStatus.EXPIRED,
}


def _order_from_ccxt(
    raw: dict[str, Any], *, fallback_client_id: str | None = None
) -> ExchangeOrder:
    if not isinstance(raw, dict):
        raise ExchangeError("order payload is not a mapping", code="bad_order")
    status_value = raw.get("status")
    if not isinstance(status_value, str) or not status_value.strip():
        raise ExchangeError(f"unknown order status {status_value!r}", code="unknown_order_status")
    status_raw = status_value.strip().lower()
    try:
        status = _STATUS[status_raw]
    except KeyError as exc:
        raise ExchangeError(
            f"unknown order status {status_raw!r}", code="unknown_order_status"
        ) from exc

    info = raw.get("info")
    info_status = info.get("status") if isinstance(info, dict) else None
    if info_status is not None and not isinstance(info_status, str):
        raise ExchangeError("order info status is invalid", code="bad_order")
    raw_status = info_status if isinstance(info_status, str) and info_status else status_value

    filled = _optional_decimal(raw.get("filled"), field="order filled", code="bad_order")
    if filled is None:
        filled = Decimal(0)
    amount = _optional_decimal(raw.get("amount"), field="order amount", code="bad_order")
    if amount is None:
        amount = filled
    if amount <= 0:
        raise ExchangeError("order has no positive quantity", code="bad_order")
    if not Decimal(0) <= filled <= amount:
        raise ExchangeError("order filled quantity is inconsistent", code="bad_order")

    average = _optional_decimal(raw.get("average"), field="order average", code="bad_order")
    if average is None:
        average = _optional_decimal(raw.get("price"), field="order price", code="bad_order")
    if average is None and filled > 0:
        cost = _optional_decimal(raw.get("cost"), field="order cost", code="bad_order")
        if cost is not None:
            average = cost / filled
    if filled > 0 and (average is None or average <= 0):
        raise ExchangeError("filled order has no average price", code="unknown_order_fill")
    if filled == 0:
        average = None

    fee = Decimal(0)
    fee_currencies: set[str] = set()
    fee_raw = raw.get("fee")
    if fee_raw is None:
        fee_raw = raw.get("fees")
    fee_items = fee_raw if isinstance(fee_raw, list) else [fee_raw]
    for item in fee_items:
        if not isinstance(item, dict):
            continue
        if item.get("cost") is not None:
            fee += _parse_decimal(item["cost"], field="order fee", code="bad_order")
        currency = item.get("currency")
        if isinstance(currency, str) and currency.strip():
            fee_currencies.add(currency.strip().upper())
    if len(fee_currencies) > 1:
        raise ExchangeError(
            f"order carries fees in multiple currencies: {sorted(fee_currencies)}",
            code="unsupported_fee_currency",
        )
    fee_currency = next(iter(fee_currencies)) if fee_currencies else None

    exchange_order_id = raw.get("id")
    if not isinstance(exchange_order_id, str) or not exchange_order_id.strip():
        raise ExchangeError("order has no exchange id", code="bad_order")

    raw_client_id = raw.get("clientOrderId")
    if raw_client_id is None or raw_client_id == "":
        raw_client_id = info.get("clientOrderId") if isinstance(info, dict) else None
    if raw_client_id is None or raw_client_id == "":
        raw_client_id = fallback_client_id
    if not isinstance(raw_client_id, str) or not raw_client_id.strip():
        raise ExchangeError("order has no client order id", code="bad_order")
    client_order_id = raw_client_id

    raw_symbol = raw.get("symbol")
    if not isinstance(raw_symbol, str) or not raw_symbol.strip():
        raise ExchangeError("order has no symbol", code="bad_order")
    raw_side = raw.get("side")
    if not isinstance(raw_side, str) or not raw_side.strip():
        raise ExchangeError("order has no side", code="bad_order")
    side = raw_side.strip().lower()

    timestamp_raw = raw.get("timestamp")
    if timestamp_raw is None:
        timestamp_raw = raw.get("lastTradeTimestamp")
    if timestamp_raw is None:
        updated_at_ms = utc_now_ms()
    else:
        updated_at_ms = _timestamp_ms(timestamp_raw, field="order timestamp", code="bad_order")

    try:
        return ExchangeOrder(
            client_order_id=client_order_id,
            exchange_order_id=exchange_order_id,
            symbol=raw_symbol,
            side=side,
            status=status,
            quantity=amount,
            filled_quantity=filled,
            average_price=average,
            fee=fee,
            updated_at_ms=updated_at_ms,
            raw_status=raw_status,
            fee_currency=fee_currency,
        )
    except (ArithmeticError, TypeError, ValueError) as exc:
        raise ExchangeError(f"order payload is invalid: {exc}", code="bad_order") from exc


def _map_error(exc: Exception, operation: str) -> ExchangeError:
    import ccxt

    if isinstance(exc, ccxt.OrderNotFound):
        code = "unknown_order"
    elif isinstance(exc, ccxt.RateLimitExceeded):
        code = "rate_limit"
    elif isinstance(exc, ccxt.NetworkError):
        code = "network_error"
    elif isinstance(exc, ccxt.PermissionDenied):
        code = "permission_denied"
    elif isinstance(exc, ccxt.AuthenticationError):
        code = "authentication_error"
    else:
        code = "exchange_rejected"
    return ExchangeError(f"{operation} failed: {_redact(str(exc))}", code=code)


def _filter_decimal(
    item: dict[str, Any], key: str, symbol: str, filter_name: str
) -> Decimal | None:
    raw = item.get(key)
    if raw is None or raw == "":
        return None
    try:
        value = Decimal(str(raw))
    except ArithmeticError as exc:
        raise ExchangeError(
            f"{filter_name}.{key} for {symbol} is not a decimal number",
            code="bad_market_filters",
        ) from exc
    if not value.is_finite() or value < 0:
        raise ExchangeError(
            f"{filter_name}.{key} for {symbol} is invalid",
            code="bad_market_filters",
        )
    return value


def _filters_from_market(symbol: str, market: dict[str, Any]) -> SymbolFilters:
    info = market.get("info")
    raw_filters = info.get("filters") if isinstance(info, dict) else None
    by_type: dict[str, dict[str, Any]] = {}
    if isinstance(raw_filters, list):
        for item in raw_filters:
            if not isinstance(item, dict):
                continue
            name = item.get("filterType")
            if isinstance(name, str) and name:
                by_type.setdefault(name.upper(), item)

    lot = by_type.get("LOT_SIZE", {})
    market_lot = by_type.get("MARKET_LOT_SIZE", {})
    price_filter = by_type.get("PRICE_FILTER", {})
    notional_filter = by_type.get("NOTIONAL", by_type.get("MIN_NOTIONAL", {}))

    steps = [
        value
        for value in (
            _filter_decimal(market_lot, "stepSize", symbol, "MARKET_LOT_SIZE"),
            _filter_decimal(lot, "stepSize", symbol, "LOT_SIZE"),
        )
        if value is not None and value > 0
    ]
    if not steps:
        raise ExchangeError(
            f"market {symbol} does not report a positive quantity step",
            code="bad_market_filters",
        )
    quantity_step = steps[0]

    minimums = [
        value
        for value in (
            _filter_decimal(lot, "minQty", symbol, "LOT_SIZE"),
            _filter_decimal(market_lot, "minQty", symbol, "MARKET_LOT_SIZE"),
        )
        if value is not None
    ]
    min_quantity = max(minimums, default=Decimal(0))

    maximums = [
        value
        for value in (
            _filter_decimal(lot, "maxQty", symbol, "LOT_SIZE"),
            _filter_decimal(market_lot, "maxQty", symbol, "MARKET_LOT_SIZE"),
        )
        if value is not None and value > 0
    ]
    max_quantity = min(maximums) if maximums else None

    notions = [
        value
        for name, item in (
            ("NOTIONAL", notional_filter),
            ("MIN_NOTIONAL", by_type.get("MIN_NOTIONAL")),
        )
        if item is not None
        for value in (_filter_decimal(item, "minNotional", symbol, name),)
        if value is not None
    ]
    min_notional = max(notions, default=Decimal(0))

    tick_sizes = [
        value
        for value in (_filter_decimal(price_filter, "tickSize", symbol, "PRICE_FILTER"),)
        if value is not None and value > 0
    ]
    price_step = tick_sizes[0] if tick_sizes else None

    min_prices = [
        value
        for value in (_filter_decimal(price_filter, "minPrice", symbol, "PRICE_FILTER"),)
        if value is not None and value > 0
    ]
    max_prices = [
        value
        for value in (_filter_decimal(price_filter, "maxPrice", symbol, "PRICE_FILTER"),)
        if value is not None and value > 0
    ]
    try:
        return SymbolFilters(
            symbol=symbol,
            quantity_step=quantity_step,
            min_quantity=min_quantity,
            max_quantity=max_quantity,
            min_notional=min_notional,
            price_step=price_step,
            min_price=min_prices[0] if min_prices else None,
            max_price=max_prices[0] if max_prices else None,
        )
    except ValueError as exc:
        raise ExchangeError(
            f"market {symbol} has invalid filters: {exc}", code="bad_market_filters"
        ) from exc


def _restriction_method(client: Any) -> Any:
    """The signed account-restrictions call, in either ccxt naming style."""
    for name in (
        "sapi_get_account_apirestrictions",
        "sapiGetAccountApiRestrictions",
        "sapiGetAccountApirestrictions",
    ):
        method = getattr(client, name, None)
        if callable(method):
            return method
    return None


def _bool_from_restriction(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        text = value.strip().lower()
        if text == "true":
            return True
        if text == "false":
            return False
    return None


def _permissions_from_restrictions(raw: Any) -> set[str]:
    """Map Binance's dashboard switches onto permission names.

    The payload is `{ipRestrict, enableReading, enableWithdrawals,
    enableSpotAndMarginTrading, enableMargin, ...}`, either bare or under
    `info`.
    """
    data: Any = raw.get("info") if isinstance(raw, dict) else None
    if not isinstance(data, dict):
        data = raw if isinstance(raw, dict) else {}
    permissions: set[str] = set()
    if _bool_from_restriction(data.get("enableWithdrawals")) is True:
        permissions.add("withdraw")
    if _bool_from_restriction(data.get("enableReading")) is True:
        permissions.add("read")
    if _bool_from_restriction(data.get("enableSpotAndMarginTrading")) is True:
        permissions.add("spot-and-margin")
    if _bool_from_restriction(data.get("enableMargin")) is True:
        permissions.add("margin")
    return permissions


def credentials_from_env() -> tuple[str, str]:
    """Read trade-only credentials. Never accept them as flags or config."""
    api_key = os.environ.get(API_KEY_ENV, "").strip()
    secret = os.environ.get(API_SECRET_ENV, "").strip()
    if not api_key or not secret:
        raise CredentialError(
            f"missing exchange credentials: set {API_KEY_ENV} and {API_SECRET_ENV}"
        )
    return api_key, secret


def masked_key(api_key: str) -> str:
    """Identify a key without revealing more than its last four characters."""
    return f"***{api_key[-4:]}" if len(api_key) >= 4 else "***"


def make_adapter(
    config: ExecutionConfig, credentials: tuple[str, str] | None = None
) -> CcxtAdapter:
    """Construct the ccxt adapter without running the startup safety checks.

    Only `preflight` uses this, so it can report one failed check instead of
    aborting on the first. Every order path goes through `build_adapter`.
    """
    try:
        import ccxt
    except ImportError as exc:
        raise ExchangeError(
            "the ccxt exchange library is not installed",
            code="adapter_unavailable",
        ) from exc

    options: dict[str, Any] = {
        "enableRateLimit": True,
        "options": {"defaultType": config.market_type},
    }
    if credentials is not None:
        options["apiKey"] = credentials[0]
        # ccxt reads "secret"; "apiSecret" is silently ignored and every signed
        # call then fails with `requires "secret" credential`.
        options["secret"] = credentials[1]

    exchange_class = getattr(ccxt, config.exchange, None)
    if exchange_class is None:
        raise ExchangeError(f"ccxt has no exchange {config.exchange!r}", code="unknown_exchange")
    try:
        client = exchange_class(options)
    except Exception as exc:
        raise ExchangeError(
            f"could not initialize exchange {config.exchange!r}: {_redact(str(exc))}",
            code="adapter_unavailable",
        ) from exc
    return CcxtAdapter(config.exchange, client=client)


def build_adapter(config: ExecutionConfig, *, require_private: bool) -> CcxtAdapter:
    """Build the real adapter after the spot, clock and key-permission checks."""
    credentials = credentials_from_env() if require_private else None
    adapter = make_adapter(config, credentials)

    if adapter.market_type() != "spot":
        raise ExchangeError("exchange market type is not spot", code="non_spot_market")

    if require_private:
        permissions = adapter.fetch_permissions()
        if permissions & {"withdraw", "withdrawal"}:
            raise CredentialError("the exchange key can withdraw; use a trade-only key")
        if adapter.fetch_ip_restriction() is False:
            raise CredentialError(
                "the exchange key is not restricted to this host's IP; pin the IP in the "
                "exchange dashboard"
            )
        server_time = adapter.server_time_ms()
        if server_time is not None:
            skew = abs(server_time - utc_now_ms())
            if skew > config.max_clock_skew_ms:
                raise ExchangeError(
                    f"local clock is {skew} ms away from the exchange; sync it first",
                    code="clock_skew",
                )
    return adapter
