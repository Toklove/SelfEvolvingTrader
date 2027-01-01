"""Multi-exchange perpetual futures adapters: Binance, OKX V5, Bybit V5, Hyperliquid."""
from __future__ import annotations

import base64
import datetime as dt
from decimal import Decimal
import hashlib
import hmac
import json
import logging
import time
from typing import Any, Callable

import httpx

from web import binance_exec as BINANCE
from .base import (
    ExchangeError,
    NormalizedAccount,
    NormalizedOrder,
    NormalizedPosition,
    bybit_order_link_id,
    classify_stop_loss,
    client_id_matches,
    default_symbol_filters,
    format_decimal,
    normalize_perp_symbol,
    normalize_side,
    okx_client_order_id,
    quantize_price_str,
    quantize_qty_tuple,
    quantize_step,
)

_LOG = logging.getLogger(__name__)


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "y")
    return bool(value)


def _num(value: Any, default: float = 0.0) -> float:
    try:
        if value is None or value == "":
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


class _PerpAdapterCommon:
    """Shared quantization, filter caching, and generic reduce-only close helper."""

    exchange_id = ""
    _filters_cache: dict[str, dict[str, Any]]

    def _init_common(self) -> None:
        self._filters_cache = {}

    def get_account_summary(self) -> dict[str, Any]:
        acct = self.get_account()
        return {
            "total_wallet_balance": float(acct.wallet_balance),
            "available_balance": float(acct.available_balance),
            "total_unrealized_pnl": float(acct.unrealized_pnl),
            "can_trade": True,
        }

    def sync_time(self) -> int:
        return 0

    def get_symbol_filters(self, symbol: str) -> dict[str, Any]:
        return default_symbol_filters(symbol)

    def quantize_price(self, symbol: str, price: float) -> str:
        flt = self.get_symbol_filters(symbol)
        return quantize_price_str(price, str(flt.get("tickSize") or "0.01"))

    def quantize_qty(self, symbol: str, qty: float):
        flt = self.get_symbol_filters(symbol)
        return quantize_qty_tuple(qty, str(flt.get("stepSize") or "0.001"))

    def close_position(self, symbol: str) -> dict[str, Any]:
        pos = self.get_position(symbol)
        qty = float(getattr(pos, "qty", 0.0) or 0.0)
        side = str(getattr(pos, "side", "flat") or "flat")
        if qty <= 0 or side == "flat":
            return {"closed": False, "detail": "No open position"}
        close_side = "sell" if side == "buy" else "buy"
        order = self.place_order(
            symbol=symbol, side=close_side, order_type="MARKET", qty=qty, reduce_only=True,
        )
        return {"closed": True, "order_id": getattr(order, "order_id", "")}


