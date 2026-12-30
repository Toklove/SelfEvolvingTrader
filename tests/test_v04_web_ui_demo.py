"""Tests for v0.4.0 Wave 2 Track A: Web UI safety console, session API token,
timer/SSE hygiene and offline demo end-to-end contract."""
from __future__ import annotations

import pathlib
import re
import shutil
import subprocess

import pytest
from fastapi.testclient import TestClient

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
    # visibility handling, beforeunload teardown and EventSource cleanup.
    assert "setInterval" not in app_src
    assert "clearInterval" not in app_src
    assert "setTimeout(run," in app_src
    assert "Math.pow(2, failures)" in app_src
    assert "60000" in app_src
    assert "document.hidden" in app_src
    assert "visibilitychange" in app_src
    assert "beforeunload" in app_src
    assert "teardownPollers" in app_src
    assert "stream.close()" in app_src
    assert "new EventSource" in app_src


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

        # Multi-exchange honesty: Binance wired, others adapter-only.
        exchanges = client.get("/api/exec/exchanges")
        assert exchanges.status_code == 200
        by_id = {x["id"]: x for x in exchanges.json()["exchanges"]}
        assert by_id["binance"]["execution_wired"] is True
        for adapter_id in ("okx", "bybit", "hyperliquid"):
            assert by_id[adapter_id]["execution_wired"] is False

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
