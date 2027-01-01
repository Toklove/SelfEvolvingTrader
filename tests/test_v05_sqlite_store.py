"""Tests for SelfEvolvingTrader v0.5.0 Wave 3 Track 1 — WAL SQLite episode store."""
from __future__ import annotations

import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from sim import config as C, report as REPORT, sqlite_store as SQ, store as STORE
from sim.engine import Episode


def _ep(eid: str, **overrides) -> dict:
    ep = {
        "episode_id": eid,
        "symbol": "BTCUSDT",
        "timeframe": "15m",
        "strategy_pack": "al-brooks-pa",
        "regime": "上涨通道",
        "ts_start": 1_700_000_000,
        "ts_end": 1_700_000_900,
        "is_train": True,
        "net_R": 1.0,
        "gross_R": 1.05,
        "cost_R": 0.05,
        "trades": 1,
        "ambiguous_bars": 0,
        "steps": [],
        "meta": {"model": "test"},
    }
    ep.update(overrides)
    return ep


def _episode_obj(eid: str) -> Episode:
    return Episode(
        episode_id=eid, start_index=10, real_time_start=1_700_000_000,
        cycle="震荡区间", upper=105.0, lower=95.0, atr=2.0,
        zone_plan_reason="test",
        steps=[{"bar_index": 1, "decision": {"action": "hold"}}],
        result_R=1.0, outcome="止盈", gross_R=1.02, cost_R=0.02, net_R=1.0,
    )


def test_wal_mode_schema_and_indexes(tmp_path):
    db = tmp_path / "episodes.db"
    assert SQ.init_db(db) == db
    with sqlite3.connect(db) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        cols = {row[1] for row in conn.execute("PRAGMA table_info(episodes)")}
        assert {
            "episode_id", "symbol", "timeframe", "strategy_pack", "regime",
            "ts_start", "ts_end", "is_train", "net_R", "gross_R", "cost_R",
            "trades", "ambiguous_bars", "created_at", "payload_json",
        } <= cols
        indexes = {row[1]: row[2] for row in conn.execute("PRAGMA index_list(episodes)")}
        assert any(name.startswith("idx_episodes_symbol_ts") for name in indexes)
        assert any(name.startswith("idx_episodes_regime_train") for name in indexes)
        assert any(name.startswith("idx_episodes_pack") for name in indexes)
        # Verify composite index columns via index_info
        by_cols = set()
        for name in indexes:
            cols_in_idx = tuple(r[2] for r in conn.execute(f"PRAGMA index_info('{name}')"))
            by_cols.add(cols_in_idx)
        assert ("symbol", "ts_start") in by_cols
        assert ("regime", "is_train") in by_cols
        assert ("strategy_pack",) in by_cols


def test_upsert_idempotency_and_get(tmp_path):
    db = tmp_path / "episodes.db"
    SQ.init_db(db)
    ep = _ep("ep_0001")
    assert SQ.upsert_episode(db, ep) == "ep_0001"
    SQ.upsert_episode(db, ep)
    assert len(SQ.list_episodes(db)) == 1
    ep2 = _ep("ep_0001", net_R=2.5, regime="震荡区间")
    SQ.upsert_episode(db, ep2)
    rows = SQ.list_episodes(db)
    assert len(rows) == 1
    got = SQ.get_episode(db, "ep_0001")
    assert got["net_R"] == 2.5 and got["regime"] == "震荡区间"
    assert SQ.get_episode(db, "missing") is None
    # Meta-based fields are extracted for legacy/runner episode dicts
    legacy = {
        "episode_id": "ep_0002", "cycle": "下跌通道", "result_R": -0.5,
        "real_time_start": 1_700_001_000,
        "meta": {"symbol": "ETHUSDT", "interval": "1h", "split": "test",
                 "strategy_pack": "alb", "ambiguous_bar_count": 2},
    }
    SQ.upsert_episode(db, legacy)
    legacy_row = next(r for r in SQ.list_episodes(db) if r["episode_id"] == "ep_0002")
    assert legacy_row["result_R"] == -0.5


