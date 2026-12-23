"""增强功能综合单测：风控策略、精简 Seed、Token 预算熔断、经验卡进度与导入导出、多通道通知与 Web 训练器。"""
from __future__ import annotations

import time
from unittest.mock import Mock
import pandas as pd
import pytest

from sim import budget, cards, config as C, data as D, prompt, rules
from web import card_browser, notify
from web.trainer import TrainingManager
from tests.test_backtest_pipeline import _synthetic_ohlcv


def test_rules_preserve_sl_vs_clamp_sl():
    # preserve_sl：高盈亏比紧结构止损不被强行拉宽
    sl, tp1, tp2 = rules.enforce("buy", entry=100.0, sl=99.0, tp1=103.0, tp2=106.0, policy="preserve_sl")
    assert sl == 99.0 and tp1 == 103.0 and tp2 == 106.0

    # preserve_sl：盈亏比低于 RR_MIN 时拒绝下单，不篡改 SL
    with pytest.raises(rules.RuleError):
        rules.enforce("buy", entry=100.0, sl=95.0, tp1=103.0, tp2=106.0, policy="preserve_sl")

    # clamp_sl：旧版行为仍然兼容
    sl2, _, _ = rules.enforce("buy", entry=100.0, sl=99.0, tp1=103.0, tp2=106.0, policy="clamp_sl")
    assert abs(rules.rr1_of("buy", 100.0, sl2, 103.0) - 1.5) < 1e-9


def test_focused_seed_reduces_prompt_size_and_respects_timeframe_scope(monkeypatch):
    df = _synthetic_ohlcv(120, 300)
    monkeypatch.setattr(D, "H1_PROVIDER", lambda *a, **kw: df.tail(40))
    monkeypatch.setattr(C, "FOCUSED_CYCLE_SEED", False)
    sys_full, _ = prompt.build_decide_prompt(df, "空仓", "上涨通道", "")

    monkeypatch.setattr(C, "FOCUSED_CYCLE_SEED", True)
    with C.timeframe_scope("5m"):
        sys_focused, user_5m = prompt.build_decide_prompt(df, "空仓", "上涨通道", "")
        assert "5m" in user_5m and "30m" in user_5m

    assert len(sys_focused) < len(sys_full) * 0.7
    assert "上涨通道" in sys_focused


def test_token_budget_tracking_and_circuit_breaker(tmp_path):
    p = tmp_path / "usage.json"
    budget.configure(
        input_price_per_1m=1.0,
        output_price_per_1m=2.0,
        daily_token_limit=1000,
        daily_cost_limit_usd=0.0,
        path=p,
    )
    budget.check_budget(p)
    st = budget.record_usage({"prompt_tokens": 600, "completion_tokens": 500}, path=p)
    assert st["total_tokens"] == 1100
    assert st["exceeded"] is True
    assert abs(st["estimated_cost_usd"] - 0.0016) < 1e-6

    with pytest.raises(budget.BudgetExceededError):
        budget.check_budget(p)

    reset_st = budget.reset_today(p)
    assert reset_st["total_tokens"] == 0 and reset_st["exceeded"] is False


