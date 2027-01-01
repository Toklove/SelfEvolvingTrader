"""Pluggable trading methodology packs (Strategy Packs).

Built-in default pack:
- `al-brooks-pa`: maps directly to `knowledge/seed_en/` (en) and `knowledge/seed/` (zh).

Community / extended packs live under `knowledge/packs/<pack_id>/`:
  pack.json          # metadata: id, name, name_zh, description, description_zh, version,
                     # author, tags + methodology fields:
                     #   system_role:     {"en": "...", "zh": "..."}
                     #   regime_labels:   {"en": {...}, "zh": {...}}
                     #   entry_checklist: {"en": [...], "zh": [...]}
                     #   rule_hints:      {"preferred_rr": 1.5, "min_rr": 1.5,
                     #                     "min_tp1_atr": 2.0, "max_stop_atr": 2.5, ...}
  en/                # English seed guides (*.txt / *.md, loaded in sorted order)
  zh/                # Chinese seed guides (*.txt / *.md, loaded in sorted order)
"""
from __future__ import annotations

from dataclasses import dataclass, field
import functools
import json
import math
from pathlib import Path
from typing import Any

from . import config as C

PACKS_DIR = C.ROOT / "knowledge" / "packs"
DEFAULT_PACK_ID = "al-brooks-pa"

_BUILTIN_SYSTEM_ROLE = {
    "en": "an Al Brooks Price Action trading analyst",
    "zh": "价格行为交易分析师",
}
_BUILTIN_REGIME_LABELS = {
    "en": {
        "trend_up": "Bull Spike / Bull Channel",
        "trend_down": "Bear Spike / Bear Channel",
        "range": "Trading Range",
        "climax": "Climax / Exhaustion",
        "breakout": "Breakout / Measured Move",
    },
    "zh": {
        "trend_up": "极速上涨 / 上涨通道",
        "trend_down": "极速下跌 / 下跌通道",
        "range": "震荡区间",
        "climax": "高潮 / 衰竭",
        "breakout": "突破 / 测量移动",
    },
}
_BUILTIN_ENTRY_CHECKLIST = {
    "en": [
        "Read H1 for the dominant cycle and direction before evaluating M15 entries.",
        "In trends, prefer stop entries beyond signal bars or EMA20 pullbacks; in ranges fade only well-defended edges.",
        "Place stops beyond the structural swing; place TP1 at the next structural target (at least minimum ATR) and TP2 at a measured move.",
    ],
    "zh": [
        "先看 H1 确定主导周期与方向，再评估 M15 入场。",
        "趋势中优先在信号棒突破或 EMA20 回调处用突破单；震荡区间只在防守有效的边界挂限价单。",
        "止损放在结构摆动之外；TP1 放到下一个结构目标（至少满足最小 ATR），TP2 放到测量移动目标。",
    ],
}
_BUILTIN_RULE_HINTS = {
    "preferred_rr": 1.5,
    "style_notes_en": "",
    "style_notes_zh": "",
}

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
    "system_role": dict(_BUILTIN_SYSTEM_ROLE),
    "regime_labels": {lang: dict(vals) for lang, vals in _BUILTIN_REGIME_LABELS.items()},
    "entry_checklist": {lang: list(vals) for lang, vals in _BUILTIN_ENTRY_CHECKLIST.items()},
    "rule_hints": dict(_BUILTIN_RULE_HINTS),
}

_CYCLE_FILE_KEYS = {
    "极速上涨": "bull_spike",
    "极速下跌": "bear_spike",
    "上涨通道": "bull_channel",
    "下跌通道": "bear_channel",
    "震荡区间": "trading_range",
}

_LANGS = ("en", "zh")
_REGIME_KEYS = ("trend_up", "trend_down", "range", "climax", "breakout")


def _norm_lang_map(raw: Any) -> dict[str, str]:
    """Normalize {'en': '...', 'zh': '...'} role strings with graceful fallback."""
    out = {"en": "", "zh": ""}
    if isinstance(raw, dict):
        for key in _LANGS:
            val = raw.get(key)
            if val is None and key == "zh":
                val = raw.get("cn")
            if isinstance(val, str) and val.strip():
                out[key] = val.strip()
    elif isinstance(raw, str) and raw.strip():
        out["en"] = raw.strip()
        out["zh"] = raw.strip()
    if not out["en"] and out["zh"]:
        out["en"] = out["zh"]
    if not out["zh"] and out["en"]:
        out["zh"] = out["en"]
    return out