def test_filtered_queries_and_summary(tmp_path):
    db = tmp_path / "episodes.db"
    SQ.init_db(db)
    SQ.upsert_episode(db, _ep("ep_0001", symbol="BTCUSDT", regime="上涨通道",
                              strategy_pack="al-brooks-pa", is_train=True, ts_start=100, net_R=2.0))
    SQ.upsert_episode(db, _ep("ep_0002", symbol="BTCUSDT", regime="震荡区间",
                              strategy_pack="al-brooks-pa", is_train=False, ts_start=200, net_R=-1.0))
    SQ.upsert_episode(db, _ep("ep_0003", symbol="ETHUSDT", regime="上涨通道",
                              strategy_pack="other-pack", is_train=True, ts_start=300, net_R=0.0))
    SQ.upsert_episode(db, _ep("ep_0004", symbol="SOLUSDT", regime="下跌通道",
                              strategy_pack="al-brooks-pa", is_train=True, ts_start=400, net_R=1.5))

    assert [e["episode_id"] for e in SQ.list_episodes(db, symbol="BTCUSDT")] == ["ep_0001", "ep_0002"]
    assert [e["episode_id"] for e in SQ.list_episodes(db, regime="上涨通道")] == ["ep_0001", "ep_0003"]
    assert [e["episode_id"] for e in SQ.list_episodes(db, strategy_pack="other-pack")] == ["ep_0003"]
    assert [e["episode_id"] for e in SQ.list_episodes(db, is_train=False)] == ["ep_0002"]
    assert [e["episode_id"] for e in SQ.list_episodes(db, is_train=True, limit=2)] == ["ep_0001", "ep_0003"]
    # Chronological ordering by ts_start
    assert [e["episode_id"] for e in SQ.list_episodes(db)] == ["ep_0001", "ep_0002", "ep_0003", "ep_0004"]

    summary = SQ.query_summary(db, symbol="BTCUSDT")
    assert summary["total"] == 2 and summary["traded"] == 2
    assert summary["wins"] == 1 and summary["losses"] == 1
    assert summary["win_rate"] == 0.5
    assert summary["total_net_R"] == 1.0
    summary_all = SQ.query_summary(db)
    assert summary_all["total_episodes"] == 4
    assert summary_all["total_net_R"] == 2.5
    assert SQ.query_summary(tmp_path / "missing.db")["total"] == 0


def test_concurrent_multi_thread_writers_no_lock_or_lost_rows(tmp_path):
    db = tmp_path / "episodes.db"
    SQ.init_db(db)
    n_threads, per_thread = 8, 25
    errors: list[Exception] = []

    def writer(worker: int):
        try:
            for i in range(per_thread):
                eid = f"ep_{worker:02d}_{i:03d}"
                SQ.upsert_episode(db, _ep(eid, ts_start=1_700_000_000 + worker * 1000 + i))
                conn = sqlite3.connect(db, timeout=10)
                try:
                    conn.execute("SELECT COUNT(*) FROM episodes").fetchone()
                finally:
                    conn.close()
        except Exception as exc:  # pragma: no cover - failure path
            errors.append(exc)

    with ThreadPoolExecutor(max_workers=n_threads) as pool:
        list(pool.map(writer, range(n_threads)))

    assert errors == []
    rows = SQ.list_episodes(db)
    assert len(rows) == n_threads * per_thread
    assert {r["episode_id"] for r in rows} == {
        f"ep_{w:02d}_{i:03d}" for w in range(n_threads) for i in range(per_thread)
    }


def test_migrate_json_dir_idempotent_and_skips_corrupt(tmp_path):
    episodes_dir = tmp_path / "episodes"
    episodes_dir.mkdir()
    db = episodes_dir / "episodes.db"
    (episodes_dir / "ep_0001.json").write_text(json.dumps(_ep("ep_0001")), encoding="utf-8")
    (episodes_dir / "ep_0002.json").write_text(
        json.dumps(_ep("ep_0002", net_R=-2.0, meta={"symbol": "ETHUSDT"})), encoding="utf-8")
    (episodes_dir / "corrupt.json").write_text("{not valid json", encoding="utf-8")
    (episodes_dir / "not_object.json").write_text("[1, 2, 3]", encoding="utf-8")

    first = SQ.migrate_json_dir(db, episodes_dir)
    assert first["imported"] == 2
    assert first["errors"] == 2
    assert len(SQ.list_episodes(db)) == 2

    second = SQ.migrate_json_dir(db, episodes_dir)
    assert second["imported"] == 0
    assert second["skipped"] == 2
    assert second["errors"] == 2
    assert len(SQ.list_episodes(db)) == 2


