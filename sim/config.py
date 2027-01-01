"""全局配置。改默认规则就改这里。"""
import contextlib
import contextvars
import datetime as _dt
import json
import os
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load_dotenv(path: Path | None = None) -> None:
    """轻量读取项目根目录 .env（不覆盖已有环境变量）。"""
    env_path = path or (ROOT / ".env")
    if not env_path.is_file():
        return
    try:
        lines = env_path.read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeError):
        return
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        if not key or key in os.environ:
            continue
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        elif " #" in val:
            val = val.split(" #", 1)[0].rstrip()
        os.environ[key] = val


load_dotenv()


def _env_flag(name: str, default: bool = False) -> bool:
    val = os.environ.get(name, "").strip().lower()
    if not val:
        return default
    return val in ("1", "true", "yes", "on")


# 同时监控多个市场：可通过环境变量 MULTI_MARKET_ENABLED=1 开启。每路都可能产生模型费用。
MULTI_MARKET_ENABLED = _env_flag("MULTI_MARKET_ENABLED", False)

# 本地回测数据路径（跨平台默认在项目 data/ 目录，可通过环境变量覆盖）
DATA_DIR = Path(os.environ.get("TRADER_DATA_DIR", str(ROOT / "data")))
M15_PATH = Path(os.environ.get("TRADER_M15_PATH", str(DATA_DIR / "XAUUSD_M15.parquet")))
H1_PATH = Path(os.environ.get("TRADER_H1_PATH", str(DATA_DIR / "XAUUSD_H1.parquet")))
TICK_DIR = Path(os.environ.get("TRADER_TICK_DIR", str(DATA_DIR / "tickmonths")))
TICK_PRICE_SCALE = 100.0        # tick 里的 bid_p/ask_p 要除以这个数

# 产物路径
SEED_DIR = ROOT / "knowledge" / "seed"
SEED_EN_DIR = ROOT / "knowledge" / "seed_en"
CARDS_DIR = ROOT / "knowledge" / "cards"
EPISODES_DIR = ROOT / "episodes"
EPISODES_CSV = ROOT / "episodes.csv"
# 局存储后端："sqlite"（默认，JSON/CSV + WAL SQLite 双写）或 "files"（仅 JSON/CSV）
EPISODE_STORAGE = (os.getenv("EPISODE_STORAGE", "sqlite").strip().lower() or "sqlite")

# 提示词与种子知识库语言："zh"（中文，兼容默认）或 "en"（英文 Al Brooks 种子库）
def _norm_lang(val: str | None, default: str = "zh") -> str:
    s = (val or "").strip().lower()
    if s in ("en", "en-us", "en_us", "english"):
        return "en"
    if s in ("zh", "zh-cn", "zh_cn", "chinese"):
        return "zh"
    return default


PROMPT_LANG = _norm_lang(os.environ.get("PROMPT_LANG", "zh"), default="zh")
STRATEGY_PACK = os.environ.get("STRATEGY_PACK", "al-brooks-pa").strip().lower() or "al-brooks-pa"


def get_strategy_pack(pack_id: str | None = None) -> str:
    """返回当前生效的交易流派知识包 ID（默认 'al-brooks-pa'）。"""
    val = (pack_id if pack_id is not None else STRATEGY_PACK) or "al-brooks-pa"
    return str(val).strip().lower() or "al-brooks-pa"


def get_prompt_lang(lang: str | None = None) -> str:
    """返回当前生效的提示词语言（'en' 或 'zh'）。"""
    if lang is not None:
        return _norm_lang(lang, default=PROMPT_LANG)
    return _norm_lang(PROMPT_LANG, default="zh")


# 市场周期（五类，规范内部键）
CYCLES = ["极速上涨", "极速下跌", "上涨通道", "下跌通道", "震荡区间"]
CYCLE_EN = {
    "极速上涨": "Bull Spike",
    "极速下跌": "Bear Spike",
    "上涨通道": "Bull Channel",
    "下跌通道": "Bear Channel",
    "震荡区间": "Trading Range",
}
_CYCLE_ALIASES = {
    **{c.lower(): c for c in CYCLES},
    **{en.lower(): zh for zh, en in CYCLE_EN.items()},
    **{en.lower().replace(" ", "_"): zh for zh, en in CYCLE_EN.items()},
    **{en.lower().replace(" ", "-"): zh for zh, en in CYCLE_EN.items()},
    "bull_breakout": "极速上涨",
    "bear_breakout": "极速下跌",
    "spike_up": "极速上涨",
    "spike_down": "极速下跌",
    "range": "震荡区间",
}


