"""Compact causal methodology-native structural signal detectors (closed bars only)."""
from __future__ import annotations
import numpy as np, pandas as pd
_DIR_ZH = {"bullish": "看涨", "bearish": "看跌", "none": "无", "neutral": "中性"}
def _cols(df, end_idx=None):
    if df is not None and end_idx is not None:
        df = df.iloc[:end_idx + 1]
    if df is None or len(df) == 0:
        return None
    def col(*names):
        for n in names:
            if n in df.columns:
                return pd.to_numeric(df[n], errors="coerce").to_numpy(float)
    o, h, l, c = col("open"), col("high"), col("low"), col("close")
    if h is None or l is None or c is None:
        return None
    o = c if o is None else o
    ok = np.isfinite(o) & np.isfinite(h) & np.isfinite(l) & np.isfinite(c)
    if not np.all(np.isfinite([o[-1], h[-1], l[-1], c[-1]])) or int(ok.sum()) < 5:
        return None
    o, h, l, c = o[ok], h[ok], l[ok], c[ok]
    v = col("volume", "tick_volume", "quote_volume")
    v = np.zeros_like(c) if v is None else np.where(np.isfinite(v[ok]) & (v[ok] > 0), v[ok], 0.0)
    return o, h, l, c, v
def detect_ict(df, end_idx=None) -> dict:
    """3-bar FVG, liquidity sweep (wick + close back inside), BOS direction."""
    out = {"fvg": "none", "fvg_level": None, "sweep": "none", "sweep_level": None, "bos": "neutral"}
    if (cols := _cols(df, end_idx)) is None:
        return out
    _, h, l, c, _ = cols; n = len(c)
    if n < 3:
        return out
    for i in range(n - 1, max(1, n - 6), -1):
        if l[i] > h[i - 2]:
            out["fvg"], out["fvg_level"] = "bullish", round(float(h[i - 2] + l[i]) / 2, 2); break
        if h[i] < l[i - 2]:
            out["fvg"], out["fvg_level"] = "bearish", round(float(l[i - 2] + h[i]) / 2, 2); break
    for i in range(n - 1, max(2, n - 4), -1):
        lo = max(1, i - 20)
        if i <= lo:
            continue
        ph, pl = float(h[lo:i].max()), float(l[lo:i].min())
        if h[i] > ph and c[i] < ph:
            out["sweep"], out["sweep_level"] = "bearish", round(ph, 2); break
        if l[i] < pl and c[i] > pl:
            out["sweep"], out["sweep_level"] = "bullish", round(pl, 2); break
    if n >= 5:
        look = min(24, n - 1)
        ph, pl = float(h[n - 1 - look:n - 1].max()), float(l[n - 1 - look:n - 1].min())
        out["bos"] = "bullish" if c[-1] > ph else "bearish" if c[-1] < pl else "neutral"
    return out
def detect_wyckoff(df, end_idx=None) -> dict:
    """VSA volume climax, Spring (support sweep + strong close back), Upthrust (UTAD)."""
    out = {"climax": "none", "spring": "none", "upthrust": "none", "vol_ratio": 0.0, "bias": "neutral"}
    if (cols := _cols(df, end_idx)) is None:
        return out
    _, h, l, c, v = cols; n = len(c)
    if n < 6:
        return out
    spread = h - l; look = min(20, n - 1)
    av, asp = float(v[-look - 1:-1].mean()), float(spread[-look - 1:-1].mean())
    vr = float(v[-1] / av) if av > 0 else 0.0
    out["vol_ratio"] = round(vr, 2)
    sp = max(float(spread[-1]), 1e-12)
    if vr >= 1.5 and asp > 0:
        if sp >= 1.5 * asp:
            pos = float((c[-1] - l[-1]) / sp)
            out["climax"] = "selling" if pos <= 0.35 else "buying" if pos >= 0.65 else "wide"
        elif sp <= 0.5 * asp:
            out["climax"] = "absorption"
    for i in range(n - 1, max(4, n - 5), -1):
        lo = max(0, i - 20)
        if i - lo < 4:
            continue
        support, resist = float(l[lo:i].min()), float(h[lo:i].max()); sp_i = max(float(spread[i]), 1e-12)
        if out["spring"] == "none" and l[i] < support and c[i] > support and (c[i] - l[i]) / sp_i >= 0.5:
            out["spring"] = "bullish"
        if out["upthrust"] == "none" and h[i] > resist and c[i] < resist and (h[i] - c[i]) / sp_i >= 0.5:
            out["upthrust"] = "bearish"
    out["bias"] = ("bullish" if out["spring"] != "none" else "bearish" if out["upthrust"] != "none"
                   else {"selling": "bullish", "buying": "bearish"}.get(out["climax"], "neutral"))
    return out
def _merge_inclusion(h, l, end_idx=None) -> list:
    if end_idx is not None:
        h, l = h[:end_idx + 1], l[:end_idx + 1]
    bars, direction = [], 1
    for i in range(len(h)):
        hi, lo = float(h[i]), float(l[i])
        if bars and ((hi >= bars[-1][0] and lo <= bars[-1][1]) or (hi <= bars[-1][0] and lo >= bars[-1][1])):
            ph, pl = bars[-1]
            bars[-1] = [max(ph, hi), max(pl, lo)] if direction >= 0 else [min(ph, hi), min(pl, lo)]
        else:
            if bars:
                direction = 1 if hi > bars[-1][0] else -1
            bars.append([hi, lo])
    return bars
