"""Tests for v0.4.0 Wave 1 Track A: live-funds safety, reconcile, API auth & adapters."""
from __future__ import annotations

import json
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from sim.engine import Order, Position
from web import binance_exec as BX
from web import live as LIVE
from web import server as SRV
from web.exchanges import (
    BinanceAdapter,
    BybitLinearAdapter,
    ExchangeError,
    HyperliquidAdapter,
    list_exchanges,
)


# ---------------------------------------------------------------------------
# Offline Binance mock client
# ---------------------------------------------------------------------------

def _exchange_info():
    return {
        "symbols": [
            {
                "symbol": sym,
                "status": "TRADING",
                "filters": [
                    {"filterType": "PRICE_FILTER", "tickSize": "0.01"},
                    {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001"},
                    {"filterType": "MIN_NOTIONAL", "notional": "20"},
                ],
            }
            for sym in ("ETHUSDT", "BTCUSDT")
        ]
    }


class MockBinanceClient(BX.BinanceFuturesClient):
    def __init__(self, *, last_price: float = 1520.0):
        super().__init__(
            base_url=BX.TESTNET_BASE, api_key="k_test", api_secret="s_test", client=Mock(),
        )
        self._time_synced = True
        self.calls: list[tuple[str, str, dict]] = []
        self.place_calls: list[dict] = []
        self.accepted_orders: list[dict] = []
        self.position_amt = 0.0
        self.open_orders: list[dict] = []
        self.open_algo_orders: list[dict] = []
        self.last_price = last_price
        self._oid = 100
        self._aid = 2000
        # failure injection
        self.income_rows: list[dict] | None = []
        self.income_error = False
        self.fail_sl_remaining = 0
        self.fail_all_sl = False
        self.fail_close_remaining = 0
        self.fail_all_close = False
        self.timeout_entry_once = False
        self.timeout_entry_type = "LIMIT"
        self.fail_query = False

    def sync_time(self) -> int:
        self._time_synced = True
        return 0

    def request(self, method: str, path: str, params: dict | None = None, *, signed: bool = True):
        p = dict(params or {})
        m = method.upper()
        self.calls.append((m, path, p))
        if path == "/fapi/v1/exchangeInfo":
            return _exchange_info()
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
        if path == "/fapi/v1/income":
            if self.income_error:
                raise BX.ExecutionError("income endpoint unavailable")
            return list(self.income_rows or [])
        if m == "GET" and path == "/fapi/v1/order":
            if self.fail_query:
                raise BX.ExecutionError("query failed")
            cid = p.get("origClientOrderId")
            oid = p.get("orderId")
            for o in self.accepted_orders:
                if cid and o.get("clientOrderId") == cid:
                    return o
                if oid is not None and str(o.get("orderId")) == str(oid):
                    return o
            raise BX.ExecutionError("币安接口错误 HTTP 400 (code=-2013): Order does not exist.")
        if m == "GET" and path == "/fapi/v1/algoOrder":
            if self.fail_query:
                raise BX.ExecutionError("query failed")
            cid = p.get("clientAlgoId")
            aid = p.get("algoId")
            for o in self.accepted_orders:
                if cid and o.get("clientAlgoId") == cid:
                    return o
                if aid is not None and str(o.get("algoId")) == str(aid):
                    return o
            raise BX.ExecutionError("币安接口错误 HTTP 400 (code=-2013): Order does not exist.")
        if m == "POST" and path == "/fapi/v1/order":
            self.place_calls.append(dict(p))
            if str(p.get("type") or "").upper() in BX._ALGO_ORDER_TYPES:
                raise BX.ExecutionError("code=-4120: use algo order API")
            if p.get("type") == "MARKET" and str(p.get("reduceOnly")).lower() == "true":
                if self.fail_all_close or self.fail_close_remaining > 0:
                    if self.fail_close_remaining > 0:
                        self.fail_close_remaining -= 1
                    raise BX.ExecutionError("close rejected")
                self.position_amt = 0.0
                self._oid += 1
                rec = {"orderId": self._oid, "clientOrderId": p.get("newClientOrderId", ""),
                       "status": "FILLED", **p}
                self.accepted_orders.append(rec)
                return rec
            if self.timeout_entry_once and p.get("type") == self.timeout_entry_type:
                self.timeout_entry_once = False
                self._oid += 1
                rec = {"orderId": self._oid, "clientOrderId": p.get("newClientOrderId", ""),
                       "status": "NEW", **p}
                self.open_orders.append(rec)
                self.accepted_orders.append(rec)
                raise TimeoutError("lost response after exchange accepted order")
            self._oid += 1
            rec = {"orderId": self._oid, "clientOrderId": p.get("newClientOrderId", ""),
                   "status": "NEW", **p}
            self.accepted_orders.append(rec)
            if p.get("type") != "MARKET":
                self.open_orders.append(rec)
            return rec
        if m == "POST" and path == "/fapi/v1/algoOrder":
            self.place_calls.append(dict(p))
            assert p.get("algoType") == "CONDITIONAL"
            assert "triggerPrice" in p and "stopPrice" not in p
            assert "newClientOrderId" not in p
            is_sl = (str(p.get("type") or "").upper() == "STOP_MARKET"
                     and str(p.get("closePosition")).lower() == "true")
            if is_sl and (self.fail_all_sl or self.fail_sl_remaining > 0):
                if self.fail_sl_remaining > 0:
                    self.fail_sl_remaining -= 1
                raise BX.ExecutionError("SL rejected by exchange")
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
                "closePosition": str(p.get("closePosition")).lower() == "true",
                "reduceOnly": str(p.get("reduceOnly")).lower() == "true",
                "algoStatus": "WORKING",
            }
            if self.timeout_entry_once and p.get("type") == self.timeout_entry_type:
                self.timeout_entry_once = False
                self.open_algo_orders.append(rec)
                self.accepted_orders.append(rec)
                raise TimeoutError("lost response after exchange accepted algo order")
            self.open_algo_orders.append(rec)
            self.accepted_orders.append(rec)
            return {"code": 200, "msg": "success", "algoId": self._aid,
                    "clientAlgoId": rec["clientAlgoId"]}
        if m == "DELETE" and path == "/fapi/v1/order":
            self.open_orders = [o for o in self.open_orders if o["orderId"] != p.get("orderId")]
            return {"status": "CANCELED"}
        if m == "DELETE" and path == "/fapi/v1/algoOrder":
            self.open_algo_orders = [
                o for o in self.open_algo_orders
                if o["algoId"] != p.get("algoId")
                and o["clientAlgoId"] != p.get("clientAlgoId")
            ]
            return {"code": "200", "msg": "success"}
        if m == "DELETE" and path == "/fapi/v1/allOpenOrders":
            self.open_orders.clear()
            return {"code": 200}
        if m == "DELETE" and path == "/fapi/v1/algoOpenOrders":
            self.open_algo_orders.clear()
            return {"code": 200}
        return {"ok": True}


