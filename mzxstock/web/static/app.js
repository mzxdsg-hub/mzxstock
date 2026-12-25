/* mzxstock Frontend Controller + High-DPI Financial Canvas Renderer */

const DEFAULT_PARAMS = {
  hot_rank_top_n: 30,
  origin_lookback_days: 30,
  vol_ma_window: 5,
  min_origin_vol_ratio: 1.5,
  max_origin_vol_ratio: 3.0,
  cycle_days: 5,
  max_cycles: 2,
  min_consecutive_limit_ups: 2,
  strong_consecutive_limit_ups: 3,
  buy_window_start: 4,
  buy_window_end: 7,
  min_amplitude_pct: 4.0,
  require_below_zero_close: false,
  max_buy_day_pct_chg: 3.0,
  require_intraday_below_zero: false,
  buy_signal_valid_days: 1,
  exclude_pure_one_word_boards: true,
};

const KLINE_MAX_VISIBLE = 65;

const state = {
  source: "live",
  statusFilter: "ALL",
  scanItems: [],
  bPointArchive: [],
  bPointArchiveSummary: null,
  selectedSymbol: null,
  detailPayload: null,
  hoverIdx: -1,
  clickedBarDate: null,
  histIntraday: null,
  lastBacktest: null,
};

const $ = (id) => document.getElementById(id);

function escHtml(val) {
  return String(val ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

const PARAM_SPECS = {
  hot_rank_top_n: { min: 5, max: 100, isInt: true },
  origin_lookback_days: { min: 10, max: 60, isInt: true },
  min_origin_vol_ratio: { min: 1.0, max: 5.0, isInt: false, decimals: 1 },
  max_origin_vol_ratio: { min: 1.5, max: 8.0, isInt: false, decimals: 1 },
  cycle_days: { min: 3, max: 10, isInt: true },
  max_cycles: { min: 1, max: 4, isInt: true },
  min_consecutive_limit_ups: { min: 2, max: 5, isInt: true },
  buy_window_start: { min: 2, max: 8, isInt: true },
  buy_window_end: { min: 4, max: 12, isInt: true },
  min_amplitude_pct: { min: 1.0, max: 20.0, isInt: false, decimals: 1 },
  buy_signal_valid_days: { min: 1, max: 15, isInt: true },
};

function clampParam(key, rawVal) {
  const spec = PARAM_SPECS[key];
  let v = Number(rawVal);
  if (!Number.isFinite(v)) v = DEFAULT_PARAMS[key];
  v = Math.max(spec.min, Math.min(spec.max, v));
  return spec.isInt ? Math.round(v) : Number(v.toFixed(spec.decimals ?? 1));
}

function getCustomKeywords() {
  const raw = ($("p-custom_keywords")?.value || "").trim();
  if (!raw) return [];
  return raw
    .split(/[,，、\s]+/)
    .map((s) => s.trim())
    .filter(Boolean);
}

function readStrategyParams() {
  const bStart = clampParam("buy_window_start", $("num-buy_window_start")?.value ?? $("p-buy_window_start").value);
  const bEnd = Math.max(
    bStart + 1,
    clampParam("buy_window_end", $("num-buy_window_end")?.value ?? $("p-buy_window_end").value)
  );
  const minVol = clampParam("min_origin_vol_ratio", $("num-min_origin_vol_ratio")?.value ?? $("p-min_origin_vol_ratio").value);
  const maxVol = Math.max(
    Number((minVol + 0.3).toFixed(1)),
    clampParam("max_origin_vol_ratio", $("num-max_origin_vol_ratio")?.value ?? $("p-max_origin_vol_ratio").value)
  );
  return {
    ...DEFAULT_PARAMS,
    hot_rank_top_n: clampParam("hot_rank_top_n", $("num-hot_rank_top_n")?.value ?? $("p-hot_rank_top_n").value),
    origin_lookback_days: clampParam("origin_lookback_days", $("num-origin_lookback_days")?.value ?? $("p-origin_lookback_days").value),
    min_origin_vol_ratio: minVol,
    max_origin_vol_ratio: maxVol,
    cycle_days: clampParam("cycle_days", $("num-cycle_days")?.value ?? $("p-cycle_days").value),
    max_cycles: clampParam("max_cycles", $("num-max_cycles")?.value ?? $("p-max_cycles").value),
    min_consecutive_limit_ups: clampParam("min_consecutive_limit_ups", $("num-min_consecutive_limit_ups")?.value ?? $("p-min_consecutive_limit_ups").value),
    buy_window_start: bStart,
    buy_window_end: bEnd,
    min_amplitude_pct: clampParam("min_amplitude_pct", $("num-min_amplitude_pct")?.value ?? $("p-min_amplitude_pct").value),
    buy_signal_valid_days: clampParam("buy_signal_valid_days", $("num-buy_signal_valid_days")?.value ?? $("p-buy_signal_valid_days")?.value ?? 1),
    require_intraday_below_zero: Boolean($("p-require_intraday_below_zero")?.checked),
    require_below_zero_close: $("p-require_below_zero_close").checked,
    exclude_pure_one_word_boards: $("p-exclude_pure_one_word_boards").checked,
  };
}

function readBacktestParams() {
  return {
    hold_days: Number($("bt-hold_days").value) || 4,
    take_profit_pct: Number($("bt-take_profit_pct").value) || 20,
    stop_loss_pct: Number($("bt-stop_loss_pct").value) || 8,
    position_fraction: $("bt-position_fraction").value,
    entry_price_mode: $("bt-entry_price_mode").value,
    exit_on_limit_up_break: $("bt-exit_on_limit_up_break").checked,
  };
}

function syncParamLabels(fromSlider = true) {
  for (const key of Object.keys(PARAM_SPECS)) {
    const slider = $(`p-${key}`);
    const numEl = $(`num-${key}`);
    if (!slider || !numEl) continue;
    const val = clampParam(key, fromSlider ? slider.value : numEl.value);
    slider.value = val;
    numEl.value = PARAM_SPECS[key].isInt ? String(val) : val.toFixed(PARAM_SPECS[key].decimals ?? 1);
  }
}

function showNotice(msg) {
  const el = $("notice-banner");
  if (!msg) {
    el.classList.add("hidden");
    el.textContent = "";
    return;
  }
  el.textContent = msg;
  el.classList.remove("hidden");
}

function badgeForStatus(status, label) {
  const clsMap = {
    BUY_SIGNAL: "badge-buy",
    STRONG_CANDIDATE: "badge-strong",
    CANDIDATE: "badge-cand",
    EXPIRED_BUY: "badge-expired",
    FILTERED: "badge-filtered",
    WATCH: "badge-watch",
  };
  return `<span class="badge ${clsMap[status] || "badge-watch"}">${escHtml(label)}</span>`;
}

function fmtPct(v) {
  if (v === null || v === undefined || Number.isNaN(v)) return "--";
  const sign = v > 0 ? "+" : "";
  const cls = v > 0 ? "text-up" : v < 0 ? "text-down" : "";
  return `<span class="${cls}">${sign}${Number(v).toFixed(2)}%</span>`;
}

const SCAN_THEAD_DEFAULT = `
  <tr>
    <th>人气</th>
    <th>标的</th>
    <th>状态</th>
    <th>连板</th>
    <th>B点日</th>
    <th>评分</th>
    <th>仓位</th>
    <th>最新涨跌</th>
  </tr>
`;

const SCAN_THEAD_ARCHIVE = `
  <tr>
    <th>B点日期</th>
    <th>标的</th>
    <th>连板 / B点日</th>
    <th>B点收盘 / 涨跌</th>
    <th>B点振幅</th>
    <th>评分</th>
    <th>T+1 / T+3</th>
    <th>5日最高冲高</th>
  </tr>
`;

function updateArchivePillCount(count) {
  const pill = $("pill-b-archive");
  if (!pill) return;
  pill.textContent = count > 0 ? `历史B点库(${count})` : "历史B点库";
}

async function loadBPointArchive() {
  const tbody = $("scan-tbody");
  if (state.statusFilter === "B_ARCHIVE" && tbody) {
    tbody.innerHTML = `<tr><td colspan="8" class="empty-cell">正在读取永久留存的历史B点库...</td></tr>`;
  }
  try {
    const res = await fetch(`/api/b-points/history?source=${encodeURIComponent(state.source)}&limit=200`);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    state.bPointArchive = data.items || [];
    state.bPointArchiveSummary = data.summary || null;
    updateArchivePillCount(data.summary?.total ?? state.bPointArchive.length);
    if (state.statusFilter === "B_ARCHIVE") {
      renderScanTable();
    }
  } catch (err) {
    if (state.statusFilter === "B_ARCHIVE" && tbody) {
      tbody.innerHTML = `<tr><td colspan="8" class="empty-cell">读取历史B点库失败：${escHtml(err.message)}</td></tr>`;
    }
  }
}

let scanInFlight = false;
let liveTickInFlight = false;
let lastLiveTickMs = 0;
let lastIntradayRefreshMs = 0;

async function runScan(forceLive = false) {
  scanInFlight = true;
  $("scan-tbody").innerHTML = `<tr><td colspan="8" class="empty-cell">正在扫描人气标的...</td></tr>`;
  try {
    const res = await fetch("/api/scan", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        source: state.source,
        strategy: readStrategyParams(),
        force_live: Boolean(forceLive),
      }),
    });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    showNotice(data.notice);
    state.scanItems = data.items || [];
    lastLiveTickMs = Date.now();
    $("kpi-buy").textContent = data.counts?.BUY_SIGNAL ?? 0;
    $("kpi-strong").textContent = data.counts?.STRONG_CANDIDATE ?? 0;
    $("kpi-cand").textContent = data.counts?.CANDIDATE ?? 0;
    $("kpi-filtered").textContent = data.counts?.FILTERED ?? 0;
    if ($("scan-source-tag") && data.hot_source) {
      $("scan-source-tag").textContent = data.hot_source;
    }
    if (typeof data.b_point_archive_count === "number") {
      updateArchivePillCount(data.b_point_archive_count);
    }

    if (state.statusFilter === "B_ARCHIVE") {
      await loadBPointArchive();
    } else {
      renderScanTable();
    }

    // Auto-select previously selected or first item
    const target =
      state.scanItems.find((x) => x.symbol === state.selectedSymbol) || state.scanItems[0];
    if (target) {
      await loadStockDetail(target.symbol, target.name, target.sector, target.hot_rank);
    }
  } catch (err) {
    showNotice(`扫描失败：${err.message}`);
    $("scan-tbody").innerHTML = `<tr><td colspan="8" class="empty-cell">扫描出错，请重试</td></tr>`;
  } finally {
    scanInFlight = false;
  }
}

