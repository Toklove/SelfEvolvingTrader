"""Tests for SelfEvolvingTrader v0.4.0 Wave 1 Track B — benchmark rigor & atomic store."""
from __future__ import annotations

import csv
import json
from pathlib import Path

import pandas as pd
import pytest

from sim import benchmark as BM, config as C, store as STORE
from sim.engine import Episode, ExecutionCosts


def _mk_ep(eid: str, net_r: float, **extra) -> dict:
    ep = {
        "episode_id": eid,
        "cycle": "上涨通道",
        "outcome": "tp1_then_tp2" if net_r > 0 else "sl",
        "net_R": net_r,
        "gross_R": round(net_r + 0.04, 4),
        "cost_R": 0.04,
        "steps": [],
        "meta": {"prompt_tokens": 1200, "completion_tokens": 250, "calls": 4},
    }
    if "meta_extra" in extra:
        ep["meta"].update(extra["meta_extra"])
    if "steps" in extra:
        ep["steps"] = extra["steps"]
    return ep


def _ambiguous_exit_step(bar=(99.0, 106.0, 94.0, 95.0), side="buy", sl=95.0, tp1=105.0, tp2=110.0):
    return {
        "bar_index": 3,
        "t": 1000,
        "bar": list(bar),
        "pending": None,
        "position": {"side": side, "entry": 100.0, "sl": sl, "tp1": tp1, "tp2": tp2,
                     "half_closed": False, "realized_R": 0.0, "initial_risk": 5.0,
                     "tp1_t": None, "tp1_settled_at": None},
        "decision": {"action": "auto_exit", "side": "", "entry": 0.0, "sl": 0.0,
                     "tp1": 0.0, "tp2": 0.0, "reason": "", "cycle": "", "upper": 0.0,
                     "lower": 0.0, "market_context": {}, "flow_effect": ""},
        "extra": {"exit": 95.0, "outcome": "止损", "half_closed": False},
    }


# ---------------------------------------------------------------------------
# 4. Statistical benchmark rigor
# ---------------------------------------------------------------------------

def test_paired_ci_and_permutation_p_value_strong_and_insufficient():
    strong = [1.0, 1.2, 0.8, 1.5, 0.9, 1.1, 1.3, 0.7, 1.4, 1.0]
    stats = BM.paired_comparison_stats(strong)
    assert stats["n"] == 10 and stats["n_pairs"] == 10
    assert stats["delta_mean_R"] == pytest.approx(sum(strong) / len(strong), abs=1e-5)
    assert stats["ci95_low"] > 0 and stats["ci95_high"] > stats["ci95_low"]
    assert 0.0 < stats["p_value"] < 0.05
    assert stats["insufficient_samples"] is False
    assert stats["significant_95"] is True

    mixed = [0.5, -0.4, 0.2, -0.1, 0.3, -0.2]
    stats_mixed = BM.paired_comparison_stats(mixed)
    assert stats_mixed["ci95_low"] <= 0 <= stats_mixed["ci95_high"]
    assert stats_mixed["significant_95"] is False
    assert 0.0 <= stats_mixed["p_value"] <= 1.0

    small = [2.0, 2.0, 2.0, 2.0]
    stats_small = BM.paired_comparison_stats(small)
    assert stats_small["insufficient_samples"] is True
    assert stats_small["significant_95"] is False
    assert stats_small["p_value"] is not None and stats_small["ci95_low"] is not None

    # Paired delta uses candidate - baseline and aligns by episode_id
    base = [_mk_ep("a", -1.0), _mk_ep("b", -1.0), _mk_ep("c", -1.0), _mk_ep("d", -1.0), _mk_ep("e", -1.0)]
    cand = [_mk_ep("a", 1.0), _mk_ep("b", 2.0), _mk_ep("c", 0.5), _mk_ep("d", 1.5), _mk_ep("e", 1.0)]
    paired = BM.paired_comparison_stats(base, cand)
    assert paired["n"] == 5
    assert paired["delta_mean_R"] == pytest.approx(2.2)
    assert paired["insufficient_samples"] is False