def test_store_sqlite_integration_and_load_index(tmp_path, monkeypatch):
    monkeypatch.setattr(C, "EPISODES_DIR", tmp_path / "episodes")
    monkeypatch.setattr(C, "EPISODES_CSV", tmp_path / "episodes.csv")
    monkeypatch.setattr(C, "EPISODE_STORAGE", "sqlite")
    STORE.save_episode(_episode_obj("ep_0001"), {"model": "test-model"})
    db = tmp_path / "episodes" / "episodes.db"
    assert db.is_file()
    loaded = STORE.load_episodes_index()
    assert len(loaded) == 1 and loaded[0]["episode_id"] == "ep_0001"
    # JSON/CSV compatibility preserved
    assert (tmp_path / "episodes" / "ep_0001.json").is_file()
    assert STORE.load_episode("ep_0001")["episode_id"] == "ep_0001"
    assert STORE.next_episode_id() == "ep_0002"

    # Legacy JSON migration on first access when DB is empty/missing
    monkeypatch.setattr(C, "EPISODES_DIR", tmp_path / "legacy")
    (tmp_path / "legacy").mkdir()
    for i in range(1, 4):
        (tmp_path / "legacy" / f"ep_{i:04d}.json").write_text(
            json.dumps(_ep(f"ep_{i:04d}", symbol="ETHUSDT" if i == 3 else "BTCUSDT")),
            encoding="utf-8")
    indexed = STORE.load_episodes_index(symbol="ETHUSDT")
    assert [e["episode_id"] for e in indexed] == ["ep_0003"]
    assert (tmp_path / "legacy" / "episodes.db").is_file()
    assert len(STORE.load_episodes_index()) == 3


def test_episode_storage_files_fallback(tmp_path, monkeypatch):
    monkeypatch.setattr(C, "EPISODES_DIR", tmp_path / "episodes")
    monkeypatch.setattr(C, "EPISODES_CSV", tmp_path / "episodes.csv")
    monkeypatch.setattr(C, "EPISODE_STORAGE", "files")
    STORE.save_episode(_episode_obj("ep_0001"), {"model": "test-model"})
    assert not (tmp_path / "episodes" / "episodes.db").exists()
    # Add a second JSON directly and verify filtered file fallback works
    extra = _ep("ep_0002", symbol="ETHUSDT", regime="震荡区间", is_train=False)
    (tmp_path / "episodes" / "ep_0002.json").write_text(json.dumps(extra), encoding="utf-8")
    rows = STORE.load_episodes_index()
    assert [e["episode_id"] for e in rows] == ["ep_0001", "ep_0002"]
    eth = STORE.load_episodes_index(symbol="ETHUSDT", regime="震荡区间", is_train=False)
    assert [e["episode_id"] for e in eth] == ["ep_0002"]


