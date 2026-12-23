"""币安 U 本位合约 Testnet / Live 执行器与风控护栏单元测试。"""
from __future__ import annotations

from unittest.mock import Mock
import pytest

from sim.engine import Order, Position
from web import binance_exec as BX


def _fake_exchange_info():
    return {
        "symbols": [
            {
                "symbol": "ETHUSDT",
                "status": "TRADING",
                "filters": [
                    {"filterType": "PRICE_FILTER", "tickSize": "0.01"},
                    {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001"},
                    {"filterType": "MIN_NOTIONAL", "notional": "20"},
                ],
            }
        ]
    }


class _MockFuturesClient(BX.BinanceFuturesClient):
    """离线模拟币安签名接口，记录全部调用。"""

    def __init__(self, *, base_url="https://testnet.binancefuture.com", last_price=1520.0):
        super().__init__(base_url=base_url, api_key="k_test", api_secret="s_test", client=Mock())
        self._time_synced = True
        self.calls: list[tuple[str, str, dict]] = []
        self.position_amt = 0.0
        self.open_orders: list[dict] = []
        self.open_algo_orders: list[dict] = []
        self.last_price = last_price
        self._oid = 100
        self._aid = 2000

    def sync_time(self) -> int:
        self._time_synced = True
        return 0

    def request(self, method: str, path: str, params: dict | None = None, *, signed: bool = True):
        p = dict(params or {})
        self.calls.append((method.upper(), path, p))
        if path == "/fapi/v1/exchangeInfo":
            return _fake_exchange_info()
        if path == "/fapi/v1/ticker/price":
            return {"symbol": p["symbol"], "price": str(self.last_price)}
        if path == "/fapi/v2/account":
            return {
                "totalWalletBalance": "1000.0",
                "availableBalance": "950.0",
                "totalUnrealizedProfit": "12.5",
                "canTrade": True,
            }
        if path == "/fapi/v2/positionRisk":
            return [{
                "symbol": p["symbol"],
                "positionAmt": str(self.position_amt),
                "entryPrice": "1531.0" if self.position_amt else "0",
                "markPrice": str(self.last_price),
                "unRealizedProfit": "5.0" if self.position_amt else "0",
                "leverage": "3",
                "marginType": "isolated",
            }]
        if path == "/fapi/v1/openOrders":
            return list(self.open_orders)
        if path == "/fapi/v1/openAlgoOrders":
            return list(self.open_algo_orders)
        if method.upper() == "POST" and path == "/fapi/v1/order":
            if str(p.get("type") or "").upper() in BX._ALGO_ORDER_TYPES:
                raise BX.ExecutionError(
                    "币安接口错误 HTTP 400 (code=-4120): Order type not supported for this endpoint. "
                    "Please use the Algo Order API endpoints instead."
                )
            self._oid += 1
            rec = {"orderId": self._oid, "clientOrderId": p.get("newClientOrderId", ""), **p}
            if p.get("type") != "MARKET":
                self.open_orders.append(rec)
            else:
                self.position_amt = 0.0
            return rec
        if method.upper() == "POST" and path == "/fapi/v1/algoOrder":
            assert p.get("algoType") == "CONDITIONAL"
            assert "triggerPrice" in p and "stopPrice" not in p
            assert "newClientOrderId" not in p
            self._aid += 1
            rec = {
                "algoId": self._aid,
                "clientAlgoId": p.get("clientAlgoId", ""),
                "orderType": p.get("type", ""),
                "algoType": p.get("algoType", "CONDITIONAL"),
                "side": p.get("side", ""),
                "symbol": p.get("symbol", ""),
                "origQty": p.get("quantity", ""),
                "triggerPrice": p.get("triggerPrice", ""),
                "closePosition": p.get("closePosition") == "true",
                "reduceOnly": p.get("reduceOnly") == "true",
                "algoStatus": "WORKING",
            }
            self.open_algo_orders.append(rec)
            return {"code": 200, "msg": "success", "algoId": self._aid, "clientAlgoId": rec["clientAlgoId"]}
        if method.upper() == "DELETE" and path == "/fapi/v1/order":
            self.open_orders = [o for o in self.open_orders if o["orderId"] != p.get("orderId")]
            return {"status": "CANCELED"}
        if method.upper() == "DELETE" and path == "/fapi/v1/algoOrder":
            self.open_algo_orders = [
                o for o in self.open_algo_orders
                if o["algoId"] != p.get("algoId") and o["clientAlgoId"] != p.get("clientAlgoId")
            ]
            return {"code": "200", "msg": "success"}
        if method.upper() == "DELETE" and path == "/fapi/v1/allOpenOrders":
            self.open_orders.clear()
            return {"code": 200}
        if method.upper() == "DELETE" and path == "/fapi/v1/algoOpenOrders":
            self.open_algo_orders.clear()
            return {"code": 200}
        return {"ok": True}


def test_quantize_and_signing_format():
    cli = BX.BinanceFuturesClient(base_url=BX.TESTNET_BASE, api_key="key123", api_secret="secret456", client=Mock())
    cli._time_synced = True
    qs = cli._sign_params({"symbol": "BTCUSDT", "side": "BUY"})
    assert "symbol=BTCUSDT" in qs and "signature=" in qs and "recvWindow=5000" in qs
    assert BX._fmt_dec(BX._quantize_step(1531.236, "0.01")) == "1531.23"
    assert BX._fmt_dec(BX._quantize_step(0.1239, "0.001")) == "0.123"


def test_live_mode_requires_explicit_confirmation_and_isolates_keys(tmp_path):
    bridge = BX.ExecutionBridge(cfg_path=tmp_path / "exec.json", audit_path=tmp_path / "audit.jsonl")
    assert bridge.get_config()["mode"] == "paper"

    # 未填密钥不能开测试网
    assert bridge.set_config({"mode": "testnet"})["ok"] is False

    # 填好测试网密钥后可以开启测试网
    r1 = bridge.set_config({
        "testnet_api_key": "tn_key_12345678",
        "testnet_api_secret": "tn_sec_12345678",
        "mode": "testnet",
    })
    assert r1["ok"] is True and r1["config"]["mode"] == "testnet"

    # 切实盘：没有实盘密钥或没有确认口令必须拒绝
    assert bridge.set_config({"mode": "live"})["ok"] is False
    r2 = bridge.set_config({
        "live_api_key": "lv_key_87654321",
        "live_api_secret": "lv_sec_87654321",
        "mode": "live",
        "confirm_live": "WRONG",
    })
    assert r2["ok"] is False and bridge.get_config()["mode"] == "testnet"

    # 输入正确口令与实盘密钥才允许开启实盘
    r3 = bridge.set_config({
        "live_api_key": "lv_key_87654321",
        "live_api_secret": "lv_sec_87654321",
        "mode": "live",
        "confirm_live": BX.LIVE_CONFIRM_PHRASE,
    })
    assert r3["ok"] is True and r3["config"]["mode"] == "live"


def test_full_order_brackets_modify_daily_loss_and_kill_switch(tmp_path):
    bridge = BX.ExecutionBridge(cfg_path=tmp_path / "exec.json", audit_path=tmp_path / "audit.jsonl")
    bridge.set_config({
        "testnet_api_key": "tn_key_12345678",
        "testnet_api_secret": "tn_sec_12345678",
        "mode": "testnet",
        "risk_usdt": 10.0,
        "max_notional_usdt": 300.0,
        "leverage": 3,
        "max_daily_loss_usdt": 15.0,
    })
    mock_cli = _MockFuturesClient(last_price=1520.0)
    bridge._clients["testnet"] = mock_cli

    # 1) 挂突破买单（STOP_MARKET 必须自动走 /fapi/v1/algoOrder）
    # entry=1531, sl=1498 -> risk=33 -> qty_by_risk=10/33=0.303, qty_by_notional=300/1531=0.195 -> 0.195
    order = Order("stop", "buy", 1531.0, 1498.0, 1583.0, 1608.0)
    bridge.sync_transition(
        source="binance", symbol="ETHUSDT",
        previous_order=None, current_order=order,
        previous_position=None, current_position=None,
        previous_done=False, current_done=False,
    )
    entry_orders = [o for o in mock_cli.open_algo_orders if o["clientAlgoId"].startswith("SET_ENT_")]
    assert len(entry_orders) == 1
    assert entry_orders[0]["orderType"] == "STOP_MARKET"
    assert entry_orders[0]["origQty"] == "0.195"
    assert entry_orders[0]["triggerPrice"] == "1531"

    # 2) 成交开仓：自动挂 SL(closePosition=true) + TP1(半仓) + TP2(剩半仓) 均走 Algo Order API
    mock_cli.open_algo_orders.clear()
    mock_cli.position_amt = 0.195
    pos = Position("buy", 1531.0, 1498.0, 1583.0, 1608.0, initial_risk=33.0)
    bridge.sync_transition(
        source="binance", symbol="ETHUSDT",
        previous_order=order, current_order=None,
        previous_position=None, current_position=pos,
        previous_done=False, current_done=False,
    )
    cids = [o["clientAlgoId"] for o in mock_cli.open_algo_orders]
    assert any(c.startswith("SET_SL_") for c in cids)
    assert any(c.startswith("SET_TP1_") for c in cids)
    assert any(c.startswith("SET_TP2_") for c in cids)
    sl_aid = next(o["algoId"] for o in mock_cli.open_algo_orders if o["clientAlgoId"].startswith("SET_SL_"))

    # 3) 延伸 TP2：只重挂 TP 单，已锁定的 SL 绝对不动
    pos2 = Position("buy", 1531.0, 1498.0, 1583.0, 1630.0, initial_risk=33.0)
    bridge.sync_transition(
        source="binance", symbol="ETHUSDT",
        previous_order=None, current_order=None,
        previous_position=pos, current_position=pos2,
        previous_done=False, current_done=False,
    )
    assert any(o["algoId"] == sl_aid for o in mock_cli.open_algo_orders)
    tp2_ord = next(o for o in mock_cli.open_algo_orders if o["clientAlgoId"].startswith("SET_TP2_"))
    assert tp2_ord["triggerPrice"] == "1630"

    # 4) 超时平仓结算并触发当日亏损熔断（-2.0R * 10U = -20U <= -15U）
    bridge.sync_transition(
        source="binance", symbol="ETHUSDT",
        previous_order=None, current_order=None,
        previous_position=pos2, current_position=pos2,
        previous_done=False, current_done=True,
        outcome="超时平仓", net_R=-2.0,
    )
    assert mock_cli.position_amt == 0.0
    assert mock_cli.open_algo_orders == []
    assert bridge.get_config()["daily_loss_tripped"] is True

    # 触发日亏熔断后，新开仓请求必须被拦截
    before_calls = len(mock_cli.calls)
    bridge.sync_transition(
        source="binance", symbol="ETHUSDT",
        previous_order=None, current_order=order,
        previous_position=None, current_position=None,
        previous_done=False, current_done=False,
    )
    assert not any(p in ("/fapi/v1/order", "/fapi/v1/algoOrder") for _, p, _ in mock_cli.calls[before_calls:])

    # 5) 紧急熔断 Kill Switch：立刻切回 paper、全撤普通单+条件单并市价平仓
    mock_cli.position_amt = 0.2
    mock_cli.open_orders.append({"orderId": 999, "clientOrderId": "SET_ENT_1"})
    mock_cli.open_algo_orders.append({"algoId": 888, "clientAlgoId": "SET_SL_1"})
    kill_res = bridge.emergency_close("ETHUSDT")
    assert kill_res["ok"] is True
    assert kill_res["mode"] == "paper"
    assert mock_cli.position_amt == 0.0
    assert mock_cli.open_orders == []
    assert mock_cli.open_algo_orders == []


def test_exec_http_endpoints(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    import web.server as server

    bridge = BX.ExecutionBridge(cfg_path=tmp_path / "exec.json", audit_path=tmp_path / "audit.jsonl")
    monkeypatch.setattr(BX, "EXEC", bridge)

    client = TestClient(server.app)
    r_st = client.get("/api/exec/status?symbol=BTCUSDT")
    assert r_st.status_code == 200 and r_st.json()["config"]["mode"] == "paper"
    r_cfg = client.post("/api/exec/config", json={"risk_usdt": 15, "leverage": 5})
    assert r_cfg.status_code == 200 and r_cfg.json()["ok"] is True
    assert r_cfg.json()["config"]["risk_usdt"] == 15.0
    r_kill = client.post("/api/exec/emergency-close", json={"symbol": "BTCUSDT"})
    assert r_kill.status_code == 200 and r_kill.json()["ok"] is True
