"""下单风控规则：校验方向与必填价位，并根据 RR_POLICY 处理盈亏比。

支持两种策略（由 sim.config.RR_POLICY 控制）：
- preserve_sl（默认，推荐）：尊重 K 线结构止损，永不强行挪动 SL；
  仅校验 tp1 盈亏比 rr1 >= RR_MIN（默认 1.0），不达标则拒绝下单，
  让 AI 重新挑选结构目标或放弃本次入场。高盈亏比好单不会被强行拉宽止损。
- clamp_sl（旧版兼容）：将 rr1 强制夹紧在 [RR_MIN, RR_MAX] 内，越界时移动 SL。
"""
from __future__ import annotations

from . import config as C

RR_MIN = 1.0
RR_MAX = 1.5


class RuleError(ValueError):
    pass


def enforce(side: str, entry: float, sl: float, tp1: float, tp2: float,
            *, policy: str | None = None):
    """校验并按策略修正一单。返回 (sl, tp1, tp2)。非法方向/缺价/不合规盈亏比抛 RuleError。"""
    if side not in ("buy", "sell"):
        raise RuleError(f"side 必须 buy/sell，收到 {side!r}")
    if not (tp1 and tp2 and entry and sl):
        raise RuleError("entry/sl/tp1/tp2 都必须给")

    # 方向一致性：买单 tp 在上、sl 在下；卖单相反
    if side == "buy":
        if not (tp1 > entry and sl < entry):
            raise RuleError("买单要求 tp1>entry 且 sl<entry")
        if tp2 < tp1:
            tp2 = tp1
    else:
        if not (tp1 < entry and sl > entry):
            raise RuleError("卖单要求 tp1<entry 且 sl>entry")
        if tp2 > tp1:
            tp2 = tp1

    reward = abs(tp1 - entry)
    risk = abs(entry - sl)
    if risk <= 0:
        raise RuleError("止损风险为 0")
    rr1 = reward / risk

    rr_min = getattr(C, "RR_MIN", RR_MIN)
    rr_max = getattr(C, "RR_MAX", RR_MAX)
    mode = (policy or getattr(C, "RR_POLICY", "preserve_sl")).strip().lower()

    if mode == "clamp_sl":
        if rr1 < rr_min or rr1 > rr_max:
            target = rr_min if rr1 < rr_min else rr_max
            new_risk = reward / target
            sl = (entry - new_risk) if side == "buy" else (entry + new_risk)
        return sl, tp1, tp2

    # preserve_sl：保护结构止损，不篡改 SL，仅兜底最小盈亏比
    if rr1 < rr_min:
        raise RuleError(f"TP1 盈亏比 {rr1:.2f} 低于最小要求 {rr_min:.2f}，拒绝拉动结构止损")
    return sl, tp1, tp2


def rr1_of(side: str, entry: float, sl: float, tp1: float) -> float:
    risk = abs(entry - sl)
    if risk <= 0:
        return 0.0
    return abs(tp1 - entry) / risk
