"""Multi-exchange perpetual futures adapters: Binance, OKX V5, Bybit V5, Hyperliquid."""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import json
import time
from typing import Any, Callable

import httpx

from web import binance_exec as BINANCE
from .base import (
    ExchangeError,
    NormalizedAccount,
    NormalizedOrder,
    NormalizedPosition,
    normalize_perp_symbol,
)


class BinanceAdapter:
    """Adapter wrapping the production BinanceFuturesClient."""

    exchange_id = "binance"

    def __init__(self, *, mode: str = "testnet", api_key: str, api_secret: str,
                 client: httpx.Client | None = None):
        self.mode = mode
        base_url = BINANCE.LIVE_BASE if mode == "live" else BINANCE.TESTNET_BASE
        self.inner = BINANCE.BinanceFuturesClient(
            base_url=base_url, api_key=api_key, api_secret=api_secret, client=client,
        )

    def get_account(self) -> NormalizedAccount:
        a = self.inner.get_account_summary()
        return NormalizedAccount(
            exchange=self.exchange_id,
            mode=self.mode,
            wallet_balance=float(a.get("total_wallet_balance", 0.0)),
            available_balance=float(a.get("available_balance", 0.0)),
            unrealized_pnl=float(a.get("total_unrealized_pnl", 0.0)),
        )

    def get_position(self, symbol: str) -> NormalizedPosition:
        p = self.inner.get_position(normalize_perp_symbol(symbol, self.exchange_id))
        qty = float(p.get("abs_qty", 0.0))
        return NormalizedPosition(
            exchange=self.exchange_id,
            symbol=normalize_perp_symbol(symbol, self.exchange_id),
            side=p.get("side") if qty > 0 else "flat",
            qty=qty,
            entry_price=float(p.get("entry_price", 0.0)),
            unrealized_pnl=float(p.get("unrealized_pnl", 0.0)),
        )

    def place_order(self, *, symbol: str, side: str, order_type: str, qty: float,
                    price: float | None = None, reduce_only: bool = False,
                    client_order_id: str = "") -> NormalizedOrder:
        sym = normalize_perp_symbol(symbol, self.exchange_id)
        order_type_upper = order_type.upper()
        params: dict[str, Any] = {
            "symbol": sym,
            "side": "BUY" if side.lower() == "buy" else "SELL",
            "type": order_type_upper,
            "quantity": f"{qty:g}",
        }
        if price is not None:
            if order_type_upper in BINANCE._ALGO_ORDER_TYPES:
                params["stopPrice"] = f"{price:g}"
            else:
                params["price"] = f"{price:g}"
        if reduce_only:
            params["reduceOnly"] = "true"
        if client_order_id:
            params["newClientOrderId"] = client_order_id
        # 条件单必须走 Algo Order API (/fapi/v1/algoOrder)，否则币安会返回 -4120
        raw = self.inner.place_order(params)
        order_id = raw.get("algoId") if raw.get("algoId") is not None else raw.get("orderId", "")
        return NormalizedOrder(
            exchange=self.exchange_id, symbol=sym, order_id=str(order_id or ""),
            side=side.lower(), order_type=order_type_upper, qty=qty, price=price,
            reduce_only=reduce_only, raw=raw,
        )

    def cancel_all(self, symbol: str) -> dict[str, Any]:
        sym = normalize_perp_symbol(symbol, self.exchange_id)
        # 同时撤销普通挂单与 Futures Algo 条件挂单；algo 撤单不支持/为空时优雅忽略
        return self.inner.cancel_all_orders(sym)

    def close_position(self, symbol: str) -> dict[str, Any]:
        pos = self.get_position(symbol)
        if pos.qty <= 0 or pos.side == "flat":
            return {"closed": False, "detail": "No open position"}
        close_side = "sell" if pos.side == "buy" else "buy"
        order = self.place_order(symbol=symbol, side=close_side, order_type="MARKET", qty=pos.qty, reduce_only=True)
        return {"closed": True, "order_id": order.order_id}


