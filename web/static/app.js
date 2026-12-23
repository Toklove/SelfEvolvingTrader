/* Self-Evolving Trader · 实战看盘前端
   轮询 /api/state（1s）和 /api/bars（2.5s），画 M15/H1、区间带、价位线、事件竖线。 */
(() => {
  "use strict";
  const $ = id => document.getElementById(id);
  const LW = window.LightweightCharts;
  const CSS = getComputedStyle(document.documentElement);
  const col = n => CSS.getPropertyValue(n).trim();
  const C = {
    up: col("--up"), down: col("--down"), ema: col("--ema"), res: col("--res"), sup: col("--sup"),
    entry: col("--entry"), sl: col("--sl"), tp: col("--tp"),
    order: col("--ev-order"), cancel: col("--ev-cancel"), fill: col("--ev-fill"), tp1: col("--ev-tp1"), exit: col("--ev-exit"), accent: col("--accent"),
  };
  const CYCLE_COLOR = { "极速上涨": "#34f5c8", "极速下跌": "#ff5c7a", "上涨通道": "#4ade80",
                        "下跌通道": "#f87171", "震荡区间": "#a78bfa" };
  const ACT = { hold: "不动", place_stop: "挂突破单", place_limit: "挂限价单", cancel: "撤单",
                modify: "延伸止盈", close: "平仓", filled: "成交", tp1_partial: "TP1平半仓", auto_exit: "出场" };
  const EVT = { init_zone: "给出区间", rezone: "换区间", skip: "跳过" };

  const pad = n => String(n).padStart(2, "0");
  const fmtCountdown = sec => {
    const s = Math.max(0, Math.floor(sec));
    const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), r = s % 60;
    return h > 0 ? `${pad(h)}:${pad(m)}:${pad(r)}` : `${pad(m)}:${pad(r)}`;
  };
  const hm = t => { const d = new Date(t * 1000); return `${pad(d.getHours())}:${pad(d.getMinutes())}`; };
  const mdhm = t => { const d = new Date(t * 1000); return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${hm(t)}`; };
  const fx = (v, d = 2) => (v === null || v === undefined || v === 0 || isNaN(v)) ? "—" : Number(v).toFixed(d);
  const esc = s => String(s ?? "").replace(/[&<>]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;" }[c]));

  /* ---------------- 图表 ---------------- */
  function makeChart(el, opts = {}) {
    return LW.createChart(el, Object.assign({
      autoSize: true,
      layout: { background: { type: "solid", color: "transparent" }, textColor: "#7a8a9e",
                fontFamily: "JetBrains Mono, Consolas, monospace", fontSize: 11, attributionLogo: false },
      grid: { vertLines: { color: "rgba(120,190,235,0.05)" }, horzLines: { color: "rgba(120,190,235,0.06)" } },
      rightPriceScale: { borderColor: "rgba(120,190,235,0.14)", scaleMargins: { top: 0.08, bottom: 0.08 } },
      timeScale: { borderColor: "rgba(120,190,235,0.14)", rightOffset: 14, barSpacing: 8,
                   timeVisible: true, secondsVisible: false,
                   tickMarkFormatter: t => hm(t) },
      crosshair: { mode: LW.CrosshairMode.Normal,
                   vertLine: { color: "rgba(94,234,212,0.35)", labelBackgroundColor: "#0d9488" },
                   horzLine: { color: "rgba(94,234,212,0.35)", labelBackgroundColor: "#0d9488" } },
      localization: { timeFormatter: t => mdhm(t), priceFormatter: p => p.toFixed(2) },
    }, opts));
  }
  const candleOpts = { upColor: C.up, downColor: C.down, borderUpColor: C.up, borderDownColor: C.down,
                       wickUpColor: C.up, wickDownColor: C.down, priceLineColor: C.accent };

  const m15 = makeChart($("m15Chart"));
  const m15c = m15.addCandlestickSeries(candleOpts);
  const m15e = m15.addLineSeries({ color: C.ema, lineWidth: 2, priceLineVisible: false,
                                   lastValueVisible: false, crosshairMarkerVisible: false });
  const h1 = makeChart($("h1Chart"), { timeScale: { borderColor: "rgba(120,190,235,0.14)", rightOffset: 8,
                       barSpacing: 6, timeVisible: true, tickMarkFormatter: t => hm(t) } });
  const h1c = h1.addCandlestickSeries(candleOpts);
  const h1e = h1.addLineSeries({ color: C.ema, lineWidth: 2, priceLineVisible: false,
                                 lastValueVisible: false, crosshairMarkerVisible: false });

  // 副图：成交量柱（主周期每根的成交量，涨绿跌红）+ 蓝色 CVD 累计主动净量曲线。和大周期二选一，默认成交量。
  const h1v = h1.addHistogramSeries({ priceFormat: { type: "volume" }, priceLineVisible: false,
                                      lastValueVisible: false });
  const h1cvd = h1.addLineSeries({ priceScaleId: "cvd", color: "#38bdf8", lineWidth: 2,
                                   priceLineVisible: false, lastValueVisible: false,
                                   crosshairMarkerVisible: true });
  h1.priceScale("cvd").applyOptions({ visible: false, scaleMargins: { top: 0.1, bottom: 0.1 } });
  let subMode = localStorage.getItem("subMode") === "htf" ? "htf" : "vol";
  let lastH1Len = 0, baseTagTxt = "", highTagTxt = "";
  let lastM15Bars = [], lastH1Bars = [], lastForming = null, lastFormingH1 = null;
  let lastClosedCvd = 0, hasCvdData = false;
  const volBar = b => ({ time: b.time, value: b.vol ?? b.tick_volume ?? 0,
                         color: b.close >= b.open ? "rgba(46,230,182,0.55)" : "rgba(255,92,122,0.55)" });

  function buildCvdSeries(bars) {
    let acc = 0, any = false;
    const pts = [];
    for (const b of bars) {
      if (b.delta != null && isFinite(b.delta)) {
        acc += Number(b.delta);
        any = true;
        pts.push({ time: b.time, value: acc });
      }
    }
    return { pts, end: acc, any };
  }

  // 副图只放当前模式那一路数据：两路混在同一张图会撑出不同的时间轴点集，柱子就和主图错位。
  function renderSubBars() {
    const vol = subMode === "vol";
    const m15bars = lastForming ? lastM15Bars.concat([lastForming]) : lastM15Bars;
    const h1bars = lastFormingH1 ? lastH1Bars.concat([lastFormingH1]) : lastH1Bars;
    h1v.setData(vol ? m15bars.map(volBar) : []);
    const closedCvd = buildCvdSeries(lastM15Bars);
    lastClosedCvd = closedCvd.end;
    hasCvdData = closedCvd.any || (lastForming != null && lastForming.delta != null && isFinite(lastForming.delta));
    if (vol && hasCvdData) {
      const pts = closedCvd.pts.slice();
      if (lastForming && lastForming.delta != null && isFinite(lastForming.delta)) {
        pts.push({ time: lastForming.time, value: lastClosedCvd + Number(lastForming.delta) });
      }
      h1cvd.setData(pts);
    } else {
      h1cvd.setData([]);
    }
    if (vol) $("h1Title").textContent = hasCvdData ? "成交量 · CVD" : "成交量";
    h1c.setData(vol ? [] : h1bars.map(b => ({ time: b.time, open: b.open, high: b.high,
                                              low: b.low, close: b.close })));
    h1e.setData(vol ? [] : h1bars.filter(b => b.ema20 != null).map(b => ({ time: b.time, value: b.ema20 })));
  }

  function applySubMode() {
    const vol = subMode === "vol";
    h1c.applyOptions({ visible: !vol }); h1e.applyOptions({ visible: !vol });
    h1v.applyOptions({ visible: vol }); h1cvd.applyOptions({ visible: vol });
    renderSubBars();
    $("h1Title").textContent = vol ? (hasCvdData ? "成交量 · CVD" : "成交量") : "大方向";
    $("highTag").textContent = vol ? baseTagTxt : highTagTxt;
    const r = vol ? m15.timeScale().getVisibleLogicalRange()
                  : (lastH1Len ? { from: lastH1Len - 120, to: lastH1Len + 8 } : null);
    if (r) h1.timeScale().setVisibleLogicalRange(r);
  }
  // 成交量模式下，副图时间轴跟着主图走（两边根数一致，逻辑区间直接复用）
  m15.timeScale().subscribeVisibleLogicalRangeChange(r => {
    if (subMode === "vol" && r) h1.timeScale().setVisibleLogicalRange(r);
  });
  applySubMode();

  let barTimes = new Set();
  let lastM15Len = 0, lastM15T = 0, firstLoad = true, lastBarT = 0, lastMarket = "";

  // 每次换市场或变更品种/周期都开启新一代视图，旧请求即使晚到也不能覆盖它。
  let view = new AbortController(), activeId = null, stream = null, mutating = false;
  let marketTimer = null, marketData = null, marketVersion = 0;
  const marketHeaders = () => activeId ? { "X-Market-Id": activeId } : {};
  const displayKey = key => activeId ? `market:${activeId}:${key}` : key;
  const matchesView = data => !data.market_id || data.market_id === activeId;
  const pendingReads = new Map();
  async function readView(path) {
    const { signal } = view;
    const key = path.split('?')[0];
    if (pendingReads.get(key) === signal) return;
    pendingReads.set(key, signal);
    try {
      const res = await fetch(path, { cache: 'no-store', signal });
      const data = await res.json();
      if (!res.ok) throw new Error(data.error || '服务未连接');
      if (!signal.aborted && (key === '/api/state' || matchesView(data))) return data;
    } catch (e) {
      if (!signal.aborted && key === '/api/state') setAi({ err: '服务未连接' });
    } finally {
      if (pendingReads.get(key) === signal) pendingReads.delete(key);
    }
  }

  async function loadBars() {
    if (!S || mutating) return;
    const current = view, d = await readView('/api/bars');
    if (!d || view !== current) return;
    if (d.booting) {
      if (lastMarket) {
        [m15c, m15e, h1c, h1e, h1v, h1cvd].forEach(series => series.setData([]));
        startMarket("");
      }
      return;
    }
    const market = JSON.stringify(d.market || []);
    if (d.market && market !== JSON.stringify([S.source, S.symbol, S.interval])) return;
    if (market !== lastMarket) startMarket(market);
    const m = d.m15.map(b => ({ time: b.time, open: b.open, high: b.high, low: b.low, close: b.close }));
    const lastT = m.length ? m[m.length - 1].time : 0;
    if (m.length !== lastM15Len || lastT !== lastM15T) {
      m15c.setData(m);
      m15e.setData(d.m15.filter(b => b.ema20 != null).map(b => ({ time: b.time, value: b.ema20 })));
      lastM15Len = m.length; lastM15T = lastT;
      barTimes = new Set(m.map(b => b.time));
      lastH1Len = d.h1.length;
      lastM15Bars = d.m15; lastH1Bars = d.h1;
      lastForming = d.forming || null; lastFormingH1 = d.forming_h1 || null;
      renderSubBars();
      if (firstLoad) {
        m15.timeScale().setVisibleLogicalRange({ from: m.length - 150, to: m.length + 14 });
        h1.timeScale().setVisibleLogicalRange(subMode === "vol"
          ? { from: m.length - 150, to: m.length + 14 }
          : { from: d.h1.length - 120, to: d.h1.length + 8 });
        firstLoad = false;
      }
    }
    if (d.forming && d.forming.time >= lastM15T) {
      try {
        m15c.update(d.forming); barTimes.add(d.forming.time);
        lastForming = d.forming;
        if (subMode === "vol") {
          h1v.update(volBar(d.forming));   // 正在走的这根也显示成交量
          if (hasCvdData && d.forming.delta != null && isFinite(d.forming.delta)) {
            h1cvd.update({ time: d.forming.time, value: lastClosedCvd + Number(d.forming.delta) });
          }
        }
      } catch { /* 等待下一次全量 setData 同步 */ }
    }
    lastBarT = Math.max(lastM15T, d.forming ? d.forming.time : 0);
    if (d.forming_h1) {
      lastFormingH1 = d.forming_h1;
      const lastH1T = lastH1Bars.length ? lastH1Bars[lastH1Bars.length - 1].time : 0;
      if (subMode === "htf" && d.forming_h1.time >= lastH1T) {
        try { h1c.update(d.forming_h1); } catch { /* ignore */ }
      }
    }
  }

  function releaseHeat() {
    if (HEAT && HEAT.cv) {
      HEAT.cv.width = 0;
      HEAT.cv.height = 0;
      HEAT.cv = null;
    }
    HEAT = null;
    heatSig = "";
  }

  function startMarket(key) {
    lastMarket = key;
    firstLoad = true;
    lastM15Len = lastM15T = lastH1Len = lastBarT = 0;
    lastM15Bars = []; lastH1Bars = []; lastForming = null; lastFormingH1 = null;
    lastClosedCvd = 0; hasCvdData = false;
    barTimes.clear();
    setPriceLines({});
    setEvents({});
    curPlan = null;
    ovSig = "";
    releaseHeat();
    tlSig = "";
  }

  /* ---------- 价位线（挂单/持仓）与事件标记 ---------- */
  let priceLines = [], plSig = "";
  function setPriceLines(s) {
    const lines = [];
    const p = s.position, o = s.pending;
    if (p) {
      lines.push([p.entry, C.entry, "入场"], [p.sl, C.sl, "止损"], [p.tp1, C.tp, "TP1"]);
      if (p.tp2 && p.tp2 !== p.tp1) lines.push([p.tp2, C.tp, "TP2"]);
      if (o && o.side !== p.side && o.entry)
        lines.push([o.entry, C.sl, o.kind === "stop" ? "反向平仓(突破)" : "反向平仓(限价)"]);
    } else if (o) {
      lines.push([o.entry, C.entry, o.kind === "stop" ? "突破挂单" : "限价挂单"], [o.sl, C.sl, "止损"], [o.tp1, C.tp, "TP1"]);
      if (o.tp2 && o.tp2 !== o.tp1) lines.push([o.tp2, C.tp, "TP2"]);
    }
    const sig = JSON.stringify(lines);
    if (sig === plSig) return;
    plSig = sig;
    priceLines.forEach(l => m15c.removePriceLine(l));
    priceLines = lines.map(([price, color, title]) => m15c.createPriceLine({
      price, color, title, lineWidth: 1, lineStyle: LW.LineStyle.Dashed, axisLabelVisible: true }));
  }

  let chartEvents = [], mkSig = "";
  function setEvents(s) {
    const steps = [...(s.history || []).slice(-3).flatMap(h => h.steps), ...(s.timeline || [])];
    const ev = [];
    for (const st of steps) {
      if (st.kind !== "decision" || !st.t) continue;
      if (st.action === "place_stop" || st.action === "place_limit")
        ev.push({ t: st.t, type: "order", side: st.side,
                  text: st.reverse_exit ? "平仓挂单" : (st.side === "buy" ? "挂多" : "挂空") });
      else if (st.action === "cancel" && st.applied !== false)
        ev.push({ t: st.t, type: "cancel", text: "撤单" });
      else if (st.action === "filled") ev.push({ t: st.t, type: "fill", text: "成交" });
      else if (st.action === "tp1_partial") ev.push({ t: st.t, type: "tp1", text: "TP1半仓" });
      else if (st.action === "auto_exit") ev.push({ t: st.t, type: "exit", text: st.outcome || "出场" });
    }
    chartEvents = ev;
    const markers = ev.filter(e => barTimes.has(e.t)).map(e => ({
      time: e.t,
      position: e.type === "order" ? (e.side === "buy" ? "belowBar" : "aboveBar") : "aboveBar",
      color: e.type === "order" ? C.order : e.type === "cancel" ? C.cancel : e.type === "fill" ? C.fill : e.type === "tp1" ? C.tp1 : C.exit,
      shape: e.type === "order" ? (e.side === "buy" ? "arrowUp" : "arrowDown") : (e.type === "fill" || e.type === "cancel") ? "circle" : "square",
      text: e.text,
    })).sort((a, b) => a.time - b.time);
    const sig = JSON.stringify(markers);
    if (sig !== mkSig) { mkSig = sig; m15c.setMarkers(markers); }
  }

  /* ---------- 覆盖层：区间带 + 事件竖线 ---------- */
  const ov = $("m15Overlay"), octx = ov.getContext("2d");
  let curPlan = null, ovSig = "", ovRaf = 0;
  function drawOverlay() {
    ovRaf = 0;
    if (document.hidden) return;
    ovRaf = requestAnimationFrame(drawOverlay);
    try {
      const box = ov.getBoundingClientRect();
      if (box.width < 2 || box.height < 2) return;
      const dpr = Math.min(devicePixelRatio || 1, 2);
      const W = Math.round(box.width * dpr), H = Math.round(box.height * dpr);
      const ts = m15.timeScale();
      const paneW = box.width - m15.priceScale("right").width();
      const paneH = box.height - ts.height();
      if (paneW <= 0 || paneH <= 0) return;

      // 脏检查：图表视口、区间与事件都未变化时跳过整帧重绘，避免 60fps 空转消耗 GPU
      const f = v => (v == null || !isFinite(v)) ? "n" : v.toFixed(1);
      const refY1 = curPlan ? m15c.priceToCoordinate(curPlan.upper) : null;
      const refY2 = curPlan ? m15c.priceToCoordinate(curPlan.lower) : null;
      const refX = lastBarT ? ts.timeToCoordinate(lastBarT) : null;
      const lr = ts.getVisibleLogicalRange();
      const sig = [W, H, f(paneW), f(paneH), f(refY1), f(refY2), f(refX),
                   lr ? f(lr.from) : "n", lr ? f(lr.to) : "n",
                   curPlan ? `${curPlan.upper}:${curPlan.lower}` : "", mkSig, chartEvents.length].join("|");
      if (sig === ovSig) return;
      ovSig = sig;

      if (ov.width !== W || ov.height !== H) { ov.width = W; ov.height = H; }
      octx.setTransform(dpr, 0, 0, dpr, 0, 0);
      octx.clearRect(0, 0, box.width, box.height);
      octx.save(); octx.beginPath(); octx.rect(0, 0, paneW, paneH); octx.clip();
      octx.font = "600 10.5px JetBrains Mono, monospace";

      if (curPlan) {
        const band = (b, color, label, price) => {
          if (!b) return;
          const y1 = m15c.priceToCoordinate(b[1]), y2 = m15c.priceToCoordinate(b[0]);
          if (y1 === null || y2 === null) return;
          const g = octx.createLinearGradient(0, 0, paneW, 0);
          g.addColorStop(0, color + "08"); g.addColorStop(.6, color + "1c"); g.addColorStop(1, color + "30");
          octx.fillStyle = g; octx.fillRect(0, Math.min(y1, y2), paneW, Math.abs(y2 - y1));
          const yc = m15c.priceToCoordinate(price);
          if (yc !== null) {
            octx.strokeStyle = color; octx.globalAlpha = .85; octx.setLineDash([6, 4]); octx.lineWidth = 1.2;
            octx.beginPath(); octx.moveTo(0, yc); octx.lineTo(paneW, yc); octx.stroke(); octx.setLineDash([]);
            octx.globalAlpha = 1;
            const txt = `${label} ${price.toFixed(2)}`;
            const tw = octx.measureText(txt).width;
            octx.fillStyle = "rgba(5,9,16,0.85)";
            octx.fillRect(6, yc - 17, tw + 12, 15);
            octx.strokeStyle = color; octx.globalAlpha = .6; octx.lineWidth = 1;
            octx.strokeRect(6.5, yc - 16.5, tw + 11, 14);
            octx.globalAlpha = 1; octx.fillStyle = color;
            octx.fillText(txt, 12, yc - 6);
          }
        };
        band(curPlan.upper_band, C.res, "阻力", curPlan.upper);
        band(curPlan.lower_band, C.sup, "支撑", curPlan.lower);
      }

      for (const e of chartEvents) {
        const x = ts.timeToCoordinate(e.t);
        if (x === null) continue;
        const color = e.type === "order" ? C.order : e.type === "cancel" ? C.cancel : e.type === "fill" ? C.fill : e.type === "tp1" ? C.tp1 : C.exit;
        octx.strokeStyle = color; octx.globalAlpha = .55; octx.setLineDash([3, 4]); octx.lineWidth = 1;
        octx.beginPath(); octx.moveTo(x, 0); octx.lineTo(x, paneH); octx.stroke(); octx.setLineDash([]);
        octx.globalAlpha = 1;
      }
      octx.restore();
    } catch { /* ignore transient resize/chart errors */ }
  }
  ovRaf = requestAnimationFrame(drawOverlay);

  /* ---------- 挂单热力图 + 成交量分布（画在 K 线下面，K 线透明所以能透出来） ---------- */
  const hv = $("m15Heat"), hctx = hv.getContext("2d");
  let showHeat = localStorage.getItem("showHeat") !== "0";
  let showVP = localStorage.getItem("showVP") !== "0";
  let HEAT = null, heatSig = "", heatRaf = 0;
  const MAX_HEAT_COLS = 1200;
  const lerp = (a, b, t) => Math.round(a + (b - a) * t);

  function applyHeatToggle(binance = true) {
    $("lgHeat").classList.toggle("off", !binance || !showHeat);
    $("lgVp").classList.toggle("off", !binance || !showVP);
    heatSig = "";
  }

  // 色阶上限：取所有格子挂单量的 95 分位，免得一堵大墙把别的都压暗
  function calcScale(cols) {
    const a = [];
    for (const cells of cols.values()) for (const c of cells) a.push(Math.abs(c[1]));
    if (!a.length) return 1;
    a.sort((x, y) => x - y);
    return a[Math.min(a.length - 1, Math.floor(a.length * 0.95))] || 1;
  }

  // 复用同一张离屏 canvas（避免每 3 秒新建 GPU 纹理导致长时间挂机显存溢出黑屏/白屏）
  function buildHeatImg() {
    let t0 = Infinity, t1 = -Infinity, i0 = Infinity, i1 = -Infinity;
    for (const [t, cells] of HEAT.cols) {
      if (!cells.length) continue;
      if (t < t0) t0 = t; if (t > t1) t1 = t;
      for (const c of cells) { if (c[0] < i0) i0 = c[0]; if (c[0] > i1) i1 = c[0]; }
    }
    if (t0 === Infinity) return null;
    const nC = Math.round((t1 - t0) / HEAT.colSec) + 1, nR = i1 - i0 + 1;
    if (nC <= 0 || nR <= 0 || nC > 2400 || nR > 1200) return null;
    if (!HEAT.cv) HEAT.cv = document.createElement("canvas");
    const cv = HEAT.cv;
    if (cv.width !== nC || cv.height !== nR) { cv.width = nC; cv.height = nR; }
    const g = cv.getContext("2d"), img = g.createImageData(nC, nR), px = img.data;
    for (const [t, cells] of HEAT.cols) {
      const cx = Math.round((t - t0) / HEAT.colSec);
      if (cx < 0 || cx >= nC) continue;
      for (const [i, v] of cells) {
        const ry = i1 - i;
        if (ry < 0 || ry >= nR) continue;
        const o = (ry * nC + cx) * 4;
        const k = Math.pow(Math.min(1, Math.abs(v) / HEAT.scale), 0.6);
        if (v > 0) { px[o] = lerp(14, 120, k); px[o + 1] = lerp(116, 255, k); px[o + 2] = lerp(144, 230, k); }
        else { px[o] = lerp(140, 255, k); px[o + 1] = lerp(30, 130, k); px[o + 2] = lerp(70, 150, k); }
        px[o + 3] = Math.round(255 * (0.08 + 0.62 * k));
      }
    }
    g.putImageData(img, 0, 0);
    return { cv, t0, nC, i0, i1 };
  }

  async function loadHeat() {
    if (document.hidden || !S || mutating || S.booting || !isBinanceSource(S.source)) return;
    try {
      const since = HEAT && HEAT.last ? HEAT.last - 2 * HEAT.colSec : 0;
      const current = view, d = await readView(`/api/heat?since=${since}`);
      if (!d || current !== view) return;
      if (d.booting || d.available === false || (S && !isBinanceSource(S.source))) { releaseHeat(); return; }
      if (!HEAT || d.key !== HEAT.key) {         // 第一次、换品种、换周期、服务重启：从头来
        releaseHeat();
        HEAT = { key: d.key, cols: new Map(), last: 0, ver: 0, img: null, cv: null, ref: d.price || 0 };
        if (since !== 0) return loadHeat();   // 刚才只要了增量，现在要全量
      }
      HEAT.colSec = d.col_sec; HEAT.step = d.step; HEAT.bin = d.bin;
      const hasNewCols = Array.isArray(d.cols) && d.cols.length > 0;
      for (const c of (d.cols || [])) { HEAT.cols.set(c.t, c.c); if (c.t > HEAT.last) HEAT.last = c.t; }
      // 限制缓存列数上限，防止长时间运行内存无限膨胀
      if (HEAT.cols.size > MAX_HEAT_COLS) {
        const keys = [...HEAT.cols.keys()].sort((a, b) => a - b);
        for (let i = 0; i < keys.length - MAX_HEAT_COLS; i++) HEAT.cols.delete(keys[i]);
      }
      HEAT.vp = d.vp; HEAT.depth = d.depth;
      if (!HEAT.ref && d.price) HEAT.ref = d.price;
      if (hasNewCols || !HEAT.img) {
        HEAT.scale = calcScale(HEAT.cols);
        HEAT.img = buildHeatImg();
      }
      HEAT.ver++;
    } catch { /* 下次再试 */ }
  }

  function drawHeat() {
    heatRaf = 0;
    if (document.hidden) return;
    heatRaf = requestAnimationFrame(drawHeat);
    try {
      const box = hv.getBoundingClientRect();
      if (box.width < 2 || box.height < 2) return;
      const dpr = Math.min(devicePixelRatio || 1, 2);
      const W = Math.round(box.width * dpr), H = Math.round(box.height * dpr);
      const ts = m15.timeScale();
      const on = HEAT && lastBarT && (showHeat || showVP);
      let xc = null, spacing = 8, yA = null, yB = null;
      if (on) {
        xc = ts.timeToCoordinate(lastBarT);
        const x0 = ts.logicalToCoordinate(0), x1 = ts.logicalToCoordinate(1);
        if (x0 !== null && x1 !== null) spacing = x1 - x0;
        yA = m15c.priceToCoordinate(HEAT.ref); yB = m15c.priceToCoordinate(HEAT.ref + 50 * (HEAT.bin || 1));
      }
      const f = v => (v == null || !isFinite(v)) ? "n" : v.toFixed(1);
      const sig = [W, H, on ? HEAT.ver : -1, f(xc), spacing.toFixed(2), f(yA), f(yB), showHeat, showVP].join("|");
      if (sig === heatSig) return;               // 什么都没变就不重画
      heatSig = sig;
      if (hv.width !== W || hv.height !== H) { hv.width = W; hv.height = H; }
      hctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      hctx.clearRect(0, 0, box.width, box.height);
      if (!on || xc === null) return;
      const paneW = box.width - m15.priceScale("right").width();
      const paneH = box.height - ts.height();
      if (paneW <= 0 || paneH <= 0) return;
      hctx.save(); hctx.beginPath(); hctx.rect(0, 0, paneW, paneH); hctx.clip();
      const X = t => xc + (((t - lastBarT) / HEAT.step) - 0.5) * spacing;
      const bin = HEAT.bin;

      if (showHeat && HEAT.img) {
        const im = HEAT.img;
        const xL = X(im.t0), xR = X(im.t0 + im.nC * HEAT.colSec);
        const yT = m15c.priceToCoordinate((im.i1 + 1) * bin), yBt = m15c.priceToCoordinate(im.i0 * bin);
        if (yT !== null && yBt !== null && xR > xL && yBt > yT) {
          hctx.imageSmoothingEnabled = true;
          hctx.drawImage(im.cv, xL, yT, xR - xL, yBt - yT);
        }
      }

      if (showVP && HEAT.vp && HEAT.vp.rows.length) {
        const vp = HEAT.vp, vb = vp.bin;
        let vmax = 0; for (const r of vp.rows) if (r[1] > vmax) vmax = r[1];
        const maxW = Math.min(190, paneW * 0.17);
        for (const [i, v] of vp.rows) {
          const yT = m15c.priceToCoordinate((i + 1) * vb), yBt = m15c.priceToCoordinate(i * vb);
          if (yT === null || yBt === null) continue;
          const mid = (i + 0.5) * vb, w = maxW * v / (vmax || 1);
          hctx.fillStyle = (mid >= vp.val && mid <= vp.vah) ? "rgba(167,139,250,0.46)" : "rgba(167,139,250,0.20)";
          hctx.fillRect(paneW - w, yT + 0.5, w, Math.max(1, yBt - yT - 1));
        }
        const yp = m15c.priceToCoordinate(vp.poc);
        if (yp !== null) {
          hctx.strokeStyle = "rgba(251,191,36,0.75)"; hctx.lineWidth = 1; hctx.setLineDash([5, 4]);
          hctx.beginPath(); hctx.moveTo(0, yp); hctx.lineTo(paneW, yp); hctx.stroke(); hctx.setLineDash([]);
          hctx.font = "600 10.5px JetBrains Mono, monospace";
          const txt = `POC ${vp.poc.toFixed(2)}`, tw = hctx.measureText(txt).width;
          hctx.fillStyle = "rgba(5,9,16,0.85)"; hctx.fillRect(paneW - tw - 14, yp - 8, tw + 10, 15);
          hctx.fillStyle = "#fbbf24"; hctx.fillText(txt, paneW - tw - 9, yp + 3);
        }
      }
      hctx.restore();
    } catch { /* ignore transient resize/chart errors */ }
  }
  heatRaf = requestAnimationFrame(drawHeat);
  applyHeatToggle();

  /* ---------------- 状态 ---------------- */
  let lastPrice = null, S = null, lastDecHtml = "", lastPosHtml = "";
  const isBinanceSource = source => source === "binance_spot" || source === "binance";
  const marketLabels = { binance_spot: "BINANCE · SPOT", binance: "BINANCE · PERP", mt5: "METATRADER 5", tradingview: "TRADINGVIEW" };
  let notifiedFeedFailure = "";
  const feedDialog = $("feedUnavailableDialog");
  const spotFallback = $("fallbackToSpot");
  const marketDialog = $('marketDialog');
  const sourceNames = { binance_spot: '币安现货', binance: '币安合约', tradingview: 'TradingView', mt5: 'MT5' };
  const marketKey = s => JSON.stringify([s.source, s.symbol, s.interval]);

  function resetView(id) {
    view.abort(); view = new AbortController();
    stream?.close(); stream = null;
    activeId = id; S = null; lastPrice = null; CFG = {}; cfgLoaded = false;
    startMarket('');
    [m15c, m15e, h1c, h1e, h1v].forEach(series => series.setData([]));
    baseTagTxt = highTagTxt = '';
    const preference = key => localStorage.getItem(displayKey(key)) ?? localStorage.getItem(key);
    subMode = preference('subMode') === 'htf' ? 'htf' : 'vol';
    showHeat = preference('showHeat') !== '0'; showVP = preference('showVP') !== '0';
    applySubMode();
    heatSig = ''; ovSig = ''; lastDecHtml = ''; lastPosHtml = '';
    hctx.clearRect(0, 0, hv.width, hv.height); octx.clearRect(0, 0, ov.width, ov.height);
    liveSeg = null; segs.clear(); setLive(false); streamAtBottom = true;
    pane.innerHTML = '<div class="stream-empty" id="streamEmpty">等待当前市场的分析…</div>';
    $('summaryText').textContent = '等待第一次决策…';
    $('streamSub').textContent = '等待下一根';
    $('posDot').classList.remove('on');
    ['decCards', 'tab-position', 'tab-timeline', 'tab-settings', 'hiTf', 'tfChip', 'marketSource',
      'baseTag', 'highTag', 'cdLabel'].forEach(id => $(id).replaceChildren());
    ['symName', 'price', 'cdNum'].forEach(id => $(id).textContent = '—');
    $('cdProg').style.strokeDashoffset = '119.4';
    const cdBox = $('cdNum').closest('.countdown');
    if (cdBox) cdBox.title = '距本根收盘';
    $('price').classList.remove('up', 'down'); $('toast').classList.remove('show');
    setAi({main: '切换中', sub: '正在刷新行情'});
    notifiedFeedFailure = '';
    [feedDialog, $('binanceAssistDialog'), $('leaveBinanceDialog'), marketDialog].forEach(d => { if (d.open) d.close(); });
  }

  function renderMarkets(data) {
    marketData = data;
    const list = $('marketList');
    const old = new Map([...list.children].map(el => [el.dataset.id, el]));
    $('marketCount').textContent = `${data.markets.length} / ${data.max_markets}`;
    for (const m of data.markets) {
      let card = old.get(m.id);
      if (!card) {
        card = document.createElement('div'); card.className = 'watch-card'; card.dataset.id = m.id;
        card.innerHTML = `<button type="button" class="watch-pick"></button><button type="button" class="watch-remove">×</button>`;
        list.append(card);
      }
      old.delete(m.id);
      const [pick, remove] = card.children;
      const selected = activeId === m.id;
      const reveal = selected && !card.classList.contains('active');
      card.classList.toggle('active', selected);
      pick.setAttribute('aria-pressed', String(selected));
      const phase = m.error ? '行情异常' : m.booting ? '连接中' : m.paused ? '已暂停' : m.busy ? (m.task || '分析中') : PHASE_NAME[m.phase] || '等待中';
      const price = m.price == null ? '—' : Number(m.price).toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 8 });
      const name = `${sourceNames[m.source] || m.source} · ${m.symbol} · ${m.interval}`;
      pick.title = `${name} · ${m.error || phase}${m.last_action ? ' · 最近：' + (ACT[m.last_action] || m.last_action) : ''}`;
      const pickHtml = `<span><b>${esc(m.symbol)}</b>${esc(m.interval)}</span>
        <span><strong>${esc(price)}</strong><small class="${m.position ? 'watch-pos' : m.pending ? 'watch-order' : ''}">${m.position ? '持仓' : m.pending ? '挂单' : '空仓'}</small></span>
        <span><i class="${m.error ? 'watch-fail' : ''}">${esc(phase)}</i><small>${esc(sourceNames[m.source] || m.source)}</small></span>`;
      if (pick.__h !== pickHtml) { pick.innerHTML = pickHtml; pick.__h = pickHtml; }
      remove.disabled = data.markets.length <= 1;
      remove.title = remove.disabled ? '至少保留一个市场' : `移除 ${name}`;
      remove.setAttribute('aria-label', remove.title);
      if (reveal) card.scrollIntoView({block:'nearest', inline:'nearest'});
    }
    old.forEach(el => el.remove());
    if (marketDialog.open) updateEstimate();
  }

  async function loadMarkets() {
    if (document.hidden || !activeId || mutating) return;
    const version = marketVersion, current = view;
    const data = await readView('/api/markets');
    if (!data || !Array.isArray(data.markets) || version !== marketVersion || current !== view || mutating) return;
    if (data.active !== activeId) { loadState(); return; }
    renderMarkets(data);
  }

  async function changeMarkets(path, method, body) {
    if (!activeId || mutating) return;
    mutating = true; marketVersion++;
    $('marketStrip').inert = $('main').inert = $('aiPill').disabled = $('marketForm').inert = true;
    $('marketError').textContent = '';
    try {
      const res = await fetch('/api/markets' + path, { method, headers: { 'Content-Type': 'application/json' },
        body: body ? JSON.stringify(body) : undefined });
      const data = await res.json();
      if (!res.ok || !data.ok) throw new Error(data.error || '市场操作失败');
      if (marketDialog.open) marketDialog.close();
      if (data.active !== activeId) resetView(data.active);
      renderMarkets(data);
      if (body) toast(`已新增 ${data.added} 个市场，跳过重复 ${data.skipped} 个`);
    } catch (err) {
      const message = err.message || '市场操作失败，请重试';
      if (marketDialog.open) $('marketError').textContent = message;
      else toast(message);
    } finally {
      mutating = false;
      $('marketStrip').inert = $('main').inert = $('aiPill').disabled = $('marketForm').inert = false;
      loadState();
    }
  }

  $('marketList').onclick = e => {
    const card = e.target.closest('.watch-card');
    const m = card && marketData?.markets.find(item => item.id === card.dataset.id);
    if (!m || mutating) return;
    const path = '/' + encodeURIComponent(m.id);
    if (e.target.closest('.watch-remove')) {
      if (marketData.markets.length <= 1) return;
      const risk = m.position ? '当前有模拟持仓。' : m.pending ? '当前有模拟挂单。' : '';
      if (confirm(`确定移除 ${sourceNames[m.source] || m.source} · ${m.symbol} · ${m.interval}？\n${risk}移除后将停止监控该市场。`)) changeMarkets(path, 'DELETE');
    } else if (m.id !== activeId && e.target.closest('.watch-pick')) changeMarkets(path + '/select', 'POST');
  };
  $('marketList').addEventListener('wheel', e => {
    const list = e.currentTarget;
    if (e.ctrlKey || e.deltaX || list.scrollWidth <= list.clientWidth) return;
    list.scrollLeft += e.deltaY;
    e.preventDefault();
  }, { passive: false });

  function batchValues() {
    const source = $('marketSourceSelect').value;
    let text = $('marketSymbols').value;
    if (source !== 'mt5') text = text.toUpperCase();
    const symbols = [...new Set(text.split(/[\s,，]+/).filter(Boolean))];
    const intervals = [...$('marketIntervals').querySelectorAll('input:checked')].map(el => el.value);
    return {source, symbols, intervals};
  }
  function updateEstimate() {
    const {source, symbols, intervals} = batchValues();
    $('marketSymbols').placeholder = source === 'mt5' ? 'XAUUSD EURUSD' : source === 'tradingview' ? 'OANDA:XAUUSD, NASDAQ:AAPL' : 'BTCUSDT, ETHUSDT';
    const slots = marketData.max_markets - marketData.markets.length;
    $('marketEstimate').textContent = `${symbols.length} 个品种 × ${intervals.length} 个周期 · 剩余 ${slots} 个名额。重复组合会跳过，添加后显示首个新市场。`;
  }
  $('marketAdd').onclick = async () => {
    if (!activeId || !marketData || mutating) return;
    const current = view;
    const cfg = await readView('/api/config');
    if (view !== current || mutating || !activeId) return;
    if (!cfg || !cfg.multi_market) return toast('暂时无法读取市场配置，请重试');
    $('marketSourceSelect').replaceChildren(...cfg.sources.map(([key, name]) => new Option(name, key)));
    $('marketSourceSelect').value = cfg.source;
    enhanceSelects(marketDialog);
    $('marketIntervals').replaceChildren(...cfg.intervals.map(iv => {
      const label = document.createElement('label'), input = document.createElement('input');
      input.type = 'checkbox'; input.value = iv; input.checked = iv === cfg.interval;
      label.append(input, iv); return label;
    }));
    $('marketSymbols').value = ''; $('marketError').textContent = '';
    updateEstimate(); marketDialog.showModal();
  };
  $('marketCancel').onclick = () => marketDialog.close();
  marketDialog.oncancel = e => { if (mutating) e.preventDefault(); };
  $('marketForm').oninput = () => { $('marketError').textContent = ''; updateEstimate(); };
  $('marketForm').onsubmit = e => {
    e.preventDefault();
    const {source, symbols, intervals} = batchValues();
    if (!symbols.length || !intervals.length) { $('marketError').textContent = '请填写品种并至少选择一个周期。'; return; }
    changeMarkets('', 'POST', { source, symbols: symbols.join(', '), intervals });
  };
  let warnedStreamRun = null;
  function updateFeedDialog(s) {
    const name = s.source === "tradingview" ? "TradingView" : s.source === "binance" ? "币安合约" : "";
    const timeout = isBinanceSource(s.source) && !s.connectivity_failed &&
      (s.stream_timeouts || []).some(k => k === 'trade' || k === 'depth');
    if (!timeout && (!s.connectivity_failed || !name)) {
      notifiedFeedFailure = "";
      if (feedDialog.open) feedDialog.close();
      return;
    }
    const key = JSON.stringify([s.source, s.symbol, s.interval, timeout ? 'stream' : 'feed', s.run_id]);
    if (key === notifiedFeedFailure) return;
    if (feedDialog.open) feedDialog.close();
    if (timeout && (warnedStreamRun === s.run_id || (s.run_id && localStorage.getItem('orderflowWarningRun') === s.run_id))) return;
    if (document.querySelector('dialog[open]')) return;
    $("feedUnavailableTitle").textContent = timeout ? '币安订单流连接超时' : `无法连接${name}行情`;
    $("feedUnavailableDesc").textContent = timeout
      ? '当前网络无法正常获取实时成交或订单簿深度数据，部分订单流辅助信息暂不可用。\n可能会导致分析不精确，影响关键决策。\n需要科学上网或使用云服务器才能正常获取实时成交或订单簿深度数据'
      : `当前网络暂时无法获取${name}行情。你可以切回币安现货继续看盘，或查看云服务器部署说明。`;
    spotFallback.textContent = timeout ? '关闭订单流辅助Ai分析功能' : '切换回币安现货数据源';
    spotFallback.dataset.action = timeout ? 'disableOrderflow' : 'switchToSpot';
    feedDialog.querySelector('.assist-dialog-note').textContent = timeout
      ? (activeId ? '关闭后，所有监控市场都将停用订单流和期权辅助。' : '关闭后将停用订单流和期权辅助。')
      : '切换数据源会结束当前模拟局。云服务器的可用性取决于部署地区和网络。';
    feedDialog.showModal();
    if (timeout) {
      warnedStreamRun = s.run_id;
      if (s.run_id) localStorage.setItem('orderflowWarningRun', s.run_id);
    }
    notifiedFeedFailure = key;
  }
  spotFallback.onclick = async () => {
    const disable = spotFallback.dataset.action === 'disableOrderflow';
    spotFallback.disabled = true;
    try {
      const r = await postCfg(disable ? { orderflow: false } : { source: "binance_spot" });
      if (r) {
        feedDialog.close();
        CFG = r.config;
        if ($("tab-settings").classList.contains("active")) await loadSettings(r.config);
      }
    } finally { spotFallback.disabled = false; }
  };
  $("feedDialogClose").onclick = () => feedDialog.close();
  $("cancelBinanceAssist").onclick = () => $("binanceAssistDialog").close();

  async function loadState() {
    if (mutating) return;
    const current = view, s = await readView('/api/state');
    if (!s || view !== current || mutating) return;
    const id = s.multi_market ? s.market_id : null;
    if (id !== activeId || (S && marketKey(S) !== marketKey(s))) resetView(id);
    $('marketStrip').hidden = !id;
    if (id && !marketTimer) marketTimer = setInterval(loadMarkets, 2000);
    if (!id && marketTimer) {
      clearInterval(marketTimer); marketTimer = null; marketData = null;
      $('marketList').replaceChildren();
    }
    const first = !S, ready = first || (S.booting && !s.booting);
    if (!S || S.source !== s.source) {
      $("marketSource").textContent = marketLabels[s.source] || "行情";
      applyHeatToggle(isBinanceSource(s.source));
    }
    S = s;
    if (first) {
      if (id) loadMarkets();
      connectStream();
      reloadIfSettings();
    }
    if (ready) { loadBars(); loadHeat(); }
    updateFeedDialog(s);
    if (!isBinanceSource(s.source) || s.booting) releaseHeat();
    if (s.booting) {
      lastPrice = null;
      $("symName").textContent = s.symbol || "—";
      $("tfChip").textContent = s.interval || "";
      $("hiTf").textContent = "";
      $("price").textContent = "—";
      $("cdNum").textContent = "--:--";
      $("cdProg").style.strokeDashoffset = "119.4";
      $("cdLabel").textContent = s.interval ? `${s.interval} 收盘` : "本根收盘";
      const cdBox = $("cdNum").closest(".countdown");
      if (cdBox) cdBox.title = s.interval ? `距本根 ${s.interval} 收盘` : "距本根收盘";
      $("aiPill").title = s.error || "正在连接行情…";
      setAi({ err: s.error || "正在连接行情…" });
      return;
    }
    $("aiPill").title = "";
    renderTop(s);
    curPlan = s.plan && s.ai.phase !== "skipping" ? s.plan : null;
    setPriceLines(s);
    setEvents(s);
    renderDecision(s); renderPosition(s); renderTimeline(s); renderSummary(s);
    if (s.error && !s.connectivity_failed) toast(s.error);
  }

  function setAi({ main, sub, cls = "", err }) {
    const pill = $("aiPill");
    pill.className = "ai-pill " + (err ? "err" : cls);
    $("aiMain").textContent = err ? "连接异常" : main;
    $("aiSub").textContent = err ? err.slice(0, 24) : sub;
  }

  // 设置页：把 ATR 倍数换算成当前点数，实时显示（ATR 每根变）
  function updateAtrPts(s) {
    const t1 = $("hintTp1Pts"), zn = $("hintZonePts");
    if (!t1 && !zn) return;          // 不在设置页
    const atr = s.atr;
    if (atr == null) {
      if (t1) t1.textContent = ""; if (zn) zn.textContent = "";
      return;
    }
    const mt = s.min_tp1_atr != null ? s.min_tp1_atr : (CFG.min_tp1_atr || 0);
    const am = s.atr_mult != null ? s.atr_mult : (CFG.atr_mult || 0);
    if (t1) t1.textContent = `当前 ATR≈${atr.toFixed(2)}，${mt}×ATR≈${(mt * atr).toFixed(1)} 点`;
    if (zn) zn.textContent = `当前区间带宽≈${(2 * am * atr).toFixed(1)} 点`;
  }

  function renderTop(s) {
    $("symName").textContent = s.symbol;
    $("tfChip").textContent = s.interval || "";
    $("hiTf").textContent = s.high_interval ? " · 大周期 " + s.high_interval : "";
    const pe = $("price");
    if (s.price != null) {
      pe.textContent = Number(s.price).toFixed(2);
      if (lastPrice !== null && s.price !== lastPrice) {
        pe.classList.remove("up", "down"); void pe.offsetWidth;
        pe.classList.add(s.price > lastPrice ? "up" : "down");
      }
      lastPrice = s.price;
    }
    const a = s.ai;
    if (a.paused) setAi({ main: "AI 已暂停", sub: "点击继续", cls: "paused" });
    else if (a.recovering) setAi({ main: "恢复模拟局", sub: `剩 ${a.recovering} 根 · 只执行原订单`, cls: "busy" });
    else if (a.busy) setAi({ main: "AI 思考中", sub: a.task, cls: "busy" });
    else {
      const sub = { waiting: "等价格碰区间", skipping: `铁丝网 · 跳过剩 ${a.skip_left} 根`,
                    engaged: "下一根收盘决策", planning: "准备开局" }[a.phase] || a.phase;
      setAi({ main: a.phase === "skipping" ? "AI 观望" : "AI 待命", sub });
    }
    const tfSec = s.tf_sec || 900;
    const hasCd = s.countdown != null && isFinite(s.countdown);
    if (hasCd) {
      const clamped = Math.max(0, Math.min(tfSec, s.countdown));
      $("cdNum").textContent = fmtCountdown(s.countdown);
      $("cdProg").style.strokeDashoffset = (119.4 * clamped / tfSec).toFixed(1);
    } else {
      $("cdNum").textContent = "--:--";
      $("cdProg").style.strokeDashoffset = "119.4";
    }
    baseTagTxt = (s.interval || "").toUpperCase();
    highTagTxt = (s.high_interval || "").toUpperCase();
    $("baseTag").textContent = baseTagTxt;
    $("highTag").textContent = subMode === "vol" ? baseTagTxt : highTagTxt;
    $("cdLabel").textContent = s.interval ? `${s.interval} 收盘` : "本根收盘";
    const cdBox = $("cdNum").closest(".countdown");
    if (cdBox) cdBox.title = s.interval ? `距本根 ${s.interval} 收盘` : "距本根收盘";
    const cd = hasCd ? `${fmtCountdown(s.countdown)} 后收盘` : "";
    $("streamSub").textContent = a.paused ? "已暂停" : a.busy ? `分析中 · ${a.task}` : (cd ? `等待下一根 · ${cd}` : "等待下一根");
    updateAtrPts(s);
  }

  const PHASE = {
    planning: ["◎", "开局判周期", "AI 正在结合主图和大周期，判断周期并给出支撑阻力"],
    skipping: ["⏸", "跳过铁丝网", "行情没有清晰结构，AI 选择先观望"],
    waiting: ["◇", "等待价格碰到区间", "价格进入支撑或阻力带后，开始逐根决策"],
    engaged: ["◆", "逐根决策中", "每根主图 K 线收盘后，AI 决定挂单、撤单或持有"],
    done: ["✓", "本局结束", "马上开始下一局"],
  };

  function cycleChip(c) {
    return c ? `<span class="cyc" style="background:${CYCLE_COLOR[c] || "#5eead4"}">${esc(c)}</span>` : "";
  }
  function actBadge(st) {
    const a = st.action;
    if (st.reverse_exit) {
      const kind = a === "place_stop" ? "突破" : "限价";
      return `<span class="badge b-order">${st.manual ? '手动 · ' : ''}反向平仓(${kind})</span>`;
    }
    let cls = "b-hold";
    if (a === "place_stop" || a === "place_limit") cls = st.side === "buy" ? "b-buy" : "b-sell";
    else if (a === "filled") cls = "b-fill"; else if (a === "tp1_partial") cls = "b-tp1"; else if (a === "auto_exit") cls = "b-exit";
    else if (a === "cancel") cls = "b-cancel";
    else if (a === "modify") cls = "b-order";
    const side = (a === "place_stop" || a === "place_limit") ? (st.side === "buy" ? " · 多" : " · 空") : "";
    const status = st.applied === false && a !== 'hold' ? ' · 未执行' : '';
    return `<span class="badge ${cls}">${st.manual ? '手动 · ' : ''}${ACT[a] || a}${side}${status}</span>`;
  }
  const rr = st => (st.entry && st.sl && st.tp1) ? (Math.abs(st.tp1 - st.entry) / Math.abs(st.entry - st.sl)).toFixed(2) : "—";

  function renderDecision(s) {
    const ph = PHASE[s.ai.phase] || PHASE.planning;
    let h = `<div class="card"><div class="card-h"><span class="card-t">STAGE · 阶段</span>
      <span class="muted small mono">${s.episode.restored ? '已恢复 · ' : ''}${esc(s.episode.id || "")}</span></div>
      <div class="phase"><div class="phase-ico">${ph[0]}</div><div>
      <div class="phase-main">${ph[1]}${s.ai.phase === "skipping" ? ` · 剩 ${s.ai.skip_left} 根` : ""}</div>
      <div class="phase-sub">${ph[2]}</div></div></div></div>`;
    const p = s.plan;
    if (p && s.ai.phase !== "skipping") {
      h += `<div class="card"><div class="card-h"><span class="card-t">ZONE · 区间</span>${cycleChip(p.cycle)}</div>
        <div class="kv"><div><span>阻力</span><b class="c-res">${fx(p.upper)}</b></div>
        <div><span>支撑</span><b class="c-sup">${fx(p.lower)}</b></div>
        <div><span>阻力带</span><b class="small">${p.upper_band ? fx(p.upper_band[0]) + " – " + fx(p.upper_band[1]) : "—"}</b></div>
        <div><span>支撑带</span><b class="small">${p.lower_band ? fx(p.lower_band[0]) + " – " + fx(p.lower_band[1]) : "—"}</b></div></div>
        ${p.reason ? `<div class="reason">${esc(p.reason)}</div>` : ""}</div>`;
    }
    const d = s.last_decision;
    if (d) {
      h += `<div class="card"><div class="card-h"><span class="card-t">DECISION · 最新决策</span>
        <span class="muted small mono">${d.settled_at ? mdhm(d.settled_at) : (d.t ? mdhm(d.t + s.tf_sec) : "")}</span></div>
        <div>${actBadge(d)} ${cycleChip(d.cycle)}</div>`;
      if (d.action === "tp1_partial" && d.exit) h += `<div class="kv"><div><span>平半仓价</span><b class="c-tp">${fx(d.exit)}</b></div>
        <div><span>已锁收益</span><b class="c-tp">${d.realized_R ? "+" + Number(d.realized_R).toFixed(2) + "R" : "—"}</b></div>
        <div><span>剩余止损</span><b class="c-sl">${fx(d.sl)}</b></div>
        <div><span>剩余 TP2</span><b class="c-tp">${fx(d.tp2)}</b></div></div>`;
      else if (d.reverse_exit && d.entry) h += `<div class="kv"><div><span>平仓触发价</span><b class="c-sl">${fx(d.entry)}</b></div>
        <div><span>方式</span><b>${d.action === "place_stop" ? "突破触发·仅平仓" : "限价触发·仅平仓"}</b></div></div>`;
      else if (d.entry) h += `<div class="kv"><div><span>入场</span><b class="c-entry">${fx(d.entry)}</b></div>
        <div><span>止损</span><b class="c-sl">${fx(d.sl)}</b></div>
        <div><span>TP1</span><b class="c-tp">${fx(d.tp1)}</b></div>
        <div><span>TP2</span><b class="c-tp">${fx(d.tp2)}</b></div>
        <div><span>TP1 盈亏比</span><b>${rr(d)}</b></div></div>`;
      if (d.reason) h += `<div class="reason">${esc(d.reason)}</div>`;
      h += `</div>`;
    }
    if (h !== lastDecHtml) { $("decCards").innerHTML = h; lastDecHtml = h; }
  }

  /* ---------------- AI 实时分析（SSE 流式 + 打字机） ---------------- */
  const PHASE_NAME = { planning: "开局判周期", skipping: "重新判周期", waiting: "等待入场",
                       engaged: "逐根决策", plan: "开局判周期", decide: "逐根决策", manual: "手动模拟决策" };
  const segs = new Map();            // id -> 段
  let streamAtBottom = true, liveSeg = null;
  const pane = $("streamPane");
  pane.addEventListener("scroll", () => { streamAtBottom = pane.scrollHeight - pane.scrollTop - pane.clientHeight < 40; }, { passive: true });

  // 从流到一半的 JSON 里取字段（不等它完整）
  function partialStr(raw, key) {
    const m = raw.match(new RegExp(`"${key}"\\s*:\\s*"`));
    if (!m) return null;
    let i = m.index + m[0].length, out = "";
    while (i < raw.length) {
      const ch = raw[i];
      if (ch === "\\") {
        const nx = raw[i + 1]; if (nx === undefined) break;
        out += nx === "n" ? "\n" : nx === "t" ? "  " : nx; i += 2; continue;
      }
      if (ch === '"') break;
      out += ch; i++;
    }
    return out;
  }
  const partialNum = (raw, key) => { const m = raw.match(new RegExp(`"${key}"\\s*:\\s*(-?\\d+(?:\\.\\d+)?)\\s*[,}]`)); return m ? Number(m[1]) : null; };

  function chipsHtml(raw, phase) {
    const out = [];
    // plan(开局判周期)阶段 AI 写的只是"设想的交易计划"，引擎还没到下单阶段，加标注避免误以为已挂单
    if (phase === "plan" && /"action"\s*:\s*"(place_stop|place_limit)"/.test(raw)) {
      out.push('<span class="badge" style="background:rgba(251,191,36,.18);color:#fbbf24">设想 · 未下单</span>');
    }
    const cyc = partialStr(raw, "cycle");
    const act = partialStr(raw, "action");
    if (act !== null && raw.includes('"action"') && /"action"\s*:\s*"[^"]*"/.test(raw)) {
      const side = /"side"\s*:\s*"[^"]*"/.test(raw) ? partialStr(raw, "side") : "";
      const cls = act === "place_stop" || act === "place_limit" ? (side === "buy" ? "b-buy" : "b-sell") : "b-hold";
      out.push(`<span class="badge ${cls}">${ACT[act] || act}${side ? (side === "buy" ? " · 多" : " · 空") : ""}</span>`);
    }
    if (cyc && /"cycle"\s*:\s*"[^"]*"/.test(raw)) out.push(cycleChip(cyc));
    const skipV = partialNum(raw, "skip");
    const skipping = skipV !== null && skipV > 0;
    const nums = skipping
      ? [["skip", "跳过", ""]]
      : [["upper", "阻力", "c-res"], ["lower", "支撑", "c-sup"], ["entry", "入场", "c-entry"],
         ["sl", "止损", "c-sl"], ["tp1", "TP1", "c-tp"], ["tp2", "TP2", "c-tp"], ["skip", "跳过", ""]];
    for (const [k, label, cls] of nums) {
      const v = partialNum(raw, k);
      if (v === null || (v === 0 && k !== "skip") || (k === "skip" && !v)) continue;
      out.push(`<span class="chip"><span>${label}</span><b class="${cls}">${k === "skip" ? v + " 根" : v.toFixed(2)}</b></span>`);
    }
    return out.join("");
  }

  function makeSeg(d, instant) {
    pane.querySelector("#streamEmpty")?.remove();
    const el = document.createElement("div");
    el.className = "seg";
    el.innerHTML = `<div class="seg-sep">${d.t ? hm(d.t) : ""} · <b>${PHASE_NAME[d.phase] || d.phase || "分析"}</b></div>
      <div class="think" style="display:none"><span class="think-tag">THINKING · 思考</span><div class="think-txt"></div></div>
      <div class="ana-chips"></div><div class="ana"></div>`;
    pane.appendChild(el);
    const g = { id: d.id, el, think: el.querySelector(".think"), thinkTxt: el.querySelector(".think-txt"),
                chips: el.querySelector(".ana-chips"), ana: el.querySelector(".ana"), phase: d.phase,
                rRaw: "", cRaw: "", rShown: 0, rRendered: -1, aShown: 0, chipSig: "", done: false };
    segs.set(d.id, g);
    while (segs.size > 8) { const [k, v] = segs.entries().next().value; v.el.remove(); segs.delete(k); }
    feedSeg(g, d.reasoning || "", d.content || "");
    if (instant) { g.rShown = g.rRaw.length; g.aShown = 1e9; }
    if (d.done) g.done = true;
    scheduleTypeLoop();
    return g;
  }
  function feedSeg(g, r, c) {
    if (r || c) { g.rRaw += r; g.cRaw += c; scheduleTypeLoop(); }
  }

  // 打字机：按需驱动（仅在有新字或流式进行中时调度 rAF，空闲时零 CPU/零强制回流）
  let typeRaf = 0;
  function scheduleTypeLoop() {
    if (!typeRaf && !document.hidden) typeRaf = requestAnimationFrame(typeLoop);
  }
  function typeLoop() {
    typeRaf = 0;
    if (document.hidden) return;
    let keepRunning = false, changed = false;
    for (const g of segs.values()) {
      const rTarget = g.rRaw.length;
      if (g.rShown < rTarget) {
        g.rShown = Math.min(rTarget, g.rShown + Math.max(2, Math.ceil((rTarget - g.rShown) / 10)));
        keepRunning = true;
      }
      if (g.rShown > 0 && g.rShown !== g.rRendered) {
        g.rRendered = g.rShown;
        g.think.style.display = "";
        g.thinkTxt.textContent = g.rRaw.slice(Math.max(0, g.rShown - 900), g.rShown);
        g.thinkTxt.classList.toggle("long", g.thinkTxt.scrollHeight > g.thinkTxt.clientHeight + 2);
        g.thinkTxt.scrollTop = g.thinkTxt.scrollHeight;
        changed = true;
      }
      const reason = partialStr(g.cRaw, "reason") ?? "";
      if (g.aShown < reason.length) {
        g.aShown = Math.min(reason.length, g.aShown + Math.max(1, Math.ceil((reason.length - g.aShown) / 14)));
        keepRunning = true;
      }
      const shown = reason.slice(0, g.aShown);
      const live = !g.done || g.aShown < reason.length;
      const caret = live && g === liveSeg ? '<span class="caret"></span>' : "";
      const html = esc(shown) + caret;
      if (g.ana.__h !== html) { g.ana.innerHTML = html; g.ana.__h = html; changed = true; }
      const sig = g.cRaw.length;
      if (sig !== g.chipSig) { g.chipSig = sig; const ch = chipsHtml(g.cRaw, g.phase); if (g.chips.__h !== ch) { g.chips.innerHTML = ch; g.chips.__h = ch; changed = true; } }
    }
    if (changed && streamAtBottom) pane.scrollTop = pane.scrollHeight;
    if (keepRunning) typeRaf = requestAnimationFrame(typeLoop);
  }

  function setLive(on) { $("streamBox").classList.toggle("live", on); }

  function connectStream() {
    stream?.close();
    const es = stream = new EventSource("/api/stream");
    const on = (type, handler) => es.addEventListener(type, e => {
      if (stream === es) handler(e);
    });
    on("snapshot", e => {
      const d = JSON.parse(e.data);
      pane.querySelectorAll(".seg").forEach(x => x.remove()); segs.clear();
      for (const x of d.log) if (!segs.has(x.id)) makeSeg(x, true);
      const cur = d.cur;
      if (cur && cur.id && !segs.has(cur.id) && (cur.reasoning || cur.content || !cur.done)) { liveSeg = makeSeg(cur, true); }
      setLive(!!(cur && !cur.done));
    });
    on("start", e => {
      const d = JSON.parse(e.data);
      if (d.done && !d.reasoning && !d.content) return;   // 切换时的空段，不显示
      liveSeg = segs.get(d.id) || makeSeg(d, false);
      setLive(!d.done);
    });
    on("delta", e => {
      const d = JSON.parse(e.data);
      const g = segs.get(d.id); if (!g) return;
      feedSeg(g, d.reasoning || "", d.content || "");
      setLive(true);
    });
    on("end", e => {
      const d = JSON.parse(e.data);
      const g = segs.get(d.id); if (g) { g.done = true; scheduleTypeLoop(); }
      setLive(false);
    });
    es.onerror = () => {
      if (stream !== es) return;
      setLive(false);
      if (activeId) loadState();
    };
  }

  function renderPosition(s) {
    const p = s.position, o = s.pending;
    $("posDot").classList.toggle("on", !!(p || o));
    let h;
    if (p) {
      const R = p.float_R ?? 0;
      const lo = Math.min(p.sl, p.tp2, p.entry), hi = Math.max(p.sl, p.tp2, p.entry);
      const pos = v => ((v - lo) / ((hi - lo) || 1) * 100).toFixed(1);
      const buy = p.side === "buy";
      h = `<div class="card"><div class="card-h"><span class="card-t">POSITION · 模拟持仓</span>
        <span class="badge ${buy ? "b-buy" : "b-sell"}">${buy ? "多单" : "空单"}${s.tentative_fill ? " · 已成交(收盘确认)" : ""}</span></div>
        <div class="muted small">浮动盈亏</div>
        <div class="bigR" style="color:${R >= 0 ? C.up : C.down}">${R >= 0 ? "+" : ""}${R.toFixed(2)} R</div>
        <div class="bar-track" style="background:linear-gradient(90deg, ${buy ? "rgba(255,92,122,.5), rgba(255,255,255,.06) 40%, rgba(46,230,182,.5)" : "rgba(46,230,182,.5), rgba(255,255,255,.06) 60%, rgba(255,92,122,.5)"})">
          <span class="bar-mark" style="left:${pos(s.price)}%"></span>
          <span class="bar-lbl" style="left:${pos(p.sl)}%;color:${C.sl}">SL</span>
          <span class="bar-lbl" style="left:${pos(p.entry)}%;color:${C.entry}">入场</span>
          <span class="bar-lbl" style="left:${pos(p.tp1)}%;color:${C.tp}">TP1</span>
          <span class="bar-lbl" style="left:${pos(p.tp2)}%;color:${C.tp}">TP2</span></div>
        <div class="kv"><div><span>入场</span><b class="c-entry">${fx(p.entry)}</b></div>
        <div><span>止损</span><b class="c-sl">${fx(p.sl)}</b></div>
        <div><span>TP1</span><b class="c-tp">${fx(p.tp1)}</b></div>
        <div><span>TP2</span><b class="c-tp">${fx(p.tp2)}</b></div>
        <div><span>每 R 风险</span><b>${fx(p.risk)}</b></div>
        <div><span>半仓</span><b>${p.half_closed ? "TP1 已平一半" : "未平"}</b></div>
        ${(o && o.side !== p.side && o.entry) ? `<div><span>反向平仓</span><b class="c-sl">${fx(o.entry)} (${o.kind === "stop" ? "突破" : "限价"})</b></div>` : ""}</div>
        <div class="muted small">止盈止损及反向平仓触价即实时结算（不等收盘）；TP1 平一半，剩半仓用原止损扛到 TP2。</div></div>`;
    } else if (o) {
      const dist = s.price != null ? (o.entry - s.price) : null;
      h = `<div class="card"><div class="card-h"><span class="card-t">ORDER · 挂单中</span>
        <span class="badge ${o.side === "buy" ? "b-buy" : "b-sell"}">${o.kind === "stop" ? "突破单" : "限价单"} · ${o.side === "buy" ? "多" : "空"}</span></div>
        <div class="kv"><div><span>挂单价</span><b class="c-entry">${fx(o.entry)}</b></div>
        <div><span>距现价</span><b>${dist == null ? "—" : (dist >= 0 ? "+" : "") + dist.toFixed(2)}</b></div>
        <div><span>止损</span><b class="c-sl">${fx(o.sl)}</b></div>
        <div><span>TP1 / TP2</span><b class="c-tp small">${fx(o.tp1)} / ${fx(o.tp2)}</b></div></div>
        <div class="muted small">每根收盘 AI 可以撤单或改价。</div></div>`;
    } else {
      h = `<div class="card"><div class="empty">空仓 · 没有挂单</div></div>`;
    }
    if (h !== lastPosHtml) { $("tab-position").innerHTML = h; lastPosHtml = h; }
  }

  function tlItem(st) {
    let time = st.settled_at ? hm(st.settled_at) : (st.t ? hm(st.kind === "decision" ? st.t + S.tf_sec : st.t) : "--:--");
    let line, detail = "";
    if (st.kind === "event") {
      line = `<span class="badge b-ev">${EVT[st.event] || st.event}</span>` +
        (st.event === "skip" ? `跳过 ${st.n} 根` : `${cycleChip(st.cycle)} 阻力 ${fx(st.upper)} · 支撑 ${fx(st.lower)}`);
      detail = st.reason ? `<div class="reason">${esc(st.reason)}</div>` : "";
    } else {
      line = actBadge(st);
      if (st.action === "filled") line += `@ ${fx(st.filled_at)}`;
      else if (st.action === "tp1_partial") line += `@ ${fx(st.exit)}${st.realized_R ? ` <span class="mono small c-tp">+${Number(st.realized_R).toFixed(2)}R</span>` : ""}`;
      else if (st.action === "auto_exit") line += `${esc(st.outcome || "")} @ ${fx(st.exit)}`;
      else if (st.reverse_exit && st.entry) line += `<span class="mono small">@ ${fx(st.entry)} · 仅平仓</span>`;
      else if (st.entry) line += `<span class="mono small">${fx(st.entry)} / SL ${fx(st.sl)}</span>`;
      else line += `<span class="muted small">${esc((st.reason || "").slice(0, 26))}</span>`;
      if (st.reason) detail = `<div class="reason">${esc(st.reason)}</div>`;
    }
    return `<div class="tl-item"><div class="tl-time">${time}</div><div><div class="tl-line">${line}</div>
      <div class="tl-detail">${detail}</div></div></div>`;
  }

  let tlSig = "";
  function renderTimeline(s) {
    const sig = JSON.stringify([s.timeline.length, s.history.length, s.episode.id]);
    if (sig === tlSig) return;
    tlSig = sig;
    let h = `<div class="tl-ep"><span>当前 · ${esc(s.episode.id || "—")}</span></div>`;
    h += s.timeline.length ? [...s.timeline].reverse().map(tlItem).join("") : `<div class="empty">还没有动作</div>`;
    for (const ep of [...s.history].reverse()) {
      const R = ep.R == null ? "—" : (ep.R >= 0 ? "+" : "") + ep.R.toFixed(2) + "R";
      h += `<div class="tl-ep"><span>${esc(ep.episode_id)} · ${esc(ep.outcome || "")}</span>
        <span style="color:${ep.R > 0 ? C.up : ep.R < 0 ? C.down : "inherit"}">${R}</span></div>`;
      h += [...ep.steps].reverse().filter(x => !(x.kind === "decision" && x.action === "hold")).map(tlItem).join("");
    }
    const box = $("tab-timeline");
    box.innerHTML = h;
    box.querySelectorAll(".tl-item").forEach(el => el.addEventListener("click", () => el.classList.toggle("open")));
  }

  function renderSummary(s) {
    const d = s.last_decision;
    if (!d) return;
    let t = `${d.settled_at ? hm(d.settled_at) : (d.t ? hm(d.t + s.tf_sec) : "")} · ${ACT[d.action] || d.action}`;
    if (d.side) t += d.side === "buy" ? " 多" : " 空";
    if (d.entry) t += ` @${fx(d.entry)}`;
    else if (d.action === "tp1_partial" && d.exit) t += ` @${fx(d.exit)}`;
    if (d.reason) t += ` · ${d.reason}`;
    $("summaryText").textContent = t;
  }

  /* ---------------- 设置页 ---------------- */
  let cfgLoaded = false, CFG = {}, trainTimer = null;
  function fmtEta(sec) {
    if (sec == null || !isFinite(sec)) return "—";
    const s = Math.max(0, Math.round(sec));
    const m = Math.floor(s / 60), r = s % 60;
    return `${String(m).padStart(2, "0")}:${String(r).padStart(2, "0")}`;
  }
  function bindCardSummary() {
    const summary = $("cardsSummary");
    const browserBox = $("cardBrowserBox");
    const diffBox = $("cardDiffBox");
    let requestId = 0, activeCycle = null, activePage = 1;
    let filterPol = "all", filterStatus = "all", filterQ = "";
    const loadCycleList = async (cycle, page = 1) => {
      activeCycle = cycle; activePage = page;
      browserBox.hidden = false;
      const qs = new URLSearchParams({
        cycle, page: String(page), polarity: filterPol, status: filterStatus, q: filterQ,
      });
      try {
        const res = await fetch(`/api/experience-cards?${qs.toString()}`, { cache: "no-store" });
        const d = await res.json();
        if (!browserBox.isConnected) return;
        const rows = (d.cards || []).map(c => {
          const rTxt = c.credit_R != null ? `ΔR=${c.credit_R >= 0 ? "+" : ""}${Number(c.credit_R).toFixed(2)}`
            : (c.r != null ? `R=${Number(c.r).toFixed(2)}` : "—");
          const muteTag = c.disabled ? `<span class="card-tag-muted">已屏蔽</span>` : "";
          return `<div class="card-item ${c.disabled ? "is-disabled" : ""}">
            <div class="card-item-head">
              <span>${muteTag}${esc(c.symbol || "")} ${esc(c.action)} ${esc(c.side)} · <b>${esc(rTxt)}</b></span>
              <span style="display:flex;gap:4px">
                <button type="button" class="card-mute" data-mute-cycle="${esc(cycle)}" data-mute-id="${esc(c.id)}" data-next-disabled="${c.disabled ? "0" : "1"}">${c.disabled ? "恢复" : "屏蔽"}</button>
                <button type="button" class="card-del" data-del-cycle="${esc(cycle)}" data-del-id="${esc(c.id)}">删除</button>
              </span>
            </div>
            <div class="muted small">${esc((c.reason || "").slice(0, 140))}</div>
          </div>`;
        }).join("") || `<div class="muted small">当前筛选条件下无经验卡。</div>`;
        browserBox.innerHTML = `<div class="prog-head">
          <span><b>${esc(cycle)}</b> · 匹配 ${d.filtered_total ?? 0} 张（第 ${d.page}/${d.pages} 页）</span>
          <span style="display:flex;gap:5px">
            <button type="button" class="cost-chip" id="cbPrev" ${d.page <= 1 ? "disabled" : ""}>上一页</button>
            <button type="button" class="cost-chip" id="cbNext" ${d.page >= d.pages ? "disabled" : ""}>下一页</button>
            <button type="button" class="cost-chip" id="cbClose">收起</button>
          </span>
        </div>
        <div class="card-filter-bar">
          <select class="sel" id="cbPol">
            <option value="all">全部方向/盈亏</option>
            <option value="win">仅正向（ΔR > 0）</option>
            <option value="loss">仅负向（ΔR < 0）</option>
            <option value="neutral">仅中性</option>
          </select>
          <select class="sel" id="cbStat">
            <option value="all">全部状态</option>
            <option value="active">仅启用</option>
            <option value="disabled">仅已屏蔽</option>
          </select>
          <input class="txt wide" id="cbQuery" value="${esc(filterQ)}" placeholder="按品种或理由关键词筛选（回车生效）…">
        </div>${rows}`;
        $("cbPol").value = filterPol;
        $("cbStat").value = filterStatus;
        enhanceSelects(browserBox);
        $("cbPol").onchange = () => { filterPol = $("cbPol").value; loadCycleList(cycle, 1); };
        $("cbStat").onchange = () => { filterStatus = $("cbStat").value; loadCycleList(cycle, 1); };
        $("cbQuery").onkeydown = (e) => {
          if (e.key === "Enter") { e.preventDefault(); filterQ = $("cbQuery").value.trim(); loadCycleList(cycle, 1); }
        };
        $("cbQuery").onblur = () => {
          const v = $("cbQuery").value.trim();
          if (v !== filterQ) { filterQ = v; loadCycleList(cycle, 1); }
        };
        $("cbClose").onclick = () => { browserBox.hidden = true; activeCycle = null; };
        $("cbPrev").onclick = () => { if (d.page > 1) loadCycleList(cycle, d.page - 1); };
        $("cbNext").onclick = () => { if (d.page < d.pages) loadCycleList(cycle, d.page + 1); };
        browserBox.querySelectorAll("[data-mute-id]").forEach(btn => {
          btn.onclick = async () => {
            btn.disabled = true;
            const nextDisabled = btn.dataset.nextDisabled === "1";
            const r = await fetch(`/api/experience-cards/${encodeURIComponent(btn.dataset.muteCycle)}/${encodeURIComponent(btn.dataset.muteId)}/toggle`, {
              method: "POST", headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ disabled: nextDisabled }),
            });
            if (r.ok) {
              toast(nextDisabled ? "已屏蔽（不发给 AI，保留记录）" : "已恢复启用");
              await load(); await loadCycleList(cycle, activePage);
            } else { toast("操作失败"); btn.disabled = false; }
          };
        });
        browserBox.querySelectorAll("[data-del-id]").forEach(btn => {
          btn.onclick = async () => {
            btn.disabled = true;
            const r = await fetch(`/api/experience-cards/${encodeURIComponent(btn.dataset.delCycle)}/${encodeURIComponent(btn.dataset.delId)}`, { method: "DELETE" });
            if (r.ok) { toast("已删除该经验卡"); await load(); await loadCycleList(cycle, activePage); }
            else { toast("删除失败"); btn.disabled = false; }
          };
        });
      } catch {
        if (browserBox.isConnected) browserBox.innerHTML = `<div class="muted small">加载经验卡明细失败。</div>`;
      }
    };
    const load = async () => {
      const id = ++requestId;
      try {
        const response = await fetch(`/api/experience-cards`, { cache: "no-store" });
        if (!response.ok) throw new Error("经验卡请求失败");
        const data = await response.json();
        if (id !== requestId || !summary.isConnected) return;
        const ready = Number(data.readiness_pct || 0);
        const tgt = data.target_per_side || 30, comp = data.compress_trigger || 45;
        const totalAll = (data.cycles || []).reduce((a, r) => a + (r.total || 0), 0);
        const totalMuted = (data.cycles || []).reduce((a, r) => a + (r.disabled || 0), 0);
        const rows = (data.cycles || []).map(row => `
          <div class="cycle-prog-row" data-cycle="${esc(row.cycle)}" title="点击浏览、筛选、屏蔽或删除该周期经验卡">
            <div class="cycle-prog-top">
              <span>${esc(row.cycle)}</span>
              <span class="mono">有效 ${row.total}${row.disabled ? ` · 屏蔽 ${row.disabled}` : ""}${row.archived ? ` · 归档 ${row.archived}` : ""} · ${row.readiness_pct}%</span>
            </div>
            <div class="cycle-bars">
              <div>
                <div class="cycle-bar-lbl"><span>正向</span><span>${row.wins}/${tgt}</span></div>
                <div class="prog-track sm"><div class="prog-fill win" style="width:${row.win_pct}%"></div></div>
              </div>
              <div>
                <div class="cycle-bar-lbl"><span>负向</span><span>${row.losses}/${tgt}</span></div>
                <div class="prog-track sm"><div class="prog-fill loss" style="width:${row.loss_pct}%"></div></div>
              </div>
            </div>
          </div>`).join("");
        summary.innerHTML = `
          <div class="prog-head">
            <span>经验库充能总进度（有效 <b>${totalAll}</b>${totalMuted ? ` / 屏蔽 ${totalMuted}` : ""} · 满 ${comp}/侧自动精选）</span>
            <b>${ready.toFixed(1)}%</b>
          </div>
          <div class="prog-track"><div class="prog-fill" style="width:${ready}%"></div></div>
          <div class="cycle-prog-list">${rows}</div>`;
        summary.querySelectorAll(".cycle-prog-row").forEach(el => {
          el.onclick = () => loadCycleList(el.dataset.cycle, 1);
        });
      } catch {
        if (id === requestId && summary.isConnected) summary.textContent = "读取经验卡失败，请点击刷新重试。";
      }
    };
    $("refreshCards").onclick = load;
    $("exportCards").onclick = () => { window.open("/api/experience-cards/export", "_blank"); };
    $("importCardsBtn").onclick = () => $("importCardsFile").click();
    $("importCardsFile").onchange = async (e) => {
      const f = e.target.files && e.target.files[0];
      e.target.value = "";
      if (!f) return;
      try {
        const text = await f.text();
        const res = await fetch("/api/experience-cards/import", {
          method: "POST", headers: { "Content-Type": "application/json" }, body: text,
        });
        const d = await res.json();
        if (d.ok) { toast(`导入成功：新增 ${d.added} 张，跳过重复 ${d.skipped} 张`); load(); }
        else toast(d.error || "导入失败");
      } catch { toast("文件不是有效的 JSON 经验卡快照"); }
    };
    $("diffCardsBtn").onclick = () => $("diffCardsFile").click();
    $("diffCardsFile").onchange = async (e) => {
      const f = e.target.files && e.target.files[0];
      e.target.value = "";
      if (!f) return;
      try {
        const text = await f.text();
        const res = await fetch("/api/experience-cards/diff", {
          method: "POST", headers: { "Content-Type": "application/json" }, body: text,
        });
        const d = await res.json();
        if (!d.ok) { toast(d.error || "快照对比失败"); return; }
        const fmtD = v => (v > 0 ? `+${v}` : String(v));
        const fmtAvg = v => (v == null ? "—" : `${v >= 0 ? "+" : ""}${Number(v).toFixed(3)}R`);
        const trs = (d.by_cycle || []).map(r => `<tr>
          <td>${esc(r.cycle)}</td><td>${r.baseline_total}→${r.current_total}</td>
          <td>${fmtD(r.delta_wins)}</td><td>${fmtD(r.delta_losses)}</td>
          <td>+${r.added}/-${r.removed}</td></tr>`).join("");
        diffBox.hidden = false;
        diffBox.innerHTML = `<div class="prog-head">
          <span><b>快照对比</b>（${esc(f.name)} → 当前）</span>
          <button type="button" class="cost-chip" id="closeDiff">收起</button>
        </div>
        <div class="train-stats">
          <span>总量 <b>${d.baseline_total}→${d.current_total}</b></span>
          <span>新增 <b>+${d.added_count}</b></span>
          <span>移除 <b>-${d.removed_count}</b></span>
          <span>平均ΔR <b>${fmtAvg(d.baseline_avg_credit_R)} → ${fmtAvg(d.current_avg_credit_R)}</b></span>
        </div>
        <table><thead><tr><th>周期</th><th>卡数</th><th>正向Δ</th><th>负向Δ</th><th>增/删</th></tr></thead><tbody>${trs}</tbody></table>`;
        $("closeDiff").onclick = () => { diffBox.hidden = true; };
      } catch { toast("文件不是有效的 JSON 经验卡快照"); }
    };

    const renderTrain = (st) => {
      if (!$("trainStatusText")) return;
      $("trainStatusText").textContent = st.phase_text || "等待启动";
      $("trainPct").textContent = `${Number(st.overall_pct || 0).toFixed(1)}%`;
      $("trainBarOverall").style.width = `${Math.min(100, Number(st.overall_pct || 0))}%`;
      $("trainBarEpisode").style.width = `${Math.min(100, Number(st.bar_pct || 0))}%`;
      $("trainStats").innerHTML = `
        <span>新增卡 <b>+${st.added_cards || 0}</b></span>
        <span>胜/负 <b>${st.wins || 0}/${st.losses || 0}</b></span>
        <span>净R <b>${Number(st.net_R || 0) >= 0 ? "+" : ""}${Number(st.net_R || 0).toFixed(2)}R</b></span>
        <span>Token <b>${((st.prompt_tokens || 0) + (st.completion_tokens || 0)).toLocaleString()}</b></span>
        <span>预计剩余 <b>${fmtEta(st.eta_s)}</b></span>`;
      const logEl = $("trainLog");
      if (st.logs && st.logs.length) {
        logEl.hidden = false;
        logEl.textContent = st.logs.slice(-12).join("\n");
        logEl.scrollTop = logEl.scrollHeight;
      } else {
        logEl.hidden = true;
      }
      $("startTrain").disabled = !!st.running;
      $("stopTrain").disabled = !st.running;
    };

    let lastCardsCount = -1;
    const pollTrain = async () => {
      if (!$("trainStatusText")) { if (trainTimer) { clearInterval(trainTimer); trainTimer = null; } return; }
      try {
        const res = await fetch("/api/train/status", { cache: "no-store" });
        const st = await res.json();
        renderTrain(st);
        if (st.added_cards !== lastCardsCount) {
          lastCardsCount = st.added_cards;
          load();
        }
        if (!st.running && trainTimer) {
          clearInterval(trainTimer); trainTimer = null;
          load();
        }
      } catch {}
    };
    const ensureTrainPoll = () => {
      if (!trainTimer) trainTimer = setInterval(pollTrain, 1200);
    };
    $("startTrain").onclick = async () => {
      const payload = {
        symbol: ($("trSym").value || CFG.symbol || "BTCUSDT").trim().toUpperCase(),
        interval: $("trTf").value,
        source: $("trSrc").value,
        decider: $("trDecider").value,
        mode: $("trMode").value,
        workers: parseInt($("trWorkers").value || "4", 10),
        days: parseInt($("trDays").value || "180", 10),
        episodes: parseInt($("trEps").value || "12", 10),
        fast_manage: $("trFast").checked,
        evolve: true,
      };
      const res = await fetch("/api/train/start", {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload),
      });
      const d = await res.json();
      if (!d.ok) { toast(d.error || "启动失败"); return; }
      renderTrain(d.status);
      ensureTrainPoll();
    };
    $("stopTrain").onclick = async () => {
      const res = await fetch("/api/train/stop", { method: "POST" });
      const d = await res.json();
      if (d.status) renderTrain(d.status);
    };
    load();
    pollTrain().then(() => {
      if ($("stopTrain") && !$("stopTrain").disabled) ensureTrainPoll();
    });
  }

  async function loadSettings(config) {
    const current = view;
    const cfg = config || await readView('/api/config');
    if (view !== current || !cfg || !matchesView(cfg)) return;
    CFG = cfg;
    const isBinance = isBinanceSource(CFG.source);
    const isFutures = CFG.source === "binance";
    const isMT5 = CFG.source === "mt5";
    const sourceHint = isFutures ? "币安合约（U 本位永续）公开行情，无需 API Key。"
      : isBinance ? "默认使用币安官方现货公共行情端点直连，无需 API Key 或代理。"
      : isMT5 ? "MT5 读取本机已登录的终端；取不到行情时不会回退到币安。"
      : "TradingView 使用匿名行情，需安装 tvDatafeed。部分品种可能延迟或不可用。";
    const symbolHint = isBinance ? `输入币安${isFutures ? "合约" : "现货"}代码（如 ${isFutures ? "BTCUSDT" : "ETHUSDT"}）。`
      : isMT5 ? "可填 XAUUSD 自动匹配经纪商后缀；多个匹配时请填完整名称，如 XAUUSD.E。"
      : "按 交易所:品种 输入，如 OANDA:XAUUSD 或 NASDAQ:AAPL。";
    const auxDisabled = isBinance ? "" : "disabled";
    const assistSwitch = (id, name, checked, available, restriction) => available
      ? `<label class="switch"><input type="checkbox" id="${id}" aria-label="${name}" ${checked ? "checked" : ""}><span class="slider"></span></label>`
      : `<button type="button" class="switch assist-gate" id="${id}" aria-label="${name}（${restriction}）" aria-haspopup="dialog"><span class="slider" aria-hidden="true"></span></button>`;
    const sa = CFG.sources.map(([v, t]) => `<option value="${v}">${t}</option>`).join("");
    const iv = CFG.intervals.map(x => `<option value="${x}">${x}</option>`).join("");
    const symbolOptions = CFG.presets.map(x => `<option value="${esc(x)}"></option>`).join("");
    $("tab-settings").innerHTML = `
      ${activeId ? `<div class="set-hint">当前市场：${esc(sourceNames[CFG.source] || CFG.source)} · ${esc(CFG.symbol)} · ${esc(CFG.interval)}。品种和周期设置只修改此市场。</div>` : ''}
      <div class="card"><div class="card-h"><span class="card-t">ASSIST · AI 辅助数据</span>
        <span class="muted small">仅币安可用</span></div>
        <div class="settings-item">
          <div class="set-row"><label>用订单流/期权数据辅助Ai判断</label>
            ${assistSwitch("setOF", "用订单流和期权数据辅助 AI 判断", CFG.orderflow, isBinance, "仅币安可用")}</div>
          <div class="set-hint">现货和合约模式都可开启。数据来自同品种的币安合约及期权接口，包括持仓量、主动买卖比、多空比和期权墙/IV。现货模式下仅作辅助参考，不改变主图行情；取不到的部分自动跳过。</div>
        </div>
        <div class="settings-item">
          <div class="set-row"><label>用挂单热力图/成交量分布图辅助Ai判断</label>
            ${assistSwitch("setHeatAI", "用挂单热力图和成交量分布辅助 AI 判断", CFG.heat_ai, isBinance, "仅币安可用")}</div>
          <div class="set-hint">勾选后，把挂单热力图和成交量分布变成数字发给 AI：挂单墙（含已持续多久、较前 5 分钟的变化）、现价上下 1 个 ATR 内的买卖挂单量比，以及成交量分布（POC、价值区、现价位置、高/低成交量价位）。和上面的开关各管各的；图上显不显示由下面"图上显示"管。</div>
        </div>
      </div>

      <div class="card"><div class="card-h"><span class="card-t">SOURCE · 数据源</span></div>
        <div class="set-row"><label for="setSource">数据源</label><select class="sel source-control" id="setSource">${sa}</select></div>
        <div class="set-hint">${sourceHint}</div></div>

      <div class="card"><div class="card-h"><span class="card-t">MARKET · 品种与周期</span></div>
        <form class="set-row" id="symbolForm">
          <label for="setSym">品种</label>
          <input class="txt" id="setSym" list="symbolOptions" maxlength="${isBinance ? 20 : 64}" autocomplete="off" spellcheck="false" required style="flex:1;min-width:0">
          <datalist id="symbolOptions">${symbolOptions}</datalist>
          <button type="submit" class="icon-btn" id="applySymbol">应用并决策</button>
        </form>
        <div class="set-row"><label>当前周期</label><select class="sel w" id="setTf">${iv}</select></div>
        <div class="set-row"><label>大周期</label><span class="set-val" id="setHigh">${CFG.high_interval}（自动）</span></div>
        <div class="set-hint settings-footer">可选常用品种，也可手动${symbolHint}切换市场会结束当前模拟局。「应用并决策」可在等待区间时提前决策，通过校验后创建模拟挂单，后续触价才成交。暂停、跳过或本根已处理时不重复执行。</div></div>

      <div class="card experience-cards"><div class="card-h"><span class="card-t">CARDS · 经验卡库与进化</span>
        <div style="display:flex;gap:4px;flex-wrap:wrap">
          <button type="button" class="icon-btn" id="exportCards" title="导出 JSON 快照备份">导出</button>
          <button type="button" class="icon-btn" id="importCardsBtn" title="导入 JSON 合并">导入</button>
          <button type="button" class="icon-btn" id="diffCardsBtn" title="选择历史导出 JSON 与当前卡库对比差异">对比</button>
          <input type="file" id="importCardsFile" accept=".json,application/json" hidden>
          <input type="file" id="diffCardsFile" accept=".json,application/json" hidden>
          <button type="button" class="icon-btn" id="refreshCards">刷新</button>
        </div></div>
        <div id="cardsSummary" class="cards-summary" role="status">正在读取经验卡…</div>
        <div id="cardDiffBox" class="diff-box" hidden></div>
        <div id="cardBrowserBox" class="card-browser-box" hidden></div>
        <div class="train-box">
          <div class="train-title"><span>一键历史回测积累经验卡</span><b id="trainPct" class="mono">0.0%</b></div>
          <div class="train-grid">
            <label>品种<input class="txt" id="trSym" value="${esc(isBinance ? CFG.symbol : "BTCUSDT")}"></label>
            <label>数据源<select class="sel" id="trSrc"><option value="binance_spot">币安现货</option><option value="binance">币安合约</option></select></label>
            <label>周期<select class="sel" id="trTf">${iv}</select></label>
            <label>决策器<select class="sel" id="trDecider"><option value="ai">真实 LLM（进化）</option><option value="dummy">假 AI（零成本验证）</option></select></label>
            <label>抽样策略<select class="sel" id="trMode"><option value="balanced">补齐短板（推荐）</option><option value="walkforward">时间顺序</option><option value="random">随机抽样</option></select></label>
            <label>并发线程<input class="txt" id="trWorkers" type="number" min="1" max="8" value="4"></label>
            <label>回溯天数<input class="txt" id="trDays" type="number" min="7" max="365" value="180"></label>
            <label>训练局数<input class="txt" id="trEps" type="number" min="1" max="200" value="12"></label>
          </div>
          <label style="display:flex;align-items:center;gap:6px;font-size:11px;color:var(--muted);margin-bottom:6px;cursor:pointer">
            <input type="checkbox" id="trFast"> 极速冷启动（持仓平稳段降频唤醒，默认关闭以保 100% 逐根高精度）
          </label>
          <div class="prog-head"><span id="trainStatusText">等待启动</span></div>
          <div class="prog-track"><div class="prog-fill" id="trainBarOverall"></div></div>
          <div class="prog-track sm" style="margin-top:4px"><div class="prog-fill win" id="trainBarEpisode"></div></div>
          <div class="train-stats" id="trainStats"></div>
          <div class="train-log" id="trainLog" hidden></div>
          <div class="set-row settings-actions" style="justify-content:flex-end;gap:8px;margin-top:8px">
            <button type="button" class="icon-btn" id="stopTrain" disabled>停止</button>
            <button type="button" class="icon-btn" id="startTrain">开始积累</button>
          </div>
        </div>
      </div>

      <div class="card"><div class="card-h"><span class="card-t">MODEL · 模型（OpenAI 兼容）</span>
        <span class="muted small" id="modelModeBadge">${CFG.model && CFG.model.is_custom ? "Web 自定义" : (CFG.model && CFG.model.env_configured ? "环境变量/.env" : "未配置 Key")}</span></div>
        <div class="set-row"><label>API URL</label>
          <input class="txt w" id="setBase" placeholder="https://api.openai.com/v1" value="${esc(CFG.model ? CFG.model.base : "")}"></div>
        <div class="set-row"><label>模型名</label>
          <input class="txt w" id="setModel" placeholder="如 gpt-4o-mini / deepseek-chat" value="${esc(CFG.model ? CFG.model.model : "")}"></div>
        <div class="set-row"><label>API Key</label>
          <input class="txt w" id="setKey" type="password" autocomplete="off"
                 placeholder="${CFG.model && CFG.model.has_key ? esc(CFG.model.key_mask) + "（留空=不改）" : "填入你的 API Key"}"></div>
        <div class="set-row"><label>思考强度</label>
          <select class="sel w" id="setEffort">
            <option value="">默认（不传参数）</option>
            <option value="low">low（推荐，防深度模型过度思考）</option>
            <option value="minimal">minimal（极简思考，最快）</option>
            <option value="medium">medium（中等思考）</option>
            <option value="off">off（尝试关闭思考链）</option>
          </select></div>
        <div class="set-row"><label>最大输出 Token</label>
          <input class="txt w" id="setMaxTok" type="number" min="0" step="512" value="${CFG.model ? (CFG.model.max_tokens || 0) : 0}" placeholder="0 = 不限制"></div>
        <div class="set-row settings-actions" style="flex-wrap:wrap;gap:8px">
          <button type="button" class="icon-btn" id="testModel">测试连接</button>
          <span class="muted small" id="modelMsg" role="status" style="margin-left:auto"></span>
          <button class="icon-btn" id="saveModel">
            <svg viewBox="0 0 24 24"><path d="M5 13l4 4L19 7"/></svg>保存模型</button></div>
        <div class="set-hint settings-footer">支持任意标准 OpenAI 兼容接口（OpenAI / DeepSeek / OpenRouter / Gemini / Ollama 等），直连不经过任何隐藏路由。留空可回退到 .env / 环境变量。切换地址时请填写对应 Key；Key 仅保存在本地。</div></div>

      <div class="card"><div class="card-h"><span class="card-t">EXEC · 币安合约实盘 / 测试网</span>
        <span class="exec-badge ${esc((CFG.exec && CFG.exec.mode) || "paper")}" id="execModeBadge">${((CFG.exec && CFG.exec.mode) || "paper").toUpperCase()}</span></div>
        <div class="set-row"><label>执行模式</label>
          <select class="sel w" id="exMode">
            <option value="paper">纯模拟（paper · 不发单）</option>
            <option value="testnet">币安合约测试网（testnet）</option>
            <option value="live">币安实盘合约（live · 真实资金）</option>
          </select></div>
        <div id="exLiveConfirmWrap" class="exec-warn" hidden>
          <div>⚠️ 即将启用 <b>真实资金实盘合约</b>！请确认已在测试网充分验证，且 API <b>未开启提币权限</b>。</div>
          <input class="txt" id="exConfirmLive" style="width:100%;margin-top:6px" placeholder="输入 ENABLE_LIVE_TRADING 确认开启实盘">
        </div>
        <div class="train-grid" style="margin-top:6px">
          <label>单笔风险 (USDT)<input class="txt" id="exRisk" type="number" min="1" step="1" value="${CFG.exec ? CFG.exec.risk_usdt : 10}"></label>
          <label>最大名义仓位 (U)<input class="txt" id="exMaxNotional" type="number" min="10" step="10" value="${CFG.exec ? CFG.exec.max_notional_usdt : 200}"></label>
          <label>杠杆倍数 (1-20x)<input class="txt" id="exLev" type="number" min="1" max="20" value="${CFG.exec ? CFG.exec.leverage : 3}"></label>
          <label>日亏熔断 (U,0不限)<input class="txt" id="exMaxLoss" type="number" min="0" step="5" value="${CFG.exec ? CFG.exec.max_daily_loss_usdt : 30}"></label>
          <label>保证金模式<select class="sel" id="exMargin"><option value="ISOLATED">逐仓 ISOLATED</option><option value="CROSSED">全仓 CROSSED</option></select></label>
          <label>止损触发价<select class="sel" id="exWorkType"><option value="CONTRACT_PRICE">最新成交价</option><option value="MARK_PRICE">标记价格</option></select></label>
        </div>
        <details class="blk" style="margin-top:6px"><summary>API 密钥配置（Testnet 与 Live 严格分离）</summary>
          <div style="padding:8px;display:grid;gap:6px">
            <div class="set-row"><label>Testnet Key</label>
              <input class="txt w" id="exTestKey" type="password" autocomplete="off" placeholder="${CFG.exec && CFG.exec.testnet_configured ? esc(CFG.exec.testnet_key_mask) + "（留空=不改）" : "测试网 API Key"}"></div>
            <div class="set-row"><label>Testnet Secret</label>
              <input class="txt w" id="exTestSec" type="password" autocomplete="off" placeholder="${CFG.exec && CFG.exec.testnet_configured ? "已配置（留空=不改）" : "测试网 API Secret"}"></div>
            <div class="set-row"><label>Live Key</label>
              <input class="txt w" id="exLiveKey" type="password" autocomplete="off" placeholder="${CFG.exec && CFG.exec.live_configured ? esc(CFG.exec.live_key_mask) + "（留空=不改）" : "实盘 API Key"}"></div>
            <div class="set-row"><label>Live Secret</label>
              <input class="txt w" id="exLiveSec" type="password" autocomplete="off" placeholder="${CFG.exec && CFG.exec.live_configured ? "已配置（留空=不改）" : "实盘 API Secret"}"></div>
          </div>
        </details>
        <div class="set-row settings-actions" style="flex-wrap:wrap;gap:6px;margin-top:8px">
          <button type="button" class="icon-btn" id="exTestBtn">测试连通性</button>
          <button type="button" class="icon-btn" id="exRefreshBtn">刷新对账</button>
          <button type="button" class="icon-btn" id="exSaveBtn" style="margin-left:auto">保存执行设置</button>
        </div>
        <div class="set-hint" id="exMsg" role="status" hidden></div>
        <div id="exStatusBox" class="exec-status-box">正在读取交易所账户状态…</div>
        <div class="set-row settings-actions" style="justify-content:flex-end;margin-top:8px">
          <button type="button" class="icon-btn exec-kill" id="exKillBtn">紧急全撤 + 市价平仓 + 切回模拟</button>
        </div>
        <div class="set-hint settings-footer">仓位按 <code>min(单笔风险/|入场-止损|, 最大名义仓位/入场价)</code> 自动计算并对齐交易所步长；成交后自动挂 <code>SL(closePosition)</code> + <code>TP1半仓</code> + <code>TP2剩半仓</code>。建议在币安合约（<code>binance</code> 数据源）模式下运行。</div></div>

      <div class="card"><div class="card-h"><span class="card-t">TOKEN · 用量与预算熔断</span>
        <span class="muted small" id="budgetStatusBadge">${CFG.budget && CFG.budget.exceeded ? "已触发熔断" : (CFG.budget ? CFG.budget.date : "")}</span></div>
        <div id="budgetMeter"></div>
        <div class="train-grid" style="margin-top:8px">
          <label>输入单价 ($/1M)<input class="txt" id="bInPrice" type="number" step="0.01" min="0" value="${CFG.budget ? CFG.budget.input_price_per_1m : 0.15}"></label>
          <label>输出单价 ($/1M)<input class="txt" id="bOutPrice" type="number" step="0.01" min="0" value="${CFG.budget ? CFG.budget.output_price_per_1m : 0.6}"></label>
          <label>日 Token 上限(0不限)<input class="txt" id="bTokLim" type="number" step="10000" min="0" value="${CFG.budget ? CFG.budget.daily_token_limit : 0}"></label>
          <label>日费用上限 $(0不限)<input class="txt" id="bCostLim" type="number" step="0.5" min="0" value="${CFG.budget ? CFG.budget.daily_cost_limit_usd : 0}"></label>
        </div>
        <div class="set-row settings-actions" style="justify-content:flex-end;gap:8px">
          <button type="button" class="icon-btn" id="resetBudget">清零今日</button>
          <button type="button" class="icon-btn" id="saveBudget">保存预算</button>
        </div>
      </div>

      <div class="card"><div class="card-h"><span class="card-t">RULES · 规则与成本参数</span></div>
        <div class="settings-item">
          <div class="set-row"><label>止损风控策略</label>
            <select class="sel w" id="setRrPolicy">
              <option value="preserve_sl">保护结构止损（推荐）</option>
              <option value="clamp_sl">旧版强锁 1.0~1.5 挪止损</option>
            </select></div>
          <div class="set-hint">「保护结构止损」绝不篡改 AI 给出的 K 线结构止损，盈亏比不足 1.0 时打回重挑，高盈亏比好单不被强行拉宽止损。</div>
        </div>
        <div class="settings-item">
          <div class="set-row"><label for="setFocusedSeed">精简周期 Seed（省 ~45% Token）</label>
            <label class="switch"><input type="checkbox" id="setFocusedSeed" ${CFG.focused_seed !== false ? "checked" : ""}><span class="slider"></span></label></div>
          <div class="set-hint">decide 阶段仅注入通用 3 份资料 + 当前周期 1 份，大幅降低每根 K 线的输入 Token 消耗。</div>
        </div>
        <div class="settings-item">
          <div class="set-row"><label>TP1 最小盈利</label>
            <div class="stepper"><button data-f="min_tp1_atr" data-d="-0.5">−</button>
            <b id="vMinTp1">${CFG.min_tp1_atr}</b><span>ATR</span>
            <button data-f="min_tp1_atr" data-d="0.5">+</button></div></div>
          <div class="set-hint">AI 给的 TP1 不到这么多 ATR，程序打回让它重挑，最多 ${CFG.min_tp1_retry} 次。<span id="hintTp1Pts" class="pts"></span></div>
        </div>
        <div class="settings-item">
          <div class="set-row"><label>区间宽度</label>
            <div class="stepper"><button data-f="atr_mult" data-d="-0.25">−</button>
            <b id="vAtr">${CFG.atr_mult}</b><span>ATR</span>
            <button data-f="atr_mult" data-d="0.25">+</button></div></div>
          <div class="set-hint">支撑/阻力各上下加减这么多 ATR 形成区间带。<span id="hintZonePts" class="pts"></span></div>
        </div>
        <div class="settings-item">
          <div class="set-row"><label>每侧发经验卡</label>
            <div class="stepper"><button data-f="cards_per_side" data-d="-5">−</button>
            <b id="vCards">${CFG.cards_per_side}</b><span>张</span>
            <button data-f="cards_per_side" data-d="5">+</button></div></div>
          <div class="set-hint">每次决策的正向、负向案例各自上限。建议 5~15 张以平衡成本与上下文注意力。</div>
        </div>
        <div class="settings-item">
          <div class="set-row"><label>模拟交易成本（bp = 0.01%）</label></div>
          <div class="cost-presets">
            <button type="button" class="cost-chip" data-cost="0,0,0">零成本</button>
            <button type="button" class="cost-chip" data-cost="0.5,1.5,4.0">币安合约 Taker</button>
            <button type="button" class="cost-chip" data-cost="0.5,1.0,2.0">币安合约 Maker</button>
            <button type="button" class="cost-chip" data-cost="1.0,2.0,10.0">币安现货 0.1%</button>
          </div>
          <div class="mini-grid">
            <label>点差 bp<input class="txt" id="cSpread" type="number" step="0.5" min="0" value="${CFG.spread_bps || 0}"></label>
            <label>滑点 bp<input class="txt" id="cSlip" type="number" step="0.5" min="0" value="${CFG.slippage_bps || 0}"></label>
            <label>手续费 bp<input class="txt" id="cComm" type="number" step="0.5" min="0" value="${CFG.commission_bps || 0}"></label>
          </div>
          <div class="set-row settings-actions" style="justify-content:flex-end;margin-top:6px">
            <button type="button" class="icon-btn" id="saveCosts">保存成本</button>
          </div>
        </div>
      </div>

      <div class="card"><div class="card-h"><span class="card-t">CHART · 图上显示</span></div>
        <div class="set-row"><label>副图显示</label>
          <select class="sel w" id="setSub">
            <option value="vol">成交量</option><option value="htf">大周期 K 线</option></select></div>
        <div class="set-hint">主图下面那一格。默认成交量；也可以换成大周期（${CFG.high_interval}）K 线看大方向。只改显示，不影响 AI。</div></div>

      <div class="card"><div class="card-h"><span class="card-t">CHART · 图上叠加</span><span class="muted small">仅币安可用</span></div>
        <div class="settings-item">
          <div class="set-row"><label for="setHeat">挂单热力图</label>
            <label class="switch"><input type="checkbox" id="setHeat" aria-describedby="setHeatHint" ${isBinance && showHeat ? "checked" : ""} ${auxDisabled}><span class="slider"></span></label></div>
          <div class="set-hint" id="setHeatHint">画在 K 线下面。青色是买单，红色是卖单，越亮挂单越多。币安不给历史挂单，从服务启动那刻起攒；只覆盖现价附近。</div>
        </div>
        <div class="settings-item">
          <div class="set-row"><label for="setVP">成交量分布</label>
            <label class="switch"><input type="checkbox" id="setVP" aria-describedby="setVPHint" ${isBinance && showVP ? "checked" : ""} ${auxDisabled}><span class="slider"></span></label></div>
          <div class="set-hint" id="setVPHint">靠右的紫色横条，近 72 小时，按 1 分钟 K 线估算。金色虚线是 POC（成交最多的价位），亮条是 70% 价值区。</div>
        </div>
      </div>

      <details class="blk"><summary>查看最近一次发给 AI 的内容</summary>
        <div style="padding:8px"><button class="icon-btn" id="traceBtn2">
          <svg viewBox="0 0 24 24"><path d="M20 12a8 8 0 1 1-2.3-5.7"/><path d="M20 4v5h-5"/></svg>加载</button>
          <div id="traceBody" class="muted small" style="margin-top:8px">点"加载"查看</div></div>
      </details>

      <div class="card"><div class="card-h"><span class="card-t">NOTIFY · 通知中心</span>
        <span class="muted small" id="feishuStatus">${CFG.feishu_configured ? "飞书已配" : "飞书未配"}</span></div>
        <div class="set-row"><label for="setFeishu">飞书 Webhook</label>
          <input class="txt w" id="setFeishu" type="password" autocomplete="off" spellcheck="false"
                 placeholder="https://open.feishu.cn/open-apis/bot/v2/hook/…"></div>
        <div class="set-row settings-actions" style="justify-content:flex-end;flex-wrap:wrap;gap:8px">
          <button class="icon-btn" id="clearFeishu" ${CFG.feishu_configured ? "" : "disabled"}>关闭飞书</button>
          <button class="icon-btn" id="saveFeishu">保存飞书</button>
          <button type="button" class="icon-btn" id="testFeishu" ${CFG.feishu_configured ? "" : "disabled"}>测试飞书</button></div>
        <div class="set-hint" id="feishuTestResult" role="status" hidden></div>
        <hr style="border:0;border-top:1px solid rgba(255,255,255,.07);margin:10px 0">
        <div class="set-row"><label>推送级别</label>
          <select class="sel w" id="nLevel">
            <option value="all">全部事件（挂单/成交/改单/平仓）</option>
            <option value="fills_and_exits">仅成交与平仓</option>
            <option value="exits_only">仅平仓与半仓止盈</option>
          </select></div>
        <div class="set-row"><label>Telegram Token</label>
          <input class="txt w" id="nTgToken" type="password" autocomplete="off" placeholder="${CFG.notify && CFG.notify.telegram_configured ? esc(CFG.notify.telegram_token_mask) + "（留空=不改）" : "123456:ABC..."}"></div>
        <div class="set-row"><label>Telegram ChatID</label>
          <input class="txt w" id="nTgChat" value="${esc(CFG.notify ? CFG.notify.telegram_chat_id : "")}" placeholder="用户或群组 Chat ID"></div>
        <div class="set-row"><label>Discord Webhook</label>
          <input class="txt w" id="nDiscord" type="password" autocomplete="off" placeholder="${CFG.notify && CFG.notify.discord_configured ? "已配置（留空=不改）" : "https://discord.com/api/webhooks/…"}"></div>
        <div class="set-row"><label>企业微信 Webhook</label>
          <input class="txt w" id="nWecom" type="password" autocomplete="off" placeholder="${CFG.notify && CFG.notify.wecom_configured ? "已配置（留空=不改）" : "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=…"}"></div>
        <div class="set-row"><label>通用 HTTPS Hook</label>
          <input class="txt w" id="nCustom" type="password" autocomplete="off" placeholder="${CFG.notify && CFG.notify.custom_configured ? "已配置（留空=不改）" : "https://example.com/hook"}"></div>
        <div class="set-row settings-actions" style="justify-content:flex-end;flex-wrap:wrap;gap:8px">
          <button type="button" class="icon-btn" id="saveNotify">保存多通道</button>
          <button type="button" class="icon-btn" id="testNotify">测试多通道</button>
        </div>
        <div class="set-hint" id="notifyTestResult" role="status" hidden></div>
        <div class="set-hint settings-footer">支持飞书、Telegram、Discord、企业微信与通用 JSON Webhook 同时推送，凭据仅保存在本地。</div></div>`;

    if ($("trSrc")) $("trSrc").value = isBinance ? CFG.source : "binance_spot";
    if ($("trTf")) $("trTf").value = CFG.interval;
    if ($("setEffort")) $("setEffort").value = (CFG.model && CFG.model.reasoning_effort) || "";
    if ($("setRrPolicy")) $("setRrPolicy").value = CFG.rr_policy || "preserve_sl";
    if ($("nLevel")) $("nLevel").value = (CFG.notify && CFG.notify.level) || "all";
    if ($("exMode") && CFG.exec) {
      $("exMode").value = CFG.exec.mode || "paper";
      $("exMargin").value = CFG.exec.margin_type || "ISOLATED";
      $("exWorkType").value = CFG.exec.working_type || "CONTRACT_PRICE";
    }
    const updateLiveConfirmVis = () => {
      const need = $("exMode").value === "live" && (!CFG.exec || CFG.exec.mode !== "live");
      $("exLiveConfirmWrap").hidden = !need;
    };
    $("exMode").onchange = updateLiveConfirmVis;
    updateLiveConfirmVis();

    const loadExecStatus = async () => {
      const box = $("exStatusBox");
      if (!box) return;
      try {
        const res = await fetch(`/api/exec/status?symbol=${encodeURIComponent(CFG.symbol || "BTCUSDT")}`, { cache: "no-store" });
        const d = await res.json();
        if (!box.isConnected) return;
        const c = d.config || {};
        const badge = $("execModeBadge");
        if (badge) { badge.textContent = (c.mode || "paper").toUpperCase(); badge.className = `exec-badge ${c.mode || "paper"}`; }
        if (c.mode === "paper") {
          const logs = (d.logs || []).slice(-5).map(l => `${l.time} [${l.action}] ${l.detail}`).join("\n");
          box.innerHTML = `<div class="muted small">当前为 <b>纯模拟模式（paper）</b>，不会向交易所发单。先填好 Testnet 密钥并测试连通性即可切换测试网。</div>`
            + (logs ? `<div class="train-log">${esc(logs)}</div>` : "");
          return;
        }
        if (d.error) {
          box.innerHTML = `<div class="exec-warn">账户同步失败：${esc(d.error)}</div>`;
          return;
        }
        const a = d.account || {}, p = d.position || {}, orders = d.open_orders || [];
        const pnlColor = (a.total_unrealized_pnl || 0) >= 0 ? "var(--up)" : "var(--down)";
        const posTxt = p.abs_qty > 0
          ? `${p.side === "buy" ? "多" : "空"} ${p.abs_qty} @ ${p.entry_price}（未实现 ${Number(p.unrealized_pnl || 0) >= 0 ? "+" : ""}${Number(p.unrealized_pnl || 0).toFixed(2)}U）`
          : "空仓";
        const logs = (d.logs || []).slice(-6).map(l => `${l.time} ${l.ok ? "✓" : "✗"} [${l.action}] ${l.detail}`).join("\n");
        box.innerHTML = `
          <div class="train-stats" style="margin-top:0">
            <span>钱包 <b>${Number(a.total_wallet_balance || 0).toFixed(2)}U</b></span>
            <span>可用 <b>${Number(a.available_balance || 0).toFixed(2)}U</b></span>
            <span>浮盈 <b style="color:${pnlColor}">${Number(a.total_unrealized_pnl || 0) >= 0 ? "+" : ""}${Number(a.total_unrealized_pnl || 0).toFixed(2)}U</b></span>
            <span>当日估算 <b>${Number(c.daily_realized_pnl_usdt || 0) >= 0 ? "+" : ""}${Number(c.daily_realized_pnl_usdt || 0).toFixed(2)}U</b></span>
          </div>
          <div class="muted small" style="margin-top:5px">交易所 ${esc(CFG.symbol)} 持仓：<b>${esc(posTxt)}</b> · 当前挂单 <b>${orders.length}</b> 笔${c.daily_loss_tripped ? ' · <b style="color:#ff8da3">已触发日亏熔断</b>' : ""}</div>
          ${logs ? `<div class="train-log">${esc(logs)}</div>` : ""}`;
      } catch {
        if (box.isConnected) box.innerHTML = `<div class="muted small">读取交易所状态失败。</div>`;
      }
    };
    $("exRefreshBtn").onclick = loadExecStatus;
    $("exSaveBtn").onclick = async () => {
      const msg = $("exMsg"); msg.hidden = false; msg.textContent = "保存中…";
      const payload = {
        mode: $("exMode").value,
        confirm_live: ($("exConfirmLive").value || "").trim(),
        risk_usdt: parseFloat($("exRisk").value || "10"),
        max_notional_usdt: parseFloat($("exMaxNotional").value || "200"),
        leverage: parseInt($("exLev").value || "3", 10),
        max_daily_loss_usdt: parseFloat($("exMaxLoss").value || "30"),
        margin_type: $("exMargin").value,
        working_type: $("exWorkType").value,
        testnet_api_key: $("exTestKey").value.trim(),
        testnet_api_secret: $("exTestSec").value.trim(),
        live_api_key: $("exLiveKey").value.trim(),
        live_api_secret: $("exLiveSec").value.trim(),
      };
      const res = await fetch("/api/exec/config", {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload),
      });
      const d = await res.json();
      if (!d.ok) {
        msg.textContent = d.error || "保存失败";
        if (CFG.exec) { $("exMode").value = CFG.exec.mode; syncSelect($("exMode")); }
        updateLiveConfirmVis();
        return;
      }
      CFG.exec = d.config;
      $("exTestKey").value = $("exTestSec").value = $("exLiveKey").value = $("exLiveSec").value = $("exConfirmLive").value = "";
      updateLiveConfirmVis();
      msg.textContent = `已保存（当前模式：${d.config.mode.toUpperCase()}）`;
      loadExecStatus();
    };
    $("exTestBtn").onclick = async () => {
      const msg = $("exMsg"); msg.hidden = false;
      const targetMode = $("exMode").value === "live" ? "live" : "testnet";
      msg.textContent = `正在测试 ${targetMode.toUpperCase()} 连通性与签名…`;
      const res = await fetch("/api/exec/test", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ mode: targetMode }),
      });
      const d = await res.json();
      if (d.ok) {
        msg.textContent = `${d.mode.toUpperCase()} 连接成功（${d.latency_ms}ms，余额 ${Number(d.account.total_wallet_balance).toFixed(2)} USDT）`;
        loadExecStatus();
      } else {
        msg.textContent = `连接失败：${d.error || "未知错误"}`;
      }
    };
    $("exKillBtn").onclick = async () => {
      if (!confirm(`确定立即执行紧急熔断？将切回纯模拟模式，并撤销 ${CFG.symbol} 全部挂单、市价平掉交易所剩余持仓！`)) return;
      const msg = $("exMsg"); msg.hidden = false; msg.textContent = "正在执行紧急全撤与平仓…";
      const res = await fetch("/api/exec/emergency-close", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ symbol: CFG.symbol }),
      });
      const d = await res.json();
      msg.textContent = d.ok ? (d.detail || "已切回模拟模式") : (d.error || "执行异常");
      if (CFG.exec) CFG.exec.mode = "paper";
      $("exMode").value = "paper"; syncSelect($("exMode"));
      updateLiveConfirmVis();
      loadExecStatus();
    };
    loadExecStatus();

    const renderBudget = (b) => {
      const box = $("budgetMeter");
      if (!box || !b) return;
      const tokPct = b.daily_token_limit > 0 ? Math.min(100, b.total_tokens / b.daily_token_limit * 100) : 0;
      const costPct = b.daily_cost_limit_usd > 0 ? Math.min(100, b.estimated_cost_usd / b.daily_cost_limit_usd * 100) : 0;
      const pct = Math.max(tokPct, costPct);
      const hasLim = b.daily_token_limit > 0 || b.daily_cost_limit_usd > 0;
      box.innerHTML = `
        <div class="prog-head">
          <span>今日 <b>${b.total_tokens.toLocaleString()}</b> tok（${b.calls} 次）</span>
          <b>$${Number(b.estimated_cost_usd || 0).toFixed(4)}</b>
        </div>
        ${hasLim ? `<div class="prog-track sm"><div class="prog-fill ${pct >= 85 ? "warn" : ""}" style="width:${pct.toFixed(1)}%"></div></div>` : `<div class="muted small">未设置每日熔断上限（填 0 表示不限制）</div>`}`;
      const badge = $("budgetStatusBadge");
      if (badge) badge.textContent = b.exceeded ? "已触发熔断" : b.date;
    };
    renderBudget(CFG.budget);
    $("saveBudget").onclick = async () => {
      const r = await postCfg({ budget: {
        input_price_per_1m: parseFloat($("bInPrice").value || "0"),
        output_price_per_1m: parseFloat($("bOutPrice").value || "0"),
        daily_token_limit: parseInt($("bTokLim").value || "0", 10),
        daily_cost_limit_usd: parseFloat($("bCostLim").value || "0"),
      }});
      if (r && r.config) { CFG = r.config; renderBudget(CFG.budget); toast("预算配置已保存"); }
    };
    $("resetBudget").onclick = async () => {
      const res = await fetch("/api/budget/reset", { method: "POST" });
      const d = await res.json();
      if (d.ok) { CFG.budget = d.budget; renderBudget(d.budget); toast("今日用量已清零"); }
    };
    $("setRrPolicy").onchange = async () => {
      const r = await postCfg({ rr_policy: $("setRrPolicy").value });
      if (r) CFG = r.config;
    };
    $("setFocusedSeed").onchange = async () => {
      const r = await postCfg({ focused_seed: $("setFocusedSeed").checked });
      if (r) CFG = r.config;
    };
    $("tab-settings").querySelectorAll(".cost-chip[data-cost]").forEach(btn => {
      btn.onclick = () => {
        const [sp, sl, cm] = btn.dataset.cost.split(",");
        $("cSpread").value = sp; $("cSlip").value = sl; $("cComm").value = cm;
      };
    });
    $("saveCosts").onclick = async () => {
      const r = await postCfg({
        spread_bps: parseFloat($("cSpread").value || "0"),
        slippage_bps: parseFloat($("cSlip").value || "0"),
        commission_bps: parseFloat($("cComm").value || "0"),
      });
      if (r) { CFG = r.config; toast("交易成本参数已保存"); }
    };
    $("saveNotify").onclick = async () => {
      const payload = { level: $("nLevel").value, telegram_chat_id: $("nTgChat").value.trim() };
      if ($("nTgToken").value.trim()) payload.telegram_bot_token = $("nTgToken").value.trim();
      if ($("nDiscord").value.trim()) payload.discord_webhook_url = $("nDiscord").value.trim();
      if ($("nWecom").value.trim()) payload.wecom_webhook_url = $("nWecom").value.trim();
      if ($("nCustom").value.trim()) payload.custom_webhook_url = $("nCustom").value.trim();
      const r = await postCfg({ notify: payload });
      if (r && r.config) {
        CFG = r.config;
        $("nTgToken").value = $("nDiscord").value = $("nWecom").value = $("nCustom").value = "";
        toast("多通道通知配置已保存");
      }
    };
    $("testNotify").onclick = async () => {
      const box = $("notifyTestResult"); box.hidden = false; box.textContent = "正在发送多通道测试…";
      try {
        const res = await fetch("/api/notify/test", {
          method: "POST", headers: { "Content-Type": "application/json" }, body: "{}",
        });
        const d = await res.json();
        if (d.ok) {
          box.textContent = "全部已配置通道发送成功：" + Object.keys(d.channels || {}).join(" / ");
        } else {
          box.textContent = d.error || ("部分通道失败：" + JSON.stringify(d.channels || {}));
        }
      } catch (e) { box.textContent = "测试请求失败：" + (e.message || e); }
    };

    $("setSource").value = CFG.source; $("setSym").value = CFG.symbol; $("setTf").value = CFG.interval;
    const applyMarket = async (body) => {
      const controls = [$("setSource"), $("setSym"), $("applySymbol"), $("setTf")];
      controls.forEach(el => { el.disabled = true; });
      const r = await postCfg(body);
      if (current !== view || !controls[0].isConnected) return;
      await loadSettings(r ? r.config : CFG);
    };
    $("setSource").onchange = ({ target: select }) => {
      const source = select.value;
      if (!isBinanceSource(CFG.source) || isBinanceSource(source)) return applyMarket({ source });
      const dialog = $("leaveBinanceDialog");
      $("leaveBinanceTarget").textContent = select.selectedOptions[0].textContent;
      select.value = CFG.source; syncSelect(select); // 保留原选择，取消或 Esc 均不提交设置。
      $("keepBinance").onclick = () => dialog.close();
      $("confirmLeaveBinance").onclick = () => {
        dialog.close();
        select.value = source; syncSelect(select);
        return applyMarket({ source });
      };
      dialog.showModal();
    };
    $("symbolForm").onsubmit = (e) => {
      e.preventDefault();
      if ($("applySymbol").disabled) return;
      const input = $("setSym");
      let symbol = input.value.trim();
      if (!symbol) { toast("请输入品种代码"); input.focus(); return; }
      if (!isMT5) symbol = symbol.toUpperCase();
      input.value = symbol;
      return applyMarket({ symbol, analyze_now: true });
    };
    $("setTf").onchange = () => applyMarket({ interval: $("setTf").value });
    $("tab-settings").querySelectorAll(".stepper button").forEach(b => b.onclick = async () => {
      const f = b.dataset.f, d = parseFloat(b.dataset.d);
      const cur = Number(CFG[f]) + d;
      const r = await postCfg({ [f]: cur });
      if (r) { CFG = r.config; const el = { min_tp1_atr: "vMinTp1", atr_mult: "vAtr", cards_per_side: "vCards" }[f]; if (el) $(el).textContent = CFG[f]; }
    });
    for (const [id, key, available, target, label, message] of [
      ["setOF", "orderflow", isBinance, "binance_spot", "币安现货", "此辅助使用币安合约和期权接口，在币安现货与合约模式下均可开启。"],
      ["setHeatAI", "heat_ai", isBinance, "binance_spot", "币安现货", "挂单热力图和成交量分布需要币安订单簿与成交量数据。"],
    ]) {
      const control = $(id);
      if (available) {
        control.onchange = async () => {
          const r = await postCfg({ [key]: control.checked });
          if (r) CFG = r.config;
        };
      } else {
        control.onclick = () => {
          const dialog = $("binanceAssistDialog");
          $("binanceAssistTitle").textContent = "这项 AI 辅助功能仅支持币安";
          $("binanceAssistDesc").textContent = `${message} 请先切换数据源，再打开对应开关。`;
          const btn = $("switchToBinance");
          btn.textContent = `切换数据源到${label}`;
          btn.onclick = () => {
            dialog.close();
            return applyMarket({ source: target });
          };
          if (!dialog.open) dialog.showModal();
        };
      }
    }
    $("setSub").value = subMode;
    $("setSub").onchange = () => {
      subMode = $("setSub").value === "htf" ? "htf" : "vol";
      localStorage.setItem(displayKey("subMode"), subMode); applySubMode();
    };
    $("setHeat").onchange = () => {
      showHeat = $("setHeat").checked; localStorage.setItem(displayKey("showHeat"), showHeat ? "1" : "0"); applyHeatToggle();
    };
    $("setVP").onchange = () => {
      showVP = $("setVP").checked; localStorage.setItem(displayKey("showVP"), showVP ? "1" : "0"); applyHeatToggle();
    };
    $("testModel").onclick = async () => {
      const btn = $("testModel"), save = $("saveModel"), msg = $("modelMsg");
      if ($("setKey").value.trim()) {
        msg.textContent = "请先保存新 Key 再测试";
        return;
      }
      btn.disabled = save.disabled = true;
      msg.textContent = "测试连接中…";
      try {
        const res = await fetch("/api/model/test", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: "{}",
        });
        const d = await res.json();
        if (d.ok) {
          msg.textContent = `连接成功（${d.latency_ms}ms）`;
        } else {
          msg.textContent = `连接失败：${d.error || "未知错误"}`;
        }
      } catch (e) {
        msg.textContent = `请求失败：${e.message || e}`;
      } finally {
        btn.disabled = save.disabled = false;
      }
    };
    $("saveModel").onclick = async () => {
      const msg = $("modelMsg"); msg.textContent = "保存中…";
      const r = await postCfg({ model: {
        base: $("setBase").value.trim(),
        model: $("setModel").value.trim(),
        key: $("setKey").value,          // 留空=后端不改
        reasoning_effort: $("setEffort").value,
        max_tokens: parseInt($("setMaxTok").value || "0", 10),
      }});
      if (r) {
        CFG = r.config; $("setKey").value = "";
        const m = CFG.model || {};
        $("setKey").placeholder = m.has_key ? (m.key_mask + "（留空=不改）") : "填入你的 API Key";
        const badge = $("modelModeBadge");
        if (badge) badge.textContent = m.is_custom ? "Web 自定义" : (m.env_configured ? "环境变量/.env" : "未配置 Key");
        msg.textContent = "已保存";
        setTimeout(() => { if (msg.textContent === "已保存") msg.textContent = ""; }, 2500);
      } else { msg.textContent = ""; }
    };
    const updateFeishu = async (url) => {
      const save = $("saveFeishu"), clear = $("clearFeishu"), test = $("testFeishu");
      save.disabled = clear.disabled = test.disabled = true;
      $("feishuTestResult").hidden = true;
      const r = await postCfg({ feishu_webhook_url: url });
      if (r) {
        CFG = r.config;
        $("setFeishu").value = "";
        $("feishuStatus").textContent = CFG.feishu_configured ? "已配置" : "未配置";
      }
      save.disabled = false;
      clear.disabled = test.disabled = !CFG.feishu_configured;
    };
    $("saveFeishu").onclick = () => {
      const url = $("setFeishu").value.trim();
      if (!url) { toast("请填写飞书 Webhook URL"); return; }
      updateFeishu(url);
    };
    $("clearFeishu").onclick = () => updateFeishu("");
    $("testFeishu").onclick = async () => {
      const test = $("testFeishu"), save = $("saveFeishu"), clear = $("clearFeishu");
      const status = $("feishuTestResult");
      status.hidden = false;
      if ($("setFeishu").value.trim()) {
        status.textContent = "请先保存新填入的 Webhook URL，再发送测试。";
        return;
      }
      test.disabled = save.disabled = clear.disabled = true;
      status.textContent = "正在发送测试消息…";
      try {
        const response = await fetch("/api/feishu/test", {
          method: "POST", headers: { "content-type": "application/json" }, body: "{}",
        });
        const result = await response.json();
        status.textContent = result.ok ? "测试消息已发送，请查看飞书群。" : (result.error || "发送测试失败");
      } catch {
        status.textContent = "发送测试失败，请检查服务连接。";
      } finally {
        save.disabled = false;
        clear.disabled = test.disabled = !CFG.feishu_configured;
      }
    };
    $("traceBtn2").onclick = loadTrace;
    bindCardSummary();
    enhanceSelects($("tab-settings"));
    cfgLoaded = true;
  }

  /* ---------------- 自定义毛玻璃下拉框增强 ---------------- */
  let openSelMenu = null;
  function closeSelMenu() {
    if (!openSelMenu) return;
    openSelMenu.menu.remove();
    openSelMenu.wrap.classList.remove("open");
    openSelMenu = null;
  }
  document.addEventListener("pointerdown", (e) => {
    if (openSelMenu && !openSelMenu.menu.contains(e.target) && !openSelMenu.wrap.contains(e.target)) {
      closeSelMenu();
    }
  });
  document.addEventListener("keydown", (e) => { if (e.key === "Escape" && openSelMenu) closeSelMenu(); });
  window.addEventListener("resize", closeSelMenu);
  window.addEventListener("scroll", (e) => {
    if (openSelMenu && e.target !== openSelMenu.menu) closeSelMenu();
  }, true);

  function syncSelect(sel) {
    if (!sel || !sel._cSelSync) return;
    sel._cSelSync();
  }

  function enhanceSelects(root) {
    if (!root) return;
    root.querySelectorAll("select.sel").forEach(sel => {
      if (sel._cSelWrap && sel._cSelWrap.isConnected) {
        sel._cSelSync();
        return;
      }
      const wrap = document.createElement("div");
      wrap.className = "c-sel";
      if (sel.classList.contains("w")) wrap.classList.add("w");
      if (sel.classList.contains("source-control")) wrap.classList.add("source-control");
      if (sel.closest(".train-grid, .card-filter-bar, .watch-dialog")) wrap.classList.add("full");
      sel.parentNode.insertBefore(wrap, sel);
      wrap.appendChild(sel);
      sel.classList.add("c-sel-native");
      sel.tabIndex = -1;

      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "c-sel-btn";
      btn.setAttribute("aria-haspopup", "listbox");
      btn.innerHTML = `<span class="c-sel-lbl"></span><svg class="c-sel-chev" viewBox="0 0 12 12"><path d="M2.5 4.2 6 7.8l3.5-3.6" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg>`;
      wrap.appendChild(btn);

      const sync = () => {
        const opt = sel.selectedOptions && sel.selectedOptions[0];
        btn.querySelector(".c-sel-lbl").textContent = opt ? opt.textContent : (sel.value || "—");
        btn.disabled = sel.disabled;
      };
      sel._cSelWrap = wrap;
      sel._cSelSync = sync;
      sel.addEventListener("change", sync);
      sync();

      btn.onclick = (ev) => {
        ev.preventDefault();
        ev.stopPropagation();
        if (sel.disabled) return;
        if (openSelMenu && openSelMenu.sel === sel) { closeSelMenu(); return; }
        closeSelMenu();
        const menu = document.createElement("div");
        menu.className = "c-sel-menu";
        menu.setAttribute("role", "listbox");
        [...sel.options].forEach(opt => {
          const item = document.createElement("button");
          item.type = "button";
          item.className = "c-sel-opt" + (opt.value === sel.value ? " selected" : "");
          item.textContent = opt.textContent;
          item.disabled = opt.disabled;
          item.onclick = () => {
            const changed = sel.value !== opt.value;
            sel.value = opt.value;
            sync();
            closeSelMenu();
            if (changed) sel.dispatchEvent(new Event("change", { bubbles: true }));
          };
          menu.appendChild(item);
        });
        const host = sel.closest("dialog") || document.body;
        host.appendChild(menu);
        const rect = btn.getBoundingClientRect();
        const menuW = Math.max(rect.width, 168);
        const maxLeft = Math.max(8, window.innerWidth - menuW - 8);
        menu.style.width = `${menuW}px`;
        menu.style.left = `${Math.min(Math.max(8, rect.left), maxLeft)}px`;
        const estH = Math.min(240, menu.scrollHeight + 8);
        const spaceBelow = window.innerHeight - rect.bottom - 10;
        if (spaceBelow < estH && rect.top > spaceBelow) {
          menu.style.top = `${Math.max(8, rect.top - estH - 4)}px`;
        } else {
          menu.style.top = `${rect.bottom + 4}px`;
        }
        wrap.classList.add("open");
        openSelMenu = { sel, wrap, menu };
      };
    });
  }
  async function postCfg(body) {
    if (mutating) return null;
    const current = view;
    try {
      const r = await (await fetch("/api/config", { method: "POST", headers: { "content-type": "application/json", ...marketHeaders() }, body: JSON.stringify(body) })).json();
      if (current !== view || !matchesView(r.config || {})) return null;
      if (!r.ok) { toast(r.error || "设置失败"); return null; }
      toast("已更新：" + (r.changed || []).join("、"));
      if (activeId) { loadState(); loadMarkets(); }
      return r;
    } catch { if (view === current) toast("设置失败"); return null; }
  }

  async function loadTrace() {
    $("traceBody").innerHTML = `<div class="muted small">加载中…</div>`;
    const current = view, t = await readView('/api/trace');
    if (current !== view || !$('traceBody')) return;
    if (!t || !t.user) { $("traceBody").innerHTML = `<div class="empty">还没有发给 AI 的内容</div>`; return; }
    const blk = (title, body, open) => `<details class="blk"${open ? " open" : ""}><summary>${title}（${(body || "").length} 字）</summary><pre>${esc(body || "（空）")}</pre></details>`;
    const nCards = (t.cards_text || "").split("[例").length - 1;
    const phase = { plan: "开局判周期", decide: "逐根决策", manual: "手动模拟决策" }[t.phase];
    const endLabels = { done: "收到 [DONE]", eof: "流结束，未收到 [DONE]", response: "收到非流式响应", error: "请求异常" };
    const diagnostics = Array.isArray(t.attempts) && t.attempts.length ? t.attempts.map(a => {
      const end = endLabels[a.termination] || "未知";
      const parsed = a.json_parsed ? "JSON 解析成功" : "未取得有效 JSON";
      return `第 ${a.attempt} 次：结束原因 ${a.finish_reason ?? "接口未提供"}（${end}）\n`
        + `思考 ${a.reasoning_chars} 字符 · 正文 ${a.content_chars} 字符 · ${parsed}`
        + (a.error_type ? ` · ${a.error_type}` : "");
    }).join("\n\n") : "本次调用没有诊断记录。";
    $("traceBody").innerHTML =
      `<div class="muted small" style="margin-bottom:8px">阶段：${esc(phase || "未知")}</div>` +
      blk("模型调用诊断", diagnostics, true) +
      blk("AI 原始输出", t.raw_output, true) +
      blk(`经验卡（${nCards} 张）`, t.cards_text) +
      blk("当前行情 + 持仓（user）", t.user) +
      blk("人设 + 全部参考资料（system）", t.system);
  }

  let toastTimer;
  function toast(msg) {
    const el = $("toast");
    el.textContent = msg; el.classList.add("show");
    clearTimeout(toastTimer); toastTimer = setTimeout(() => el.classList.remove("show"), 4000);
  }

  /* ---------------- 交互 ---------------- */
  $("tabs").addEventListener("click", e => {
    const b = e.target.closest(".tab"); if (!b) return;
    const tabs = [...document.querySelectorAll(".tab")];
    tabs.forEach(x => x.classList.toggle("active", x === b));
    $("tabThumb").style.transform = `translateX(${tabs.indexOf(b) * 100}%)`;
    document.querySelectorAll(".tab-page").forEach(x => x.classList.toggle("active", x.id === "tab-" + b.dataset.tab));
    if (b.dataset.tab === "settings") loadSettings();
  });
  // 顶栏下拉与设置页同步
  async function reloadIfSettings() { if ($("tab-settings").classList.contains("active")) loadSettings(); }
  $("sideBtn").onclick = () => $("main").classList.toggle("no-side");
  $("h1Btn").onclick = () => $("h1Panel").classList.toggle("folded");
  $("fitBtn").onclick = () => m15.timeScale().scrollToRealTime();
  $("aiPill").onclick = async () => {
    if (!S || mutating) return;
    const current = view;
    try {
      const res = await fetch('/api/toggle', { method: 'POST', headers: marketHeaders() });
      if (!res.ok && view === current) toast('暂停或继续失败，请确认当前市场');
      if (view === current) { loadState(); if (activeId) loadMarkets(); }
    } catch { if (view === current) toast('服务未连接'); }
  };

  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      if (ovRaf) { cancelAnimationFrame(ovRaf); ovRaf = 0; }
      if (heatRaf) { cancelAnimationFrame(heatRaf); heatRaf = 0; }
      if (typeRaf) { cancelAnimationFrame(typeRaf); typeRaf = 0; }
      return;
    }
    ovSig = ""; heatSig = "";
    if (!ovRaf) ovRaf = requestAnimationFrame(drawOverlay);
    if (!heatRaf) heatRaf = requestAnimationFrame(drawHeat);
    scheduleTypeLoop();
    loadState(); loadBars(); loadHeat();
    if (activeId) loadMarkets();
  });

  loadState();
  setInterval(() => { if (!document.hidden) loadState(); }, 1000);
  setInterval(() => { if (!document.hidden) loadBars(); }, 2500);
  setInterval(() => { if (!document.hidden) loadHeat(); }, 3000);
})();
