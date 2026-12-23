"""设置页经验卡浏览、筛选与充能进度统计：支持按正负向、状态、品种与关键词筛选。"""
from __future__ import annotations

from math import isfinite

from sim import cards, config as C

PAGE_SIZE = 8


def _result_r(card: dict) -> float | None:
    result = card.get("result")
    if not isinstance(result, dict):
        return None
    value = cards.selection_score(card)
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value) else None


def _text(value, limit=4000) -> str:
    return value[:limit] if isinstance(value, str) else ""


def _polarity_of(card: dict) -> str:
    r = _result_r(card)
    if r is not None and r > C.CARD_WIN_R:
        return "win"
    if r is not None and r < C.CARD_LOSS_R:
        return "loss"
    return "neutral"


def _preview(card: dict) -> dict:
    decision = card.get("decision")
    result = card.get("result")
    return {
        "id": _text(card.get("card_id"), 160),
        "symbol": _text(card.get("symbol"), 64),
        "disabled": bool(card.get("disabled", False)),
        "polarity": _polarity_of(card),
        "action": _text(decision.get("action"), 40) if isinstance(decision, dict) else "",
        "side": _text(decision.get("side"), 12) if isinstance(decision, dict) else "",
        "outcome": _text(result.get("outcome"), 100) if isinstance(result, dict) else "",
        "r": result.get('R') if isinstance(result, dict) else None,
        "credit_R": cards.action_credit(card),
        "reaction": card.get('reaction'),
        **{key: _text(card.get(key)) for key in ("reason", "zone_text", "zone_reason", "after")},
    }


def _matches_filter(card: dict, *, polarity: str, symbol: str, q: str, status: str) -> bool:
    disabled = bool(card.get("disabled", False))
    if status == "active" and disabled:
        return False
    if status == "disabled" and not disabled:
        return False
    if polarity in ("win", "loss", "neutral") and _polarity_of(card) != polarity:
        return False
    if symbol:
        sym_norm = symbol.strip().upper()
        if sym_norm and sym_norm not in str(card.get("symbol") or "").upper():
            return False
    if q:
        needle = q.strip().lower()
        if needle:
            dec = card.get("decision") if isinstance(card.get("decision"), dict) else {}
            hay = " ".join([
                str(card.get("card_id") or ""),
                str(card.get("symbol") or ""),
                str(card.get("reason") or ""),
                str(card.get("zone_reason") or ""),
                str(dec.get("action") or ""),
                str(dec.get("side") or ""),
            ]).lower()
            if needle not in hay:
                return False
    return True


def browse_cards(source: str, cycle: str, page: int, *,
                 polarity: str = "all", symbol: str = "", q: str = "",
                 status: str = "all") -> dict:
    # 回测卡和实盘卡已合并到同一个卡库，不再区分来源；source 参数保留仅为兼容旧调用。
    target = max(1, int(C.CARDS_PER_SIDE))
    compress_at = max(target, int(C.COMPRESS_TRIGGER))
    rows = []
    selected = []
    readiness_parts = []
    for name in C.CYCLES:
        items = [c for c in cards.load_cards(name) if isinstance(c, dict)]
        active_items = [c for c in items if not c.get("disabled")]
        disabled_n = len(items) - len(active_items)
        returns = [_result_r(c) for c in active_items]
        wins = sum(r is not None and r > C.CARD_WIN_R for r in returns)
        losses = sum(r is not None and r < C.CARD_LOSS_R for r in returns)
        arch_path = C.COMPRESSED_OUT_DIR / f"{name}.jsonl"
        archived = len(cards._load(arch_path)) if arch_path.exists() else 0
        win_pct = round(min(100.0, wins / target * 100.0), 1)
        loss_pct = round(min(100.0, losses / target * 100.0), 1)
        cyc_ready = round((win_pct + loss_pct) / 2.0, 1)
        readiness_parts.append(cyc_ready)
        rows.append({
            "cycle": name,
            "total": len(active_items),
            "total_all": len(items),
            "disabled": disabled_n,
            "wins": wins,
            "losses": losses,
            "other": len(active_items) - wins - losses,
            "archived": archived,
            "target_per_side": target,
            "compress_trigger": compress_at,
            "win_pct": win_pct,
            "loss_pct": loss_pct,
            "readiness_pct": cyc_ready,
        })
        if name == cycle:
            selected = items

    filtered = [
        c for c in selected
        if _matches_filter(c, polarity=polarity, symbol=symbol, q=q, status=status)
    ]
    pages = max(1, (len(filtered) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(page, pages)
    offset = (page - 1) * PAGE_SIZE
    overall_ready = round(sum(readiness_parts) / len(readiness_parts), 1) if readiness_parts else 0.0
    return {
        "cycles": rows,
        "target_per_side": target,
        "compress_trigger": compress_at,
        "readiness_pct": overall_ready,
        "filtered_total": len(filtered),
        "page": page,
        "pages": pages,
        "cards": [_preview(c) for c in filtered[::-1][offset:offset + PAGE_SIZE]],
    }
