"""Token 用量追踪与每日预算熔断器。

记录每日（UTC）累计 Prompt / Completion Token、调用次数与估算费用（USD），
持久化在 web/.token_usage.json（已在 .gitignore）。
当配置了每日 Token 上限或每日费用上限且已超限时，在发起 LLM 请求前抛出 BudgetExceededError，
防止挂机或批量训练意外烧穿 API 额度。
"""
from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
import threading

ROOT = Path(__file__).resolve().parent.parent
USAGE_FILE = ROOT / "web" / ".token_usage.json"

_lock = threading.RLock()


class BudgetExceededError(RuntimeError):
    """触发每日 Token 或费用预算上限时抛出。"""


def _today_key() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")


def _default_state() -> dict:
    return {
        "date": _today_key(),
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "calls": 0,
        "estimated_cost_usd": 0.0,
        "input_price_per_1m": float(os.environ.get("LLM_INPUT_PRICE_PER_1M", "0.15") or 0.15),
        "output_price_per_1m": float(os.environ.get("LLM_OUTPUT_PRICE_PER_1M", "0.60") or 0.60),
        "daily_token_limit": int(os.environ.get("LLM_DAILY_TOKEN_LIMIT", "0") or 0),
        "daily_cost_limit_usd": float(os.environ.get("LLM_DAILY_COST_LIMIT_USD", "0") or 0.0),
    }


def _load_locked(path: Path | None = None) -> dict:
    p = path or USAGE_FILE
    base = _default_state()
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            base.update(raw)
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        pass
    today = _today_key()
    if base.get("date") != today:
        base["date"] = today
        base["prompt_tokens"] = 0
        base["completion_tokens"] = 0
        base["calls"] = 0
        base["estimated_cost_usd"] = 0.0
    return base


def _save_locked(data: dict, path: Path | None = None) -> None:
    p = path or USAGE_FILE
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, p)
    except OSError:
        pass


def get_status(path: Path | None = None) -> dict:
    """读取今日用量、估算花费与预算熔断状态。"""
    with _lock:
        d = _load_locked(path)
        total_tokens = int(d["prompt_tokens"]) + int(d["completion_tokens"])
        token_limit = int(d.get("daily_token_limit") or 0)
        cost_limit = float(d.get("daily_cost_limit_usd") or 0.0)
        cost = float(d.get("estimated_cost_usd") or 0.0)
        exceeded = (
            (token_limit > 0 and total_tokens >= token_limit)
            or (cost_limit > 0 and cost >= cost_limit)
        )
        return {
            "date": d["date"],
            "prompt_tokens": int(d["prompt_tokens"]),
            "completion_tokens": int(d["completion_tokens"]),
            "total_tokens": total_tokens,
            "calls": int(d["calls"]),
            "estimated_cost_usd": round(cost, 6),
            "input_price_per_1m": float(d["input_price_per_1m"]),
            "output_price_per_1m": float(d["output_price_per_1m"]),
            "daily_token_limit": token_limit,
            "daily_cost_limit_usd": cost_limit,
            "exceeded": exceeded,
        }


def configure(*, input_price_per_1m: float | None = None,
              output_price_per_1m: float | None = None,
              daily_token_limit: int | None = None,
              daily_cost_limit_usd: float | None = None,
              path: Path | None = None) -> dict:
    """更新单价与每日熔断上限并持久化。"""
    with _lock:
        d = _load_locked(path)
        if input_price_per_1m is not None:
            d["input_price_per_1m"] = max(0.0, float(input_price_per_1m))
        if output_price_per_1m is not None:
            d["output_price_per_1m"] = max(0.0, float(output_price_per_1m))
        if daily_token_limit is not None:
            d["daily_token_limit"] = max(0, int(daily_token_limit))
        if daily_cost_limit_usd is not None:
            d["daily_cost_limit_usd"] = max(0.0, float(daily_cost_limit_usd))
        _save_locked(d, path)
    return get_status(path)


def reset_today(path: Path | None = None) -> dict:
    """清零今日累计统计（保留单价与预算上限设置）。"""
    with _lock:
        d = _load_locked(path)
        d["prompt_tokens"] = 0
        d["completion_tokens"] = 0
        d["calls"] = 0
        d["estimated_cost_usd"] = 0.0
        _save_locked(d, path)
    return get_status(path)


def check_budget(path: Path | None = None) -> None:
    """在发起模型请求前校验每日预算；超限时抛出 BudgetExceededError。"""
    st = get_status(path)
    if st["daily_token_limit"] > 0 and st["total_tokens"] >= st["daily_token_limit"]:
        raise BudgetExceededError(
            f"已触发每日 Token 预算熔断：{st['total_tokens']:,} / {st['daily_token_limit']:,} tokens"
        )
    if st["daily_cost_limit_usd"] > 0 and st["estimated_cost_usd"] >= st["daily_cost_limit_usd"]:
        raise BudgetExceededError(
            f"已触发每日费用预算熔断：${st['estimated_cost_usd']:.4f} / ${st['daily_cost_limit_usd']:.4f}"
        )


def record_usage(usage: dict | None, path: Path | None = None) -> dict:
    """记录单次调用的 Token 用量并累加估算费用。"""
    u = usage or {}
    pt = int(u.get("prompt_tokens") or 0)
    ct = int(u.get("completion_tokens") or 0)
    with _lock:
        d = _load_locked(path)
        d["prompt_tokens"] = int(d["prompt_tokens"]) + max(0, pt)
        d["completion_tokens"] = int(d["completion_tokens"]) + max(0, ct)
        d["calls"] = int(d["calls"]) + 1
        delta_cost = (
            max(0, pt) * float(d["input_price_per_1m"]) / 1_000_000.0
            + max(0, ct) * float(d["output_price_per_1m"]) / 1_000_000.0
        )
        d["estimated_cost_usd"] = float(d["estimated_cost_usd"]) + delta_cost
        _save_locked(d, path)
    return get_status(path)
