<div align="center">

<img src="web/static/logo.svg" alt="Self-Evolving Trader Logo" width="84" height="84" />

# Self-Evolving Trader

**An AI Trading Analysis & Execution Framework Powered by Al Brooks Price Action × Market Microstructure × Counterfactual In-Context Evolution**

**English** | [简体中文](README_zh.md)

[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.111%2B-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![OpenAI Compatible](https://img.shields.io/badge/LLM-OpenAI%20Compatible-10A37F?logo=openai&logoColor=white)](#2-configure-an-openai-compatible-llm-endpoint)
[![Binance Futures](https://img.shields.io/badge/Binance-Spot%20%2F%20Testnet%20%2F%20Futures-F0B90B?logo=binance&logoColor=black)](#binance-futures-testnet-and-live-execution)
[![CI](https://github.com/Toklove/SelfEvolvingTrader/actions/workflows/ci.yml/badge.svg)](https://github.com/Toklove/SelfEvolvingTrader/actions/workflows/ci.yml)
[![Tests](https://img.shields.io/badge/Tests-346%20Passed-2ee6b6)](#running-tests)
[![MCP Server](https://img.shields.io/badge/MCP-Stdio%20Server-818cf8)](#mcp-server-integration)
[![License: AGPL v3](https://img.shields.io/badge/License-AGPL%20v3-blue.svg)](LICENSE)

*Standard OpenAI-Compatible API · Zero Hidden Routing · Strict Look-Ahead Bias Prevention · Paper / Binance Testnet / Live Futures*

</div>

---

> [!WARNING]
> **Risk & Safety Disclaimer**: The system runs in **paper-trading mode (`paper`)** by default and will never send real orders to any exchange. Switching to live Binance USDT-M Futures (`live`) requires typing the explicit confirmation phrase `ENABLE_LIVE_TRADING`, and is guarded by isolated margin, fixed per-trade risk sizing, maximum notional caps, a daily loss circuit breaker, and a one-click Kill Switch. **Cryptocurrency futures trading carries high financial risk. Always validate thoroughly on Binance Futures Testnet before evaluating live deployment.**

---

## Interface Preview & 30-Second Offline Demo

Try the full cyber-glass terminal **with zero API keys or exchange accounts** in 10 seconds:

```bash
pip install -e .
self-evolving-trader --demo     # or ./start_trader.sh --demo
# Open http://127.0.0.1:8777/ (live demo) or http://127.0.0.1:8777/replay/ (3 built-in sample episodes)
```

> **Interactive Episode Replay (GitHub Pages)**: Once GitHub Pages (Actions) is enabled on this repo, the pre-built Al Brooks episode replays (`viz/`) are published automatically at `https://toklove.github.io/SelfEvolvingTrader/`.

<p align="center">
  <img src="docs/en/demo_preview.gif" alt="Animated Walkthrough: Live Dashboard → Position → 5-Regime Experience Cards → Binance Futures Execution & Rules" width="100%" />
</p>
<p align="center"><sub>▲ Animated Walkthrough: Multi-market monitor, EMA20 / S&R zones / Volume Profile (POC), CVD sub-chart, Position PnL, 5-regime Experience Card charge bars, and Binance Futures Testnet/Live controls</sub></p>

<details>
<summary>View Static High-Resolution Screenshots (Dashboard / Cards / Exec / Position)</summary>

<p align="center">
  <img src="docs/en/01_dashboard.png" alt="Main Dashboard: Multi-market monitor, candlesticks with Volume Profile, and real-time streaming AI analysis" width="100%" />
</p>
<p align="center"><sub>▲ Main Dashboard: Up to 12 concurrent markets, EMA20 / Support & Resistance zones / Volume Profile (POC) overlays, CVD sub-chart, EN/中文 live UI toggle, and real-time SSE AI reasoning</sub></p>

<table>
  <tr>
    <td width="50%" align="center">
      <img src="docs/en/03_cards_evolution.png" alt="Five-regime Experience Card charge bars and one-click parallel backtest trainer" width="100%" /><br/>
      <sub>▲ Five-regime positive/negative Experience Card progress bars, filtering/muting/snapshot diffs, and one-click multi-threaded training</sub>
    </td>
    <td width="50%" align="center">
      <img src="docs/en/04_exec_and_rules.png" alt="Binance Futures Testnet/Live execution, account reconciliation, token budget circuit breaker, and risk rules" width="100%" /><br/>
      <sub>▲ Binance USDT-M Futures Testnet / Live execution, real-time balance & position reconciliation, Kill Switch, budget breaker, and EN/ZH prompt settings</sub>
    </td>
  </tr>
</table>

<p align="center">
  <img src="docs/en/02_position.png" alt="Position and simulated order management view" width="95%" />
</p>

</details>

---

## Core Features

### 1. Al Brooks Price Action × Multi-Dimensional Microstructure
- **Five Market Cycle Regimes**: Bull Spike, Bear Spike, Bull Channel, Bear Channel, and Trading Range — with automatic **Barbwire** detection that actively triggers `skip` to stay out of choppy low-probability markets.
- **Dual-Timeframe Alignment & Anti-Look-Ahead**: Higher timeframe (e.g., `1h`) strictly feeds closed candles only for structural bias while the primary timeframe (e.g., `15m`) makes bar-by-bar decisions; supports masking timestamps and symbol names to prevent LLM memorization.
- **Microstructure Context (Binance Mode)**: WebSocket L2 order book metrics (OBI / OFI / spread), tick-level trade Delta and CVD swing divergence tracking, order book liquidity heatmap, Volume Profile (POC / 70% Value Area), futures open interest, and options metrics (IV / RR25 / PCR).
- **Long/Short Execution & Structural Stop-Loss**: Bidirectional setups with `preserve_sl` protection to preserve the AI's bar-structure stop-loss instead of blindly tightening it; partial exit at TP1 (50%) while holding the runner to TP2 under the original stop, plus extended targets and reverse-exit trigger orders.

### 2. Counterfactual Attribution & In-Context Evolution
- **Counterfactual Action Evaluation (`delta_R`)**: After each episode settles, the engine simulates *"taking the action vs. holding (`hold`)"* to compute net return attribution (`delta_R`) and timing edge (`timing_delta_R`), preventing noisy episode-level PnL from being misattributed to individual steps.
- **Scale-Free Similarity Retrieval & AI Card Curation**: Retrieves positive and negative experience cards ranked by market regime and scale-free Price Action / environment feature similarity; when either side hits capacity, an LLM curates the most representative cases while archiving pruned cards non-destructively.
- **Visual Experience Card Lifecycle**: Web UI provides an overall charge bar + five-regime positive/negative dual progress bars, one-click historical backtest training (multi-threaded concurrency + deficit-targeted regime sampling + live dual progress bars), filtering by polarity/status/keyword, single-card **mute/restore** and delete, and **JSON snapshot export/import with version Diff**.
- **Prompt-Injection Defense, Recency Decay & Per-Bar Retrieval**: Card text is sanitized on save, import, and prompt rendering (control characters, code fences, XML/delimiter boundary tags, and EN/ZH injection directives are neutralized and length-capped). Retrieval applies configurable recency decay (`CARD_DECAY_HALF_LIFE_DAYS`, default 90 days; `<=0` disables), near-duplicate suppression within a configurable time window (`CARD_DEDUP_MIN_HOURS`, default 24 hours; `<=0` disables), language preference boost, and per-bar cache invalidation so newly eligible/disabled cards take effect exactly at card boundaries with zero look-ahead.

### 3. Cost Control & Prompt Prefix Caching
- **Cache-Friendly Prompt Layout**: Strictly ordered from static to dynamic (`system` → `Experience Cards` → `Higher-Timeframe H1` → `Live Position / ATR / Latest Bars`) to maximize LLM Prompt Caching hit rates.
- **Trimmed Regime Seeds & Reasoning Control**: The `decide` phase injects only 3 universal seed guides + 1 active-regime guide by default (~45% fewer system tokens); supports `reasoning_effort` (`low / minimal / medium / off`) and `max_tokens` to curb runaway chain-of-thought costs.
- **Daily Token & USD Budget Circuit Breaker**: Tracks daily token consumption and estimated USD spend in real time, pausing LLM calls automatically once limits are reached.

### 4. Live Terminal, Multi-Market Monitoring & Real Execution
- **Cyber-Glass Dark Terminal UI (EN / 中文 Bilingual)**: Lightweight Charts main & sub-panes, heatmap/Volume Profile overlays, instant top-bar `EN / 中文` language switch (English default), real-time SSE streaming of AI reasoning, and an interactive bilingual episode replayer (`/replay/`).
- **Multi-Market Monitoring (Up to 12 Feeds)**: Set `MULTI_MARKET_ENABLED=1` to monitor multiple symbols and timeframes concurrently, each with isolated inference state and checkpoint recovery.
- **Multi-Channel Alerting**: Supports **Feishu (Lark), Telegram Bot, Discord, WeCom, and generic HTTPS Webhooks**, with configurable severity filters (all events / fills & closes only / closes only).
- **Binance USDT-M Futures Testnet / Live Executor**: Strictly separates Testnet and Live API credentials, calculates position size from fixed USD risk aligned to exchange tick/step precision, routes conditional `SL` / `TP1 (50%)` / `TP2 (50%)` orders through the Futures Algo Order API, and includes startup/periodic position reconciliation, SL retry with emergency rollback, an exchange-realized daily loss breaker, and a one-click Kill Switch.
- **HTTP API Authentication & Non-Loopback Posture**: `TRADER_API_TOKEN` (Bearer or `X-API-Key`) authenticates API requests with Origin/Host validation; non-loopback binds refuse mutating requests and live-mode switching without a verified token, and live confirmation phrases are never exposed over HTTP status responses.

---

## System Architecture

```mermaid
flowchart LR
    subgraph Feeds["Market Data & Microstructure (Read-Only)"]
        F1["Binance Spot / Futures REST & WS"]
        F2["MT5 / TradingView (Optional)"]
        F3["L2 Order Book / Trade Flow / Heatmap / Options"]
    end

    subgraph Core["Core State Machine & Evolution Engine (Backtest & Live)"]
        E1["EpisodeRunner<br/>plan → wait → decide → settle"]
        E2["Rules & ExecutionCosts<br/>Structural SL Protection / Realistic Friction"]
        E3["Counterfactual Review<br/>Counterfactual delta_R + Triple-Barrier Labels"]
        E4["Experience Cards<br/>PA Similarity Retrieval / AI Curation / Mute & Diff"]
    end

    subgraph AI["Standard OpenAI-Compatible LLM"]
        L1["sim/llm.py<br/>Prefix Caching + Reasoning Control + Budget Breaker"]
    end

    subgraph Out["Dashboard, Alerts & Execution"]
        O1["FastAPI + Cyber-Glass Web UI"]
        O2["Multi-Channel Alerts<br/>Feishu / TG / Discord / WeCom"]
        O3["Binance Futures Executor<br/>Paper / Testnet / Live + Kill Switch"]
    end

    Feeds --> E1
    E1 <--> L1
    E4 --> L1
    E1 --> E2 --> E3 --> E4
    E1 --> O1
    E1 --> O2
    E1 --> O3
```

---

## Quick Start

### 1. Environment Setup (Python 3.10+)

```bash
git clone https://github.com/Toklove/SelfEvolvingTrader.git
cd SelfEvolvingTrader

python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
```

### 2. Configure an OpenAI-Compatible LLM Endpoint

Copy the environment template and enter your model settings (or configure directly in the Web UI under **Settings → MODEL** and click **Test Connection**):

```bash
cp .env.example .env
```

Works with any OpenAI-compatible provider (OpenAI, DeepSeek, OpenRouter, Gemini, local Ollama, vLLM, etc.):

```ini
OPENAI_BASE_URL=https://api.openai.com/v1
OPENAI_MODEL=gpt-4o-mini
OPENAI_API_KEY=sk-your-key-here
OPENAI_REASONING_EFFORT=low

# Prompt & Al Brooks seed knowledge language: en (knowledge/seed_en) or zh (knowledge/seed)
PROMPT_LANG=en

# Optional: Enable concurrent multi-market monitoring (up to 12 feeds)
MULTI_MARKET_ENABLED=0

# Optional: API token. Required for write operations and live-mode switching when listening on a non-loopback address.
TRADER_API_TOKEN=
```

### 3. Launch the Live Trading Dashboard

```bash
# Linux / macOS (auto-detects .venv and dependencies)
./start_trader.sh --check          # Environment check only
./start_trader.sh                  # Start server and open browser

# Windows
start_trader.bat

# Or start directly via CLI
self-evolving-trader --host 127.0.0.1 --port 8777
```

Open `http://127.0.0.1:8777/` in your browser and open the right-hand **Settings** drawer to configure models, risk rules, execution friction, budgets, alerts, and card training in one place.

---

## Backtesting, Batch Card Training & Ablation Evaluation

In addition to the Web UI's one-click training panel, you can run high-throughput batch pipelines via CLI:

```bash
# 1. Fetch public Binance historical klines (auto-pairs primary + higher timeframe with taker buy volume / CVD)
trader-fetch --symbol BTCUSDT --interval 15m --days 180 --source binance_spot

# 2. Run a zero-cost engine baseline with the dummy decider (with realistic spread / slippage / fees)
trader-backtest --symbol BTCUSDT --interval 15m --episodes 20 --decider dummy \
  --spread-bps 0.5 --slippage-bps 1.5 --commission-bps 4.0

# 3. Multi-threaded training split + deficit-targeted regime sampling to accumulate Experience Cards
trader-backtest --symbol BTCUSDT --interval 15m --episodes 20 --decider ai \
  --split train --mode balanced --workers 4 --evolve --sync-viz

# 4. Automated out-of-sample A/B ablation (No Cards vs. Evolved) -> generates Markdown table + SVG equity curve
trader-benchmark --symbol BTCUSDT --interval 15m --episodes 15 --decider ai \
  --split test --seed 42 --auto-fetch --out-dir benchmark_out

# Multi-seed paired evaluation with statistical rigor
trader-benchmark --symbol BTCUSDT --interval 15m --episodes 15 --decider ai \
  --split test --seeds 42,43,44 --auto-fetch --out-dir benchmark_out

# Or compare multiple saved model/variant runs into one Markdown table + SVG chart
trader-benchmark --compare "GPT-4o-mini (No Cards)=./runs/base" \
  "GPT-4o-mini (Evolved)=./runs/evolved" --out-dir benchmark_out

# 5. Generate full performance, cost breakdown, Triple-Barrier diagnostics, and card library report
trader-report --live
```

Multi-seed benchmarking (`--seeds 42,43,44`) aligns pairs by episode id/seed and skips missing or non-finite results without shifting pairings. Reports include a paired bootstrap 95% confidence interval, a two-sided sign-permutation p-value, significance/insufficient-sample flags, and same-bar ambiguity count/rate; episode JSON and CSV persistence is written atomically with torn-tail CSV repair.

---

## Binance Futures Testnet and Live Execution

1. Switch the data source to **Binance Futures (`binance`)** and confirm your futures account is set to **One-way Mode** on Binance.
2. **Step 1 — Testnet Validation**:
   - Create Testnet API keys at [testnet.binancefuture.com](https://testnet.binancefuture.com).
   - Enter your Testnet key & secret in the Web UI under **Settings → EXEC** and click **Test Connectivity**.
   - Set execution mode to `testnet`, configure fixed per-trade risk (e.g., `10 USDT`), max notional exposure (e.g., `200 USDT`), `ISOLATED` margin, and low leverage (e.g., `3x`), and verify entries, fills, automatic SL/TP1/TP2 protective orders, and reconciliation logs.
3. **Step 2 — Live Futures**:
   - Create a live API key restricted to **Futures Trading only (never enable withdrawals)** and bound to an IP whitelist.
   - Enter Live credentials, configure the **Daily Loss Circuit Breaker**, and type `ENABLE_LIVE_TRADING` to confirm activation.
   - Click the red **Emergency Cancel-All + Market Close + Revert to Paper** Kill Switch at any time to flatten exposure immediately.

### Live Execution Safety, Reconciliation & API Authentication
- **Algo Order API & Reconciliation**: Protective and conditional orders use Binance Futures `/fapi/v1/algoOrder`; startup and periodic reconciliation compares local state against exchange positions/open orders, rejects serious drift into a halt state, and supports protected SL repair.
- **SL Retry & Emergency Rollback**: Failed SL placement is retried with the same bounded `clientOrderId`; if it still fails, managed regular and algo orders are cancelled, the position is emergency-closed, and `safety_halted` blocks new entries until acknowledged.
- **Exchange-Realized Daily Loss Breaker**: Daily PnL is sourced from paginated exchange income (`realized`) plus optional unrealized loss, falling back to engine estimates only if the exchange query fails; breaching `max_daily_loss_usdt` blocks new entries and force-closes each open symbol independently once per day.
- **API Token & Non-Loopback Safety**: Set `TRADER_API_TOKEN` to require `Authorization: Bearer <token>` or `X-API-Key: <token>` on `/api/*`. When bound to a non-loopback address, mutating API calls and live-mode switching are refused unless a valid token is presented, and `/api/exec/status` never includes the `ENABLE_LIVE_TRADING` confirmation phrase (only `live_confirm_required: true`). Cross-origin mutating requests are also rejected.

---

## Pluggable Strategy Packs, MCP Server & Multi-Exchange Adapters

### Strategy Packs (`knowledge/packs/`)
Switch trading methodologies via `STRATEGY_PACK` in `.env` or **Settings → RULES → Strategy Pack** without touching engine code (all packs share the same counterfactual Experience Card engine). Packs are genuine methodology definitions: `pack.json` supports bilingual `system_role`, `regime_labels`, `entry_checklist`, and `rule_hints`, plus ordered EN/ZH seed files that are wired into prompt assembly, regime labeling, seed retrieval, MCP resources, and Web APIs (with safe defaults for omitted fields):
- **`al-brooks-pa`** *(default)* — Al Brooks bar-by-bar Price Action, 5 market cycles, EMA20, Measured Moves
- **`ict-smc`** — Liquidity sweeps, BOS/CHoCH, Fair Value Gaps (FVG), Order Blocks, Premium/Discount
- **`wyckoff`** — Accumulation/Distribution, Springs, UTAD, Sign of Strength/Weakness, Effort vs. Result
- **`chanlun`** — Chan Theory (缠论): Fractals, Zhongshu pivots, Beichi divergence, 1st/2nd/3rd Buy & Sell

Community PRs adding new packs are welcome — see [knowledge/packs/README.md](knowledge/packs/README.md).

### MCP Server Integration
Expose regime classification, Strategy Packs, Experience Card retrieval, and performance reports directly to **Claude Desktop, Cursor, Codex, or Antigravity** over zero-dependency JSON-RPC 2.0 stdio. `search_experience_cards` supports bounded `page` / `page_size` pagination (with legacy `limit`), `notifications/cancelled` is accepted cleanly, and protocol errors return structured JSON-RPC error objects:

```json
{
  "mcpServers": {
    "self-evolving-trader": {
      "command": "trader-mcp"
    }
  }
}
```

### Multi-Exchange Execution Adapters (`web/exchanges/`)
`web/exchanges/` provides a unified `ExchangeAdapter` interface with shared risk-based sizing (`compute_risk_qty`) and symbol normalization (`BTCUSDT` → `BTC-USDT-SWAP` / `BTC`). `GET /api/exec/exchanges` exposes the honest wiring status of every registered exchange:
- **Binance USDT-M Futures** (`BinanceAdapter`, `execution_wired: true`, `status: live_wired`) — Testnet & Live; conditional orders route through the Futures Algo Order API and cancel-all covers both regular and algo orders.
- **OKX V5 Perpetual Swap** (`OKXPerpAdapter`, `execution_wired: true`, `status: live_wired`) — Demo/Testnet & Live wired into the unified `ExecutionBridge` safety pipeline (exact `Decimal` `ctVal` contract conversion, inverse contract rejection, conditional/OCO algo SL/TP, paginated bills PnL breaker, Web UI selector + passphrase support).
- **Bybit V5 Linear Perpetual** (`BybitLinearAdapter`, `execution_wired: true`, `status: live_wired`) — Testnet & Live wired into the unified `ExecutionBridge` safety pipeline (`StopOrder` conditional SL/TP, paginated closed-PnL breaker, fail-closed leverage, Web UI selector).
- **Hyperliquid Perpetual DEX** (`HyperliquidAdapter`, `execution_wired: false`, `status: adapter_only`) — programmatic Mainnet `/info` + pluggable EIP-712 signer adapter (testnet mode rejected), not wired into live execution.

---

## Docker Deployment (Recommended for 24/7 VPS)

```bash
cp .env.example .env    # Fill in model & notification settings as needed
docker compose up -d --build
```

Binds to `127.0.0.1:8777` by default and persists `./data`, `./knowledge/cards`, `./episodes`, and `./episodes_live` via volume mounts.

---

## Project Structure

```text
.
├── sim/                     # Core state machine, risk rules, LLM client, budget breaker, card evolution, backtest & reports
│   ├── engine.py            # EpisodeRunner (shared backtest/live state machine + counterfactual attribution)
│   ├── rules.py             # Order risk guardrails (preserve_sl structural stop protection / clamp_sl)
│   ├── llm.py               # Standard OpenAI-compatible client (streaming, reasoning controls, budget checks)
│   ├── budget.py            # Daily token & USD spend tracking with automatic circuit breaker
│   ├── prompt.py            # Prefix-cache-friendly prompt assembly & trimmed regime seeds
│   ├── cards.py             # Experience card sampling, similarity retrieval, AI curation, mute & snapshot diff
│   ├── fetch_binance.py     # Paginated public Binance historical kline fetcher with progress bar
│   ├── runner.py            # Multi-threaded backtester & deficit-targeted regime trainer
│   ├── benchmark.py         # Automated out-of-sample A/B ablation & multi-model SVG chart generator
│   ├── packs.py             # Pluggable trading Strategy Packs discovery & loader
│   ├── mcp_server.py        # Zero-dependency JSON-RPC 2.0 stdio MCP Server (trader-mcp)
│   └── report.py            # Performance metrics, cost attribution, Triple-Barrier checks & card analytics
├── microstructure/          # Binance WS L2 order book, trade flow, Volume Profile, options & anti-look-ahead replay
├── web/                     # FastAPI server, LiveEngine, multi-market manager, executor, notifiers & frontend
│   ├── server.py            # FastAPI entrypoint (lifespan lifecycle management + --demo mode)
│   ├── demo.py              # Offline zero-API-key synthetic multi-market demo backend
│   ├── live.py              # Real-time inference engine, intrabar settlement, checkpoint recovery & SSE stream
│   ├── markets.py           # Concurrent multi-market manager (up to 12 feeds)
│   ├── binance_exec.py      # Signed Binance USDT-M Futures Testnet / Live executor & risk guardrails
│   ├── exchanges/           # Unified multi-exchange adapters (Binance / OKX V5 / Bybit V5 / Hyperliquid)
│   ├── trainer.py           # Background concurrent web trainer with live dual progress bars
│   ├── notify.py            # Multi-channel notifier (Feishu / Telegram / Discord / WeCom / Webhook)
│   ├── card_browser.py      # Card charge progress stats & multi-dimensional filtering
│   └── static/              # Vanilla HTML / CSS / JS cyber-glass dark terminal UI (EN/ZH i18n, zero build step)
├── viz/                     # Interactive bilingual episode replayer (/replay/) + 3 built-in sample episodes
├── knowledge/
│   ├── seed_en/             # English Al Brooks Price Action & 5-regime reference guides (8 seed files)
│   ├── seed/                # Chinese Al Brooks Price Action & 5-regime reference guides (8 seed files)
│   ├── packs/               # Pluggable Strategy Packs (ict-smc, wyckoff, chanlun + contributor guide)
│   └── cards/               # Evolved Experience Cards (per-regime JSONL, shared across EN/ZH, gitignored)
├── tests/                   # Unit test suite (346 tests)
├── Dockerfile               # Container build definition
└── docker-compose.yml       # One-command Docker Compose orchestration
```

---

## Running Tests

```bash
python3 -m pytest -q
```

---

## Acknowledgements & License

- The Price Action methodology is inspired by **Al Brooks'** *Reading Price Charts Bar by Bar* trilogy. The foundational codebase is refactored and extended from the upstream open-source project [wang3076/Self-Evolving_Trader](https://github.com/wang3076/Self-Evolving_Trader).
- Licensed under the [GNU Affero General Public License v3.0 (AGPL-3.0)](LICENSE).
