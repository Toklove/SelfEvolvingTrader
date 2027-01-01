"""Single-writer WAL SQLite episode store (stdlib only, flat schema)."""
from __future__ import annotations
import json, math, sqlite3, threading, time
from contextlib import closing
from pathlib import Path

_WRITE_LOCK = threading.RLock()
_COLS = ("episode_id", "symbol", "timeframe", "strategy_pack", "regime", "ts_start", "ts_end",
         "is_train", "net_R", "gross_R", "cost_R", "trades", "ambiguous_bars", "created_at", "payload_json")
_SCHEMA = """
CREATE TABLE IF NOT EXISTS episodes (
    episode_id TEXT PRIMARY KEY, symbol TEXT NOT NULL DEFAULT '', timeframe TEXT NOT NULL DEFAULT '',
    strategy_pack TEXT NOT NULL DEFAULT '', regime TEXT NOT NULL DEFAULT '',
    ts_start INTEGER, ts_end INTEGER, is_train INTEGER, net_R REAL, gross_R REAL, cost_R REAL,
    trades INTEGER NOT NULL DEFAULT 0, ambiguous_bars INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL, payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_episodes_symbol_ts ON episodes(symbol, ts_start);
CREATE INDEX IF NOT EXISTS idx_episodes_regime_train ON episodes(regime, is_train);
CREATE INDEX IF NOT EXISTS idx_episodes_pack ON episodes(strategy_pack);
"""
_UPSERT = (f"INSERT INTO episodes ({', '.join(_COLS)}) VALUES ({', '.join('?' for _ in _COLS)}) "
           "ON CONFLICT(episode_id) DO UPDATE SET "
           + ", ".join(f"{c}=excluded.{c}" for c in _COLS if c not in ("episode_id", "created_at"))
           + ", created_at=episodes.created_at")


def _db_path(db_path) -> Path:
    p = Path(db_path)
    return p / "episodes.db" if (p.is_dir() or not p.suffix) else p


def _connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def _prepare(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(_SCHEMA)


def init_db(db_path):
    """Create table/indexes and enable WAL; returns the resolved db path."""
    path = _db_path(db_path)
    with _WRITE_LOCK, closing(_connect(path)) as conn:
        _prepare(conn); conn.commit()
    return path


def _truthy(value) -> bool:
    return (value.strip().lower() in ("1", "true", "yes", "on", "train")
            if isinstance(value, str) else bool(value))


def _int(value, default=None):
    if value is None: return default
    if isinstance(value, bool): return int(value)
    try: return int(float(value))
    except (TypeError, ValueError): return default


def _float(value):
    if value is None: return None
    try: val = float(value)
    except (TypeError, ValueError): return None
    return val if math.isfinite(val) else None


def _get(ep: dict, meta: dict, *keys, default=None):
    for source in (ep, meta):
        for key in keys:
            if source.get(key) is not None: return source[key]
    return default


def _extract_row(ep: dict) -> dict:
    meta = ep.get("meta") if isinstance(ep.get("meta"), dict) else {}
    steps = ep.get("steps") if isinstance(ep.get("steps"), list) else []
    ts_start = _int(_get(ep, meta, "ts_start", "real_time_start", "start_ts"), 0)
    raw_train = _get(ep, meta, "is_train")
    if raw_train is None:
        raw_train = {"train": 1, "test": 0}.get(str(_get(ep, meta, "split", default="") or "").strip().lower())
    net_r = ep.get("net_R") if ep.get("net_R") is not None else ep.get("result_R")
    trades = _get(ep, meta, "trades")
    if trades is None:
        trades = sum(1 for s in steps if isinstance(s, dict) and (s.get("decision") or {}).get("action") == "filled")
    ambiguous = _get(ep, meta, "ambiguous_bars", "ambiguous_bar_count")
    if ambiguous is None:
        ambiguous = sum(1 for s in steps if isinstance(s, dict)
                        and (((s.get("extra") or {}).get("ambiguous_bar")) or ((s.get("extra") or {}).get("sl_first_tie"))))
    return {
        "episode_id": str(ep.get("episode_id") or ep.get("id") or ""),
        "symbol": str(_get(ep, meta, "symbol", default="") or "").strip(),
        "timeframe": str(_get(ep, meta, "timeframe", "interval", default="") or "").strip(),
        "strategy_pack": str(_get(ep, meta, "strategy_pack", "pack", "pack_id", default="") or "").strip(),
        "regime": str(_get(ep, meta, "regime", "cycle", default="") or "").strip(),
        "ts_start": ts_start, "ts_end": _int(_get(ep, meta, "ts_end"), ts_start),
        "is_train": None if raw_train is None else (1 if _truthy(raw_train) else 0),
        "net_R": _float(net_r), "gross_R": _float(_get(ep, meta, "gross_R")),
        "cost_R": _float(_get(ep, meta, "cost_R")), "trades": _int(trades, 0),
        "ambiguous_bars": _int(ambiguous, 0),
        "created_at": str(_get(ep, meta, "created_at") or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())),
        "payload_json": json.dumps(ep, ensure_ascii=False, separators=(",", ":")),
    }


def upsert_episode(db_path, episode_dict):
    """Insert or update one episode under the process-wide write lock."""
    row = _extract_row(episode_dict)
    if not row["episode_id"]: raise ValueError("episode_dict requires episode_id")
    path = _db_path(db_path)
    with _WRITE_LOCK, closing(_connect(path)) as conn:
        _prepare(conn)
        conn.execute(_UPSERT, tuple(row[c] for c in _COLS))
        conn.commit()
    return row["episode_id"]