def normalize_cycle(value: str | None) -> str | None:
    """将中英文周期名统一映射回规范内部键（CYCLES）；无法识别返回 None。"""
    if not isinstance(value, str):
        return None
    key = " ".join(value.strip().lower().split())
    return _CYCLE_ALIASES.get(key)


def cycle_label(cycle: str, lang: str | None = None) -> str:
    """按目标语言返回周期展示名称。"""
    canon = normalize_cycle(cycle) or cycle
    if get_prompt_lang(lang) == "en":
        return CYCLE_EN.get(canon, canon)
    return canon

# ---- 周期配置 ----
# 当前周期(主图,逐根决策) 与 大周期(定方向) 的秒数。
# 回测默认 M15 + H1，保持历史行为不变；实盘按所选周期覆盖。
# 同时提供 ContextVar 作用域隔离，支持多市场/后台训练并发不互串。
BASE_TF_SEC = 900       # 当前周期每根秒数（M15=900）
HIGH_TF_SEC = 3600      # 大周期每根秒数（H1=3600）
BASE_TF_LABEL = "M15"   # 显示用；品种不告诉 AI，但周期可以
HIGH_TF_LABEL = "H1"

_TF_CTX: contextvars.ContextVar[tuple[int, int, str, str] | None] = contextvars.ContextVar(
    "trader_tf_ctx", default=None
)

# 当前周期 -> 自动配的大周期（币安 interval 名）
TF_PAIR = {
    "1m": "15m", "5m": "30m", "15m": "1h", "30m": "2h", "1h": "4h", "4h": "1d",
}
TF_SECONDS = {"1m": 60, "5m": 300, "15m": 900, "30m": 1800, "1h": 3600,
              "2h": 7200, "4h": 14400, "1d": 86400}


def get_tf() -> tuple[int, int, str, str]:
    """返回当前上下文生效的 (base_sec, high_sec, base_label, high_label)。"""
    scoped = _TF_CTX.get()
    if scoped is not None:
        return scoped
    return BASE_TF_SEC, HIGH_TF_SEC, BASE_TF_LABEL, HIGH_TF_LABEL


@contextlib.contextmanager
def timeframe_scope(base_interval: str):
    """在当前线程/协程内隔离周期参数，不修改进程全局变量。"""
    high_interval = TF_PAIR.get(base_interval, "1h")
    token = _TF_CTX.set((
        TF_SECONDS[base_interval],
        TF_SECONDS[high_interval],
        base_interval,
        high_interval,
    ))
    try:
        yield high_interval
    finally:
        _TF_CTX.reset(token)


def set_timeframe(base_interval: str):
    """实盘切周期时调用：设置 BASE/HIGH 的秒数与标签。"""
    global BASE_TF_SEC, HIGH_TF_SEC, BASE_TF_LABEL, HIGH_TF_LABEL
    high_interval = TF_PAIR.get(base_interval, "1h")
    BASE_TF_SEC = TF_SECONDS[base_interval]
    HIGH_TF_SEC = TF_SECONDS[high_interval]
    BASE_TF_LABEL = base_interval
    HIGH_TF_LABEL = high_interval
    return high_interval

# 预设品种（加密主流优先，也可手动输入任意币安交易对，程序会去币安核对）
PRESET_SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XAUUSDT", "XAGUSDT"]

def _load_dates(path):
    """本地 JSON：train_end、sample_start、sample_end，均为 YYYY-MM-DD（UTC）。
    未设置时使用全部历史数据，不划出独立测试期。
    """
    if not path.exists():
        return 2**63 - 1, -(2**63), 2**63 - 1
    dates = json.loads(path.read_text(encoding='utf-8-sig'))
    def timestamp(key):
        day = _dt.date.fromisoformat(dates[key])
        return int(_dt.datetime.combine(day, _dt.time(), _dt.timezone.utc).timestamp())
    start, end = timestamp('sample_start'), timestamp('sample_end')
    if start >= end:
        raise ValueError('sample_start 必须早于 sample_end')
    return timestamp('train_end'), start, end


