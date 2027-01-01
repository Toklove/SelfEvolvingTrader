"""实战看盘服务。启动：python -m web.server  然后打开 http://127.0.0.1:8777/

默认绑定 127.0.0.1（可通过 --host / TRADER_HOST 覆盖）。/replay/ 下是回放器（viz 目录）。
"""
from __future__ import annotations

import argparse
from contextlib import asynccontextmanager
import hmac
import ipaddress
import json
import logging
import os
import re
import sys
import threading
from urllib.parse import urlparse
from uuid import uuid4
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fastapi import FastAPI, Query, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

from sim import budget as BUDGET, cards as CARDS, config as C, llm as LLM
from sim.config import CYCLES
from web import binance_exec as EXEC_MOD, notify as NOTIFY
from web.card_browser import browse_cards
from web.live import LiveEngine, saved_market
from web.trainer import TRAINER

STATIC = Path(__file__).resolve().parent / "static"
VIZ = ROOT / "viz"
HOST = os.environ.get("TRADER_HOST", "127.0.0.1").strip() or "127.0.0.1"
BIND_HOST: str | None = None
PORT = int(os.environ.get("TRADER_PORT", "8777"))
RUN_ID = uuid4().hex
_LOG = logging.getLogger(__name__)
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
MAX_IMPORT_CARDS = 500
MAX_CARD_STRING_LEN = 4000
MAX_IMPORT_BODY_BYTES = 2_000_000

DEMO_MODE = C._env_flag("TRADER_DEMO", False)
demo_engine = None
manager = None
engine = None


def _effective_bind_host() -> str:
    if BIND_HOST:
        return str(BIND_HOST).strip().lower()
    env_host = os.environ.get("TRADER_HOST", "").strip()
    if env_host:
        return env_host.lower()
    return str(HOST or "127.0.0.1").strip().lower()


def _is_loopback_host(host: str) -> bool:
    h = str(host or "").strip().lower().strip("[]")
    return h in _LOOPBACK_HOSTS


def _api_token() -> str:
    return os.environ.get("TRADER_API_TOKEN", "").strip()


def _request_token(req: Request) -> str:
    auth = req.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    api_key = req.headers.get("x-api-key", "").strip()
    return api_key


def _token_valid(req: Request, expected: str | None = None) -> bool:
    expected = _api_token() if expected is None else expected.strip()
    if not expected:
        return False
    provided = _request_token(req)
    if not provided:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


_HOSTNAME_RE = re.compile(
    r"^(?=.{1,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)"
    r"(\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*$"
)


def _is_safe_hostname(host: str) -> bool:
    h = (host or "").strip().lower().strip("[]")
    if not h:
        return False
    try:
        ipaddress.ip_address(h)
        return True
    except ValueError:
        pass
    return bool(_HOSTNAME_RE.fullmatch(h))


def _split_host_port(host_header: str) -> tuple[str, int | None]:
    h = (host_header or "").strip().lower()
    if not h:
        return "", None
    if h.startswith("["):
        end = h.find("]")
        if end < 0:
            return "", None
        hostname = h[1:end]
        rest = h[end + 1:]
        if not rest:
            return hostname, None
        if rest.startswith(":"):
            try:
                return hostname, int(rest[1:])
            except ValueError:
                return "", None
        return "", None
    if ":" in h:
        hostname, port_s = h.rsplit(":", 1)
        try:
            return hostname, int(port_s)
        except ValueError:
            return "", None
    return h, None


