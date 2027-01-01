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
from sim import engine as E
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


def _mutated_future(df: pd.DataFrame, t: int) -> pd.DataFrame:
    """Return a full-frame copy whose bars after t carry wild price spikes."""
    out = df.copy()
    cols = [out.columns.get_loc(c) for c in ("open", "high", "low", "close")]
    for i in range(t + 1, len(out)):
        out.iloc[i, cols] = [1e9, 1e9 + 50, 1e9 - 50, 1e9]
    return out


def _assert_causal(fn, df: pd.DataFrame, future: list[tuple], *, pack_id: str | None = None):
    """Bar-t signal on the prefix must equal fn(full_frame_with_future, end_idx=t).

    The detector receives the whole future-bearing frame and must ignore every bar
    after t; prefix-slicing before the call would be a vacuous f(x)==f(x) check.
    """
    future_df = _bars(future)
    for t in range(12, len(df)):
        prefix = df.iloc[:t + 1].reset_index(drop=True)
        expected = fn(prefix)
        full = pd.concat([df, future_df], ignore_index=True)
        assert fn(full, end_idx=t) == expected
        mutated = _mutated_future(full, t)
        assert fn(mutated, end_idx=t) == expected
        if pack_id is not None:
            assert PS.format_pack_signals(pack_id, mutated, "en", end_idx=t) == \
                PS.format_pack_signals(pack_id, prefix, "en")
            h0, l0 = full["high"].to_numpy(float), full["low"].to_numpy(float)
            hm, lm = mutated["high"].to_numpy(float), mutated["low"].to_numpy(float)
            assert PS._merge_inclusion(h0, l0, end_idx=t) == PS._merge_inclusion(hm, lm, end_idx=t)
            assert PS._merge_inclusion(hm, lm, end_idx=t) == PS._merge_inclusion(
                prefix["high"].to_numpy(float), prefix["low"].to_numpy(float)
            )


def _lookahead_detector(df, end_idx=None):
    """Deliberately non-causal detector ignoring end_idx; _assert_causal must catch it."""
    return {"last_close": float(df["close"].iloc[-1])}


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
    _assert_causal(PS.detect_chanlun, df, [(9, 12, 8, 10), (7, 10, 6, 8), (9, 12, 8, 10)] * 4, pack_id="chanlun")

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


def test_causality_helper_catches_lookahead_detector():
    rows = _flat(30) + [(101, 102, 100, 101), (104, 110, 103, 108), (108, 116, 105, 115)]
    df = _bars(rows)
    future = [(120, 121, 119, 120), (90, 91, 89, 90)] * 3
    with pytest.raises(AssertionError):
        _assert_causal(_lookahead_detector, df, future)
    # Every real detector passes the same non-vacuous helper (full frame + end_idx)
    for fn, pid in ((PS.detect_ict, "ict-smc"), (PS.detect_wyckoff, "wyckoff"),
                    (PS.detect_chanlun, "chanlun")):
        if pid == "chanlun":
            _assert_causal(fn, df, future, pack_id=pid)
        else:
            _assert_causal(fn, df, future)
    # Explicit as-of bound also keeps format_pack_signals render byte-stable
    mutated = _mutated_future(pd.concat([df, _bars(future)], ignore_index=True), 20)
    prefix = df.iloc[:21].reset_index(drop=True)
    assert PS.format_pack_signals("ict-smc", mutated, "en", end_idx=20) == \
        PS.format_pack_signals("ict-smc", prefix, "en")


def test_pack_signals_nan_ohlc_returns_neutral_no_fabricated_signals():
    rows = _flat(30)
    rows[-1] = (100.0, float("nan"), float("nan"), float("nan"))
    df = _bars(rows)
    ict = PS.detect_ict(df)
    assert ict == {"fvg": "none", "fvg_level": None, "sweep": "none",
                   "sweep_level": None, "bos": "neutral"}
    wyk = PS.detect_wyckoff(df)
    assert wyk["spring"] == "none" and wyk["upthrust"] == "none" and wyk["climax"] == "none"
    assert wyk["bias"] == "neutral" and wyk["vol_ratio"] == 0.0
    chan = PS.detect_chanlun(df)
    assert chan["fractal"] == "none" and chan["bias"] == "neutral" and chan["zhongshu"] is None

    # NaN/zero volume on the latest bar must never fabricate a VSA climax
    rows_v = _flat(30)
    rows_v[-1] = (100.0, 101.0, 99.0, 100.0, float("nan"))
    assert PS.detect_wyckoff(_bars(rows_v))["climax"] == "none"
    rows_v[-1] = (100.0, 101.0, 99.0, 100.0, 0.0)
    assert PS.detect_wyckoff(_bars(rows_v))["climax"] == "none"

    # Fewer than 5 finite OHLC rows -> neutral defaults across all detectors
    short = _bars(_flat(4))
    assert PS.detect_ict(short)["bos"] == "neutral"
    assert PS.detect_ict(short)["fvg"] == "none"
    assert PS.detect_wyckoff(short)["bias"] == "neutral"
    assert PS.detect_chanlun(short)["fractal"] == "none"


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