def test_card_progress_delete_export_and_import(tmp_path, monkeypatch):
    monkeypatch.setattr(C, "CARDS_DIR", tmp_path / "cards")
    monkeypatch.setattr(C, "COMPRESSED_OUT_DIR", tmp_path / "cards" / "compressed_out")
    monkeypatch.setattr(C, "COMPRESS_LOG", tmp_path / "cards" / "_compress_log.jsonl")
    monkeypatch.setattr(C, "CARDS_PER_SIDE", 10)

    sample_cards = [
        {
            "card_id": f"ep_{i}",
            "cycle": "震荡区间",
            "fmt": 4,
            "counterfactual": {"delta_R": 1.2 if i < 3 else -0.8},
            "decision": {"action": "place_stop", "side": "buy", "entry": 100, "sl": 95, "tp1": 105, "tp2": 110},
            "result": {"outcome": "止盈", "R": 1.2 if i < 3 else -0.8},
            "reason": f"测试理由 {i}",
            "meta": {"real_time_start": 1000 + i, "end_time": 2000 + i},
        }
        for i in range(5)
    ]
    cards.save_cards(sample_cards)

    browsed = card_browser.browse_cards("backtest", "震荡区间", 1)
    row = next(r for r in browsed["cycles"] if r["cycle"] == "震荡区间")
    assert row["wins"] == 3 and row["losses"] == 2
    assert row["win_pct"] == 30.0 and row["loss_pct"] == 20.0
    assert row["readiness_pct"] == 25.0

    snap = cards.export_all_cards()
    assert snap["total"] == 5

    assert cards.delete_card("震荡区间", "ep_0") is True
    assert cards.delete_card("震荡区间", "ep_0") is False
    assert len(cards.load_cards("震荡区间")) == 4

    # 幂等导入：只补回被删的 ep_0，跳过其余 4 张
    imp = cards.import_cards(snap)
    assert imp["added"] == 1 and imp["skipped"] == 4
    assert len(cards.load_cards("震荡区间")) == 5

    # 屏蔽单张卡：不删除记录，但 pick_cards 跳过且不计入有效进度
    assert cards.set_card_disabled("震荡区间", "ep_1", True) is True
    picked = cards.pick_cards("震荡区间", around_time=999999)
    assert "ep_1" not in [c["card_id"] for c in picked]
    b_muted = card_browser.browse_cards("backtest", "震荡区间", 1, status="disabled")
    assert b_muted["filtered_total"] == 1 and b_muted["cards"][0]["id"] == "ep_1"
    b_win = card_browser.browse_cards("backtest", "震荡区间", 1, polarity="win", status="active", q="测试理由 2")
    assert b_win["filtered_total"] == 1 and b_win["cards"][0]["id"] == "ep_2"

    # 版本快照对比：相对原快照删除 ep_4、新增 ep_99
    cards.delete_card("震荡区间", "ep_4")
    cards.save_cards([{
        "card_id": "ep_99",
        "cycle": "上涨通道",
        "fmt": 4,
        "symbol": "ETHUSDT",
        "counterfactual": {"delta_R": 1.8},
        "decision": {"action": "place_stop", "side": "buy", "entry": 100, "sl": 95, "tp1": 105, "tp2": 110},
        "result": {"outcome": "止盈", "R": 1.8},
        "reason": "趋势突破测试",
        "meta": {"real_time_start": 3000, "end_time": 4000},
    }])
    diff = cards.diff_cards(snap)
    assert diff["added_count"] == 1 and diff["removed_count"] == 1
    assert diff["added_sample"] == ["ep_99"] and diff["removed_sample"] == ["ep_4"]
    assert diff["current_avg_credit_R"] is not None


def test_multichannel_notify_filter_and_dispatch(tmp_path, monkeypatch):
    cfg_path = tmp_path / "notify.json"
    bad = notify.set_config({"discord_webhook_url": "http://evil.local/hook"}, path=cfg_path)
    assert bad["ok"] is False

    ok = notify.set_config({
        "level": "fills_and_exits",
        "telegram_bot_token": "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZ1234",
        "telegram_chat_id": "998877",
        "discord_webhook_url": "https://discord.com/api/webhooks/1234567890/abcdefghijk",
        "wecom_webhook_url": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=abcdefgh1234",
        "custom_webhook_url": "https://hooks.example.com/trader",
    }, path=cfg_path)
    assert ok["ok"] is True

    posted = []
    monkeypatch.setattr(
        notify.httpx,
        "post",
        lambda url, json, timeout, follow_redirects: (posted.append((url, json)), Mock(status_code=200))[1],
    )

    # order 事件在 fills_and_exits 级别应被过滤
    assert notify.dispatch("挂单信号", event_kind="order", path=cfg_path) == {}
    assert posted == []

    # fill 事件广播全部 4 个渠道
    res = notify.dispatch("成交提醒", event_kind="fill", path=cfg_path)
    assert set(res.keys()) == {"telegram", "discord", "wecom", "custom"}
    assert all(v["ok"] for v in res.values())
    assert len(posted) == 4


