/* 期货跨期保证金演练台前端逻辑 */
"use strict";

const $ = (sel) => document.querySelector(sel);

let state = null;
let messageTimer = null;
let limitPlan = null;   // 最近一次预演的限额方案；账面变动后即失效

async function api(url, options = {}) {
  const resp = await fetch(url, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    const err = new Error(data.error || `请求失败（HTTP ${resp.status}）`);
    err.payload = data;
    throw err;
  }
  return data;
}

function showMessage(text, kind = "error") {
  const box = $("#message");
  box.className = `message ${kind}`;
  box.textContent = text;
  box.classList.remove("hidden");
  clearTimeout(messageTimer);
  messageTimer = setTimeout(() => box.classList.add("hidden"), kind === "error" ? 9000 : 4000);
}

function fmt(n) {
  return Number(n).toLocaleString("zh-CN");
}

function signed(n) {
  return (n > 0 ? "+" : "") + n;
}

const KIND_CN = { single: "单腿", spread: "跨期" };
const DIR_CN = { buy: "买入", sell: "卖出" };
const STATUS_CN = { active: "活动", filled: "全部成交", cancelled: "已撤销" };

function orderStatusText(o) {
  if (o.status === "cancelled" && o.cancel_reason === "limit") {
    return "风控撤销";
  }
  return STATUS_CN[o.status];
}

function render() {
  if (!state) return;

  $("#stat-cash").textContent = fmt(state.cash);
  $("#stat-limit").textContent = fmt(state.margin_limit);
  $("#stat-current").textContent = fmt(state.current_margin);
  $("#stat-max").textContent = fmt(state.max_margin);
  $("#stat-limit-headroom").textContent = fmt(state.limit_headroom);
  $("#stat-headroom").textContent = fmt(state.headroom);
  $("#stat-near").textContent = signed(state.near_position);
  $("#stat-far").textContent = signed(state.far_position);

  const maxCard = $("#stat-max").closest(".stat");
  const headCard = $("#stat-headroom").closest(".stat");
  const limitHeadCard = $("#stat-limit-headroom").closest(".stat");
  maxCard.classList.toggle("over", state.max_margin > state.margin_limit);
  headCard.classList.toggle("over", state.headroom < 0);
  headCard.classList.toggle("ok", state.headroom >= 0);
  limitHeadCard.classList.toggle("over", state.limit_headroom < 0);
  limitHeadCard.classList.toggle("ok", state.limit_headroom >= 0);

  // 账面变了，之前预演的限额方案作废
  if (limitPlan && limitPlan.book_token !== state.book_token) {
    invalidateLimitPlan("账面已变化（持仓 / 活动委托 / 限额），请重新预演撤单方案。");
  } else if (limitPlan) {
    syncLimitApply();
  }

  const active = state.orders.filter((o) => o.status === "active");
  $("#active-count").textContent = active.length;
  $("#active-limit").textContent = state.limits.max_active_orders;
  $("#lot-limit").textContent = state.limits.max_lots_per_order;
  $("#combo-count").textContent = fmt(state.worst_meta.combinations);

  // 单据表
  const tbody = $("#orders-tbody");
  tbody.innerHTML = "";
  if (state.orders.length === 0) {
    tbody.innerHTML = '<tr><td colspan="9" class="hint">暂无单据，先在上方挂单。</td></tr>';
  }
  for (const o of state.orders) {
    const tr = document.createElement("tr");
    const ops =
      o.status === "active"
        ? `<form class="fill-form" data-action="fill" data-id="${o.id}">
             <input type="number" min="1" max="${o.remaining}" step="1" value="${o.remaining}"
                    name="lots" aria-label="成交手数">
             <button class="btn btn-sm btn-primary" type="submit">报成交</button>
           </form>
           <button class="btn btn-sm btn-danger" data-action="cancel" data-id="${o.id}">撤余单</button>`
        : '<span class="hint">—</span>';
    tr.innerHTML = `
      <td>#${o.seq}</td>
      <td>${KIND_CN[o.kind]}${o.kind === "spread" ? "（同步）" : ""}</td>
      <td>${o.legs_text}</td>
      <td>${DIR_CN[o.direction]}</td>
      <td class="num">${o.lots}</td>
      <td class="num">${o.filled}</td>
      <td class="num">${o.remaining}</td>
      <td><span class="badge badge-${o.status}">${orderStatusText(o)}</span></td>
      <td><div class="fill-form">${ops}</div></td>`;
    tbody.appendChild(tr);
  }

  // 上限组合
  const meta = state.worst_meta;
  const over = state.max_margin > state.margin_limit;
  $("#worst-summary").innerHTML = `
    <span>最高保证金：<b class="${over ? "over-limit" : ""}">${fmt(state.max_margin)} 元</b></span>
    <span>组合数（顶点枚举）：<b>${fmt(meta.combinations)}</b></span>
    <span>达成时近月净持仓：<b>${signed(meta.near_position)} 手</b></span>
    <span>达成时远月净持仓：<b>${signed(meta.far_position)} 手</b></span>
    <span>对冲配对：<b>${meta.pairs} 对（每对减 80 元）</b></span>
    <span>超限额缺口：<b class="${over ? "over-limit" : ""}">${fmt(Math.max(0, state.max_margin - state.margin_limit))} 元</b></span>`;

  const wt = $("#worst-tbody");
  wt.innerHTML = "";
  $("#worst-empty").style.display = active.length === 0 ? "block" : "none";
  for (const f of state.worst_fills) {
    const tr = document.createElement("tr");
    tr.innerHTML = `
      <td>#${f.seq}（${KIND_CN[f.kind]}）</td>
      <td>${f.legs_text}</td>
      <td class="num">${f.fill_lots}</td>
      <td class="num">${f.remaining}</td>`;
    wt.appendChild(tr);
  }

  // 日志
  const logList = $("#log-list");
  logList.innerHTML = "";
  for (const line of state.logs.slice().reverse()) {
    const li = document.createElement("li");
    li.textContent = line;
    logList.appendChild(li);
  }
}

