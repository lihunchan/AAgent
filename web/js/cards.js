// 会话里的卡片：需求卡、方案卡、回执、审查发现、派活卡、待拍板卡。

import { h, clear, pill, avatar, bullets, patchView, fmtDur, toast, DISPATCH_TONE } from "./dom.js";
import * as api from "./api.js";

const label = (text) => h("div", { class: "label", text });

// ------------------------------------------------------------ 需求卡 / 方案卡

export function specBody(spec, skipGoal) {
  return h("div", null,
    skipGoal ? null : [label("目标"), h("div", { text: spec.goal || "" })],
    label("验收标准"), bullets(spec.acceptance),
    label("不做什么"), bullets(spec.not_doing),
    (spec.constraints || []).length ? [label("限制"), bullets(spec.constraints)] : null);
}

export function specCard(spec, version, current) {
  return h("div", { class: "card" },
    h("div", { class: "card-head" },
      h("span", { class: "title", text: "需求卡" }), pill(`第 ${version} 版`), current ? null : pill("旧版")),
    h("div", { class: "card-body" },
      h("details", { open: current }, h("summary", { text: spec.goal || "展开" }), specBody(spec, true))));
}

export function planBody(plan) {
  const merged = plan.merged || {};
  const hasMerged = ["agreed", "adopted", "rejected", "undecided"].some((key) => (merged[key] || []).length);
  return h("div", null,
    label("目标"), h("div", { text: plan.goal || "" }),
    label("不做什么"), bullets(plan.not_doing),
    label("谁做什么"),
    h("table", { class: "steps" }, (plan.steps || []).map((step) =>
      h("tr", null, h("td", { text: step.who || "" }), h("td", { text: step.mode || "" }), h("td", { text: step.what || "" })))),
    label("怎么验证方向"), h("div", { text: plan.validation || "" }),
    (plan.assumptions || []).length ? [label("假设"), bullets(plan.assumptions)] : null,
    (plan.risks || []).length ? [label("风险"), bullets(plan.risks)] : null,
    hasMerged ? h("details", null, h("summary", { text: "两份方案是怎么合并的" }),
      (merged.agreed || []).length ? [label("两份一致的"), bullets(merged.agreed)] : null,
      (merged.adopted || []).length ? [label("采纳了对方的"), bullets(merged.adopted)] : null,
      (merged.rejected || []).length ? [label("没采纳的"), bullets(merged.rejected.map((r) => `${r.item}——${r.why}`))] : null,
      (merged.undecided || []).length ? [label("定不下来的，请你定"), bullets(merged.undecided)] : null) : null);
}

const PLAN_STATE = { proposed: ["待拍板", "warn"], approved: ["已拍板", "ok"], revise: ["已退回", ""], held: ["已搁置", ""] };

export function planCard(plan, version, state, foot) {
  const [text, tone] = PLAN_STATE[state] || [state, ""];
  return h("div", { class: "card" + (state === "proposed" ? " decision" : "") },
    h("div", { class: "card-head" }, h("span", { class: "title", text: "方案卡" }), pill(`第 ${version} 版`), pill(text, tone)),
    h("div", { class: "card-body" }, planBody(plan)),
    foot || null);
}

// ------------------------------------------------------------ 回执

export function findings(items) {
  return h("div", null, (items || []).map((item) => h("div", { class: "finding" },
    h("div", { class: "finding-title", text: item.title || "" }),
    item.how_it_happens ? h("div", null, h("span", { class: "muted", text: "怎么发生：" }), item.how_it_happens) : null,
    item.where ? h("div", { class: "small muted", text: "位置：" + item.where }) : null,
    item.fix_hint ? h("div", { class: "small muted", text: "修法：" + item.fix_hint }) : null,
    item.note ? h("div", { class: "small muted", text: item.note }) : null)));
}

