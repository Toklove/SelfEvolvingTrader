"""Tests for English seed knowledge base, PROMPT_LANG switching, cycle normalization, and Web UI i18n."""
from __future__ import annotations

import json
import pathlib
import re
from unittest.mock import patch

import pandas as pd
import pytest

from sim import ai_decider, config as C, data as D, engine as E, prompt
from tests.test_backtest_pipeline import _synthetic_ohlcv
from web.live import LiveEngine
from web.markets import MarketManager


def test_english_seed_files_and_focused_seed(monkeypatch):
    df = _synthetic_ohlcv(120, 900)
    monkeypatch.setattr(D, "H1_PROVIDER", lambda *a, **kw: df.tail(40))

    full_en = prompt.all_seed("en")
    assert "00_persona_and_mindset.txt" in full_en
    assert "cycle_bull_spike.txt" in full_en
    assert "cycle_trading_range.txt" in full_en

    for cyc in C.CYCLES:
        en_name = C.CYCLE_EN[cyc]
        f_from_zh = prompt.focused_seed(cyc, "en")
        f_from_en = prompt.focused_seed(en_name, "en")
        assert f_from_zh == f_from_en
        assert len(f_from_zh) < len(full_en) * 0.72
        assert prompt.cycle_seed(cyc, "en") != ""
        assert prompt.cycle_seed(en_name, "en") == prompt.cycle_seed(cyc, "en")


def test_cycle_normalization_en_and_zh():
    assert C.normalize_cycle("Bull Spike") == "极速上涨"
    assert C.normalize_cycle("bull_spike") == "极速上涨"
    assert C.normalize_cycle("Bear-Channel") == "下跌通道"
    assert C.normalize_cycle("trading range") == "震荡区间"
    assert C.normalize_cycle("上涨通道") == "上涨通道"
    assert C.normalize_cycle("unknown_regime") is None
    assert C.cycle_label("上涨通道", "en") == "Bull Channel"
    assert C.cycle_label("Bull Channel", "zh") == "上涨通道"


def test_english_prompts_and_state_formatting(monkeypatch):
    df = _synthetic_ohlcv(120, 900)
    df["taker_buy_volume"] = df["tick_volume"] * 0.55
    monkeypatch.setattr(D, "H1_PROVIDER", lambda *a, **kw: df.tail(40))
    monkeypatch.setattr(C, "PROMPT_LANG", "en")
    monkeypatch.setattr(C, "FOCUSED_CYCLE_SEED", True)
    monkeypatch.setattr(C, "RR_POLICY", "preserve_sl")

    sys_plan, user_plan = prompt.build_plan_prompt(df, min_gap=15.0, atr=5.0, include_flow=True)
    assert "Al Brooks Price Action trading analyst" in sys_plan
    assert "Bull Spike, Bear Spike, Bull Channel, Bear Channel, Trading Range" in sys_plan
    assert "idx O H L C ema20 vol delta cvd" in user_plan
    assert "[Hard Requirement]" in user_plan

    state = E.EpisodeState(
        position=E.Position(side="buy", entry=100.0, sl=95.0, tp1=115.0, tp2=125.0),
        pending=E.Order(kind="stop", side="sell", entry=98.0, sl=0.0, tp1=0.0, tp2=0.0),
    )
    st_txt = prompt.state_to_text(state, lang="en")
    assert "Position: buy entry=100.00" in st_txt
    assert "Reverse-exit pending: stop sell trigger=98.00" in st_txt

    sys_dec, user_dec = prompt.build_decide_prompt(df, st_txt, "上涨通道", "card-1", min_tp1_pts=15.0, atr=5.0)
    assert "Active Cycle: Bull Channel" in sys_dec
    assert "preserves your structural stop-loss" in sys_dec
    assert "[Historical Experience Cards:" in user_dec
    assert "[Current Position / Pending Order State]" in user_dec