def test_benchmark_compare_reports_ci_pvalue_significance_and_ambiguity(tmp_path):
    base_dir = tmp_path / "base"
    evol_dir = tmp_path / "evol"
    base_dir.mkdir(); evol_dir.mkdir()

    n = 10
    for i in range(n):
        (base_dir / f"ep_{i:02d}.json").write_text(
            json.dumps(_mk_ep(f"ep_{i:02d}", -1.0)), encoding="utf-8")
        meta_extra = {"ambiguous_bar_count": 1} if i == 0 else {}
        steps = [_ambiguous_exit_step()] if i == 1 else []
        (evol_dir / f"ep_{i:02d}.json").write_text(
            json.dumps(_mk_ep(f"ep_{i:02d}", 1.0 + 0.2 * (i % 5), meta_extra=meta_extra, steps=steps)),
            encoding="utf-8")

    out_dir = tmp_path / "out"
    rc = BM.main([
        "--compare",
        f"Baseline (No Cards)={base_dir}",
        f"Evolved (With Cards)={evol_dir}",
        "--out-dir", str(out_dir),
    ])
    assert rc == 0
    md = (out_dir / "benchmark_report.md").read_text(encoding="utf-8")
    js = json.loads((out_dir / "benchmark_summary.json").read_text(encoding="utf-8"))

    # JSON series carries ambiguity from metadata and from step scanning
    assert js["series"][1]["summary"]["ambiguous_bar_count"] == 2
    assert js["series"][1]["summary"]["ambiguous_bar_rate"] == pytest.approx(2 / 10)
    assert js["series"][1]["ambiguous_bar_count"] == 2
    assert js["series"][0]["summary"]["ambiguous_bar_count"] == 0

    # Statistical fields present both nested (statistics/comparison) and top-level
    for container in (js["statistics"], js["comparison"], js):
        assert "delta_mean_R" in container and "ci95_low" in container and "ci95_high" in container
        assert "p_value" in container and "significant_95" in container
        assert "insufficient_samples" in container
    stats = js["statistics"]
    assert stats["delta_mean_R"] == pytest.approx(2.4)
    assert stats["ci95_low"] > 0 and stats["ci95_high"] >= stats["ci95_low"]
    assert stats["p_value"] < 0.05
    assert stats["significant_95"] is True
    assert stats["insufficient_samples"] is False

    # Markdown scorecard surfaces stats + ambiguity + significance
    for needle in (
        "Statistical Rigor & Intrabar Tie Ambiguity",
        "`delta_mean_R`",
        "`ci95_low`",
        "`ci95_high`",
        "`p_value`",
        "`significant_95`: true",
        "`ambiguous_bar_count`=2",
        "`ambiguous_bar_rate`=0.2000",
        "Δ (Evolved (With Cards) vs. Baseline (No Cards))",
    ):
        assert needle in md, f"missing markdown element {needle!r}"


def test_paired_deltas_multi_seed_alignment_with_nan_and_none_net_R():
    def _ep(eid, seed, net_r):
        ep = _mk_ep(eid, 0.0, meta_extra={"seed": seed})
        ep["net_R"] = net_r
        return ep

    base = [
        _ep("ep_0001", 42, 1.0), _ep("ep_0002", 42, None), _ep("ep_0003", 42, 3.0),
        _ep("ep_0001", 43, 4.0), _ep("ep_0002", 43, float("nan")), _ep("ep_0003", 43, 6.0),
    ]
    cand = [
        _ep("ep_0001", 42, 2.0), _ep("ep_0002", 42, 99.0), _ep("ep_0003", 42, 4.0),
        _ep("ep_0001", 43, 5.0), _ep("ep_0002", 43, 100.0), _ep("ep_0003", 43, 8.0),
    ]
    deltas = BM._paired_deltas(base, cand)
    assert deltas == pytest.approx([1.0, 1.0, 1.0, 2.0])
    stats = BM.paired_comparison_stats(base, cand)
    assert stats["n"] == 4 and stats["n_pairs"] == 4
    assert stats["delta_mean_R"] == pytest.approx(1.25)

    # Missing value on candidate side must not shift later pairs either
    cand_missing = list(cand)
    cand_missing[2] = _ep("ep_0003", 42, None)
    cand_missing[4] = _ep("ep_0002", 43, float("nan"))
    deltas2 = BM._paired_deltas(base, cand_missing)
    # seed42: ep1 delta 1 (ep2 base None skip, ep3 cand None skip)
    # seed43: ep1 delta 1 (ep2 base NaN skip, ep3 delta 2)
    assert deltas2 == pytest.approx([1.0, 1.0, 2.0])
    stats2 = BM.paired_comparison_stats(base, cand_missing)
    assert stats2["n"] == 3 and stats2["delta_mean_R"] == pytest.approx(4.0 / 3.0)


