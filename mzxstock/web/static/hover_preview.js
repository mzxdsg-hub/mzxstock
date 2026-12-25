/* Package A: Universal Hover Mini-Chart Preview (Realtime Intraday / 5-Day K-Line / 5-Day Turnover)
 * Works across ALL tabs & tables via delegated [data-hover-sym][data-hover-kind] attributes.
 * Hovering any cell on a stock fetches /api/stock/{sym}/mini once and caches for 5 min in memory.
 */
(function () {
  const miniCache = new Map(); // sym -> { ts, data }
  const CACHE_TTL_MS = 5 * 60 * 1000;
  let hoverTimer = null;
  let hideTimer = null;
  let activeKey = "";

  function ensurePopover() {
    let el = document.getElementById("mzx-hover-preview");
    if (el) return el;
    el = document.createElement("div");
    el.id = "mzx-hover-preview";
    el.className = "mzx-hover-preview hidden";
    el.innerHTML = `
      <div class="mzx-hp-head">
        <strong id="mzx-hp-title">--</strong>
        <span id="mzx-hp-meta" class="muted">--</span>
      </div>
      <div class="mzx-hp-canvas-wrap">
        <canvas id="mzx-hp-canvas"></canvas>
      </div>
      <div class="mzx-hp-foot muted" id="mzx-hp-foot">--</div>
    `;
    el.addEventListener("mouseenter", () => {
      if (hideTimer) clearTimeout(hideTimer);
    });
    el.addEventListener("mouseleave", () => scheduleHide());
    document.body.appendChild(el);
    return el;
  }

  function positionPopover(el, anchorRect) {
    const w = 310;
    const h = 205;
    let left = anchorRect.right + 10;
    let top = anchorRect.top - 24;
    if (left + w > window.innerWidth - 12) {
      left = Math.max(12, anchorRect.left - w - 10);
    }
    if (top + h > window.innerHeight - 12) {
      top = Math.max(12, window.innerHeight - h - 12);
    }
    if (top < 12) top = 12;
    el.style.left = `${Math.round(left)}px`;
    el.style.top = `${Math.round(top)}px`;
  }

  function setupCanvas(cv) {
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    const w = 286;
    const h = 132;
    cv.width = Math.round(w * dpr);
    cv.height = Math.round(h * dpr);
    cv.style.width = `${w}px`;
    cv.style.height = `${h}px`;
    const ctx = cv.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);
    return { ctx, w, h };
  }

  function drawIntradayMini(cv, data) {
    const { ctx, w, h } = setupCanvas(cv);
    const intra = data.intraday || {};
    const ticks = intra.ticks || [];
    const pre = Number(intra.prev_close || 0);
    if (!ticks.length || pre <= 0) {
      ctx.fillStyle = "#94a3b8";
      ctx.font = "12px sans-serif";
      ctx.fillText("暂无今日实时分时数据", 80, 68);
      return "暂无今日分时";
    }
    const prices = ticks.map((t) => Number(t.price || pre));
    const maxDev = Math.max(
      0.015,
      ...prices.map((p) => Math.abs(p - pre) / pre)
    );
    const pMax = pre * (1 + maxDev * 1.15);
    const pMin = pre * (1 - maxDev * 1.15);
    const padL = 6, padR = 6, padT = 8, padB = 26;
    const plotW = w - padL - padR;
    const plotH = h - padT - padB;
    const xOf = (i) => padL + (i / Math.max(1, ticks.length - 1)) * plotW;
    const yOf = (p) => padT + ((pMax - p) / Math.max(1e-6, pMax - pMin)) * plotH;

    // Zero baseline
    const y0 = yOf(pre);
    ctx.strokeStyle = "rgba(148,163,184,0.45)";
    ctx.setLineDash([3, 3]);
    ctx.beginPath();
    ctx.moveTo(padL, y0);
    ctx.lineTo(w - padR, y0);
    ctx.stroke();
    ctx.setLineDash([]);

    // Mini volume bars at bottom
    const maxVol = Math.max(1, ...ticks.map((t) => Number(t.volume || 0)));
    const volTop = h - 22;
    ticks.forEach((t, i) => {
      const vh = (Number(t.volume || 0) / maxVol) * 18;
      const up = i === 0 ? t.price >= pre : t.price >= ticks[i - 1].price;
      ctx.fillStyle = up ? "rgba(239,68,68,0.55)" : "rgba(16,185,129,0.55)";
      ctx.fillRect(xOf(i), h - 4 - vh, Math.max(1, plotW / ticks.length), vh);
    });

    // Avg VWAP line
    ctx.strokeStyle = "rgba(245,158,11,0.85)";
    ctx.lineWidth = 1.1;
    ctx.beginPath();
    ticks.forEach((t, i) => {
      const x = xOf(i), y = yOf(Number(t.avg_price || t.price));
      if (i === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    });
    ctx.stroke();

    // Price line
    const last = ticks[ticks.length - 1];
    const isUp = Number(last.price) >= pre;
    ctx.strokeStyle = isUp ? "#f87171" : "#34d399";
    ctx.lineWidth = 1.6;
    ctx.beginPath();
    ticks.forEach((t, i) => {
      const x = xOf(i), y = yOf(Number(t.price));
      if (i === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    });
    ctx.stroke();

    // High/Low pct labels
    ctx.fillStyle = "#f87171";
    ctx.font = "10px monospace";
    ctx.fillText(`+${(maxDev * 115).toFixed(1)}%`, padL + 2, padT + 9);
    ctx.fillStyle = "#34d399";
    ctx.fillText(`-${(maxDev * 115).toFixed(1)}%`, padL + 2, volTop - 4);

    const pct = Number(last.pct_chg || 0);
    return `${intra.date || "今日"} ${last.time || ""} · 现价 ${Number(last.price).toFixed(2)} (${pct >= 0 ? "+" : ""}${pct.toFixed(2)}%) · 均价 ${Number(last.avg_price || last.price).toFixed(2)}`;
  }

  function drawKline5Mini(cv, data) {
    const { ctx, w, h } = setupCanvas(cv);
    const bars = (data.kline5 || []).slice(-5);
    if (!bars.length) {
      ctx.fillStyle = "#94a3b8";
      ctx.font = "12px sans-serif";
      ctx.fillText("暂无近5日K线数据", 84, 68);
      return "暂无近5日K线";
    }
    const hi = Math.max(...bars.map((b) => Number(b.high || b.close)));
    const lo = Math.min(...bars.map((b) => Number(b.low || b.close)));
    const span = Math.max(0.01, hi - lo);
    const padL = 12, padR = 12, padT = 18, padB = 22;
    const plotW = w - padL - padR;
    const plotH = h - padT - padB;
    const slotW = plotW / bars.length;
    const bodyW = Math.min(24, Math.max(10, slotW * 0.48));
    const yOf = (p) => padT + ((hi - p) / span) * plotH;

    bars.forEach((b, i) => {
      const cx = padL + slotW * (i + 0.5);
      const o = Number(b.open), c = Number(b.close), bh = Number(b.high), bl = Number(b.low);
      const up = c >= o;
      const col = up ? "#ef4444" : "#10b981";
      ctx.strokeStyle = col;
      ctx.fillStyle = col;
      ctx.lineWidth = 1.4;
      ctx.beginPath();
      ctx.moveTo(cx, yOf(bh));
      ctx.lineTo(cx, yOf(bl));
      ctx.stroke();

      const yTop = yOf(Math.max(o, c));
      const yBot = yOf(Math.min(o, c));
      ctx.fillRect(cx - bodyW / 2, yTop, bodyW, Math.max(2, yBot - yTop));

      const pct = Number(b.pct_chg || 0);
      ctx.font = "10px monospace";
      ctx.textAlign = "center";
      ctx.fillText(`${pct >= 0 ? "+" : ""}${pct.toFixed(1)}%`, cx, Math.max(11, yOf(bh) - 3));
      ctx.fillStyle = "#94a3b8";
      ctx.fillText(String(b.date || "").slice(5), cx, h - 5);
    });
    ctx.textAlign = "left";

    const first = bars[0], last = bars[bars.length - 1];
    const chg5 = first.open > 0 ? ((last.close - first.open) / first.open) * 100 : 0;
    return `近${bars.length}日区间 ${first.date.slice(5)}~${last.date.slice(5)} · 区间收 ${last.close.toFixed(2)} (${chg5 >= 0 ? "+" : ""}${chg5.toFixed(2)}%)`;
  }

  function drawTurnover5Mini(cv, data) {
    const { ctx, w, h } = setupCanvas(cv);
    const bars = (data.kline5 || []).slice(-5);
    if (!bars.length) {
      ctx.fillStyle = "#94a3b8";
      ctx.font = "12px sans-serif";
      ctx.fillText("暂无近5日换手率数据", 76, 68);
      return "暂无近5日换手";
    }
    const trs = bars.map((b) => Math.max(0, Number(b.turnover_rate || 0)));
    const maxTr = Math.max(1, ...trs) * 1.2;
    const avgTr = trs.reduce((a, b) => a + b, 0) / trs.length;
    const padL = 12, padR = 12, padT = 18, padB = 22;
    const plotW = w - padL - padR;
    const plotH = h - padT - padB;
    const slotW = plotW / bars.length;
    const barW = Math.min(28, Math.max(12, slotW * 0.52));
    const yOf = (v) => padT + ((maxTr - v) / maxTr) * plotH;

    // 5-day average dashed line
    const yAvg = yOf(avgTr);
    ctx.strokeStyle = "rgba(245,158,11,0.75)";
    ctx.setLineDash([4, 3]);
    ctx.beginPath();
    ctx.moveTo(padL, yAvg);
    ctx.lineTo(w - padR, yAvg);
    ctx.stroke();
    ctx.setLineDash([]);

    bars.forEach((b, i) => {
      const cx = padL + slotW * (i + 0.5);
      const tr = trs[i];
      const up = Number(b.pct_chg || 0) >= 0;
      const yTop = yOf(tr);
      const bh = Math.max(2, padT + plotH - yTop);
      ctx.fillStyle = up ? "rgba(239,68,68,0.82)" : "rgba(16,185,129,0.82)";
      ctx.fillRect(cx - barW / 2, yTop, barW, bh);

      ctx.font = "10px monospace";
      ctx.textAlign = "center";
      ctx.fillStyle = up ? "#fca5a5" : "#6ee7b7";
      ctx.fillText(`${tr.toFixed(1)}%`, cx, Math.max(11, yTop - 3));
      ctx.fillStyle = "#94a3b8";
      ctx.fillText(String(b.date || "").slice(5), cx, h - 5);
    });
    ctx.textAlign = "left";
    return `5日均换手 ${avgTr.toFixed(2)}% · 最新 ${trs[trs.length - 1].toFixed(2)}%（红柱=当日收涨 / 绿柱=收跌）`;
  }

  function getMiniCacheTtlMs() {
    if (typeof isActiveTradingSessionCst === "function" && isActiveTradingSessionCst()) {
      return 30 * 1000;
    }
    return CACHE_TTL_MS;
  }

  async function fetchMini(sym) {
    const hit = miniCache.get(sym);
    if (hit && Date.now() - hit.ts < getMiniCacheTtlMs()) return hit.data;
    const res = await fetch(`/api/stock/${encodeURIComponent(sym)}/mini`);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    miniCache.set(sym, { ts: Date.now(), data });
    return data;
  }

  const KIND_TITLES = {
    intraday: "今日实时分时",
    kline5: "近 5 日 K 线",
    turnover5: "近 5 日换手率",
  };

  function scheduleHide() {
    if (hideTimer) clearTimeout(hideTimer);
    hideTimer = setTimeout(() => {
      const el = document.getElementById("mzx-hover-preview");
      if (el) el.classList.add("hidden");
      activeKey = "";
    }, 140);
  }

  async function showForTarget(target) {
    const sym = String(target.dataset.hoverSym || "").trim();
    const kind = String(target.dataset.hoverKind || "intraday").trim();
    const name = String(target.dataset.hoverName || sym);
    if (!/^\d{6}$/.test(sym)) return;

    const key = `${sym}|${kind}`;
    activeKey = key;
    const pop = ensurePopover();
    if (hideTimer) clearTimeout(hideTimer);
    positionPopover(pop, target.getBoundingClientRect());
    pop.classList.remove("hidden");

    const titleEl = document.getElementById("mzx-hp-title");
    const metaEl = document.getElementById("mzx-hp-meta");
    const footEl = document.getElementById("mzx-hp-foot");
    const cv = document.getElementById("mzx-hp-canvas");
    if (titleEl) titleEl.textContent = `${name} (${sym})`;
    if (metaEl) metaEl.textContent = KIND_TITLES[kind] || kind;
    if (footEl) footEl.textContent = "加载行情微图中...";

    try {
      const data = await fetchMini(sym);
      if (activeKey !== key) return;
      if (titleEl && data.name) titleEl.textContent = `${data.name} (${sym})`;
      let foot = "";
      if (kind === "kline5") foot = drawKline5Mini(cv, data);
      else if (kind === "turnover5") foot = drawTurnover5Mini(cv, data);
      else foot = drawIntradayMini(cv, data);
      if (footEl) footEl.textContent = foot;
    } catch (err) {
      if (footEl) footEl.textContent = `加载失败：${err.message}`;
    }
  }

  document.addEventListener("mouseover", (e) => {
    const cell = e.target?.closest?.("[data-hover-sym][data-hover-kind]");
    if (!cell) return;
    if (hideTimer) clearTimeout(hideTimer);
    if (hoverTimer) clearTimeout(hoverTimer);
    hoverTimer = setTimeout(() => showForTarget(cell), 170);
  });

  document.addEventListener("mouseout", (e) => {
    const cell = e.target?.closest?.("[data-hover-sym][data-hover-kind]");
    if (!cell) return;
    if (hoverTimer) clearTimeout(hoverTimer);
    const rel = e.relatedTarget;
    if (rel && (cell.contains(rel) || rel.closest?.("#mzx-hover-preview"))) return;
    scheduleHide();
  });
})();