def test_report_integration_sqlite_and_direct_json(tmp_path, monkeypatch):
    # Direct JSON-only directory remains compatible (no DB file)
    json_dir = tmp_path / "json_only"
    json_dir.mkdir()
    for i in range(1, 3):
        (json_dir / f"ep_{i:04d}.json").write_text(
            json.dumps(_ep(f"ep_{i:04d}", net_R=float(i), steps=[])), encoding="utf-8")
    direct = REPORT.load_episodes(json_dir)
    assert len(direct) == 2
    summary_direct = REPORT.summarize_episodes(direct, include_cards=False)
    assert summary_direct["episodes_total"] == 2

    # SQLite-backed episode directory is read through the indexed store
    monkeypatch.setattr(C, "EPISODES_DIR", tmp_path / "episodes")
    monkeypatch.setattr(C, "EPISODES_CSV", tmp_path / "episodes.csv")
    monkeypatch.setattr(C, "EPISODE_STORAGE", "sqlite")
    STORE.save_episode(_episode_obj("ep_0001"), {"model": "test-model"})
    STORE.save_episode(_episode_obj("ep_0002"), {"model": "test-model"})
    db = tmp_path / "episodes" / "episodes.db"
    assert len(SQ.list_episodes(db)) == 2
    # Delete JSON to prove report reads from SQLite when available
    for path in (tmp_path / "episodes").glob("ep_*.json"):
        path.unlink()
    loaded = REPORT.load_episodes(tmp_path / "episodes")
    assert [e["episode_id"] for e in loaded] == ["ep_0001", "ep_0002"]
    summary = REPORT.summarize_episodes(loaded, include_cards=False)
    assert summary["episodes_total"] == 2
    assert summary["total_net_R"] == 2.0


def test_new_json_after_db_populated_is_visible_to_store_and_report(tmp_path, monkeypatch):
    monkeypatch.setattr(C, "EPISODES_DIR", tmp_path / "episodes")
    monkeypatch.setattr(C, "EPISODES_CSV", tmp_path / "episodes.csv")
    monkeypatch.setattr(C, "EPISODE_STORAGE", "sqlite")
    STORE.save_episode(_episode_obj("ep_0001"), {"model": "test-model"})
    db = tmp_path / "episodes" / "episodes.db"
    assert len(SQ.list_episodes(db)) == 1
    # Drop a fresh JSON file after episodes.db already has rows.
    (tmp_path / "episodes" / "ep_9999.json").write_text(
        json.dumps(_ep("ep_9999", net_R=3.5)), encoding="utf-8")
    store_ids = [e["episode_id"] for e in STORE.load_episodes_index()]
    assert "ep_0001" in store_ids and "ep_9999" in store_ids
    report_ids = [e["episode_id"] for e in REPORT.load_episodes(tmp_path / "episodes")]
    assert "ep_0001" in report_ids and "ep_9999" in report_ids
    assert {e["episode_id"] for e in SQ.list_episodes(db)} == {"ep_0001", "ep_9999"}


def test_next_episode_id_uses_sqlite_after_json_deleted(tmp_path, monkeypatch):
    monkeypatch.setattr(C, "EPISODES_DIR", tmp_path / "episodes")
    monkeypatch.setattr(C, "EPISODES_CSV", tmp_path / "episodes.csv")
    monkeypatch.setattr(C, "EPISODE_STORAGE", "sqlite")
    STORE.save_episode(_episode_obj("ep_0001"), {"model": "test-model"})
    STORE.save_episode(_episode_obj("ep_0002"), {"model": "test-model"})
    for path in (tmp_path / "episodes").glob("ep_*.json"):
        path.unlink()
    assert STORE.next_episode_id() == "ep_0003"


def test_corrupt_db_falls_back_to_json_and_save_does_not_crash(tmp_path, monkeypatch):
    episodes_dir = tmp_path / "episodes"
    episodes_dir.mkdir()
    monkeypatch.setattr(C, "EPISODES_DIR", episodes_dir)
    monkeypatch.setattr(C, "EPISODES_CSV", tmp_path / "episodes.csv")
    monkeypatch.setattr(C, "EPISODE_STORAGE", "sqlite")
    (episodes_dir / "ep_0001.json").write_text(json.dumps(_ep("ep_0001")), encoding="utf-8")
    (episodes_dir / "episodes.db").write_bytes(b"not a sqlite database, corrupted bytes")
    indexed = STORE.load_episodes_index()
    assert [e["episode_id"] for e in indexed] == ["ep_0001"]
    loaded = REPORT.load_episodes(episodes_dir)
    assert [e["episode_id"] for e in loaded] == ["ep_0001"]
    # Saving with a corrupt DB still writes JSON + CSV without raising.
    out_path = STORE.save_episode(_episode_obj("ep_0002"), {"model": "test-model"})
    assert out_path.is_file()
    assert (tmp_path / "episodes.csv").is_file()
    assert STORE.next_episode_id() == "ep_0003"