def _origin_matches_request(origin: str, req: Request) -> bool:
    """严格校验 Origin/Referer：要求 scheme + 精确 hostname + 端口匹配允许来源。

    不单独信任可伪造的 Host 头；Loopback/指定绑定地址只允许对应本机 hostname，
    防止 http://localhost.evil.com 之类后缀绕过。
    """
    try:
        parsed = urlparse(origin)
    except Exception:
        return False
    if parsed.scheme.lower() not in ("http", "https"):
        return False
    if parsed.username or parsed.password or "@" in parsed.netloc:
        return False
    origin_host = (parsed.hostname or "").strip().lower()
    if not origin_host or not _is_safe_hostname(origin_host):
        return False
    req_scheme = (req.url.scheme or "http").lower()
    if parsed.scheme.lower() != req_scheme:
        return False
    default_port = 443 if req_scheme == "https" else 80
    try:
        origin_port = parsed.port if parsed.port is not None else default_port
    except ValueError:
        return False
    req_hostname, req_port = _split_host_port(req.headers.get("host") or "")
    if req_port is None:
        req_port = default_port
    if origin_port != req_port:
        return False

    bind_host = _effective_bind_host()
    allowed_hosts: set[str] = set()
    if _is_loopback_host(bind_host):
        allowed_hosts.update({"127.0.0.1", "localhost", "::1"})
        if bind_host:
            allowed_hosts.add(bind_host)
        if req_hostname == "testserver":
            allowed_hosts.add("testserver")
    elif bind_host not in ("", "0.0.0.0", "::", "[::]"):
        allowed_hosts.add(bind_host)
    if not allowed_hosts and req_hostname and _is_safe_hostname(req_hostname):
        # Wildcard bind (0.0.0.0/::): only exact request Host hostname is acceptable.
        allowed_hosts.add(req_hostname)
    return origin_host in allowed_hosts


def _warn_if_insecure_bind() -> None:
    host = _effective_bind_host()
    if _is_loopback_host(host):
        return
    if _api_token():
        _LOG.warning("SECURITY: 服务监听非本机地址 %s，已启用 TRADER_API_TOKEN 鉴权", host)
    else:
        msg = (f"SECURITY WARNING: 服务绑定到非本机地址 {host} 且未配置 TRADER_API_TOKEN；"
               "所有写操作与实盘模式切换将被拒绝，请设置强随机 TRADER_API_TOKEN。")
        _LOG.warning(msg)
        print(msg, file=sys.stderr)


def enable_demo_mode():
    """Switch the FastAPI app into zero-API-key offline demo mode."""
    global DEMO_MODE, demo_engine, manager, engine
    from web.demo import DemoEngine
    DEMO_MODE = True
    demo_engine = DemoEngine()
    manager = None
    engine = None
    return demo_engine


if DEMO_MODE:
    enable_demo_mode()
elif C.MULTI_MARKET_ENABLED:
    from web.markets import MarketManager
    manager = MarketManager()
else:
    symbol, interval, source = saved_market()
    engine = LiveEngine(symbol, interval, source=source)


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    _warn_if_insecure_bind()
    target = demo_engine or manager or engine
    if target is not None:
        threading.Thread(target=target.start, daemon=True).start()
    try:
        yield
    finally:
        TRAINER.stop()
        if target is not None:
            target.stop()


app = FastAPI(title="Self-Evolving Trader Live", lifespan=_lifespan)


@app.middleware("http")
async def _auth_and_csrf_middleware(request: Request, call_next):
    path = request.url.path or ""
    method = request.method.upper()
    if not path.startswith("/api/") or method == "OPTIONS":
        return await call_next(request)
    mutating = method not in ("GET", "HEAD")
    token = _api_token()
    authenticated = _token_valid(request, token) if token else False
    host = _effective_bind_host()
    loopback = _is_loopback_host(host)
    if mutating:
        origin = request.headers.get("origin") or request.headers.get("referer")
        if origin and not authenticated and not _origin_matches_request(origin, request):
            return JSONResponse({"ok": False, "error": "跨域请求被拒绝"}, status_code=403)
    if token:
        if not authenticated:
            return JSONResponse({"ok": False, "error": "需要有效的 API 令牌"}, status_code=401)
    elif not loopback and mutating:
        return JSONResponse(
            {"ok": False, "error": "非本机监听必须配置 TRADER_API_TOKEN 才能执行写操作"},
            status_code=403,
        )
    return await call_next(request)


def _sanitize_import_value(value, *, depth: int = 0):
    if depth > 6:
        raise ValueError("导入数据嵌套层级过深")
    if isinstance(value, str):
        if len(value) > MAX_CARD_STRING_LEN:
            raise ValueError("导入数据字段内容过长")
        return _CONTROL_CHARS_RE.sub("", value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, list):
        if len(value) > 1000:
            raise ValueError("导入数据数组过长")
        return [_sanitize_import_value(item, depth=depth + 1) for item in value]
    if isinstance(value, dict):
        if len(value) > 100:
            raise ValueError("导入数据对象字段过多")
        cleaned = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError("导入数据字段名必须为字符串")
            clean_key = _CONTROL_CHARS_RE.sub("", key)
            if not clean_key or len(clean_key) > 128:
                raise ValueError("导入数据字段名无效")
            cleaned[clean_key] = _sanitize_import_value(item, depth=depth + 1)
        return cleaned
    raise ValueError("导入数据包含不支持的数据类型")


