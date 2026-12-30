"""Wave 1 Track C tests: MCP protocol polish, viz HTTP server, data/fetch edge cases.

All network access is mocked; filesystem writes go to pytest tmp_path.
"""
from __future__ import annotations

import datetime as dt
import io
import json
import runpy
import sys
import threading
import types
import urllib.error
import urllib.request
import warnings
from pathlib import Path

import httpx
import pandas as pd
import pytest

from sim import config as C
from sim import data as D
from sim import fetch_binance as FB
from sim import mcp_server as MCP
from viz import serve as VIZ_SERVE


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _cards_jsonl(path: Path, cards: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(json.dumps(c, ensure_ascii=False) for c in cards) + "\n",
        encoding="utf-8",
    )


def _make_card(i: int, *, cycle: str = "极速上涨", delta: float = 1.0,
               symbol: str = "BTCUSDT", disabled: bool = False) -> dict:
    return {
        "card_id": f"card_{i:03d}",
        "cycle": cycle,
        "fmt": 4,
        "symbol": symbol,
        "disabled": disabled,
        "decision": {
            "action": "place_stop", "side": "buy",
            "entry": 100.0, "sl": 99.0, "tp1": 103.0, "tp2": 105.0,
        },
        "reason": f"keyword reason {i}",
        "zone_reason": "support zone",
        "result": {
            "R": delta,
            "outcome": "win" if delta > 0 else ("loss" if delta < 0 else "be"),
        },
        "counterfactual": {"delta_R": delta},
        "reaction": None,
    }


def _patch_cards_dir(monkeypatch, tmp_path: Path) -> Path:
    cards_dir = tmp_path / "cards"
    cards_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(C, "CARDS_DIR", cards_dir)
    monkeypatch.setattr(C, "COMPRESSED_OUT_DIR", cards_dir / "compressed_out")
    return cards_dir


def _tool_call(name: str, arguments: dict | None = None, msg_id: int = 1) -> dict:
    return MCP.handle_rpc({
        "jsonrpc": "2.0", "id": msg_id, "method": "tools/call",
        "params": {"name": name, "arguments": arguments if arguments is not None else {}},
    })


def _tool_payload(resp: dict) -> dict:
    return json.loads(resp["result"]["content"][0]["text"])


def _ohlcv_df(n: int = 30, *, start: int = 1_700_000_000, step: int = 900) -> pd.DataFrame:
    rows = []
    for i in range(n):
        px = 100.0 + i * 0.5
        rows.append({
            "time": start + i * step,
            "open": px,
            "high": px + 1.0,
            "low": px - 1.0,
            "close": px + 0.25,
            "tick_volume": 100.0 + i,
        })
    return pd.DataFrame(rows)


def _raw_kline(open_ms: int, step_ms: int = 900_000, close_price: str = "100.5") -> list:
    return [
        open_ms, "100", "101", "99", close_price, "10",
        open_ms + step_ms - 1, "1000", 5, "6", "600", "0",
    ]


class _FakeResponse:
    def __init__(self, status_code: int, payload=None, text: str = ""):
        self.status_code = status_code
        self._payload = payload
        self.text = text

    def json(self):
        return self._payload


# ---------------------------------------------------------------------------
# MCP: lifecycle, schemas, tools, resources
# ---------------------------------------------------------------------------