def test_web_trainer_progress_lifecycle(tmp_path, monkeypatch):
    monkeypatch.setattr(C, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(C, "EPISODES_DIR", tmp_path / "episodes")
    monkeypatch.setattr(C, "EPISODES_CSV", tmp_path / "episodes.csv")
    monkeypatch.setattr(C, "CARDS_DIR", tmp_path / "cards")
    monkeypatch.setattr(C, "COMPRESSED_OUT_DIR", tmp_path / "cards" / "compressed_out")
    monkeypatch.setattr(C, "COMPRESS_LOG", tmp_path / "cards" / "_compress_log.jsonl")

    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    base_df = _synthetic_ohlcv(700, 900)
    high_df = _synthetic_ohlcv(250, 3600, start_ts=1_700_000_000 - 10 * 3600)
    base_df.to_parquet(tmp_path / "data" / "binance_spot_BTCUSDT_15m.parquet", index=False)
    high_df.to_parquet(tmp_path / "data" / "binance_spot_BTCUSDT_1h.parquet", index=False)

    tm = TrainingManager()
    res = tm.start({
        "symbol": "BTCUSDT", "interval": "15m", "source": "binance_spot",
        "decider": "dummy", "days": 7, "episodes": 4, "evolve": True,
    })
    assert res["ok"] is True

    for _ in range(100):
        st = tm.status()
        if not st["running"]:
            break
        time.sleep(0.05)

    st = tm.status()
    assert st["status"] == "done"
    assert st["overall_pct"] == 100.0
    assert st["added_cards"] > 0
    assert len(st["logs"]) == 4


def test_new_http_endpoints(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    import web.server as server

    monkeypatch.setattr(C, "CARDS_DIR", tmp_path / "cards")
    monkeypatch.setattr(C, "COMPRESSED_OUT_DIR", tmp_path / "cards" / "compressed_out")
    monkeypatch.setattr(C, "COMPRESS_LOG", tmp_path / "cards" / "_compress_log.jsonl")
    monkeypatch.setattr(budget, "USAGE_FILE", tmp_path / "usage.json")
    monkeypatch.setattr(notify, "NOTIFY_FILE", tmp_path / "notify.json")

    client = TestClient(server.app)
    assert client.get("/api/train/status").status_code == 200
    assert client.get("/api/budget").status_code == 200
    assert client.post("/api/budget/reset").json()["ok"] is True
    assert client.get("/api/experience-cards/export").json()["total"] == 0
    assert client.post("/api/experience-cards/diff", json={"cycles": {}}).json()["ok"] is True
    assert client.post("/api/experience-cards/震荡区间/missing/toggle", json={"disabled": True}).status_code == 404
    assert client.get("/api/experience-cards?cycle=震荡区间&polarity=win&status=active&q=btc").status_code == 200
    assert client.post("/api/notify/test", json={}).json()["ok"] is False


def test_parallel_workers_and_fast_manage(tmp_path, monkeypatch):
    from sim import runner
    from sim.engine import ExecutionCosts

    monkeypatch.setattr(C, "EPISODES_DIR", tmp_path / "episodes")
    monkeypatch.setattr(C, "EPISODES_CSV", tmp_path / "episodes.csv")
    monkeypatch.setattr(C, "CARDS_DIR", tmp_path / "cards")
    monkeypatch.setattr(C, "COMPRESSED_OUT_DIR", tmp_path / "cards" / "compressed_out")
    monkeypatch.setattr(C, "COMPRESS_LOG", tmp_path / "cards" / "_compress_log.jsonl")

    base_df = _synthetic_ohlcv(900, 900)
    high_df = _synthetic_ohlcv(300, 3600, start_ts=1_700_000_000 - 10 * 3600)

    eps_normal = runner.run_batch(
        base_df, high_df,
        decider_kind="dummy", n_episodes=6, mode="walkforward",
        split="train", train_ratio=0.8, evolve=True, save_output=True,
        costs=ExecutionCosts(spread=1.0, slippage=1.0, commission=4.0),
        workers=4, fast_manage=False, verbose=False,
    )
    assert len(eps_normal) == 6
    assert len({e["episode_id"] for e in eps_normal}) == 6

    eps_fast = runner.run_batch(
        base_df, high_df,
        decider_kind="dummy", n_episodes=6, mode="walkforward",
        split="train", train_ratio=0.8, evolve=False, save_output=False,
        costs=ExecutionCosts(spread=1.0, slippage=1.0, commission=4.0),
        workers=4, fast_manage=True, verbose=False,
    )
    assert len(eps_fast) == 6
    fast_skips = sum(
        1 for ep in eps_fast for s in ep["steps"]
        if (s.get("extra") or {}).get("fast_skip")
    )
    assert fast_skips > 0


def test_balanced_sampling_prioritizes_starved_cycles():
    from sim import runner

    # 构造前段急涨 + 中段震荡 + 后段急跌的合成行情
    rows = []
    px = 50000.0
    for i in range(900):
        if 220 <= i < 420:
            delta = 260.0   # 极速上涨
        elif 420 <= i < 620:
            delta = 40.0 * (1 if i % 2 == 0 else -1)  # 震荡
        elif 620 <= i < 820:
            delta = -260.0  # 极速下跌
        else:
            delta = 10.0
        o, c = px, px + delta
        rows.append({
            "time": 1_700_000_000 + i * 900,
            "open": o, "high": max(o, c) + 40.0, "low": min(o, c) - 40.0, "close": c,
            "tick_volume": 100.0,
        })
        px = c
    df = pd.DataFrame(rows)
    df["atr"] = (df["high"] - df["low"]).rolling(14, min_periods=14).mean()
    df["ema20"] = df["close"].ewm(span=20, adjust=False, min_periods=20).mean()

    indices, _ = runner.select_start_indices(
        df, n_episodes=6, mode="balanced", split="all",
        cycle_counts={"极速上涨": 0, "上涨通道": 0, "震荡区间": 20, "下跌通道": 20, "极速下跌": 20},
    )
    regimes = [runner.estimate_regime(df, i) for i in indices]
    assert "极速上涨" in regimes


def test_llm_reasoning_effort_and_max_tokens_overrides(tmp_path, monkeypatch):
    from sim import llm

    cfg_file = tmp_path / ".model_cfg.json"
    monkeypatch.setattr(llm, "_CFG_FILE", cfg_file)
    monkeypatch.setattr(llm, "OVERRIDE_BASE", "")
    monkeypatch.setattr(llm, "OVERRIDE_MODEL", "")
    monkeypatch.setattr(llm, "OVERRIDE_KEY", "")
    monkeypatch.setattr(llm, "OVERRIDE_REASONING", "")
    monkeypatch.setattr(llm, "OVERRIDE_MAX_TOKENS", 0)

    llm.set_overrides(
        base="https://api.example/v1", model="deepseek-reasoner", key="sk-1234567890",
        reasoning_effort="low", max_tokens=4096,
    )
    p = llm._build_payload("s", "u", max_tokens=None, temperature=0.3, reasoning_effort=None, stream=False)
    assert p["reasoning_effort"] == "low"
    assert p["max_tokens"] == 4096

    llm.set_overrides(reasoning_effort="off")
    p2 = llm._build_payload("s", "u", max_tokens=None, temperature=0.3, reasoning_effort=None, stream=False)
    assert p2["thinking"] == {"type": "disabled"}
    assert "reasoning_effort" not in p2


def test_prompt_prefix_cache_stability_across_bars(monkeypatch):
    df = _synthetic_ohlcv(120, 900)
    h1 = _synthetic_ohlcv(60, 3600)
    monkeypatch.setattr(D, "H1_PROVIDER", lambda *a, **kw: h1)

    cards_blob = "[例1 动作改善 ΔR=+1.2 周期=震荡区间]\n当时的想法: 假突破做空"
    s1, u1 = prompt.build_decide_prompt(df.iloc[:-1], "空仓", "震荡区间", cards_blob, min_tp1_pts=26.01, atr=8.67)
    s2, u2 = prompt.build_decide_prompt(df, "空仓", "震荡区间", cards_blob, min_tp1_pts=31.45, atr=10.48)

    assert s1 == s2
    # 经验卡和 H1 大周期必须位于动态 ATR 要求之前，确保字节级完全一致的前缀可命中缓存
    marker = "【当前持仓/挂单状态】"
    prefix1 = u1.split(marker, 1)[0]
    prefix2 = u2.split(marker, 1)[0]
    assert prefix1 == prefix2
    assert cards_blob in prefix1
    assert "【大周期" in prefix1
    assert "【硬性要求】" in u1.split(marker, 1)[1]


def _trend_df(direction: int = 1, n: int = 20) -> pd.DataFrame:
    """构造单边上涨(direction=+1)或单边下跌(direction=-1)的 20 根 K 线。"""
    rows = []
    px = 100.0
    for i in range(n):
        o = px
        c = px + direction * 1.6
        h = max(o, c) + 0.3
        l = min(o, c) - 0.3
        ema = c - direction * 2.5
        vol = 100.0 + i * 5.0
        buy = vol * (0.75 if direction > 0 else 0.25)
        rows.append({
            "time": 1_700_000_000 + i * 900,
            "open": o, "high": h, "low": l, "close": c,
            "ema20": ema, "tick_volume": vol, "taker_buy_volume": buy, "atr": 2.2,
        })
        px = c
    return pd.DataFrame(rows)


def test_pa_features_df_and_legacy_card_roundtrip():
    from sim import card_features as CF

    bull_df = _trend_df(+1)
    zone = {"upper": 135.0, "lower": 100.0}
    f_df = CF.pa_features_from_df(bull_df, zone=zone)
    assert f_df["net_atr"] > 3.0
    assert f_df["above_ema_ratio"] == 1.0
    assert f_df["bar_body_ratio"] > 0.5
    assert f_df["cvd_sign"] == "positive"
    assert 0.8 <= f_df["zone_pos"] <= 1.1

    # 旧卡无 pa_features 字段时，应能从 bars 文本 + zone 还原一致的特征
    legacy_card = {
        "bars": cards._bars_text(bull_df),
        "zone": zone,
        "market_context": {},
    }
    f_legacy = CF.pa_features_from_card(legacy_card)
    for k in ("net_atr", "last3_net_atr", "range_pos", "bar_body_ratio",
              "bar_range_atr", "dist_ema_atr", "ema_slope_atr", "above_ema_ratio",
              "vol_ratio", "zone_pos", "cvd_sign"):
        if isinstance(f_df[k], float):
            assert abs(f_legacy[k] - f_df[k]) < 0.02, f"mismatch on {k}: {f_legacy[k]} vs {f_df[k]}"
        else:
            assert f_legacy[k] == f_df[k]


def test_pick_cards_ranks_backtest_cards_by_pa_similarity(monkeypatch):
    from sim import card_features as CF

    monkeypatch.setattr(cards.C, "CARDS_PER_SIDE", 1)
    now = 1_700_500_000
    bull_df = _trend_df(+1)
    bear_df = _trend_df(-1)

    # 两张均为纯历史回测旧卡（market_context 为空、也未预存 pa_features，只有 bars 字符串）
    bull_card = {
        "card_id": "bull_win",
        "cycle": "上涨通道",
        "fmt": 4,
        "market_context": {},
        "bars": cards._bars_text(bull_df),
        "counterfactual": {"delta_R": 1.2},
        "result": {"R": 1.5, "outcome": "止盈"},
        "meta": {"real_time_start": now - 500_000, "end_time": now - 400_000},
    }
    bear_card = {
        "card_id": "bear_win",
        "cycle": "上涨通道",
        "fmt": 4,
        "market_context": {},
        "bars": cards._bars_text(bear_df),
        "counterfactual": {"delta_R": 1.2},
        "result": {"R": 1.5, "outcome": "止盈"},
        "meta": {"real_time_start": now - 500_000, "end_time": now - 400_000},
    }
    # 故意把 bear_card 放在前面，验证多头查询能把 bull_card 排第一，空头查询能把 bear_card 排第一
    monkeypatch.setattr(cards, "load_cards", lambda _: [bear_card, bull_card])

    picked_bull = cards.pick_cards("上涨通道", now, {"pa": CF.pa_features_from_df(bull_df)})
    assert [c["card_id"] for c in picked_bull] == ["bull_win"]

    picked_bear = cards.pick_cards("上涨通道", now, {"pa": CF.pa_features_from_df(bear_df)})
    assert [c["card_id"] for c in picked_bear] == ["bear_win"]


def test_ai_decider_passes_pa_features_and_caches_cards_per_cycle(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock
    from sim import ai_decider

    calls = []

    def provider(cycle, around_time, market_context=None):
        calls.append((cycle, market_context))
        return f"cards_for_{cycle}_{len(calls)}"

    ai = ai_decider.AIDecider(card_provider=provider)
    ai.last_zone = {"upper": 135.0, "lower": 100.0}
    monkeypatch.setattr(ai_decider.P, "state_to_text", lambda s: "空仓")
    monkeypatch.setattr(ai_decider.P, "build_decide_prompt", lambda *a, **kw: ("sys", a[3]))
    ai._chat = Mock(return_value=('{"action":"hold","cycle":"震荡区间"}', {}))

    df1 = _trend_df(+1)
    df2 = _trend_df(-1)

    # 第 1 根：应携带 PA 特征调用 card_provider（即便无微结构 market_context）
    ai.decide(df1, SimpleNamespace(position=None))
    assert len(calls) == 1
    assert calls[0][0] == "震荡区间"
    assert "pa" in (calls[0][1] or {})
    assert calls[0][1]["pa"]["net_atr"] > 3.0
    assert ai.last_trace["cards_text"] == "cards_for_震荡区间_1"

    # 第 2 根同周期：应命中单局周期缓存，保持 cards_text 字节级不变（稳住 Prompt Cache）
    ai.decide(df2, SimpleNamespace(position=None))
    assert len(calls) == 1
    assert ai.last_trace["cards_text"] == "cards_for_震荡区间_1"

    # 切换周期后：重新按新行情 PA 特征选卡
    ai.last_cycle = "下跌通道"
    ai.decide(df2, SimpleNamespace(position=None))
    assert len(calls) == 2
    assert calls[1][0] == "下跌通道"
    assert calls[1][1]["pa"]["net_atr"] < -3.0
    assert ai.last_trace["cards_text"] == "cards_for_下跌通道_2"



