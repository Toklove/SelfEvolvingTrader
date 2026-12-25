# Strategy Packs (Pluggable Trading Methodologies)

Self-Evolving Trader ships with **Al Brooks Price Action (`al-brooks-pa`)** as the built-in default, plus three ready-to-use community packs:

| Pack ID | Name | Focus |
|---|---|---|
| `al-brooks-pa` | Al Brooks Price Action *(built-in)* | Bar-by-bar price action, 5 market cycles, EMA20, Measured Moves |
| `ict-smc` | ICT / Smart Money Concepts | Liquidity sweeps, BOS/CHoCH, Fair Value Gaps, Order Blocks |
| `wyckoff` | Wyckoff Market Cycles | Accumulation/Distribution, Springs, UTAD, Effort vs. Result |
| `chanlun` | Chan Theory (缠论) | Fractals, Zhongshu pivots, Beichi divergence, 1st/2nd/3rd Buy & Sell |

## Switching Strategy Packs

- Via `.env`: set `STRATEGY_PACK=ict-smc` (or `al-brooks-pa`, `wyckoff`, `chanlun`)
- Via Web UI: **Settings → RULES → Strategy Pack**

## Contributing a New Pack (3 Steps)

1. Create `knowledge/packs/<your-pack-id>/pack.json` with `id`, `name`, `name_zh`, `description`, `version`, `author`, `tags`.
2. Add your concise guide files under `en/` (and optionally `zh/`), e.g., `00_core.txt`, `01_checklist.txt`, or cycle-specific files (`cycle_bull_spike.txt`, etc.).
3. Run `pytest tests/test_ecosystem_modules.py` and open a Pull Request!