def test_mcp_initialize_ping_and_notifications():
    init = MCP.handle_rpc({
        "jsonrpc": "2.0", "id": "init-1", "method": "initialize",
        "params": {"protocolVersion": "2024-11-05"},
    })
    assert init["id"] == "init-1"
    result = init["result"]
    assert result["protocolVersion"] == MCP.PROTOCOL_VERSION
    assert result["serverInfo"] == MCP.SERVER_INFO
    assert set(result["capabilities"]) == {"tools", "resources"}

    assert MCP.handle_rpc({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    assert MCP.handle_rpc({
        "jsonrpc": "2.0", "method": "notifications/cancelled",
        "params": {"requestId": 1, "reason": "client cancelled"},
    }) is None
    # Even an id-bearing cancelled notification must produce no response.
    assert MCP.handle_rpc({
        "jsonrpc": "2.0", "id": 99, "method": "notifications/cancelled",
    }) is None

    assert MCP.handle_rpc({"jsonrpc": "2.0", "id": 2, "method": "ping"})["result"] == {}


def test_mcp_tools_list_and_search_pagination_schema():
    tools = MCP.handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
    by_name = {t["name"]: t for t in tools}
    assert set(by_name) == {
        "list_strategy_packs", "get_seed_guide", "classify_market_regime",
        "search_experience_cards", "get_performance_report",
    }
    for tool in tools:
        assert tool["description"]
        assert tool["inputSchema"]["type"] == "object"
        assert tool["inputSchema"].get("additionalProperties") is False

    props = by_name["search_experience_cards"]["inputSchema"]["properties"]
    assert props["page"]["type"] == "integer"
    assert props["page"]["minimum"] == 1
    assert props["page"]["default"] == 1
    assert props["page_size"]["minimum"] == 1
    assert props["page_size"]["maximum"] == 50
    assert props["page_size"]["default"] == 10
    assert props["limit"]["minimum"] == 1
    assert props["limit"]["maximum"] == 30


def test_mcp_list_strategy_packs_and_seed_guide_tools():
    packs = MCP.call_tool("list_strategy_packs")
    assert packs["active"]
    assert len(packs["packs"]) >= 4
    assert any(p["id"] == "al-brooks-pa" for p in packs["packs"])

    rpc_packs = _tool_call("list_strategy_packs")
    assert "al-brooks-pa" in _tool_payload(rpc_packs)["packs"][0]["id"]

    en = _tool_payload(_tool_call("get_seed_guide", {"pack": "ict-smc", "lang": "en"}))
    assert en["pack"] == "ict-smc" and en["lang"] == "en"
    assert en["cycle"] is None
    assert "Order Block" in en["content"] and en["chars"] == len(en["content"])

    focused = _tool_payload(_tool_call(
        "get_seed_guide",
        {"pack": "al-brooks-pa", "lang": "zh", "cycle": "Bull Channel"},
    ))
    assert focused["cycle"] == "上涨通道"
    assert focused["lang"] == "zh"
    assert focused["content"]

    default = _tool_payload(_tool_call("get_seed_guide", {}))
    assert default["pack"] and default["lang"] in ("en", "zh")


def test_mcp_classify_market_regime_full_and_shorthand_bars():
    bars = [
        {
            "time": 1_700_000_000 + i * 900,
            "open": 100 + i * 2.0, "high": 102 + i * 2.0,
            "low": 99 + i * 2.0, "close": 101.8 + i * 2.0,
            "tick_volume": 500.0, "taker_buy_volume": 300.0,
        }
        for i in range(40)
    ]
    data = _tool_payload(_tool_call("classify_market_regime", {"bars": bars, "lang": "en"}))
    assert data["bars_analyzed"] == 40
    assert data["above_ema20"] is True
    assert data["cycle_en"] in ("Bull Spike", "Bull Channel")
    assert data["cycle_zh"] == data["cycle_canonical"]
    assert data["last_close"] > 0 and data["ema20"] > 0 and data["atr14"] > 0
    assert isinstance(data["cvd_pivots"], str)

    # Shorthand OHLC aliases + default time/volume fallback.
    shorthand = [
        {"o": 100 + i, "h": 101 + i, "l": 99 + i, "c": 100.5 + i, "t": 1_700_000_000 + i * 900}
        for i in range(10)
    ]
    data2 = MCP.call_tool("classify_market_regime", {"bars": shorthand})
    assert data2["bars_analyzed"] == 10

    too_short = _tool_call("classify_market_regime", {"bars": bars[:4]})
    assert too_short["result"]["isError"] is True
    assert "At least 5" in too_short["result"]["content"][0]["text"]


def test_mcp_search_experience_cards_pagination_bounds_and_filters(monkeypatch, tmp_path):
    cards_dir = _patch_cards_dir(monkeypatch, tmp_path)
    cards = []
    for i in range(23):
        delta = 1.0 if i < 9 else (-1.0 if i < 18 else 0.0)
        cards.append(_make_card(i, delta=delta, symbol="BTCUSDT" if i % 2 == 0 else "ETHUSDT"))
    # Disabled card must be excluded by status=active.
    cards.append(_make_card(99, delta=5.0, disabled=True))
    _cards_jsonl(cards_dir / "极速上涨.jsonl", cards)

    # Default page preserves legacy limit default (10) and reports metadata.
    page1 = _tool_payload(_tool_call("search_experience_cards", {"cycle": "Bull Spike"}))
    assert page1["cycle"] == "Bull Spike"
    assert page1["cycle_canonical"] == "极速上涨"
    assert page1["filtered_total"] == 23
    assert page1["total"] == 23
    assert page1["page"] == 1 and page1["page_size"] == 10
    assert page1["total_pages"] == 3 and page1["has_more"] is True
    assert len(page1["cards"]) == 10
    assert all(c["id"] != "card_099" for c in page1["cards"])

    page2 = _tool_payload(_tool_call("search_experience_cards", {"cycle": "极速上涨", "page": 2}))
    assert page2["page"] == 2 and len(page2["cards"]) == 10
    assert page2["has_more"] is True
    ids1 = {c["id"] for c in page1["cards"]}
    ids2 = {c["id"] for c in page2["cards"]}
    assert ids1.isdisjoint(ids2)

    page3 = _tool_payload(_tool_call("search_experience_cards", {"cycle": "极速上涨", "page": 3}))
    assert page3["page"] == 3 and len(page3["cards"]) == 3
    assert page3["has_more"] is False

    beyond = _tool_payload(_tool_call("search_experience_cards", {"cycle": "极速上涨", "page": 99}))
    assert beyond["cards"] == [] and beyond["has_more"] is False

    # Custom page_size.
    small = _tool_payload(_tool_call(
        "search_experience_cards",
        {"cycle": "极速上涨", "page": 2, "page_size": 5},
    ))
    assert small["page"] == 2 and small["page_size"] == 5
    assert len(small["cards"]) == 5
    assert small["total_pages"] == 5 and small["has_more"] is True

    # Legacy limit alias still works, bounded 1..30.
    legacy = _tool_payload(_tool_call("search_experience_cards", {"cycle": "极速上涨", "limit": 4}))
    assert legacy["page_size"] == 4 and len(legacy["cards"]) == 4

    # Bounds clamp instead of crashing.
    clamped = _tool_payload(_tool_call(
        "search_experience_cards",
        {"cycle": "极速上涨", "page": 0, "page_size": 999},
    ))
    assert clamped["page"] == 1 and clamped["page_size"] == 50
    assert len(clamped["cards"]) == 23 and clamped["has_more"] is False
    clamped_min = _tool_payload(_tool_call(
        "search_experience_cards",
        {"cycle": "极速上涨", "page_size": 0},
    ))
    assert clamped_min["page_size"] == 1 and len(clamped_min["cards"]) == 1
    clamp_limit = _tool_payload(_tool_call("search_experience_cards", {"cycle": "极速上涨", "limit": 0}))
    assert clamp_limit["page_size"] == 1

    # Polarity and keyword filters.
    wins = _tool_payload(_tool_call(
        "search_experience_cards",
        {"cycle": "极速上涨", "polarity": "win", "page_size": 50},
    ))
    assert wins["filtered_total"] == 9
    assert all(c["polarity"] == "win" for c in wins["cards"])
    losses = _tool_payload(_tool_call(
        "search_experience_cards",
        {"cycle": "极速上涨", "polarity": "loss", "page_size": 50},
    ))
    assert losses["filtered_total"] == 9
    neutral = _tool_payload(_tool_call(
        "search_experience_cards",
        {"cycle": "极速上涨", "polarity": "neutral", "page_size": 50},
    ))
    assert neutral["filtered_total"] == 5
    query = _tool_payload(_tool_call(
        "search_experience_cards",
        {"cycle": "极速上涨", "query": "keyword reason 5"},
    ))
    assert query["filtered_total"] == 1
    eth = _tool_payload(_tool_call(
        "search_experience_cards",
        {"cycle": "极速上涨", "query": "ETHUSDT", "page_size": 50},
    ))
    assert eth["filtered_total"] == 11

    # Unknown cycle and invalid argument types become MCP isError responses.
    bad_cycle = _tool_call("search_experience_cards", {"cycle": "Not A Cycle"})
    assert bad_cycle["result"]["isError"] is True
    assert "Unknown cycle" in bad_cycle["result"]["content"][0]["text"]
    for args in (
        {"cycle": "极速上涨", "page": "abc"},
        {"cycle": "极速上涨", "page": True},
        {"cycle": "极速上涨", "page": 1.5},
        {"cycle": "极速上涨", "page_size": "many"},
        {"cycle": "极速上涨", "page_size": []},
        {"cycle": "极速上涨", "limit": "bad"},
    ):
        resp = _tool_call("search_experience_cards", args)
        assert resp["result"]["isError"] is True
        assert "must be an integer" in resp["result"]["content"][0]["text"]


def test_mcp_search_default_cycle_and_empty_library(monkeypatch, tmp_path):
    _patch_cards_dir(monkeypatch, tmp_path)
    res = _tool_payload(_tool_call("search_experience_cards", {}))
    assert res["cycle_canonical"] == C.CYCLES[0]
    assert res["filtered_total"] == 0
    assert res["cards"] == []
    assert res["has_more"] is False
    assert res["total_pages"] == 1


def test_mcp_get_performance_report_tool(monkeypatch, tmp_path):
    _patch_cards_dir(monkeypatch, tmp_path)
    episodes = [
        {
            "outcome": "win", "net_R": 2.0, "gross_R": 2.2, "cost_R": 0.2,
            "cycle": "上涨通道", "meta": {"prompt_tokens": 100, "completion_tokens": 20, "calls": 1},
            "labels": {"tb_label": "tp1_hit", "mfe_R": 2.5, "mae_R": -0.4, "hold_to_time_R": 0.5},
            "steps": [{"decision": {"action": "place_stop", "side": "buy"}, "extra": {"applied": True}}],
        },
    ]
    seen = {}

    def fake_load(include_live=False):
        seen["include_live"] = include_live
        return episodes

    monkeypatch.setattr(MCP.REPORT, "load_episodes", fake_load)
    data = _tool_payload(_tool_call("get_performance_report", {"include_live": False}))
    assert seen["include_live"] is False
    assert data["episodes_total"] == 1
    assert data["total_net_R"] == 2.0
    assert "cards" in data

    default_call = MCP.call_tool("get_performance_report")
    assert default_call["episodes_total"] == 1


def test_mcp_resources_list_and_read_valid_and_invalid(monkeypatch, tmp_path):
    _patch_cards_dir(monkeypatch, tmp_path)
    res_list = MCP.handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "resources/list"})["result"]["resources"]
    uris = {r["uri"] for r in res_list}
    assert uris == {"trader://packs", "trader://cards/stats"}
    for item in res_list:
        assert item["name"] and item["description"]
        assert item["mimeType"] == "application/json"

    packs = MCP.handle_rpc({
        "jsonrpc": "2.0", "id": 2, "method": "resources/read",
        "params": {"uri": "trader://packs"},
    })["result"]["contents"][0]
    assert packs["uri"] == "trader://packs"
    assert packs["mimeType"] == "application/json"
    packs_body = json.loads(packs["text"])
    assert packs_body["active"] and len(packs_body["packs"]) >= 4

    stats = MCP.handle_rpc({
        "jsonrpc": "2.0", "id": 3, "method": "resources/read",
        "params": {"uri": "trader://cards/stats"},
    })["result"]["contents"][0]
    stats_body = json.loads(stats["text"])
    assert set(stats_body) >= {"total", "win", "loss", "neutral", "archived", "by_cycle"}
    assert set(stats_body["by_cycle"]) == set(C.CYCLES)

    for params in ({"uri": "trader://missing"}, {}, {"uri": 123}):
        err = MCP.handle_rpc({
            "jsonrpc": "2.0", "id": 4, "method": "resources/read", "params": params,
        })
        assert err["error"]["code"] == -32002
        assert "Unknown resource URI" in err["error"]["message"]