function orderPreview() {
  const kind = $("#order-kind").value;
  const dir = $("#order-direction").value;
  const leg = $("#order-leg").value;
  $("#leg-wrap").style.display = kind === "single" ? "" : "none";
  let text;
  if (kind === "spread") {
    const near = dir === "buy" ? "买 +1" : "卖 -1";
    const far = dir === "buy" ? "卖 -1" : "买 +1";
    text = `跨期单：近月${near} / 远月${far}（每手，两腿等量同步成交）`;
  } else {
    const month = leg === "near" ? "近月" : "远月";
    text = `单腿单：${month}${DIR_CN[dir]}（每手，可独立成交）`;
  }
  $("#order-preview").textContent = text;
}

function readOrderForm() {
  return {
    kind: $("#order-kind").value,
    leg: $("#order-leg").value,
    direction: $("#order-direction").value,
    lots: Number($("#order-lots").value),
  };
}

async function refresh() {
  state = await api("/api/state");
  render();
}

// 期初设置
$("#setup-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const payload = {
    cash: Number($("#setup-cash").value),
    near_position: Number($("#setup-near").value),
    far_position: Number($("#setup-far").value),
  };
  try {
    state = await api("/api/setup", { method: "POST", body: JSON.stringify(payload) });
    limitPlan = null;
    $("#btn-limit-apply").disabled = true;
    $("#limit-result").classList.add("hidden");
    $("#limit-value").value = state.margin_limit;
    render();
    showMessage("已按新参数重置演练，保证金限额同步设为期初资金。", "success");
  } catch (err) {
    showMessage(err.message);
  }
});

// 挂单类型/方向联动提示
$("#order-kind").addEventListener("change", orderPreview);
$("#order-direction").addEventListener("change", orderPreview);
$("#order-leg").addEventListener("change", orderPreview);

