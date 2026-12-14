/* Package C Controllers:
 * 1) 策略中枢 MVP: 10模型并行唱票 Top 5 (X/10 票数 + 推荐模型与理由)
 * 2) AI 虚拟操盘与每日操盘日报 (各策略虚拟买卖/浮盈/胜率落库复盘)
 * 3) 策略逻辑页签: 36 套完整战法知识库目录 (分类筛选)
 */
(function () {
  function renderVotingPanel(data) {
    const meta = $("v2-vote-meta");
    const tbody = $("v2-vote-tbody");
    const modelsStrip = $("v2-vote-models-strip");
    if (!tbody) return;
    if (!data || !data.top5) {
      tbody.innerHTML = `<tr><td colspan="6" class="empty-cell">暂无唱票记录 · 点击「立即10模型唱票」并行运行选股智脑</td></tr>`;
      return;
    }
    if (meta) {
      meta.textContent = `${data.trade_date} ${data.run_time} · 扫描 ${data.scanned_count} 股 · ${data.mode || "等权唱票制"} · 共 ${data.all_voted_count || 0} 股获票`;
    }
    if (modelsStrip && data.models) {
      modelsStrip.innerHTML = data.models
        .map(
          (m) => `
        <span class="v2-model-pill ${m.hit_total > 0 ? "active" : ""}" title="${escHtml(m.category)}">
          ${escHtml(m.model_name)} <strong>${m.hit_total}</strong>
        </span>
      `
        )
        .join("");
    }
    if (!data.top5.length) {
      tbody.innerHTML = `<tr><td colspan="6" class="empty-cell">当前扫描池暂无被模型提名的有效标的</td></tr>`;
      return;
    }
    tbody.innerHTML = data.top5
      .map(
        (x, i) => `
      <tr data-vote-sym="${escHtml(x.symbol)}" data-vote-name="${escHtml(x.name)}">
        <td><strong>#${i + 1}</strong></td>
        <td>
          <div class="stock-cell">
            <span class="stock-name">${escHtml(x.name)}</span>
            <span class="stock-code">${escHtml(x.symbol)} · ${escHtml(x.sector || "A股")}</span>
          </div>
        </td>
        <td><span class="badge badge-strong">${escHtml(x.votes_label)} 票</span> <span class="muted">均分 ${x.avg_score}</span></td>
        <td class="hover-cell" data-hover-sym="${escHtml(x.symbol)}" data-hover-name="${escHtml(x.name)}" data-hover-kind="intraday">${fmtPct(x.pct_chg)} <span class="muted">(${Number(x.close).toFixed(2)})</span></td>
        <td>${(x.nominations || []).map((n) => `<span class="badge badge-buy" style="margin:1px 2px;">${escHtml(n.model_name)}</span>`).join("")}</td>
        <td class="muted" style="white-space:normal;max-width:340px;">${escHtml(x.summary_reason || "")}</td>
      </tr>
    `
      )
      .join("");

    tbody.querySelectorAll("tr[data-vote-sym]").forEach((tr) => {
      tr.addEventListener("click", () => {
        if (typeof window.openStockInScreener === "function") {
          window.openStockInScreener(tr.dataset.voteSym, tr.dataset.voteName || "");
        }
      });
    });
  }

  async function loadLatestVoting() {
    try {
      const res = await fetch("/api/v2/voting/latest");
      if (!res.ok) return;
      const d = await res.json();
      if (d.latest) renderVotingPanel(d.latest);
    } catch (_) {}
  }

  async function runVotingNow() {
    const btn = $("btn-v2-run-vote");
    if (btn) btn.disabled = true;
    $("v2-vote-meta").textContent = "10 个量化模型并行运行唱票中...";
    try {
      const strategy = typeof readStrategyParams === "function" ? readStrategyParams() : {};
      const res = await fetch("/api/v2/voting/run", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ source: "live", strategy }),
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const d = await res.json();
      renderVotingPanel(d);
    } catch (err) {
      $("v2-vote-meta").textContent = `唱票失败：${err.message}`;
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  /* ============================================================
     AI Virtual Paper Trading & Daily Report
     ============================================================ */
  function renderPaperPanel(payload) {
    const rep = payload?.latest || payload?.report;
    const meta = $("v2-paper-meta");
    const sbBody = $("v2-paper-sb-tbody");
    const trBody = $("v2-paper-trades-tbody");
    if (!sbBody || !trBody) return;
    if (!rep) {
      sbBody.innerHTML = `<tr><td colspan="7" class="empty-cell">暂无 AI 虚拟操盘日报 · 点击「运行今日 AI 模拟操盘」自动建仓/轮动并生成日报</td></tr>`;
      trBody.innerHTML = `<tr><td colspan="7" class="empty-cell">暂无 AI 虚拟买卖记录</td></tr>`;
      return;
    }
    if (meta) {
      meta.textContent = `操盘日报 ${rep.trade_date} (${rep.generated_at}) · 今日虚拟买 ${rep.today_buys_count} 笔 / 卖 ${rep.today_sells_count} 笔 · 当前虚拟在仓 ${rep.open_total} 笔`;
    }
    sbBody.innerHTML = (rep.scoreboard || [])
      .map(
        (s) => `
      <tr>
        <td><strong>${escHtml(s.strategy_name)}</strong></td>
        <td class="mono">${s.open_count} / 3</td>
        <td class="mono">${s.closed_count}</td>
        <td class="mono">${s.win_rate_pct !== null && s.win_rate_pct !== undefined ? s.win_rate_pct.toFixed(1) + "%" : "--"}</td>
        <td>${fmtPct(s.avg_realized_pnl_pct || 0)}</td>
        <td>${fmtPct(s.avg_unrealized_pnl_pct || 0)}</td>
        <td class="muted">买 ${s.today_buys} / 卖 ${s.today_sells}</td>
      </tr>
    `
      )
      .join("");

    const allTrades = [...(payload.open_trades || []), ...(payload.closed_trades || [])].slice(0, 25);
    if (!allTrades.length) {
      trBody.innerHTML = `<tr><td colspan="7" class="empty-cell">暂无虚拟成交记录</td></tr>`;
      return;
    }
    trBody.innerHTML = allTrades
      .map((t) => {
        const isOpen = t.status === "OPEN";
        const pnl = isOpen ? t.unrealized_pnl_pct : t.pnl_pct;
        return `
          <tr>
            <td><span class="badge ${isOpen ? "badge-buy" : "badge-watch"}">${isOpen ? "虚拟持仓" : "已平仓"}</span></td>
            <td>${escHtml(t.strategy_name)}</td>
            <td><strong>${escHtml(t.name)}</strong> <span class="muted">${escHtml(t.symbol)}</span></td>
            <td class="mono">${escHtml(t.buy_date)} @ ${Number(t.buy_price).toFixed(2)}</td>
            <td class="mono">${isOpen ? `现 ${Number(t.last_price || t.buy_price).toFixed(2)} (T+${t.hold_days || 0})` : `${escHtml(t.sell_date || "")} @ ${Number(t.sell_price || 0).toFixed(2)}`}</td>
            <td>${fmtPct(pnl || 0)}</td>
            <td class="muted">${escHtml(isOpen ? t.buy_reason : t.sell_reason || "")}</td>
          </tr>
        `;
      })
      .join("");
  }

  async function loadPaperReports() {
    try {
      const res = await fetch("/api/v2/paper/reports");
      if (!res.ok) return;
      renderPaperPanel(await res.json());
    } catch (_) {}
  }

  async function runPaperCycleNow() {
    const btn = $("btn-v2-run-paper");
    if (btn) btn.disabled = true;
    $("v2-paper-meta").textContent = "AI 正在执行 10 策略虚拟买入 / 止盈止损轮动并生成今日操盘日报...";
    try {
      const strategy = typeof readStrategyParams === "function" ? readStrategyParams() : {};
      const res = await fetch("/api/v2/paper/run", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ source: "live", strategy }),
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const d = await res.json();
      if (d.voting) renderVotingPanel(d.voting);
      renderPaperPanel(d);
    } catch (err) {
      $("v2-paper-meta").textContent = `AI 模拟操盘失败：${err.message}`;
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  /* ============================================================
     36-Strategy Knowledge Catalog in 「策略逻辑」
     ============================================================ */
  let catalogItems = [];
  let catalogCat = "ALL";

  function renderCatalog() {
    const tbody = $("spec-catalog-tbody");
    const pills = $("spec-cat-pills");
    if (!tbody || !catalogItems.length) return;

    if (pills && !pills.dataset.built) {
      const cats = ["ALL", ...new Set(catalogItems.map((x) => x.category))];
      pills.innerHTML = cats
        .map((c) => `<button class="pill ${c === "ALL" ? "active" : ""}" data-scat="${escHtml(c)}">${c === "ALL" ? `全部 (${catalogItems.length})` : escHtml(c)}</button>`)
        .join("");
      pills.dataset.built = "1";
      pills.querySelectorAll(".pill").forEach((b) => {
        b.addEventListener("click", () => {
          pills.querySelectorAll(".pill").forEach((x) => x.classList.remove("active"));
          b.classList.add("active");
          catalogCat = b.dataset.scat || "ALL";
          renderCatalog();
        });
      });
    }

    const list = catalogCat === "ALL" ? catalogItems : catalogItems.filter((x) => x.category === catalogCat);
    tbody.innerHTML = list
      .map((x) => {
        const stCls = x.status.includes("已") ? "badge-strong" : x.status.includes("联动") ? "badge-buy" : "badge-watch";
        return `
          <tr>
            <td class="muted">${escHtml(x.category)}</td>
            <td><strong>${escHtml(x.name)}</strong></td>
            <td><span class="badge ${stCls}">${escHtml(x.status)}</span></td>
            <td>${escHtml(x.logic)}</td>
            <td class="muted">${escHtml(x.cycle)}</td>
            <td class="muted">${escHtml(x.risk)}</td>
          </tr>
        `;
      })
      .join("");
  }

  async function loadCatalog() {
    if (catalogItems.length) {
      renderCatalog();
      return;
    }
    try {
      const res = await fetch("/api/strategies/catalog");
      if (!res.ok) return;
      const d = await res.json();
      catalogItems = d.items || [];
      renderCatalog();
    } catch (_) {}
  }

  function initPackageC() {
    $("btn-v2-run-vote")?.addEventListener("click", runVotingNow);
    $("btn-v2-run-paper")?.addEventListener("click", runPaperCycleNow);
    $("tab-v2hub")?.addEventListener("click", () => {
      loadLatestVoting();
      loadPaperReports();
    });
    $("tab-spec")?.addEventListener("click", loadCatalog);
  }

  initPackageC();
})();