def test_pack_rule_hint_read_time_sanitizes_mutated_values():
    sp = PACKS.StrategyPack(
        id="mut", name="Mut", name_zh="Mut",
        rule_hints={"min_rr": float("nan"), "min_tp1_atr": -2.0,
                    "max_stop_atr": 99.0, "preferred_rr": float("inf")},
    )
    assert sp.rule_hint("min_rr") is None
    assert sp.rule_hint("min_rr", 1.25) == 1.25
    assert sp.rule_hint("min_tp1_atr") is None
    assert sp.rule_hint("max_stop_atr") is None
    assert sp.preferred_rr() is None
    sp.rule_hints = {"min_rr": 1.5, "min_tp1_atr": 2.0,
                     "max_stop_atr": 2.5, "preferred_rr": 1.5}
    assert sp.rule_hint("min_rr") == 1.5
    assert sp.rule_hint("min_tp1_atr") == 2.0
    assert sp.preferred_rr() == 1.5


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
            anon_txt = "min R:R=1.5" if lang == "en" else "最小盈亏比=1.5"
            hard_txt = "Engine-enforced pack rules" if lang == "en" else "程序强制执行的本流派规则"
            tp1_txt = "min TP1 ATR=2" if lang == "en" else "TP1 最小 ATR=2"
            for system in (plan_sys, dec_sys):
                assert hard_txt in system and anon_txt in system and tp1_txt in system
            # signal block stays out of the static system prompt
            assert hdr not in plan_sys and hdr not in dec_sys

    # Default al-brooks-pa: byte-compatible prompt with zero signal block
    monkeypatch.setattr(C, "STRATEGY_PACK", "al-brooks-pa")
    for lang in ("en", "zh"):
        monkeypatch.setattr(C, "PROMPT_LANG", lang)
        plan_sys, plan_user = P.build_plan_prompt(df, min_gap=15.0, atr=5.0)
        dec_sys, dec_user = P.build_decide_prompt(df, "Flat" if lang == "en" else "空仓", "震荡区间", "")
        for text in (plan_user, dec_user, plan_sys, dec_sys):
            for hdr in ("ICT/SMC", "Wyckoff/VSA", "Chanlun", "缠论结构信号", "结构信号 —",
                        "Engine-enforced pack rules", "程序强制执行的本流派规则"):
                assert hdr not in text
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
    assert "comparison" not in js and "p_value" not in js and "delta_mean_R" not in js
    assert files["svg"].read_text(encoding="utf-8").startswith("<svg")

    # Two-pack comparison promotes a singular nested `comparison` without flattening
    res2 = BM.compare_packs("al-brooks-pa,ict-smc", episodes_by_pack=eps_by_pack)
    files2 = BM.write_compare_packs_artifacts(
        res2["series"], res2["comparisons"], tmp_path / "packs_out2",
    )
    js2 = json.loads(files2["json"].read_text(encoding="utf-8"))
    assert len(js2["comparisons"]) == 1
    assert js2["comparison"]["candidate_pack"] == "ict-smc"
    assert js2["comparison"]["n_pairs"] == n


def test_compare_packs_zero_pairs_renders_na(tmp_path):
    eps_by_pack = {
        "al-brooks-pa": [_ep("ep_00", 0.0)],
        "ict-smc": [_ep("ep_00", 0.0)],
    }
    for eps in eps_by_pack.values():
        eps[0]["net_R"] = None
    res = BM.compare_packs("al-brooks-pa,ict-smc", episodes_by_pack=eps_by_pack)
    comp = res["comparisons"][0]
    assert comp["n_pairs"] == 0
    assert comp["delta_mean_R"] is None
    assert comp["ci95_low"] is None and comp["ci95_high"] is None and comp["p_value"] is None
    md = BM.format_compare_packs_markdown(res["series"], res["comparisons"])
    comp_md = md.split("### Head-to-Head Pack Comparison vs. Baseline", 1)[1]
    row = next(line for line in comp_md.splitlines() if line.startswith("| **ict-smc**"))
    assert row.count("N/A") >= 4 and "+0.0000R" not in row
    files = BM.write_compare_packs_artifacts(res["series"], res["comparisons"], tmp_path / "zero")
    js = json.loads(files["json"].read_text(encoding="utf-8"))
    assert js["comparisons"][0]["n_pairs"] == 0 and js["comparison"]["n_pairs"] == 0
    assert "delta_mean_R" not in js and "p_value" not in js


