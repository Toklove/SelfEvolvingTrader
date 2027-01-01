"""Tests for SelfEvolvingTrader v0.5.0 Wave 3 Track 2 — pack rules, native signals, --compare-packs."""
from __future__ import annotations

import json
import math
from pathlib import Path

import pandas as pd
import pytest

from sim import benchmark as BM
from sim import config as C
from sim import data as D
from sim import pack_signals as PS
from sim import packs as PACKS
from sim import prompt as P
from sim import rules


def _bars(rows, start: int = 1_700_000_000) -> pd.DataFrame:
    recs = []
    for i, row in enumerate(rows):
        o, h, l, c = row[:4]
        v = row[4] if len(row) > 4 else 100.0
        recs.append({
            "time": start + i * 900,
            "open": float(o), "high": float(h), "low": float(l), "close": float(c),
            "volume": float(v),
        })
    return pd.DataFrame(recs)


def _flat(n: int = 30, px: float = 100.0, vol: float = 100.0) -> list[tuple]:
    return [(px, px + 1, px - 1, px, vol) for _ in range(n)]


def _assert_causal(fn, df: pd.DataFrame, future: list[tuple]):
    """Appending future bars must never alter any earlier bar's signal."""
    start = 12
    before = [fn(df.iloc[:m]) for m in range(start, len(df) + 1)]
    longer = pd.concat([df, _bars(future)], ignore_index=True)
    after = [fn(longer.iloc[:m]) for m in range(start, len(longer) + 1)]
    assert after[:len(before)] == before


# ---------------------------------------------------------------------------
# 1. Causal methodology-native structural signal detectors
# ---------------------------------------------------------------------------

def test_ict_signals_fvg_sweep_bos_and_zero_lookahead():
    # Bullish FVG: last bar low (105) > bar[-3] high (100)
    rows = _flat(30, 100.0)
    rows += [(101, 102, 100, 101), (104, 110, 103, 108), (108, 116, 105, 115)]
    df = _bars(rows)
    sig = PS.detect_ict(df)
    assert sig["fvg"] == "bullish" and sig["fvg_level"] is not None
    assert sig["bos"] == "bullish"
    _assert_causal(PS.detect_ict, df, [(120, 121, 119, 120), (90, 91, 89, 90)] * 5)

    # Bearish FVG + bearish BOS
    rows = _flat(30, 100.0)
    rows += [(99, 100, 98, 99), (96, 97, 90, 92), (92, 95, 88, 89)]
    sig = PS.detect_ict(_bars(rows))
    assert sig["fvg"] == "bearish"
    assert sig["bos"] == "bearish"

    # Bullish liquidity sweep: wick below prior swing low, close back above it
    rows = _flat(30, 100.0)
    rows[20] = (100, 101, 95, 99)          # prior swing low = 95
    rows += [(99, 100, 98, 99), (99, 100, 93, 97)]  # sweep 95, close 97 > 95
    sig = PS.detect_ict(_bars(rows))
    assert sig["sweep"] == "bullish" and sig["sweep_level"] == pytest.approx(95.0)

    # Bearish liquidity sweep: wick above prior swing high, close back below it
    rows = _flat(30, 100.0)
    rows[20] = (100, 106, 99, 101)         # prior swing high = 106
    rows += [(101, 102, 100, 101), (101, 108, 100, 103)]  # sweep 106, close 103 < 106
    sig = PS.detect_ict(_bars(rows))
    assert sig["sweep"] == "bearish" and sig["sweep_level"] == pytest.approx(106.0)