class BinanceAdapter(_PerpAdapterCommon):
    """Adapter wrapping the production BinanceFuturesClient."""

    exchange_id = "binance"

    def __init__(self, *, mode: str = "testnet", api_key: str = "", api_secret: str = "",
                 client: httpx.Client | None = None, inner: Any = None):
        self._init_common()
        self.mode = mode
        if inner is not None:
            self.inner = inner
        else:
            base_url = BINANCE.LIVE_BASE if mode == "live" else BINANCE.TESTNET_BASE
            self.inner = BINANCE.BinanceFuturesClient(
                base_url=base_url, api_key=api_key, api_secret=api_secret, client=client,
            )

    def close(self) -> None:
        self.inner.close()

    def sync_time(self) -> int:
        return self.inner.sync_time()

    def get_account_summary(self) -> dict[str, Any]:
        return self.inner.get_account_summary()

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
        sym = normalize_perp_symbol(symbol, self.exchange_id)
        p = self.inner.get_position(sym)
        qty = float(p.get("abs_qty", 0.0))
        return NormalizedPosition(
            exchange=self.exchange_id,
            symbol=sym,
            side=p.get("side") if qty > 0 else "flat",
            qty=qty,
            entry_price=float(p.get("entry_price", 0.0)),
            unrealized_pnl=float(p.get("unrealized_pnl", 0.0)),
        )

    def get_symbol_filters(self, symbol: str) -> dict[str, Any]:
        return self.inner.get_symbol_filters(normalize_perp_symbol(symbol, self.exchange_id))

    def get_ticker_price(self, symbol: str) -> float:
        return self.inner.get_ticker_price(normalize_perp_symbol(symbol, self.exchange_id))

    def ensure_margin_and_leverage(self, symbol: str, *, leverage: int,
                                   margin_type: str = "ISOLATED") -> None:
        self.inner.ensure_margin_and_leverage(
            normalize_perp_symbol(symbol, self.exchange_id),
            leverage=leverage, margin_type=margin_type,
        )

    @staticmethod
    def _order_row(row: dict[str, Any]) -> dict[str, Any]:
        item = dict(row)
        cid = (item.get("clientOrderId") or item.get("clientAlgoId")
               or item.get("orderLinkId") or "")
        item["clientOrderId"] = cid
        item["isAlgo"] = bool(item.get("isAlgo") or item.get("algoId") is not None)
        item["stop_loss"] = classify_stop_loss(item)
        return item

    def place_order(self, *, symbol: str, side: str, order_type: str, qty: float,
                    price: float | None = None, reduce_only: bool = False,
                    client_order_id: str | None = "", stop_price: float | None = None,
                    close_position: bool = False,
                    working_type: str | None = None) -> NormalizedOrder:
        sym = normalize_perp_symbol(symbol, self.exchange_id)
        ot = str(order_type or "").upper()
        side_l = normalize_side(side)
        is_algo = ot in BINANCE._ALGO_ORDER_TYPES
        trigger = stop_price if stop_price is not None else price
        params: dict[str, Any] = {
            "symbol": sym,
            "side": "BUY" if side_l == "buy" else "SELL",
            "type": ot,
        }
        if not close_position and qty is not None and float(qty) > 0:
            params["quantity"] = f"{float(qty):g}"
        if trigger is not None:
            if is_algo:
                params["stopPrice"] = f"{float(trigger):g}"
            else:
                params["price"] = f"{float(trigger):g}"
        if reduce_only and not close_position:
            params["reduceOnly"] = "true"
        if close_position:
            params["closePosition"] = "true"
        if ot == "LIMIT" and not close_position:
            params["timeInForce"] = "GTC"
        if working_type and is_algo:
            params["workingType"] = working_type
        cid = str(client_order_id or "")
        if cid:
            params["newClientOrderId"] = cid
        raw = self.inner.place_order(params)
        order_id = raw.get("algoId") if raw.get("algoId") is not None else raw.get("orderId", "")
        return NormalizedOrder(
            exchange=self.exchange_id, symbol=sym, order_id=str(order_id or ""),
            side=side_l, order_type=ot, qty=_num(qty),
            price=float(trigger) if trigger is not None else None,
            reduce_only=reduce_only, raw=raw, client_order_id=cid,
            status=str(raw.get("status") or raw.get("algoStatus") or ""),
            stop_price=float(trigger) if trigger is not None and is_algo else None,
            is_algo=is_algo,
            stop_loss=bool(
                is_algo and ot in ("STOP", "STOP_MARKET")
                and (reduce_only or close_position
                     or client_id_matches(cid, ("SET_SL_",)))
            ),
            close_position=close_position,
        )

    def get_order(self, symbol: str, client_order_id: str) -> NormalizedOrder | None:
        cid = str(client_order_id or "")
        if not cid:
            return None
        sym = normalize_perp_symbol(symbol, self.exchange_id)
        lookups = (
            lambda: self.inner.query_order(sym, client_order_id=cid),
            lambda: self.inner.query_algo_order(client_algo_id=cid),
        )
        for lookup in lookups:
            try:
                res = lookup()
            except Exception:
                continue
            if not isinstance(res, dict):
                continue
            status = str(res.get("status") or res.get("algoStatus") or "").upper()
            if (res.get("orderId") is not None or res.get("algoId") is not None
                    or status in ("NEW", "PARTIALLY_FILLED", "FILLED", "WORKING",
                                  "CANCELED", "EXPIRED", "CANCELLED")):
                oid = res.get("algoId") if res.get("algoId") is not None else res.get("orderId", "")
                return NormalizedOrder(
                    exchange=self.exchange_id, symbol=sym, order_id=str(oid or ""),
                    side=normalize_side(res.get("side")),
                    order_type=str(res.get("type") or res.get("orderType") or "").upper(),
                    qty=_num(res.get("executedQty") or res.get("origQty") or res.get("quantity")),
                    price=_num(res.get("price") or res.get("triggerPrice"), 0.0) or None,
                    raw=res, client_order_id=cid, status=status,
                    stop_price=_num(res.get("triggerPrice") or res.get("stopPrice"), 0.0) or None,
                    is_algo=res.get("algoId") is not None,
                    stop_loss=classify_stop_loss({**res, "clientOrderId": cid}),
                )
        return None

    def get_open_orders(self, symbol: str) -> list[dict[str, Any]]:
        sym = normalize_perp_symbol(symbol, self.exchange_id)
        rows = self.inner.get_open_orders(sym)
        return [self._order_row(r) for r in rows if isinstance(r, dict)]

    def get_daily_realized_pnl(self, since_ms: int, *, max_pages: int = 50) -> float:
        return self.inner.get_daily_realized_pnl(
            symbol=None, start_time_ms=since_ms, max_pages=max_pages,
        )

    def cancel_all(self, symbol: str) -> dict[str, Any]:
        sym = normalize_perp_symbol(symbol, self.exchange_id)
        return self.inner.cancel_all_orders(sym)

    def cancel_order(self, symbol: str, *, order_id: Any = None,
                     client_order_id: str | None = None, is_algo: bool = False,
                     order_filter: str | None = None) -> dict[str, Any]:
        def _int_id(value):
            try:
                return int(value) if value not in (None, "") and str(value).isdigit() else None
            except (TypeError, ValueError):
                return None

        if is_algo:
            return self.inner.cancel_algo_order(
                algo_id=_int_id(order_id), client_algo_id=client_order_id or None,
            )
        return self.inner.cancel_order(
            normalize_perp_symbol(symbol, self.exchange_id),
            order_id=_int_id(order_id), client_order_id=client_order_id or None,
        )