def test_compare_packs_rejects_unknown_pack_ids(tmp_path):
    with pytest.raises(ValueError) as exc:
        BM.compare_packs("al-brooks-pa,not-a-pack", episodes_by_pack={})
    msg = str(exc.value)
    assert "not-a-pack" in msg and "al-brooks-pa" in msg and "ict-smc" in msg
    with pytest.raises(ValueError):
        BM.compare_packs("bogus-1,bogus-2", episodes_by_pack={})
    with pytest.raises(SystemExit) as sysexit:
        BM.main(["--compare-packs", "al-brooks-pa,nope", "--out-dir", str(tmp_path)])
    assert sysexit.value.code != 0
    assert "nope" in str(sysexit.value.code) and "ict-smc" in str(sysexit.value.code)


def test_engine_enforces_pack_atr_bounds_through_episode_runner(monkeypatch):
    monkeypatch.setattr(C, "STRATEGY_PACK", "ict-smc")

    def run(decision):
        class Decider:
            def plan(self, _):
                return E.ZonePlan("震荡区间", 100.0, 95.0)

            def decide(self, _, __):
                return decision

        df = pd.DataFrame([(99, 100, 98, 99)] * 2, columns=["open", "high", "low", "close"])
        df["time"] = [j * 900 for j in range(len(df))]
        df["atr"] = 1.0
        runner = E.EpisodeRunner(Decider(), "atr-bounds-test", use_ticks=False)
        runner.begin(df, 0)
        runner.feed(df, 1)
        return runner

    # 3xATR stop (> max_stop_atr=2.5) with 5xATR TP1 would pass min_rr but is rejected
    r_wide = run(E.BarDecision("place_stop", "buy", 100.0, 97.0, 105.0, 110.0))
    assert r_wide.state.pending is None and r_wide.ep.steps[-1]["extra"]["applied"] is False
    # 1.5xATR TP1 (below min_tp1_atr=2.0) at 1.5R passes min_rr but is rejected
    r_short = run(E.BarDecision("place_stop", "buy", 100.0, 99.0, 101.5, 103.0))
    assert r_short.state.pending is None and r_short.ep.steps[-1]["extra"]["applied"] is False
    # 2xATR stop + 3xATR TP1 (1.5R) satisfies all pack rules and is accepted
    r_ok = run(E.BarDecision("place_stop", "buy", 100.0, 98.0, 103.0, 106.0))
    assert r_ok.state.pending is not None
    assert r_ok.state.pending.tp1 == pytest.approx(103.0)


def test_dummy_decider_tp1_respects_active_pack_min_rr(monkeypatch):
    from sim.dummy_decider import DummyDecider
    import random
    rng = random.Random(42)
    rows = [(100.0, 101.0, 99.0, 100.0)] * 30 + [(100.0, 100.5, 98.5, 99.0)]
    ctx = _bars(rows)
    ctx["atr"] = 1.0
    state = E.EpisodeState()
    monkeypatch.setattr(C, "STRATEGY_PACK", "al-brooks-pa")
    d0 = DummyDecider(rng).decide(ctx, state)
    assert d0.action == "place_stop" and d0.side == "buy"
    assert (d0.tp1 - d0.entry) / (d0.entry - d0.sl) == pytest.approx(1.3)
    monkeypatch.setattr(C, "STRATEGY_PACK", "ict-smc")
    d1 = DummyDecider(rng).decide(ctx, state)
    assert d1.action == "place_stop" and d1.side == "buy"
    risk = d1.entry - d1.sl
    assert (d1.tp1 - d1.entry) / risk >= 1.5
    assert d1.tp1 - d1.entry >= 2.0 - 1e-9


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
        assert comp["n_pairs"] > 0
    # STRATEGY_PACK restored after compare_packs
    assert C.STRATEGY_PACK == "al-brooks-pa"