_LOADED_TRAIN_END, SAMPLE_START, SAMPLE_END = _load_dates(Path(__file__).with_name('local_dates.json'))
# 训练/测试分界点使用 ContextVar 作用域隔离，避免并发回测线程互相覆盖全局变量。
# 保留模块级 TRAIN_END / TEST_START 的读取与 monkeypatch 赋值兼容（见文件末尾的模块代理）。
_DEFAULT_TRAIN_END = _LOADED_TRAIN_END
_DEFAULT_TEST_START = _LOADED_TRAIN_END
_TRAIN_END_BASE = _DEFAULT_TRAIN_END
_TEST_START_BASE = _DEFAULT_TEST_START
_TRAIN_SPLIT_CTX: contextvars.ContextVar[tuple[int, int] | None] = contextvars.ContextVar(
    "trader_train_split_ctx", default=None
)


def get_train_end() -> int:
    """返回当前线程/协程上下文生效的 TRAIN_END（无作用域时回退模块级值）。"""
    scoped = _TRAIN_SPLIT_CTX.get()
    if scoped is not None:
        return scoped[0]
    return _TRAIN_END_BASE


def get_test_start() -> int:
    """返回当前线程/协程上下文生效的 TEST_START（无作用域时回退模块级值）。"""
    scoped = _TRAIN_SPLIT_CTX.get()
    if scoped is not None:
        return scoped[1]
    return _TEST_START_BASE


@contextlib.contextmanager
def train_split_scope(train_end: int, test_start: int | None = None):
    """在当前线程/协程内隔离训练/测试分界点，不改写进程全局变量。"""
    if test_start is None:
        test_start = train_end
    token = _TRAIN_SPLIT_CTX.set((int(train_end), int(test_start)))
    try:
        yield (int(train_end), int(test_start))
    finally:
        _TRAIN_SPLIT_CTX.reset(token)

# 一局参数
WARMUP_BARS = 200               # AI 开局先看多少根（给出上下价和周期）
MAX_BARS = 80                   # 碰到区间后，一局最多走多少根
ATR_PERIOD = 14
ATR_MULT = 0.75                 # 区间宽度 = 上/下价 ± ATR_MULT * ATR（默认各 0.75 ATR，总带宽 1.5 ATR）
MIN_TP1_ATR = 3.0               # TP1 距入场至少这么多个 ATR；不够则打回让 AI 重选（用户定：3 个 ATR）
MAX_TP1_RETRY = 2               # TP1 不够时最多重试几次；仍不够则保持 AI 的决策
ZONE_LEAVE_ATR = 1.0            # 价格离区间超过这么多 ATR 且无单无仓 -> 结束
CONTEXT_BARS = 100              # 每次决策给 AI 看的 M15 K 线根数（也是经验卡里存的根数）
H1_CONTEXT_BARS = 80            # 每次决策给 AI 看多少根"已收盘"的 H1（大周期，防未来函数）

# 换区间：价格走远时让 AI 重新给上下价
REZONE_LEAVE_ATR = 2.0          # 收盘离开当前区间这么多 ATR（且无单无仓）-> 换区间
MAX_REZONE = 3                  # 一局最多换几次区间，超过则结束（未成交）

# 跳过（AI 判铁丝网/没机会，主动快进 N 根再重判）
SKIP_MIN = 5                    # AI 给的跳过根数下限（夹住）
SKIP_MAX = 50                   # 上限
MAX_SKIP = 5                    # 一局最多跳几次，超过则作废