// 提交挂单
$("#order-form").addEventListener("submit", async (ev) => {
  if (ev.submitter && ev.submitter.id === "btn-trial") return;
  ev.preventDefault();
  try {
    const data = await api("/api/orders", {
      method: "POST",
      body: JSON.stringify(readOrderForm()),
    });
    state = data.snapshot;
    render();
    showMessage("挂单成功，已按新挂单重算上限。", "success");
  } catch (err) {
    if (err.payload && err.payload.trial) {
      showTrialModal(err.payload.trial, /*rejected=*/ true, err.message);
      showMessage(err.message, "error");
    } else {
      showMessage(err.message);
    }
    refresh(); // 拒单后原状态不变，拉回确认
  }
});

// 仅试算
$("#btn-trial").addEventListener("click", async () => {
  try {
    const data = await api("/api/orders/trial", {
      method: "POST",
      body: JSON.stringify(readOrderForm()),
    });
    showTrialModal(data.trial, /*rejected=*/ false, null);
  } catch (err) {
    showMessage(err.message);
  }
});

function showTrialModal(trial, rejected, errorText) {
  const head = rejected
    ? `<div class="trial-head reject">✗ ${errorText || "试挂超出保证金限额，拒单"}（原持仓和挂单不变）</div>`
    : `<div class="trial-head accept">✓ 试算通过：该单挂出后上限仍不超过保证金限额（未实际挂单）</div>`;
  const rows = trial.fills
    .map(
      (f) => `<tr>
        <td>${f.is_candidate ? "本次试挂单" : "活动挂单"}${f.seq ? " #" + f.seq : ""}</td>
        <td>${f.legs_text}</td>
        <td class="num">${f.fill_lots}</td>
        <td class="num">${f.remaining}</td>
      </tr>`
    )
    .join("");
  $("#trial-body").innerHTML = `
    ${head}
    <dl class="kv">
      <dt>账户资金</dt><dd>${fmt(trial.cash)} 元</dd>
      <dt>保证金限额（风控）</dt><dd>${fmt(trial.margin_limit)} 元</dd>
      <dt>试算最高保证金</dt><dd class="${trial.accepted ? "" : "over-limit"}">${fmt(trial.projected_max_margin)} 元</dd>
      <dt>当前持仓保证金</dt><dd>${fmt(trial.projected_current_margin)} 元</dd>
      <dt>超限额缺口</dt><dd class="${trial.shortfall > 0 ? "over-limit" : ""}">${fmt(trial.shortfall)} 元</dd>
      <dt>达成时近月 / 远月净持仓</dt><dd>${signed(trial.projected_near)} / ${signed(trial.projected_far)} 手</dd>
      <dt>对冲配对 / 枚举组合数</dt><dd>${trial.projected_pairs} 对 / ${fmt(trial.combinations)} 组</dd>
    </dl>
    <h3>达到最高保证金的一组成交手数</h3>
    <table class="table">
      <thead><tr><th>单据</th><th>合约腿</th><th>成交手数</th><th>剩余手数</th></tr></thead>
      <tbody>${rows || '<tr><td colspan="4" class="hint">该组合下没有单据需要成交。</td></tr>'}</tbody>
    </table>`;
  $("#trial-modal").classList.remove("hidden");
}
$("#trial-close").addEventListener("click", () => $("#trial-modal").classList.add("hidden"));
$("#trial-modal").addEventListener("click", (ev) => {
  if (ev.target.id === "trial-modal") $("#trial-modal").classList.add("hidden");
});

// ---- 风控限额调整 -------------------------------------------------------
function invalidateLimitPlan(text, hide = true) {
  limitPlan = null;
  $("#btn-limit-apply").disabled = true;
  if (hide) {
    $("#limit-result").classList.add("hidden");
    const stale = $("#limit-stale");
    stale.textContent = "";
    stale.style.display = "none";
  } else {
    const stale = $("#limit-stale");
    stale.textContent = text || "";
    stale.style.display = text ? "block" : "none";
  }
}

