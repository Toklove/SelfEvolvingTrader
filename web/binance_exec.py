"""币安 U 本位永续合约执行器（支持 paper / testnet / live 三模式与生产级风控）。

安全设计原则：
1. 默认模式为 paper（纯模拟，永不向交易所发单）。
2. Testnet 与 Live 密钥完全分离存储（web/.exec_cfg.json，已 gitignore，或环境变量）。
3. 切换到 live 实盘必须提供显式确认口令 `ENABLE_LIVE_TRADING`。
4. 硬风控：逐仓（ISOLATED）默认、固定单笔风险 risk_usdt 按 |entry-sl| 自动算仓位、
   最大名义仓位上限 max_notional_usdt、杠杆上限、每日亏损熔断 max_daily_loss_usdt。
5. 所有本系统挂单统一带 `SET_` 前缀 ClientOrderId，避免误撤用户手动单；
   同时提供一键紧急全撤 + 市价平仓 + 切回 paper 的 Kill Switch。
"""
from __future__ import annotations

from collections import deque
import datetime as dt
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP
import hashlib
import hmac
import json
import logging
import math
import os
from pathlib import Path
import threading
import time
from urllib.parse import urlencode

import httpx

ROOT = Path(__file__).resolve().parent.parent
EXEC_CFG_FILE = ROOT / "web" / ".exec_cfg.json"
EXEC_AUDIT_FILE = ROOT / "web" / ".exec_audit.jsonl"

TESTNET_BASE = "https://testnet.binancefuture.com"
LIVE_BASE = "https://fapi.binance.com"
LIVE_CONFIRM_PHRASE = "ENABLE_LIVE_TRADING"

_LOG = logging.getLogger(__name__)
_CLIENT_PREFIX = "SET_"
# 币安 U 本位合约已将条件单迁至 Algo Order API (/fapi/v1/algoOrder)，旧 /fapi/v1/order 会报 -4120
_ALGO_ORDER_TYPES = frozenset({
    "STOP_MARKET",
    "TAKE_PROFIT_MARKET",
    "STOP",
    "TAKE_PROFIT",
    "TRAILING_STOP_MARKET",
})


class ExecutionError(RuntimeError):
    """交易所接口或风控校验失败。"""


def _quantize_step(value: float, step_str: str, *, rounding=ROUND_DOWN) -> Decimal:
    step = Decimal(str(step_str))
    v = Decimal(str(value))
    if step <= 0:
        return v
    units = (v / step).to_integral_value(rounding=rounding)
    return (units * step).normalize()


