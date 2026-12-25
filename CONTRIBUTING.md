# Contributing to SelfEvolvingTrader

Thank you for your interest in contributing to **SelfEvolvingTrader**! Whether you want to add a new Strategy Pack, integrate another exchange adapter, improve the web terminal, or report a bug, contributions are very welcome.

## Development Setup

```bash
git clone https://github.com/Toklove/SelfEvolvingTrader.git
cd SelfEvolvingTrader
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

Run the full test suite before opening a PR:

```bash
pytest -q
```

Test the zero-API-key local terminal:

```bash
self-evolving-trader --demo
```

If you edit frontend files (`web/static/*.js`), verify syntax with Node:

```bash
node --check web/static/i18n.js && node --check web/static/app.js
```

## High-Impact Ways to Contribute

### 1. Strategy Packs (`knowledge/packs/<pack-id>/`)
You do not need to touch Python code to contribute a new trading methodology!
- Follow [knowledge/packs/README.md](knowledge/packs/README.md).
- Include `pack.json`, `en/` seed files, and (optionally) `zh/` seed files.
- Verify it appears in `GET /api/packs` and `python -m sim.mcp_server`.

### 2. Multi-Exchange Execution Adapters (`web/exchanges/`)
- Implement the `ExchangeAdapter` protocol defined in `web/exchanges/base.py`.
- Keep all unit tests offline using `httpx.MockTransport` (never hit live exchange APIs in `pytest`).
- Clearly separate Testnet / Demo endpoints from Live endpoints.

### 3. MCP Tools & Resources (`sim/mcp_server.py`)
- Keep `sim/mcp_server.py` **zero external dependency** (Python stdlib JSON-RPC 2.0 over stdio).
- Add unit tests in `tests/test_ecosystem_modules.py` covering JSON-RPC tool discovery and invocation.

### 4. UI & Internationalization (`web/static/`)
- The web terminal intentionally uses a **zero-build Vanilla JS** architecture (no Node/Webpack build step required for end users).
- Any user-facing UI string should be added to both `en` and `zh` dictionaries in `web/static/i18n.js`.

## Pull Request Checklist

- [ ] `pytest -q` passes with zero failures (no live network/LLM keys required).
- [ ] New environment variables are documented in `.env.example` and `README.md` / `README_zh.md`.
- [ ] No API keys, `.env` files, or private trade logs are included in the diff.
- [ ] PR title follows Conventional Commits (`feat:`, `fix:`, `docs:`, `test:`, `refactor:`).

## Safety & Risk Notice

Never hardcode real credentials or auto-enable live real-money execution by default. All execution modules must default to `paper` or `testnet` mode unless explicitly opted in by the user.
