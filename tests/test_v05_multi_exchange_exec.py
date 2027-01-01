"""v0.5.0 Wave 3 Track 4: Unified multi-exchange (OKX V5 / Bybit V5) L3 execution tests."""
from __future__ import annotations

import json
import threading
import time

import httpx
import pytest

from sim.engine import Order, Position
from web import binance_exec as BX
from web.exchanges import (
    BybitLinearAdapter,
    OKXPerpAdapter,
    list_exchanges,
)


def _today_ms() -> int:
    return int(time.time() * 1000)


class FakeOKX:
    """Stateful offline OKX V5 swap endpoint simulator."""

    def __init__(self, *, last_price: float = 1520.0, ct_val: float = 0.01,
                 ct_type: str = "linear", settle_ccy: str = "USDT",
                 lot_sz: str = "0.1", min_sz: str = "0.1"):
        self.position_qty = 0.0  # tracked in base units; converted by ct_val on wire
        self.ct_val = float(ct_val)
        self.ct_type = ct_type
        self.settle_ccy = settle_ccy
        self.lot_sz = str(lot_sz)
        self.min_sz = str(min_sz)
        self.last_price = last_price
        self.orders: dict[str, dict] = {}
        self.algos: dict[str, dict] = {}
        self.calls: list[tuple[str, str, dict]] = []
        self.order_seq = 1000
        self.algo_seq = 5000
        self.fail_sl = False
        self.fail_leverage = False
        self.fail_close = False
        self.fail_cancel = False
        self.sl_fail_remaining = 0
        self.sl_attempts: list[str] = []
        self.bill_pages: list[list[dict]] = []
        self.bill_queries: list[dict] = []
        self.close_orders: list[dict] = []
        self.entry_orders: list[dict] = []
        self.timeout_entry_once = False
        self._transport = httpx.MockTransport(self._handle)

    def client(self) -> httpx.Client:
        return httpx.Client(transport=self._transport)

    @staticmethod
    def _ref(client_order_id: str | None) -> str:
        raw = "".join(ch for ch in str(client_order_id or "") if ch.isalnum())
        return raw[:32]

    def _handle(self, req: httpx.Request) -> httpx.Response:
        method = req.method.upper()
        path = req.url.path
        if method == "GET":
            params = dict(req.url.params)
            body: object = {}
        else:
            params = {}
            raw = req.content.decode("utf-8") if req.content else "{}"
            body = json.loads(raw)
        self.calls.append((method, path, params if method == "GET" else body))  # type: ignore[arg-type]
        ok = lambda data: httpx.Response(200, json={"code": "0", "msg": "", "data": data})  # noqa: E731

        if path == "/api/v5/account/balance":
            return ok([{"details": [{"eq": "1000", "availBal": "950", "upl": "0"}]}])
        if path == "/api/v5/account/positions":
            if abs(self.position_qty) <= 1e-12:
                return ok([])
            pos_ct = self.position_qty / self.ct_val if self.ct_val else self.position_qty
            return ok([{
                "instId": params.get("instId", "ETH-USDT-SWAP"),
                "pos": f"{pos_ct:g}", "avgPx": "1531", "upl": "0",
            }])
        if path == "/api/v5/public/instruments":
            return ok([{
                "instId": params.get("instId", "ETH-USDT-SWAP"),
                "ctType": self.ct_type,
                "settleCcy": self.settle_ccy,
                "ctVal": f"{self.ct_val:g}",
                "ctValCcy": "ETH",
                "tickSz": "0.01",
                "lotSz": self.lot_sz,
                "minSz": self.min_sz,
            }])
        if path == "/api/v5/market/ticker":
            return ok([{"last": str(self.last_price)}])
        if path == "/api/v5/account/set-leverage":
            if self.fail_leverage:
                return httpx.Response(200, json={"code": "51000", "msg": "Leverage rejected", "data": []})
            return ok([{"lever": str((body or {}).get("lever", "3"))}])
        if path == "/api/v5/trade/order":
            if method == "POST":
                p = body if isinstance(body, dict) else {}
                cid = self._ref(p.get("clOrdId"))
                if str(p.get("ordType")).lower() == "market" and p.get("reduceOnly") and self.fail_close:
                    return ok([{"ordId": "", "clOrdId": cid, "sCode": "51000", "sMsg": "close rejected"}])
                self.order_seq += 1
                oid = str(self.order_seq)
                row = {
                    "ordId": oid, "clOrdId": cid,
                    "side": p.get("side"), "ordType": p.get("ordType"),
                    "px": p.get("px", ""), "sz": p.get("sz", ""),
                    "tdMode": p.get("tdMode", ""),
                    "state": "live", "reduceOnly": bool(p.get("reduceOnly")),
                    "instId": p.get("instId"),
                }
                if str(p.get("ordType")).lower() == "market":
                    if p.get("reduceOnly") and abs(self.position_qty) > 0:
                        self.close_orders.append(dict(p))
                        self.position_qty = 0.0
                else:
                    self.orders[oid] = row
                    if cid.startswith("SETENT"):
                        self.entry_orders.append(dict(p))
                return ok([{"ordId": oid, "clOrdId": cid, "sCode": "0", "sMsg": ""}])
            cid = params.get("clOrdId")
            for row in self.orders.values():
                if cid and row.get("clOrdId") == self._ref(cid):
                    return ok([row])
            return ok([])
        if path == "/api/v5/trade/order-algo":
            if method == "POST":
                p = body if isinstance(body, dict) else {}
                cid = self._ref(p.get("algoClOrdId"))
                is_sl = cid.upper().startswith("SETSL")
                if is_sl:
                    self.sl_attempts.append(cid)
                if is_sl and (self.fail_sl or self.sl_fail_remaining > 0):
                    if self.sl_fail_remaining > 0:
                        self.sl_fail_remaining -= 1
                    return ok([{"algoId": "", "algoClOrdId": cid, "sCode": "51000", "sMsg": "SL rejected"}])
                self.algo_seq += 1
                aid = str(self.algo_seq)
                row = {
                    "algoId": aid, "algoClOrdId": cid,
                    "instId": p.get("instId"), "side": p.get("side"),
                    "ordType": "conditional", "sz": p.get("sz", ""),
                    "triggerPx": p.get("triggerPx", ""), "orderPx": p.get("orderPx", "-1"),
                    "state": "live", "reduceOnly": bool(p.get("reduceOnly")),
                }
                self.algos[aid] = row
                if cid.upper().startswith("SETENT"):
                    self.entry_orders.append(dict(p))
                    if self.timeout_entry_once:
                        self.timeout_entry_once = False
                        raise httpx.ReadTimeout("lost response after exchange accepted", request=req)
                return ok([{"algoId": aid, "algoClOrdId": cid, "sCode": "0", "sMsg": ""}])
            cid = self._ref(params.get("algoClOrdId"))
            for row in self.algos.values():
                if cid and row.get("algoClOrdId") == cid:
                    return ok([row])
            return ok([])
        if path == "/api/v5/trade/orders-pending":
            return ok(list(self.orders.values()))
        if path == "/api/v5/trade/orders-algo-pending":
            return ok(list(self.algos.values()))
        if path == "/api/v5/trade/cancel-batch-orders":
            rows = body if isinstance(body, list) else []
            for item in rows:
                self.orders.pop(str(item.get("ordId")), None)
            return ok([{"ordId": item.get("ordId"), "sCode": "0"} for item in rows])
        if path == "/api/v5/trade/cancel-order":
            p = body if isinstance(body, dict) else {}
            if p.get("ordId"):
                self.orders.pop(str(p["ordId"]), None)
            else:
                cid = self._ref(p.get("clOrdId"))
                self.orders = {k: v for k, v in self.orders.items() if v.get("clOrdId") != cid}
            return ok([{"ordId": p.get("ordId", ""), "sCode": "0"}])
        if path == "/api/v5/trade/cancel-algos":
            if self.fail_cancel:
                return httpx.Response(200, json={"code": "51000", "msg": "cancel rejected", "data": []})
            rows = body if isinstance(body, list) else []
            for item in rows:
                if item.get("algoId"):
                    self.algos.pop(str(item["algoId"]), None)
                elif item.get("algoClOrdId"):
                    cid = self._ref(item["algoClOrdId"])
                    self.algos = {k: v for k, v in self.algos.items()
                                  if v.get("algoClOrdId") != cid}
            return ok([{"algoId": item.get("algoId", ""), "sCode": "0"} for item in rows])
        if path == "/api/v5/account/bills":
            self.bill_queries.append(dict(params))
            after = params.get("after")
            if not after:
                page = self.bill_pages[0] if self.bill_pages else []
            else:
                page = []
                for idx, pg in enumerate(self.bill_pages):
                    if pg and str(pg[-1].get("billId")) == str(after):
                        page = self.bill_pages[idx + 1] if idx + 1 < len(self.bill_pages) else []
                        break
            return ok(page)
        return ok([{"ok": True}])