def test_wyckoff_signals_spring_upthrust_vsa_climax_and_zero_lookahead():
    # Spring: break below range support ~99 then strong close back inside
    rows = _flat(30, 100.0)
    rows += [(100, 101, 99, 100), (99, 100.5, 94, 100)]  # low 94 < 99, close 100 > 99, strong close
    df = _bars(rows)
    sig = PS.detect_wyckoff(df)
    assert sig["spring"] == "bullish" and sig["bias"] == "bullish"
    _assert_causal(PS.detect_wyckoff, df, [(100, 101, 99, 100, 500.0)] * 5)

    # Upthrust (UTAD): break above range resistance ~101 then close back below
    rows = _flat(30, 100.0)
    rows += [(100, 101, 99, 100), (100, 106, 99.5, 100)]  # high 106 > 101, close 100 < 101
    sig = PS.detect_wyckoff(_bars(rows))
    assert sig["upthrust"] == "bearish" and sig["bias"] == "bearish"

    # Selling climax: high volume + wide spread + weak close
    rows = _flat(30, 100.0)
    rows += [(100.5, 101, 98, 98.5, 500.0)]
    sig = PS.detect_wyckoff(_bars(rows))
    assert sig["climax"] == "selling" and sig["vol_ratio"] >= 1.5 and sig["bias"] == "bullish"

    # Buying climax: high volume + wide spread + strong close
    rows = _flat(30, 100.0)
    rows += [(101, 105, 100.5, 104.5, 500.0)]
    sig = PS.detect_wyckoff(_bars(rows))
    assert sig["climax"] == "buying" and sig["bias"] == "bearish"

    # Absorption: high volume + narrow spread (effort without result)
    rows = _flat(30, 100.0)
    rows += [(100, 100.2, 99.8, 100.1, 500.0)]
    sig = PS.detect_wyckoff(_bars(rows))
    assert sig["climax"] == "absorption"


def test_chanlun_fractals_strokes_zhongshu_and_zero_lookahead():
    # Rising/falling zig-zag with no containment -> alternating top/bottom fractals
    zig = [(10, 12, 8), (11, 14, 10), (13, 16, 12), (11, 14, 10), (9, 12, 8),
           (7, 10, 6), (9, 12, 8), (11, 14, 10), (13, 16, 12), (11, 14, 10),
           (9, 12, 8), (7, 10, 6), (9, 12, 8), (11, 14, 10), (13, 16, 12), (11, 14, 10)]
    rows = [(l, h, l, (h + l) / 2) for (o, h, l) in zig]
    df = _bars(rows)
    sig = PS.detect_chanlun(df)
    assert sig["fractal"] == "top"
    assert sig["bias"] == "up"
    assert sig["zhongshu"] is not None and sig["zhongshu"][0] > sig["zhongshu"][1]
    assert sig["merged_bars"] == len(rows)
    zh_top = PS.format_pack_signals("chanlun", df, "zh")
    assert "顶分型" in zh_top and "笔" in zh_top and "中枢" in zh_top
    _assert_causal(PS.detect_chanlun, df, [(9, 12, 8, 10), (7, 10, 6, 8), (9, 12, 8, 10)] * 4)

    # Extend with one more leg down then bounce -> bottom fractal and down stroke bias
    down_leg = [(l, h, l, (h + l) / 2) for (h, l) in [(12, 8), (10, 6), (8, 4), (10, 8)]]
    more = rows + down_leg
    sig_down = PS.detect_chanlun(_bars(more))
    assert sig_down["fractal"] == "bottom"
    assert sig_down["bias"] == "down"
    assert "底分型" in PS.format_pack_signals("chanlun", _bars(more), "zh")

    # Inclusion normalization: contained bar merges with prior bar
    rows_inc = rows + [(10, 13, 9, 11), (10.5, 12, 10, 11)]  # second bar contained inside first
    sig_inc = PS.detect_chanlun(_bars(rows_inc))
    assert sig_inc["merged_bars"] <= len(rows_inc) - 1