def test_benchmark_multi_seed_cli_skips_missing_net_R_without_shifting_pairs(tmp_path, monkeypatch):
    base_path = tmp_path / "base.parquet"
    high_path = tmp_path / "high.parquet"
    base_path.write_bytes(b"stub")
    high_path.write_bytes(b"stub")
    monkeypatch.setattr(BM, "load_bars_with_indicators", lambda path, interval: pd.DataFrame())
    missing = {"base_missing": False, "cand_missing": False}

    def fake_run_batch(base_df, high_df, **kwargs):
        seed = kwargs["seed"]
        use_cards = kwargs["use_cards"]
        eps = []
        for i in range(3):
            base_val = float(seed) / 100.0 + i
            net = base_val + (1.0 if use_cards else 0.0)
            ep = _mk_ep(f"ep_{i + 1:04d}", 0.0)
            ep["net_R"] = net
            if not use_cards and seed == 42 and i == 1:
                ep["net_R"] = None
                missing["base_missing"] = True
            if use_cards and seed == 43 and i == 1:
                ep["net_R"] = float("nan")
                missing["cand_missing"] = True
            eps.append(ep)
        return eps

    monkeypatch.setattr(BM, "run_batch", fake_run_batch)
    out_dir = tmp_path / "out"
    rc = BM.main([
        "--seeds", "42,43", "--decider", "dummy", "--episodes", "3",
        "--base-path", str(base_path), "--high-path", str(high_path),
        "--out-dir", str(out_dir), "--workers", "1",
    ])
    assert rc == 0
    assert missing == {"base_missing": True, "cand_missing": True}
    js = json.loads((out_dir / "benchmark_summary.json").read_text(encoding="utf-8"))
    stats = js["statistics"]
    # 6 raw pairs (2 seeds x 3 ids); 2 different pairs have one non-finite side -> 4 exact aligned pairs, all delta = +1
    assert stats["n_pairs"] == 4 and stats["n"] == 4
    assert stats["delta_mean_R"] == pytest.approx(1.0)
    assert stats["ci95_low"] == pytest.approx(1.0)
    assert stats["ci95_high"] == pytest.approx(1.0)


def test_benchmark_compare_insufficient_samples_flag(tmp_path):
    base_dir = tmp_path / "base"
    evol_dir = tmp_path / "evol"
    base_dir.mkdir(); evol_dir.mkdir()
    for i in range(3):
        (base_dir / f"ep_{i}.json").write_text(json.dumps(_mk_ep(f"ep_{i}", -1.0)), encoding="utf-8")
        (evol_dir / f"ep_{i}.json").write_text(json.dumps(_mk_ep(f"ep_{i}", 1.0)), encoding="utf-8")
    out_dir = tmp_path / "out"
    assert BM.main([
        "--compare", f"Base={base_dir}", f"Cand={evol_dir}", "--out-dir", str(out_dir),
    ]) == 0
    js = json.loads((out_dir / "benchmark_summary.json").read_text(encoding="utf-8"))
    assert js["statistics"]["insufficient_samples"] is True
    assert js["statistics"]["significant_95"] is False
    md = (out_dir / "benchmark_report.md").read_text(encoding="utf-8")
    assert "`insufficient_samples`: true" in md


def test_benchmark_cli_seeds_and_multi_seed_execution(tmp_path, monkeypatch):
    assert BM._resolve_cli_seeds(None, 42, 1) == [42]
    assert BM._resolve_cli_seeds(None, 42, 3) == [42, 43, 44]
    assert BM._resolve_cli_seeds("42,43,44", 99, 1) == [42, 43, 44]
    assert BM._resolve_cli_seeds(" 7 8 ,7", 1, 1) == [7, 8]
    with pytest.raises(ValueError):
        BM._resolve_cli_seeds("42,bad", 42, 1)

    base_path = tmp_path / "base.parquet"
    high_path = tmp_path / "high.parquet"
    base_path.write_bytes(b"stub")
    high_path.write_bytes(b"stub")
    monkeypatch.setattr(BM, "load_bars_with_indicators", lambda path, interval: pd.DataFrame())
    seen_seeds = []

    def fake_run_batch(base_df, high_df, **kwargs):
        seen_seeds.append((kwargs["seed"], kwargs["use_cards"]))
        sign = 1.0 if kwargs["use_cards"] else -1.0
        return [_mk_ep(f"s{kwargs['seed']}_{i}", sign * (1.0 + 0.1 * i)) for i in range(5)]

    monkeypatch.setattr(BM, "run_batch", fake_run_batch)
    out_dir = tmp_path / "multi_out"
    rc = BM.main([
        "--seeds", "42,43,44", "--decider", "dummy", "--episodes", "5",
        "--base-path", str(base_path), "--high-path", str(high_path),
        "--out-dir", str(out_dir), "--workers", "1",
    ])
    assert rc == 0
    assert seen_seeds == [
        (42, False), (42, True), (43, False), (43, True), (44, False), (44, True),
    ]
    js = json.loads((out_dir / "benchmark_summary.json").read_text(encoding="utf-8"))
    assert js["statistics"]["n_pairs"] == 15
    assert js["statistics"]["delta_mean_R"] == pytest.approx(2.4)
    assert js["statistics"]["significant_95"] is True
    assert "seeds=42,43,44" in js["subtitle"]
    md = (out_dir / "benchmark_report.md").read_text(encoding="utf-8")
    assert "15" in md and "`p_value`" in md