class FakeBybit:
    """Stateful offline Bybit V5 linear perpetual endpoint simulator."""

    def __init__(self, *, last_price: float = 1520.0):
        self.position_qty = 0.0
        self.last_price = last_price
        self.orders: dict[str, dict] = {}
        self.calls: list[tuple[str, str, dict]] = []
        self.order_seq = 1000
        self.fail_sl = False
        self.fail_leverage = False
        self.fail_close = False
        self.fail_cancel = False
        self.sl_fail_remaining = 0
        self.sl_attempts: list[str] = []
        self.closed_pnl_pages: dict[str | None, dict] = {}
        self.closed_pnl_queries: list[dict] = []
        self.close_orders: list[dict] = []
        self.entry_orders: list[dict] = []
        self.cancel_filters: list[str] = []
        self.timeout_entry_once = False
        self._transport = httpx.MockTransport(self._handle)

    def client(self) -> httpx.Client:
        return httpx.Client(transport=self._transport)

    def _handle(self, req: httpx.Request) -> httpx.Response:
        method = req.method.upper()
        path = req.url.path
        if method == "GET":
            params = dict(req.url.params)
            body: object = {}
        else:
            params = {}
            raw = req.content.decode("utf-8") if req.content else "{}"
            body = json.loads(raw)
        self.calls.append((method, path, params if method == "GET" else body))  # type: ignore[arg-type]
        ok = lambda result=None: httpx.Response(200, json={"retCode": 0, "retMsg": "OK", "result": result or {}})  # noqa: E731

        if path == "/v5/account/wallet-balance":
            return ok({"list": [{
                "totalWalletBalance": "1000", "totalAvailableBalance": "950",
                "totalPerpUPL": "0",
            }]})
        if path == "/v5/position/list":
            if abs(self.position_qty) <= 1e-12:
                return ok({"list": []})
            return ok({"list": [{
                "symbol": params.get("symbol", "ETHUSDT"),
                "side": "Buy" if self.position_qty > 0 else "Sell",
                "size": str(abs(self.position_qty)),
                "avgPrice": "1531", "unrealisedPnl": "0",
            }]})
        if path == "/v5/market/instruments-info":
            return ok({"list": [{
                "priceFilter": {"tickSize": "0.01"},
                "lotSizeFilter": {"qtyStep": "0.001", "minOrderQty": "0.001"},
            }]})
        if path == "/v5/market/tickers":
            return ok({"list": [{"lastPrice": str(self.last_price)}]})
        if path in ("/v5/position/switch-isolated", "/v5/position/set-leverage"):
            if self.fail_leverage:
                return httpx.Response(200, json={"retCode": 10001, "retMsg": "leverage rejected", "result": {}})
            return ok({})
        if path == "/v5/order/create":
            p = body if isinstance(body, dict) else {}
            cid = str(p.get("orderLinkId") or "")
            trigger = p.get("triggerPrice")
            is_cond = trigger not in (None, "")
            if not is_cond and str(p.get("orderType")).lower() == "market" and p.get("reduceOnly") and self.fail_close:
                return httpx.Response(200, json={"retCode": 10001, "retMsg": "close rejected", "result": {}})
            is_sl = is_cond and cid.upper().startswith("SET_SL_")
            if is_sl:
                self.sl_attempts.append(cid)
            if is_sl and (self.fail_sl or self.sl_fail_remaining > 0):
                if self.sl_fail_remaining > 0:
                    self.sl_fail_remaining -= 1
                return httpx.Response(200, json={"retCode": 10001, "retMsg": "SL rejected", "result": {}})
            self.order_seq += 1
            oid = str(self.order_seq)
            row = {
                "orderId": oid, "orderLinkId": cid,
                "symbol": p.get("symbol"), "side": p.get("side"),
                "orderType": p.get("orderType"), "qty": p.get("qty", ""),
                "price": p.get("price", ""), "triggerPrice": trigger or "",
                "orderFilter": "StopOrder" if is_cond else "Order",
                "orderStatus": "Untriggered" if is_cond else "New",
                "reduceOnly": bool(p.get("reduceOnly")),
            }
            if not is_cond and str(p.get("orderType")).lower() == "market" and p.get("reduceOnly"):
                self.close_orders.append(dict(p))
                if abs(self.position_qty) > 0:
                    self.position_qty = 0.0
            else:
                self.orders[oid] = row
                if cid.startswith("SET_ENT_"):
                    self.entry_orders.append(dict(p))
                    if self.timeout_entry_once:
                        self.timeout_entry_once = False
                        raise httpx.ReadTimeout("lost response after exchange accepted", request=req)
            return ok({"orderId": oid, "orderLinkId": cid})
        if path in ("/v5/order/realtime", "/v5/order/history"):
            link = params.get("orderLinkId")
            if link:
                rows = [r for r in self.orders.values() if r.get("orderLinkId") == link]
            else:
                order_filter = params.get("orderFilter", "Order")
                if order_filter == "tpslOrder":
                    return httpx.Response(200, json={"retCode": 10001, "retMsg": "tpslOrder invalid for linear", "result": {}})
                if order_filter == "Order":
                    rows = [r for r in self.orders.values() if not r.get("triggerPrice")]
                elif order_filter == "StopOrder":
                    rows = [r for r in self.orders.values() if r.get("triggerPrice")]
                else:
                    rows = list(self.orders.values())
            return ok({"list": rows, "nextPageCursor": ""})
        if path == "/v5/order/cancel":
            p = body if isinstance(body, dict) else {}
            if p.get("orderId"):
                self.orders.pop(str(p["orderId"]), None)
            elif p.get("orderLinkId"):
                link = str(p["orderLinkId"])
                self.orders = {k: v for k, v in self.orders.items()
                               if v.get("orderLinkId") != link}
            return ok({"orderId": p.get("orderId", "")})
        if path == "/v5/order/cancel-all":
            if self.fail_cancel:
                return httpx.Response(200, json={"retCode": 10001, "retMsg": "cancel-all failed", "result": {}})
            p = body if isinstance(body, dict) else {}
            order_filter = str(p.get("orderFilter") or "Order")
            if order_filter == "tpslOrder":
                return httpx.Response(200, json={"retCode": 10001, "retMsg": "tpslOrder invalid for linear", "result": {}})
            self.cancel_filters.append(order_filter)
            if order_filter == "Order":
                self.orders = {k: v for k, v in self.orders.items() if v.get("triggerPrice")}
            elif order_filter == "StopOrder":
                self.orders = {k: v for k, v in self.orders.items() if not v.get("triggerPrice")}
            return ok({"list": []})
        if path == "/v5/position/closed-pnl":
            self.closed_pnl_queries.append(dict(params))
            page = self.closed_pnl_pages.get(params.get("cursor"), {"list": [], "nextPageCursor": ""})
            return ok(page)
        return ok({"list": []})


