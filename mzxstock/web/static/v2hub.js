/* mzxstock v2 Sprint 1 + Sprint 2 + Sprint 3: 独立「策略中枢 (v2)」控制器
 * - Sprint 1: 「股/金」2x2 象限、9大战法槽位、①龙头首阴三层池 + X3 买前风控
 * - Sprint 2: 盘中5秒三色买点流、Web Audio 红/黄/绿差异音效、浮窗Toast、分时三色带+⚡资金猛拉回看、Webhook配置
 * - Sprint 3: X3 买后持仓跟踪与实时卖出建议 + 15:10 T+1/T+3/T+5 胜率复盘与多维归因看板
 */

(function () {
  const v2State = {
    data: null,
    intradayState: null,
    chartData: null,
    selectedChartSymbol: null,
    selectedChartName: "",
    regimeDays: 5,
    tierFilter: "ALL",
    loading: false,
    seenSignalIds: new Set(),
    pollInitialized: false,
    pollTimer: null,
    posData: null,
    posView: "OPEN",
    analyticsData: null,
    analyticsHorizon: "t3",
  };

  /* ============================================================
     Web Audio API Distinct Chimes for RED / YELLOW / GREEN
     ============================================================ */
  let audioCtx = null;
  function playAlertSound(color) {
    const toggle = $("v2-sound-toggle");
    if (toggle && !toggle.checked) return;
    try {
      const Ctx = window.AudioContext || window.webkitAudioContext;
      if (!Ctx) return;
      if (!audioCtx) audioCtx = new Ctx();
      if (audioCtx.state === "suspended") audioCtx.resume();

      const patterns = {
        RED: [
          { freq: 784, dur: 0.11, delay: 0 },
          { freq: 988, dur: 0.11, delay: 0.13 },
          { freq: 1175, dur: 0.18, delay: 0.26 },
        ],
        YELLOW: [
          { freq: 659, dur: 0.12, delay: 0 },
          { freq: 880, dur: 0.16, delay: 0.15 },
        ],
        GREEN: [{ freq: 587, dur: 0.16, delay: 0 }],
      };
      const notes = patterns[color] || patterns.GREEN;
      const now = audioCtx.currentTime;
      notes.forEach((n) => {
        const osc = audioCtx.createOscillator();
        const gain = audioCtx.createGain();
        osc.type = "sine";
        osc.frequency.setValueAtTime(n.freq, now + n.delay);
        gain.gain.setValueAtTime(0.001, now + n.delay);
        gain.gain.exponentialRampToValueAtTime(0.16, now + n.delay + 0.02);
        gain.gain.exponentialRampToValueAtTime(0.001, now + n.delay + n.dur);
        osc.connect(gain);
        gain.connect(audioCtx.destination);
        osc.start(now + n.delay);
        osc.stop(now + n.delay + n.dur + 0.02);
      });
    } catch (_) {}
  }

  /* ============================================================
     Floating 3-Color Toast Popups
     ============================================================ */
  const COLOR_META = {
    RED: { label: "🔴 红色最佳买点(0轴)", cls: "toast-red" },
    YELLOW: { label: "🟡 黄色次佳买点(1-3%)", cls: "toast-yellow" },
    GREEN: { label: "🟢 绿色基准买点(3-5%)", cls: "toast-green" },
  };

  function showSignalToast(sig) {
    const stack = $("v2-toast-stack");
    if (!stack) return;
    const meta = COLOR_META[sig.color] || COLOR_META.GREEN;
    const card = document.createElement("div");
    card.className = `v2-toast-card ${meta.cls}`;
    const surgeTag = sig.has_surge ? '<span class="v2-surge-pill">⚡ 资金猛拉</span>' : "";
    card.innerHTML = `
      <div class="v2-toast-head">
        <strong>${meta.label}</strong>
        <button type="button" class="v2-toast-close" aria-label="关闭">×</button>
      </div>
      <div class="v2-toast-body">
        <div><strong>${escHtml(sig.name)}</strong> (${escHtml(sig.symbol)}) · 触发价 <strong>${Number(sig.trigger_price || 0).toFixed(2)}</strong> ${surgeTag}</div>
        <div class="muted">${escHtml(sig.trigger_time || "")} · 象限 ${escHtml(sig.quadrant || "--")} · 点击查看分时猛拉图</div>
      </div>
    `;
    card.querySelector(".v2-toast-close").addEventListener("click", (e) => {
      e.stopPropagation();
      card.remove();
    });
    card.addEventListener("click", () => {
      $("tab-v2hub")?.click();
      loadV2IntradayChart(sig.symbol, sig.name);
      card.remove();
    });
    stack.prepend(card);
    setTimeout(() => card.remove(), 12000);
  }

  /* ============================================================
     Sprint 1 Renderers (Regime, 9 Slots, 3-Tier Pool)
     ============================================================ */
  function riskBadgeHtml(cand) {
    const flags = cand.risk_flags || [];
    if (!flags.length) {
      return '<span class="v2-risk-ok" title="未触及严重异动、监管异动或爆量炸板红线">风控通过</span>';
    }
    return flags
      .map((f) => {
        const cls =
          f.severity === "HIGH"
            ? "v2-risk-high"
            : f.severity === "MEDIUM"
            ? "v2-risk-med"
            : "v2-risk-low";
        return `<span class="v2-risk-tag ${cls}" title="${escHtml(f.detail || f.label)}">${escHtml(f.label)}</span>`;
      })
      .join(" ");
  }

  function priceBandsHtml(cand) {
    const lv = cand.price_levels || {};
    if (!lv.red_max) return '<span class="muted">--</span>';
    return `
      <div class="v2-bands-cell" title="以基准价 ${Number(cand.anchor_price || 0).toFixed(2)} 为0%轴测算">
        <span class="v2-band v2-band-red">红 ≤${lv.red_max.toFixed(2)}</span>
        <span class="v2-band v2-band-yellow">黄 ${lv.yellow_min.toFixed(2)}-${lv.yellow_max.toFixed(2)}</span>
        <span class="v2-band v2-band-green">绿 ${lv.green_min.toFixed(2)}-${lv.green_max.toFixed(2)}</span>
      </div>
    `;
  }

  function renderRegime(regime) {
    if (!regime) return;
    const m = regime.metrics || {};
    $("v2-regime-badge").textContent = `${regime.quadrant} · ${regime.quadrant_name}`;
    $("v2-regime-badge").className = `badge ${
      regime.quadrant_tone === "up"
        ? "badge-strong"
        : regime.quadrant_tone === "amber"
        ? "badge-buy"
        : regime.quadrant_tone === "sky"
        ? "badge-cand"
        : "badge-watch"
    }`;
    $("v2-regime-note").textContent = `${regime.quadrant_note}（${regime.mode_note}）`;

    document.querySelectorAll(".v2-q-cell[data-quad]").forEach((cell) => {
      cell.classList.toggle("active", cell.dataset.quad === regime.quadrant);
    });

    const stCls = regime.stock_sign === "+" ? "text-up" : "text-down";
    const capCls = regime.capital_sign === "+" ? "text-up" : "text-down";
    $("v2-stock-metric").innerHTML = `
      <strong class="${stCls}">${regime.stock_sign === "+" ? "多红 (+)" : "多绿 (-)"} · ${regime.stock_score > 0 ? "+" : ""}${Number(regime.stock_score).toFixed(1)}</strong>
      <span class="muted">全市场涨比 ${Number(m.up_ratio_pct ?? 50).toFixed(1)}% · 近${regime.window_days}日上证阳线 ${m.index_up_days ?? 0}/${regime.window_days}天</span>
    `;
    $("v2-capital-metric").innerHTML = `
      <strong class="${capCls}">${regime.capital_sign === "+" ? "流入 (+)" : "流出 (-)"} · ${regime.capital_score > 0 ? "+" : ""}${Number(regime.capital_score).toFixed(1)}</strong>
      <span class="muted">较${regime.window_days}日均量 ${Number(m.turnover_vs_avg_pct ?? 0) >= 0 ? "+" : ""}${Number(m.turnover_vs_avg_pct ?? 0).toFixed(1)}% · 较昨日 ${Number(m.turnover_diff_yi ?? 0) >= 0 ? "+" : ""}${Number(m.turnover_diff_yi ?? 0).toFixed(0)}亿</span>
    `;
  }

  function renderStrategySlots(slots) {
    const el = $("v2-strategy-slots");
    if (!el) return;
    el.innerHTML = (slots || [])
      .map(
        (s) => `
      <div class="v2-slot-chip ${s.enabled ? "enabled" : "pending"}" title="${escHtml(s.brief)} (${escHtml(s.batch)})">
        <span class="v2-slot-name">${escHtml(s.strategy_name)}</span>
        <span class="v2-slot-status">${escHtml(s.status_label)}</span>
      </div>
    `
      )
      .join("");
  }

  function renderTierSection(tierKey, title, desc, list) {
    const badgeCls =
      tierKey === "BUYABLE" ? "badge-strong" : tierKey === "OPTIONAL" ? "badge-buy" : "badge-watch";
    const watchedMap = {};
    (v2State.intradayState?.watched || []).forEach((w) => {
      watchedMap[w.symbol] = w;
    });

    const rowsHtml = list.length
      ? list
          .map((c) => {
            const w = watchedMap[c.symbol];
            const reasonSub = c.ths_reason
              ? `<span class="ths-reason-mini" title="${escHtml(c.ths_reason)}">${escHtml(c.ths_reason)}</span>`
              : "";
            const boostChip = c.sector_boost
              ? `<span class="v2-boost-tag" title="${escHtml(c.sector_boost_reason)}">行业大买</span>`
              : "";
            const surgeBadge =
              w && w.surge_count > 0
                ? `<span class="v2-surge-pill" title="今日已记录 ${w.surge_count} 次资金猛拉 (最近 ${w.last_surge_time})">⚡猛拉×${w.surge_count}</span>`
                : "";
            const consecStr = c.consecutive_limit_ups ? `${c.consecutive_limit_ups}板` : "-";
            const scoreStr = c.score > 0 ? c.score.toFixed(1) : "-";
            const sellTip = c.sell_template?.summary || "";
            const selCls = c.symbol === v2State.selectedChartSymbol ? "selected" : "";
            const livePct = w && w.live_pct_chg !== undefined ? w.live_pct_chg : c.latest_pct_chg;
            const livePx = w && w.live_price !== undefined ? w.live_price : c.latest_close;
            return `
              <tr class="${selCls}" data-v2-sym="${escHtml(c.symbol)}" data-v2-name="${escHtml(c.name)}">
                <td class="muted">#${escHtml(c.hot_rank || "-")}</td>
                <td>
                  <div class="stock-cell">
                    <span class="stock-name">${escHtml(c.name)} ${boostChip} ${surgeBadge}</span>
                    <span class="stock-code">${escHtml(c.symbol)} · ${escHtml(c.sector || "A股")}</span>
                    ${reasonSub}
                  </div>
                </td>
                <td>
                  <div class="stock-cell">
                    <span class="badge ${badgeCls}">${escHtml(c.strategy_name)}</span>
                    <span class="stock-code">${escHtml(c.sub_status)}</span>
                  </div>
                </td>
                <td>${consecStr}</td>
                <td><strong>${scoreStr}</strong></td>
                <td class="hover-cell" data-hover-sym="${escHtml(c.symbol)}" data-hover-name="${escHtml(c.name)}" data-hover-kind="intraday">${fmtPct(livePct)} <span class="muted">(${Number(livePx).toFixed(2)})</span></td>
                <td>${priceBandsHtml(c)}</td>
                <td>${riskBadgeHtml(c)}</td>
                <td class="muted" title="${escHtml(sellTip)}">
                  ${escHtml(c.suggested_position)}
                  <button type="button" class="v2-track-btn" data-track-sym="${escHtml(c.symbol)}" data-track-name="${escHtml(c.name)}" data-track-px="${Number(livePx || 0).toFixed(2)}" title="按当前价加入 X3 买后持仓卖出跟踪">+跟踪</button>
                </td>
              </tr>
            `;
          })
          .join("")
      : `<tr><td colspan="9" class="empty-cell">当前「${escHtml(title)}」分层暂无匹配标的</td></tr>`;

    return `
      <div class="panel-box v2-tier-box v2-tier-${tierKey.toLowerCase()}">
        <div class="panel-header">
          <div class="top-params-title-row">
            <h3>${escHtml(title)}</h3>
            <span class="badge ${badgeCls}">${list.length} 只</span>
            <span class="muted">${escHtml(desc)}</span>
          </div>
        </div>
        <div class="table-wrap full-page-table">
          <table class="data-table">
            <thead>
              <tr>
                <th>人气</th>
                <th>标的 / 归因</th>
                <th>命中战法 &amp; 状态</th>
                <th>连板</th>
                <th>评分</th>
                <th>最新涨跌(现价)</th>
                <th>三色买点参考价 (红/黄/绿)</th>
                <th>X3 买前风险标示</th>
                <th>仓位建议</th>
              </tr>
            </thead>
            <tbody>${rowsHtml}</tbody>
          </table>
        </div>
      </div>
    `;
  }

  function renderV2Hub() {
    const d = v2State.data;
    if (!d) return;

    renderRegime(d.regime);
    renderStrategySlots(d.strategies);

    $("v2-kpi-buyable").textContent = d.counts?.BUYABLE ?? 0;
    $("v2-kpi-optional").textContent = d.counts?.OPTIONAL ?? 0;
    $("v2-kpi-watch").textContent = d.counts?.WATCH ?? 0;
    $("v2-kpi-risk").textContent = d.counts?.HIGH_RISK ?? 0;

    const acc = d.accumulator_stats || {};
    $("v2-meta-info").textContent =
      `${d.hot_source || "实时热榜"} · 更新 ${d.updated_at} · 积累库 ${acc.regime_days || 0}日象限 / ${acc.intraday_signals || 0}买点 / ${acc.surge_events || 0}猛拉`;

    const tiers = d.tiers || {};
    const sections = [];
    if (v2State.tierFilter === "ALL" || v2State.tierFilter === "BUYABLE") {
      sections.push(
        renderTierSection(
          "BUYABLE",
          "① 可买（核心池 · 盘中重点盯盘）",
          "严格命中龙头首阴今日B点，或3板+强龙已进入首阴买点窗口",
          tiers.BUYABLE || []
        )
      );
    }
    if (v2State.tierFilter === "ALL" || v2State.tierFilter === "OPTIONAL") {
      sections.push(
        renderTierSection(
          "OPTIONAL",
          "② 可选（行业共振 / 临近窗口 · 同步盯盘）",
          "差1日达窗口但所属行业/题材大买，或2板连板与主线共振",
          tiers.OPTIONAL || []
        )
      );
    }
    if (v2State.tierFilter === "ALL" || v2State.tierFilter === "WATCH") {
      sections.push(
        renderTierSection(
          "WATCH",
          "③ 观察（跟踪 / 已过滤）",
          "人气热榜其余活跃标的、历史B点或触发风控过滤项",
          tiers.WATCH || []
        )
      );
    }

    const container = $("v2-tiers-container");
    container.innerHTML = sections.join("");
    container.querySelectorAll("tr[data-v2-sym]").forEach((tr) => {
      tr.addEventListener("click", () => {
        loadV2IntradayChart(tr.dataset.v2Sym, tr.dataset.v2Name || "");
      });
    });
    container.querySelectorAll(".v2-track-btn[data-track-sym]").forEach((btn) => {
      btn.addEventListener("click", (e) => {
        e.stopPropagation();
        prefillAndTrackPosition(btn.dataset.trackSym, btn.dataset.trackName, btn.dataset.trackPx);
      });
    });

    // Auto-load first buyable/optional stock's intraday surge review chart
    if (!v2State.selectedChartSymbol) {
      const first = (tiers.BUYABLE || [])[0] || (tiers.OPTIONAL || [])[0] || (tiers.WATCH || [])[0];
      if (first) {
        loadV2IntradayChart(first.symbol, first.name);
      }
    }
  }

  /* ============================================================
     Sprint 2: Live Intraday Signal Feed + 5s Polling
     ============================================================ */
  function renderIntradayState() {
    const st = v2State.intradayState;
    if (!st) return;

    const pill = $("v2-mon-phase-pill");
    const phaseTxt = $("v2-mon-phase-txt");
    if (pill && phaseTxt) {
      pill.classList.toggle("trading", st.phase === "TRADING");
      phaseTxt.textContent = `${st.phase_label} · 盯盘 ${st.watched_count} 股${st.last_poll_at ? ` (${st.last_poll_at})` : ""}`;
    }

    const sigs = st.signals || [];
    const surges = st.surges || [];
    $("v2-signals-count").textContent = `${sigs.length} 条买点`;
    $("v2-watch-summary").textContent =
      `冻结日 ${st.frozen_date || "未冻结"} · 今日记录 ⚡猛拉 ${surges.length} 次 · Webhook ${st.webhook_enabled ? "已开启" : "未开启"}`;

    const listEl = $("v2-signals-list");
    if (!sigs.length) {
      listEl.innerHTML = `<div class="empty-cell">今日暂未触发盘中三色买点（盘中每5秒自动巡检 ${st.watched_count} 只「①可买+②可选」池标的）</div>`;
      return;
    }

    listEl.innerHTML = sigs
      .map((s) => {
        const meta = COLOR_META[s.color] || COLOR_META.GREEN;
        const fillTxt = s.unfillable
          ? '<span class="v2-risk-tag v2-risk-high">涨停买不到</span>'
          : s.sim_fill_price
          ? `<span class="muted">5秒卖一模拟 ${Number(s.sim_fill_price).toFixed(2)}</span>`
          : '<span class="muted">待回填卖一</span>';
        const surgePill = s.has_surge ? '<span class="v2-surge-pill">⚡ 资金猛拉</span>' : "";
        const riskPill = (s.risk_flags || []).length
          ? `<span class="v2-risk-tag v2-risk-med">${escHtml(s.risk_flags[0].label)}</span>`
          : '<span class="v2-risk-ok">风控通过</span>';
        const trackPx = Number(s.sim_fill_price || s.trigger_price || 0).toFixed(2);
        return `
          <div class="v2-sig-item ${meta.cls}" data-sig-sym="${escHtml(s.symbol)}" data-sig-name="${escHtml(s.name)}">
            <div class="v2-sig-top">
              <span class="v2-sig-color">${meta.label}</span>
              <div>
                <span class="muted">${escHtml(s.trigger_time)}</span>
                <button type="button" class="v2-track-btn" data-track-sym="${escHtml(s.symbol)}" data-track-name="${escHtml(s.name)}" data-track-px="${trackPx}" data-track-sigid="${s.id}" data-track-color="${escHtml(s.color || "")}" data-track-quad="${escHtml(s.quadrant || "")}">+跟踪</button>
              </div>
            </div>
            <div class="v2-sig-main">
              <strong>${escHtml(s.name)}</strong> <span class="muted">${escHtml(s.symbol)}</span>
              <span>触发价 <strong>${Number(s.trigger_price).toFixed(2)}</strong></span>
              ${fillTxt}
              ${surgePill}
              ${riskPill}
            </div>
          </div>
        `;
      })
      .join("");

    listEl.querySelectorAll(".v2-sig-item[data-sig-sym]").forEach((row) => {
      row.addEventListener("click", () => {
        loadV2IntradayChart(row.dataset.sigSym, row.dataset.sigName || "");
      });
    });
    listEl.querySelectorAll(".v2-track-btn[data-track-sym]").forEach((btn) => {
      btn.addEventListener("click", (e) => {
        e.stopPropagation();
        prefillAndTrackPosition(
          btn.dataset.trackSym,
          btn.dataset.trackName,
          btn.dataset.trackPx,
          btn.dataset.trackSigid ? Number(btn.dataset.trackSigid) : null,
          btn.dataset.trackColor || "",
          btn.dataset.trackQuad || ""
        );
      });
    });
  }

  async function pollIntradayState() {
    try {
      const res = await fetch("/api/v2/intraday/state");
      if (!res.ok) return;
      const st = await res.json();
      v2State.intradayState = st;

      const sigs = st.signals || [];
      if (!v2State.pollInitialized) {
        sigs.forEach((s) => v2State.seenSignalIds.add(s.id));
        v2State.pollInitialized = true;
      } else {
        // Detect brand-new triggered signals -> play chime + popup toast!
        const fresh = sigs.filter((s) => !v2State.seenSignalIds.has(s.id));
        if (fresh.length) {
          fresh.forEach((s) => {
            v2State.seenSignalIds.add(s.id);
            showSignalToast(s);
          });
          // Play chime of highest priority fresh signal (RED > YELLOW > GREEN)
          const prio = { RED: 3, YELLOW: 2, GREEN: 1 };
          fresh.sort((a, b) => (prio[b.color] || 0) - (prio[a.color] || 0));
          playAlertSound(fresh[0].color);
        }
      }

      renderIntradayState();
      if (v2State.data && $("panel-v2hub")?.classList.contains("active")) {
        renderV2Hub();
      }
    } catch (_) {}
  }

  /* ============================================================
     Sprint 2: Intraday 3-Color Bands + ⚡资金猛拉 Canvas Renderer
     ============================================================ */
  async function loadV2IntradayChart(symbol, name = "") {
    v2State.selectedChartSymbol = symbol;
    v2State.selectedChartName = name || symbol;
    if (v2State.data) renderV2Hub();

    $("v2-chart-title").textContent = `${v2State.selectedChartName} (${symbol}) · 分时三色带 & ⚡资金猛拉`;
    $("v2-chart-meta").textContent = "加载分时与猛拉打点中...";
    const jumpBtn = $("btn-v2-open-kline");
    if (jumpBtn) jumpBtn.classList.remove("hidden");

    try {
      const res = await fetch(`/api/v2/intraday/chart/${encodeURIComponent(symbol)}`);
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      v2State.chartData = await res.json();
      renderV2IntradayChart();
    } catch (err) {
      $("v2-chart-meta").textContent = `分时加载失败：${err.message}`;
    }
  }

  function renderV2IntradayChart() {
    const data = v2State.chartData;
    const canvas = $("v2-intraday-canvas");
    if (!data || !canvas) return;

    const ticks = data.ticks || [];
    const surges = data.surges || [];
    const sigs = data.signals || [];
    const prevClose = Number(data.prev_close || 0);
    const lv = data.price_levels || {};

    $("v2-chart-title").textContent = `${data.name || data.symbol} (${data.symbol}) · 分时三色带 & ⚡资金猛拉`;
    $("v2-chart-meta").textContent = `${data.date || "--"} · 昨收 ${prevClose.toFixed(2)} · 捕获 ⚡猛拉 ${surges.length} 次 · 买点 ${sigs.length} 次`;

    // Render surge chips strip below chart
    const strip = $("v2-surge-tags-list");
    if (strip) {
      if (!surges.length) {
        strip.innerHTML = `<span class="muted">今日暂未检测到符合阈值(1m涨速≥1.2%且放量≥2.2x)的 ⚡资金猛拉脉冲</span>`;
      } else {
        strip.innerHTML =
          '<span class="v2-surge-head">⚡ 资金猛拉留痕：</span>' +
          surges
            .map(
              (s) =>
                `<span class="v2-surge-chip" title="${escHtml(s.surge_type)} · 1m涨速 +${Number(s.speed_1m).toFixed(2)}% · 放量 ${Number(s.vol_ratio_1m).toFixed(1)}x">⚡ ${escHtml(s.event_time)} (${Number(s.pct_chg) >= 0 ? "+" : ""}${Number(s.pct_chg).toFixed(2)}% · +${Number(s.speed_1m).toFixed(1)}%/m · ${Number(s.vol_ratio_1m).toFixed(1)}x)</span>`
            )
            .join("");
      }
    }

    const host = canvas.parentElement;
    const rect = host.getBoundingClientRect();
    const dpr = window.devicePixelRatio || 1;
    const w = Math.max(1, Math.floor(rect.width));
    const h = Math.max(1, Math.floor(rect.height));
    canvas.width = Math.floor(w * dpr);
    canvas.height = Math.floor(h * dpr);
    const ctx = canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);

    if (!ticks.length || prevClose <= 0) {
      ctx.fillStyle = "#64748b";
      ctx.font = "12px sans-serif";
      ctx.fillText("暂无当日分时数据", 16, 28);
      return;
    }

    const padL = 48;
    const padR = 46;
    const padT = 16;
    const padB = 22;
    const volH = Math.floor((h - padT - padB) * 0.22);
    const priceH = h - padT - padB - volH - 8;
    const plotW = w - padL - padR;

    const prices = ticks.map((t) => t.price);
    const allPrices = [...prices, prevClose, lv.red_max || prevClose, lv.green_max || prevClose];
    let maxDev = Math.max(...allPrices.map((p) => Math.abs(p - prevClose)));
    maxDev = Math.max(maxDev * 1.12, prevClose * 0.055);
    const minP = prevClose - maxDev;
    const maxP = prevClose + maxDev;

    const yOfP = (p) => padT + ((maxP - p) / (maxP - minP)) * priceH;
    const xOfI = (i) => padL + (i / Math.max(1, ticks.length - 1)) * plotW;

    // 1. Shaded 3-color buy bands (GREEN 3-5%, YELLOW 1-3%, RED <=+0.5% down to -3%)
    const drawBand = (pHigh, pLow, fill, stroke, label) => {
      const y1 = Math.max(padT, yOfP(pHigh));
      const y2 = Math.min(padT + priceH, yOfP(pLow));
      if (y2 <= y1) return;
      ctx.fillStyle = fill;
      ctx.fillRect(padL, y1, plotW, y2 - y1);
      ctx.strokeStyle = stroke;
      ctx.lineWidth = 0.8;
      ctx.beginPath();
      ctx.moveTo(padL, y1);
      ctx.lineTo(padL + plotW, y1);
      ctx.stroke();
      ctx.fillStyle = stroke;
      ctx.font = "10px monospace";
      ctx.fillText(label, padL + plotW + 4, y1 + 10);
    };
    if (lv.green_max) {
      drawBand(lv.green_max, lv.green_min, "rgba(16,185,129,0.08)", "rgba(16,185,129,0.65)", "绿3-5%");
      drawBand(lv.yellow_max, lv.yellow_min, "rgba(245,158,11,0.09)", "rgba(245,158,11,0.75)", "黄1-3%");
      drawBand(lv.red_max, prevClose * 0.97, "rgba(239,68,68,0.09)", "rgba(239,68,68,0.7)", "红0轴");
    }

    // 2. Zero axis (prev_close)
    const y0 = yOfP(prevClose);
    ctx.save();
    ctx.setLineDash([4, 4]);
    ctx.strokeStyle = "#475569";
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(padL, y0);
    ctx.lineTo(padL + plotW, y0);
    ctx.stroke();
    ctx.restore();

    // Left price axis labels
    ctx.fillStyle = "#94a3b8";
    ctx.font = "10px monospace";
    ctx.fillText(maxP.toFixed(2), 4, padT + 9);
    ctx.fillText(prevClose.toFixed(2), 4, y0 + 3);
    ctx.fillText(minP.toFixed(2), 4, padT + priceH);

    // 3. Volume bars
    const maxV = Math.max(1, ...ticks.map((t) => Number(t.volume || 0)));
    const volTop = padT + priceH + 8;
    const barW = Math.max(1, plotW / ticks.length - 0.5);
    ticks.forEach((t, i) => {
      const vh = (Number(t.volume || 0) / maxV) * volH;
      const up = i === 0 ? t.price >= prevClose : t.price >= ticks[i - 1].price;
      ctx.fillStyle = up ? "rgba(239,68,68,0.5)" : "rgba(16,185,129,0.5)";
      ctx.fillRect(xOfI(i) - barW / 2, volTop + volH - vh, barW, vh);
    });

    // 4. Average price line (VWAP amber)
    ctx.strokeStyle = "#f59e0b";
    ctx.lineWidth = 1.2;
    ctx.beginPath();
    ticks.forEach((t, i) => {
      const x = xOfI(i);
      const y = yOfP(t.avg_price || t.price);
      if (i === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    });
    ctx.stroke();

    // 5. Intraday price line (crisp white)
    ctx.strokeStyle = "#e6edf3";
    ctx.lineWidth = 1.6;
    ctx.beginPath();
    ticks.forEach((t, i) => {
      const x = xOfI(i);
      const y = yOfP(t.price);
      if (i === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    });
    ctx.stroke();

    // 6. Plot ⚡ 资金猛拉 markers!
    const timeToIdx = {};
    ticks.forEach((t, i) => {
      timeToIdx[String(t.time || "").slice(0, 5)] = i;
    });
    surges.forEach((s) => {
      const hm = String(s.event_time || "").slice(0, 5);
      const idx = timeToIdx[hm];
      if (idx === undefined) return;
      const x = xOfI(idx);
      const y = yOfP(ticks[idx].price);
      // Vertical amber highlight line
      ctx.save();
      ctx.strokeStyle = "rgba(251,191,36,0.45)";
      ctx.setLineDash([2, 2]);
      ctx.beginPath();
      ctx.moveTo(x, padT);
      ctx.lineTo(x, padT + priceH);
      ctx.stroke();
      ctx.restore();

      ctx.fillStyle = "#fbbf24";
      ctx.beginPath();
      ctx.arc(x, y, 4.2, 0, Math.PI * 2);
      ctx.fill();
      ctx.font = "bold 10px sans-serif";
      ctx.fillText("⚡猛拉", Math.min(x + 4, padL + plotW - 36), Math.max(padT + 11, y - 6));
    });

    // 7. Plot triggered 3-color signal pins
    const pinColors = { RED: "#ef4444", YELLOW: "#f59e0b", GREEN: "#10b981" };
    sigs.forEach((s) => {
      const hm = String(s.trigger_time || "").slice(0, 5);
      const idx = timeToIdx[hm];
      if (idx === undefined) return;
      const x = xOfI(idx);
      const y = yOfP(s.trigger_price || ticks[idx].price);
      ctx.fillStyle = pinColors[s.color] || "#38bdf8";
      ctx.beginPath();
      ctx.arc(x, y, 5, 0, Math.PI * 2);
      ctx.fill();
      ctx.strokeStyle = "#0b0e14";
      ctx.lineWidth = 1.5;
      ctx.stroke();
    });

    // X-axis time labels
    ctx.fillStyle = "#64748b";
    ctx.font = "10px monospace";
    ctx.fillText(ticks[0].time || "09:30", padL, h - 5);
    ctx.fillText("11:30/13:00", padL + plotW / 2 - 28, h - 5);
    ctx.fillText(ticks[ticks.length - 1].time || "15:00", padL + plotW - 30, h - 5);
  }

  /* ============================================================
     Webhook Config Drawer
     ============================================================ */
  async function loadWebhookConfig() {
    try {
      const res = await fetch("/api/v2/webhook/config");
      if (!res.ok) return;
      const cfg = await res.json();
      $("v2-wh-enabled").checked = Boolean(cfg.enabled);
      $("v2-wh-provider").value = cfg.provider || "feishu";
      $("v2-wh-mincolor").value = cfg.min_color || "YELLOW";
      $("v2-wh-url").value = cfg.url || "";
      $("v2-wh-status").textContent = cfg.enabled && cfg.url ? `已启用 (${cfg.provider})` : "未启用";
    } catch (_) {}
  }

  function readWebhookForm() {
    return {
      enabled: Boolean($("v2-wh-enabled")?.checked),
      provider: $("v2-wh-provider")?.value || "feishu",
      min_color: $("v2-wh-mincolor")?.value || "YELLOW",
      url: ($("v2-wh-url")?.value || "").trim(),
    };
  }

  /* ============================================================
     Sprint 3: X3 Post-Buy Positions & Exit Advisor
     ============================================================ */
  function fmtSignedPct(v) {
    if (v === null || v === undefined || Number.isNaN(Number(v))) return '<span class="muted">--</span>';
    const n = Number(v);
    const cls = n > 0 ? "text-up" : n < 0 ? "text-down" : "muted";
    return `<strong class="${cls}">${n >= 0 ? "+" : ""}${n.toFixed(2)}%</strong>`;
  }

  async function prefillAndTrackPosition(symbol, name, price, signalId = null, color = "", quadrant = "") {
    const px = Number(price || 0);
    if ($("v2-pos-sym")) $("v2-pos-sym").value = symbol || "";
    if ($("v2-pos-name")) $("v2-pos-name").value = name || "";
    if ($("v2-pos-price") && px > 0) $("v2-pos-price").value = px.toFixed(2);
    const msgEl = $("v2-pos-form-msg");

    if (!symbol || px <= 0) {
      $("v2-positions-box")?.scrollIntoView({ behavior: "smooth", block: "nearest" });
      if (msgEl) msgEl.textContent = "已填入代码，请补充买入价后点击加入跟踪";
      return;
    }

    if (msgEl) msgEl.textContent = `正在加入 ${name || symbol} 持仓跟踪...`;
    try {
      const res = await fetch("/api/v2/positions", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          symbol,
          name: name || "",
          buy_price: px,
          buy_date: $("v2-pos-date")?.value || null,
          stop_loss_pct: Number($("v2-pos-sl")?.value || -7.5),
          max_hold_days: Number($("v2-pos-maxd")?.value || 5),
          signal_id: signalId,
          color: color || "",
          quadrant: quadrant || v2State.data?.regime?.quadrant || "",
        }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
      if (msgEl) msgEl.textContent = `已加入 X3 跟踪：${data.name}(${data.symbol}) @ ${px.toFixed(2)}`;
      v2State.posView = "OPEN";
      document.querySelectorAll("#v2-pos-view-tabs .pill").forEach((b) => {
        b.classList.toggle("active", b.dataset.posview === "OPEN");
      });
      await loadV2Positions();
      $("v2-positions-box")?.scrollIntoView({ behavior: "smooth", block: "nearest" });
    } catch (err) {
      if (msgEl) msgEl.textContent = `加入失败：${err.message}`;
    }
  }

  function renderV2Positions() {
    const d = v2State.posData;
    if (!d) return;

    const openList = d.open_positions || [];
    const closedList = d.closed_positions || [];
    $("v2-pos-open-badge").textContent = `持仓 ${openList.length} 只`;
    const alertBadge = $("v2-pos-alert-badge");
    if (alertBadge) {
      if ((d.sell_alert_count || 0) > 0) {
        alertBadge.textContent = `${d.sell_alert_count} 条卖出提醒`;
        alertBadge.classList.remove("hidden");
      } else {
        alertBadge.classList.add("hidden");
      }
    }

    const thead = $("v2-pos-thead");
    const tbody = $("v2-pos-tbody");
    if (!thead || !tbody) return;

    if (v2State.posView === "OPEN") {
      thead.innerHTML = `
        <tr>
          <th>标的 / 买入日</th>
          <th>买入成本</th>
          <th>现价 / 实时盈亏</th>
          <th>持仓天数 / 最高价</th>
          <th>硬止损线</th>
          <th>X3 实时卖出建议（遵循 A 股 T+1）</th>
          <th>操作</th>
        </tr>
      `;
      if (!openList.length) {
        tbody.innerHTML = `<tr><td colspan="7" class="empty-cell">暂无持仓跟踪标的 · 可从上方三层池/买点流一键点「+跟踪」或手动录入</td></tr>`;
        return;
      }
      tbody.innerHTML = openList
        .map((p) => {
          const adv = p.exit_advice || {};
          const sevCls =
            adv.severity === "HIGH"
              ? "v2-exit-high"
              : adv.severity === "MEDIUM"
              ? "v2-exit-med"
              : "v2-exit-ok";
          const curPx = Number(adv.current_price || p.buy_price);
          return `
            <tr data-pos-sym="${escHtml(p.symbol)}" data-pos-name="${escHtml(p.name)}">
              <td>
                <div class="stock-cell">
                  <span class="stock-name">${escHtml(p.name)} <span class="muted">${escHtml(p.symbol)}</span></span>
                  <span class="stock-code">买入 ${escHtml(p.buy_date)}${p.quadrant ? ` · 象限 ${escHtml(p.quadrant)}` : ""}</span>
                </div>
              </td>
              <td class="mono">${Number(p.buy_price).toFixed(2)}</td>
              <td>
                <span class="mono">${curPx.toFixed(2)}</span>
                <div>${fmtSignedPct(adv.pnl_pct)}</div>
              </td>
              <td>
                <span>T+${adv.hold_trading_days ?? 0} / ${p.max_hold_days}日</span>
                <div class="muted">最高 ${Number(adv.peak_price || p.buy_price).toFixed(2)} (${adv.drawdown_from_peak_pct ?? 0}%)</div>
              </td>
              <td class="mono text-down">${Number(adv.stop_loss_price || 0).toFixed(2)} <span class="muted">(${p.stop_loss_pct}%)</span></td>
              <td>
                <div class="v2-exit-cell">
                  <span class="v2-exit-badge ${sevCls}">${escHtml(adv.action_label || "观察")}</span>
                  <span class="v2-exit-reason">${escHtml(adv.reason || "")}</span>
                </div>
              </td>
              <td>
                <div class="v2-pos-actions">
                  <button type="button" class="btn-secondary v2-pos-close-btn" data-pos-id="${p.id}" data-pos-cur="${curPx.toFixed(2)}" data-pos-label="${escHtml(adv.action_label || "手动平仓")}">平仓</button>
                  <button type="button" class="btn-ghost v2-pos-del-btn" data-pos-id="${p.id}">删</button>
                </div>
              </td>
            </tr>
          `;
        })
        .join("");

      tbody.querySelectorAll(".v2-pos-close-btn").forEach((btn) => {
        btn.addEventListener("click", async (e) => {
          e.stopPropagation();
          const posId = Number(btn.dataset.posId);
          const curStr = btn.dataset.posCur || "0";
          const inputPx = window.prompt("请输入平仓成交价（默认当前价）：", curStr);
          if (inputPx === null) return;
          const closePx = Number(inputPx);
          if (!closePx || closePx <= 0) return;
          const reason = window.prompt("平仓原因（如 止盈 / 硬止损 / 炸板兑现）：", btn.dataset.posLabel || "手动平仓") || "手动平仓";
          const res = await fetch(`/api/v2/positions/${posId}/close`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ close_price: closePx, close_reason: reason }),
          });
          if (res.ok) await loadV2Positions();
        });
      });
    } else {
      thead.innerHTML = `
        <tr>
          <th>标的</th>
          <th>买入日 / 成本</th>
          <th>平仓日 / 卖价</th>
          <th>实现盈亏</th>
          <th>期间最高价</th>
          <th>平仓原因</th>
          <th>操作</th>
        </tr>
      `;
      if (!closedList.length) {
        tbody.innerHTML = `<tr><td colspan="7" class="empty-cell">暂无已平仓历史记录</td></tr>`;
        return;
      }
      tbody.innerHTML = closedList
        .map(
          (p) => `
          <tr>
            <td><strong>${escHtml(p.name)}</strong> <span class="muted">${escHtml(p.symbol)}</span></td>
            <td class="mono">${escHtml(p.buy_date)} · ${Number(p.buy_price).toFixed(2)}</td>
            <td class="mono">${escHtml(p.close_date || "--")} · ${p.close_price ? Number(p.close_price).toFixed(2) : "--"}</td>
            <td>${fmtSignedPct(p.realized_pnl_pct)}</td>
            <td class="mono">${Number(p.peak_price || p.buy_price).toFixed(2)}</td>
            <td class="muted">${escHtml(p.close_reason || "手动平仓")}</td>
            <td><button type="button" class="btn-ghost v2-pos-del-btn" data-pos-id="${p.id}">删</button></td>
          </tr>
        `
        )
        .join("");
    }

    tbody.querySelectorAll(".v2-pos-del-btn").forEach((btn) => {
      btn.addEventListener("click", async (e) => {
        e.stopPropagation();
        const posId = Number(btn.dataset.posId);
        const res = await fetch(`/api/v2/positions/${posId}`, { method: "DELETE" });
        if (res.ok) await loadV2Positions();
      });
    });

    tbody.querySelectorAll("tr[data-pos-sym]").forEach((tr) => {
      tr.addEventListener("click", () => {
        loadV2IntradayChart(tr.dataset.posSym, tr.dataset.posName || "");
      });
    });
  }

  async function loadV2Positions() {
    try {
      const res = await fetch("/api/v2/positions");
      if (!res.ok) return;
      v2State.posData = await res.json();
      renderV2Positions();
    } catch (_) {}
  }

  /* ============================================================
     Sprint 3: Post-Close T+1/T+3/T+5 Win-Rate Attribution Dashboard
     ============================================================ */
  function renderSliceTable(title, rows) {
    const body = (rows || [])
      .map((r) => {
        const wr = r.win_rate_pct !== null && r.win_rate_pct !== undefined ? `${r.win_rate_pct.toFixed(1)}%` : "--";
        const pl = r.profit_loss_ratio !== null && r.profit_loss_ratio !== undefined ? r.profit_loss_ratio.toFixed(2) : "--";
        return `
          <tr>
            <td>${escHtml(r.label)}</td>
            <td class="mono">${r.count}</td>
            <td class="mono"><strong>${wr}</strong></td>
            <td>${fmtSignedPct(r.avg_ret_pct)}</td>
            <td class="mono">${pl}</td>
          </tr>
        `;
      })
      .join("");
    return `
      <div class="v2-slice-card">
        <h4>${escHtml(title)}</h4>
        <table class="v2-slice-table">
          <thead>
            <tr><th>维度切片</th><th>样本</th><th>胜率</th><th>均收益</th><th>盈亏比</th></tr>
          </thead>
          <tbody>${body}</tbody>
        </table>
      </div>
    `;
  }

  function renderV2Analytics() {
    const d = v2State.analyticsData;
    if (!d) return;
    const ov = d.overall || {};
    const hUpper = (d.horizon || "t3").toUpperCase().replace("T", "T+");

    $("v2-an-h-lbl").textContent = hUpper;
    $("v2-an-meta").textContent =
      `近 ${d.days || 90} 天实盘信号 · 最近自动结算 ${d.last_settled_date || "待15:10执行"} · 按5秒卖一模拟价计算（无未来函数）`;

    $("v2-an-kpi-count").textContent = `${ov.count ?? 0} / ${ov.total_signals ?? 0}`;
    $("v2-an-kpi-unfill").textContent = `待结算 ${ov.pending_count ?? 0} · 涨停买不到剔除 ${ov.unfillable_count ?? 0} 条`;
    $("v2-an-kpi-wr").textContent = ov.win_rate_pct !== null && ov.win_rate_pct !== undefined ? `${ov.win_rate_pct.toFixed(1)}%` : "--";
    $("v2-an-kpi-wins").textContent = `盈利 ${ov.wins ?? 0} / ${ov.count ?? 0} 笔`;
    $("v2-an-kpi-ret").innerHTML = ov.avg_ret_pct !== null && ov.avg_ret_pct !== undefined ? fmtSignedPct(ov.avg_ret_pct) : "--";
    $("v2-an-kpi-pl").textContent = `盈亏比 ${ov.profit_loss_ratio !== null && ov.profit_loss_ratio !== undefined ? ov.profit_loss_ratio.toFixed(2) : "--"}`;
    $("v2-an-kpi-mfe").innerHTML = ov.avg_max_gain_pct !== null && ov.avg_max_gain_pct !== undefined ? fmtSignedPct(ov.avg_max_gain_pct) : "--";
    $("v2-an-kpi-mdd").textContent = `5日均最大回撤 ${ov.avg_max_dd_pct !== null && ov.avg_max_dd_pct !== undefined ? `${ov.avg_max_dd_pct.toFixed(2)}%` : "--"}`;

    // Tuning advice cards
    const advEl = $("v2-an-advice");
    if (advEl) {
      advEl.innerHTML = (d.tuning_advice || [])
        .map((a) => {
          const cls =
            a.level === "SUGGEST"
              ? "advice-suggest"
              : a.level === "WARN"
              ? "advice-warn"
              : a.level === "OK"
              ? "advice-ok"
              : "";
          return `
            <div class="v2-advice-card ${cls}">
              <strong>${escHtml(a.title)}</strong>
              <span class="muted">${escHtml(a.detail)}</span>
            </div>
          `;
        })
        .join("");
    }

    // 4-Dimensional Slices Grid
    const slices = d.slices || {};
    const slicesEl = $("v2-an-slices");
    if (slicesEl) {
      slicesEl.innerHTML = [
        renderSliceTable("1. 按红 / 黄 / 绿三色买点档位", slices.by_color),
        renderSliceTable("2. 按有无 ⚡ 资金猛拉共振", slices.by_surge),
        renderSliceTable("3. 按「股 / 金」2×2 市场象限", slices.by_quadrant),
        renderSliceTable("4. 按 X1 分层（①可买 vs ②可选）", slices.by_tier),
      ].join("");
    }

    // Recent Signal Ledger
    const ledgerEl = $("v2-an-ledger-tbody");
    const recent = d.recent_signals || [];
    if (ledgerEl) {
      if (!recent.length) {
        ledgerEl.innerHTML = `<tr><td colspan="9" class="empty-cell">暂无已记录信号，盘中触发三色买点后将自动沉淀至此并每日 15:10 结算</td></tr>`;
      } else {
        ledgerEl.innerHTML = recent
          .map((s) => {
            const meta = COLOR_META[s.color] || COLOR_META.GREEN;
            const surge = s.has_surge ? '<span class="v2-surge-pill">⚡猛拉</span>' : "";
            const fillPart = s.unfillable
              ? '<span class="v2-risk-tag v2-risk-high">买不到</span>'
              : s.sim_fill_price
              ? `${Number(s.sim_fill_price).toFixed(2)}`
              : "待回填";
            const mfeMdd =
              s.max_gain_t5 !== null && s.max_gain_t5 !== undefined
                ? `${fmtSignedPct(s.max_gain_t5)} / ${fmtSignedPct(s.max_dd_t5)}`
                : '<span class="muted">待结算</span>';
            return `
              <tr>
                <td class="mono muted">${escHtml(s.date)} ${escHtml(s.trigger_time)}</td>
                <td><strong>${escHtml(s.name)}</strong> <span class="muted">${escHtml(s.symbol)}</span></td>
                <td><span>${meta.label.split(" ")[0]} ${escHtml(s.color)}</span> ${surge}</td>
                <td class="mono">${escHtml(s.quadrant || "--")}</td>
                <td class="mono">${Number(s.trigger_price).toFixed(2)} → ${fillPart}</td>
                <td>${s.unfillable ? '<span class="muted">剔除</span>' : fmtSignedPct(s.ret_t1)}</td>
                <td>${s.unfillable ? '<span class="muted">剔除</span>' : fmtSignedPct(s.ret_t3)}</td>
                <td>${s.unfillable ? '<span class="muted">剔除</span>' : fmtSignedPct(s.ret_t5)}</td>
                <td>${s.unfillable ? '<span class="muted">--</span>' : mfeMdd}</td>
              </tr>
            `;
          })
          .join("");
      }
    }
  }

  async function loadV2Analytics() {
    try {
      const res = await fetch(`/api/v2/analytics?horizon=${encodeURIComponent(v2State.analyticsHorizon)}&days=90`);
      if (!res.ok) return;
      v2State.analyticsData = await res.json();
      renderV2Analytics();
    } catch (_) {}
  }

  /* ============================================================
     Hub Loader + Event Wiring
     ============================================================ */
  async function loadV2Hub(force = false) {
    if (v2State.loading) return;
    if (v2State.data && !force) {
      renderV2Hub();
      return;
    }
    v2State.loading = true;
    $("v2-tiers-container").innerHTML =
      `<div class="panel-box"><div class="empty-cell">正在运行 ①龙头首阴插件、计算「股/金」2×2象限与 X3 买前风控...</div></div>`;
    try {
      const strategy = typeof readStrategyParams === "function" ? readStrategyParams() : {};
      const res = await fetch("/api/v2/hub", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          source: "live",
          regime_days: v2State.regimeDays,
          strategy,
        }),
      });
      if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        throw new Error(err.detail || `HTTP ${res.status}`);
      }
      v2State.data = await res.json();
      renderV2Hub();
      pollIntradayState();
      loadV2Positions();
      loadV2Analytics();
    } catch (err) {
      $("v2-tiers-container").innerHTML =
        `<div class="panel-box"><div class="empty-cell">策略中枢加载失败：${escHtml(err.message)}</div></div>`;
    } finally {
      v2State.loading = false;
    }
  }

  function initV2Hub() {
    // Default buy_date input to today (local CST-safe ISO date)
    const dateInput = $("v2-pos-date");
    if (dateInput && !dateInput.value) {
      dateInput.value = new Date().toISOString().slice(0, 10);
    }

    $("tab-v2hub")?.addEventListener("click", () => {
      loadV2Hub(false);
      pollIntradayState();
      loadV2Positions();
      loadV2Analytics();
    });
    $("btn-refresh-v2hub")?.addEventListener("click", () => loadV2Hub(true));

    $("btn-v2-freeze")?.addEventListener("click", async () => {
      const btn = $("btn-v2-freeze");
      if (btn) btn.disabled = true;
      try {
        const strategy = typeof readStrategyParams === "function" ? readStrategyParams() : {};
        const res = await fetch("/api/v2/intraday/freeze", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ source: "live", regime_days: v2State.regimeDays, strategy }),
        });
        if (res.ok) {
          v2State.intradayState = await res.json();
          renderIntradayState();
          loadV2Hub(true);
        }
      } finally {
        if (btn) btn.disabled = false;
      }
    });

    $("btn-v2-test-sound")?.addEventListener("click", () => {
      playAlertSound("RED");
    });

    $("btn-v2-webhook-toggle")?.addEventListener("click", () => {
      const drawer = $("v2-webhook-drawer");
      if (!drawer) return;
      const nowVisible = !drawer.classList.toggle("hidden");
      if (nowVisible) loadWebhookConfig();
    });

    $("v2-wh-form")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      $("v2-wh-status").textContent = "保存中...";
      try {
        const res = await fetch("/api/v2/webhook/config", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(readWebhookForm()),
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
        $("v2-wh-status").textContent = data.enabled && data.url ? `已保存并启用 (${data.provider})` : "已保存(未启用)";
        pollIntradayState();
      } catch (err) {
        $("v2-wh-status").textContent = `保存失败：${err.message}`;
      }
    });

    $("btn-v2-wh-test")?.addEventListener("click", async () => {
      $("v2-wh-status").textContent = "正在发送测试消息...";
      try {
        const res = await fetch("/api/v2/webhook/test", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(readWebhookForm()),
        });
        const data = await res.json();
        $("v2-wh-status").textContent = data.detail || (data.ok ? "发送成功" : "发送失败");
      } catch (err) {
        $("v2-wh-status").textContent = `测试失败：${err.message}`;
      }
    });

    $("btn-v2-open-kline")?.addEventListener("click", () => {
      if (v2State.selectedChartSymbol && typeof window.openStockInScreener === "function") {
        window.openStockInScreener(v2State.selectedChartSymbol, v2State.selectedChartName);
      }
    });

    document.querySelectorAll("#v2-regime-days-tabs .pill").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll("#v2-regime-days-tabs .pill").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        v2State.regimeDays = Number(btn.dataset.rdays) === 3 ? 3 : 5;
        loadV2Hub(true);
      });
    });

    document.querySelectorAll("#v2-tier-filter-pills .pill").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll("#v2-tier-filter-pills .pill").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        v2State.tierFilter = btn.dataset.v2tier || "ALL";
        renderV2Hub();
      });
    });

    // Sprint 3: X3 Positions & Exit Advisor controls
    $("v2-pos-form")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const sym = ($("v2-pos-sym")?.value || "").trim();
      const name = ($("v2-pos-name")?.value || "").trim();
      const px = Number($("v2-pos-price")?.value || 0);
      await prefillAndTrackPosition(sym, name, px);
    });

    $("btn-v2-refresh-pos")?.addEventListener("click", () => loadV2Positions());

    document.querySelectorAll("#v2-pos-view-tabs .pill").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll("#v2-pos-view-tabs .pill").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        v2State.posView = btn.dataset.posview || "OPEN";
        renderV2Positions();
      });
    });

    // Sprint 3: Win-Rate Settlement & Horizon Switcher
    document.querySelectorAll("#v2-an-horizon-tabs .pill").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll("#v2-an-horizon-tabs .pill").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        v2State.analyticsHorizon = btn.dataset.horizon || "t3";
        loadV2Analytics();
      });
    });

    $("btn-v2-run-settle")?.addEventListener("click", async () => {
      const btn = $("btn-v2-run-settle");
      if (btn) btn.disabled = true;
      $("v2-an-meta").textContent = "正在拉取收盘日K并结算历史三色买点...";
      try {
        const res = await fetch("/api/v2/settlement/run", { method: "POST" });
        const d = await res.json();
        await loadV2Analytics();
        if (res.ok) {
          $("v2-an-meta").textContent =
            `结算完成 (${d.updated_at})：检查 ${d.checked} 条，更新 ${d.updated} 条，完全结清 ${d.fully_settled} 条（剔除买不到 ${d.unfillable_skipped} 条）`;
        }
      } finally {
        if (btn) btn.disabled = false;
      }
    });

    window.addEventListener("resize", () => {
      if (v2State.chartData && $("panel-v2hub")?.classList.contains("active")) {
        renderV2IntradayChart();
      }
    });

    // Start gentle 5s frontend polling for live intraday toast alerts & signal stream
    pollIntradayState();
    v2State.pollTimer = setInterval(pollIntradayState, 5000);
  }

  initV2Hub();
})();