function renderScanTable() {
  const thead = $("scan-thead");
  const tbody = $("scan-tbody");
  if (!tbody) return;

  if (state.statusFilter === "B_ARCHIVE") {
    if (thead) thead.innerHTML = SCAN_THEAD_ARCHIVE;
    const list = state.bPointArchive || [];
    if (!list.length) {
      tbody.innerHTML = `<tr><td colspan="8" class="empty-cell">历史B点库暂无记录（每次扫描与查看个股时会自动永久沉淀所有历史B点）</td></tr>`;
      return;
    }
    tbody.innerHTML = list
      .map((bp) => {
        const selected =
          bp.symbol === state.selectedSymbol && state.clickedBarDate === bp.buy_date ? "selected" : "";
        const t13 = `${bp.ret_t1 !== null && bp.ret_t1 !== undefined ? fmtPct(bp.ret_t1) : '<span class="muted">--</span>'} / ${bp.ret_t3 !== null && bp.ret_t3 !== undefined ? fmtPct(bp.ret_t3) : '<span class="muted">--</span>'}`;
        const max5 =
          bp.max_gain_t5 !== null && bp.max_gain_t5 !== undefined
            ? fmtPct(bp.max_gain_t5)
            : '<span class="muted">待走完</span>';
        return `
          <tr class="${selected}" data-arch-sym="${escHtml(bp.symbol)}" data-arch-name="${escHtml(bp.name)}" data-arch-sector="${escHtml(bp.sector || "")}" data-arch-bdate="${escHtml(bp.buy_date)}">
            <td class="mono text-amber">${escHtml(bp.buy_date)}</td>
            <td>
              <div class="stock-cell">
                <span class="stock-name">${escHtml(bp.name)}${bp.is_ditian_like ? '<span class="kw-hit-tag">准地天</span>' : ""}</span>
                <span class="stock-code">${escHtml(bp.symbol)} · 起点 ${escHtml(bp.origin_date || "--")}</span>
              </div>
            </td>
            <td>${bp.consecutive_limit_ups || "-"}板 · <span class="text-amber">第${bp.buy_day_num || "-"}日</span></td>
            <td class="mono">${Number(bp.buy_close || 0).toFixed(2)} (${fmtPct(bp.buy_pct_chg)})</td>
            <td class="mono">${Number(bp.buy_amplitude_pct || 0).toFixed(2)}%</td>
            <td class="mono">${Number(bp.score || 0).toFixed(1)}</td>
            <td class="mono">${t13}</td>
            <td class="mono">${max5}</td>
          </tr>
        `;
      })
      .join("");

    tbody.querySelectorAll("tr[data-arch-sym]").forEach((tr) => {
      tr.addEventListener("click", async () => {
        const { archSym, archName, archSector, archBdate } = tr.dataset;
        await loadStockDetail(archSym, archName, archSector, null);
        if (archBdate) {
          loadHistoricalIntraday(archSym, archBdate);
        }
      });
    });
    return;
  }

  if (thead) thead.innerHTML = SCAN_THEAD_DEFAULT;

  const filtered = state.scanItems.filter((item) => {
    if (state.statusFilter === "ALL") return true;
    if (state.statusFilter === "CANDIDATE_ALL") {
      return item.status === "STRONG_CANDIDATE" || item.status === "CANDIDATE";
    }
    if (state.statusFilter === "EXPIRED_BUY") {
      return item.status === "EXPIRED_BUY" || (item.all_b_points && item.all_b_points.length > 0 && item.status !== "BUY_SIGNAL");
    }
    return item.status === state.statusFilter;
  });

  if (!filtered.length) {
    tbody.innerHTML = `<tr><td colspan="8" class="empty-cell">当前筛选条件下无匹配标的</td></tr>`;
    return;
  }

  const customKws = getCustomKeywords();
  tbody.innerHTML = filtered
    .map((item) => {
      const sig = item.signal;
      const bpCount = item.all_b_points?.length || 0;
      const bpCountTag =
        bpCount >= 2
          ? `<span class="b-count-tag" title="该股历史K线中累计留存 ${bpCount} 次B点">累计${bpCount}次B点</span>`
          : bpCount === 1 && item.status !== "BUY_SIGNAL" && item.status !== "EXPIRED_BUY"
          ? `<span class="b-count-tag" title="该股此前曾出现过历史B点 (${escHtml(item.all_b_points[0].buy_date)})">曾出B点</span>`
          : "";
      const consec = sig && sig.consecutive_limit_ups ? `${sig.consecutive_limit_ups}板` : "-";
      const bday = sig && sig.buy_day_num ? `第${sig.buy_day_num}日` : "-";
      const score = sig && sig.score ? sig.score.toFixed(1) : "-";
      const pos = sig ? escHtml(sig.suggested_position) : "-";
      const selected = item.symbol === state.selectedSymbol ? "selected" : "";
      const hay = `${item.name} ${item.sector || ""} ${item.ths_reason || ""} ${(item.ths_concepts || []).join(" ")}`;
      const hitKw = customKws.find((kw) => hay.includes(kw));
      const hitTag = hitKw ? `<span class="kw-hit-tag">${escHtml(hitKw)}</span>` : "";
      const reasonLine = item.ths_reason
        ? `<span class="ths-reason-mini" title="${escHtml(item.ths_reason)}">${escHtml(item.ths_reason)}</span>`
        : "";
      const rankCell = item.hot_rank
        ? `<span class="muted">#${escHtml(item.hot_rank)}</span>`
        : `<span class="badge badge-watch" style="font-size:10px;padding:1px 5px;" title="来自全市场近10日连板龙池（未进散户热榜Top N）">连板池</span>`;
      return `
        <tr class="${selected}" data-symbol="${escHtml(item.symbol)}" data-name="${escHtml(item.name)}" data-sector="${escHtml(item.sector || "")}" data-rank="${escHtml(item.hot_rank || "")}">
          <td>${rankCell}</td>
          <td>
            <div class="stock-cell">
              <span class="stock-name">${escHtml(item.name)}${hitTag}${bpCountTag}</span>
              <span class="stock-code">${escHtml(item.symbol)} · ${escHtml(item.sector || "A股")}</span>
              ${reasonLine}
            </div>
          </td>
          <td>${badgeForStatus(item.status, item.status_label)}</td>
          <td>${consec}</td>
          <td class="${sig && sig.buy_day_num ? "text-amber" : "muted"}">${bday}</td>
          <td>${score}</td>
          <td>${pos}</td>
          <td class="hover-cell" data-hover-sym="${escHtml(item.symbol)}" data-hover-name="${escHtml(item.name)}" data-hover-kind="intraday">${fmtPct(item.latest_pct_chg)}</td>
        </tr>
      `;
    })
    .join("");

  tbody.querySelectorAll("tr[data-symbol]").forEach((tr) => {
    tr.addEventListener("click", () => {
      const { symbol, name, sector, rank } = tr.dataset;
      loadStockDetail(symbol, name, sector, rank ? Number(rank) : null);
    });
  });
}

function renderProfileStrip(profile, stockName = "") {
  const el = $("stock-profile-strip");
  if (!el) return;
  if (
    !profile ||
    (!profile.industry &&
      !profile.concepts?.length &&
      !profile.float_mcap &&
      !profile.region &&
      !profile.ths_reason &&
      !profile.ths_rank)
  ) {
    el.classList.add("hidden");
    el.innerHTML = "";
    return;
  }

  const kws = getCustomKeywords();
  const concepts = profile.concepts || [];
  const nameHit = kws.filter((kw) => stockName.includes(kw));
  const chips = [
    ...nameHit.map((kw) => `<span class="concept-chip hit">字辈/命中:${escHtml(kw)}</span>`),
    ...concepts.map((c) => {
      const isHit = kws.some((kw) => c.includes(kw));
      return `<span class="concept-chip ${isHit ? "hit" : ""}">${escHtml(c)}</span>`;
    }),
  ].join("");

  const floatStr = profile.float_mcap > 0 ? `${profile.float_mcap.toFixed(1)}亿` : "--";
  const trStr = profile.turnover_rate > 0 ? `${profile.turnover_rate.toFixed(2)}%` : "--";
  const thsRankKv = profile.ths_rank
    ? `<span class="profile-kv">【同花顺热榜】<strong class="text-amber">#${escHtml(profile.ths_rank)}${profile.ths_popularity_tag ? ` · ${escHtml(profile.ths_popularity_tag)}` : ""}</strong></span>`
    : "";
  const thsReasonRow = profile.ths_reason
    ? `<div class="profile-reason-row" title="${escHtml(profile.ths_analyse || profile.ths_reason)}">
         <span class="profile-label">【大涨/上榜原因】</span>
         <span class="profile-reason-text">${escHtml(profile.ths_reason)}</span>
       </div>`
    : "";

  el.innerHTML = `
    <div class="profile-concepts-row">
      <span class="profile-label">【概念题材】</span>
      ${chips || '<span class="muted">暂无概念标签</span>'}
    </div>
    ${thsReasonRow}
    <div class="profile-meta-row">
      ${thsRankKv}
      <span class="profile-kv">【一级行业】<strong>${escHtml(profile.industry || "--")}</strong></span>
      <span class="profile-kv">【细分行业】<strong>${escHtml(profile.sub_industry || "--")}</strong></span>
      <span class="profile-kv">【流通市值】<strong>${floatStr}</strong></span>
      <span class="profile-kv">【实时换手】<strong>${trStr}</strong></span>
      <span class="profile-kv">【地域】<strong>${escHtml(profile.region || "--")}</strong></span>
    </div>
  `;
  el.classList.remove("hidden");
}

function formatHudBar(b) {
  const pctCls = b.pct_chg >= 0 ? "text-up" : "text-down";
  const trHtml = b.turnover_rate > 0 ? `<span>换手 ${b.turnover_rate.toFixed(2)}%</span>` : "";
  return `
    <span><strong>${escHtml(b.date)}</strong></span>
    <span>开 ${b.open.toFixed(2)}</span>
    <span>高 ${b.high.toFixed(2)}</span>
    <span>低 ${b.low.toFixed(2)}</span>
    <span>收 ${b.close.toFixed(2)}</span>
    <span class="${pctCls}">${b.pct_chg >= 0 ? "+" : ""}${b.pct_chg.toFixed(2)}%</span>
    <span>振幅 ${b.amplitude_pct.toFixed(2)}%</span>
    ${trHtml}
    <span>量比 ${b.vol_ratio.toFixed(2)}x</span>
    ${b.is_limit_up ? '<span class="text-amber">涨停</span>' : ""}
  `;
}