def _decode(row: sqlite3.Row) -> dict:
    try:
        data = json.loads(row["payload_json"])
        if isinstance(data, dict): return data
    except (TypeError, ValueError):
        pass
    return {k: row[k] for k in row.keys() if k != "payload_json"}


def get_episode(db_path, episode_id):
    path = _db_path(db_path)
    if not path.is_file(): return None
    try:
        with closing(_connect(path)) as conn:
            row = conn.execute("SELECT * FROM episodes WHERE episode_id = ?", (str(episode_id),)).fetchone()
    except sqlite3.Error:
        return None
    return _decode(row) if row is not None else None


def _where(symbol=None, regime=None, strategy_pack=None, is_train=None):
    clauses, params = [], []
    for col, val in (("symbol", symbol), ("regime", regime), ("strategy_pack", strategy_pack)):
        if val is not None:
            clauses.append(f"{col} = ?"); params.append(str(val))
    if is_train is not None:
        clauses.append("is_train = ?"); params.append(1 if _truthy(is_train) else 0)
    return (" WHERE " + " AND ".join(clauses) if clauses else ""), params


def list_episodes(db_path, *, symbol=None, regime=None, strategy_pack=None, is_train=None, limit=None):
    """Return decoded episode payloads matching optional indexed filters."""
    path = _db_path(db_path)
    if not path.is_file(): return []
    where, params = _where(symbol, regime, strategy_pack, is_train)
    sql = f"SELECT * FROM episodes{where} ORDER BY COALESCE(ts_start, 0), episode_id"
    if limit is not None: sql += " LIMIT ?"; params.append(max(0, int(limit)))
    try:
        with closing(_connect(path)) as conn:
            rows = conn.execute(sql, params).fetchall()
    except sqlite3.Error:
        return []
    return [_decode(row) for row in rows]


def query_summary(db_path, *, symbol=None, regime=None, strategy_pack=None, is_train=None):
    """SQL aggregate summary for filtered episodes."""
    empty = {"total": 0, "total_episodes": 0, "episodes": 0, "traded": 0, "traded_count": 0, "wins": 0,
             "losses": 0, "win_rate": 0.0, "mean_R": 0.0, "mean_net_R": 0.0, "total_R": 0.0,
             "total_net_R": 0.0, "total_gross_R": 0.0, "total_cost_R": 0.0}
    path = _db_path(db_path)
    if not path.is_file(): return empty
    where, params = _where(symbol, regime, strategy_pack, is_train)
    sql = ("SELECT COUNT(*) total, COUNT(net_R) traded, "
           "COALESCE(SUM(CASE WHEN net_R > 0 THEN 1 ELSE 0 END), 0) wins, "
           "COALESCE(SUM(CASE WHEN net_R < 0 THEN 1 ELSE 0 END), 0) losses, "
           "COALESCE(AVG(net_R), 0) mean_R, COALESCE(SUM(net_R), 0) total_R, "
           "COALESCE(SUM(COALESCE(gross_R, net_R)), 0) total_gross_R, "
           f"COALESCE(SUM(COALESCE(cost_R, 0)), 0) total_cost_R FROM episodes{where}")
    try:
        with closing(_connect(path)) as conn:
            row = conn.execute(sql, params).fetchone()
    except sqlite3.Error:
        return empty
    total, traded = int(row["total"] or 0), int(row["traded"] or 0)
    wins, losses = int(row["wins"] or 0), int(row["losses"] or 0)
    mean_r, total_r = round(float(row["mean_R"] or 0), 4), round(float(row["total_R"] or 0), 4)
    return {"total": total, "total_episodes": total, "episodes": total, "traded": traded,
            "traded_count": traded, "wins": wins, "losses": losses,
            "win_rate": round(wins / traded, 4) if traded else 0.0, "mean_R": mean_r, "mean_net_R": mean_r,
            "total_R": total_r, "total_net_R": total_r,
            "total_gross_R": round(float(row["total_gross_R"] or 0), 4),
            "total_cost_R": round(float(row["total_cost_R"] or 0), 4)}


def migrate_json_dir(db_path, episodes_dir):
    """Idempotently backfill *.json episodes; corrupt files are skipped."""
    path, folder = _db_path(db_path), Path(episodes_dir)
    stats = {"imported": 0, "skipped": 0, "errors": 0, "total": 0}
    with _WRITE_LOCK, closing(_connect(path)) as conn:
        _prepare(conn)
        known = {r[0] for r in conn.execute("SELECT episode_id FROM episodes")}
        for file_path in (sorted(folder.glob("*.json")) if folder.is_dir() else []):
            if file_path.stem in known: stats["skipped"] += 1; stats["total"] += 1; continue
            try:
                episode = json.loads(file_path.read_text(encoding="utf-8-sig"))
                if not isinstance(episode, dict): raise ValueError("episode json must be an object")
            except (OSError, ValueError):
                stats["errors"] += 1; continue
            row = _extract_row(episode)
            if not row["episode_id"]:
                stats["errors"] += 1; continue
            stats["total"] += 1
            if row["episode_id"] in known: stats["skipped"] += 1; continue
            conn.execute(_UPSERT, tuple(row[c] for c in _COLS)); known.add(row["episode_id"]); stats["imported"] += 1
        conn.commit()
    return stats
