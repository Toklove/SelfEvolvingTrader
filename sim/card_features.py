"""经验卡的可比特征：只使用决策时可见、无价格单位的量；不使用动作或结果。

同时支持两类特征：
1. 实时微结构/衍生品特征（flow / profile / book / options / futures / event）
2. 纯 K 线价格行为特征（pa.*）：无量纲、无未来函数，适用于全部历史回测卡与实盘卡，
   并兼容从旧卡的 `bars` 文本字段动态还原，无需重训即可参与相似度优选。
"""
from __future__ import annotations
import math


def _finite(v) -> float | None:
    if v is None or isinstance(v, bool):
        return None
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def _parse_token(tok: str) -> float | None:
    s = tok.strip()
    if not s or s == "-":
        return None
    mult = 1.0
    if s[-1] in ("K", "k"):
        mult, s = 1e3, s[:-1]
    elif s[-1] in ("M", "m"):
        mult, s = 1e6, s[:-1]
    elif s[-1] in ("B", "b"):
        mult, s = 1e9, s[:-1]
    x = _finite(s)
    return (x * mult) if x is not None else None


def _clamp(x: float, lo: float, hi: float) -> float:
    return lo if x < lo else hi if x > hi else x


def _compute_pa_features(
    o: list[float],
    h: list[float],
    l: list[float],
    c: list[float],
    ema: list[float | None] | None = None,
    vol: list[float | None] | None = None,
    cvd: list[float | None] | None = None,
    zone: dict | None = None,
) -> dict:
    """从最近若干根已收盘 K 线提取无价格量纲、无未来函数的价格行为特征。"""
    n = min(len(o), len(h), len(l), len(c))
    if n < 3:
        return {}
    o, h, l, c = o[-n:], h[-n:], l[-n:], c[-n:]
    trs = [h[0] - l[0]]
    for i in range(1, n):
        trs.append(max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])))
    tr_win = trs[-min(14, n):]
    atr = sum(tr_win) / len(tr_win) if tr_win else 0.0
    if not (math.isfinite(atr) and atr > 0):
        return {}

    out: dict[str, float | str] = {}
    out["net_atr"] = round(_clamp((c[-1] - c[0]) / atr, -12.0, 12.0), 4)
    look3 = min(3, n - 1)
    out["last3_net_atr"] = round(_clamp((c[-1] - c[-1 - look3]) / atr, -8.0, 8.0), 4)

    hi_max, lo_min = max(h), min(l)
    if hi_max > lo_min:
        out["range_pos"] = round(_clamp((c[-1] - lo_min) / (hi_max - lo_min), 0.0, 1.0), 4)
    else:
        out["range_pos"] = 0.5

    last_rng = h[-1] - l[-1]
    out["bar_body_ratio"] = round(_clamp((c[-1] - o[-1]) / last_rng, -1.0, 1.0), 4) if last_rng > 0 else 0.0
    out["bar_range_atr"] = round(_clamp(last_rng / atr, 0.0, 8.0), 4)

    if ema:
        ema_s = ema[-n:]
        valid_pairs = [(cc, ee) for cc, ee in zip(c, ema_s) if ee is not None]
        if len(valid_pairs) >= 2 and ema_s[-1] is not None:
            out["dist_ema_atr"] = round(_clamp((c[-1] - ema_s[-1]) / atr, -10.0, 10.0), 4)
            out["ema_slope_atr"] = round(_clamp((valid_pairs[-1][1] - valid_pairs[0][1]) / atr, -10.0, 10.0), 4)
            above = sum(1 for cc, ee in valid_pairs if cc > ee)
            out["above_ema_ratio"] = round(above / len(valid_pairs), 4)

    if vol:
        vol_s = vol[-n:]
        valid_vols = [v for v in vol_s if v is not None and v >= 0]
        if valid_vols and vol_s[-1] is not None:
            mean_v = sum(valid_vols) / len(valid_vols)
            if mean_v > 0:
                out["vol_ratio"] = round(_clamp(vol_s[-1] / mean_v, 0.0, 8.0), 4)

    if isinstance(zone, dict):
        up = _finite(zone.get("upper"))
        lo = _finite(zone.get("lower"))
        if up is not None and lo is not None and up > lo:
            out["zone_pos"] = round(_clamp((c[-1] - lo) / (up - lo), -1.0, 2.0), 4)

    if cvd:
        cvd_s = [x for x in cvd[-n:] if x is not None]
        if len(cvd_s) >= 2:
            diff = cvd_s[-1] - cvd_s[0]
            out["cvd_sign"] = "positive" if diff > 0 else "negative" if diff < 0 else "flat"

    return out


