"""Wave 2 Track B tests: v0.4.0 release hardening for offline spot/heat/checkpoint paths.

Covers with zero live network access:
1. web/live_checkpoint.py: snapshot round-trip, atomic writes, corrupt/truncated/version-mismatched
   checkpoint recovery, and missing-file handling.
2. web/binance_spot.py: REST kline/price decoding, endpoint override/fallback, HTTP errors and rate limits.
3. web/heat.py: cache persistence/compaction, depth/kline loop guards, ingestion, pruning,
   volume-profile helpers, wall/VP AI text and thread-safe access basics.
"""
from __future__ import annotations

import gzip
import json
import statistics
import threading
from copy import deepcopy
from unittest.mock import Mock

import httpx
import numpy as np
import pandas as pd
import pytest

from sim import config as C
from sim.engine import BarDecision, ZonePlan
from web import binance_spot as SPOT
from web import heat as H
from web import live, live_checkpoint as CK
from web.binance_feed import FeedError


# ---------------------------------------------------------------------------
# 1. web/binance_spot.py — strictly mocked HTTP transport
# ---------------------------------------------------------------------------

class _FakeResponse:
    def __init__(self, status_code: int, payload=None, *, bad_json: bool = False):
        self.status_code = status_code
        self._payload = payload
        self._bad_json = bad_json
        self.text = ""

    def json(self):
        if self._bad_json:
            raise ValueError("not json")
        return self._payload


class _FakeClient:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls: list[tuple[str, dict]] = []

    def get(self, url, params=None):
        self.calls.append((url, dict(params or {})))
        if not self.outcomes:
            raise AssertionError(f"unexpected HTTP call to {url}")
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def test_spot_get_retry_json_error_active_base_and_price(monkeypatch):
    monkeypatch.delenv("BINANCE_API_BASE", raising=False)
    monkeypatch.setattr(SPOT, "_active_base", None)
    client = _FakeClient([
        httpx.ConnectError("unreachable"),
        _FakeResponse(200, bad_json=True),
        _FakeResponse(200, {"price": "101.25"}),
        _FakeResponse(200, {"price": "99.5"}),
    ])
    monkeypatch.setattr(SPOT, "_client", client)

    assert SPOT.price("BTCUSDT") == 101.25
    assert SPOT._active_base == SPOT._DEFAULT_BASES[2]
    assert [url for url, _ in client.calls[:3]] == [
        base + "/api/v3/ticker/price" for base in SPOT._DEFAULT_BASES[:3]
    ]
    assert client.calls[0][1] == {"symbol": "BTCUSDT"}

    # The healthy endpoint is tried first on the next request.
    assert SPOT.price("ETHUSDT") == 99.5
    assert client.calls[-1][0] == SPOT._DEFAULT_BASES[2] + "/api/v3/ticker/price"
    assert client.calls[-1][1] == {"symbol": "ETHUSDT"}


def test_spot_get_override_and_fatal_http_errors(monkeypatch):
    monkeypatch.setenv("BINANCE_API_BASE", "https://custom.example/")
    monkeypatch.setattr(SPOT, "_active_base", None)
    client = _FakeClient([
        _FakeResponse(200, []),
        _FakeResponse(418),
        _FakeResponse(429),
        _FakeResponse(400),
    ])
    monkeypatch.setattr(SPOT, "_client", client)

    assert SPOT._get("/api/v3/klines", {"symbol": "BTCUSDT"}) == []
    assert client.calls[0][0] == "https://custom.example/api/v3/klines"
    for status in (418, 429):
        with pytest.raises(FeedError, match="限流"):
            SPOT._get("/api/v3/klines", {"symbol": "BTCUSDT"})
    with pytest.raises(FeedError, match="拒绝"):
        SPOT._get("/api/v3/klines", {"symbol": "BTCUSDT"})


def test_spot_get_exhausts_endpoints_with_http_and_transport_errors(monkeypatch):
    monkeypatch.delenv("BINANCE_API_BASE", raising=False)
    monkeypatch.setattr(SPOT, "_active_base", None)
    client = _FakeClient([
        _FakeResponse(500), _FakeResponse(500), _FakeResponse(500), _FakeResponse(502),
    ])
    monkeypatch.setattr(SPOT, "_client", client)
    with pytest.raises(FeedError, match="HTTP 502"):
        SPOT._get("/api/v3/klines", {})

    client.outcomes.extend([httpx.ConnectError("x") for _ in SPOT._DEFAULT_BASES])
    with pytest.raises(FeedError, match="ConnectError"):
        SPOT._get("/api/v3/klines", {})


def _raw_spot_kline(open_ms: int, close_time_ms: int = 1, close: str = "101.5") -> list:
    return [
        open_ms, "100", "102", "99", close, "10", close_time_ms,
        "1000", 7, "6", "600", "0",
    ]


