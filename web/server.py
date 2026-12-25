"""实战看盘服务。启动：python -m web.server  然后打开 http://127.0.0.1:8777/

默认绑定 127.0.0.1（可通过 --host / TRADER_HOST 覆盖）。/replay/ 下是回放器（viz 目录）。
"""
from __future__ import annotations

import argparse
from contextlib import asynccontextmanager
import os
import sys
import threading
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
PORT = int(os.environ.get("TRADER_PORT", "8777"))
RUN_ID = uuid4().hex

DEMO_MODE = C._env_flag("TRADER_DEMO", False)
demo_engine = None
manager = None
engine = None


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
        payload = await req.json()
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
    if args.demo and demo_engine is None:
        enable_demo_mode()
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
