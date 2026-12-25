"""Zero-dependency Model Context Protocol (MCP) stdio server for Self-Evolving Trader.

Run directly via:
    trader-mcp
    python -m sim.mcp_server

Exposes Price Action regime analysis, pluggable Strategy Packs, Experience Card
retrieval, and backtest/live performance reports to Claude Desktop, Cursor,
Codex, Antigravity, or any MCP-compatible client over JSON-RPC 2.0 stdio.
"""
from __future__ import annotations

import json
import sys
from typing import Any

import pandas as pd

from . import config as C
from . import packs as PACKS
from . import prompt as P
from . import report as REPORT
from .runner import estimate_regime

SERVER_INFO = {
    "name": "self-evolving-trader",
    "version": "0.3.0",
}
PROTOCOL_VERSION = "2024-11-05"

TOOLS: list[dict[str, Any]] = [
    {
        "name": "list_strategy_packs",
        "description": "List all available trading methodology packs (Al Brooks Price Action, ICT/SMC, Wyckoff, Chan Theory, and custom packs).",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "get_seed_guide",
        "description": "Retrieve trading methodology seed guide text for a given strategy pack, language ('en' or 'zh'), and optional market cycle.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pack": {"type": "string", "description": "Pack ID (default: active pack, e.g. 'al-brooks-pa', 'ict-smc', 'wyckoff', 'chanlun')"},
                "lang": {"type": "string", "enum": ["en", "zh"], "description": "Guide language (default: 'en')"},
                "cycle": {"type": "string", "description": "Optional market cycle (e.g. 'Bull Channel', 'Trading Range') for focused seed"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "classify_market_regime",
        "description": "Causally classify market cycle (Bull Spike, Bear Spike, Bull Channel, Bear Channel, Trading Range), EMA20, ATR14, and CVD swing pivots from OHLCV candles.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "bars": {
                    "type": "array",
                    "description": "Chronological OHLCV candles: [{open, high, low, close, volume?, taker_buy_volume?}] (>= 25 bars recommended)",
                    "items": {"type": "object"},
                },
                "lang": {"type": "string", "enum": ["en", "zh"], "default": "en"},
            },
            "required": ["bars"],
            "additionalProperties": False,
        },
    },
    {
        "name": "search_experience_cards",
        "description": "Search the local counterfactual Experience Card library by market cycle, polarity (win/loss/all), and keyword.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "cycle": {"type": "string", "description": "Market cycle in English or Chinese (e.g. 'Bull Channel', 'Trading Range', '上涨通道')"},
                "polarity": {"type": "string", "enum": ["all", "win", "loss", "neutral"], "default": "all"},
                "query": {"type": "string", "default": ""},
                "limit": {"type": "integer", "minimum": 1, "maximum": 30, "default": 10},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "get_performance_report",
        "description": "Return structured quantitative performance metrics (win rate, avg/total R, profit factor, max drawdown, Triple-Barrier stats, and card library counts).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "include_live": {"type": "boolean", "default": True},
            },
            "additionalProperties": False,
        },
    },
]

RESOURCES: list[dict[str, Any]] = [
    {
        "uri": "trader://packs",
        "name": "Installed Strategy Packs",
        "mimeType": "application/json",
        "description": "Metadata for all built-in and community Strategy Packs.",
    },
    {
        "uri": "trader://cards/stats",
        "name": "Experience Card Library Stats",
        "mimeType": "application/json",
        "description": "Active, positive, negative, and archived card counts per market cycle.",
    },
]


def _compute_regime_from_bars(bars: list[dict[str, Any]], lang: str = "en") -> dict[str, Any]:
    if not bars or len(bars) < 5:
        raise ValueError("At least 5 OHLCV bars are required.")
    rows = []
    for i, b in enumerate(bars):
        o = float(b.get("open", b.get("o")))
        h = float(b.get("high", b.get("h")))
        l = float(b.get("low", b.get("l")))
        c = float(b.get("close", b.get("c")))
        vol = float(b.get("tick_volume", b.get("volume", b.get("vol", 0.0))))
        tbv = b.get("taker_buy_volume")
        row = {"time": int(b.get("time", b.get("t", i * 900))), "open": o, "high": h, "low": l, "close": c, "tick_volume": vol}
        if tbv is not None:
            row["taker_buy_volume"] = float(tbv)
        rows.append(row)
    df = pd.DataFrame(rows)
    df["ema20"] = df["close"].ewm(span=20, adjust=False).mean()
    prev_close = df["close"].shift(1)
    tr = pd.concat([
        df["high"] - df["low"],
        (df["high"] - prev_close).abs(),
        (df["low"] - prev_close).abs(),
    ], axis=1).max(axis=1)
    df["atr"] = tr.rolling(C.ATR_PERIOD, min_periods=1).mean()

    canon = estimate_regime(df, len(df) - 1)
    last = df.iloc[-1]
    cvd_summary = P.cvd_pivots_text(df, lang=lang)
    return {
        "cycle_canonical": canon,
        "cycle_en": C.cycle_label(canon, "en"),
        "cycle_zh": canon,
        "bars_analyzed": len(df),
        "last_close": round(float(last["close"]), 4),
        "ema20": round(float(last["ema20"]), 4),
        "atr14": round(float(last["atr"]), 4),
        "above_ema20": bool(float(last["close"]) >= float(last["ema20"])),
        "cvd_pivots": cvd_summary,
    }