def test_spot_klines_decoding_limit_cap_and_symbol_presets(monkeypatch):
    monkeypatch.delenv("BINANCE_API_BASE", raising=False)
    monkeypatch.setattr(SPOT, "_active_base", None)
    raw = [_raw_spot_kline(1_000_000), _raw_spot_kline(1_060_000, close="102.5")]
    client = _FakeClient([_FakeResponse(200, raw), _FakeResponse(200, raw[:1])])
    monkeypatch.setattr(SPOT, "_client", client)

    df, forming = SPOT.klines("BTCUSDT", "1m", 1500)
    assert forming is None
    assert len(df) == 2
    assert df.iloc[-1]["close"] == 102.5
    assert df.iloc[-1]["taker_buy_quote_volume"] == 600
    assert client.calls[0][1] == {"symbol": "BTCUSDT", "interval": "1m", "limit": SPOT.KLINE_LIMIT}

    small, _ = SPOT.klines("ETHUSDT", "15m", 5)
    assert len(small) == 1
    assert client.calls[1][1] == {"symbol": "ETHUSDT", "interval": "15m", "limit": 6}

    # Explicit spot preset reference list + symbol normalization helper (read-only mapping).
    from microstructure.symbols import SPOT_PRESETS, resolve
    assert SPOT.PRESETS == list(SPOT_PRESETS)
    assert resolve(" btcusdt ")["symbol"] == "BTCUSDT"
    assert resolve("XAUTUSDT")["options"] is None


# ---------------------------------------------------------------------------
# 2. web/live_checkpoint.py — save/restore, atomic write, corrupt files
# ---------------------------------------------------------------------------

@pytest.fixture
def live_boot(tmp_path, monkeypatch):
    monkeypatch.setattr(live, "LIVE_EP_DIR", tmp_path / "episodes")
    monkeypatch.setattr(live, "LIVE_CARDS_DIR", tmp_path / "live_cards")
    monkeypatch.setattr(C, "CARDS_DIR", tmp_path / "cards")
    monkeypatch.setattr(live.D, "h1_closed_before", lambda *args, **kwargs: pd.DataFrame())
    rows = []
    for i in range(C.WARMUP_BARS + 5):
        rows.append(dict(time=i * 900, open=98.0, high=99.0, low=97.0,
                         close=98.0, tick_volume=10.0))

    def klines(*args, **kwargs):
        return pd.DataFrame(rows[-600:]), None

    monkeypatch.setattr(live.SPOT, "klines", klines)
    monkeypatch.setattr(live.AIDecider, "plan", Mock(return_value=ZonePlan("震荡区间", 100, 90)))
    monkeypatch.setattr(live.AIDecider, "decide", Mock(return_value=BarDecision(
        "place_stop", "buy", 100, 95, 105, 110)))

    def boot():
        e = live.LiveEngine("BTCUSDT", source="binance_spot",
                            settings_path=tmp_path / "settings.json", heat_cache=None)
        e._heat_feeds.clear()
        e._bootstrap()
        return e

    def blank():
        e = live.LiveEngine("BTCUSDT", source="binance_spot", settings_path=None, heat_cache=None)
        e._heat_feeds.clear()
        return e

    return boot, blank, tmp_path


def _checkpoint_engine(boot):
    e = boot()
    e._worker_step()
    e._decision_requested = True
    e._worker_step()
    return e


def test_checkpoint_roundtrip_and_atomic_write(live_boot):
    boot, blank, tmp = live_boot
    e = _checkpoint_engine(boot)
    data = CK.snapshot(e)
    assert data["version"] == 1
    assert data["market"] == ["binance_spot", "BTCUSDT", "15m"]
    assert data["cursor"] == int(e.m15.time.iloc[-1])
    assert data["runner"]["episode_id"] == e.runner.episode_id
    assert data["ep"] is not None

    gz = tmp / "manual.json.gz"
    CK.write(gz, data)
    assert gz.exists()
    assert not (tmp / "manual.json.gz.tmp").exists()
    with gzip.open(gz, "rt", encoding="utf-8") as fh:
        assert json.load(fh)["version"] == 1

    plain = tmp / "manual.json"
    CK.write(plain, data)
    assert json.loads(plain.read_text(encoding="utf-8"))["version"] == 1

    # numpy scalars are serialized through the default .item() adapter
    npy = tmp / "numpy.json"
    CK.write(npy, {"n": np.int64(7)})
    assert json.loads(npy.read_text(encoding="utf-8"))["n"] == 7

    # Atomicity: a failed serialization leaves the previous file untouched and no temp file.
    before = gz.read_bytes()
    with pytest.raises(AttributeError):
        CK.write(gz, {"bad": object()})
    assert gz.read_bytes() == before
    assert not (tmp / "manual.json.gz.tmp").exists()

    e2 = blank()
    merged = CK.restore(e2, gz, e.m15.copy())
    assert len(merged) == len(e.m15)
    assert e2.runner.episode_id == e.runner.episode_id
    assert e2.runner.state.pending.entry == 100
    assert e2.ai.around_time == e.ai.around_time
    assert list(e2.queue) == []
    assert e2._offline_end == len(merged) - 1


