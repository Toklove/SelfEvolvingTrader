"""批量回测与经验卡自进化训练器（支持多线程并发、智能降频与按缺失周期定向采样）。

支持：
- 使用 `sim.fetch_binance` 拉取的币安现货/永续历史数据（也可 `--auto-fetch` 自动拉取）
- `dummy`（零成本引擎基线）与 `ai`（真实 OpenAI 兼容 LLM）两种模式
- `--workers N` 多线程并发加速（配合 ContextVar 隔离，互不串周期）
- `--fast-manage` 训练期智能降频（撮合与止盈止损 100% 精确，跳过无变化冗余 hold 询问）
- `--mode balanced` 按当前最缺经验卡的市场周期定向采样历史片段（自动补齐短板）
- 时间顺序严格划分训练期 / 测试期（防未来函数，测试期不污染经验卡库）

示例：
    # 1) 多线程并发 + 智能降频 + 按缺失周期定向补齐经验卡（推荐）
    python -m sim.runner --symbol BTCUSDT --interval 15m --episodes 20 --decider ai --evolve --mode balanced --workers 4 --fast-manage --auto-fetch --days 180

    # 2) 假 AI 引擎基线验证（不耗 Token）
    python -m sim.runner --symbol BTCUSDT --interval 15m --episodes 20 --decider dummy --auto-fetch --days 30
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import dataclasses
import datetime as dt
import json
import os
import random
import sys
import threading
import time
from pathlib import Path
import numpy as np
import pandas as pd

from . import cards as CARDS
from . import config as C
from . import data as D
from . import labels as LAB
from . import llm as LLM
from . import store as STORE
from .ai_decider import AIDecider
from .chart_data import _chart_data
from .dummy_decider import DummyDecider
from .engine import EpisodeRunner, ExecutionCosts
from .fetch_binance import data_file_path, fetch_pair, load_bars_with_indicators
from .report import format_report, summarize_episodes


def estimate_regime(df: pd.DataFrame, idx: int) -> str:
    """只使用 idx 及之前历史 K 线粗判市场周期（无未来函数），用于定向补齐短板采样。"""
    lo = max(0, idx - 60)
    seg = df.iloc[lo:idx + 1]
    if len(seg) < 25:
        return "震荡区间"
    atr = float(seg["atr"].iloc[-1])
    if not (atr > 0 and np.isfinite(atr)):
        return "震荡区间"
    closes = seg["close"].astype(float).values
    emas = seg["ema20"].astype(float).values
    c_now = closes[-1]
    net20 = (c_now - closes[-20]) / atr
    net50 = (c_now - closes[max(0, len(closes) - 50)]) / atr
    tail_c = closes[-20:]
    tail_e = emas[-20:]
    valid_e = np.isfinite(tail_e)
    above = float(np.mean(tail_c[valid_e] > tail_e[valid_e])) if valid_e.any() else 0.5
    below = float(np.mean(tail_c[valid_e] < tail_e[valid_e])) if valid_e.any() else 0.5
    ema_slope = (tail_e[-1] - tail_e[0]) / atr if (np.isfinite(tail_e[-1]) and np.isfinite(tail_e[0])) else 0.0

    if net20 >= 3.8 and above >= 0.75 and ema_slope > 0.6:
        return "极速上涨"
    if net20 <= -3.8 and below >= 0.75 and ema_slope < -0.6:
        return "极速下跌"
    if net50 >= 2.2 and above >= 0.60 and ema_slope > 0.35:
        return "上涨通道"
    if net50 <= -2.2 and below >= 0.60 and ema_slope < -0.35:
        return "下跌通道"
    return "震荡区间"


def _current_cycle_counts() -> dict[str, int]:
    counts = {}
    for cyc in C.CYCLES:
        active = [c for c in CARDS.load_cards(cyc) if isinstance(c, dict) and not c.get("disabled")]
        wins, losses, _ = CARDS._split_win_loss(active)
        counts[cyc] = len(wins) + len(losses)
    return counts


def select_start_indices(df: pd.DataFrame, *, n_episodes: int, mode: str = "walkforward",
                         seed: int = 42, split: str = "train", train_ratio: float = 0.8,
                         stride: int | None = None,
                         cycle_counts: dict[str, int] | None = None) -> tuple[list[int], int]:
    """按时间切分选择不越界的开局下标，返回 (indices, split_ts)。

    - mode="balanced": 按当前各周期活跃卡缺口优先定向抽样，补齐短板
    - mode="walkforward": 按时间顺序均匀步进抽样
    - mode="random": 按随机种子均匀抽样
    """
    n = len(df)
    min_lo = C.WARMUP_BARS + C.ATR_PERIOD + 1
    max_hi = n - C.MAX_BARS - 2
    if max_hi <= min_lo:
        raise ValueError(
            f"历史 K 线根数不足（当前 {n} 根，至少需要 {min_lo + C.MAX_BARS + 3} 根），请增加 --days"
        )

    ratio = max(0.1, min(0.95, float(train_ratio)))
    split_idx = int(n * ratio)
    split_idx = max(min_lo + C.MAX_BARS + 1, min(max_hi, split_idx))
    split_ts = int(df["time"].iloc[split_idx])

    if split == "train":
        lo, hi = min_lo, split_idx - C.MAX_BARS - 1
    elif split == "test":
        lo, hi = max(min_lo, split_idx), max_hi
    else:
        lo, hi = min_lo, max_hi

    if hi < lo:
        raise ValueError(
            f"切分 {split!r} 可用窗口为空（lo={lo}, hi={hi}, total={n}），请增大 --days 或调整 --train-ratio"
        )

    valid = [i for i in range(lo, hi + 1) if pd.notna(df["atr"].iloc[i]) and float(df["atr"].iloc[i]) > 0]
    if not valid:
        raise ValueError("所选区间内没有有效的 ATR 数据")

    if mode == "balanced":
        rng = random.Random(seed)
        scan_step = max(6, min(20, len(valid) // max(1, n_episodes * 6)))
        buckets: dict[str, list[int]] = {cyc: [] for cyc in C.CYCLES}
        for i in valid[::scan_step]:
            buckets[estimate_regime(df, i)].append(i)
        for cyc in buckets:
            rng.shuffle(buckets[cyc])

        counts = dict(cycle_counts) if cycle_counts is not None else _current_cycle_counts()
        min_gap = max(20, min(C.MAX_BARS // 2, len(valid) // max(2, n_episodes * 2)))
        picked: list[int] = []

        def _too_close(cand: int) -> bool:
            return any(abs(cand - p) < min_gap for p in picked)

        # 贪心轮询：每一步优先从“当前有效卡最少且还有候选窗口”的周期里抽一个非重叠起点
        while len(picked) < n_episodes:
            order = sorted(C.CYCLES, key=lambda cyc: (counts.get(cyc, 0), rng.random()))
            progressed = False
            for cyc in order:
                b = buckets[cyc]
                while b:
                    cand = b.pop()
                    if not _too_close(cand):
                        picked.append(cand)
                        counts[cyc] = counts.get(cyc, 0) + 1
                        progressed = True
                        break
                if progressed:
                    break
            if not progressed:
                break

        # 若去重叠后仍不够，从剩余有效下标补齐
        if len(picked) < n_episodes:
            picked_set = set(picked)
            rest = [i for i in valid if i not in picked_set]
            rng.shuffle(rest)
            picked.extend(rest[:n_episodes - len(picked)])
        return sorted(picked), split_ts

    if mode == "walkforward":
        step = stride if (stride and stride > 0) else max(1, (valid[-1] - valid[0]) // max(1, n_episodes))
        picked = []
        cursor = valid[0]
        valid_set = set(valid)
        while len(picked) < n_episodes and cursor <= valid[-1]:
            if cursor in valid_set:
                picked.append(cursor)
                cursor += step
            else:
                cursor += 1
        return picked, split_ts

    rng = random.Random(seed)
    if len(valid) <= n_episodes:
        picked = list(valid)
        rng.shuffle(picked)
        return sorted(picked), split_ts
    return sorted(rng.sample(valid, n_episodes)), split_ts


def _make_h1_provider(high_df: pd.DataFrame):
    def provider(m15_close_time_s: int, n: int | None = None) -> pd.DataFrame:
        closed = high_df[high_df["close_time"] <= m15_close_time_s]
        if n:
            closed = closed.tail(n)
        return closed.reset_index(drop=True)
    return provider


def _save_enriched_episode(ep_dict: dict, ep_obj, extra_meta: dict) -> Path:
    STORE.ensure_dirs()
    path = C.EPISODES_DIR / f"{ep_obj.episode_id}.json"
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with tmp.open("w", encoding="utf-8") as fh:
            fh.write(json.dumps(ep_dict, ensure_ascii=False, indent=2))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
    STORE.append_csv(ep_obj, extra_meta)
    return path


def _step_is_ambiguous_exit(step: dict) -> bool:
    """判断一根自动出场步是否同根同时触及保护侧与目标侧（SL-first 平局歧义）。"""
    extra = step.get("extra") or {}
    if extra.get("ambiguous_bar") or extra.get("sl_first_tie") or extra.get("ambiguous"):
        return True
    dec = step.get("decision") or {}
    if dec.get("action") != "auto_exit":
        return False
    bar = step.get("bar")
    pos = step.get("position")
    if not isinstance(bar, (list, tuple)) or len(bar) < 4 or not isinstance(pos, dict):
        return False
    side = str(pos.get("side") or "").lower()
    try:
        sl = float(pos.get("sl"))
        half = bool(pos.get("half_closed"))
        tp1 = float(pos.get("tp1"))
        tp2 = float(pos.get("tp2"))
        hi, lo = float(bar[1]), float(bar[2])
    except (TypeError, ValueError):
        return False
    target = tp2 if (half and tp2 != tp1) else tp1
    if side == "buy":
        hit_sl = lo <= sl
        hit_tp = hi >= target
    elif side == "sell":
        hit_sl = hi >= sl
        hit_tp = lo <= target
    else:
        return False
    return bool(hit_sl and hit_tp)


def episode_ambiguity_stats(ep: dict) -> tuple[int, float]:
    """从 episode 元数据或步骤中提取同根 SL-first 平局歧义计数/比例。"""
    meta = ep.get("meta") or {}
    count = meta.get("ambiguous_bar_count")
    if count is None:
        steps = ep.get("steps") or []
        count = sum(1 for s in steps if isinstance(s, dict) and _step_is_ambiguous_exit(s))
        denom = max(1, sum(1 for s in steps if isinstance(s, dict)
                              and (s.get("decision") or {}).get("action") == "auto_exit"))
    else:
        denom = max(1, len(ep.get("steps") or []))
    try:
        count = int(count)
    except (TypeError, ValueError):
        count = 0
    rate = meta.get("ambiguous_bar_rate")
    if rate is None and count:
        rate = count / denom if denom else 0.0
    else:
        try:
            rate = float(rate) if rate is not None else (count / denom if denom else 0.0)
        except (TypeError, ValueError):
            rate = count / denom if denom else 0.0
    return count, float(rate)


def _allocate_episode_ids(count: int, save_output: bool) -> list[str]:
    if not save_output:
        return [f"ep_{k:04d}" for k in range(1, count + 1)]
    first = STORE.next_episode_id()
    try:
        start_num = int(first.split("_")[1])
    except (IndexError, ValueError):
        start_num = 1
    return [f"ep_{start_num + k:04d}" for k in range(count)]


def _render_progress(done: int, total: int, *, added_cards: int, net_r: float,
                     elapsed_s: float, width: int = 24) -> str:
    pct = (done / total) if total > 0 else 1.0
    filled = int(round(max(0.0, min(1.0, pct)) * width))
    bar = "█" * filled + "░" * (width - filled)
    eta = ""
    if done > 0 and done < total:
        rem = int(elapsed_s / done * (total - done))
        m, s = divmod(max(0, rem), 60)
        eta = f" | ETA {m:02d}:{s:02d}"
    return (
        f"[{bar}] {done:>2d}/{total:<2d} ({pct*100:5.1f}%) | "
        f"新增卡 +{added_cards} | 累计净R {net_r:+.2f}R{eta}"
    )


def run_batch(
    base_df: pd.DataFrame,
    high_df: pd.DataFrame,
    *,
    symbol: str = "BTCUSDT",
    interval: str = "15m",
    source: str = "binance_spot",
    decider_kind: str = "dummy",
    n_episodes: int = 10,
    mode: str = "walkforward",
    seed: int = 42,
    split: str = "train",
    train_ratio: float = 0.8,
    stride: int | None = None,
    evolve: bool = False,
    use_cards: bool = True,
    save_output: bool = True,
    costs: ExecutionCosts | None = None,
    verbose: bool = True,
    on_progress=None,
    stop_event=None,
    workers: int = 1,
    fast_manage: bool = False,
) -> list[dict]:
    """执行批量回测，支持多线程并发（workers）、智能降频（fast_manage）与实时进度回调。"""
    costs = costs or ExecutionCosts()
    workers = max(1, min(16, int(workers or 1)))
    indices, split_ts = select_start_indices(
        base_df,
        n_episodes=n_episodes,
        mode=mode,
        seed=seed,
        split=split,
        train_ratio=train_ratio,
        stride=stride,
    )
    total_n = len(indices)
    ep_ids = _allocate_episode_ids(total_n, save_output)
    h1_provider = _make_h1_provider(high_df)

    scope_train_end = split_ts if split in ("train", "test") else 2**63 - 1
    scope_test_start = scope_train_end
    card_provider = CARDS.make_provider() if use_cards else None
    started = time.monotonic()

    prog_lock = threading.Lock()
    state = {
        "done_eps": 0,
        "total_cards": 0,
        "total_net_r": 0.0,
        "wins": 0,
        "losses": 0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "active_steps": {},   # eid -> step (0..MAX_BARS)
        "live_usage": {},     # eid -> (pt, ct)
    }
    ordered_results: dict[int, dict] = {}

    def _emit_progress(phase: str, eid: str, bar_step: int, log_msg: str | None = None):
        if not on_progress:
            return
        with prog_lock:
            done_n = state["done_eps"]
            # 多并发下整体进度按“已完成局数 + 进行中各局 K 线占比之和”平滑计算
            in_flight_frac = sum(min(1.0, st / max(1, C.MAX_BARS)) for st in state["active_steps"].values())
            live_pt = sum(v[0] for v in state["live_usage"].values())
            live_ct = sum(v[1] for v in state["live_usage"].values())
            payload = {
                "phase": phase,
                "episode_idx": done_n if phase == "episode_done" else min(total_n, done_n + len(state["active_steps"])),
                "done_episodes": done_n,
                "active_workers": len(state["active_steps"]),
                "episodes_total": total_n,
                "episode_id": eid,
                "bar_step": min(bar_step, C.MAX_BARS),
                "max_bars": C.MAX_BARS,
                "overall_frac": min(1.0, (done_n + in_flight_frac) / max(1, total_n)),
                "added_cards": state["total_cards"],
                "net_R": round(state["total_net_r"], 4),
                "wins": state["wins"],
                "losses": state["losses"],
                "prompt_tokens": state["prompt_tokens"] + live_pt,
                "completion_tokens": state["completion_tokens"] + live_ct,
                "elapsed_s": time.monotonic() - started,
            }
            if log_msg:
                payload["log"] = log_msg
        on_progress(payload)

    def _run_one(slot: int, start_i: int, eid: str) -> dict | None:
        if stop_event is not None and stop_event.is_set():
            return None
        start_ts = int(base_df["time"].iloc[start_i])
        with C.train_split_scope(scope_train_end, scope_test_start), \
                C.timeframe_scope(interval), D.h1_provider_scope(h1_provider):
            if decider_kind == "ai":
                decider = AIDecider(card_provider=card_provider, around_time=start_ts)
                model_name = LLM.model_config().get("model", "ai")
            else:
                decider = DummyDecider(random.Random(seed + slot * 9973))
                model_name = "dummy"

            runner = EpisodeRunner(
                decider, eid, use_ticks=False, costs=costs, fast_manage=fast_manage,
            )
            with prog_lock:
                state["active_steps"][eid] = 0
                state["live_usage"][eid] = (0, 0)
            _emit_progress("running", eid, 0)

            try:
                runner.begin(base_df, start_i - 1)
                j = start_i
                while not runner.done and j < len(base_df):
                    if stop_event is not None and stop_event.is_set():
                        return None
                    runner.feed(base_df, j)
                    j += 1
                    if runner.step % 4 == 0 or runner.done:
                        u = getattr(decider, "usage", None) or {}
                        with prog_lock:
                            state["active_steps"][eid] = min(runner.step, C.MAX_BARS)
                            state["live_usage"][eid] = (int(u.get("prompt", 0)), int(u.get("completion", 0)))
                        _emit_progress("running", eid, runner.step)
                if stop_event is not None and stop_event.is_set():
                    return None
                runner.finish_data_end()
                if runner.ep is None:
                    row = base_df.iloc[min(start_i, len(base_df) - 1)]
                    runner._make_ep(start_i, int(row["time"]), float(row["atr"]))
                    runner._finish("多次跳过无机会")

                ep = runner.ep
                ep_dict = dataclasses.asdict(ep)
                ep_dict["symbol"] = symbol.upper()
                try:
                    ep_dict["real_time_readable"] = dt.datetime.fromtimestamp(
                        ep.real_time_start, tz=dt.timezone.utc
                    ).strftime("%Y-%m-%d %H:%M UTC")
                except Exception:
                    ep_dict["real_time_readable"] = ""

                usage = getattr(decider, "usage", None) or {}
                amb_count, amb_rate = episode_ambiguity_stats(ep_dict)
                extra_meta = {
                    "model": model_name,
                    "decider": decider_kind,
                    "source": source,
                    "symbol": symbol.upper(),
                    "interval": interval,
                    "split": split,
                    "fast_manage": bool(fast_manage),
                    "use_cards": bool(use_cards and decider_kind == "ai"),
                    "prompt_tokens": usage.get("prompt", 0),
                    "completion_tokens": usage.get("completion", 0),
                    "calls": usage.get("calls", 0),
                    "ambiguous_bar_count": amb_count,
                    "ambiguous_bar_rate": round(amb_rate, 4),
                }
                try:
                    extra_meta["chart"] = _chart_data(base_df, ep)
                except Exception:
                    pass
                ep_dict["meta"] = extra_meta

                tb_labels = LAB.compute_labels(ep_dict, base_df)
                if tb_labels:
                    ep_dict["labels"] = tb_labels

                if save_output:
                    _save_enriched_episode(ep_dict, ep, extra_meta)

                added_cards = 0
                if evolve and split != "test":
                    extracted = CARDS.extract_cards_from_episode(ep_dict, base_df)
                    for c in extracted:
                        c["symbol"] = symbol.upper()
                        c["source"] = source
                        c["interval"] = interval
                    if extracted:
                        CARDS.save_cards(extracted)
                        added_cards = len(extracted)

                with prog_lock:
                    state["active_steps"].pop(eid, None)
                    state["live_usage"].pop(eid, None)
                    state["done_eps"] += 1
                    state["total_cards"] += added_cards
                    state["prompt_tokens"] += int(usage.get("prompt", 0))
                    state["completion_tokens"] += int(usage.get("completion", 0))
                    if ep.net_R is not None:
                        state["total_net_r"] += float(ep.net_R)
                        if ep.net_R > 0:
                            state["wins"] += 1
                        elif ep.net_R < 0:
                            state["losses"] += 1
                    done_now = state["done_eps"]
                    cards_now = state["total_cards"]
                    net_now = state["total_net_r"]
                    ordered_results[slot] = ep_dict

                r_txt = f"{ep.net_R:+.2f}R" if ep.net_R is not None else "—"
                c_txt = f" | +{added_cards}卡" if evolve else ""
                calls_txt = f" | {usage.get('calls', 0)}次调用" if decider_kind == "ai" else ""
                line_msg = (
                    f"[{done_now:02d}/{total_n:02d}] {eid} | {ep_dict['real_time_readable']} | "
                    f"{ep.cycle} | {ep.outcome} | 净R={r_txt}{c_txt}{calls_txt}"
                )
                _emit_progress("episode_done", eid, C.MAX_BARS, log_msg=line_msg)

                if verbose:
                    prog = _render_progress(
                        done_now, total_n,
                        added_cards=cards_now, net_r=net_now,
                        elapsed_s=time.monotonic() - started,
                    )
                    with prog_lock:
                        if sys.stderr.isatty():
                            sys.stderr.write("\r\033[K")
                            print(line_msg)
                            sys.stderr.write(prog)
                            sys.stderr.flush()
                        else:
                            print(f"{line_msg}   {prog}")
                return ep_dict
            finally:
                with prog_lock:
                    state["active_steps"].pop(eid, None)
                    state["live_usage"].pop(eid, None)

    if workers <= 1 or total_n <= 1:
        for slot, (start_i, eid) in enumerate(zip(indices, ep_ids)):
            if stop_event is not None and stop_event.is_set():
                break
            _run_one(slot, start_i, eid)
    else:
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="bt-worker") as pool:
            futures = [
                pool.submit(_run_one, slot, start_i, eid)
                for slot, (start_i, eid) in enumerate(zip(indices, ep_ids))
            ]
            for fut in as_completed(futures):
                fut.result()

    if verbose and sys.stderr.isatty():
        sys.stderr.write("\n")
        sys.stderr.flush()

    return [ordered_results[k] for k in sorted(ordered_results)]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="批量回测与经验卡自进化训练器")
    parser.add_argument("--symbol", default="BTCUSDT", help="交易对，默认 BTCUSDT")
    parser.add_argument("--interval", default="15m", choices=list(C.TF_PAIR.keys()),
                        help="主周期，默认 15m")
    parser.add_argument("--source", default="binance_spot", choices=["binance_spot", "binance"],
                        help="币安数据源：binance_spot（默认）或 binance")
    parser.add_argument("--base-path", type=Path, default=None, help="自定义主周期 Parquet 路径")
    parser.add_argument("--high-path", type=Path, default=None, help="自定义大周期 Parquet 路径")
    parser.add_argument("--auto-fetch", action="store_true",
                        help="本地缺少数据文件时自动从币安公开接口拉取")
    parser.add_argument("--days", type=int, default=180, help="自动拉取天数（配合 --auto-fetch），默认 180")
    parser.add_argument("--episodes", type=int, default=20, help="回测局数，默认 20")
    parser.add_argument("--decider", default="dummy", choices=["dummy", "ai"],
                        help="决策器：dummy（假 AI 基线）或 ai（OpenAI 兼容 LLM）")
    parser.add_argument("--mode", default="balanced", choices=["balanced", "walkforward", "random"],
                        help="抽样方式：balanced（按缺口定向补齐，默认）/ walkforward / random")
    parser.add_argument("--workers", type=int, default=None,
                        help="并发线程数（ai 模式默认 4，dummy 模式默认 1）")
    parser.add_argument("--fast-manage", action="store_true",
                        help="开启训练期智能降频（跳过无关键结构变化的冗余 hold 询问，提速 3~5x）")
    parser.add_argument("--stride", type=int, default=None, help="walkforward 步长（K 线根数）")
    parser.add_argument("--seed", type=int, default=42, help="随机种子，默认 42")
    parser.add_argument("--split", default="train", choices=["train", "test", "all"],
                        help="数据集切分：train / test / all，默认 train")
    parser.add_argument("--train-ratio", type=float, default=0.8, help="训练期时间占比，默认 0.8")
    parser.add_argument("--evolve", action="store_true",
                        help="启用自进化：每局结束后自动抽卡写入 knowledge/cards/（test 切分强制不写卡防泄漏）")
    parser.add_argument("--no-cards", action="store_true",
                        help="决策时不加载经验卡（用于有卡 vs 无卡消融对比）")
    parser.add_argument("--no-save", action="store_true", help="仅打印汇总，不写入 episodes/ 文件")
    parser.add_argument("--spread-bps", type=float, default=0.5, help="点差估计（bp），默认 0.5")
    parser.add_argument("--slippage-bps", type=float, default=1.5, help="单边滑点估计（bp），默认 1.5")
    parser.add_argument("--commission-bps", type=float, default=4.0,
                        help="单边手续费（bp，如币安合约 taker≈4bp），默认 4.0")
    parser.add_argument("--sync-viz", action="store_true", help="结束后同步 episodes 到 viz/ 供回放器查看")
    args = parser.parse_args(argv)

    workers = args.workers if args.workers is not None else (4 if args.decider == "ai" else 1)
    high_iv = C.TF_PAIR[args.interval]
    base_path = args.base_path or data_file_path(args.symbol, args.interval, args.source)
    high_path = args.high_path or data_file_path(args.symbol, high_iv, args.source)

    if not base_path.exists() or not high_path.exists():
        if args.auto_fetch:
            print(f"未找到本地历史数据，自动从币安拉取 {args.symbol.upper()}（近 {args.days} 天）...")
            base_path, high_path = fetch_pair(
                args.symbol, args.interval, days=args.days, source=args.source, show_progress=True,
            )
        else:
            raise SystemExit(
                f"缺少本地数据文件：\n  {base_path}\n  {high_path}\n"
                f"请先运行：python -m sim.fetch_binance --symbol {args.symbol.upper()} "
                f"--interval {args.interval} --days {args.days} --source {args.source}\n"
                f"或加上 --auto-fetch 参数自动拉取。"
            )

    if args.evolve and args.split == "test":
        print("[INFO] --split test 为样本外评估，已自动禁止写入经验卡以防数据泄漏。")

    base_df = load_bars_with_indicators(base_path, args.interval)
    high_df = load_bars_with_indicators(high_path, high_iv)
    costs = ExecutionCosts(
        spread=args.spread_bps,
        slippage=args.slippage_bps,
        commission=args.commission_bps,
    )

    episodes = run_batch(
        base_df,
        high_df,
        symbol=args.symbol,
        interval=args.interval,
        source=args.source,
        decider_kind=args.decider,
        n_episodes=args.episodes,
        mode=args.mode,
        seed=args.seed,
        split=args.split,
        train_ratio=args.train_ratio,
        stride=args.stride,
        evolve=args.evolve,
        use_cards=not args.no_cards,
        save_output=not args.no_save,
        costs=costs,
        workers=workers,
        fast_manage=args.fast_manage,
    )

    if args.sync_viz and not args.no_save:
        from viz.serve import sync as sync_viz
        sync_viz()

    print()
    print(format_report(summarize_episodes(episodes, include_cards=True)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
