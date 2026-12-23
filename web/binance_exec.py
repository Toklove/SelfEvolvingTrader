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


class ExecutionBridge:
    """将 LiveEngine 的信号安全同步到币安测试网或实盘 U 本位合约。"""

    def __init__(self, cfg_path: Path | None = None, audit_path: Path | None = None):
        self._cfg_path = cfg_path or EXEC_CFG_FILE
        self._audit_path = audit_path or EXEC_AUDIT_FILE
        self._lock = threading.RLock()
        self._clients: dict[str, BinanceFuturesClient] = {}
        self._recent_logs: deque[dict] = deque(maxlen=40)
        self._seq = 0
        self._cfg = self._load_cfg()
        self._load_recent_audit()

    def _default_cfg(self) -> dict:
        return {
            "mode": "paper",  # paper | testnet | live
            "testnet_api_key": os.environ.get("BINANCE_TESTNET_API_KEY", "").strip(),
            "testnet_api_secret": os.environ.get("BINANCE_TESTNET_API_SECRET", "").strip(),
            "live_api_key": os.environ.get("BINANCE_LIVE_API_KEY", "").strip(),
            "live_api_secret": os.environ.get("BINANCE_LIVE_API_SECRET", "").strip(),
            "testnet_base": os.environ.get("BINANCE_TESTNET_FAPI_BASE", TESTNET_BASE).strip().rstrip("/"),
            "live_base": os.environ.get("BINANCE_LIVE_FAPI_BASE", LIVE_BASE).strip().rstrip("/"),
            "risk_usdt": 10.0,            # 每单按止损距离最大允许亏损（USDT）
            "max_notional_usdt": 200.0,   # 单笔最大名义仓位上限（USDT）
            "leverage": 3,                # 默认低杠杆 3x（上限 20x）
            "margin_type": "ISOLATED",    # 默认逐仓 ISOLATED（防连环爆仓）
            "working_type": "CONTRACT_PRICE",  # CONTRACT_PRICE | MARK_PRICE
            "max_daily_loss_usdt": 30.0,  # 当日实盘估算/已实现亏损熔断（0=不限）
            "daily_loss_date": _today_utc(),
            "daily_realized_pnl_usdt": 0.0,
        }

    def _load_cfg(self) -> dict:
        cfg = self._default_cfg()
        try:
            raw = json.loads(self._cfg_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                cfg.update(raw)
        except (FileNotFoundError, OSError, json.JSONDecodeError):
            pass
        if cfg.get("mode") not in ("paper", "testnet", "live"):
            cfg["mode"] = "paper"
        if cfg.get("daily_loss_date") != _today_utc():
            cfg["daily_loss_date"] = _today_utc()
            cfg["daily_realized_pnl_usdt"] = 0.0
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

    def _daily_loss_tripped(self) -> bool:
        self._reset_day_if_needed()
        lim = float(self._cfg.get("max_daily_loss_usdt") or 0.0)
        if lim <= 0:
            return False
        return float(self._cfg.get("daily_realized_pnl_usdt") or 0.0) <= -lim

    def _client_for(self, mode: str) -> BinanceFuturesClient:
        if mode not in ("testnet", "live"):
            raise ExecutionError("paper 模式不连接实盘交易接口")
        with self._lock:
            if mode in self._clients:
                return self._clients[mode]
            base = self._cfg["testnet_base"] if mode == "testnet" else self._cfg["live_base"]
            key = self._cfg["testnet_api_key"] if mode == "testnet" else self._cfg["live_api_key"]
            sec = self._cfg["testnet_api_secret"] if mode == "testnet" else self._cfg["live_api_secret"]
            cli = BinanceFuturesClient(base_url=base, api_key=key, api_secret=sec)
            self._clients[mode] = cli
            return cli

    def _invalidate_clients(self):
        with self._lock:
            for c in self._clients.values():
                c.close()
            self._clients.clear()

    def get_config(self) -> dict:
        with self._lock:
            self._reset_day_if_needed()
            c = self._cfg
            return {
                "mode": c["mode"],
                "testnet_configured": bool(c["testnet_api_key"] and c["testnet_api_secret"]),
                "testnet_key_mask": _mask(c["testnet_api_key"]),
                "live_configured": bool(c["live_api_key"] and c["live_api_secret"]),
                "live_key_mask": _mask(c["live_api_key"]),
                "risk_usdt": float(c["risk_usdt"]),
                "max_notional_usdt": float(c["max_notional_usdt"]),
                "leverage": int(c["leverage"]),
                "margin_type": c["margin_type"],
                "working_type": c["working_type"],
                "max_daily_loss_usdt": float(c["max_daily_loss_usdt"]),
                "daily_realized_pnl_usdt": round(float(c["daily_realized_pnl_usdt"]), 4),
                "daily_loss_tripped": self._daily_loss_tripped(),
                "live_confirm_phrase": LIVE_CONFIRM_PHRASE,
            }

    def set_config(self, body: dict) -> dict:
        if not isinstance(body, dict):
            return {"ok": False, "error": "交易执行配置格式错误"}
        with self._lock:
            c = dict(self._cfg)
            keys_changed = False
            if "testnet_api_key" in body and str(body["testnet_api_key"]).strip():
                c["testnet_api_key"] = str(body["testnet_api_key"]).strip()
                keys_changed = True
            if "testnet_api_secret" in body and str(body["testnet_api_secret"]).strip():
                c["testnet_api_secret"] = str(body["testnet_api_secret"]).strip()
                keys_changed = True
            if "live_api_key" in body and str(body["live_api_key"]).strip():
                c["live_api_key"] = str(body["live_api_key"]).strip()
                keys_changed = True
            if "live_api_secret" in body and str(body["live_api_secret"]).strip():
                c["live_api_secret"] = str(body["live_api_secret"]).strip()
                keys_changed = True
            if body.get("clear_testnet_keys"):
                c["testnet_api_key"] = c["testnet_api_secret"] = ""
                keys_changed = True
            if body.get("clear_live_keys"):
                c["live_api_key"] = c["live_api_secret"] = ""
                keys_changed = True

            try:
                if "risk_usdt" in body:
                    c["risk_usdt"] = max(1.0, min(100000.0, float(body["risk_usdt"])))
                if "max_notional_usdt" in body:
                    c["max_notional_usdt"] = max(10.0, min(1000000.0, float(body["max_notional_usdt"])))
                if "leverage" in body:
                    c["leverage"] = max(1, min(20, int(body["leverage"])))
                if "max_daily_loss_usdt" in body:
                    c["max_daily_loss_usdt"] = max(0.0, min(100000.0, float(body["max_daily_loss_usdt"])))
            except (TypeError, ValueError) as exc:
                return {"ok": False, "error": f"风控参数无效：{exc}"}

            if "margin_type" in body:
                mt = str(body["margin_type"]).strip().upper()
                if mt not in ("ISOLATED", "CROSSED"):
                    return {"ok": False, "error": "保证金模式仅支持 ISOLATED（逐仓）或 CROSSED（全仓）"}
                c["margin_type"] = mt
            if "working_type" in body:
                wt = str(body["working_type"]).strip().upper()
                if wt not in ("CONTRACT_PRICE", "MARK_PRICE"):
                    return {"ok": False, "error": "触发价类型仅支持 CONTRACT_PRICE 或 MARK_PRICE"}
                c["working_type"] = wt

            if "mode" in body:
                target_mode = str(body["mode"]).strip().lower()
                if target_mode not in ("paper", "testnet", "live"):
                    return {"ok": False, "error": "交易模式仅支持 paper / testnet / live"}
                if target_mode == "testnet" and not (c["testnet_api_key"] and c["testnet_api_secret"]):
                    return {"ok": False, "error": "请先填写币安测试网 API Key 与 Secret"}
                if target_mode == "live":
                    if not (c["live_api_key"] and c["live_api_secret"]):
                        return {"ok": False, "error": "请先填写币安实盘 API Key 与 Secret"}
                    if self._cfg.get("mode") != "live" and str(body.get("confirm_live") or "").strip() != LIVE_CONFIRM_PHRASE:
                        return {
                            "ok": False,
                            "error": f"切换至真实资金实盘必须确认口令：{LIVE_CONFIRM_PHRASE}",
                        }
                c["mode"] = target_mode

            self._cfg = c
            self._save_cfg()
            if keys_changed:
                self._invalidate_clients()
            self._audit("config", "-", ok=True, detail=f"mode={c['mode']} risk={c['risk_usdt']}U lev={c['leverage']}x")
        return {"ok": True, "config": self.get_config()}

    def test_connection(self, mode: str | None = None) -> dict:
        target = (mode or self._cfg.get("mode") or "testnet").strip().lower()
        if target == "paper":
            target = "testnet"
        started = time.monotonic()
        try:
            cli = self._client_for(target)
            offset = cli.sync_time()
            acct = cli.get_account_summary()
            ms = int((time.monotonic() - started) * 1000)
            self._audit("test", "-", ok=True, detail=f"{target} balance={acct['total_wallet_balance']:.2f}U")
            return {"ok": True, "mode": target, "latency_ms": ms, "time_offset_ms": offset, "account": acct}
        except Exception as exc:
            ms = int((time.monotonic() - started) * 1000)
            self._audit("test", "-", ok=False, detail=str(exc))
            return {"ok": False, "mode": target, "latency_ms": ms, "error": str(exc)}

    def status(self, symbol: str = "BTCUSDT") -> dict:
        cfg = self.get_config()
        out = {
            "config": cfg,
            "account": None,
            "position": None,
            "open_orders": [],
            "error": "",
            "logs": list(self._recent_logs)[-25:],
        }
        mode = cfg["mode"]
        if mode == "paper":
            return out
        try:
            cli = self._client_for(mode)
            out["account"] = cli.get_account_summary()
            if symbol:
                out["position"] = cli.get_position(symbol)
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
                    }
                    for o in cli.get_open_orders(symbol)
                ]
        except Exception as exc:
            out["error"] = str(exc)
        return out

    def compute_order_qty(self, cli: BinanceFuturesClient, symbol: str,
                          entry: float, sl: float) -> tuple[Decimal, str]:
        """固定风险 + 最大名义仓位双护栏算仓位，按交易所 stepSize 向下取整。"""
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

    def _cancel_managed(self, cli: BinanceFuturesClient, symbol: str, prefixes: tuple[str, ...]) -> int:
        cancelled = 0
        for o in cli.get_open_orders(symbol):
            cid = str(o.get("clientOrderId") or o.get("clientAlgoId") or "")
            if any(cid.startswith(p) for p in prefixes):
                try:
                    if o.get("isAlgo") or o.get("algoId") is not None:
                        cli.cancel_algo_order(
                            algo_id=o.get("algoId") if o.get("algoId") is not None else o.get("orderId"),
                            client_algo_id=cid or None,
                        )
                    else:
                        cli.cancel_order(symbol, order_id=o["orderId"])
                    cancelled += 1
                except ExecutionError:
                    pass
        return cancelled

    def _tag(self, kind: str) -> str:
        with self._lock:
            self._seq = (self._seq + 1) % 1000
            seq = self._seq
        return f"{_CLIENT_PREFIX}{kind}_{int(time.time() * 1000) % 10_000_000_000}_{seq:03d}"

    def _place_brackets(self, cli: BinanceFuturesClient, symbol: str, pos) -> None:
        """成交后挂保护性止损（closePosition=true）与 TP1/TP2 减仓止盈。"""
        sym = symbol.upper()
        ex_pos = cli.get_position(sym)
        qty = ex_pos["abs_qty"]
        if qty <= 0:
            # 突破单/限价单刚触发时交易所撮合可能有毫秒级延迟，稍等 0.4s 重读一次
            time.sleep(0.4)
            ex_pos = cli.get_position(sym)
            qty = ex_pos["abs_qty"]
        if qty <= 0:
            self._audit("brackets_skip", sym, ok=False, detail="交易所当前无对应持仓，跳过挂保护单")
            return

        self._cancel_managed(cli, sym, ("SET_SL_", "SET_TP1_", "SET_TP2_", "SET_REV_"))
        close_side = "SELL" if pos.side == "buy" else "BUY"
        wt = self._cfg["working_type"]

        # 1) 永久锁定结构止损：closePosition=true 自动覆盖全部剩余仓位（平半仓后无需改止损量）
        sl_px = cli.quantize_price(sym, pos.sl)
        cli.place_order({
            "symbol": sym,
            "side": close_side,
            "type": "STOP_MARKET",
            "stopPrice": sl_px,
            "closePosition": "true",
            "workingType": wt,
            "newClientOrderId": self._tag("SL"),
        })

        # 2) TP1（半仓）+ TP2（剩半仓）
        self._place_tp_orders(cli, sym, pos, qty)
        self._audit("brackets", sym, ok=True,
                    detail=f"qty={qty} SL={sl_px} TP1={pos.tp1} TP2={pos.tp2}")

    def _place_tp_orders(self, cli: BinanceFuturesClient, symbol: str, pos, qty: float) -> None:
        sym = symbol.upper()
        close_side = "SELL" if pos.side == "buy" else "BUY"
        wt = self._cfg["working_type"]
        flt = cli.get_symbol_filters(sym)
        full_dec, full_str = cli.quantize_qty(sym, qty)
        if float(full_dec) < flt["minQty"]:
            return

        if pos.half_closed or abs(pos.tp2 - pos.tp1) < 1e-12:
            tp_px = cli.quantize_price(sym, pos.tp2)
            cli.place_order({
                "symbol": sym,
                "side": close_side,
                "type": "TAKE_PROFIT_MARKET",
                "stopPrice": tp_px,
                "quantity": full_str,
                "reduceOnly": "true",
                "workingType": wt,
                "newClientOrderId": self._tag("TP2"),
            })
            return

        q1_dec, q1_str = cli.quantize_qty(sym, float(full_dec) / 2.0)
        q2_dec, q2_str = cli.quantize_qty(sym, float(full_dec - q1_dec))
        if float(q1_dec) < flt["minQty"] or float(q2_dec) < flt["minQty"]:
            # 仓位太小拆不了半仓时，整体放到 TP1
            tp1_px = cli.quantize_price(sym, pos.tp1)
            cli.place_order({
                "symbol": sym,
                "side": close_side,
                "type": "TAKE_PROFIT_MARKET",
                "stopPrice": tp1_px,
                "quantity": full_str,
                "reduceOnly": "true",
                "workingType": wt,
                "newClientOrderId": self._tag("TP1"),
            })
            return

        cli.place_order({
            "symbol": sym,
            "side": close_side,
            "type": "TAKE_PROFIT_MARKET",
            "stopPrice": cli.quantize_price(sym, pos.tp1),
            "quantity": q1_str,
            "reduceOnly": "true",
            "workingType": wt,
            "newClientOrderId": self._tag("TP1"),
        })
        cli.place_order({
            "symbol": sym,
            "side": close_side,
            "type": "TAKE_PROFIT_MARKET",
            "stopPrice": cli.quantize_price(sym, pos.tp2),
            "quantity": q2_str,
            "reduceOnly": "true",
            "workingType": wt,
            "newClientOrderId": self._tag("TP2"),
        })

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
        """响应 LiveEngine 单步状态变迁，异步同步到币安 Testnet / Live。"""
        with self._lock:
            mode = self._cfg.get("mode", "paper")
        if mode == "paper":
            return
        if source not in ("binance", "binance_spot"):
            return
        sym = symbol.upper()
        try:
            cli = self._client_for(mode)

            # 1) 局结束：清理残留挂单；若是超时平仓则市价平掉交易所剩余持仓
            if current_done and not previous_done:
                self._cancel_managed(cli, sym, (_CLIENT_PREFIX,))
                if outcome in ("超时平仓", "数据结束平仓"):
                    ex_pos = cli.get_position(sym)
                    if ex_pos["abs_qty"] > 0:
                        close_side = "SELL" if ex_pos["position_amt"] > 0 else "BUY"
                        _, q_str = cli.quantize_qty(sym, ex_pos["abs_qty"])
                        cli.place_order({
                            "symbol": sym,
                            "side": close_side,
                            "type": "MARKET",
                            "quantity": q_str,
                            "reduceOnly": "true",
                            "newClientOrderId": self._tag("CLOSE"),
                        })
                if net_R is not None and math.isfinite(float(net_R)):
                    with self._lock:
                        self._reset_day_if_needed()
                        est_pnl = float(net_R) * float(self._cfg["risk_usdt"])
                        self._cfg["daily_realized_pnl_usdt"] = float(self._cfg["daily_realized_pnl_usdt"]) + est_pnl
                        self._save_cfg()
                self._audit("episode_exit", sym, ok=True, detail=f"outcome={outcome} net_R={net_R}")
                return

            # 2) 新成交开仓：立即挂保护性止损 + TP1/TP2
            if previous_position is None and current_position is not None:
                self._place_brackets(cli, sym, current_position)
                return

            # 3) 持仓期间修改 TP1/TP2：仅重挂止盈单，不动已锁定的 SL
            if previous_position is not None and current_position is not None:
                if (previous_position.tp1 != current_position.tp1
                        or previous_position.tp2 != current_position.tp2):
                    ex_pos = cli.get_position(sym)
                    if ex_pos["abs_qty"] > 0:
                        self._cancel_managed(cli, sym, ("SET_TP1_", "SET_TP2_"))
                        self._place_tp_orders(cli, sym, current_position, ex_pos["abs_qty"])
                        self._audit("modify_tp", sym, ok=True,
                                    detail=f"TP1={current_position.tp1} TP2={current_position.tp2}")

                # 持仓期间反向平仓挂单新增/更新/撤销
                if current_order != previous_order:
                    self._cancel_managed(cli, sym, ("SET_REV_",))
                    if current_order is not None and current_order.side != current_position.side:
                        ex_pos = cli.get_position(sym)
                        if ex_pos["abs_qty"] > 0:
                            _, q_str = cli.quantize_qty(sym, ex_pos["abs_qty"])
                            side_u = "BUY" if current_order.side == "buy" else "SELL"
                            px_str = cli.quantize_price(sym, current_order.entry)
                            if current_order.kind == "stop":
                                params = {
                                    "symbol": sym, "side": side_u, "type": "STOP_MARKET",
                                    "stopPrice": px_str, "quantity": q_str, "reduceOnly": "true",
                                    "workingType": self._cfg["working_type"],
                                    "newClientOrderId": self._tag("REV"),
                                }
                            else:
                                params = {
                                    "symbol": sym, "side": side_u, "type": "LIMIT",
                                    "price": px_str, "quantity": q_str, "reduceOnly": "true",
                                    "timeInForce": "GTC",
                                    "newClientOrderId": self._tag("REV"),
                                }
                            cli.place_order(params)
                            self._audit("reverse_exit", sym, ok=True, detail=f"{current_order.kind} {side_u} @ {px_str}")
                return

            # 4) 空仓挂单：撤销或新挂/改挂开仓单
            if current_position is None and current_order != previous_order:
                self._cancel_managed(cli, sym, ("SET_ENT_",))
                if current_order is None:
                    self._audit("cancel_entry", sym, ok=True, detail="已撤销开仓挂单")
                    return
                if self._daily_loss_tripped():
                    self._audit("risk_block", sym, ok=False,
                                detail=f"已触发当日亏损熔断（{self._cfg['daily_realized_pnl_usdt']:.2f}U），拒绝新开仓")
                    return
                ex_pos = cli.get_position(sym)
                if ex_pos["abs_qty"] > 0:
                    self._audit("risk_block", sym, ok=False,
                                detail=f"交易所已有未平仓位 {ex_pos['position_amt']}，拒绝重复开仓")
                    return
                cli.ensure_margin_and_leverage(
                    sym, leverage=int(self._cfg["leverage"]), margin_type=self._cfg["margin_type"],
                )
                _, q_str = self.compute_order_qty(cli, sym, current_order.entry, current_order.sl)
                side_u = "BUY" if current_order.side == "buy" else "SELL"
                px_str = cli.quantize_price(sym, current_order.entry)
                if current_order.kind == "stop":
                    last_px = cli.get_ticker_price(sym)
                    if (side_u == "BUY" and float(px_str) <= last_px) or (side_u == "SELL" and float(px_str) >= last_px):
                        self._audit(
                            "entry_skip", sym, ok=False,
                            detail=f"突破价 {px_str} 已被现价 {last_px} 越过，跳过以防立即触发异常",
                        )
                        return
                    params = {
                        "symbol": sym, "side": side_u, "type": "STOP_MARKET",
                        "stopPrice": px_str, "quantity": q_str,
                        "workingType": self._cfg["working_type"],
                        "newClientOrderId": self._tag("ENT"),
                    }
                else:
                    params = {
                        "symbol": sym, "side": side_u, "type": "LIMIT",
                        "price": px_str, "quantity": q_str, "timeInForce": "GTC",
                        "newClientOrderId": self._tag("ENT"),
                    }
                res = cli.place_order(params)
                oid = res.get("algoId") if res.get("algoId") is not None else res.get("orderId")
                self._audit(
                    "place_entry", sym, ok=True,
                    detail=f"{current_order.kind} {side_u} qty={q_str} @ {px_str} (oid={oid})",
                )
        except Exception as exc:
            _LOG.warning("币安执行同步失败 (%s %s): %s", mode, sym, exc)
            self._audit("exec_error", sym, ok=False, detail=str(exc))

    def emergency_close(self, symbol: str) -> dict:
        """一键紧急熔断：立刻切回 paper、全撤该品种挂单并市价平仓！"""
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
            cli.cancel_all_orders(sym)
            ex_pos = cli.get_position(sym)
            closed_qty = 0.0
            if ex_pos["abs_qty"] > 0:
                close_side = "SELL" if ex_pos["position_amt"] > 0 else "BUY"
                _, q_str = cli.quantize_qty(sym, ex_pos["abs_qty"])
                cli.place_order({
                    "symbol": sym,
                    "side": close_side,
                    "type": "MARKET",
                    "quantity": q_str,
                    "reduceOnly": "true",
                    "newClientOrderId": self._tag("KILL"),
                })
                closed_qty = ex_pos["abs_qty"]
            msg = f"紧急全撤并市价平仓完成（原模式 {prev_mode} → paper，平仓量 {closed_qty}）"
            self._audit("kill_switch", sym, ok=True, detail=msg)
            return {"ok": True, "mode": "paper", "closed_qty": closed_qty, "detail": msg}
        except Exception as exc:
            self._audit("kill_switch", sym, ok=False, detail=str(exc))
            return {"ok": False, "mode": "paper", "error": f"已切回模拟模式，但平仓/撤单报错：{exc}"}


EXEC = ExecutionBridge()
