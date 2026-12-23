"""Pytest 隔离配置：避免本地 .env / web/.multi_settings.json / web/.exec_cfg.json 污染单元测试或误触测试网/实盘。"""
from __future__ import annotations
import pytest
from sim import config as C
from web import binance_exec as BX


@pytest.fixture(autouse=True)
def _isolate_local_runtime_state(tmp_path, monkeypatch):
    monkeypatch.setattr(C, "SPREAD_BPS", 0.0)
    monkeypatch.setattr(C, "SLIPPAGE_BPS", 0.0)
    monkeypatch.setattr(C, "COMMISSION_BPS", 0.0)
    # 隔离全局执行器，强制所有单测在独立临时目录的 paper 模式下运行，永不向测试网/实盘发单
    paper_bridge = BX.ExecutionBridge(
        cfg_path=tmp_path / "test_exec_cfg.json",
        audit_path=tmp_path / "test_exec_audit.jsonl",
    )
    monkeypatch.setattr(BX, "EXEC", paper_bridge)
