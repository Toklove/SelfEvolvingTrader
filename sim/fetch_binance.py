"""一键拉取币安公开历史 K 线（现货 / U 本位永续）并保存为本地 Parquet。

无需 API Key，自动同时拉取主周期与配对大周期（如 15m + 1h），
保留成交量与主动买入量（taker_buy_volume），供回测引擎与经验卡训练直接使用。

示例：
    python -m sim.fetch_binance --symbol BTCUSDT --interval 15m --days 60
    python -m sim.fetch_binance --symbol ETHUSDT --interval 15m --days 90 --source binance
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path
import httpx
import pandas as pd

from . import config as C
from . import data as D

SPOT_BASES = (
    "https://data-api.binance.vision",
    "https://api.binance.com",
    "https://api-gcp.binance.com",
    "https://api1.binance.com",
)
FUTURES_BASE = "https://fapi.binance.com"

KLINE_COLUMNS = [
    "time", "open", "high", "low", "close", "tick_volume",
    "quote_volume", "trade_count", "taker_buy_volume", "taker_buy_quote_volume",
]


def data_file_path(symbol: str, interval: str, source: str = "binance_spot",
                   out_dir: Path | None = None) -> Path:
    """约定本地历史 K 线 Parquet 命名：data/{source}_{SYMBOL}_{interval}.parquet。"""
    base_dir = out_dir or C.DATA_DIR
    return Path(base_dir) / f"{source}_{symbol.upper()}_{interval}.parquet"


def _candidate_bases(source: str) -> list[str]:
    if source == "binance":
        override = os.environ.get("BINANCE_FAPI_BASE", "").strip().rstrip("/")
        return list(dict.fromkeys(([override] if override else []) + [FUTURES_BASE]))
    override = os.environ.get("BINANCE_API_BASE", "").strip().rstrip("/")
    return list(dict.fromkeys(([override] if override else []) + list(SPOT_BASES)))


def _request_klines(client: httpx.Client, source: str, symbol: str, interval: str,
                    *, start_ms: int, end_ms: int, limit: int = 1000) -> list:
    path = "/fapi/v1/klines" if source == "binance" else "/api/v3/klines"
    params = {
        "symbol": symbol.upper(),
        "interval": interval,
        "startTime": int(start_ms),
        "endTime": int(end_ms),
        "limit": int(limit),
    }
    bases = _candidate_bases(source)
    last_err = "无可用币安公共行情端点"
    for base in bases:
        for attempt in range(3):
            try:
                r = client.get(base + path, params=params)
            except httpx.HTTPError as exc:
                last_err = f"{base}: {type(exc).__name__}"
                time.sleep(0.5 * (attempt + 1))
                continue
            if r.status_code == 200:
                data = r.json()
                if isinstance(data, list):
                    return data
                last_err = f"{base}: 非预期响应格式"
                break
            last_err = f"{base}: HTTP {r.status_code} {r.text[:160]}"
            if r.status_code in (418, 429):
                time.sleep(2.0 * (attempt + 1))
                continue
            if r.status_code == 400:
                raise RuntimeError(f"币安拒绝请求（请检查品种代码 {symbol} 与周期 {interval}）：{last_err}")
            break
    raise RuntimeError(f"拉取币安 K 线失败：{last_err}")


def decode_closed_klines(raw_rows: list, *, now_ms: int | None = None) -> pd.DataFrame:
    """将币安原始 K 线数组转为已收盘 DataFrame（UTC 秒，升序去重）。"""
    cutoff = int(time.time() * 1000) if now_ms is None else int(now_ms)
    parsed = []
    for k in raw_rows:
        close_ms = int(k[6])
        if close_ms >= cutoff:
            continue
        parsed.append({
            "time": int(k[0]) // 1000,
            "open": float(k[1]),
            "high": float(k[2]),
            "low": float(k[3]),
            "close": float(k[4]),
            "tick_volume": float(k[5]),
            "quote_volume": float(k[7]),
            "trade_count": int(k[8]),
            "taker_buy_volume": float(k[9]),
            "taker_buy_quote_volume": float(k[10]),
        })
    if not parsed:
        return pd.DataFrame(columns=KLINE_COLUMNS)
    df = pd.DataFrame(parsed, columns=KLINE_COLUMNS)
    return df.sort_values("time").drop_duplicates("time").reset_index(drop=True)


def _render_bar(pct: float, width: int = 24) -> str:
    clamped = max(0.0, min(1.0, pct))
    filled = int(round(clamped * width))
    return "█" * filled + "░" * (width - filled)


def fetch_klines_range(symbol: str, interval: str, *, start_ms: int, end_ms: int,
                       source: str = "binance_spot", pause_s: float = 0.08,
                       client: httpx.Client | None = None,
                       on_progress=None, show_progress: bool = False) -> pd.DataFrame:
    """分页拉取指定时间区间 [start_ms, end_ms] 内全部已收盘币安 K 线。"""
    if interval not in C.TF_SECONDS:
        raise ValueError(f"不支持的周期：{interval}（可选：{', '.join(C.TF_SECONDS)}）")
    step_ms = C.TF_SECONDS[interval] * 1000
    limit = 1000
    total_span = max(1, int(end_ms) - int(start_ms))
    own_client = client is None
    if own_client:
        client = httpx.Client(timeout=httpx.Timeout(12, connect=5), trust_env=(source == "binance"))
    all_raw: list = []
    cursor = int(start_ms)
    try:
        while cursor < end_ms:
            batch = _request_klines(
                client, source, symbol, interval,
                start_ms=cursor, end_ms=end_ms, limit=limit,
            )
            if not batch:
                break
            all_raw.extend(batch)
            last_open = int(batch[-1][0])
            nxt = last_open + step_ms
            pct = min(1.0, (nxt - int(start_ms)) / total_span)
            if on_progress:
                on_progress(pct, len(all_raw))
            if show_progress:
                sys.stderr.write(f"\r  拉取 {symbol.upper()} {interval} [{_render_bar(pct)}] {pct*100:5.1f}% ({len(all_raw)} 根)")
                sys.stderr.flush()
            if nxt <= cursor or len(batch) < limit:
                break
            cursor = nxt
            if pause_s > 0:
                time.sleep(pause_s)
        if show_progress:
            sys.stderr.write(f"\r  拉取 {symbol.upper()} {interval} [{_render_bar(1.0)}] 100.0% ({len(all_raw)} 根)\n")
            sys.stderr.flush()
    finally:
        if own_client:
            client.close()
    return decode_closed_klines(all_raw, now_ms=end_ms)


def fetch_pair(symbol: str, interval: str = "15m", *, days: int = 60,
               source: str = "binance_spot", out_dir: Path | None = None,
               extra_high_days: int = 10, pause_s: float = 0.08,
               client: httpx.Client | None = None,
               on_progress=None, show_progress: bool = False) -> tuple[Path, Path]:
    """同时拉取主周期与配对大周期并存为 Parquet。返回 (base_path, high_path)。"""
    if interval not in C.TF_PAIR:
        raise ValueError(f"不支持的主周期：{interval}（可选：{', '.join(C.TF_PAIR)}）")
    high_interval = C.TF_PAIR[interval]
    now_ms = int(time.time() * 1000)
    base_start = now_ms - int(days) * 86400 * 1000
    # 大周期多往前拉几天，保证回测第一根就有完整的 H1 上下文和 EMA20
    high_start = base_start - int(extra_high_days) * 86400 * 1000

    base_df = fetch_klines_range(
        symbol, interval, start_ms=base_start, end_ms=now_ms,
        source=source, pause_s=pause_s, client=client,
        on_progress=(lambda p, n: on_progress("base", p, n)) if on_progress else None,
        show_progress=show_progress,
    )
    high_df = fetch_klines_range(
        symbol, high_interval, start_ms=high_start, end_ms=now_ms,
        source=source, pause_s=pause_s, client=client,
        on_progress=(lambda p, n: on_progress("high", p, n)) if on_progress else None,
        show_progress=show_progress,
    )
    if base_df.empty:
        raise RuntimeError(f"未拉取到 {symbol} {interval} 的已收盘历史 K 线")
    if high_df.empty:
        raise RuntimeError(f"未拉取到 {symbol} {high_interval} 的已收盘历史 K 线")

    base_path = data_file_path(symbol, interval, source, out_dir)
    high_path = data_file_path(symbol, high_interval, source, out_dir)
    base_path.parent.mkdir(parents=True, exist_ok=True)
    base_df.to_parquet(base_path, index=False)
    high_df.to_parquet(high_path, index=False)
    return base_path, high_path


def load_bars_with_indicators(path: Path, interval: str) -> pd.DataFrame:
    """加载本地 Parquet 并计算无未来函数的 ATR / EMA20（大周期同时附带 close_time）。"""
    df = pd.read_parquet(path)
    df = df.sort_values("time").drop_duplicates("time").reset_index(drop=True)
    df["atr"] = D._atr(df, C.ATR_PERIOD)
    df["ema20"] = D._ema(df["close"], 20)
    if interval in C.TF_SECONDS:
        df["close_time"] = df["time"] + C.TF_SECONDS[interval]
    return df


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="拉取币安公开历史 K 线到本地 data/ 目录")
    parser.add_argument("--symbol", default="BTCUSDT", help="交易对，默认 BTCUSDT")
    parser.add_argument("--interval", default="15m", choices=list(C.TF_PAIR.keys()),
                        help="主周期，默认 15m（大周期自动配对）")
    parser.add_argument("--days", type=int, default=60, help="回溯天数，默认 60")
    parser.add_argument("--source", default="binance_spot", choices=["binance_spot", "binance"],
                        help="数据源：binance_spot（现货，默认）或 binance（U 本位永续）")
    parser.add_argument("--out-dir", type=Path, default=C.DATA_DIR, help="输出目录，默认 data/")
    args = parser.parse_args(argv)

    high_iv = C.TF_PAIR[args.interval]
    print(f"正在拉取 {args.source} {args.symbol.upper()}（主周期 {args.interval} + 大周期 {high_iv}，近 {args.days} 天）...")
    base_path, high_path = fetch_pair(
        args.symbol, args.interval, days=args.days, source=args.source, out_dir=args.out_dir,
        show_progress=True,
    )
    bdf = pd.read_parquet(base_path)
    hdf = pd.read_parquet(high_path)
    print(f"[OK] 主周期: {base_path} ({len(bdf)} 根)")
    print(f"[OK] 大周期: {high_path} ({len(hdf)} 根)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
