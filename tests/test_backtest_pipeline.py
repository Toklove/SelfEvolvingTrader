"""币安历史 K 线拉取、批量回测自进化与统计报告闭环测试。"""
from __future__ import annotations

import math
from unittest.mock import Mock
import pandas as pd

from sim import cards as CARDS, config as C, fetch_binance, report, runner
from sim.engine import ExecutionCosts


def _synthetic_ohlcv(n_bars: int, interval_sec: int, start_ts: int = 1_700_000_000) -> pd.DataFrame:
    rows = []
    px = 50000.0
    for i in range(n_bars):
        # 周期性波段振荡，保证触发挂单与成交
        delta = 180.0 * math.sin(i / 6.0) + 40.0 * math.cos(i / 17.0)
        o = px
        c = px + delta
        hi = max(o, c) + 120.0
        lo = min(o, c) - 120.0
        vol = 100.0 + (i % 7) * 15.0
        rows.append({
            "time": start_ts + i * interval_sec,
            "open": round(o, 2),
            "high": round(hi, 2),
            "low": round(lo, 2),
            "close": round(c, 2),
            "tick_volume": vol,
            "quote_volume": vol * c,
            "trade_count": 500,
            "taker_buy_volume": vol * (0.6 if c >= o else 0.4),
            "taker_buy_quote_volume": vol * c * 0.5,
        })
        px = c
    df = pd.DataFrame(rows)
    df["atr"] = (df["high"] - df["low"]).rolling(14, min_periods=14).mean()
    df["ema20"] = df["close"].ewm(span=20, adjust=False, min_periods=20).mean()
    df["close_time"] = df["time"] + interval_sec
    return df


def test_decode_closed_klines_filters_unclosed_and_sorts():
    raw = [
        [1700000900000, "101", "105", "100", "104", "10", 1700001799999, "1020", 12, "6", "610", "0"],
        [1700000000000, "100", "102", "99", "101", "8", 1700000899999, "800", 10, "5", "500", "0"],
        # 未收盘 K 线（close_ms >= now_ms）必须剔除
        [1700001800000, "104", "106", "103", "105", "4", 1700002699999, "410", 5, "2", "200", "0"],
    ]
    df = fetch_binance.decode_closed_klines(raw, now_ms=1700001805000)
    assert df["time"].tolist() == [1700000000, 1700000900]
    assert df["taker_buy_volume"].tolist() == [5.0, 6.0]


def test_fetch_klines_range_paginates(monkeypatch):
    pages = [
        [[1700000000000 + i * 900_000, "100", "101", "99", "100.5", "10",
          1700000000000 + (i + 1) * 900_000 - 1, "1000", 5, "5", "500", "0"] for i in range(1000)],
        [[1700000000000 + 1000 * 900_000, "100.5", "102", "100", "101", "12",
          1700000000000 + 1001 * 900_000 - 1, "1200", 6, "7", "700", "0"]],
    ]
    calls = []

    def fake_get(url, params):
        calls.append(params["startTime"])
        idx = len(calls) - 1
        return Mock(status_code=200, json=lambda: pages[idx])

    client = Mock(get=fake_get)
    df = fetch_binance.fetch_klines_range(
        "BTCUSDT", "15m",
        start_ms=1700000000000,
        end_ms=1700000000000 + 1002 * 900_000,
        pause_s=0,
        client=client,
    )
    assert len(calls) == 2
    assert len(df) == 1001
    assert df["time"].is_monotonic_increasing


def test_run_batch_evolves_cards_and_prevents_test_leakage(tmp_path, monkeypatch):
    monkeypatch.setattr(C, "EPISODES_DIR", tmp_path / "episodes")
    monkeypatch.setattr(C, "EPISODES_CSV", tmp_path / "episodes.csv")
    monkeypatch.setattr(C, "CARDS_DIR", tmp_path / "cards")
    monkeypatch.setattr(C, "COMPRESSED_OUT_DIR", tmp_path / "cards" / "compressed_out")
    monkeypatch.setattr(C, "COMPRESS_LOG", tmp_path / "cards" / "_compress_log.jsonl")

    base_df = _synthetic_ohlcv(900, 900)
    high_df = _synthetic_ohlcv(300, 3600, start_ts=1_700_000_000 - 10 * 3600)

    # 1) 训练期批量运行并进化抽卡
    train_eps = runner.run_batch(
        base_df, high_df,
        symbol="BTCUSDT", interval="15m", source="binance_spot",
        decider_kind="dummy", n_episodes=6, mode="walkforward",
        split="train", train_ratio=0.75, evolve=True, save_output=True,
        costs=ExecutionCosts(spread=1.0, slippage=1.5, commission=4.0),
        verbose=False,
    )
    assert len(train_eps) == 6
    assert (tmp_path / "episodes.csv").exists()
    assert len(list((tmp_path / "episodes").glob("ep_*.json"))) == 6

    stats_after_train = report.card_library_stats()
    assert stats_after_train["total"] > 0

    # 2) 测试期即便传入 evolve=True，也绝不能向经验卡库写入测试期数据
    test_eps = runner.run_batch(
        base_df, high_df,
        symbol="BTCUSDT", interval="15m", source="binance_spot",
        decider_kind="dummy", n_episodes=3, mode="walkforward",
        split="test", train_ratio=0.75, evolve=True, save_output=False,
        costs=ExecutionCosts(spread=1.0, slippage=1.5, commission=4.0),
        verbose=False,
    )
    assert len(test_eps) == 3
    stats_after_test = report.card_library_stats()
    assert stats_after_test["total"] == stats_after_train["total"]

    # 3) 汇总报告与文本渲染
    summary = report.summarize_episodes(train_eps, include_cards=True)
    assert summary["episodes_total"] == 6
    assert summary["total_cost_R"] >= 0.0
    rendered = report.format_report(summary)
    assert "Self-Evolving Trader" in rendered
    assert "经验卡库" in rendered