function renderSingleAnomalyStrip(anom) {
  const el = $("stock-anomaly-strip");
  if (!el) return;
  if (!anom) {
    el.classList.add("hidden");
    el.innerHTML = "";
    return;
  }
  const tierCard = (title, tier) => {
    const cls = tier?.triggered ? "triggered" : tier?.near ? "near" : "";
    const statusBadge = tier?.triggered
      ? '<span class="badge badge-strong">已触发</span>'
      : tier?.near
      ? '<span class="badge badge-buy">临近异动</span>'
      : '<span class="badge badge-watch">正常</span>';
    const gapText =
      tier?.triggered
        ? "已达异动线"
        : tier?.gap_pct !== null && tier?.gap_pct !== undefined
        ? `距触发差 ${Number(tier.gap_pct).toFixed(1)}%`
        : "--";
    return `
      <div class="anom-tier-card ${cls}">
        <div class="anom-tier-head"><span>${escHtml(title)}</span>${statusBadge}</div>
        <div class="anom-tier-metric">${escHtml(tier?.metric_text || "--")}</div>
        <div class="anom-tier-gap">${escHtml(gapText)}</div>
      </div>
    `;
  };
  el.innerHTML =
    tierCard(`1. 龙虎榜异动 (${anom.board_type || "主板"})`, anom.lhb) +
    tierCard("2. 3日监管异动 (公告)", anom.regulatory) +
    tierCard("3. 严重异动 (停牌风险)", anom.severe);
  el.classList.remove("hidden");
}

const detailCache = new Map();
let detailRequestSeq = 0;

function getNowCstParts() {
  const d = new Date(Date.now() + 8 * 3600 * 1000);
  const hhmm = d.getUTCHours() * 100 + d.getUTCMinutes();
  const ymd = `${d.getUTCFullYear()}-${String(d.getUTCMonth() + 1).padStart(2, "0")}-${String(d.getUTCDate()).padStart(2, "0")}`;
  return {
    ymd,
    weekday: d.getUTCDay(), // 0=Sun..6=Sat
    hour: d.getUTCHours(),
    minute: d.getUTCMinutes(),
    second: d.getUTCSeconds(),
    hhmm,
  };
}

function isActiveTradingSessionCst() {
  const p = getNowCstParts();
  if (p.weekday < 1 || p.weekday > 5) return false;
  return (p.hhmm >= 915 && p.hhmm <= 1133) || (p.hhmm >= 1258 && p.hhmm <= 1506);
}

function getClientCacheSlot() {
  const p = getNowCstParts();
  if (isActiveTradingSessionCst()) {
    // 15-second client cache slot during live trading so switching stocks never shows 10-min stale %
    const secSlot = Math.floor((p.hour * 3600 + p.minute * 60 + p.second) / 15);
    return `${p.ymd}_live_${secSlot}`;
  }
  // Outside active trading (lunch break / post-close / weekend): 10-min slot for 0ms instant open
  const slot = Math.floor((p.hour * 60 + p.minute) / 10);
  return `${p.ymd}_${slot}`;
}

function renderStockBPointHistory(payload) {
  const box = $("stock-bpoint-history");
  if (!box) return;
  const list = payload?.b_point_history || payload?.analysis?.all_b_points || [];
  if (!list.length) {
    box.classList.add("hidden");
    box.innerHTML = "";
    return;
  }

  const primaryDate = payload?.analysis?.signal?.buy_date || "";
  const rowsHtml = list
    .map((bp, idx) => {
      const isPrimary = bp.buy_date === primaryDate;
      const waveLabel = isPrimary ? "当前/最新B点" : `历史B点#${list.length - idx}`;
      const t1 = bp.ret_t1 !== null && bp.ret_t1 !== undefined ? fmtPct(bp.ret_t1) : '<span class="muted">--</span>';
      const t3 = bp.ret_t3 !== null && bp.ret_t3 !== undefined ? fmtPct(bp.ret_t3) : '<span class="muted">--</span>';
      const max5 =
        bp.max_gain_t5 !== null && bp.max_gain_t5 !== undefined
          ? fmtPct(bp.max_gain_t5)
          : '<span class="muted">待走完</span>';
      return `
        <tr>
          <td class="mono"><strong class="${isPrimary ? "text-amber" : ""}">${escHtml(bp.buy_date)}</strong> <span class="muted">(${waveLabel})</span></td>
          <td>起点 ${escHtml(bp.origin_date || "--")} → ${bp.consecutive_limit_ups || "-"}连板 · <strong>第${bp.buy_day_num || "-"}日</strong></td>
          <td class="mono">${Number(bp.buy_close || 0).toFixed(2)} (${fmtPct(bp.buy_pct_chg)} / 振${Number(bp.buy_amplitude_pct || 0).toFixed(1)}%)</td>
          <td class="mono">${Number(bp.score || 0).toFixed(1)}</td>
          <td class="mono">T+1 ${t1} · T+3 ${t3} · 5日高 ${max5}</td>
          <td><button type="button" class="bp-jump-btn" data-bp-date="${escHtml(bp.buy_date)}">定位分时</button></td>
        </tr>
      `;
    })
    .join("");

  box.innerHTML = `
    <div class="bpoint-history-title">
      <span>该股历史 B 点全记录（共永久留存 <strong>${list.length}</strong> 次）</span>
      <span class="muted">点击「定位分时」可自动定位该日K线并加载当日真实分时</span>
    </div>
    <div class="table-wrap compact-table">
      <table class="data-table bp-hist-table">
        <thead>
          <tr>
            <th>B点日期</th>
            <th>波段结构</th>
            <th>B点收盘 / 涨跌 / 振幅</th>
            <th>评分</th>
            <th>B点后实盘表现</th>
            <th>操作</th>
          </tr>
        </thead>
        <tbody>${rowsHtml}</tbody>
      </table>
    </div>
  `;
  box.classList.remove("hidden");

  const sym = payload?.analysis?.symbol;
  box.querySelectorAll("button[data-bp-date]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const dt = btn.dataset.bpDate;
      if (sym && dt) loadHistoricalIntraday(sym, dt);
    });
  });
}

function formatDetailMetaHtml(analysis, bpTotal, { fromClientCache = false, liveTime = "" } = {}) {
  const bpBadge =
    bpTotal >= 2
      ? ` <span class="b-count-tag">累计${bpTotal}次B点</span>`
      : bpTotal === 1 && analysis.status !== "BUY_SIGNAL" && analysis.status !== "EXPIRED_BUY"
      ? ` <span class="b-count-tag">留存1次历史B点</span>`
      : "";
  const liveBadge = liveTime
    ? ` <span class="live-tick-tag" title="参照证券交易软件：历史日K锁定本地，盘中实时快照合成今日日K"><i class="live-tick-dot"></i>实时 ${escHtml(liveTime)}</span>`
    : fromClientCache
    ? ' <span class="badge badge-watch" title="命中浏览器端上缓存，0ms秒开">端上秒开</span>'
    : "";
  return `${escHtml(analysis.sector || "A股")} · 最新 <strong class="mono">${analysis.latest_close.toFixed(2)}</strong> (${fmtPct(analysis.latest_pct_chg)}) · ${badgeForStatus(analysis.status, analysis.status_label)}${bpBadge}${liveBadge}`;
}

function renderStockDetailPayload(payload, fromClientCache = false) {
  state.detailPayload = payload;
  state.hoverIdx = -1;
  state.clickedBarDate = null;
  state.histIntraday = null;
  lastIntradayRefreshMs = Date.now();
  if (payload.notice) showNotice(payload.notice);

  const a = payload.analysis;
  const bpTotal = (payload.b_point_history || a.all_b_points || []).length;
  $("detail-title").textContent = `${a.name} (${a.symbol})`;
  const liveTime = !fromClientCache && payload.market_active && payload.updated_at ? payload.updated_at : "";
  $("detail-meta").innerHTML = formatDetailMetaHtml(a, bpTotal, { fromClientCache, liveTime });

  renderProfileStrip(payload.profile, a.name);
  renderSingleAnomalyStrip(payload.anomaly);

  const lastBar = payload.bars?.[payload.bars.length - 1];
  if (lastBar) {
    $("kline-hud").innerHTML = formatHudBar(lastBar);
  }

  const reasons = a.signal?.reasons?.length
    ? a.signal.reasons
    : [a.summary || "暂未触发龙头首阴形态"];
  $("signal-reasons").innerHTML = reasons.map((r) => `<li>${escHtml(r)}</li>`).join("");
  renderStockBPointHistory(payload);

  renderKlineChart();
  renderIntradayChart();
}