class OKXPerpAdapter(_PerpAdapterCommon):
    """OKX V5 USDT-Margined Perpetual Swap adapter (Demo/Testnet + Live)."""

    exchange_id = "okx"
    BASE_URL = "https://www.okx.com"

    def __init__(self, *, mode: str = "testnet", api_key: str, api_secret: str, passphrase: str,
                 base_url: str | None = None, client: httpx.Client | None = None,
                 margin_mode: str = "isolated"):
        self._init_common()
        self.mode = mode
        self.base_url = (base_url or self.BASE_URL).rstrip("/")
        self.api_key = api_key.strip()
        self.api_secret = api_secret.strip()
        self.passphrase = passphrase.strip()
        self._margin_mode = "cross" if str(margin_mode).strip().lower() in ("cross", "crossed") else "isolated"
        self._inst_cache: dict[str, dict[str, Any]] = {}
        self.last_pnl_truncated = False
        self._client = client or httpx.Client(timeout=httpx.Timeout(10, connect=5))

    def close(self) -> None:
        try:
            self._client.close()
        except Exception:
            pass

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

    def _request(self, method: str, path: str, payload: Any = None) -> list[dict[str, Any]]:
        m = method.upper()
        body = json.dumps(payload, separators=(",", ":")) if (payload is not None and m == "POST") else ""
        req_path = path
        if payload and m == "GET":
            qs = "&".join(f"{k}={v}" for k, v in payload.items())
            req_path = f"{path}?{qs}"
        resp = self._client.request(
            m, f"{self.base_url}{req_path}",
            content=body.encode("utf-8") if body else None,
            headers=self._headers(m, req_path, body),
        )
        if resp.status_code != 200:
            raise ExchangeError(f"OKX HTTP {resp.status_code}: {resp.text[:200]}")
        data = resp.json()
        if str(data.get("code")) != "0":
            raise ExchangeError(f"OKX API error {data.get('code')}: {data.get('msg')}")
        return data.get("data") or []

    @staticmethod
    def _first_ok(rows: list[dict[str, Any]]) -> dict[str, Any]:
        first = rows[0] if rows and isinstance(rows[0], dict) else {}
        s_code = first.get("sCode")
        if s_code not in (None, "", "0", 0):
            raise ExchangeError(f"OKX order rejected (sCode={s_code}): {first.get('sMsg') or ''}")
        return first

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

    def _instrument_meta(self, inst: str) -> dict[str, Any]:
        if inst in self._inst_cache:
            return self._inst_cache[inst]
        rows = self._request("GET", "/api/v5/public/instruments", {
            "instType": "SWAP", "instId": inst,
        })
        row = rows[0] if rows and isinstance(rows[0], dict) else {}
        if not row:
            raise ExchangeError(f"OKX instrument metadata unavailable for {inst}")
        ct_type = str(row.get("ctType") or "linear").strip().lower()
        settle = str(row.get("settleCcy") or "").strip().upper()
        quote = str(row.get("quoteCcy") or "").strip().upper()
        if ct_type == "inverse" or (settle and settle != "USDT") or (quote and quote != "USDT"):
            raise ExchangeError(
                f"OKX unsupported non-USDT/inverse contract {inst} "
                f"(ctType={ct_type}, settleCcy={settle or '-'})"
            )
        ct_val_str = str(row.get("ctVal") or "").strip()
        try:
            ct_val_dec = Decimal(ct_val_str) if ct_val_str else Decimal("0")
        except Exception:
            ct_val_dec = Decimal("0")
        if ct_val_dec <= 0:
            raise ExchangeError(f"OKX invalid/missing ctVal for {inst}")
        lot_sz = str(row.get("lotSz") or "1")
        min_sz_str = str(row.get("minSz") or lot_sz)
        try:
            min_sz_dec = Decimal(min_sz_str)
        except Exception:
            min_sz_dec = Decimal(lot_sz)
        meta = {
            "instId": inst,
            "ctVal": float(ct_val_dec),
            "ctValDec": ct_val_dec,
            "ctValCcy": str(row.get("ctValCcy") or "").upper(),
            "lotSz": lot_sz,
            "minSz": float(min_sz_dec),
            "minSzDec": min_sz_dec,
            "tickSz": str(row.get("tickSz") or "0.01"),
        }
        self._inst_cache[inst] = meta
        return meta

    def _base_to_contracts(self, inst: str, base_qty: float) -> tuple[Decimal, str, dict[str, Any]]:
        meta = self._instrument_meta(inst)
        raw_ct = Decimal(str(base_qty)) / meta["ctValDec"]
        ct_dec = quantize_step(raw_ct, meta["lotSz"])
        ct_str = format_decimal(ct_dec)
        if ct_dec < meta["minSzDec"] or ct_dec <= 0:
            raise ExchangeError(
                f"OKX contract size {ct_str} below minSz {meta['minSz']} "
                f"for {inst} (base_qty={base_qty}, ctVal={meta['ctVal']})"
            )
        return ct_dec, ct_str, meta

    def get_position(self, symbol: str) -> NormalizedPosition:
        inst = normalize_perp_symbol(symbol, self.exchange_id)
        rows = self._request("GET", "/api/v5/account/positions", {"instId": inst})
        if not rows:
            return NormalizedPosition(self.exchange_id, inst, "flat", 0.0, 0.0, 0.0)
        p = rows[0]
        raw_pos_str = str(p.get("pos") or "0").strip()
        try:
            raw_ct_dec = Decimal(raw_pos_str)
        except Exception:
            raw_ct_dec = Decimal("0")
        side = "buy" if raw_ct_dec > 0 else ("sell" if raw_ct_dec < 0 else "flat")
        qty_dec = Decimal("0")
        if raw_ct_dec != 0:
            meta = self._instrument_meta(inst)
            qty_dec = abs(raw_ct_dec) * meta["ctValDec"]
        return NormalizedPosition(
            exchange=self.exchange_id, symbol=inst, side=side, qty=float(qty_dec),
            entry_price=float(p.get("avgPx", 0.0) or 0.0),
            unrealized_pnl=float(p.get("upl", 0.0) or 0.0),
        )

    def get_symbol_filters(self, symbol: str) -> dict[str, Any]:
        inst = normalize_perp_symbol(symbol, self.exchange_id)
        if inst in self._filters_cache:
            return self._filters_cache[inst]
        meta = self._instrument_meta(inst)
        step_base = (Decimal(str(meta["lotSz"])) * meta["ctValDec"]).normalize()
        min_qty_base = (meta["minSzDec"] * meta["ctValDec"]).normalize()
        flt = default_symbol_filters(
            inst,
            tickSize=meta["tickSz"],
            stepSize=format_decimal(step_base),
            minQty=float(min_qty_base),
            ctVal=float(meta["ctValDec"]),
            lotSz=meta["lotSz"],
            minSz=float(meta["minSzDec"]),
        )
        self._filters_cache[inst] = flt
        return flt

    def get_ticker_price(self, symbol: str) -> float:
        inst = normalize_perp_symbol(symbol, self.exchange_id)
        rows = self._request("GET", "/api/v5/market/ticker", {"instId": inst})
        return _num(rows[0].get("last"), 0.0) if rows and isinstance(rows[0], dict) else 0.0

    def ensure_margin_and_leverage(self, symbol: str, *, leverage: int,
                                   margin_type: str = "ISOLATED") -> None:
        inst = normalize_perp_symbol(symbol, self.exchange_id)
        mgn = "isolated" if str(margin_type).upper() == "ISOLATED" else "cross"
        self._request("POST", "/api/v5/account/set-leverage", {
            "instId": inst, "lever": str(int(leverage)), "mgnMode": mgn,
        })
        self._margin_mode = mgn

    def place_order(self, *, symbol: str, side: str, order_type: str, qty: float,
                    price: float | None = None, reduce_only: bool = False,
                    client_order_id: str | None = "", stop_price: float | None = None,
                    close_position: bool = False,
                    working_type: str | None = None,
                    margin_type: str | None = None) -> NormalizedOrder:
        inst = normalize_perp_symbol(symbol, self.exchange_id)
        side_l = normalize_side(side)
        ot = str(order_type or "").upper()
        cid = okx_client_order_id(client_order_id)
        td_mode = (
            ("cross" if str(margin_type).strip().lower() in ("cross", "crossed") else "isolated")
            if margin_type else self._margin_mode
        )
        ct_dec, ct_str, meta = self._base_to_contracts(inst, qty)
        base_qty_eff = float(ct_dec * meta["ctValDec"])
        is_cond = ot in ("STOP", "STOP_MARKET", "TAKE_PROFIT", "TAKE_PROFIT_MARKET", "CONDITIONAL")
        if is_cond:
            trigger = stop_price if stop_price is not None else price
            if trigger is None:
                raise ExchangeError("OKX conditional order requires stop_price/trigger price")
            payload: dict[str, Any] = {
                "instId": inst,
                "tdMode": td_mode,
                "side": side_l,
                "ordType": "conditional",
                "sz": ct_str,
                "triggerPx": f"{float(trigger):g}",
                "orderPx": "-1",
                "reduceOnly": bool(reduce_only or close_position),
            }
            if cid:
                payload["algoClOrdId"] = cid
            rows = self._request("POST", "/api/v5/trade/order-algo", payload)
            first = self._first_ok(rows)
            oid = first.get("algoId") or first.get("ordId") or ""
            return NormalizedOrder(
                exchange=self.exchange_id, symbol=inst, order_id=str(oid or ""),
                side=side_l, order_type=ot, qty=base_qty_eff,
                price=float(trigger), reduce_only=bool(reduce_only or close_position),
                raw=first, client_order_id=cid,
                status=str(first.get("state") or first.get("ordStatus") or ""),
                stop_price=float(trigger), is_algo=True,
                stop_loss=bool(
                    ot in ("STOP", "STOP_MARKET")
                    and (reduce_only or close_position
                         or client_id_matches(cid, ("SET_SL_",)))
                ),
                close_position=close_position,
            )
        payload = {
            "instId": inst,
            "tdMode": td_mode,
            "side": side_l,
            "ordType": "market" if ot == "MARKET" else "limit",
            "sz": ct_str,
        }
        if payload["ordType"] == "limit":
            if price is None:
                raise ExchangeError("OKX limit order requires price")
            payload["px"] = f"{float(price):g}"
        if reduce_only or close_position:
            payload["reduceOnly"] = True
        if cid:
            payload["clOrdId"] = cid
        rows = self._request("POST", "/api/v5/trade/order", payload)
        first = self._first_ok(rows)
        return NormalizedOrder(
            exchange=self.exchange_id, symbol=inst,
            order_id=str(first.get("ordId", "") or ""),
            side=side_l, order_type=ot, qty=base_qty_eff,
            price=float(price) if price is not None else None,
            reduce_only=reduce_only, raw=first, client_order_id=cid,
            status=str(first.get("state") or first.get("ordStatus") or ""),
            close_position=close_position,
        )

    @staticmethod
    def _open_order_dict(row: dict[str, Any], symbol: str, *, is_algo: bool) -> dict[str, Any] | None:
        oid = row.get("algoId") if is_algo else row.get("ordId")
        if oid in (None, ""):
            oid = row.get("ordId") or row.get("algoId")
        if oid in (None, ""):
            return None
        cid = str(row.get("algoClOrdId") or row.get("clOrdId")
                  or row.get("clientOrderId") or "")
        merged = dict(row)
        merged["clientOrderId"] = cid
        merged["isAlgo"] = is_algo
        merged["orderId"] = oid
        stop_loss = classify_stop_loss(merged)
        raw_type = str(row.get("ordType") or row.get("type") or "").upper()
        conditional = is_algo or raw_type in (
            "CONDITIONAL", "STOP", "STOP_MARKET", "TAKE_PROFIT", "TAKE_PROFIT_MARKET",
        )
        if conditional:
            if stop_loss:
                otype = "STOP_MARKET"
            elif client_id_matches(cid, ("SET_TP1_", "SET_TP2_", "SET_TP_")):
                otype = "TAKE_PROFIT_MARKET"
            else:
                otype = "CONDITIONAL"
        else:
            otype = raw_type or "LIMIT"
        trigger = row.get("triggerPx") or row.get("stopPrice")
        px = row.get("orderPx") or row.get("px")
        return {
            "orderId": str(oid),
            "clientOrderId": cid,
            "side": normalize_side(row.get("side")),
            "type": otype,
            "price": px if px not in (None, "") else None,
            "stopPrice": trigger if trigger not in (None, "") else None,
            "origQty": row.get("sz") or row.get("origQty") or "",
            "reduceOnly": _truthy(row.get("reduceOnly")),
            "closePosition": False,
            "status": str(row.get("state") or row.get("status") or ""),
            "isAlgo": bool(is_algo),
            "stop_loss": bool(stop_loss),
            "orderFilter": "",
            "algoId": row.get("algoId") if is_algo else None,
            "raw": row,
        }

    def get_open_orders(self, symbol: str) -> list[dict[str, Any]]:
        inst = normalize_perp_symbol(symbol, self.exchange_id)
        out: list[dict[str, Any]] = []
        std = self._request("GET", "/api/v5/trade/orders-pending", {"instId": inst})
        for row in std or []:
            if isinstance(row, dict):
                item = self._open_order_dict(row, inst, is_algo=False)
                if item:
                    out.append(item)
        seen_algos: set[str] = set()
        for algo_type in ("conditional", "oco"):
            try:
                algos = self._request("GET", "/api/v5/trade/orders-algo-pending", {
                    "instId": inst, "instType": "SWAP", "ordType": algo_type,
                })
            except ExchangeError as exc:
                _LOG.warning("OKX algo pending query failed (%s %s): %s", inst, algo_type, exc)
                continue
            for row in algos or []:
                if not isinstance(row, dict):
                    continue
                item = self._open_order_dict(row, inst, is_algo=True)
                if item and item["orderId"] not in seen_algos:
                    seen_algos.add(item["orderId"])
                    out.append(item)
        return out

    def get_order(self, symbol: str, client_order_id: str) -> NormalizedOrder | None:
        cid = okx_client_order_id(client_order_id)
        if not cid:
            return None
        inst = normalize_perp_symbol(symbol, self.exchange_id)
        lookups = (
            ("/api/v5/trade/order", {"instId": inst, "clOrdId": cid}, False),
            ("/api/v5/trade/order-algo", {"instId": inst, "algoClOrdId": cid}, True),
        )
        for path, params, is_algo in lookups:
            try:
                rows = self._request("GET", path, params)
            except ExchangeError:
                continue
            if not rows or not isinstance(rows[0], dict):
                continue
            item = self._open_order_dict(rows[0], inst, is_algo=is_algo)
            if not item:
                continue
            return NormalizedOrder(
                exchange=self.exchange_id, symbol=inst, order_id=item["orderId"],
                side=item["side"], order_type=item["type"],
                qty=_num(item.get("origQty")), price=_num(item.get("price"), 0.0) or None,
                reduce_only=bool(item.get("reduceOnly")), raw=rows[0],
                client_order_id=cid, status=item.get("status") or "",
                stop_price=_num(item.get("stopPrice"), 0.0) or None,
                is_algo=bool(item.get("isAlgo")), stop_loss=bool(item.get("stop_loss")),
            )
        return None

    def get_daily_realized_pnl(self, since_ms: int, *, max_pages: int = 50) -> float:
        max_pages = max(1, min(200, int(max_pages)))
        cursor: str | None = None
        seen: set[tuple] = set()
        total = 0.0
        since_ms = int(since_ms)
        self.last_pnl_truncated = False
        for page_idx in range(max_pages):
            params: dict[str, Any] = {"limit": "100"}
            if cursor:
                params["after"] = cursor
            rows = self._request("GET", "/api/v5/account/bills", params)
            if not rows:
                break
            reached_older = False
            last_bill_id: str | None = None
            for idx, row in enumerate(rows):
                if not isinstance(row, dict):
                    continue
                bill_id = row.get("billId") or row.get("bill_id")
                ctime = row.get("cTime") or row.get("ts") or row.get("time")
                if bill_id not in (None, ""):
                    key = ("bill", str(bill_id))
                    last_bill_id = str(bill_id)
                else:
                    key = ("row", ctime, row.get("pnl"), row.get("instId"), row.get("type"), idx)
                if key in seen:
                    continue
                seen.add(key)
                try:
                    ctime_ms = int(float(ctime)) if ctime not in (None, "") else None
                except (TypeError, ValueError):
                    ctime_ms = None
                if ctime_ms is not None and ctime_ms < since_ms:
                    reached_older = True
                    continue
                try:
                    total += float(row.get("pnl") or 0.0)
                except (TypeError, ValueError):
                    pass
            if reached_older:
                break
            if not last_bill_id or last_bill_id == cursor:
                break
            if page_idx + 1 >= max_pages and len(rows) >= 100:
                self.last_pnl_truncated = True
            cursor = last_bill_id
        return total

    def cancel_all(self, symbol: str) -> dict[str, Any]:
        inst = normalize_perp_symbol(symbol, self.exchange_id)
        out: dict[str, Any] = {"standard": 0, "algo": 0, "canceled": 0, "errors": []}
        try:
            pending = self._request("GET", "/api/v5/trade/orders-pending", {"instId": inst})
        except ExchangeError as exc:
            pending = []
            out["errors"].append(str(exc))
        batch = [
            {"instId": inst, "ordId": o["ordId"]}
            for o in pending or []
            if isinstance(o, dict) and o.get("ordId")
        ]
        if batch:
            try:
                self._request("POST", "/api/v5/trade/cancel-batch-orders", batch)
                out["standard"] = len(batch)
            except ExchangeError as exc:
                out["errors"].append(str(exc))
        abatch: list[dict[str, Any]] = []
        seen_algos: set[str] = set()
        for algo_type in ("conditional", "oco"):
            try:
                algos = self._request("GET", "/api/v5/trade/orders-algo-pending", {
                    "instId": inst, "instType": "SWAP", "ordType": algo_type,
                })
            except ExchangeError as exc:
                out["errors"].append(f"{algo_type}: {exc}")
                continue
            for o in algos or []:
                if isinstance(o, dict) and o.get("algoId"):
                    aid = str(o["algoId"])
                    if aid not in seen_algos:
                        seen_algos.add(aid)
                        abatch.append({"instId": inst, "algoId": aid})
        if abatch:
            try:
                self._request("POST", "/api/v5/trade/cancel-algos", abatch)
                out["algo"] = len(abatch)
            except ExchangeError as exc:
                out["errors"].append(str(exc))
        out["canceled"] = int(out["standard"]) + int(out["algo"])
        return out

    def cancel_order(self, symbol: str, *, order_id: Any = None,
                     client_order_id: str | None = None, is_algo: bool = False,
                     order_filter: str | None = None) -> dict[str, Any]:
        inst = normalize_perp_symbol(symbol, self.exchange_id)
        if is_algo:
            cid = okx_client_order_id(client_order_id)
            item: dict[str, Any] = {"instId": inst}
            if order_id not in (None, ""):
                item["algoId"] = str(order_id)
            elif cid:
                item["algoClOrdId"] = cid
            else:
                return {"skipped": True}
            return {"algo": self._request("POST", "/api/v5/trade/cancel-algos", [item])}
        payload: dict[str, Any] = {"instId": inst}
        if order_id not in (None, ""):
            payload["ordId"] = str(order_id)
        elif client_order_id:
            payload["clOrdId"] = okx_client_order_id(client_order_id)
        else:
            return {"skipped": True}
        return {"standard": self._request("POST", "/api/v5/trade/cancel-order", payload)}