def call_tool(name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    args = arguments or {}
    if name == "list_strategy_packs":
        return {"active": C.get_strategy_pack(), "packs": PACKS.list_packs()}

    if name == "get_seed_guide":
        pack_id = str(args.get("pack") or C.get_strategy_pack()).strip().lower()
        lang = C.get_prompt_lang(args.get("lang") or "en")
        cycle = args.get("cycle")
        text = P.focused_seed(cycle, lang=lang, pack=pack_id) if cycle else P.all_seed(lang=lang, pack=pack_id)
        return {"pack": pack_id, "lang": lang, "cycle": C.normalize_cycle(cycle) if cycle else None, "chars": len(text), "content": text}

    if name == "classify_market_regime":
        return _compute_regime_from_bars(list(args.get("bars") or []), lang=str(args.get("lang") or "en"))

    if name == "search_experience_cards":
        from web.card_browser import browse_cards
        raw_cyc = args.get("cycle")
        canon = C.normalize_cycle(raw_cyc) if raw_cyc else C.CYCLES[0]
        if canon not in C.CYCLES:
            raise ValueError(f"Unknown cycle: {raw_cyc!r}")
        res = browse_cards(
            "backtest", canon, 1,
            polarity=str(args.get("polarity") or "all"),
            q=str(args.get("query") or ""),
            status="active",
        )
        limit = max(1, min(30, int(args.get("limit") or 10)))
        return {
            "cycle": C.cycle_label(canon, "en"),
            "cycle_canonical": canon,
            "readiness_pct": res.get("readiness_pct", 0.0),
            "filtered_total": res.get("filtered_total", 0),
            "cards": (res.get("cards") or [])[:limit],
        }

    if name == "get_performance_report":
        eps = REPORT.load_episodes(include_live=bool(args.get("include_live", True)))
        return REPORT.summarize_episodes(eps, include_cards=True)

    raise KeyError(f"Unknown MCP tool: {name}")


def handle_rpc(msg: dict[str, Any]) -> dict[str, Any] | None:
    """Process one JSON-RPC 2.0 MCP message and return a response dict (or None for notifications)."""
    method = msg.get("method")
    msg_id = msg.get("id")
    params = msg.get("params") or {}

    if method == "notifications/initialized":
        return None

    def _ok(result: Any) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}

    def _err(code: int, message: str) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}

    if method == "initialize":
        return _ok({
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {}, "resources": {}},
            "serverInfo": SERVER_INFO,
        })
    if method == "ping":
        return _ok({})
    if method == "tools/list":
        return _ok({"tools": TOOLS})
    if method == "tools/call":
        tname = str(params.get("name") or "")
        targs = params.get("arguments") or {}
        try:
            data = call_tool(tname, targs)
            return _ok({"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False, indent=2)}]})
        except KeyError as exc:
            return _err(-32601, str(exc))
        except Exception as exc:
            return _ok({"isError": True, "content": [{"type": "text", "text": f"Error: {exc}"}]})
    if method == "resources/list":
        return _ok({"resources": RESOURCES})
    if method == "resources/read":
        uri = str(params.get("uri") or "")
        if uri == "trader://packs":
            body = json.dumps({"active": C.get_strategy_pack(), "packs": PACKS.list_packs()}, ensure_ascii=False, indent=2)
        elif uri == "trader://cards/stats":
            body = json.dumps(REPORT.card_library_stats(), ensure_ascii=False, indent=2)
        else:
            return _err(-32002, f"Unknown resource URI: {uri}")
        return _ok({"contents": [{"uri": uri, "mimeType": "application/json", "text": body}]})

    if msg_id is None:
        return None
    return _err(-32601, f"Method not found: {method}")


def main(argv: list[str] | None = None) -> int:
    """Line-delimited JSON-RPC 2.0 stdio loop (standard MCP transport)."""
    del argv
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}}
        else:
            resp = handle_rpc(msg)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
