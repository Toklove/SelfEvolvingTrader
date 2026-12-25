"""Pluggable trading methodology packs (Strategy Packs).

Built-in default pack:
- `al-brooks-pa`: maps directly to `knowledge/seed_en/` (en) and `knowledge/seed/` (zh).

Community / extended packs live under `knowledge/packs/<pack_id>/`:
  pack.json          # metadata: id, name, name_zh, description, description_zh, version, author, tags
  en/                # English seed guides (*.txt / *.md, loaded in sorted order)
  zh/                # Chinese seed guides (*.txt / *.md, loaded in sorted order)
"""
from __future__ import annotations

import functools
import json
from pathlib import Path
from typing import Any

from . import config as C

PACKS_DIR = C.ROOT / "knowledge" / "packs"
DEFAULT_PACK_ID = "al-brooks-pa"

BUILTIN_PACK_META: dict[str, Any] = {
    "id": DEFAULT_PACK_ID,
    "name": "Al Brooks Price Action",
    "name_zh": "Al Brooks 价格行为学",
    "version": "1.0.0",
    "author": "Self-Evolving Trader",
    "description": "Bar-by-bar Price Action, five market cycles, EMA20 pullbacks, Measured Moves, and Trader's Equation.",
    "description_zh": "Al Brooks 逐根 K 线价格行为、五大市场周期、EMA20 回调、测量移动与交易者方程。",
    "tags": ["price-action", "al-brooks", "ema20", "market-cycles"],
    "builtin": True,
}

_CYCLE_FILE_KEYS = {
    "极速上涨": "bull_spike",
    "极速下跌": "bear_spike",
    "上涨通道": "bull_channel",
    "下跌通道": "bear_channel",
    "震荡区间": "trading_range",
}


def list_packs(packs_dir: Path | None = None) -> list[dict[str, Any]]:
    """Discover the built-in Al Brooks pack plus all valid packs under `knowledge/packs/`."""
    base = packs_dir or PACKS_DIR
    packs: list[dict[str, Any]] = [dict(BUILTIN_PACK_META)]
    if not base.is_dir():
        return packs
    for child in sorted(base.iterdir()):
        if not child.is_dir() or child.name.startswith((".", "_")):
            continue
        meta_path = child / "pack.json"
        if not meta_path.is_file():
            continue
        try:
            raw = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        pid = str(raw.get("id") or child.name).strip()
        if not pid or pid == DEFAULT_PACK_ID:
            continue
        packs.append({
            "id": pid,
            "name": str(raw.get("name") or pid),
            "name_zh": str(raw.get("name_zh") or raw.get("name") or pid),
            "version": str(raw.get("version") or "1.0.0"),
            "author": str(raw.get("author") or "community"),
            "description": str(raw.get("description") or ""),
            "description_zh": str(raw.get("description_zh") or raw.get("description") or ""),
            "tags": list(raw.get("tags") or []),
            "builtin": False,
            "path": str(child),
        })
    return packs


def pack_ids(packs_dir: Path | None = None) -> list[str]:
    return [p["id"] for p in list_packs(packs_dir)]


def get_pack(pack_id: str, packs_dir: Path | None = None) -> dict[str, Any] | None:
    pid = (pack_id or "").strip().lower()
    for p in list_packs(packs_dir):
        if p["id"].lower() == pid:
            return p
    return None


def _read_dir_guides(folder: Path, *, focused_cycle: str | None = None) -> str:
    if not folder.is_dir():
        return ""
    files = sorted(
        p for p in folder.iterdir()
        if p.is_file() and p.suffix.lower() in (".txt", ".md") and not p.name.startswith(".")
    )
    if not files:
        return ""

    cycle_key = _CYCLE_FILE_KEYS.get(focused_cycle or "")
    parts: list[str] = []
    for f in files:
        lname = f.name.lower()
        if focused_cycle and lname.startswith("cycle_"):
            if cycle_key and cycle_key not in lname:
                continue
        txt = f.read_text(encoding="utf-8").strip()
        if txt:
            parts.append(f"===== {f.name} =====\n{txt}")
    return "\n\n".join(parts)


@functools.lru_cache(maxsize=64)
def load_custom_pack_seed(pack_id: str, lang: str = "en", focused_cycle: str | None = None) -> str:
    """Load seed text for a non-builtin pack under `knowledge/packs/<pack_id>/`."""
    meta = get_pack(pack_id)
    if not meta or meta.get("builtin"):
        return ""
    root = Path(meta["path"])
    # Prefer requested language directory, fall back to the other language or root files.
    order = [root / lang, root / ("zh" if lang == "en" else "en"), root]
    for folder in order:
        txt = _read_dir_guides(folder, focused_cycle=focused_cycle)
        if txt:
            header = f"[Strategy Pack: {meta['name']} ({meta['id']} v{meta['version']})]"
            return f"{header}\n\n{txt}"
    return ""


def clear_pack_cache() -> None:
    load_custom_pack_seed.cache_clear()