const BUILD_STATUS = { done: ["全部完成", "ok"], partial: ["部分完成", "warn"], blocked: ["做不下去", "bad"] };
const CLAIM = { true: ["属实", "ok"], false: ["有误", "bad"], unsure: ["存疑", "warn"] };

export function receiptBody(mode, receipt) {
  if (!receipt) return h("div", { class: "faint", text: "没有交回内容。" });
  if (mode === "build") {
    const [text, tone] = BUILD_STATUS[receipt.status] || [receipt.status, ""];
    return h("div", null,
      h("div", { class: "row" }, pill(text, tone)), h("div", { text: receipt.summary || "" }),
      label("它说改了这些文件"), bullets(receipt.changed_files),
      (receipt.tests_run || []).length ? [label("它说跑了这些检查"),
        bullets(receipt.tests_run.map((t) => `${t.command}：${t.passed ? "通过" : "未通过"}${t.note ? "（" + t.note + "）" : ""}`))] : null,
      (receipt.verified || []).length ? [label("它说核对过"), bullets(receipt.verified)] : null,
      (receipt.open_questions || []).length ? [label("没解决的问题"), bullets(receipt.open_questions)] : null,
      (receipt.risks || []).length ? [label("风险"), bullets(receipt.risks)] : null,
      receipt.handoff ? [label("需要移交"), h("div", { text: receipt.handoff })] : null);
  }
  if (mode === "propose") {
    return h("div", null,
      h("div", { text: receipt.summary || "" }),
      label("做法"), h("div", { text: receipt.approach || "" }),
      label("步骤"), bullets(receipt.steps, true),
      label("不做什么"), bullets(receipt.not_doing),
      (receipt.assumptions || []).length ? [label("假设"), bullets(receipt.assumptions)] : null,
      (receipt.speculations || []).length ? [label("推测（没有依据，需要核实）"), bullets(receipt.speculations)] : null,
      (receipt.risks || []).length ? [label("风险"), bullets(receipt.risks)] : null,
      label("最便宜的验证办法"), h("div", { text: receipt.cheapest_validation || "" }));
  }
  if (mode === "consult") {
    return h("div", null,
      h("div", { text: receipt.overall || "" }),
      label("修改建议"),
      h("div", null, (receipt.changes || []).map((c) => h("div", { class: "finding" },
        h("div", { class: "finding-title", text: c.where || "" }),
        h("div", null, h("span", { class: "muted", text: "现在：" }), c.current || ""),
        h("div", null, h("span", { class: "muted", text: "建议：" }), c.suggested || ""),
        h("div", { class: "small muted", text: c.why || "" })))),
      (receipt.keep || []).length ? [label("不要改的地方"), bullets(receipt.keep)] : null,
      (receipt.speculations || []).length ? [label("推测（需要对照实际功能核实）"), bullets(receipt.speculations)] : null);
  }
  if (mode === "review") {
    const pass = receipt.verdict === "pass";
    return h("div", null,
      h("div", { class: "row" }, pill(pass ? "可以合并" : "有拦上线的问题", pass ? "ok" : "bad")),
      (receipt.blockers || []).length ? [label("拦上线"), findings(receipt.blockers)] : null,
      (receipt.suggestions || []).length ? [label("建议（不拦上线）"), findings(receipt.suggestions)] : null,
      label("实际看了"), h("div", { text: receipt.scope_checked || "" }));
  }
  if (mode === "verify") {
    return h("div", null,
      h("div", { text: receipt.summary || "" }),
      h("div", null, (receipt.claims || []).map((c) => {
        const [text, tone] = CLAIM[c.status] || [c.status, ""];
        return h("div", { class: "finding" },
          h("div", { class: "row" }, pill(text, tone), h("span", { class: "finding-title", text: c.claim || "" })),
          h("div", { class: "small muted", text: c.evidence || "" }));
      })));
  }
  return h("pre", { class: "patch", text: JSON.stringify(receipt, null, 2) });
}

