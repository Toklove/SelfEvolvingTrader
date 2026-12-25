"""Tests for offline --demo mode, sample viz replay episodes, and trader-benchmark CLI."""
from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from sim import benchmark as BM
from web import server as SRV


def test_demo_engine_http_endpoints_end_to_end():
    prev = (SRV.DEMO_MODE, SRV.demo_engine, SRV.manager, SRV.engine)
    try:
        SRV.enable_demo_mode()
        client = TestClient(SRV.app)

        st = client.get("/api/state").json()
        assert st["demo"] is True
        assert st["symbol"] == "BTCUSDT"
        assert st["position"] is not None
        assert len(st["timeline"]) >= 3

        bars = client.get("/api/bars").json()
        assert len(bars["m15"]) == 160
        assert len(bars["h1"]) == 40
        assert bars["forming"] is not None

        heat = client.get("/api/heat").json()
        assert heat["available"] is True and heat["vp"]["poc"] > 0

        mkts = client.get("/api/markets").json()
        assert mkts["active"] == "m1" and len(mkts["markets"]) == 4

        sw = client.post("/api/markets/m2/select").json()
        assert sw["ok"] is True and sw["active"] == "m2"
        assert client.get("/api/state").json()["symbol"] == "ETHUSDT"

        cfg = client.get("/api/config").json()
        assert cfg["demo"] is True and cfg["prompt_lang"] == "en"
        upd = client.post("/api/config", json={"prompt_lang": "zh", "focused_seed": False}).json()
        assert upd["ok"] is True and upd["config"]["prompt_lang"] == "zh"

        cards_res = client.get("/api/experience-cards?cycle=上涨通道").json()
        assert cards_res["readiness_pct"] > 0 and len(cards_res["cycles"]) == 5
        first_id = cards_res["cards"][0]["id"]
        tog = client.post(f"/api/experience-cards/上涨通道/{first_id}/toggle", json={"disabled": True}).json()
        assert tog["ok"] is True and tog["disabled"] is True

        ex = client.get("/api/exec/status").json()
        assert ex["config"]["mode"] == "paper"

        tr = client.get("/api/trace").json()
        assert "Al Brooks" in tr["system"]

        p1 = client.post("/api/toggle").json()
        assert p1["paused"] is True
    finally:
        SRV.DEMO_MODE, SRV.demo_engine, SRV.manager, SRV.engine = prev


def test_viz_sample_replay_episodes_are_valid():
    root = Path(__file__).resolve().parent.parent
    viz = root / "viz"
    index_file = viz / "demo_index.json"
    assert index_file.exists()
    names = json.loads(index_file.read_text(encoding="utf-8"))
    assert len(names) >= 3
    for name in names:
        ep = json.loads((viz / name).read_text(encoding="utf-8"))
        assert ep["episode_id"]
        assert ep["cycle"]
        assert len(ep["meta"]["chart"]["m15"]) >= 50
        assert len(ep["meta"]["chart"]["h1"]) >= 10
        assert len(ep["steps"]) >= 3


def test_benchmark_ablation_markdown_svg_and_cli(tmp_path):
    def _mk_ep(eid: str, net_r: float, cost_r: float = 0.04, ptok: int = 1200, ctok: int = 250):
        return {
            "episode_id": eid,
            "cycle": "上涨通道",
            "outcome": "tp1_then_tp2" if net_r > 0 else "sl",
            "net_R": net_r,
            "gross_R": round(net_r + cost_r, 4),
            "cost_R": cost_r,
            "steps": [],
            "meta": {"prompt_tokens": ptok, "completion_tokens": ctok, "calls": 4},
        }

    base_dir = tmp_path / "base"
    evol_dir = tmp_path / "evol"
    base_dir.mkdir()
    evol_dir.mkdir()

    base_rs = [1.2, -1.0, -1.0, 1.4, -1.0, 0.8]
    evol_rs = [1.6, 1.3, -1.0, 1.9, 1.1, -0.8]
    for i, r in enumerate(base_rs):
        (base_dir / f"ep_{i:02d}.json").write_text(json.dumps(_mk_ep(f"ep_{i:02d}", r)), encoding="utf-8")
    for i, r in enumerate(evol_rs):
        (evol_dir / f"ep_{i:02d}.json").write_text(json.dumps(_mk_ep(f"ep_{i:02d}", r)), encoding="utf-8")

    out_dir = tmp_path / "out"
    rc = BM.main([
        "--compare",
        f"Baseline (No Cards)={base_dir}",
        f"Evolved (With Cards)={evol_dir}",
        "--out-dir", str(out_dir),
    ])
    assert rc == 0

    md = (out_dir / "benchmark_report.md").read_text(encoding="utf-8")
    svg = (out_dir / "benchmark_equity.svg").read_text(encoding="utf-8")
    js = json.loads((out_dir / "benchmark_summary.json").read_text(encoding="utf-8"))

    assert "Baseline (No Cards)" in md
    assert "Evolved (With Cards)" in md
    assert "Δ (Evolved (With Cards) vs. Baseline (No Cards))" in md
    assert "<svg" in svg and "<polyline" in svg and "Evolved (With Cards)" in svg
    assert len(js["series"]) == 2
    assert js["series"][1]["summary"]["total_net_R"] > js["series"][0]["summary"]["total_net_R"]