def test_checkpoint_rejects_corrupt_missing_and_incompatible_archives(live_boot):
    boot, blank, tmp = live_boot
    e = _checkpoint_engine(boot)
    data = CK.snapshot(e)
    good = tmp / "good.json.gz"
    CK.write(good, data)
    cursor = data["cursor"]
    tf = e.tf_sec

    missing = tmp / "missing.json.gz"
    with pytest.raises(FileNotFoundError):
        CK.restore(blank(), missing, e.m15)
    assert not missing.exists()

    corrupt = tmp / "corrupt.json.gz"
    corrupt.write_bytes(b"not a gzip stream")
    with pytest.raises((OSError, gzip.BadGzipFile)):
        CK.restore(blank(), corrupt, e.m15)
    assert corrupt.read_bytes() == b"not a gzip stream"

    truncated = tmp / "truncated.json.gz"
    truncated_bytes = gzip.compress(b'{"version": 1, "market":')
    truncated.write_bytes(truncated_bytes)
    with pytest.raises(ValueError):
        CK.restore(blank(), truncated, e.m15)
    assert truncated.read_bytes() == truncated_bytes

    bad_version = deepcopy(data)
    bad_version["version"] = 2
    version_path = tmp / "version.json.gz"
    CK.write(version_path, bad_version)
    version_before = version_path.read_bytes()
    with pytest.raises(ValueError, match="不匹配"):
        CK.restore(blank(), version_path, e.m15)
    assert version_path.read_bytes() == version_before

    bad_market = deepcopy(data)
    bad_market["market"] = ["binance", "ETHUSDT", "1h"]
    market_path = tmp / "market.json.gz"
    CK.write(market_path, bad_market)
    with pytest.raises(ValueError, match="不匹配"):
        CK.restore(blank(), market_path, e.m15)

    # Duplicate / out-of-order fresh bars are rejected.
    duplicate = pd.concat([e.m15, e.m15.iloc[[-1]]], ignore_index=True)
    with pytest.raises(ValueError, match="重复或乱序"):
        CK.restore(blank(), good, duplicate)
    reversed_frame = e.m15.iloc[::-1].reset_index(drop=True)
    with pytest.raises(ValueError, match="重复或乱序"):
        CK.restore(blank(), good, reversed_frame)

    # A downtime gap that cannot be bridged from the fresh feed is rejected.
    gap = pd.DataFrame({"time": [cursor - tf, cursor + tf]})
    with pytest.raises(ValueError, match="未覆盖上次收盘"):
        CK.restore(blank(), good, gap)

    # Episode id mismatch between runner state and serialized episode.
    mismatch = deepcopy(data)
    mismatch["ep"]["episode_id"] = "live_999999"
    mismatch_path = tmp / "mismatch.json.gz"
    CK.write(mismatch_path, mismatch)
    with pytest.raises(ValueError, match="编号不一致"):
        CK.restore(blank(), mismatch_path, e.m15)


# ---------------------------------------------------------------------------
# 3. web/heat.py — persistence, loops, ingestion, profiles & AI text
# ---------------------------------------------------------------------------

class _FrozenTime:
    def __init__(self, ts: float):
        self.ts = ts

    def time(self) -> float:
        return self.ts


class _StopAfter:
    """Stop event whose wait() returns False until a fixed number of waits."""

    def __init__(self, waits: int):
        self.waits = waits
        self.count = 0
        self._set = False

    def is_set(self) -> bool:
        return self._set

    def wait(self, timeout=None) -> bool:
        self.count += 1
        if self.count >= self.waits:
            self._set = True
        return self._set


class _SeqStop:
    """Scripted is_set() sequence for deterministic loop early-return branches."""

    def __init__(self, sequence):
        self._sequence = list(sequence)
        self._i = 0
        self._last = False

    def is_set(self) -> bool:
        if self._i < len(self._sequence):
            self._last = bool(self._sequence[self._i])
            self._i += 1
        return self._last

    def wait(self, timeout=None) -> bool:
        return self._last


class _KlineFeed:
    def __init__(self, pages):
        self.pages = list(pages)
        self.calls: list[tuple[str, dict]] = []

    def _get(self, path, params):
        self.calls.append((path, dict(params)))
        if not self.pages:
            raise AssertionError("unexpected kline call")
        return self.pages.pop(0)


def _kline_row(sec: int, high=102.0, low=98.0, close=100.0, volume=5.0) -> list:
    return [int(sec) * 1000, "0", str(high), str(low), str(close), str(volume)]


def _wall_row(bid_wall=10, ask_wall=10, base=10, count=1):
    row = {}
    for i in (96, 97, 98):
        row[i] = [float(base * count), 0.0, count]
    row[99] = [float(bid_wall * count), 0.0, count]
    row[101] = [0.0, float(base * count), count]
    row[102] = [0.0, float(ask_wall * count), count]
    for i in (103, 104):
        row[i] = [0.0, float(base * count), count]
    return row


def test_heat_small_helpers():
    assert H._dec(2.0) == 0
    assert H._dec(0.5) == 1
    assert H._dec(0.02) == 2
    assert H._dec(1e-12) == 8
    assert H._r3(12345.0) == 12300.0
    assert H._r3(0.12345) == 0.123
    assert H._rng(2, 0.5, 2) == "1.00-1.50"


