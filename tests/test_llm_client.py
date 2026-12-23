"""标准 OpenAI 兼容 LLM 客户端与配置隔离单元测试。"""
from __future__ import annotations

from contextlib import nullcontext
import json
from unittest.mock import Mock

import pytest

from sim import config as C, llm


def test_normalize_base_url_strips_suffix_and_slashes():
    assert llm.normalize_base_url(" https://api.openai.com/v1/ ") == "https://api.openai.com/v1"
    assert llm.normalize_base_url("https://api.deepseek.com/v1/chat/completions") == "https://api.deepseek.com/v1"
    assert llm.normalize_base_url("http://127.0.0.1:11434/v1/chat/completions/") == "http://127.0.0.1:11434/v1"


def test_dotenv_loader_does_not_override_existing_env(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "# comment\n"
        "OPENAI_MODEL=deepseek-chat\n"
        'OPENAI_BASE_URL="https://api.deepseek.com/v1"\n'
        "export TRADER_PORT=9001 # inline comment\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("OPENAI_MODEL", "existing-model")
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("TRADER_PORT", raising=False)

    C.load_dotenv(env_file)
    assert C.os.environ["OPENAI_MODEL"] == "existing-model"
    assert C.os.environ["OPENAI_BASE_URL"] == "https://api.deepseek.com/v1"
    assert C.os.environ["TRADER_PORT"] == "9001"


def test_set_overrides_clears_key_when_switching_base(tmp_path, monkeypatch):
    cfg_file = tmp_path / ".model_cfg.json"
    monkeypatch.setattr(llm, "_CFG_FILE", cfg_file)
    monkeypatch.setattr(llm, "OVERRIDE_BASE", "")
    monkeypatch.setattr(llm, "OVERRIDE_MODEL", "")
    monkeypatch.setattr(llm, "OVERRIDE_KEY", "")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("AI_API_KEY", raising=False)

    llm.set_overrides(base="https://provider-a.example/v1", model="model-a", key="sk-secret-aaaa")
    assert llm.model_config()["has_key"] is True
    assert llm.model_config()["key_mask"] == "sk-****aaaa"

    # 同一地址仅修改模型名、留空 key：保留原有 key
    llm.set_overrides(base="https://provider-a.example/v1/", model="model-a2", key="")
    assert llm.OVERRIDE_KEY == "sk-secret-aaaa"

    # 切换到不同服务商且未提供新 key：必须清空旧 key，避免密钥泄漏
    llm.set_overrides(base="https://provider-b.example/v1", model="model-b", key="")
    assert llm.OVERRIDE_KEY == ""
    assert llm.model_config()["has_key"] is False


def test_chat_standard_endpoint_and_400_fallback(monkeypatch):
    monkeypatch.setattr(llm, "OVERRIDE_BASE", "https://api.example/v1")
    monkeypatch.setattr(llm, "OVERRIDE_MODEL", "test-model")
    monkeypatch.setattr(llm, "OVERRIDE_KEY", "sk-test-12345678")

    seen_payloads = []

    def fake_post(url, headers, json, timeout):
        assert url == "https://api.example/v1/chat/completions"
        assert headers["authorization"] == "Bearer sk-test-12345678"
        seen_payloads.append(dict(json))
        if "reasoning_effort" in json:
            return Mock(status_code=400, text="unsupported reasoning_effort")
        return Mock(
            status_code=200,
            json=lambda: {
                "choices": [{"message": {"content": '{"ok": true}'}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            },
        )

    monkeypatch.setattr(llm.httpx, "post", fake_post)
    diag = {}
    text, usage = llm.chat("sys", "usr", reasoning_effort="low", diagnostics=diag)
    assert text == '{"ok": true}'
    assert usage["prompt_tokens"] == 10
    assert diag["termination"] == "response"
    assert len(seen_payloads) == 2
    assert "reasoning_effort" in seen_payloads[0]
    assert "reasoning_effort" not in seen_payloads[1]


def test_chat_stream_handles_reasoning_and_stream_options_fallback(monkeypatch):
    monkeypatch.setattr(llm, "OVERRIDE_BASE", "https://api.example/v1")
    monkeypatch.setattr(llm, "OVERRIDE_MODEL", "reasoner")
    monkeypatch.setattr(llm, "OVERRIDE_KEY", "sk-test-12345678")

    chunks = [
        "data: " + json.dumps({"choices": [{"delta": {"reasoning_content": "think "}}]}),
        "data: " + json.dumps({"choices": [{"delta": {"content": '{"action":"hold"}'}, "finish_reason": "stop"}]}),
        "data: " + json.dumps({"choices": [], "usage": {"prompt_tokens": 20, "completion_tokens": 8}}),
        "data: [DONE]",
    ]
    calls = []

    def fake_stream(method, url, headers, json, timeout):
        assert method == "POST"
        assert url == "https://api.example/v1/chat/completions"
        calls.append(dict(json))
        if "stream_options" in json:
            return nullcontext(Mock(status_code=400, read=lambda: b"unknown field stream_options"))
        return nullcontext(Mock(status_code=200, iter_lines=lambda: iter(chunks)))

    monkeypatch.setattr(llm.httpx, "stream", fake_stream)
    pieces = []
    diag = {}
    text, usage = llm.chat_stream(
        "sys", "usr",
        on_piece=lambda piece, kind: pieces.append((kind, piece)),
        diagnostics=diag,
    )
    assert text == '{"action":"hold"}'
    assert usage == {"prompt_tokens": 20, "completion_tokens": 8}
    assert pieces == [("reasoning", "think "), ("content", '{"action":"hold"}')]
    assert diag["termination"] == "done"
    assert diag["reasoning_chars"] == 6
    assert len(calls) == 2
    assert "stream_options" not in calls[1]


def test_connection_reports_error_when_key_missing(monkeypatch):
    monkeypatch.setattr(llm, "OVERRIDE_BASE", "https://api.example/v1")
    monkeypatch.setattr(llm, "OVERRIDE_MODEL", "test-model")
    monkeypatch.setattr(llm, "OVERRIDE_KEY", "")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("AI_API_KEY", raising=False)

    res = llm.test_connection()
    assert res["ok"] is False
    assert "OPENAI_API_KEY" in res["error"]


def test_api_model_test_endpoint(monkeypatch):
    from fastapi.testclient import TestClient
    import web.server as server

    monkeypatch.setattr(
        llm,
        "test_connection",
        lambda: {"ok": True, "base": "https://api.example/v1", "model": "m", "latency_ms": 42},
    )
    client = TestClient(server.app)

    r_bad = client.post("/api/model/test", content="not-json", headers={"content-type": "text/plain"})
    assert r_bad.status_code == 415

    r_ok = client.post("/api/model/test", json={})
    assert r_ok.status_code == 200
    assert r_ok.json()["ok"] is True
    assert r_ok.json()["latency_ms"] == 42

