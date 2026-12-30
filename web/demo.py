"""Offline zero-API-key demo mode for Self-Evolving Trader.

Launch via:
    self-evolving-trader --demo
    ./start_trader.sh --demo
    TRADER_DEMO=1 python -m web.server

Generates deterministic multi-market candlesticks, Volume Profile, CVD,
Al Brooks Price Action decisions, SSE AI reasoning stream, and in-memory
Experience Cards across all five market cycles without any network or API keys.
"""
from __future__ import annotations

import copy
import json
import math
import threading
import time
from typing import Any

from sim import config as C


def _build_series(seed_price: float, step_pts: float, wave_amp: float, n_bars: int = 160, tf_sec: int = 900):
    now = int(time.time()) // tf_sec * tf_sec
    m15: list[dict[str, Any]] = []
    px = seed_price
    ema = px
    for i in range(n_bars):
        t = now - (n_bars - i) * tf_sec
        wave = wave_amp * math.sin(i / 8.5) + (wave_amp * 0.42) * math.cos(i / 3.7)
        o = px
        c = max(seed_price * 0.6, seed_price + i * step_pts + wave)
        hi = max(o, c) + wave_amp * 0.28 + abs(math.sin(i * 1.7)) * (wave_amp * 0.45)
        lo = min(o, c) - wave_amp * 0.28 - abs(math.cos(i * 1.3)) * (wave_amp * 0.40)
        ema = (c * 2.0 + ema * 19.0) / 21.0
        vol = 420.0 + 380.0 * abs(math.sin(i * 0.9)) + (320.0 if abs(c - o) > wave_amp * 0.7 else 0.0)
        delta = vol * (0.34 if c >= o else -0.28)
        m15.append({
            "time": t,
            "open": round(o, 2),
            "high": round(hi, 2),
            "low": round(lo, 2),
            "close": round(c, 2),
            "ema20": round(ema, 2),
            "vol": round(vol, 1),
            "delta": round(delta, 1),
        })
        px = c

    h1: list[dict[str, Any]] = []
    for i in range(0, len(m15), 4):
        chunk = m15[i:i + 4]
        if not chunk:
            continue
        h1.append({
            "time": chunk[0]["time"],
            "open": chunk[0]["open"],
            "high": max(x["high"] for x in chunk),
            "low": min(x["low"] for x in chunk),
            "close": chunk[-1]["close"],
            "ema20": chunk[-1]["ema20"],
        })
    return now, m15, h1