def test_heat_set_symbol_cache_load_and_failures(tmp_path, monkeypatch):
    now = 1_800_000_000.0
    monkeypatch.setattr(H, "time", _FrozenTime(now))
    cache = tmp_path / "heat.jsonl"
    recent1 = int(now // 60) * 60 - 60
    recent2 = recent1 - 60
    old = int(now // 60) * 60 - 50 * 3600
    lines = [
        "not json\n",
        json.dumps({"s": "BTCUSDT", "b": 0.02, "m": old, "c": [[1, 1, 0, 1]]}) + "\n",
        json.dumps({"s": "ETHUSDT", "b": 0.02, "m": recent1, "c": [[1, 1, 0, 1]]}) + "\n",
        json.dumps({"s": "BTCUSDT", "b": 0.02, "m": recent1,
                    "c": [[10, 5.0, 2.0, 3], [11, 1.0, 4.0, 2]]}) + "\n",
        json.dumps({"s": "BTCUSDT", "b": 0.02, "m": recent1, "c": [[99, 1, 1, 1]]}) + "\n",
        json.dumps({"s": "BTCUSDT", "b": 0.05, "m": recent2, "c": [[10, 1, 1, 1]]}) + "\n",
        json.dumps({"s": "BTCUSDT", "b": 0.02, "m": recent2, "c": [[12, 3.0, 1.0, 4]]}) + "\n",
    ]
    cache.write_text("".join(lines), encoding="utf-8")
    hf = H.HeatFeed(cache)
    hf.set_symbol("BTCUSDT", 100.0)  # nice_bin(100) == 0.02
    assert hf.bin == 0.02
    assert hf.minutes[recent1][10] == [5.0, 2.0, 3]
    assert 99 not in hf.minutes[recent1]
    assert hf.minutes[recent2] == {12: [3.0, 1.0, 4]}
    assert hf._persisted == {recent1, recent2}

    # Cache open failure is contained in set_symbol and recorded on the feed.
    cache_dir = tmp_path / "cache_dir"
    cache_dir.mkdir()
    broken = H.HeatFeed(cache_dir)
    broken.set_symbol("BTCUSDT", 0)
    assert broken.bin == 1.0
    assert "读取存盘的挂单数据失败" in broken.error

    # A saved bin far away from the current price's bin is ignored.
    ratio = tmp_path / "ratio.jsonl"
    ratio.write_text(json.dumps({"s": "BTCUSDT", "b": 10.0, "m": recent1,
                                 "c": [[1, 1, 1, 1]]}) + "\n", encoding="utf-8")
    hf_ratio = H.HeatFeed(ratio)
    hf_ratio.set_symbol("BTCUSDT", 100.0)
    assert hf_ratio.bin == 0.02 and not hf_ratio.minutes

    # No matching records -> clean return.
    other = tmp_path / "other.jsonl"
    other.write_text(json.dumps({"s": "ETHUSDT", "b": 0.02, "m": recent1,
                                 "c": [[1, 1, 1, 1]]}) + "\n", encoding="utf-8")
    hf_other = H.HeatFeed(other)
    hf_other.set_symbol("BTCUSDT", 100.0)
    assert not hf_other.minutes


def test_heat_persist_new_and_compact_cache(tmp_path, monkeypatch):
    now = 1_800_000_000.0
    monkeypatch.setattr(H, "time", _FrozenTime(now))
    cache = tmp_path / "persist.jsonl"
    hf = H.HeatFeed(cache)
    hf.symbol = "BTCUSDT"
    hf.bin = 0.5
    hf.gen = 3
    cur = int(now // 60) * 60
    past1, past2 = cur - 60, cur - 120
    hf.minutes = {
        past1: {1: [1.23456, 2.34567, 3]},
        past2: {2: [0.5, 0.25, 1]},
        cur: {3: [9.0, 9.0, 1]},
    }
    hf._persisted = {past2}
    hf._persist_new()
    lines = cache.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    rec = json.loads(lines[0])
    assert rec == {"s": "BTCUSDT", "b": 0.5, "m": past1, "c": [[1, 1.235, 2.346, 3]]}
    assert hf._persisted == {past1, past2}
    hf._persist_new()
    assert len(cache.read_text(encoding="utf-8").splitlines()) == 1

    no_symbol = H.HeatFeed(tmp_path / "nosym.jsonl")
    no_symbol.minutes = {past1: {1: [1.0, 1.0, 1]}}
    no_symbol._persist_new()
    assert not no_symbol.cache_path.exists()
    H.HeatFeed(None)._persist_new()

    old_m = int((now - 50 * 3600) // 60) * 60
    recent_m = int((now - 60) // 60) * 60
    compact = tmp_path / "compact.jsonl"
    compact.write_text(
        "corrupt\n"
        + json.dumps({"s": "X", "b": 1, "m": old_m, "c": []}) + "\n"
        + json.dumps({"s": "X", "b": 1, "m": recent_m, "c": []}) + "\n",
        encoding="utf-8",
    )
    hf_compact = H.HeatFeed(compact)
    hf_compact._compact_cache()
    remain = compact.read_text(encoding="utf-8").splitlines()
    assert len(remain) == 1 and json.loads(remain[0])["m"] == recent_m
    assert not (tmp_path / "compact.tmp").exists()
    H.HeatFeed(None)._compact_cache()
    H.HeatFeed(tmp_path / "missing.jsonl")._compact_cache()


def test_heat_depth_loop_guards_and_periodic_maintenance(monkeypatch):
    # Initial compaction exception is swallowed; pre-set stop exits immediately.
    hf = H.HeatFeed(None, feed=Mock())
    monkeypatch.setattr(hf, "_compact_cache", Mock(side_effect=RuntimeError("disk")))
    already_stopped = threading.Event()
    already_stopped.set()
    hf._depth_loop(already_stopped)

    hf = H.HeatFeed(None, feed=Mock())
    monkeypatch.setattr(hf, "_compact_cache", Mock())
    hf._depth_loop(_SeqStop([False, True]))  # stop observed inside the lock

    # Stop observed immediately after _get.
    hf = H.HeatFeed(None, feed=Mock(API_PREFIX="/fapi/v1", DEPTH_LIMIT=100,
                                    _get=Mock(return_value={})))
    hf.symbol, hf.gen = "BTCUSDT", 1
    monkeypatch.setattr(hf, "_compact_cache", Mock())
    hf._depth_loop(_SeqStop([False, False, True]))

    # Stop observed after ingest.
    hf = H.HeatFeed(None, feed=Mock(API_PREFIX="/fapi/v1", DEPTH_LIMIT=100,
                                    _get=Mock(return_value={})))
    hf.symbol, hf.gen = "BTCUSDT", 1
    monkeypatch.setattr(hf, "_compact_cache", Mock())
    monkeypatch.setattr(hf, "_ingest_depth", Mock())
    hf._depth_loop(_SeqStop([False, False, False, True]))

    # Successful loop through n=2160 covers prune/persist and periodic compaction.
    depth = {"bids": [["98.5", "1"]], "asks": [["102.5", "2"]]}
    from types import SimpleNamespace
    depth_feed = SimpleNamespace(API_PREFIX="/fapi/v1", DEPTH_LIMIT=100,
                                 _get=lambda path, params: depth)
    hf = H.HeatFeed(None, feed=depth_feed)
    hf.symbol, hf.gen = "BTCUSDT", 1
    stop = _StopAfter(2160)
    hf._depth_loop(stop)
    assert stop.count == 2160
    assert hf.last_depth is not None and not hf.error

    # Network error is recorded in hf.error and swallowed.
    err_feed = SimpleNamespace(API_PREFIX="/fapi/v1", DEPTH_LIMIT=100,
                               _get=Mock(side_effect=RuntimeError("api down")))
    hf = H.HeatFeed(None, feed=err_feed)
    hf.symbol, hf.gen = "BTCUSDT", 1
    hf._depth_loop(_StopAfter(1))
    assert hf.error == "挂单数据取不到：api down"


def test_heat_kline_loop_guards_and_backfill_refresh_branches(monkeypatch):
    hf = H.HeatFeed(None, feed=Mock())
    hf._kline_loop(_SeqStop([False, True]))  # stop observed inside lock

    hf = H.HeatFeed(None, feed=Mock())
    hf.symbol, hf.gen, hf._need_backfill = "BTCUSDT", 1, True
    backfill = Mock(side_effect=lambda sym, gen: setattr(hf, "_need_backfill", False))
    refresh = Mock()
    monkeypatch.setattr(hf, "_backfill", backfill)
    monkeypatch.setattr(hf, "_refresh_k1", refresh)
    stop = _StopAfter(2)
    hf._kline_loop(stop)
    assert stop.count == 2
    backfill.assert_called_once_with("BTCUSDT", 1)
    refresh.assert_called_once_with("BTCUSDT", 1)

    hf = H.HeatFeed(None, feed=Mock())
    hf.symbol, hf.gen, hf._need_backfill = "BTCUSDT", 1, True
    monkeypatch.setattr(hf, "_backfill", Mock(side_effect=RuntimeError("kline down")))
    hf._kline_loop(_StopAfter(1))
    assert hf.error == "成交量数据取不到：kline down"

    # Real _backfill: pagination, future-bar skip, short final page, empty page.
    now = 1_800_000_000.0
    monkeypatch.setattr(H, "time", _FrozenTime(now))
    feed = _KlineFeed([
        [_kline_row(now - 180), _kline_row(now)],  # future bar skipped
        [_kline_row(now - 240)],
    ])
    hf = H.HeatFeed(None, feed=feed)
    hf.kline_limit = 2
    hf.symbol, hf.gen, hf._need_backfill = "BTCUSDT", 1, True
    hf._backfill("BTCUSDT", 1)
    assert int(now - 180) in hf.k1 and int(now - 240) in hf.k1
    assert int(now) not in hf.k1
    assert hf.k1[int(now - 180)] == (102.0, 98.0, 5.0, 100.0)
    assert "endTime" not in feed.calls[0][1]
    assert feed.calls[1][1]["endTime"] == int((now - 180) * 1000) - 1
    assert hf._need_backfill is False

    empty_feed = _KlineFeed([[]])
    hf_empty = H.HeatFeed(None, feed=empty_feed)
    hf_empty.gen, hf_empty._need_backfill = 1, True
    hf_empty._backfill("BTCUSDT", 1)
    assert not hf_empty.k1 and hf_empty._need_backfill is False

    # Gen mismatch at loop entry.
    hf_stale = H.HeatFeed(None, feed=_KlineFeed([]))
    hf_stale.gen, hf_stale._need_backfill = 2, True
    hf_stale._backfill("BTCUSDT", 1)
    assert not hf_stale.k1 and hf_stale._need_backfill is True

    # Gen mismatch right after _get.
    class _GenBumpOnGet:
        def __init__(self, target):
            self.target = target

        def _get(self, path, params):
            self.target.gen += 1
            return [_kline_row(now - 60)]

    hf_mid = H.HeatFeed(None)
    hf_mid.gen, hf_mid._need_backfill = 1, True
    hf_mid.feed = _GenBumpOnGet(hf_mid)
    hf_mid._backfill("BTCUSDT", 1)
    assert not hf_mid.k1 and hf_mid._need_backfill is True

    # Gen mismatch after raw iteration (before committing k1).
    class _GenBumpRows(list):
        def __init__(self, rows, target):
            super().__init__(rows)
            self.target = target

        def __iter__(self):
            self.target.gen += 1
            return super().__iter__()

    class _GenBumpOnIterFeed:
        def __init__(self, target):
            self.target = target

        def _get(self, path, params):
            return _GenBumpRows([_kline_row(now - 60)], self.target)

    hf_iter = H.HeatFeed(None)
    hf_iter.kline_limit = 2
    hf_iter.gen, hf_iter._need_backfill = 1, True
    hf_iter.feed = _GenBumpOnIterFeed(hf_iter)
    hf_iter._backfill("BTCUSDT", 1)
    assert not hf_iter.k1 and hf_iter._need_backfill is True


def test_heat_refresh_k1_and_prune(monkeypatch):
    now = 1_800_000_000.0
    monkeypatch.setattr(H, "time", _FrozenTime(now))

    hf_stale = H.HeatFeed(None)
    hf_stale.gen = 2
    hf_stale._refresh_k1("BTCUSDT", 1)
    assert hf_stale.k1 == {}

    hf = H.HeatFeed(None, feed=_KlineFeed([[_kline_row(now - 60), _kline_row(now)]]))
    hf.gen = 1
    old_t = int(now - H.VP_HOURS * 3600 - 500)
    recent_t = int(now - 120)
    hf.k1 = {old_t: (1.0, 1.0, 1.0, 1.0), recent_t: (1.0, 1.0, 1.0, 1.0)}
    hf._refresh_k1("BTCUSDT", 1)
    assert recent_t in hf.k1 and int(now - 60) in hf.k1
    assert int(now) not in hf.k1  # forming bar skipped
    assert old_t not in hf.k1
    assert hf.feed.calls[0][1]["limit"] == 5

    class _BumpFeed:
        def __init__(self, target):
            self.target = target

        def _get(self, path, params):
            self.target.gen += 1
            return [_kline_row(now - 60)]

    hf_bump = H.HeatFeed(None)
    hf_bump.gen = 1
    hf_bump.feed = _BumpFeed(hf_bump)
    hf_bump._refresh_k1("BTCUSDT", 1)
    assert hf_bump.k1 == {}

    hf_empty = H.HeatFeed(None, feed=_KlineFeed([[]]))
    hf_empty.gen = 1
    hf_empty._refresh_k1("BTCUSDT", 1)
    assert hf_empty.k1 == {}

    hf_prune = H.HeatFeed(None)
    old_m = int(now - (H.HEAT_KEEP_H * 3600 + 60))
    recent_m = int(now - 60)
    hf_prune.minutes = {old_m: {1: [1.0, 1.0, 1]}, recent_m: {2: [2.0, 2.0, 1]}}
    hf_prune._prune()
    assert old_m not in hf_prune.minutes and recent_m in hf_prune.minutes


def test_heat_ingest_depth_and_columns(monkeypatch):
    now = 1_800_000_000.0
    monkeypatch.setattr(H, "time", _FrozenTime(now))
    hf = H.HeatFeed(None)
    hf.symbol, hf.bin, hf.gen = "BTCUSDT", 1.0, 1

    hf._ingest_depth({"bids": [], "asks": [["101", "1"]]}, now, 1)
    assert not hf.minutes and hf.last_depth is None

    hf._ingest_depth({"bids": [["100", "1"]], "asks": [["102", "1"]]}, now, 0)
    assert not hf.minutes

    hf._ingest_depth({
        "bids": [["100.9", "1"], ["100.1", "1"]],
        "asks": [["100.2", "1"], ["100.8", "1"]],
    }, now, 1)
    assert not hf.minutes  # last < first

    class _AskList(list):
        def __iter__(self_inner):
            hf.gen += 1
            return super().__iter__()

    hf.gen = 1
    hf._ingest_depth({"bids": [["100", "1"]], "asks": _AskList([["102", "1"]])}, now, 1)
    assert not hf.minutes

    # Gen changes after the first lock check but before cells are committed.
    class _GenFlipBin:
        def __init__(self, target):
            self.target = target
            self.done = False

        def __rtruediv__(self, other):
            if not self.done:
                self.done = True
                self.target.gen += 1
            return float(other)

    hf_late = H.HeatFeed(None)
    hf_late.symbol, hf_late.gen = "BTCUSDT", 9
    hf_late.bin = _GenFlipBin(hf_late)
    hf_late._ingest_depth({"bids": [["100", "1"]], "asks": [["102", "1"]]}, now, 9)
    assert hf_late.gen == 10 and not hf_late.minutes

    hf.gen = 5
    depth = {"bids": [["101", "2"], ["100", "3"]], "asks": [["102", "4"], ["103", "5"]]}
    hf._ingest_depth(depth, now, 5)
    minute = int(now // 60) * 60
    assert hf.minutes[minute] == {101: [2.0, 0.0, 1], 102: [0.0, 4.0, 1]}
    assert hf.last_depth == {"t": int(now), "lo": 100.0, "hi": 103.0}
    hf._ingest_depth(depth, now + 10, 5)
    assert hf.minutes[minute][101] == [4.0, 0.0, 2]
    assert hf.minutes[minute][102] == [0.0, 8.0, 2]

    base = 1_800_000_000
    hf.minutes = {
        base - 240: {1: [10.0, 0.0, 1]},
        base - 120: {1: [10.0, 0.0, 1]},
        base: {1: [10.0, 4.0, 2], 2: [0.0, 2.0, 0], 3: [0.0, 0.0, 1]},
        base + 60: {1: [2.0, 0.0, 1], 4: [0.0, 6.0, 1]},
        base + 300: {5: [1.0, 0.0, 2]},
    }
    cols = hf._columns(300, since=base - 180)
    assert [c["t"] for c in cols] == [base, base + 300]
    first_cells = cols[0]["c"]
    assert [c[0] for c in first_cells] == [1, 4]
    assert first_cells[0][1] == pytest.approx(5.33)
    assert first_cells[1][1] == pytest.approx(-6.0)
    assert cols[1]["c"] == [[5, 0.5]]


def test_heat_profile_cache_payload_and_avg_rows(monkeypatch):
    now = 1_800_000_000.0
    monkeypatch.setattr(H, "time", _FrozenTime(now))
    hf = H.HeatFeed(None)
    hf.symbol, hf.gen, hf.bin = "BTCUSDT", 1, 1.0
    hf.k1 = {
        int(now - 120): (102.0, 98.0, 10.0, 100.0),
        int(now - 60): (103.0, 99.0, 20.0, 101.0),
    }
    first = hf.profile()
    assert first is not None and first["bin"] == 1.0
    assert hf.profile() is first  # within 5s cache hit

    monkeypatch.setattr(H, "time", _FrozenTime(now + 6))
    second = hf.profile()
    assert second is not first
    hf.gen = 2
    monkeypatch.setattr(H, "time", _FrozenTime(now + 6.1))
    third = hf.profile()
    assert third is not second

    monkeypatch.setattr(H, "time", _FrozenTime(now))
    hf._vp_cache.clear()
    payload = hf.payload(900, int(now - 1800), 101.5)
    assert payload["key"].startswith("BTCUSDT:900:")
    assert payload["col_sec"] == 180
    assert payload["vp"] is not None
    assert all(not key.startswith("_") for key in payload["vp"])
    assert payload["price"] == 101.5 and payload["error"] == hf.error

    empty = H.HeatFeed(None)
    payload_empty = empty.payload(3600, 0, None)
    assert payload_empty["vp"] is None and payload_empty["col_sec"] == 720
    assert empty.profile() is None

    hf_recent = H.HeatFeed(None)
    hf_recent.minutes = {
        10: {1: [2.0, 4.0, 2]},
        20: {1: [4.0, 0.0, 2], 2: [0.0, 0.0, 0]},
    }
    recent = hf_recent._recent_minutes(15)
    assert set(recent) == {20} and recent[20][1] == (4.0, 0.0, 2)
    avg = hf_recent._avg_rows([
        {1: (2.0, 4.0, 2)},
        {1: (4.0, 0.0, 2)},
        {2: (0.0, 0.0, 0)},
    ])
    assert avg[1] == pytest.approx((1.5, 1.0))
    assert 2 not in avg


def test_heat_wall_text_short_no_wall_and_gap(monkeypatch):
    now = 1_800_000_000.0
    monkeypatch.setattr(H, "time", _FrozenTime(now))
    hf = H.HeatFeed(None)
    hf.bin = 1.0
    assert hf._wall_text(100.0, None) == ""

    hf.minutes = {int(now - 300): {1: [1.0, 1.0, 1]}}
    assert hf._wall_text(100.0, None) == ""  # fewer than 8 cells

    # No wall >= 2x median branch.
    hf.minutes = {int(now - 60 * k): _wall_row(10, 10) for k in range(6)}
    no_wall = hf._wall_text(100.0, None)
    assert "没有超过中位数2倍的价位" in no_wall

    # Persistence loop stops on a >2 minute gap.
    hf.minutes = {int(now): _wall_row(100, 100), int(now - 300): _wall_row(100, 100)}
    gap_txt = hf._wall_text(100.0, None)
    assert "买单" in gap_txt and "卖单" in gap_txt


def test_heat_wall_text_median_zero_guard(monkeypatch):
    now = 1_800_000_000.0
    monkeypatch.setattr(H, "time", _FrozenTime(now))
    hf = H.HeatFeed(None)
    hf.bin = 1.0
    hf.minutes = {int(now): _wall_row(10, 10)}
    monkeypatch.setattr(H.statistics, "median", lambda seq: 0.0)
    assert hf._wall_text(100.0, None) == ""


def test_heat_wall_text_walls_prev_snapshot_and_40_minute_persistence(monkeypatch):
    now = 1_800_000_000.0
    monkeypatch.setattr(H, "time", _FrozenTime(now))
    hf = H.HeatFeed(None)
    hf.bin = 1.0
    minutes = {}
    for k in range(6):
        minutes[int(now - 60 * k)] = _wall_row(100, 100)
    for k in range(6, 11):
        minutes[int(now - 60 * k)] = _wall_row(10, 10)
    hf.minutes = minutes
    hf.last_depth = {"t": int(now), "lo": 99.0, "hi": 101.0}
    txt = hf._wall_text(100.0, atr=5.0)
    assert "买单" in txt and "卖单" in txt
    assert "已连续约6分钟高于中位数2倍" in txt
    assert "较前5分钟" in txt
    assert "现价±1ATR内挂单量" in txt
    assert "前5分钟" in txt
    assert "快照只覆盖99-101" in txt

    hf_long = H.HeatFeed(None)
    hf_long.bin = 1.0
    hf_long.minutes = {int(now - 60 * k): _wall_row(100, 100) for k in range(40)}
    long_txt = hf_long._wall_text(100.0, None)
    assert "40分钟以上高于中位数2倍" in long_txt


def test_heat_vp_text_and_ai_text(monkeypatch):
    hf = H.HeatFeed(None)
    monkeypatch.setattr(hf, "profile", lambda hours=None: None)
    assert hf._vp_text(100.0, 2.0) == ""

    full = {
        "bin": 1.0, "poc": 100.5, "val": 98.0, "vah": 103.0, "hours": 72,
        "rows": [
            [95, 100.0], [96, 100.0], [97, 100.0], [98, 100.0],
            [99, 1.0], [100, 1.0],
            [101, 100.0], [102, 100.0], [103, 100.0],
            [104, 1.0], [105, 1.0],
        ],
        "_hvn": [(100, 12.5), (101, 9.0), (130, 5.0)],
    }
    short = {"bin": 1.0, "poc": 100.5, "val": 98.0, "vah": 103.0}

    def fake_profile(hours=None):
        return short if hours == 8 else full

    monkeypatch.setattr(hf, "profile", fake_profile)
    txt = hf._vp_text(100.0, 2.0)
    assert "成交量分布(近72小时" in txt
    assert "在价值区内" in txt
    assert "现价上方成交量占" in txt
    assert "高成交量价位" in txt
    assert "低成交量带" in txt
    assert "近8小时分布" in txt

    txt_above = hf._vp_text(110.0, None)
    assert "在价值区上方" in txt_above
    assert "低成交量带" not in txt_above

    monkeypatch.setattr(hf, "profile", lambda hours=None: (
        {"bin": 1.0, "poc": 99.5, "val": 99.0, "vah": 100.0, "hours": 72,
         "rows": [[99, 10.0]], "_hvn": []} if hours != 8 else None
    ))
    txt_below = hf._vp_text(98.0, None)
    assert "在价值区下方" in txt_below
    txt_inside = hf._vp_text(99.5, None)
    assert "在价值区内" in txt_inside
    assert "现价上方成交量占" not in txt_inside

    assert hf.ai_text(None, 2.0) == ""
    assert hf.ai_text(0, 2.0) == ""
    monkeypatch.setattr(hf, "_wall_text", lambda p, a: "wall")
    monkeypatch.setattr(hf, "_vp_text", lambda p, a: "vp")
    assert hf.ai_text(100.0, 2.0) == "wall\nvp"

    def _boom(*args):
        raise RuntimeError("boom")

    monkeypatch.setattr(hf, "_wall_text", _boom)
    assert hf.ai_text(100.0, 2.0) == "vp"
    monkeypatch.setattr(hf, "_wall_text", lambda p, a: "")
    monkeypatch.setattr(hf, "_vp_text", _boom)
    assert hf.ai_text(100.0, 2.0) == ""