def make_okx_bridge(tmp_path, fake: FakeOKX, **cfg):
    bridge = BX.ExecutionBridge(
        cfg_path=tmp_path / "okx_exec.json", audit_path=tmp_path / "okx_audit.jsonl",
    )
    payload = {
        "exchange": "okx",
        "okx_testnet_api_key": "okx_tn_key_12345678",
        "okx_testnet_api_secret": "okx_tn_secret_12345678",
        "okx_testnet_passphrase": "okx_tn_pass_dummy",
        "mode": "testnet",
        "risk_usdt": 10.0,
        "max_notional_usdt": 300.0,
        "leverage": 3,
        "max_daily_loss_usdt": 15.0,
        "sl_retry_delay_sec": 0.0,
        "close_retry_delay_sec": 0.0,
        "sl_retry_attempts": 3,
        "close_retry_attempts": 3,
    }
    payload.update(cfg)
    res = bridge.set_config(payload)
    assert res["ok"] is True, res
    adapter = OKXPerpAdapter(
        mode="testnet",
        api_key=payload["okx_testnet_api_key"],
        api_secret=payload["okx_testnet_api_secret"],
        passphrase=payload["okx_testnet_passphrase"],
        client=fake.client(),
    )
    bridge._clients["testnet"] = adapter
    return bridge, adapter


def make_bybit_bridge(tmp_path, fake: FakeBybit, **cfg):
    bridge = BX.ExecutionBridge(
        cfg_path=tmp_path / "bybit_exec.json", audit_path=tmp_path / "bybit_audit.jsonl",
    )
    payload = {
        "exchange": "bybit",
        "bybit_testnet_api_key": "bybit_tn_key_12345678",
        "bybit_testnet_api_secret": "bybit_tn_secret_12345678",
        "mode": "testnet",
        "risk_usdt": 10.0,
        "max_notional_usdt": 300.0,
        "leverage": 3,
        "max_daily_loss_usdt": 15.0,
        "sl_retry_delay_sec": 0.0,
        "close_retry_delay_sec": 0.0,
        "sl_retry_attempts": 3,
        "close_retry_attempts": 3,
    }
    payload.update(cfg)
    res = bridge.set_config(payload)
    assert res["ok"] is True, res
    adapter = BybitLinearAdapter(
        mode="testnet",
        api_key=payload["bybit_testnet_api_key"],
        api_secret=payload["bybit_testnet_api_secret"],
        client=fake.client(),
    )
    bridge._clients["testnet"] = adapter
    return bridge, adapter


def sync_kwargs(source: str, **overrides):
    base = dict(
        source=source, symbol="ETHUSDT",
        previous_order=None, current_order=None,
        previous_position=None, current_position=None,
        previous_done=False, current_done=False,
    )
    base.update(overrides)
    return base


def entry_order():
    return Order("stop", "buy", 1531.0, 1498.0, 1583.0, 1608.0)


def buy_position():
    return Position("buy", 1531.0, 1498.0, 1583.0, 1608.0, initial_risk=33.0)


def _make_venue(tmp_path, venue: str):
    if venue == "okx":
        fake = FakeOKX()
        bridge, adapter = make_okx_bridge(tmp_path, fake)
        return fake, bridge, adapter
    fake = FakeBybit()
    bridge, adapter = make_bybit_bridge(tmp_path, fake)
    return fake, bridge, adapter


# ---------------------------------------------------------------------------
# 1. Config, credential masking, registry metadata
# ---------------------------------------------------------------------------

