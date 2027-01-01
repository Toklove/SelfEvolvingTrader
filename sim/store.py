"""完整记录落盘：每局一个 JSON + episodes.csv 追加一行汇总。

JSON 存尽可能完整的一局（每步决策、理由、状态、区间、结果），方便复盘找问题。
CSV 只存一行汇总，方便批量统计。
两者都是纯文本，容易搬迁。
"""
from __future__ import annotations
import csv
import dataclasses
import datetime as dt
import io
import json
import os
import sqlite3
import threading
from pathlib import Path
from . import config as C
from . import sqlite_store as SQ
from .engine import Episode

_csv_lock = threading.Lock()


def _sqlite_enabled() -> bool:
    return getattr(C, "EPISODE_STORAGE", "sqlite").strip().lower() == "sqlite"


def _db_path(episodes_dir: Path | None = None) -> Path:
    return (episodes_dir or C.EPISODES_DIR) / "episodes.db"


def _sync_sqlite_json(episode_id: str) -> None:
    """Best-effort sync of an already-written episode JSON into SQLite."""
    if not _sqlite_enabled():
        return
    path = C.EPISODES_DIR / f"{episode_id}.json"
    if not path.is_file():
        return
    try:
        SQ.upsert_episode(_db_path(), json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, sqlite3.Error):
        pass