export function measuredBody(mode, measured) {
  if (!measured) return h("div", { class: "faint", text: "内核还没有检查。" });
  if (mode !== "build") {
    return h("div", null,
      h("div", { text: "结构校验通过，内容非空。" }),
      measured.downgraded ? h("div", { class: "diff-flag", text: `有 ${measured.downgraded} 条"拦上线"没写清触发路径，已降为建议。` }) : null);
  }
  const oos = new Set(measured.out_of_scope || []);
  const stat = measured.stat;
  return h("div", null,
    label("git 里实际改动的文件"),
    (measured.files || []).length
      ? h("ul", { class: "list-tight" }, measured.files.map((file) =>
        h("li", { class: oos.has(file) ? "diff-flag" : "" }, file, oos.has(file) ? "（超出可写范围）" : "")))
      : h("span", { class: "faint", text: "（没有改动）" }),
    stat ? h("div", { class: "small muted", text: `共 ${stat.files} 个文件，+${stat.added} −${stat.deleted}` }) : null,
    (measured.mismatch || []).length ? [label("和回执对不上"),
      h("div", { class: "diff-flag", text: measured.mismatch.join("、") })] : null,
    label("内核自己跑的检查"),
    (measured.checks || []).length
      ? h("ul", { class: "list-tight" }, measured.checks.map((c) =>
        h("li", { class: c.new_failure ? "diff-flag" : "" },
          `${c.name}：${c.passed ? "通过" : (c.known_failure ? "未通过（开工前就没过）" : "未通过")}`,
          c.launch_failed ? "（检查未启动）" : (c.sandboxed === false ? "（未隔离运行）" : ""))))
      : h("span", { class: "faint", text: "这个项目没有配置检查命令。" }));
}

// ------------------------------------------------------------ 派活卡

const PACKET_FIELD = {
  role_card: "职位卡", project_rules: "项目规范", human_words: "你的原话", spec: "需求卡", order: "派活单",
  background: "事实背景", files: "相关文件", draft: "草稿", claims: "待核对的说法", review: "待审的改动",
};

function orderBody(mode, order) {
  if (mode === "build") {
    return h("div", null,
      label("目标"), h("div", { text: order.goal || "" }),
      order.interface ? [label("已经定死的接口"), h("div", { text: order.interface })] : null,
      label("验收标准"), bullets(order.acceptance),
      label("可写范围"), bullets(order.owned_paths),
      (order.also_change || []).length ? [label("要一起改的同类"), bullets(order.also_change)] : null,
      (order.not_to_do || []).length ? [label("不要做"), bullets(order.not_to_do)] : null,
      order.background ? [label("事实背景"), h("div", { text: order.background })] : null);
  }
  if (mode === "consult") {
    return h("div", null, label("给谁用的"), h("div", { text: order.audience || "" }),
      label("要让人做成什么"), h("div", { text: order.goal || "" }), label("草稿"), h("div", { text: order.draft || "" }));
  }
  if (mode === "verify") return h("div", null, label("待核对的说法"), bullets(order.claims));
  if (mode === "review") {
    return h("div", null, h("div", { text: `第 ${order.round || 1} 轮审查。` }),
      (order.covers || []).length ? h("div", { class: "small muted", text: "负责审这些执行端写的提交：" + order.covers.join("、") }) : null,
      order.note ? h("div", { text: order.note }) : null);
  }
  return h("div", null, label("事实背景"), h("div", { text: order.background || "（没有额外背景）" }));
}

function packetBody(packet) {
  const fields = (packet.fields || []).map((key) => PACKET_FIELD[key] || key);
  return h("div", null,
    h("div", { class: "small muted", text: "这是内核实际发给这个职位的内容清单。总调度的聊天记录和草稿从不在其中。" }),
    label("带了这些"), bullets(fields),
    (packet.files || []).length ? [label("文件"), bullets(packet.files.map((f) =>
      f.inline ? `${f.path}（内容随包发出，${f.bytes} 字节）` : `${f.path}（只给路径，由对方在工作树里读）`))] : null,
    h("div", { class: "small faint", text: `共约 ${packet.chars || 0} 个字符。` }));
}