def test_mcp_unknown_tool_method_and_malformed_payloads():
    unknown_tool = _tool_call("does_not_exist", {})
    assert unknown_tool["error"]["code"] == -32601
    with pytest.raises(KeyError):
        MCP.call_tool("does_not_exist")
    with pytest.raises(ValueError):
        MCP.call_tool("list_strategy_packs", ["not", "an", "object"])  # type: ignore[arg-type]

    unknown_method = MCP.handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "nope"})
    assert unknown_method["error"]["code"] == -32601
    assert unknown_method["id"] == 1
    assert MCP.handle_rpc({"jsonrpc": "2.0", "method": "nope"}) is None

    for bad_payload in (None, [], "hello", 42, True):
        resp = MCP.handle_rpc(bad_payload)  # type: ignore[arg-type]
        assert resp["id"] is None
        assert resp["error"]["code"] == -32600

    for bad_method in (None, "", 123, [], {}):
        resp = MCP.handle_rpc({"jsonrpc": "2.0", "id": 5, "method": bad_method})
        assert resp["error"]["code"] == -32600

    for bad_params in ([], ["x"], "str", 3):
        resp = MCP.handle_rpc({
            "jsonrpc": "2.0", "id": 6, "method": "tools/list", "params": bad_params,
        })
        assert resp["error"]["code"] == -32602

    missing_name = MCP.handle_rpc({
        "jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"arguments": {}},
    })
    assert missing_name["error"]["code"] == -32602
    bad_args = MCP.handle_rpc({
        "jsonrpc": "2.0", "id": 8, "method": "tools/call",
        "params": {"name": "list_strategy_packs", "arguments": ["bad"]},
    })
    assert bad_args["error"]["code"] == -32602
    # Missing arguments object defaults to {}.
    ok_default_args = MCP.handle_rpc({
        "jsonrpc": "2.0", "id": 9, "method": "tools/call",
        "params": {"name": "list_strategy_packs"},
    })
    assert "result" in ok_default_args


