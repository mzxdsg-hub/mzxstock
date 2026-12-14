/* Package D Controllers:
 * 1) 首页滚动快讯条 (#home-news-ticker) — 位于人气龙虎扫描池正上方
 * 2) 今日新闻 (#panel-news) — 4层引擎(持仓/热股匹配 + P0/P1/P2分级 + 去重频控 + 自定义偏好)
 * 3) 每日复盘 (#panel-review) — 策略维度(应买未买/应卖未卖) + 今日大盘/行业/龙头整体复盘
 */
(function () {
  let newsPayload = null;
  let newsFilter = "ALL";
  let tickerItems = [];
  let tickerIdx = 0;
  let tickerTimer = null;
  let tickerPaused = false;

  function levelBadgeHtml(level) {
    if (level === "P0") return `<span class="badge news-lvl-p0">P0 紧急</span>`;
    if (level === "P1") return `<span class="badge news-lvl-p1">P1 重要</span>`;
    return `<span class="badge news-lvl-p2">P2 普通</span>`;
  }

  function sentimentBadgeHtml(sent) {
    if (sent === "利好") return `<span class="news-sent-pos">利好</span>`;
    if (sent === "利空") return `<span class="news-sent-neg">利空</span>`;
    return `<span class="news-sent-neu">中性</span>`;
  }

  function renderTickerSlide() {
    const headlineEl = $("ticker-headline");
    const lvlEl = $("ticker-level-badge");
    const sentEl = $("ticker-sent-badge");
    const matchEl = $("ticker-match-badge");
    const timeEl = $("ticker-time");
    const cntEl = $("ticker-counter");
    if (!headlineEl) return;

    if (!tickerItems.length) {
      if (lvlEl) {
        lvlEl.className = "badge badge-watch";
        lvlEl.textContent = "快讯";
      }
      if (sentEl) sentEl.innerHTML = "";
      if (matchEl) matchEl.classList.add("hidden");
      headlineEl.textContent = "暂无可展示快讯 · 点击右侧「刷新」拉取最新 7×24 快讯";
      if (timeEl) timeEl.textContent = "--:--";
      if (cntEl) cntEl.textContent = "0/0";
      return;
    }

    const idx = ((tickerIdx % tickerItems.length) + tickerItems.length) % tickerItems.length;
    tickerIdx = idx;
    const it = tickerItems[idx];

    if (lvlEl) {
      lvlEl.className = `badge ${it.level === "P0" ? "news-lvl-p0" : it.level === "P1" ? "news-lvl-p1" : "news-lvl-p2"}`;
      lvlEl.textContent = it.level === "P0" ? "P0 紧急" : it.level === "P1" ? "P1 重要" : "P2 普通";
    }
    if (sentEl) sentEl.innerHTML = sentimentBadgeHtml(it.sentiment);
    if (matchEl) {
      if (it.matched_stocks && it.matched_stocks.length) {
        const s = it.matched_stocks[0];
        matchEl.textContent = `${s.group === "我的持仓" ? "持仓" : "热股"}·${s.name}`;
        matchEl.classList.remove("hidden");
      } else if (it.matched_industries && it.matched_industries.length) {
        matchEl.textContent = `行业·${it.matched_industries[0]}`;
        matchEl.classList.remove("hidden");
      } else if (it.matched_keywords && it.matched_keywords.length) {
        matchEl.textContent = `追踪·${it.matched_keywords[0]}`;
        matchEl.classList.remove("hidden");
      } else {
        matchEl.classList.add("hidden");
      }
    }

    headlineEl.textContent = it.title || it.digest || "";
    const hhmm = (it.time || "").slice(11, 16) || (it.time || "").slice(0, 5) || "--:--";
    if (timeEl) timeEl.textContent = hhmm;
    if (cntEl) cntEl.textContent = `${idx + 1}/${tickerItems.length}`;
  }

  function startTickerLoop() {
    if (tickerTimer) clearInterval(tickerTimer);
    tickerTimer = setInterval(() => {
      if (!tickerPaused && tickerItems.length > 1) {
        tickerIdx = (tickerIdx + 1) % tickerItems.length;
        renderTickerSlide();
      }
    }, 6000);
  }

  function fillNewsPrefsForm(prefs) {
    if (!prefs) return;
    if ($("np-p0")) $("np-p0").checked = !!prefs.enable_p0;
    if ($("np-p1")) $("np-p1").checked = !!prefs.enable_p1;
    if ($("np-p2")) $("np-p2").checked = !!prefs.enable_p2;
    if ($("np-chain")) $("np-chain").checked = !!prefs.enable_chain;
    if ($("np-only-matched")) $("np-only-matched").checked = !!prefs.only_matched;
    if ($("np-scope")) $("np-scope").value = prefs.match_scope || "stock_and_industry";
    if ($("np-quiet-start")) $("np-quiet-start").value = prefs.quiet_start || "22:30";
    if ($("np-quiet-end")) $("np-quiet-end").value = prefs.quiet_end || "08:00";
    if ($("np-keywords")) $("np-keywords").value = (prefs.custom_keywords || []).join(",");
  }

  function renderNewsList() {
    const wrap = $("news-list-wrap");
    if (!wrap || !newsPayload) return;

    const all = newsPayload.items || [];
    const list = all.filter((x) => {
      if (newsFilter === "MATCHED") return x.match_type !== "GENERAL";
      if (newsFilter === "P0" || newsFilter === "P1" || newsFilter === "P2") return x.level === newsFilter;
      return true;
    });

    if (!list.length) {
      wrap.innerHTML = `<div class="empty-cell">当前筛选条件下暂无快讯 · 可切换「全部」或在「自定义提醒配置」放宽规则</div>`;
      return;
    }

    wrap.innerHTML = list
      .map((it) => {
        const stockChips = (it.matched_stocks || [])
          .map(
            (s) =>
              `<button type="button" class="news-chip news-chip-stock ${s.group === "我的持仓" ? "is-hold" : ""}" data-nsym="${escHtml(s.symbol)}" data-nname="${escHtml(s.name)}" data-hover-sym="${escHtml(s.symbol)}" data-hover-name="${escHtml(s.name)}" data-hover-kind="intraday">${escHtml(s.group)} · ${escHtml(s.name)}(${escHtml(s.symbol)})</button>`
          )
          .join("");
        const indChips = (it.matched_industries || [])
          .map((i) => `<span class="news-chip news-chip-ind">行业: ${escHtml(i)}</span>`)
          .join("");
        const chainChips = (it.matched_chains || [])
          .map((c) => `<span class="news-chip news-chip-chain">产业链: ${escHtml(c)}</span>`)
          .join("");
        const kwChips = (it.matched_keywords || [])
          .map((k) => `<span class="news-chip news-chip-kw">#${escHtml(k)}</span>`)
          .join("");
        const mergedTag = it.merged_count > 1 ? `<span class="news-meta-tag">去重合并 ${it.merged_count} 条</span>` : "";
        const cdTag = it.cooled_down ? `<span class="news-meta-tag warn">24h同股频控</span>` : "";
        const linkHtml = it.url
          ? `<a class="news-ext-link" href="${escHtml(it.url)}" target="_blank" rel="noopener noreferrer">原文 ↗</a>`
          : "";

        return `
          <article class="news-card ${it.is_holding_hit ? "is-holding-card" : ""} news-card-${escHtml(it.level).toLowerCase()}">
            <div class="news-card-head">
              <div class="news-card-badges">
                ${levelBadgeHtml(it.level)}
                ${sentimentBadgeHtml(it.sentiment)}
                <span class="news-meta-tag">${escHtml(it.horizon || "短期")}</span>
                ${mergedTag}
                ${cdTag}
              </div>
              <div class="news-card-meta">
                <span class="muted">${escHtml(it.source || "")}</span>
                <span class="muted mono">${escHtml(it.time || "")}</span>
                ${linkHtml}
              </div>
            </div>
            <h4 class="news-card-title">${escHtml(it.title || "")}</h4>
            ${it.digest && it.digest !== it.title ? `<p class="news-card-digest">${escHtml(it.digest)}</p>` : ""}
            ${stockChips || indChips || chainChips || kwChips ? `<div class="news-card-tags">${stockChips}${indChips}${chainChips}${kwChips}</div>` : ""}
          </article>
        `;
      })
      .join("");

    wrap.querySelectorAll("button[data-nsym]").forEach((btn) => {
      btn.addEventListener("click", (ev) => {
        ev.stopPropagation();
        if (typeof window.openStockInScreener === "function") {
          window.openStockInScreener(btn.dataset.nsym, btn.dataset.nname || "");
        }
      });
    });
  }

  function renderNewsPayload(d) {
    newsPayload = d;
    tickerItems = d.ticker || [];
    tickerIdx = 0;
    renderTickerSlide();
    startTickerLoop();

    if ($("news-updated")) $("news-updated").textContent = `更新于 ${d.updated_at || "--"}`;
    if ($("news-briefing-title") && d.briefing) $("news-briefing-title").textContent = d.briefing.title || "早盘/盘后简报";
    if ($("news-briefing-summary") && d.briefing) $("news-briefing-summary").textContent = d.briefing.summary || "";
    if (d.counts) {
      if ($("news-kpi-total")) $("news-kpi-total").textContent = String(d.counts.total ?? 0);
      if ($("news-kpi-p0")) $("news-kpi-p0").textContent = String(d.counts.p0 ?? 0);
      if ($("news-kpi-p1")) $("news-kpi-p1").textContent = String(d.counts.p1 ?? 0);
      if ($("news-kpi-matched")) $("news-kpi-matched").textContent = String(d.counts.matched ?? 0);
    }
    fillNewsPrefsForm(d.prefs);
    renderNewsList();
  }

  async function loadNewsFeed(force = false) {
    const btn = $("btn-news-refresh");
    if (btn) btn.disabled = true;
    try {
      const res = await fetch(`/api/news/feed?force=${force ? "true" : "false"}&source=live`);
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      renderNewsPayload(await res.json());
    } catch (err) {
      if ($("ticker-headline")) $("ticker-headline").textContent = `快讯拉取失败：${err.message}`;
      if ($("news-briefing-summary")) $("news-briefing-summary").textContent = `快讯拉取失败：${err.message}`;
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  async function saveNewsPrefs(ev) {
    ev.preventDefault();
    const msg = $("news-prefs-msg");
    if (msg) msg.textContent = "保存中...";
    const rawKw = ($("np-keywords")?.value || "")
      .split(/[,，\s]+/)
      .map((x) => x.trim())
      .filter(Boolean);
    const payload = {
      enable_p0: !!$("np-p0")?.checked,
      enable_p1: !!$("np-p1")?.checked,
      enable_p2: !!$("np-p2")?.checked,
      enable_chain: !!$("np-chain")?.checked,
      only_matched: !!$("np-only-matched")?.checked,
      match_scope: $("np-scope")?.value || "stock_and_industry",
      quiet_start: $("np-quiet-start")?.value || "22:30",
      quiet_end: $("np-quiet-end")?.value || "08:00",
      custom_keywords: rawKw,
    };
    try {
      const res = await fetch("/api/news/prefs", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      if (msg) msg.textContent = "已保存，正在重算...";
      await loadNewsFeed(false);
      if (msg) msg.textContent = "已生效";
    } catch (err) {
      if (msg) msg.textContent = `保存失败：${err.message}`;
    }
  }

  /* ============================================================
     PACKAGE D2: 每日复盘 (策略维度 + 今日大盘/行业/龙头)
     ============================================================ */
  function renderDailyReview(d) {
    if (!d) return;
    if ($("rev-date-badge")) $("rev-date-badge").textContent = d.date || "--";
    if ($("rev-updated")) $("rev-updated").textContent = `更新于 ${d.updated_at || "--"}`;

    const sr = d.strategy_review || {};
    if ($("rev-kpi-missed")) $("rev-kpi-missed").textContent = String(sr.missed_buys_count ?? 0);
    if ($("rev-kpi-split")) $("rev-kpi-split").textContent = `${sr.missed_profit_count ?? 0} / ${sr.avoided_loss_count ?? 0}`;
    if ($("rev-kpi-avg")) {
      $("rev-kpi-avg").innerHTML =
        sr.missed_avg_pnl_pct !== null && sr.missed_avg_pnl_pct !== undefined ? fmtPct(sr.missed_avg_pnl_pct) : "--";
    }
    if ($("rev-kpi-unacted")) $("rev-kpi-unacted").textContent = String(sr.unacted_sells_count ?? 0);

    // 1A. Missed buys table
    const mbBody = $("rev-missed-tbody");
    if (mbBody) {
      const mbs = sr.missed_buys || [];
      if (!mbs.length) {
        mbBody.innerHTML = `<tr><td colspan="7" class="empty-cell">近 10 日暂无「应买未买」实盘触发记录（盘中 X2 监控触发后将自动沉淀至此复盘）</td></tr>`;
      } else {
        mbBody.innerHTML = mbs
          .map((x) => {
            const cCls = x.color === "RED" ? "v2-band-red" : x.color === "YELLOW" ? "v2-band-yellow" : "v2-band-green";
            const vCls = x.missed_pnl_pct > 0 ? "badge-buy" : "badge-watch";
            return `
              <tr data-revsym="${escHtml(x.symbol)}" data-revname="${escHtml(x.name)}">
                <td class="mono muted">${escHtml(x.date)} ${escHtml(x.trigger_time || "")}</td>
                <td class="hover-cell" data-hover-sym="${escHtml(x.symbol)}" data-hover-name="${escHtml(x.name)}" data-hover-kind="intraday">
                  <strong>${escHtml(x.name)}</strong> <span class="muted">${escHtml(x.symbol)}</span>
                </td>
                <td><span class="v2-band ${cCls}">${escHtml(x.color || "--")}</span>${x.has_surge ? ' <span class="badge badge-strong">猛拉</span>' : ""}</td>
                <td class="mono">${Number(x.entry_price).toFixed(2)}</td>
                <td class="mono">${Number(x.current_price).toFixed(2)}</td>
                <td>${fmtPct(x.missed_pnl_pct)}</td>
                <td><span class="badge ${vCls}">${escHtml(x.verdict)}</span></td>
              </tr>
            `;
          })
          .join("");
        mbBody.querySelectorAll("tr[data-revsym]").forEach((tr) => {
          tr.addEventListener("click", () => {
            if (typeof window.openStockInScreener === "function") {
              window.openStockInScreener(tr.dataset.revsym, tr.dataset.revname || "");
            }
          });
        });
      }
    }

    // 1B. Unacted X3 sells table
    const usBody = $("rev-unacted-tbody");
    if (usBody) {
      const us = sr.unacted_sells || [];
      if (!us.length) {
        usBody.innerHTML = `<tr><td colspan="5" class="empty-cell">当前持仓均无触发 X3 止损/高位回撤卖点未执行的情况</td></tr>`;
      } else {
        usBody.innerHTML = us
          .map(
            (x) => `
          <tr data-revsym="${escHtml(x.symbol)}" data-revname="${escHtml(x.name)}">
            <td class="hover-cell" data-hover-sym="${escHtml(x.symbol)}" data-hover-name="${escHtml(x.name)}" data-hover-kind="intraday">
              <strong>${escHtml(x.name)}</strong> <span class="muted">${escHtml(x.symbol)}</span>
            </td>
            <td class="mono">${Number(x.buy_price).toFixed(2)}</td>
            <td class="mono">${Number(x.current_price).toFixed(2)} (${fmtPct(x.pnl_pct)})</td>
            <td class="mono down">${Number(x.drawdown_from_peak_pct || 0).toFixed(2)}%</td>
            <td><span class="badge news-lvl-p0">${escHtml(x.action_label)}</span><div class="muted" style="font-size:11px;margin-top:2px;">${escHtml(x.reason)}</div></td>
          </tr>
        `
          )
          .join("");
        usBody.querySelectorAll("tr[data-revsym]").forEach((tr) => {
          tr.addEventListener("click", () => {
            if (typeof window.openStockInScreener === "function") {
              window.openStockInScreener(tr.dataset.revsym, tr.dataset.revname || "");
            }
          });
        });
      }
    }

    // 1C. Recent closed trades
    const clBody = $("rev-closed-tbody");
    if (clBody) {
      const cls = sr.recent_closed || [];
      if (!cls.length) {
        clBody.innerHTML = `<tr><td colspan="5" class="empty-cell">暂无已平仓交易记录</td></tr>`;
      } else {
        clBody.innerHTML = cls
          .map(
            (p) => `
          <tr>
            <td><strong>${escHtml(p.name)}</strong> <span class="muted">${escHtml(p.symbol)}</span></td>
            <td class="mono">${escHtml(p.buy_date || "")} @ ${Number(p.buy_price || 0).toFixed(2)}</td>
            <td class="mono">${escHtml(p.sell_date || "")} @ ${Number(p.sell_price || 0).toFixed(2)}</td>
            <td>${fmtPct(p.realized_pnl_pct || 0)}</td>
            <td class="muted">${escHtml(p.sell_reason || "--")}</td>
          </tr>
        `
          )
          .join("");
      }
    }

    // 2. Whole market / sector / leader review
    const mr = d.market_review || {};
    const reg = mr.regime || {};
    const sent = mr.sentiment || {};
    if ($("rev-regime-badge")) {
      $("rev-regime-badge").textContent = `${reg.quadrant || "--"} · ${reg.label || "待行情"}`;
    }
    if ($("rev-market-summary")) {
      const br = sent.breadth || {};
      const tv = sent.turnover || {};
      const ls = sent.limit_stats || {};
      const mood = sent.mood || {};
      const amtStr = tv.today_yi ? `${Number(tv.today_yi).toFixed(0)}亿 (${tv.diff_yi >= 0 ? "+" : ""}${Number(tv.diff_yi || 0).toFixed(0)}亿)` : "--";
      $("rev-market-summary").innerHTML = `
        <div class="rev-m-grid">
          <div class="rev-m-item"><span class="muted">股/金 2×2 象限</span><strong>${escHtml(reg.quadrant || "--")} ${escHtml(reg.label || "")}</strong><span class="muted">${escHtml(reg.advice || "")}</span></div>
          <div class="rev-m-item"><span class="muted">市场情绪分 / 涨跌家数</span><strong>${mood.score ?? "--"} 分 (${escHtml(mood.label || "--")})</strong><span class="muted">涨 ${br.up_count ?? "--"} / 跌 ${br.down_count ?? "--"}</span></div>
          <div class="rev-m-item"><span class="muted">两市成交额与昨日对比</span><strong>${escHtml(amtStr)}</strong><span class="muted">涨停 ${ls.limit_up ?? "--"} / 跌停 ${ls.limit_down ?? "--"}</span></div>
        </div>
      `;
    }

    function renderBoardList(tbodyId, items) {
      const tb = $(tbodyId);
      if (!tb) return;
      if (!items || !items.length) {
        tb.innerHTML = `<tr><td colspan="4" class="empty-cell">暂未拉取到板块行情</td></tr>`;
        return;
      }
      tb.innerHTML = items
        .map(
          (b) => `
        <tr>
          <td><strong>${escHtml(b.name || "--")}</strong></td>
          <td>${fmtPct(b.pct_chg || 0)}</td>
          <td>${b.pct_3d !== null && b.pct_3d !== undefined ? fmtPct(b.pct_3d) : '<span class="muted">--</span>'}</td>
          <td class="muted">${escHtml(b.leader_name || "--")} ${b.leader_pct !== undefined && b.leader_pct !== null ? fmtPct(b.leader_pct) : ""}</td>
        </tr>
      `
        )
        .join("");
    }
    renderBoardList("rev-ind-tbody", mr.top_industries || []);
    renderBoardList("rev-con-tbody", mr.top_concepts || []);

    const ldBody = $("rev-leaders-tbody");
    if (ldBody) {
      const leaders = mr.consensus_leaders || [];
      if (!leaders.length) {
        ldBody.innerHTML = `<tr><td colspan="5" class="empty-cell">暂无 10 模型唱票共识记录 · 点击右上「去策略中枢重新唱票」即可生成</td></tr>`;
      } else {
        ldBody.innerHTML = leaders
          .map(
            (x, idx) => `
          <tr data-revsym="${escHtml(x.symbol)}" data-revname="${escHtml(x.name)}">
            <td><strong>#${idx + 1}</strong></td>
            <td class="hover-cell" data-hover-sym="${escHtml(x.symbol)}" data-hover-name="${escHtml(x.name)}" data-hover-kind="intraday">
              <strong>${escHtml(x.name)}</strong> <span class="muted">${escHtml(x.symbol)}</span>
            </td>
            <td><span class="badge badge-strong">${escHtml(x.votes_label || `${x.votes}/10`)} 票</span></td>
            <td class="mono">${Number(x.close || 0).toFixed(2)} (${fmtPct(x.pct_chg || 0)})</td>
            <td class="muted" style="white-space:normal;">${escHtml(x.summary_reason || "")}</td>
          </tr>
        `
          )
          .join("");
        ldBody.querySelectorAll("tr[data-revsym]").forEach((tr) => {
          tr.addEventListener("click", () => {
            if (typeof window.openStockInScreener === "function") {
              window.openStockInScreener(tr.dataset.revsym, tr.dataset.revname || "");
            }
          });
        });
      }
    }
  }

  async function loadDailyReview() {
    const btn = $("btn-rev-refresh");
    if (btn) btn.disabled = true;
    const strat = $("rev-strategy-select")?.value || "01_first_yin";
    try {
      const res = await fetch(`/api/review/daily?strategy_id=${encodeURIComponent(strat)}&source=live`);
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      renderDailyReview(await res.json());
    } catch (err) {
      if ($("rev-market-summary")) $("rev-market-summary").textContent = `复盘数据加载失败：${err.message}`;
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  function initPackageD() {
    // Homepage ticker interactions
    const tickerBox = $("home-news-ticker");
    tickerBox?.addEventListener("mouseenter", () => {
      tickerPaused = true;
    });
    tickerBox?.addEventListener("mouseleave", () => {
      tickerPaused = false;
    });
    $("btn-ticker-prev")?.addEventListener("click", () => {
      if (!tickerItems.length) return;
      tickerIdx = (tickerIdx - 1 + tickerItems.length) % tickerItems.length;
      renderTickerSlide();
    });
    $("btn-ticker-next")?.addEventListener("click", () => {
      if (!tickerItems.length) return;
      tickerIdx = (tickerIdx + 1) % tickerItems.length;
      renderTickerSlide();
    });
    $("btn-ticker-refresh")?.addEventListener("click", () => loadNewsFeed(true));
    const openNewsTab = () => $("tab-news")?.click();
    $("btn-ticker-more")?.addEventListener("click", openNewsTab);
    $("ticker-headline")?.addEventListener("click", openNewsTab);

    // News tab interactions
    $("tab-news")?.addEventListener("click", () => {
      if (!newsPayload) loadNewsFeed(false);
    });
    $("btn-news-refresh")?.addEventListener("click", () => loadNewsFeed(true));
    $("btn-news-toggle-prefs")?.addEventListener("click", () => {
      $("news-prefs-drawer")?.classList.toggle("hidden");
    });
    $("news-prefs-form")?.addEventListener("submit", saveNewsPrefs);

    $("news-filter-pills")?.querySelectorAll(".pill").forEach((pill) => {
      pill.addEventListener("click", () => {
        $("news-filter-pills").querySelectorAll(".pill").forEach((p) => p.classList.remove("active"));
        pill.classList.add("active");
        newsFilter = pill.dataset.nf || "ALL";
        renderNewsList();
      });
    });

    // Review tab interactions
    $("tab-review")?.addEventListener("click", loadDailyReview);
    $("btn-rev-refresh")?.addEventListener("click", loadDailyReview);
    $("rev-strategy-select")?.addEventListener("change", loadDailyReview);
    $("btn-rev-goto-vote")?.addEventListener("click", () => $("tab-v2hub")?.click());

    // Initial background load for homepage news ticker (gentle delay after core screener)
    setTimeout(() => loadNewsFeed(false), 1200);
  }

  initPackageD();
})();