export function dispatchCard(d, ctx) {
  const store = ctx.expanded;
  const entry = store.get(d.id) || { open: false, tab: "receipt", data: null, state: "" };
  const body = h("div", { class: "card-body hidden" });
  // 用时只算实际运行的时间：等验收、等合并不算在它头上
  const elapsed = d.work_s ? fmtDur(d.work_s) : "";
  const live = ["queued", "preparing", "running", "gating", "merging"].includes(d.state);

  const toggle = h("button", { class: "btn ghost small", type: "button" }, entry.open ? "收起" : "展开");
  const card = h("div", { class: "card tinted", role_color: d.color },
    h("div", { class: "card-head" },
      avatar({ name: d.role_name, color: d.color, icon: d.icon }),
      h("div", { class: "grow" },
        h("div", { class: "row wrap" },
          h("span", { class: "title", text: d.role_name }),
          h("span", { class: "muted", text: d.mode_label }),
          h("span", { class: "faint small", text: d.short }),
          pill(d.label, DISPATCH_TONE[d.state] || ""),
          d.rework ? pill(`返工 ${d.rework} 次`, "warn") : null,
          d.stale ? pill("基于旧版需求", "warn") : null,
          d.origin === "human" ? pill("你直接派的") : null),
        h("div", { class: "dispatch-meta" },
          live ? h("span", { class: "spinner" }) : null,
          h("span", { text: `${d.model} · ${d.vendor_label}` }),
          elapsed ? h("span", { text: "用时 " + elapsed }) : null,
          d.note ? h("span", { text: d.note }) : null),
        d.summary ? h("div", { text: d.summary }) : null),
      toggle),
    body);

  async function load() {
    try {
      entry.data = await api.get(`/api/dispatches/${encodeURIComponent(d.id)}`);
      entry.state = d.state;
    } catch (error) {
      entry.data = null;
      toast(error.message, true);
    }
  }

  function render() {
    clear(body);
    body.classList.toggle("hidden", !entry.open);
    toggle.textContent = entry.open ? "收起" : "展开";
    if (!entry.open) return;
    if (!entry.data) { body.append(h("div", { class: "row muted" }, h("span", { class: "spinner" }), "加载中")); return; }
    const data = entry.data;
    const tabs = [["receipt", "回执"], ["order", "派活单"], ["packet", "发出的内容"]];
    if (data.patch) tabs.push(["patch", "改动"]);
    if (!tabs.some(([key]) => key === entry.tab)) entry.tab = "receipt";
    body.append(h("div", { class: "tabs", role: "tablist" }, tabs.map(([key, text]) =>
      h("button", { class: "tab", role: "tab", type: "button", "aria-selected": String(entry.tab === key),
        onclick: () => { entry.tab = key; store.set(d.id, entry); render(); reveal(); } }, text))));
    if (entry.tab === "receipt") {
      body.append(h("div", { class: "two-col" },
        h("div", null, h("div", { class: "col-title", text: "它自己说的" }), receiptBody(data.mode, data.receipt)),
        h("div", null, h("div", { class: "col-title", text: "内核实测" }), measuredBody(data.mode, data.measured))));
    } else if (entry.tab === "order") body.append(orderBody(data.mode, data.order || {}));
    else if (entry.tab === "packet") body.append(packetBody(data.packet || {}));
    else if (entry.tab === "patch") body.append(patchView(data.patch));
    if (data.open && ["queued", "preparing", "running"].includes(data.state)) {
      body.append(h("div", { class: "row" }, h("button", {
        class: "btn small danger", type: "button",
        onclick: async () => {
          try { await api.post(`/api/dispatches/${encodeURIComponent(d.id)}/cancel`); ctx.refresh(); } catch (error) { toast(error.message, true); }
        } }, "取消这次派活")));
    }
  }

  // 展开后把卡片滚进视野：它常常在会话最底下，展开的内容会落到可见区域之外
  const reveal = () => { if (entry.open) card.scrollIntoView({ block: "nearest" }); };

  toggle.addEventListener("click", async () => {
    entry.open = !entry.open;
    store.set(d.id, entry);
    render();
    reveal();
    if (entry.open && (!entry.data || entry.state !== d.state)) { await load(); render(); reveal(); }
  });

  if (entry.open) {
    render();
    if (!entry.data || entry.state !== d.state) load().then(render);
  }
  return card;
}