def _validate_cards_import_payload(payload):
    """严格校验并清理经验卡导入 JSON，限制卡片数量、字段长度与控制字符。"""
    if isinstance(payload, list):
        payload = {"cards": payload}
    if not isinstance(payload, dict):
        raise ValueError("导入数据必须是 JSON 对象或数组")
    raw_cycles = payload.get("cycles")
    raw_cards = payload.get("cards")
    if raw_cycles is None and raw_cards is None:
        raise ValueError("导入 JSON 缺少 cycles 或 cards 字段")
    cards: list = []
    if raw_cycles is not None:
        if not isinstance(raw_cycles, dict):
            raise ValueError("cycles 字段必须为对象")
        for cycle, items in raw_cycles.items():
            if not isinstance(cycle, str):
                raise ValueError("cycle 名称必须为字符串")
            if not isinstance(items, list):
                raise ValueError("每个周期的卡片列表必须为数组")
            cards.extend(items)
    if raw_cards is not None:
        if not isinstance(raw_cards, list):
            raise ValueError("cards 字段必须为数组")
        cards.extend(raw_cards)
    if len(cards) > MAX_IMPORT_CARDS:
        raise ValueError(f"单次导入卡片数量超过上限 {MAX_IMPORT_CARDS}")
    cleaned_payload = _sanitize_import_value(payload)
    # 二次校验清理后的卡片结构，拒绝非对象卡片或缺失 card_id 的畸形条目
    checked: list = []
    if isinstance(cleaned_payload.get("cycles"), dict):
        for items in cleaned_payload["cycles"].values():
            checked.extend(items)
    if isinstance(cleaned_payload.get("cards"), list):
        checked.extend(cleaned_payload["cards"])
    for card in checked:
        if not isinstance(card, dict):
            raise ValueError("卡片条目必须为 JSON 对象")
        cid = card.get("card_id")
        if not isinstance(cid, str) or not cid.strip() or len(cid) > 128:
            raise ValueError("卡片缺少有效的 card_id")
    return cleaned_payload


@app.get('/api/markets')
def api_markets():
    if demo_engine is not None:
        return demo_engine.list_markets()
    if manager is not None:
        return manager.list_markets()
    return JSONResponse({"error": "Multi-market mode is disabled"}, status_code=404)


@app.post('/api/markets')
async def api_add_markets(req: Request):
    if demo_engine is not None:
        return JSONResponse({"ok": False, "error": "Demo mode uses fixed sample markets"}, status_code=400)
    if manager is not None:
        return await run_in_threadpool(manager.add, await req.json())
    return JSONResponse({"ok": False, "error": "Multi-market mode is disabled"}, status_code=404)


@app.post('/api/markets/{market_id}/select')
def api_select_market(market_id: str):
    if demo_engine is not None:
        return demo_engine.select(market_id)
    if manager is not None:
        return manager.select(market_id)
    return JSONResponse({"ok": False, "error": "Multi-market mode is disabled"}, status_code=404)


@app.delete('/api/markets/{market_id}')
def api_remove_market(market_id: str):
    if demo_engine is not None:
        return JSONResponse({"ok": False, "error": "Demo mode uses fixed sample markets"}, status_code=400)
    if manager is not None:
        return manager.remove(market_id)
    return JSONResponse({"ok": False, "error": "Multi-market mode is disabled"}, status_code=404)


def _read(method, *args):
    if demo_engine is not None:
        data = getattr(demo_engine, method)(*args)
    elif manager is not None:
        data = manager.read(method, *args)
    else:
        data = getattr(engine, method)(*args)
        if method in ('state', 'get_config'):
            data = dict(data, multi_market=False)
    if method == 'state':
        data['run_id'] = RUN_ID
    return JSONResponse(data)


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-store"})


@app.get("/api/state")
def api_state():
    return _read('state')


@app.get("/api/bars")
def api_bars():
    return _read('bars')


@app.get("/api/heat")
def api_heat(since: int = 0):
    return _read('heat_payload', since)