class OKXPerpAdapter:
    """OKX V5 USDT-Margined Perpetual Swap adapter (Demo/Testnet + Live)."""

    exchange_id = "okx"
    BASE_URL = "https://www.okx.com"

    def __init__(self, *, mode: str = "testnet", api_key: str, api_secret: str, passphrase: str,
                 base_url: str | None = None, client: httpx.Client | None = None):
        self.mode = mode
        self.base_url = (base_url or self.BASE_URL).rstrip("/")
        self.api_key = api_key.strip()
        self.api_secret = api_secret.strip()
        self.passphrase = passphrase.strip()
        self._client = client or httpx.Client(timeout=httpx.Timeout(10, connect=5))

    def _headers(self, method: str, request_path: str, body: str = "") -> dict[str, str]:
        if not self.api_key or not self.api_secret or not self.passphrase:
            raise ExchangeError("OKX requires api_key, api_secret, and passphrase")
        ts = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        prehash = f"{ts}{method.upper()}{request_path}{body}"
        sig = base64.b64encode(
            hmac.new(self.api_secret.encode("utf-8"), prehash.encode("utf-8"), hashlib.sha256).digest()
        ).decode("ascii")
        hdrs = {
            "OK-ACCESS-KEY": self.api_key,
            "OK-ACCESS-SIGN": sig,
            "OK-ACCESS-TIMESTAMP": ts,
            "OK-ACCESS-PASSPHRASE": self.passphrase,
            "Content-Type": "application/json",
        }
        if self.mode == "testnet":
            hdrs["x-simulated-trading"] = "1"
        return hdrs

    def _request(self, method: str, path: str, payload: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        body = json.dumps(payload, separators=(",", ":")) if (payload and method.upper() == "POST") else ""
        req_path = path
        if payload and method.upper() == "GET":
            qs = "&".join(f"{k}={v}" for k, v in payload.items())
            req_path = f"{path}?{qs}"
        resp = self._client.request(
            method.upper(), f"{self.base_url}{req_path}",
            content=body.encode("utf-8") if body else None,
            headers=self._headers(method, req_path, body),
        )
        if resp.status_code != 200:
            raise ExchangeError(f"OKX HTTP {resp.status_code}: {resp.text[:200]}")
        data = resp.json()
        if str(data.get("code")) != "0":
            raise ExchangeError(f"OKX API error {data.get('code')}: {data.get('msg')}")
        return data.get("data") or []

    def get_account(self) -> NormalizedAccount:
        rows = self._request("GET", "/api/v5/account/balance", {"ccy": "USDT"})
        detail = (rows[0].get("details") or [{}])[0] if rows else {}
        return NormalizedAccount(
            exchange=self.exchange_id,
            mode=self.mode,
            wallet_balance=float(detail.get("eq", 0.0) or 0.0),
            available_balance=float(detail.get("availBal", 0.0) or 0.0),
            unrealized_pnl=float(detail.get("upl", 0.0) or 0.0),
        )

    def get_position(self, symbol: str) -> NormalizedPosition:
        inst = normalize_perp_symbol(symbol, self.exchange_id)
        rows = self._request("GET", "/api/v5/account/positions", {"instId": inst})
        if not rows:
            return NormalizedPosition(self.exchange_id, inst, "flat", 0.0, 0.0, 0.0)
        p = rows[0]
        raw_qty = float(p.get("pos", 0.0) or 0.0)
        side = "buy" if raw_qty > 0 else ("sell" if raw_qty < 0 else "flat")
        return NormalizedPosition(
            exchange=self.exchange_id, symbol=inst, side=side, qty=abs(raw_qty),
            entry_price=float(p.get("avgPx", 0.0) or 0.0),
            unrealized_pnl=float(p.get("upl", 0.0) or 0.0),
        )

    def place_order(self, *, symbol: str, side: str, order_type: str, qty: float,
                    price: float | None = None, reduce_only: bool = False,
                    client_order_id: str = "") -> NormalizedOrder:
        inst = normalize_perp_symbol(symbol, self.exchange_id)
        payload: dict[str, Any] = {
            "instId": inst,
            "tdMode": "isolated",
            "side": "buy" if side.lower() == "buy" else "sell",
            "ordType": "market" if order_type.upper() == "MARKET" else "limit",
            "sz": f"{qty:g}",
        }
        if price is not None and payload["ordType"] == "limit":
            payload["px"] = f"{price:g}"
        if reduce_only:
            payload["reduceOnly"] = True
        if client_order_id:
            payload["clOrdId"] = client_order_id[:32]
        rows = self._request("POST", "/api/v5/trade/order", payload)
        first = rows[0] if rows else {}
        return NormalizedOrder(
            exchange=self.exchange_id, symbol=inst, order_id=str(first.get("ordId", "")),
            side=payload["side"], order_type=order_type.upper(), qty=qty, price=price,
            reduce_only=reduce_only, raw=first,
        )

    def cancel_all(self, symbol: str) -> dict[str, Any]:
        inst = normalize_perp_symbol(symbol, self.exchange_id)
        pending = self._request("GET", "/api/v5/trade/orders-pending", {"instId": inst})
        if not pending:
            return {"canceled": 0}
        batch = [{"instId": inst, "ordId": o["ordId"]} for o in pending if o.get("ordId")]
        self._request("POST", "/api/v5/trade/cancel-batch-orders", batch)  # type: ignore[arg-type]
        return {"canceled": len(batch)}

    def close_position(self, symbol: str) -> dict[str, Any]:
        inst = normalize_perp_symbol(symbol, self.exchange_id)
        rows = self._request("POST", "/api/v5/trade/close-position", {"instId": inst, "mgnMode": "isolated"})
        return {"closed": bool(rows), "raw": rows}


class BybitLinearAdapter:
    """Bybit V5 USDT Linear Perpetual adapter (Testnet + Live)."""

    exchange_id = "bybit"
    TESTNET_BASE = "https://api-testnet.bybit.com"
    LIVE_BASE = "https://api.bybit.com"

    def __init__(self, *, mode: str = "testnet", api_key: str, api_secret: str,
                 base_url: str | None = None, client: httpx.Client | None = None):
        self.mode = mode
        self.base_url = (base_url or (self.LIVE_BASE if mode == "live" else self.TESTNET_BASE)).rstrip("/")
        self.api_key = api_key.strip()
        self.api_secret = api_secret.strip()
        self._client = client or httpx.Client(timeout=httpx.Timeout(10, connect=5))

    def _request(self, method: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        if not self.api_key or not self.api_secret:
            raise ExchangeError("Bybit requires api_key and api_secret")
        ts = str(int(time.time() * 1000))
        recv = "5000"
        if method.upper() == "GET":
            qs = "&".join(f"{k}={v}" for k, v in sorted((payload or {}).items()))
            sign_str = f"{ts}{self.api_key}{recv}{qs}"
            url = f"{self.base_url}{path}" + (f"?{qs}" if qs else "")
            body = None
        else:
            body = json.dumps(payload or {}, separators=(",", ":"))
            sign_str = f"{ts}{self.api_key}{recv}{body}"
            url = f"{self.base_url}{path}"
        sig = hmac.new(self.api_secret.encode("utf-8"), sign_str.encode("utf-8"), hashlib.sha256).hexdigest()
        headers = {
            "X-BAPI-API-KEY": self.api_key,
            "X-BAPI-SIGN": sig,
            "X-BAPI-TIMESTAMP": ts,
            "X-BAPI-RECV-WINDOW": recv,
            "Content-Type": "application/json",
        }
        resp = self._client.request(method.upper(), url, content=body.encode("utf-8") if body else None, headers=headers)
        if resp.status_code != 200:
            raise ExchangeError(f"Bybit HTTP {resp.status_code}: {resp.text[:200]}")
        data = resp.json()
        if int(data.get("retCode", -1)) != 0:
            raise ExchangeError(f"Bybit API error {data.get('retCode')}: {data.get('retMsg')}")
        return data.get("result") or {}

    def get_account(self) -> NormalizedAccount:
        res = self._request("GET", "/v5/account/wallet-balance", {"accountType": "UNIFIED", "coin": "USDT"})
        acct = (res.get("list") or [{}])[0]
        return NormalizedAccount(
            exchange=self.exchange_id,
            mode=self.mode,
            wallet_balance=float(acct.get("totalWalletBalance", 0.0) or 0.0),
            available_balance=float(acct.get("totalAvailableBalance", 0.0) or 0.0),
            unrealized_pnl=float(acct.get("totalPerpUPL", 0.0) or 0.0),
        )

    def get_position(self, symbol: str) -> NormalizedPosition:
        sym = normalize_perp_symbol(symbol, self.exchange_id)
        res = self._request("GET", "/v5/position/list", {"category": "linear", "symbol": sym})
        rows = res.get("list") or []
        match = next(
            (r for r in rows if isinstance(r, dict)
             and str(r.get("symbol", "")).upper() == sym.upper()
             and float(r.get("size", 0.0) or 0.0) > 0),
            None,
        )
        if match is None:
            match = next(
                (r for r in rows if isinstance(r, dict)
                 and str(r.get("symbol", "")).upper() == sym.upper()),
                None,
            )
        if match is None:
            match = next(
                (r for r in rows if isinstance(r, dict)
                 and float(r.get("size", 0.0) or 0.0) > 0),
                None,
            )
        if not match or float(match.get("size", 0.0) or 0.0) <= 0:
            return NormalizedPosition(self.exchange_id, sym, "flat", 0.0, 0.0, 0.0)
        p = match
        side = "buy" if str(p.get("side", "")).lower() == "buy" else "sell"
        return NormalizedPosition(
            exchange=self.exchange_id, symbol=sym, side=side,
            qty=float(p.get("size", 0.0) or 0.0),
            entry_price=float(p.get("avgPrice", 0.0) or 0.0),
            unrealized_pnl=float(p.get("unrealisedPnl", 0.0) or 0.0),
        )

    def place_order(self, *, symbol: str, side: str, order_type: str, qty: float,
                    price: float | None = None, reduce_only: bool = False,
                    client_order_id: str = "") -> NormalizedOrder:
        sym = normalize_perp_symbol(symbol, self.exchange_id)
        payload: dict[str, Any] = {
            "category": "linear",
            "symbol": sym,
            "side": "Buy" if side.lower() == "buy" else "Sell",
            "orderType": "Market" if order_type.upper() == "MARKET" else "Limit",
            "qty": f"{qty:g}",
            "reduceOnly": bool(reduce_only),
        }
        if price is not None and payload["orderType"] == "Limit":
            payload["price"] = f"{price:g}"
        if client_order_id:
            payload["orderLinkId"] = client_order_id[:36]
        res = self._request("POST", "/v5/order/create", payload)
        return NormalizedOrder(
            exchange=self.exchange_id, symbol=sym, order_id=str(res.get("orderId", "")),
            side=side.lower(), order_type=order_type.upper(), qty=qty, price=price,
            reduce_only=reduce_only, raw=res,
        )

    def cancel_all(self, symbol: str) -> dict[str, Any]:
        sym = normalize_perp_symbol(symbol, self.exchange_id)
        return self._request("POST", "/v5/order/cancel-all", {"category": "linear", "symbol": sym})

    def close_position(self, symbol: str) -> dict[str, Any]:
        pos = self.get_position(symbol)
        if pos.qty <= 0 or pos.side == "flat":
            return {"closed": False, "detail": "No open position"}
        close_side = "sell" if pos.side == "buy" else "buy"
        order = self.place_order(symbol=symbol, side=close_side, order_type="MARKET", qty=pos.qty, reduce_only=True)
        return {"closed": True, "order_id": order.order_id}


class HyperliquidAdapter:
    """Hyperliquid Perpetual DEX adapter (Mainnet only).

    Read endpoints (`/info`: clearinghouseState, openOrders) work out of the box
    using only the EVM wallet address. Write actions (`/exchange`) accept a
    pluggable EIP-712 `signer(action, nonce) -> signature` hook so core installs
    stay free of heavy Web3 dependencies while supporting real L1 signing.
    """

    exchange_id = "hyperliquid"
    supports_testnet = False
    TESTNET_BASE = "https://api.hyperliquid-testnet.xyz"
    LIVE_BASE = "https://api.hyperliquid.xyz"

    def __init__(self, *, mode: str = "live", wallet_address: str,
                 signer: Callable[[dict[str, Any], int], dict[str, Any]] | None = None,
                 base_url: str | None = None, client: httpx.Client | None = None,
                 testnet: bool | None = None):
        if testnet is True or str(mode).strip().lower() == "testnet":
            raise ExchangeError(
                "HyperliquidAdapter does not support testnet mode (no supported testnet endpoint)"
            )
        self.mode = str(mode).strip().lower() or "live"
        self.wallet_address = wallet_address.strip()
        self.signer = signer
        self.base_url = (base_url or self.LIVE_BASE).rstrip("/")
        self._client = client or httpx.Client(timeout=httpx.Timeout(10, connect=5))

    def _post(self, endpoint: str, payload: dict[str, Any]) -> Any:
        resp = self._client.post(f"{self.base_url}{endpoint}", json=payload)
        if resp.status_code != 200:
            raise ExchangeError(f"Hyperliquid HTTP {resp.status_code}: {resp.text[:200]}")
        return resp.json()

    def get_account(self) -> NormalizedAccount:
        if not self.wallet_address:
            raise ExchangeError("Hyperliquid requires wallet_address")
        st = self._post("/info", {"type": "clearinghouseState", "user": self.wallet_address})
        margin = st.get("marginSummary") or {}
        positions = st.get("assetPositions") or []
        upnl = sum(float((p.get("position") or {}).get("unrealizedPnl", 0.0) or 0.0) for p in positions)
        return NormalizedAccount(
            exchange=self.exchange_id,
            mode=self.mode,
            wallet_balance=float(margin.get("accountValue", 0.0) or 0.0),
            available_balance=float(st.get("withdrawable", margin.get("accountValue", 0.0)) or 0.0),
            unrealized_pnl=round(upnl, 4),
        )

    def get_position(self, symbol: str) -> NormalizedPosition:
        coin = normalize_perp_symbol(symbol, self.exchange_id)
        st = self._post("/info", {"type": "clearinghouseState", "user": self.wallet_address})
        for item in st.get("assetPositions") or []:
            p = item.get("position") or {}
            if str(p.get("coin", "")).upper() != coin:
                continue
            szi = float(p.get("szi", 0.0) or 0.0)
            if szi == 0:
                break
            return NormalizedPosition(
                exchange=self.exchange_id, symbol=coin,
                side="buy" if szi > 0 else "sell", qty=abs(szi),
                entry_price=float(p.get("entryPx", 0.0) or 0.0),
                unrealized_pnl=float(p.get("unrealizedPnl", 0.0) or 0.0),
            )
        return NormalizedPosition(self.exchange_id, coin, "flat", 0.0, 0.0, 0.0)

    def _signed_action(self, action: dict[str, Any]) -> Any:
        if self.signer is None:
            raise ExchangeError(
                "Hyperliquid order submission requires an EIP-712 signer callback "
                "(install `eth-account` or pass `signer=` to HyperliquidAdapter)."
            )
        nonce = int(time.time() * 1000)
        sig = self.signer(action, nonce)
        return self._post("/exchange", {"action": action, "nonce": nonce, "signature": sig})

    def place_order(self, *, symbol: str, side: str, order_type: str, qty: float,
                    price: float | None = None, reduce_only: bool = False,
                    client_order_id: str = "") -> NormalizedOrder:
        coin = normalize_perp_symbol(symbol, self.exchange_id)
        action = {
            "type": "order",
            "orders": [{
                "coin": coin,
                "is_buy": side.lower() == "buy",
                "sz": f"{qty:g}",
                "limit_px": f"{price:g}" if price is not None else "0",
                "order_type": {"limit": {"tif": "Ioc" if order_type.upper() == "MARKET" else "Gtc"}},
                "reduce_only": bool(reduce_only),
                **({"cloid": client_order_id} if client_order_id else {}),
            }],
            "grouping": "na",
        }
        res = self._signed_action(action)
        statuses = (((res or {}).get("response") or {}).get("data") or {}).get("statuses") or [{}]
        status = statuses[0] if statuses else {}
        oid = None
        if isinstance(status, dict):
            oid = status.get("oid")
            if oid is None and isinstance(status.get("resting"), dict):
                oid = status["resting"].get("oid")
            if oid is None and isinstance(status.get("filled"), dict):
                oid = status["filled"].get("oid")
            if oid is None and isinstance(status.get("error"), str):
                oid = None
        oid_str = str(oid) if oid is not None else ""
        return NormalizedOrder(
            exchange=self.exchange_id, symbol=coin, order_id=oid_str,
            side=side.lower(), order_type=order_type.upper(), qty=qty, price=price,
            reduce_only=reduce_only, raw=res if isinstance(res, dict) else {"raw": res},
        )

    def cancel_all(self, symbol: str) -> dict[str, Any]:
        coin = normalize_perp_symbol(symbol, self.exchange_id)
        orders = self._post("/info", {"type": "openOrders", "user": self.wallet_address}) or []
        cancels = [{"coin": coin, "oid": o["oid"]} for o in orders if str(o.get("coin", "")).upper() == coin]
        if not cancels:
            return {"canceled": 0}
        res = self._signed_action({"type": "cancel", "cancels": cancels})
        return {"canceled": len(cancels), "raw": res}

    def close_position(self, symbol: str) -> dict[str, Any]:
        pos = self.get_position(symbol)
        if pos.qty <= 0 or pos.side == "flat":
            return {"closed": False, "detail": "No open position"}
        close_side = "sell" if pos.side == "buy" else "buy"
        order = self.place_order(symbol=symbol, side=close_side, order_type="MARKET", qty=pos.qty, reduce_only=True)
        return {"closed": True, "order_id": order.order_id}


EXCHANGE_REGISTRY = [
    {"id": "binance", "name": "Binance USDT-M Futures", "testnet": True, "live": True,
     "type": "CEX", "execution_wired": True},
    {"id": "okx", "name": "OKX V5 Perpetual Swap", "testnet": True, "live": True,
     "type": "CEX", "execution_wired": False, "status": "adapter_only"},
    {"id": "bybit", "name": "Bybit V5 Linear Perpetual", "testnet": True, "live": True,
     "type": "CEX", "execution_wired": False, "status": "adapter_only"},
    {"id": "hyperliquid", "name": "Hyperliquid Perpetual DEX", "testnet": False, "live": True,
     "type": "DEX", "execution_wired": False, "status": "adapter_only"},
]


def list_exchanges() -> list[dict[str, Any]]:
    return [dict(x) for x in EXCHANGE_REGISTRY]


def create_adapter(exchange: str, **kwargs: Any):
    ex = exchange.strip().lower()
    if ex == "binance":
        return BinanceAdapter(**kwargs)
    if ex == "okx":
        return OKXPerpAdapter(**kwargs)
    if ex == "bybit":
        return BybitLinearAdapter(**kwargs)
    if ex == "hyperliquid":
        return HyperliquidAdapter(**kwargs)
    raise ExchangeError(f"Unsupported exchange adapter: {exchange!r}")