function syncLimitApply() {
  const canApply = !!limitPlan && limitPlan.feasible && !!state
    && limitPlan.book_token === state.book_token;
  $("#btn-limit-apply").disabled = !canApply;
  const stale = $("#limit-stale");
  if (limitPlan && limitPlan.feasible && !canApply) {
    stale.textContent = "预演后账面已变化，请重新预演后再提交。";
    stale.style.display = "block";
  } else {
    stale.textContent = "";
    stale.style.display = "none";
  }
}

function renderLimitPlan(plan) {
  limitPlan = plan;
  const shown = $("#limit-result");
  shown.classList.remove("hidden");

  const head = $("#limit-head");
  if (!plan.feasible) {
    head.className = "trial-head reject";
    head.textContent =
      `✗ 仅持仓保证金 ${fmt(plan.current_margin)} 元已超新限额 ${fmt(plan.limit)} 元，` +
      `缺口 ${fmt(plan.shortfall)} 元：无法通过撤单解决，原限额和委托保持不变。`;
  } else if (plan.cancelled.length === 0) {
    head.className = "trial-head accept";
    head.textContent =
      `✓ 无需撤单：现有全部委托在任意成交组合下最高保证金 ` +
      `${fmt(plan.max_margin)} 元，已在新限额 ${fmt(plan.limit)} 元内。`;
  } else {
    head.className = "trial-head accept";
    head.textContent =
      `✓ 方案可行：撤销 ${plan.cancelled_count} 笔单据、合计 ${fmt(plan.cancelled_lots)} 手，` +
      `调整后最高保证金 ${fmt(plan.max_margin)} 元 ≤ 新限额 ${fmt(plan.limit)} 元。`;
  }

  $("#limit-kv").innerHTML = `
    <dt>当前限额 → 新限额</dt><dd>${fmt(plan.current_limit)} → ${fmt(plan.limit)} 元</dd>
    <dt>仅持仓保证金</dt><dd>${fmt(plan.current_margin)} 元</dd>
    <dt>调整后最高保证金</dt><dd class="${plan.feasible && plan.max_margin > plan.limit ? "over-limit" : ""}">${fmt(plan.max_margin)} 元</dd>
    <dt>限额余量 ${plan.feasible ? "" : "（不可行）"}</dt><dd class="${plan.feasible && plan.limit_headroom < 0 ? "over-limit" : ""}">${plan.feasible ? fmt(plan.limit_headroom) + " 元" : "缺口 " + fmt(plan.shortfall) + " 元"}</dd>
    <dt>撤销剩余手数合计</dt><dd>${fmt(plan.cancelled_lots)} 手</dd>
    <dt>模拟顶点组合数</dt><dd>${fmt(plan.combinations)} 组 → 保留后 ${fmt(plan.retained_combinations)} 组</dd>
    <dt>达成时近月 / 远月净持仓</dt><dd>${signed(plan.near_position)} / ${signed(plan.far_position)} 手</dd>
    <dt>对冲配对数</dt><dd>${plan.pairs} 对</dd>`;

  $("#limit-cancel-tbody").innerHTML = plan.cancelled.map((o) => `
    <tr>
      <td>#${o.seq}</td>
      <td>${o.legs_text}</td>
      <td class="num">${o.filled}</td>
      <td class="num">${o.remaining}</td>
    </tr>`).join("");
  $("#limit-cancel-empty").style.display =
    plan.cancelled.length === 0 ? "block" : "none";

  $("#limit-retain-tbody").innerHTML = plan.retained.map((o) => `
    <tr>
      <td>#${o.seq}</td>
      <td>${o.legs_text}</td>
      <td class="num">${o.remaining}</td>
      <td class="num">${o.fill_lots}</td>
    </tr>`).join("");

  // 不可行时禁用生效按钮；可行时要求 token 与当前账面一致
  syncLimitApply();
}

