<div align="center">

<img src="web/static/logo.svg" alt="Self-Evolving Trader Logo" width="84" height="84" />

# Self-Evolving Trader

**基于 Al Brooks 价格行为（Price Action）× 市场微观结构 × 反事实经验进化的 AI 交易分析与执行框架**

[English](README.md) | **简体中文**

[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.111%2B-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![OpenAI Compatible](https://img.shields.io/badge/LLM-OpenAI%20Compatible-10A37F?logo=openai&logoColor=white)](#2-配置-openai-兼容模型接口)
[![Binance Futures](https://img.shields.io/badge/Binance-Spot%20%2F%20Testnet%20%2F%20Futures-F0B90B?logo=binance&logoColor=black)](#币安合约测试网与实盘执行)
[![CI](https://github.com/Toklove/SelfEvolvingTrader/actions/workflows/ci.yml/badge.svg)](https://github.com/Toklove/SelfEvolvingTrader/actions/workflows/ci.yml)
[![Tests](https://img.shields.io/badge/Tests-346%20Passed-2ee6b6)](#运行测试)
[![MCP Server](https://img.shields.io/badge/MCP-Stdio%20Server-818cf8)](#流派知识包mcp-server-与多交易所适配)
[![License: AGPL v3](https://img.shields.io/badge/License-AGPL%20v3-blue.svg)](LICENSE)

*纯标准 OpenAI 兼容接口 · 零隐藏路由 · 严格防未来函数 · 支持模拟盘 / 币安测试网 / 币安实盘合约*

</div>

---

> [!WARNING]
> **风险与安全声明**：系统默认运行在**纯模拟模式（`paper`）**，不会向任何交易所发送真实订单。切换到币安实盘合约（`live`）必须手动输入显式确认口令 `ENABLE_LIVE_TRADING`，并受逐仓、固定单笔风险、最大名义仓位、日亏熔断与一键紧急全平（Kill Switch）保护。**加密货币合约交易具有高风险，请务必先在币安测试网（Testnet）充分验证后再谨慎评估实盘。**

---

## 界面预览与 30 秒离线体验

无需任何 API Key 或交易所账户，一条命令即可体验完整赛博看盘终端与内置经验卡库：

```bash
pip install -e .
self-evolving-trader --demo     # 或 ./start_trader.sh --demo
# 访问 http://127.0.0.1:8777/（离线演示看板）或 http://127.0.0.1:8777/replay/（内置 3 局经典回放）
```

> **在线交互式回放（GitHub Pages）**：仓库已内置 `.github/workflows/pages.yml` 与 3 局典型 Al Brooks 样例回放，在仓库 Settings → Pages 开启 GitHub Actions 后即可直接在线访问 `https://toklove.github.io/SelfEvolvingTrader/`。

<p align="center">
  <img src="docs/01_dashboard.png" alt="主看盘界面：多市场监控、K线与成交量分布、AI 实时流式分析" width="100%" />
</p>
<p align="center"><sub>▲ 主看盘界面：支持最多 12 路多市场同时监控、EMA20 / 支撑阻力带 / Volume Profile (POC) 叠加、CVD 副图与 AI 实时流式推演</sub></p>

<table>
  <tr>
    <td width="50%" align="center">
      <img src="docs/03_cards_evolution.png" alt="经验卡五周期充能进度条与一键并发回测训练面板" width="100%" /><br/>
      <sub>▲ 五周期经验卡正/负向充能进度条、筛选/屏蔽/快照对比与一键多线程并发训练</sub>
    </td>
    <td width="50%" align="center">
      <img src="docs/04_exec_and_rules.png" alt="币安合约测试网/实盘执行、账户对账、Token 预算熔断与风控参数" width="100%" /><br/>
      <sub>▲ 币安 U 本位合约 Testnet / Live 执行、实时余额持仓对账、一键熔断与风控规则</sub>
    </td>
  </tr>
</table>

<details>
<summary>查看更多：持仓与挂单管理视图</summary>
<p align="center">
  <img src="docs/02_position.png" alt="持仓与模拟挂单视图" width="95%" />
</p>
</details>

---

## 核心特性

### 1. Al Brooks 价格行为 × 多维微观结构
- **五类市场周期识别**：极速上涨、极速下跌、上涨通道、下跌通道、震荡区间；自动识别铁丝网（Barbwire）并主动 `skip` 观望。
- **双周期共振与防未来函数**：大周期（如 `1h`）严格只给已收盘 K 线定大方向，主周期（如 `15m`）逐根决策；支持隐藏日期与品种名防模型背答案。
- **微观结构辅助（币安模式）**：WebSocket L2 盘口（OBI / OFI / 点差）、逐笔成交 Delta 与 CVD 波段背离对照、挂单热力图、成交量分布（POC / 70% 价值区）、合约持仓量与期权指标（IV / RR25 / PCR）。
- **双向多空与结构止损**：自动判断做多/做空，支持 `preserve_sl` 模式保护 AI 的 K 线结构止损（拒绝强行拉动止损），TP1 平半仓后剩半仓按原止损博 TP2，支持延伸止盈与持仓反向平仓触发单。

### 2. 反事实归因与上下文自进化（In-Context Evolution）
- **反事实动作评估（`delta_R`）**：每局结束后自动模拟“执行该动作 vs 保持不动（`hold`）”的净收益差 `delta_R` 与时机差 `timing_delta_R`，避免把整局盈亏粗暴归因给单步决策。
- **环境相似度检索与 AI 自动压缩**：按市场周期与客观环境特征相似度检索正/负向案例；单侧积累满阈值时由 AI 自动精选最具代表性的案例保留，淘汰卡归档不删。
- **可视化经验卡闭环管理**：Web 端提供总充能进度条 + 五周期正/负向双进度条、一键历史回测训练（多线程并发 + 按缺口定向补齐短板 + 实时双进度条）、按正负向/状态/关键词筛选、单卡**屏蔽/恢复**与删除、**JSON 快照导出/导入与版本差异对比（Diff）**。
- **防提示词注入、时间衰减与逐根检索**：经验卡文本在入库、导入与渲染进提示词前都会安全清洗（去除控制符、代码围栏、XML/分隔符边界标签，并中和中英文指令式注入，同时限制字段长度）。检索会应用可配置时间衰减（`CARD_DECAY_HALF_LIFE_DAYS`，默认 90 天，`<=0` 关闭）、可配置时间窗口内的近似重复抑制（`CARD_DEDUP_MIN_HOURS`，默认 24 小时，`<=0` 关闭）、语言偏好加权，以及按卡片边界逐根失效的缓存（新卡生效/屏蔽卡移除均严格无未来函数）。

### 3. 成本控制与前缀缓存优化
- **高命中率前缀缓存布局**：Prompt 严格按“静在前、动在后”组织（`system` → `经验卡` → `大周期 H1` → `动态持仓/ATR/最新 K 线`），最大化大模型的 Prompt Caching 命中率。
- **精简周期 Seed + 思考强度控制**：`decide` 阶段默认只注入通用 3 份资料 + 当前周期 1 份（省 ~45% system tokens）；支持配置 `reasoning_effort`（`low / minimal / medium / off`）与 `max_tokens`，抑制推理模型过度思考。
- **每日 Token / 费用预算熔断**：实时统计今日 Token 与估算美元花费，超限自动熔断暂停调用。

### 4. 完整实战看盘、多市场与实盘执行
- **暗黑玻璃赛博终端 UI（中英双语切换）**：Lightweight Charts 主副图 + 挂单热力图/成交量分布叠加 + 顶栏一键 `EN / 中文` 切换 + SSE 实时流式展示 AI 思考过程 + 双语历史局回放器（`/replay/`）。
- **多市场同时监控（最多 12 路）**：设置 `MULTI_MARKET_ENABLED=1` 即可同时盯盘多个币种与周期，各路独立推演与断点恢复。
- **多通道告警通知**：支持 **飞书、Telegram Bot、Discord、企业微信、通用 HTTPS Webhook**，可按事件级别过滤（全部 / 仅成交与平仓 / 仅平仓）。
- **币安 U 本位合约 Testnet / Live 执行器**：测试网与实盘密钥严格分离，按固定风险自动算仓并对齐交易所步长/精度，条件单 `SL` / `TP1 半仓` / `TP2 剩半仓` 通过合约 Algo Order API 挂出；内置启动与周期持仓对账、止损重试与紧急回滚、基于交易所已实现盈亏的日亏熔断，以及一键 Kill Switch。
- **HTTP API 鉴权与非本机监听安全**：可通过 `TRADER_API_TOKEN`（`Bearer` 或 `X-API-Key`）鉴权并校验 Origin/Host；监听非本机地址时，未通过令牌校验的写操作与实盘切换一律拒绝，且 HTTP 状态接口永不返回实盘确认口令。

---

## 系统架构

```mermaid
flowchart LR
    subgraph Feeds["行情与微观结构（只读）"]
        F1["币安现货 / 永续 REST & WS"]
        F2["MT5 / TradingView（可选）"]
        F3["L2 盘口 / 逐笔流 / 热力图 / 期权"]
    end

    subgraph Core["核心状态机与自进化引擎（回测/实盘共用）"]
        E1["EpisodeRunner<br/>plan → wait → decide → settle"]
        E2["Rules & ExecutionCosts<br/>结构止损保护 / 真实摩擦成本"]
        E3["Counterfactual Review<br/>反事实 delta_R + 三重障碍标签"]
        E4["Experience Cards<br/>环境相似度检索 / AI 压缩 / 屏蔽与快照 Diff"]
    end

    subgraph AI["标准 OpenAI 兼容 LLM"]
        L1["sim/llm.py<br/>前缀缓存优化 + 思考控制 + 预算熔断"]
    end

    subgraph Out["展示、通知与执行"]
        O1["FastAPI + 暗黑看盘 Web UI"]
        O2["多通道通知<br/>飞书 / TG / Discord / 企微"]
        O3["币安合约执行器<br/>Paper / Testnet / Live + Kill Switch"]
    end

    Feeds --> E1
    E1 <--> L1
    E4 --> L1
    E1 --> E2 --> E3 --> E4
    E1 --> O1
    E1 --> O2
    E1 --> O3
```

---

## 快速开始

### 1. 环境准备（Python 3.10+）

```bash
git clone https://github.com/Toklove/SelfEvolvingTrader.git
cd SelfEvolvingTrader

python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
```

### 2. 配置 OpenAI 兼容模型接口

复制环境变量模板并填写你的模型接口（也可启动后直接在网页「设置 → MODEL」里配置并点击「测试连接」）：

```bash
cp .env.example .env
```

支持任意 OpenAI 兼容服务商（OpenAI / DeepSeek / OpenRouter / Gemini / 本地 Ollama / vLLM 等）：

```ini
OPENAI_BASE_URL=https://api.openai.com/v1
OPENAI_MODEL=gpt-4o-mini
OPENAI_API_KEY=sk-your-key-here
OPENAI_REASONING_EFFORT=low

# 提示词与 Al Brooks 种子知识库语言：en（knowledge/seed_en）或 zh（knowledge/seed）
PROMPT_LANG=zh

# 可选：开启多市场同时监控（最多 12 路）
MULTI_MARKET_ENABLED=0

# 可选：API 令牌。监听非本机地址时，写操作与切换实盘模式必须提供该令牌。
TRADER_API_TOKEN=
```

### 3. 启动实战看盘服务

```bash
# Linux / macOS（自动检测 .venv 与依赖）
./start_trader.sh --check          # 仅检查环境
./start_trader.sh                  # 启动服务并打开浏览器

# Windows
start_trader.bat

# 或直接通过 CLI 启动
self-evolving-trader --host 127.0.0.1 --port 8777
```

浏览器访问 `http://127.0.0.1:8777/`，打开右侧 **「设置」** 面板即可一站式配置模型、规则、成本、预算、通知与经验卡训练。

---

## 历史回测、批量积累经验卡与消融评估

除网页端「一键历史回测积累经验卡」面板外，也可直接通过命令行高速批处理：

```bash
# 1. 一键拉取币安公开历史 K 线（自动配对主周期 + 大周期，含主动买量/CVD，带进度条）
trader-fetch --symbol BTCUSDT --interval 15m --days 180 --source binance_spot

# 2. 用假 AI 跑零成本引擎基线（含真实点差/滑点/手续费）
trader-backtest --symbol BTCUSDT --interval 15m --episodes 20 --decider dummy \
  --spread-bps 0.5 --slippage-bps 1.5 --commission-bps 4.0

# 3. 训练期多线程并发 + 按缺失周期定向补齐经验卡（100% 逐根高精度）
trader-backtest --symbol BTCUSDT --interval 15m --episodes 20 --decider ai \
  --split train --mode balanced --workers 4 --evolve --sync-viz

# 4. 自动化样本外消融评测（有卡 vs 无卡），一键输出 Markdown 对比表 + 暗黑 SVG 权益曲线
trader-benchmark --symbol BTCUSDT --interval 15m --episodes 15 --decider ai \
  --split test --seed 42 --auto-fetch --out-dir benchmark_out

# 多种子配对统计评测（含置信区间、p 值与同 K 线歧义率）
trader-benchmark --symbol BTCUSDT --interval 15m --episodes 15 --decider ai \
  --split test --seeds 42,43,44 --auto-fetch --out-dir benchmark_out

# 或聚合多组已保存的回测/多模型目录，一键生成横向对比表与权益曲线
trader-benchmark --compare "无卡基线=./runs/base" "进化有卡=./runs/evolved" --out-dir benchmark_out

# 5. 生成完整绩效、成本拆解、三重障碍体检与经验卡库统计报告
trader-report --live
```

多种子评测（`--seeds 42,43,44`）按局号/种子对齐配对，跳过缺失或非有限值而不会错位。报告包含配对 bootstrap 95% 置信区间、双侧符号置换检验 p 值、显著性与样本不足标记，以及同 K 线歧义计数/比例；每局 JSON 与 CSV 汇总采用原子写入，并能自动修复历史截断尾行。

---

## 币安合约测试网与实盘执行

1. 将数据源切换为 **币安合约（`binance`）**，并在交易所确认合约账户为**单向持仓模式（One-way Mode）**。
2. **第一步（测试网验证）**：
   - 在 [testnet.binancefuture.com](https://testnet.binancefuture.com) 申请测试网 API Key & Secret；
   - 在网页 **「设置 → EXEC · 币安合约实盘 / 测试网」** 填入 Testnet 密钥并点击 **「测试连通性」**；
   - 将执行模式设为 `testnet`，配置单笔风险（如 `10 USDT`）、最大名义仓位（如 `200 USDT`）、逐仓 `ISOLATED` 与低杠杆（如 `3x`），完整验证挂单、成交、自动 SL/TP1/TP2 保护单与对账日志。
3. **第二步（实盘合约）**：
   - 创建仅包含**合约交易权限（严禁勾选提币权限）**且绑定 IP 白名单的实盘 API；
   - 填入 Live 密钥、设好 **当日亏损熔断**，输入 `ENABLE_LIVE_TRADING` 确认开启；
   - 任何时候均可点击红色 **「紧急全撤 + 市价平仓 + 切回模拟」** 一键熔断退出。

### 实盘执行安全、对账与 API 鉴权
- **Algo Order API 与持仓对账**：保护性/条件单走币安合约 `/fapi/v1/algoOrder`；启动与周期对账会比对本地状态与交易所真实持仓/挂单，发现严重漂移即进入锁定状态，并支持自动补挂缺失保护性止损。
- **止损重试与紧急回滚**：止损挂单失败会使用同一有界 `clientOrderId` 重试；若仍失败，则撤掉托管的普通单与条件单、紧急市价平仓，并置 `safety_halted` 阻断新开仓，需人工确认解除。
- **交易所已实现盈亏日亏熔断**：当日盈亏来自交易所分页 `income` 已实现盈亏（可选叠加未实现亏损），仅在查询失败时回退引擎估算；触及 `max_daily_loss_usdt` 后禁止新开仓，并按品种逐个强平（每品种每日只执行一次）。
- **API 令牌与非本机监听安全**：配置 `TRADER_API_TOKEN` 后，所有 `/api/*` 请求需携带 `Authorization: Bearer <token>` 或 `X-API-Key: <token>`。监听非本机地址时，写操作与切换实盘必须提供有效令牌；`/api/exec/status` 永不包含 `ENABLE_LIVE_TRADING` 确认口令（仅返回 `live_confirm_required: true`），跨域写请求也会被拒绝。

---

## 流派知识包、MCP Server 与多交易所适配

### 1. 交易流派知识包插件化（`knowledge/packs/`）
可通过 `.env` 的 `STRATEGY_PACK` 或 Web 端 **「设置 → RULES → 交易流派知识包」** 一键切换交易方法论（复用同一套状态机与反事实经验卡引擎）。流派包是完整的方法论定义：`pack.json` 支持中英双语 `system_role`、`regime_labels`、`entry_checklist` 与 `rule_hints`，并配合按顺序加载的中英文种子文件，真正接入提示词组装、周期标签、种子检索、MCP 资源与 Web API（缺省字段安全回退）：
- **`al-brooks-pa`** *(默认)* — Al Brooks 逐根价格行为学与五大周期
- **`ict-smc`** — ICT / 聪明钱流动性扫损、BOS/CHoCH、FVG 与订单块
- **`wyckoff`** — 威科夫吸筹/派发、Spring/UTAD 与量价努力结果分析
- **`chanlun`** — 缠论顶底分型、中枢震荡、背驰与一二三类买卖点

欢迎按 [knowledge/packs/README.md](knowledge/packs/README.md) 提交 PR 贡献更多流派包。

### 2. MCP Server 接入（`trader-mcp`）
零额外依赖的标准 JSON-RPC 2.0 stdio MCP 服务，可直接接入 **Claude Desktop / Cursor / Codex / Antigravity**，提供市场周期因果识别、流派知识包读取、经验卡检索与绩效报告查询。`search_experience_cards` 支持有界 `page` / `page_size` 分页（兼容旧 `limit`），并正确处理 `notifications/cancelled` 与结构化 JSON-RPC 错误：

```json
{
  "mcpServers": {
    "self-evolving-trader": {
      "command": "trader-mcp"
    }
  }
}
```

### 3. 多交易所执行适配器（`web/exchanges/`）
`web/exchanges/` 提供统一的 `ExchangeAdapter` 接口、固定风险算仓与合约符号自动归一化（`BTCUSDT` → `BTC-USDT-SWAP` / `BTC`）。`GET /api/exec/exchanges` 明确如实标注每个交易所的接入状态：
- **Binance USDT-M Futures**（`BinanceAdapter`，`execution_wired: true`，`status: live_wired`）— 支持 Testnet 与 Live；条件单走合约 Algo Order API，全撤同时清理普通单与条件单。
- **OKX V5 永续**（`OKXPerpAdapter`，`execution_wired: true`，`status: live_wired`）— 已接入统一 `ExecutionBridge` 实盘安全流水线（`Decimal` 精确 `ctVal` 张数换算、反向合约 fail-closed 拦截、条件/OCO 止损止盈、分页账单日亏熔断与 Web UI 交易所切换/Passphrase 配置）。
- **Bybit V5 线性永续**（`BybitLinearAdapter`，`execution_wired: true`，`status: live_wired`）— 已接入统一 `ExecutionBridge` 实盘安全流水线（`StopOrder` 条件止损止盈、分页已平仓盈亏熔断、杠杆 fail-closed 校验与 Web UI 切换）。
- **Hyperliquid 永续 DEX**（`HyperliquidAdapter`，`execution_wired: false`，`status: adapter_only`）— 可编程主网 `/info` + 可插拔 EIP-712 签名适配器（拒绝测试网模式），尚未接入实盘执行。

---

## Docker 一键部署（推荐 VPS 7×24 运行）

```bash
cp .env.example .env    # 按需填写模型与通知配置
docker compose up -d --build
```

默认绑定 `127.0.0.1:8777`，并自动持久化挂载 `./data`、`./knowledge/cards`、`./episodes` 与 `./episodes_live`。

---

## 目录结构

```text
.
├── sim/                     # 核心状态机、风控规则、标准 LLM 客户端、预算熔断、经验卡进化、回测与报告
│   ├── engine.py            # EpisodeRunner（回测与实盘共用状态机 + 反事实归因）
│   ├── rules.py             # 下单风控（preserve_sl 结构止损保护 / clamp_sl）
│   ├── llm.py               # 纯标准 OpenAI 兼容客户端（支持流式、思考控制与预算校验）
│   ├── budget.py            # 每日 Token / 美元费用追踪与自动熔断
│   ├── prompt.py            # 前缀缓存友好型 Prompt 组装与精简周期 Seed
│   ├── cards.py             # 经验卡抽卡、相似度检索、AI 压缩、屏蔽与快照 Diff
│   ├── fetch_binance.py     # 币安公开历史 K 线分页拉取器（含进度条）
│   ├── runner.py            # 多线程并发回测与按缺口定向采样训练器
│   ├── benchmark.py         # 样本外自动消融评测与多模型 Markdown/SVG 权益曲线生成器
│   ├── packs.py             # 可插拔交易流派知识包发现与加载器
│   ├── mcp_server.py        # 零依赖 JSON-RPC 2.0 stdio MCP 服务（trader-mcp）
│   └── report.py            # 量化绩效、成本拆解、三重障碍体检与经验卡报告
├── microstructure/          # 币安 WebSocket L2 盘口、逐笔成交、Volume Profile、期权与防未来函数回放
├── web/                     # FastAPI 服务、LiveEngine、多市场管理器、执行器、通知器与前端页面
│   ├── server.py            # FastAPI 入口（lifespan 生命周期管理 + --demo 离线体验模式）
│   ├── demo.py              # 离线免 API Key 演示引擎（多市场模拟行情、SSE 推理流与示例经验卡）
│   ├── live.py              # 实时推演引擎、盘中结算、断点恢复与 SSE 流
│   ├── markets.py           # 多市场同时监控管理器（最多 12 路）
│   ├── binance_exec.py      # 币安 U 本位合约 Testnet / Live 签名执行与风控护栏
│   ├── exchanges/           # 统一多交易所执行适配器（Binance / OKX V5 / Bybit V5 / Hyperliquid）
│   ├── trainer.py           # Web 后台并发训练与实时双进度条管理器
│   ├── notify.py            # 多通道通知器（Telegram / Discord / 企业微信 / 通用 Webhook）
│   ├── card_browser.py      # 经验卡充能进度统计与多维筛选
│   └── static/              # 原生 HTML / CSS / JS 暗黑赛博终端界面（中英双语，零构建依赖）
├── viz/                     # 历史回测局双语可视化回放器（/replay/，内置 3 局示范样本）
├── knowledge/
│   ├── seed_en/             # 英文版 Al Brooks 价格行为与五大市场周期参考资料（8 份）
│   ├── seed/                # 中文版 Al Brooks 价格行为与五大市场周期核心参考资料（8 份）
│   ├── packs/               # 可插拔流派知识包（ict-smc / wyckoff / chanlun + 贡献指南）
│   └── cards/               # 运行与训练积累的经验卡库（按周期分 jsonl，中英互通，默认 gitignore）
├── tests/                   # 单元测试套件（346 tests）
├── Dockerfile               # 容器构建文件
└── docker-compose.yml       # Docker Compose 一键编排
```

---

## 运行测试

```bash
python3 -m pytest -q
```

---

## 致谢与协议

- 价格行为核心框架受 **Al Brooks**《Reading Price Charts Bar by Bar》三部曲启发，基础代码框架基于上游开源项目 [wang3076/Self-Evolving_Trader](https://github.com/wang3076/Self-Evolving_Trader) 重构与扩展。
- 本项目遵循 [GNU Affero General Public License v3.0 (AGPL-3.0)](LICENSE) 开源协议。