def _make_sample_cards() -> dict[str, list[dict[str, Any]]]:
    samples: dict[str, list[dict[str, Any]]] = {
        "极速上涨": [
            {"id": "demo_bs_01", "symbol": "BTCUSDT", "action": "place_stop", "side": "buy", "credit_R": 1.86, "r": 2.15, "disabled": False,
             "reason": "Consecutive strong bull trend bars with micro-gaps above EMA20; buy stop 1 tick above breakout pullback reached 1.86R measured move."},
            {"id": "demo_bs_02", "symbol": "SOLUSDT", "action": "place_stop", "side": "buy", "credit_R": 1.42, "r": 1.65, "disabled": False,
             "reason": "20-bar EMA gap bar first touch in bull spike; strong bull signal bar with surging taker delta."},
            {"id": "demo_bs_03", "symbol": "BTCUSDT", "action": "place_limit", "side": "sell", "credit_R": -0.94, "r": -1.00, "disabled": False,
             "reason": "Counter-trend short faded the first buy climax without follow-through; stopped out as spike extended higher."},
        ],
        "极速下跌": [
            {"id": "demo_ds_01", "symbol": "ETHUSDT", "action": "place_stop", "side": "sell", "credit_R": 1.74, "r": 1.92, "disabled": False,
             "reason": "Clean bear breakout below trading-range floor with expanding negative CVD; sell stop below weak 1-bar bounce hit TP2."},
            {"id": "demo_ds_02", "symbol": "BTCUSDT", "action": "place_stop", "side": "buy", "credit_R": -0.88, "r": -1.00, "disabled": False,
             "reason": "Attempted bottom-pick on single lower-wick bar during steep bear spike; no H1 base, stopped out."},
        ],
        "上涨通道": [
            {"id": "demo_bc_01", "symbol": "BTCUSDT", "action": "place_stop", "side": "buy", "credit_R": 1.95, "r": 2.24, "disabled": False,
             "reason": "High 2 bull pullback onto rising EMA20 and lower channel line; positive CVD divergence confirmed absorption before TP1/TP2."},
            {"id": "demo_bc_02", "symbol": "ETHUSDT", "action": "place_stop", "side": "buy", "credit_R": 1.31, "r": 1.48, "disabled": False,
             "reason": "Tight bull channel pullback held prior breakout point; structural SL below signal bar protected trade through minor chop."},
            {"id": "demo_bc_03", "symbol": "SOLUSDT", "action": "place_limit", "side": "sell", "credit_R": -0.76, "r": -1.00, "disabled": True,
             "reason": "Early channel-top fade before any trend-line break or second overshoot; muted after review."},
        ],
        "下跌通道": [
            {"id": "demo_dc_01", "symbol": "BTCUSDT", "action": "place_stop", "side": "sell", "credit_R": 1.58, "r": 1.80, "disabled": False,
             "reason": "Low 2 relief bounce stalled at falling EMA20 with bearish signal bar; sell stop captured full leg to channel floor."},
            {"id": "demo_dc_02", "symbol": "BNBUSDT", "action": "place_stop", "side": "sell", "credit_R": -0.65, "r": -0.85, "disabled": False,
             "reason": "Sold into shrinking-stairs third push near lower channel line; snapped back in two-legged reversal."},
        ],
        "震荡区间": [
            {"id": "demo_tr_01", "symbol": "BTCUSDT", "action": "place_limit", "side": "sell", "credit_R": 1.62, "r": 1.62, "disabled": False,
             "reason": "Failed upside breakout above 4-bar resistance with bearish CVD divergence; faded edge back to range midpoint and opposite support."},
            {"id": "demo_tr_02", "symbol": "ETHUSDT", "action": "place_limit", "side": "buy", "credit_R": 1.28, "r": 1.35, "disabled": False,
             "reason": "Strong lower-tail rejection at well-defended range floor after failed breakdown; clean scalp-to-swing bounce."},
            {"id": "demo_tr_03", "symbol": "SOLUSDT", "action": "place_stop", "side": "buy", "credit_R": -0.92, "r": -1.00, "disabled": False,
             "reason": "Chased single-bar breakout in tight trading range / barbwire; immediately reversed back into range."},
        ],
    }
    return samples


