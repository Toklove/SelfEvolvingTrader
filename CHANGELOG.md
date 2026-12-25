# Changelog

All notable changes to **SelfEvolvingTrader** are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.3.0] - 2026-12-25

### Added
- **Offline Zero-API-Key Demo Mode** (`self-evolving-trader --demo`) with pre-built replay episodes (`BTCUSDT`, `ETHUSDT`, `XAUUSD`) and live GitHub Pages replay at `https://toklove.github.io/SelfEvolvingTrader/`.
- **Full Bilingual Support (EN / ZH)**: English default `README.md`, `README_zh.md`, 8 English Al Brooks seed guides (`knowledge/seed_en/`), `PROMPT_LANG=en|zh`, English screenshots (`docs/en/`), and live EN/ZH switcher in the Web UI and `/replay/`.
- **Pluggable Strategy Packs** (`sim/packs.py`, `knowledge/packs/`): built-in `al-brooks-pa`, `ict-smc`, `wyckoff`, and `chanlun` packs with `STRATEGY_PACK` config, `GET /api/packs`, Web UI switcher, and contributor guide.
- **Zero-Dependency MCP Server** (`trader-mcp` / `sim/mcp_server.py`): JSON-RPC 2.0 stdio server exposing 5 tools (`list_strategy_packs`, `get_seed_guide`, `classify_market_regime`, `search_experience_cards`, `get_performance_report`) and 2 resources (`trader://packs`, `trader://cards/stats`).
- **Multi-Exchange Execution Adapter Layer** (`web/exchanges/`): unified `ExchangeAdapter` protocol with `BinanceAdapter`, `OKXPerpAdapter`, `BybitLinearAdapter`, `HyperliquidAdapter`, risk-based sizing (`compute_risk_qty`), and `GET /api/exec/exchanges`.
- **Multi-Model & Baseline Benchmark CLI** (`trader-benchmark` / `sim/benchmark.py`) outputting Markdown and JSON scorecards.
- **GitHub Actions CI & Pages**: automated `pytest` workflow (`.github/workflows/ci.yml`) and SHA-256 Git compatible Pages deployment (`.github/workflows/pages.yml`).
- **Animated Terminal Preview** (`docs/en/demo_preview.gif`).

### Fixed
- **SHA-256 Git Checkout Compatibility** in GitHub Actions workflows using native `git clone --depth 1`.
- **Long-Running Browser Blank Screen** caused by canvas/GPU memory leaks (`web/static/app.js`).
- **Binance Futures Algo Order API (`-4120`)** migration for conditional orders and empty 200 OK REST response handling.
- **Test Isolation** keeping global `ExecutionBridge` strictly in paper mode during `pytest`.

## [0.2.0] - 2026-04-01

### Added
- Scale-free Price Action similarity ranking for experience-card retrieval.
- Multi-market live monitoring terminal with TradingView Lightweight Charts, microstructure orderbook heatmap, and SSE streaming analysis.
- Binance USDT-M Futures testnet/live execution bridge with safety guardrails.
