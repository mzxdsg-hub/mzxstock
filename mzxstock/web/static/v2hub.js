/* mzxstock v2 Sprint 1: 独立「策略中枢 (v2)」控制器
 * - 「股/金」2x2 象限可视化（仅展示与积累打标，暂不拦截）
 * - 9大战法插件槽位（首期实装 ①龙头首阴，②~⑨预留）
 * - 常驻日维三层池：①可买 / ②可选 / ③观察 + 三色参考价位 + X3 买前风险标签
 */

(function () {
  const v2State = {
    data: null,
    regimeDays: 5,
    tierFilter: "ALL",
    loading: false,
  };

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

    // Highlight active quadrant cell in 2x2 matrix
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
    const rowsHtml = list.length
      ? list
          .map((c) => {
            const reasonSub = c.ths_reason
              ? `<span class="ths-reason-mini" title="${escHtml(c.ths_reason)}">${escHtml(c.ths_reason)}</span>`
              : "";
            const boostChip = c.sector_boost
              ? `<span class="v2-boost-tag" title="${escHtml(c.sector_boost_reason)}">行业大买</span>`
              : "";
            const consecStr = c.consecutive_limit_ups ? `${c.consecutive_limit_ups}板` : "-";
            const scoreStr = c.score > 0 ? c.score.toFixed(1) : "-";
            const sellTip = c.sell_template?.summary || "";
            return `
              <tr data-open-sym="${escHtml(c.symbol)}" data-open-name="${escHtml(c.name)}">
                <td class="muted">#${escHtml(c.hot_rank || "-")}</td>
                <td>
                  <div class="stock-cell">
                    <span class="stock-name">${escHtml(c.name)} ${boostChip}</span>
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
                <td>${fmtPct(c.latest_pct_chg)} <span class="muted">(${c.latest_close.toFixed(2)})</span></td>
                <td>${priceBandsHtml(c)}</td>
                <td>${riskBadgeHtml(c)}</td>
                <td class="muted" title="${escHtml(sellTip)}">${escHtml(c.suggested_position)}</td>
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
      `${d.hot_source || "实时热榜"} · 更新 ${d.updated_at} · SQLite积累库已沉淀 ${acc.regime_days || 0} 日象限 / ${acc.pool_snapshots || 0} 条池快照`;

    const tiers = d.tiers || {};
    const sections = [];
    if (v2State.tierFilter === "ALL" || v2State.tierFilter === "BUYABLE") {
      sections.push(
        renderTierSection(
          "BUYABLE",
          "① 可买（核心池）",
          "严格命中龙头首阴今日B点，或3板+强龙已进入首阴买点窗口，Sprint 2 将作为盘中重点盯盘对象",
          tiers.BUYABLE || []
        )
      );
    }
    if (v2State.tierFilter === "ALL" || v2State.tierFilter === "OPTIONAL") {
      sections.push(
        renderTierSection(
          "OPTIONAL",
          "② 可选（行业共振 / 临近窗口）",
          "差1日达窗口但所属行业/题材大买，或2板连板与主线共振，可结合盘中承接择优低吸",
          tiers.OPTIONAL || []
        )
      );
    }
    if (v2State.tierFilter === "ALL" || v2State.tierFilter === "WATCH") {
      sections.push(
        renderTierSection(
          "WATCH",
          "③ 观察（跟踪 / 已过滤）",
          "人气热榜其余活跃标的、历史B点或触发风控过滤项（附带X3风险标示，方便复盘核对）",
          tiers.WATCH || []
        )
      );
    }

    const container = $("v2-tiers-container");
    container.innerHTML = sections.join("");
    container.querySelectorAll("tr[data-open-sym]").forEach((tr) => {
      tr.addEventListener("click", () => {
        if (typeof window.openStockInScreener === "function") {
          window.openStockInScreener(tr.dataset.openSym, tr.dataset.openName || "");
        }
      });
    });
  }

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
    } catch (err) {
      $("v2-tiers-container").innerHTML =
        `<div class="panel-box"><div class="empty-cell">策略中枢加载失败：${escHtml(err.message)}</div></div>`;
    } finally {
      v2State.loading = false;
    }
  }

  function initV2Hub() {
    $("tab-v2hub")?.addEventListener("click", () => loadV2Hub(false));
    $("btn-refresh-v2hub")?.addEventListener("click", () => loadV2Hub(true));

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
  }

  initV2Hub();
})();