def test_format_pack_signals_bilingual_and_default_empty():
    df = _bars(_flat(30))
    for pid in ("ict-smc", "wyckoff", "chanlun"):
        en = PS.format_pack_signals(pid, df, "en")
        zh = PS.format_pack_signals(pid, df, "zh")
        assert en and zh
        assert 2 <= len(en.splitlines()) <= 4
        assert 2 <= len(zh.splitlines()) <= 4
        assert "closed bars only" in en
        assert "仅使用已收盘 K 线" in zh
    assert "FVG" in PS.format_pack_signals("ict-smc", df, "en")
    assert "公允价值缺口" in PS.format_pack_signals("ict-smc", df, "zh")
    assert "Spring" in PS.format_pack_signals("wyckoff", df, "en")
    assert "中枢" in PS.format_pack_signals("chanlun", df, "zh")
    assert PS.format_pack_signals("al-brooks-pa", df, "en") == ""
    assert PS.format_pack_signals("unknown-pack", df, "en") == ""
    assert PS.format_pack_signals("ict-smc", pd.DataFrame(), "en") == ""
    # dispatch table is the clean extension point
    assert set(PS.DETECTORS) == {"ict-smc", "wyckoff", "chanlun"}


# ---------------------------------------------------------------------------
# 2. Pack rule_hints runtime validation & override overrides
# ---------------------------------------------------------------------------

def test_pack_rule_hints_loaded_and_bounded(monkeypatch, tmp_path):
    for pid in ("ict-smc", "wyckoff", "chanlun"):
        sp = PACKS.load_strategy_pack(pid)
        assert sp is not None
        assert sp.rule_hints["min_rr"] > 0
        assert sp.rule_hints["min_tp1_atr"] > 0
        assert sp.rule_hints["max_stop_atr"] > 0
        assert sp.rule_hint("min_rr") == sp.rule_hints["min_rr"]

    custom_dir = tmp_path / "packs"
    (custom_dir / "bad-hints" / "en").mkdir(parents=True)
    (custom_dir / "bad-hints" / "pack.json").write_text(json.dumps({
        "id": "bad-hints", "name": "Bad Hints",
        "rule_hints": {"min_rr": 99, "min_tp1_atr": -2, "max_stop_atr": "oops", "preferred_rr": 1.5},
    }), encoding="utf-8")
    monkeypatch.setattr(PACKS, "PACKS_DIR", custom_dir)
    PACKS.clear_pack_cache()
    sp_bad = PACKS.load_strategy_pack("bad-hints")
    assert sp_bad.rule_hints["min_rr"] is None
    assert sp_bad.rule_hints["min_tp1_atr"] is None
    assert sp_bad.rule_hints["max_stop_atr"] is None
    assert sp_bad.preferred_rr() == pytest.approx(1.5)
    PACKS.clear_pack_cache()