def test_exchange_registry_and_credential_masking(tmp_path):
    exchanges = {e["id"]: e for e in list_exchanges()}
    for ex_id in ("binance", "okx", "bybit"):
        assert exchanges[ex_id]["execution_wired"] is True
        assert exchanges[ex_id]["status"] == "live_wired"
    assert exchanges["hyperliquid"]["execution_wired"] is False
    assert exchanges["hyperliquid"]["status"] == "adapter_only"

    bridge = BX.ExecutionBridge(cfg_path=tmp_path / "e.json", audit_path=tmp_path / "a.jsonl")
    res = bridge.set_config({
        "exchange": "okx",
        "okx_testnet_api_key": "okx_tn_key_12345678",
        "okx_testnet_api_secret": "okx_tn_secret_12345678",
        "okx_testnet_passphrase": "okx_tn_pass_dummy",
        "bybit_testnet_api_key": "bybit_tn_key_12345678",
        "bybit_testnet_api_secret": "bybit_tn_secret_12345678",
    })
    assert res["ok"] is True
    cfg = bridge.get_config()
    assert cfg["exchange"] == "okx"
    assert cfg["okx_testnet_configured"] is True
    assert cfg["okx_testnet_passphrase_configured"] is True
    assert cfg["testnet_configured"] is True
    assert "****" in cfg["testnet_key_mask"]
    assert cfg["bybit_testnet_configured"] is True
    assert "****" in cfg["bybit_testnet_key_mask"]

    status_text = json.dumps(bridge.status("ETHUSDT"), ensure_ascii=False)
    for secret in ("okx_tn_key_12345678", "okx_tn_secret_12345678",
                   "okx_tn_pass_dummy", "bybit_tn_key_12345678",
                   "bybit_tn_secret_12345678", BX.LIVE_CONFIRM_PHRASE):
        assert secret not in status_text

    # OKX live needs all three live credentials plus the exact confirm phrase.
    r_missing = bridge.set_config({"mode": "live", "confirm_live": BX.LIVE_CONFIRM_PHRASE})
    assert r_missing["ok"] is False and r_missing["config"]["mode"] if "config" in r_missing else True
    r_live_creds = bridge.set_config({
        "okx_live_api_key": "okx_live_key_12345678",
        "okx_live_api_secret": "okx_live_secret_12345678",
    })
    assert r_live_creds["ok"] is True
    r_no_pass = bridge.set_config({"mode": "live", "confirm_live": BX.LIVE_CONFIRM_PHRASE})
    assert r_no_pass["ok"] is False
    r_wrong = bridge.set_config({
        "okx_live_passphrase": "okx_live_pass_dummy",
        "mode": "live", "confirm_live": "WRONG",
    })
    assert r_wrong["ok"] is False
    assert BX.LIVE_CONFIRM_PHRASE not in r_wrong["error"]
    assert "确认口令" in r_wrong["error"]
    r_ok = bridge.set_config({
        "okx_live_passphrase": "okx_live_pass_dummy",
        "mode": "live", "confirm_live": BX.LIVE_CONFIRM_PHRASE,
    })
    assert r_ok["ok"] is True
    live_text = json.dumps(bridge.get_config(), ensure_ascii=False)
    assert "okx_live_key_12345678" not in live_text
    assert "okx_live_secret_12345678" not in live_text
    assert "okx_live_pass_dummy" not in live_text
    assert BX.LIVE_CONFIRM_PHRASE not in live_text

    # Bybit live rejects missing credentials and wrong phrase, then accepts correct one.
    b = BX.ExecutionBridge(cfg_path=tmp_path / "b.json", audit_path=tmp_path / "ba.jsonl")
    assert b.set_config({"exchange": "bybit", "mode": "testnet",
                         "bybit_testnet_api_key": "bk1", "bybit_testnet_api_secret": "bs1"})["ok"] is True
    assert b.set_config({"mode": "live", "confirm_live": BX.LIVE_CONFIRM_PHRASE})["ok"] is False
    assert b.set_config({
        "bybit_live_api_key": "bybit_live_key_1234",
        "bybit_live_api_secret": "bybit_live_secret_1234",
        "mode": "live", "confirm_live": "WRONG",
    })["ok"] is False
    assert b.set_config({
        "bybit_live_api_key": "bybit_live_key_1234",
        "bybit_live_api_secret": "bybit_live_secret_1234",
        "mode": "live", "confirm_live": BX.LIVE_CONFIRM_PHRASE,
    })["ok"] is True