@app.get("/api/trace")
def api_trace():
    return _read('trace')


@app.post("/api/toggle")
def api_toggle(req: Request):
    if demo_engine is not None:
        return JSONResponse({"paused": demo_engine.toggle_pause()})
    if manager is not None:
        return JSONResponse(manager.toggle(req.headers.get('x-market-id')))
    return JSONResponse({"paused": engine.toggle_pause()})


@app.post("/api/switch")
async def api_switch(req: Request):
    body = await req.json()
    if demo_engine is not None:
        return JSONResponse({"ok": True, "config": demo_engine.get_config()})
    if manager is not None:
        return await run_in_threadpool(manager.set_config, body, req.headers.get('x-market-id'), switch_only=True)
    return JSONResponse(engine.request_switch(body.get("symbol"), body.get("interval"), body.get("source")))


@app.get("/api/config")
def api_config():
    return _read('get_config')


@app.get("/api/packs")
def api_packs():
    from sim import packs as PACKS
    return JSONResponse({
        "active": demo_engine.strategy_pack if demo_engine is not None else C.get_strategy_pack(),
        "packs": PACKS.list_packs(),
    })


@app.post("/api/config")
async def api_set_config(req: Request):
    body = await req.json()
    if demo_engine is not None:
        return JSONResponse(demo_engine.set_config(body))
    if manager is not None:
        return await run_in_threadpool(manager.set_config, body, req.headers.get('x-market-id'))
    result = engine.set_config(body)
    if result.get('config') is not None:
        result['config']['multi_market'] = False
    return JSONResponse(result)


@app.get("/api/experience-cards")
def api_experience_cards(
    source: str = "backtest",
    cycle: str = CYCLES[0],
    page: int = Query(1, ge=1),
    polarity: str = "all",
    symbol: str = "",
    q: str = "",
    status: str = "all",
):
    if source not in ("backtest", "live") or cycle not in CYCLES:
        return JSONResponse({"error": "无效的经验卡来源或市场周期"}, status_code=400)
    if polarity not in ("all", "win", "loss", "neutral") or status not in ("all", "active", "disabled"):
        return JSONResponse({"error": "无效的筛选条件"}, status_code=400)
    if demo_engine is not None:
        return JSONResponse(
            demo_engine.browse_cards(cycle, page, polarity=polarity, status=status, q=q),
            headers={"Cache-Control": "no-store"},
        )
    return JSONResponse(
        browse_cards(source, cycle, page, polarity=polarity, symbol=symbol, q=q, status=status),
        headers={"Cache-Control": "no-store"},
    )


@app.get("/api/experience-cards/export")
def api_export_cards():
    return JSONResponse(
        CARDS.export_all_cards(),
        headers={
            "Cache-Control": "no-store",
            "Content-Disposition": 'attachment; filename="experience_cards_backup.json"',
        },
    )


@app.post("/api/experience-cards/import")
async def api_import_cards(req: Request):
    try:
        try:
            content_length = int(req.headers.get("content-length") or 0)
        except ValueError:
            content_length = 0
        if content_length > MAX_IMPORT_BODY_BYTES:
            return JSONResponse({"ok": False, "error": "导入文件过大"}, status_code=413)
        # 对实际读取到的请求体字节数强制限流，不信任可伪造的 Content-Length 头
        chunks: list[bytes] = []
        total = 0
        async for chunk in req.stream():
            if not chunk:
                continue
            total += len(chunk)
            if total > MAX_IMPORT_BODY_BYTES:
                return JSONResponse({"ok": False, "error": "导入文件过大"}, status_code=413)
            chunks.append(chunk)
        raw_body = b"".join(chunks)
        if not raw_body:
            return JSONResponse({"ok": False, "error": "导入数据不能为空"}, status_code=400)
        payload = json.loads(raw_body.decode("utf-8"))
        payload = _validate_cards_import_payload(payload)
        res = await run_in_threadpool(CARDS.import_cards, payload)
        return JSONResponse({"ok": True, **res})
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)


@app.post("/api/experience-cards/diff")
async def api_diff_cards(req: Request):
    try:
        payload = await req.json()
        res = await run_in_threadpool(CARDS.diff_cards, payload)
        return JSONResponse({"ok": True, **res})
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)