def test_rules_honor_pack_overrides_and_fallback(monkeypatch):
    # al-brooks-pa default: RR_MIN=1.0 accepts 1.2R, no ATR bounds
    monkeypatch.setattr(C, "STRATEGY_PACK", "al-brooks-pa")
    assert rules.active_rule_hints() == {}
    sl, tp1, tp2 = rules.enforce("buy", 100.0, 99.0, 101.2, 103.0, atr=1.0)
    assert sl == 99.0 and tp1 == 101.2 and tp2 == 103.0

    # ict-smc overrides min_rr=1.5: 1.2R rejected
    monkeypatch.setattr(C, "STRATEGY_PACK", "ict-smc")
    hints = rules.active_rule_hints()
    assert hints["min_rr"] == pytest.approx(1.5)
    assert hints["min_tp1_atr"] == pytest.approx(2.0)
    assert hints["max_stop_atr"] == pytest.approx(2.5)
    with pytest.raises(rules.RuleError):
        rules.enforce("buy", 100.0, 99.0, 101.2, 103.0, atr=1.0)

    # min_tp1_atr=2.0: 1.5R passes min_rr but reward=1.5 < 2.0*ATR
    with pytest.raises(rules.RuleError):
        rules.enforce("buy", 100.0, 99.0, 101.5, 103.0, atr=1.0)
    # reward=2.0, risk=1.0 <= max_stop_atr*ATR -> accepted
    assert rules.enforce("buy", 100.0, 99.0, 102.0, 104.0, atr=1.0)[0] == 99.0

    # max_stop_atr=2.5: risk=3.0 too wide
    with pytest.raises(rules.RuleError):
        rules.enforce("buy", 100.0, 97.0, 104.0, 108.0, atr=1.0)

    # chanlun max_stop_atr=2.0: risk=2.5 rejected, risk=2.0 accepted
    monkeypatch.setattr(C, "STRATEGY_PACK", "chanlun")
    with pytest.raises(rules.RuleError):
        rules.enforce("sell", 100.0, 102.5, 96.0, 92.0, atr=1.0)
    assert rules.enforce("sell", 100.0, 102.0, 96.0, 92.0, atr=1.0)[0] == 102.0

    # Explicit pack argument overrides global active pack; clamp_sl still works
    monkeypatch.setattr(C, "STRATEGY_PACK", "al-brooks-pa")
    with pytest.raises(rules.RuleError):
        rules.enforce("buy", 100.0, 99.0, 101.2, 103.0, pack="ict-smc")
    sl2, _, _ = rules.enforce("buy", 100.0, 99.0, 100.8, 103.0, policy="clamp_sl")
    assert abs(rules.rr1_of("buy", 100.0, sl2, 100.8) - 1.0) < 1e-9


def test_rules_custom_pack_without_or_invalid_hints_falls_back(monkeypatch, tmp_path):
    custom_dir = tmp_path / "packs"
    (custom_dir / "plain" / "en").mkdir(parents=True)
    (custom_dir / "plain" / "pack.json").write_text(json.dumps({
        "id": "plain", "name": "Plain", "rule_hints": {"min_rr": 99},
    }), encoding="utf-8")
    monkeypatch.setattr(PACKS, "PACKS_DIR", custom_dir)
    PACKS.clear_pack_cache()
    monkeypatch.setattr(C, "STRATEGY_PACK", "plain")
    assert rules.active_rule_hints() == {}
    # fallback to C.RR_MIN=1.0
    assert rules.enforce("buy", 100.0, 99.0, 101.0, 103.0, atr=0.1)[0] == 99.0
    with pytest.raises(rules.RuleError):
        rules.enforce("buy", 100.0, 99.0, 100.5, 103.0)
    PACKS.clear_pack_cache()


# ---------------------------------------------------------------------------
# 3. Prompt injection for non-default packs, byte-compatible default
# ---------------------------------------------------------------------------

def _prompt_df() -> pd.DataFrame:
    rows = []
    px = 100.0
    for i in range(120):
        delta = 2.0 * math.sin(i / 4.0)
        o = px
        c = px + delta
        rows.append((o, max(o, c) + 0.8, min(o, c) - 0.8, c, 100.0 + (i % 5) * 20))
        px = c
    df = _bars(rows)
    df["atr"] = (df["high"] - df["low"]).rolling(14, min_periods=14).mean()
    df["ema20"] = df["close"].ewm(span=20, adjust=False).mean()
    return df