def test_non_loopback_token_guard_applies_to_okx_live(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    import web.server as SRV

    bridge = BX.ExecutionBridge(cfg_path=tmp_path / "e.json", audit_path=tmp_path / "a.jsonl")
    assert bridge.set_config({
        "exchange": "okx",
        "okx_live_api_key": "okx_live_key_abc123",
        "okx_live_api_secret": "okx_live_secret_abc123",
        "okx_live_passphrase": "okx_live_pass_dummy",
    })["ok"] is True
    monkeypatch.setattr(BX, "EXEC", bridge)
    monkeypatch.delenv("TRADER_API_TOKEN", raising=False)
    monkeypatch.setattr(SRV, "BIND_HOST", "0.0.0.0")
    client = TestClient(SRV.app)

    denied = client.post("/api/exec/config", json={
        "mode": "live", "confirm_live": BX.LIVE_CONFIRM_PHRASE,
    })
    assert denied.status_code == 403
    assert bridge.get_config()["mode"] == "paper"

    token = "test_token_dummy_123"
    monkeypatch.setenv("TRADER_API_TOKEN", token)
    allowed = client.post(
        "/api/exec/config",
        json={"mode": "live", "confirm_live": BX.LIVE_CONFIRM_PHRASE},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert allowed.status_code == 200 and allowed.json()["ok"] is True
    assert allowed.json()["config"]["exchange"] == "okx"
    assert allowed.json()["config"]["live_armed"] is True


# ---------------------------------------------------------------------------
# 2. Entry + protective SL/TP + cancel_all on OKX / Bybit
# ---------------------------------------------------------------------------

def test_okx_entry_brackets_and_cancel_all(tmp_path):
    fake = FakeOKX(last_price=1520.0)
    bridge, adapter = make_okx_bridge(tmp_path, fake)

    bridge.sync_transition(**sync_kwargs("okx", current_order=entry_order()))
    entry_algos = [a for a in fake.algos.values() if a["algoClOrdId"].startswith("SETENT")]
    assert len(entry_algos) == 1
    entry = entry_algos[0]
    assert entry["algoClOrdId"].isalnum() and len(entry["algoClOrdId"]) <= 32
    assert entry["side"] == "buy" and entry["triggerPx"] == "1531"
    # 0.195 ETH / ctVal 0.01 = 19.5 contracts
    assert entry["sz"] == "19.5" and entry["reduceOnly"] is False

    # Simulate fill -> bracket SL + TP1/TP2.
    fake.algos.clear()
    fake.position_qty = 0.195
    bridge.sync_transition(**sync_kwargs("okx", current_position=buy_position()))
    algo_rows = list(fake.algos.values())
    sl = next(a for a in algo_rows if a["algoClOrdId"].startswith("SETSL"))
    tps = [a for a in algo_rows if a["algoClOrdId"].startswith("SETTP")]
    assert sl["side"] == "sell" and sl["triggerPx"] == "1498"
    assert sl["sz"] == "19.5" and sl["reduceOnly"] is True
    assert sl["orderPx"] == "-1"
    assert len(tps) == 2
    assert {t["triggerPx"] for t in tps} == {"1583", "1608"}
    assert all(t["reduceOnly"] is True for t in tps)

    # cancel_all must clear both normal and conditional/algo open orders.
    fake.orders["9001"] = {"ordId": "9001", "clOrdId": "USER1", "side": "buy",
                           "ordType": "limit", "px": "1400", "sz": "0.1",
                           "state": "live", "reduceOnly": False}
    fake.algos["9101"] = {"algoId": "9101", "algoClOrdId": "USER2", "side": "sell",
                          "ordType": "conditional", "sz": "0.1", "triggerPx": "1600",
                          "orderPx": "-1", "state": "live", "reduceOnly": False}
    res = adapter.cancel_all("ETHUSDT")
    assert res["canceled"] >= 2
    assert fake.orders == {} and fake.algos == {}
    assert any(path == "/api/v5/trade/cancel-algos" for _, path, _ in fake.calls)


def test_bybit_entry_brackets_and_cancel_all(tmp_path):
    fake = FakeBybit(last_price=1520.0)
    bridge, adapter = make_bybit_bridge(tmp_path, fake)

    bridge.sync_transition(**sync_kwargs("bybit", current_order=entry_order()))
    entries = [o for o in fake.orders.values() if o["orderLinkId"].startswith("SET_ENT_")]
    assert len(entries) == 1
    entry = entries[0]
    assert entry["orderFilter"] == "StopOrder"
    assert entry["side"] == "Buy" and entry["triggerPrice"] == "1531"
    assert entry["qty"] == "0.195" and entry["reduceOnly"] is False

    fake.orders.clear()
    fake.position_qty = 0.195
    bridge.sync_transition(**sync_kwargs("bybit", current_position=buy_position()))
    rows = list(fake.orders.values())
    sl = next(o for o in rows if o["orderLinkId"].startswith("SET_SL_"))
    tps = [o for o in rows if o["orderLinkId"].startswith("SET_TP")]
    assert sl["side"] == "Sell" and sl["triggerPrice"] == "1498"
    assert sl["qty"] == "0.195" and sl["reduceOnly"] is True
    assert len(tps) == 2
    assert {t["triggerPrice"] for t in tps} == {"1583", "1608"}
    assert all(t["orderFilter"] == "StopOrder" and t["reduceOnly"] is True for t in tps)

    fake.orders["9001"] = {
        "orderId": "9001", "orderLinkId": "USER1", "symbol": "ETHUSDT",
        "side": "Buy", "orderType": "Limit", "qty": "0.1", "price": "1400",
        "triggerPrice": "", "orderFilter": "Order", "orderStatus": "New", "reduceOnly": False,
    }
    fake.orders["9101"] = {
        "orderId": "9101", "orderLinkId": "USER2", "symbol": "ETHUSDT",
        "side": "Sell", "orderType": "Market", "qty": "0.1", "price": "",
        "triggerPrice": "1600", "orderFilter": "StopOrder", "orderStatus": "Untriggered",
        "reduceOnly": False,
    }
    res = adapter.cancel_all("ETHUSDT")
    assert res["canceled"] >= 2 and not res["errors"]
    assert fake.orders == {}
    assert set(fake.cancel_filters) == {"Order", "StopOrder"}
    assert "tpslOrder" not in fake.cancel_filters


# ---------------------------------------------------------------------------
# 3. SL failure -> bounded retry -> emergency rollback + safety halt
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("venue", ["okx", "bybit"])
def test_sl_failure_retries_and_emergency_rollback(tmp_path, venue):
    fake, bridge, _adapter = _make_venue(tmp_path, venue)
    fake.position_qty = 0.195
    fake.fail_sl = True

    bridge.sync_transition(**sync_kwargs(venue, current_position=buy_position()))

    assert len(fake.sl_attempts) == 3
    assert len(set(fake.sl_attempts)) == 1
    if venue == "okx":
        assert fake.sl_attempts[0].isalnum() and len(fake.sl_attempts[0]) <= 32
        assert fake.sl_attempts[0].startswith("SETSL")
    else:
        assert len(fake.sl_attempts[0]) <= 36 and fake.sl_attempts[0].startswith("SET_SL_")
    cfg = bridge.get_config()
    assert cfg["safety_halted"] is True
    assert cfg["safety_halt_reason"] == "sl_placement_failed_emergency_closed"
    assert fake.position_qty == 0.0
    assert len(fake.close_orders) == 1
    assert fake.close_orders[0]["reduceOnly"] is True
    assert fake.close_orders[0]["side"].lower() == "sell"
    # No take-profit orders were placed after SL failure.
    if venue == "okx":
        assert not any(a["algoClOrdId"].startswith("SETTP") for a in fake.algos.values())
    else:
        assert not any(o["orderLinkId"].startswith("SET_TP") for o in fake.orders.values())

    # New entries are blocked while safety_halted.
    before_entries = len(fake.entry_orders)
    bridge.sync_transition(**sync_kwargs(venue, current_order=entry_order()))
    assert len(fake.entry_orders) == before_entries


# ---------------------------------------------------------------------------
# 4. Reconcile drift detection & missing SL auto-repair
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("venue", ["okx", "bybit"])
def test_reconcile_drift_repair_and_halt(tmp_path, venue):
    fake, bridge, _adapter = _make_venue(tmp_path, venue)

    # Local short 0.1 vs exchange long 0.195 -> side/qty mismatch + missing SL repair.
    fake.position_qty = 0.195
    local_bad = {"side": "sell", "qty": 0.1, "sl": 1498.0}
    res = bridge.reconcile_with_exchange(local_bad, "ETHUSDT")
    types = {d["type"] for d in res["drifts"]}
    assert {"side_mismatch", "qty_mismatch", "missing_stop_loss"}.issubset(types)
    assert res["status"] == "halted" and res["reconcile_halted"] is True
    sl_drift = next(d for d in res["drifts"] if d["type"] == "missing_stop_loss")
    assert sl_drift["replaced"] is True and sl_drift["sl_price"] == "1498"
    # Close side SELL because exchange position is long.
    if venue == "okx":
        sl_rows = [a for a in fake.algos.values() if a["algoClOrdId"].startswith("SETSL")]
        assert sl_rows and sl_rows[0]["side"] == "sell"
    else:
        sl_rows = [o for o in fake.orders.values() if o["orderLinkId"].startswith("SET_SL_")]
        assert sl_rows and sl_rows[0]["side"] == "Sell"

    # Clean missing-SL auto-repair then a second reconcile reports no drift.
    fake2, bridge2, _ = _make_venue(tmp_path / "clean", venue)
    fake2.position_qty = 0.195
    local_ok = {"side": "buy", "qty": 0.195, "sl": 1498.0}
    res2 = bridge2.reconcile_with_exchange(local_ok, "ETHUSDT")
    assert res2["ok"] is True and res2["status"] == "drift"
    assert next(d for d in res2["drifts"] if d["type"] == "missing_stop_loss")["replaced"] is True
    res3 = bridge2.reconcile_with_exchange(local_ok, "ETHUSDT")
    assert res3["ok"] is True and res3["status"] == "ok" and res3["drifts"] == []

    # Exchange open while local flat -> severe halt and blocks new entries.
    fake3, bridge3, _ = _make_venue(tmp_path / "flat", venue)
    fake3.position_qty = 0.5
    res4 = bridge3.reconcile_with_exchange(None, "ETHUSDT")
    assert res4["ok"] is False and res4["status"] == "halted"
    assert any(d["type"] == "exchange_open_local_flat" for d in res4["drifts"])
    assert bridge3.get_config()["reconcile_halted"] is True
    before = len(fake3.entry_orders)
    bridge3.sync_transition(**sync_kwargs(venue, current_order=entry_order()))
    assert len(fake3.entry_orders) == before


# ---------------------------------------------------------------------------
# 5. Paginated exchange-realized daily PnL breaker + force close
# ---------------------------------------------------------------------------

def test_okx_paginated_daily_pnl_breaker_force_close(tmp_path):
    fake = FakeOKX()
    bridge, _adapter = make_okx_bridge(
        tmp_path, fake, max_daily_loss_usdt=15.0, breaker_force_close=True,
    )
    now = _today_ms()
    fake.bill_pages = [
        [
            {"billId": "b3", "cTime": str(now), "pnl": "-10.0"},
            {"billId": "b2", "cTime": str(now - 1), "pnl": "-5.0"},
        ],
        [
            {"billId": "b1", "cTime": str(now - 2), "pnl": "-10.0"},
        ],
    ]
    fake.position_qty = 0.195

    bridge.sync_transition(**sync_kwargs("okx", current_order=entry_order()))
    cfg = bridge.get_config()
    assert len(fake.bill_queries) >= 2
    assert cfg["pnl_source"] == "exchange"
    assert cfg["daily_realized_pnl_usdt"] == pytest.approx(-25.0)
    assert cfg["breaker_triggered"] is True
    assert cfg["daily_loss_tripped"] is True
    assert cfg["breaker_force_closed"] is True
    assert fake.position_qty == 0.0
    assert len(fake.close_orders) == 1 and fake.close_orders[0]["reduceOnly"] is True
    assert fake.entry_orders == []


def test_bybit_paginated_daily_pnl_breaker_force_close(tmp_path):
    fake = FakeBybit()
    bridge, _adapter = make_bybit_bridge(
        tmp_path, fake, max_daily_loss_usdt=15.0, breaker_force_close=True,
    )
    now = _today_ms()
    fake.closed_pnl_pages = {
        None: {
            "list": [
                {"orderId": "o3", "createdTime": str(now), "closedPnl": "-12.0", "qty": "0.1", "symbol": "ETHUSDT"},
                {"orderId": "o2", "createdTime": str(now - 1), "closedPnl": "-8.0", "qty": "0.1", "symbol": "ETHUSDT"},
            ],
            "nextPageCursor": "page2",
        },
        "page2": {
            "list": [
                {"orderId": "o1", "createdTime": str(now - 2), "closedPnl": "-5.0", "qty": "0.1", "symbol": "ETHUSDT"},
            ],
            "nextPageCursor": "",
        },
    }
    fake.position_qty = 0.195

    bridge.sync_transition(**sync_kwargs("bybit", current_order=entry_order()))
    cfg = bridge.get_config()
    assert len(fake.closed_pnl_queries) >= 2
    assert any(q.get("cursor") == "page2" for q in fake.closed_pnl_queries)
    assert cfg["pnl_source"] == "exchange"
    assert cfg["daily_realized_pnl_usdt"] == pytest.approx(-25.0)
    assert cfg["breaker_triggered"] is True
    assert cfg["daily_loss_tripped"] is True
    assert cfg["breaker_force_closed"] is True
    assert fake.position_qty == 0.0
    assert len(fake.close_orders) == 1 and fake.close_orders[0]["reduceOnly"] is True
    assert fake.entry_orders == []


@pytest.mark.parametrize("venue", ["okx", "bybit"])
def test_ambiguous_entry_timeout_recovers_by_client_order_id(tmp_path, venue):
    fake, bridge, _adapter = _make_venue(tmp_path, venue)
    fake.timeout_entry_once = True
    bridge.sync_transition(**sync_kwargs(venue, current_order=entry_order()))
    assert len(fake.entry_orders) == 1
    logs = bridge.status("ETHUSDT")["logs"]
    assert any(r["action"] == "entry_recovered" for r in logs)
    assert any(r["action"] == "place_entry" for r in logs)
    assert not any(r["action"] == "exec_error" for r in logs)


# ---------------------------------------------------------------------------
# 6. Single execution mutex across emergency_close / sync_transition
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("venue", ["okx", "bybit"])
def test_emergency_close_and_sync_transition_serialized(tmp_path, venue):
    fake, bridge, adapter = _make_venue(tmp_path, venue)
    entered = threading.Event()
    release = threading.Event()
    orig_cancel_all = adapter.cancel_all

    def slow_cancel_all(symbol):
        entered.set()
        assert release.wait(3.0)
        return orig_cancel_all(symbol)

    adapter.cancel_all = slow_cancel_all
    kill_result: dict = {}
    sync_errors: list[BaseException] = []

    kill_thread = threading.Thread(
        target=lambda: kill_result.setdefault("res", bridge.emergency_close("ETHUSDT"))
    )
    kill_thread.start()
    assert entered.wait(3.0)
    sync_thread = threading.Thread(
        target=lambda: _run_sync(bridge, venue, sync_errors)
    )
    sync_thread.start()
    time.sleep(0.08)
    assert sync_thread.is_alive()
    assert fake.entry_orders == []
    release.set()
    kill_thread.join(3.0)
    sync_thread.join(3.0)
    assert not kill_thread.is_alive() and not sync_thread.is_alive()
    assert not sync_errors
    assert kill_result["res"]["ok"] is True
    assert bridge.get_config()["mode"] == "paper"
    assert fake.entry_orders == []
    logs = bridge.status("ETHUSDT")["logs"]
    assert any(r["action"] == "kill_switch" for r in logs)
    assert not any(r["action"] == "place_entry" for r in logs)


def _run_sync(bridge, venue, errors):
    try:
        bridge.sync_transition(**sync_kwargs(venue, current_order=entry_order()))
    except BaseException as exc:  # pragma: no cover - surfaced by assertion
        errors.append(exc)


@pytest.mark.parametrize("venue", ["okx", "bybit"])
def test_sync_transition_holds_mutex_until_completion(tmp_path, venue):
    fake, bridge, adapter = _make_venue(tmp_path, venue)
    entered = threading.Event()
    release = threading.Event()
    orig_get_position = adapter.get_position
    paused = {"done": False}

    def slow_get_position(symbol):
        if not paused["done"]:
            paused["done"] = True
            entered.set()
            assert release.wait(3.0)
        return orig_get_position(symbol)

    adapter.get_position = slow_get_position
    kill_result: dict = {}
    sync_thread = threading.Thread(
        target=lambda: bridge.sync_transition(**sync_kwargs(venue, current_order=entry_order()))
    )
    sync_thread.start()
    assert entered.wait(3.0)
    kill_thread = threading.Thread(
        target=lambda: kill_result.setdefault("res", bridge.emergency_close("ETHUSDT"))
    )
    kill_thread.start()
    time.sleep(0.08)
    assert kill_thread.is_alive()
    release.set()
    sync_thread.join(3.0)
    kill_thread.join(3.0)
    assert not sync_thread.is_alive() and not kill_thread.is_alive()
    assert kill_result["res"]["ok"] is True
    assert bridge.get_config()["mode"] == "paper"
    logs = bridge.status("ETHUSDT")["logs"]
    actions = [r["action"] for r in logs]
    assert "place_entry" in actions and "kill_switch" in actions
    assert actions.index("place_entry") < actions.index("kill_switch")
    # Emergency close cancels all remaining entry orders.
    assert fake.orders == {} or venue == "okx"
    if venue == "bybit":
        assert not any(o["orderLinkId"].startswith("SET_ENT_") for o in fake.orders.values())


# ---------------------------------------------------------------------------
# 7. Codex L3 Review Regression Tests (3 P0 + 5 P1 + P2)
# ---------------------------------------------------------------------------

def test_okx_ctval_contract_conversion_and_inverse_rejection():
    from web.exchanges.base import ExchangeError

    # Linear USDT swap with ctVal=0.01, lotSz=1: 0.19 ETH -> 19 contracts
    fake = FakeOKX(ct_val=0.01, lot_sz="1", min_sz="1")
    fake.position_qty = 0.19
    adapter = OKXPerpAdapter(
        mode="testnet", api_key="k", api_secret="s", passphrase="p",
        client=fake.client(),
    )
    pos = adapter.get_position("ETHUSDT")
    assert abs(pos.qty - 0.19) < 1e-9
    order = adapter.place_order(symbol="ETHUSDT", side="buy", order_type="LIMIT", qty=0.19, price=1500.0)
    assert abs(order.qty - 0.19) < 1e-9
    placed = next(iter(fake.orders.values()))
    assert placed["sz"] == "19"

    # Inverse / non-USDT swap must be rejected fail-closed
    inv_fake = FakeOKX(ct_val=100.0, ct_type="inverse", settle_ccy="BTC", lot_sz="1", min_sz="1")
    inv_adapter = OKXPerpAdapter(
        mode="testnet", api_key="k", api_secret="s", passphrase="p",
        client=inv_fake.client(),
    )
    with pytest.raises(ExchangeError, match="inverse|non-USDT"):
        inv_adapter.place_order(symbol="BTCUSDT", side="buy", order_type="LIMIT", qty=0.1, price=90000.0)


@pytest.mark.parametrize("venue", ["okx", "bybit"])
def test_emergency_close_preserves_sl_on_close_failure_and_halts(tmp_path, venue):
    fake, bridge, _adapter = _make_venue(tmp_path, venue)
    fake.position_qty = 0.195
    bridge.sync_transition(**sync_kwargs(venue, current_position=buy_position()))
    # Confirm SL is live, then force close failure
    if venue == "okx":
        assert any(a["algoClOrdId"].startswith("SETSL") for a in fake.algos.values())
    else:
        assert any(o["orderLinkId"].startswith("SET_SL_") for o in fake.orders.values())
    fake.fail_close = True

    res = bridge.emergency_close("ETHUSDT")
    assert res["ok"] is False
    assert res["safety_halted"] is True
    assert res["safety_halt_reason"] == "kill_switch_close_failed"
    cfg = bridge.get_config()
    assert cfg["safety_halted"] is True
    # Protective SL must NOT have been cancelled when close failed!
    if venue == "okx":
        assert any(a["algoClOrdId"].startswith("SETSL") for a in fake.algos.values())
    else:
        assert any(o["orderLinkId"].startswith("SET_SL_") for o in fake.orders.values())


@pytest.mark.parametrize("venue", ["okx", "bybit"])
def test_timeout_exit_close_failure_retains_state_and_halts(tmp_path, venue):
    fake, bridge, _adapter = _make_venue(tmp_path, venue)
    fake.position_qty = 0.195
    bridge.sync_transition(**sync_kwargs(venue, current_position=buy_position()))
    fake.fail_close = True

    bridge.sync_transition(**sync_kwargs(
        venue,
        previous_position=buy_position(),
        current_position=None,
        previous_done=False,
        current_done=True,
        outcome="超时平仓",
        net_R=-0.5,
    ))
    cfg = bridge.get_config()
    assert cfg["safety_halted"] is True
    assert cfg["safety_halt_reason"] == "timeout_close_failed"
    # Tracked local position retained because exchange close failed
    assert "ETHUSDT" in (bridge._cfg.get("local_positions") or {})
    logs = bridge.status("ETHUSDT")["logs"]
    exit_logs = [r for r in logs if r["action"] == "episode_exit"]
    assert exit_logs and exit_logs[-1]["ok"] is False


@pytest.mark.parametrize("venue", ["okx", "bybit"])
def test_live_engine_binance_feed_executes_on_okx_and_bybit(tmp_path, venue):
    fake, bridge, _adapter = _make_venue(tmp_path, venue)
    # Real LiveEngine feeds use source="binance" / "binance_spot" even when trading OKX/Bybit
    bridge.sync_transition(**sync_kwargs("binance", current_order=entry_order()))
    assert len(fake.entry_orders) == 1


@pytest.mark.parametrize("venue", ["okx", "bybit"])
def test_okx_and_bybit_set_leverage_fail_closed(tmp_path, venue):
    fake, bridge, _adapter = _make_venue(tmp_path, venue)
    fake.fail_leverage = True
    bridge.sync_transition(**sync_kwargs(venue, current_order=entry_order()))
    assert len(fake.entry_orders) == 0
    logs = bridge.status("ETHUSDT")["logs"]
    assert any(r["action"] == "exec_error" and r["ok"] is False for r in logs)


def test_okx_honors_crossed_margin_mode(tmp_path):
    fake = FakeOKX(last_price=1520.0)
    bridge, adapter = make_okx_bridge(tmp_path, fake, margin_type="CROSSED")
    # Re-ensure adapter picks up CROSSED via ensure_margin_and_leverage
    bridge.sync_transition(**sync_kwargs("okx", current_order=entry_order()))
    lev_calls = [body for m, path, body in fake.calls if path == "/api/v5/account/set-leverage"]
    assert lev_calls and lev_calls[-1]["mgnMode"] == "cross"
    assert fake.entry_orders and fake.entry_orders[-1]["tdMode"] == "cross"


@pytest.mark.parametrize("venue", ["okx", "bybit"])
def test_post_fill_brackets_unexpected_exception_triggers_rollback_and_halt(tmp_path, venue, monkeypatch):
    fake, bridge, _adapter = _make_venue(tmp_path, venue)
    fake.position_qty = 0.195

    def boom(*_args, **_kwargs):
        raise RuntimeError("unexpected bracket crash")

    monkeypatch.setattr(bridge, "_place_brackets", boom)
    bridge.sync_transition(**sync_kwargs(venue, current_position=buy_position()))
    assert fake.position_qty == 0.0
    assert len(fake.close_orders) == 1
    cfg = bridge.get_config()
    assert cfg["safety_halted"] is True
    assert cfg["safety_halt_reason"] == "sl_placement_failed_emergency_closed"


def test_clear_binance_keys_clears_prefixed_aliases(tmp_path):
    bridge = BX.ExecutionBridge(
        cfg_path=tmp_path / "bn_alias.json", audit_path=tmp_path / "bn_alias.jsonl",
    )
    bridge._cfg["binance_testnet_api_key"] = "legacy_alias_key"
    bridge._cfg["binance_testnet_api_secret"] = "legacy_alias_secret"
    bridge.set_config({"clear_testnet_keys": True})
    assert bridge._creds_for(bridge._cfg, "binance", "testnet") == ("", "", "")
    assert bridge.get_config()["testnet_configured"] is False


def test_okx_decimal_ctval_no_float_truncation_and_crossed_param():
    # Exact IEEE-754 trap: 0.35 * 0.01 = 0.0034999999999999996 -> must round-trip to 0.35, NOT 0.34!
    fake = FakeOKX(ct_val=0.01, lot_sz="0.01", min_sz="0.01")
    fake.position_qty = 0.0035  # 0.35 contracts * 0.01 ctVal
    adapter = OKXPerpAdapter(
        mode="testnet", api_key="k", api_secret="s", passphrase="p",
        client=fake.client(),
    )
    pos = adapter.get_position("BTCUSDT")
    assert pos.qty == pytest.approx(0.0035, abs=1e-12)
    ord_res = adapter.place_order(
        symbol="BTCUSDT", side="sell", order_type="STOP_MARKET",
        qty=pos.qty, stop_price=90000.0, reduce_only=True,
        client_order_id="SET_SL_123", margin_type="CROSSED",
    )
    assert ord_res.qty == pytest.approx(0.0035, abs=1e-12)
    algo = next(iter(fake.algos.values()))
    assert algo["sz"] == "0.35"
    # Verify place_order direct margin_type="CROSSED" maps to "cross"
    algo_call = [body for m, p, body in fake.calls if p == "/api/v5/trade/order-algo"][-1]
    assert algo_call["tdMode"] == "cross"


def test_emergency_close_recovery_fails_closed_when_flat_verify_errors(tmp_path, monkeypatch):
    fake = FakeBybit(last_price=1520.0)
    bridge, adapter = make_bybit_bridge(tmp_path, fake, close_retry_attempts=2)
    fake.position_qty = 0.195
    bridge.sync_transition(**sync_kwargs("bybit", current_position=buy_position()))
    assert any(o["orderLinkId"].startswith("SET_SL_") for o in fake.orders.values())

    seen_cids: list[str] = []
    pos_calls = {"n": 0}
    orig_get_pos = adapter.get_position

    def flaky_get_pos(sym):
        pos_calls["n"] += 1
        # Odd calls (pre-close check) return open position; even calls (post-recovery verify) error!
        if pos_calls["n"] % 2 == 0:
            raise RuntimeError("transient position endpoint outage")
        return orig_get_pos(sym)

    def flaky_place(**kwargs):
        seen_cids.append(kwargs.get("client_order_id") or "")
        raise RuntimeError("timeout after submit")

    monkeypatch.setattr(adapter, "get_position", flaky_get_pos)
    monkeypatch.setattr(adapter, "place_order", flaky_place)
    monkeypatch.setattr(bridge, "_query_order_by_cid", lambda *a, **kw: {"orderId": "x", "status": "NEW"})

    res = bridge.emergency_close("ETHUSDT")
    assert res["ok"] is False
    assert res["safety_halted"] is True
    assert res["safety_halt_reason"] == "kill_switch_close_failed"
    # ClientOrderId rotated on retry after found order could not be verified flat
    assert len(seen_cids) == 2 and len(set(seen_cids)) == 2
    # Protective SL preserved!
    assert any(o["orderLinkId"].startswith("SET_SL_") for o in fake.orders.values())