# ---------------------------------------------------------------------------
# 5. Atomic episode persistence
# ---------------------------------------------------------------------------

def _episode(eid: str = "ep_0001") -> Episode:
    ep = Episode(
        episode_id=eid, start_index=10, real_time_start=1_700_000_000,
        cycle="震荡区间", upper=105.0, lower=95.0, atr=2.0,
        zone_plan_reason="test",
        steps=[{"bar_index": 1, "decision": {"action": "hold"}}],
        result_R=1.0, outcome="止盈", gross_R=1.02, cost_R=0.02, net_R=1.0,
    )
    return ep


def test_store_save_episode_atomic_json_and_csv(tmp_path, monkeypatch):
    monkeypatch.setattr(C, "EPISODES_DIR", tmp_path / "episodes")
    monkeypatch.setattr(C, "EPISODES_CSV", tmp_path / "episodes.csv")

    ep = _episode("ep_0001")
    path = STORE.save_episode(ep, {"model": "test-model", "prompt_tokens": 10})
    assert path.exists()
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["episode_id"] == "ep_0001"
    assert data["meta"]["model"] == "test-model"
    assert not list((tmp_path / "episodes").glob(".*.tmp"))
    assert not list(tmp_path.glob(".*.tmp"))

    # append a second episode and verify CSV rows are complete/valid
    STORE.save_episode(_episode("ep_0002"), {"model": "test-model"})
    with C.EPISODES_CSV.open("r", encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 2
    assert [r["episode_id"] for r in rows] == ["ep_0001", "ep_0002"]
    assert all(len(r) == len(STORE.CSV_FIELDS) for r in rows)


def test_store_crash_safe_atomic_replace_and_torn_csv_repair(tmp_path, monkeypatch):
    monkeypatch.setattr(C, "EPISODES_DIR", tmp_path / "episodes")
    monkeypatch.setattr(C, "EPISODES_CSV", tmp_path / "episodes.csv")

    fsync_calls = []
    replace_calls = []
    orig_fsync = STORE.os.fsync
    orig_replace = STORE.os.replace

    def spy_fsync(fd):
        fsync_calls.append(fd)
        return orig_fsync(fd)

    def spy_replace(src, dst):
        replace_calls.append((Path(src), Path(dst)))
        return orig_replace(src, dst)

    monkeypatch.setattr(STORE.os, "fsync", spy_fsync)
    monkeypatch.setattr(STORE.os, "replace", spy_replace)
    STORE.save_episode(_episode("ep_0003"))
    assert len(fsync_calls) >= 2  # JSON + CSV
    assert len(replace_calls) >= 2
    assert not [p for p in tmp_path.rglob("*.tmp")]

    # Simulate crash while replacing: original file must remain intact and temp cleaned
    target = tmp_path / "atomic.txt"
    STORE._atomic_write_text(target, "old-content")
    def boom(src, dst):
        raise OSError("simulated crash before replace")
    monkeypatch.setattr(STORE.os, "replace", boom)
    with pytest.raises(OSError):
        STORE._atomic_write_text(target, "new-content")
    assert target.read_text(encoding="utf-8") == "old-content"
    assert not list(tmp_path.glob(".*atomic.txt*.tmp"))

    # Simulate a torn/truncated trailing CSV row from an old crash; next append repairs it
    monkeypatch.setattr(STORE.os, "replace", orig_replace)
    with C.EPISODES_CSV.open("a", encoding="utf-8") as fh:
        fh.write("ep_9999,1700000000,2023-11-14")  # truncated, no newline
    STORE.append_csv(_episode("ep_0004"), {"model": "test-model"})
    with C.EPISODES_CSV.open("r", encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert [r["episode_id"] for r in rows] == ["ep_0003", "ep_0004"]
    assert all(len(r) == len(STORE.CSV_FIELDS) for r in rows)