@app.post("/api/experience-cards/{cycle}/{card_id}/toggle")
async def api_toggle_card(cycle: str, card_id: str, req: Request):
    if cycle not in CYCLES:
        return JSONResponse({"ok": False, "error": "无效的市场周期"}, status_code=400)
    try:
        body = await req.json()
    except Exception:
        body = {}
    disabled = bool(body.get("disabled", True))
    ok = demo_engine.toggle_card(cycle, card_id, disabled) if demo_engine is not None else CARDS.set_card_disabled(cycle, card_id, disabled)
    if not ok:
        return JSONResponse({"ok": False, "error": "未找到该经验卡"}, status_code=404)
    return JSONResponse({"ok": True, "cycle": cycle, "card_id": card_id, "disabled": disabled})


@app.delete("/api/experience-cards/{cycle}/{card_id}")
def api_delete_card(cycle: str, card_id: str):
    if cycle not in CYCLES:
        return JSONResponse({"ok": False, "error": "无效的市场周期"}, status_code=400)
    deleted = demo_engine.delete_card(cycle, card_id) if demo_engine is not None else CARDS.delete_card(cycle, card_id)
    if not deleted:
        return JSONResponse({"ok": False, "error": "未找到该经验卡"}, status_code=404)
    return JSONResponse({"ok": True, "cycle": cycle, "card_id": card_id})


@app.get("/api/train/status")
def api_train_status():
    return JSONResponse(TRAINER.status(), headers={"Cache-Control": "no-store"})


@app.post("/api/train/start")
async def api_train_start(req: Request):
    body = await req.json()
    return JSONResponse(TRAINER.start(body))


@app.post("/api/train/stop")
def api_train_stop():
    return JSONResponse(TRAINER.stop())


@app.get("/api/budget")
def api_budget():
    return JSONResponse(BUDGET.get_status(), headers={"Cache-Control": "no-store"})


@app.post("/api/budget/reset")
def api_budget_reset():
    return JSONResponse({"ok": True, "budget": BUDGET.reset_today()})


@app.post("/api/model/test")
async def api_model_test(req: Request):
    if req.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        return JSONResponse({"ok": False, "error": "请从模型设置页发起连接测试"}, status_code=415)
    result = await run_in_threadpool(LLM.test_connection)
    return JSONResponse(result)


@app.post("/api/feishu/test")
def api_feishu_test(req: Request):
    if req.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        return JSONResponse({"ok": False, "error": "请从飞书通知设置中发起测试"}, status_code=415)
    target = manager.selected()[1] if manager is not None else engine
    return JSONResponse(target.test_feishu())


@app.post("/api/notify/test")
async def api_notify_test(req: Request):
    if req.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        return JSONResponse({"ok": False, "error": "请从通知设置页发起测试"}, status_code=415)
    result = await run_in_threadpool(NOTIFY.test_all)
    return JSONResponse(result)


@app.get("/api/exec/exchanges")
def api_exec_exchanges():
    from web.exchanges import list_exchanges
    return JSONResponse({"exchanges": list_exchanges()})


@app.get("/api/exec/status")
async def api_exec_status(symbol: str = ""):
    if demo_engine is not None:
        return JSONResponse(demo_engine.exec_status(), headers={"Cache-Control": "no-store"})
    sym = symbol.strip().upper()
    if not sym:
        target = manager.selected()[1] if manager is not None else engine
        sym = getattr(target, "symbol", "BTCUSDT") or "BTCUSDT"
    data = await run_in_threadpool(EXEC_MOD.EXEC.status, sym)
    return JSONResponse(data, headers={"Cache-Control": "no-store"})


@app.post("/api/exec/config")
async def api_exec_config(req: Request):
    if req.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        return JSONResponse({"ok": False, "error": "请求格式必须为 JSON"}, status_code=415)
    body = await req.json()
    if not isinstance(body, dict):
        return JSONResponse({"ok": False, "error": "交易执行配置格式错误"}, status_code=400)
    req_mode = str(body.get("mode") or "").strip().lower()
    req_exchange = str(body.get("exchange") or "").strip().lower()
    live_transition = req_mode == "live"
    if not live_transition and req_exchange:
        try:
            cur_cfg = EXEC_MOD.EXEC.get_config()
            live_transition = (cur_cfg.get("mode") == "live"
                               and req_exchange != str(cur_cfg.get("exchange") or "binance"))
        except Exception:
            live_transition = False
    if live_transition:
        if not _is_loopback_host(_effective_bind_host()):
            if not _api_token() or not _token_valid(req):
                return JSONResponse(
                    {"ok": False, "error": "非本机监听切换实盘模式必须配置并验证 TRADER_API_TOKEN"},
                    status_code=403,
                )
    res = await run_in_threadpool(EXEC_MOD.EXEC.set_config, body)
    return JSONResponse(res)


