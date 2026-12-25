"""Unified multi-exchange execution adapter protocol and shared risk helpers."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_DOWN
from typing import Any, Protocol


class ExchangeError(RuntimeError):
    """Raised when an exchange REST request or risk check fails."""


@dataclass(frozen=True)
class NormalizedAccount:
    exchange: str
    mode: str  # paper | testnet | live
    wallet_balance: float
    available_balance: float
    unrealized_pnl: float


@dataclass(frozen=True)
class NormalizedPosition:
    exchange: str
    symbol: str
    side: str  # buy | sell | flat
    qty: float
    entry_price: float
    unrealized_pnl: float


@dataclass(frozen=True)
class NormalizedOrder:
    exchange: str
    symbol: str
    order_id: str
    side: str
    order_type: str
    qty: float
    price: float | None = None
    reduce_only: bool = False
    raw: dict[str, Any] | None = None


def normalize_perp_symbol(symbol: str, exchange: str) -> str:
    """Convert canonical symbol (e.g. 'BTCUSDT') to venue-specific perpetual identifier."""
    s = symbol.strip().upper().replace("/", "")
    ex = exchange.strip().lower()
    if ex in ("binance", "bybit"):
        return s
    if ex == "okx":
        if s.endswith("-SWAP"):
            return s
        for quote in ("USDT", "USDC", "USD"):
            if s.endswith(quote) and len(s) > len(quote):
                base = s[:-len(quote)]
                return f"{base}-{quote}-SWAP"
        return f"{s}-USDT-SWAP"
    if ex == "hyperliquid":
        for suffix in ("-USDT-SWAP", "-USD-SWAP", "-PERP", "USDT", "USDC", "USD"):
            if s.endswith(suffix) and len(s) > len(suffix):
                return s[:-len(suffix)]
        return s
    return s


def compute_risk_qty(
    *,
    risk_usdt: float,
    max_notional_usdt: float,
    entry: float,
    sl: float,
    step_size: str = "0.001",
) -> float:
    """Compute position quantity capped by both per-trade USD risk and max notional exposure."""
    if entry <= 0 or risk_usdt <= 0 or max_notional_usdt <= 0:
        raise ExchangeError("entry, risk_usdt, and max_notional_usdt must be positive")
    stop_dist = abs(entry - sl)
    if stop_dist <= 0:
        raise ExchangeError("stop-loss must differ from entry price")
    raw_qty = min(risk_usdt / stop_dist, max_notional_usdt / entry)
    step = Decimal(str(step_size))
    if step > 0:
        units = (Decimal(str(raw_qty)) / step).to_integral_value(rounding=ROUND_DOWN)
        return float((units * step).normalize())
    return float(raw_qty)


class ExchangeAdapter(Protocol):
    exchange_id: str
    mode: str

    def get_account(self) -> NormalizedAccount: ...
    def get_position(self, symbol: str) -> NormalizedPosition: ...
    def place_order(
        self,
        *,
        symbol: str,
        side: str,
        order_type: str,
        qty: float,
        price: float | None = None,
        reduce_only: bool = False,
        client_order_id: str = "",
    ) -> NormalizedOrder: ...
    def cancel_all(self, symbol: str) -> dict[str, Any]: ...
    def close_position(self, symbol: str) -> dict[str, Any]: ...