def pa_features_from_df(df, zone: dict | None = None, last_n: int = 20) -> dict:
    """从 K 线 DataFrame 提取无量纲价格行为特征；列缺失或根数不足时安全返回 {}。"""
    if df is None or len(df) < 3:
        return {}
    cols = set(getattr(df, "columns", ()))
    if not {"open", "high", "low", "close"}.issubset(cols):
        return {}
    seg = df.tail(last_n) if last_n and len(df) > last_n else df

    o, h, l, c = [], [], [], []
    ema: list[float | None] = []
    vol: list[float | None] = []
    has_ema = "ema20" in cols
    has_vol = "tick_volume" in cols
    has_buy = has_vol and "taker_buy_volume" in cols
    cvd: list[float | None] = []
    cvd_acc = 0.0
    any_cvd = False

    for _, row in seg.iterrows():
        oo, hh, ll, cc = _finite(row["open"]), _finite(row["high"]), _finite(row["low"]), _finite(row["close"])
        if oo is None or hh is None or ll is None or cc is None:
            continue
        o.append(oo); h.append(hh); l.append(ll); c.append(cc)
        if has_ema:
            ema.append(_finite(row["ema20"]))
        if has_vol:
            vv = _finite(row["tick_volume"])
            vol.append(vv)
            if has_buy:
                bb = _finite(row["taker_buy_volume"])
                if vv is not None and bb is not None and vv >= 0 and 0 <= bb <= vv:
                    cvd_acc += 2.0 * bb - vv
                    cvd.append(cvd_acc)
                    any_cvd = True
                else:
                    cvd.append(None)

    return _compute_pa_features(
        o, h, l, c,
        ema=ema if has_ema else None,
        vol=vol if has_vol else None,
        cvd=cvd if any_cvd else None,
        zone=zone,
    )


def pa_features_from_card(card: dict | None) -> dict:
    """读取卡片上的 `pa_features`；旧卡无该字段时自动从 `bars` 与 `zone` 还原。"""
    if not isinstance(card, dict):
        return {}
    cached = card.get("pa_features")
    if isinstance(cached, dict) and cached:
        return cached
    raw = card.get("bars")
    if not isinstance(raw, str) or not raw.strip():
        return {}

    o, h, l, c = [], [], [], []
    ema: list[float | None] = []
    vol: list[float | None] = []
    cvd: list[float | None] = []
    has_ema = False
    has_vol = False
    has_cvd = False

    for row in raw.split(";"):
        parts = row.split(",")
        if len(parts) < 4:
            continue
        oo, hh, ll, cc = (_parse_token(parts[0]), _parse_token(parts[1]),
                          _parse_token(parts[2]), _parse_token(parts[3]))
        if oo is None or hh is None or ll is None or cc is None:
            continue
        o.append(oo); h.append(hh); l.append(ll); c.append(cc)
        if len(parts) >= 5:
            ev = _parse_token(parts[4])
            ema.append(ev)
            if ev is not None:
                has_ema = True
        else:
            ema.append(None)
        if len(parts) >= 6:
            vv = _parse_token(parts[5])
            vol.append(vv)
            if vv is not None:
                has_vol = True
        else:
            vol.append(None)
        if len(parts) >= 8:
            cv = _parse_token(parts[7])
            cvd.append(cv)
            if cv is not None:
                has_cvd = True
        else:
            cvd.append(None)

    return _compute_pa_features(
        o, h, l, c,
        ema=ema if has_ema else None,
        vol=vol if has_vol else None,
        cvd=cvd if has_cvd else None,
        zone=card.get("zone"),
    )