def make_bridge(tmp_path, *, mode: str = "testnet", **cfg):
    bridge = BX.ExecutionBridge(
        cfg_path=tmp_path / "exec.json", audit_path=tmp_path / "audit.jsonl",
    )
    payload = {
        "testnet_api_key": "tn_key_12345678",
        "testnet_api_secret": "tn_secret_12345678",
        "mode": mode,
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
    return bridge


def attach_mock(bridge, mock):
    bridge._clients["testnet"] = mock
    return mock


def sync_kwargs(**overrides):
    base = dict(
        source="binance", symbol="ETHUSDT",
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


# ---------------------------------------------------------------------------
# 1. Reconciliation
# ---------------------------------------------------------------------------

def test_reconcile_paper_mode_is_skipped(tmp_path):
    bridge = BX.ExecutionBridge(
        cfg_path=tmp_path / "exec.json", audit_path=tmp_path / "audit.jsonl",
    )
    res = bridge.reconcile_with_exchange(None, "ETHUSDT")
    assert res == {"ok": True, "mode": "paper", "status": "skipped", "drifts": []}


def test_reconcile_exchange_open_local_flat_halts_and_blocks_entries(tmp_path):
    bridge = make_bridge(tmp_path)
    mock = attach_mock(bridge, MockBinanceClient())
    mock.position_amt = 0.195

    res = bridge.reconcile_with_exchange(None, "ETHUSDT")
    assert res["ok"] is False
    assert res["status"] == "halted"
    assert any(d["type"] == "exchange_open_local_flat" for d in res["drifts"])
    assert bridge.get_config()["reconcile_halted"] is True
    assert bridge.get_config()["reconcile_halt_reason"] == "exchange_open_local_flat"
    status = bridge.status("ETHUSDT")
    assert status["reconcile_halted"] is True
    assert status["reconcile_last_status"] == "halted"
    assert status["reconcile_last_ts"] > 0
    assert status["reconcile"]["last_drifts"] == ["exchange_open_local_flat"]

    # New entries must be blocked while reconcile_halted.
    before = len(mock.place_calls)
    bridge.sync_transition(**sync_kwargs(current_order=entry_order()))
    assert len(mock.place_calls) == before
    assert any(r["action"] == "risk_block" for r in bridge.status("ETHUSDT")["logs"])

    # Non-force acknowledgement must refuse while the unresolved drift remains.
    refused = bridge.acknowledge_reconcile("ETHUSDT")
    assert refused["ok"] is False and refused["reconcile_halted"] is True
    assert bridge.get_config()["reconcile_halted"] is True
    assert any(r["action"] == "reconcile_ack_refused" for r in bridge.status("ETHUSDT")["logs"])

    # Explicit force=True acknowledgement clears the lock.
    ack = bridge.acknowledge_reconcile("ETHUSDT", force=True)
    assert ack["ok"] is True and ack["reconcile_halted"] is False
    assert bridge.get_config()["reconcile_halted"] is False


def test_reconcile_local_open_exchange_flat_and_side_qty_mismatch(tmp_path):
    bridge = make_bridge(tmp_path)
    mock = attach_mock(bridge, MockBinanceClient())
    local = {"side": "buy", "qty": 0.195, "sl": 1498.0}

    res = bridge.reconcile_with_exchange(local, "ETHUSDT")
    assert res["status"] == "halted"
    assert any(d["type"] == "local_open_exchange_flat" for d in res["drifts"])

    # Exchange short 0.5 vs local long 0.195 -> side + qty mismatch (and missing SL auto-replaced)
    mock.position_amt = -0.5
    bridge.acknowledge_reconcile("ETHUSDT", force=True)
    res2 = bridge.reconcile_with_exchange(local, "ETHUSDT")
    types = {d["type"] for d in res2["drifts"]}
    assert {"side_mismatch", "qty_mismatch", "missing_stop_loss"}.issubset(types)
    assert res2["reconcile_halted"] is True
    # Protective SL replacement uses close side BUY for a short exchange position.
    sl_orders = [o for o in mock.open_algo_orders if o["clientAlgoId"].startswith("SET_SL_")]
    assert sl_orders and sl_orders[0]["side"] == "BUY"


def test_reconcile_missing_stop_loss_replaces_sl_immediately(tmp_path):
    bridge = make_bridge(tmp_path)
    mock = attach_mock(bridge, MockBinanceClient())
    mock.position_amt = 0.195
    local = {"side": "buy", "qty": 0.195, "sl": 1498.0}

    res = bridge.reconcile_with_exchange(local, "ETHUSDT")
    assert res["ok"] is True
    assert res["status"] == "drift"
    drift = next(d for d in res["drifts"] if d["type"] == "missing_stop_loss")
    assert drift["replaced"] is True
    assert drift["sl_price"] == "1498"
    assert bridge.get_config()["reconcile_halted"] is False
    sl = [o for o in mock.open_algo_orders if o["clientAlgoId"].startswith("SET_SL_")]
    assert len(sl) == 1
    assert sl[0]["orderType"] == "STOP_MARKET"
    assert sl[0]["triggerPrice"] == "1498"
    assert sl[0]["closePosition"] is True

    # A second reconcile now sees the protective SL and reports no drift.
    res2 = bridge.reconcile_with_exchange(local, "ETHUSDT")
    assert res2["status"] == "ok" and res2["drifts"] == []


# ---------------------------------------------------------------------------
# 2. Serialized queue, unique tags, SL retry / rollback, ambiguous entry
# ---------------------------------------------------------------------------

def test_client_order_id_is_unique_bounded_and_charset_safe(tmp_path):
    bridge = make_bridge(tmp_path)
    ids = [bridge._tag("ENT") for _ in range(300)]
    assert len(set(ids)) == 300
    for cid in ids:
        assert cid.startswith("SET_ENT_")
        assert len(cid) <= 36
        assert all(ch.isalnum() or ch in "_-" for ch in cid)


def test_sl_placement_retries_with_same_client_order_id(tmp_path):
    bridge = make_bridge(tmp_path, sl_retry_attempts=3)
    mock = attach_mock(bridge, MockBinanceClient())
    mock.position_amt = 0.195
    mock.fail_sl_remaining = 2

    bridge.sync_transition(**sync_kwargs(current_position=buy_position()))
    sl_calls = [c for c in mock.place_calls if c.get("type") == "STOP_MARKET"
                and str(c.get("closePosition")).lower() == "true"]
    assert len(sl_calls) == 3
    cids = {c.get("clientAlgoId") for c in sl_calls}
    assert len(cids) == 1
    cid = next(iter(cids))
    assert cid.startswith("SET_SL_") and len(cid) <= 36
    assert bridge.get_config()["safety_halted"] is False
    # TP orders were placed after SL finally succeeded.
    assert any(o["clientAlgoId"].startswith("SET_TP1_") for o in mock.open_algo_orders)


def test_sl_failure_triggers_emergency_close_and_safety_halt(tmp_path):
    bridge = make_bridge(tmp_path, sl_retry_attempts=2)
    mock = attach_mock(bridge, MockBinanceClient())
    mock.position_amt = 0.195
    mock.fail_all_sl = True

    bridge.sync_transition(**sync_kwargs(current_position=buy_position()))
    cfg = bridge.get_config()
    assert cfg["safety_halted"] is True
    assert cfg["safety_halt_reason"] == "sl_placement_failed_emergency_closed"
    assert mock.position_amt == 0.0
    close_calls = [c for c in mock.place_calls if c.get("type") == "MARKET"]
    assert close_calls and str(close_calls[0].get("reduceOnly")).lower() == "true"
    assert not any(o["clientAlgoId"].startswith("SET_TP") for o in mock.open_algo_orders)
    assert any(r["action"] == "safety_halt" for r in bridge.status("ETHUSDT")["logs"])

    # Safety halt blocks new entries until acknowledged.
    before = len(mock.place_calls)
    bridge.sync_transition(**sync_kwargs(current_order=entry_order()))
    assert len(mock.place_calls) == before
    bridge.acknowledge_reconcile("ETHUSDT")
    assert bridge.get_config()["safety_halted"] is False


def test_sl_failure_when_emergency_close_also_fails(tmp_path):
    bridge = make_bridge(tmp_path, sl_retry_attempts=2, close_retry_attempts=2)
    mock = attach_mock(bridge, MockBinanceClient())
    mock.position_amt = 0.195
    mock.fail_all_sl = True
    mock.fail_all_close = True

    bridge.sync_transition(**sync_kwargs(current_position=buy_position()))
    cfg = bridge.get_config()
    assert cfg["safety_halted"] is True
    assert cfg["safety_halt_reason"] == "sl_placement_failed_close_failed"
    assert mock.position_amt == 0.195
    close_calls = [c for c in mock.place_calls if c.get("type") == "MARKET"]
    assert len(close_calls) == 2


@pytest.mark.parametrize("order", [
    Order("limit", "buy", 1520.0, 1498.0, 1583.0, 1608.0),
    entry_order(),
])
def test_ambiguous_entry_timeout_recovers_by_client_order_id(tmp_path, order):
    bridge = make_bridge(tmp_path)
    mock = attach_mock(bridge, MockBinanceClient())
    mock.timeout_entry_once = True
    mock.timeout_entry_type = "LIMIT" if order.kind == "limit" else "STOP_MARKET"

    bridge.sync_transition(**sync_kwargs(current_order=order))
    entry_places = [
        c for c in mock.place_calls
        if (c.get("newClientOrderId") or c.get("clientAlgoId") or "").startswith("SET_ENT_")
    ]
    assert len(entry_places) == 1
    logs = bridge.status("ETHUSDT")["logs"]
    assert any(r["action"] == "entry_recovered" for r in logs)
    assert any(r["action"] == "place_entry" for r in logs)
    assert not any(r["action"] == "exec_error" for r in logs)


# ---------------------------------------------------------------------------
# 3. Exchange-realized daily PnL circuit breaker
# ---------------------------------------------------------------------------

def test_daily_loss_breaker_uses_exchange_pnl_and_force_closes(tmp_path):
    bridge = make_bridge(tmp_path, max_daily_loss_usdt=15.0, breaker_force_close=True)
    mock = attach_mock(bridge, MockBinanceClient())
    mock.position_amt = 0.195
    mock.income_rows = [
        {"incomeType": "REALIZED_PNL", "income": "-12.0", "asset": "USDT"},
        {"incomeType": "REALIZED_PNL", "income": "-8.5", "asset": "USDT"},
        {"incomeType": "COMMISSION", "income": "-0.5", "asset": "USDT"},
    ]

    bridge.sync_transition(**sync_kwargs(current_order=entry_order()))
    cfg = bridge.get_config()
    assert cfg["pnl_source"] == "exchange"
    assert cfg["daily_realized_pnl_usdt"] == pytest.approx(-20.5)
    assert cfg["daily_loss_tripped"] is True
    assert cfg["breaker_triggered"] is True
    assert cfg["breaker_force_closed"] is True
    assert mock.position_amt == 0.0
    assert not any((c.get("newClientOrderId") or c.get("clientAlgoId") or "").startswith("SET_ENT_") for c in mock.place_calls)
    assert any(m == "DELETE" and p == "/fapi/v1/allOpenOrders" for m, p, _ in mock.calls)
    close_calls = [c for c in mock.place_calls if c.get("type") == "MARKET"]
    assert close_calls and str(close_calls[0].get("reduceOnly")).lower() == "true"


def test_daily_loss_breaker_force_close_disabled(tmp_path):
    bridge = make_bridge(tmp_path, max_daily_loss_usdt=15.0, breaker_force_close=False)
    mock = attach_mock(bridge, MockBinanceClient())
    mock.position_amt = 0.195
    mock.income_rows = [{"incomeType": "REALIZED_PNL", "income": "-25.0"}]

    bridge.sync_transition(**sync_kwargs(current_order=entry_order()))
    cfg = bridge.get_config()
    assert cfg["breaker_triggered"] is True
    assert cfg["breaker_force_closed"] is False
    assert cfg["daily_loss_tripped"] is True
    assert mock.position_amt == 0.195
    assert not any((c.get("newClientOrderId") or c.get("clientAlgoId") or "").startswith("SET_ENT_") for c in mock.place_calls)


def test_daily_loss_breaker_falls_back_to_engine_pnl(tmp_path):
    bridge = make_bridge(tmp_path, max_daily_loss_usdt=15.0, breaker_force_close=False)
    mock = attach_mock(bridge, MockBinanceClient())
    mock.income_error = True

    bridge.sync_transition(**sync_kwargs(
        previous_position=buy_position(), current_position=buy_position(),
        previous_done=False, current_done=True, outcome="超时平仓", net_R=-2.0,
    ))
    cfg = bridge.get_config()
    assert cfg["pnl_source"] == "engine_fallback"
    assert cfg["daily_realized_pnl_usdt"] == pytest.approx(-20.0)
    assert cfg["daily_loss_tripped"] is True
    assert cfg["breaker_triggered"] is True


# ---------------------------------------------------------------------------
# 4. LiveEngine serialized execution queue + reconcile wiring
# ---------------------------------------------------------------------------

def _make_engine(tmp_path, monkeypatch):
    monkeypatch.setattr(LIVE, "LIVE_EP_DIR", tmp_path / "episodes")
    monkeypatch.setattr(LIVE, "LIVE_CARDS_DIR", tmp_path / "cards_live")
    engine = LIVE.LiveEngine(
        "ETHUSDT", "15m", source="binance_spot",
        settings_path=tmp_path / "settings.json", heat_cache=None,
    )
    engine._heat_feeds.clear()
    return engine


def test_live_engine_serializes_exchange_transitions_fifo(tmp_path, monkeypatch):
    engine = _make_engine(tmp_path, monkeypatch)
    try:
        events: list[str] = []
        counter = {"n": 0}

        class FakeExec:
            def get_config(self):
                return {"mode": "testnet"}

            def sync_transition(self, **kwargs):
                counter["n"] += 1
                idx = counter["n"]
                events.append(f"start{idx}")
                time.sleep(0.02)
                events.append(f"end{idx}")

            def reconcile_with_exchange(self, local_position=None, symbol=None):
                events.append("reconcile")

        monkeypatch.setattr(LIVE.EXEC_MOD, "EXEC", FakeExec())
        engine.runner = SimpleNamespace(
            state=SimpleNamespace(pending=None, position=None), done=False, ep=None,
        )
        engine._sync_exchange(previous_order=None, previous_position=None, previous_done=False)
        engine._sync_exchange(previous_order=None, previous_position=None, previous_done=False)

        deadline = time.monotonic() + 2.0
        while len(events) < 4 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert events == ["start1", "end1", "start2", "end2"]
        assert engine._exec_thread is not None and engine._exec_thread.daemon
        assert sum(1 for t in engine._threads if t is engine._exec_thread) == 0
    finally:
        engine.stop()
        assert engine._exec_thread is None or not engine._exec_thread.is_alive()


def test_live_engine_schedules_startup_and_periodic_reconcile(tmp_path, monkeypatch):
    engine = _make_engine(tmp_path, monkeypatch)
    try:
        seen: list[dict] = []

        class FakeExec:
            mode = "testnet"

            def get_config(self):
                return {"mode": self.mode}

            def reconcile_with_exchange(self, local_position=None, symbol=None):
                seen.append({"local": local_position, "symbol": symbol})

        fake = FakeExec()
        monkeypatch.setattr(LIVE.EXEC_MOD, "EXEC", fake)
        engine.runner = SimpleNamespace(
            state=SimpleNamespace(pending=None, position=buy_position()), done=False, ep=None,
        )
        engine._schedule_reconcile(force=True)
        deadline = time.monotonic() + 2.0
        while len(seen) < 1 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert seen[0]["symbol"] == "ETHUSDT"
        assert seen[0]["local"]["side"] == "buy" and seen[0]["local"]["sl"] == 1498.0

        # Periodic check respects interval and paper mode skips entirely.
        engine.reconcile_interval_sec = 9999
        engine._schedule_reconcile()
        time.sleep(0.05)
        assert len(seen) == 1
        fake.mode = "paper"
        engine._schedule_reconcile(force=True)
        time.sleep(0.05)
        assert len(seen) == 1
    finally:
        engine.stop()
        assert engine._exec_thread is None or not engine._exec_thread.is_alive()


# ---------------------------------------------------------------------------
# 5. API auth, secret hygiene, origin guard, import hardening
# ---------------------------------------------------------------------------

def _api_bridge(tmp_path, monkeypatch, **cfg):
    bridge = BX.ExecutionBridge(
        cfg_path=tmp_path / "exec.json", audit_path=tmp_path / "audit.jsonl",
    )
    if cfg:
        res = bridge.set_config(cfg)
        assert res["ok"] is True, res
    monkeypatch.setattr(BX, "EXEC", bridge)
    return bridge


def test_exec_status_never_exposes_confirm_phrase(tmp_path, monkeypatch):
    _api_bridge(tmp_path, monkeypatch)
    from fastapi.testclient import TestClient
    client = TestClient(SRV.app)
    res = client.get("/api/exec/status?symbol=ETHUSDT")
    assert res.status_code == 200
    data = res.json()
    assert "live_confirm_phrase" not in data["config"]
    assert data["config"]["live_confirm_required"] is True
    assert data["config"]["live_armed"] is False
    assert "ENABLE_LIVE_TRADING" not in res.text


def test_api_token_auth_accepts_bearer_and_x_api_key(tmp_path, monkeypatch):
    _api_bridge(tmp_path, monkeypatch)
    token = "test-api-token-abc"
    monkeypatch.setenv("TRADER_API_TOKEN", token)
    from fastapi.testclient import TestClient
    client = TestClient(SRV.app)

    assert client.get("/api/exec/status?symbol=ETHUSDT").status_code == 401
    assert client.post("/api/exec/config", json={"risk_usdt": 12}).status_code == 401
    assert client.post("/api/exec/config", json={"risk_usdt": 12},
                       headers={"Authorization": "Bearer wrong"}).status_code == 401

    ok_bearer = client.get("/api/exec/status?symbol=ETHUSDT",
                           headers={"Authorization": "Bearer test-api-token-abc"})
    assert ok_bearer.status_code == 200
    ok_key = client.post("/api/exec/config", json={"risk_usdt": 12},
                         headers={"X-API-Key": "test-api-token-abc"})
    assert ok_key.status_code == 200 and ok_key.json()["ok"] is True
    # State-changing route protected even for cards import.
    assert client.post("/api/experience-cards/import", json={"cards": []}).status_code == 401


def test_non_loopback_requires_token_and_refuses_live_mode(tmp_path, monkeypatch):
    _api_bridge(tmp_path, monkeypatch)
    monkeypatch.delenv("TRADER_API_TOKEN", raising=False)
    monkeypatch.setattr(SRV, "BIND_HOST", "0.0.0.0")
    from fastapi.testclient import TestClient
    client = TestClient(SRV.app)

    # Read-only access remains available; mutations are refused without a token.
    assert client.get("/api/exec/status?symbol=ETHUSDT").status_code == 200
    assert client.post("/api/exec/config", json={"risk_usdt": 12}).status_code == 403
    assert client.post("/api/exec/config", json={
        "mode": "live", "confirm_live": BX.LIVE_CONFIRM_PHRASE,
    }).status_code == 403

    # With a valid token live mode can be enabled if keys + confirmation are present.
    bridge = BX.EXEC
    assert bridge.set_config({
        "live_api_key": "lv_key_12345678",
        "live_api_secret": "lv_secret_12345678",
    })["ok"] is True
    token = "nonloop-token-xyz"
    monkeypatch.setenv("TRADER_API_TOKEN", token)
    res = client.post(
        "/api/exec/config",
        json={"mode": "live", "confirm_live": BX.LIVE_CONFIRM_PHRASE},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert res.status_code == 200 and res.json()["ok"] is True
    assert res.json()["config"]["live_armed"] is True


def test_origin_guard_rejects_cross_origin_without_token(tmp_path, monkeypatch):
    _api_bridge(tmp_path, monkeypatch)
    monkeypatch.delenv("TRADER_API_TOKEN", raising=False)
    monkeypatch.setattr(SRV, "BIND_HOST", "127.0.0.1")
    from fastapi.testclient import TestClient
    client = TestClient(SRV.app)

    bad = client.post("/api/exec/config", json={"risk_usdt": 11},
                      headers={"Origin": "http://evil.example"})
    assert bad.status_code == 403
    same = client.post("/api/exec/config", json={"risk_usdt": 11},
                       headers={"Origin": "http://testserver"})
    assert same.status_code == 200 and same.json()["ok"] is True

    # Cross-origin is allowed when carrying a valid token (non-browser client).
    token = "origin-token-xyz"
    monkeypatch.setenv("TRADER_API_TOKEN", token)
    tok = client.post(
        "/api/exec/config", json={"risk_usdt": 13},
        headers={"Origin": "http://evil.example", "Authorization": "Bearer origin-token-xyz"},
    )
    assert tok.status_code == 200 and tok.json()["ok"] is True


def test_reconcile_http_endpoint_triggers_and_acknowledges(tmp_path, monkeypatch):
    _api_bridge(tmp_path, monkeypatch)
    monkeypatch.delenv("TRADER_API_TOKEN", raising=False)
    monkeypatch.setattr(SRV, "BIND_HOST", "127.0.0.1")
    from fastapi.testclient import TestClient
    client = TestClient(SRV.app)

    res = client.post("/api/exec/reconcile", json={"symbol": "ETHUSDT"})
    assert res.status_code == 200 and res.json()["status"] == "skipped"
    st = client.get("/api/exec/reconcile")
    assert st.status_code == 200 and st.json()["ok"] is True
    ack = client.post("/api/exec/reconcile", json={"symbol": "ETHUSDT", "acknowledge": True})
    assert ack.status_code == 200 and ack.json()["ok"] is True


def test_experience_cards_import_validation_and_sanitization(tmp_path, monkeypatch):
    captured: dict = {}

    def fake_import(payload):
        captured["payload"] = payload
        n = sum(len(v) for v in (payload.get("cycles") or {}).values())
        n += len(payload.get("cards") or [])
        return {"added": n, "skipped": 0, "total_input": n}

    monkeypatch.setattr(SRV.CARDS, "import_cards", fake_import)
    monkeypatch.delenv("TRADER_API_TOKEN", raising=False)
    monkeypatch.setattr(SRV, "BIND_HOST", "127.0.0.1")
    from fastapi.testclient import TestClient
    client = TestClient(SRV.app)

    ok = client.post("/api/experience-cards/import", json={
        "cards": [{"card_id": "c1", "text": "hello\x01world"}],
    })
    assert ok.status_code == 200 and ok.json()["ok"] is True
    assert captured["payload"]["cards"][0]["text"] == "helloworld"

    # List payload form is also accepted.
    ok2 = client.post("/api/experience-cards/import", json=[{"card_id": "c2", "text": "x"}])
    assert ok2.status_code == 200 and ok2.json()["ok"] is True

    too_many = {"cards": [{"card_id": f"c{i}", "text": "x"} for i in range(501)]}
    assert client.post("/api/experience-cards/import", json=too_many).status_code == 400
    too_long = {"cards": [{"card_id": "c3", "text": "x" * 5000}]}
    assert client.post("/api/experience-cards/import", json=too_long).status_code == 400
    assert client.post("/api/experience-cards/import",
                       json={"cards": ["not-a-dict"]}).status_code == 400
    assert client.post("/api/experience-cards/import",
                       json={"cards": [{"text": "missing id"}]}).status_code == 400
    assert client.post("/api/experience-cards/import",
                       json={"cards": "not-a-list"}).status_code == 400


# ---------------------------------------------------------------------------
# 6. Multi-exchange adapter fixes & wiring metadata
# ---------------------------------------------------------------------------

def test_binance_adapter_routes_conditional_orders_to_algo_api():
    seen: list[tuple[str, dict]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append((req.url.path, dict(req.url.params)))
        if req.url.path == "/fapi/v1/algoOrder":
            return httpx.Response(200, json={"algoId": 555, "clientAlgoId": "c1"})
        if req.url.path == "/fapi/v1/order":
            return httpx.Response(200, json={"orderId": 777})
        return httpx.Response(200, json={"symbols": []})

    adapter = BinanceAdapter(
        mode="testnet", api_key="k", api_secret="s",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    sl = adapter.place_order(
        symbol="BTCUSDT", side="sell", order_type="STOP_MARKET",
        qty=0.1, price=95000.0, reduce_only=True, client_order_id="c1",
    )
    assert sl.order_id == "555"
    path, params = seen[-1]
    assert path == "/fapi/v1/algoOrder"
    assert params.get("algoType") == "CONDITIONAL"
    assert params.get("triggerPrice") == "95000"
    assert params.get("clientAlgoId") == "c1"

    lim = adapter.place_order(
        symbol="BTCUSDT", side="buy", order_type="LIMIT", qty=0.1, price=94000.0,
    )
    assert lim.order_id == "777"
    assert seen[-1][0] == "/fapi/v1/order"


def test_bybit_get_position_selects_matching_symbol_row():
    rows = [
        {"symbol": "BTCUSDT", "side": "Buy", "size": "0.5", "avgPrice": "60000", "unrealisedPnl": "1"},
        {"symbol": "ETHUSDT", "side": "Sell", "size": "0.2", "avgPrice": "3000", "unrealisedPnl": "-2"},
    ]

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"retCode": 0, "result": {"list": rows}})

    adapter = BybitLinearAdapter(
        mode="testnet", api_key="bk", api_secret="bs",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    pos = adapter.get_position("ETHUSDT")
    assert pos.symbol == "ETHUSDT" and pos.side == "sell" and pos.qty == 0.2

    # Non-zero size fallback when symbol fields are missing (legacy payload shape).
    legacy = [{"side": "Buy", "size": "0.3", "avgPrice": "100", "unrealisedPnl": "0"}]
    adapter2 = BybitLinearAdapter(
        mode="testnet", api_key="bk", api_secret="bs",
        client=httpx.Client(transport=httpx.MockTransport(
            lambda req: httpx.Response(200, json={"retCode": 0, "result": {"list": legacy}}))),
    )
    assert adapter2.get_position("BTCUSDT").qty == 0.3


def test_hyperliquid_order_id_extraction_and_registry_metadata():
    def make_handler(statuses):
        def handler(req: httpx.Request) -> httpx.Response:
            body = json.loads(req.content.decode("utf-8"))
            if req.url.path == "/exchange":
                return httpx.Response(200, json={
                    "status": "ok", "response": {"data": {"statuses": statuses}},
                })
            return httpx.Response(200, json=[])
        return handler

    signer = lambda action, nonce: {"r": "0x1", "s": "0x2", "v": 27}
    filled = HyperliquidAdapter(
        mode="live", wallet_address="0x1234", signer=signer,
        client=httpx.Client(transport=httpx.MockTransport(
            make_handler([{"filled": {"oid": 888, "totalSz": "0.1"}}]))),
    )
    assert filled.place_order(
        symbol="BTCUSDT", side="buy", order_type="LIMIT", qty=0.1, price=90000,
    ).order_id == "888"

    resting = HyperliquidAdapter(
        mode="live", wallet_address="0x1234", signer=signer,
        client=httpx.Client(transport=httpx.MockTransport(
            make_handler([{"resting": {"oid": 777}}]))),
    )
    assert resting.place_order(
        symbol="BTCUSDT", side="buy", order_type="LIMIT", qty=0.1, price=90000,
    ).order_id == "777"

    direct = HyperliquidAdapter(
        mode="live", wallet_address="0x1234", signer=signer,
        client=httpx.Client(transport=httpx.MockTransport(make_handler([{"oid": 999}]))),
    )
    assert direct.place_order(
        symbol="BTCUSDT", side="buy", order_type="LIMIT", qty=0.1, price=90000,
    ).order_id == "999"

    exchanges = {e["id"]: e for e in list_exchanges()}
    for ex_id in ("binance", "okx", "bybit"):
        assert exchanges[ex_id]["execution_wired"] is True
        assert exchanges[ex_id]["status"] == "live_wired"
    assert exchanges["hyperliquid"]["execution_wired"] is False
    assert exchanges["hyperliquid"]["status"] == "adapter_only"
    assert exchanges["hyperliquid"]["testnet"] is False


def test_dockerfile_documents_api_token_guidance():
    from pathlib import Path
    text = (Path(__file__).resolve().parent.parent / "Dockerfile").read_text(encoding="utf-8")
    assert 'TRADER_API_TOKEN=""' in text
    assert "0.0.0.0" in text


# ---------------------------------------------------------------------------
# 7. Review follow-up regressions (P1 execution mutex, pagination, hardening)
# ---------------------------------------------------------------------------

def test_emergency_close_and_sync_transition_serialized_no_post_kill_entry(tmp_path):
    bridge = make_bridge(tmp_path)
    mock = attach_mock(bridge, MockBinanceClient())
    entered_cancel = threading.Event()
    release_cancel = threading.Event()
    orig_cancel_all = mock.cancel_all_orders

    def slow_cancel_all(symbol):
        entered_cancel.set()
        assert release_cancel.wait(2.0)
        return orig_cancel_all(symbol)

    mock.cancel_all_orders = slow_cancel_all
    kill_result: dict = {}
    sync_errors: list[BaseException] = []

    def run_kill():
        kill_result["res"] = bridge.emergency_close("ETHUSDT")

    def run_sync():
        try:
            bridge.sync_transition(**sync_kwargs(current_order=entry_order()))
        except BaseException as exc:  # pragma: no cover - surfaced by assertion
            sync_errors.append(exc)

    kill_thread = threading.Thread(target=run_kill)
    kill_thread.start()
    assert entered_cancel.wait(2.0)
    sync_thread = threading.Thread(target=run_sync)
    sync_thread.start()
    # While emergency_close holds the execution mutex, sync_transition must wait.
    time.sleep(0.08)
    assert sync_thread.is_alive()
    assert not any(
        (c.get("newClientOrderId") or c.get("clientAlgoId") or "").startswith("SET_ENT_")
        for c in mock.place_calls
    )
    release_cancel.set()
    kill_thread.join(2.0)
    sync_thread.join(2.0)
    assert not kill_thread.is_alive() and not sync_thread.is_alive()
    assert not sync_errors
    assert kill_result["res"]["ok"] is True
    assert bridge.get_config()["mode"] == "paper"
    assert not any(
        (c.get("newClientOrderId") or c.get("clientAlgoId") or "").startswith("SET_ENT_")
        for c in mock.place_calls
    )
    logs = bridge.status("ETHUSDT")["logs"]
    assert any(r["action"] == "kill_switch" for r in logs)
    assert not any(r["action"] == "place_entry" for r in logs)


def test_sync_transition_holds_mutex_until_completion_then_kill_cleans_up(tmp_path):
    bridge = make_bridge(tmp_path)
    mock = attach_mock(bridge, MockBinanceClient())
    entered_position = threading.Event()
    release_position = threading.Event()
    orig_get_position = mock.get_position
    paused = {"done": False}

    def slow_get_position(symbol):
        if not paused["done"]:
            paused["done"] = True
            entered_position.set()
            assert release_position.wait(2.0)
        return orig_get_position(symbol)

    mock.get_position = slow_get_position
    kill_result: dict = {}

    sync_thread = threading.Thread(
        target=lambda: bridge.sync_transition(**sync_kwargs(current_order=entry_order()))
    )
    sync_thread.start()
    assert entered_position.wait(2.0)
    kill_thread = threading.Thread(target=lambda: kill_result.setdefault("res", bridge.emergency_close("ETHUSDT")))
    kill_thread.start()
    # emergency_close must block on the execution mutex while sync_transition is mid-flight.
    time.sleep(0.08)
    assert kill_thread.is_alive()
    release_position.set()
    sync_thread.join(2.0)
    kill_thread.join(2.0)
    assert not sync_thread.is_alive() and not kill_thread.is_alive()
    assert kill_result["res"]["ok"] is True
    assert bridge.get_config()["mode"] == "paper"
    assert mock.open_orders == [] and mock.open_algo_orders == []
    logs = bridge.status("ETHUSDT")["logs"]
    actions = [r["action"] for r in logs]
    assert "place_entry" in actions and "kill_switch" in actions
    assert actions.index("place_entry") < actions.index("kill_switch")


def test_income_pagination_sums_all_realized_pnl_pages(tmp_path):
    class PagedIncomeClient(MockBinanceClient):
        def __init__(self, rows):
            super().__init__()
            self.income_data = rows
            self.income_calls: list[dict] = []

        def request(self, method, path, params=None, *, signed=True):
            p = dict(params or {})
            if method.upper() == "GET" and path == "/fapi/v1/income":
                self.income_calls.append(p)
                start = int(p.get("startTime") or 0)
                limit = int(p.get("limit") or 1000)
                return [r for r in self.income_data if int(r["time"]) >= start][:limit]
            return super().request(method, path, params, signed=signed)

    base = (int(time.time() * 1000) // 86_400_000) * 86_400_000
    rows = [
        {"tranId": f"t{i}", "time": base + i + 1, "incomeType": "REALIZED_PNL",
         "income": "-0.01", "asset": "USDT", "symbol": "ETHUSDT"}
        for i in range(2500)
    ]
    client = PagedIncomeClient(rows)
    total = client.get_daily_realized_pnl(start_time_ms=0)
    assert total == pytest.approx(-25.0)
    assert [c["startTime"] for c in client.income_calls] == [0, base + 1001, base + 2001]
    assert len(client.income_calls) == 3

    bridge = make_bridge(tmp_path, max_daily_loss_usdt=15.0, breaker_force_close=False)
    bridge._clients["testnet"] = client
    res = bridge._check_daily_loss_breaker(client, "ETHUSDT")
    assert res["tripped"] is True
    assert res["realized"] == pytest.approx(-25.0)


def test_income_pagination_dedups_same_rows_and_custom_page_limit():
    class OverlapClient(MockBinanceClient):
        def __init__(self):
            super().__init__()
            self.calls = 0

        def request(self, method, path, params=None, *, signed=True):
            p = dict(params or {})
            if method.upper() == "GET" and path == "/fapi/v1/income":
                self.calls += 1
                limit = int(p.get("limit") or 1000)
                if self.calls == 1:
                    assert limit == 2
                    return [
                        {"tranId": "a", "time": 100, "incomeType": "REALIZED_PNL", "income": "-1"},
                        {"tranId": "b", "time": 100, "incomeType": "REALIZED_PNL", "income": "-2"},
                    ]
                if self.calls == 2:
                    assert int(p.get("startTime")) == 101
                    return [
                        {"tranId": "b", "time": 100, "incomeType": "REALIZED_PNL", "income": "-2"},
                        {"tranId": "c", "time": 200, "incomeType": "REALIZED_PNL", "income": "-3"},
                    ]
                assert int(p.get("startTime")) == 201
                return []
            return super().request(method, path, params, signed=signed)

    client = OverlapClient()
    assert client.get_daily_realized_pnl(start_time_ms=0, page_limit=2) == pytest.approx(-6.0)
    assert client.calls == 3


def test_live_confirmation_error_never_leaks_phrase(tmp_path):
    bridge = BX.ExecutionBridge(cfg_path=tmp_path / "exec.json", audit_path=tmp_path / "audit.jsonl")
    assert bridge.set_config({
        "live_api_key": "lv_key_12345678",
        "live_api_secret": "lv_secret_12345678",
    })["ok"] is True
    res = bridge.set_config({"mode": "live", "confirm_live": "WRONG"})
    assert res["ok"] is False
    assert BX.LIVE_CONFIRM_PHRASE not in res["error"]
    assert "确认口令" in res["error"]


def test_live_confirmation_error_endpoint_never_leaks_phrase(tmp_path, monkeypatch):
    bridge = _api_bridge(tmp_path, monkeypatch, live_api_key="lv_key_12345678",
                         live_api_secret="lv_secret_12345678")
    monkeypatch.delenv("TRADER_API_TOKEN", raising=False)
    monkeypatch.setattr(SRV, "BIND_HOST", "127.0.0.1")
    from fastapi.testclient import TestClient
    client = TestClient(SRV.app)
    res = client.post("/api/exec/config", json={"mode": "live", "confirm_live": "WRONG"})
    assert res.status_code == 200 and res.json()["ok"] is False
    assert BX.LIVE_CONFIRM_PHRASE not in res.text
    assert bridge.get_config()["mode"] == "paper"


def test_sl_failure_rollback_cancels_regular_and_algo_dangling_orders(tmp_path):
    bridge = make_bridge(tmp_path, sl_retry_attempts=1)
    mock = attach_mock(bridge, MockBinanceClient())
    mock.position_amt = 0.195
    mock.fail_all_sl = True
    mock.open_orders.append({
        "orderId": 501, "clientOrderId": "USER_LIMIT_1", "type": "LIMIT",
        "side": "BUY", "symbol": "ETHUSDT", "status": "NEW",
    })
    mock.open_algo_orders.append({
        "algoId": 601, "clientAlgoId": "USER_TP_1", "orderType": "TAKE_PROFIT_MARKET",
        "side": "SELL", "symbol": "ETHUSDT", "algoStatus": "WORKING",
    })

    bridge.sync_transition(**sync_kwargs(current_position=buy_position()))
    assert bridge.get_config()["safety_halted"] is True
    assert mock.position_amt == 0.0
    assert mock.open_orders == []
    assert mock.open_algo_orders == []
    call_paths = [(m, p) for m, p, _ in mock.calls]
    assert ("DELETE", "/fapi/v1/allOpenOrders") in call_paths
    assert ("DELETE", "/fapi/v1/algoOpenOrders") in call_paths


def test_reconcile_ack_endpoint_refuses_unresolved_drift_unless_forced(tmp_path, monkeypatch):
    bridge = make_bridge(tmp_path)
    mock = attach_mock(bridge, MockBinanceClient())
    mock.position_amt = 0.195
    monkeypatch.setattr(BX, "EXEC", bridge)
    monkeypatch.delenv("TRADER_API_TOKEN", raising=False)
    monkeypatch.setattr(SRV, "BIND_HOST", "127.0.0.1")
    from fastapi.testclient import TestClient
    client = TestClient(SRV.app)

    rec = client.post("/api/exec/reconcile", json={"symbol": "ETHUSDT"}).json()
    assert rec["reconcile_halted"] is True
    refused = client.post("/api/exec/reconcile",
                          json={"symbol": "ETHUSDT", "acknowledge": True}).json()
    assert refused["ok"] is False and refused["reconcile_halted"] is True
    assert bridge.get_config()["reconcile_halted"] is True
    forced = client.post("/api/exec/reconcile",
                         json={"symbol": "ETHUSDT", "acknowledge": True, "force": True}).json()
    assert forced["ok"] is True and forced["force"] is True
    assert bridge.get_config()["reconcile_halted"] is False


def test_origin_guard_rejects_spoofed_host_suffix_and_port_scheme_mismatch(tmp_path, monkeypatch):
    _api_bridge(tmp_path, monkeypatch)
    monkeypatch.delenv("TRADER_API_TOKEN", raising=False)
    monkeypatch.setattr(SRV, "BIND_HOST", "127.0.0.1")
    from fastapi.testclient import TestClient
    client = TestClient(SRV.app)

    # Even if the spoofable Host header matches, localhost.evil.com is not allowed.
    spoof = client.post(
        "/api/exec/config", json={"risk_usdt": 11},
        headers={"Host": "localhost.evil.com", "Origin": "http://localhost.evil.com"},
    )
    assert spoof.status_code == 403

    ok = client.post(
        "/api/exec/config", json={"risk_usdt": 11},
        headers={"Host": "127.0.0.1:8777", "Origin": "http://127.0.0.1:8777"},
    )
    assert ok.status_code == 200

    wrong_port = client.post(
        "/api/exec/config", json={"risk_usdt": 11},
        headers={"Host": "127.0.0.1:8777", "Origin": "http://127.0.0.1:9999"},
    )
    assert wrong_port.status_code == 403

    wrong_scheme = client.post(
        "/api/exec/config", json={"risk_usdt": 11},
        headers={"Host": "127.0.0.1:8777", "Origin": "https://127.0.0.1:8777"},
    )
    assert wrong_scheme.status_code == 403


def test_experience_import_enforces_actual_body_size(tmp_path, monkeypatch):
    captured: dict = {}
    monkeypatch.setattr(SRV.CARDS, "import_cards",
                        lambda payload: captured.setdefault("payload", payload) and {"added": 0, "skipped": 0, "total_input": 0})
    monkeypatch.delenv("TRADER_API_TOKEN", raising=False)
    monkeypatch.setattr(SRV, "BIND_HOST", "127.0.0.1")
    from fastapi.testclient import TestClient
    client = TestClient(SRV.app)

    big_body = json.dumps({"cards": [{"card_id": "c1", "text": "x" * (SRV.MAX_IMPORT_BODY_BYTES + 100)}]}).encode()
    res = client.post(
        "/api/experience-cards/import", content=big_body,
        headers={"Content-Type": "application/json", "Content-Length": "10"},
    )
    assert res.status_code == 413
    assert "payload" not in captured


def test_binance_adapter_cancel_all_cancels_regular_and_algo_orders():
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(f"{req.method} {req.url.path}")
        if req.url.path == "/fapi/v1/allOpenOrders":
            return httpx.Response(200, json={"code": 200, "msg": "success"})
        if req.url.path == "/fapi/v1/algoOpenOrders":
            return httpx.Response(400, json={"code": -1, "msg": "no algo orders"})
        return httpx.Response(200, json={})

    adapter = BinanceAdapter(
        mode="testnet", api_key="k", api_secret="s",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    res = adapter.cancel_all("BTCUSDT")
    assert "DELETE /fapi/v1/allOpenOrders" in seen
    assert "DELETE /fapi/v1/algoOpenOrders" in seen
    assert res["standard"]["code"] == 200
    assert res["algo"] is None


def test_hyperliquid_rejects_testnet_mode():
    with pytest.raises(ExchangeError, match="testnet"):
        HyperliquidAdapter(mode="testnet", wallet_address="0x1234")
    with pytest.raises(ExchangeError, match="testnet"):
        HyperliquidAdapter(mode="live", wallet_address="0x1234", testnet=True)


def test_daily_loss_breaker_force_closes_each_symbol_independently(tmp_path):
    bridge = make_bridge(tmp_path, max_daily_loss_usdt=15.0, breaker_force_close=True)
    mock = attach_mock(bridge, MockBinanceClient())
    mock.income_rows = [{"tranId": "t1", "time": 1, "incomeType": "REALIZED_PNL", "income": "-20.0"}]
    mock.position_amt = 0.195

    res_a = bridge._check_daily_loss_breaker(mock, "ETHUSDT")
    assert res_a["tripped"] is True and res_a["force_closed"] is True
    assert mock.position_amt == 0.0

    # Symbol B must not be skipped just because symbol A was already force-closed.
    mock.position_amt = 0.5
    res_b = bridge._check_daily_loss_breaker(mock, "BTCUSDT")
    assert res_b["tripped"] is True and res_b["force_closed"] is True
    assert mock.position_amt == 0.0
    cfg = bridge.get_config()
    assert set(cfg["breaker_force_closed_symbols"]) == {"ETHUSDT", "BTCUSDT"}
    assert cfg["breaker_force_closed"] is True
    assert cfg["daily_pnl_scope"] == "account"
    assert cfg["breaker_force_close_scope"] == "per_symbol"
    close_calls = [c for c in mock.place_calls if c.get("type") == "MARKET"]
    assert len(close_calls) == 2