# 经验卡
CARDS_PER_SIDE = 30            # 发卡：盈利最多30 + 亏损最多30（不随机抽，发现有的）
CARD_WIN_R = 0.0                # R > 这个值 = 赢卡
CARD_LOSS_R = 0.0              # R < 这个值 = 亏卡（R==0 不发）
COMPRESS_TRIGGER = 45          # 某周期盈利卡或亏损卡攒到这个数 -> 压缩一次
COMPRESS_KEEP = 30            # 压缩后每侧留几张（让 AI 选）
OVERLAP_EXCLUDE_DAYS = 0        # 0 = 关闭时间窗口排除；>0 时排除与当前局前后各 N 天重叠的卡
CARD_DECAY_HALF_LIFE_DAYS = float(os.environ.get("CARD_DECAY_HALF_LIFE_DAYS", "90.0") or 90.0)
# 0/负数关闭近重复抑制；同一品种/周期/形态且内容高度相似、时间相差小于该小时数的卡只发一张
CARD_DEDUP_MIN_HOURS = float(os.environ.get("CARD_DEDUP_MIN_HOURS", "24.0") or 24.0)
CARD_LANG_BOOST = 0.08          # 发卡时优先匹配当前 PROMPT_LANG 的小幅排序加成（无匹配语言时仍可兜底）
COMPRESSED_OUT_DIR = CARDS_DIR / "compressed_out"   # 被压缩掉的卡归档到这里（不删）
COMPRESS_LOG = CARDS_DIR / "_compress_log.jsonl"     # 每次压缩记录：留谁删谁+AI理由
# 经验卡里的 K 线（大小周期都一样）：共看 CARD_HIST_BARS 根，
# 最近 CARD_RAW_BARS 根存原始数据(开高低收ema20量)，更早的那几十根只存程序算出的"关键结构"。
# 决策看的实时行情不受影响,仍是 CONTEXT_BARS/H1_CONTEXT_BARS。
CARD_HIST_BARS = 100
CARD_RAW_BARS = 20
CARD_PIVOT_ATR = 1.5            # 摆动高低点：和上一个摆动点至少差这么多个 ATR 才算
CARD_PIVOT_MAX = 6              # 最多列几个摆动点（取最近的）
CARD_VOL_SPIKE = 2.0            # 放量：成交量 >= 均量的这么多倍
CARD_VOL_MAX = 3                # 最多列几根放量的
CARD_AFTER_MAX = 10             # "之后发生了什么"最多列几步

# 风控与止损策略
# - preserve_sl（推荐）：尊重 AI 给出的 K 线结构止损，不篡改 SL；仅校验盈亏比 >= RR_MIN
# - clamp_sl（旧版）：当 TP1 盈亏比越出 [RR_MIN, RR_MAX] 时由程序强制移动止损 SL
RR_POLICY = os.environ.get("RR_POLICY", "preserve_sl").strip().lower() or "preserve_sl"
RR_MIN = float(os.environ.get("RR_MIN", "1.0") or 1.0)
RR_MAX = float(os.environ.get("RR_MAX", "1.5") or 1.5)

# Token 成本优化：decide 阶段只注入通用 3 份 seed + 当前周期 1 份（省 ~45% system tokens）
FOCUSED_CYCLE_SEED = _env_flag("FOCUSED_CYCLE_SEED", True)
# 经验卡拼入提示词的最大字符预算（0=不限制，建议高成本模型设为 24000~48000）
CARD_MAX_PROMPT_CHARS = int(os.environ.get("CARD_MAX_PROMPT_CHARS", "0") or 0)

# 参考价成交后的成本估算，单位 bp = 0.01%；按交易品种校准。
SPREAD_BPS = float(os.environ.get("SPREAD_BPS", "0.0") or 0.0)       # 全点差，每边扣一半
SLIPPAGE_BPS = float(os.environ.get("SLIPPAGE_BPS", "0.0") or 0.0)   # 每边平均执行损耗
COMMISSION_BPS = float(os.environ.get("COMMISSION_BPS", "0.0") or 0.0)  # 单边成交额费率
# 同一根 K 线里同时碰到止损和止盈时，用 tick 判断谁先到
USE_TICK_FOR_SAME_BAR = True


# 模块级动态属性代理：让 `C.TRAIN_END` / `C.TEST_START` 读取优先取 ContextVar 作用域，
# 同时兼容测试里 `monkeypatch.setattr(C, "TRAIN_END", ...)` 的赋值与恢复。
class _ConfigModule(types.ModuleType):
    _PROXIED = ("TRAIN_END", "TEST_START")

    def __getattribute__(self, name):
        if name == "TRAIN_END":
            return get_train_end()
        if name == "TEST_START":
            return get_test_start()
        return super().__getattribute__(name)

    def __setattr__(self, name, value):
        if name == "TRAIN_END":
            globals()["_TRAIN_END_BASE"] = value
            return
        if name == "TEST_START":
            globals()["_TEST_START_BASE"] = value
            return
        super().__setattr__(name, value)

    def __delattr__(self, name):
        if name in ("TRAIN_END", "TEST_START"):
            # Remove any accidental stale __dict__ override, then reset base to the loaded default.
            globals().pop(name, None)
            if name == "TRAIN_END":
                globals()["_TRAIN_END_BASE"] = globals()["_DEFAULT_TRAIN_END"]
            else:
                globals()["_TEST_START_BASE"] = globals()["_DEFAULT_TEST_START"]
            return
        super().__delattr__(name)

    def __dir__(self):
        return sorted(set(super().__dir__()) | set(self._PROXIED))


sys.modules[__name__].__class__ = _ConfigModule