def test_mcp_main_stdio_loop_parse_errors_and_notifications(monkeypatch):
    lines = [
        "",
        "{not valid json",
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize"}),
        json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
        json.dumps({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 1}}),
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}),
        json.dumps([1, 2, 3]),
    ]
    stdin = io.StringIO("\n".join(lines) + "\n")
    stdout = io.StringIO()
    monkeypatch.setattr(sys, "stdin", stdin)
    monkeypatch.setattr(sys, "stdout", stdout)

    assert MCP.main([]) == 0
    responses = [json.loads(line) for line in stdout.getvalue().splitlines()]
    assert len(responses) == 4
    assert responses[0]["error"]["code"] == -32700
    assert responses[1]["id"] == 1 and "result" in responses[1]
    assert responses[2]["id"] == 2 and responses[2]["result"] == {}
    assert responses[3]["error"]["code"] == -32600
    assert responses[3]["id"] is None


def test_mcp_main_internal_error_guard_and_module_entrypoint(monkeypatch):
    def boom(_msg):
        raise RuntimeError("handler exploded")

    monkeypatch.setattr(MCP, "handle_rpc", boom)
    stdin = io.StringIO(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}) + "\n")
    stdout = io.StringIO()
    monkeypatch.setattr(sys, "stdin", stdin)
    monkeypatch.setattr(sys, "stdout", stdout)
    assert MCP.main() == 0
    resp = json.loads(stdout.getvalue().strip())
    assert resp["error"]["code"] == -32603
    assert "Internal error: handler exploded" in resp["error"]["message"]

    # Module entrypoint with empty stdin exits cleanly.
    monkeypatch.undo()
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    monkeypatch.setattr(sys, "stdout", io.StringIO())
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        with pytest.raises(SystemExit) as exc:
            runpy.run_module("sim.mcp_server", run_name="__main__")
    assert exc.value.code == 0


# ---------------------------------------------------------------------------
# viz/serve.py: sync, HTTP path serving over ephemeral port, main startup
# ---------------------------------------------------------------------------

def test_viz_sync_copies_episodes_and_writes_index(tmp_path, monkeypatch, capsys):
    ep_dir = tmp_path / "episodes"
    viz_dir = tmp_path / "viz"
    ep_dir.mkdir()
    viz_dir.mkdir()
    (ep_dir / "ep_002.json").write_text('{"episode": 2}', encoding="utf-8")
    (ep_dir / "ep_001.json").write_text('{"episode": 1}', encoding="utf-8")
    (ep_dir / "other.json").write_text("ignored", encoding="utf-8")

    monkeypatch.setattr(VIZ_SERVE, "EP", ep_dir)
    monkeypatch.setattr(VIZ_SERVE, "VIZ", viz_dir)
    names = VIZ_SERVE.sync()
    assert names == ["ep_001.json", "ep_002.json"]
    assert (viz_dir / "ep_001.json").read_text(encoding="utf-8") == '{"episode": 1}'
    assert (viz_dir / "ep_002.json").exists()
    assert not (viz_dir / "other.json").exists()
    assert json.loads((viz_dir / "index.json").read_text(encoding="utf-8")) == names
    assert "同步 2 局" in capsys.readouterr().out


def test_viz_server_serves_files_on_ephemeral_port(tmp_path):
    (tmp_path / "replay.html").write_text("<html>replay ok</html>", encoding="utf-8")
    (tmp_path / "index.json").write_text("[]", encoding="utf-8")
    server = VIZ_SERVE.make_server(host="127.0.0.1", port=0, directory=tmp_path)
    port = server.server_address[1]
    assert port > 0
    result: dict[str, object] = {}

    def fetch() -> None:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/replay.html", timeout=5) as resp:
                result["status"] = resp.status
                result["body"] = resp.read().decode("utf-8")
        except Exception as exc:  # pragma: no cover - surfaced by assertion below
            result["error"] = exc

    requester = threading.Thread(target=fetch)
    requester.start()
    try:
        server.handle_request()
    finally:
        requester.join(timeout=5)
        server.server_close()
    assert not requester.is_alive()
    assert "error" not in result, result.get("error")
    assert result["status"] == 200
    assert result["body"] == "<html>replay ok</html>"


def test_viz_server_404_for_missing_file(tmp_path):
    (tmp_path / "index.json").write_text("[]", encoding="utf-8")
    server = VIZ_SERVE.make_server(port=0, directory=tmp_path)
    port = server.server_address[1]
    result: dict[str, object] = {}

    def fetch() -> None:
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/missing.html", timeout=5)
        except urllib.error.HTTPError as exc:
            result["code"] = exc.code

    requester = threading.Thread(target=fetch)
    requester.start()
    try:
        server.handle_request()
    finally:
        requester.join(timeout=5)
        server.server_close()
    assert not requester.is_alive()
    assert result.get("code") == 404


