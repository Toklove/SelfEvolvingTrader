/* Self-Evolving Trader · 实战看盘前端
   轮询 /api/state（1s）和 /api/bars（2.5s），画 M15/H1、区间带、价位线、事件竖线。 */
(() => {
  "use strict";
  const $ = id => document.getElementById(id);
  const I18N = window.I18N;
  const T = (k, vars) => I18N.t(k, vars);
  I18N.applyDom();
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
  const actLabel = a => I18N.act(a);
  const evtLabel = e => I18N.evt(e);

  const pad = n => String(n).padStart(2, "0");
  const fmtCountdown = sec => {
    const s = Math.max(0, Math.floor(sec));
    const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), r = s % 60;
    return h > 0 ? `${pad(h)}:${pad(m)}:${pad(r)}` : `${pad(m)}:${pad(r)}`;
  };
  const hm = t => { const d = new Date(t * 1000); return `${pad(d.getHours())}:${pad(d.getMinutes())}`; };
  const mdhm = t => { const d = new Date(t * 1000); return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${hm(t)}`; };
  const fx = (v, d = 2) => (v === null || v === undefined || v === 0 || isNaN(v)) ? "—" : Number(v).toFixed(d);
  const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

  /* ---------------- 会话鉴权与 API 请求封装 ---------------- */
  const API_TOKEN_KEY = "set_api_token";
  let authToastAt = 0;
  function getApiToken() {
    try { return sessionStorage.getItem(API_TOKEN_KEY) || ""; } catch { return ""; }
  }
  function setApiToken(value) {
    const token = String(value || "").trim();
    let prev = "";
    try { prev = sessionStorage.getItem(API_TOKEN_KEY) || ""; } catch { /* sessionStorage unavailable */ }
    try {
      if (token) sessionStorage.setItem(API_TOKEN_KEY, token);
      else sessionStorage.removeItem(API_TOKEN_KEY);
    } catch { /* sessionStorage unavailable */ }
    return prev !== token;
  }
  async function apiFetch(url, options = {}) {
    const opts = Object.assign({}, options);
    const headers = new Headers(options.headers || {});
    const token = getApiToken();
    if (token) headers.set("X-API-Key", token);
    opts.headers = headers;
    const res = await fetch(url, opts);
    if (res.status === 401 || res.status === 403) {
      const now = Date.now();
      if (now - authToastAt > 3000) {
        authToastAt = now;
        toast(token ? T("auth_token_invalid") : T("auth_token_required"));
      }
    }
    return res;
  }

  /* ---------------- 递归 setTimeout 轮询器（指数退避 + 页面可见性） ---------------- */
  function createPoll(task, baseMs, maxMs = 60000) {
    let timer = null, failures = 0, active = false, inFlight = false, followUp = false;
    const delay = () => Math.min(maxMs, baseMs * Math.pow(2, failures));
    const clear = () => { if (timer !== null) { clearTimeout(timer); timer = null; } };
    const schedule = () => {
      if (!active) return;
      clear();
      timer = setTimeout(run, document.hidden ? Math.max(baseMs, 1000) : delay());
    };
    const run = async () => {
      timer = null;
      if (!active) return;
      if (inFlight) { followUp = true; return; }
      if (document.hidden) { schedule(); return; }
      inFlight = true;
      let ok = false;
      try { ok = await task(); } catch { ok = false; } finally { inFlight = false; }
      if (!active) return;
      failures = ok === false ? failures + 1 : 0;
      if (followUp) { followUp = false; failures = 0; run(); return; }
      schedule();
    };
    return {
      start(immediate = true) {
        if (active) return;
        active = true; failures = 0; followUp = false; clear();
        if (immediate) run(); else schedule();
      },
      stop() { active = false; failures = 0; followUp = false; clear(); },
      poke() {
        if (!active) return;
        failures = 0;
        clear();
        if (inFlight) { followUp = true; return; }
        run();
      },
      get running() { return active; },
      get failures() { return failures; },
      get inFlight() { return inFlight; },
    };
  }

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
    if (vol) $("h1Title").textContent = hasCvdData ? T("sub_vol_cvd") : T("sub_vol");
    h1c.setData(vol ? [] : h1bars.map(b => ({ time: b.time, open: b.open, high: b.high,
                                              low: b.low, close: b.close })));
    h1e.setData(vol ? [] : h1bars.filter(b => b.ema20 != null).map(b => ({ time: b.time, value: b.ema20 })));
  }

  function applySubMode() {
    const vol = subMode === "vol";
    h1c.applyOptions({ visible: !vol }); h1e.applyOptions({ visible: !vol });
    h1v.applyOptions({ visible: vol }); h1cvd.applyOptions({ visible: vol });
    renderSubBars();
    $("h1Title").textContent = vol ? (hasCvdData ? T("sub_vol_cvd") : T("sub_vol")) : T("sub_htf");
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
  let view = new AbortController(), activeId = null, mutating = false;
  let streamController = null, streamTokenUsed = null, streamReconnectTimer = null, streamFailures = 0;
  let marketData = null, marketVersion = 0, readErrorSeq = 0;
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
      const res = await apiFetch(path, { cache: 'no-store', signal });
      const data = await res.json();
      if (!res.ok) throw new Error(data.error || T("err_disconnected"));
      if (!signal.aborted && (key === '/api/state' || matchesView(data))) return data;
    } catch (e) {
      if (!signal.aborted) {
        readErrorSeq++;
        if (key === '/api/state') setAi({ err: T("err_disconnected") });
      }
    } finally {
      if (pendingReads.get(key) === signal) pendingReads.delete(key);
    }
  }

  async function loadBars() {
    if (!S || mutating) return true;
    const errSeq = readErrorSeq;
    const current = view, d = await readView('/api/bars');
    if (!d || view !== current) return readErrorSeq === errSeq;
    if (d.booting) {
      if (lastMarket) {
        [m15c, m15e, h1c, h1e, h1v, h1cvd].forEach(series => series.setData([]));
        startMarket("");
      }
      return readErrorSeq === errSeq;
    }
    const market = JSON.stringify(d.market || []);
    if (d.market && market !== JSON.stringify([S.source, S.symbol, S.interval])) return true;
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
    return readErrorSeq === errSeq;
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
      lines.push([p.entry, C.entry, T("pl_entry")], [p.sl, C.sl, T("pl_sl")], [p.tp1, C.tp, "TP1"]);
      if (p.tp2 && p.tp2 !== p.tp1) lines.push([p.tp2, C.tp, "TP2"]);
      if (o && o.side !== p.side && o.entry)
        lines.push([o.entry, C.sl, o.kind === "stop" ? T("pl_rev_stop") : T("pl_rev_limit")]);
    } else if (o) {
      lines.push([o.entry, C.entry, o.kind === "stop" ? T("pl_stop_order") : T("pl_limit_order")], [o.sl, C.sl, T("pl_sl")], [o.tp1, C.tp, "TP1"]);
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
                  text: st.reverse_exit ? T("mk_exit_order") : (st.side === "buy" ? T("mk_buy_order") : T("mk_sell_order")) });
      else if (st.action === "cancel" && st.applied !== false)
        ev.push({ t: st.t, type: "cancel", text: T("mk_cancel") });
      else if (st.action === "filled") ev.push({ t: st.t, type: "fill", text: T("mk_fill") });
      else if (st.action === "tp1_partial") ev.push({ t: st.t, type: "tp1", text: T("mk_tp1") });
      else if (st.action === "auto_exit") ev.push({ t: st.t, type: "exit", text: I18N.outcome(st.outcome) || T("mk_exit") });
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
                   curPlan ? `${curPlan.upper}:${curPlan.lower}` : "", mkSig, chartEvents.length, I18N.getLang()].join("|");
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
        band(curPlan.upper_band, C.res, T("ov_res"), curPlan.upper);
        band(curPlan.lower_band, C.sup, T("ov_sup"), curPlan.lower);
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
    if (document.hidden || !S || mutating || S.booting || !isBinanceSource(S.source)) return true;
    const errSeq = readErrorSeq;
    try {
      const since = HEAT && HEAT.last ? HEAT.last - 2 * HEAT.colSec : 0;
      const current = view, d = await readView(`/api/heat?since=${since}`);
      if (!d || current !== view) return readErrorSeq === errSeq;
      if (d.booting || d.available === false || (S && !isBinanceSource(S.source))) { releaseHeat(); return true; }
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
      return readErrorSeq === errSeq;
    } catch { return false; }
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
  const sourceName = k => I18N.sourceName(k);
  const marketKey = s => JSON.stringify([s.source, s.symbol, s.interval]);

  function resetView(id) {
    view.abort(); view = new AbortController();
    disconnectStream();
    streamFailures = 0;
    marketPoller.stop(); marketData = null;
    $('marketList').replaceChildren();
    stopTrainPoll();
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
    pane.innerHTML = `<div class="stream-empty" id="streamEmpty">${esc(T("stream_empty_switch"))}</div>`;
    $('summaryText').textContent = T("waiting_first_dec");
    $('streamSub').textContent = T("stream_wait");
    $('posDot').classList.remove('on');
    ['decCards', 'tab-position', 'tab-timeline', 'tab-settings', 'hiTf', 'tfChip', 'marketSource',
      'baseTag', 'highTag', 'cdLabel'].forEach(id => $(id).replaceChildren());
    ['symName', 'price', 'cdNum'].forEach(id => $(id).textContent = '—');
    $('cdProg').style.strokeDashoffset = '119.4';
    const cdBox = $('cdNum').closest('.countdown');
    if (cdBox) cdBox.title = T("countdown_title");
    $('price').classList.remove('up', 'down'); $('toast').classList.remove('show');
    setAi({main: T("switching"), sub: T("refreshing_feed")});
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
      const phase = m.error ? T("watch_err") : m.booting ? T("watch_boot") : m.paused ? T("watch_paused") : m.busy ? (I18N.task(m.task) || T("watch_busy")) : I18N.phaseName(m.phase) || T("watch_wait");
      const price = m.price == null ? '—' : Number(m.price).toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 8 });
      const name = `${sourceName(m.source)} · ${m.symbol} · ${m.interval}`;
      pick.title = `${name} · ${m.error || phase}${m.last_action ? T("watch_recent") + actLabel(m.last_action) : ''}`;
      const pickHtml = `<span><b>${esc(m.symbol)}</b>${esc(m.interval)}</span>
        <span><strong>${esc(price)}</strong><small class="${m.position ? 'watch-pos' : m.pending ? 'watch-order' : ''}">${m.position ? T("watch_pos") : m.pending ? T("watch_order") : T("watch_flat")}</small></span>
        <span><i class="${m.error ? 'watch-fail' : ''}">${esc(phase)}</i><small>${esc(sourceName(m.source))}</small></span>`;
      if (pick.__h !== pickHtml) { pick.innerHTML = pickHtml; pick.__h = pickHtml; }
      remove.disabled = data.markets.length <= 1;
      remove.title = remove.disabled ? T("watch_keep_one") : T("watch_remove_title", { name });
      remove.setAttribute('aria-label', remove.title);
      if (reveal) card.scrollIntoView({block:'nearest', inline:'nearest'});
    }
    old.forEach(el => el.remove());
    if (marketDialog.open) updateEstimate();
  }

  async function loadMarkets() {
    if (document.hidden || !activeId || mutating) return true;
    const errSeq = readErrorSeq;
    const version = marketVersion, current = view;
    const data = await readView('/api/markets');
    if (!data || !Array.isArray(data.markets) || version !== marketVersion || current !== view || mutating) return readErrorSeq === errSeq;
    if (data.active !== activeId) { loadState(); return true; }
    renderMarkets(data);
    return true;
  }
  const marketPoller = createPoll(loadMarkets, 2000, 60000);

  async function changeMarkets(path, method, body) {
    if (!activeId || mutating) return;
    mutating = true; marketVersion++;
    $('marketStrip').inert = $('main').inert = $('aiPill').disabled = $('marketForm').inert = true;
    $('marketError').textContent = '';
    try {
      const res = await apiFetch('/api/markets' + path, { method, headers: { 'Content-Type': 'application/json' },
        body: body ? JSON.stringify(body) : undefined });
      const data = await res.json();
      if (!res.ok || !data.ok) throw new Error(data.error || T("watch_op_fail"));
      if (marketDialog.open) marketDialog.close();
      if (data.active !== activeId) resetView(data.active);
      renderMarkets(data);
      if (body) toast(T("watch_added_toast", { added: data.added, skipped: data.skipped }));
    } catch (err) {
      const message = err.message || T("watch_op_retry");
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
      const risk = m.position ? T("watch_confirm_pos") : m.pending ? T("watch_confirm_ord") : '';
      const name = `${sourceName(m.source)} · ${m.symbol} · ${m.interval}`;
      if (confirm(T("watch_confirm_remove", { name, risk }))) changeMarkets(path, 'DELETE');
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
    $('marketEstimate').textContent = T("watch_est", { s: symbols.length, i: intervals.length, slots });
  }
  $('marketAdd').onclick = async () => {
    if (!activeId || !marketData || mutating) return;
    const current = view;
    const cfg = await readView('/api/config');
    if (view !== current || mutating || !activeId) return;
    if (!cfg || !cfg.multi_market) return toast(T("watch_cfg_err"));
    $('marketSourceSelect').replaceChildren(...cfg.sources.map(([key]) => new Option(sourceName(key), key)));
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
    if (!symbols.length || !intervals.length) { $('marketError').textContent = T("watch_form_err"); return; }
    changeMarkets('', 'POST', { source, symbols: symbols.join(', '), intervals });
  };
  let warnedStreamRun = null;
  function updateFeedDialog(s) {
    const name = s.source === "tradingview" ? "TradingView" : s.source === "binance" ? sourceName("binance") : "";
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
    $("feedUnavailableTitle").textContent = timeout ? T("dlg_fu_timeout_title") : T("dlg_fu_conn_title", { name });
    $("feedUnavailableDesc").textContent = timeout ? T("dlg_fu_timeout_desc") : T("dlg_fu_conn_desc", { name });
    spotFallback.textContent = timeout ? T("dlg_fu_disable_of") : T("dlg_fu_fallback");
    spotFallback.dataset.action = timeout ? 'disableOrderflow' : 'switchToSpot';
    feedDialog.querySelector('.assist-dialog-note').textContent = timeout
      ? (activeId ? T("dlg_fu_timeout_note_multi") : T("dlg_fu_timeout_note_single"))
      : T("dlg_fu_conn_note");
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
    if (mutating) return true;
    const errSeq = readErrorSeq;
    const current = view, s = await readView('/api/state');
    if (!s || view !== current || mutating) return readErrorSeq === errSeq;
    const id = s.multi_market ? s.market_id : null;
    if (id !== activeId || (S && marketKey(S) !== marketKey(s))) resetView(id);
    $('marketStrip').hidden = !id;
    if (id && !marketPoller.running) marketPoller.start(false);
    if (!id && marketPoller.running) {
      marketPoller.stop(); marketData = null;
      $('marketList').replaceChildren();
    }
    const first = !S, ready = first || (S.booting && !s.booting);
    if (!S || S.source !== s.source) {
      $("marketSource").textContent = marketLabels[s.source] || "MARKET";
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
      $("cdLabel").textContent = s.interval ? T("candle_close_tf", { tf: s.interval }) : T("candle_close");
      const cdBox = $("cdNum").closest(".countdown");
      if (cdBox) cdBox.title = s.interval ? T("countdown_title_tf", { tf: s.interval }) : T("countdown_title");
      $("aiPill").title = s.error || T("connecting_feed");
      setAi({ err: s.error || T("connecting_feed") });
      return readErrorSeq === errSeq;
    }
    $("aiPill").title = T("ai_pill_title");
    renderTop(s);
    curPlan = s.plan && s.ai.phase !== "skipping" ? s.plan : null;
    setPriceLines(s);
    setEvents(s);
    renderDecision(s); renderPosition(s); renderTimeline(s); renderSummary(s);
    if (s.error && !s.connectivity_failed) toast(s.error);
    return readErrorSeq === errSeq;
  }

  /* ---------------- 安全锁定 / 对账状态展示 ---------------- */
  function reconcileStatusLabel(status) {
    const map = {
      skipped: "ex_recon_status_skipped",
      ok: "ex_recon_status_ok",
      drift: "ex_recon_status_drift",
      halted: "ex_recon_status_halted",
      error: "ex_recon_status_error",
      acknowledged: "ex_recon_status_acknowledged",
      acknowledged_force: "ex_recon_status_acknowledged_force",
    };
    if (!status) return T("ex_recon_status_none");
    return map[status] ? T(map[status]) : String(status);
  }
  function execSafetyInfo(d) {
    const c = (d && d.config) || {};
    const rec = (d && d.reconcile) || {};
    const reconcileHalted = Boolean(
      d && d.reconcile_halted !== undefined ? d.reconcile_halted
        : (c.reconcile_halted !== undefined ? c.reconcile_halted : rec.halted));
    const safetyHalted = Boolean(
      d && d.safety_halted !== undefined ? d.safety_halted
        : (c.safety_halted !== undefined ? c.safety_halted : rec.safety_halted));
    const breakerForceClosed = Boolean(
      d && d.breaker_force_closed !== undefined ? d.breaker_force_closed : c.breaker_force_closed);
    const pnlSource = (d && d.pnl_source) || c.pnl_source || "engine";
    const reconcileStatus = (d && d.reconcile_last_status) || c.reconcile_last_status || rec.last_status || "";
    const reconcileTs = Number((d && d.reconcile_last_ts) || c.reconcile_last_ts || rec.last_ts || 0);
    const reconcileReason = (d && d.reconcile_halt_reason) || c.reconcile_halt_reason || rec.halt_reason || "";
    const safetyReason = (d && d.safety_halt_reason) || c.safety_halt_reason || rec.safety_halt_reason || "";
    let drifts = [];
    if (d && Array.isArray(d.reconcile_last_drifts)) drifts = d.reconcile_last_drifts;
    else if (Array.isArray(c.reconcile_last_drifts)) drifts = c.reconcile_last_drifts;
    else if (Array.isArray(rec.last_drifts)) drifts = rec.last_drifts;
    return {
      reconcileHalted, safetyHalted, breakerForceClosed, pnlSource,
      reconcileStatus, reconcileTs, reconcileReason, safetyReason, drifts,
    };
  }
  function updateSafetyBanner(d) {
    const el = $("safetyHaltBanner");
    if (!el) return;
    const info = execSafetyInfo(d);
    const parts = [];
    if (info.safetyHalted) parts.push(`${T("safety_banner_safety")}${info.safetyReason ? `: ${info.safetyReason}` : ""}`);
    if (info.reconcileHalted) parts.push(`${T("safety_banner_reconcile")}${info.reconcileReason ? `: ${info.reconcileReason}` : ""}`);
    if (!parts.length) { el.hidden = true; el.textContent = ""; return; }
    el.textContent = parts.join(" · ");
    el.hidden = false;
  }
  function renderExecSafetyBox(box, d) {
    if (!box) return;
    const info = execSafetyInfo(d);
    const pnlLabel = info.pnlSource === "exchange" ? T("ex_pnl_exchange")
      : info.pnlSource === "engine_fallback" ? T("ex_pnl_engine_fallback")
      : info.pnlSource === "engine" ? T("ex_pnl_engine")
      : String(info.pnlSource);
    const tsTxt = info.reconcileTs ? hm(info.reconcileTs) : "—";
    const driftTxt = info.drifts.length
      ? ` · ${T("ex_reconcile_drifts")}: ${esc(info.drifts.join(", "))}` : "";
    box.innerHTML = `<div class="exec-safety-grid">
      <span>${T("ex_reconcile_halted")}: <b class="${info.reconcileHalted ? "exec-bad" : "exec-ok"}">${info.reconcileHalted ? T("ex_yes") : T("ex_no")}</b>${info.reconcileReason ? ` <small>(${esc(info.reconcileReason)})</small>` : ""}</span>
      <span>${T("ex_safety_halted")}: <b class="${info.safetyHalted ? "exec-bad" : "exec-ok"}">${info.safetyHalted ? T("ex_yes") : T("ex_no")}</b>${info.safetyReason ? ` <small>(${esc(info.safetyReason)})</small>` : ""}</span>
      <span>${T("ex_breaker_force_closed")}: <b>${info.breakerForceClosed ? T("ex_yes") : T("ex_no")}</b></span>
      <span>${T("ex_pnl_source")}: <b>${esc(pnlLabel)}</b></span>
      <span>${T("ex_reconcile_last")}: <b>${esc(reconcileStatusLabel(info.reconcileStatus))}</b> <small>${esc(tsTxt)}</small>${driftTxt}</span>
    </div>`;
  }

  function setAi({ main, sub, cls = "", err }) {
    const pill = $("aiPill");
    pill.className = "ai-pill " + (err ? "err" : cls);
    $("aiMain").textContent = err ? T("conn_error") : main;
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
    if (t1) t1.textContent = T("atr_tp1_pts", { atr: atr.toFixed(2), mt, pts: (mt * atr).toFixed(1) });
    if (zn) zn.textContent = T("atr_zone_pts", { pts: (2 * am * atr).toFixed(1) });
  }

  function renderTop(s) {
    $("symName").textContent = s.symbol;
    $("tfChip").textContent = s.interval || "";
    $("hiTf").textContent = s.high_interval ? T("htf_prefix") + s.high_interval : "";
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
    if (a.paused) setAi({ main: T("ai_paused"), sub: T("click_resume"), cls: "paused" });
    else if (a.recovering) setAi({ main: T("ai_recovering"), sub: T("ai_recovering_sub", { n: a.recovering }), cls: "busy" });
    else if (a.busy) setAi({ main: T("ai_thinking"), sub: I18N.task(a.task), cls: "busy" });
    else {
      const sub = { waiting: T("sub_waiting"), skipping: T("sub_skipping", { n: a.skip_left }),
                    engaged: T("sub_engaged"), planning: T("sub_planning") }[a.phase] || a.phase;
      setAi({ main: a.phase === "skipping" ? T("ai_skipping") : T("ai_standby"), sub });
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
    $("cdLabel").textContent = s.interval ? T("candle_close_tf", { tf: s.interval }) : T("candle_close");
    const cdBox = $("cdNum").closest(".countdown");
    if (cdBox) cdBox.title = s.interval ? T("countdown_title_tf", { tf: s.interval }) : T("countdown_title");
    const cd = hasCd ? T("countdown_in", { cd: fmtCountdown(s.countdown) }) : "";
    $("streamSub").textContent = a.paused ? T("stream_paused") : a.busy ? T("stream_analyzing", { task: I18N.task(a.task) }) : (cd ? T("stream_wait_cd", { cd }) : T("stream_wait"));
    updateAtrPts(s);
  }

  function cycleChip(c) {
    return c ? `<span class="cyc" style="background:${CYCLE_COLOR[c] || "#5eead4"}">${esc(I18N.cycle(c))}</span>` : "";
  }
  function actBadge(st) {
    const a = st.action;
    if (st.reverse_exit) {
      const kind = a === "place_stop" ? T("kind_stop") : T("kind_limit");
      return `<span class="badge b-order">${st.manual ? T("manual_prefix") : ""}${T("rev_exit_badge", { kind })}</span>`;
    }
    let cls = "b-hold";
    if (a === "place_stop" || a === "place_limit") cls = st.side === "buy" ? "b-buy" : "b-sell";
    else if (a === "filled") cls = "b-fill"; else if (a === "tp1_partial") cls = "b-tp1"; else if (a === "auto_exit") cls = "b-exit";
    else if (a === "cancel") cls = "b-cancel";
    else if (a === "modify") cls = "b-order";
    const side = (a === "place_stop" || a === "place_limit") ? (st.side === "buy" ? T("side_long") : T("side_short")) : "";
    const status = st.applied === false && a !== 'hold' ? T("not_applied") : '';
    return `<span class="badge ${cls}">${st.manual ? T("manual_prefix") : ""}${actLabel(a)}${side}${status}</span>`;
  }
  const rr = st => (st.entry && st.sl && st.tp1) ? (Math.abs(st.tp1 - st.entry) / Math.abs(st.entry - st.sl)).toFixed(2) : "—";

  function renderDecision(s) {
    const ph = I18N.phase(s.ai.phase);
    let h = `<div class="card"><div class="card-h"><span class="card-t">${T("stage_hdr")}</span>
      <span class="muted small mono">${s.episode.restored ? T("restored_prefix") : ""}${esc(s.episode.id || "")}</span></div>
      <div class="phase"><div class="phase-ico">${ph[0]}</div><div>
      <div class="phase-main">${ph[1]}${s.ai.phase === "skipping" ? T("skip_left", { n: s.ai.skip_left }) : ""}</div>
      <div class="phase-sub">${ph[2]}</div></div></div></div>`;
    const p = s.plan;
    if (p && s.ai.phase !== "skipping") {
      h += `<div class="card"><div class="card-h"><span class="card-t">${T("zone_hdr")}</span>${cycleChip(p.cycle)}</div>
        <div class="kv"><div><span>${T("resistance")}</span><b class="c-res">${fx(p.upper)}</b></div>
        <div><span>${T("support")}</span><b class="c-sup">${fx(p.lower)}</b></div>
        <div><span>${T("res_band")}</span><b class="small">${p.upper_band ? fx(p.upper_band[0]) + " – " + fx(p.upper_band[1]) : "—"}</b></div>
        <div><span>${T("sup_band")}</span><b class="small">${p.lower_band ? fx(p.lower_band[0]) + " – " + fx(p.lower_band[1]) : "—"}</b></div></div>
        ${p.reason ? `<div class="reason">${esc(p.reason)}</div>` : ""}</div>`;
    }
    const d = s.last_decision;
    if (d) {
      h += `<div class="card"><div class="card-h"><span class="card-t">${T("decision_hdr")}</span>
        <span class="muted small mono">${d.settled_at ? mdhm(d.settled_at) : (d.t ? mdhm(d.t + s.tf_sec) : "")}</span></div>
        <div>${actBadge(d)} ${cycleChip(d.cycle)}</div>`;
      if (d.action === "tp1_partial" && d.exit) h += `<div class="kv"><div><span>${T("tp1_exit_px")}</span><b class="c-tp">${fx(d.exit)}</b></div>
        <div><span>${T("locked_r")}</span><b class="c-tp">${d.realized_R ? "+" + Number(d.realized_R).toFixed(2) + "R" : "—"}</b></div>
        <div><span>${T("rem_sl")}</span><b class="c-sl">${fx(d.sl)}</b></div>
        <div><span>${T("rem_tp2")}</span><b class="c-tp">${fx(d.tp2)}</b></div></div>`;
      else if (d.reverse_exit && d.entry) h += `<div class="kv"><div><span>${T("rev_trig_px")}</span><b class="c-sl">${fx(d.entry)}</b></div>
        <div><span>${T("method_lbl")}</span><b>${d.action === "place_stop" ? T("rev_stop_desc") : T("rev_limit_desc")}</b></div></div>`;
      else if (d.entry) h += `<div class="kv"><div><span>${T("entry_lbl")}</span><b class="c-entry">${fx(d.entry)}</b></div>
        <div><span>${T("sl_lbl")}</span><b class="c-sl">${fx(d.sl)}</b></div>
        <div><span>TP1</span><b class="c-tp">${fx(d.tp1)}</b></div>
        <div><span>TP2</span><b class="c-tp">${fx(d.tp2)}</b></div>
        <div><span>${T("tp1_rr")}</span><b>${rr(d)}</b></div></div>`;
      if (d.reason) h += `<div class="reason">${esc(d.reason)}</div>`;
      h += `</div>`;
    }
    if (h !== lastDecHtml) { $("decCards").innerHTML = h; lastDecHtml = h; }
  }

  /* ---------------- AI 实时分析（SSE 流式 + 打字机） ---------------- */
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
        if (nx === "u" && i + 6 <= raw.length && /^[0-9a-fA-F]{4}$/.test(raw.slice(i + 2, i + 6))) {
          out += String.fromCharCode(parseInt(raw.slice(i + 2, i + 6), 16));
          i += 6; continue;
        }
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
      out.push(`<span class="badge" style="background:rgba(251,191,36,.18);color:#fbbf24">${T("draft_badge")}</span>`);
    }
    const cyc = partialStr(raw, "cycle");
    const act = partialStr(raw, "action");
    if (act !== null && raw.includes('"action"') && /"action"\s*:\s*"[^"]*"/.test(raw)) {
      const side = /"side"\s*:\s*"[^"]*"/.test(raw) ? partialStr(raw, "side") : "";
      const cls = act === "place_stop" || act === "place_limit" ? (side === "buy" ? "b-buy" : "b-sell") : "b-hold";
      out.push(`<span class="badge ${cls}">${actLabel(act)}${side ? (side === "buy" ? T("side_long") : T("side_short")) : ""}</span>`);
    }
    if (cyc && /"cycle"\s*:\s*"[^"]*"/.test(raw)) out.push(cycleChip(cyc));
    const skipV = partialNum(raw, "skip");
    const skipping = skipV !== null && skipV > 0;
    const nums = skipping
      ? [["skip", T("skip_lbl"), ""]]
      : [["upper", T("resistance"), "c-res"], ["lower", T("support"), "c-sup"], ["entry", T("entry_lbl"), "c-entry"],
         ["sl", T("sl_lbl"), "c-sl"], ["tp1", "TP1", "c-tp"], ["tp2", "TP2", "c-tp"], ["skip", T("skip_lbl"), ""]];
    for (const [k, label, cls] of nums) {
      const v = partialNum(raw, k);
      if (v === null || (v === 0 && k !== "skip") || (k === "skip" && !v)) continue;
      out.push(`<span class="chip"><span>${label}</span><b class="${cls}">${k === "skip" ? T("bars_unit", { n: v }) : v.toFixed(2)}</b></span>`);
    }
    return out.join("");
  }

  function makeSeg(d, instant) {
    pane.querySelector("#streamEmpty")?.remove();
    const el = document.createElement("div");
    el.className = "seg";
    el.innerHTML = `<div class="seg-sep">${d.t ? hm(d.t) : ""} · <b>${esc(I18N.phaseName(d.phase))}</b></div>
      <div class="think" style="display:none"><span class="think-tag">${T("thinking_tag")}</span><div class="think-txt"></div></div>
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

  function disconnectStream() {
    if (streamReconnectTimer !== null) { clearTimeout(streamReconnectTimer); streamReconnectTimer = null; }
    if (streamController) {
      const ctrl = streamController;
      streamController = null;
      try { ctrl.abort(); } catch { /* ignore */ }
    }
    setLive(false);
  }

  function scheduleStreamReconnect() {
    if (streamReconnectTimer !== null) return;
    const wait = Math.min(60000, 3000 * Math.pow(2, streamFailures));
    streamFailures = Math.min(streamFailures + 1, 5);
    streamReconnectTimer = setTimeout(() => {
      streamReconnectTimer = null;
      if (document.hidden || streamController) return;
      connectStream();
    }, wait);
  }

  async function connectStream() {
    disconnectStream();
    const controller = new AbortController();
    streamController = controller;
    streamTokenUsed = getApiToken();
    const isCurrent = () => streamController === controller;
    const failAndSchedule = () => {
      if (!isCurrent()) return;
      streamController = null;
      setLive(false);
      if (activeId) loadState();
      scheduleStreamReconnect();
    };
    const dispatch = (type, dataStr) => {
      if (!isCurrent()) return;
      let d;
      try { d = JSON.parse(dataStr); } catch { return; }
      if (type === "snapshot") {
        pane.querySelectorAll(".seg").forEach(x => x.remove()); segs.clear();
        for (const x of (d.log || [])) if (!segs.has(x.id)) makeSeg(x, true);
        const cur = d.cur;
        if (cur && cur.id && !segs.has(cur.id) && (cur.reasoning || cur.content || !cur.done)) { liveSeg = makeSeg(cur, true); }
        setLive(!!(cur && !cur.done));
      } else if (type === "start") {
        if (d.done && !d.reasoning && !d.content) return;   // 切换时的空段，不显示
        liveSeg = segs.get(d.id) || makeSeg(d, false);
        setLive(!d.done);
      } else if (type === "delta") {
        const g = segs.get(d.id); if (!g) return;
        feedSeg(g, d.reasoning || "", d.content || "");
        setLive(true);
      } else if (type === "end") {
        const g = segs.get(d.id); if (g) { g.done = true; scheduleTypeLoop(); }
        setLive(false);
      }
    };
    const handleBlock = (block) => {
      if (!isCurrent()) return;
      let eventType = "message";
      const dataLines = [];
      for (const rawLine of block.split(/\r?\n/)) {
        if (!rawLine || rawLine.startsWith(":")) continue;
        const colon = rawLine.indexOf(":");
        const field = colon === -1 ? rawLine : rawLine.slice(0, colon);
        let value = colon === -1 ? "" : rawLine.slice(colon + 1);
        if (value.startsWith(" ")) value = value.slice(1);
        if (field === "event") eventType = value;
        else if (field === "data") dataLines.push(value);
      }
      if (!dataLines.length) return;
      dispatch(eventType, dataLines.join("\n"));
    };
    let res;
    try {
      res = await apiFetch("/api/stream", {
        headers: { Accept: "text/event-stream" },
        signal: controller.signal,
        cache: "no-store",
      });
    } catch {
      if (controller.signal.aborted || !isCurrent()) return;
      failAndSchedule();
      return;
    }
    if (controller.signal.aborted || !isCurrent()) return;
    if (res.status === 401 || res.status === 403) {
      try { controller.abort(); } catch { /* ignore */ }
      failAndSchedule();
      return;
    }
    if (!res.ok || !res.body) {
      try { controller.abort(); } catch { /* ignore */ }
      failAndSchedule();
      return;
    }
    streamFailures = 0;
    const reader = res.body.getReader();
    const decoder = new TextDecoder("utf-8", { stream: true });
    let buffer = "";
    try {
      while (true) {
        const { value, done } = await reader.read();
        if (done) break;
        if (controller.signal.aborted || !isCurrent()) return;
        buffer += decoder.decode(value, { stream: true });
        const parts = buffer.split(/\r?\n\r?\n/);
        buffer = parts.pop();
        for (const block of parts) handleBlock(block);
      }
      buffer += decoder.decode();
      if (buffer.trim()) handleBlock(buffer);
    } catch {
      if (controller.signal.aborted || !isCurrent()) return;
    }
    if (!controller.signal.aborted && isCurrent()) failAndSchedule();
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
      h = `<div class="card"><div class="card-h"><span class="card-t">${T("pos_hdr")}</span>
        <span class="badge ${buy ? "b-buy" : "b-sell"}">${buy ? T("pos_long") : T("pos_short")}${s.tentative_fill ? T("tentative_fill") : ""}</span></div>
        <div class="muted small">${T("float_pnl")}</div>
        <div class="bigR" style="color:${R >= 0 ? C.up : C.down}">${R >= 0 ? "+" : ""}${R.toFixed(2)} R</div>
        <div class="bar-track" style="background:linear-gradient(90deg, ${buy ? "rgba(255,92,122,.5), rgba(255,255,255,.06) 40%, rgba(46,230,182,.5)" : "rgba(46,230,182,.5), rgba(255,255,255,.06) 60%, rgba(255,92,122,.5)"})">
          <span class="bar-mark" style="left:${pos(s.price)}%"></span>
          <span class="bar-lbl" style="left:${pos(p.sl)}%;color:${C.sl}">SL</span>
          <span class="bar-lbl" style="left:${pos(p.entry)}%;color:${C.entry}">${T("pl_entry")}</span>
          <span class="bar-lbl" style="left:${pos(p.tp1)}%;color:${C.tp}">TP1</span>
          <span class="bar-lbl" style="left:${pos(p.tp2)}%;color:${C.tp}">TP2</span></div>
        <div class="kv"><div><span>${T("entry_lbl")}</span><b class="c-entry">${fx(p.entry)}</b></div>
        <div><span>${T("sl_lbl")}</span><b class="c-sl">${fx(p.sl)}</b></div>
        <div><span>TP1</span><b class="c-tp">${fx(p.tp1)}</b></div>
        <div><span>TP2</span><b class="c-tp">${fx(p.tp2)}</b></div>
        <div><span>${T("risk_per_r")}</span><b>${fx(p.risk)}</b></div>
        <div><span>${T("half_closed_lbl")}</span><b>${p.half_closed ? T("half_closed_yes") : T("half_closed_no")}</b></div>
        ${(o && o.side !== p.side && o.entry) ? `<div><span>${T("rev_exit_lbl")}</span><b class="c-sl">${fx(o.entry)} (${o.kind === "stop" ? T("kind_stop") : T("kind_limit")})</b></div>` : ""}</div>
        <div class="muted small">${T("pos_note")}</div></div>`;
    } else if (o) {
      const dist = s.price != null ? (o.entry - s.price) : null;
      h = `<div class="card"><div class="card-h"><span class="card-t">${T("order_hdr")}</span>
        <span class="badge ${o.side === "buy" ? "b-buy" : "b-sell"}">${o.kind === "stop" ? T("order_stop") : T("order_limit")}${o.side === "buy" ? T("side_long") : T("side_short")}</span></div>
        <div class="kv"><div><span>${T("order_px")}</span><b class="c-entry">${fx(o.entry)}</b></div>
        <div><span>${T("dist_px")}</span><b>${dist == null ? "—" : (dist >= 0 ? "+" : "") + dist.toFixed(2)}</b></div>
        <div><span>${T("sl_lbl")}</span><b class="c-sl">${fx(o.sl)}</b></div>
        <div><span>TP1 / TP2</span><b class="c-tp small">${fx(o.tp1)} / ${fx(o.tp2)}</b></div></div>
        <div class="muted small">${T("order_note")}</div></div>`;
    } else {
      h = `<div class="card"><div class="empty">${T("flat_empty")}</div></div>`;
    }
    if (h !== lastPosHtml) { $("tab-position").innerHTML = h; lastPosHtml = h; }
  }

  function tlItem(st) {
    let time = st.settled_at ? hm(st.settled_at) : (st.t ? hm(st.kind === "decision" ? st.t + S.tf_sec : st.t) : "--:--");
    let line, detail = "";
    if (st.kind === "event") {
      line = `<span class="badge b-ev">${evtLabel(st.event)}</span>` +
        (st.event === "skip" ? T("tl_skip", { n: st.n }) : `${cycleChip(st.cycle)} ${T("tl_zone", { u: fx(st.upper), l: fx(st.lower) })}`);
      detail = st.reason ? `<div class="reason">${esc(st.reason)}</div>` : "";
    } else {
      line = actBadge(st);
      if (st.action === "filled") line += `@ ${fx(st.filled_at)}`;
      else if (st.action === "tp1_partial") line += `@ ${fx(st.exit)}${st.realized_R ? ` <span class="mono small c-tp">+${Number(st.realized_R).toFixed(2)}R</span>` : ""}`;
      else if (st.action === "auto_exit") line += `${esc(I18N.outcome(st.outcome))} @ ${fx(st.exit)}`;
      else if (st.reverse_exit && st.entry) line += `<span class="mono small">${T("tl_exit_only", { px: fx(st.entry) })}</span>`;
      else if (st.entry) line += `<span class="mono small">${fx(st.entry)} / SL ${fx(st.sl)}</span>`;
      else line += `<span class="muted small">${esc((st.reason || "").slice(0, 26))}</span>`;
      if (st.reason) detail = `<div class="reason">${esc(st.reason)}</div>`;
    }
    return `<div class="tl-item"><div class="tl-time">${time}</div><div><div class="tl-line">${line}</div>
      <div class="tl-detail">${detail}</div></div></div>`;
  }

  let tlSig = "";
  function renderTimeline(s) {
    const sig = JSON.stringify([s.timeline.length, s.history.length, s.episode.id, I18N.getLang()]);
    if (sig === tlSig) return;
    tlSig = sig;
    let h = `<div class="tl-ep"><span>${T("tl_current", { id: esc(s.episode.id || "—") })}</span></div>`;
    h += s.timeline.length ? [...s.timeline].reverse().map(tlItem).join("") : `<div class="empty">${T("tl_empty")}</div>`;
    for (const ep of [...s.history].reverse()) {
      const R = ep.R == null ? "—" : (ep.R >= 0 ? "+" : "") + ep.R.toFixed(2) + "R";
      h += `<div class="tl-ep"><span>${esc(ep.episode_id)} · ${esc(I18N.outcome(ep.outcome))}</span>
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
    let t = `${d.settled_at ? hm(d.settled_at) : (d.t ? hm(d.t + s.tf_sec) : "")} · ${actLabel(d.action)}`;
    if (d.side) t += " " + (d.side === "buy" ? T("side_long_word") : T("side_short_word"));
    if (d.entry) t += ` @${fx(d.entry)}`;
    else if (d.action === "tp1_partial" && d.exit) t += ` @${fx(d.exit)}`;
    if (d.reason) t += ` · ${d.reason}`;
    $("summaryText").textContent = t;
  }

  /* ---------------- 设置页 ---------------- */
  let cfgLoaded = false, CFG = {}, trainTimer = null;
  function stopTrainPoll() {
    if (trainTimer) { trainTimer.stop(); trainTimer = null; }
  }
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
        const res = await apiFetch(`/api/experience-cards?${qs.toString()}`, { cache: "no-store" });
        const d = await res.json();
        if (!browserBox.isConnected) return;
        const rows = (d.cards || []).map(c => {
          const rTxt = c.credit_R != null ? `ΔR=${c.credit_R >= 0 ? "+" : ""}${Number(c.credit_R).toFixed(2)}`
            : (c.r != null ? `R=${Number(c.r).toFixed(2)}` : "—");
          const muteTag = c.disabled ? `<span class="card-tag-muted">${T("cards_tag_muted")}</span>` : "";
          return `<div class="card-item ${c.disabled ? "is-disabled" : ""}">
            <div class="card-item-head">
              <span>${muteTag}${esc(c.symbol || "")} ${esc(c.action)} ${esc(c.side)} · <b>${esc(rTxt)}</b></span>
              <span style="display:flex;gap:4px">
                <button type="button" class="card-mute" data-mute-cycle="${esc(cycle)}" data-mute-id="${esc(c.id)}" data-next-disabled="${c.disabled ? "0" : "1"}">${c.disabled ? T("cards_btn_restore") : T("cards_btn_mute")}</button>
                <button type="button" class="card-del" data-del-cycle="${esc(cycle)}" data-del-id="${esc(c.id)}">${T("cards_btn_del")}</button>
              </span>
            </div>
            <div class="muted small">${esc((c.reason || "").slice(0, 140))}</div>
          </div>`;
        }).join("") || `<div class="muted small">${T("cards_none")}</div>`;
        browserBox.innerHTML = `<div class="prog-head">
          <span>${T("cards_match", { cyc: esc(I18N.cycle(cycle)), n: d.filtered_total ?? 0, p: d.page, pages: d.pages })}</span>
          <span style="display:flex;gap:5px">
            <button type="button" class="cost-chip" id="cbPrev" ${d.page <= 1 ? "disabled" : ""}>${T("btn_prev")}</button>
            <button type="button" class="cost-chip" id="cbNext" ${d.page >= d.pages ? "disabled" : ""}>${T("btn_next")}</button>
            <button type="button" class="cost-chip" id="cbClose">${T("btn_collapse")}</button>
          </span>
        </div>
        <div class="card-filter-bar">
          <select class="sel" id="cbPol">
            <option value="all">${T("filt_pol_all")}</option>
            <option value="win">${T("filt_pol_win")}</option>
            <option value="loss">${T("filt_pol_loss")}</option>
            <option value="neutral">${T("filt_pol_neu")}</option>
          </select>
          <select class="sel" id="cbStat">
            <option value="all">${T("filt_st_all")}</option>
            <option value="active">${T("filt_st_act")}</option>
            <option value="disabled">${T("filt_st_dis")}</option>
          </select>
          <input class="txt wide" id="cbQuery" value="${esc(filterQ)}" placeholder="${esc(T("filt_q_ph"))}">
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
            const r = await apiFetch(`/api/experience-cards/${encodeURIComponent(btn.dataset.muteCycle)}/${encodeURIComponent(btn.dataset.muteId)}/toggle`, {
              method: "POST", headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ disabled: nextDisabled }),
            });
            if (r.ok) {
              toast(nextDisabled ? T("toast_muted") : T("toast_restored"));
              await load(); await loadCycleList(cycle, activePage);
            } else { toast(T("toast_op_fail")); btn.disabled = false; }
          };
        });
        browserBox.querySelectorAll("[data-del-id]").forEach(btn => {
          btn.onclick = async () => {
            btn.disabled = true;
            const r = await apiFetch(`/api/experience-cards/${encodeURIComponent(btn.dataset.delCycle)}/${encodeURIComponent(btn.dataset.delId)}`, { method: "DELETE" });
            if (r.ok) { toast(T("toast_deleted")); await load(); await loadCycleList(cycle, activePage); }
            else { toast(T("toast_del_fail")); btn.disabled = false; }
          };
        });
      } catch {
        if (browserBox.isConnected) browserBox.innerHTML = `<div class="muted small">${T("cards_detail_err")}</div>`;
      }
    };
    const load = async () => {
      const id = ++requestId;
      try {
        const response = await apiFetch(`/api/experience-cards`, { cache: "no-store" });
        if (!response.ok) throw new Error("cards_err");
        const data = await response.json();
        if (id !== requestId || !summary.isConnected) return;
        const ready = Number(data.readiness_pct || 0);
        const tgt = data.target_per_side || 30, comp = data.compress_trigger || 45;
        const totalAll = (data.cycles || []).reduce((a, r) => a + (r.total || 0), 0);
        const totalMuted = (data.cycles || []).reduce((a, r) => a + (r.disabled || 0), 0);
        const rows = (data.cycles || []).map(row => `
          <div class="cycle-prog-row" data-cycle="${esc(row.cycle)}" title="${esc(T("cards_row_title"))}">
            <div class="cycle-prog-top">
              <span>${esc(I18N.cycle(row.cycle))}</span>
              <span class="mono">${T("cards_row_meta", {
                total: row.total,
                muted: row.disabled ? T("cards_row_muted", { n: row.disabled }) : "",
                archived: row.archived ? T("cards_row_arch", { n: row.archived }) : "",
                pct: row.readiness_pct,
              })}</span>
            </div>
            <div class="cycle-bars">
              <div>
                <div class="cycle-bar-lbl"><span>${T("cards_pos_side")}</span><span>${row.wins}/${tgt}</span></div>
                <div class="prog-track sm"><div class="prog-fill win" style="width:${row.win_pct}%"></div></div>
              </div>
              <div>
                <div class="cycle-bar-lbl"><span>${T("cards_neg_side")}</span><span>${row.losses}/${tgt}</span></div>
                <div class="prog-track sm"><div class="prog-fill loss" style="width:${row.loss_pct}%"></div></div>
              </div>
            </div>
          </div>`).join("");
        summary.innerHTML = `
          <div class="prog-head">
            <span>${T("cards_total_hdr", { total: totalAll, muted: totalMuted ? T("cards_muted_part", { n: totalMuted }) : "", comp })}</span>
            <b>${ready.toFixed(1)}%</b>
          </div>
          <div class="prog-track"><div class="prog-fill" style="width:${ready}%"></div></div>
          <div class="cycle-prog-list">${rows}</div>`;
        summary.querySelectorAll(".cycle-prog-row").forEach(el => {
          el.onclick = () => loadCycleList(el.dataset.cycle, 1);
        });
      } catch {
        if (id === requestId && summary.isConnected) summary.textContent = T("cards_load_err");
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
        const res = await apiFetch("/api/experience-cards/import", {
          method: "POST", headers: { "Content-Type": "application/json" }, body: text,
        });
        const d = await res.json();
        if (d.ok) { toast(T("toast_imp_ok", { added: d.added, skipped: d.skipped })); load(); }
        else toast(d.error || T("toast_imp_fail"));
      } catch { toast(T("toast_bad_json")); }
    };
    $("diffCardsBtn").onclick = () => $("diffCardsFile").click();
    $("diffCardsFile").onchange = async (e) => {
      const f = e.target.files && e.target.files[0];
      e.target.value = "";
      if (!f) return;
      try {
        const text = await f.text();
        const res = await apiFetch("/api/experience-cards/diff", {
          method: "POST", headers: { "Content-Type": "application/json" }, body: text,
        });
        const d = await res.json();
        if (!d.ok) { toast(d.error || T("toast_diff_fail")); return; }
        const fmtD = v => (v > 0 ? `+${v}` : String(v));
        const fmtAvg = v => (v == null ? "—" : `${v >= 0 ? "+" : ""}${Number(v).toFixed(3)}R`);
        const trs = (d.by_cycle || []).map(r => `<tr>
          <td>${esc(I18N.cycle(r.cycle))}</td><td>${r.baseline_total}→${r.current_total}</td>
          <td>${fmtD(r.delta_wins)}</td><td>${fmtD(r.delta_losses)}</td>
          <td>+${r.added}/-${r.removed}</td></tr>`).join("");
        diffBox.hidden = false;
        diffBox.innerHTML = `<div class="prog-head">
          <span>${T("diff_hdr", { name: esc(f.name) })}</span>
          <button type="button" class="cost-chip" id="closeDiff">${T("btn_collapse")}</button>
        </div>
        <div class="train-stats">
          <span>${T("diff_total")} <b>${d.baseline_total}→${d.current_total}</b></span>
          <span>${T("diff_added")} <b>+${d.added_count}</b></span>
          <span>${T("diff_removed")} <b>-${d.removed_count}</b></span>
          <span>${T("diff_avg_dr")} <b>${fmtAvg(d.baseline_avg_credit_R)} → ${fmtAvg(d.current_avg_credit_R)}</b></span>
        </div>
        <table><thead><tr><th>${T("diff_th_cycle")}</th><th>${T("diff_th_cnt")}</th><th>${T("diff_th_win")}</th><th>${T("diff_th_loss")}</th><th>${T("diff_th_chg")}</th></tr></thead><tbody>${trs}</tbody></table>`;
        $("closeDiff").onclick = () => { diffBox.hidden = true; };
      } catch { toast(T("toast_bad_json")); }
    };

    const renderTrain = (st) => {
      if (!$("trainStatusText")) return;
      const idlePhase = !st.running && (!st.phase_text || st.phase_text === "等待启动");
      $("trainStatusText").textContent = idlePhase ? T("train_idle") : st.phase_text;
      $("trainPct").textContent = `${Number(st.overall_pct || 0).toFixed(1)}%`;
      $("trainBarOverall").style.width = `${Math.min(100, Number(st.overall_pct || 0))}%`;
      $("trainBarEpisode").style.width = `${Math.min(100, Number(st.bar_pct || 0))}%`;
      $("trainStats").innerHTML = `
        <span>${T("train_stat_cards")} <b>+${st.added_cards || 0}</b></span>
        <span>${T("train_stat_wl")} <b>${st.wins || 0}/${st.losses || 0}</b></span>
        <span>${T("train_stat_r")} <b>${Number(st.net_R || 0) >= 0 ? "+" : ""}${Number(st.net_R || 0).toFixed(2)}R</b></span>
        <span>Token <b>${((st.prompt_tokens || 0) + (st.completion_tokens || 0)).toLocaleString()}</b></span>
        <span>${T("train_stat_eta")} <b>${fmtEta(st.eta_s)}</b></span>`;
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
      if (!$("trainStatusText")) { stopTrainPoll(); return true; }
      try {
        const res = await apiFetch("/api/train/status", { cache: "no-store" });
        if (!res.ok) throw new Error("train_status");
        const st = await res.json();
        renderTrain(st);
        if (st.added_cards !== lastCardsCount) {
          lastCardsCount = st.added_cards;
          load();
        }
        if (!st.running) {
          stopTrainPoll();
          load();
        }
        return true;
      } catch { return false; }
    };
    const ensureTrainPoll = () => {
      if (!trainTimer) {
        trainTimer = createPoll(pollTrain, 1200, 60000);
        trainTimer.start(false);
      }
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
      const res = await apiFetch("/api/train/start", {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload),
      });
      const d = await res.json();
      if (!d.ok) { toast(d.error || T("toast_start_fail")); return; }
      renderTrain(d.status);
      ensureTrainPoll();
    };
    $("stopTrain").onclick = async () => {
      const res = await apiFetch("/api/train/stop", { method: "POST" });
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
    stopTrainPoll();
    const isBinance = isBinanceSource(CFG.source);
    const isFutures = CFG.source === "binance";
    const isMT5 = CFG.source === "mt5";
    const sourceHint = isFutures ? T("src_hint_futures")
      : isBinance ? T("src_hint_spot")
      : isMT5 ? T("src_hint_mt5")
      : T("src_hint_tv");
    const symbolHint = isBinance ? T("sym_hint_binance", { kind: isFutures ? T("kind_futures") : T("kind_spot"), ex: isFutures ? "BTCUSDT" : "ETHUSDT" })
      : isMT5 ? T("sym_hint_mt5")
      : T("sym_hint_tv");
    const auxDisabled = isBinance ? "" : "disabled";
    const assistSwitch = (id, name, checked, available, restriction) => available
      ? `<label class="switch"><input type="checkbox" id="${id}" aria-label="${esc(name)}" ${checked ? "checked" : ""}><span class="slider"></span></label>`
      : `<button type="button" class="switch assist-gate" id="${id}" aria-label="${esc(name)} (${esc(restriction)})" aria-haspopup="dialog"><span class="slider" aria-hidden="true"></span></button>`;
    const sa = CFG.sources.map(([v]) => `<option value="${v}">${esc(sourceName(v))}</option>`).join("");
    const iv = CFG.intervals.map(x => `<option value="${x}">${x}</option>`).join("");
    const packOpts = (CFG.strategy_packs || [{ id: "al-brooks-pa", name: "Al Brooks Price Action", name_zh: "Al Brooks 价格行为学" }])
      .map(p => `<option value="${esc(p.id)}">${esc(I18N.getLang() === "zh" ? (p.name_zh || p.name) : p.name)}</option>`).join("");
    const symbolOptions = CFG.presets.map(x => `<option value="${esc(x)}"></option>`).join("");
    $("tab-settings").innerHTML = `
      ${activeId ? `<div class="set-hint">${T("set_cur_mkt", { src: esc(sourceName(CFG.source)), sym: esc(CFG.symbol), iv: esc(CFG.interval) })}</div>` : ''}
      <div class="card"><div class="card-h"><span class="card-t">${T("card_assist")}</span>
        <span class="muted small">${T("binance_only")}</span></div>
        <div class="settings-item">
          <div class="set-row"><label>${T("lbl_of_assist")}</label>
            ${assistSwitch("setOF", T("lbl_of_assist"), CFG.orderflow, isBinance, T("binance_only"))}</div>
          <div class="set-hint">${T("hint_of_assist")}</div>
        </div>
        <div class="settings-item">
          <div class="set-row"><label>${T("lbl_heat_assist")}</label>
            ${assistSwitch("setHeatAI", T("lbl_heat_assist"), CFG.heat_ai, isBinance, T("binance_only"))}</div>
          <div class="set-hint">${T("hint_heat_assist")}</div>
        </div>
      </div>

      <div class="card"><div class="card-h"><span class="card-t">${T("card_source")}</span></div>
        <div class="set-row"><label for="setSource">${T("lbl_source")}</label><select class="sel source-control" id="setSource">${sa}</select></div>
        <div class="set-hint">${sourceHint}</div></div>

      <div class="card"><div class="card-h"><span class="card-t">${T("card_market")}</span></div>
        <form class="set-row" id="symbolForm">
          <label for="setSym">${T("lbl_symbol")}</label>
          <input class="txt" id="setSym" list="symbolOptions" maxlength="${isBinance ? 20 : 64}" autocomplete="off" spellcheck="false" required style="flex:1;min-width:0">
          <datalist id="symbolOptions">${symbolOptions}</datalist>
          <button type="submit" class="icon-btn" id="applySymbol">${T("btn_apply_dec")}</button>
        </form>
        <div class="set-row"><label>${T("lbl_tf")}</label><select class="sel w" id="setTf">${iv}</select></div>
        <div class="set-row"><label>${T("lbl_htf")}</label><span class="set-val" id="setHigh">${T("htf_auto", { tf: CFG.high_interval })}</span></div>
        <div class="set-hint settings-footer">${T("hint_market", { symHint: symbolHint })}</div></div>

      <div class="card experience-cards"><div class="card-h"><span class="card-t">${T("card_cards")}</span>
        <div style="display:flex;gap:4px;flex-wrap:wrap">
          <button type="button" class="icon-btn" id="exportCards" title="${esc(T("btn_export_t"))}">${T("btn_export")}</button>
          <button type="button" class="icon-btn" id="importCardsBtn" title="${esc(T("btn_import_t"))}">${T("btn_import")}</button>
          <button type="button" class="icon-btn" id="diffCardsBtn" title="${esc(T("btn_diff_t"))}">${T("btn_diff")}</button>
          <input type="file" id="importCardsFile" accept=".json,application/json" hidden>
          <input type="file" id="diffCardsFile" accept=".json,application/json" hidden>
          <button type="button" class="icon-btn" id="refreshCards">${T("btn_refresh")}</button>
        </div></div>
        <div id="cardsSummary" class="cards-summary" role="status">${T("cards_loading")}</div>
        <div id="cardDiffBox" class="diff-box" hidden></div>
        <div id="cardBrowserBox" class="card-browser-box" hidden></div>
        <div class="train-box">
          <div class="train-title"><span>${T("train_title")}</span><b id="trainPct" class="mono">0.0%</b></div>
          <div class="train-grid">
            <label>${T("train_sym")}<input class="txt" id="trSym" value="${esc(isBinance ? CFG.symbol : "BTCUSDT")}"></label>
            <label>${T("train_src")}<select class="sel" id="trSrc"><option value="binance_spot">${T("src_binance_spot")}</option><option value="binance">${T("src_binance")}</option></select></label>
            <label>${T("train_tf")}<select class="sel" id="trTf">${iv}</select></label>
            <label>${T("train_dec")}<select class="sel" id="trDecider"><option value="ai">${T("train_dec_ai")}</option><option value="dummy">${T("train_dec_dummy")}</option></select></label>
            <label>${T("train_mode")}<select class="sel" id="trMode"><option value="balanced">${T("train_mode_bal")}</option><option value="walkforward">${T("train_mode_wf")}</option><option value="random">${T("train_mode_rnd")}</option></select></label>
            <label>${T("train_workers")}<input class="txt" id="trWorkers" type="number" min="1" max="8" value="4"></label>
            <label>${T("train_days")}<input class="txt" id="trDays" type="number" min="7" max="365" value="180"></label>
            <label>${T("train_eps")}<input class="txt" id="trEps" type="number" min="1" max="200" value="12"></label>
          </div>
          <label style="display:flex;align-items:center;gap:6px;font-size:11px;color:var(--muted);margin-bottom:6px;cursor:pointer">
            <input type="checkbox" id="trFast"> ${T("train_fast")}
          </label>
          <div class="prog-head"><span id="trainStatusText">${T("train_idle")}</span></div>
          <div class="prog-track"><div class="prog-fill" id="trainBarOverall"></div></div>
          <div class="prog-track sm" style="margin-top:4px"><div class="prog-fill win" id="trainBarEpisode"></div></div>
          <div class="train-stats" id="trainStats"></div>
          <div class="train-log" id="trainLog" hidden></div>
          <div class="set-row settings-actions" style="justify-content:flex-end;gap:8px;margin-top:8px">
            <button type="button" class="icon-btn" id="stopTrain" disabled>${T("btn_stop")}</button>
            <button type="button" class="icon-btn" id="startTrain">${T("btn_start_train")}</button>
          </div>
        </div>
      </div>

      <div class="card"><div class="card-h"><span class="card-t">${T("card_model")}</span>
        <span class="muted small" id="modelModeBadge">${CFG.model && CFG.model.is_custom ? T("badge_custom") : (CFG.model && CFG.model.env_configured ? T("badge_env") : T("badge_nokey"))}</span></div>
        <div class="set-row"><label>${T("lbl_api_url")}</label>
          <input class="txt w" id="setBase" placeholder="https://api.openai.com/v1" value="${esc(CFG.model ? CFG.model.base : "")}"></div>
        <div class="set-row"><label>${T("lbl_model_name")}</label>
          <input class="txt w" id="setModel" placeholder="${esc(T("ph_model_name"))}" value="${esc(CFG.model ? CFG.model.model : "")}"></div>
        <div class="set-row"><label>${T("lbl_api_key")}</label>
          <input class="txt w" id="setKey" type="password" autocomplete="off"
                 placeholder="${CFG.model && CFG.model.has_key ? esc(T("ph_keep_key", { mask: CFG.model.key_mask })) : esc(T("ph_enter_key"))}"></div>
        <div class="set-row"><label>${T("lbl_effort")}</label>
          <select class="sel w" id="setEffort">
            <option value="">${T("opt_eff_def")}</option>
            <option value="low">${T("opt_eff_low")}</option>
            <option value="minimal">${T("opt_eff_min")}</option>
            <option value="medium">${T("opt_eff_med")}</option>
            <option value="off">${T("opt_eff_off")}</option>
          </select></div>
        <div class="set-row"><label>${T("lbl_max_tok")}</label>
          <input class="txt w" id="setMaxTok" type="number" min="0" step="512" value="${CFG.model ? (CFG.model.max_tokens || 0) : 0}" placeholder="${esc(T("ph_no_limit"))}"></div>
        <div class="set-row settings-actions" style="flex-wrap:wrap;gap:8px">
          <button type="button" class="icon-btn" id="testModel">${T("btn_test_conn")}</button>
          <span class="muted small" id="modelMsg" role="status" style="margin-left:auto"></span>
          <button class="icon-btn" id="saveModel">
            <svg viewBox="0 0 24 24"><path d="M5 13l4 4L19 7"/></svg>${T("btn_save_model")}</button></div>
        <div class="set-hint settings-footer">${T("hint_model")}</div></div>

      <div class="card"><div class="card-h"><span class="card-t">${T("card_exec")}</span>
        <span class="exec-badge ${esc((CFG.exec && CFG.exec.mode) || "paper")}" id="execModeBadge">${((CFG.exec && CFG.exec.mode) || "paper").toUpperCase()}</span></div>
        <div class="set-row"><label for="exVenue">${T("lbl_exec_venue")}</label>
          <select class="sel w" id="exVenue">
            <option value="binance">Binance USDT-M Futures</option>
            <option value="okx">OKX V5 Perpetual Swap</option>
            <option value="bybit">Bybit V5 Linear Perpetual</option>
          </select></div>
        <div class="set-row"><label>${T("lbl_exec_mode")}</label>
          <select class="sel w" id="exMode">
            <option value="paper">${T("opt_ex_paper")}</option>
            <option value="testnet">${T("opt_ex_testnet")}</option>
            <option value="live">${T("opt_ex_live")}</option>
          </select></div>
        <div id="exLiveConfirmWrap" class="exec-warn" hidden>
          <div>${T("warn_live_html")}</div>
          <input class="txt" id="exConfirmLive" style="width:100%;margin-top:6px" placeholder="${esc(T("ph_confirm_live"))}">
        </div>
        <div class="set-row"><label for="setApiToken">${T("lbl_api_token_session")}</label>
          <input class="txt w" id="setApiToken" type="password" autocomplete="off" spellcheck="false"
                 placeholder="${esc(T("ph_api_token"))}" value="${esc(getApiToken())}"></div>
        <div class="set-hint">${T("hint_api_token")}</div>
        <div class="exec-exchanges" id="exExchangesBox">${T("ex_exchanges_loading")}</div>
        <div class="exec-safety-box" id="exSafetyBox"></div>
        <div class="train-grid" style="margin-top:6px">
          <label>${T("lbl_ex_risk")}<input class="txt" id="exRisk" type="number" min="1" step="1" value="${CFG.exec ? CFG.exec.risk_usdt : 10}"></label>
          <label>${T("lbl_ex_notional")}<input class="txt" id="exMaxNotional" type="number" min="10" step="10" value="${CFG.exec ? CFG.exec.max_notional_usdt : 200}"></label>
          <label>${T("lbl_ex_lev")}<input class="txt" id="exLev" type="number" min="1" max="20" value="${CFG.exec ? CFG.exec.leverage : 3}"></label>
          <label>${T("lbl_ex_loss")}<input class="txt" id="exMaxLoss" type="number" min="0" step="5" value="${CFG.exec ? CFG.exec.max_daily_loss_usdt : 30}"></label>
          <label>${T("lbl_ex_margin")}<select class="sel" id="exMargin"><option value="ISOLATED">${T("opt_isolated")}</option><option value="CROSSED">${T("opt_crossed")}</option></select></label>
          <label>${T("lbl_ex_work")}<select class="sel" id="exWorkType"><option value="CONTRACT_PRICE">${T("opt_last_px")}</option><option value="MARK_PRICE">${T("opt_mark_px")}</option></select></label>
        </div>
        <details class="blk" style="margin-top:6px"><summary>${T("sum_ex_keys")}</summary>
          <div style="padding:8px;display:grid;gap:6px">
            <div class="set-row"><label>Testnet Key</label>
              <input class="txt w" id="exTestKey" type="password" autocomplete="off" placeholder="${CFG.exec && CFG.exec.testnet_configured ? esc(T("ph_keep_key", { mask: CFG.exec.testnet_key_mask })) : esc(T("ph_test_key"))}"></div>
            <div class="set-row"><label>Testnet Secret</label>
              <input class="txt w" id="exTestSec" type="password" autocomplete="off" placeholder="${CFG.exec && CFG.exec.testnet_configured ? esc(T("ph_configured_keep")) : esc(T("ph_test_sec"))}"></div>
            <div class="set-row" id="exTestPassWrap" hidden><label>Testnet Passphrase</label>
              <input class="txt w" id="exTestPass" type="password" autocomplete="off" placeholder="${esc(T("ph_test_pass"))}"></div>
            <div class="set-row"><label>Live Key</label>
              <input class="txt w" id="exLiveKey" type="password" autocomplete="off" placeholder="${CFG.exec && CFG.exec.live_configured ? esc(T("ph_keep_key", { mask: CFG.exec.live_key_mask })) : esc(T("ph_live_key"))}"></div>
            <div class="set-row"><label>Live Secret</label>
              <input class="txt w" id="exLiveSec" type="password" autocomplete="off" placeholder="${CFG.exec && CFG.exec.live_configured ? esc(T("ph_configured_keep")) : esc(T("ph_live_sec"))}"></div>
            <div class="set-row" id="exLivePassWrap" hidden><label>Live Passphrase</label>
              <input class="txt w" id="exLivePass" type="password" autocomplete="off" placeholder="${esc(T("ph_live_pass"))}"></div>
          </div>
        </details>
        <div class="set-row settings-actions exec-actions">
          <button type="button" class="icon-btn" id="exTestBtn">${T("btn_ex_test")}</button>
          <button type="button" class="icon-btn" id="exRefreshBtn">${T("btn_ex_refresh")}</button>
          <button type="button" class="icon-btn" id="exReconcileBtn">${T("btn_ex_reconcile_now")}</button>
          <button type="button" class="icon-btn exec-ack" id="exAckHaltBtn" hidden>${T("btn_ex_ack_halt")}</button>
          <button type="button" class="icon-btn" id="exSaveBtn">${T("btn_ex_save")}</button>
        </div>
        <div class="set-hint" id="exMsg" role="status" hidden></div>
        <div id="exStatusBox" class="exec-status-box">${T("ex_loading")}</div>
        <div class="set-row settings-actions" style="justify-content:flex-end;margin-top:8px">
          <button type="button" class="icon-btn exec-kill" id="exKillBtn">${T("ex_kill_btn")}</button>
        </div>
        <div class="set-hint settings-footer">${T("hint_exec")}</div></div>

      <div class="card"><div class="card-h"><span class="card-t">${T("card_budget")}</span>
        <span class="muted small" id="budgetStatusBadge">${CFG.budget && CFG.budget.exceeded ? T("budget_tripped") : (CFG.budget ? CFG.budget.date : "")}</span></div>
        <div id="budgetMeter"></div>
        <div class="train-grid" style="margin-top:8px">
          <label>${T("lbl_in_price")}<input class="txt" id="bInPrice" type="number" step="0.01" min="0" value="${CFG.budget ? CFG.budget.input_price_per_1m : 0.15}"></label>
          <label>${T("lbl_out_price")}<input class="txt" id="bOutPrice" type="number" step="0.01" min="0" value="${CFG.budget ? CFG.budget.output_price_per_1m : 0.6}"></label>
          <label>${T("lbl_tok_lim")}<input class="txt" id="bTokLim" type="number" step="10000" min="0" value="${CFG.budget ? CFG.budget.daily_token_limit : 0}"></label>
          <label>${T("lbl_cost_lim")}<input class="txt" id="bCostLim" type="number" step="0.5" min="0" value="${CFG.budget ? CFG.budget.daily_cost_limit_usd : 0}"></label>
        </div>
        <div class="set-row settings-actions" style="justify-content:flex-end;gap:8px">
          <button type="button" class="icon-btn" id="resetBudget">${T("btn_reset_budget")}</button>
          <button type="button" class="icon-btn" id="saveBudget">${T("btn_save_budget")}</button>
        </div>
      </div>

      <div class="card"><div class="card-h"><span class="card-t">${T("card_rules")}</span></div>
        <div class="settings-item">
          <div class="set-row"><label>${T("lbl_prompt_lang")}</label>
            <select class="sel w" id="setPromptLang">
              <option value="en">${T("opt_pl_en")}</option>
              <option value="zh">${T("opt_pl_zh")}</option>
            </select></div>
          <div class="set-hint">${T("hint_prompt_lang")}</div>
        </div>
        <div class="settings-item">
          <div class="set-row"><label>${T("lbl_strategy_pack")}</label>
            <select class="sel w" id="setStrategyPack">${packOpts}</select></div>
          <div class="set-hint">${T("hint_strategy_pack")}</div>
        </div>
        <div class="settings-item">
          <div class="set-row"><label>${T("lbl_rr_policy")}</label>
            <select class="sel w" id="setRrPolicy">
              <option value="preserve_sl">${T("opt_preserve_sl")}</option>
              <option value="clamp_sl">${T("opt_clamp_sl")}</option>
            </select></div>
          <div class="set-hint">${T("hint_rr_policy")}</div>
        </div>
        <div class="settings-item">
          <div class="set-row"><label for="setFocusedSeed">${T("lbl_focused_seed")}</label>
            <label class="switch"><input type="checkbox" id="setFocusedSeed" ${CFG.focused_seed !== false ? "checked" : ""}><span class="slider"></span></label></div>
          <div class="set-hint">${T("hint_focused_seed")}</div>
        </div>
        <div class="settings-item">
          <div class="set-row"><label>${T("lbl_min_tp1")}</label>
            <div class="stepper"><button data-f="min_tp1_atr" data-d="-0.5">−</button>
            <b id="vMinTp1">${CFG.min_tp1_atr}</b><span>ATR</span>
            <button data-f="min_tp1_atr" data-d="0.5">+</button></div></div>
          <div class="set-hint">${T("hint_min_tp1", { n: CFG.min_tp1_retry })}<span id="hintTp1Pts" class="pts"></span></div>
        </div>
        <div class="settings-item">
          <div class="set-row"><label>${T("lbl_zone_w")}</label>
            <div class="stepper"><button data-f="atr_mult" data-d="-0.25">−</button>
            <b id="vAtr">${CFG.atr_mult}</b><span>ATR</span>
            <button data-f="atr_mult" data-d="0.25">+</button></div></div>
          <div class="set-hint">${T("hint_zone_w")}<span id="hintZonePts" class="pts"></span></div>
        </div>
        <div class="settings-item">
          <div class="set-row"><label>${T("lbl_cards_side")}</label>
            <div class="stepper"><button data-f="cards_per_side" data-d="-5">−</button>
            <b id="vCards">${CFG.cards_per_side}</b><span>${T("unit_cards")}</span>
            <button data-f="cards_per_side" data-d="5">+</button></div></div>
          <div class="set-hint">${T("hint_cards_side")}</div>
        </div>
        <div class="settings-item">
          <div class="set-row"><label>${T("lbl_costs")}</label></div>
          <div class="cost-presets">
            <button type="button" class="cost-chip" data-cost="0,0,0">${T("cost_zero")}</button>
            <button type="button" class="cost-chip" data-cost="0.5,1.5,4.0">${T("cost_ftaker")}</button>
            <button type="button" class="cost-chip" data-cost="0.5,1.0,2.0">${T("cost_fmaker")}</button>
            <button type="button" class="cost-chip" data-cost="1.0,2.0,10.0">${T("cost_spot")}</button>
          </div>
          <div class="mini-grid">
            <label>${T("lbl_spread")}<input class="txt" id="cSpread" type="number" step="0.5" min="0" value="${CFG.spread_bps || 0}"></label>
            <label>${T("lbl_slip")}<input class="txt" id="cSlip" type="number" step="0.5" min="0" value="${CFG.slippage_bps || 0}"></label>
            <label>${T("lbl_comm")}<input class="txt" id="cComm" type="number" step="0.5" min="0" value="${CFG.commission_bps || 0}"></label>
          </div>
          <div class="set-row settings-actions" style="justify-content:flex-end;margin-top:6px">
            <button type="button" class="icon-btn" id="saveCosts">${T("btn_save_costs")}</button>
          </div>
        </div>
      </div>

      <div class="card"><div class="card-h"><span class="card-t">${T("card_chart_disp")}</span></div>
        <div class="set-row"><label>${T("lbl_sub_disp")}</label>
          <select class="sel w" id="setSub">
            <option value="vol">${T("opt_sub_vol")}</option><option value="htf">${T("opt_sub_htf")}</option></select></div>
        <div class="set-hint">${T("hint_sub_disp", { tf: CFG.high_interval })}</div></div>

      <div class="card"><div class="card-h"><span class="card-t">${T("card_chart_ov")}</span><span class="muted small">${T("binance_only")}</span></div>
        <div class="settings-item">
          <div class="set-row"><label for="setHeat">${T("lbl_ov_heat")}</label>
            <label class="switch"><input type="checkbox" id="setHeat" aria-describedby="setHeatHint" ${isBinance && showHeat ? "checked" : ""} ${auxDisabled}><span class="slider"></span></label></div>
          <div class="set-hint" id="setHeatHint">${T("hint_ov_heat")}</div>
        </div>
        <div class="settings-item">
          <div class="set-row"><label for="setVP">${T("lbl_ov_vp")}</label>
            <label class="switch"><input type="checkbox" id="setVP" aria-describedby="setVPHint" ${isBinance && showVP ? "checked" : ""} ${auxDisabled}><span class="slider"></span></label></div>
          <div class="set-hint" id="setVPHint">${T("hint_ov_vp")}</div>
        </div>
      </div>

      <details class="blk"><summary>${T("sum_trace")}</summary>
        <div style="padding:8px"><button class="icon-btn" id="traceBtn2">
          <svg viewBox="0 0 24 24"><path d="M20 12a8 8 0 1 1-2.3-5.7"/><path d="M20 4v5h-5"/></svg>${T("btn_load")}</button>
          <div id="traceBody" class="muted small" style="margin-top:8px">${T("trace_prompt_hint")}</div></div>
      </details>

      <div class="card"><div class="card-h"><span class="card-t">${T("card_notify")}</span>
        <span class="muted small" id="feishuStatus">${CFG.feishu_configured ? T("feishu_on") : T("feishu_off")}</span></div>
        <div class="set-row"><label for="setFeishu">${T("lbl_feishu")}</label>
          <input class="txt w" id="setFeishu" type="password" autocomplete="off" spellcheck="false"
                 placeholder="https://open.feishu.cn/open-apis/bot/v2/hook/…"></div>
        <div class="set-row settings-actions" style="justify-content:flex-end;flex-wrap:wrap;gap:8px">
          <button class="icon-btn" id="clearFeishu" ${CFG.feishu_configured ? "" : "disabled"}>${T("btn_feishu_off")}</button>
          <button class="icon-btn" id="saveFeishu">${T("btn_feishu_save")}</button>
          <button type="button" class="icon-btn" id="testFeishu" ${CFG.feishu_configured ? "" : "disabled"}>${T("btn_feishu_test")}</button></div>
        <div class="set-hint" id="feishuTestResult" role="status" hidden></div>
        <hr style="border:0;border-top:1px solid rgba(255,255,255,.07);margin:10px 0">
        <div class="set-row"><label>${T("lbl_n_level")}</label>
          <select class="sel w" id="nLevel">
            <option value="all">${T("opt_nl_all")}</option>
            <option value="fills_and_exits">${T("opt_nl_fe")}</option>
            <option value="exits_only">${T("opt_nl_ex")}</option>
          </select></div>
        <div class="set-row"><label>Telegram Token</label>
          <input class="txt w" id="nTgToken" type="password" autocomplete="off" placeholder="${CFG.notify && CFG.notify.telegram_configured ? esc(T("ph_keep_key", { mask: CFG.notify.telegram_token_mask })) : "123456:ABC..."}"></div>
        <div class="set-row"><label>${T("lbl_tg_chat")}</label>
          <input class="txt w" id="nTgChat" value="${esc(CFG.notify ? CFG.notify.telegram_chat_id : "")}" placeholder="${esc(T("ph_tg_chat"))}"></div>
        <div class="set-row"><label>Discord Webhook</label>
          <input class="txt w" id="nDiscord" type="password" autocomplete="off" placeholder="${CFG.notify && CFG.notify.discord_configured ? esc(T("ph_configured_keep")) : "https://discord.com/api/webhooks/…"}"></div>
        <div class="set-row"><label>${T("lbl_wecom")}</label>
          <input class="txt w" id="nWecom" type="password" autocomplete="off" placeholder="${CFG.notify && CFG.notify.wecom_configured ? esc(T("ph_configured_keep")) : "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=…"}"></div>
        <div class="set-row"><label>${T("lbl_custom_hook")}</label>
          <input class="txt w" id="nCustom" type="password" autocomplete="off" placeholder="${CFG.notify && CFG.notify.custom_configured ? esc(T("ph_configured_keep")) : "https://example.com/hook"}"></div>
        <div class="set-row settings-actions" style="justify-content:flex-end;flex-wrap:wrap;gap:8px">
          <button type="button" class="icon-btn" id="saveNotify">${T("btn_save_notify")}</button>
          <button type="button" class="icon-btn" id="testNotify">${T("btn_test_notify")}</button>
        </div>
        <div class="set-hint" id="notifyTestResult" role="status" hidden></div>
        <div class="set-hint settings-footer">${T("hint_notify")}</div></div>`;

    if ($("trSrc")) $("trSrc").value = isBinance ? CFG.source : "binance_spot";
    if ($("trTf")) $("trTf").value = CFG.interval;
    if ($("setEffort")) $("setEffort").value = (CFG.model && CFG.model.reasoning_effort) || "";
    if ($("setPromptLang")) $("setPromptLang").value = CFG.prompt_lang || "zh";
    if ($("setStrategyPack")) $("setStrategyPack").value = CFG.strategy_pack || "al-brooks-pa";
    if ($("setRrPolicy")) $("setRrPolicy").value = CFG.rr_policy || "preserve_sl";
    if ($("nLevel")) $("nLevel").value = (CFG.notify && CFG.notify.level) || "all";
    if ($("exMode") && CFG.exec) {
      if ($("exVenue")) $("exVenue").value = CFG.exec.exchange || "binance";
      $("exMode").value = CFG.exec.mode || "paper";
      $("exMargin").value = CFG.exec.margin_type || "ISOLATED";
      $("exWorkType").value = CFG.exec.working_type || "CONTRACT_PRICE";
    }
    const tokenInput = $("setApiToken");
    if (tokenInput) {
      tokenInput.value = getApiToken();
      tokenInput.oninput = () => setApiToken(tokenInput.value);
      tokenInput.onchange = () => {
        const changed = setApiToken(tokenInput.value);
        if (changed || streamTokenUsed !== getApiToken()) {
          streamFailures = 0;
          connectStream();
        }
      };
    }
    const liveConfirmRequired = () => !(CFG.exec && CFG.exec.live_confirm_required === false);
    const updateVenueFields = () => {
      const venue = ($("exVenue") && $("exVenue").value) || "binance";
      const isOkx = venue === "okx";
      if ($("exTestPassWrap")) $("exTestPassWrap").hidden = !isOkx;
      if ($("exLivePassWrap")) $("exLivePassWrap").hidden = !isOkx;
      const c = CFG.exec || {};
      const tnReady = Boolean(c[`${venue}_testnet_configured`] ?? (venue === (c.exchange || "binance") && c.testnet_configured));
      const lvReady = Boolean(c[`${venue}_live_configured`] ?? (venue === (c.exchange || "binance") && c.live_configured));
      const tnMask = c[`${venue}_testnet_key_mask`] || c.testnet_key_mask || "";
      const lvMask = c[`${venue}_live_key_mask`] || c.live_key_mask || "";
      if ($("exTestKey")) $("exTestKey").placeholder = tnReady ? T("ph_keep_key", { mask: tnMask }) : T("ph_test_key");
      if ($("exTestSec")) $("exTestSec").placeholder = tnReady ? T("ph_configured_keep") : T("ph_test_sec");
      if ($("exLiveKey")) $("exLiveKey").placeholder = lvReady ? T("ph_keep_key", { mask: lvMask }) : T("ph_live_key");
      if ($("exLiveSec")) $("exLiveSec").placeholder = lvReady ? T("ph_configured_keep") : T("ph_live_sec");
      if (isOkx) {
        if ($("exTestPass")) $("exTestPass").placeholder = c.okx_testnet_passphrase_configured ? T("ph_configured_keep") : T("ph_test_pass");
        if ($("exLivePass")) $("exLivePass").placeholder = c.okx_live_passphrase_configured ? T("ph_configured_keep") : T("ph_live_pass");
      }
    };
    const updateLiveConfirmVis = () => {
      const venue = ($("exVenue") && $("exVenue").value) || "binance";
      const prevVenue = (CFG.exec && CFG.exec.exchange) || "binance";
      const switchingLive = $("exMode").value === "live" && (!CFG.exec || CFG.exec.mode !== "live" || venue !== prevVenue);
      $("exLiveConfirmWrap").hidden = !(switchingLive && liveConfirmRequired());
    };
    if ($("exVenue")) $("exVenue").onchange = () => { updateVenueFields(); updateLiveConfirmVis(); };
    $("exMode").onchange = updateLiveConfirmVis;
    updateVenueFields();
    updateLiveConfirmVis();

    const loadExecStatus = async () => {
      const box = $("exStatusBox");
      if (!box) return;
      try {
        const res = await apiFetch(`/api/exec/status?symbol=${encodeURIComponent(CFG.symbol || "BTCUSDT")}`, { cache: "no-store" });
        const d = await res.json();
        if (!box.isConnected) return;
        updateSafetyBanner(d);
        renderExecSafetyBox($("exSafetyBox"), d);
        const c = d.config || {};
        if (CFG.exec && c.live_confirm_required !== undefined) {
          CFG.exec.live_confirm_required = c.live_confirm_required;
          updateLiveConfirmVis();
        }
        const info = execSafetyInfo(d);
        const ackBtn = $("exAckHaltBtn");
        if (ackBtn) ackBtn.hidden = !(info.reconcileHalted || info.safetyHalted);
        const badge = $("execModeBadge");
        if (badge) { badge.textContent = (c.mode || "paper").toUpperCase(); badge.className = `exec-badge ${c.mode || "paper"}`; }
        if (c.mode === "paper") {
          const logs = (d.logs || []).slice(-5).map(l => `${l.time} [${l.action}] ${l.detail}`).join("\n");
          box.innerHTML = `<div class="muted small">${T("ex_paper_html")}</div>`
            + (logs ? `<div class="train-log">${esc(logs)}</div>` : "");
          return;
        }
        if (d.error) {
          box.innerHTML = `<div class="exec-warn">${T("ex_sync_err", { err: esc(d.error) })}</div>`;
          return;
        }
        const a = d.account || {}, p = d.position || {}, orders = d.open_orders || [];
        const pnlColor = (a.total_unrealized_pnl || 0) >= 0 ? "var(--up)" : "var(--down)";
        const posTxt = p.abs_qty > 0
          ? T("ex_pos_detail", {
              side: p.side === "buy" ? T("side_long_word") : T("side_short_word"),
              qty: p.abs_qty,
              px: p.entry_price,
              pnl: `${Number(p.unrealized_pnl || 0) >= 0 ? "+" : ""}${Number(p.unrealized_pnl || 0).toFixed(2)}`,
            })
          : T("watch_flat");
        const logs = (d.logs || []).slice(-6).map(l => `${l.time} ${l.ok ? "✓" : "✗"} [${l.action}] ${l.detail}`).join("\n");
        box.innerHTML = `
          <div class="train-stats" style="margin-top:0">
            <span>${T("ex_wallet")} <b>${Number(a.total_wallet_balance || 0).toFixed(2)}U</b></span>
            <span>${T("ex_avail")} <b>${Number(a.available_balance || 0).toFixed(2)}U</b></span>
            <span>${T("ex_upnl")} <b style="color:${pnlColor}">${Number(a.total_unrealized_pnl || 0) >= 0 ? "+" : ""}${Number(a.total_unrealized_pnl || 0).toFixed(2)}U</b></span>
            <span>${T("ex_daily")} <b>${Number(c.daily_realized_pnl_usdt || 0) >= 0 ? "+" : ""}${Number(c.daily_realized_pnl_usdt || 0).toFixed(2)}U</b></span>
          </div>
          <div class="muted small" style="margin-top:5px">${T("ex_pos_line", { sym: esc(CFG.symbol), pos: esc(posTxt), n: orders.length })}${c.daily_loss_tripped ? T("ex_daily_tripped") : ""}</div>
          ${logs ? `<div class="train-log">${esc(logs)}</div>` : ""}`;
      } catch {
        if (box.isConnected) box.innerHTML = `<div class="muted small">${T("ex_read_err")}</div>`;
      }
    };
    const loadExchanges = async () => {
      const box = $("exExchangesBox");
      if (!box) return;
      try {
        const res = await apiFetch("/api/exec/exchanges", { cache: "no-store" });
        const d = await res.json();
        if (!box.isConnected) return;
        const rows = (d.exchanges || []).map(x => `<div class="ex-item">
          <span class="ex-name">${esc(x.name || x.id || "")}</span>
          <span class="ex-wired ${x.execution_wired ? "wired" : "adapter"}">${x.execution_wired ? T("ex_badge_live_wired") : T("ex_badge_adapter_only")}</span>
        </div>`).join("");
        box.innerHTML = `<div class="ex-exchanges-hdr">${T("ex_exchanges_hdr")}</div>`
          + (rows || `<div class="muted small">${T("ex_exchanges_err")}</div>`);
      } catch {
        if (box.isConnected) box.innerHTML = `<div class="muted small">${T("ex_exchanges_err")}</div>`;
      }
    };
    const localPositionPayload = () => {
      const p = S && S.position;
      return p ? { side: p.side, sl: p.sl, tp1: p.tp1, tp2: p.tp2 } : null;
    };
    $("exRefreshBtn").onclick = () => { loadExecStatus(); loadExchanges(); };
    $("exReconcileBtn").onclick = async () => {
      const msg = $("exMsg");
      if (msg) { msg.hidden = false; msg.textContent = T("ex_reconcile_running"); }
      try {
        const payload = { symbol: CFG.symbol || "BTCUSDT" };
        const lp = localPositionPayload();
        if (lp) payload.local_position = lp;
        const res = await apiFetch("/api/exec/reconcile", {
          method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload),
        });
        const d = await res.json();
        if (!res.ok || d.ok === false) {
          if (msg) msg.textContent = T("ex_reconcile_fail", { err: d.error || d.status || res.status });
        } else {
          const statusTxt = reconcileStatusLabel(d.status || d.reconcile_last_status || "ok");
          if (msg) msg.textContent = T("ex_reconcile_done", { status: statusTxt });
          toast(T("ex_reconcile_done", { status: statusTxt }));
        }
      } catch (e) {
        if (msg) msg.textContent = T("ex_reconcile_fail", { err: e.message || e });
      }
      loadExecStatus();
    };
    $("exAckHaltBtn").onclick = async () => {
      if (!confirm(T("ex_ack_confirm", { sym: CFG.symbol || "BTCUSDT" }))) return;
      const msg = $("exMsg");
      if (msg) { msg.hidden = false; msg.textContent = T("ex_ack_running"); }
      try {
        const res = await apiFetch("/api/exec/reconcile", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ symbol: CFG.symbol || "BTCUSDT", acknowledge: true }),
        });
        const d = await res.json();
        if (!res.ok || d.ok === false) {
          if (msg) msg.textContent = T("ex_ack_fail", { err: d.error || d.status || res.status });
        } else {
          if (msg) msg.textContent = T("ex_ack_done");
          toast(T("ex_ack_done"));
        }
      } catch (e) {
        if (msg) msg.textContent = T("ex_ack_fail", { err: e.message || e });
      }
      loadExecStatus();
    };
    loadExchanges();
    $("exSaveBtn").onclick = async () => {
      const msg = $("exMsg"); msg.hidden = false; msg.textContent = T("msg_saving");
      const venue = ($("exVenue") && $("exVenue").value) || "binance";
      const prefix = venue === "binance" ? "" : `${venue}_`;
      const payload = {
        exchange: venue,
        mode: $("exMode").value,
        confirm_live: ($("exConfirmLive").value || "").trim(),
        risk_usdt: parseFloat($("exRisk").value || "10"),
        max_notional_usdt: parseFloat($("exMaxNotional").value || "200"),
        leverage: parseInt($("exLev").value || "3", 10),
        max_daily_loss_usdt: parseFloat($("exMaxLoss").value || "30"),
        margin_type: $("exMargin").value,
        working_type: $("exWorkType").value,
        [`${prefix}testnet_api_key`]: $("exTestKey").value.trim(),
        [`${prefix}testnet_api_secret`]: $("exTestSec").value.trim(),
        [`${prefix}live_api_key`]: $("exLiveKey").value.trim(),
        [`${prefix}live_api_secret`]: $("exLiveSec").value.trim(),
      };
      if (venue === "okx") {
        payload.okx_testnet_passphrase = ($("exTestPass") && $("exTestPass").value.trim()) || "";
        payload.okx_live_passphrase = ($("exLivePass") && $("exLivePass").value.trim()) || "";
      }
      const res = await apiFetch("/api/exec/config", {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload),
      });
      const d = await res.json();
      if (!d.ok) {
        msg.textContent = d.error || T("ex_save_fail");
        if (CFG.exec) {
          if ($("exVenue")) { $("exVenue").value = CFG.exec.exchange || "binance"; syncSelect($("exVenue")); }
          $("exMode").value = CFG.exec.mode; syncSelect($("exMode"));
        }
        updateVenueFields();
        updateLiveConfirmVis();
        return;
      }
      CFG.exec = d.config;
      $("exTestKey").value = $("exTestSec").value = $("exLiveKey").value = $("exLiveSec").value = $("exConfirmLive").value = "";
      if ($("exTestPass")) $("exTestPass").value = "";
      if ($("exLivePass")) $("exLivePass").value = "";
      updateVenueFields();
      updateLiveConfirmVis();
      msg.textContent = T("ex_saved_mode", { mode: `${(d.config.exchange || venue).toUpperCase()} / ${d.config.mode.toUpperCase()}` });
      loadExecStatus();
    };
    $("exTestBtn").onclick = async () => {
      const msg = $("exMsg"); msg.hidden = false;
      const targetMode = $("exMode").value === "live" ? "live" : "testnet";
      msg.textContent = T("ex_testing", { mode: targetMode.toUpperCase() });
      const res = await apiFetch("/api/exec/test", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ mode: targetMode }),
      });
      const d = await res.json();
      if (d.ok) {
        msg.textContent = T("ex_test_ok", { mode: d.mode.toUpperCase(), ms: d.latency_ms, bal: Number(d.account.total_wallet_balance).toFixed(2) });
        loadExecStatus();
      } else {
        msg.textContent = T("msg_conn_fail", { err: d.error || T("trace_unknown") });
      }
    };
    $("exKillBtn").onclick = async () => {
      if (!confirm(T("ex_kill_confirm", { sym: CFG.symbol }))) return;
      const msg = $("exMsg"); msg.hidden = false; msg.textContent = T("ex_killing");
      const res = await apiFetch("/api/exec/emergency-close", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ symbol: CFG.symbol }),
      });
      const d = await res.json();
      msg.textContent = d.ok ? (d.detail || T("ex_kill_done")) : (d.error || T("ex_kill_err"));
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
          <span>${T("budget_today", { tok: b.total_tokens.toLocaleString(), calls: b.calls })}</span>
          <b>$${Number(b.estimated_cost_usd || 0).toFixed(4)}</b>
        </div>
        ${hasLim ? `<div class="prog-track sm"><div class="prog-fill ${pct >= 85 ? "warn" : ""}" style="width:${pct.toFixed(1)}%"></div></div>` : `<div class="muted small">${T("budget_unlimited")}</div>`}`;
      const badge = $("budgetStatusBadge");
      if (badge) badge.textContent = b.exceeded ? T("budget_tripped") : b.date;
    };
    renderBudget(CFG.budget);
    $("saveBudget").onclick = async () => {
      const r = await postCfg({ budget: {
        input_price_per_1m: parseFloat($("bInPrice").value || "0"),
        output_price_per_1m: parseFloat($("bOutPrice").value || "0"),
        daily_token_limit: parseInt($("bTokLim").value || "0", 10),
        daily_cost_limit_usd: parseFloat($("bCostLim").value || "0"),
      }});
      if (r && r.config) { CFG = r.config; renderBudget(CFG.budget); toast(T("toast_budget_saved")); }
    };
    $("resetBudget").onclick = async () => {
      const res = await apiFetch("/api/budget/reset", { method: "POST" });
      const d = await res.json();
      if (d.ok) { CFG.budget = d.budget; renderBudget(d.budget); toast(T("toast_budget_reset")); }
    };
    $("setPromptLang").onchange = async () => {
      const r = await postCfg({ prompt_lang: $("setPromptLang").value });
      if (r) CFG = r.config;
    };
    $("setStrategyPack").onchange = async () => {
      const r = await postCfg({ strategy_pack: $("setStrategyPack").value });
      if (r) CFG = r.config;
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
      if (r) { CFG = r.config; toast(T("toast_costs_saved")); }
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
        toast(T("toast_notify_saved"));
      }
    };
    $("testNotify").onclick = async () => {
      const box = $("notifyTestResult"); box.hidden = false; box.textContent = T("msg_notify_testing");
      try {
        const res = await apiFetch("/api/notify/test", {
          method: "POST", headers: { "Content-Type": "application/json" }, body: "{}",
        });
        const d = await res.json();
        if (d.ok) {
          box.textContent = T("msg_notify_ok", { chs: Object.keys(d.channels || {}).join(" / ") });
        } else {
          box.textContent = d.error || T("msg_notify_fail", { chs: JSON.stringify(d.channels || {}) });
        }
      } catch (e) { box.textContent = T("msg_req_fail", { err: e.message || e }); }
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
      if (!symbol) { toast(T("toast_enter_sym")); input.focus(); return; }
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
      ["setOF", "orderflow", isBinance, "binance_spot", sourceName("binance_spot"), T("dlg_ba_of_msg")],
      ["setHeatAI", "heat_ai", isBinance, "binance_spot", sourceName("binance_spot"), T("dlg_ba_heat_msg")],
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
          $("binanceAssistTitle").textContent = T("dlg_ba_title");
          $("binanceAssistDesc").textContent = message;
          const btn = $("switchToBinance");
          btn.textContent = T("dlg_ba_switch_to", { label });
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
        msg.textContent = T("msg_save_key_first");
        return;
      }
      btn.disabled = save.disabled = true;
      msg.textContent = T("msg_testing");
      try {
        const res = await apiFetch("/api/model/test", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: "{}",
        });
        const d = await res.json();
        if (d.ok) {
          msg.textContent = T("msg_conn_ok", { ms: d.latency_ms });
        } else {
          msg.textContent = T("msg_conn_fail", { err: d.error || T("trace_unknown") });
        }
      } catch (e) {
        msg.textContent = T("msg_req_fail", { err: e.message || e });
      } finally {
        btn.disabled = save.disabled = false;
      }
    };
    $("saveModel").onclick = async () => {
      const msg = $("modelMsg"); msg.textContent = T("msg_saving");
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
        $("setKey").placeholder = m.has_key ? T("ph_keep_key", { mask: m.key_mask }) : T("ph_enter_key");
        const badge = $("modelModeBadge");
        if (badge) badge.textContent = m.is_custom ? T("badge_custom") : (m.env_configured ? T("badge_env") : T("badge_nokey"));
        msg.textContent = T("msg_saved");
        setTimeout(() => { if (msg.textContent === T("msg_saved")) msg.textContent = ""; }, 2500);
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
        $("feishuStatus").textContent = CFG.feishu_configured ? T("feishu_on") : T("feishu_off");
      }
      save.disabled = false;
      clear.disabled = test.disabled = !CFG.feishu_configured;
    };
    $("saveFeishu").onclick = () => {
      const url = $("setFeishu").value.trim();
      if (!url) { toast(T("toast_feishu_url")); return; }
      updateFeishu(url);
    };
    $("clearFeishu").onclick = () => updateFeishu("");
    $("testFeishu").onclick = async () => {
      const test = $("testFeishu"), save = $("saveFeishu"), clear = $("clearFeishu");
      const status = $("feishuTestResult");
      status.hidden = false;
      if ($("setFeishu").value.trim()) {
        status.textContent = T("msg_feishu_save_first");
        return;
      }
      test.disabled = save.disabled = clear.disabled = true;
      status.textContent = T("msg_feishu_sending");
      try {
        const response = await apiFetch("/api/feishu/test", {
          method: "POST", headers: { "content-type": "application/json" }, body: "{}",
        });
        const result = await response.json();
        status.textContent = result.ok ? T("msg_feishu_ok") : (result.error || T("msg_feishu_fail"));
      } catch {
        status.textContent = T("msg_feishu_conn_err");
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

      const lbl = btn.querySelector(".c-sel-lbl");
      const sync = () => {
        const opt = sel.selectedOptions && sel.selectedOptions[0];
        const text = opt ? opt.textContent : (sel.value || "—");
        lbl.textContent = text;
        btn.title = text;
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
      const r = await (await apiFetch("/api/config", { method: "POST", headers: { "content-type": "application/json", ...marketHeaders() }, body: JSON.stringify(body) })).json();
      if (current !== view || !matchesView(r.config || {})) return null;
      if (!r.ok) { toast(r.error || T("toast_cfg_fail")); return null; }
      const sep = I18N.getLang() === "zh" ? "、" : ", ";
      toast(T("toast_cfg_ok", { list: (r.changed || []).map(I18N.changedField).join(sep) }));
      if (activeId) { loadState(); loadMarkets(); }
      return r;
    } catch { if (view === current) toast(T("toast_cfg_fail")); return null; }
  }

  async function loadTrace() {
    $("traceBody").innerHTML = `<div class="muted small">${T("trace_loading")}</div>`;
    const current = view, t = await readView('/api/trace');
    if (current !== view || !$('traceBody')) return;
    if (!t || !t.user) { $("traceBody").innerHTML = `<div class="empty">${T("trace_empty")}</div>`; return; }
    const blk = (title, body, open) => `<details class="blk"${open ? " open" : ""}><summary>${T("trace_chars", { title, n: (body || "").length })}</summary><pre>${esc(body || T("trace_empty_val"))}</pre></details>`;
    const nCards = (t.cards_text || "").split("[例").length - 1;
    const phase = I18N.phaseName(t.phase);
    const endLabels = { done: T("trace_end_done"), eof: T("trace_end_eof"), response: T("trace_end_resp"), error: T("trace_end_err") };
    const diagnostics = Array.isArray(t.attempts) && t.attempts.length ? t.attempts.map(a => {
      const end = endLabels[a.termination] || T("trace_unknown");
      const parsed = a.json_parsed ? T("trace_parsed_ok") : T("trace_parsed_fail");
      return T("trace_attempt", {
        a: a.attempt, fr: a.finish_reason ?? T("trace_na"), end,
        r: a.reasoning_chars, c: a.content_chars, parsed,
      }) + (a.error_type ? ` · ${a.error_type}` : "");
    }).join("\n\n") : T("trace_no_diag");
    $("traceBody").innerHTML =
      `<div class="muted small" style="margin-bottom:8px">${T("trace_phase", { phase: esc(phase || T("trace_unknown")) })}</div>` +
      blk(T("trace_diag"), diagnostics, true) +
      blk(T("trace_raw"), t.raw_output, true) +
      blk(T("trace_cards", { n: nCards }), t.cards_text) +
      blk(T("trace_user"), t.user) +
      blk(T("trace_sys"), t.system);
  }

  let toastTimer;
  function toast(msg) {
    const el = $("toast");
    el.textContent = msg; el.classList.add("show");
    clearTimeout(toastTimer); toastTimer = setTimeout(() => el.classList.remove("show"), 4000);
  }

  /* ---------------- 交互 ---------------- */
  $("langSwitch")?.addEventListener("click", e => {
    const btn = e.target.closest("[data-lang-btn]");
    if (!btn) return;
    I18N.setLang(btn.dataset.langBtn);
  });
  I18N.onChange(() => {
    applySubMode();
    plSig = ""; mkSig = ""; ovSig = ""; lastDecHtml = ""; lastPosHtml = ""; tlSig = "";
    if (S && !S.booting) {
      renderTop(S);
      setPriceLines(S);
      setEvents(S);
      renderDecision(S);
      renderPosition(S);
      renderTimeline(S);
      renderSummary(S);
    }
    if (marketData) renderMarkets(marketData);
    for (const g of segs.values()) {
      const sepB = g.el.querySelector(".seg-sep b");
      if (sepB) sepB.textContent = I18N.phaseName(g.phase);
      const thTag = g.el.querySelector(".think-tag");
      if (thTag) thTag.textContent = T("thinking_tag");
      g.chipSig = "";
    }
    scheduleTypeLoop();
    if ($("tab-settings").classList.contains("active") && CFG && CFG.source) {
      loadSettings(CFG);
    }
  });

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
      const res = await apiFetch('/api/toggle', { method: 'POST', headers: marketHeaders() });
      if (!res.ok && view === current) toast(T("toast_toggle_fail"));
      if (view === current) { loadState(); if (activeId) loadMarkets(); }
    } catch { if (view === current) toast(T("err_disconnected")); }
  };

  async function refreshExecSafety() {
    try {
      const sym = (S && S.symbol) || (CFG && CFG.symbol) || "BTCUSDT";
      const res = await apiFetch(`/api/exec/status?symbol=${encodeURIComponent(sym)}`, { cache: "no-store" });
      if (!res.ok) return false;
      const d = await res.json();
      updateSafetyBanner(d);
      return true;
    } catch { return false; }
  }
  const statePoller = createPoll(loadState, 1000, 60000);
  const barsPoller = createPoll(loadBars, 2500, 60000);
  const heatPoller = createPoll(loadHeat, 3000, 60000);
  const execSafetyPoller = createPoll(refreshExecSafety, 15000, 60000);
  const allPollers = [statePoller, barsPoller, heatPoller, marketPoller, execSafetyPoller];
  function teardownPollers() {
    for (const p of allPollers) p.stop();
    stopTrainPoll();
    disconnectStream();
    streamFailures = 0;
    view.abort();
    if (toastTimer) { clearTimeout(toastTimer); toastTimer = null; }
  }
  window.addEventListener("beforeunload", teardownPollers);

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
    if (!streamController) connectStream();
    for (const p of allPollers) p.poke();
  });

  statePoller.start(true);
  barsPoller.start(false);
  heatPoller.start(false);
  execSafetyPoller.start(true);
})();
