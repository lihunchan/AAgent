// 任务页：会话、待拍板、总调度实时状态、输入框、右侧信息栏。

import { h, clear, fill, pill, avatar, md, bullets, fmtTime, fmtDur, fmtNum, toast, openDrawer, TASK_TONE, DISPATCH_TONE } from "./dom.js";
import * as api from "./api.js";
import { createComposer } from "./composer.js";
import { specCard, planCard, receiptBody, findings, dispatchCard, decisionCard } from "./cards.js";

export function mountTask(root, taskId, app) {
  const st = {
    view: null, expanded: new Map(), drafts: new Map(), nodes: new Map(), dockSig: null,
    timer: null, stick: true, liveText: "", dead: false, timeline: null,
  };

  const head = h("div", { class: "task-head" });
  const banner = h("div", { class: "task-banner" });
  const threadInner = h("div", { class: "thread-inner" });
  const thread = h("div", { class: "thread", tabindex: "0", "aria-label": "会话" }, threadInner);
  const dockInner = h("div", { class: "dock-inner" });
  const liveInner = h("div", { class: "live-inner" });
  const live = h("div", { class: "live hidden" }, liveInner);
  const info = h("aside", { class: "task-info", "aria-label": "任务信息" });
  const composer = createComposer({ roles: [], onSend });

  root.append(h("div", { class: "task-view" },
    h("div", { class: "task-col" }, head, banner, thread, h("div", { class: "dock" }, dockInner), live, composer.el),
    info));

  // 贴底：人没有往上翻的时候，新内容来了就跟到最底下。
  // 待拍板区和实时状态条的高度会变，会话区跟着伸缩，所以除了重画之后，尺寸一变也要重新贴一次。
  const stickNow = () => { if (st.stick) thread.scrollTop = thread.scrollHeight; };
  thread.addEventListener("scroll", () => {
    st.stick = thread.scrollHeight - thread.scrollTop - thread.clientHeight < 90;
  });
  const sizeWatch = new ResizeObserver(stickNow);
  sizeWatch.observe(thread);
  sizeWatch.observe(threadInner);

  async function load() {
    if (st.dead) return;
    try {
      st.view = await api.get(`/api/tasks/${encodeURIComponent(taskId)}`);
    } catch (error) {
      if (error.status === 404) {
        fill(root, h("div", { class: "empty" }, h("h2", { text: "没有这个任务" }), h("p", { text: "它可能属于另一个数据目录。" })));
        return;
      }
      toast(error.message, true);
      return;
    }
    render();
  }

  function schedule() {
    clearTimeout(st.timer);
    st.timer = setTimeout(load, 140);
  }

  async function onSend(text, mode) {
    try {
      const out = await api.post(`/api/tasks/${encodeURIComponent(taskId)}/messages`, { text, mode });
      if (out && out.route === "refused") toast(out.message, true);
      st.stick = true;
      schedule();
    } catch (error) {
      toast(error.message, true);
      throw error;
    }
  }

  async function action(name, confirmText) {
    if (confirmText && !window.confirm(confirmText)) return;
    try {
      await api.post(`/api/tasks/${encodeURIComponent(taskId)}/${name}`);
      schedule();
    } catch (error) {
      toast(error.message, true);
    }
  }

  // ---------------------------------------------------------- 头部
  function renderHead(view) {
    const task = view.task;
    fill(head, 
      h("h1", { class: "grow", text: task.title, title: task.title }),
      h("span", { class: "faint small", text: task.id }),
      pill(task.label, TASK_TONE[task.state] || ""),
      task.blocked ? pill(task.blocked_label, task.blocked === "tripped" ? "bad" : "warn") : null,
      h("button", { class: "btn ghost small only-narrow", type: "button", onclick: openInfo }, "详情"),
      h("button", { class: "btn ghost small", type: "button", onclick: openTimeline }, "时间线"),
      task.can_submit ? h("button", { class: "btn small accent", type: "button", title: "过机器检查和异厂商审查，通过后才能合并主干",
        onclick: () => action("submit") }, "送审") : null,
      view.host.running ? h("button", { class: "btn small", type: "button", onclick: () => action("interrupt") }, "打断") : null,
      task.open && view.host.turns > 0 && !view.host.running
        ? h("button", { class: "btn ghost small", type: "button", title: "下一回合带着简报换一个新会话",
          onclick: () => action("rotate") }, "换新会话") : null,
      task.open ? h("button", { class: "btn ghost small danger", type: "button",
        onclick: () => action("cancel", "取消这个任务？正在运行的进程会被中断，已做的改动留在任务分支上。") }, "取消任务") : null);

    clear(banner);
    if (task.blocked === "host_unavailable") {
      banner.append(h("div", { class: "banner" }, h("b", { text: "总调度暂不可用" }), h("span", { text: task.blocked_note })));
    } else if (task.open && !view.host.available) {
      banner.append(h("div", { class: "banner" }, h("b", { text: "总调度暂不可用" }),
        h("span", { text: "它的执行端没有连接或不可用。用 @ 开头直接点职位仍然可以派活；采纳之后点右上角的“送审”，门禁照常把关。" })));
    } else if (!view.project.is_git && task.open) {
      const note = task.waiting_for_writer
        ? `写入正在排队。任务 ${task.waiting_for_writer} 结束后，本任务会自动继续。`
        : "同一时间只允许一个写任务。";
      banner.append(h("div", { class: "banner info", text: "这个项目没有启用 git，改动直接落在文件夹里，无法隔离和回滚。" + note }));
    }
  }

  // ---------------------------------------------------------- 会话
  // 消息作者对应的职位：名字、颜色、头像。找不到（比如职位已停用）就用灰色和名字的第一个字。
  function roleLook(view, name) {
    const role = view.roles.find((r) => r.name === name || r.id === name);
    return { name, color: role ? role.color : "#64748b", icon: role ? role.icon : "" };
  }

  function sysLine(text, warn) {
    return h("div", { class: "sys-line" + (warn ? " warn" : ""), text });
  }

  function renderMessage(m, view) {
    const meta = m.meta || {};
    if (m.author_kind === "human") {
      return h("div", { class: "msg human" }, h("div", { class: "bubble", text: m.body }));
    }
    if (m.author_kind === "host") {
      return h("div", { class: "msg host" }, avatar({ name: m.author, color: view.host.color, icon: view.host.icon }),
        h("div", { class: "msg-body" },
          h("div", { class: "msg-name" }, h("b", { text: m.author }), h("span", { class: "faint", text: fmtTime(m.created_at) })),
          md(m.body)));
    }
    if (m.author_kind === "role") {
      const look = roleLook(view, m.author);
      const color = look.color;
      return h("div", { class: "msg role" }, avatar(look),
        h("div", { class: "msg-body" },
          h("div", { class: "msg-name" }, h("b", { text: m.author }), h("span", { class: "faint", text: fmtTime(m.created_at) })),
          meta.receipt
            ? h("div", { class: "card tinted", role_color: color }, h("div", { class: "card-body" },
              h("div", { class: "label", text: "" }), receiptBody(meta.mode, meta.receipt)))
            : md(m.body)));
    }
    switch (meta.kind) {
      case "triage":
        return h("div", { class: "sys-line" }, h("b", { text: meta.size === "small" ? "分诊：小活" : "分诊：大活" }), " — " + m.body);
      case "spec":
        return specCard(meta.spec || {}, meta.version, meta.version === view.task.spec_version);
      case "plan": {
        const current = view.plan && meta.version === view.plan.version;
        return planCard(meta.plan || {}, meta.version, current ? view.plan.state : "revise");
      }
      case "question":
        return h("div", { class: "card" }, h("div", { class: "card-head" }, h("span", { class: "title", text: "总调度想请你定" })),
          h("div", { class: "card-body" }, md(m.body)));
      case "review_result": {
        const pass = meta.verdict === "pass";
        return h("div", { class: "card" },
          h("div", { class: "card-head" }, h("span", { class: "title", text: `第 ${meta.round} 轮审查` }),
            pill(pass ? "通过" : "未通过", pass ? "ok" : "bad"),
            pass && meta.suggestions ? h("span", { class: "muted small", text: `另有 ${meta.suggestions} 条建议` }) : null),
          pass ? null : h("div", { class: "card-body" }, h("div", { class: "label", text: "拦上线" }), findings(meta.blockers)));
      }
      case "plan_decision":
      case "answer":
      case "override":
        return h("div", { class: "sys-line" }, h("b", { text: "你" }), "：" + m.body);
      default:
        return sysLine(m.body, meta.level === "warn");
    }
  }

  // 按键复用节点：没变的消息和卡片原样留在页面上，展开状态、选中的文字、滚动位置都不受刷新影响。
  function renderThread(view) {
    const items = [];
    for (const m of view.messages) {
      const kind = (m.meta || {}).kind;
      let sig = "";
      if (kind === "spec") sig = String(view.task.spec_version);
      else if (kind === "plan") sig = view.plan ? `${view.plan.version}:${view.plan.state}` : "";
      items.push({ key: "m" + m.id, sig, at: m.created_at, order: 0, make: () => renderMessage(m, view) });
    }
    for (const d of view.dispatches) {
      const sig = d.open ? String(Date.now()) : [d.state, d.rework, d.stale, d.note, d.summary, d.ended_at].join("|");
      items.push({ key: "d" + d.id, sig, at: d.created_at, order: 1,
        make: () => dispatchCard(d, { expanded: st.expanded, refresh: schedule }) });
    }
    items.sort((a, b) => a.at - b.at || a.order - b.order);
    if (!items.length) items.push({ key: "empty", sig: "", make: () => h("div", { class: "sys-line", text: "还没有消息。" }) });
    const seen = new Set();
    const wanted = items.map((item) => {
      seen.add(item.key);
      const old = st.nodes.get(item.key);
      if (old && old.sig === item.sig) return old.node;
      const node = item.make();
      st.nodes.set(item.key, { sig: item.sig, node });
      return node;
    });
    for (const key of Array.from(st.nodes.keys())) if (!seen.has(key)) st.nodes.delete(key);
    wanted.forEach((node, index) => {
      const current = threadInner.children[index];
      if (current !== node) threadInner.insertBefore(node, current || null);
    });
    while (threadInner.children.length > wanted.length) threadInner.lastChild.remove();
  }

  // ---------------------------------------------------------- 待拍板与实时状态
  function renderDock(view) {
    // 待拍板的事没变就不重画：正在写的退回理由和光标不会被冲掉
    const sig = view.decisions.map((d) => d.id).join(",");
    if (sig === st.dockSig) return;
    st.dockSig = sig;
    clear(dockInner);
    for (const decision of view.decisions) {
      dockInner.append(decisionCard(decision, { drafts: st.drafts, onDone: () => { schedule(); app.refresh(); } }));
    }
  }

  function activityText(item) {
    if (!item) return "";
    if (item.kind === "tool") return `${item.name || ""} ${item.detail || ""}`.trim();
    return (item.text || "").replace(/\s+/g, " ");
  }

  function renderLive() {
    const view = st.view;
    if (!view) return;
    const hostState = view.host;
    clear(liveInner);
    if (hostState.running) {
      live.classList.remove("hidden");
      const since = hostState.since ? fmtDur(Date.now() / 1000 - hostState.since) : "";
      liveInner.append(h("span", { class: "spinner" }),
        h("b", { text: hostState.name }),
        pill(hostState.access === "write" ? "可写" : "只读", hostState.access === "write" ? "info" : ""),
        h("span", { class: "live-text", text: st.liveText || "正在处理" }),
        h("span", { class: "faint", text: since }));
    } else if (hostState.pending > 0 && view.task.open && !view.task.blocked) {
      live.classList.remove("hidden");
      liveInner.append(h("span", { class: "spinner" }), h("span", { text: `${hostState.name}马上开始处理 ${hostState.pending} 条新消息` }));
    } else {
      live.classList.add("hidden");
    }
  }

  // ---------------------------------------------------------- 右侧信息栏
  function line(k, v) {
    return h("div", { class: "info-line" }, h("span", { class: "k", text: k }), h("span", { class: "v" }, v));
  }

  function openInfo() {
    if (st.view) openDrawer("任务信息", h("div", { class: "task-info in-drawer" }, infoSections(st.view)));
  }

  function renderInfo(view) {
    fill(info, infoSections(view));
  }

  function infoSections(view) {
    const task = view.task;
    const hostState = view.host;
    const ctx = hostState.context || {};
    const flights = view.dispatches.filter((d) => d.open);
    return [
      h("section", null, h("h3", { text: "环境" }),
        line("项目", view.project.name),
        line("位置", h("span", { class: "mono", text: view.project.path })),
        view.project.is_git
          ? [line("任务分支", h("span", { class: "mono", text: task.branch || "开工时创建" })), line("基线", view.project.base_branch || "当前分支")]
          : line("隔离", h("span", { class: "pill warn", text: "未启用 git" }))),
      h("section", null, h("h3", { text: "总调度" }),
        line("席位", hostState.seat_label || "—"),
        line("回合", `${hostState.turns} 回合` + (hostState.auto_turns ? `，其中连续自动 ${hostState.auto_turns} 回合` : "")),
        task.triage ? line("分诊", (task.triage === "small" ? "小活" : "大活") + (task.triage_reason ? "：" + task.triage_reason : "")) : null,
        ctx.window ? [line("上下文", `${fmtNum(ctx.used)} / ${fmtNum(ctx.window)}`),
          h("div", { class: "bar" }, (() => { const i = h("i"); i.style.width = Math.min(100, (ctx.used / ctx.window) * 100).toFixed(1) + "%"; return i; })())] : null),
      h("section", null, h("h3", { text: view.spec ? `需求卡 · 第 ${view.spec.version} 版` : "需求卡" }),
        view.spec
          ? [h("div", { text: view.spec.body.goal || "" }), h("div", { class: "label", text: "验收标准" }), bullets(view.spec.body.acceptance)]
          : h("div", { class: "faint small", text: "总调度还没有写需求卡。" })),
      h("section", null, h("h3", { text: "在途派活" }),
        flights.length
          ? flights.map((d) => h("div", { class: "flight" }, avatar({ name: d.role_name, color: d.color, icon: d.icon }, "small"),
            h("span", { class: "grow", text: `${d.role_name} · ${d.mode_label}` }), pill(d.label, DISPATCH_TONE[d.state] || "")))
          : h("div", { class: "faint small", text: "没有" })),
      h("section", null, h("h3", { text: "本任务用量" }),
        Object.keys(view.usage).length
          ? Object.values(view.usage).map((u) => line(u.label, `${u.calls} 次 · 入 ${fmtNum(u.input)} 出 ${fmtNum(u.output)}` + (u.cost_usd ? ` · 约 $${u.cost_usd}` : "")))
          : h("div", { class: "faint small", text: "还没有调用" }))];
  }

  // ---------------------------------------------------------- 时间线
  function openTimeline() {
    const list = h("div", { class: "timeline" });
    const status = h("div", { class: "faint", text: "加载中" });
    let cursor = 0, latest = 0, loading = false, timer = null;
    const drawer = openDrawer(`时间线 · ${taskId}`, h("div", null, list, status), () => {
      clearTimeout(timer);
      st.timeline = null;
    });

    async function loadPages() {
      if (loading || !list.isConnected) return;
      loading = true;
      try {
        let more;
        do {
          const page = await api.get(`/api/tasks/${encodeURIComponent(taskId)}/timeline?after=${cursor}`);
          if (!list.isConnected) return;
          const follow = drawer.body.scrollHeight - drawer.body.scrollTop - drawer.body.clientHeight < 60;
          const rows = document.createDocumentFragment();
          for (const event of page.events) {
            rows.append(h("div", { class: "tl-item" }, h("span", { class: "tl-time", text: fmtTime(event.ts) }),
              h("span", { text: event.text })));
          }
          list.append(rows);
          cursor = page.next_after;
          more = page.has_more || cursor < latest;
          status.textContent = list.childElementCount || more ? "" : "还没有事件。";
          if (follow) drawer.body.scrollTop = drawer.body.scrollHeight;
        } while (more);
      } catch (error) {
        if (list.isConnected) fill(status, error.message, " ", h("button", { class: "btn small", type: "button", onclick: loadPages }, "重试"));
      } finally {
        loading = false;
      }
    }
    st.timeline = {
      update(seq) {
        latest = Math.max(latest, seq);
        if (loading || timer || cursor >= latest) return;
        timer = setTimeout(() => { timer = null; loadPages(); }, 180);
      },
      close: drawer.close,
    };
    loadPages();
  }

  // ---------------------------------------------------------- 汇总
  function render() {
    const view = st.view;
    if (!view || st.dead) return;
    if (view.host.activity.length) st.liveText = activityText(view.host.activity[view.host.activity.length - 1]);
    if (!view.host.running) st.liveText = "";
    const stick = st.stick;
    renderHead(view);
    renderThread(view);
    renderDock(view);
    renderLive();
    renderInfo(view);
    st.stick = stick;       // 重画过程中版面在变，以重画之前的状态为准
    stickNow();
    composer.setRoles(view.roles);
    composer.setHostName(view.host.name);
    composer.setDisabled(view.task.open ? "" : `任务${view.task.label}，不能再发消息。`);
    document.title = `${view.task.title} · A-Agent`;
  }

  const tick = setInterval(() => { if (st.view && st.view.host.running) renderLive(); }, 1000);
  load();

  return {
    onEvent(event) {
      if (event.task !== taskId) return;
      if (st.timeline) st.timeline.update(event.seq);
      if (event.type === "run.progress" && st.view && st.view.host.running && event.run === st.view.host.run_id) {
        const text = activityText(event.payload);
        if (text) { st.liveText = text; renderLive(); }
        return;
      }
      if (event.type === "usage.recorded") return;
      schedule();
    },
    destroy() {
      st.dead = true;
      if (st.timeline) st.timeline.close();
      clearTimeout(st.timer);
      clearInterval(tick);
      sizeWatch.disconnect();
      document.title = "A-Agent 调度台";
    },
  };
}