async function loadStockDetail(symbol, name = "", sector = "", hotRank = null, sourceOverride = null) {
  state.selectedSymbol = symbol;
  renderScanTable();

  const src = sourceOverride || state.source;
  const strategy = readStrategyParams();
  const cacheKey = `${src}|${symbol}|${JSON.stringify(strategy)}|${getClientCacheSlot()}`;

  // Instant 0ms render on client-side cache hit (2.1)
  if (detailCache.has(cacheKey)) {
    renderStockDetailPayload(detailCache.get(cacheKey), true);
    return;
  }

  const seq = ++detailRequestSeq;
  $("detail-title").textContent = `${name || symbol} (${symbol}) · 加载中...`;
  try {
    const res = await fetch(`/api/stock/${encodeURIComponent(symbol)}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        source: src,
        strategy,
        name,
        sector,
        hot_rank: hotRank,
      }),
    });
    if (!res.ok) {
      const errData = await res.json().catch(() => ({}));
      throw new Error(errData.detail || `HTTP ${res.status}`);
    }
    const payload = await res.json();
    detailCache.set(cacheKey, payload);
    if (detailCache.size > 120) {
      const firstKey = detailCache.keys().next().value;
      detailCache.delete(firstKey);
    }
    if (seq !== detailRequestSeq) return;
    renderStockDetailPayload(payload, false);
  } catch (err) {
    if (seq !== detailRequestSeq) return;
    showNotice(`加载 ${symbol} 详情失败：${err.message}`);
  }
}

/* ============================================================
   HIGH-DPI K-LINE + VOLUME + PATTERN ANNOTATION CANVAS
   ============================================================ */
function setupCanvas(canvas) {
  const dpr = window.devicePixelRatio || 1;
  const host = canvas.parentElement || canvas;
  const rect = host.getBoundingClientRect();
  const w = Math.max(1, Math.floor(rect.width));
  const h = Math.max(1, Math.floor(rect.height));
  canvas.width = Math.floor(w * dpr);
  canvas.height = Math.floor(h * dpr);
  const ctx = canvas.getContext("2d");
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  return { ctx, w, h };
}

function drawArrow(ctx, fromX, fromY, toX, toY, color, label, labelAbove = true) {
  ctx.save();
  ctx.strokeStyle = color;
  ctx.fillStyle = color;
  ctx.lineWidth = 1.6;
  ctx.beginPath();
  ctx.moveTo(fromX, fromY);
  ctx.lineTo(toX, toY);
  ctx.stroke();

  const angle = Math.atan2(toY - fromY, toX - fromX);
  const head = 7;
  ctx.beginPath();
  ctx.moveTo(toX, toY);
  ctx.lineTo(toX - head * Math.cos(angle - Math.PI / 6), toY - head * Math.sin(angle - Math.PI / 6));
  ctx.lineTo(toX - head * Math.cos(angle + Math.PI / 6), toY - head * Math.sin(angle + Math.PI / 6));
  ctx.closePath();
  ctx.fill();

  if (label) {
    ctx.font = '600 12px "PingFang SC", "Microsoft YaHei", sans-serif';
    ctx.textAlign = "center";
    ctx.fillText(label, fromX, labelAbove ? fromY - 5 : fromY + 13);
  }
  ctx.restore();
}

function getVisibleKlineWindow(allBars) {
  if (!allBars || allBars.length <= KLINE_MAX_VISIBLE) {
    return { offset: 0, bars: allBars || [] };
  }
  let offset = allBars.length - KLINE_MAX_VISIBLE;
  if (state.clickedBarDate) {
    const targetIdx = allBars.findIndex((b) => b.date === state.clickedBarDate);
    if (targetIdx >= 0 && targetIdx < offset) {
      offset = Math.max(0, Math.min(allBars.length - KLINE_MAX_VISIBLE, targetIdx - 12));
    }
  }
  return { offset, bars: allBars.slice(offset, offset + KLINE_MAX_VISIBLE) };
}

function renderKlineChart() {
  const canvas = $("kline-canvas");
  if (!state.detailPayload || !state.detailPayload.bars?.length) return;

  const { ctx, w, h } = setupCanvas(canvas);
  const allBars = state.detailPayload.bars;
  const { offset, bars } = getVisibleKlineWindow(allBars);
  const sig = state.detailPayload.analysis?.signal;
  const allBPoints =
    state.detailPayload.b_point_history || state.detailPayload.analysis?.all_b_points || [];
  const primaryBuyDate = sig?.buy_date || "";

  // Map date -> visible index for accurate historical multi-wave rendering
  const visibleDateMap = new Map();
  bars.forEach((b, i) => visibleDateMap.set(String(b.date).slice(0, 10), i));
  const resolveVisIdx = (rawIdx, dateStr) => {
    if (rawIdx !== null && rawIdx !== undefined) {
      const vi = rawIdx - offset;
      if (vi >= 0 && vi < bars.length) return vi;
    }
    const ds = String(dateStr || "").slice(0, 10);
    return visibleDateMap.has(ds) ? visibleDateMap.get(ds) : -1;
  };

  ctx.clearRect(0, 0, w, h);

  const padL = 52;
  const padR = 14;
  const padT = 30;
  const padB = 22;
  const plotW = w - padL - padR;
  const priceH = (h - padT - padB) * 0.68;
  const volTop = padT + priceH + 16;
  const volH = h - padB - volTop;

  let minP = Infinity;
  let maxP = -Infinity;
  let maxV = 0;
  for (const b of bars) {
    minP = Math.min(minP, b.low);
    maxP = Math.max(maxP, b.high);
    maxV = Math.max(maxV, b.volume);
  }
  const pMargin = (maxP - minP) * 0.12 || 0.2;
  minP -= pMargin;
  maxP += pMargin;
  maxV = maxV * 1.15 || 1;

  const slotW = plotW / Math.max(1, bars.length);
  const xAt = (i) => padL + ((i + 0.5) / bars.length) * plotW;
  const yPrice = (p) => padT + ((maxP - p) / (maxP - minP)) * priceH;
  const yVol = (v) => volTop + volH - (v / maxV) * volH;
  const candleW = Math.max(3, Math.min(13, slotW * 0.65));

  // Horizontal grid lines & price labels
  ctx.strokeStyle = "rgba(148, 163, 184, 0.1)";
  ctx.fillStyle = "#64748b";
  ctx.font = '10px "JetBrains Mono", monospace';
  ctx.textAlign = "right";
  for (let i = 0; i <= 4; i++) {
    const p = minP + ((maxP - minP) * i) / 4;
    const y = yPrice(p);
    ctx.beginPath();
    ctx.moveTo(padL, y);
    ctx.lineTo(w - padR, y);
    ctx.stroke();
    ctx.fillText(p.toFixed(2), padL - 6, y + 3);
  }

  // Divider between price & volume
  ctx.strokeStyle = "rgba(148, 163, 184, 0.16)";
  ctx.beginPath();
  ctx.moveTo(padL, volTop - 6);
  ctx.lineTo(w - padR, volTop - 6);
  ctx.stroke();

  const drawLaunchBox = (lsGlobal, leGlobal, lsDate, leDate, isHistorical) => {
    let ls = lsGlobal !== null && lsGlobal !== undefined ? lsGlobal - offset : -1;
    let le = leGlobal !== null && leGlobal !== undefined ? leGlobal - offset : -1;
    if (lsGlobal === null || lsGlobal === undefined) {
      ls = visibleDateMap.has(lsDate) ? visibleDateMap.get(lsDate) : -1;
    }
    if (leGlobal === null || leGlobal === undefined) {
      le = visibleDateMap.has(leDate) ? visibleDateMap.get(leDate) : -1;
    }
    if ((lsGlobal === null || lsGlobal === undefined) && (ls < 0 || le < 0)) return;
    if (le < 0 || ls >= bars.length) return;

    const cStart = Math.max(0, ls);
    const cEnd = Math.min(bars.length - 1, le);
    if (cStart > cEnd) return;
    let boxHi = -Infinity;
    let boxLo = Infinity;
    for (let i = cStart; i <= cEnd; i++) {
      boxHi = Math.max(boxHi, bars[i].high);
      boxLo = Math.min(boxLo, bars[i].low);
    }
    const bx1 = xAt(cStart) - candleW * 0.85;
    const bx2 = xAt(cEnd) + candleW * 0.85;
    const by1 = Math.max(padT + 2, yPrice(boxHi) - 18);
    const by2 = Math.min(padT + priceH, yPrice(boxLo) + 8);

    ctx.save();
    ctx.fillStyle = isHistorical ? "rgba(168, 85, 247, 0.06)" : "rgba(239, 68, 68, 0.06)";
    ctx.strokeStyle = isHistorical ? "rgba(192, 132, 252, 0.72)" : "rgba(239, 68, 68, 0.85)";
    ctx.lineWidth = 1.3;
    ctx.setLineDash([4, 3]);
    ctx.fillRect(bx1, by1, bx2 - bx1, by2 - by1);
    ctx.strokeRect(bx1, by1, bx2 - bx1, by2 - by1);
    ctx.setLineDash([]);
    ctx.fillStyle = isHistorical ? "#c084fc" : "#f87171";
    ctx.font = '600 11px "PingFang SC", sans-serif';
    ctx.textAlign = "center";
    ctx.fillText(isHistorical ? "史启动" : "启动", (bx1 + bx2) / 2, by1 - 5);
    ctx.restore();

    ctx.save();
    ctx.fillStyle = isHistorical ? "rgba(216, 180, 254, 0.85)" : "#cbd5e1";
    ctx.font = '600 10px "JetBrains Mono", monospace';
    ctx.textAlign = "center";
    for (let i = cStart; i <= cEnd; i++) {
      const dayNum = i - ls + 1;
      ctx.fillText(String(dayNum), xAt(i), yPrice(bars[i].high) - 5);
    }
    ctx.restore();
  };

  // 1) Draw all earlier historical waves' launch boxes behind candles
  for (const bp of allBPoints) {
    if (bp.buy_date === primaryBuyDate) continue;
    drawLaunchBox(
      bp.launch_start_idx,
      bp.launch_end_idx,
      bp.launch_start_date,
      bp.launch_end_date,
      true
    );
  }

  // 2) Draw active / primary wave launch box
  if (sig && sig.launch_start_idx !== null && sig.launch_end_idx !== null) {
    drawLaunchBox(
      sig.launch_start_idx,
      sig.launch_end_idx,
      sig.launch_start_date,
      sig.launch_end_date,
      false
    );
  }

  // Draw MA lines (MA5 amber, MA10 sky, MA20 slate)
  const maSpecs = [
    { key: "ma5", color: "rgba(245, 158, 11, 0.7)" },
    { key: "ma10", color: "rgba(56, 189, 248, 0.65)" },
    { key: "ma20", color: "rgba(148, 163, 184, 0.5)" },
  ];
  for (const ma of maSpecs) {
    ctx.beginPath();
    ctx.strokeStyle = ma.color;
    ctx.lineWidth = 1.1;
    bars.forEach((b, i) => {
      const x = xAt(i);
      const y = yPrice(b[ma.key]);
      if (i === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    });
    ctx.stroke();
  }

  // Draw Candles + Volume Bars
  bars.forEach((b, i) => {
    const x = xAt(i);
    const isUp = b.close >= b.open;
    const bodyColor = b.is_limit_up ? "#fb7185" : isUp ? "#ef4444" : "#10b981";
    const yO = yPrice(b.open);
    const yC = yPrice(b.close);
    const yH = yPrice(b.high);
    const yL = yPrice(b.low);

    // Wick
    ctx.strokeStyle = bodyColor;
    ctx.lineWidth = 1.2;
    ctx.beginPath();
    ctx.moveTo(x, yH);
    ctx.lineTo(x, yL);
    ctx.stroke();

    // Body
    const top = Math.min(yO, yC);
    const bh = Math.max(1.5, Math.abs(yC - yO));
    ctx.fillStyle = bodyColor;
    ctx.fillRect(x - candleW / 2, top, candleW, bh);

    // Subtle gold cap for limit-up boards
    if (b.is_limit_up) {
      ctx.fillStyle = "#f59e0b";
      ctx.fillRect(x - candleW / 2, top - 2, candleW, 2);
    }

    // Volume bar
    const vy = yVol(b.volume);
    ctx.fillStyle = isUp ? "rgba(239, 68, 68, 0.65)" : "rgba(16, 185, 129, 0.65)";
    ctx.fillRect(x - candleW / 2, vy, candleW, volTop + volH - vy);
  });

  // Annotations: ALL earlier historical B-points (起点 + 史B点)
  for (const bp of allBPoints) {
    if (bp.buy_date === primaryBuyDate) continue;
    const oi = resolveVisIdx(bp.origin_idx, bp.origin_date);
    if (oi >= 0) {
      const ox = xAt(oi);
      const oy = yPrice(bars[oi].high);
      drawArrow(ctx, Math.min(w - 30, ox + 20), Math.max(16, oy - 32), ox, oy - 4, "#a78bfa", "史起点");
    }
    const bi = resolveVisIdx(bp.buy_idx, bp.buy_date);
    if (bi >= 0) {
      const bx = xAt(bi);
      const by = yPrice(bars[bi].high);
      drawArrow(
        ctx,
        Math.max(32, bx - 10),
        Math.max(18, by - 36),
        bx,
        by - 4,
        "#c084fc",
        `史B(第${bp.buy_day_num}日)`
      );
    }
  }

  // Annotations: Primary / Current wave 起点 & B点 Arrows
  if (sig && (sig.origin_idx !== null || sig.origin_date)) {
    const oi = resolveVisIdx(sig.origin_idx, sig.origin_date);
    if (oi >= 0 && oi < bars.length) {
      const ox = xAt(oi);
      const oy = yPrice(bars[oi].high);
      const isDirectLaunch =
        (sig.origin_idx !== null && sig.origin_idx === sig.launch_start_idx) ||
        (sig.origin_date && sig.origin_date === sig.launch_start_date);
      const fromX = isDirectLaunch ? Math.max(26, ox - 22) : Math.min(w - 30, ox + 24);
      const fromY = isDirectLaunch ? Math.max(16, oy - 40) : Math.max(16, oy - 36);
      drawArrow(ctx, fromX, fromY, ox, oy - (isDirectLaunch ? 14 : 4), "#38bdf8", "起点");
      // Also highlight volume bar at origin
      const ovy = yVol(bars[oi].volume);
      drawArrow(ctx, ox, Math.min(h - 4, ovy + 22), ox, ovy + 3, "#38bdf8", "", false);
    }
  }

  if (sig && (sig.buy_idx !== null || sig.buy_date)) {
    const bi = resolveVisIdx(sig.buy_idx, sig.buy_date);
    if (bi >= 0 && bi < bars.length) {
      const bx = xAt(bi);
      const by = yPrice(bars[bi].high);
      drawArrow(ctx, Math.max(32, bx - 10), Math.max(18, by - 36), bx, by - 4, "#f59e0b", `B点(第${sig.buy_day_num}日)`);
    }
  }

  // Date labels along X-axis
  ctx.fillStyle = "#64748b";
  ctx.font = '10px "JetBrains Mono", monospace';
  ctx.textAlign = "center";
  const step = Math.max(1, Math.floor(bars.length / 5));
  for (let i = 0; i < bars.length; i += step) {
    ctx.fillText(bars[i].date.slice(5), xAt(i), h - 6);
  }

  // Clicked historical day highlight band
  if (state.clickedBarDate) {
    const ci = bars.findIndex((b) => b.date === state.clickedBarDate);
    if (ci >= 0) {
      const cx = xAt(ci);
      ctx.save();
      ctx.fillStyle = "rgba(245, 158, 11, 0.14)";
      ctx.fillRect(cx - slotW / 2, padT, slotW, h - padT - padB);
      ctx.strokeStyle = "rgba(245, 158, 11, 0.7)";
      ctx.lineWidth = 1;
      ctx.strokeRect(cx - slotW / 2, padT, slotW, h - padT - padB);
      ctx.restore();
    }
  }

  // Hover crosshair
  if (state.hoverIdx >= 0 && state.hoverIdx < bars.length) {
    const hx = xAt(state.hoverIdx);
    ctx.save();
    ctx.strokeStyle = "rgba(226, 232, 240, 0.35)";
    ctx.setLineDash([3, 3]);
    ctx.beginPath();
    ctx.moveTo(hx, padT);
    ctx.lineTo(hx, h - padB);
    ctx.stroke();
    ctx.restore();

    const b = bars[state.hoverIdx];
    $("kline-hud").innerHTML = formatHudBar(b);
  }
}

async function loadHistoricalIntraday(symbol, dateStr) {
  if (!symbol || !dateStr) return;
  state.clickedBarDate = dateStr;
  renderKlineChart();
  $("intraday-title").textContent = `历史分时 (${dateStr}) · 加载中...`;
  $("intraday-sub").textContent = "拉取该日分时K线与换手...";
  try {
    const src = state.source === "sample" ? "sample" : "live";
    const res = await fetch(
      `/api/stock/${encodeURIComponent(symbol)}/intraday-day?date=${encodeURIComponent(dateStr)}&source=${src}`
    );
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    if (state.clickedBarDate !== dateStr) return;
    state.histIntraday = data;
    renderIntradayChart();
  } catch (err) {
    $("intraday-sub").textContent = `历史分时加载失败：${err.message}`;
  }
}

/* ============================================================
   INTRADAY (分时图) CANVAS RENDERER
   ============================================================ */
function renderIntradayChart() {
  const canvas = $("intraday-canvas");
  const isHist = Boolean(state.histIntraday);
  const intra = state.histIntraday || state.detailPayload?.intraday;
  const ticks = intra?.ticks || [];
  const { ctx, w, h } = setupCanvas(canvas);
  ctx.clearRect(0, 0, w, h);

  if (!ticks.length) {
    $("intraday-title").textContent = isHist ? `历史分时 (${intra?.date || ""})` : "分时走势";
    $("intraday-sub").innerHTML = isHist
      ? `暂无该日分时数据 · <a href="#" id="btn-back-today-intra" class="text-amber">返回今日分时</a>`
      : "暂无分时数据（点击日K柱可查历史分时）";
    $("btn-back-today-intra")?.addEventListener("click", (e) => {
      e.preventDefault();
      state.histIntraday = null;
      state.clickedBarDate = null;
      renderKlineChart();
      renderIntradayChart();
    });
    ctx.fillStyle = "#64748b";
    ctx.font = '12px "PingFang SC", sans-serif';
    ctx.textAlign = "center";
    ctx.fillText(isHist ? "该历史交易日暂无分钟分时数据" : "暂无当日分时数据", w / 2, h / 2);
    return;
  }

  const sig = state.detailPayload?.analysis?.signal;
  if (isHist) {
    const trStr = intra.turnover_rate > 0 ? ` · 换手 ${Number(intra.turnover_rate).toFixed(2)}%` : "";
    const granStr = intra.granularity ? `${intra.granularity}分` : "";
    $("intraday-title").textContent = `历史分时 (${intra.date}) ${granStr}`;
    $("intraday-sub").innerHTML = `昨收 ${Number(intra.prev_close || 0).toFixed(2)}${trStr} · <a href="#" id="btn-back-today-intra" class="text-amber">返回今日分时</a>`;
    $("btn-back-today-intra")?.addEventListener("click", (e) => {
      e.preventDefault();
      state.histIntraday = null;
      state.clickedBarDate = null;
      renderKlineChart();
      renderIntradayChart();
    });
  } else {
    $("intraday-title").textContent = sig?.buy_date === intra.date ? `B点分时 (${intra.date})` : `分时走势 (${intra.date})`;
    $("intraday-sub").textContent = `昨收 ${intra.prev_close.toFixed(2)} · 点击左侧任意日K看该日分时`;
  }

  const padL = 44;
  const padR = 10;
  const padT = 14;
  const padB = 22;
  const plotW = w - padL - padR;
  const priceH = (h - padT - padB) * 0.72;
  const volTop = padT + priceH + 12;
  const volH = h - padB - volTop;

  const prev = intra.prev_close || ticks[0].price;
  let maxDev = 0.02 * prev;
  let maxV = 1;
  for (const t of ticks) {
    maxDev = Math.max(maxDev, Math.abs(t.price - prev), Math.abs(t.avg_price - prev));
    maxV = Math.max(maxV, t.volume);
  }
  maxDev *= 1.12;
  const minP = prev - maxDev;
  const maxP = prev + maxDev;

  const xAt = (i) => padL + (i / Math.max(1, ticks.length - 1)) * plotW;
  const yP = (p) => padT + ((maxP - p) / (maxP - minP)) * priceH;
  const yV = (v) => volTop + volH - (v / maxV) * volH;

  // 0% axis dashed line (昨收)
  const yZero = yP(prev);
  ctx.save();
  ctx.strokeStyle = "rgba(226, 232, 240, 0.35)";
  ctx.setLineDash([4, 3]);
  ctx.beginPath();
  ctx.moveTo(padL, yZero);
  ctx.lineTo(w - padR, yZero);
  ctx.stroke();
  ctx.restore();

  // Y labels
  ctx.font = '10px "JetBrains Mono", monospace';
  ctx.textAlign = "right";
  ctx.fillStyle = "#ef4444";
  ctx.fillText(maxP.toFixed(2), padL - 5, padT + 6);
  ctx.fillStyle = "#cbd5e1";
  ctx.fillText("0.0%", padL - 5, yZero + 3);
  ctx.fillStyle = "#10b981";
  ctx.fillText(minP.toFixed(2), padL - 5, padT + priceH);

  // Subtle fill under 0% axis for underwater moves
  ctx.beginPath();
  ticks.forEach((t, i) => {
    const x = xAt(i);
    const y = yP(t.price);
    if (i === 0) ctx.moveTo(x, y);
    else ctx.lineTo(x, y);
  });
  ctx.strokeStyle = "#e6edf3";
  ctx.lineWidth = 1.4;
  ctx.stroke();

  // VWAP yellow/amber line
  ctx.beginPath();
  ticks.forEach((t, i) => {
    const x = xAt(i);
    const y = yP(t.avg_price);
    if (i === 0) ctx.moveTo(x, y);
    else ctx.lineTo(x, y);
  });
  ctx.strokeStyle = "#f59e0b";
  ctx.lineWidth = 1.2;
  ctx.stroke();

  // Volume bars
  const barW = Math.max(1.2, plotW / ticks.length - 0.6);
  ticks.forEach((t, i) => {
    const prevTick = i > 0 ? ticks[i - 1].price : prev;
    ctx.fillStyle = t.price >= prevTick ? "rgba(239, 68, 68, 0.65)" : "rgba(16, 185, 129, 0.65)";
    const vy = yV(t.volume);
    ctx.fillRect(xAt(i) - barW / 2, vy, barW, volTop + volH - vy);
  });

  // Time labels
  ctx.fillStyle = "#64748b";
  ctx.font = '10px "JetBrains Mono", monospace';
  ctx.textAlign = "center";
  ctx.fillText("09:30", padL + 12, h - 6);
  ctx.fillText("11:30", padL + plotW / 2, h - 6);
  ctx.fillText("15:00", w - padR - 14, h - 6);
}

/* ============================================================
   BACKTEST & EQUITY CURVE
   ============================================================ */
async function runBacktest(includeGrid = false) {
  $("bt-trades-tbody").innerHTML = `<tr><td colspan="10" class="empty-cell">正在运行历史回测...</td></tr>`;
  try {
    const res = await fetch("/api/backtest", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        source: state.source,
        strategy: readStrategyParams(),
        backtest: readBacktestParams(),
        include_grid: includeGrid,
      }),
    });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    showNotice(data.notice);
    state.lastBacktest = data.report;
    renderBacktestReport(data.report, data.grid || []);
  } catch (err) {
    showNotice(`回测失败：${err.message}`);
  }
}

function renderBacktestReport(rep, grid) {
  $("bt-win-rate").innerHTML = `<span class="text-amber">${rep.win_rate_pct.toFixed(1)}%</span>`;
  $("bt-pl-ratio").textContent = rep.profit_loss_ratio.toFixed(2);
  $("bt-total-ret").innerHTML = fmtPct(rep.total_return_pct);
  $("bt-max-dd").innerHTML = `<span class="text-down">-${rep.max_drawdown_pct.toFixed(2)}%</span>`;
  $("bt-trades-count").textContent = `${rep.total_trades} (${rep.win_count}胜/${rep.loss_count}负)`;
  $("bt-avg-ret").innerHTML = fmtPct(rep.avg_return_pct);
  $("bt-final-cap").textContent = `期末净值：¥${rep.final_capital.toLocaleString("zh-CN", { minimumFractionDigits: 2 })}`;

  // Buy-day breakdown bars
  const barsEl = $("buy-day-bars");
  if (!rep.by_buy_day?.length) {
    barsEl.innerHTML = `<div class="muted">暂无交易记录</div>`;
  } else {
    barsEl.innerHTML = rep.by_buy_day
      .map(
        (d) => `
      <div class="day-stat-row">
        <div class="day-stat-head">
          <strong>启动第 ${d.buy_day_num} 日 (${d.trades} 笔)</strong>
          <span>胜率 <strong class="text-amber">${d.win_rate_pct.toFixed(1)}%</strong> · 均收益 ${fmtPct(d.avg_return_pct)}</span>
        </div>
        <div class="day-bar-track">
          <div class="day-bar-fill" style="width: ${Math.min(100, d.win_rate_pct)}%"></div>
        </div>
      </div>
    `
      )
      .join("");
  }

  // Trades table
  const tbody = $("bt-trades-tbody");
  if (!rep.trades?.length) {
    tbody.innerHTML = `<tr><td colspan="10" class="empty-cell">当前参数组合未触发历史B点交易</td></tr>`;
  } else {
    tbody.innerHTML = rep.trades
      .map(
        (t) => `
      <tr>
        <td class="muted">${t.buy_date}</td>
        <td><strong>${t.name}</strong> <span class="muted">${t.symbol}</span></td>
        <td>${t.consecutive_limit_ups}板 / <span class="text-amber">第${t.buy_day_num}日</span></td>
        <td>${t.entry_price.toFixed(2)}</td>
        <td class="muted">${t.exit_date}</td>
        <td>${t.exit_price.toFixed(2)}</td>
        <td>${t.hold_days_actual}天</td>
        <td>${(t.position_ratio * 100).toFixed(0)}%</td>
        <td>${fmtPct(t.return_pct)}</td>
        <td class="muted">${t.exit_reason}</td>
      </tr>
    `
      )
      .join("");
  }

  renderEquityCurve(rep.equity_curve || []);

  // Grid table
  const gridPanel = $("grid-panel");
  if (grid.length) {
    gridPanel.classList.remove("hidden");
    $("bt-grid-tbody").innerHTML = grid
      .slice(0, 15)
      .map(
        (g) => `
      <tr data-bstart="${g.buy_window_start}" data-amp="${g.min_amplitude_pct}" data-hold="${g.hold_days}">
        <td>第 ${g.buy_window_start} 日起</td>
        <td>≥ ${g.min_amplitude_pct.toFixed(1)}%</td>
        <td>${g.hold_days} 天</td>
        <td>${g.total_trades}</td>
        <td class="text-amber">${g.win_rate_pct.toFixed(1)}%</td>
        <td>${g.profit_loss_ratio.toFixed(2)}</td>
        <td>${fmtPct(g.avg_return_pct)}</td>
        <td>${fmtPct(g.total_return_pct)}</td>
      </tr>
    `
      )
      .join("");

    $("bt-grid-tbody").querySelectorAll("tr[data-bstart]").forEach((tr) => {
      tr.addEventListener("click", () => {
        $("p-buy_window_start").value = tr.dataset.bstart;
        $("p-min_amplitude_pct").value = tr.dataset.amp;
        $("bt-hold_days").value = tr.dataset.hold;
        syncParamLabels();
        runBacktest(false);
      });
    });
  } else {
    gridPanel.classList.add("hidden");
  }
}

function renderEquityCurve(points) {
  const canvas = $("equity-canvas");
  const { ctx, w, h } = setupCanvas(canvas);
  ctx.clearRect(0, 0, w, h);
  if (points.length < 2) return;

  const padL = 64;
  const padR = 16;
  const padT = 18;
  const padB = 24;
  const plotW = w - padL - padR;
  const plotH = h - padT - padB;

  let minE = Infinity;
  let maxE = -Infinity;
  for (const p of points) {
    minE = Math.min(minE, p.equity);
    maxE = Math.max(maxE, p.equity);
  }
  const margin = (maxE - minE) * 0.15 || 2000;
  minE -= margin;
  maxE += margin;

  const xAt = (i) => padL + (i / (points.length - 1)) * plotW;
  const yAt = (e) => padT + ((maxE - e) / (maxE - minE)) * plotH;

  // Grid lines
  ctx.strokeStyle = "rgba(148, 163, 184, 0.12)";
  ctx.fillStyle = "#64748b";
  ctx.font = '10px "JetBrains Mono", monospace';
  ctx.textAlign = "right";
  for (let i = 0; i <= 3; i++) {
    const val = minE + ((maxE - minE) * i) / 3;
    const y = yAt(val);
    ctx.beginPath();
    ctx.moveTo(padL, y);
    ctx.lineTo(w - padR, y);
    ctx.stroke();
    ctx.fillText(`¥${Math.round(val).toLocaleString()}`, padL - 6, y + 3);
  }

  // Area fill
  ctx.beginPath();
  points.forEach((p, i) => {
    const x = xAt(i);
    const y = yAt(p.equity);
    if (i === 0) ctx.moveTo(x, y);
    else ctx.lineTo(x, y);
  });
  ctx.lineTo(xAt(points.length - 1), padT + plotH);
  ctx.lineTo(xAt(0), padT + plotH);
  ctx.closePath();
  ctx.fillStyle = "rgba(239, 68, 68, 0.12)";
  ctx.fill();

  // Line
  ctx.beginPath();
  points.forEach((p, i) => {
    const x = xAt(i);
    const y = yAt(p.equity);
    if (i === 0) ctx.moveTo(x, y);
    else ctx.lineTo(x, y);
  });
  ctx.strokeStyle = "#ef4444";
  ctx.lineWidth = 2;
  ctx.stroke();

  // Points
  points.forEach((p, i) => {
    ctx.beginPath();
    ctx.arc(xAt(i), yAt(p.equity), 3, 0, Math.PI * 2);
    ctx.fillStyle = "#f59e0b";
    ctx.fill();
  });

  // X Labels
  ctx.fillStyle = "#64748b";
  ctx.textAlign = "center";
  ctx.fillText(points[0].date, xAt(0) + 12, h - 6);
  ctx.fillText(points[points.length - 1].date, xAt(points.length - 1) - 18, h - 6);
}

/* ============================================================
   EVENT WIRING
   ============================================================ */
function initEvents() {
  // Tabs
  document.querySelectorAll(".nav-tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".nav-tab").forEach((b) => b.classList.remove("active"));
      document.querySelectorAll(".tab-panel").forEach((p) => p.classList.remove("active"));
      btn.classList.add("active");
      const tab = btn.dataset.tab;
      $(`panel-${tab}`).classList.add("active");
      window.scrollTo(0, 0);
      if (tab === "backtest" && !state.lastBacktest) {
        runBacktest(false);
      } else if (tab === "backtest" && state.lastBacktest) {
        renderEquityCurve(state.lastBacktest.equity_curve || []);
      } else if (tab === "screener") {
        renderKlineChart();
        renderIntradayChart();
        if (isActiveTradingSessionCst() && Date.now() - lastLiveTickMs > 5000) {
          runLiveQuoteTick();
        }
      } else if (tab === "trainer") {
        const frame = $("trainer-iframe");
        if (frame) {
          if (!frame.getAttribute("src") && frame.dataset.src) {
            frame.setAttribute("src", frame.dataset.src);
          }
          setTimeout(() => {
            try {
              frame.contentWindow?.focus();
            } catch (_) {}
          }, 120);
        }
      }
      if (typeof window.onMzxTabSwitch === "function") {
        window.onMzxTabSwitch(tab);
      }
    });
  });

  window.openStockInScreener = (sym, name = "") => {
    if (!/^\d{6}$/.test(String(sym || "").trim())) return;
    $("tab-screener").click();
    loadStockDetail(String(sym).trim(), name, "", null, "live");
  };

  // Source switch
  document.querySelectorAll(".src-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".src-btn").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      state.source = btn.dataset.source;
      state.lastBacktest = null;
      runScan(true);
    });
  });

  // Status filter pills
  document.querySelectorAll("#status-filter-pills .pill").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("#status-filter-pills .pill").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      state.statusFilter = btn.dataset.filter;
      if (state.statusFilter === "B_ARCHIVE") {
        loadBPointArchive();
      } else {
        renderScanTable();
      }
    });
  });

  // Sidebar sliders <-> custom editable number inputs bidirectional binding
  for (const key of Object.keys(PARAM_SPECS)) {
    const slider = $(`p-${key}`);
    const numEl = $(`num-${key}`);
    if (slider && numEl) {
      slider.addEventListener("input", () => {
        const val = clampParam(key, slider.value);
        numEl.value = PARAM_SPECS[key].isInt ? String(val) : val.toFixed(PARAM_SPECS[key].decimals ?? 1);
      });
      numEl.addEventListener("change", () => {
        const val = clampParam(key, numEl.value);
        numEl.value = PARAM_SPECS[key].isInt ? String(val) : val.toFixed(PARAM_SPECS[key].decimals ?? 1);
        slider.value = val;
      });
      numEl.addEventListener("keydown", (e) => {
        if (e.key === "Enter") {
          e.preventDefault();
          numEl.blur();
          detailCache.clear();
          runScan(true);
        }
      });
    }
  }

  $("p-custom_keywords")?.addEventListener("input", () => {
    renderScanTable();
    if (state.detailPayload) {
      renderProfileStrip(state.detailPayload.profile, state.detailPayload.analysis?.name || "");
    }
  });

  $("btn-toggle-params")?.addEventListener("click", () => {
    const body = $("top-params-body");
    const btn = $("btn-toggle-params");
    if (!body || !btn) return;
    const hidden = body.classList.toggle("hidden");
    btn.textContent = hidden ? "展开参数" : "收起参数";
  });

  $("btn-reset-params").addEventListener("click", () => {
    for (const key of Object.keys(PARAM_SPECS)) {
      const slider = $(`p-${key}`);
      if (slider) slider.value = DEFAULT_PARAMS[key];
    }
    if ($("p-require_intraday_below_zero")) {
      $("p-require_intraday_below_zero").checked = DEFAULT_PARAMS.require_intraday_below_zero;
    }
    $("p-require_below_zero_close").checked = DEFAULT_PARAMS.require_below_zero_close;
    $("p-exclude_pure_one_word_boards").checked = DEFAULT_PARAMS.exclude_pure_one_word_boards;
    if ($("p-custom_keywords")) $("p-custom_keywords").value = "";
    syncParamLabels(true);
    detailCache.clear();
    runScan(true);
  });

  $("btn-apply-scan").addEventListener("click", () => {
    detailCache.clear();
    runScan(true);
    if ($("panel-backtest").classList.contains("active")) {
      runBacktest(false);
    }
  });

  // Quick symbol search (always query real-time Tencent/AKShare data)
  $("quick-search-form").addEventListener("submit", (e) => {
    e.preventDefault();
    const sym = $("symbol-input").value.trim();
    if (!/^\d{6}$/.test(sym)) {
      showNotice("请输入完整的6位数字A股代码，例如 002086 或 600410");
      return;
    }
    showNotice("");
    $("tab-screener").click();
    loadStockDetail(sym, "", "", null, "live");
  });

  // Backtest buttons
  $("btn-run-backtest").addEventListener("click", () => runBacktest(false));
  $("btn-run-grid").addEventListener("click", () => runBacktest(true));

  // K-line hover crosshair
  const kCanvas = $("kline-canvas");
  kCanvas.addEventListener("mousemove", (e) => {
    if (!state.detailPayload?.bars?.length) return;
    const rect = kCanvas.getBoundingClientRect();
    const x = e.clientX - rect.left;
    const padL = 52;
    const padR = 14;
    const plotW = rect.width - padL - padR;
    const { bars: visible } = getVisibleKlineWindow(state.detailPayload.bars);
    const idx = Math.floor(((x - padL) / plotW) * visible.length);
    if (idx >= 0 && idx < visible.length && idx !== state.hoverIdx) {
      state.hoverIdx = idx;
      renderKlineChart();
    }
  });
  kCanvas.addEventListener("mouseleave", () => {
    state.hoverIdx = -1;
    renderKlineChart();
  });
  kCanvas.style.cursor = "pointer";
  kCanvas.addEventListener("click", (e) => {
    if (!state.detailPayload?.bars?.length) return;
    const rect = kCanvas.getBoundingClientRect();
    const x = e.clientX - rect.left;
    const padL = 52;
    const padR = 14;
    const plotW = rect.width - padL - padR;
    const { bars: visible } = getVisibleKlineWindow(state.detailPayload.bars);
    const idx = Math.floor(((x - padL) / plotW) * visible.length);
    if (idx >= 0 && idx < visible.length) {
      const sym = state.detailPayload.analysis?.symbol;
      const dt = visible[idx].date;
      if (sym && dt) loadHistoricalIntraday(sym, dt);
    }
  });

  window.addEventListener("resize", () => {
    renderKlineChart();
    renderIntradayChart();
    if (state.lastBacktest) renderEquityCurve(state.lastBacktest.equity_curve || []);
  });

  initParamHelpPopovers();
}

/* ============================================================
   2.6 PARAMETER HELP POPOVERS (? Click-to-Open / Close)
   ============================================================ */
const PARAM_HELP = {
  hot_rank_top_n: {
    title: "人气排行前 N 名",
    body: "优先直连「同花顺实时热股榜（小时榜）」拉取前 N 只人气活跃股作为选龙池（自动过滤 ST 与次新 N/C 股），并同步带出人气标签与大涨原因；若同花顺接口偶发异常则自动无缝降级回腾讯涨幅+资金热榜。",
  },
  origin_lookback_days: {
    title: "起点回看交易日",
    body: "以最新交易日为基准，向前最多回看多少个交易日来寻找「首次涨停起点」。\n默认 30 天（约一个半月）；若希望过滤更早之前的老波段，可调小至 15–20 天。",
  },
  min_origin_vol_ratio: {
    title: "起点最低量比",
    body: "首板起点当日成交量 ÷ 前 5 日均量的最低门槛。\n默认 1.5x：要求启动首板具备明显温和放量，排除无量偷袭或流动性过差标的。",
  },
  max_origin_vol_ratio: {
    title: "起点最高量比（超过放弃）",
    body: "首板起点当日量比的上限红线。\n默认 3.0x：若首板瞬间爆量超过 3 倍，往往筹码松动或主力借涨停派发，系统将直接风控过滤。",
  },
  cycle_window: {
    title: "周期天数 × 周期数",
    body: "起点确认后，每「周期天数」为 1 个轮动周期，最多允许在「周期数」个周期内完成连板启动。\n默认 5 天 × 2 周期（共 10 个交易日），契合 A 股 3–5 日题材轮动节奏。",
  },
  min_consecutive_limit_ups: {
    title: "最低连板数（备选门槛）",
    body: "在启动周期内至少走出连续多少个严格封死最高价的涨停板，才进入备选池。\n默认 2 板（2 板进入连板备选，3 板及以上自动升级为强龙备选）。",
  },
  buy_signal_valid_days: {
    title: "B点有效天数（1 = 仅今日）",
    body: "控制触发 B 点后多少个交易日内仍高亮为「今日/有效B点」。\n默认 1 天：仅最新交易日当天刚触发的首阴 B 点标为「今日B点」，更早之前的自动归入「历史B点(N天前)」，避免陈旧信号反复提醒。",
  },
  custom_keywords: {
    title: "自定义题材 / 字辈高亮",
    body: "输入你关注的关键词（用逗号分隔，如：羊,洋,阳,稀土,算力）。\n系统会在扫描池与右侧 F10 概念标签中自动高亮匹配的股票名称与题材，方便盘中一眼抓玄学/主线。",
  },
  buy_window: {
    title: "买点窗口（相对启动首日）",
    body: "从连板启动首日计为第 1 天，规定首阴断板 B 点必须落在第「起–止」交易日之间。\n默认第 4–7 日：过早分歧（第 2–3 日）承接尚弱，第 5–7 日后出现的首阴往往辨识度高、风险相对更小。",
  },
  min_amplitude_pct: {
    title: "日内最低振幅",
    body: "首阴断板当日 (最高价 - 最低价) ÷ 昨收 的最低要求。\n默认 4.0%：确保断板日有足够换手与筹码分歧释放；调高（如 7%+）可只抓剧烈洗盘的强分歧标的。",
  },
  require_intraday_below_zero: {
    title: "要求盘中跌破 0% 轴（非必要）",
    body: "默认关闭（非必要条件）：只要满足首阴断板与振幅要求即可触发 B 点；盘中若跌破 0% 轴（水下分歧）会额外获得 +3 分评分加分。\n勾选后将变为硬门槛，只保留盘中最低价低于昨收的标的。",
  },
  require_below_zero_close: {
    title: "严格要求 B 点 0 轴下方收盘",
    body: "默认关闭（允许收红假阴线，收盘涨幅 ≤ +3% 即可）。\n勾选后强制要求首阴断板当日收盘为绿盘（涨幅 < 0%），适合偏保守的低吸风格。",
  },
  exclude_pure_one_word_boards: {
    title: "过滤明牌全程一字连板",
    body: "默认开启：自动剔除启动阶段全程无换手的一字板（如纯利好消息顶一字的新华传媒），避免开板即见顶接盘风险。",
  },
};

function initParamHelpPopovers() {
  const pop = $("param-help-popover");
  const titleEl = $("help-popover-title");
  const bodyEl = $("help-popover-body");
  const closeBtn = $("help-popover-close");
  if (!pop || !titleEl || !bodyEl) return;

  let activeBtn = null;

  const closePopover = () => {
    pop.classList.add("hidden");
    if (activeBtn) {
      activeBtn.classList.remove("active");
      activeBtn = null;
    }
  };

  document.querySelectorAll(".help-btn[data-help]").forEach((btn) => {
    btn.addEventListener("click", (e) => {
      e.preventDefault();
      e.stopPropagation();
      const key = btn.dataset.help;
      if (activeBtn === btn && !pop.classList.contains("hidden")) {
        closePopover();
        return;
      }
      const info = PARAM_HELP[key];
      if (!info) return;

      if (activeBtn) activeBtn.classList.remove("active");
      activeBtn = btn;
      activeBtn.classList.add("active");

      titleEl.textContent = info.title;
      bodyEl.textContent = info.body;
      pop.classList.remove("hidden");

      const rect = btn.getBoundingClientRect();
      const popRect = pop.getBoundingClientRect();
      let left = rect.left + rect.width / 2 - popRect.width / 2;
      left = Math.max(12, Math.min(window.innerWidth - popRect.width - 12, left));
      let top = rect.bottom + 8;
      if (top + popRect.height > window.innerHeight - 12) {
        top = Math.max(12, rect.top - popRect.height - 8);
      }
      pop.style.left = `${Math.round(left)}px`;
      pop.style.top = `${Math.round(top)}px`;
    });
  });

  closeBtn?.addEventListener("click", (e) => {
    e.stopPropagation();
    closePopover();
  });

  document.addEventListener("click", (e) => {
    if (!pop.classList.contains("hidden") && !pop.contains(e.target)) {
      closePopover();
    }
  });

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") closePopover();
  });
}

/* ============================================================
   2.1 SERVER CACHE STATUS TELEMETRY
   ============================================================ */
async function refreshCacheStatus() {
  const pill = $("cache-status-pill");
  const txt = $("cache-status-text");
  if (!pill || !txt) return;
  try {
    const res = await fetch("/api/cache/status");
    if (!res.ok) return;
    const s = await res.json();
    pill.classList.toggle("warming", Boolean(s.running));
    if (s.running) {
      txt.textContent = `后台温和预热中 · 历史已落盘 ${s.persisted_symbols} 股`;
    } else if (s.market_open) {
      txt.textContent = `盘中缓存就绪 · 落盘 ${s.persisted_symbols} 股 · 每${s.interval_min}分钟预热${s.last_warm_at ? ` (${s.last_warm_at})` : ""}`;
    } else {
      txt.textContent = `盘后缓存锁定 · 落盘 ${s.persisted_symbols} 股 (${s.latest_persisted_date || "就绪"}) · 点击秒开`;
    }
  } catch (_) {}
}

/* ============================================================
   BROKER-STYLE INTRADAY LIVE QUOTE & DAILY K-LINE SYNTHESIS
   (历史K线锁在本地不动 + 8秒实时快照原地合成今日日K与左侧列表 + 30秒分时静默补点)
   ============================================================ */
const LIVE_TICK_INTERVAL_MS = 8000;
const LIVE_INTRADAY_INTERVAL_MS = 30000;

function flashQuoteCell(td, delta) {
  if (!td || !delta) return;
  const cls = delta > 0 ? "quote-flash-up" : "quote-flash-down";
  td.classList.remove("quote-flash-up", "quote-flash-down");
  void td.offsetWidth;
  td.classList.add(cls);
  setTimeout(() => td.classList.remove(cls), 680);
}

function applyLiveTickToScanTable(tickItems, counts) {
  if (!Array.isArray(tickItems) || !tickItems.length) return;
  const tickMap = new Map(tickItems.map((t) => [t.symbol, t]));
  const deltaMap = new Map();

  for (const item of state.scanItems) {
    const t = tickMap.get(item.symbol);
    if (!t) continue;
    const oldPct = Number(item.latest_pct_chg ?? 0);
    const newPct = Number(t.latest_pct_chg ?? oldPct);
    if (Number.isFinite(oldPct) && Number.isFinite(newPct) && Math.abs(newPct - oldPct) >= 0.005) {
      deltaMap.set(item.symbol, newPct - oldPct);
    }
    if (t.latest_date) item.latest_date = t.latest_date;
    if (t.latest_close !== undefined) item.latest_close = t.latest_close;
    if (t.latest_pct_chg !== undefined) item.latest_pct_chg = t.latest_pct_chg;
    if (t.status) item.status = t.status;
    if (t.status_label) item.status_label = t.status_label;
    if (t.summary !== undefined) item.summary = t.summary;
    if ("signal" in t) item.signal = t.signal;
    if (Array.isArray(t.all_b_points)) item.all_b_points = t.all_b_points;
  }

  if (counts) {
    $("kpi-buy").textContent = counts.BUY_SIGNAL ?? 0;
    $("kpi-strong").textContent = counts.STRONG_CANDIDATE ?? 0;
    $("kpi-cand").textContent = counts.CANDIDATE ?? 0;
    $("kpi-filtered").textContent = counts.FILTERED ?? 0;
  }

  if (state.statusFilter === "B_ARCHIVE") return;
  const tbody = $("scan-tbody");
  if (!tbody) return;

  // In-place DOM cell update: never reorders rows or jumps scroll while user is reading/hovering
  const itemBySym = new Map(state.scanItems.map((x) => [x.symbol, x]));
  tbody.querySelectorAll("tr[data-symbol]").forEach((tr) => {
    const sym = tr.dataset.symbol;
    const item = itemBySym.get(sym);
    if (!item || tr.children.length < 8) return;
    const sig = item.signal;
    const tds = tr.children;

    const statusHtml = badgeForStatus(item.status, item.status_label);
    if (tds[2].innerHTML !== statusHtml) tds[2].innerHTML = statusHtml;

    const consecTxt = sig && sig.consecutive_limit_ups ? `${sig.consecutive_limit_ups}板` : "-";
    if (tds[3].textContent !== consecTxt) tds[3].textContent = consecTxt;

    const bdayTxt = sig && sig.buy_day_num ? `第${sig.buy_day_num}日` : "-";
    if (tds[4].textContent !== bdayTxt) tds[4].textContent = bdayTxt;
    tds[4].className = sig && sig.buy_day_num ? "text-amber" : "muted";

    const scoreTxt = sig && sig.score ? sig.score.toFixed(1) : "-";
    if (tds[5].textContent !== scoreTxt) tds[5].textContent = scoreTxt;

    const posTxt = sig ? String(sig.suggested_position || "-") : "-";
    if (tds[6].textContent !== posTxt) tds[6].textContent = posTxt;

    const pctHtml = fmtPct(item.latest_pct_chg);
    if (tds[7].innerHTML !== pctHtml) {
      tds[7].innerHTML = pctHtml;
    }
    if (item.latest_close > 0) {
      tds[7].title = `现价 ${Number(item.latest_close).toFixed(2)}`;
    }
    if (deltaMap.has(sym)) {
      flashQuoteCell(tds[7], deltaMap.get(sym));
    }
  });
}

function applyLiveTickToSelectedStock(sel, updatedAt) {
  const payload = state.detailPayload;
  if (!sel || !payload || payload.analysis?.symbol !== sel.symbol) return;

  // 1. Synthesize / update today's live candle on the cached historical daily K-line bars
  const bars = payload.bars || [];
  if (bars.length && sel.last_bar) {
    const lastIdx = bars.length - 1;
    const prevLast = bars[lastIdx];
    if (prevLast.date === sel.last_bar.date) {
      bars[lastIdx] = { ...prevLast, ...sel.last_bar, idx: prevLast.idx };
    } else if (sel.last_bar.date > prevLast.date) {
      bars.push({ ...sel.last_bar });
      if (sel.bar_count && bars.length > sel.bar_count) {
        bars.splice(0, bars.length - sel.bar_count);
      }
      bars.forEach((b, i) => {
        b.idx = i;
      });
    }
  }

  // 2. Sync live strategy analysis, 3-tier anomaly gaps, B-point archive, and profile live turnover/mcap
  const prevBpList = payload.b_point_history || payload.analysis?.all_b_points || [];
  const nextBpList = sel.b_point_history || sel.analysis?.all_b_points || prevBpList;
  const bpChanged =
    prevBpList.length !== nextBpList.length ||
    (prevBpList[0]?.buy_date || "") !== (nextBpList[0]?.buy_date || "") ||
    (payload.analysis?.signal?.buy_date || "") !== (sel.analysis?.signal?.buy_date || "");

  if (sel.analysis) payload.analysis = sel.analysis;
  if (sel.b_point_history) payload.b_point_history = sel.b_point_history;
  if (sel.anomaly) {
    payload.anomaly = sel.anomaly;
    renderSingleAnomalyStrip(sel.anomaly);
  }
  if (sel.quote && payload.profile) {
    let profDirty = false;
    if (sel.quote.turnover_rate > 0 && payload.profile.turnover_rate !== sel.quote.turnover_rate) {
      payload.profile.turnover_rate = sel.quote.turnover_rate;
      profDirty = true;
    }
    if (sel.quote.float_mcap > 0 && payload.profile.float_mcap !== sel.quote.float_mcap) {
      payload.profile.float_mcap = sel.quote.float_mcap;
      profDirty = true;
    }
    if (sel.quote.total_mcap > 0) {
      payload.profile.total_mcap = sel.quote.total_mcap;
    }
    if (profDirty) {
      renderProfileStrip(payload.profile, payload.analysis?.name || "");
    }
  }

  const a = payload.analysis;
  const liveClock = sel.quote?.time || updatedAt || "";
  $("detail-meta").innerHTML = formatDetailMetaHtml(a, nextBpList.length, {
    fromClientCache: false,
    liveTime: liveClock,
  });

  const reasons = a.signal?.reasons?.length
    ? a.signal.reasons
    : [a.summary || "暂未触发龙头首阴形态"];
  $("signal-reasons").innerHTML = reasons.map((r) => `<li>${escHtml(r)}</li>`).join("");

  if (bpChanged) {
    renderStockBPointHistory(payload);
  }

  // 3. Redraw K-line Canvas in-place (<1ms, zero flicker, preserves active hover crosshair!)
  if (bars.length) {
    const { bars: visBars } = getVisibleKlineWindow(bars);
    if (state.hoverIdx < 0 || state.hoverIdx === visBars.length - 1) {
      $("kline-hud").innerHTML = formatHudBar(bars[bars.length - 1]);
    }
    renderKlineChart();
  }

  // 4. Update today's intraday curve without ever interrupting historical intraday inspection
  if (!state.histIntraday) {
    if (sel.intraday?.ticks?.length) {
      payload.intraday = sel.intraday;
      lastIntradayRefreshMs = Date.now();
      renderIntradayChart();
    } else if (sel.quote?.close > 0 && payload.intraday?.ticks?.length) {
      const intra = payload.intraday;
      if (!sel.quote.date || !intra.date || sel.quote.date === intra.date) {
        const pre = Number(intra.prev_close || sel.quote.prev_close || 0);
        const lastTick = intra.ticks[intra.ticks.length - 1];
        const qMin = sel.quote.time ? sel.quote.time.slice(0, 5) : "";
        const livePct = pre > 0 ? Number((((sel.quote.close - pre) / pre) * 100).toFixed(2)) : lastTick.pct_chg;
        if (qMin && qMin > lastTick.time && ((qMin >= "09:30" && qMin <= "11:30") || (qMin >= "13:00" && qMin <= "15:00"))) {
          intra.ticks.push({
            time: qMin,
            price: sel.quote.close,
            avg_price: lastTick.avg_price || sel.quote.close,
            volume: 0,
            pct_chg: livePct,
          });
        } else {
          lastTick.price = sel.quote.close;
          lastTick.pct_chg = livePct;
        }
        renderIntradayChart();
      }
    }
  }

  // Keep current client cache slot warm with the fresh payload
  const cacheKey = `${state.source}|${sel.symbol}|${JSON.stringify(readStrategyParams())}|${getClientCacheSlot()}`;
  detailCache.set(cacheKey, payload);
}

async function runLiveQuoteTick() {
  if (liveTickInFlight || scanInFlight) return;
  if (state.source !== "live") return;
  if (document.hidden) return;
  if (!$("panel-screener")?.classList.contains("active")) return;
  if (!state.scanItems.length && !state.selectedSymbol) return;

  liveTickInFlight = true;
  try {
    const needIntraday =
      Boolean(state.selectedSymbol) &&
      !state.histIntraday &&
      Date.now() - lastIntradayRefreshMs >= LIVE_INTRADAY_INTERVAL_MS;

    const selAnalysis = state.detailPayload?.analysis;
    const reqBody = {
      source: "live",
      items: state.scanItems.map((it) => ({
        symbol: it.symbol,
        name: it.name || "",
        sector: it.sector || "",
        hot_rank: it.hot_rank ?? null,
      })),
      selected_symbol: state.selectedSymbol || null,
      selected_name: selAnalysis?.symbol === state.selectedSymbol ? selAnalysis?.name || "" : "",
      selected_sector: selAnalysis?.symbol === state.selectedSymbol ? selAnalysis?.sector || "" : "",
      selected_hot_rank: selAnalysis?.symbol === state.selectedSymbol ? selAnalysis?.hot_rank ?? null : null,
      include_intraday: needIntraday,
      strategy: readStrategyParams(),
    };

    const res = await fetch("/api/quotes/tick", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(reqBody),
    });
    if (!res.ok) return;
    const data = await res.json();
    lastLiveTickMs = Date.now();

    if (typeof data.b_point_archive_count === "number") {
      updateArchivePillCount(data.b_point_archive_count);
    }
    applyLiveTickToScanTable(data.items, data.counts);
    if (data.selected) {
      applyLiveTickToSelectedStock(data.selected, data.updated_at);
    }
  } catch (_) {
    // Silent retry on next 8s tick
  } finally {
    liveTickInFlight = false;
  }
}

function initLiveQuoteTicker() {
  setInterval(() => {
    if (isActiveTradingSessionCst()) {
      runLiveQuoteTick();
    }
  }, LIVE_TICK_INTERVAL_MS);

  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && isActiveTradingSessionCst() && Date.now() - lastLiveTickMs > 5000) {
      runLiveQuoteTick();
    }
  });
}

syncParamLabels();
initEvents();
runScan();
initLiveQuoteTicker();
refreshCacheStatus();
setInterval(refreshCacheStatus, 60000);
