"""Tests for Strategy Packs, zero-dependency MCP Server, and Multi-Exchange adapters."""
from __future__ import annotations

import json

import httpx
import pytest
from fastapi.testclient import TestClient

from sim import config as C, mcp_server as MCP, packs as PACKS, prompt as P
from web import server as SRV
from web.exchanges import (
    BybitLinearAdapter,
    ExchangeError,
    HyperliquidAdapter,
    OKXPerpAdapter,
    compute_risk_qty,
    create_adapter,
    list_exchanges,
    normalize_perp_symbol,
)
from web.live import LiveEngine
from web.markets import MarketManager


def test_strategy_packs_discovery_loading_and_persistence(tmp_path, monkeypatch):
    ids = PACKS.pack_ids()
    for expected in ("al-brooks-pa", "ict-smc", "wyckoff", "chanlun"):
        assert expected in ids

    en_ict = P.all_seed("en", pack="ict-smc")
    zh_chan = P.focused_seed("震荡区间", "zh", pack="chanlun")
    en_wyck = P.all_seed("en", pack="wyckoff")
    assert "Fair Value Gaps" in en_ict
    assert "三类买卖点" in zh_chan
    assert "Effort vs. Result" in en_wyck

    # LiveEngine + MarketManager persistence
    monkeypatch.setattr(C, "STRATEGY_PACK", "al-brooks-pa")
    sf = tmp_path / "settings.json"
    eng = LiveEngine("BTCUSDT", "15m", source="binance_spot", settings_path=sf)
    assert eng.get_config()["strategy_pack"] == "al-brooks-pa"
    assert eng.set_config({"strategy_pack": "nonexistent"})["ok"] is False

    ok = eng.set_config({"strategy_pack": "ict-smc"})
    assert ok["ok"] is True and ok["config"]["strategy_pack"] == "ict-smc"

    monkeypatch.setattr(C, "STRATEGY_PACK", "al-brooks-pa")
    eng2 = LiveEngine("BTCUSDT", "15m", source="binance_spot", settings_path=sf)
    assert eng2.get_config()["strategy_pack"] == "ict-smc"

    mgr = MarketManager(settings_path=tmp_path / "markets.json", single_settings_path=sf)
    assert mgr.set_config({"strategy_pack": "wyckoff"})["ok"] is True
    assert mgr.set_config({"strategy_pack": "bad-pack"})["ok"] is False