_PA_FIELDS = (
    "net_atr last3_net_atr range_pos bar_body_ratio bar_range_atr "
    "dist_ema_atr ema_slope_atr above_ema_ratio vol_ratio zone_pos cvd_sign"
)


def features(context: dict | None, card: dict | None = None) -> dict:
    ctx = context or {}
    result = {}

    def take(prefix, data, names):
        for name in names.split():
            value = data.get(name)
            if isinstance(value, str) and value:
                result[f'{prefix}.{name}'] = value[:60]
            elif isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
                result[f'{prefix}.{name}'] = value

    flow = ctx.get('flow') or {}
    if flow.get('available', True):
        take('flow', flow, 'imbalance divergence delta_zscore cvd_direction')
        for key in ('delta', 'cvd_slope'):
            value = flow.get(key)
            if isinstance(value, (float, int)) and not isinstance(value, bool) and math.isfinite(value):
                result[f'flow.{key}_sign'] = 'positive' if value > 0 else 'negative' if value < 0 else 'flat'
    take('profile', ctx.get('profile') or {},
         'location poc_migration value_area_shift event distance_poc_atr distance_vah_atr distance_val_atr')
    book = ctx.get('book') or {}
    if book.get('quality', 'live') == 'live':
        take('book', book, 'obi spread_bps')
        ofi = book.get('ofi_1m')
        if isinstance(ofi, (float, int)) and not isinstance(ofi, bool) and math.isfinite(ofi):
            result['book.ofi_sign'] = 'positive' if ofi > 0 else 'negative' if ofi < 0 else 'flat'
    snapshot = ctx.get('options') or {}
    options = snapshot.get('options') or snapshot
    expiries = options.get('expiries') or []
    take('options', expiries[0] if expiries else options, 'atm_iv rr25 hours_to_expiry pcr_oi')
    take('futures', ctx.get('futures') or snapshot.get('futures') or {}, 'oi_change_pct taker_ratio account_ratio')
    for event in (ctx.get('events') or [])[:8]:
        if isinstance(event, dict):
            event = event.get('event') or event.get('type')
        if isinstance(event, str) and event:
            result['event.' + event[:60]] = True
    pa = ctx.get('pa') if isinstance(ctx.get('pa'), dict) and ctx.get('pa') else None
    if pa is None and card is not None:
        pa = pa_features_from_card(card)
    if pa:
        take('pa', pa, _PA_FIELDS)
    return result


# 差值达到此尺度按完全不相似计；各数据源先单独平均，避免字段较多的模块支配检索。
_SCALES = {
    'atm_iv': .25, 'rr25': .1, 'hours_to_expiry': 168, 'spread_bps': 10,
    'delta_zscore': 3, 'oi_change_pct': 5,
    'net_atr': 4.0, 'last3_net_atr': 2.5, 'range_pos': 0.5,
    'bar_body_ratio': 1.0, 'bar_range_atr': 2.0,
    'dist_ema_atr': 2.5, 'ema_slope_atr': 2.0, 'above_ema_ratio': 0.5,
    'vol_ratio': 2.0, 'zone_pos': 0.6,
}


def similarity(query: dict, candidate: dict) -> float:
    groups = {}
    for key, target in query.items():
        section, name = key.split('.', 1)
        other = candidate.get(key)
        score = float(target == other)
        if isinstance(target, (int, float)) and not isinstance(target, bool) and isinstance(other, (int, float)) and not isinstance(other, bool):
            score = max(0., 1 - abs(target - other) / _SCALES.get(name, 1))
        groups.setdefault(section, []).append(score)
    return sum(sum(v) / len(v) for v in groups.values()) / len(groups) if groups else 0.