$("#limit-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const limit = Number($("#limit-value").value);
  try {
    const data = await api("/api/limit/trial", {
      method: "POST",
      body: JSON.stringify({ limit }),
    });
    renderLimitPlan(data.plan);
    const p = data.plan;
    if (p.feasible) {
      showMessage(
        p.cancelled.length === 0
          ? "试算完成：无需撤单，可直接生效。"
          : `试算完成：需撤销 ${p.cancelled_count} 笔、${p.cancelled_lots} 手，可确认生效。`,
        "success",
      );
    } else {
      showMessage(`仅持仓已超新限额，缺口 ${p.shortfall} 元。`, "warn");
    }
  } catch (err) {
    invalidateLimitPlan();
    showMessage(err.message);
  }
});

$("#btn-limit-apply").addEventListener("click", async () => {
  if (!limitPlan) return;
  try {
    const data = await api("/api/limit", {
      method: "POST",
      body: JSON.stringify({
        limit: limitPlan.limit,
        book_token: limitPlan.book_token,
        plan_id: limitPlan.plan_id,
        cancel_order_ids: limitPlan.cancelled.map((o) => o.order_id),
      }),
    });
    state = data.snapshot;
    limitPlan = null;
    $("#btn-limit-apply").disabled = true;
    $("#limit-result").classList.add("hidden");
    render();
    showMessage(
      `限额已调整为 ${fmt(state.margin_limit)} 元，撤销 ${data.cancelled_count} 笔、` +
        `${fmt(data.cancelled_lots)} 手；调整后最高保证金 ${fmt(state.max_margin)} 元。` +
        "后续挂单与试挂均按新限额判断。",
      "success",
    );
  } catch (err) {
    // 旧方案不可用：清掉可提交状态并拉取最新账面
    invalidateLimitPlan(err.message, false);
    if (err.payload && err.payload.plan) renderLimitPlan(err.payload.plan);
    showMessage(err.message, "error");
    await refresh().catch(() => {});
  }
});

// 限额输入变化后，原预演方案不再对应该限额
$("#limit-value").addEventListener("input", () => {
  if (limitPlan && Number($("#limit-value").value) !== limitPlan.limit) {
    invalidateLimitPlan("限额已修改，请重新预演撤单方案。");
  }
});

// 成交 / 撤单（事件委托）
$("#orders-tbody").addEventListener("click", async (ev) => {
  const btn = ev.target.closest("[data-action='cancel']");
  if (!btn) return;
  ev.preventDefault();
  try {
    state = await api(`/api/orders/${btn.dataset.id}/cancel`, { method: "POST", body: "{}" });
    render();
    showMessage("已撤销未成交部分，并重新计算上限。", "success");
  } catch (err) {
    showMessage(err.message);
    await refresh().catch(() => {});
  }
});

$("#orders-tbody").addEventListener("submit", async (ev) => {
  const form = ev.target.closest("form[data-action='fill']");
  if (!form) return;
  ev.preventDefault();
  const input = form.querySelector("input[name='lots']");
  try {
    state = await api(`/api/orders/${form.dataset.id}/fill`, {
      method: "POST",
      body: JSON.stringify({ lots: Number(input.value) }),
    });
    render();
    showMessage("成交已登记，净持仓与剩余手数已更新，并重算上限。", "success");
  } catch (err) {
    showMessage(err.message);
    await refresh().catch(() => {});
  }
});

async function init() {
  orderPreview();
  try {
    state = await api("/api/state");
    $("#setup-cash").value = state.cash;
    $("#setup-near").value = state.near_position;
    $("#setup-far").value = state.far_position;
    if (!$("#limit-value").value) $("#limit-value").value = state.margin_limit;
    render();
  } catch (err) {
    showMessage(err.message);
  }
}

init();
