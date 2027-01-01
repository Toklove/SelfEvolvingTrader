"""回测与实盘模拟汇总报告：绩效指标、成本拆解、三重障碍体检与经验卡库统计。

用法：
    python -m sim.report                 # 汇总 episodes/ 与经验卡库
    python -m sim.report --live          # 同时包含 episodes_live/
    python -m sim.report --json          # 输出 JSON 便于自动化对比
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import json
import math
from pathlib import Path
import sqlite3
import statistics

from . import cards as CARDS
from . import config as C
from . import sqlite_store as SQ


def _first_entry_decision(ep: dict) -> dict | None:
    pending = None
    for s in ep.get("steps") or []:
        dec = s.get("decision") or {}
        act = dec.get("action")
        if act == "filled":
            return pending
        if (s.get("extra") or {}).get("applied") is False:
            continue
        if act in ("place_stop", "place_limit"):
            pending = dec
        elif act == "cancel":
            pending = None
    return None


def _max_drawdown_R(rs: list[float]) -> float:
    peak = 0.0
    cur = 0.0
    mdd = 0.0
    for r in rs:
        cur += r
        if cur > peak:
            peak = cur
        dd = peak - cur
        if dd > mdd:
            mdd = dd
    return mdd


def _max_losing_streak(rs: list[float]) -> int:
    best = cur = 0
    for r in rs:
        if r < 0:
            cur += 1
            if cur > best:
                best = cur
        else:
            cur = 0
    return best


def card_library_stats() -> dict:
    """按五大周期统计当前经验卡库数量（正向/负向/中性/归档）。"""
    per_cycle = {}
    total_active = total_win = total_loss = total_neutral = total_archived = 0
    for cyc in C.CYCLES:
        active = CARDS.load_cards(cyc)
        wins, losses, neutral = CARDS._split_win_loss(active)
        arch_path = C.COMPRESSED_OUT_DIR / f"{cyc}.jsonl"
        archived = len(CARDS._load(arch_path)) if arch_path.exists() else 0
        per_cycle[cyc] = {
            "total": len(active),
            "win": len(wins),
            "loss": len(losses),
            "neutral": len(neutral),
            "archived": archived,
        }
        total_active += len(active)
        total_win += len(wins)
        total_loss += len(losses)
        total_neutral += len(neutral)
        total_archived += archived
    return {
        "total": total_active,
        "win": total_win,
        "loss": total_loss,
        "neutral": total_neutral,
        "archived": total_archived,
        "by_cycle": per_cycle,
    }


def _group_stats(values: list[float]) -> dict:
    if not values:
        return {"count": 0, "win_rate": 0.0, "mean_R": 0.0, "total_R": 0.0}
    wins = sum(1 for r in values if r > 0)
    return {
        "count": len(values),
        "win_rate": round(wins / len(values), 4),
        "mean_R": round(sum(values) / len(values), 4),
        "total_R": round(sum(values), 4),
    }


def summarize_episodes(episodes: list[dict], *, include_cards: bool = True) -> dict:
    """对一组局记录计算完整量化评估指标。"""
    outcomes = Counter()
    net_rs: list[float] = []
    gross_rs: list[float] = []
    cost_rs: list[float] = []
    by_cycle: dict[str, list[float]] = defaultdict(list)
    by_action: dict[str, list[float]] = defaultdict(list)
    by_side: dict[str, list[float]] = defaultdict(list)
    tb_counts = Counter()
    mfe_list: list[float] = []
    mae_list: list[float] = []
    hold_list: list[float] = []
    prompt_tokens = 0
    completion_tokens = 0
    llm_calls = 0

    for ep in episodes:
        outcomes[ep.get("outcome") or "未知"] += 1
        meta = ep.get("meta") or {}
        prompt_tokens += int(meta.get("prompt_tokens") or 0)
        completion_tokens += int(meta.get("completion_tokens") or 0)
        llm_calls += int(meta.get("calls") or 0)

        r = ep.get("net_R")
        if r is None:
            r = ep.get("result_R")
        if r is not None and math.isfinite(float(r)):
            rv = float(r)
            net_rs.append(rv)
            g = ep.get("gross_R")
            c = ep.get("cost_R")
            gross_rs.append(float(g) if g is not None else rv)
            cost_rs.append(float(c) if c is not None else 0.0)
            by_cycle[ep.get("cycle") or "未知"].append(rv)
            entry_dec = _first_entry_decision(ep)
            if entry_dec:
                by_action[entry_dec.get("action") or "unknown"].append(rv)
                by_side[entry_dec.get("side") or "unknown"].append(rv)

        lab = ep.get("labels") or {}
        if lab.get("tb_label"):
            tb_counts[lab["tb_label"]] += 1
        if lab.get("mfe_R") is not None:
            mfe_list.append(float(lab["mfe_R"]))
        if lab.get("mae_R") is not None:
            mae_list.append(float(lab["mae_R"]))
        if lab.get("hold_to_time_R") is not None:
            hold_list.append(float(lab["hold_to_time_R"]))

    n_total = len(episodes)
    n_traded = len(net_rs)
    wins = [r for r in net_rs if r > 0]
    losses = [r for r in net_rs if r < 0]
    avg_win = sum(wins) / len(wins) if wins else 0.0
    avg_loss = sum(losses) / len(losses) if losses else 0.0
    payoff = (avg_win / abs(avg_loss)) if avg_loss < 0 else (math.inf if avg_win > 0 else 0.0)
    gross_profit = sum(wins)
    gross_loss = abs(sum(losses))
    profit_factor = (gross_profit / gross_loss) if gross_loss > 0 else (math.inf if gross_profit > 0 else 0.0)
    mean_r = sum(net_rs) / n_traded if n_traded else 0.0
    std_r = statistics.stdev(net_rs) if n_traded >= 2 else 0.0
    r_sharpe = (mean_r / std_r) if std_r > 0 else 0.0

    summary = {
        "episodes_total": n_total,
        "traded_count": n_traded,
        "trade_rate": round(n_traded / n_total, 4) if n_total else 0.0,
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": round(len(wins) / n_traded, 4) if n_traded else 0.0,
        "avg_win_R": round(avg_win, 4),
        "avg_loss_R": round(avg_loss, 4),
        "payoff_ratio": None if math.isinf(payoff) else round(payoff, 4),
        "profit_factor": None if math.isinf(profit_factor) else round(profit_factor, 4),
        "mean_net_R": round(mean_r, 4),
        "total_net_R": round(sum(net_rs), 4),
        "total_gross_R": round(sum(gross_rs), 4),
        "total_cost_R": round(sum(cost_rs), 4),
        "max_drawdown_R": round(_max_drawdown_R(net_rs), 4),
        "max_losing_streak": _max_losing_streak(net_rs),
        "r_sharpe": round(r_sharpe, 4),
        "outcomes": dict(outcomes.most_common()),
        "by_cycle": {k: _group_stats(v) for k, v in sorted(by_cycle.items())},
        "by_action": {k: _group_stats(v) for k, v in sorted(by_action.items())},
        "by_side": {k: _group_stats(v) for k, v in sorted(by_side.items())},
        "triple_barrier": {
            "labels": dict(tb_counts),
            "avg_mfe_R": round(sum(mfe_list) / len(mfe_list), 4) if mfe_list else None,
            "avg_mae_R": round(sum(mae_list) / len(mae_list), 4) if mae_list else None,
            "avg_hold_to_time_R": round(sum(hold_list) / len(hold_list), 4) if hold_list else None,
        },
        "llm_usage": {
            "calls": llm_calls,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
        },
    }
    if include_cards:
        summary["cards"] = card_library_stats()
    return summary


def format_report(summary: dict) -> str:
    """将汇总字典渲染为易读的终端报告。"""
    pf = "∞" if summary["profit_factor"] is None else f"{summary['profit_factor']:.2f}"
    pr = "∞" if summary["payoff_ratio"] is None else f"{summary['payoff_ratio']:.2f}"
    lines = [
        "================ Self-Evolving Trader 回测/模拟评估报告 ================",
        f"总局数: {summary['episodes_total']} | 成交局数: {summary['traded_count']} ({summary['trade_rate']*100:.1f}%)",
        f"胜率: {summary['win_rate']*100:.1f}% ({summary['wins']}胜 / {summary['losses']}负) | "
        f"盈亏比: {pr} | Profit Factor: {pf}",
        f"净收益: 总 {summary['total_net_R']:+.2f}R | 场均 {summary['mean_net_R']:+.3f}R | "
        f"毛收益 {summary['total_gross_R']:+.2f}R | 交易成本 -{summary['total_cost_R']:.2f}R",
        f"风控指标: 最大回撤 {summary['max_drawdown_R']:.2f}R | 最大连亏 {summary['max_losing_streak']} | "
        f"单局 R-Sharpe {summary['r_sharpe']:.3f}",
    ]
    if summary["outcomes"]:
        lines.append("结局分布: " + "，".join(f"{k}={v}" for k, v in summary["outcomes"].items()))

    if summary["by_cycle"]:
        lines.append("\n--- 按市场周期拆解 ---")
        for cyc, st in summary["by_cycle"].items():
            lines.append(
                f"  {cyc:<6} | 成交 {st['count']:>3} | 胜率 {st['win_rate']*100:>5.1f}% | "
                f"场均 {st['mean_R']:+.3f}R | 总计 {st['total_R']:+.2f}R"
            )

    if summary["by_action"] or summary["by_side"]:
        lines.append("\n--- 按开仓类型与方向 ---")
        for act, st in summary["by_action"].items():
            lines.append(f"  订单 {act:<12} | 成交 {st['count']:>3} | 胜率 {st['win_rate']*100:>5.1f}% | 场均 {st['mean_R']:+.3f}R")
        for side, st in summary["by_side"].items():
            lines.append(f"  方向 {side:<12} | 成交 {st['count']:>3} | 胜率 {st['win_rate']*100:>5.1f}% | 场均 {st['mean_R']:+.3f}R")

    tb = summary["triple_barrier"]
    if tb["labels"]:
        lines.append("\n--- 三重障碍客观体检 ---")
        lines.append(
            f"  障碍分布: {tb['labels']} | 平均 MFE={tb['avg_mfe_R']}R | "
            f"平均 MAE={tb['avg_mae_R']}R | 拿到局末={tb['avg_hold_to_time_R']}R"
        )

    usage = summary["llm_usage"]
    if usage["calls"]:
        lines.append(
            f"\nLLM 用量: 调用 {usage['calls']} 次 | "
            f"Prompt {usage['prompt_tokens']:,} tok | Completion {usage['completion_tokens']:,} tok"
        )

    if "cards" in summary:
        c = summary["cards"]
        lines.append(
            f"\n--- 经验卡库（活跃 {c['total']} 张：正向 {c['win']} / 负向 {c['loss']} / 中性 {c['neutral']}；归档 {c['archived']}）---"
        )
        for cyc, cs in c["by_cycle"].items():
            lines.append(
                f"  {cyc:<6} | 总 {cs['total']:>3}（+{cs['win']} / -{cs['loss']} / 0:{cs['neutral']}）| 归档 {cs['archived']}"
            )
    return "\n".join(lines)


def load_episodes(ep_dir: Path | None = None, *, include_live: bool = False) -> list[dict]:
    folders = [(ep_dir or C.EPISODES_DIR, "ep_*.json")]
    if include_live:
        folders.append((C.ROOT / "episodes_live", "live_*.json"))
    out = []
    for folder, pattern in folders:
        if not folder.exists():
            continue
        db_path = folder / "episodes.db"
        use_db = db_path.is_file() and getattr(C, "EPISODE_STORAGE", "sqlite").strip().lower() != "files"
        if use_db:
            try:
                SQ.migrate_json_dir(db_path, folder)
                indexed = SQ.list_episodes(db_path)
                if indexed:
                    out.extend(indexed)
                    continue
            except (OSError, ValueError, sqlite3.Error):
                pass
        for p in sorted(folder.glob(pattern)):
            try:
                out.append(json.loads(p.read_text(encoding="utf-8")))
            except (OSError, json.JSONDecodeError):
                pass
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="回测/实盘绩效与经验卡库统计报告")
    parser.add_argument("--dir", type=Path, default=C.EPISODES_DIR, help="回测局目录，默认 episodes/")
    parser.add_argument("--live", action="store_true", help="同时纳入 episodes_live/ 的实盘模拟局")
    parser.add_argument("--json", action="store_true", help="以 JSON 格式输出")
    args = parser.parse_args(argv)

    episodes = load_episodes(args.dir, include_live=args.live)
    summary = summarize_episodes(episodes, include_cards=True)
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print(format_report(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