def _norm_regime_labels(raw: Any) -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {"en": {}, "zh": {}}
    if not isinstance(raw, dict):
        return out
    for lang in _LANGS:
        vals = raw.get(lang)
        if not isinstance(vals, dict):
            continue
        for key, val in vals.items():
            if val is None:
                continue
            raw_key = str(key).strip()
            if raw_key.lower() in _REGIME_KEYS:
                norm_key = raw_key.lower()
            else:
                canon = C.normalize_cycle(raw_key)
                norm_key = canon or raw_key.lower()
            out[lang][norm_key] = str(val).strip()
    # Fill missing language with the other language so custom packs never render blank
    for lang, other in (("en", "zh"), ("zh", "en")):
        for key, val in out[other].items():
            out[lang].setdefault(key, val)
    return out


def _norm_checklist(raw: Any) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {"en": [], "zh": []}
    if isinstance(raw, list):
        items = [str(x).strip() for x in raw if str(x).strip()]
        out["en"] = list(items)
        out["zh"] = list(items)
        return out
    if isinstance(raw, dict):
        for lang in _LANGS:
            vals = raw.get(lang)
            if vals is None and lang == "zh":
                vals = raw.get("cn")
            if isinstance(vals, str):
                vals = [vals]
            if isinstance(vals, list):
                out[lang] = [str(x).strip() for x in vals if str(x).strip()]
    for lang, other in (("en", "zh"), ("zh", "en")):
        if not out[lang] and out[other]:
            out[lang] = list(out[other])
    return out


# Optional numeric runtime rule overrides: (min_bound, max_bound). Values outside
# these safety bounds (or non-finite / wrong type) are dropped to None (fallback).
RULE_HINT_BOUNDS: dict[str, tuple[float, float]] = {
    "preferred_rr": (0.1, 10.0),
    "min_rr": (0.5, 3.0),
    "min_tp1_atr": (0.25, 10.0),
    "max_stop_atr": (0.25, 10.0),
}


def _bounded_number(val: Any, lo: float, hi: float) -> float | None:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num) or num < lo or num > hi:
        return None
    return num


