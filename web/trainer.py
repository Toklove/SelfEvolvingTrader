"""Web 后台历史回测与经验卡积累任务管理器（支持多线程并发、定向补齐短板与实时进度条）。"""
from __future__ import annotations

import collections
import threading
import time

from sim import config as C
from sim.engine import ExecutionCosts
from sim.fetch_binance import data_file_path, fetch_pair, load_bars_with_indicators
from sim.runner import run_batch


class TrainingManager:
    def __init__(self):
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._state = self._idle_state()
        self._logs: collections.deque[str] = collections.deque(maxlen=60)

    @staticmethod
    def _idle_state() -> dict:
        return {
            "status": "idle",  # idle | fetching | running | stopping | done | stopped | error
            "phase_text": "等待启动",
            "symbol": "BTCUSDT",
            "interval": "15m",
            "source": "binance_spot",
            "decider": "ai",
            "mode": "balanced",
            "workers": 4,
            "fast_manage": False,
            "days": 180,
            "episodes_total": 0,
            "episode_idx": 0,
            "done_episodes": 0,
            "active_workers": 0,
            "episode_id": "",
            "bar_step": 0,
            "max_bars": C.MAX_BARS,
            "overall_pct": 0.0,
            "bar_pct": 0.0,
            "added_cards": 0,
            "net_R": 0.0,
            "wins": 0,
            "losses": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "elapsed_s": 0.0,
            "eta_s": None,
            "error": "",
        }

    def status(self) -> dict:
        with self._lock:
            out = dict(self._state)
            out["logs"] = list(self._logs)
            out["running"] = out["status"] in ("fetching", "running", "stopping")
            return out

    def start(self, body: dict) -> dict:
        symbol = str(body.get("symbol") or "BTCUSDT").strip().upper()
        interval = str(body.get("interval") or "15m").strip()
        source = str(body.get("source") or "binance_spot").strip()
        decider = str(body.get("decider") or "ai").strip().lower()
        mode = str(body.get("mode") or "balanced").strip().lower()
        if source not in ("binance_spot", "binance"):
            return {"ok": False, "error": "历史训练仅支持币安现货/合约数据源"}
        if interval not in C.TF_PAIR:
            return {"ok": False, "error": f"不支持的周期：{interval}"}
        if decider not in ("ai", "dummy"):
            return {"ok": False, "error": "决策器必须是 ai 或 dummy"}
        if mode not in ("balanced", "walkforward", "random"):
            return {"ok": False, "error": "抽样模式必须是 balanced / walkforward / random"}
        try:
            days = max(7, min(365, int(body.get("days", 180))))
            episodes = max(1, min(200, int(body.get("episodes", 12))))
            workers = max(1, min(8, int(body.get("workers", 4 if decider == "ai" else 1))))
            spread = max(0.0, min(200.0, float(body.get("spread_bps", C.SPREAD_BPS))))
            slippage = max(0.0, min(200.0, float(body.get("slippage_bps", C.SLIPPAGE_BPS))))
            commission = max(0.0, min(200.0, float(body.get("commission_bps", C.COMMISSION_BPS))))
            evolve = bool(body.get("evolve", True))
            fast_manage = bool(body.get("fast_manage", False))
            force_fetch = bool(body.get("force_fetch", False))
        except (TypeError, ValueError) as exc:
            return {"ok": False, "error": f"参数无效：{exc}"}

        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return {"ok": False, "error": "已有训练任务正在运行，请等待完成或先停止"}
            self._stop_event.clear()
            self._logs.clear()
            self._state = self._idle_state()
            self._state.update(
                status="fetching",
                phase_text=f"准备 {symbol} {interval} 历史数据（近 {days} 天）…",
                symbol=symbol,
                interval=interval,
                source=source,
                decider=decider,
                mode=mode,
                workers=workers,
                fast_manage=fast_manage,
                days=days,
                episodes_total=episodes,
            )
            self._thread = threading.Thread(
                target=self._run_worker,
                args=(symbol, interval, source, decider, mode, workers, fast_manage, days, episodes,
                      ExecutionCosts(spread=spread, slippage=slippage, commission=commission),
                      evolve, force_fetch),
                name="card-trainer",
                daemon=True,
            )
            self._thread.start()
        return {"ok": True, "status": self.status()}

    def stop(self) -> dict:
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                return {"ok": True, "status": self.status()}
            self._stop_event.set()
            self._state["status"] = "stopping"
            self._state["phase_text"] = "正在停止（等待当前步骤安全退出）…"
            self._logs.append("收到停止请求，等待进行中任务退出…")
        return {"ok": True, "status": self.status()}

    def _run_worker(self, symbol: str, interval: str, source: str, decider: str,
                    mode: str, workers: int, fast_manage: bool,
                    days: int, episodes: int, costs: ExecutionCosts,
                    evolve: bool, force_fetch: bool):
        started = time.monotonic()
        try:
            high_iv = C.TF_PAIR[interval]
            base_path = data_file_path(symbol, interval, source)
            high_path = data_file_path(symbol, high_iv, source)
            need_fetch = force_fetch or not base_path.exists() or not high_path.exists()
            if not need_fetch:
                # 若现有数据跨度显著少于请求天数（例如之前只拉了 10 天、现在要 180 天），自动补拉
                try:
                    existing = load_bars_with_indicators(base_path, interval)
                    span_days = (int(existing["time"].iloc[-1]) - int(existing["time"].iloc[0])) / 86400.0
                    if span_days < days * 0.75:
                        need_fetch = True
                except Exception:
                    need_fetch = True

            if need_fetch:
                def _on_fetch(stage: str, pct: float, bars_n: int):
                    overall = (pct * 0.65) if stage == "base" else (0.65 + pct * 0.35)
                    with self._lock:
                        self._state["phase_text"] = (
                            f"拉取历史 K 线（{interval if stage == 'base' else high_iv}，已取 {bars_n} 根）"
                        )
                        self._state["overall_pct"] = round(overall * 100, 1)
                        self._state["elapsed_s"] = round(time.monotonic() - started, 1)

                base_path, high_path = fetch_pair(
                    symbol, interval, days=days, source=source, on_progress=_on_fetch,
                )
                with self._lock:
                    self._logs.append(f"已拉取 {symbol} {interval}+{high_iv} 近 {days} 天数据")

            if self._stop_event.is_set():
                with self._lock:
                    self._state["status"] = "stopped"
                    self._state["phase_text"] = "已停止"
                return

            base_df = load_bars_with_indicators(base_path, interval)
            high_df = load_bars_with_indicators(high_path, high_iv)

            with self._lock:
                self._state["status"] = "running"
                self._state["phase_text"] = f"并发回测中（0/{episodes} 局 · {workers} 线程 · {mode}）"
                self._state["overall_pct"] = 0.0

            def _on_prog(ev: dict):
                ep_tot = max(1, int(ev.get("episodes_total") or episodes))
                done_eps = int(ev.get("done_episodes", ev.get("episode_idx") or 0))
                active_w = int(ev.get("active_workers") or 0)
                bar_step = int(ev.get("bar_step") or 0)
                max_bars = max(1, int(ev.get("max_bars") or C.MAX_BARS))
                bar_frac = min(1.0, bar_step / max_bars)
                overall = float(ev.get("overall_frac", min(1.0, done_eps / ep_tot)))
                elapsed = float(ev.get("elapsed_s") or (time.monotonic() - started))
                eta = int(elapsed / overall * (1.0 - overall)) if 0.03 < overall < 1.0 else None
                with self._lock:
                    self._state.update(
                        episode_idx=int(ev.get("episode_idx") or done_eps),
                        done_episodes=done_eps,
                        active_workers=active_w,
                        episodes_total=ep_tot,
                        episode_id=str(ev.get("episode_id") or ""),
                        bar_step=bar_step,
                        max_bars=max_bars,
                        overall_pct=round(overall * 100, 1),
                        bar_pct=round(bar_frac * 100, 1),
                        added_cards=int(ev.get("added_cards") or 0),
                        net_R=float(ev.get("net_R") or 0.0),
                        wins=int(ev.get("wins") or 0),
                        losses=int(ev.get("losses") or 0),
                        prompt_tokens=int(ev.get("prompt_tokens") or 0),
                        completion_tokens=int(ev.get("completion_tokens") or 0),
                        elapsed_s=round(elapsed, 1),
                        eta_s=eta,
                        phase_text=(
                            f"已完成 {done_eps}/{ep_tot} 局"
                            + (f"（{active_w} 路并发中）" if active_w > 1 else f" · {ev.get('episode_id', '')}")
                        ),
                    )
                    if ev.get("log"):
                        self._logs.append(str(ev["log"]))

            run_batch(
                base_df, high_df,
                symbol=symbol, interval=interval, source=source,
                decider_kind=decider, n_episodes=episodes,
                mode=mode, split="train", train_ratio=0.85,
                evolve=evolve, use_cards=True, save_output=True,
                costs=costs, verbose=False,
                on_progress=_on_prog, stop_event=self._stop_event,
                workers=workers, fast_manage=fast_manage,
            )

            with self._lock:
                if self._stop_event.is_set():
                    self._state["status"] = "stopped"
                    self._state["phase_text"] = (
                        f"已手动停止（完成 {self._state['done_episodes']}/{self._state['episodes_total']} 局，"
                        f"新增 +{self._state['added_cards']} 张卡）"
                    )
                else:
                    self._state["status"] = "done"
                    self._state["overall_pct"] = 100.0
                    self._state["bar_pct"] = 100.0
                    self._state["eta_s"] = 0
                    self._state["phase_text"] = (
                        f"训练完成：共 {self._state['episodes_total']} 局，"
                        f"新增 +{self._state['added_cards']} 张卡，净R {self._state['net_R']:+.2f}R"
                    )
                self._state["elapsed_s"] = round(time.monotonic() - started, 1)
        except Exception as exc:
            with self._lock:
                self._state["status"] = "error"
                self._state["error"] = str(exc)[:300]
                self._state["phase_text"] = f"训练中断：{str(exc)[:120]}"
                self._state["elapsed_s"] = round(time.monotonic() - started, 1)
                self._logs.append(f"[ERROR] {exc}")


TRAINER = TrainingManager()
