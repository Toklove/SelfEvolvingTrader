"""Automated Out-of-Sample Ablation & Multi-Model Benchmark CLI.

Generates GitHub-ready Markdown comparison tables and dark cyber-glass SVG
equity curves with zero external plotting dependencies.

Usage:
    # 1) Run paired out-of-sample A/B ablation (No Cards vs. With Cards)
    trader-benchmark --symbol BTCUSDT --interval 15m --episodes 20 --decider ai \
        --split test --seed 42 --auto-fetch --out-dir benchmark_out

    # 2) Compare arbitrary saved episode directories (e.g., multi-LLM benchmark)
    trader-benchmark --compare "Baseline (No Cards)=./runs/base" \
        "Evolved (With Cards)=./runs/evolved" --out-dir benchmark_out
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from html import escape
import json
import math
import random
import re
from pathlib import Path
from typing import Any

from . import config as C
from .engine import ExecutionCosts
from .fetch_binance import data_file_path, fetch_pair, load_bars_with_indicators
from .report import load_episodes, summarize_episodes
from .runner import episode_ambiguity_stats, run_batch


PALETTE = [
    "#5eead4",  # teal accent (primary / evolved)
    "#94a3b8",  # slate (baseline)
    "#38bdf8",  # sky blue
    "#a78bfa",  # violet
    "#fbbf24",  # amber
    "#fb7185",  # rose
]


@dataclass
class BenchmarkSeries:
    label: str
    episodes: list[dict[str, Any]]
    summary: dict[str, Any]
    equity_curve: list[float]
    est_cost_usd: float


def extract_equity_curve(episodes: list[dict[str, Any]]) -> list[float]:
    """Return cumulative net_R curve starting at 0.0 across traded episodes."""
    curve = [0.0]
    acc = 0.0
    for ep in episodes:
        r = ep.get("net_R")
        if r is None:
            r = ep.get("result_R")
        if r is not None and math.isfinite(float(r)):
            acc += float(r)
            curve.append(round(acc, 4))
    return curve


def _episode_finite_R(ep: dict[str, Any]) -> float | None:
    r = ep.get("net_R")
    if r is None:
        r = ep.get("result_R")
    if r is None:
        return None
    try:
        val = float(r)
    except (TypeError, ValueError):
        return None
    return val if math.isfinite(val) else None


def series_returns(episodes: list[dict[str, Any]]) -> list[float]:
    return [r for ep in episodes if (r := _episode_finite_R(ep)) is not None]


def _episode_seed(ep: dict[str, Any]) -> Any:
    for key in ("seed", "_seed", "_bench_seed"):
        if ep.get(key) is not None:
            return ep.get(key)
    meta = ep.get("meta") or {}
    if isinstance(meta, dict) and meta.get("seed") is not None:
        return meta.get("seed")
    return None


def _episode_pair_keys(episodes: list[dict[str, Any]]) -> list[tuple]:
    """Stable per-episode key: (seed, episode_id, occurrence) or positional fallback."""
    seen: dict[tuple, int] = {}
    keys: list[tuple] = []
    for idx, ep in enumerate(episodes):
        if not isinstance(ep, dict):
            keys.append(("__index__", idx))
            continue
        eid = str(ep.get("episode_id") or "")
        seed = _episode_seed(ep)
        if eid:
            base_key = (seed, eid)
            occ = seen.get(base_key, 0)
            seen[base_key] = occ + 1
            keys.append((seed, eid, occ))
        else:
            keys.append(("__index__", idx))
    return keys


def _paired_deltas(base_episodes: list[dict[str, Any]],
                   candidate_episodes: list[dict[str, Any]]) -> list[float]:
    """Pair episodes by (seed, episode_id, occurrence); include only pairs finite on BOTH sides.

    Never filters one side independently before zipping (which would shift all subsequent
    pairs when an episode has None/NaN net_R). Falls back to raw positional zip only when
    no episode keys overlap (e.g. --compare directories with arbitrary distinct IDs).
    """
    base_keys = _episode_pair_keys(base_episodes)
    cand_keys = _episode_pair_keys(candidate_episodes)
    cand_by_key = {key: _episode_finite_R(ep) for key, ep in zip(cand_keys, candidate_episodes)}
    if set(base_keys) & set(cand_by_key):
        deltas: list[float] = []
        for key, base_ep in zip(base_keys, base_episodes):
            if key not in cand_by_key:
                continue
            base_r = _episode_finite_R(base_ep)
            cand_r = cand_by_key[key]
            if base_r is None or cand_r is None:
                continue
            deltas.append(cand_r - base_r)
        return deltas
    # Positional fallback: iterate raw pairs BEFORE filtering so one missing/NaN side
    # drops only that exact pair instead of misaligning all following episodes.
    deltas = []
    for base_ep, cand_ep in zip(base_episodes, candidate_episodes):
        base_r = _episode_finite_R(base_ep)
        cand_r = _episode_finite_R(cand_ep)
        if base_r is None or cand_r is None:
            continue
        deltas.append(cand_r - base_r)
    return deltas


def bootstrap_ci95(deltas: list[float], *, n_boot: int = 2000, seed: int = 20260410) -> tuple[float | None, float | None]:
    if not deltas:
        return None, None
    n = len(deltas)
    if n_boot <= 0:
        return None, None
    rng = random.Random(seed)
    means = []
    for _ in range(n_boot):
        total = 0.0
        for _ in range(n):
            total += deltas[rng.randrange(n)]
        means.append(total / n)
    means.sort()
    lo_idx = int(0.025 * (len(means) - 1))
    hi_idx = int(0.975 * (len(means) - 1))
    return means[lo_idx], means[hi_idx]


def paired_permutation_pvalue(deltas: list[float], *, max_exact_n: int = 14,
                              n_resamples: int = 4000, seed: int = 20260411) -> float | None:
    """Two-sided paired sign-flip permutation p-value for mean delta != 0."""
    n = len(deltas)
    if n == 0:
        return None
    obs = abs(sum(deltas) / n)
    eps = 1e-12
    if n <= max_exact_n:
        extreme = 0
        total = 1 << n
        for mask in range(total):
            s = 0.0
            for i, d in enumerate(deltas):
                s += d if (mask >> i) & 1 else -d
            if abs(s / n) >= obs - eps:
                extreme += 1
        return extreme / total
    rng = random.Random(seed)
    extreme = 0
    for _ in range(n_resamples):
        s = 0.0
        for d in deltas:
            s += d if rng.random() < 0.5 else -d
        if abs(s / n) >= obs - eps:
            extreme += 1
    return (extreme + 1) / (n_resamples + 1)


def paired_comparison_stats(base_episodes: list[dict[str, Any]],
                            candidate_episodes: list[dict[str, Any]] | None = None, *,
                            base_label: str = "Baseline",
                            candidate_label: str = "Candidate",
                            min_samples: int = 5,
                            n_boot: int = 2000) -> dict[str, Any]:
    """Paired bootstrap 95% CI + two-sided sign/permutation test for A/B delta R."""
    if candidate_episodes is None:
        # Allow passing precomputed deltas via a list of floats
        deltas = [float(x) for x in base_episodes if isinstance(x, (int, float))]
    else:
        deltas = _paired_deltas(base_episodes, candidate_episodes)
    n = len(deltas)
    delta_mean = (sum(deltas) / n) if n else 0.0
    ci_low, ci_high = bootstrap_ci95(deltas, n_boot=n_boot)
    p_value = paired_permutation_pvalue(deltas)
    insufficient = n < min_samples
    if n == 0 or ci_low is None or ci_high is None or p_value is None:
        significant = False
    else:
        ci_excludes_zero = (ci_low > 0 and ci_high > 0) or (ci_low < 0 and ci_high < 0)
        significant = (not insufficient) and ci_excludes_zero and (p_value < 0.05)
    return {
        "baseline": base_label,
        "candidate": candidate_label,
        "n": n,
        "n_pairs": n,
        "delta_mean_R": None if n == 0 else round(delta_mean, 6),
        "ci95_low": None if ci_low is None else round(ci_low, 6),
        "ci95_high": None if ci_high is None else round(ci_high, 6),
        "p_value": None if p_value is None else round(p_value, 6),
        "significant_95": bool(significant),
        "insufficient_samples": bool(insufficient),
        "test": "two-sided paired sign-permutation; bootstrap percentile 95% CI",
    }


def _series_ambiguity(episodes: list[dict[str, Any]]) -> tuple[int, float, int]:
    total_count = 0
    exit_total = 0
    trades = 0
    for ep in episodes:
        count, _rate = episode_ambiguity_stats(ep)
        steps = ep.get("steps") or []
        exits = sum(1 for s in steps if isinstance(s, dict)
                    and (s.get("decision") or {}).get("action") == "auto_exit")
        total_count += max(0, int(count))
        exit_total += max(0, exits)
        if _episode_finite_R(ep) is not None:
            trades += 1
    denom = trades or len(episodes) or 1
    return total_count, total_count / max(1, denom), exit_total


def build_series(
    label: str,
    episodes: list[dict[str, Any]],
    *,
    input_price_per_1m: float = 0.15,
    output_price_per_1m: float = 0.60,
) -> BenchmarkSeries:
    summary = summarize_episodes(episodes, include_cards=False)
    usage = summary.get("llm_usage") or {}
    est_cost = (
        (usage.get("prompt_tokens", 0) / 1_000_000.0) * input_price_per_1m
        + (usage.get("completion_tokens", 0) / 1_000_000.0) * output_price_per_1m
    )
    amb_count, amb_rate, _ = _series_ambiguity(episodes)
    summary = dict(summary)
    summary["ambiguous_bar_count"] = int(amb_count)
    summary["ambiguous_bar_rate"] = round(amb_rate, 4)
    return BenchmarkSeries(
        label=label,
        episodes=episodes,
        summary=summary,
        equity_curve=extract_equity_curve(episodes),
        est_cost_usd=round(est_cost, 4),
    )


def _fmt_pf(val: float | None) -> str:
    return "∞" if val is None else f"{val:.2f}"


def format_markdown_table(
    series_list: list[BenchmarkSeries],
    *,
    title: str = "Out-of-Sample Benchmark & Ablation Comparison",
    subtitle: str = "",
) -> str:
    """Render a clean GitHub Flavored Markdown comparison table."""
    lines = [f"## {title}", ""]
    if subtitle:
        lines.extend([f"*{subtitle}*", ""])

    lines.append(
        "| Variant | Episodes (Traded) | Win Rate | Avg Net R | Total Net R | Profit Factor | Max DD (R) | Friction Drag | Ambiguous SL-first Bars | Tokens (Est. USD) |"
    )
    lines.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|")

    for s in series_list:
        m = s.summary
        usage = m.get("llm_usage") or {}
        toks = usage.get("prompt_tokens", 0) + usage.get("completion_tokens", 0)
        tok_txt = f"{toks:,} (${s.est_cost_usd:.3f})" if toks else "0 ($0.000)"
        amb_count = int(m.get("ambiguous_bar_count", 0) or 0)
        amb_rate = float(m.get("ambiguous_bar_rate", 0.0) or 0.0)
        lines.append(
            f"| **{s.label}** "
            f"| {m['episodes_total']} ({m['traded_count']}) "
            f"| {m['win_rate'] * 100:.1f}% "
            f"| {m['mean_net_R']:+.3f}R "
            f"| **{m['total_net_R']:+.2f}R** "
            f"| {_fmt_pf(m['profit_factor'])} "
            f"| -{m['max_drawdown_R']:.2f}R "
            f"| -{m['total_cost_R']:.2f}R "
            f"| {amb_count} ({amb_rate * 100:.1f}%) "
            f"| {tok_txt} |"
        )

    if len(series_list) == 2:
        base, cand = series_list[0].summary, series_list[1].summary
        d_wr = (cand["win_rate"] - base["win_rate"]) * 100.0
        d_avg = cand["mean_net_R"] - base["mean_net_R"]
        d_tot = cand["total_net_R"] - base["total_net_R"]
        d_dd = cand["max_drawdown_R"] - base["max_drawdown_R"]
        if base["profit_factor"] is not None and cand["profit_factor"] is not None:
            d_pf = f"{cand['profit_factor'] - base['profit_factor']:+.2f}"
        else:
            d_pf = "—"
        lines.append(
            f"| **Δ ({series_list[1].label} vs. {series_list[0].label})** "
            f"| — | {d_wr:+.1f} pp | {d_avg:+.3f}R | **{d_tot:+.2f}R** | {d_pf} | {d_dd:+.2f}R | — | — | — |"
        )

    lines.extend(["", "### Statistical Rigor & Intrabar Tie Ambiguity", ""])
    for s in series_list:
        m = s.summary
        lines.append(
            f"- **{s.label}** — `ambiguous_bar_count`={int(m.get('ambiguous_bar_count', 0) or 0)}, "
            f"`ambiguous_bar_rate`={float(m.get('ambiguous_bar_rate', 0.0) or 0.0):.4f} "
            f"(same-bar SL/TP both touched; SL-first default sensitivity)"
        )
    if len(series_list) == 2:
        stats = paired_comparison_stats(series_list[0].episodes, series_list[1].episodes,
                                        base_label=series_list[0].label,
                                        candidate_label=series_list[1].label)
        lines.append("")
        delta_txt = ("N/A" if stats.get("n_pairs", stats["n"]) == 0 or stats["delta_mean_R"] is None
                     else f"{stats['delta_mean_R']:+.4f}R")
        lines.append(
            f"- Paired A/B comparison ({stats['candidate']} − {stats['baseline']}): "
            f"`n_pairs`={stats['n']}, `delta_mean_R`={delta_txt}"
        )
        if stats["ci95_low"] is not None and stats["ci95_high"] is not None:
            lines.append(
                f"- Paired bootstrap 95% CI: `ci95_low`={stats['ci95_low']:+.4f}R, "
                f"`ci95_high`={stats['ci95_high']:+.4f}R"
            )
        elif stats.get("n_pairs", stats["n"]) == 0:
            lines.append("- Paired bootstrap 95% CI: `ci95_low`=N/A, `ci95_high`=N/A")
        if stats["p_value"] is not None:
            lines.append(f"- Two-sided paired sign/permutation test `p_value`={stats['p_value']:.4f}")
        elif stats.get("n_pairs", stats["n"]) == 0:
            lines.append("- Two-sided paired sign/permutation test `p_value`=N/A")
        if stats["insufficient_samples"]:
            lines.append("- `insufficient_samples`: true (n < 5) — treat delta R and significance as exploratory")
        lines.append(
            f"- `significant_95`: {str(bool(stats['significant_95'])).lower()} "
            f"(requires n ≥ 5, 95% CI excluding 0, and p < 0.05)"
        )

    lines.append("")
    return "\n".join(lines)


def render_equity_svg(
    series_list: list[BenchmarkSeries],
    *,
    title: str = "Cumulative Net Return (R) — Out-of-Sample Comparison",
    width: int = 860,
    height: int = 380,
) -> str:
    """Render a self-contained dark cyber-glass SVG equity curve chart (zero external deps)."""
    pad_l, pad_r, pad_t, pad_b = 64, 188, 56, 48
    plot_w = width - pad_l - pad_r
    plot_h = height - pad_t - pad_b

    all_vals = [v for s in series_list for v in s.equity_curve] or [0.0]
    y_min = min(all_vals + [0.0])
    y_max = max(all_vals + [0.0])
    span = max(1.0, y_max - y_min)
    y_min -= span * 0.12
    y_max += span * 0.14
    max_x = max((len(s.equity_curve) - 1 for s in series_list), default=1)
    max_x = max(1, max_x)

    def sx(idx: int) -> float:
        return pad_l + (idx / max_x) * plot_w

    def sy(val: float) -> float:
        return pad_t + (1.0 - (val - y_min) / (y_max - y_min)) * plot_h

    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" width="{width}" height="{height}">',
        "<defs>",
        '  <linearGradient id="bg" x1="0" y1="0" x2="1" y2="1">',
        '    <stop offset="0%" stop-color="#090f1a"/>',
        '    <stop offset="100%" stop-color="#050811"/>',
        "  </linearGradient>",
        "</defs>",
        f'<rect width="{width}" height="{height}" rx="14" fill="url(#bg)" stroke="#1e2f44" stroke-width="1.2"/>',
        f'<text x="{pad_l}" y="32" fill="#e8edf4" font-family="ui-sans-serif,system-ui,sans-serif" font-size="15" font-weight="700">{escape(title)}</text>',
    ]

    # Horizontal gridlines + Y labels
    grid_steps = 5
    for g in range(grid_steps + 1):
        v = y_min + (y_max - y_min) * (g / grid_steps)
        yy = sy(v)
        parts.append(f'<line x1="{pad_l}" y1="{yy:.1f}" x2="{width - pad_r}" y2="{yy:.1f}" stroke="#162336" stroke-width="1"/>')
        parts.append(
            f'<text x="{pad_l - 10}" y="{yy + 4:.1f}" text-anchor="end" fill="#7a8a9e" '
            f'font-family="ui-monospace,Consolas,monospace" font-size="11">{v:+.1f}R</text>'
        )

    # Zero baseline
    y0 = sy(0.0)
    parts.append(
        f'<line x1="{pad_l}" y1="{y0:.1f}" x2="{width - pad_r}" y2="{y0:.1f}" '
        f'stroke="#334b66" stroke-width="1.2" stroke-dasharray="5 4"/>'
    )

    # X axis ticks
    tick_step = max(1, math.ceil(max_x / 8))
    for x in range(0, max_x + 1, tick_step):
        xx = sx(x)
        parts.append(
            f'<text x="{xx:.1f}" y="{height - 20}" text-anchor="middle" fill="#7a8a9e" '
            f'font-family="ui-monospace,Consolas,monospace" font-size="11">#{x}</text>'
        )
    parts.append(
        f'<text x="{pad_l + plot_w / 2:.1f}" y="{height - 6}" text-anchor="middle" fill="#64748b" '
        f'font-family="ui-sans-serif,system-ui,sans-serif" font-size="10.5">Traded Episode Index</text>'
    )

    # Series polylines + legend
    for idx, s in enumerate(series_list):
        color = PALETTE[idx % len(PALETTE)]
        pts = " ".join(f"{sx(i):.1f},{sy(v):.1f}" for i, v in enumerate(s.equity_curve))
        dash = ' stroke-dasharray="6 4"' if idx == 0 and len(series_list) == 2 else ""
        # Pick primary teal for the evolved curve when 2 series (baseline=slate, evolved=teal)
        if len(series_list) == 2:
            color = "#94a3b8" if idx == 0 else "#5eead4"
        parts.append(
            f'<polyline fill="none" stroke="{color}" stroke-width="2.4" stroke-linejoin="round" '
            f'stroke-linecap="round"{dash} points="{pts}"/>'
        )
        end_x = sx(len(s.equity_curve) - 1)
        end_y = sy(s.equity_curve[-1])
        parts.append(f'<circle cx="{end_x:.1f}" cy="{end_y:.1f}" r="4" fill="{color}" stroke="#050811" stroke-width="1.5"/>')

        # Right-hand legend item
        ly = pad_t + 16 + idx * 46
        lx = width - pad_r + 16
        parts.append(f'<line x1="{lx}" y1="{ly}" x2="{lx + 20}" y2="{ly}" stroke="{color}" stroke-width="2.6"{dash}/>')
        parts.append(
            f'<text x="{lx + 26}" y="{ly + 4}" fill="#e8edf4" font-family="ui-sans-serif,system-ui,sans-serif" '
            f'font-size="11.5" font-weight="600">{escape(s.label[:26])}</text>'
        )
        parts.append(
            f'<text x="{lx + 26}" y="{ly + 19}" fill="{color}" font-family="ui-monospace,Consolas,monospace" '
            f'font-size="11">{s.equity_curve[-1]:+.2f}R · WR {s.summary["win_rate"]*100:.0f}%</text>'
        )

    parts.append("</svg>")
    return "\n".join(parts)


def write_benchmark_artifacts(
    series_list: list[BenchmarkSeries],
    out_dir: Path,
    *,
    title: str = "Out-of-Sample Benchmark & Ablation Comparison",
    subtitle: str = "",
) -> dict[str, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    md_path = out_dir / "benchmark_report.md"
    svg_path = out_dir / "benchmark_equity.svg"
    json_path = out_dir / "benchmark_summary.json"

    md_text = format_markdown_table(series_list, title=title, subtitle=subtitle)
    md_text += f"\n![Equity Curve]({svg_path.name})\n"
    md_path.write_text(md_text, encoding="utf-8")

    svg_text = render_equity_svg(series_list, title=title)
    svg_path.write_text(svg_text, encoding="utf-8")

    payload = {
        "title": title,
        "subtitle": subtitle,
        "series": [
            {
                "label": s.label,
                "est_cost_usd": s.est_cost_usd,
                "equity_curve": s.equity_curve,
                "ambiguous_bar_count": int(s.summary.get("ambiguous_bar_count", 0) or 0),
                "ambiguous_bar_rate": float(s.summary.get("ambiguous_bar_rate", 0.0) or 0.0),
                "summary": s.summary,
            }
            for s in series_list
        ],
    }
    stats = None
    if len(series_list) == 2:
        stats = paired_comparison_stats(
            series_list[0].episodes, series_list[1].episodes,
            base_label=series_list[0].label, candidate_label=series_list[1].label,
        )
        payload["statistics"] = stats
        payload["comparison"] = dict(stats)
        # Also expose top-level convenience keys for machine readers
        for key in ("delta_mean_R", "ci95_low", "ci95_high", "p_value",
                    "significant_95", "insufficient_samples", "n_pairs"):
            payload[key] = stats[key]
    elif len(series_list) > 2:
        payload["statistics"] = {"comparisons": [
            paired_comparison_stats(
                series_list[0].episodes, s.episodes,
                base_label=series_list[0].label, candidate_label=s.label,
            )
            for s in series_list[1:]
        ]}
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"markdown": md_path, "svg": svg_path, "json": json_path}


def _parse_pack_ids(raw: Any) -> list[str]:
    parts = re.split(r"[,\s]+", str(raw).strip()) if isinstance(raw, str) else [str(x) for x in raw]
    ids: list[str] = []
    for part in parts:
        pid = str(part).strip().lower()
        if pid and pid not in ids:
            ids.append(pid)
    return ids


def _validate_pack_ids(ids: list[str]) -> None:
    from . import packs as PACKS
    valid = PACKS.pack_ids()
    unknown = [pid for pid in ids if PACKS.load_strategy_pack(pid) is None]
    if unknown:
        raise ValueError(
            f"Unknown strategy pack id(s): {', '.join(unknown)}. "
            f"Valid pack IDs: {', '.join(valid)}"
        )


def compare_packs(
    pack_ids: list[str] | str,
    base_df: Any = None,
    high_df: Any = None,
    *,
    episodes_by_pack: dict[str, list[dict[str, Any]]] | None = None,
    seeds: list[int] | None = None,
    seed: int = 42,
    n_episodes: int = 5,
    mode: str = "walkforward",
    split: str = "test",
    decider_kind: str = "dummy",
    symbol: str = "BTCUSDT",
    interval: str = "15m",
    source: str = "binance_spot",
    costs: ExecutionCosts | None = None,
    workers: int = 1,
    use_cards: bool = False,
    input_price_per_1m: float = 0.15,
    output_price_per_1m: float = 0.60,
    verbose: bool = False,
) -> dict[str, Any]:
    """Run head-to-head strategy-pack ablation on identical paired windows.

    Baseline is ``pack_ids[0]``; each remaining pack is paired via
    ``paired_comparison_stats`` (multi-seed bootstrap 95% CI, two-sided
    sign-permutation p-value, same-bar ambiguity). ``episodes_by_pack`` allows
    injecting precomputed episodes for offline analysis/tests.
    """
    ids = _parse_pack_ids(pack_ids)
    if len(ids) < 2:
        raise ValueError("compare_packs requires at least two distinct pack ids")
    _validate_pack_ids(ids)
    run_seeds = list(seeds) if seeds else [int(seed)]
    injected = episodes_by_pack or {}
    series_list: list[BenchmarkSeries] = []
    for pid in ids:
        if pid in injected:
            eps = list(injected[pid])
        else:
            if base_df is None or high_df is None:
                raise ValueError(f"missing data frames for pack {pid!r}")
            eps = []
            prev_pack = getattr(C, "STRATEGY_PACK", "al-brooks-pa")
            try:
                C.STRATEGY_PACK = pid
                for run_seed in run_seeds:
                    run = run_batch(
                        base_df, high_df, symbol=symbol, interval=interval, source=source,
                        decider_kind=decider_kind, n_episodes=n_episodes, mode=mode,
                        seed=run_seed, split=split, evolve=False, use_cards=use_cards,
                        save_output=False, costs=costs, workers=workers, verbose=verbose,
                    )
                    for ep in run:
                        if isinstance(ep, dict):
                            ep.setdefault("meta", {})
                            if isinstance(ep["meta"], dict):
                                ep["meta"]["seed"] = run_seed
                                ep["meta"]["strategy_pack"] = pid
                    eps.extend(run)
            finally:
                C.STRATEGY_PACK = prev_pack
        series_list.append(build_series(
            pid, eps,
            input_price_per_1m=input_price_per_1m,
            output_price_per_1m=output_price_per_1m,
        ))
    base = series_list[0]
    comparisons: list[dict[str, Any]] = []
    for cand in series_list[1:]:
        stats = paired_comparison_stats(
            base.episodes, cand.episodes,
            base_label=base.label, candidate_label=cand.label,
        )
        stats["baseline_pack"] = base.label
        stats["candidate_pack"] = cand.label
        stats["baseline_ambiguous_bar_count"] = int(base.summary.get("ambiguous_bar_count", 0) or 0)
        stats["candidate_ambiguous_bar_count"] = int(cand.summary.get("ambiguous_bar_count", 0) or 0)
        stats["baseline_ambiguous_bar_rate"] = float(base.summary.get("ambiguous_bar_rate", 0.0) or 0.0)
        stats["candidate_ambiguous_bar_rate"] = float(cand.summary.get("ambiguous_bar_rate", 0.0) or 0.0)
        comparisons.append(stats)
    return {
        "baseline_pack": base.label,
        "packs": ids,
        "series": series_list,
        "comparisons": comparisons,
    }


def format_compare_packs_markdown(
    series_list: list[BenchmarkSeries],
    comparisons: list[dict[str, Any]],
    *,
    title: str = "Strategy Pack Head-to-Head Ablation",
    subtitle: str = "",
) -> str:
    lines = [format_markdown_table(series_list, title=title, subtitle=subtitle).rstrip(), ""]
    lines.extend([
        "### Head-to-Head Pack Comparison vs. Baseline",
        "",
        "| Candidate Pack | Paired Windows | Δ Mean R | 95% CI Low (`ci95_low`) | 95% CI High (`ci95_high`) | p-value (`p_value`) | Significant 95% | Ambiguous SL-first Bars |",
        "|---|---:|---:|---:|---:|---:|:---:|---:|",
    ])
    by_label = {s.label: s for s in series_list}
    for c in comparisons:
        cand = by_label.get(c["candidate"])
        amb_count = int(cand.summary.get("ambiguous_bar_count", 0) or 0) if cand else 0
        amb_rate = float(cand.summary.get("ambiguous_bar_rate", 0.0) or 0.0) if cand else 0.0
        zero = int(c.get("n_pairs") or 0) == 0
        if zero:
            delta_txt = ci_lo = ci_hi = pval = "N/A"
        else:
            delta_txt = "N/A" if c["delta_mean_R"] is None else f"{c['delta_mean_R']:+.4f}R"
            ci_lo = "—" if c["ci95_low"] is None else f"{c['ci95_low']:+.4f}R"
            ci_hi = "—" if c["ci95_high"] is None else f"{c['ci95_high']:+.4f}R"
            pval = "N/A" if c["p_value"] is None else f"{c['p_value']:.4f}"
        lines.append(
            f"| **{c['candidate']}** | {c['n_pairs']} | {delta_txt} "
            f"| {ci_lo} | {ci_hi} | {pval} | {str(bool(c['significant_95'])).lower()} "
            f"| {amb_count} ({amb_rate * 100:.1f}%) |"
        )
    lines.extend(["", (
        f"- Baseline pack: **{series_list[0].label}**. All deltas are candidate − baseline on "
        "identical paired windows via `paired_comparison_stats` (two-sided paired sign-permutation; "
        "bootstrap percentile 95% CI)."
    )])
    if any(c.get("insufficient_samples") for c in comparisons):
        lines.append("- `insufficient_samples`: true for at least one candidate (n < 5) — treat as exploratory.")
    lines.append("")
    return "\n".join(lines)


def write_compare_packs_artifacts(
    series_list: list[BenchmarkSeries],
    comparisons: list[dict[str, Any]],
    out_dir: Path,
    *,
    title: str = "Strategy Pack Head-to-Head Ablation",
    subtitle: str = "",
) -> dict[str, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    md_path = out_dir / "benchmark_report.md"
    svg_path = out_dir / "benchmark_equity.svg"
    json_path = out_dir / "benchmark_summary.json"
    md_text = format_compare_packs_markdown(series_list, comparisons, title=title, subtitle=subtitle)
    md_text += f"\n![Equity Curve]({svg_path.name})\n"
    md_path.write_text(md_text, encoding="utf-8")
    svg_path.write_text(render_equity_svg(series_list, title=title), encoding="utf-8")
    payload: dict[str, Any] = {
        "title": title,
        "subtitle": subtitle,
        "mode": "compare_packs",
        "baseline_pack": series_list[0].label if series_list else None,
        "packs": [s.label for s in series_list],
        "series": [
            {
                "pack_id": s.label,
                "label": s.label,
                "est_cost_usd": s.est_cost_usd,
                "equity_curve": s.equity_curve,
                "ambiguous_bar_count": int(s.summary.get("ambiguous_bar_count", 0) or 0),
                "ambiguous_bar_rate": float(s.summary.get("ambiguous_bar_rate", 0.0) or 0.0),
                "summary": s.summary,
            }
            for s in series_list
        ],
        "comparisons": comparisons,
        "statistics": {"baseline": series_list[0].label if series_list else None,
                       "comparisons": comparisons},
    }
    if len(comparisons) == 1:
        payload["comparison"] = dict(comparisons[0])
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"markdown": md_path, "svg": svg_path, "json": json_path}


def _resolve_cli_seeds(seeds_arg: str | None, base_seed: int, repeats: int = 1) -> list[int]:
    if seeds_arg is not None and str(seeds_arg).strip():
        vals: list[int] = []
        for part in re.split(r"[,\s]+", str(seeds_arg).strip()):
            if not part:
                continue
            try:
                vals.append(int(part))
            except ValueError as exc:
                raise ValueError(f"Invalid seed {part!r}; use comma-separated integers, e.g. --seeds 42,43,44") from exc
        if not vals:
            raise ValueError("--seeds must contain at least one integer seed")
        return list(dict.fromkeys(vals))
    n = max(1, int(repeats or 1))
    return [int(base_seed) + i for i in range(n)]


def _parse_compare_specs(specs: list[str]) -> list[tuple[str, Path]]:
    out: list[tuple[str, Path]] = []
    for raw in specs:
        if "=" not in raw:
            raise ValueError(f"--compare entries must be 'Label=/path/to/dir', got: {raw!r}")
        label, path_str = raw.split("=", 1)
        out.append((label.strip(), Path(path_str.strip())))
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Out-of-Sample Ablation & Multi-Model Benchmark Runner")
    parser.add_argument("--compare", nargs="+", default=None,
                        help="Compare saved episode folders as 'Label=path' pairs (skips running new backtests)")
    parser.add_argument("--compare-packs", default=None,
                        help="Head-to-head strategy pack ablation on identical paired windows, "
                             "e.g. --compare-packs al-brooks-pa,ict-smc,wyckoff,chanlun")
    parser.add_argument("--symbol", default="BTCUSDT")
    parser.add_argument("--interval", default="15m", choices=list(C.TF_PAIR.keys()))
    parser.add_argument("--source", default="binance_spot", choices=["binance_spot", "binance"])
    parser.add_argument("--base-path", type=Path, default=None)
    parser.add_argument("--high-path", type=Path, default=None)
    parser.add_argument("--auto-fetch", action="store_true")
    parser.add_argument("--days", type=int, default=180)
    parser.add_argument("--episodes", type=int, default=15)
    parser.add_argument("--decider", default="ai", choices=["ai", "dummy"])
    parser.add_argument("--mode", default="walkforward", choices=["balanced", "walkforward", "random"])
    parser.add_argument("--split", default="test", choices=["test", "train", "all"])
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--seeds", default=None,
                        help="Comma-separated seeds for multi-seed paired evaluation, e.g. --seeds 42,43,44")
    parser.add_argument("--repeats", type=int, default=1,
                        help="Repeat evaluation with consecutive seeds starting at --seed (single-seed default: 1)")
    parser.add_argument("--workers", type=int, default=None)
    parser.add_argument("--spread-bps", type=float, default=0.5)
    parser.add_argument("--slippage-bps", type=float, default=1.5)
    parser.add_argument("--commission-bps", type=float, default=4.0)
    parser.add_argument("--input-price", type=float, default=0.15, help="Input token price ($/1M)")
    parser.add_argument("--output-price", type=float, default=0.60, help="Output token price ($/1M)")
    parser.add_argument("--out-dir", type=Path, default=Path("benchmark_out"))
    args = parser.parse_args(argv)

    if args.compare_packs:
        pack_ids = _parse_pack_ids(args.compare_packs)
        if len(pack_ids) < 2:
            raise SystemExit("--compare-packs requires at least two distinct pack IDs")
        try:
            _validate_pack_ids(pack_ids)
        except ValueError as exc:
            raise SystemExit(str(exc))
        high_iv = C.TF_PAIR[args.interval]
        base_path = args.base_path or data_file_path(args.symbol, args.interval, args.source)
        high_path = args.high_path or data_file_path(args.symbol, high_iv, args.source)
        if not base_path.exists() or not high_path.exists():
            if args.auto_fetch:
                base_path, high_path = fetch_pair(
                    args.symbol, args.interval, days=args.days, source=args.source, show_progress=True,
                )
            else:
                raise SystemExit(f"Missing historical data files: {base_path} / {high_path}. Pass --auto-fetch.")
        base_df = load_bars_with_indicators(base_path, args.interval)
        high_df = load_bars_with_indicators(high_path, high_iv)
        costs = ExecutionCosts(spread=args.spread_bps, slippage=args.slippage_bps, commission=args.commission_bps)
        workers = args.workers if args.workers is not None else (4 if args.decider == "ai" else 1)
        try:
            seeds = _resolve_cli_seeds(args.seeds, args.seed, args.repeats)
        except ValueError as exc:
            raise SystemExit(str(exc))
        print(f"[Pack Ablation] Comparing packs {', '.join(pack_ids)} on {args.symbol} {args.interval} ({args.split})...")
        result = compare_packs(
            pack_ids, base_df, high_df, seeds=seeds, n_episodes=args.episodes,
            mode=args.mode, split=args.split, decider_kind=args.decider,
            symbol=args.symbol, interval=args.interval, source=args.source,
            costs=costs, workers=workers,
            input_price_per_1m=args.input_price, output_price_per_1m=args.output_price,
            verbose=True,
        )
        title = f"{args.symbol.upper()} {args.interval} Strategy Pack Head-to-Head ({args.split})"
        seed_txt = f"seeds={','.join(str(s) for s in seeds)}" if len(seeds) > 1 else f"seed={seeds[0]}"
        subtitle = (
            f"baseline={pack_ids[0]} · split={args.split} · mode={args.mode} · {seed_txt} · "
            f"friction={args.spread_bps}/{args.slippage_bps}/{args.commission_bps} bps (spread/slip/fee)"
        )
        files = write_compare_packs_artifacts(
            result["series"], result["comparisons"], args.out_dir, title=title, subtitle=subtitle,
        )
        print()
        print(files["markdown"].read_text(encoding="utf-8"))
        print(f"Saved artifacts:\n  Markdown : {files['markdown']}\n  SVG Chart: {files['svg']}\n  JSON     : {files['json']}")
        return 0

    if args.compare:
        specs = _parse_compare_specs(args.compare)
        series_list = [
            build_series(
                label,
                load_episodes(folder),
                input_price_per_1m=args.input_price,
                output_price_per_1m=args.output_price,
            )
            for label, folder in specs
        ]
        title = "Multi-Run Benchmark Comparison"
        subtitle = f"Aggregated from {len(specs)} saved episode directories"
    else:
        high_iv = C.TF_PAIR[args.interval]
        base_path = args.base_path or data_file_path(args.symbol, args.interval, args.source)
        high_path = args.high_path or data_file_path(args.symbol, high_iv, args.source)
        if not base_path.exists() or not high_path.exists():
            if args.auto_fetch:
                base_path, high_path = fetch_pair(
                    args.symbol, args.interval, days=args.days, source=args.source, show_progress=True,
                )
            else:
                raise SystemExit(f"Missing historical data files: {base_path} / {high_path}. Pass --auto-fetch.")
        base_df = load_bars_with_indicators(base_path, args.interval)
        high_df = load_bars_with_indicators(high_path, high_iv)
        costs = ExecutionCosts(spread=args.spread_bps, slippage=args.slippage_bps, commission=args.commission_bps)
        workers = args.workers if args.workers is not None else (4 if args.decider == "ai" else 1)
        try:
            seeds = _resolve_cli_seeds(args.seeds, args.seed, args.repeats)
        except ValueError as exc:
            raise SystemExit(str(exc))

        ep_base_all: list[dict[str, Any]] = []
        ep_evol_all: list[dict[str, Any]] = []
        for idx, run_seed in enumerate(seeds, 1):
            common = dict(
                symbol=args.symbol, interval=args.interval, source=args.source,
                decider_kind=args.decider, n_episodes=args.episodes, mode=args.mode,
                seed=run_seed, split=args.split, evolve=False, save_output=False,
                costs=costs, workers=workers, verbose=True,
            )
            print(f"[Benchmark 1/2] Running Baseline (No Cards) on {args.symbol} {args.interval} ({args.split}) seed={run_seed} ({idx}/{len(seeds)})...")
            base_run = run_batch(base_df, high_df, use_cards=False, **common)
            print(f"[Benchmark 2/2] Running Evolved (With Cards) on {args.symbol} {args.interval} ({args.split}) seed={run_seed} ({idx}/{len(seeds)})...")
            evol_run = run_batch(base_df, high_df, use_cards=True, **common)
            for ep in (*base_run, *evol_run):
                if isinstance(ep, dict):
                    ep.setdefault("meta", {})
                    if isinstance(ep["meta"], dict):
                        ep["meta"]["seed"] = run_seed
            ep_base_all.extend(base_run)
            ep_evol_all.extend(evol_run)

        series_list = [
            build_series("Baseline (No Cards)", ep_base_all, input_price_per_1m=args.input_price, output_price_per_1m=args.output_price),
            build_series("Evolved (With Cards)", ep_evol_all, input_price_per_1m=args.input_price, output_price_per_1m=args.output_price),
        ]
        title = f"{args.symbol.upper()} {args.interval} Out-of-Sample Ablation (No Cards vs. Evolved)"
        seed_txt = f"seeds={','.join(str(s) for s in seeds)}" if len(seeds) > 1 else f"seed={seeds[0]}"
        subtitle = (
            f"split={args.split} · mode={args.mode} · {seed_txt} · "
            f"friction={args.spread_bps}/{args.slippage_bps}/{args.commission_bps} bps (spread/slip/fee)"
        )

    files = write_benchmark_artifacts(series_list, args.out_dir, title=title, subtitle=subtitle)
    print()
    print(files["markdown"].read_text(encoding="utf-8"))
    print(f"Saved artifacts:\n  Markdown : {files['markdown']}\n  SVG Chart: {files['svg']}\n  JSON     : {files['json']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