def _norm_rule_hints(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raw = {}
    out: dict[str, Any] = {}
    for key, val in raw.items():
        if isinstance(val, str):
            out[str(key)] = val
        elif isinstance(val, (int, float, bool)) and not isinstance(val, bool) and val == val:
            out[str(key)] = val
        elif isinstance(val, bool):
            out[str(key)] = val
        elif isinstance(val, list):
            out[str(key)] = [x for x in val if isinstance(x, (str, int, float, bool))]
    for key, (lo, hi) in RULE_HINT_BOUNDS.items():
        out[key] = _bounded_number(raw.get(key), lo, hi)
    out.setdefault("style_notes_en", "")
    out.setdefault("style_notes_zh", "")
    return out


def _normalize_methodology(raw: dict[str, Any]) -> dict[str, Any]:
    return {
        "system_role": _norm_lang_map(raw.get("system_role")),
        "regime_labels": _norm_regime_labels(raw.get("regime_labels")),
        "entry_checklist": _norm_checklist(raw.get("entry_checklist")),
        "rule_hints": _norm_rule_hints(raw.get("rule_hints")),
    }


@dataclass
class StrategyPack:
    """Typed view over a strategy pack including methodology-native prompt fields."""

    id: str
    name: str
    name_zh: str
    version: str = "1.0.0"
    author: str = "community"
    description: str = ""
    description_zh: str = ""
    tags: list[str] = field(default_factory=list)
    builtin: bool = False
    path: str = ""
    system_role: dict[str, str] = field(default_factory=lambda: {"en": "", "zh": ""})
    regime_labels: dict[str, dict[str, str]] = field(default_factory=lambda: {"en": {}, "zh": {}})
    entry_checklist: dict[str, list[str]] = field(default_factory=lambda: {"en": [], "zh": []})
    rule_hints: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "StrategyPack":
        meth = _normalize_methodology(data)
        return cls(
            id=str(data.get("id") or ""),
            name=str(data.get("name") or data.get("id") or ""),
            name_zh=str(data.get("name_zh") or data.get("name") or data.get("id") or ""),
            version=str(data.get("version") or "1.0.0"),
            author=str(data.get("author") or ("Self-Evolving Trader" if data.get("builtin") else "community")),
            description=str(data.get("description") or ""),
            description_zh=str(data.get("description_zh") or data.get("description") or ""),
            tags=list(data.get("tags") or []),
            builtin=bool(data.get("builtin")),
            path=str(data.get("path") or ""),
            system_role=meth["system_role"],
            regime_labels=meth["regime_labels"],
            entry_checklist=meth["entry_checklist"],
            rule_hints=meth["rule_hints"],
        )

    def role(self, lang: str = "en") -> str:
        eff = C.get_prompt_lang(lang)
        return self.system_role.get(eff) or self.system_role.get("en") or self.system_role.get("zh") or "a trading analyst"

    def regime_map(self, lang: str = "en") -> dict[str, str]:
        eff = C.get_prompt_lang(lang)
        return dict(self.regime_labels.get(eff) or {})

    def regime_label(self, cycle: str, lang: str = "en") -> str:
        """Return methodology framing label for a canonical cycle (or abstract regime key)."""
        eff = C.get_prompt_lang(lang)
        mapping = self.regime_labels.get(eff) or self.regime_labels.get("en") or {}
        canon = C.normalize_cycle(cycle)
        if canon and canon in mapping:
            return mapping[canon]
        raw_key = str(cycle or "").strip()
        if raw_key in mapping:
            return mapping[raw_key]
        if raw_key.lower() in mapping:
            return mapping[raw_key.lower()]
        if canon in ("极速上涨", "上涨通道"):
            return mapping.get("trend_up") or mapping.get("breakout") or C.cycle_label(canon, eff)
        if canon in ("极速下跌", "下跌通道"):
            return mapping.get("trend_down") or mapping.get("breakout") or C.cycle_label(canon, eff)
        if canon == "震荡区间":
            return mapping.get("range") or C.cycle_label(canon, eff)
        return ""

    def checklist(self, lang: str = "en") -> list[str]:
        eff = C.get_prompt_lang(lang)
        items = self.entry_checklist.get(eff) or self.entry_checklist.get("en") or []
        return [str(x) for x in items if str(x).strip()]

    def style_notes(self, lang: str = "en") -> str:
        eff = C.get_prompt_lang(lang)
        key = "style_notes_en" if eff == "en" else "style_notes_zh"
        return str(self.rule_hints.get(key) or "").strip()

    def preferred_rr(self) -> float | None:
        val = self.rule_hint("preferred_rr")
        try:
            return float(val) if val is not None else None
        except (TypeError, ValueError):
            return None

    def rule_hint(self, key: str, default: Any = None) -> Any:
        """Return a validated numeric rule override (or default when omitted/invalid)."""
        bounds = RULE_HINT_BOUNDS.get(key)
        raw = self.rule_hints.get(key)
        if bounds is not None:
            val = _bounded_number(raw, *bounds)
            return val if val is not None else default
        if isinstance(raw, float) and not math.isfinite(raw):
            return default
        return default if raw is None else raw

    def to_dict(self) -> dict[str, Any]:
        out = {
            "id": self.id,
            "name": self.name,
            "name_zh": self.name_zh,
            "version": self.version,
            "author": self.author,
            "description": self.description,
            "description_zh": self.description_zh,
            "tags": list(self.tags),
            "builtin": self.builtin,
            "system_role": dict(self.system_role),
            "regime_labels": {k: dict(v) for k, v in self.regime_labels.items()},
            "entry_checklist": {k: list(v) for k, v in self.entry_checklist.items()},
            "rule_hints": dict(self.rule_hints),
        }
        if self.path:
            out["path"] = self.path
        return out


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
        meth = _normalize_methodology(raw)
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
            "system_role": meth["system_role"],
            "regime_labels": meth["regime_labels"],
            "entry_checklist": meth["entry_checklist"],
            "rule_hints": meth["rule_hints"],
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


def load_strategy_pack(pack_id: str, packs_dir: Path | None = None) -> StrategyPack | None:
    """Load a pack as a typed StrategyPack (methodology fields default safely)."""
    data = get_pack(pack_id, packs_dir)
    if data is None:
        return None
    return StrategyPack.from_dict(data)


def load_pack(pack_id: str, packs_dir: Path | None = None) -> StrategyPack | None:
    return load_strategy_pack(pack_id, packs_dir)


def get_strategy_pack(pack_id: str, packs_dir: Path | None = None) -> StrategyPack | None:
    return load_strategy_pack(pack_id, packs_dir)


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
