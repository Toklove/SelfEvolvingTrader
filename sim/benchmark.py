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
from pathlib import Path
from typing import Any

from . import config as C
from .engine import ExecutionCosts
from .fetch_binance import data_file_path, fetch_pair, load_bars_with_indicators
from .report import load_episodes, summarize_episodes
from .runner import run_batch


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
        "| Variant | Episodes (Traded) | Win Rate | Avg Net R | Total Net R | Profit Factor | Max DD (R) | Friction Drag | Tokens (Est. USD) |"
    )
    lines.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|")

    for s in series_list:
        m = s.summary
        usage = m.get("llm_usage") or {}
        toks = usage.get("prompt_tokens", 0) + usage.get("completion_tokens", 0)
        tok_txt = f"{toks:,} (${s.est_cost_usd:.3f})" if toks else "0 ($0.000)"
        lines.append(
            f"| **{s.label}** "
            f"| {m['episodes_total']} ({m['traded_count']}) "
            f"| {m['win_rate'] * 100:.1f}% "
            f"| {m['mean_net_R']:+.3f}R "
            f"| **{m['total_net_R']:+.2f}R** "
            f"| {_fmt_pf(m['profit_factor'])} "
            f"| -{m['max_drawdown_R']:.2f}R "
            f"| -{m['total_cost_R']:.2f}R "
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
            f"| — | {d_wr:+.1f} pp | {d_avg:+.3f}R | **{d_tot:+.2f}R** | {d_pf} | {d_dd:+.2f}R | — | — |"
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
                "summary": s.summary,
            }
            for s in series_list
        ],
    }
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"markdown": md_path, "svg": svg_path, "json": json_path}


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
    parser.add_argument("--workers", type=int, default=None)
    parser.add_argument("--spread-bps", type=float, default=0.5)
    parser.add_argument("--slippage-bps", type=float, default=1.5)
    parser.add_argument("--commission-bps", type=float, default=4.0)
    parser.add_argument("--input-price", type=float, default=0.15, help="Input token price ($/1M)")
    parser.add_argument("--output-price", type=float, default=0.60, help="Output token price ($/1M)")
    parser.add_argument("--out-dir", type=Path, default=Path("benchmark_out"))
    args = parser.parse_args(argv)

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

        common = dict(
            symbol=args.symbol, interval=args.interval, source=args.source,
            decider_kind=args.decider, n_episodes=args.episodes, mode=args.mode,
            seed=args.seed, split=args.split, evolve=False, save_output=False,
            costs=costs, workers=workers, verbose=True,
        )
        print(f"[Benchmark 1/2] Running Baseline (No Cards) on {args.symbol} {args.interval} ({args.split})...")
        ep_base = run_batch(base_df, high_df, use_cards=False, **common)
        print(f"[Benchmark 2/2] Running Evolved (With Cards) on {args.symbol} {args.interval} ({args.split})...")
        ep_evol = run_batch(base_df, high_df, use_cards=True, **common)

        series_list = [
            build_series("Baseline (No Cards)", ep_base, input_price_per_1m=args.input_price, output_price_per_1m=args.output_price),
            build_series("Evolved (With Cards)", ep_evol, input_price_per_1m=args.input_price, output_price_per_1m=args.output_price),
        ]
        title = f"{args.symbol.upper()} {args.interval} Out-of-Sample Ablation (No Cards vs. Evolved)"
        subtitle = (
            f"split={args.split} · mode={args.mode} · seed={args.seed} · "
            f"friction={args.spread_bps}/{args.slippage_bps}/{args.commission_bps} bps (spread/slip/fee)"
        )

    files = write_benchmark_artifacts(series_list, args.out_dir, title=title, subtitle=subtitle)
    print()
    print(files["markdown"].read_text(encoding="utf-8"))
    print(f"Saved artifacts:\n  Markdown : {files['markdown']}\n  SVG Chart: {files['svg']}\n  JSON     : {files['json']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