def _atomic_write_text(path: Path, content: str, *, encoding: str = "utf-8") -> None:
    """Sibling temp file + flush + fsync + os.replace：崩溃时不留下半截文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with tmp.open("w", encoding=encoding, newline="") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def _repair_csv_text(text: str) -> str:
    """丢弃历史上可能残留的半截尾行，保证后续追加从完整行开始。"""
    if not text:
        return ""
    if not text.endswith(("\n", "\r")):
        lines = text.splitlines(keepends=True)
        # 最后一行没有换行符，视为上次崩溃留下的截断行，丢弃
        text = "".join(lines[:-1])
    if not text:
        return ""
    # 校验最后一条完整记录的列数；异常则丢弃该行
    lines = text.splitlines(keepends=True)
    if lines:
        try:
            last_rows = list(csv.reader([lines[-1]]))
        except csv.Error:
            last_rows = []
        if not last_rows or len(last_rows[0]) != len(CSV_FIELDS):
            text = "".join(lines[:-1])
    return text


def ensure_dirs():
    C.EPISODES_DIR.mkdir(parents=True, exist_ok=True)
    C.CARDS_DIR.mkdir(parents=True, exist_ok=True)


def _episode_to_dict(ep: Episode) -> dict:
    d = dataclasses.asdict(ep)
    # real_time_start 转一个只给人看的可读时间（UTC），不参与模型输入
    try:
        d["real_time_readable"] = dt.datetime.fromtimestamp(
            ep.real_time_start, tz=dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    except Exception:
        d["real_time_readable"] = ""
    return d


def save_episode(ep: Episode, extra_meta: dict | None = None) -> Path:
    """写 episodes/ep_XXXX.json（原子写入），返回路径。"""
    ensure_dirs()
    d = _episode_to_dict(ep)
    if extra_meta:
        d["meta"] = extra_meta
    path = C.EPISODES_DIR / f"{ep.episode_id}.json"
    _atomic_write_text(path, json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
    if _sqlite_enabled():
        try:
            SQ.upsert_episode(_db_path(), d)
        except (OSError, sqlite3.Error):
            pass
    append_csv(ep, extra_meta)
    return path


CSV_FIELDS = ["episode_id", "real_time_start", "real_time_readable",
              "cycle", "upper", "lower", "atr", "outcome", "result_R",
              "n_steps", "n_orders", "n_fills", "model", "prompt_tokens",
              "completion_tokens", "calls"]


def append_csv(ep: Episode, extra_meta: dict | None = None):
    extra_meta = extra_meta or {}
    row = {
        "episode_id": ep.episode_id,
        "real_time_start": ep.real_time_start,
        "real_time_readable": dt.datetime.fromtimestamp(
            ep.real_time_start, tz=dt.timezone.utc).strftime("%Y-%m-%d %H:%M") if ep.real_time_start else "",
        "cycle": ep.cycle,
        "upper": round(ep.upper, 3),
        "lower": round(ep.lower, 3),
        "atr": round(ep.atr, 3),
        "outcome": ep.outcome,
        "result_R": "" if ep.result_R is None else round(ep.result_R, 4),
        "n_steps": len(ep.steps),
        "n_orders": sum(1 for s in ep.steps if "decision" in s and s["decision"]["action"] in ("place_stop", "place_limit")),
        "n_fills": sum(1 for s in ep.steps if "decision" in s and s["decision"]["action"] == "filled"),
        "model": extra_meta.get("model", ""),
        "prompt_tokens": extra_meta.get("prompt_tokens", ""),
        "completion_tokens": extra_meta.get("completion_tokens", ""),
        "calls": extra_meta.get("calls", ""),
    }
    with _csv_lock:
        existing = ""
        if C.EPISODES_CSV.exists():
            existing = _repair_csv_text(C.EPISODES_CSV.read_text(encoding="utf-8-sig"))
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=CSV_FIELDS, lineterminator="\n")
        if not existing:
            w.writeheader()
        elif not existing.endswith("\n"):
            existing += "\n"
        w.writerow(row)
        _atomic_write_text(C.EPISODES_CSV, existing + buf.getvalue(), encoding="utf-8-sig")
    _sync_sqlite_json(ep.episode_id)


def load_episode(episode_id: str) -> dict:
    path = C.EPISODES_DIR / f"{episode_id}.json"
    if path.is_file():
        return json.loads(path.read_text(encoding="utf-8"))
    if _sqlite_enabled():
        ep = SQ.get_episode(_db_path(), episode_id)
        if ep is not None:
            return ep
    raise FileNotFoundError(path)


def load_episodes_index(
    episodes_dir: Path | None = None,
    *,
    symbol: str | None = None,
    regime: str | None = None,
    strategy_pack: str | None = None,
    is_train: bool | None = None,
    limit: int | None = None,
) -> list[dict]:
    """Filtered episode load: SQLite index when enabled, JSON files as fallback."""
    folder = Path(episodes_dir or C.EPISODES_DIR)
    if _sqlite_enabled():
        db_path = _db_path(folder)
        try:
            SQ.migrate_json_dir(db_path, folder)
            return SQ.list_episodes(
                db_path, symbol=symbol, regime=regime, strategy_pack=strategy_pack,
                is_train=is_train, limit=limit,
            )
        except (OSError, sqlite3.Error):
            pass
    out = []
    for path in sorted(folder.glob("ep_*.json")) if folder.is_dir() else []:
        try:
            ep = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        row = SQ._extract_row(ep)
        if symbol is not None and row["symbol"] != str(symbol): continue
        if regime is not None and row["regime"] != str(regime): continue
        if strategy_pack is not None and row["strategy_pack"] != str(strategy_pack): continue
        if is_train is not None and row["is_train"] != (1 if is_train else 0): continue
        out.append(ep)
        if limit is not None and len(out) >= limit: break
    return out


def next_episode_id() -> str:
    """扫 episodes 目录，给出下一个连号 ep_XXXX。"""
    ensure_dirs()
    nums = []
    for p in C.EPISODES_DIR.glob("ep_*.json"):
        try:
            nums.append(int(p.stem.split("_")[1]))
        except (IndexError, ValueError):
            pass
    db_path = _db_path()
    if _sqlite_enabled() and db_path.is_file():
        for ep in SQ.list_episodes(db_path):
            eid = str(ep.get("episode_id", ""))
            if eid.startswith("ep_"):
                try:
                    nums.append(int(eid.split("_")[1]))
                except (IndexError, ValueError):
                    pass
    nxt = (max(nums) + 1) if nums else 1
    return f"ep_{nxt:04d}"
