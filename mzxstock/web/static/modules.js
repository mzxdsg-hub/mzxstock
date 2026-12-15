/* mzxstock Phase 2 & Phase 3 Frontend Modules:
 * - 1.1.2 异动监控 (龙虎榜 / 监管异动 / 严重异动)
 * - 1.1.3 热门题材 & 概念前 28 (悬停锁定 + 排名变化高亮 + 成分股展开)
 * - 1.1.4 资金情绪总览 (涨跌进度条 / 成交额放缩量 / 双口径涨停表现 / 大小盘 / 3日同比 / 抢筹出逃前20)
 * - 1.1.5 最近多板 (5日内3板监控)
 * - 1.1.6 买点预警 (预设买点规则 + 定时巡检)
 */

(function () {
  const mState = {
    anomalyData: null,
    anomalySub: "lhb",

    sectorType: "hy2",
    sectorItems: [],
    sectorPrevRanks: {},
    sectorSelectedCode: null,
    sectorHoverLocked: false,
    sectorPendingData: null,
    sectorTimer: null,

    sentimentData: null,
    flowPeriod: "1d",

    multiBoardData: null,

    alertRules: [],
    alertTimer: null,
  };

  function sparkSVG(values) {
    if (!values || values.length < 2) return '<span class="muted">--</span>';
    const w = 68, h = 22, pad = 2;
    const min = Math.min(...values);
    const max = Math.max(...values);
    const span = max - min || 1;
    const pts = values
      .map((v, i) => {
        const x = pad + (i / (values.length - 1)) * (w - pad * 2);
        const y = pad + ((max - v) / span) * (h - pad * 2);
        return `${x.toFixed(1)},${y.toFixed(1)}`;
      })
      .join(" ");
    const up = values[values.length - 1] >= values[0];
    const color = up ? "#ef4444" : "#10b981";
    return `<svg class="spark-svg" viewBox="0 0 ${w} ${h}"><polyline fill="none" stroke="${color}" stroke-width="1.5" points="${pts}"/></svg>`;
  }

  function fmtYi(v) {
    if (v === null || v === undefined || Number.isNaN(Number(v))) return '<span class="muted">--</span>';
    const n = Number(v);
    if (n === 0) return '<span class="muted">0.00亿</span>';
    const cls = n > 0 ? "text-up" : "text-down";
    return `<span class="${cls}">${n > 0 ? "+" : ""}${n.toFixed(2)}亿</span>`;
  }

  function fmtOptPct(v) {
    if (v === null || v === undefined || Number.isNaN(Number(v))) return '<span class="muted">--</span>';
    return fmtPct(Number(v));
  }

  function bindStockClick(tbody) {
    tbody.querySelectorAll("tr[data-open-sym]").forEach((tr) => {
      tr.addEventListener("click", () => {
        if (typeof window.openStockInScreener === "function") {
          window.openStockInScreener(tr.dataset.openSym, tr.dataset.openName || "");
        }
      });
    });
  }

  /* ============================================================
     1.1.2 异动监控
     ============================================================ */
  async function loadAnomalies(force = false) {
    if (mState.anomalyData && !force) {
      renderAnomalies();
      return;
    }
    $("anom-tbody").innerHTML = `<tr><td colspan="17" class="empty-cell">正在扫描全市场强活跃标的并计算三级异动...</td></tr>`;
    try {
      const res = await fetch("/api/anomalies?limit=28");
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      mState.anomalyData = await res.json();
      $("anom-kpi-lhb").textContent = mState.anomalyData.counts?.lhb ?? 0;
      $("anom-kpi-reg").textContent = mState.anomalyData.counts?.regulatory ?? 0;
      $("anom-kpi-sev").textContent = mState.anomalyData.counts?.severe ?? 0;
      $("anom-kpi-meta").textContent = `${mState.anomalyData.scanned} 只 · ${mState.anomalyData.updated_at}`;
      renderAnomalies();
    } catch (err) {
      $("anom-tbody").innerHTML = `<tr><td colspan="17" class="empty-cell">异动数据加载失败：${escHtml(err.message)}</td></tr>`;
    }
  }

  function renderAnomalies() {
    const tbody = $("anom-tbody");
    const data = mState.anomalyData;
    if (!data) return;
    const list = data[mState.anomalySub] || [];
    if (!list.length) {
      tbody.innerHTML = `<tr><td colspan="17" class="empty-cell">当前级别暂无触发或临近异动标的</td></tr>`;
      return;
    }
    tbody.innerHTML = list
      .map((x) => {
        const tier = x[mState.anomalySub];
        const statusTag = tier?.triggered
          ? '<span class="badge badge-strong">已触发</span>'
          : '<span class="badge badge-buy">临近</span>';
        const gapStr = tier?.triggered
          ? "0.0%"
          : tier?.gap_pct !== null && tier?.gap_pct !== undefined
          ? `差 ${Number(tier.gap_pct).toFixed(1)}%`
          : "--";
        const consecStr = x.is_consecutive
          ? `<span class="text-up">${x.consecutive_days}连板</span>`
          : x.consecutive_days === 1
          ? "首板"
          : '<span class="muted">否</span>';
        return `
          <tr data-open-sym="${escHtml(x.symbol)}" data-open-name="${escHtml(x.name)}">
            <td>
              <div class="stock-cell">
                <span class="stock-name">${escHtml(x.name)}</span>
                <span class="stock-code">${escHtml(x.symbol)} · ${escHtml(x.board_type)}</span>
              </div>
            </td>
            <td>${sparkSVG(x.sparkline)}</td>
            <td class="hover-cell" data-hover-sym="${escHtml(x.symbol)}" data-hover-name="${escHtml(x.name)}" data-hover-kind="intraday">${fmtPct(x.pct_chg)}</td>
            <td>${fmtPct(x.speed)}</td>
            <td>${x.amplitude_pct.toFixed(2)}%</td>
            <td class="hover-cell" data-hover-sym="${escHtml(x.symbol)}" data-hover-name="${escHtml(x.name)}" data-hover-kind="turnover5">${x.turnover_rate.toFixed(2)}%</td>
            <td class="hover-cell" data-hover-sym="${escHtml(x.symbol)}" data-hover-name="${escHtml(x.name)}" data-hover-kind="kline5">${fmtPct(x.pct_3d)}</td>
            <td class="hover-cell" data-hover-sym="${escHtml(x.symbol)}" data-hover-name="${escHtml(x.name)}" data-hover-kind="kline5">${fmtPct(x.pct_5d)}</td>
            <td class="hover-cell" data-hover-sym="${escHtml(x.symbol)}" data-hover-name="${escHtml(x.name)}" data-hover-kind="kline5">${fmtPct(x.pct_10d)}</td>
            <td>${statusTag} <span class="text-amber">${escHtml(gapStr)}</span></td>
            <td>${consecStr}</td>
            <td class="muted">${escHtml(x.industry)}</td>
            <td class="${x.reason_placeholder && x.reason_placeholder !== "待接入归因" ? "reason-cell" : "muted"}" title="${escHtml(x.reason_placeholder)}">${escHtml(x.reason_placeholder)}</td>
            <td class="muted">${escHtml(x.same_concept_lu)} / ${escHtml(x.same_concept_up)}</td>
            <td>${x.float_mcap > 0 ? x.float_mcap.toFixed(1) + "亿" : "--"}</td>
            <td>${x.close.toFixed(2)}</td>
            <td>${fmtYi(x.main_net_inflow_yi)}</td>
          </tr>
        `;
      })
      .join("");
    bindStockClick(tbody);
  }

  /* ============================================================
     1.1.3 热门题材 & 概念（前 28 + 悬停锁定 + 排名变动高亮）
     ============================================================ */
  async function loadSectors(forceApply = false) {
    try {
      const res = await fetch(`/api/sectors?board_type=${mState.sectorType}&count=28`);
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      if (mState.sectorHoverLocked && !forceApply && mState.sectorItems.length) {
        const changed = hasRankChanged(mState.sectorItems, data.items || []);
        mState.sectorPendingData = data;
        if (changed) {
          $("btn-apply-sector-diff").classList.remove("hidden");
          $("sector-hover-status").textContent = "已锁定(检测到排名变动，移出后刷新)";
        }
        return;
      }
      applySectorsData(data);
    } catch (err) {
      $("sectors-tbody").innerHTML = `<tr><td colspan="10" class="empty-cell">加载热门板块失败：${escHtml(err.message)}</td></tr>`;
    }
  }

  function hasRankChanged(oldList, newList) {
    if (oldList.length !== newList.length) return true;
    for (let i = 0; i < Math.min(oldList.length, newList.length); i++) {
      if (oldList[i].code !== newList[i].code) return true;
    }
    return false;
  }

  function applySectorsData(data) {
    const prevMap = {};
    mState.sectorItems.forEach((it) => {
      prevMap[it.code] = it.rank;
    });
    mState.sectorPrevRanks = prevMap;
    mState.sectorItems = data.items || [];
    mState.sectorPendingData = null;
    $("btn-apply-sector-diff").classList.add("hidden");
    $("sector-hover-status").textContent = `已更新 ${data.updated_at} · 移入自动锁定`;
    renderSectorsTable();

    if (!mState.sectorSelectedCode && mState.sectorItems.length) {
      const first = mState.sectorItems[0];
      loadSectorStocks(first.code, first.name, first.pct_chg);
    }
  }

  function renderSectorsTable() {
    const tbody = $("sectors-tbody");
    if (!mState.sectorItems.length) {
      tbody.innerHTML = `<tr><td colspan="10" class="empty-cell">暂无板块数据</td></tr>`;
      return;
    }
    tbody.innerHTML = mState.sectorItems
      .map((s) => {
        const prevRank = mState.sectorPrevRanks[s.code];
        const delta = prevRank !== undefined ? prevRank - s.rank : 0;
        const flashCls = delta !== 0 ? "rank-changed" : "";
        const selCls = s.code === mState.sectorSelectedCode ? "selected" : "";
        const deltaHtml =
          delta > 0
            ? `<span class="rank-delta-up">↑${delta}</span>`
            : delta < 0
            ? `<span class="rank-delta-down">↓${Math.abs(delta)}</span>`
            : "";
        return `
          <tr class="${selCls} ${flashCls}" data-bcode="${escHtml(s.code)}" data-bname="${escHtml(s.name)}" data-bpct="${s.pct_chg}">
            <td class="muted">${s.rank}${deltaHtml}</td>
            <td><strong>${escHtml(s.name)}</strong></td>
            <td>${fmtPct(s.pct_chg)}</td>
            <td>${fmtPct(s.speed)}</td>
            <td>${fmtOptPct(s.pct_3d)}</td>
            <td>${fmtPct(s.pct_5d)}</td>
            <td>${fmtOptPct(s.pct_yest)}</td>
            <td class="muted">${escHtml(s.up_ratio)}</td>
            <td>${fmtYi(s.main_net_inflow_yi)}</td>
            <td ${s.leader_code ? `class="hover-cell" data-hover-sym="${escHtml(s.leader_code)}" data-hover-name="${escHtml(s.leader_name || s.leader_code)}" data-hover-kind="intraday"` : ""}><span class="stock-name">${escHtml(s.leader_name || "--")}</span> ${s.leader_name ? fmtPct(s.leader_pct) : ""}</td>
          </tr>
        `;
      })
      .join("");

    tbody.querySelectorAll("tr[data-bcode]").forEach((tr) => {
      tr.addEventListener("click", () => {
        loadSectorStocks(tr.dataset.bcode, tr.dataset.bname, Number(tr.dataset.bpct));
      });
    });
  }

  async function loadSectorStocks(boardCode, boardName, boardPct) {
    mState.sectorSelectedCode = boardCode;
    renderSectorsTable();
    $("sector-stocks-title").textContent = `${boardName} · 成分股明细`;
    $("sector-stocks-meta").innerHTML = `板块涨幅 ${fmtPct(boardPct)} · 加载中...`;
    $("sector-stocks-tbody").innerHTML = `<tr><td colspan="12" class="empty-cell">正在拉取成分股...</td></tr>`;
    try {
      const res = await fetch(`/api/sectors/${encodeURIComponent(boardCode)}/stocks?limit=40`);
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      $("sector-stocks-meta").innerHTML = `板块涨幅 ${fmtPct(boardPct)} · 共 ${data.total} 只 · 点击任意股查K线`;
      const tbody = $("sector-stocks-tbody");
      tbody.innerHTML = (data.items || [])
        .map(
          (st) => `
        <tr data-open-sym="${escHtml(st.symbol)}" data-open-name="${escHtml(st.name)}">
          <td>
            <div class="stock-cell">
              <span class="stock-name">${escHtml(st.name)}</span>
              <span class="stock-code">${escHtml(st.symbol)}</span>
            </div>
          </td>
          <td class="hover-cell" data-hover-sym="${escHtml(st.symbol)}" data-hover-name="${escHtml(st.name)}" data-hover-kind="intraday">${fmtPct(st.pct_chg)}</td>
          <td>${st.close.toFixed(2)}</td>
          <td>${fmtPct(st.speed)}</td>
          <td>${fmtYi(st.main_net_inflow_yi)}</td>
          <td>${st.amplitude_pct.toFixed(2)}%</td>
          <td class="hover-cell" data-hover-sym="${escHtml(st.symbol)}" data-hover-name="${escHtml(st.name)}" data-hover-kind="turnover5">${st.turnover_rate.toFixed(2)}%</td>
          <td>${st.float_mcap > 0 ? st.float_mcap.toFixed(1) + "亿" : "--"}</td>
          <td class="hover-cell" data-hover-sym="${escHtml(st.symbol)}" data-hover-name="${escHtml(st.name)}" data-hover-kind="kline5">${fmtOptPct(st.pct_3d)}</td>
          <td class="hover-cell" data-hover-sym="${escHtml(st.symbol)}" data-hover-name="${escHtml(st.name)}" data-hover-kind="kline5">${fmtPct(st.pct_5d)}</td>
          <td class="muted">${st.is_limit_up ? '<span class="text-up">涨停</span>' : "否"}</td>
          <td>${st.anomaly_tag !== "正常" ? `<span class="badge badge-buy">${escHtml(st.anomaly_tag)}</span>` : '<span class="muted">正常</span>'}</td>
        </tr>
      `
        )
        .join("");
      bindStockClick(tbody);
    } catch (err) {
      $("sector-stocks-tbody").innerHTML = `<tr><td colspan="12" class="empty-cell">成分股加载失败：${escHtml(err.message)}</td></tr>`;
    }
  }

  /* ============================================================
     1.1.4 资金情绪总览
     ============================================================ */
  async function loadSentiment(force = false) {
    if (mState.sentimentData && !force) {
      renderSentiment();
      return;
    }
    $("sent-updated").textContent = "正在汇总全市场 5500+ 标的...";
    try {
      const res = await fetch(`/api/sentiment${force ? "?force=1" : ""}`);
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      mState.sentimentData = await res.json();
      renderSentiment();
    } catch (err) {
      $("sent-updated").textContent = `加载失败：${err.message}`;
    }
  }

  function renderSentiment() {
    const d = mState.sentimentData;
    if (!d) return;
    $("sent-updated").textContent = `交易日 ${d.date} · 更新 ${d.updated_at}`;
    $("sent-mood-score").textContent = d.mood?.score?.toFixed(1) ?? "--";
    $("sent-mood-label").textContent = d.mood?.label || "--";

    // Breadth bar
    const b = d.breadth;
    const tot = Math.max(1, b.total_count);
    $("sent-down-lbl").textContent = `跌 ${b.down_count}`;
    $("sent-flat-lbl").textContent = `平 ${b.flat_count} (共 ${b.total_count} 家)`;
    $("sent-up-lbl").textContent = `涨 ${b.up_count}`;
    $("sent-bar-down").style.width = `${(b.down_count / tot) * 100}%`;
    $("sent-bar-flat").style.width = `${Math.max(1, (b.flat_count / tot) * 100)}%`;
    $("sent-bar-up").style.width = `${(b.up_count / tot) * 100}%`;

    // Turnover (沪深两市: 同花顺样式「较上一日此时」多了红/少了绿 + 盘中预计全天)
    const t = d.turnover;
    const todayLbl = $("sent-amt-today-lbl");
    const diffLbl = $("sent-amt-diff-lbl");
    const projWrap = $("sent-proj-wrap");
    const projEl = $("sent-amt-proj");

    $("sent-amt-today").textContent = `${t.today_yi.toFixed(0)}亿`;

    if (t.is_intraday) {
      if (todayLbl) todayLbl.textContent = "今日两市实时成交额";
      const tmSuffix = t.compare_time ? `(${t.compare_time})` : "";
      if (diffLbl) diffLbl.textContent = `较上一日此时${tmSuffix}`;

      const stDiff = Number(t.same_time_diff_yi ?? t.diff_yi ?? 0);
      const stCls = stDiff >= 0 ? "text-up" : "text-down";
      const stSign = stDiff >= 0 ? "+" : "";
      const stPct =
        t.same_time_diff_pct !== undefined && t.same_time_diff_pct !== null
          ? ` (${t.same_time_diff_pct >= 0 ? "+" : ""}${Number(t.same_time_diff_pct).toFixed(1)}%)`
          : "";
      $("sent-amt-diff").innerHTML = `<span class="${stCls}">${stSign}${stDiff.toFixed(0)}亿${stPct}</span>`;

      if (projWrap && projEl && t.projected_yi) {
        const pDiff = Number(t.diff_yi ?? 0);
        const pCls = pDiff >= 0 ? "text-up" : "text-down";
        const pWord = pDiff >= 0 ? "放量" : "缩量";
        projEl.innerHTML = `${t.projected_yi.toFixed(0)}亿 <span class="${pCls}">(${pWord}${pDiff >= 0 ? "+" : ""}${pDiff.toFixed(0)}亿)</span>`;
        projWrap.classList.remove("hidden");
      }
    } else {
      if (todayLbl) todayLbl.textContent = "今日两市成交额总计";
      if (diffLbl) diffLbl.textContent = "较上一日";
      const dVal = Number(t.diff_yi ?? 0);
      const dCls = dVal >= 0 ? "text-up" : "text-down";
      const dSign = dVal >= 0 ? "+" : "";
      const pctStr =
        t.diff_pct !== undefined && t.diff_pct !== null
          ? ` (${t.diff_pct >= 0 ? "+" : ""}${Number(t.diff_pct).toFixed(1)}%)`
          : "";
      $("sent-amt-diff").innerHTML = `<span class="${dCls}">${dSign}${dVal.toFixed(0)}亿${pctStr}</span>`;
      if (projWrap) projWrap.classList.add("hidden");
    }
    $("sent-amt-3d").textContent = `${t.avg_3d_yi.toFixed(0)}亿`;
    $("sent-amt-5d").textContent = `${t.avg_5d_yi.toFixed(0)}亿`;
    $("sent-up-3d").textContent = `${t.up_days_3d} / 3 天`;
    $("sent-up-5d").textContent = `${t.up_days_5d} / 5 天`;

    // Limit stats (both metrics displayed per confirmation #2)
    const ls = d.limit_stats;
    $("sent-limit-ratio").innerHTML = `<span class="text-up">${ls.limit_up_count}</span> / <span class="text-down">${ls.limit_down_count}</span>`;
    $("sent-prev-lu-ret").innerHTML = ls.prev_lu_avg_pct !== null && ls.prev_lu_avg_pct !== undefined ? fmtPct(ls.prev_lu_avg_pct) : '<span class="muted">--</span>';
    $("sent-lu-share").textContent = `${ls.limit_up_ratio_pct.toFixed(2)}%`;

    // Cap compare
    const c = d.cap_compare;
    $("sent-cap-compare").innerHTML =
      `${fmtPct(c.large_avg_pct)}(大) / ${fmtPct(c.mid_avg_pct)}(中) / ${fmtPct(c.small_avg_pct)}(小) / ${fmtPct(c.sh_pct)}(上证)`;

    // 3-day comparison table
    $("sent-hist3d-tbody").innerHTML = (d.history_3d || [])
      .map(
        (h) => `
      <tr>
        <td><strong>${escHtml(h.date)}</strong></td>
        <td>${h.turnover_yi ? h.turnover_yi.toFixed(0) + "亿" : "--"}</td>
        <td>${fmtOptPct(h.sh_pct)}</td>
        <td>${h.up_count !== null ? `<span class="text-up">${h.up_count}</span> / <span class="text-down">${h.down_count}</span>` : '<span class="muted">次日起沉淀</span>'}</td>
        <td>${h.limit_up_count !== null ? `<span class="text-up">${h.limit_up_count}</span> / <span class="text-down">${h.limit_down_count}</span>` : '<span class="muted">--</span>'}</td>
        <td>${fmtOptPct(h.prev_lu_avg_pct)}</td>
        <td>${h.limit_up_ratio_pct !== null ? h.limit_up_ratio_pct.toFixed(2) + "%" : '<span class="muted">--</span>'}</td>
        <td>${fmtOptPct(h.large_avg_pct)}</td>
        <td>${fmtOptPct(h.mid_avg_pct)}</td>
        <td>${fmtOptPct(h.small_avg_pct)}</td>
      </tr>
    `
      )
      .join("");

    renderFlowTables();
  }

  function renderFlowTables() {
    const cf = mState.sentimentData?.capital_flow;
    if (!cf) return;
    const is5d = mState.flowPeriod === "5d";
    const inList = is5d ? cf.inflow_5d_top20 : cf.inflow_top20;
    const outList = is5d ? cf.outflow_5d_top20 : cf.outflow_top20;
    const valKey = is5d ? "main_net_inflow_5d_yi" : "main_net_inflow_yi";

    const renderList = (tbodyId, list) => {
      const tb = $(tbodyId);
      tb.innerHTML = (list || [])
        .map(
          (st) => `
        <tr data-open-sym="${escHtml(st.symbol)}" data-open-name="${escHtml(st.name)}">
          <td>
            <div class="stock-cell">
              <span class="stock-name">${escHtml(st.name)}</span>
              <span class="stock-code">${escHtml(st.symbol)}</span>
            </div>
          </td>
          <td>${fmtYi(st[valKey])}</td>
          <td class="hover-cell" data-hover-sym="${escHtml(st.symbol)}" data-hover-name="${escHtml(st.name)}" data-hover-kind="intraday">${fmtPct(st.pct_chg)}</td>
          <td>${st.amplitude_pct.toFixed(2)}%</td>
          <td class="hover-cell" data-hover-sym="${escHtml(st.symbol)}" data-hover-name="${escHtml(st.name)}" data-hover-kind="turnover5">${st.turnover_rate.toFixed(2)}%</td>
          <td class="hover-cell" data-hover-sym="${escHtml(st.symbol)}" data-hover-name="${escHtml(st.name)}" data-hover-kind="kline5">${fmtPct(st.pct_5d)} / ${fmtPct(st.pct_10d)}</td>
          <td>${st.float_mcap > 0 ? st.float_mcap.toFixed(1) + "亿" : "--"}</td>
          <td>${st.close.toFixed(2)}</td>
        </tr>
      `
        )
        .join("") || `<tr><td colspan="8" class="empty-cell">暂无主力资金流数据</td></tr>`;
      bindStockClick(tb);
    };
    renderList("sent-inflow-tbody", inList);
    renderList("sent-outflow-tbody", outList);
  }

  /* ============================================================
     1.1.5 最近多板
     ============================================================ */
  async function loadMultiBoard(force = false) {
    if (mState.multiBoardData && !force) return;
    const days = Number($("mb-days").value) || 5;
    const minB = Number($("mb-min").value) || 3;
    const op = $("mb-op")?.value || "gte";
    const mode = $("mb-mode").value || "limit_up";
    const exStBj = $("mb-ex-st-bj") ? $("mb-ex-st-bj").checked : true;
    const opLbl = op === "eq" ? "=" : "≥";
    $("mb-tbody").innerHTML = `<tr><td colspan="19" class="empty-cell">正在全市场扫描近 ${days} 日内 ${opLbl}${minB} 板股票（含同花顺每日涨停/炸板池聚合）...</td></tr>`;
    try {
      const url = `/api/multi-board?window_days=${days}&min_boards=${minB}&mode=${encodeURIComponent(mode)}&match_op=${encodeURIComponent(op)}&exclude_st_bj=${exStBj ? "true" : "false"}`;
      const res = await fetch(url);
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      mState.multiBoardData = data;
      const rangeTxt = data.date_range ? ` · ${data.date_range}` : "";
      const engTxt = data.source_engine ? ` · ${data.source_engine}` : "";
      $("mb-meta").textContent = `命中 ${data.total} 只${rangeTxt}${engTxt} · 更新 ${data.updated_at}`;
      const tbody = $("mb-tbody");
      if (!data.items?.length) {
        tbody.innerHTML = `<tr><td colspan="19" class="empty-cell">近 ${days} 日内暂无 ${opLbl}${minB} 板股票</td></tr>`;
        return;
      }
      tbody.innerHTML = data.items
        .map(
          (x) => {
            const datesTip = (x.board_dates && x.board_dates.length) ? `触板明细：${x.board_dates.join("、")}` : "";
            const sparkCell = (x.sparkline && x.sparkline.length >= 2)
              ? sparkSVG(x.sparkline)
              : `<span class="muted hover-cell" data-hover-sym="${escHtml(x.symbol)}" data-hover-name="${escHtml(x.name)}" data-hover-kind="kline5">悬停看K线</span>`;
            const pct3Cell = x.pct_3d ? fmtPct(x.pct_3d) : '<span class="muted">--</span>';
            return `
        <tr data-open-sym="${escHtml(x.symbol)}" data-open-name="${escHtml(x.name)}">
          <td>
            <div class="stock-cell">
              <span class="stock-name">${escHtml(x.name)}</span>
              <span class="stock-code">${escHtml(x.symbol)}</span>
            </div>
          </td>
          <td>${sparkCell}</td>
          <td title="${escHtml(datesTip)}"><span class="badge badge-strong">${x.window_days}天${x.boards_in_window}板</span>${x.board_dates && x.board_dates.length ? `<div class="muted" style="font-size:10px;margin-top:2px;">${escHtml(x.board_dates.slice(-3).join(" "))}</div>` : ""}</td>
          <td class="hover-cell" data-hover-sym="${escHtml(x.symbol)}" data-hover-name="${escHtml(x.name)}" data-hover-kind="intraday">${fmtPct(x.pct_chg)}</td>
          <td>${fmtPct(x.speed)}</td>
          <td>${x.amplitude_pct.toFixed(2)}%</td>
          <td class="hover-cell" data-hover-sym="${escHtml(x.symbol)}" data-hover-name="${escHtml(x.name)}" data-hover-kind="turnover5">${x.turnover_rate.toFixed(2)}%</td>
          <td class="hover-cell" data-hover-sym="${escHtml(x.symbol)}" data-hover-name="${escHtml(x.name)}" data-hover-kind="kline5">${pct3Cell}</td>
          <td class="hover-cell" data-hover-sym="${escHtml(x.symbol)}" data-hover-name="${escHtml(x.name)}" data-hover-kind="kline5">${fmtPct(x.pct_5d)}</td>
          <td class="hover-cell" data-hover-sym="${escHtml(x.symbol)}" data-hover-name="${escHtml(x.name)}" data-hover-kind="kline5">${fmtPct(x.pct_10d)}</td>
          <td class="hover-cell" data-hover-sym="${escHtml(x.symbol)}" data-hover-name="${escHtml(x.name)}" data-hover-kind="kline5">${fmtPct(x.pct_20d)}</td>
          <td>${x.is_consecutive ? `<span class="text-up">${x.consecutive_days}连板</span>` : '<span class="muted">断板</span>'}</td>
          <td class="muted">${escHtml(x.industry)}</td>
          <td class="${x.reason_placeholder && x.reason_placeholder !== "待接入归因" ? "reason-cell" : "muted"}" title="${escHtml(x.reason_placeholder)}">${escHtml(x.reason_placeholder)}</td>
          <td class="muted">${escHtml(x.same_concept_lu)} / ${escHtml(x.same_concept_up)}</td>
          <td><span class="badge ${x.anomaly_level.includes("SEVERE") ? "badge-strong" : x.anomaly_level !== "NONE" ? "badge-buy" : "badge-watch"}">${escHtml(x.anomaly_label)}</span></td>
          <td>${x.float_mcap > 0 ? x.float_mcap.toFixed(1) + "亿" : "--"}</td>
          <td>${x.close.toFixed(2)}</td>
          <td>${fmtYi(x.main_net_inflow_yi)}</td>
        </tr>
      `;
          }
        )
        .join("");
      bindStockClick(tbody);
    } catch (err) {
      $("mb-tbody").innerHTML = `<tr><td colspan="19" class="empty-cell">扫描失败：${escHtml(err.message)}</td></tr>`;
    }
  }

  /* ============================================================
     1.1.6 买点预警 (预设买点规则 + 定时巡检)
     ============================================================ */
  const STORAGE_KEY = "mzxstock_preset_alert_rules_v1";
  const DEFAULT_RULES = [
    {
      name: "强势股低开低换手低吸",
      min_pct_chg: -5,
      max_pct_chg: 3,
      max_turnover_rate: 15,
      min_amplitude_pct: 5,
      min_sector_pct: 1.5,
      max_float_mcap: 300,
    },
  ];

  function loadStoredRules() {
    try {
      const raw = localStorage.getItem(STORAGE_KEY);
      if (raw) {
        const arr = JSON.parse(raw);
        if (Array.isArray(arr) && arr.length) return arr;
      }
    } catch (_) {}
    return [...DEFAULT_RULES];
  }

  function saveStoredRules() {
    try {
      localStorage.setItem(STORAGE_KEY, JSON.stringify(mState.alertRules));
    } catch (_) {}
  }

  function renderRulesChips() {
    const el = $("alert-rules-list");
    el.innerHTML = mState.alertRules
      .map(
        (r, idx) => `
      <div class="rule-chip">
        <strong>${escHtml(r.name)}</strong>
        <span class="muted">涨幅 ${r.min_pct_chg}%~${r.max_pct_chg}% | 换手≤${r.max_turnover_rate}% | 振幅≥${r.min_amplitude_pct}% | 市值≤${r.max_float_mcap}亿</span>
        <button type="button" data-del-rule="${idx}" title="删除规则">×</button>
      </div>
    `
      )
      .join("");
    el.querySelectorAll("button[data-del-rule]").forEach((btn) => {
      btn.addEventListener("click", () => {
        mState.alertRules.splice(Number(btn.dataset.delRule), 1);
        if (!mState.alertRules.length) mState.alertRules = [...DEFAULT_RULES];
        saveStoredRules();
        renderRulesChips();
      });
    });
  }

  async function evaluateAlerts(isAuto = false) {
    const tbody = $("alert-hits-tbody");
    const hasRows = tbody && tbody.querySelector("tr[data-open-sym]");
    if (!isAuto || !hasRows) {
      tbody.innerHTML = `<tr><td colspan="12" class="empty-cell">正在巡检全市场强势股买点...</td></tr>`;
    }
    try {
      const feel = typeof window.readAlertFeelFilter === "function" ? window.readAlertFeelFilter() : {};
      const res = await fetch("/api/alerts/evaluate", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ rules: mState.alertRules, ...feel }),
      });
      if (!res.ok) {
        const errBody = await res.json().catch(() => ({}));
        throw new Error(errBody.detail ? `HTTP ${res.status} (${errBody.detail})` : `HTTP ${res.status}`);
      }
      const data = await res.json();
      if (data.price_cage_note) $("alert-cage-note").textContent = data.price_cage_note;
      const topSec = data.top_sector ? `领涨行业 ${data.top_sector.name}(${data.top_sector.pct_chg > 0 ? "+" : ""}${data.top_sector.pct_chg}%)` : "";
      const feelTag = data.use_strategy_filter ? " · 已叠加体感参数" : "";
      $("alert-eval-meta").textContent = `命中 ${data.total} 条 · ${topSec}${feelTag} · 更新 ${data.updated_at}`;

      if (!data.items?.length) {
        tbody.innerHTML = `<tr><td colspan="12" class="empty-cell">当前暂无标的命中预设买点条件</td></tr>`;
        return;
      }
      tbody.innerHTML = data.items
        .map(
          (x, idx) => `
        <tr data-open-sym="${escHtml(x.symbol)}" data-open-name="${escHtml(x.name)}">
          <td><button type="button" class="badge badge-buy alert-rule-btn" data-rule-idx="${idx}" title="点击查看该规则具体阈值">${escHtml(x.rule_name)} ?</button></td>
          <td>
            <div class="stock-cell">
              <span class="stock-name">${escHtml(x.name)}</span>
              <span class="stock-code">${escHtml(x.symbol)}</span>
            </div>
          </td>
          <td>${x.close.toFixed(2)}</td>
          <td class="hover-cell" data-hover-sym="${escHtml(x.symbol)}" data-hover-name="${escHtml(x.name)}" data-hover-kind="intraday">${fmtPct(x.pct_chg)}</td>
          <td>${fmtPct(x.speed)}</td>
          <td>${x.amplitude_pct.toFixed(2)}%</td>
          <td class="hover-cell" data-hover-sym="${escHtml(x.symbol)}" data-hover-name="${escHtml(x.name)}" data-hover-kind="turnover5">${x.turnover_rate.toFixed(2)}%</td>
          <td class="hover-cell" data-hover-sym="${escHtml(x.symbol)}" data-hover-name="${escHtml(x.name)}" data-hover-kind="kline5">${fmtPct(x.pct_5d)}</td>
          <td>${x.float_mcap.toFixed(1)}亿</td>
          <td>${fmtYi(x.main_net_inflow_yi)}</td>
          <td>${x.sector_hot_ok ? '<span class="badge badge-strong">达标</span>' : '<span class="badge badge-watch">偏弱</span>'}</td>
          <td class="muted">${escHtml(x.hit_reason)}</td>
        </tr>
      `
        )
        .join("");
      tbody.querySelectorAll(".alert-rule-btn[data-rule-idx]").forEach((btn) => {
        btn.addEventListener("click", (e) => {
          e.stopPropagation();
          const item = data.items[Number(btn.dataset.ruleIdx)];
          if (item && typeof window.showAlertRuleModal === "function") {
            window.showAlertRuleModal(item.rule_name, item.rule_spec, btn);
          }
        });
      });
      bindStockClick(tbody);
    } catch (err) {
      if (isAuto && hasRows) {
        $("alert-eval-meta").textContent = `自动巡检暂缓：${err.message}（保留上次结果，稍后自动重试）`;
      } else {
        tbody.innerHTML = `<tr><td colspan="12" class="empty-cell">巡检失败：${escHtml(err.message)}</td></tr>`;
      }
    }
  }

  /* ============================================================
     INIT & EVENT WIRING
     ============================================================ */
  function initModules() {
    mState.alertRules = loadStoredRules();
    renderRulesChips();

    // Anomaly sub-tabs
    document.querySelectorAll("#anom-subtabs .pill").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll("#anom-subtabs .pill").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        mState.anomalySub = btn.dataset.anom;
        renderAnomalies();
      });
    });
    $("btn-refresh-anomaly")?.addEventListener("click", () => {
      loadAnomalies(true);
      loadSentiment(true);
    });

    // Sectors type tabs + hover lock
    document.querySelectorAll("#sector-type-tabs .pill").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll("#sector-type-tabs .pill").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        mState.sectorType = btn.dataset.btype;
        mState.sectorItems = [];
        mState.sectorSelectedCode = null;
        loadSectors(true);
      });
    });
    $("btn-refresh-sectors")?.addEventListener("click", () => loadSectors(true));
    $("btn-apply-sector-diff")?.addEventListener("click", () => {
      if (mState.sectorPendingData) applySectorsData(mState.sectorPendingData);
    });

    const secBox = $("sectors-board-box");
    secBox?.addEventListener("mouseenter", () => {
      mState.sectorHoverLocked = true;
      $("sector-hover-status").textContent = "鼠标选中 · 排名已锁定";
    });
    secBox?.addEventListener("mouseleave", () => {
      mState.sectorHoverLocked = false;
      if (mState.sectorPendingData) {
        applySectorsData(mState.sectorPendingData);
      } else {
        $("sector-hover-status").textContent = "移入表格自动锁定排名";
      }
    });

    // Sentiment controls (pinned at top of 选股大盘 + merged capital flow in 资金与监管异动)
    $("btn-refresh-sentiment")?.addEventListener("click", () => loadSentiment(true));
    document.querySelectorAll("#flow-period-tabs .pill").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll("#flow-period-tabs .pill").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        mState.flowPeriod = btn.dataset.fperiod;
        renderFlowTables();
      });
    });

    // Multi-board controls
    $("btn-refresh-mb")?.addEventListener("click", () => loadMultiBoard(true));
    $("mb-op")?.addEventListener("change", () => loadMultiBoard(true));
    $("mb-mode")?.addEventListener("change", () => loadMultiBoard(true));
    $("mb-ex-st-bj")?.addEventListener("change", () => loadMultiBoard(true));

    // Alerts form & auto-poll
    $("alert-rule-form")?.addEventListener("submit", (e) => {
      e.preventDefault();
      mState.alertRules.push({
        name: ($("ar-name").value || "自定义买点").trim(),
        min_pct_chg: Number($("ar-min-pct").value),
        max_pct_chg: Number($("ar-max-pct").value),
        max_turnover_rate: Number($("ar-max-tr").value),
        min_amplitude_pct: Number($("ar-min-amp").value),
        min_sector_pct: Number($("ar-min-sec").value),
        max_float_mcap: Number($("ar-max-mcap").value),
      });
      saveStoredRules();
      renderRulesChips();
      evaluateAlerts();
    });
    $("btn-eval-alerts")?.addEventListener("click", evaluateAlerts);
    $("alert-autopoll")?.addEventListener("change", (e) => {
      if (mState.alertTimer) {
        clearInterval(mState.alertTimer);
        mState.alertTimer = null;
      }
      if (e.target.checked) {
        evaluateAlerts();
        mState.alertTimer = setInterval(() => evaluateAlerts(true), 30000);
      }
    });

    // Tab switch hook from app.js
    window.onMzxTabSwitch = (tab) => {
      if (mState.sectorTimer) {
        clearInterval(mState.sectorTimer);
        mState.sectorTimer = null;
      }
      if (tab === "anomaly") {
        loadAnomalies(false);
        loadSentiment(false);
      } else if (tab === "sectors") {
        loadSectors(true);
        mState.sectorTimer = setInterval(() => loadSectors(false), 30000);
      } else if (tab === "multiboard") {
        loadMultiBoard(false);
      } else if (tab === "alerts") {
        evaluateAlerts();
      }
    };

    // 2.4 Pinned homepage sentiment auto-loads immediately on startup
    loadSentiment(false);
  }

  initModules();
})();