def _fmt_dec(d: Decimal) -> str:
    s = format(d, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s or "0"


def _mask(k: str) -> str:
    if not k:
        return ""
    if len(k) <= 8:
        return "****"
    return k[:4] + "****" + k[-4:]


def _today_utc() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")


def _as_bool(value) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on", "y")
    return bool(value)


class BinanceFuturesClient:
    """轻量零依赖签名 REST 客户端（支持 Testnet 与 Live）。"""

    def __init__(self, *, base_url: str, api_key: str, api_secret: str,
                 client: httpx.Client | None = None):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key.strip()
        self.api_secret = api_secret.strip()
        self._client = client or httpx.Client(timeout=httpx.Timeout(10, connect=5))
        self._own_client = client is None
        self._time_offset_ms = 0
        self._time_synced = False
        self._filters: dict[str, dict] = {}
        self._configured_symbols: set[str] = set()
        self._lock = threading.RLock()

    def close(self):
        if self._own_client:
            try:
                self._client.close()
            except Exception:
                pass

    def sync_time(self) -> int:
        r = self._client.get(f"{self.base_url}/fapi/v1/time")
        r.raise_for_status()
        server_ms = int(r.json()["serverTime"])
        self._time_offset_ms = server_ms - int(time.time() * 1000)
        self._time_synced = True
        return self._time_offset_ms

    def _sign_params(self, params: dict) -> str:
        clean = {k: v for k, v in params.items() if v is not None}
        clean["recvWindow"] = 5000
        clean["timestamp"] = int(time.time() * 1000) + self._time_offset_ms
        qs = urlencode(clean)
        sig = hmac.new(
            self.api_secret.encode("utf-8"),
            qs.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        return f"{qs}&signature={sig}"

    def request(self, method: str, path: str, params: dict | None = None,
                *, signed: bool = True) -> dict | list:
        if signed and (not self.api_key or not self.api_secret):
            raise ExecutionError("尚未配置当前环境（Testnet/Live）的币安 API Key 和 Secret")
        if signed and not self._time_synced:
            try:
                self.sync_time()
            except Exception:
                pass

        for attempt in range(2):
            headers = {"X-MBX-APIKEY": self.api_key} if self.api_key else {}
            if signed:
                qs = self._sign_params(params or {})
                url = f"{self.base_url}{path}?{qs}"
                resp = self._client.request(method.upper(), url, headers=headers)
            else:
                resp = self._client.request(method.upper(), f"{self.base_url}{path}",
                                            params=params, headers=headers)
            if resp.status_code == 200:
                return resp.json() if resp.content and resp.content.strip() else {}
            try:
                err = resp.json()
                code = err.get("code")
                msg = err.get("msg") or resp.text[:200]
            except ValueError:
                code, msg = None, resp.text[:200]
            # 时间漂移自动重校并重试一次
            if signed and code == -1021 and attempt == 0:
                self.sync_time()
                continue
            raise ExecutionError(f"币安接口错误 HTTP {resp.status_code} (code={code}): {msg}")
        raise ExecutionError("币安请求重试失败")

    def get_symbol_filters(self, symbol: str) -> dict:
        sym = symbol.upper()
        with self._lock:
            if sym in self._filters:
                return self._filters[sym]
        info = self.request("GET", "/fapi/v1/exchangeInfo", signed=False)
        for item in info.get("symbols") or []:
            name = item.get("symbol")
            if not name:
                continue
            fmap = {f.get("filterType"): f for f in item.get("filters") or []}
            pf = fmap.get("PRICE_FILTER") or {}
            lf = fmap.get("LOT_SIZE") or {}
            mn = fmap.get("MIN_NOTIONAL") or {}
            parsed = {
                "symbol": name,
                "status": item.get("status"),
                "tickSize": str(pf.get("tickSize") or "0.01"),
                "stepSize": str(lf.get("stepSize") or "0.001"),
                "minQty": float(lf.get("minQty") or 0.001),
                "minNotional": float(mn.get("notional") or 5.0),
            }
            with self._lock:
                self._filters[name] = parsed
        with self._lock:
            if sym not in self._filters:
                raise ExecutionError(f"币安合约交易对不存在：{sym}")
            return self._filters[sym]

    def quantize_price(self, symbol: str, price: float) -> str:
        flt = self.get_symbol_filters(symbol)
        return _fmt_dec(_quantize_step(price, flt["tickSize"], rounding=ROUND_HALF_UP))

    def quantize_qty(self, symbol: str, qty: float) -> tuple[Decimal, str]:
        flt = self.get_symbol_filters(symbol)
        d = _quantize_step(qty, flt["stepSize"], rounding=ROUND_DOWN)
        return d, _fmt_dec(d)

    def ensure_margin_and_leverage(self, symbol: str, *, leverage: int, margin_type: str = "ISOLATED"):
        sym = symbol.upper()
        key = f"{sym}:{leverage}:{margin_type}"
        with self._lock:
            if key in self._configured_symbols:
                return
        try:
            self.request("POST", "/fapi/v1/marginType", {"symbol": sym, "marginType": margin_type})
        except ExecutionError as exc:
            # -4046: No need to change margin type; -4047: Open orders exist
            if "-4046" not in str(exc) and "-4047" not in str(exc):
                raise
        self.request("POST", "/fapi/v1/leverage", {"symbol": sym, "leverage": int(leverage)})
        with self._lock:
            self._configured_symbols.add(key)

    def get_account_summary(self) -> dict:
        data = self.request("GET", "/fapi/v2/account")
        usdt = next((a for a in data.get("assets") or [] if a.get("asset") == "USDT"), {})
        return {
            "total_wallet_balance": float(data.get("totalWalletBalance") or usdt.get("walletBalance") or 0.0),
            "available_balance": float(data.get("availableBalance") or usdt.get("availableBalance") or 0.0),
            "total_unrealized_pnl": float(data.get("totalUnrealizedProfit") or 0.0),
            "can_trade": bool(data.get("canTrade", True)),
        }

    def get_position(self, symbol: str) -> dict:
        sym = symbol.upper()
        rows = self.request("GET", "/fapi/v2/positionRisk", {"symbol": sym})
        row = rows[0] if isinstance(rows, list) and rows else {}
        amt = float(row.get("positionAmt") or 0.0)
        return {
            "symbol": sym,
            "position_amt": amt,
            "side": "buy" if amt > 0 else ("sell" if amt < 0 else ""),
            "abs_qty": abs(amt),
            "entry_price": float(row.get("entryPrice") or 0.0),
            "mark_price": float(row.get("markPrice") or 0.0),
            "unrealized_pnl": float(row.get("unRealizedProfit") or 0.0),
            "leverage": int(float(row.get("leverage") or 1)),
            "margin_type": str(row.get("marginType") or ""),
        }

    def get_open_algo_orders(self, symbol: str) -> list[dict]:
        raw = self.request("GET", "/fapi/v1/openAlgoOrders", {"symbol": symbol.upper()})
        rows = raw.get("orders") if isinstance(raw, dict) else raw
        if not isinstance(rows, list):
            return []
        out = []
        for o in rows:
            if not isinstance(o, dict):
                continue
            item = dict(o)
            item["isAlgo"] = True
            item["orderId"] = o.get("algoId") if o.get("algoId") is not None else o.get("orderId")
            item["clientOrderId"] = o.get("clientAlgoId") or o.get("clientOrderId") or ""
            item["type"] = o.get("orderType") or o.get("type") or ""
            item["stopPrice"] = o.get("triggerPrice") or o.get("stopPrice") or ""
            item["origQty"] = o.get("quantity") or o.get("origQty") or ""
            item["status"] = o.get("algoStatus") or o.get("status") or "WORKING"
            out.append(item)
        return out

    def get_open_orders(self, symbol: str) -> list[dict]:
        sym = symbol.upper()
        std_raw = self.request("GET", "/fapi/v1/openOrders", {"symbol": sym})
        std = [dict(o, isAlgo=False) for o in std_raw if isinstance(o, dict)] if isinstance(std_raw, list) else []
        try:
            algo = self.get_open_algo_orders(sym)
        except ExecutionError as exc:
            _LOG.warning("查询币安条件挂单失败 (%s): %s", sym, exc)
            algo = []
        return std + algo

    def get_ticker_price(self, symbol: str) -> float:
        data = self.request("GET", "/fapi/v1/ticker/price", {"symbol": symbol.upper()}, signed=False)
        return float(data["price"])

    def place_order(self, params: dict) -> dict:
        order_type = str(params.get("type") or "").upper()
        if order_type in _ALGO_ORDER_TYPES:
            algo_params = dict(params)
            algo_params.setdefault("algoType", "CONDITIONAL")
            if "stopPrice" in algo_params and "triggerPrice" not in algo_params:
                algo_params["triggerPrice"] = algo_params.pop("stopPrice")
            if "newClientOrderId" in algo_params and "clientAlgoId" not in algo_params:
                algo_params["clientAlgoId"] = algo_params.pop("newClientOrderId")
            return self.request("POST", "/fapi/v1/algoOrder", algo_params)
        return self.request("POST", "/fapi/v1/order", params)

    def cancel_order(self, symbol: str, *, order_id: int | None = None,
                     client_order_id: str | None = None) -> dict:
        params = {"symbol": symbol.upper()}
        if order_id is not None:
            params["orderId"] = int(order_id)
        if client_order_id:
            params["origClientOrderId"] = client_order_id
        return self.request("DELETE", "/fapi/v1/order", params)

    def cancel_algo_order(self, *, algo_id: int | None = None,
                          client_algo_id: str | None = None) -> dict:
        params: dict = {}
        if algo_id is not None:
            params["algoId"] = int(algo_id)
        elif client_algo_id:
            params["clientAlgoId"] = client_algo_id
        return self.request("DELETE", "/fapi/v1/algoOrder", params)

    def cancel_all_orders(self, symbol: str) -> dict:
        sym = symbol.upper()
        res_std = self.request("DELETE", "/fapi/v1/allOpenOrders", {"symbol": sym})
        res_algo = None
        try:
            res_algo = self.request("DELETE", "/fapi/v1/algoOpenOrders", {"symbol": sym})
        except ExecutionError as exc:
            # 无条件挂单或测试环境返回空撤单提示时不阻断紧急平仓流程
            _LOG.warning("全撤条件挂单提示 (%s): %s", sym, exc)
        return {"standard": res_std, "algo": res_algo}

    def query_order(self, symbol: str, *, order_id: int | None = None,
                    client_order_id: str | None = None) -> dict:
        params: dict = {"symbol": symbol.upper()}
        if order_id is not None:
            params["orderId"] = int(order_id)
        if client_order_id:
            params["origClientOrderId"] = client_order_id
        return self.request("GET", "/fapi/v1/order", params)

    def query_algo_order(self, *, algo_id: int | None = None,
                         client_algo_id: str | None = None) -> dict:
        params: dict = {}
        if algo_id is not None:
            params["algoId"] = int(algo_id)
        elif client_algo_id:
            params["clientAlgoId"] = client_algo_id
        return self.request("GET", "/fapi/v1/algoOrder", params)

    def get_income(self, *, symbol: str | None = None, start_time: int | None = None,
                   end_time: int | None = None, income_type: str = "REALIZED_PNL",
                   limit: int = 1000, max_pages: int = 50) -> list[dict]:
        """分页拉取收益流水，按 last_time+1 推进并去重，避免单页 1000 条静默截断。"""
        page_limit = max(1, min(1000, int(limit)))
        max_pages = max(1, min(200, int(max_pages)))
        cursor = int(start_time) if start_time is not None else None
        end_ms = int(end_time) if end_time is not None else None
        rows_all: list[dict] = []
        seen: set[tuple] = set()
        for page in range(max_pages):
            params: dict = {"incomeType": income_type, "limit": page_limit}
            if symbol:
                params["symbol"] = symbol.upper()
            if cursor is not None:
                params["startTime"] = cursor
            if end_ms is not None:
                params["endTime"] = end_ms
            raw = self.request("GET", "/fapi/v1/income", params)
            if not isinstance(raw, list):
                raise ExecutionError("币安收益流水接口返回格式异常")
            if not raw:
                break
            last_time: int | None = None
            for idx, row in enumerate(raw):
                if not isinstance(row, dict):
                    continue
                key = (row.get("tranId"), row.get("time"), row.get("income"), row.get("symbol"))
                if key == (None, None, None, None):
                    key = ("__row__", page, idx, row.get("income"))
                if key in seen:
                    continue
                seen.add(key)
                rows_all.append(row)
                t = row.get("time")
                if t is not None:
                    try:
                        t_int = int(t)
                    except (TypeError, ValueError):
                        t_int = None
                    if t_int is not None and (last_time is None or t_int > last_time):
                        last_time = t_int
            if len(raw) < page_limit:
                break
            if last_time is None:
                break
            next_cursor = last_time + 1
            if cursor is not None and next_cursor <= cursor:
                break
            if end_ms is not None and next_cursor > end_ms:
                break
            cursor = next_cursor
        return rows_all

    def get_daily_realized_pnl(self, *, symbol: str | None = None,
                               start_time_ms: int | None = None,
                               page_limit: int = 1000, max_pages: int = 50) -> float:
        rows = self.get_income(
            symbol=symbol, start_time=start_time_ms, income_type="REALIZED_PNL",
            limit=page_limit, max_pages=max_pages,
        )
        total = 0.0
        for row in rows:
            if not isinstance(row, dict):
                continue
            if str(row.get("incomeType") or "REALIZED_PNL").upper() != "REALIZED_PNL":
                continue
            try:
                total += float(row.get("income") or 0.0)
            except (TypeError, ValueError):
                continue
        return total


class ExecutionBridge:
    """将 LiveEngine 的信号安全同步到 Binance / OKX / Bybit 永续合约的统一执行桥。"""

    def __init__(self, cfg_path: Path | None = None, audit_path: Path | None = None):
        self._cfg_path = cfg_path or EXEC_CFG_FILE
        self._audit_path = audit_path or EXEC_AUDIT_FILE
        self._lock = threading.RLock()
        # 订单变更临界区互斥锁：与短配置/状态锁 self._lock 分离，串行化全部交易所下单/撤单/对账/熔断操作
        self._exec_lock = threading.RLock()
        self._clients: dict[str, object] = {}
        self._recent_logs: deque[dict] = deque(maxlen=40)
        self._seq = 0
        self._cfg = self._load_cfg()
        self._load_recent_audit()

    def _default_cfg(self) -> dict:
        return {
            "exchange": "binance",  # binance | okx | bybit
            "mode": "paper",  # paper | testnet | live
            "testnet_api_key": os.environ.get("BINANCE_TESTNET_API_KEY", "").strip(),
            "testnet_api_secret": os.environ.get("BINANCE_TESTNET_API_SECRET", "").strip(),
            "live_api_key": os.environ.get("BINANCE_LIVE_API_KEY", "").strip(),
            "live_api_secret": os.environ.get("BINANCE_LIVE_API_SECRET", "").strip(),
            "okx_testnet_api_key": os.environ.get("OKX_TESTNET_API_KEY", "").strip(),
            "okx_testnet_api_secret": os.environ.get("OKX_TESTNET_API_SECRET", "").strip(),
            "okx_testnet_passphrase": os.environ.get("OKX_TESTNET_PASSPHRASE", "").strip(),
            "okx_live_api_key": os.environ.get("OKX_LIVE_API_KEY", "").strip(),
            "okx_live_api_secret": os.environ.get("OKX_LIVE_API_SECRET", "").strip(),
            "okx_live_passphrase": os.environ.get("OKX_LIVE_PASSPHRASE", "").strip(),
            "bybit_testnet_api_key": os.environ.get("BYBIT_TESTNET_API_KEY", "").strip(),
            "bybit_testnet_api_secret": os.environ.get("BYBIT_TESTNET_API_SECRET", "").strip(),
            "bybit_live_api_key": os.environ.get("BYBIT_LIVE_API_KEY", "").strip(),
            "bybit_live_api_secret": os.environ.get("BYBIT_LIVE_API_SECRET", "").strip(),
            "testnet_base": os.environ.get("BINANCE_TESTNET_FAPI_BASE", TESTNET_BASE).strip().rstrip("/"),
            "live_base": os.environ.get("BINANCE_LIVE_FAPI_BASE", LIVE_BASE).strip().rstrip("/"),
            "okx_testnet_base": os.environ.get("OKX_TESTNET_BASE", "").strip().rstrip("/"),
            "okx_live_base": os.environ.get("OKX_LIVE_BASE", "").strip().rstrip("/"),
            "bybit_testnet_base": os.environ.get("BYBIT_TESTNET_BASE", "https://api-testnet.bybit.com").strip().rstrip("/"),
            "bybit_live_base": os.environ.get("BYBIT_LIVE_BASE", "https://api.bybit.com").strip().rstrip("/"),
            "risk_usdt": 10.0,            # 每单按止损距离最大允许亏损（USDT）
            "max_notional_usdt": 200.0,   # 单笔最大名义仓位上限（USDT）
            "leverage": 3,                # 默认低杠杆 3x（上限 20x）
            "margin_type": "ISOLATED",    # 默认逐仓 ISOLATED（防连环爆仓）
            "working_type": "CONTRACT_PRICE",  # CONTRACT_PRICE | MARK_PRICE
            "max_daily_loss_usdt": 30.0,  # 当日实盘估算/已实现亏损熔断（0=不限）
            "daily_loss_date": _today_utc(),
            "daily_realized_pnl_usdt": 0.0,
            "daily_unrealized_pnl_usdt": 0.0,
            "daily_effective_pnl_usdt": 0.0,
            "daily_loss_include_unrealized": True,
            "breaker_force_close": True,   # testnet/live 触发日亏熔断后自动撤单并市价平仓
            "breaker_triggered": False,
            "breaker_force_closed": False,
            "breaker_force_closed_symbols": {},  # 当日各品种强平记录（避免 A 品种强平导致 B 品种被跳过）
            "pnl_source": "engine",
            "safety_halted": False,
            "safety_halt_reason": "",
            "reconcile_halted": False,
            "reconcile_halt_reason": "",
            "reconcile_last_status": "",
            "reconcile_last_ts": 0,
            "reconcile_last_drifts": [],
            "reconcile_last_symbol": "",
            "sl_retry_attempts": 3,
            "sl_retry_delay_sec": 0.5,
            "close_retry_attempts": 3,
            "close_retry_delay_sec": 0.5,
            "local_positions": {},
        }

    # ------------------------------------------------------------------
    # Config / credentials
    # ------------------------------------------------------------------
    @staticmethod
    def _creds_for(cfg: dict, exchange: str, phase: str) -> tuple[str, str, str]:
        if exchange == "binance":
            key = str(cfg.get(f"{phase}_api_key") or cfg.get(f"binance_{phase}_api_key") or "").strip()
            secret = str(cfg.get(f"{phase}_api_secret") or cfg.get(f"binance_{phase}_api_secret") or "").strip()
            return key, secret, ""
        key = str(cfg.get(f"{exchange}_{phase}_api_key") or "").strip()
        secret = str(cfg.get(f"{exchange}_{phase}_api_secret") or "").strip()
        passphrase = str(cfg.get(f"{exchange}_{phase}_passphrase") or "").strip()
        return key, secret, passphrase

    @staticmethod
    def _creds_ready(exchange: str, credits: tuple[str, str, str]) -> bool:
        key, secret, passphrase = credits
        if exchange == "okx":
            return bool(key and secret and passphrase)
        return bool(key and secret)

    def _exchange(self) -> str:
        with self._lock:
            ex = str(self._cfg.get("exchange") or "binance").strip().lower()
        return ex if ex in ("binance", "okx", "bybit") else "binance"

    def _load_cfg(self) -> dict:
        cfg = self._default_cfg()
        try:
            raw = json.loads(self._cfg_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                cfg.update(raw)
        except (FileNotFoundError, OSError, json.JSONDecodeError):
            pass
        if str(cfg.get("exchange") or "").strip().lower() not in ("binance", "okx", "bybit"):
            cfg["exchange"] = "binance"
        else:
            cfg["exchange"] = str(cfg["exchange"]).strip().lower()
        if cfg.get("mode") not in ("paper", "testnet", "live"):
            cfg["mode"] = "paper"
        if cfg.get("daily_loss_date") != _today_utc():
            cfg["daily_loss_date"] = _today_utc()
            cfg["daily_realized_pnl_usdt"] = 0.0
            cfg["daily_unrealized_pnl_usdt"] = 0.0
            cfg["daily_effective_pnl_usdt"] = 0.0
            cfg["breaker_triggered"] = False
            cfg["breaker_force_closed"] = False
            cfg["breaker_force_closed_symbols"] = {}
        return cfg

    def _save_cfg(self) -> None:
        self._cfg_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._cfg_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self._cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self._cfg_path)

    def _load_recent_audit(self) -> None:
        if not self._audit_path.exists():
            return
        try:
            lines = self._audit_path.read_text(encoding="utf-8").splitlines()[-40:]
            for line in lines:
                if line.strip():
                    self._recent_logs.append(json.loads(line))
        except (OSError, json.JSONDecodeError):
            pass

    def _audit(self, action: str, symbol: str, *, ok: bool, detail: str = "", extra: dict | None = None):
        rec = {
            "ts": int(time.time()),
            "time": dt.datetime.now(dt.timezone.utc).strftime("%H:%M:%S UTC"),
            "mode": self._cfg.get("mode", "paper"),
            "exchange": self._cfg.get("exchange", "binance"),
            "symbol": symbol,
            "action": action,
            "ok": ok,
            "detail": detail[:300],
        }
        if extra:
            rec["extra"] = extra
        with self._lock:
            self._recent_logs.append(rec)
        try:
            self._audit_path.parent.mkdir(parents=True, exist_ok=True)
            with self._audit_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def _reset_day_if_needed(self):
        today = _today_utc()
        if self._cfg.get("daily_loss_date") != today:
            self._cfg["daily_loss_date"] = today
            self._cfg["daily_realized_pnl_usdt"] = 0.0
            self._cfg["daily_unrealized_pnl_usdt"] = 0.0
            self._cfg["daily_effective_pnl_usdt"] = 0.0
            self._cfg["breaker_triggered"] = False
            self._cfg["breaker_force_closed"] = False
            self._cfg["breaker_force_closed_symbols"] = {}

    def _daily_loss_tripped(self) -> bool:
        self._reset_day_if_needed()
        lim = float(self._cfg.get("max_daily_loss_usdt") or 0.0)
        if lim <= 0:
            return False
        realized = float(self._cfg.get("daily_realized_pnl_usdt") or 0.0)
        if self._cfg.get("daily_loss_include_unrealized", True):
            unrealized = float(self._cfg.get("daily_unrealized_pnl_usdt") or 0.0)
            effective = realized + min(0.0, unrealized)
        else:
            effective = realized
        self._cfg["daily_effective_pnl_usdt"] = effective
        return effective <= -lim

    def _venue_creds(self, exchange: str, phase: str) -> tuple[str, str, str]:
        with self._lock:
            return self._creds_for(self._cfg, exchange, phase)

    def _as_venue(self, cli):
        """Wrap a raw BinanceFuturesClient into the compact adapter interface."""
        if cli is None:
            return None
        if isinstance(cli, BinanceFuturesClient):
            from web.exchanges.adapters import BinanceAdapter
            mode = self._cfg.get("mode", "testnet")
            if mode not in ("testnet", "live"):
                mode = "testnet"
            return BinanceAdapter(mode=mode, inner=cli)
        return cli

    def _client_for(self, mode: str):
        if mode not in ("testnet", "live"):
            raise ExecutionError("paper 模式不连接实盘交易接口")
        with self._lock:
            if mode in self._clients:
                return self._as_venue(self._clients[mode])
            exchange = str(self._cfg.get("exchange") or "binance").strip().lower()
            key, sec, pp = self._creds_for(self._cfg, exchange, mode)
            if exchange == "binance":
                base = self._cfg["testnet_base"] if mode == "testnet" else self._cfg["live_base"]
                cli = BinanceFuturesClient(base_url=base, api_key=key, api_secret=sec)
                self._clients[mode] = cli
                return self._as_venue(cli)
            if exchange == "okx":
                from web.exchanges.adapters import OKXPerpAdapter
                base = self._cfg.get(f"okx_{mode}_base") or None
                mgn = "cross" if str(self._cfg.get("margin_type") or "ISOLATED").upper() != "ISOLATED" else "isolated"
                cli = OKXPerpAdapter(mode=mode, api_key=key, api_secret=sec,
                                     passphrase=pp, base_url=base, margin_mode=mgn)
                self._clients[mode] = cli
                return cli
            if exchange == "bybit":
                from web.exchanges.adapters import BybitLinearAdapter
                base_key = f"bybit_{mode}_base"
                base = self._cfg.get(base_key) or None
                cli = BybitLinearAdapter(mode=mode, api_key=key, api_secret=sec, base_url=base)
                self._clients[mode] = cli
                return cli
            raise ExecutionError(f"不支持的交易所：{exchange}")

    def _invalidate_clients(self):
        with self._lock:
            for c in self._clients.values():
                try:
                    c.close()
                except Exception:
                    pass
            self._clients.clear()

    def get_config(self) -> dict:
        with self._lock:
            self._reset_day_if_needed()
            c = self._cfg
            exchange = str(c.get("exchange") or "binance").strip().lower()
            active_tn = self._creds_for(c, exchange, "testnet")
            active_live = self._creds_for(c, exchange, "live")
            out = {
                "exchange": exchange,
                "mode": c["mode"],
                "testnet_configured": self._creds_ready(exchange, active_tn),
                "testnet_key_mask": _mask(active_tn[0]),
                "live_configured": self._creds_ready(exchange, active_live),
                "live_key_mask": _mask(active_live[0]),
                "risk_usdt": float(c["risk_usdt"]),
                "max_notional_usdt": float(c["max_notional_usdt"]),
                "leverage": int(c["leverage"]),
                "margin_type": c["margin_type"],
                "working_type": c["working_type"],
                "max_daily_loss_usdt": float(c["max_daily_loss_usdt"]),
                "daily_realized_pnl_usdt": round(float(c["daily_realized_pnl_usdt"]), 4),
                "daily_unrealized_pnl_usdt": round(float(c.get("daily_unrealized_pnl_usdt") or 0.0), 4),
                "daily_effective_pnl_usdt": round(float(c.get("daily_effective_pnl_usdt") or 0.0), 4),
                "daily_loss_include_unrealized": bool(c.get("daily_loss_include_unrealized", True)),
                "daily_loss_tripped": self._daily_loss_tripped(),
                "breaker_force_close": bool(c.get("breaker_force_close", True)),
                "breaker_triggered": bool(c.get("breaker_triggered", False)),
                "breaker_force_closed": bool(c.get("breaker_force_closed", False)),
                "breaker_force_closed_symbols": dict(c.get("breaker_force_closed_symbols") or {}),
                "daily_pnl_scope": "account",
                "breaker_scope": "account",
                "breaker_force_close_scope": "per_symbol",
                "pnl_source": c.get("pnl_source") or ("engine" if c["mode"] == "paper" else "engine_fallback"),
                "safety_halted": bool(c.get("safety_halted", False)),
                "safety_halt_reason": c.get("safety_halt_reason") or "",
                "reconcile_halted": bool(c.get("reconcile_halted", False)),
                "reconcile_halt_reason": c.get("reconcile_halt_reason") or "",
                "reconcile_last_status": c.get("reconcile_last_status") or "",
                "reconcile_last_ts": int(c.get("reconcile_last_ts") or 0),
                "reconcile_last_drifts": list(c.get("reconcile_last_drifts") or []),
                "reconcile_last_symbol": c.get("reconcile_last_symbol") or "",
                "live_confirm_required": True,
                "live_armed": c["mode"] == "live",
            }
            for venue in ("binance", "okx", "bybit"):
                for phase in ("testnet", "live"):
                    credits = self._creds_for(c, venue, phase)
                    ready = self._creds_ready(venue, credits)
                    out[f"{venue}_{phase}_configured"] = ready
                    out[f"{venue}_{phase}_key_mask"] = _mask(credits[0])
                    out[f"{venue}_{phase}_api_key_mask"] = _mask(credits[0])
                    if venue == "okx":
                        out[f"{venue}_{phase}_passphrase_configured"] = bool(credits[2])
            return out

    def set_config(self, body: dict) -> dict:
        with self._exec_lock:
            return self._set_config_locked(body)

    def _set_config_locked(self, body: dict) -> dict:
        if not isinstance(body, dict):
            return {"ok": False, "error": "交易执行配置格式错误"}
        with self._lock:
            c = dict(self._cfg)
            prev_mode = str(self._cfg.get("mode") or "paper")
            prev_exchange = str(self._cfg.get("exchange") or "binance").strip().lower()
            keys_changed = False
            exchange_changed = False

            for key in ("testnet_api_key", "testnet_api_secret",
                        "live_api_key", "live_api_secret"):
                if key in body and str(body[key]).strip():
                    c[key] = str(body[key]).strip()
                    keys_changed = True
            for alias in ("binance_testnet_api_key", "binance_testnet_api_secret",
                          "binance_live_api_key", "binance_live_api_secret"):
                if alias in body and str(body[alias]).strip():
                    c[alias[len("binance_"):]] = str(body[alias]).strip()
                    keys_changed = True
            if body.get("clear_testnet_keys") or body.get("clear_binance_testnet_keys"):
                c["testnet_api_key"] = c["testnet_api_secret"] = ""
                c["binance_testnet_api_key"] = c["binance_testnet_api_secret"] = ""
                keys_changed = True
            if body.get("clear_live_keys") or body.get("clear_binance_live_keys"):
                c["live_api_key"] = c["live_api_secret"] = ""
                c["binance_live_api_key"] = c["binance_live_api_secret"] = ""
                keys_changed = True
            for venue in ("okx", "bybit"):
                for phase in ("testnet", "live"):
                    for suffix in ("api_key", "api_secret", "passphrase"):
                        field = f"{venue}_{phase}_{suffix}"
                        if field in body and str(body[field]).strip():
                            c[field] = str(body[field]).strip()
                            keys_changed = True
                    if venue == "okx":
                        alt_pp = f"okx_{phase}_api_passphrase"
                        if alt_pp in body and str(body[alt_pp]).strip():
                            c[f"okx_{phase}_passphrase"] = str(body[alt_pp]).strip()
                            keys_changed = True
                    if body.get(f"clear_{venue}_{phase}_keys"):
                        c[f"{venue}_{phase}_api_key"] = ""
                        c[f"{venue}_{phase}_api_secret"] = ""
                        if venue == "okx":
                            c[f"{venue}_{phase}_passphrase"] = ""
                        keys_changed = True

            if "exchange" in body:
                target_ex = str(body["exchange"]).strip().lower()
                if target_ex not in ("binance", "okx", "bybit"):
                    return {"ok": False, "error": "交易所仅支持 binance / okx / bybit"}
                if target_ex != prev_exchange:
                    c["exchange"] = target_ex
                    exchange_changed = True

            try:
                if "risk_usdt" in body:
                    c["risk_usdt"] = max(1.0, min(100000.0, float(body["risk_usdt"])))
                if "max_notional_usdt" in body:
                    c["max_notional_usdt"] = max(10.0, min(1000000.0, float(body["max_notional_usdt"])))
                if "leverage" in body:
                    c["leverage"] = max(1, min(20, int(body["leverage"])))
                if "max_daily_loss_usdt" in body:
                    c["max_daily_loss_usdt"] = max(0.0, min(100000.0, float(body["max_daily_loss_usdt"])))
                if "sl_retry_attempts" in body:
                    c["sl_retry_attempts"] = max(1, min(10, int(body["sl_retry_attempts"])))
                if "sl_retry_delay_sec" in body:
                    c["sl_retry_delay_sec"] = max(0.0, min(10.0, float(body["sl_retry_delay_sec"])))
                if "close_retry_attempts" in body:
                    c["close_retry_attempts"] = max(1, min(10, int(body["close_retry_attempts"])))
                if "close_retry_delay_sec" in body:
                    c["close_retry_delay_sec"] = max(0.0, min(10.0, float(body["close_retry_delay_sec"])))
            except (TypeError, ValueError) as exc:
                return {"ok": False, "error": f"风控参数无效：{exc}"}

            if "breaker_force_close" in body:
                c["breaker_force_close"] = _as_bool(body["breaker_force_close"])
            if "daily_loss_include_unrealized" in body:
                c["daily_loss_include_unrealized"] = _as_bool(body["daily_loss_include_unrealized"])

            if "margin_type" in body:
                mt = str(body["margin_type"]).strip().upper()
                if mt not in ("ISOLATED", "CROSSED"):
                    return {"ok": False, "error": "保证金模式仅支持 ISOLATED（逐仓）或 CROSSED（全仓）"}
                if mt != c.get("margin_type"):
                    c["margin_type"] = mt
                    keys_changed = True
            if "working_type" in body:
                wt = str(body["working_type"]).strip().upper()
                if wt not in ("CONTRACT_PRICE", "MARK_PRICE"):
                    return {"ok": False, "error": "触发价类型仅支持 CONTRACT_PRICE 或 MARK_PRICE"}
                c["working_type"] = wt

            target_ex = str(c.get("exchange") or "binance").strip().lower()
            if "mode" in body:
                target_mode = str(body["mode"]).strip().lower()
                if target_mode not in ("paper", "testnet", "live"):
                    return {"ok": False, "error": "交易模式仅支持 paper / testnet / live"}
                if target_mode == "testnet":
                    if not self._creds_ready(target_ex, self._creds_for(c, target_ex, "testnet")):
                        label = target_ex.upper()
                        extra = " 与 Passphrase" if target_ex == "okx" else ""
                        return {"ok": False, "error": f"请先填写 {label} 测试网 API Key 与 Secret{extra}"}
                if target_mode == "live":
                    if not self._creds_ready(target_ex, self._creds_for(c, target_ex, "live")):
                        label = target_ex.upper()
                        extra = " 与 Passphrase" if target_ex == "okx" else ""
                        return {"ok": False, "error": f"请先填写 {label} 实盘 API Key 与 Secret{extra}"}
                    if (prev_mode != "live" or exchange_changed) and str(body.get("confirm_live") or "").strip() != LIVE_CONFIRM_PHRASE:
                        return {
                            "ok": False,
                            "error": "切换至真实资金实盘必须提供正确的确认口令（缺失或无效）",
                        }
                c["mode"] = target_mode
            else:
                current_mode = str(c.get("mode") or "paper")
                if exchange_changed and current_mode == "testnet":
                    if not self._creds_ready(target_ex, self._creds_for(c, target_ex, "testnet")):
                        label = target_ex.upper()
                        extra = " 与 Passphrase" if target_ex == "okx" else ""
                        return {"ok": False, "error": f"请先填写 {label} 测试网 API Key 与 Secret{extra}"}
                if exchange_changed and current_mode == "live":
                    if not self._creds_ready(target_ex, self._creds_for(c, target_ex, "live")):
                        label = target_ex.upper()
                        extra = " 与 Passphrase" if target_ex == "okx" else ""
                        return {"ok": False, "error": f"请先填写 {label} 实盘 API Key 与 Secret{extra}"}
                    if str(body.get("confirm_live") or "").strip() != LIVE_CONFIRM_PHRASE:
                        return {
                            "ok": False,
                            "error": "切换至真实资金实盘必须提供正确的确认口令（缺失或无效）",
                        }

            self._cfg = c
            self._save_cfg()
            if keys_changed or exchange_changed:
                self._invalidate_clients()
            self._audit(
                "config", "-", ok=True,
                detail=(f"exchange={c.get('exchange')} mode={c['mode']} "
                        f"risk={c['risk_usdt']}U lev={c['leverage']}x"),
            )
        return {"ok": True, "config": self.get_config()}

    def test_connection(self, mode: str | None = None) -> dict:
        target = (mode or self._cfg.get("mode") or "testnet").strip().lower()
        if target == "paper":
            target = "testnet"
        started = time.monotonic()
        try:
            cli = self._client_for(target)
            offset = cli.sync_time() if hasattr(cli, "sync_time") else 0
            acct = cli.get_account_summary()
            ms = int((time.monotonic() - started) * 1000)
            self._audit("test", "-", ok=True, detail=f"{target} balance={acct['total_wallet_balance']:.2f}U")
            return {"ok": True, "mode": target, "latency_ms": ms, "time_offset_ms": offset, "account": acct}
        except Exception as exc:
            ms = int((time.monotonic() - started) * 1000)
            self._audit("test", "-", ok=False, detail=str(exc))
            return {"ok": False, "mode": target, "latency_ms": ms, "error": str(exc)}

    @staticmethod
    def _pos_abs_qty(pos) -> float:
        if isinstance(pos, dict):
            if pos.get("abs_qty") not in (None, ""):
                try:
                    return abs(float(pos.get("abs_qty") or 0.0))
                except (TypeError, ValueError):
                    pass
            try:
                return abs(float(pos.get("position_amt") or 0.0))
            except (TypeError, ValueError):
                return 0.0
        return abs(float(getattr(pos, "qty", 0.0) or 0.0))

    @staticmethod
    def _pos_side(pos) -> str:
        if isinstance(pos, dict):
            side = str(pos.get("side") or "").lower()
            if side in ("buy", "sell"):
                return side
            try:
                amt = float(pos.get("position_amt") or 0.0)
            except (TypeError, ValueError):
                amt = 0.0
            return "buy" if amt > 0 else ("sell" if amt < 0 else "")
        side = str(getattr(pos, "side", "") or "").lower()
        return side if side in ("buy", "sell") else ""

    @staticmethod
    def _pos_signed_qty(pos) -> float:
        side = ExecutionBridge._pos_side(pos)
        qty = ExecutionBridge._pos_abs_qty(pos)
        if isinstance(pos, dict) and pos.get("position_amt") not in (None, ""):
            try:
                return float(pos.get("position_amt") or 0.0)
            except (TypeError, ValueError):
                pass
        if side == "buy":
            return qty
        if side == "sell":
            return -qty
        return 0.0

    @staticmethod
    def _pos_unrealized(pos) -> float:
        if isinstance(pos, dict):
            for key in ("unrealized_pnl", "unRealizedProfit", "unrealisedPnl"):
                if pos.get(key) not in (None, ""):
                    try:
                        return float(pos.get(key) or 0.0)
                    except (TypeError, ValueError):
                        return 0.0
            return 0.0
        return float(getattr(pos, "unrealized_pnl", 0.0) or 0.0)

    @classmethod
    def _pos_payload(cls, pos, symbol: str) -> dict:
        side = cls._pos_side(pos) or "flat"
        abs_qty = cls._pos_abs_qty(pos)
        if abs_qty <= 0:
            side = "flat"
        sym = (pos.get("symbol") if isinstance(pos, dict) else getattr(pos, "symbol", None)) or symbol.upper()
        entry = (pos.get("entry_price") if isinstance(pos, dict)
                 else getattr(pos, "entry_price", 0.0)) or 0.0
        mark = (pos.get("mark_price") if isinstance(pos, dict)
                else getattr(pos, "mark_price", 0.0)) or 0.0
        return {
            "symbol": str(sym),
            "position_amt": cls._pos_signed_qty(pos),
            "side": side,
            "abs_qty": abs_qty,
            "entry_price": float(entry or 0.0),
            "mark_price": float(mark or 0.0),
            "unrealized_pnl": cls._pos_unrealized(pos),
        }

    def status(self, symbol: str = "BTCUSDT") -> dict:
        cfg = self.get_config()
        out = {
            "config": cfg,
            "account": None,
            "position": None,
            "open_orders": [],
            "error": "",
            "logs": list(self._recent_logs)[-25:],
            "safety_halted": cfg["safety_halted"],
            "safety_halt_reason": cfg["safety_halt_reason"],
            "reconcile_halted": cfg["reconcile_halted"],
            "reconcile_halt_reason": cfg["reconcile_halt_reason"],
            "reconcile_last_status": cfg["reconcile_last_status"],
            "reconcile_last_ts": cfg["reconcile_last_ts"],
            "breaker_triggered": cfg["breaker_triggered"],
            "breaker_force_closed": cfg["breaker_force_closed"],
            "pnl_source": cfg["pnl_source"],
            "daily_loss_tripped": cfg["daily_loss_tripped"],
            "reconcile": {
                "halted": cfg["reconcile_halted"],
                "halt_reason": cfg["reconcile_halt_reason"],
                "last_status": cfg["reconcile_last_status"],
                "last_ts": cfg["reconcile_last_ts"],
                "last_drifts": cfg["reconcile_last_drifts"],
                "safety_halted": cfg["safety_halted"],
                "safety_halt_reason": cfg["safety_halt_reason"],
            },
        }
        mode = cfg["mode"]
        if mode == "paper":
            return out
        try:
            cli = self._client_for(mode)
            out["account"] = cli.get_account_summary()
            if symbol:
                out["position"] = self._pos_payload(cli.get_position(symbol), symbol)
                out["open_orders"] = [
                    {
                        "orderId": o.get("orderId"),
                        "clientOrderId": o.get("clientOrderId"),
                        "isAlgo": bool(o.get("isAlgo")),
                        "side": o.get("side"),
                        "type": o.get("type"),
                        "price": o.get("price"),
                        "stopPrice": o.get("stopPrice"),
                        "origQty": o.get("origQty"),
                        "reduceOnly": o.get("reduceOnly"),
                        "closePosition": o.get("closePosition"),
                        "status": o.get("status"),
                        "stop_loss": bool(o.get("stop_loss")),
                    }
                    for o in cli.get_open_orders(symbol)
                ]
        except Exception as exc:
            out["error"] = str(exc)
        return out

    def compute_order_qty(self, cli, symbol: str,
                          entry: float, sl: float) -> tuple[Decimal, str]:
        """固定风险 + 最大名义仓位双护栏算仓位，按交易所 stepSize 向下取整。"""
        cli = self._as_venue(cli)
        risk_dist = abs(float(entry) - float(sl))
        if risk_dist <= 0 or entry <= 0:
            raise ExecutionError("入场价与止损价距离无效，无法计算仓位")
        risk_usdt = float(self._cfg["risk_usdt"])
        max_notional = float(self._cfg["max_notional_usdt"])
        qty_by_risk = risk_usdt / risk_dist
        qty_by_notional = max_notional / float(entry)
        raw_qty = min(qty_by_risk, qty_by_notional)
        flt = cli.get_symbol_filters(symbol)
        qty_dec, qty_str = cli.quantize_qty(symbol, raw_qty)
        if float(qty_dec) < flt["minQty"]:
            raise ExecutionError(
                f"计算仓位 {qty_str} 低于最小下单量 {flt['minQty']}（可适当调大单笔风险或最大名义仓位）"
            )
        if float(qty_dec) * float(entry) < flt["minNotional"]:
            raise ExecutionError(
                f"计算名义金额 {float(qty_dec)*float(entry):.2f}U 低于交易所最小名义额 {flt['minNotional']}U"
            )
        return qty_dec, qty_str

    def _cancel_managed(self, cli, symbol: str, prefixes: tuple[str, ...]) -> int:
        from web.exchanges.base import client_id_matches
        cli = self._as_venue(cli)
        cancelled = 0
        for o in cli.get_open_orders(symbol):
            cid = str(o.get("clientOrderId") or o.get("clientAlgoId")
                      or o.get("algoClOrdId") or o.get("orderLinkId") or "")
            if not client_id_matches(cid, prefixes):
                continue
            try:
                is_algo = bool(o.get("isAlgo") or o.get("algoId") is not None
                               or o.get("orderFilter") in ("StopOrder", "tpslOrder"))
                cli.cancel_order(
                    symbol, order_id=o.get("orderId"), client_order_id=cid or None,
                    is_algo=is_algo, order_filter=o.get("orderFilter"),
                )
                cancelled += 1
            except Exception:
                pass
        return cancelled

    def _tag(self, kind: str) -> str:
        """生成全局唯一、长度合规且字符集合法的 clientOrderId。

        同一逻辑订单的重试必须复用调用方生成的同一个 ID（而不是重新调用 _tag），
        以保证交易所侧幂等；这里只用毫秒时间戳 + 单调递增序号避免同毫秒碰撞。
        """
        with self._lock:
            self._seq += 1
            seq = self._seq
        cid = f"{_CLIENT_PREFIX}{kind}_{int(time.time() * 1000)}_{seq:x}"
        return cid[:36]

    def _sleep_backoff(self, attempt: int, base: float) -> None:
        if base is None or base <= 0:
            return
        time.sleep(min(float(base) * (2 ** max(0, attempt - 1)), 5.0))

    def _retry_cfg(self, attempts_key: str, delay_key: str, default_attempts: int = 3,
                   default_delay: float = 0.5) -> tuple[int, float]:
        try:
            attempts = int(self._cfg.get(attempts_key, default_attempts) or default_attempts)
        except (TypeError, ValueError):
            attempts = default_attempts
        try:
            delay = float(self._cfg.get(delay_key, default_delay))
        except (TypeError, ValueError):
            delay = default_delay
        return max(1, attempts), max(0.0, delay)

    def _query_order_by_cid(self, cli, symbol: str, client_order_id: str, *,
                            is_algo: bool = False):
        if not client_order_id:
            return None
        cli = self._as_venue(cli)
        try:
            return cli.get_order(symbol, client_order_id)
        except Exception as exc:
            _LOG.warning("按 clientOrderId 查询订单失败 (%s %s): %s", symbol, client_order_id, exc)
            return None

    def _place_order_with_retry(self, cli, *, symbol: str, side: str, order_type: str,
                                qty: float, price: float | None = None,
                                reduce_only: bool = False,
                                client_order_id: str | None = None,
                                stop_price: float | None = None,
                                close_position: bool = False,
                                label: str = "ORDER",
                                working_type: str | None = None):
        """带退避重试的挂单；重试复用同一个 clientOrderId 保持幂等。"""
        cli = self._as_venue(cli)
        attempts, delay = self._retry_cfg("sl_retry_attempts", "sl_retry_delay_sec")
        cid = client_order_id or self._tag(label.upper())
        last_exc: Exception | None = None
        for attempt in range(1, attempts + 1):
            try:
                return cli.place_order(
                    symbol=symbol, side=side, order_type=order_type, qty=qty,
                    price=price, reduce_only=reduce_only, client_order_id=cid,
                    stop_price=stop_price, close_position=close_position,
                    working_type=working_type,
                )
            except Exception as exc:
                last_exc = exc
                _LOG.error("%s 挂单失败 (%s 第 %d/%d 次, cid=%s): %s",
                           label, symbol, attempt, attempts, cid, exc)
                self._audit(f"{label.lower()}_place_failed", symbol, ok=False,
                            detail=f"attempt {attempt}/{attempts} cid={cid}: {exc}")
                recovered = self._query_order_by_cid(
                    cli, symbol, cid,
                    is_algo=(str(order_type).upper() in _ALGO_ORDER_TYPES
                             or str(order_type).upper() in ("STOP", "TAKE_PROFIT",
                                                            "TAKE_PROFIT_MARKET")),
                )
                if recovered:
                    return recovered
                if attempt < attempts:
                    self._sleep_backoff(attempt, delay)
        assert last_exc is not None
        raise last_exc

    def _notify_safety(self, event_kind: str, text: str) -> None:
        _LOG.error("[SAFETY:%s] %s", event_kind, text)
        try:
            from web import notify as NOTIFY
            NOTIFY.dispatch(text, event_kind=event_kind, ignore_level=True)
        except Exception as exc:
            _LOG.warning("安全事件通知发送失败：%s", exc)

    def _set_tracked_position(self, symbol: str, *, side: str, qty: float, sl: float) -> None:
        with self._lock:
            positions = dict(self._cfg.get("local_positions") or {})
            positions[symbol.upper()] = {
                "side": side,
                "qty": float(qty),
                "sl": float(sl),
                "ts": int(time.time()),
            }
            self._cfg["local_positions"] = positions
            self._save_cfg()

    def _clear_tracked_position(self, symbol: str) -> None:
        with self._lock:
            positions = dict(self._cfg.get("local_positions") or {})
            if positions.pop(symbol.upper(), None) is not None:
                self._cfg["local_positions"] = positions
                self._save_cfg()

    def _place_protective_sl(self, cli, symbol: str, *, side: str, sl_price: float,
                             qty: float | None = None) -> dict:
        """挂保护性止损，失败时有界重试且复用同一 clientOrderId。"""
        cli = self._as_venue(cli)
        sym = symbol.upper()
        close_side = "sell" if side == "buy" else "buy"
        sl_px = cli.quantize_price(sym, sl_price)
        wt = self._cfg.get("working_type", "CONTRACT_PRICE")
        attempts, delay = self._retry_cfg("sl_retry_attempts", "sl_retry_delay_sec")
        cid = self._tag("SL")
        exchange = str(getattr(cli, "exchange_id", "") or self._exchange()).lower()
        qty_val = float(qty or 0.0)
        if exchange != "binance" and qty_val <= 0:
            try:
                qty_val = self._pos_abs_qty(cli.get_position(sym))
            except Exception:
                qty_val = 0.0
        last_exc: Exception | None = None
        for attempt in range(1, attempts + 1):
            try:
                if exchange == "binance":
                    res = cli.place_order(
                        symbol=sym, side=close_side, order_type="STOP_MARKET",
                        qty=0.0, stop_price=float(sl_px), close_position=True,
                        client_order_id=cid, working_type=wt,
                    )
                else:
                    res = cli.place_order(
                        symbol=sym, side=close_side, order_type="STOP_MARKET",
                        qty=qty_val, stop_price=float(sl_px), reduce_only=True,
                        client_order_id=cid,
                    )
                return {
                    "ok": True, "sl_price": sl_px, "client_order_id": cid,
                    "attempts": attempt, "result": res,
                }
            except Exception as exc:
                last_exc = exc
                _LOG.error("保护性止损挂单失败 (%s 第 %d/%d 次, cid=%s): %s",
                           sym, attempt, attempts, cid, exc)
                self._audit("sl_place_failed", sym, ok=False,
                            detail=f"attempt {attempt}/{attempts} cid={cid}: {exc}")
                recovered = self._query_order_by_cid(cli, sym, cid, is_algo=True)
                if recovered:
                    return {
                        "ok": True, "sl_price": sl_px, "client_order_id": cid,
                        "attempts": attempt, "result": recovered, "recovered": True,
                    }
                if attempt < attempts:
                    self._sleep_backoff(attempt, delay)
        return {
            "ok": False, "sl_price": sl_px, "client_order_id": cid,
            "attempts": attempts, "error": str(last_exc),
        }

    @staticmethod
    def _cancel_all_checked(cli, sym: str) -> tuple[bool, str]:
        try:
            res = cli.cancel_all(sym)
        except Exception as exc:
            return False, str(exc)
        if isinstance(res, dict) and res.get("errors"):
            errs = res.get("errors")
            err_msg = "; ".join(str(e) for e in errs) if isinstance(errs, list) else str(errs)
            return False, err_msg
        return True, ""

    def _emergency_close_position(self, cli, symbol: str, *,
                                  reason: str = "", tag: str = "EMG") -> dict:
        """reduce-only 市价紧急平仓，带重试、响应丢失反查及平仓后空仓复核。"""
        cli = self._as_venue(cli)
        sym = symbol.upper()
        attempts, delay = self._retry_cfg("close_retry_attempts", "close_retry_delay_sec")
        cid = self._tag(tag)
        last_exc: Exception | None = None
        last_res: Any = None
        closed_qty = 0.0
        for attempt in range(1, attempts + 1):
            try:
                ex_pos = cli.get_position(sym)
                qty = self._pos_abs_qty(ex_pos)
                if qty <= 0:
                    return {"ok": True, "closed_qty": closed_qty, "detail": "already_flat",
                            "attempts": attempt, "client_order_id": cid}
                signed = self._pos_signed_qty(ex_pos)
                ex_side = self._pos_side(ex_pos)
                if signed != 0:
                    close_side = "sell" if signed > 0 else "buy"
                else:
                    close_side = "sell" if ex_side == "buy" else "buy"
                _, q_str = cli.quantize_qty(sym, qty)
                last_res = cli.place_order(
                    symbol=sym, side=close_side, order_type="MARKET",
                    qty=float(q_str), reduce_only=True, client_order_id=cid,
                )
                closed_qty = qty
                # 复核交易所仓位确实归零（避免部分成交或拒单被误判为平仓成功）
                verify_pos = cli.get_position(sym)
                rem_qty = self._pos_abs_qty(verify_pos)
                if rem_qty <= 1e-12:
                    return {"ok": True, "closed_qty": closed_qty, "result": last_res,
                            "attempts": attempt, "client_order_id": cid}
                last_exc = ExecutionError(f"平仓后仍有残余持仓 {rem_qty}")
                self._audit("emergency_close_retry", sym, ok=False,
                            detail=f"reason={reason} attempt {attempt}/{attempts} residual_qty={rem_qty}")
                cid = self._tag(tag)
                if attempt < attempts:
                    self._sleep_backoff(attempt, delay)
            except Exception as exc:
                last_exc = exc
                found = self._query_order_by_cid(cli, sym, cid, is_algo=False)
                if found:
                    try:
                        rem_qty = self._pos_abs_qty(cli.get_position(sym))
                        if rem_qty <= 1e-12:
                            return {"ok": True, "closed_qty": closed_qty, "detail": "recovered_by_query",
                                    "result": found, "attempts": attempt, "client_order_id": cid}
                        last_exc = ExecutionError(f"反查平仓后仍有残余持仓 {rem_qty}")
                        cid = self._tag(tag)
                    except Exception as ver_exc:
                        # 无法核验交易所是否已空仓时必须 fail-closed，绝不能误判成功而撤掉保护性止损
                        last_exc = ExecutionError(f"反查平仓订单后核验持仓失败: {ver_exc}")
                        cid = self._tag(tag)
                _LOG.error("紧急平仓失败 (%s reason=%s 第 %d/%d 次, cid=%s): %s",
                           sym, reason, attempt, attempts, cid, exc)
                self._audit("emergency_close_retry", sym, ok=False,
                            detail=f"reason={reason} attempt {attempt}/{attempts} cid={cid}: {exc}")
                if attempt < attempts:
                    self._sleep_backoff(attempt, delay)
        return {"ok": False, "error": str(last_exc), "attempts": attempts,
                "client_order_id": cid}

    def _handle_sl_failure(self, cli, symbol: str, side: str, error: str) -> dict:
        """保护性止损最终失败：先全撤普通/条件挂单，再紧急平仓并锁定安全熔断。"""
        cli = self._as_venue(cli)
        sym = symbol.upper()
        cancel_errors: list[str] = []
        ok_b, err_b = self._cancel_all_checked(cli, sym)
        if not ok_b:
            cancel_errors.append(f"before_close: {err_b}")
            _LOG.warning("保护性止损失败回滚撤单异常 (%s before_close): %s", sym, err_b)
            self._audit("sl_rollback_cancel_failed", sym, ok=False, detail=f"before_close: {err_b}")
        close_res = self._emergency_close_position(cli, sym, reason="sl_placement_failed", tag="EMG")
        ok_a, err_a = self._cancel_all_checked(cli, sym)
        if not ok_a:
            cancel_errors.append(f"after_close: {err_a}")
            _LOG.warning("保护性止损失败回滚撤单异常 (%s after_close): %s", sym, err_a)
            self._audit("sl_rollback_cancel_failed", sym, ok=False, detail=f"after_close: {err_a}")
        if close_res.get("ok") and not cancel_errors:
            reason = "sl_placement_failed_emergency_closed"
        elif close_res.get("ok"):
            reason = "sl_placement_failed_cancel_failed"
        else:
            reason = "sl_placement_failed_close_failed"
        with self._lock:
            self._cfg["safety_halted"] = True
            self._cfg["safety_halt_reason"] = reason
            self._save_cfg()
        self._audit("safety_halt", sym, ok=bool(close_res.get("ok") and not cancel_errors),
                    detail=f"{reason} sl_error={error} close={close_res} cancel_errors={cancel_errors}")
        self._notify_safety(
            "safety_halt",
            f"【安全熔断】{sym} 保护性止损挂单失败（{error}），已全撤挂单并触发紧急平仓："
            f"{reason}；所有新开仓已锁定，需人工确认后解除。",
        )
        return {"ok": False, "safety_halt_reason": reason,
                "emergency_close": close_res, "cancel_errors": cancel_errors}

    @staticmethod
    def _field(obj, name: str, default=None):
        if isinstance(obj, dict):
            return obj.get(name, default)
        return getattr(obj, name, default)

    def _place_brackets(self, cli, symbol: str, pos) -> dict:
        """成交后挂保护性止损与 TP1/TP2 减仓止盈。"""
        cli = self._as_venue(cli)
        sym = symbol.upper()
        ex_pos = cli.get_position(sym)
        qty = self._pos_abs_qty(ex_pos)
        if qty <= 0:
            time.sleep(0.4)
            ex_pos = cli.get_position(sym)
            qty = self._pos_abs_qty(ex_pos)
        if qty <= 0:
            self._audit("brackets_skip", sym, ok=False, detail="交易所当前无对应持仓，跳过挂保护单")
            return {"ok": False, "detail": "no_position"}

        pos_side = str(self._field(pos, "side", "") or "").lower()
        sl_price = self._field(pos, "sl", None)
        tp1 = self._field(pos, "tp1", None)
        tp2 = self._field(pos, "tp2", None)

        self._cancel_managed(cli, sym, ("SET_SL_", "SET_TP1_", "SET_TP2_", "SET_REV_"))

        sl_res = self._place_protective_sl(cli, sym, side=pos_side, sl_price=sl_price, qty=qty)
        if not sl_res.get("ok"):
            self._clear_tracked_position(sym)
            halt = self._handle_sl_failure(cli, sym, pos_side, str(sl_res.get("error") or ""))
            return {"ok": False, "error": "sl_placement_failed", **halt}

        self._set_tracked_position(sym, side=pos_side, qty=qty, sl=sl_price)

        tp_res: dict = {"ok": True}
        try:
            self._place_tp_orders(cli, sym, pos, qty)
        except Exception as exc:
            tp_res = {"ok": False, "error": str(exc)}
            _LOG.error("保护性止盈挂单失败 (%s): %s", sym, exc)
            self._audit("tp_place_failed", sym, ok=False, detail=str(exc))
            self._notify_safety(
                "tp_place_failed",
                f"【执行告警】{sym} 保护性止损已挂好，但止盈挂单失败：{exc}",
            )
        self._audit("brackets", sym, ok=True,
                    detail=f"qty={qty} SL={sl_res['sl_price']} TP1={tp1} TP2={tp2} "
                           f"sl_attempts={sl_res['attempts']}")
        return {"ok": True, "sl": sl_res, "tp": tp_res}

    def _place_tp_orders(self, cli, symbol: str, pos, qty: float) -> None:
        cli = self._as_venue(cli)
        sym = symbol.upper()
        pos_side = str(self._field(pos, "side", "") or "").lower()
        close_side = "sell" if pos_side == "buy" else "buy"
        wt = self._cfg["working_type"]
        flt = cli.get_symbol_filters(sym)
        full_dec, full_str = cli.quantize_qty(sym, qty)
        if float(full_dec) < flt["minQty"]:
            return
        tp1 = self._field(pos, "tp1", None)
        tp2 = self._field(pos, "tp2", None)
        half_closed = bool(self._field(pos, "half_closed", False))

        def _place(label: str, qty_str: str, px: float) -> None:
            self._place_order_with_retry(
                cli, symbol=sym, side=close_side, order_type="TAKE_PROFIT_MARKET",
                qty=float(qty_str), stop_price=float(cli.quantize_price(sym, px)),
                reduce_only=True, client_order_id=self._tag(label),
                label=label, working_type=wt,
            )

        if half_closed or abs(float(tp2) - float(tp1)) < 1e-12:
            _place("TP2", full_str, tp2)
            return

        q1_dec, q1_str = cli.quantize_qty(sym, float(full_dec) / 2.0)
        q2_dec, q2_str = cli.quantize_qty(sym, float(full_dec - q1_dec))
        if float(q1_dec) < flt["minQty"] or float(q2_dec) < flt["minQty"]:
            _place("TP1", full_str, tp1)
            return
        _place("TP1", q1_str, tp1)
        _place("TP2", q2_str, tp2)

    def sync_transition(
        self,
        *,
        source: str,
        symbol: str,
        previous_order,
        current_order,
        previous_position,
        current_position,
        previous_done: bool,
        current_done: bool,
        outcome: str = "",
        net_R: float | None = None,
    ) -> None:
        """响应 LiveEngine 单步状态变迁，串行化同步到配置的交易所。"""
        with self._exec_lock:
            self._sync_transition_locked(
                source=source, symbol=symbol,
                previous_order=previous_order, current_order=current_order,
                previous_position=previous_position, current_position=current_position,
                previous_done=previous_done, current_done=current_done,
                outcome=outcome, net_R=net_R,
            )

    def _sync_transition_locked(
        self,
        *,
        source: str,
        symbol: str,
        previous_order,
        current_order,
        previous_position,
        current_position,
        previous_done: bool,
        current_done: bool,
        outcome: str = "",
        net_R: float | None = None,
    ) -> None:
        with self._lock:
            mode = self._cfg.get("mode", "paper")
            exchange = str(self._cfg.get("exchange") or "binance").strip().lower()
        if mode == "paper":
            return
        src_l = str(source or "").strip().lower()
        # 允许 LiveEngine 标准行情源（binance/binance_spot）驱动 OKX/Bybit 实盘执行，
        # 仅过滤非永续/演示等无关源（如 demo/mt5/tradingview）
        allowed_prefixes = ("binance", "okx", "bybit", exchange)
        if not src_l or not any(src_l.startswith(p) for p in allowed_prefixes if p):
            return
        sym = symbol.upper()
        try:
            cli = self._client_for(mode)

            # 1) 局结束：若是超时/数据结束平仓，保留止损先平仓校验归零，失败则锁定安全熔断且保留状态
            if current_done and not previous_done:
                if outcome in ("超时平仓", "数据结束平仓"):
                    close_res = self._emergency_close_position(cli, sym, reason=outcome, tag="CLOSE")
                    if not close_res.get("ok"):
                        with self._lock:
                            self._cfg["safety_halted"] = True
                            self._cfg["safety_halt_reason"] = "timeout_close_failed"
                            self._save_cfg()
                        self._audit(
                            "episode_exit", sym, ok=False,
                            detail=f"outcome={outcome} close_failed={close_res.get('error')} (state retained, safety_halted=True)",
                        )
                        self._notify_safety(
                            "timeout_close_failed",
                            f"【安全熔断】{sym} {outcome} 平仓失败（{close_res.get('error')}），"
                            f"已保留持仓追踪并锁定新开仓，请立即核查交易所仓位！",
                        )
                        return
                self._cancel_managed(cli, sym, (_CLIENT_PREFIX,))
                self._clear_tracked_position(sym)
                if net_R is not None and math.isfinite(float(net_R)):
                    with self._lock:
                        self._reset_day_if_needed()
                        est_pnl = float(net_R) * float(self._cfg["risk_usdt"])
                        self._cfg["daily_realized_pnl_usdt"] = float(self._cfg["daily_realized_pnl_usdt"]) + est_pnl
                        self._save_cfg()
                try:
                    self._check_daily_loss_breaker(cli, sym)
                except Exception as exc:
                    _LOG.warning("平仓后检查当日亏损熔断失败 (%s): %s", sym, exc)
                self._audit("episode_exit", sym, ok=True, detail=f"outcome={outcome} net_R={net_R}")
                return

            # 2) 新成交开仓：立即挂保护性止损 + TP1/TP2（任何外层异常均触发回滚强平 + 熔断，绝不留裸仓）
            if previous_position is None and current_position is not None:
                try:
                    self._place_brackets(cli, sym, current_position)
                except Exception as exc:
                    pos_side = str(self._field(current_position, "side", "") or "").lower()
                    _LOG.error("成交后挂保护单阶段发生未预期异常 (%s): %s", sym, exc)
                    self._handle_sl_failure(cli, sym, pos_side, f"brackets_exception:{exc}")
                return

            # 3) 持仓期间修改 TP1/TP2：仅重挂止盈单，不动已锁定的 SL
            if previous_position is not None and current_position is not None:
                cur_tp1 = self._field(current_position, "tp1", None)
                cur_tp2 = self._field(current_position, "tp2", None)
                prev_tp1 = self._field(previous_position, "tp1", None)
                prev_tp2 = self._field(previous_position, "tp2", None)
                if prev_tp1 != cur_tp1 or prev_tp2 != cur_tp2:
                    ex_pos = cli.get_position(sym)
                    qty = self._pos_abs_qty(ex_pos)
                    if qty > 0:
                        self._cancel_managed(cli, sym, ("SET_TP1_", "SET_TP2_"))
                        self._place_tp_orders(cli, sym, current_position, qty)
                        self._audit("modify_tp", sym, ok=True,
                                    detail=f"TP1={cur_tp1} TP2={cur_tp2}")

                # 持仓期间反向平仓挂单新增/更新/撤销
                if current_order != previous_order:
                    self._cancel_managed(cli, sym, ("SET_REV_",))
                    cur_pos_side = str(self._field(current_position, "side", "") or "").lower()
                    if current_order is not None and self._field(current_order, "side", "") != cur_pos_side:
                        ex_pos = cli.get_position(sym)
                        qty = self._pos_abs_qty(ex_pos)
                        if qty > 0:
                            _, q_str = cli.quantize_qty(sym, qty)
                            side_l = "buy" if self._field(current_order, "side", "") == "buy" else "sell"
                            side_u = "BUY" if side_l == "buy" else "SELL"
                            px_str = cli.quantize_price(sym, self._field(current_order, "entry", 0.0))
                            cid = self._tag("REV")
                            if self._field(current_order, "kind", "") == "stop":
                                cli.place_order(
                                    symbol=sym, side=side_l, order_type="STOP_MARKET",
                                    qty=float(q_str), stop_price=float(px_str),
                                    reduce_only=True, client_order_id=cid,
                                    working_type=self._cfg["working_type"],
                                )
                            else:
                                cli.place_order(
                                    symbol=sym, side=side_l, order_type="LIMIT",
                                    qty=float(q_str), price=float(px_str),
                                    reduce_only=True, client_order_id=cid,
                                )
                            self._audit("reverse_exit", sym, ok=True, detail=f"{self._field(current_order, 'kind', '')} {side_u} @ {px_str}")
                return

            # 4) 空仓挂单：撤销或新挂/改挂开仓单
            if current_position is None and current_order != previous_order:
                self._cancel_managed(cli, sym, ("SET_ENT_",))
                if current_order is None:
                    self._audit("cancel_entry", sym, ok=True, detail="已撤销开仓挂单")
                    return
                blocked = self._entries_blocked_reason()
                if blocked:
                    self._audit("risk_block", sym, ok=False, detail=f"安全熔断/对账锁定中，拒绝新开仓：{blocked}")
                    return
                breaker = self._check_daily_loss_breaker(cli, sym)
                if breaker.get("tripped"):
                    self._audit(
                        "risk_block", sym, ok=False,
                        detail=(f"已触发当日亏损熔断（realized={breaker.get('realized', 0):.2f}U "
                                f"effective={breaker.get('effective', 0):.2f}U "
                                f"source={breaker.get('source')}），拒绝新开仓"),
                    )
                    return
                ex_pos = cli.get_position(sym)
                if self._pos_abs_qty(ex_pos) > 0:
                    self._audit("risk_block", sym, ok=False,
                                detail=f"交易所已有未平仓位 {self._pos_signed_qty(ex_pos)}，拒绝重复开仓")
                    return
                cli.ensure_margin_and_leverage(
                    sym, leverage=int(self._cfg["leverage"]), margin_type=self._cfg["margin_type"],
                )
                _, q_str = self.compute_order_qty(
                    cli, sym, float(self._field(current_order, "entry", 0.0)),
                    float(self._field(current_order, "sl", 0.0)),
                )
                side_l = "buy" if self._field(current_order, "side", "") == "buy" else "sell"
                side_u = "BUY" if side_l == "buy" else "SELL"
                px_str = cli.quantize_price(sym, float(self._field(current_order, "entry", 0.0)))
                cid = self._tag("ENT")
                order_kind = str(self._field(current_order, "kind", "") or "")
                if order_kind == "stop":
                    last_px = cli.get_ticker_price(sym)
                    if (side_u == "BUY" and float(px_str) <= last_px) or (side_u == "SELL" and float(px_str) >= last_px):
                        self._audit(
                            "entry_skip", sym, ok=False,
                            detail=f"突破价 {px_str} 已被现价 {last_px} 越过，跳过以防立即触发异常",
                        )
                        return
                    order_type = "STOP_MARKET"
                    place_kwargs = {
                        "stop_price": float(px_str),
                        "working_type": self._cfg["working_type"],
                    }
                else:
                    order_type = "LIMIT"
                    place_kwargs = {"price": float(px_str)}
                # 下单前最后一刻复核模式与熔断锁，防止并发 Kill Switch/对账锁定后仍发出实盘开仓单
                with self._lock:
                    final_mode = self._cfg.get("mode", "paper")
                if final_mode == "paper":
                    self._audit("risk_block", sym, ok=False, detail="模式已切回 paper，取消开仓下单")
                    return
                blocked = self._entries_blocked_reason()
                if blocked:
                    self._audit("risk_block", sym, ok=False, detail=f"安全熔断/对账锁定中，拒绝新开仓：{blocked}")
                    return
                try:
                    res = cli.place_order(
                        symbol=sym, side=side_l, order_type=order_type,
                        qty=float(q_str), client_order_id=cid, **place_kwargs,
                    )
                except Exception as exc:
                    # 超时/响应丢失等歧义失败：先按 clientOrderId 反查，避免已接受订单被当作失败
                    recovered = self._query_order_by_cid(
                        cli, sym, cid, is_algo=(order_type in _ALGO_ORDER_TYPES),
                    )
                    if not recovered:
                        raise
                    res = recovered
                    self._audit("entry_recovered", sym, ok=True,
                                detail=f"cid={cid} 响应异常但交易所已接受: {exc}")
                oid = (res.get("algoId") if isinstance(res, dict) else None)
                if oid is None:
                    oid = (res.get("orderId") if isinstance(res, dict)
                           else getattr(res, "order_id", ""))
                self._audit(
                    "place_entry", sym, ok=True,
                    detail=f"{order_kind} {side_u} qty={q_str} @ {px_str} (oid={oid} cid={cid})",
                )
        except Exception as exc:
            _LOG.warning("交易所执行同步失败 (%s %s %s): %s", mode, self._exchange(), sym, exc)
            self._audit("exec_error", sym, ok=False, detail=str(exc))

    def _entries_blocked_reason(self) -> str:
        with self._lock:
            if self._cfg.get("safety_halted"):
                return f"safety_halted:{self._cfg.get('safety_halt_reason') or 'unknown'}"
            if self._cfg.get("reconcile_halted"):
                return f"reconcile_halted:{self._cfg.get('reconcile_halt_reason') or 'drift'}"
        return ""

    def _refresh_daily_pnl(self, cli, symbol: str | None = None) -> tuple[float, str, float]:
        """获取账户级当日已实现/未实现盈亏；交易所接口失败时回退到引擎估算并标注来源。"""
        cli = self._as_venue(cli)
        with self._lock:
            self._reset_day_if_needed()
            day = self._cfg.get("daily_loss_date") or _today_utc()
        try:
            start_dt = dt.datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=dt.timezone.utc)
            start_ms = int(start_dt.timestamp() * 1000)
        except ValueError:
            start_ms = int(dt.datetime.now(dt.timezone.utc).replace(
                hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000)
        realized: float | None = None
        source = "engine_fallback"
        try:
            realized = float(cli.get_daily_realized_pnl(start_ms))
            if getattr(cli, "last_pnl_truncated", False):
                source = "exchange_truncated"
                _LOG.warning("交易所当日已实现盈亏分页触顶被截断 (%s)，请核查高频交易明细", symbol or "-")
            else:
                source = "exchange"
        except Exception as exc:
            _LOG.warning("获取交易所当日已实现盈亏失败，回退到引擎估算 (%s): %s", symbol or "-", exc)
        unrealized = 0.0
        unrealized_ok = False
        try:
            acct = cli.get_account_summary()
            if isinstance(acct, dict):
                unrealized = float(acct.get("total_unrealized_pnl") or 0.0)
                unrealized_ok = True
        except Exception:
            unrealized_ok = False
        if not unrealized_ok and symbol:
            try:
                pos = cli.get_position(symbol)
                unrealized = self._pos_unrealized(pos)
            except Exception:
                unrealized = 0.0
        with self._lock:
            if realized is not None:
                self._cfg["daily_realized_pnl_usdt"] = realized
            self._cfg["daily_unrealized_pnl_usdt"] = unrealized
            self._cfg["pnl_source"] = source
            self._save_cfg()
            realized_val = float(self._cfg.get("daily_realized_pnl_usdt") or 0.0)
        return realized_val, source, unrealized

    def _check_daily_loss_breaker(self, cli, symbol: str | None) -> dict:
        cli = self._as_venue(cli)
        sym = symbol.upper() if symbol else None
        realized, source, unrealized = self._refresh_daily_pnl(cli, sym)
        with self._lock:
            include_unreal = bool(self._cfg.get("daily_loss_include_unrealized", True))
            effective = realized + (min(0.0, unrealized) if include_unreal else 0.0)
            self._cfg["daily_effective_pnl_usdt"] = effective
            lim = float(self._cfg.get("max_daily_loss_usdt") or 0.0)
            tripped = lim > 0 and effective <= -lim
            if tripped:
                self._cfg["breaker_triggered"] = True
            force = bool(self._cfg.get("breaker_force_close", True))
            closed_symbols = dict(self._cfg.get("breaker_force_closed_symbols") or {})
            already_closed_symbol = bool(sym and sym in closed_symbols)
            self._save_cfg()
        force_closed = already_closed_symbol
        if tripped and force and not already_closed_symbol and sym:
            closed = False
            try:
                close_res = self._emergency_close_position(cli, sym, reason="daily_loss_breaker", tag="BRK")
                closed = bool(close_res.get("ok"))
                if closed:
                    c_ok, c_err = self._cancel_all_checked(cli, sym)
                    if not c_ok:
                        _LOG.error("日亏熔断平仓后撤单失败 (%s): %s", sym, c_err)
                        closed = False
                        with self._lock:
                            self._cfg["safety_halted"] = True
                            self._cfg["safety_halt_reason"] = "breaker_cancel_failed"
                            self._save_cfg()
                    self._clear_tracked_position(sym)
                else:
                    with self._lock:
                        self._cfg["safety_halted"] = True
                        self._cfg["safety_halt_reason"] = "breaker_close_failed"
                        self._save_cfg()
            except Exception as exc:
                _LOG.error("日亏熔断强平失败 (%s): %s", sym, exc)
                with self._lock:
                    self._cfg["safety_halted"] = True
                    self._cfg["safety_halt_reason"] = "breaker_close_exception"
                    self._save_cfg()
                self._audit("daily_loss_breaker", sym, ok=False, detail=f"force_close_error: {exc}")
            if closed:
                force_closed = True
                with self._lock:
                    closed_symbols = dict(self._cfg.get("breaker_force_closed_symbols") or {})
                    closed_symbols[sym] = int(time.time())
                    self._cfg["breaker_force_closed_symbols"] = closed_symbols
                    self._cfg["breaker_force_closed"] = True
                    self._save_cfg()
            self._audit(
                "daily_loss_breaker", sym, ok=closed,
                detail=f"scope=account realized={realized:.2f} unrealized={unrealized:.2f} "
                       f"source={source} force_closed_this_symbol={closed}",
            )
            self._notify_safety(
                "daily_loss_breaker",
                f"【日亏熔断】{sym} 账户当日有效亏损 {effective:.2f}U 触及上限 {lim:.2f}U"
                f"（来源 {source}），已禁止新开仓并执行强平：{closed}。",
            )
        with self._lock:
            closed_syms = sorted((self._cfg.get("breaker_force_closed_symbols") or {}).keys())
        return {
            "tripped": tripped,
            "realized": realized,
            "unrealized": unrealized,
            "effective": effective,
            "source": source,
            "force_closed": force_closed,
            "force_closed_symbols": closed_syms,
        }

    def _normalize_local_position(self, local_position, symbol: str) -> dict | None:
        sym = symbol.upper()
        if local_position is None:
            with self._lock:
                tracked = (self._cfg.get("local_positions") or {}).get(sym)
            if not isinstance(tracked, dict):
                return None
            local_position = tracked
        if isinstance(local_position, dict):
            side = str(local_position.get("side") or "").lower()
            qty = local_position.get(
                "qty",
                local_position.get(
                    "abs_qty",
                    local_position.get("size", local_position.get(
                        "quantity", local_position.get("exposure"))),
                ),
            )
            sl = local_position.get(
                "sl",
                local_position.get(
                    "sl_price", local_position.get("stop_loss", local_position.get("stopPrice")),
                ),
            )
            tp1 = local_position.get("tp1")
            tp2 = local_position.get("tp2")
        else:
            side = str(getattr(local_position, "side", "") or "").lower()
            qty = getattr(local_position, "qty", getattr(local_position, "abs_qty", None))
            sl = getattr(local_position, "sl", getattr(local_position, "sl_price", None))
            tp1 = getattr(local_position, "tp1", None)
            tp2 = getattr(local_position, "tp2", None)
        with self._lock:
            tracked = (self._cfg.get("local_positions") or {}).get(sym) or {}
        if qty is None and isinstance(tracked, dict):
            qty = tracked.get("qty")
        if sl is None and isinstance(tracked, dict):
            sl = tracked.get("sl")
        try:
            qty_f = float(qty) if qty is not None else None
        except (TypeError, ValueError):
            qty_f = None
        try:
            sl_f = float(sl) if sl is not None and sl != "" else None
        except (TypeError, ValueError):
            sl_f = None
        if side not in ("buy", "sell"):
            return None
        if qty_f is not None and qty_f <= 0:
            return None
        return {"side": side, "qty": qty_f, "sl": sl_f, "tp1": tp1, "tp2": tp2}

    @staticmethod
    def _has_protective_sl(open_orders: list[dict], position_side: str) -> bool:
        from web.exchanges.base import client_id_matches
        close_side = "sell" if position_side == "buy" else "buy"
        for o in open_orders or []:
            if not isinstance(o, dict):
                continue
            flag = o.get("stop_loss")
            if flag is False:
                continue
            if flag is True:
                return True
            otype = str(o.get("type") or o.get("orderType") or "").upper()
            if otype not in ("STOP", "STOP_MARKET"):
                continue
            cid = str(o.get("clientOrderId") or o.get("clientAlgoId")
                      or o.get("algoClOrdId") or o.get("orderLinkId") or "")
            if client_id_matches(cid, ("SET_SL_",)):
                return True
            if _as_bool(o.get("closePosition")):
                return True
            side = str(o.get("side") or "").lower()
            if side == close_side and not client_id_matches(cid, ("SET_TP", "SET_REV", "SET_ENT")):
                return True
        return False

    def reconcile_with_exchange(self, local_position: dict | None = None,
                                symbol: str | None = None) -> dict:
        """对账本地状态与交易所真实持仓/挂单（与下单临界区串行）。"""
        with self._exec_lock:
            return self._reconcile_with_exchange_locked(local_position, symbol)

    def _reconcile_with_exchange_locked(self, local_position: dict | None = None,
                                        symbol: str | None = None) -> dict:
        """对账本地状态与交易所真实持仓/挂单，发现严重漂移即锁定新开仓。"""
        with self._lock:
            mode = self._cfg.get("mode", "paper")
        if mode == "paper":
            with self._lock:
                self._cfg["reconcile_last_status"] = "skipped"
                self._cfg["reconcile_last_ts"] = int(time.time())
                self._cfg["reconcile_last_drifts"] = []
                self._cfg["reconcile_last_symbol"] = (symbol or "BTCUSDT").strip().upper()
                self._save_cfg()
            return {"ok": True, "mode": "paper", "status": "skipped", "drifts": []}
        sym = (symbol or "BTCUSDT").strip().upper()
        ts = int(time.time())
        try:
            cli = self._client_for(mode)
            ex_pos = cli.get_position(sym)
            open_orders = cli.get_open_orders(sym)
        except Exception as exc:
            _LOG.error("交易所对账查询失败 (%s %s): %s", mode, sym, exc)
            self._audit("reconcile", sym, ok=False, detail=f"query_error: {exc}")
            with self._lock:
                self._cfg["reconcile_last_status"] = "error"
                self._cfg["reconcile_last_ts"] = ts
                self._cfg["reconcile_last_symbol"] = sym
                self._save_cfg()
            return {
                "ok": False, "mode": mode, "status": "error", "symbol": sym,
                "drifts": [], "error": str(exc), "ts": ts,
            }

        local = self._normalize_local_position(local_position, sym)
        ex_qty = self._pos_abs_qty(ex_pos)
        ex_side = self._pos_side(ex_pos)
        ex_open = ex_qty > 0
        local_open = bool(local and local.get("side") in ("buy", "sell"))
        drifts: list[dict] = []

        if ex_open and not local_open:
            drifts.append({
                "type": "exchange_open_local_flat",
                "detail": f"交易所持仓 {ex_side} {ex_qty} 但本地记录为空仓",
                "exchange_side": ex_side, "exchange_qty": ex_qty,
            })
        elif local_open and not ex_open:
            drifts.append({
                "type": "local_open_exchange_flat",
                "detail": f"本地记录 {local.get('side')} {local.get('qty')} 但交易所为空仓",
                "local_side": local.get("side"), "local_qty": local.get("qty"),
            })
        elif ex_open and local_open:
            if ex_side != local["side"]:
                drifts.append({
                    "type": "side_mismatch",
                    "detail": f"方向不一致：交易所 {ex_side} / 本地 {local['side']}",
                    "exchange_side": ex_side, "local_side": local["side"],
                })
            lq = local.get("qty")
            if lq is not None:
                tol = max(1e-9, 1e-6 * max(ex_qty, float(lq)))
                if abs(ex_qty - float(lq)) > tol:
                    drifts.append({
                        "type": "qty_mismatch",
                        "detail": f"数量不一致：交易所 {ex_qty} / 本地 {lq}",
                        "exchange_qty": ex_qty, "local_qty": float(lq),
                    })
            if not self._has_protective_sl(open_orders, ex_side):
                drift: dict = {
                    "type": "missing_stop_loss",
                    "detail": "交易所持仓缺少保护性止损挂单",
                    "exchange_side": ex_side, "exchange_qty": ex_qty,
                }
                sl_price = local.get("sl")
                if sl_price is not None and float(sl_price) > 0:
                    sl_res = self._place_protective_sl(
                        cli, sym, side=ex_side, sl_price=float(sl_price), qty=ex_qty,
                    )
                    drift["replaced"] = bool(sl_res.get("ok"))
                    drift["sl_price"] = sl_res.get("sl_price")
                    drift["client_order_id"] = sl_res.get("client_order_id")
                    if sl_res.get("ok"):
                        self._set_tracked_position(sym, side=ex_side, qty=ex_qty, sl=float(sl_price))
                        self._audit("reconcile_replace_sl", sym, ok=True,
                                    detail=f"SL={sl_res.get('sl_price')} cid={sl_res.get('client_order_id')}")
                    else:
                        drift["error"] = sl_res.get("error")
                        halt = self._handle_sl_failure(
                            cli, sym, ex_side, str(sl_res.get("error") or ""),
                        )
                        drift["safety_halt_reason"] = halt.get("safety_halt_reason")
                else:
                    drift["replaced"] = False
                    drift["detail"] = "交易所持仓缺少保护性止损且本地止损价未知，无法自动补挂"
                drifts.append(drift)

        severe_types = {
            "exchange_open_local_flat", "local_open_exchange_flat",
            "side_mismatch", "qty_mismatch",
        }
        severe = [d for d in drifts if d.get("type") in severe_types]
        sl_unprotected = any(
            d.get("type") == "missing_stop_loss" and not d.get("replaced") for d in drifts
        )
        if severe:
            halt_reason = ",".join(sorted({str(d["type"]) for d in severe}))
            with self._lock:
                self._cfg["reconcile_halted"] = True
                self._cfg["reconcile_halt_reason"] = halt_reason
        else:
            halt_reason = ""
            with self._lock:
                self._cfg["reconcile_halted"] = False
                self._cfg["reconcile_halt_reason"] = ""
        status = "halted" if severe else ("drift" if drifts else "ok")
        ok = not severe and not sl_unprotected
        with self._lock:
            self._cfg["reconcile_last_status"] = status
            self._cfg["reconcile_last_ts"] = ts
            self._cfg["reconcile_last_drifts"] = [str(d.get("type")) for d in drifts]
            self._cfg["reconcile_last_symbol"] = sym
            reconcile_halted = bool(self._cfg.get("reconcile_halted"))
            safety_halted = bool(self._cfg.get("safety_halted"))
            safety_halt_reason = self._cfg.get("safety_halt_reason") or ""
            self._save_cfg()
        drift_types = [str(d.get("type")) for d in drifts]
        self._audit(
            "reconcile", sym, ok=ok,
            detail=f"status={status} drifts={drift_types} reconcile_halted={reconcile_halted}",
            extra={"drifts": drifts},
        )
        if drifts:
            _LOG.warning("交易所对账漂移 (%s %s): %s", mode, sym, drifts)
        if severe:
            self._notify_safety(
                "reconcile_halt",
                f"【对账锁定】{sym} 检测到严重状态漂移：{halt_reason}；已禁止新开仓，需人工确认后解除。",
            )
        return {
            "ok": ok,
            "mode": mode,
            "status": status,
            "symbol": sym,
            "drifts": drifts,
            "exchange_position": self._pos_payload(ex_pos, sym),
            "local_position": local,
            "reconcile_halted": reconcile_halted,
            "reconcile_halt_reason": halt_reason,
            "safety_halted": safety_halted,
            "safety_halt_reason": safety_halt_reason,
            "ts": ts,
        }

    def acknowledge_reconcile(self, symbol: str | None = None, *, force: bool = False) -> dict:
        """人工确认解除对账/安全锁定；默认先复核对账，存在未解决漂移时拒绝。"""
        with self._exec_lock:
            return self._acknowledge_reconcile_locked(symbol, force=force)

    def _acknowledge_reconcile_locked(self, symbol: str | None = None, *, force: bool = False) -> dict:
        sym = (symbol or "-").upper()
        ts = int(time.time())
        if not force:
            check_symbol = symbol
            if not check_symbol:
                with self._lock:
                    check_symbol = self._cfg.get("reconcile_last_symbol") or None
            check = self._reconcile_with_exchange_locked(None, check_symbol)
            drifts = check.get("drifts") or []
            drift_types = [str(d.get("type")) for d in drifts if isinstance(d, dict)]
            unresolved = (
                not check.get("ok")
                or check.get("status") in ("halted", "error")
                or bool(check.get("reconcile_halted"))
            )
            if unresolved:
                with self._lock:
                    safety_halted = bool(self._cfg.get("safety_halted"))
                    safety_halt_reason = self._cfg.get("safety_halt_reason") or ""
                    reconcile_halt_reason = self._cfg.get("reconcile_halt_reason") or ""
                    reconcile_halted = bool(self._cfg.get("reconcile_halted"))
                    self._save_cfg()
                detail = (f"force=False refused: status={check.get('status')} "
                          f"drifts={drift_types} reconcile_halted={reconcile_halted}")
                self._audit("reconcile_ack_refused", sym, ok=False, detail=detail)
                _LOG.warning("拒绝解除对账锁定 (%s): %s", sym, detail)
                return {
                    "ok": False,
                    "force": False,
                    "error": "存在未解决的交易所对账漂移，已拒绝解除锁定；请先处理漂移或显式 force=True 确认",
                    "reconcile": check,
                    "reconcile_halted": reconcile_halted,
                    "reconcile_halt_reason": reconcile_halt_reason,
                    "safety_halted": safety_halted,
                    "safety_halt_reason": safety_halt_reason,
                    "ts": ts,
                }
        with self._lock:
            prev_reconcile_reason = self._cfg.get("reconcile_halt_reason") or ""
            prev_safety_reason = self._cfg.get("safety_halt_reason") or ""
            self._cfg["reconcile_halted"] = False
            self._cfg["reconcile_halt_reason"] = ""
            self._cfg["reconcile_last_status"] = "acknowledged_force" if force else "acknowledged"
            self._cfg["reconcile_last_ts"] = ts
            self._cfg["safety_halted"] = False
            self._cfg["safety_halt_reason"] = ""
            self._save_cfg()
            out = {
                "ok": True,
                "force": bool(force),
                "reconcile_halted": False,
                "safety_halted": False,
                "ts": ts,
            }
        self._audit(
            "reconcile_ack", sym, ok=True,
            detail=(f"operator acknowledge force={bool(force)} "
                    f"prev_reconcile_reason={prev_reconcile_reason or '-'} "
                    f"prev_safety_reason={prev_safety_reason or '-'}"),
        )
        _LOG.warning("人工确认解除对账/安全锁定 (symbol=%s force=%s)", sym, bool(force))
        return out

    def emergency_close(self, symbol: str) -> dict:
        """一键紧急熔断：串行切回 paper、全撤挂单并市价平仓！"""
        with self._exec_lock:
            return self._emergency_close_locked(symbol)

    def _emergency_close_locked(self, symbol: str) -> dict:
        sym = symbol.upper()
        with self._lock:
            prev_mode = self._cfg.get("mode", "paper")
            self._cfg["mode"] = "paper"
            self._save_cfg()
        if prev_mode == "paper":
            self._audit("kill_switch", sym, ok=True, detail="当前已是 paper 模式，无实盘操作")
            return {"ok": True, "mode": "paper", "detail": "已处于模拟模式，无需平仓"}
        try:
            cli = self._client_for(prev_mode)
            # 先保留保护性止损并执行带重试+空仓复核的 reduce-only 市价平仓，确认空仓后再全撤残余挂单
            close_res = self._emergency_close_position(cli, sym, reason="kill_switch", tag="KILL")
            if not close_res.get("ok"):
                with self._lock:
                    self._cfg["safety_halted"] = True
                    self._cfg["safety_halt_reason"] = "kill_switch_close_failed"
                    self._save_cfg()
                err = str(close_res.get("error") or "平仓未确认归零")
                self._audit("kill_switch", sym, ok=False, detail=f"close_failed={err} (SL preserved, safety_halted=True)")
                return {
                    "ok": False, "mode": "paper", "safety_halted": True,
                    "safety_halt_reason": "kill_switch_close_failed",
                    "error": f"已切回模拟模式并锁定安全熔断，但平仓失败（保留止损）：{err}",
                }
            closed_qty = float(close_res.get("closed_qty") or 0.0)
            cancel_ok, cancel_err = self._cancel_all_checked(cli, sym)
            if not cancel_ok:
                # 二次尝试撤单
                cancel_ok, cancel_err = self._cancel_all_checked(cli, sym)
            if not cancel_ok:
                self._clear_tracked_position(sym)
                with self._lock:
                    self._cfg["safety_halted"] = True
                    self._cfg["safety_halt_reason"] = "kill_switch_cancel_failed"
                    self._save_cfg()
                self._audit("kill_switch", sym, ok=False, detail=f"closed_qty={closed_qty} cancel_failed={cancel_err}")
                return {
                    "ok": False, "mode": "paper", "closed_qty": closed_qty,
                    "safety_halted": True, "safety_halt_reason": "kill_switch_cancel_failed",
                    "error": f"已平仓（{closed_qty}）并切回模拟模式，但撤单失败已锁定安全熔断：{cancel_err}",
                }
            msg = f"紧急平仓并全撤完成（原模式 {prev_mode} → paper，平仓量 {closed_qty}）"
            self._clear_tracked_position(sym)
            self._audit("kill_switch", sym, ok=True, detail=msg)
            return {"ok": True, "mode": "paper", "closed_qty": closed_qty, "detail": msg}
        except Exception as exc:
            with self._lock:
                self._cfg["safety_halted"] = True
                self._cfg["safety_halt_reason"] = "kill_switch_exception"
                self._save_cfg()
            self._audit("kill_switch", sym, ok=False, detail=str(exc))
            return {
                "ok": False, "mode": "paper", "safety_halted": True,
                "safety_halt_reason": "kill_switch_exception",
                "error": f"已切回模拟模式并锁定安全熔断，但平仓/撤单报错：{exc}",
            }


EXEC = ExecutionBridge()