class BybitLinearAdapter(_PerpAdapterCommon):
    """Bybit V5 USDT Linear Perpetual adapter (Testnet + Live)."""

    exchange_id = "bybit"
    TESTNET_BASE = "https://api-testnet.bybit.com"
    LIVE_BASE = "https://api.bybit.com"

    def __init__(self, *, mode: str = "testnet", api_key: str, api_secret: str,
                 base_url: str | None = None, client: httpx.Client | None = None):
        self._init_common()
        self.mode = mode
        self.base_url = (base_url or (self.LIVE_BASE if mode == "live" else self.TESTNET_BASE)).rstrip("/")
        self.api_key = api_key.strip()
        self.api_secret = api_secret.strip()
        self._client = client or httpx.Client(timeout=httpx.Timeout(10, connect=5))

    def close(self) -> None:
        try:
            self._client.close()
        except Exception:
            pass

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

    def get_symbol_filters(self, symbol: str) -> dict[str, Any]:
        sym = normalize_perp_symbol(symbol, self.exchange_id)
        if sym in self._filters_cache:
            return self._filters_cache[sym]
        overrides: dict[str, Any] = {}
        try:
            res = self._request("GET", "/v5/market/instruments-info", {
                "category": "linear", "symbol": sym,
            })
            rows = res.get("list") or []
            row = rows[0] if rows and isinstance(rows[0], dict) else {}
            pf = row.get("priceFilter") or {}
            lf = row.get("lotSizeFilter") or {}
            if pf.get("tickSize"):
                overrides["tickSize"] = str(pf["tickSize"])
            if lf.get("qtyStep"):
                overrides["stepSize"] = str(lf["qtyStep"])
            if lf.get("minOrderQty"):
                overrides["minQty"] = _num(lf["minOrderQty"], 0.001)
        except Exception:
            pass
        flt = default_symbol_filters(sym, **overrides)
        self._filters_cache[sym] = flt
        return flt

    def get_ticker_price(self, symbol: str) -> float:
        sym = normalize_perp_symbol(symbol, self.exchange_id)
        res = self._request("GET", "/v5/market/tickers", {"category": "linear", "symbol": sym})
        rows = res.get("list") or []
        return _num(rows[0].get("lastPrice"), 0.0) if rows and isinstance(rows[0], dict) else 0.0

    def ensure_margin_and_leverage(self, symbol: str, *, leverage: int,
                                   margin_type: str = "ISOLATED") -> None:
        sym = normalize_perp_symbol(symbol, self.exchange_id)
        lev = str(int(leverage))
        try:
            self._request("POST", "/v5/position/switch-isolated", {
                "category": "linear", "symbol": sym,
                "tradeMode": 1 if str(margin_type).upper() == "ISOLATED" else 0,
                "buyLeverage": lev, "sellLeverage": lev,
            })
        except ExchangeError as exc:
            if "110026" not in str(exc) and "not modified" not in str(exc).lower():
                raise
        try:
            self._request("POST", "/v5/position/set-leverage", {
                "category": "linear", "symbol": sym,
                "buyLeverage": lev, "sellLeverage": lev,
            })
        except ExchangeError as exc:
            if "110043" not in str(exc) and "not modified" not in str(exc).lower():
                raise

    @staticmethod
    def _trigger_direction(side: str, order_type: str, closing: bool) -> int:
        is_tp = order_type in ("TAKE_PROFIT", "TAKE_PROFIT_MARKET")
        if closing:
            if is_tp:
                return 1 if side == "sell" else 2
            return 2 if side == "sell" else 1
        return 1 if side == "buy" else 2

    def place_order(self, *, symbol: str, side: str, order_type: str, qty: float,
                    price: float | None = None, reduce_only: bool = False,
                    client_order_id: str | None = "", stop_price: float | None = None,
                    close_position: bool = False,
                    working_type: str | None = None) -> NormalizedOrder:
        sym = normalize_perp_symbol(symbol, self.exchange_id)
        side_l = normalize_side(side)
        ot = str(order_type or "").upper()
        cid = bybit_order_link_id(client_order_id)
        closing = bool(reduce_only or close_position)
        is_cond = ot in ("STOP", "STOP_MARKET", "TAKE_PROFIT", "TAKE_PROFIT_MARKET", "CONDITIONAL")
        payload: dict[str, Any] = {
            "category": "linear",
            "symbol": sym,
            "side": "Buy" if side_l == "buy" else "Sell",
            "qty": f"{float(qty):g}",
            "reduceOnly": closing,
        }
        trigger = stop_price if stop_price is not None else (price if is_cond else None)
        if is_cond:
            if trigger is None:
                raise ExchangeError("Bybit conditional order requires stop_price/trigger price")
            payload["orderType"] = "Market"
            payload["triggerPrice"] = f"{float(trigger):g}"
            payload["triggerDirection"] = self._trigger_direction(side_l, ot, closing)
            payload["orderFilter"] = "StopOrder"
        else:
            payload["orderType"] = "Market" if ot == "MARKET" else "Limit"
            if payload["orderType"] == "Limit":
                if price is None:
                    raise ExchangeError("Bybit limit order requires price")
                payload["price"] = f"{float(price):g}"
        if cid:
            payload["orderLinkId"] = cid
        res = self._request("POST", "/v5/order/create", payload)
        stop_loss = bool(
            is_cond and ot in ("STOP", "STOP_MARKET")
            and (closing or client_id_matches(cid, ("SET_SL_",)))
        )
        return NormalizedOrder(
            exchange=self.exchange_id, symbol=sym,
            order_id=str(res.get("orderId", "") or ""),
            side=side_l, order_type=ot, qty=_num(qty),
            price=float(price) if price is not None else None,
            reduce_only=closing, raw=res, client_order_id=cid,
            status=str(res.get("orderStatus") or ""),
            stop_price=float(trigger) if trigger is not None else None,
            is_algo=is_cond, stop_loss=stop_loss, close_position=close_position,
        )

    @staticmethod
    def _open_order_dict(row: dict[str, Any], symbol: str, order_filter: str = "") -> dict[str, Any] | None:
        oid = row.get("orderId") or row.get("orderLinkId")
        if oid in (None, ""):
            return None
        cid = str(row.get("orderLinkId") or row.get("clientOrderId") or "")
        trigger = row.get("triggerPrice") or ""
        row_filter = str(row.get("orderFilter") or order_filter or "")
        merged = dict(row)
        merged["clientOrderId"] = cid
        merged["isAlgo"] = bool(
            trigger or row_filter in ("StopOrder", "tpslOrder")
            or str(row.get("orderFilter") or "") in ("StopOrder", "tpslOrder")
        )
        merged["orderId"] = oid
        stop_loss = classify_stop_loss(merged)
        raw_type = str(row.get("orderType") or "").upper()
        if merged["isAlgo"] or trigger:
            if stop_loss:
                otype = "STOP_MARKET" if raw_type == "MARKET" else "STOP"
            elif client_id_matches(cid, ("SET_TP1_", "SET_TP2_", "SET_TP_")):
                otype = "TAKE_PROFIT_MARKET" if raw_type == "MARKET" else "TAKE_PROFIT"
            else:
                otype = "STOP_MARKET" if raw_type == "MARKET" else "STOP"
        else:
            otype = raw_type or "LIMIT"
        return {
            "orderId": str(oid),
            "clientOrderId": cid,
            "side": normalize_side(row.get("side")),
            "type": otype,
            "price": row.get("price") if row.get("price") not in (None, "") else None,
            "stopPrice": trigger if trigger not in (None, "") else None,
            "origQty": row.get("qty") or row.get("origQty") or "",
            "reduceOnly": _truthy(row.get("reduceOnly")),
            "closePosition": False,
            "status": str(row.get("orderStatus") or row.get("status") or ""),
            "isAlgo": bool(merged["isAlgo"]),
            "stop_loss": bool(stop_loss),
            "orderFilter": row_filter,
            "raw": row,
        }

    def get_open_orders(self, symbol: str) -> list[dict[str, Any]]:
        sym = normalize_perp_symbol(symbol, self.exchange_id)
        by_id: dict[str, dict[str, Any]] = {}
        errors: list[str] = []
        for order_filter in ("Order", "StopOrder"):
            try:
                res = self._request("GET", "/v5/order/realtime", {
                    "category": "linear", "symbol": sym,
                    "orderFilter": order_filter, "limit": "50",
                })
            except ExchangeError as exc:
                errors.append(str(exc))
                continue
            rows = res.get("list") if isinstance(res, dict) else (res or [])
            for row in rows or []:
                if not isinstance(row, dict):
                    continue
                item = self._open_order_dict(row, sym, order_filter)
                if item:
                    by_id[item["orderId"]] = item
        if errors and not by_id:
            raise ExchangeError(errors[0])
        return list(by_id.values())

    def get_order(self, symbol: str, client_order_id: str) -> NormalizedOrder | None:
        cid = bybit_order_link_id(client_order_id)
        if not cid:
            return None
        sym = normalize_perp_symbol(symbol, self.exchange_id)
        for path in ("/v5/order/realtime", "/v5/order/history"):
            try:
                res = self._request("GET", path, {
                    "category": "linear", "symbol": sym, "orderLinkId": cid,
                })
            except ExchangeError:
                continue
            rows = res.get("list") if isinstance(res, dict) else (res or [])
            if not rows or not isinstance(rows[0], dict):
                continue
            item = self._open_order_dict(rows[0], sym, str(rows[0].get("orderFilter") or ""))
            if not item:
                continue
            return NormalizedOrder(
                exchange=self.exchange_id, symbol=sym, order_id=item["orderId"],
                side=item["side"], order_type=item["type"],
                qty=_num(item.get("origQty")), price=_num(item.get("price"), 0.0) or None,
                reduce_only=bool(item.get("reduceOnly")), raw=rows[0],
                client_order_id=cid, status=item.get("status") or "",
                stop_price=_num(item.get("stopPrice"), 0.0) or None,
                is_algo=bool(item.get("isAlgo")), stop_loss=bool(item.get("stop_loss")),
            )
        return None

    def get_daily_realized_pnl(self, since_ms: int, *, max_pages: int = 50) -> float:
        max_pages = max(1, min(200, int(max_pages)))
        cursor: str | None = None
        seen: set[tuple] = set()
        total = 0.0
        self.last_pnl_truncated = False
        for page_idx in range(max_pages):
            params: dict[str, Any] = {
                "category": "linear", "limit": "100", "startTime": str(int(since_ms)),
            }
            if cursor:
                params["cursor"] = cursor
            res = self._request("GET", "/v5/position/closed-pnl", params)
            rows = res.get("list") if isinstance(res, dict) else []
            if not rows:
                break
            added = 0
            for row in rows:
                if not isinstance(row, dict):
                    continue
                key = (
                    row.get("orderId"), row.get("createdTime"),
                    row.get("closedPnl"), row.get("qty"), row.get("symbol"),
                )
                if key == (None, None, None, None, None) or key in seen:
                    continue
                seen.add(key)
                ct = row.get("createdTime") or row.get("updatedTime")
                try:
                    ct_ms = int(float(ct)) if ct not in (None, "") else None
                except (TypeError, ValueError):
                    ct_ms = None
                if ct_ms is not None and ct_ms < int(since_ms):
                    continue
                try:
                    total += float(row.get("closedPnl") or 0.0)
                except (TypeError, ValueError):
                    pass
                added += 1
            if added == 0:
                break
            next_cursor = res.get("nextPageCursor") if isinstance(res, dict) else None
            if not next_cursor or next_cursor == cursor:
                break
            if page_idx + 1 >= max_pages:
                self.last_pnl_truncated = True
            cursor = str(next_cursor)
        return total

    def cancel_all(self, symbol: str) -> dict[str, Any]:
        sym = normalize_perp_symbol(symbol, self.exchange_id)
        results: dict[str, Any] = {}
        errors: list[str] = []
        for order_filter in ("Order", "StopOrder"):
            try:
                results[order_filter] = self._request("POST", "/v5/order/cancel-all", {
                    "category": "linear", "symbol": sym, "orderFilter": order_filter,
                })
            except ExchangeError as exc:
                errors.append(f"{order_filter}: {exc}")
        return {"results": results, "filters": list(results.keys()),
                "canceled": len(results), "errors": errors}

    def cancel_order(self, symbol: str, *, order_id: Any = None,
                     client_order_id: str | None = None, is_algo: bool = False,
                     order_filter: str | None = None) -> dict[str, Any]:
        sym = normalize_perp_symbol(symbol, self.exchange_id)
        payload: dict[str, Any] = {"category": "linear", "symbol": sym}
        if order_id not in (None, ""):
            payload["orderId"] = str(order_id)
        elif client_order_id:
            payload["orderLinkId"] = bybit_order_link_id(client_order_id)
        else:
            return {"skipped": True}
        if is_algo:
            payload["orderFilter"] = order_filter or "StopOrder"
        elif order_filter in ("StopOrder", "tpslOrder"):
            payload["orderFilter"] = order_filter
        return self._request("POST", "/v5/order/cancel", payload)