class DemoEngine:
    """Self-contained, offline, zero-API-key demo backend mirroring the live Web API."""

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.active = "m1"
        self.paused = False
        self.prompt_lang = "en"
        self.strategy_pack = "al-brooks-pa"
        self.rr_policy = "preserve_sl"
        self.focused_seed = True
        self.atr_mult = 0.75
        self.min_tp1_atr = 3.0
        self.cards_per_side = 15
        self.spread_bps = 0.5
        self.slippage_bps = 1.5
        self.commission_bps = 4.0
        self.orderflow = True
        self.heat_ai = True
        self._started_at = time.time()
        self._cards = _make_sample_cards()
        self._markets = self._init_markets()

    def _init_markets(self) -> dict[str, dict[str, Any]]:
        specs = [
            ("m1", "binance", "BTCUSDT", "15m", "1h", 900, 91850.0, 24.5, 190.0, "上涨通道", "engaged", True, False),
            ("m2", "binance", "ETHUSDT", "15m", "1h", 900, 3260.0, 1.05, 16.0, "震荡区间", "engaged", False, True),
            ("m3", "binance", "SOLUSDT", "15m", "1h", 900, 206.0, 0.08, 1.8, "极速上涨", "waiting", False, False),
            ("m4", "binance", "BNBUSDT", "1h", "4h", 3600, 695.0, 0.12, 4.2, "震荡区间", "skipping", False, False),
        ]
        out: dict[str, dict[str, Any]] = {}
        for mid, src, sym, iv, hiv, tf_sec, base_px, step_pts, wave, cyc, phase, has_pos, has_ord in specs:
            now, m15, h1 = _build_series(base_px, step_pts, wave, n_bars=160, tf_sec=tf_sec)
            last_bar = m15[-1]
            last_px = round(last_bar["close"] + wave * 0.22, 2)
            entry_px = round(m15[-8]["high"] + wave * 0.08, 2)
            risk = round(max(wave * 1.55, 0.5), 2)
            sl_px = round(entry_px - risk, 2)
            tp1_px = round(entry_px + risk * 1.55, 2)
            tp2_px = round(entry_px + risk * 3.10, 2)
            upper_px = round(tp1_px + risk * 0.35, 2)
            lower_px = round(sl_px - risk * 0.25, 2)
            band_half = round(risk * 0.35, 2)
            vp_bin = round(max(risk * 0.13, 0.2), 2)
            lo_i = int((lower_px - risk * 2) // vp_bin)
            hi_i = int((upper_px + risk * 2) // vp_bin)
            poc_i = int(entry_px // vp_bin)
            vp_rows = [
                [idx, round(1000.0 * math.exp(-((idx - poc_i) ** 2) / 48.0) + 120.0 * abs(math.sin(idx * 0.7)), 1)]
                for idx in range(lo_i, hi_i + 1)
            ]

            pos = {
                "side": "buy", "entry": entry_px, "sl": sl_px, "tp1": tp1_px, "tp2": tp2_px,
                "risk": risk, "float_R": round(max(1.12, (last_px - entry_px) / risk), 2), "half_closed": False,
            } if has_pos else None
            pending = {
                "kind": "limit", "side": "sell", "entry": round(upper_px - band_half * 0.3, 2),
                "sl": round(upper_px + risk * 0.85, 2), "tp1": round(lower_px + risk * 0.4, 2),
                "tp2": round(lower_px, 2),
            } if has_ord else None

            out[mid] = {
                "id": mid, "source": src, "symbol": sym, "interval": iv, "high_interval": hiv, "tf_sec": tf_sec,
                "now": now, "m15": m15, "h1": h1, "base_last_px": last_px, "wave": wave,
                "atr": round(risk * 0.48, 2), "cycle": cyc, "phase": phase,
                "upper": upper_px, "lower": lower_px, "band_half": band_half,
                "position": pos, "pending": pending, "vp_bin": vp_bin, "vp_rows": vp_rows, "poc": entry_px,
            }
        return out

    def start(self) -> None:
        return None

    def stop(self) -> None:
        return None

    def _live_price(self, m: dict[str, Any]) -> float:
        dt = time.time() - self._started_at
        jitter = math.sin(dt * 0.9) * (m["wave"] * 0.045) + math.cos(dt * 0.37) * (m["wave"] * 0.025)
        return round(m["base_last_px"] + jitter, 2)

    def _cur(self) -> dict[str, Any]:
        return self._markets[self.active]

    def list_markets(self) -> dict[str, Any]:
        with self.lock:
            items = []
            for mid, m in self._markets.items():
                items.append({
                    "id": mid, "source": m["source"], "symbol": m["symbol"], "interval": m["interval"],
                    "price": self._live_price(m), "position": bool(m["position"]), "pending": bool(m["pending"]),
                    "phase": m["phase"], "last_action": "hold" if m["position"] else ("place_limit" if m["pending"] else "hold"),
                    "booting": False, "paused": self.paused, "busy": False, "error": "",
                })
            return {"active": self.active, "max_markets": 12, "markets": items}

    def select(self, market_id: str) -> dict[str, Any]:
        with self.lock:
            if market_id not in self._markets:
                return {"ok": False, "error": "Unknown demo market"}
            self.active = market_id
            return {"ok": True, **self.list_markets()}

    def toggle_pause(self) -> bool:
        with self.lock:
            self.paused = not self.paused
            return self.paused

    def state(self) -> dict[str, Any]:
        with self.lock:
            m = self._cur()
            px = self._live_price(m)
            tf_sec = m["tf_sec"]
            cd = max(1, tf_sec - int(time.time()) % tf_sec)
            pos = copy.deepcopy(m["position"])
            if pos:
                pos["float_R"] = round((px - pos["entry"]) / max(0.01, pos["risk"]), 2)
            reason = (
                "Bull follow-through bar closed near its high above EMA20 with rising CVD (+108.5). "
                "H1 bull channel remains intact — holding long toward structural TP1 without premature exits."
                if pos else
                "Price approaching upper trading-range boundary with bearish CVD divergence; "
                "limit fade staged near resistance with structural SL beyond swing high."
                if m["pending"] else
                "Waiting for clean price interaction with support/resistance band before deploying orders."
            )
            last_bar_t = m["m15"][-1]["time"]
            timeline = [
                {
                    "kind": "event", "event": "init_zone", "t": m["m15"][-14]["time"],
                    "cycle": m["cycle"], "upper": m["upper"], "lower": m["lower"],
                    "reason": f"H1 structure confirmed ({C.cycle_label(m['cycle'], 'en')}); defined structural bounds (>3.0 ATR).",
                },
            ]
            if pos:
                timeline.extend([
                    {
                        "kind": "decision", "t": m["m15"][-9]["time"], "action": "place_stop", "side": "buy",
                        "entry": pos["entry"], "sl": pos["sl"], "tp1": pos["tp1"], "tp2": pos["tp2"],
                        "cycle": m["cycle"], "reason": "High 2 bull signal bar at EMA20 confluence; structural SL below pullback low.",
                    },
                    {
                        "kind": "decision", "t": m["m15"][-8]["time"], "action": "filled", "side": "buy",
                        "filled_at": pos["entry"], "cycle": m["cycle"],
                        "reason": "Stop entry triggered on upside breakout bar.",
                    },
                ])
            timeline.append({
                "kind": "decision", "t": last_bar_t, "action": "hold", "side": "",
                "cycle": m["cycle"], "reason": reason,
            })

            return {
                "demo": True,
                "multi_market": True,
                "market_id": m["id"],
                "booting": False,
                "source": m["source"],
                "symbol": m["symbol"],
                "interval": m["interval"],
                "high_interval": m["high_interval"],
                "tf_sec": tf_sec,
                "price": px,
                "atr": m["atr"],
                "min_tp1_atr": self.min_tp1_atr,
                "atr_mult": self.atr_mult,
                "countdown": cd,
                "connectivity_failed": False,
                "stream_timeouts": [],
                "error": "",
                "episode": {"id": f"demo_{m['symbol'].lower()}_004", "restored": False},
                "ai": {"phase": m["phase"], "busy": False, "paused": self.paused, "skip_left": 6 if m["phase"] == "skipping" else 0, "task": ""},
                "plan": {
                    "cycle": m["cycle"],
                    "upper": m["upper"],
                    "lower": m["lower"],
                    "upper_band": [round(m["upper"] - m["band_half"], 2), round(m["upper"] + m["band_half"], 2)],
                    "lower_band": [round(m["lower"] - m["band_half"], 2), round(m["lower"] + m["band_half"], 2)],
                    "reason": "Demo Mode (offline): H1 trend structure and M15 EMA20 confluence mapped with zero API keys.",
                },
                "position": pos,
                "pending": copy.deepcopy(m["pending"]),
                "tentative_fill": False,
                "last_decision": timeline[-1],
                "timeline": timeline,
                "history": [],
            }

    def bars(self) -> dict[str, Any]:
        with self.lock:
            m = self._cur()
            px = self._live_price(m)
            last_close = m["m15"][-1]["close"]
            forming = {
                "time": m["now"],
                "open": last_close,
                "high": round(max(last_close, px) + m["wave"] * 0.14, 2),
                "low": round(min(last_close, px) - m["wave"] * 0.11, 2),
                "close": px,
                "vol": 295.0,
                "delta": 108.5,
            }
            return {
                "market_id": m["id"], "booting": False,
                "market": [m["source"], m["symbol"], m["interval"]],
                "m15": m["m15"], "h1": m["h1"], "forming": forming, "forming_h1": None,
            }

    def heat_payload(self, since: int = 0) -> dict[str, Any]:
        with self.lock:
            m = self._cur()
            return {
                "market_id": m["id"], "booting": False, "available": True,
                "key": f"{m['symbol']}:{m['interval']}", "col_sec": 30, "step": m["tf_sec"],
                "bin": m["vp_bin"], "price": self._live_price(m),
                "cols": [],
                "vp": {
                    "bin": m["vp_bin"], "poc": m["poc"],
                    "val": round(m["poc"] - m["band_half"] * 2.2, 2),
                    "vah": round(m["poc"] + m["band_half"] * 2.4, 2),
                    "rows": m["vp_rows"],
                },
            }

    def trace(self) -> dict[str, Any]:
        m = self._cur()
        return {
            "phase": "decide",
            "system": "Al Brooks Price Action trading analyst (Demo Mode · knowledge/seed_en/ active).",
            "user": f"[Higher Timeframe {m['high_interval']}] ...\n[Primary Timeframe {m['interval']} {m['symbol']}] close={self._live_price(m)}",
            "cards_text": "[例1] Bull Channel High 2 pullback (+1.95R)\n[例2] Tight bull channel continuation (+1.31R)",
            "raw_output": json.dumps({
                "action": "hold", "side": "", "entry": 0, "sl": 0, "tp1": 0, "tp2": 0,
                "upper": m["upper"], "lower": m["lower"], "cycle": C.cycle_label(m["cycle"], "en"),
                "reason": "Demo mode trace: strong follow-through above EMA20 with positive CVD.",
            }, ensure_ascii=False, indent=2),
            "attempts": [{"attempt": 1, "finish_reason": "stop", "termination": "done", "reasoning_chars": 248, "content_chars": 196, "json_parsed": True}],
        }

    def get_config(self) -> dict[str, Any]:
        with self.lock:
            m = self._cur()
            return {
                "demo": True,
                "multi_market": True,
                "market_id": m["id"],
                "source": m["source"],
                "symbol": m["symbol"],
                "interval": m["interval"],
                "high_interval": m["high_interval"],
                "presets": list(C.PRESET_SYMBOLS),
                "intervals": list(C.TF_PAIR.keys()),
                "sources": [["binance_spot", "Binance Spot"], ["binance", "Binance Futures"], ["tradingview", "TradingView"], ["mt5", "MT5"]],
                "atr_mult": self.atr_mult,
                "min_tp1_atr": self.min_tp1_atr,
                "cards_per_side": self.cards_per_side,
                "min_tp1_retry": C.MAX_TP1_RETRY,
                "rr_policy": self.rr_policy,
                "focused_seed": self.focused_seed,
                "prompt_lang": self.prompt_lang,
                "strategy_pack": self.strategy_pack,
                "strategy_packs": __import__("sim.packs", fromlist=["list_packs"]).list_packs(),
                "card_max_prompt_chars": 36000,
                "spread_bps": self.spread_bps,
                "slippage_bps": self.slippage_bps,
                "commission_bps": self.commission_bps,
                "orderflow": self.orderflow,
                "heat_ai": self.heat_ai,
                "feishu_configured": False,
                "notify": {"level": "fills_and_exits", "telegram_configured": False, "telegram_token_mask": "", "telegram_chat_id": "", "discord_configured": False, "wecom_configured": False, "custom_configured": False},
                "budget": {"date": time.strftime("%Y-%m-%d"), "calls": 38, "total_tokens": 184260, "estimated_cost_usd": 0.0642, "input_price_per_1m": 0.15, "output_price_per_1m": 0.60, "daily_token_limit": 500000, "daily_cost_limit_usd": 2.0, "exceeded": False},
                "exec": {
                    "mode": "paper", "risk_usdt": 15, "max_notional_usdt": 500, "leverage": 3,
                    "max_daily_loss_usdt": 45, "margin_type": "ISOLATED", "working_type": "CONTRACT_PRICE",
                    "testnet_configured": False, "testnet_key_mask": "", "live_configured": False, "live_key_mask": "",
                    "daily_realized_pnl_usdt": 0.0, "daily_loss_tripped": False,
                    "live_confirm_required": True, "live_armed": False,
                },
                "model": {
                    "base": "https://api.openai.com/v1", "model": "demo-offline-simulator",
                    "has_key": False, "key_mask": "", "is_custom": False, "env_configured": False,
                    "reasoning_effort": "low", "max_tokens": 2048,
                },
            }

    def set_config(self, body: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            changed = []
            if "prompt_lang" in body and body["prompt_lang"] in ("en", "zh"):
                self.prompt_lang = body["prompt_lang"]; changed.append("Prompt语言")
            if "strategy_pack" in body:
                from sim import packs as PACKS
                sp = str(body["strategy_pack"]).strip().lower()
                if PACKS.get_pack(sp) is not None:
                    self.strategy_pack = sp; changed.append("流派知识包")
            if "rr_policy" in body and body["rr_policy"] in ("preserve_sl", "clamp_sl"):
                self.rr_policy = body["rr_policy"]; changed.append("止损策略")
            if "focused_seed" in body:
                self.focused_seed = bool(body["focused_seed"]); changed.append("精简Seed")
            if "atr_mult" in body:
                self.atr_mult = max(0.1, min(3.0, float(body["atr_mult"]))); changed.append("区间ATR")
            if "min_tp1_atr" in body:
                self.min_tp1_atr = max(0.0, min(10.0, float(body["min_tp1_atr"]))); changed.append("TP1最小ATR")
            if "cards_per_side" in body:
                self.cards_per_side = max(1, min(60, int(body["cards_per_side"]))); changed.append("发卡数")
            if "spread_bps" in body:
                self.spread_bps = max(0.0, float(body["spread_bps"])); changed.append("点差成本")
            if "slippage_bps" in body:
                self.slippage_bps = max(0.0, float(body["slippage_bps"])); changed.append("滑点成本")
            if "commission_bps" in body:
                self.commission_bps = max(0.0, float(body["commission_bps"])); changed.append("手续费")
            if "orderflow" in body:
                self.orderflow = bool(body["orderflow"]); changed.append("订单流辅助")
            if "heat_ai" in body:
                self.heat_ai = bool(body["heat_ai"]); changed.append("热力图/成交量辅助")
            return {"ok": True, "changed": changed, "config": self.get_config()}

    def browse_cards(self, cycle: str, page: int = 1, polarity: str = "all", status: str = "all", q: str = "") -> dict[str, Any]:
        with self.lock:
            tgt = 30
            cycles_summary = []
            tot_fill = 0.0
            for cyc in C.CYCLES:
                items = self._cards.get(cyc, [])
                active = [c for c in items if not c.get("disabled")]
                disabled_n = len(items) - len(active)
                wins = sum(1 for c in active if (c.get("credit_R") or 0) > 0)
                losses = sum(1 for c in active if (c.get("credit_R") or 0) < 0)
                # Scale visual progress cleanly to showcase charge bars in demo mode
                disp_wins = min(tgt, wins * 9 + 4) if wins else 0
                disp_losses = min(tgt, losses * 9 + 3) if losses else 0
                w_pct = round(min(100.0, disp_wins / tgt * 100.0), 1)
                l_pct = round(min(100.0, disp_losses / tgt * 100.0), 1)
                r_pct = round((w_pct + l_pct) / 2.0, 1)
                tot_fill += r_pct
                cycles_summary.append({
                    "cycle": cyc, "total": len(active), "wins": disp_wins, "losses": disp_losses,
                    "win_pct": w_pct, "loss_pct": l_pct, "readiness_pct": r_pct,
                    "disabled": disabled_n, "archived": 4 if wins >= 2 else 1,
                })

            raw = list(self._cards.get(cycle, []))
            if status == "active":
                raw = [c for c in raw if not c.get("disabled")]
            elif status == "disabled":
                raw = [c for c in raw if c.get("disabled")]
            if polarity == "win":
                raw = [c for c in raw if (c.get("credit_R") or 0) > 0]
            elif polarity == "loss":
                raw = [c for c in raw if (c.get("credit_R") or 0) < 0]
            elif polarity == "neutral":
                raw = [c for c in raw if (c.get("credit_R") or 0) == 0]
            if q:
                ql = q.lower()
                raw = [c for c in raw if ql in (c.get("symbol", "") + " " + c.get("reason", "")).lower()]

            per_page = 10
            pages = max(1, math.ceil(len(raw) / per_page))
            p = max(1, min(pages, page))
            return {
                "readiness_pct": round(tot_fill / len(C.CYCLES), 1),
                "target_per_side": tgt,
                "compress_trigger": 45,
                "cycles": cycles_summary,
                "page": p,
                "pages": pages,
                "filtered_total": len(raw),
                "cards": raw[(p - 1) * per_page: p * per_page],
            }

    def toggle_card(self, cycle: str, card_id: str, disabled: bool) -> bool:
        with self.lock:
            for c in self._cards.get(cycle, []):
                if c["id"] == card_id:
                    c["disabled"] = bool(disabled)
                    return True
            return False

    def delete_card(self, cycle: str, card_id: str) -> bool:
        with self.lock:
            arr = self._cards.get(cycle, [])
            for i, c in enumerate(arr):
                if c["id"] == card_id:
                    arr.pop(i)
                    return True
            return False

    def exec_status(self) -> dict[str, Any]:
        return {
            "config": self.get_config()["exec"],
            "account": None,
            "position": None,
            "open_orders": [],
            "error": "",
            "logs": [
                {"time": time.strftime("%H:%M:%S"), "ok": True, "action": "DEMO",
                 "detail": "Offline Demo Mode active — paper simulation only, no exchange requests."},
            ],
            "live_confirm_required": True,
            "live_armed": False,
            "reconcile_halted": False,
            "reconcile_halt_reason": "",
            "reconcile_last_status": "skipped",
            "reconcile_last_ts": 0,
            "reconcile_last_drifts": [],
            "safety_halted": False,
            "safety_halt_reason": "",
            "pnl_source": "paper",
            "breaker_triggered": False,
            "breaker_force_closed": False,
            "daily_loss_tripped": False,
            "last_reconcile": {"ok": True, "mode": "paper", "status": "skipped", "drifts": []},
        }

    def stream_events(self):
        m = self._cur()
        snap = {
            "log": [{
                "id": f"demo-seg-{m['id']}", "t": m["m15"][-1]["time"], "phase": "decide", "done": True,
                "reasoning": (
                    f"1) H1 remains in a clear {C.cycle_label(m['cycle'], 'en')} relative to EMA20.\n"
                    f"2) {m['symbol']} {m['interval']} closed strong near its high; CVD climbed +108.5 confirming aggressive buyer absorption.\n"
                    "3) Offline Demo Mode: no real LLM tokens spent or real orders transmitted."
                ),
                "content": json.dumps({
                    "action": "hold", "side": "", "entry": 0, "sl": 0, "tp1": 0, "tp2": 0,
                    "upper": m["upper"], "lower": m["lower"], "cycle": m["cycle"],
                    "reason": "Bull follow-through above EMA20 with confirming CVD (+108.5). H1 trend intact — holding patiently toward structural TP1.",
                }, ensure_ascii=False),
            }],
            "cur": None,
        }
        yield f"event: snapshot\ndata: {json.dumps(snap, ensure_ascii=False)}\n\n"
        while True:
            time.sleep(15)
            yield ": keepalive\n\n"