def test_ai_decider_normalizes_english_cycle_in_plan_and_decide(monkeypatch):
    df = _synthetic_ohlcv(120, 900)
    monkeypatch.setattr(D, "H1_PROVIDER", lambda *a, **kw: df.tail(40))
    monkeypatch.setattr(C, "PROMPT_LANG", "en")

    decider = ai_decider.AIDecider()
    plan_json = json.dumps({
        "cycle": "Bull Channel",
        "upper": 140.0,
        "lower": 90.0,
        "skip": 0,
        "reason": "Higher lows along EMA20.",
    })
    with patch.object(decider, "_chat", return_value=(plan_json, {"prompt_tokens": 10, "completion_tokens": 10})):
        zp = decider.plan(df)
    assert zp.cycle == "上涨通道"
    assert decider.last_cycle == "上涨通道"

    dec_json = json.dumps({
        "action": "hold",
        "side": "",
        "entry": 0,
        "sl": 0,
        "tp1": 0,
        "tp2": 0,
        "upper": 142.0,
        "lower": 92.0,
        "cycle": "Trading Range",
        "reason": "Overlap near EMA20.",
    })
    with patch.object(decider, "_chat", return_value=(dec_json, {"prompt_tokens": 10, "completion_tokens": 10})):
        bd = decider.decide(df, E.EpisodeState())
    assert bd.cycle == "震荡区间"
    assert decider.last_cycle == "震荡区间"


def test_live_and_markets_prompt_lang_config(tmp_path, monkeypatch):
    monkeypatch.setattr(C, "PROMPT_LANG", "zh")
    settings_file = tmp_path / "settings.json"
    eng = LiveEngine("BTCUSDT", "15m", source="binance_spot", settings_path=settings_file)

    assert eng.get_config()["prompt_lang"] == "zh"
    bad = eng.set_config({"prompt_lang": "fr"})
    assert bad["ok"] is False

    ok = eng.set_config({"prompt_lang": "en"})
    assert ok["ok"] is True
    assert ok["config"]["prompt_lang"] == "en"
    assert C.get_prompt_lang() == "en"

    # Reload from disk
    monkeypatch.setattr(C, "PROMPT_LANG", "zh")
    eng2 = LiveEngine("BTCUSDT", "15m", source="binance_spot", settings_path=settings_file)
    assert eng2.get_config()["prompt_lang"] == "en"

    # Multi-market manager persistence
    mgr_path = tmp_path / "markets.json"
    mgr = MarketManager(settings_path=mgr_path, single_settings_path=settings_file)
    res = mgr.set_config({"prompt_lang": "zh"})
    assert res["ok"] is True and res["config"]["prompt_lang"] == "zh"
    res_bad = mgr.set_config({"prompt_lang": "jp"})
    assert res_bad["ok"] is False


def test_web_ui_i18n_key_parity_and_english_default():
    root = pathlib.Path(__file__).resolve().parent.parent
    html_src = (root / "web" / "static" / "index.html").read_text(encoding="utf-8")
    i18n_src = (root / "web" / "static" / "i18n.js").read_text(encoding="utf-8")
    app_src = (root / "web" / "static" / "app.js").read_text(encoding="utf-8")
    replay_src = (root / "viz" / "replay.html").read_text(encoding="utf-8")

    assert '<html lang="en">' in html_src
    assert 'id="langSwitch"' in html_src
    assert "/static/i18n.js" in html_src
    assert '<html lang="en">' in replay_src
    assert 'id="langPill"' in replay_src

    en_block = i18n_src.split("en: {")[1].split("zh: {")[0]
    zh_block = i18n_src.split("zh: {")[1].split("function resolveInitialLang")[0]
    en_keys = set(re.findall(r"^\s+([a-z0-9_]+):", en_block, re.M))
    zh_keys = set(re.findall(r"^\s+([a-z0-9_]+):", zh_block, re.M))

    assert en_keys == zh_keys
    used = set(re.findall(r'\bT\("([a-z0-9_]+)"', app_src)) | set(
        re.findall(r'data-i18n(?:-[a-z]+)?="([a-z0-9_]+)"', html_src)
    )
    assert used - en_keys == set()