def test_prompt_native_signal_injection_bilingual_and_default_clean(monkeypatch):
    monkeypatch.setattr(D, "h1_closed_before", lambda *a, **kw: pd.DataFrame())
    df = _prompt_df()
    headers = {
        "ict-smc": {"en": "ICT/SMC Structural Signals", "zh": "ICT/SMC 结构信号"},
        "wyckoff": {"en": "Wyckoff/VSA Structural Signals", "zh": "Wyckoff/VSA 量价结构信号"},
        "chanlun": {"en": "Chanlun Structural Signals", "zh": "缠论结构信号"},
    }
    for pid in ("ict-smc", "wyckoff", "chanlun"):
        for lang in ("en", "zh"):
            monkeypatch.setattr(C, "STRATEGY_PACK", pid)
            monkeypatch.setattr(C, "PROMPT_LANG", lang)
            plan_sys, plan_user = P.build_plan_prompt(df, min_gap=15.0, atr=5.0)
            dec_sys, dec_user = P.build_decide_prompt(
                df, "Flat" if lang == "en" else "空仓", "震荡区间", "",
            )
            hdr = headers[pid][lang]
            assert hdr in plan_user and hdr in dec_user
            assert "closed bars only" in plan_user or "仅使用已收盘 K 线" in plan_user
            assert "closed bars only" in dec_user or "仅使用已收盘 K 线" in dec_user
            # signal block stays out of the static system prompt
            assert hdr not in plan_sys and hdr not in dec_sys

    # Default al-brooks-pa: byte-compatible prompt with zero signal block
    monkeypatch.setattr(C, "STRATEGY_PACK", "al-brooks-pa")
    for lang in ("en", "zh"):
        monkeypatch.setattr(C, "PROMPT_LANG", lang)
        _, plan_user = P.build_plan_prompt(df, min_gap=15.0, atr=5.0)
        _, dec_user = P.build_decide_prompt(df, "Flat" if lang == "en" else "空仓", "震荡区间", "")
        for user in (plan_user, dec_user):
            for hdr in ("ICT/SMC", "Wyckoff/VSA", "Chanlun", "缠论结构信号", "结构信号 —"):
                assert hdr not in user
    assert P._native_signal_block("al-brooks-pa", df, "en") == ""
    assert P._native_signal_block("ict-smc", df, "en")


# ---------------------------------------------------------------------------
# 4. Head-to-head --compare-packs statistical ablation
# ---------------------------------------------------------------------------

def _ep(eid: str, net_r: float, seed: int = 42) -> dict:
    return {
        "episode_id": eid,
        "cycle": "上涨通道",
        "outcome": "tp1_then_tp2" if net_r > 0 else "sl",
        "net_R": net_r,
        "gross_R": round(net_r + 0.04, 4),
        "cost_R": 0.04,
        "steps": [],
        "meta": {"prompt_tokens": 1000, "completion_tokens": 200, "calls": 3, "seed": seed},
    }


def test_compare_packs_statistics_and_artifacts(tmp_path):
    n = 10
    eps_by_pack = {
        "al-brooks-pa": [_ep(f"ep_{i:02d}", -1.0) for i in range(n)],
        "ict-smc": [_ep(f"ep_{i:02d}", 1.0 + 0.1 * i) for i in range(n)],
        "wyckoff": [_ep(f"ep_{i:02d}", 0.5 + 0.05 * i) for i in range(n)],
        "chanlun": [_ep(f"ep_{i:02d}", 0.2 + 0.02 * i) for i in range(n)],
    }
    res = BM.compare_packs(
        "al-brooks-pa,ict-smc,wyckoff,chanlun", episodes_by_pack=eps_by_pack,
    )
    assert res["baseline_pack"] == "al-brooks-pa"
    assert res["packs"] == ["al-brooks-pa", "ict-smc", "wyckoff", "chanlun"]
    assert [s.label for s in res["series"]] == res["packs"]
    assert len(res["comparisons"]) == 3
    for comp in res["comparisons"]:
        assert comp["baseline_pack"] == "al-brooks-pa"
        assert comp["candidate_pack"] in ("ict-smc", "wyckoff", "chanlun")
        assert comp["n_pairs"] == n and comp["n"] == n
        assert comp["delta_mean_R"] > 0
        assert comp["ci95_low"] > 0 and comp["ci95_high"] >= comp["ci95_low"]
        assert 0.0 < comp["p_value"] < 0.05
        assert comp["significant_95"] is True
        assert comp["insufficient_samples"] is False
        assert "candidate_ambiguous_bar_count" in comp

    out_dir = tmp_path / "packs_out"
    files = BM.write_compare_packs_artifacts(
        res["series"], res["comparisons"], out_dir,
        title="Pack Ablation Test", subtitle="offline paired windows",
    )
    md = files["markdown"].read_text(encoding="utf-8")
    js = json.loads(files["json"].read_text(encoding="utf-8"))
    assert "Head-to-Head Pack Comparison vs. Baseline" in md
    for pid in ("al-brooks-pa", "ict-smc", "wyckoff", "chanlun"):
        assert pid in md
    assert "`ci95_low`" in md and "`p_value`" in md and "Significant 95%" in md
    assert js["mode"] == "compare_packs"
    assert js["baseline_pack"] == "al-brooks-pa"
    assert js["packs"] == ["al-brooks-pa", "ict-smc", "wyckoff", "chanlun"]
    assert len(js["series"]) == 4 and len(js["comparisons"]) == 3
    assert js["statistics"]["comparisons"][0]["delta_mean_R"] == pytest.approx(
        res["comparisons"][0]["delta_mean_R"]
    )
    assert js["p_value"] == pytest.approx(res["comparisons"][0]["p_value"])
    assert files["svg"].read_text(encoding="utf-8").startswith("<svg")


