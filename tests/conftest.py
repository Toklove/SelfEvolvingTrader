"""Pytest 隔离配置：避免本地 .env 或 web/.multi_settings.json 中的实盘成本参数污染单元测试。"""
from __future__ import annotations
import pytest
from sim import config as C


@pytest.fixture(autouse=True)
def _reset_default_sim_costs(monkeypatch):
    monkeypatch.setattr(C, "SPREAD_BPS", 0.0)
    monkeypatch.setattr(C, "SLIPPAGE_BPS", 0.0)
    monkeypatch.setattr(C, "COMMISSION_BPS", 0.0)
