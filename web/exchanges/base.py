"""Unified multi-exchange execution adapter protocol and shared risk helpers."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP
import re
from typing import Any, Protocol

DEFAULT_SYMBOL_FILTERS: dict[str, Any] = {
    "tickSize": "0.01",
    "stepSize": "0.001",
    "minQty": 0.001,
    "minNotional": 5.0,
}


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
    client_order_id: str = ""
    status: str = ""
    stop_price: float | None = None
    is_algo: bool = False
    stop_loss: bool = False
    close_position: bool = False


def quantize_step(value: float, step_str: str, *, rounding=ROUND_DOWN) -> Decimal:
    """Round a numeric value onto a venue step/tick grid."""
    step = Decimal(str(step_str))
    v = Decimal(str(value))
    if step <= 0:
        return v
    units = (v / step).to_integral_value(rounding=rounding)
    return (units * step).normalize()


def format_decimal(d: Decimal) -> str:
    s = format(d, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s or "0"


def quantize_price_str(price: float, tick_size: str) -> str:
    return format_decimal(quantize_step(price, tick_size, rounding=ROUND_HALF_UP))


def quantize_qty_tuple(qty: float, step_size: str) -> tuple[Decimal, str]:
    d = quantize_step(qty, step_size, rounding=ROUND_DOWN)
    return d, format_decimal(d)


def default_symbol_filters(symbol: str, **overrides: Any) -> dict[str, Any]:
    out = dict(DEFAULT_SYMBOL_FILTERS)
    out["symbol"] = str(symbol or "").upper()
    for key, value in overrides.items():
        if value is not None and value != "":
            out[key] = value
    return out


def normalize_side(side: str) -> str:
    return "buy" if str(side or "").strip().lower() == "buy" else "sell"


def okx_client_order_id(client_order_id: str | None) -> str:
    """OKX clOrdId/algoClOrdId: max 32 alphanumeric characters."""
    raw = re.sub(r"[^A-Za-z0-9]", "", str(client_order_id or ""))
    return raw[:32]


def bybit_order_link_id(client_order_id: str | None) -> str:
    """Bybit orderLinkId: max 36 chars from [A-Za-z0-9_-]."""
    raw = re.sub(r"[^A-Za-z0-9_-]", "", str(client_order_id or ""))
    return raw[:36]


def client_id_matches(client_order_id: str | None, prefixes: tuple[str, ...]) -> bool:
    """Compare client order id prefixes ignoring venue-specific separators."""
    norm = re.sub(r"[^A-Za-z0-9]", "", str(client_order_id or "")).upper()
    if not norm:
        return False
    for prefix in prefixes:
        pnorm = re.sub(r"[^A-Za-z0-9]", "", str(prefix or "")).upper()
        if pnorm and norm.startswith(pnorm):
            return True
    return False


def classify_stop_loss(order: dict[str, Any]) -> bool:
    """Identify protective stop-loss rows across Binance/OKX/Bybit order shapes."""
    if not isinstance(order, dict):
        return False
    if isinstance(order.get("stop_loss"), bool):
        return bool(order["stop_loss"])
    cid = (order.get("clientOrderId") or order.get("clientAlgoId")
           or order.get("orderLinkId") or order.get("algoClOrdId") or "")
    norm = re.sub(r"[^A-Za-z0-9]", "", str(cid)).upper()
    otype = str(order.get("type") or order.get("orderType") or order.get("ordType") or "").upper()
    trigger = order.get("stopPrice") or order.get("triggerPrice") or order.get("triggerPx") or ""
    order_filter = str(order.get("orderFilter") or "").upper()
    conditional = bool(
        order.get("isAlgo") or order.get("is_algo")
        or order.get("algoId") is not None or order.get("algoClOrdId")
        or otype in ("STOP", "STOP_MARKET", "TAKE_PROFIT", "TAKE_PROFIT_MARKET", "CONDITIONAL")
        or order_filter in ("STOPORDER", "TPSLORDER")
        or (trigger not in ("", None) and order_filter != "ORDER")
    )
    if not conditional:
        return False
    if norm.startswith("SETSL"):
        return True
    if any(norm.startswith(p) for p in (
        "SETENT", "SETTP", "SETREV", "SETKILL", "SETCLOSE", "SETEMG", "SETBRK",
    )):
        return False
    reduce_only = str(order.get("reduceOnly") or "").strip().lower() in ("true", "1", "yes")
    close_pos = str(order.get("closePosition") or "").strip().lower() in ("true", "1", "yes")
    if otype in ("STOP", "STOP_MARKET") and (reduce_only or close_pos):
        return True
    return bool(reduce_only or close_pos) and otype not in ("TAKE_PROFIT", "TAKE_PROFIT_MARKET")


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
        client_order_id: str | None = "",
        stop_price: float | None = None,
        close_position: bool = False,
        working_type: str | None = None,
    ) -> NormalizedOrder: ...
    def get_order(self, symbol: str, client_order_id: str) -> NormalizedOrder | None: ...
    def get_open_orders(self, symbol: str) -> list[dict[str, Any]]: ...
    def get_daily_realized_pnl(self, since_ms: int, *, max_pages: int = 50) -> float: ...
    def cancel_all(self, symbol: str) -> dict[str, Any]: ...
    def close_position(self, symbol: str) -> dict[str, Any]: ...
