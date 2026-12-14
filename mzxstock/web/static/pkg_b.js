/* Package B Controllers:
 * 1) 买点预警: click-to-inspect rule popup + collapsible 体感参数 integration
 * 2) 历史回测: ? help popovers + strategy secondary indicators + async task runner & modal log
 * 3) 我的持仓 (独立页签): code/name autocomplete add + multi-board-style table + X3 exit advice
 */
(function () {
  /* ============================================================
     1. 买点预警: Clickable Rule Spec Popover + 体感参数 Reader
     ============================================================ */
  window.readAlertFeelFilter = function () {
    const enabled = Boolean($("ar-use-feel")?.checked);
    const strategy = {
      hot_rank_top_n: 30,
      origin_vol_ratio_min: Number($("ar-feel-vmin")?.value || 1.5),
      origin_vol_ratio_max: Number($("ar-feel-vmax")?.value || 3.0),
      min_consecutive_limit_ups: Number($("ar-feel-consec")?.value || 2),
      buy_day_min: Number($("ar-feel-bmin")?.value || 4),
      buy_day_max: Number($("ar-feel-bmax")?.value || 7),
      min_amplitude_pct: Number($("ar-feel-amp")?.value || 4.0),
      require_intraday_below_zero: Boolean($("ar-feel-zero")?.checked),
    };
    return { use_strategy_filter: enabled, strategy };
  };

  window.showAlertRuleModal = function (ruleName, spec, anchorEl) {
    const pop = $("param-help-popover");
    const titleEl = $("help-popover-title");
    const bodyEl = $("help-popover-body");
    if (!pop || !titleEl || !bodyEl) return;
    titleEl.textContent = `命中规则明细 · ${ruleName}`;
    const feelTxt = spec?.use_strategy_filter ? "已启用（叠加选股大盘体感参数）" : "未启用（默认关闭）";
    bodyEl.textContent =
      `涨幅区间：${spec?.min_pct_chg ?? -5}% ~ ${spec?.max_pct_chg ?? 3}%\n` +
      `换手上限：≤ ${spec?.max_turnover_rate ?? 15}%\n` +
      `最低振幅：≥ ${spec?.min_amplitude_pct ?? 5}%\n` +
      `龙头行业涨幅门槛：≥ ${spec?.min_sector_pct ?? 1.5}%\n` +
      `流通市值上限：≤ ${spec?.max_float_mcap ?? 300} 亿\n` +
      `体感参数叠加：${feelTxt}`;
    const rect = anchorEl.getBoundingClientRect();
    pop.classList.remove("hidden");
    const left = Math.min(window.innerWidth - 340, Math.max(12, rect.left));
    const top = Math.min(window.innerHeight - 210, Math.max(12, rect.bottom + 8));
    pop.style.left = `${left}px`;
    pop.style.top = `${top}px`;
  };

  /* ============================================================
     2. 历史回测: ? Help Popovers + Secondary Indicators + Async Tasks
     ============================================================ */
  const BT_HELP = {
    bt_win_rate: {
      title: "策略胜率",
      body: "盈利交易笔数 ÷ 总交易笔数 × 100%。\n短线龙头战法通常 45%~60% 搭配 >1.5 盈亏比即可实现稳定正期望。",
    },
    bt_pl_ratio: {
      title: "盈亏比",
      body: "平均单笔盈利幅度 ÷ 平均单笔亏损幅度。\n盈亏比越高，说明「赚大钱、亏小钱」的截断亏损机制越有效。",
    },
    bt_total_ret: {
      title: "累计收益率",
      body: "按初始 100,000 元资金与所选仓位比例（1/2 或 1/3 仓）复利/滚动计算的总收益率（已扣除双边交易佣金与印花税）。",
    },
    bt_max_dd: {
      title: "最大回撤",
      body: "净值曲线从阶段最高点回落到后续最低点的最大跌幅。\n用于衡量极端连亏期的本金承受压力。",
    },
    bt_trades: {
      title: "总交易笔数",
      body: "所选样本池和历史时间区间内触发买点并完成买入→卖出闭环的总次数。样本数越多，统计显著性越强。",
    },
    bt_avg_ret: {
      title: "单笔均收益",
      body: "所有已完成交易单笔净收益率的算术平均值，反映每次出手的期望收益。",
    },
    bt_equity: {
      title: "资金净值曲线",
      body: "按交易平仓时间顺序绘制的账户净值变化轨迹，直观呈现盈利稳定性与回撤修复速度。",
    },
    bt_buyday: {
      title: "按买点出现日拆分",
      body: "统计启动后第 4/5/6/7 日各自触发 B 点的胜率与平均收益，用于验证「买点靠后是否胜率更高、风险更小」。",
    },
    bt_tasks: {
      title: "异步回测任务与日志沉淀",
      body: "每次运行回测均作为独立任务持久化保存到 SQLite，支持查看进度、完成后本页提醒，并随时点击回看当时的战法、参数、日期区间、逐笔明细与盈亏日志。",
    },
  };

  const SECONDARY_SPECS = {
    "01_first_yin": [
      { key: "origin_vol_ratio_min", label: "起点量比下限", type: "number", step: "0.1", val: 1.5 },
      { key: "origin_vol_ratio_max", label: "起点量比上限", type: "number", step: "0.1", val: 3.0 },
      { key: "min_amplitude_pct", label: "首阴最低振幅(%)", type: "number", step: "0.5", val: 4.0 },
    ],
    "02_dragon_pullback": [
      { key: "wave1_min_gain", label: "第一波最低涨幅(%)", type: "number", step: "5", val: 30 },
      { key: "retrace_min", label: "回调幅度下限(%)", type: "number", step: "5", val: 30 },
      { key: "retrace_max", label: "回调幅度上限(%)", type: "number", step: "5", val: 50 },
    ],
    "03_engulfing_rebound": [
      { key: "prev_drop_min", label: "前日跌幅≥(%)", type: "number", step: "1", val: 7 },
      { key: "rebound_vol_ratio", label: "反包量比≥", type: "number", step: "0.2", val: 1.2 },
    ],
    "04_platform_breakout": [
      { key: "box_days", label: "横盘天数≥", type: "number", step: "5", val: 20 },
      { key: "box_amp_max", label: "箱体最大振幅(%)", type: "number", step: "2", val: 20 },
      { key: "break_vol_ratio", label: "突破量比≥", type: "number", step: "0.2", val: 2.0 },
    ],
    "05_ma_bull_align": [
      { key: "ma_pullback", label: "回踩均线(日)", type: "number", step: "5", val: 10 },
      { key: "slope_min", label: "20日线斜率要求", type: "number", step: "0.5", val: 1.0 },
    ],
  };

  function renderSecondaryInputs() {
    const sel = $("bt-strategy-select");
    const box = $("bt-secondary-params");
    if (!sel || !box) return;
    const sid = sel.value || "01_first_yin";
    const items = SECONDARY_SPECS[sid] || SECONDARY_SPECS["01_first_yin"];
    box.innerHTML = items
      .map(
        (it) => `
      <label class="bt-sec-item">
        <span>${escHtml(it.label)}</span>
        <input type="${it.type}" step="${it.step}" data-sec-key="${escHtml(it.key)}" value="${it.val}" />
      </label>
    `
      )
      .join("");
  }

  function readSecondaryParams() {
    const out = {};
    document.querySelectorAll("#bt-secondary-params input[data-sec-key]").forEach((inp) => {
      out[inp.dataset.secKey] = Number(inp.value);
    });
    return out;
  }

  let btPollTimer = null;

  async function loadBacktestTasksList() {
    const tbody = $("bt-tasks-tbody");
    if (!tbody) return;
    try {
      const res = await fetch("/api/backtest/tasks?limit=20");
      if (!res.ok) return;
      const data = await res.json();
      const items = data.items || [];
      if (!items.length) {
        tbody.innerHTML = `<tr><td colspan="9" class="empty-cell">暂无回测任务记录，点击上方「提交异步回测任务」开始沉淀</td></tr>`;
        return;
      }
      tbody.innerHTML = items
        .map((t) => {
          const s = t.summary || {};
          const stCls = t.status === "DONE" ? "badge-strong" : t.status === "FAILED" ? "badge-filtered" : "badge-buy";
          const stTxt = t.status === "DONE" ? "已完成" : t.status === "FAILED" ? "失败" : `运行中 ${t.progress_pct}%`;
          return `
            <tr data-bt-task-id="${t.id}" style="cursor:pointer;">
              <td class="mono muted">#${t.id}</td>
              <td><strong>${escHtml(t.strategy_name)}</strong></td>
              <td><span class="badge ${stCls}">${stTxt}</span></td>
              <td class="muted mono">${escHtml(t.date_range || "--")}</td>
              <td class="mono">${s.total_trades ?? "--"}</td>
              <td class="mono">${s.win_rate_pct !== undefined ? s.win_rate_pct.toFixed(1) + "%" : "--"}</td>
              <td>${s.total_return_pct !== undefined ? fmtPct(s.total_return_pct) : "--"}</td>
              <td class="muted mono">${escHtml(t.created_at)}</td>
              <td><button type="button" class="btn-ghost btn-view-bt-task" data-bt-task-id="${t.id}">查看日志</button></td>
            </tr>
          `;
        })
        .join("");

      tbody.querySelectorAll("[data-bt-task-id]").forEach((el) => {
        el.addEventListener("click", (e) => {
          e.stopPropagation();
          openBacktestTaskModal(Number(el.dataset.btTaskId));
        });
      });
    } catch (_) {}
  }

  async function openBacktestTaskModal(taskId) {
    const modal = $("bt-task-modal");
    const body = $("bt-task-modal-body");
    const title = $("bt-task-modal-title");
    if (!modal || !body) return;
    modal.classList.remove("hidden");
    if (title) title.textContent = `回测任务 #${taskId} 总结日志 · 加载中...`;
    body.innerHTML = `<div class="empty-cell">正在读取完整回测日志...</div>`;
    try {
      const res = await fetch(`/api/backtest/tasks/${taskId}`);
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const t = await res.json();
      const s = t.summary || {};
      const rep = t.result?.report || {};
      const trades = rep.trades || [];
      if (title) title.textContent = `任务 #${t.id} · ${t.strategy_name} (${t.status})`;

      const tradesRows = trades.length
        ? trades
            .map(
              (tr) => `
          <tr>
            <td class="mono">${escHtml(tr.entry_date)}</td>
            <td><strong>${escHtml(tr.name)}</strong> <span class="muted">${escHtml(tr.symbol)}</span></td>
            <td class="mono">${Number(tr.entry_price).toFixed(2)}</td>
            <td class="mono">${escHtml(tr.exit_date)}</td>
            <td class="mono">${Number(tr.exit_price).toFixed(2)}</td>
            <td>${tr.hold_days}天</td>
            <td>${fmtPct(tr.net_return_pct)}</td>
            <td class="muted">${escHtml(tr.exit_reason)}</td>
          </tr>
        `
            )
            .join("")
        : `<tr><td colspan="8" class="empty-cell">该任务无交易成交记录</td></tr>`;

      body.innerHTML = `
        <div class="bt-log-meta">
          <div><span class="muted">战法模型：</span><strong>${escHtml(t.strategy_name)}</strong> (${escHtml(t.strategy_id)})</div>
          <div><span class="muted">数据区间：</span><strong class="mono">${escHtml(t.date_range || "--")}</strong> · 数据源 ${escHtml(s.source || t.source)} (${s.pool_size || 0} 股)</div>
          <div><span class="muted">运行时间：</span><span class="mono">${escHtml(t.created_at)} → ${escHtml(t.finished_at || "--")}</span></div>
          <div><span class="muted">核心结果：</span>胜率 <strong>${s.win_rate_pct ?? "--"}%</strong> ｜ 盈亏比 <strong>${s.profit_loss_ratio ?? "--"}</strong> ｜ 累计收益 <strong>${s.total_return_pct ?? "--"}%</strong> ｜ 最大回撤 <strong>${s.max_drawdown_pct ?? "--"}%</strong> ｜ 交易 <strong>${s.total_trades ?? 0}</strong> 笔</div>
        </div>
        <details class="bt-log-params">
          <summary>查看本次任务完整参数快照 (JSON)</summary>
          <pre>${escHtml(JSON.stringify(t.params || {}, null, 2))}</pre>
        </details>
        <h4 style="margin:10px 0 6px;font-size:13px;">逐笔交易日志 (${trades.length} 笔)</h4>
        <div class="table-wrap" style="max-height:300px;overflow-y:auto;">
          <table class="data-table">
            <thead>
              <tr><th>买入日</th><th>标的</th><th>买入价</th><th>卖出日</th><th>卖出价</th><th>持有</th><th>净收益</th><th>退出原因</th></tr>
            </thead>
            <tbody>${tradesRows}</tbody>
          </table>
        </div>
      `;
    } catch (err) {
      body.innerHTML = `<div class="empty-cell">读取失败：${escHtml(err.message)}</div>`;
    }
  }

  async function submitAsyncBacktestTask(runGrid = false) {
    const bar = $("bt-task-progress-bar");
    const txt = $("bt-task-progress-txt");
    const fill = $("bt-task-progress-fill");
    if (bar) bar.classList.remove("hidden");
    if (txt) txt.textContent = "正在提交异步回测任务...";
    if (fill) fill.style.width = "10%";

    const sel = $("bt-strategy-select");
    const strategyId = sel?.value || "01_first_yin";
    const strategyName = sel?.selectedOptions?.[0]?.textContent || "① 龙头首阴";
    const strategy = typeof readStrategyParams === "function" ? readStrategyParams() : {};
    const secParams = readSecondaryParams();
    if (strategyId === "01_first_yin") {
      if (secParams.origin_vol_ratio_min) strategy.origin_vol_ratio_min = secParams.origin_vol_ratio_min;
      if (secParams.origin_vol_ratio_max) strategy.origin_vol_ratio_max = secParams.origin_vol_ratio_max;
      if (secParams.min_amplitude_pct) strategy.min_amplitude_pct = secParams.min_amplitude_pct;
    }

    const backtest = {
      hold_days: Number($("bt-hold_days")?.value || 4),
      take_profit_pct: Number($("bt-take_profit_pct")?.value || 20),
      stop_loss_pct: Number($("bt-stop_loss_pct")?.value || 8),
      position_fraction: $("bt-position_fraction")?.value || "auto",
      entry_price_mode: $("bt-entry_price_mode")?.value || "close",
      exit_on_limit_up_break: Boolean($("bt-exit_on_limit_up_break")?.checked),
    };

    try {
      const res = await fetch("/api/backtest/tasks", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          source: window.state?.source || "live",
          strategy_id: strategyId,
          strategy_name: strategyName,
          strategy,
          backtest,
          secondary_params: secParams,
          run_grid: runGrid,
        }),
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const task = await res.json();
      loadBacktestTasksList();

      if (btPollTimer) clearInterval(btPollTimer);
      const pollOne = async () => {
        const r2 = await fetch(`/api/backtest/tasks/${task.id}`);
        if (!r2.ok) return;
        const cur = await r2.json();
        if (fill) fill.style.width = `${cur.progress_pct || 20}%`;
        if (cur.status === "DONE") {
          clearInterval(btPollTimer);
          btPollTimer = null;
          if (txt) {
            txt.innerHTML = `✅ 回测任务 #${cur.id} 已完成（胜率 ${cur.summary?.win_rate_pct ?? 0}% · 收益 ${cur.summary?.total_return_pct ?? 0}%）· <a href="#" id="lnk-open-bt-done" class="text-amber">点击查看完整总结日志</a>`;
            $("lnk-open-bt-done")?.addEventListener("click", (e) => {
              e.preventDefault();
              openBacktestTaskModal(cur.id);
            });
          }
          if (cur.result?.report && typeof renderBacktestReport === "function") {
            renderBacktestReport(cur.result);
          }
          loadBacktestTasksList();
        } else if (cur.status === "FAILED") {
          clearInterval(btPollTimer);
          btPollTimer = null;
          if (txt) txt.textContent = `❌ 回测任务 #${cur.id} 失败：${cur.error || "未知错误"}`;
          loadBacktestTasksList();
        } else {
          if (txt) txt.textContent = `回测任务 #${cur.id} 运行中 (${cur.progress_pct || 25}%)...`;
        }
      };
      await pollOne();
      if (task.status !== "DONE" && task.status !== "FAILED") {
        btPollTimer = setInterval(pollOne, 900);
      }
    } catch (err) {
      if (txt) txt.textContent = `提交回测任务失败：${err.message}`;
    }
  }

  /* ============================================================
     3. 我的持仓 (独立页签 · 样式对标最近多板 + 代码/名称搜索添加)
     ============================================================ */
  let holdingsView = "OPEN";
  let holdingsData = null;

  function miniSparkSVG(spark) {
    if (!spark || !spark.length) return '<span class="muted">--</span>';
    const w = 92, h = 28;
    const hi = Math.max(...spark.map((d) => d.h));
    const lo = Math.min(...spark.map((d) => d.l));
    const span = Math.max(0.01, hi - lo);
    const step = w / spark.length;
    const y = (p) => 2 + ((hi - p) / span) * (h - 4);
    const els = spark
      .map((d, i) => {
        const cx = i * step + step / 2;
        const col = d.c >= d.o ? "#ef4444" : "#10b981";
        const top = y(Math.max(d.o, d.c));
        const bot = y(Math.min(d.o, d.c));
        return `<line x1="${cx.toFixed(1)}" y1="${y(d.h).toFixed(1)}" x2="${cx.toFixed(1)}" y2="${y(d.l).toFixed(1)}" stroke="${col}" stroke-width="1"/><rect x="${(cx - 1.8).toFixed(1)}" y="${top.toFixed(1)}" width="3.6" height="${Math.max(1.2, bot - top).toFixed(1)}" fill="${col}"/>`;
      })
      .join("");
    return `<svg width="${w}" height="${h}" viewBox="0 0 ${w} ${h}">${els}</svg>`;
  }

  function renderHoldingsTable() {
    const d = holdingsData;
    if (!d) return;
    $("hold-meta").textContent = `持仓 ${d.open_count} 只 · 卖出提醒 ${d.sell_alert_count} 条 · 已平仓 ${d.closed_count} 笔 · 更新 ${d.updated_at}`;
    const tbody = $("hold-tbody");
    const thead = $("hold-thead");
    if (!tbody || !thead) return;

    if (holdingsView === "OPEN") {
      thead.innerHTML = `
        <tr>
          <th>标的 / 行业</th>
          <th>近15日K线</th>
          <th>买入日 / 成本</th>
          <th>现价 / 持仓盈亏</th>
          <th>实时涨幅</th>
          <th>振幅</th>
          <th>换手</th>
          <th>3日涨幅</th>
          <th>5日涨幅</th>
          <th>10日涨幅</th>
          <th>20日涨幅</th>
          <th>持仓 / 止损线</th>
          <th>X3 实时卖出建议</th>
          <th>操作</th>
        </tr>
      `;
      const list = d.open_positions || [];
      if (!list.length) {
        tbody.innerHTML = `<tr><td colspan="14" class="empty-cell">暂无持仓股票 · 点击上方「+ 添加持仓」按代码或中文名称录入</td></tr>`;
        return;
      }
      tbody.innerHTML = list
        .map((p) => {
          const adv = p.exit_advice || {};
          const sevCls = adv.severity === "HIGH" ? "v2-exit-high" : adv.severity === "MEDIUM" ? "v2-exit-med" : "v2-exit-ok";
          return `
            <tr data-hold-sym="${escHtml(p.symbol)}" data-hold-name="${escHtml(p.name)}">
              <td>
                <div class="stock-cell">
                  <span class="stock-name">${escHtml(p.name)}</span>
                  <span class="stock-code">${escHtml(p.symbol)} · ${escHtml(p.industry || "--")}</span>
                </div>
              </td>
              <td>${miniSparkSVG(p.sparkline)}</td>
              <td class="mono">${escHtml(p.buy_date)}<div><strong>${Number(p.buy_price).toFixed(2)}</strong></div></td>
              <td>
                <span class="mono">${Number(p.close || p.buy_price).toFixed(2)}</span>
                <div>${fmtPct(adv.pnl_pct ?? 0)}</div>
              </td>
              <td class="hover-cell" data-hover-sym="${escHtml(p.symbol)}" data-hover-name="${escHtml(p.name)}" data-hover-kind="intraday">${fmtPct(p.pct_chg ?? 0)}</td>
              <td>${Number(p.amplitude_pct || 0).toFixed(2)}%</td>
              <td class="hover-cell" data-hover-sym="${escHtml(p.symbol)}" data-hover-name="${escHtml(p.name)}" data-hover-kind="turnover5">${Number(p.turnover_rate || 0).toFixed(2)}%</td>
              <td class="hover-cell" data-hover-sym="${escHtml(p.symbol)}" data-hover-name="${escHtml(p.name)}" data-hover-kind="kline5">${fmtPct(p.pct_3d ?? 0)}</td>
              <td class="hover-cell" data-hover-sym="${escHtml(p.symbol)}" data-hover-name="${escHtml(p.name)}" data-hover-kind="kline5">${fmtPct(p.pct_5d ?? 0)}</td>
              <td class="hover-cell" data-hover-sym="${escHtml(p.symbol)}" data-hover-name="${escHtml(p.name)}" data-hover-kind="kline5">${fmtPct(p.pct_10d ?? 0)}</td>
              <td class="hover-cell" data-hover-sym="${escHtml(p.symbol)}" data-hover-name="${escHtml(p.name)}" data-hover-kind="kline5">${fmtPct(p.pct_20d ?? 0)}</td>
              <td>
                <span>T+${adv.hold_trading_days ?? 0}/${p.max_hold_days}日</span>
                <div class="mono text-down">${Number(adv.stop_loss_price || 0).toFixed(2)}</div>
              </td>
              <td>
                <div class="v2-exit-cell">
                  <span class="v2-exit-badge ${sevCls}">${escHtml(adv.action_label || "持有")}</span>
                  <span class="v2-exit-reason">${escHtml(adv.reason || "")}</span>
                </div>
              </td>
              <td>
                <div class="v2-pos-actions">
                  <button type="button" class="btn-secondary hold-close-btn" data-pid="${p.id}" data-cur="${Number(p.close || p.buy_price).toFixed(2)}" data-lbl="${escHtml(adv.action_label || "手动平仓")}">平仓</button>
                  <button type="button" class="btn-ghost hold-del-btn" data-pid="${p.id}">删</button>
                </div>
              </td>
            </tr>
          `;
        })
        .join("");

      tbody.querySelectorAll(".hold-close-btn").forEach((btn) => {
        btn.addEventListener("click", async (e) => {
          e.stopPropagation();
          const pxStr = window.prompt("请输入平仓成交价：", btn.dataset.cur || "0");
          if (pxStr === null) return;
          const px = Number(pxStr);
          if (!px || px <= 0) return;
          const reason = window.prompt("平仓原因：", btn.dataset.lbl || "手动平仓") || "手动平仓";
          const res = await fetch(`/api/v2/positions/${btn.dataset.pid}/close`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ close_price: px, close_reason: reason }),
          });
          if (res.ok) loadHoldings(true);
        });
      });
    } else {
      thead.innerHTML = `
        <tr>
          <th>标的 / 行业</th>
          <th>买入日 / 成本</th>
          <th>平仓日 / 卖价</th>
          <th>实现盈亏</th>
          <th>最高价</th>
          <th>平仓原因</th>
          <th>操作</th>
        </tr>
      `;
      const list = d.closed_positions || [];
      if (!list.length) {
        tbody.innerHTML = `<tr><td colspan="7" class="empty-cell">暂无已平仓历史记录</td></tr>`;
        return;
      }
      tbody.innerHTML = list
        .map(
          (p) => `
        <tr>
          <td><strong>${escHtml(p.name)}</strong> <span class="muted">${escHtml(p.symbol)} · ${escHtml(p.industry || "--")}</span></td>
          <td class="mono">${escHtml(p.buy_date)} · ${Number(p.buy_price).toFixed(2)}</td>
          <td class="mono">${escHtml(p.close_date || "--")} · ${p.close_price ? Number(p.close_price).toFixed(2) : "--"}</td>
          <td>${fmtPct(p.realized_pnl_pct ?? 0)}</td>
          <td class="mono">${Number(p.peak_price || p.buy_price).toFixed(2)}</td>
          <td class="muted">${escHtml(p.close_reason || "手动平仓")}</td>
          <td><button type="button" class="btn-ghost hold-del-btn" data-pid="${p.id}">删</button></td>
        </tr>
      `
        )
        .join("");
    }

    tbody.querySelectorAll(".hold-del-btn").forEach((btn) => {
      btn.addEventListener("click", async (e) => {
        e.stopPropagation();
        const res = await fetch(`/api/v2/positions/${btn.dataset.pid}`, { method: "DELETE" });
        if (res.ok) loadHoldings(true);
      });
    });

    tbody.querySelectorAll("tr[data-hold-sym]").forEach((tr) => {
      tr.addEventListener("click", () => {
        if (typeof window.openStockInScreener === "function") {
          window.openStockInScreener(tr.dataset.holdSym, tr.dataset.holdName || "");
        }
      });
    });
  }

  async function loadHoldings(force = false) {
    if (holdingsData && !force) {
      renderHoldingsTable();
      return;
    }
    try {
      const res = await fetch("/api/holdings/enriched");
      if (!res.ok) return;
      holdingsData = await res.json();
      renderHoldingsTable();
    } catch (_) {}
  }

  function initHoldingsSearch() {
    const input = $("hold-search-input");
    const suggest = $("hold-search-suggest");
    let timer = null;
    if (!input || !suggest) return;

    input.addEventListener("input", () => {
      const q = input.value.trim();
      if (timer) clearTimeout(timer);
      if (!q) {
        suggest.classList.add("hidden");
        suggest.innerHTML = "";
        return;
      }
      timer = setTimeout(async () => {
        try {
          const res = await fetch(`/api/stocks/search?q=${encodeURIComponent(q)}&limit=10`);
          if (!res.ok) return;
          const data = await res.json();
          const items = data.items || [];
          if (!items.length) {
            suggest.classList.add("hidden");
            return;
          }
          suggest.innerHTML = items
            .map(
              (it) => `
            <div class="hold-sug-item" data-s="${escHtml(it.symbol)}" data-n="${escHtml(it.name)}">
              <strong>${escHtml(it.name)}</strong> <span class="mono muted">${escHtml(it.symbol)}</span>
              <span class="muted" style="margin-left:auto;">${escHtml(it.industry || "")}</span>
            </div>
          `
            )
            .join("");
          suggest.classList.remove("hidden");
          suggest.querySelectorAll(".hold-sug-item").forEach((row) => {
            row.addEventListener("click", () => {
              $("hold-add-sym").value = row.dataset.s;
              $("hold-add-name").value = row.dataset.n;
              input.value = `${row.dataset.n} (${row.dataset.s})`;
              suggest.classList.add("hidden");
              $("hold-add-price")?.focus();
            });
          });
        } catch (_) {}
      }, 150);
    });

    document.addEventListener("click", (e) => {
      if (!suggest.contains(e.target) && e.target !== input) {
        suggest.classList.add("hidden");
      }
    });
  }

  function initPackageB() {
    // Backtest ? help popovers
    document.querySelectorAll(".bt-help-btn[data-bthelp]").forEach((btn) => {
      btn.addEventListener("click", (e) => {
        e.stopPropagation();
        const info = BT_HELP[btn.dataset.bthelp];
        if (!info) return;
        const pop = $("param-help-popover");
        $("help-popover-title").textContent = info.title;
        $("help-popover-body").textContent = info.body;
        const r = btn.getBoundingClientRect();
        pop.classList.remove("hidden");
        pop.style.left = `${Math.min(window.innerWidth - 340, Math.max(12, r.left))}px`;
        pop.style.top = `${Math.min(window.innerHeight - 180, Math.max(12, r.bottom + 8))}px`;
      });
    });

    // Backtest strategy selector -> dynamic secondary indicators
    $("bt-strategy-select")?.addEventListener("change", renderSecondaryInputs);
    renderSecondaryInputs();

    // Async backtest task buttons
    $("btn-run-bt-task")?.addEventListener("click", () => submitAsyncBacktestTask(false));
    $("btn-run-bt-grid-task")?.addEventListener("click", () => submitAsyncBacktestTask(true));
    $("btn-refresh-bt-tasks")?.addEventListener("click", loadBacktestTasksList);
    $("bt-task-modal-close")?.addEventListener("click", () => $("bt-task-modal")?.classList.add("hidden"));
    $("bt-task-modal")?.addEventListener("click", (e) => {
      if (e.target === $("bt-task-modal")) $("bt-task-modal").classList.add("hidden");
    });

    // Holdings panel controls
    const dtInp = $("hold-add-date");
    if (dtInp && !dtInp.value) dtInp.value = new Date().toISOString().slice(0, 10);

    $("btn-hold-toggle-add")?.addEventListener("click", () => {
      $("hold-add-drawer")?.classList.toggle("hidden");
      $("hold-search-input")?.focus();
    });
    $("btn-refresh-hold")?.addEventListener("click", () => loadHoldings(true));

    document.querySelectorAll("#hold-view-tabs .pill").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll("#hold-view-tabs .pill").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        holdingsView = btn.dataset.hview || "OPEN";
        renderHoldingsTable();
      });
    });

    $("hold-add-form")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      let sym = ($("hold-add-sym")?.value || "").trim();
      const rawSearch = ($("hold-search-input")?.value || "").trim();
      if (!/^\d{6}$/.test(sym) && /^\d{6}$/.test(rawSearch)) sym = rawSearch;
      const name = ($("hold-add-name")?.value || "").trim();
      const px = Number($("hold-add-price")?.value || 0);
      const msg = $("hold-add-msg");
      if (!/^\d{6}$/.test(sym) || px <= 0) {
        if (msg) msg.textContent = "请先搜索选择股票（或输入6位代码）并填写买入价";
        return;
      }
      if (msg) msg.textContent = "正在保存持仓...";
      try {
        const res = await fetch("/api/v2/positions", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            symbol: sym,
            name,
            buy_price: px,
            buy_date: $("hold-add-date")?.value || null,
            stop_loss_pct: Number($("hold-add-sl")?.value || -7.5),
            max_hold_days: Number($("hold-add-maxd")?.value || 5),
          }),
        });
        const d = await res.json();
        if (!res.ok) throw new Error(d.detail || `HTTP ${res.status}`);
        if (msg) msg.textContent = `已添加持仓：${d.name}(${d.symbol}) @ ${px.toFixed(2)}`;
        $("hold-add-sym").value = "";
        $("hold-add-name").value = "";
        $("hold-search-input").value = "";
        $("hold-add-price").value = "";
        holdingsView = "OPEN";
        loadHoldings(true);
      } catch (err) {
        if (msg) msg.textContent = `添加失败：${err.message}`;
      }
    });

    initHoldingsSearch();

    // Load tasks & holdings when switching tabs
    $("tab-backtest")?.addEventListener("click", loadBacktestTasksList);
    $("tab-holdings")?.addEventListener("click", () => loadHoldings(true));
  }

  initPackageB();
})();