def test_viz_main_startup_keyboard_interrupt_and_normal_exit(tmp_path, monkeypatch, capsys):
    (tmp_path / "replay.html").write_text("ok", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(VIZ_SERVE, "VIZ", tmp_path)
    sync_calls = []
    monkeypatch.setattr(VIZ_SERVE, "sync", lambda: sync_calls.append(True) or [])

    class FakeServer:
        server_address = ("127.0.0.1", 12345)

        def __init__(self, fail=False):
            self.fail = fail

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def serve_forever(self):
            if self.fail:
                raise KeyboardInterrupt

    captured = []

    def fake_make_server(host="127.0.0.1", port=None, directory=None):
        captured.append({"host": host, "port": port, "directory": directory})
        return FakeServer(fail=len(captured) > 1)

    monkeypatch.setattr(VIZ_SERVE, "make_server", fake_make_server)

    # Normal startup where serve_forever returns immediately.
    assert VIZ_SERVE.main(host="127.0.0.1", port=0, directory=tmp_path) == 0
    assert sync_calls
    out = capsys.readouterr().out
    assert "服务已起: http://127.0.0.1:12345/replay.html" in out
    assert "Ctrl+C 停止" in out

    # KeyboardInterrupt during serve_forever is swallowed cleanly.
    assert VIZ_SERVE.main(host="127.0.0.2", port=0, directory=tmp_path) == 0
    assert captured[-1]["host"] == "127.0.0.2"
    assert str(captured[-1]["directory"]) == str(tmp_path)
    assert "服务已起: http://127.0.0.1:12345/replay.html" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# sim/data.py read-only edge cases
# ---------------------------------------------------------------------------

def test_data_replay_market_env_validation(monkeypatch):
    monkeypatch.delenv("TRADER_REPLAY_SOURCE", raising=False)
    monkeypatch.delenv("TRADER_REPLAY_SYMBOL", raising=False)
    assert D.replay_market() is None

    monkeypatch.setenv("TRADER_REPLAY_SOURCE", "binance_spot")
    monkeypatch.delenv("TRADER_REPLAY_SYMBOL", raising=False)
    with pytest.raises(ValueError):
        D.replay_market()

    monkeypatch.setenv("TRADER_REPLAY_SOURCE", "bad_source")
    monkeypatch.setenv("TRADER_REPLAY_SYMBOL", "btcusdt")
    with pytest.raises(ValueError):
        D.replay_market()

    monkeypatch.setenv("TRADER_REPLAY_SOURCE", "binance")
    assert D.replay_market() == ("binance", "BTCUSDT")


def test_data_history_local_and_replay_sources(tmp_path, monkeypatch):
    monkeypatch.delenv("TRADER_REPLAY_SOURCE", raising=False)
    monkeypatch.delenv("TRADER_REPLAY_SYMBOL", raising=False)
    path = tmp_path / "bars.parquet"
    df = _ohlcv_df(6)
    df.to_parquet(path, index=False)
    loaded = D._history("15m", path)
    assert len(loaded) == 6

    monkeypatch.setenv("TRADER_REPLAY_SOURCE", "binance_spot")
    monkeypatch.setenv("TRADER_REPLAY_SYMBOL", "ethusdt")
    calls = []

    def fake_load_bars(source, symbol, interval):
        calls.append((source, symbol, interval))
        return _ohlcv_df(3)

    import microstructure.replay as replay_mod
    monkeypatch.setattr(replay_mod, "load_bars", fake_load_bars)
    replay_df = D._history("15m", path)
    assert len(replay_df) == 3
    assert calls == [("binance_spot", "ETHUSDT", "15m")]

    monkeypatch.setattr(replay_mod, "load_bars", lambda *a: pd.DataFrame())
    with pytest.raises(ValueError, match="缺少"):
        D._history("1h", path)


def test_data_load_m15_and_h1_indicators_and_cache(tmp_path, monkeypatch):
    monkeypatch.delenv("TRADER_REPLAY_SOURCE", raising=False)
    monkeypatch.delenv("TRADER_REPLAY_SYMBOL", raising=False)
    m15_path = tmp_path / "m15.parquet"
    h1_path = tmp_path / "h1.parquet"
    df = _ohlcv_df(30, step=900)
    # Deliberately reversed order to exercise sorting.
    df.iloc[::-1].to_parquet(m15_path, index=False)
    _ohlcv_df(30, step=3600).iloc[::-1].to_parquet(h1_path, index=False)
    monkeypatch.setattr(C, "M15_PATH", m15_path)
    monkeypatch.setattr(C, "H1_PATH", h1_path)
    D.load_m15.cache_clear()
    D.load_h1.cache_clear()
    try:
        m15 = D.load_m15()
        assert len(m15) == 30
        assert m15["time"].is_monotonic_increasing
        assert {"atr", "ema20"}.issubset(m15.columns)
        assert pd.isna(m15["ema20"].iloc[0])
        assert pd.notna(m15["ema20"].iloc[-1])

        h1 = D.load_h1()
        assert len(h1) == 30
        assert h1["time"].is_monotonic_increasing
        assert (h1["close_time"] == h1["time"] + 3600).all()
        assert {"atr", "ema20"}.issubset(h1.columns)
    finally:
        D.load_m15.cache_clear()
        D.load_h1.cache_clear()


def test_data_h1_closed_before_providers_and_future_guard(monkeypatch):
    df = pd.DataFrame({
        "time": [0, 3600, 7200, 10800],
        "close_time": [3600, 7200, 10800, 14400],
        "close": [1.0, 2.0, 3.0, 4.0],
    })
    monkeypatch.setattr(D, "load_h1", lambda: df)
    monkeypatch.setattr(D, "H1_PROVIDER", None)
    closed = D.h1_closed_before(10800)
    assert closed["time"].tolist() == [0, 3600, 7200]
    assert list(closed.index) == [0, 1, 2]
    tail = D.h1_closed_before(14400, n=2)
    assert tail["time"].tolist() == [7200, 10800]
    assert D.h1_closed_before(3599)["time"].tolist() == []

    calls = []
    monkeypatch.setattr(D, "H1_PROVIDER", lambda t, n: calls.append(("provider", t, n)) or df)
    assert len(D.h1_closed_before(9000, 1)) == 4
    assert calls == [("provider", 9000, 1)]

    with D.h1_provider_scope(lambda t, n: calls.append(("scoped", t, n)) or pd.DataFrame({"scoped": [1]})):
        scoped = D.h1_closed_before(9000, 2)
    assert list(scoped.columns) == ["scoped"]
    assert calls[-1] == ("scoped", 9000, 2)
    # Context exits and restores provider fallback.
    assert len(D.h1_closed_before(9000, 1)) == 4


def test_data_train_test_boundaries_and_atr_ema(monkeypatch):
    monkeypatch.setattr(C, "TRAIN_END", 1000)
    monkeypatch.setattr(C, "TEST_START", 1000)
    assert D.is_train(999) and not D.is_train(1000)
    assert D.is_test(1000) and not D.is_test(999)

    df = _ohlcv_df(25)
    atr = D._atr(df, 14)
    ema = D._ema(df["close"], 20)
    assert pd.isna(atr.iloc[12]) and pd.notna(atr.iloc[13])
    assert pd.isna(ema.iloc[18]) and pd.notna(ema.iloc[19])
    assert D._tick_path(2024, 3).name == "XAUUSD_202403.parquet"


def test_data_tick_month_loading_scaling_and_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(C, "TICK_DIR", tmp_path)
    D._load_tick_month.cache_clear()
    try:
        assert D._load_tick_month(2024, 1) is None
        raw = pd.DataFrame({
            "ms": [2000, 1000, 1500],
            "bid_p": [1000.0, 2000.0, 3000.0],
            "ask_p": [1010.0, 2020.0, 3030.0],
            "extra": ["a", "b", "c"],
        })
        raw.to_parquet(tmp_path / "XAUUSD_202401.parquet", index=False)
        D._load_tick_month.cache_clear()
        loaded = D._load_tick_month(2024, 1)
        assert loaded is not None
        assert loaded["ms"].tolist() == [1000, 1500, 2000]
        assert loaded["bid"].tolist() == [20.0, 30.0, 10.0]
        assert loaded["ask"].tolist() == [20.2, 30.3, 10.1]
        assert list(loaded.columns) == ["ms", "bid", "ask"]
    finally:
        D._load_tick_month.cache_clear()


def test_data_ticks_in_bar_replay_missing_cross_month_and_empty(tmp_path, monkeypatch):
    bar_start = int(dt.datetime(2024, 1, 31, 23, 50, tzinfo=dt.timezone.utc).timestamp())
    # Replay markets must never use local gold ticks.
    monkeypatch.setenv("TRADER_REPLAY_SOURCE", "binance_spot")
    monkeypatch.setenv("TRADER_REPLAY_SYMBOL", "btcusdt")
    assert D.ticks_in_bar(bar_start) is None

    monkeypatch.delenv("TRADER_REPLAY_SOURCE", raising=False)
    monkeypatch.delenv("TRADER_REPLAY_SYMBOL", raising=False)
    monkeypatch.setattr(C, "TICK_DIR", tmp_path)
    D._load_tick_month.cache_clear()
    try:
        # No tick files at all.
        assert D.ticks_in_bar(bar_start) is None

        start_ms = bar_start * 1000
        end_ms = (bar_start + 900) * 1000
        jan = pd.DataFrame({
            "ms": [start_ms - 1, start_ms, start_ms + 60_000, end_ms - 1],
            "bid_p": [1, 2, 3, 4],
            "ask_p": [11, 12, 13, 14],
        })
        feb = pd.DataFrame({
            "ms": [end_ms - 1, end_ms, end_ms + 1],
            "bid_p": [4, 5, 6],
            "ask_p": [14, 15, 16],
        })
        jan.to_parquet(tmp_path / "XAUUSD_202401.parquet", index=False)
        feb.to_parquet(tmp_path / "XAUUSD_202402.parquet", index=False)
        D._load_tick_month.cache_clear()
        seg = D.ticks_in_bar(bar_start, bar_seconds=900)
        assert seg is not None
        assert seg["ms"].tolist() == [start_ms, start_ms + 60_000, end_ms - 1]
        assert seg["bid"].tolist() == [0.02, 0.03, 0.04]

        # Frames exist but no ticks inside this other window.
        other_start = int(dt.datetime(2024, 2, 15, tzinfo=dt.timezone.utc).timestamp())
        assert D.ticks_in_bar(other_start, bar_seconds=900) is None
    finally:
        D._load_tick_month.cache_clear()


# ---------------------------------------------------------------------------
# sim/fetch_binance.py edge cases (strictly mocked HTTP)
# ---------------------------------------------------------------------------

def test_fetch_data_file_path_and_candidate_bases(tmp_path, monkeypatch):
    p = FB.data_file_path("ethusdt", "15m", source="binance", out_dir=tmp_path)
    assert p == tmp_path / "binance_ETHUSDT_15m.parquet"
    assert FB.data_file_path("btcusdt", "1h").name == "binance_spot_BTCUSDT_1h.parquet"

    monkeypatch.delenv("BINANCE_API_BASE", raising=False)
    monkeypatch.delenv("BINANCE_FAPI_BASE", raising=False)
    assert FB._candidate_bases("binance_spot") == list(FB.SPOT_BASES)
    assert FB._candidate_bases("binance") == [FB.FUTURES_BASE]

    monkeypatch.setenv("BINANCE_API_BASE", "https://custom.example///")
    spot = FB._candidate_bases("binance_spot")
    assert spot[0] == "https://custom.example"
    assert len(spot) == len(FB.SPOT_BASES) + 1

    monkeypatch.setenv("BINANCE_API_BASE", FB.SPOT_BASES[0])
    assert len(FB._candidate_bases("binance_spot")) == len(FB.SPOT_BASES)

    monkeypatch.setenv("BINANCE_FAPI_BASE", "https://fapi.custom")
    assert FB._candidate_bases("binance") == ["https://fapi.custom", FB.FUTURES_BASE]


def test_fetch_request_klines_success_spot_and_futures(monkeypatch):
    monkeypatch.delenv("BINANCE_API_BASE", raising=False)
    monkeypatch.delenv("BINANCE_FAPI_BASE", raising=False)
    monkeypatch.setattr(FB, "SPOT_BASES", ("https://spot.test",))
    monkeypatch.setattr(FB, "FUTURES_BASE", "https://fapi.test")

    calls = []

    def spot_get(url, params):
        calls.append((url, params))
        return _FakeResponse(200, [_raw_kline(params["startTime"])])

    client = types.SimpleNamespace(get=spot_get)
    rows = FB._request_klines(
        client, "binance_spot", "btcusdt", "15m",
        start_ms=1000, end_ms=2_000_000, limit=500,
    )
    assert len(rows) == 1
    url, params = calls[0]
    assert url == "https://spot.test/api/v3/klines"
    assert params == {
        "symbol": "BTCUSDT", "interval": "15m",
        "startTime": 1000, "endTime": 2_000_000, "limit": 500,
    }

    fut_calls = []

    def fut_get(url, params):
        fut_calls.append(url)
        return _FakeResponse(200, [])

    fut_client = types.SimpleNamespace(get=fut_get)
    assert FB._request_klines(
        fut_client, "binance", "BTCUSDT", "1h",
        start_ms=0, end_ms=3_600_000,
    ) == []
    assert fut_calls == ["https://fapi.test/fapi/v1/klines"]


def test_fetch_request_klines_retries_errors_and_bad_payloads(monkeypatch):
    monkeypatch.delenv("BINANCE_API_BASE", raising=False)
    monkeypatch.delenv("BINANCE_FAPI_BASE", raising=False)
    monkeypatch.setattr(FB, "SPOT_BASES", ("https://spot.test",))
    sleeps = []
    monkeypatch.setattr(FB.time, "sleep", lambda s: sleeps.append(s))

    def raising_get(url, params):
        raise httpx.ConnectError("boom")

    with pytest.raises(RuntimeError, match="ConnectError"):
        FB._request_klines(
            types.SimpleNamespace(get=raising_get), "binance_spot",
            "BTCUSDT", "15m", start_ms=0, end_ms=1000,
        )
    assert sleeps == [0.5, 1.0, 1.5]

    with pytest.raises(RuntimeError, match="非预期响应格式"):
        FB._request_klines(
            types.SimpleNamespace(get=lambda url, params: _FakeResponse(200, {"not": "a list"})),
            "binance_spot", "BTCUSDT", "15m", start_ms=0, end_ms=1000,
        )

    sleeps.clear()
    responses = [
        _FakeResponse(429, text="rate limited"),
        _FakeResponse(200, [_raw_kline(0)]),
    ]
    result = FB._request_klines(
        types.SimpleNamespace(get=lambda url, params: responses.pop(0)), "binance_spot",
        "BTCUSDT", "15m", start_ms=0, end_ms=1000,
    )
    assert len(result) == 1
    assert sleeps == [2.0]

    with pytest.raises(RuntimeError, match="币安拒绝请求"):
        FB._request_klines(
            types.SimpleNamespace(get=lambda url, params: _FakeResponse(400, text="bad symbol")),
            "binance_spot", "NOPE", "15m", start_ms=0, end_ms=1000,
        )

    with pytest.raises(RuntimeError, match="HTTP 500"):
        FB._request_klines(
            types.SimpleNamespace(get=lambda url, params: _FakeResponse(500, text="server error")),
            "binance_spot", "BTCUSDT", "15m", start_ms=0, end_ms=1000,
        )


def test_fetch_decode_closed_klines_empty_and_default_now(monkeypatch):
    monkeypatch.setattr(FB.time, "time", lambda: 1_700_002_000.5)
    empty = FB.decode_closed_klines([], now_ms=1)
    assert empty.empty and list(empty.columns) == FB.KLINE_COLUMNS

    raw = [
        _raw_kline(1_700_000_000_000, close_price="101"),
        _raw_kline(1_700_000_000_000, close_price="102"),  # duplicate timestamp
        _raw_kline(1_700_000_900_000, close_price="103"),
    ]
    df = FB.decode_closed_klines(raw)
    assert df["time"].tolist() == [1_700_000_000, 1_700_000_900]
    assert len(df) == 2
    assert df["close"].tolist() == [101.0, 103.0]


def test_fetch_render_bar_and_range_validation():
    assert FB._render_bar(0.0) == "░" * 24
    assert FB._render_bar(1.0) == "█" * 24
    assert FB._render_bar(-1.0, width=10) == "░" * 10
    assert FB._render_bar(2.0, width=10) == "█" * 10
    assert FB._render_bar(0.5, width=10) == "█" * 5 + "░" * 5

    with pytest.raises(ValueError, match="不支持的周期"):
        FB.fetch_klines_range(
            "BTCUSDT", "7m", start_ms=0, end_ms=1000,
            client=types.SimpleNamespace(get=lambda url, params: _FakeResponse(200, [])),
        )


def test_fetch_klines_range_empty_batch_and_own_client(monkeypatch):
    empty_client = types.SimpleNamespace(get=lambda url, params: _FakeResponse(200, []))
    df = FB.fetch_klines_range(
        "BTCUSDT", "15m", start_ms=0, end_ms=100_000, pause_s=0, client=empty_client,
    )
    assert df.empty and list(df.columns) == FB.KLINE_COLUMNS

    created = {}

    class FakeClient:
        def __init__(self, **kwargs):
            created["kwargs"] = kwargs
            self.closed = False

        def get(self, url, params):
            created.setdefault("urls", []).append(url)
            return _FakeResponse(200, [_raw_kline(params["startTime"])])

        def close(self):
            self.closed = True

    monkeypatch.setattr(FB.httpx, "Client", FakeClient)
    monkeypatch.delenv("BINANCE_API_BASE", raising=False)
    monkeypatch.delenv("BINANCE_FAPI_BASE", raising=False)
    monkeypatch.setattr(FB, "SPOT_BASES", ("https://spot.test",))
    monkeypatch.setattr(FB.time, "sleep", lambda *_: None)
    own = FB.fetch_klines_range(
        "BTCUSDT", "15m", start_ms=1_700_000_000_000, end_ms=1_700_000_900_000,
        source="binance_spot", pause_s=0,
    )
    assert len(own) == 1
    assert created["kwargs"]["trust_env"] is False
    assert created["urls"] == ["https://spot.test/api/v3/klines"]


def test_fetch_klines_range_progress_show_progress_and_pause(monkeypatch):
    monkeypatch.delenv("BINANCE_API_BASE", raising=False)
    monkeypatch.delenv("BINANCE_FAPI_BASE", raising=False)
    monkeypatch.setattr(FB, "SPOT_BASES", ("https://spot.test",))
    monkeypatch.setattr(FB.time, "sleep", lambda s: sleeps.append(s))
    sleeps = []
    step_ms = 900_000
    start = 1_700_000_000_000
    rows = [_raw_kline(start + i * step_ms) for i in range(1000)]
    responses = [_FakeResponse(200, rows), _FakeResponse(200, [])]

    progress = []
    stderr = io.StringIO()
    monkeypatch.setattr(FB, "sys", types.SimpleNamespace(stderr=stderr))
    end_ms = start + 1001 * step_ms
    df = FB.fetch_klines_range(
        "ETHUSDT", "15m", start_ms=start, end_ms=end_ms,
        pause_s=0.05, client=types.SimpleNamespace(get=lambda url, params: responses.pop(0)),
        on_progress=lambda pct, count: progress.append((round(pct, 4), count)),
        show_progress=True,
    )
    assert len(df) == 1000
    assert progress and progress[0][1] == 1000
    assert sleeps == [0.05]
    err = stderr.getvalue()
    assert "拉取 ETHUSDT 15m" in err
    assert "100.0%" in err


def test_fetch_pair_success_progress_and_empty_errors(tmp_path, monkeypatch):
    monkeypatch.setattr(FB.time, "time", lambda: 1_700_000_000.0)
    calls = []

    def fake_range(symbol, interval, *, start_ms, end_ms, source, pause_s, client,
                   on_progress=None, show_progress=False):
        calls.append({
            "symbol": symbol, "interval": interval,
            "start_ms": start_ms, "end_ms": end_ms,
            "source": source, "client": client,
        })
        if on_progress:
            on_progress(0.5, 10)
        return pd.DataFrame([{"time": 1, "close": 100.0}])

    monkeypatch.setattr(FB, "fetch_klines_range", fake_range)
    progress = []
    base_path, high_path = FB.fetch_pair(
        "ethusdt", "15m", days=2, source="binance_spot", out_dir=tmp_path,
        extra_high_days=10, pause_s=0, client="dummy-client",
        on_progress=lambda kind, pct, count: progress.append((kind, pct, count)),
    )
    assert base_path == tmp_path / "binance_spot_ETHUSDT_15m.parquet"
    assert high_path == tmp_path / "binance_spot_ETHUSDT_1h.parquet"
    assert base_path.exists() and high_path.exists()
    assert [c["interval"] for c in calls] == ["15m", "1h"]
    assert calls[1]["start_ms"] == calls[0]["start_ms"] - 10 * 86400 * 1000
    assert calls[0]["end_ms"] == calls[1]["end_ms"]
    assert progress == [("base", 0.5, 10), ("high", 0.5, 10)]

    with pytest.raises(ValueError, match="不支持的主周期"):
        FB.fetch_pair("BTCUSDT", "7m", out_dir=tmp_path)

    monkeypatch.setattr(FB, "fetch_klines_range", lambda *a, **k: pd.DataFrame())
    with pytest.raises(RuntimeError, match="未拉取到 BTCUSDT 15m"):
        FB.fetch_pair("BTCUSDT", "15m", out_dir=tmp_path)

    def fake_high_empty(symbol, interval, **kwargs):
        if interval == "15m":
            return pd.DataFrame([{"time": 1}])
        return pd.DataFrame()

    monkeypatch.setattr(FB, "fetch_klines_range", fake_high_empty)
    with pytest.raises(RuntimeError, match="未拉取到 BTCUSDT 1h"):
        FB.fetch_pair("BTCUSDT", "15m", out_dir=tmp_path)


def test_fetch_load_bars_with_indicators_and_main(tmp_path, monkeypatch, capsys):
    path = tmp_path / "bars.parquet"
    df = _ohlcv_df(30)
    df = pd.concat([df, df.iloc[[0]]], ignore_index=True)
    df.to_parquet(path, index=False)

    loaded = FB.load_bars_with_indicators(path, "15m")
    assert len(loaded) == 30
    assert loaded["time"].is_monotonic_increasing
    assert {"atr", "ema20", "close_time"}.issubset(loaded.columns)
    assert (loaded["close_time"] == loaded["time"] + 900).all()
    custom = FB.load_bars_with_indicators(path, "custom")
    assert "close_time" not in custom.columns

    def fake_pair(symbol, interval, *, days, source, out_dir, show_progress):
        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        bp = out_dir / f"{source}_{symbol.upper()}_{interval}.parquet"
        hp = out_dir / f"{source}_{symbol.upper()}_1h.parquet"
        pd.DataFrame([{"time": 1, "close": 2.0}]).to_parquet(bp, index=False)
        pd.DataFrame([{"time": 1, "close": 2.0}]).to_parquet(hp, index=False)
        return bp, hp

    monkeypatch.setattr(FB, "fetch_pair", fake_pair)
    rc = FB.main([
        "--symbol", "ethusdt", "--interval", "15m", "--days", "3",
        "--source", "binance", "--out-dir", str(tmp_path / "out"),
    ])
    assert rc == 0
    out = capsys.readouterr().out
    assert "[OK] 主周期" in out and "[OK] 大周期" in out
    assert "ETHUSDT" in out


def test_fetch_binance_module_entrypoint_help(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["sim.fetch_binance", "--help"])
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        with pytest.raises(SystemExit) as exc:
            runpy.run_module("sim.fetch_binance", run_name="__main__")
    assert exc.value.code == 0
    assert "--symbol" in capsys.readouterr().out