def test_compare_packs_cli_end_to_end_offline(tmp_path, monkeypatch):
    base_path = tmp_path / "base.parquet"
    high_path = tmp_path / "high.parquet"
    base_path.write_bytes(b"stub")
    high_path.write_bytes(b"stub")

    def synth(n_bars: int) -> pd.DataFrame:
        rows = []
        px = 50000.0
        for i in range(n_bars):
            delta = 180.0 * math.sin(i / 6.0) + 40.0 * math.cos(i / 17.0)
            o = px
            c = px + delta
            rows.append((o, max(o, c) + 120.0, min(o, c) - 120.0, c, 100.0 + (i % 7) * 15.0))
            px = c
        df = _bars(rows, start=1_700_000_000)
        df["atr"] = (df["high"] - df["low"]).rolling(14, min_periods=14).mean()
        df["ema20"] = df["close"].ewm(span=20, adjust=False).mean()
        df["close_time"] = df["time"] + 900
        return df

    base_df = synth(560)
    high_df = synth(120)
    monkeypatch.setattr(BM, "load_bars_with_indicators", lambda path, interval: base_df if "base" in str(path) else high_df)
    # DummyDecider is deterministic; ensure all packs run through the real runner path.
    out_dir = tmp_path / "cli_packs_out"
    rc = BM.main([
        "--compare-packs", "al-brooks-pa,ict-smc,wyckoff,chanlun",
        "--decider", "dummy", "--episodes", "5", "--split", "test", "--workers", "1",
        "--base-path", str(base_path), "--high-path", str(high_path),
        "--out-dir", str(out_dir),
    ])
    assert rc == 0
    md = (out_dir / "benchmark_report.md").read_text(encoding="utf-8")
    js = json.loads((out_dir / "benchmark_summary.json").read_text(encoding="utf-8"))
    assert (out_dir / "benchmark_equity.svg").exists()
    assert "Head-to-Head Pack Comparison vs. Baseline" in md
    assert "`p_value`" in md and "`ci95_low`" in md and "`ci95_high`" in md
    assert js["mode"] == "compare_packs"
    assert js["baseline_pack"] == "al-brooks-pa"
    assert js["packs"] == ["al-brooks-pa", "ict-smc", "wyckoff", "chanlun"]
    assert len(js["series"]) == 4 and len(js["comparisons"]) == 3
    for comp in js["comparisons"]:
        assert set(("n_pairs", "delta_mean_R", "ci95_low", "ci95_high", "p_value",
                    "significant_95", "insufficient_samples", "test")).issubset(comp)
    # STRATEGY_PACK restored after compare_packs
    assert C.STRATEGY_PACK == "al-brooks-pa"