@app.post("/api/exec/test")
async def api_exec_test(req: Request):
    if req.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        return JSONResponse({"ok": False, "error": "请从实盘执行设置页发起测试"}, status_code=415)
    try:
        body = await req.json()
    except Exception:
        body = {}
    res = await run_in_threadpool(EXEC_MOD.EXEC.test_connection, body.get("mode"))
    return JSONResponse(res)


@app.post("/api/exec/emergency-close")
async def api_exec_emergency_close(req: Request):
    if req.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        return JSONResponse({"ok": False, "error": "请求格式必须为 JSON"}, status_code=415)
    try:
        body = await req.json()
    except Exception:
        body = {}
    sym = str(body.get("symbol") or "").strip().upper()
    if not sym:
        target = manager.selected()[1] if manager is not None else engine
        sym = getattr(target, "symbol", "BTCUSDT") or "BTCUSDT"
    res = await run_in_threadpool(EXEC_MOD.EXEC.emergency_close, sym)
    return JSONResponse(res)


@app.get("/api/exec/reconcile")
async def api_exec_reconcile_status():
    cfg = await run_in_threadpool(EXEC_MOD.EXEC.get_config)
    return JSONResponse({
        "ok": True,
        "reconcile_halted": cfg.get("reconcile_halted", False),
        "reconcile_halt_reason": cfg.get("reconcile_halt_reason", ""),
        "reconcile_last_status": cfg.get("reconcile_last_status", ""),
        "reconcile_last_ts": cfg.get("reconcile_last_ts", 0),
        "reconcile_last_drifts": cfg.get("reconcile_last_drifts", []),
        "safety_halted": cfg.get("safety_halted", False),
        "safety_halt_reason": cfg.get("safety_halt_reason", ""),
    }, headers={"Cache-Control": "no-store"})


@app.post("/api/exec/reconcile")
async def api_exec_reconcile(req: Request):
    try:
        body = await req.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    sym = str(body.get("symbol") or "").strip().upper() or None
    if body.get("acknowledge") is True or str(body.get("action") or "").strip().lower() == "acknowledge":
        force = body.get("force") is True or str(body.get("force") or "").strip().lower() in ("1", "true", "yes")
        res = await run_in_threadpool(
            lambda: EXEC_MOD.EXEC.acknowledge_reconcile(sym, force=force)
        )
        return JSONResponse(res)
    local_position = body.get("local_position") if isinstance(body.get("local_position"), dict) else None
    if not sym:
        target = manager.selected()[1] if manager is not None else engine
        sym = getattr(target, "symbol", "BTCUSDT") or "BTCUSDT"
    res = await run_in_threadpool(EXEC_MOD.EXEC.reconcile_with_exchange, local_position, sym)
    return JSONResponse(res)


@app.get("/api/stream")
def api_stream():
    """AI 实时分析：SSE 流式推送（思考 + 正文增量）。"""
    target = demo_engine or manager or engine
    return StreamingResponse(target.stream_events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


app.mount("/static", StaticFiles(directory=STATIC), name="static")
if VIZ.exists():
    app.mount("/replay", StaticFiles(directory=VIZ, html=True), name="replay")


def main(argv: list[str] | None = None):
    import uvicorn
    parser = argparse.ArgumentParser(description="Self-Evolving Trader Live Server")
    parser.add_argument("--host", default=HOST, help=f"监听地址（默认 {HOST}）")
    parser.add_argument("--port", type=int, default=PORT, help=f"监听端口（默认 {PORT}）")
    parser.add_argument("--demo", action="store_true",
                        help="Offline zero-API-key demo mode with synthetic multi-market data & sample cards")
    args = parser.parse_args(argv)
    global BIND_HOST
    BIND_HOST = args.host
    _warn_if_insecure_bind()
    if args.demo and demo_engine is None:
        enable_demo_mode()
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