class HyperliquidAdapter(_PerpAdapterCommon):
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
        self._init_common()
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
                    client_order_id: str | None = "", stop_price: float | None = None,
                    close_position: bool = False,
                    working_type: str | None = None) -> NormalizedOrder:
        coin = normalize_perp_symbol(symbol, self.exchange_id)
        side_l = normalize_side(side)
        is_algo = str(order_type).upper() in ("STOP", "STOP_MARKET", "TAKE_PROFIT", "TAKE_PROFIT_MARKET")
        trigger = stop_price if stop_price is not None else price
        limit_px = price if not is_algo else trigger
        action = {
            "type": "order",
            "orders": [{
                "coin": coin,
                "is_buy": side_l == "buy",
                "sz": f"{float(qty):g}",
                "limit_px": f"{float(limit_px):g}" if limit_px is not None else "0",
                "order_type": {
                    "trigger": {
                        "triggerPx": f"{float(trigger):g}" if trigger is not None else "0",
                        "isMarket": True,
                        "tpsl": "tp" if "TAKE_PROFIT" in str(order_type).upper() else "sl",
                    }
                } if is_algo else {
                    "limit": {"tif": "Ioc" if str(order_type).upper() == "MARKET" else "Gtc"}
                },
                "reduce_only": bool(reduce_only or close_position),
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
            side=side_l, order_type=str(order_type).upper(), qty=_num(qty), price=price,
            reduce_only=reduce_only, raw=res if isinstance(res, dict) else {"raw": res},
            client_order_id=str(client_order_id or ""), is_algo=is_algo,
            stop_price=float(trigger) if is_algo and trigger is not None else None,
            stop_loss=bool(is_algo and "STOP" in str(order_type).upper()),
            close_position=close_position,
        )

    def get_order(self, symbol: str, client_order_id: str) -> NormalizedOrder | None:
        return None

    def get_open_orders(self, symbol: str) -> list[dict[str, Any]]:
        coin = normalize_perp_symbol(symbol, self.exchange_id)
        orders = self._post("/info", {"type": "openOrders", "user": self.wallet_address}) or []
        out: list[dict[str, Any]] = []
        for o in orders:
            if not isinstance(o, dict) or str(o.get("coin", "")).upper() != coin:
                continue
            item = {
                "orderId": str(o.get("oid", "")),
                "clientOrderId": str(o.get("cloid") or ""),
                "side": normalize_side(o.get("side")),
                "type": str(o.get("orderType") or "LIMIT").upper(),
                "price": o.get("limitPx"),
                "stopPrice": o.get("triggerPx"),
                "origQty": o.get("sz"),
                "reduceOnly": _truthy(o.get("reduceOnly")),
                "closePosition": False,
                "status": "OPEN",
                "isAlgo": bool(o.get("isTrigger")),
                "stop_loss": classify_stop_loss(o),
                "raw": o,
            }
            out.append(item)
        return out

    def get_daily_realized_pnl(self, since_ms: int, *, max_pages: int = 50) -> float:
        return 0.0

    def cancel_all(self, symbol: str) -> dict[str, Any]:
        coin = normalize_perp_symbol(symbol, self.exchange_id)
        orders = self._post("/info", {"type": "openOrders", "user": self.wallet_address}) or []
        cancels = [{"coin": coin, "oid": o["oid"]} for o in orders if str(o.get("coin", "")).upper() == coin]
        if not cancels:
            return {"canceled": 0}
        res = self._signed_action({"type": "cancel", "cancels": cancels})
        return {"canceled": len(cancels), "raw": res}

    def cancel_order(self, symbol: str, *, order_id: Any = None,
                     client_order_id: str | None = None, is_algo: bool = False,
                     order_filter: str | None = None) -> dict[str, Any]:
        coin = normalize_perp_symbol(symbol, self.exchange_id)
        if order_id in (None, ""):
            return {"skipped": True}
        res = self._signed_action({"type": "cancel", "cancels": [{"coin": coin, "oid": order_id}]})
        return {"canceled": 1, "raw": res}


EXCHANGE_REGISTRY = [
    {"id": "binance", "name": "Binance USDT-M Futures", "testnet": True, "live": True,
     "type": "CEX", "execution_wired": True, "status": "live_wired"},
    {"id": "okx", "name": "OKX V5 Perpetual Swap", "testnet": True, "live": True,
     "type": "CEX", "execution_wired": True, "status": "live_wired"},
    {"id": "bybit", "name": "Bybit V5 Linear Perpetual", "testnet": True, "live": True,
     "type": "CEX", "execution_wired": True, "status": "live_wired"},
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
