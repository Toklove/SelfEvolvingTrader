# Changelog

All notable changes to **SelfEvolvingTrader** are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.4.0] - 2026-12-30

### Added
- **Live Execution Safety & Reconciliation** (`web/binance_exec.py`, `web/live.py`): conditional SL/TP orders routed through the Binance Futures Algo Order API (`/fapi/v1/algoOrder`); startup and periodic position/open-order reconciliation with severe-drift halt and protected acknowledge; same-`clientOrderId` SL retry followed by emergency cancel/market-close rollback and `safety_halted`; exchange-realized daily PnL from paginated income with engine fallback, optional unrealized loss inclusion, per-symbol force-close, and serialized execution critical sections.
- **HTTP API Security** (`web/server.py`): optional `TRADER_API_TOKEN` authentication (`Authorization: Bearer` and `X-API-Key`), Origin/Host validation against cross-origin and spoofed-host requests, non-loopback write/live-mode refusal without a verified token, strict Experience-Card import validation, and status endpoints that never expose the live confirmation phrase.
- **Honest Multi-Exchange Adapter Registry** (`web/exchanges/`): `GET /api/exec/exchanges` now reports `execution_wired` and `status` explicitly; Binance USDT-M Futures is wired (`execution_wired: true`) including Algo Order API create/query/cancel-all, while OKX V5, Bybit V5, and Hyperliquid remain programmatic `adapter_only` adapters (`execution_wired: false`). Bybit position selection matches by symbol row; Hyperliquid rejects testnet mode.
- **Strategy Pack Methodology Wiring** (`sim/packs.py`, `sim/prompt.py`, `knowledge/packs/`): packs now define bilingual `system_role`, `regime_labels`, `entry_checklist`, and `rule_hints` alongside ordered seed files, wired into prompt assembly, regime labeling, seed retrieval, MCP resources, and Web APIs with safe fallbacks.
- **Experience Card Hardening** (`sim/cards.py`): prompt-injection and delimiter-escape sanitization for EN/ZH text with per-field caps applied on extraction, import, and prompt rendering; recency decay (`CARD_DECAY_HALF_LIFE_DAYS`, default 90 days, `<=0` disables); near-duplicate suppression; language tagging/boost; and per-bar retrieval cache invalidation with zero look-ahead.
- **Statistical Multi-Seed Benchmarking & Atomic Store** (`sim/benchmark.py`, `sim/store.py`): `trader-benchmark --seeds 42,43,44` paired multi-seed evaluation aligned by episode id/seed while skipping missing or non-finite pairs; paired bootstrap 95% CI, two-sided sign-permutation p-value, significance/insufficient-sample flags, and same-bar ambiguity count/rate in JSON and Markdown reports; crash-safe atomic episode JSON/CSV writes with truncated CSV tail repair.
- **MCP Protocol Polish** (`sim/mcp_server.py`): bounded `page` / `page_size` pagination for `search_experience_cards` with legacy `limit` compatibility, clean `notifications/cancelled` handling, and structured JSON-RPC validation errors. Testable replay server helpers added to `viz/serve.py`.
- **Release Coverage Tests**: expanded offline mocked coverage for `web/binance_spot.py`, `web/heat.py`, and `web/live_checkpoint.py`, covering REST endpoint fallback/rate limits, heat persistence/compaction/pruning/wall/VP formatting and loop guards, plus checkpoint round-trip, atomic writes, corrupt/truncated/version-mismatched recovery, and missing-file handling.

### Fixed
- **Prompt-Injection & Sanitization Edge Cases**: partial/unclosed boundary tags, code fences, control characters, and nested card fields are neutralized consistently before persistence and rendering.
- **Benchmark Pair Alignment**: multi-seed delta pairing no longer shifts when an episode has `null` or non-finite net R.
- **Config Proxy Reset**: `ConfigProxy` deletion semantics now work correctly with `monkeypatch.delattr` in tests.
- **Live Engine Execution Ordering**: exchange transitions, emergency close, and kill switch are serialized so a late transition cannot open a new position after a kill.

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
