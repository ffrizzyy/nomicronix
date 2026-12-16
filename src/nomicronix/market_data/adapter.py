"""Exchange access for market data.

Public endpoints only: this module never takes or needs API keys.
"""

from decimal import Decimal
from typing import Any, Protocol

from nomicronix.market_data.models import Candle, Timeframe


class AdapterError(Exception):
    """Base class for errors raised by an exchange adapter."""


class RateLimitError(AdapterError):
    """The exchange asked us to slow down. Safe to retry after a backoff."""


class NetworkError(AdapterError):
    """Disconnect, timeout or exchange outage. Safe to retry after a backoff."""


class ExchangeAdapter(Protocol):
    name: str

    def fetch_candles(self, symbol: str, timeframe: str, since_ms: int, limit: int) -> list[Candle]:
        """Candles with open_time_ms >= since_ms, ascending, at most `limit`.

        The last candle may still be in progress: callers must drop it before storing.
        """
        ...


# Binance's official spot market-data mirror. Same endpoints and payloads as
# https://api.binance.com/api/v3, but served from a domain that is reachable in
# networks where the main API is blocked.
BINANCE_PUBLIC_DATA_MIRROR = "https://data-api.binance.vision/api/v3"


class CcxtAdapter:
    """ExchangeAdapter backed by ccxt, using public endpoints only."""

    def __init__(
        self,
        exchange_id: str = "binance",
        client: Any = None,
        *,
        public_data_url: str | None = None,
    ) -> None:
        self.name = exchange_id
        if client is None:
            client = _make_ccxt_client(exchange_id, public_data_url)
        self._client = client

    def fetch_candles(self, symbol: str, timeframe: str, since_ms: int, limit: int) -> list[Candle]:
        import ccxt

        Timeframe(timeframe)  # raises ValueError for unsupported timeframes
        try:
            rows = self._client.fetch_ohlcv(symbol, timeframe, since=since_ms, limit=limit)
        except ccxt.RateLimitExceeded as exc:
            raise RateLimitError(str(exc)) from exc
        except ccxt.NetworkError as exc:
            raise NetworkError(str(exc)) from exc
        except ccxt.BaseError as exc:  # e.g. unknown symbol: retrying will not help
            raise AdapterError(str(exc)) from exc
        try:
            candles = [_row_to_candle(symbol, timeframe, row) for row in rows]
        except AdapterError:
            raise
        except (ArithmeticError, TypeError, ValueError) as exc:
            raise AdapterError(f"malformed candle payload for {symbol} {timeframe}") from exc
        return sorted(candles, key=lambda c: c.open_time_ms)


def _make_ccxt_client(exchange_id: str, public_data_url: str | None) -> Any:
    import ccxt

    config: dict[str, Any] = {"enableRateLimit": True}
    if public_data_url is not None:
        if exchange_id != "binance":
            raise ValueError("public_data_url is supported for binance only")
        # The mirror serves spot candles and nothing else, so tell ccxt not to
        # load futures/options markets from hosts this network cannot reach.
        config["options"] = {"fetchMarkets": ["spot"]}
    client = getattr(ccxt, exchange_id)(config)
    if public_data_url is not None:
        client.urls["api"]["public"] = public_data_url.rstrip("/")
    return client


def _row_to_candle(symbol: str, timeframe: str, row: list[Any]) -> Candle:
    if not isinstance(row, (list, tuple)) or len(row) < 6:
        raise AdapterError(f"malformed candle row for {symbol} {timeframe}")
    open_time, open_raw, high_raw, low_raw, close_raw, volume_raw = row[:6]
    if isinstance(open_time, bool):
        raise AdapterError(f"malformed candle open time for {symbol} {timeframe}")
    try:
        open_time_ms = int(open_time)
    except (ArithmeticError, TypeError, ValueError) as exc:
        raise AdapterError(f"malformed candle open time for {symbol} {timeframe}") from exc
    if open_time_ms <= 0:
        raise AdapterError(f"invalid candle open time for {symbol} {timeframe}")

    open_ = _to_decimal(open_raw, symbol, timeframe, "open")
    high = _to_decimal(high_raw, symbol, timeframe, "high")
    low = _to_decimal(low_raw, symbol, timeframe, "low")
    close = _to_decimal(close_raw, symbol, timeframe, "close")
    volume = _to_decimal(volume_raw, symbol, timeframe, "volume", allow_zero=True)
    if high < low or not (low <= open_ <= high) or not (low <= close <= high):
        raise AdapterError(f"inconsistent candle OHLC for {symbol} {timeframe}")

    return Candle(
        symbol=symbol,
        timeframe=timeframe,
        open_time_ms=open_time_ms,
        open=open_,
        high=high,
        low=low,
        close=close,
        volume=volume,
    )


def _to_decimal(
    value: Any,
    symbol: str,
    timeframe: str,
    field: str,
    *,
    allow_zero: bool = False,
) -> Decimal:
    # str() first: Decimal(0.1) would carry binary float noise, Decimal("0.1") is exact.
    try:
        parsed = Decimal(str(value))
    except (ArithmeticError, TypeError, ValueError) as exc:
        raise AdapterError(
            f"candle {field} for {symbol} {timeframe} is not a valid decimal"
        ) from exc
    if not parsed.is_finite():
        raise AdapterError(f"candle {field} for {symbol} {timeframe} must be finite")
    if allow_zero:
        if parsed < 0:
            raise AdapterError(f"candle {field} for {symbol} {timeframe} must not be negative")
    elif parsed <= 0:
        raise AdapterError(f"candle {field} for {symbol} {timeframe} must be positive")
    return parsed
