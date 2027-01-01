"""Tests for v0.4.0 Wave 2 Track A: Web UI safety console, session API token,
timer/SSE hygiene and offline demo end-to-end contract."""
from __future__ import annotations

import pathlib
import re
import shutil
import subprocess

import pytest
from fastapi.testclient import TestClient

from sim import mcp_server as MCP
from web import server as SRV

ROOT = pathlib.Path(__file__).resolve().parent.parent
STATIC = ROOT / "web" / "static"


def _read(name: str) -> str:
    return (STATIC / name).read_text(encoding="utf-8")


@pytest.mark.parametrize("filename", ["app.js", "i18n.js"])
def test_web_ui_javascript_syntax_with_node(filename: str):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    proc = subprocess.run(
        [node, "--check", str(STATIC / filename)],
        capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_web_ui_i18n_en_zh_parity_and_html_keys():
    i18n_src = _read("i18n.js")
    html_src = _read("index.html")

    en_block = i18n_src.split("en: {")[1].split("zh: {")[0]
    zh_block = i18n_src.split("zh: {")[1].split("function resolveInitialLang")[0]
    en_keys = set(re.findall(r"^\s+([a-z0-9_]+):", en_block, re.M))
    zh_keys = set(re.findall(r"^\s+([a-z0-9_]+):", zh_block, re.M))

    assert en_keys, "failed to parse English dictionary"
    assert zh_keys, "failed to parse Chinese dictionary"
    assert en_keys == zh_keys, (
        f"missing in zh: {sorted(en_keys - zh_keys)}; missing in en: {sorted(zh_keys - en_keys)}"
    )

    used_html = set(re.findall(r'data-i18n(?:-[a-z]+)?="([^"]+)"', html_src))
    assert used_html <= en_keys, f"html keys missing from en: {sorted(used_html - en_keys)}"
    assert used_html <= zh_keys, f"html keys missing from zh: {sorted(used_html - zh_keys)}"

    # New Wave 2 safety/auth/exchange strings must exist in both languages.
    required = {
        "btn_ex_reconcile_now", "btn_ex_ack_halt",
        "ex_reconcile_halted", "ex_safety_halted", "ex_breaker_force_closed",
        "ex_pnl_source", "ex_pnl_exchange", "ex_pnl_engine_fallback",
        "ex_reconcile_last", "ex_badge_live_wired", "ex_badge_adapter_only",
        "lbl_api_token_session", "auth_token_required", "auth_token_invalid",
        "safety_banner_safety", "safety_banner_reconcile",
    }
    assert required <= en_keys
    assert required <= zh_keys


def test_web_ui_static_safety_auth_and_poll_contract():
    app_src = _read("app.js")
    html_src = _read("index.html")

    # Single apiFetch helper injects X-API-Key and handles 401/403 bilingually.
    assert "async function apiFetch(" in app_src
    assert 'headers.set("X-API-Key", token)' in app_src
    assert "res.status === 401" in app_src and "res.status === 403" in app_src
    assert 'T("auth_token_required")' in app_src
    assert 'T("auth_token_invalid")' in app_src

    # API token is stored ONLY in sessionStorage, never localStorage or console.
    assert "sessionStorage.getItem(API_TOKEN_KEY)" in app_src
    assert "sessionStorage.setItem(API_TOKEN_KEY" in app_src
    assert "sessionStorage.removeItem(API_TOKEN_KEY)" in app_src
    assert "localStorage.getItem(API_TOKEN_KEY)" not in app_src
    assert "localStorage.setItem(API_TOKEN_KEY" not in app_src
    assert "localStorage.removeItem(API_TOKEN_KEY)" not in app_src
    assert "console.log" not in app_src
    assert "console.debug" not in app_src
    assert "console.info" not in app_src

    # Every fetch goes through apiFetch (the single raw fetch lives inside it).
    assert app_src.count("fetch(") == 1

    # Password-masked session token input exists in the settings/execution panel.
    assert 'id="setApiToken" type="password"' in app_src

    # Reconcile + acknowledge + multi-exchange wiring contracts.
    assert "/api/exec/reconcile" in app_src
    assert "acknowledge: true" in app_src
    assert "/api/exec/exchanges" in app_src
    assert "execution_wired" in app_src
    assert 'T("ex_badge_live_wired")' in app_src
    assert 'T("ex_badge_adapter_only")' in app_src
    assert "reconcile_halted" in app_src
    assert "safety_halted" in app_src
    assert "safety_halt_reason" in app_src
    assert "breaker_force_closed" in app_src
    assert "pnl_source" in app_src
    assert "reconcile_last_status" in app_src

    # Live confirm uses live_confirm_required, never expects a server-side plaintext phrase.
    assert "live_confirm_required" in app_src
    assert "live_confirm_phrase" not in app_src
    assert "confirm_live" in app_src

    # Top alert banner exists in HTML and is updated by app.js.
    assert 'id="safetyHaltBanner"' in html_src
    assert "safetyHaltBanner" in app_src

    # Polling hygiene: no bare setInterval; backoff-aware recursive setTimeout,
    # visibility handling, beforeunload teardown and authenticated fetch SSE stream.
    assert "setInterval" not in app_src
    assert "clearInterval" not in app_src
    assert "setTimeout(run," in app_src
    assert "Math.pow(2, failures)" in app_src
    assert "60000" in app_src
    assert "document.hidden" in app_src
    assert "visibilitychange" in app_src
    assert "beforeunload" in app_src
    assert "teardownPollers" in app_src
    assert "inFlight" in app_src
    assert "new EventSource" not in app_src
    assert "EventSource" not in app_src
    assert "AbortController" in app_src
    assert "disconnectStream" in app_src
    assert "controller.abort()" in app_src
    assert 'apiFetch("/api/stream"' in app_src
    assert 'Accept: "text/event-stream"' in app_src
    assert 'TextDecoder("utf-8", { stream: true })' in app_src
    assert "streamController" in app_src


def test_web_ui_esc_escapes_html_and_quotes():
    app_src = _read("app.js")
    match = re.search(r"const esc = [^\n]+;", app_src)
    assert match, "esc helper not found"
    assert '"&quot;"' in match.group(0) and '"&#39;"' in match.group(0)
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    script = match.group(0) + '\nconsole.log(esc("&<>\\"\'"));\n'
    proc = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "&amp;&lt;&gt;&quot;&#39;"


def test_stream_endpoint_requires_x_api_key_when_token_configured(monkeypatch):
    prev = (SRV.DEMO_MODE, SRV.demo_engine, SRV.manager, SRV.engine)
    try:
        engine = SRV.enable_demo_mode()

        def _bounded_stream():
            yield 'event: snapshot\ndata: {"log": [], "cur": null}\n\n'

        monkeypatch.setattr(engine, "stream_events", _bounded_stream)
        token = "wave2-stream-test-token"
        monkeypatch.setenv("TRADER_API_TOKEN", token)
        client = TestClient(SRV.app)

        unauth = client.get("/api/stream")
        assert unauth.status_code == 401

        with client.stream("GET", "/api/stream", headers={"X-API-Key": token}) as resp:
            assert resp.status_code == 200
            assert resp.headers["content-type"].startswith("text/event-stream")
            body = resp.read()
        assert b"event: snapshot" in body
    finally:
        SRV.DEMO_MODE, SRV.demo_engine, SRV.manager, SRV.engine = prev


def test_web_ui_demo_end_to_end_http_and_api_token_auth(monkeypatch):
    prev = (SRV.DEMO_MODE, SRV.demo_engine, SRV.manager, SRV.engine)
    try:
        SRV.enable_demo_mode()
        monkeypatch.delenv("TRADER_API_TOKEN", raising=False)
        client = TestClient(SRV.app)

        # Static UI assets.
        index = client.get("/")
        assert index.status_code == 200
        assert 'id="safetyHaltBanner"' in index.text
        assert "/static/app.js" in index.text
        app_js = client.get("/static/app.js")
        assert app_js.status_code == 200
        assert "apiFetch" in app_js.text and "sessionStorage" in app_js.text
        i18n_js = client.get("/static/i18n.js")
        assert i18n_js.status_code == 200
        assert "ex_badge_live_wired" in i18n_js.text

        # Core demo API endpoints.
        state = client.get("/api/state")
        assert state.status_code == 200 and state.json()["demo"] is True
        packs = client.get("/api/packs")
        assert packs.status_code == 200 and packs.json()["packs"]
        status = client.get("/api/exec/status")
        assert status.status_code == 200
        status_data = status.json()
        assert status_data["config"]["mode"] == "paper"
        assert "live_confirm_phrase" not in status.text

        # Multi-exchange honesty: Binance/OKX/Bybit wired, Hyperliquid adapter-only.
        exchanges = client.get("/api/exec/exchanges")
        assert exchanges.status_code == 200
        by_id = {x["id"]: x for x in exchanges.json()["exchanges"]}
        for adapter_id in ("binance", "okx", "bybit"):
            assert by_id[adapter_id]["execution_wired"] is True
            assert by_id[adapter_id]["status"] == "live_wired"
        assert by_id["hyperliquid"]["execution_wired"] is False
        assert by_id["hyperliquid"]["status"] == "adapter_only"

        # Reconcile status contract.
        reconcile_status = client.get("/api/exec/reconcile")
        assert reconcile_status.status_code == 200
        rs = reconcile_status.json()
        assert rs["ok"] is True
        for key in ("reconcile_halted", "safety_halted", "reconcile_last_status"):
            assert key in rs

        # X-API-Key auth flow applies to all /api routes when token configured.
        token = "wave2-test-token"
        monkeypatch.setenv("TRADER_API_TOKEN", token)
        assert client.get("/api/state").status_code == 401
        assert client.get("/api/exec/status").status_code == 401
        assert client.post("/api/toggle").status_code == 401
        assert client.get("/api/state", headers={"X-API-Key": "wrong"}).status_code == 401

        authed_state = client.get("/api/state", headers={"X-API-Key": token})
        assert authed_state.status_code == 200 and authed_state.json()["demo"] is True
        authed_status = client.get("/api/exec/status", headers={"X-API-Key": token})
        assert authed_status.status_code == 200
        authed_exchanges = client.get("/api/exec/exchanges", headers={"X-API-Key": token})
        assert authed_exchanges.status_code == 200
        toggled = client.post("/api/toggle", headers={"X-API-Key": token})
        assert toggled.status_code == 200

        # Reconcile now / acknowledge endpoints work in paper mode with auth.
        rec = client.post(
            "/api/exec/reconcile", json={"symbol": "BTCUSDT"},
            headers={"X-API-Key": token},
        )
        assert rec.status_code == 200 and rec.json()["status"] == "skipped"
        ack = client.post(
            "/api/exec/reconcile", json={"symbol": "BTCUSDT", "acknowledge": True},
            headers={"X-API-Key": token},
        )
        assert ack.status_code == 200 and ack.json()["ok"] is True

        # Static pages stay available without token.
        assert client.get("/").status_code == 200
        assert client.get("/static/app.js").status_code == 200
        assert client.get("/static/i18n.js").status_code == 200
    finally:
        SRV.DEMO_MODE, SRV.demo_engine, SRV.manager, SRV.engine = prev


def test_demo_exec_status_matches_safety_and_reconcile_schema(monkeypatch):
    prev = (SRV.DEMO_MODE, SRV.demo_engine, SRV.manager, SRV.engine)
    try:
        SRV.enable_demo_mode()
        monkeypatch.delenv("TRADER_API_TOKEN", raising=False)
        client = TestClient(SRV.app)

        res = client.get("/api/exec/status")
        assert res.status_code == 200
        data = res.json()
        for key in (
            "live_confirm_required", "live_armed", "reconcile_halted",
            "safety_halted", "safety_halt_reason", "pnl_source",
            "breaker_triggered", "breaker_force_closed", "last_reconcile",
        ):
            assert key in data, f"missing demo /api/exec/status field: {key}"
        assert data["config"]["mode"] == "paper"
        assert data["live_confirm_required"] is True
        assert data["live_armed"] is False
        assert data["reconcile_halted"] is False
        assert data["safety_halted"] is False
        assert data["safety_halt_reason"] == ""
        assert data["pnl_source"] == "paper"
        assert data["breaker_triggered"] is False
        assert data["breaker_force_closed"] is False
        assert data["last_reconcile"] == {
            "ok": True, "mode": "paper", "status": "skipped", "drifts": [],
        }
        assert "live_confirm_phrase" not in res.text
        assert "ENABLE_LIVE_TRADING" not in res.text
    finally:
        SRV.DEMO_MODE, SRV.demo_engine, SRV.manager, SRV.engine = prev


def test_version_parity_pyproject_matches_mcp_server_info():
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    project_block = pyproject.split("[project]", 1)[1]
    match = re.search(r'^version\s*=\s*"([^"]+)"', project_block, re.M)
    assert match, "project version not found in pyproject.toml"
    assert match.group(1) == MCP.SERVER_INFO["version"] == "0.5.0"


def test_web_ui_multi_exchange_venue_selector_and_okx_passphrase_contract():
    app_src = (ROOT / "web" / "static" / "app.js").read_text(encoding="utf-8")
    assert 'id="exVenue"' in app_src
    for venue in ('value="binance"', 'value="okx"', 'value="bybit"'):
        assert venue in app_src
    assert 'id="exTestPass"' in app_src and 'id="exLivePass"' in app_src
    assert "okx_testnet_passphrase" in app_src and "okx_live_passphrase" in app_src
    assert "exchange: venue" in app_src