// ------------------------------------------------------------ 待拍板卡

function noteInput(decision, ctx, placeholder) {
  const input = h("textarea", { class: "input", rows: 2, placeholder, "aria-label": placeholder });
  input.value = ctx.drafts.get(decision.id) || "";
  input.addEventListener("input", () => ctx.drafts.set(decision.id, input.value));
  return input;
}

export function decisionCard(decision, ctx) {
  const body = decision.body || {};
  const buttons = [];
  let note = null;
  let detail = null;
  let needNoteFor = [];

  let pick = null;          // 返回要随答案带上的勾选清单；null 表示这种卡片没有清单

  const act = (text, answer, cls) => {
    const button = h("button", { class: "btn " + (cls || ""), type: "button" }, text);
    button.addEventListener("click", async () => {
      const value = note ? note.value.trim() : "";
      if (needNoteFor.includes(answer) && !value) { toast("先写一句话说明。", true); if (note) note.focus(); return; }
      const payload = { answer, note: value };
      if (pick && answer === "allow") {
        payload.pick = pick();
        if (!payload.pick.length) { toast("没有勾选任何命令。都不想放行的话，点“不允许”。", true); return; }
      }
      buttons.forEach((b) => { b.disabled = true; });
      try {
        const out = await api.post(`/api/decisions/${decision.id}/resolve`, payload);
        ctx.drafts.delete(decision.id);
        if (out && out.message) toast(out.message);
        if (ctx.onDone) ctx.onDone();
      } catch (error) {
        toast(error.message, true);
        buttons.forEach((b) => { b.disabled = false; });
      }
    });
    buttons.push(button);
    return button;
  };

  switch (decision.kind) {
    case "plan":
      detail = decision.plan ? planBody(decision.plan) : h("div", { class: "muted", text: "方案卡在会话里。" });
      note = noteInput(decision, ctx, "要改哪里（选\"改一改\"时必填）");
      needNoteFor = ["revise"];
      act("拍板开工", "approve", "accent"); act("改一改", "revise"); act("先别做", "hold", "ghost");
      break;
    case "merge":
      detail = h("div", null,
        h("div", { text: body.overridden ? "审查没有全过，你已经允许合并。" : "全部门禁已通过。" }),
        body.suggestions ? h("div", { class: "small muted", text: `审查另有 ${body.suggestions} 条不拦上线的建议。` }) : null,
        h("div", { class: "small muted", text: "合并只做快进：合不了会原样告诉你，不会动你的文件。" }));
      act("合并到主干", "merge", "accent"); act("先不合并，结束任务", "keep", "ghost");
      break;
    case "acceptance":
      detail = h("div", null,
        h("div", { text: `${body.role || "职位"} 交回了结果，机器检查已通过。展开会话里的派活卡可以看改动。` }),
        h("div", { class: "small muted", text: "采纳只是合进这个任务的分支；要进主干，还要送审，过了异厂商审查才能合并。" }));
      note = noteInput(decision, ctx, "退回的原因（选\"退回\"时必填，具体到文件和现象）");
      needNoteFor = ["return"];
      act("采纳并合入", "accept", "accent"); act("退回", "return"); act("弃用", "drop", "ghost");
      break;
    case "denied": {
      const risky = new Set(body.risky || []);
      const boxes = (body.commands || []).map((command) => {
        const box = h("input", { type: "checkbox", checked: !risky.has(command), value: command });
        return [command, box];
      });
      pick = () => boxes.filter(([, box]) => box.checked).map(([command]) => command);
      detail = h("div", null,
        (body.examples || []).length ? [label("它想运行的命令（原样）"),
          h("ul", { class: "list-tight mono" }, body.examples.map((text) => h("li", { text })))] : null,
        boxes.length ? [label("勾上的前缀会被放行：以后这个项目里以它开头的命令都不再拦"),
          h("div", { class: "stack tight" }, boxes.map(([command, box]) => h("label", { class: "check" }, box,
            h("span", { class: "mono", text: command }),
            risky.has(command) ? pill("范围大，默认不勾", "warn") : null)))] : null,
        (body.others || []).length ? [label("其他被拦下的动作（不能在这里放行）"), bullets(body.others)] : null);
      note = noteInput(decision, ctx, "不允许的话，想让它怎么做（可不填）");
      if (boxes.length) act("允许勾选的", "allow", "accent");
      act("不允许", "deny");
      break;
    }
    case "question":
      detail = h("div", { text: body.what || "" });
      note = noteInput(decision, ctx, "你的回答");
      needNoteFor = ["answer"];
      act("回答", "answer", "accent");
      break;
    case "limit":
      detail = h("div", { text: `总调度已经连续自动推进了 ${body.turns || ""} 回合而没有等你发话。可能在兜圈子，看一眼会话再决定。` });
      act("让它继续", "continue", "accent"); act("到此为止", "stop");
      break;
    case "tripwire": {
      const stat = body.stat || {};
      const limit = body.limit || {};
      detail = h("div", { text: `它登记的是小活，但实际改了 ${stat.files} 个文件、${stat.lines} 行（小活的界线是 ${limit.files} 个文件、${limit.lines} 行）。` });
      act("按小活继续", "continue", "accent"); act("要求补一份方案", "plan");
      break;
    }
    case "review_exhausted":
      detail = h("div", null, h("div", { text: `审查 ${body.round} 轮后仍有拦上线的问题：` }), findings(body.blockers));
      note = noteInput(decision, ctx, "要允许合并的话，写一句理由（会记入账本）");
      needNoteFor = ["allow"];
      act("再修一轮", "again", "accent"); act("允许合并", "allow"); act("放弃任务", "abandon", "ghost danger");
      break;
    case "review_failed":
    case "review_unavailable":
      detail = h("div", { text: body.detail || (decision.kind === "review_unavailable"
        ? `没有可用的异厂商审查者（缺：${(body.missing || []).join("、")}）。`
        : "这一轮审查没有完成。") });
      note = noteInput(decision, ctx, "要跳过审查合并的话，写一句理由（会记入账本）");
      needNoteFor = ["allow"];
      act("重试", "retry", "accent"); act("不审了，允许合并", "allow"); act("放弃任务", "abandon", "ghost danger");
      break;
    case "host_failed":
      detail = h("div", { text: body.detail || "总调度没能完成回合。" });
      act("重试", "retry", "accent"); act("结束任务", "stop");
      break;
    case "interrupted":
      detail = h("div", { text: "发一条消息它会接着做，或者直接让它继续。" });
      act("让它继续", "continue", "accent");
      break;
    default:
      detail = h("div", { class: "muted", text: "未知类型：" + decision.kind });
  }

  return h("div", { class: "card decision" },
    h("div", { class: "card-head" },
      h("span", { class: "title grow", text: decision.title }),
      ctx.showTask && decision.task_id ? h("a", { class: "btn ghost small", href: `#/task/${decision.task_id}` },
        decision.task_id, decision.task_title ? " · " + decision.task_title.slice(0, 16) : "") : null),
    h("div", { class: "card-body stack" }, detail, note),
    h("div", { class: "card-foot" }, buttons));
}