def _fractals(bars) -> list:
    out = []
    for i in range(1, len(bars) - 1):
        hi, lo = bars[i]; ph, pl = bars[i - 1]; nh, nl = bars[i + 1]
        if hi > ph and hi > nh and lo > pl and lo > nl:
            out.append({"kind": "top", "high": hi, "low": lo})
        elif lo < pl and lo < nl and hi < ph and hi < nh:
            out.append({"kind": "bottom", "high": hi, "low": lo})
    return out
def detect_chanlun(df, end_idx=None) -> dict:
    """Top/bottom fractals after inclusion normalization, stroke bias, Zhongshu [zg, zd]."""
    out = {"fractal": "none", "bias": "neutral", "zhongshu": None, "merged_bars": 0}
    if (cols := _cols(df, end_idx)) is None:
        return out
    _, h, l, _, _ = cols
    bars = _merge_inclusion(h, l); out["merged_bars"] = len(bars)
    if len(bars) < 3:
        return out
    alt = []
    for f in _fractals(bars):
        if alt and alt[-1]["kind"] == f["kind"]:
            if (f["kind"] == "top" and f["high"] >= alt[-1]["high"]) or (f["kind"] == "bottom" and f["low"] <= alt[-1]["low"]):
                alt[-1] = f
        else:
            alt.append(f)
    if alt:
        out["fractal"] = alt[-1]["kind"]
    if len(alt) >= 2:
        out["bias"] = "up" if alt[-1]["kind"] == "top" else "down"
    strokes = [(min(a["low"], b["low"]), max(a["high"], b["high"])) for a, b in zip(alt, alt[1:])]; zs = None
    if len(strokes) >= 3:
        zg, zd = min(x[1] for x in strokes[-3:]), max(x[0] for x in strokes[-3:])
        if zg > zd:
            zs = [round(zg, 2), round(zd, 2)]
    if zs is None and len(bars) >= 5:
        tail = bars[-5:]; zg, zd = min(x[0] for x in tail), max(x[1] for x in tail)
        if zg > zd:
            zs = [round(zg, 2), round(zd, 2)]
    out["zhongshu"] = zs
    return out
def _lvl(v) -> str: return "—" if v is None else f"{float(v):.2f}"
def _fmt(pack: str, s: dict, lang: str) -> str:
    zh = lang == "zh"
    if pack == "ict-smc":
        h = "[ICT/SMC 结构信号 — 仅使用已收盘 K 线]" if zh else "[ICT/SMC Structural Signals — closed bars only]"
        b = [f"- 公允价值缺口 FVG: {_DIR_ZH[s['fvg']]} @ {_lvl(s['fvg_level'])}",
             f"- 流动性扫损 Sweep: {_DIR_ZH[s['sweep']]} @ {_lvl(s['sweep_level'])}",
             f"- 结构突破 BOS: {_DIR_ZH[s['bos']]}"] if zh else [
            f"- Fair Value Gap (FVG): {s['fvg']} @ {_lvl(s['fvg_level'])}",
            f"- Liquidity Sweep: {s['sweep']} @ {_lvl(s['sweep_level'])}",
            f"- Break of Structure (BOS): {s['bos']}"]
        return "\n".join([h] + b)
    if pack == "wyckoff":
        h = "[Wyckoff/VSA 量价结构信号 — 仅使用已收盘 K 线]" if zh else "[Wyckoff/VSA Structural Signals — closed bars only]"
        b = [f"- 量价高潮 VSA Climax: {s['climax']}（量比 {s['vol_ratio']:.2f}x）",
             f"- Spring / Upthrust(UTAD): {s['spring']} / {s['upthrust']}",
             f"- 量价偏向 Bias: {_DIR_ZH[s['bias']]}"] if zh else [
            f"- VSA Volume Climax: {s['climax']} (vol {s['vol_ratio']:.2f}x)",
            f"- Spring / Upthrust (UTAD): {s['spring']} / {s['upthrust']}",
            f"- Structural Bias: {s['bias']}"]
        return "\n".join([h] + b)
    zs = s.get("zhongshu"); z_txt = "none" if zs is None else f"[zg={zs[0]:.2f}, zd={zs[1]:.2f}]"
    if zh:
        f_txt = {"top": "顶分型", "bottom": "底分型", "none": "无明确分型"}[s["fractal"]]
        b_txt = {"up": "向上笔", "down": "向下笔", "neutral": "中性"}[s["bias"]]
        return "\n".join(["[缠论结构信号 — 仅使用已收盘 K 线]",
                          f"- 分型: {f_txt} | 当前笔方向: {b_txt}",
                          f"- 最近中枢 Zhongshu: {z_txt}"])
    f_txt = {"top": "top fractal (顶分型)", "bottom": "bottom fractal (底分型)", "none": "none"}[s["fractal"]]
    b_txt = {"up": "up stroke (向上笔)", "down": "down stroke (向下笔)", "neutral": "neutral"}[s["bias"]]
    return "\n".join(["[Chanlun Structural Signals — closed bars only]",
                      f"- Fractal: {f_txt} | Stroke bias: {b_txt}",
                      f"- Recent Zhongshu (中枢): {z_txt}"])
DETECTORS = {"ict-smc": detect_ict, "wyckoff": detect_wyckoff, "chanlun": detect_chanlun}
def format_pack_signals(pack_id: str, df, lang: str = "en", end_idx: int | None = None) -> str:
    """Render 2-4 line bilingual structural signal block; '' for default/unknown packs."""
    pid = (pack_id or "").strip().lower(); det = DETECTORS.get(pid)
    if det is None or df is None or len(df) == 0:
        return ""
    try:
        sig = det(df, end_idx)
    except Exception:
        return ""
    return _fmt(pid, sig, "zh" if str(lang or "en").lower().startswith("zh") else "en")
