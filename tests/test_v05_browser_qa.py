"""v0.5.0 Wave 3 Track 3: offline regression gates for the real-browser Web UI QA.

These tests are fast, offline, and lock in every layout/i18n/JS defect caught
while inspecting the live `--demo` terminal in a real browser.
"""
from __future__ import annotations

import pathlib
import re
import shutil
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
STATIC = ROOT / "web" / "static"


def _read(name: str) -> str:
    return (STATIC / name).read_text(encoding="utf-8")


def _i18n_maps() -> tuple[dict[str, str], dict[str, str]]:
    src = _read("i18n.js")
    en_block = src.split("en: {")[1].split("zh: {")[0]
    zh_block = src.split("zh: {")[1].split("function resolveInitialLang")[0]

    def parse(block: str) -> dict[str, str]:
        out: dict[str, str] = {}
        for m in re.finditer(r'^\s+([a-z0-9_]+):\s*("(?:[^"\\]|\\.)*")\s*,?\s*$', block, re.M):
            out[m.group(1)] = m.group(2)
        return out

    return parse(en_block), parse(zh_block)


@pytest.mark.parametrize(
    "relpath",
    sorted(str(p.relative_to(STATIC)) for p in STATIC.rglob("*.js")),
)
def test_browser_qa_all_static_js_syntax(relpath: str):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    path = STATIC / relpath
    proc = subprocess.run(
        [node, "--check", str(path)],
        capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0, f"{relpath}: {proc.stderr or proc.stdout}"


def test_browser_qa_index_html_has_no_duplicate_ids():
    html = _read("index.html")
    ids = re.findall(r'\bid="([^"]+)"', html)
    dupes = sorted({i for i in ids if ids.count(i) > 1})
    assert not dupes, f"duplicate HTML ids in index.html: {dupes}"


def test_browser_qa_i18n_t_calls_and_html_keys_resolve_in_en_and_zh():
    en, zh = _i18n_maps()
    assert en, "failed to parse EN dictionary"
    assert zh, "failed to parse ZH dictionary"

    app_src = _read("app.js")
    html_src = _read("index.html")
    js_keys = set(re.findall(r"\b(?:T|I18N\.t)\(\s*[\"']([^\"']+)[\"']", app_src))
    html_keys = set(re.findall(r'data-i18n(?:-[a-z]+)?="([^"]+)"', html_src))
    used = js_keys | html_keys
    assert js_keys, "no literal T(\"...\") keys found in app.js"
    assert html_keys, "no data-i18n keys found in index.html"

    missing_en = sorted(used - set(en))
    missing_zh = sorted(used - set(zh))
    assert not missing_en, f"keys missing from EN: {missing_en}"
    assert not missing_zh, f"keys missing from ZH: {missing_zh}"


def test_browser_qa_css_custom_properties_are_defined():
    css = _read("style.css")
    used = set(re.findall(r"var\(\s*(--[a-zA-Z0-9_-]+)", css))
    assert used, "no CSS custom properties referenced in style.css"
    declared = set(re.findall(r"(--[a-zA-Z0-9_-]+)\s*:", css))
    declared |= set(re.findall(r"@property\s+(--[a-zA-Z0-9_-]+)", css))
    # Inline custom properties such as style="--c: var(--res)" in markup/app templates.
    inline = _read("index.html") + "\n" + _read("app.js")
    declared |= set(re.findall(r"(--[a-zA-Z0-9_-]+)\s*:", inline))
    missing = sorted(used - declared)
    assert not missing, f"undefined CSS custom properties: {missing}"


def test_browser_qa_regression_hidden_attribute_overrides_icon_button_flex():
    # The Acknowledge / Reset Halt button uses .icon-btn (display:inline-flex)
    # and relies on [hidden]; without !important it leaked into the live UI.
    css = _read("style.css")
    assert re.search(r"\[hidden\]\s*\{\s*display:\s*none\s*!important;\s*\}", css)


def test_browser_qa_regression_exec_console_buttons_and_kill_switch_wrap():
    app_src = _read("app.js")
    css = _read("style.css")

    # Settings execution actions use the dedicated wrapping row instead of inline styles.
    assert 'class="set-row settings-actions exec-actions"' in app_src
    assert re.search(r"#tab-settings \.exec-actions\s*\{[^}]*flex-wrap:\s*wrap", css)
    assert re.search(r"#tab-settings \.exec-actions \.icon-btn\s*\{[^}]*justify-content:\s*center", css)

    # The long English kill-switch label was clipped at 322px; allow clean wrapping.
    kill_rule = re.search(r"\.exec-kill\s*\{([^}]*)\}", css)
    assert kill_rule, ".exec-kill rule missing"
    body = kill_rule.group(1)
    assert re.search(r"white-space:\s*normal", body)
    assert re.search(r"height:\s*auto", body)
    assert re.search(r"min-height:\s*26px", body)


def test_browser_qa_regression_exchange_badges_do_not_overflow():
    css = _read("style.css")
    item = re.search(r"\.ex-item\s*\{([^}]*)\}", css)
    name = re.search(r"\.ex-name\s*\{([^}]*)\}", css)
    badge = re.search(r"\.ex-wired\s*\{([^}]*)\}", css)
    assert item and "min-width: 0" in item.group(1)
    assert name and "min-width: 0" in name.group(1)
    assert name and "text-overflow: ellipsis" in name.group(1)
    assert badge and "flex: 0 0 auto" in badge.group(1) and "white-space: nowrap" in badge.group(1)


def test_browser_qa_regression_card_headers_and_progress_wrap_cleanly():
    css = _read("style.css")
    for selector in (".card-h", ".prog-head"):
        rule = re.search(re.escape(selector) + r"\s*\{([^}]*)\}", css)
        assert rule, f"{selector} rule missing"
        assert "flex-wrap: wrap" in rule.group(1), f"{selector} must wrap on narrow sidebar"
    # A sole-child .prog-head header (e.g. #trainStatusText) must stay left-aligned;
    # only pair rows with a trailing metric may push their last child to the right.
    assert ".prog-head > :last-child:not(:first-child) { flex: 0 0 auto; margin-left: auto; }" in css
    assert not re.search(r"\.prog-head\s*>\s*:last-child\s*\{[^}]*margin-left:\s*auto", css)


def test_browser_qa_regression_pnl_source_single_colon_no_duplication():
    en, zh = _i18n_maps()
    app_src = _read("app.js")
    assert en["ex_pnl_source"] == '"PnL Source"'
    assert zh["ex_pnl_source"] == '"盈亏来源"'
    assert not zh["ex_pnl_source"].rstrip('"').endswith((":", "："))
    assert '<span>${T("ex_pnl_source")}: <b>' in app_src


def test_browser_qa_regression_custom_select_exposes_full_title_and_token_placeholder_fits():
    app_src = _read("app.js")
    assert 'const lbl = btn.querySelector(".c-sel-lbl");' in app_src
    assert 'const text = opt ? opt.textContent : (sel.value || "—");' in app_src
    assert 'lbl.textContent = text;' in app_src
    assert 'btn.title = text;' in app_src

    en, zh = _i18n_maps()
    assert en["ph_api_token"] == '"Paste TRADER_API_TOKEN"'
    assert zh["ph_api_token"] == '"粘贴 TRADER_API_TOKEN"'