def test_mcp_server_jsonrpc_tools_and_resources():
    init = MCP.handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert init["result"]["serverInfo"]["name"] == "self-evolving-trader"

    assert MCP.handle_rpc({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    assert MCP.handle_rpc({"jsonrpc": "2.0", "id": 2, "method": "ping"})["result"] == {}

    tools = MCP.handle_rpc({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})["result"]["tools"]
    tool_names = {t["name"] for t in tools}
    assert {"list_strategy_packs", "get_seed_guide", "classify_market_regime",
            "search_experience_cards", "get_performance_report"}.issubset(tool_names)

    # list_strategy_packs
    r_packs = MCP.handle_rpc({
        "jsonrpc": "2.0", "id": 4, "method": "tools/call",
        "params": {"name": "list_strategy_packs", "arguments": {}},
    })
    packs_data = json.loads(r_packs["result"]["content"][0]["text"])
    assert len(packs_data["packs"]) >= 4

    # get_seed_guide
    r_seed = MCP.handle_rpc({
        "jsonrpc": "2.0", "id": 5, "method": "tools/call",
        "params": {"name": "get_seed_guide", "arguments": {"pack": "ict-smc", "lang": "en"}},
    })
    seed_data = json.loads(r_seed["result"]["content"][0]["text"])
    assert seed_data["pack"] == "ict-smc" and "Order Block" in seed_data["content"]

    # classify_market_regime on synthetic rising bars
    bars = [
        {"open": 100 + i * 2.0, "high": 102 + i * 2.0, "low": 99 + i * 2.0, "close": 101.8 + i * 2.0, "volume": 500.0}
        for i in range(40)
    ]
    r_reg = MCP.handle_rpc({
        "jsonrpc": "2.0", "id": 6, "method": "tools/call",
        "params": {"name": "classify_market_regime", "arguments": {"bars": bars, "lang": "en"}},
    })
    reg_data = json.loads(r_reg["result"]["content"][0]["text"])
    assert reg_data["bars_analyzed"] == 40
    assert reg_data["above_ema20"] is True
    assert reg_data["cycle_en"] in ("Bull Spike", "Bull Channel")

    # resources
    res_list = MCP.handle_rpc({"jsonrpc": "2.0", "id": 7, "method": "resources/list"})["result"]["resources"]
    assert len(res_list) == 2
    res_read = MCP.handle_rpc({
        "jsonrpc": "2.0", "id": 8, "method": "resources/read",
        "params": {"uri": "trader://packs"},
    })
    assert "al-brooks-pa" in res_read["result"]["contents"][0]["text"]

    # unknown tool
    err = MCP.handle_rpc({
        "jsonrpc": "2.0", "id": 9, "method": "tools/call",
        "params": {"name": "does_not_exist", "arguments": {}},
    })
    assert err["error"]["code"] == -32601


def test_exchange_symbol_normalization_and_risk_sizing():
    assert normalize_perp_symbol("BTCUSDT", "binance") == "BTCUSDT"
    assert normalize_perp_symbol("BTCUSDT", "bybit") == "BTCUSDT"
    assert normalize_perp_symbol("BTCUSDT", "okx") == "BTC-USDT-SWAP"
    assert normalize_perp_symbol("BTCUSDT", "hyperliquid") == "BTC"

    # Risk cap: 20 / 500 = 0.04; Notional cap: 2000 / 50000 = 0.04
    assert compute_risk_qty(risk_usdt=20, max_notional_usdt=2000, entry=50000, sl=49500, step_size="0.001") == 0.04
    # Notional cap binds: 1000 / 50000 = 0.02 < 50 / 500 = 0.1
    assert compute_risk_qty(risk_usdt=50, max_notional_usdt=1000, entry=50000, sl=49500, step_size="0.001") == 0.02
    with pytest.raises(ExchangeError):
        compute_risk_qty(risk_usdt=10, max_notional_usdt=100, entry=100, sl=100)


def test_okx_bybit_hyperliquid_adapters_with_mock_http():
    # 1) OKX V5 Testnet
    def okx_handler(req: httpx.Request) -> httpx.Response:
        assert req.headers.get("x-simulated-trading") == "1"
        assert req.headers.get("OK-ACCESS-SIGN")
        if "/public/instruments" in str(req.url):
            return httpx.Response(200, json={"code": "0", "data": [{
                "instId": "BTC-USDT-SWAP", "ctType": "linear", "settleCcy": "USDT",
                "ctVal": "0.01", "lotSz": "1", "minSz": "1", "tickSz": "0.1",
            }]})
        if "/account/balance" in str(req.url):
            return httpx.Response(200, json={"code": "0", "data": [{"details": [{"eq": "1250.5", "availBal": "1100.0", "upl": "12.4"}]}]})
        if "/account/positions" in str(req.url):
            return httpx.Response(200, json={"code": "0", "data": [{"instId": "BTC-USDT-SWAP", "pos": "5", "avgPx": "95000", "upl": "12.4"}]})
        if "/trade/order" in str(req.url):
            return httpx.Response(200, json={"code": "0", "data": [{"ordId": "okx_ord_1"}]})
        return httpx.Response(200, json={"code": "0", "data": [{"ok": True}]})

    okx = OKXPerpAdapter(
        mode="testnet", api_key="k", api_secret="s", passphrase="p",
        client=httpx.Client(transport=httpx.MockTransport(okx_handler)),
    )
    acc = okx.get_account()
    assert acc.exchange == "okx" and acc.wallet_balance == 1250.5
    pos = okx.get_position("BTCUSDT")
    assert pos.symbol == "BTC-USDT-SWAP" and pos.side == "buy" and pos.qty == 0.05
    ord_okx = okx.place_order(symbol="BTCUSDT", side="buy", order_type="LIMIT", qty=0.05, price=94500)
    assert ord_okx.order_id == "okx_ord_1"

    # 2) Bybit V5 Testnet
    def bybit_handler(req: httpx.Request) -> httpx.Response:
        assert req.headers.get("X-BAPI-SIGN")
        if "/wallet-balance" in str(req.url):
            return httpx.Response(200, json={"retCode": 0, "result": {"list": [{"totalWalletBalance": "2400", "totalAvailableBalance": "2100", "totalPerpUPL": "-5.5"}]}})
        if "/position/list" in str(req.url):
            return httpx.Response(200, json={"retCode": 0, "result": {"list": [{"side": "Sell", "size": "0.1", "avgPrice": "3400", "unrealisedPnl": "-5.5"}]}})
        if "/order/create" in str(req.url):
            return httpx.Response(200, json={"retCode": 0, "result": {"orderId": "byb_ord_9"}})
        return httpx.Response(200, json={"retCode": 0, "result": {"list": []}})

    bybit = BybitLinearAdapter(
        mode="testnet", api_key="bk", api_secret="bs",
        client=httpx.Client(transport=httpx.MockTransport(bybit_handler)),
    )
    assert bybit.get_account().wallet_balance == 2400.0
    bpos = bybit.get_position("ETHUSDT")
    assert bpos.side == "sell" and bpos.qty == 0.1
    assert bybit.place_order(symbol="ETHUSDT", side="sell", order_type="MARKET", qty=0.1).order_id == "byb_ord_9"

    # 3) Hyperliquid Mainnet (Info + custom EIP-712 signer)
    def hl_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        if req.url.path == "/info" and body["type"] == "clearinghouseState":
            return httpx.Response(200, json={
                "marginSummary": {"accountValue": "5000.25"},
                "withdrawable": "4200.0",
                "assetPositions": [{"position": {"coin": "BTC", "szi": "0.08", "entryPx": "95100", "unrealizedPnl": "44.2"}}],
            })
        if req.url.path == "/exchange":
            assert body["signature"]["r"] == "0xdeadbeef"
            return httpx.Response(200, json={"status": "ok", "response": {"data": {"statuses": [{"resting": {"oid": 777}}]}}})
        return httpx.Response(200, json=[])

    hl_ro = HyperliquidAdapter(
        mode="live", wallet_address="0x1234",
        client=httpx.Client(transport=httpx.MockTransport(hl_handler)),
    )
    assert hl_ro.get_account().wallet_balance == 5000.25
    assert hl_ro.get_position("BTCUSDT").symbol == "BTC"
    with pytest.raises(ExchangeError):
        hl_ro.place_order(symbol="BTCUSDT", side="buy", order_type="LIMIT", qty=0.01, price=94000)

    hl_signed = create_adapter(
        "hyperliquid", mode="live", wallet_address="0x1234",
        signer=lambda action, nonce: {"r": "0xdeadbeef", "s": "0x01", "v": 27},
        client=httpx.Client(transport=httpx.MockTransport(hl_handler)),
    )
    hl_ord = hl_signed.place_order(symbol="BTCUSDT", side="buy", order_type="LIMIT", qty=0.01, price=94000)
    assert "777" in hl_ord.order_id

    # Registry & HTTP endpoint
    assert {e["id"] for e in list_exchanges()} == {"binance", "okx", "bybit", "hyperliquid"}
    client = TestClient(SRV.app)
    assert len(client.get("/api/exec/exchanges").json()["exchanges"]) == 4
    assert len(client.get("/api/packs").json()["packs"]) >= 4
