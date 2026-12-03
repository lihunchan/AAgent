// 待拍板收件箱：只放需要人决定的事。

import { h, clear, toast } from "./dom.js";
import * as api from "./api.js";
import { decisionCard } from "./cards.js";

export function mountInbox(root, app) {
  const st = { drafts: new Map(), dead: false, timer: null, sig: null };
  const list = h("div", { class: "inbox-list" });
  const count = h("span", { class: "sub" });
  root.append(h("div", { class: "page" },
    h("div", { class: "page-head" }, h("h1", { text: "待拍板" }), count),
    list));

  async function load() {
    if (st.dead) return;
    let data;
    try {
      data = await api.get("/api/decisions");
    } catch (error) {
      toast(error.message, true);
      return;
    }
    const items = data.decisions;
    count.textContent = items.length ? `${items.length} 件事等你决定` : "";
    // 待拍板的事没变就不重画：正在写的退回理由和光标不会被冲掉
    const sig = items.map((d) => d.id).join(",");
    if (sig === st.sig) return;
    st.sig = sig;
    clear(list);
    if (!items.length) {
      list.append(h("div", { class: "empty" },
        h("h2", { text: "没有要你决定的事" }),
        h("p", { text: "这里只放需要人拍板的东西：方案、被拦下的命令、审查轮次用完仍没过、超限、合并主干。其余的总调度自己推进。" })));
      return;
    }
    for (const decision of items) {
      list.append(decisionCard(decision, { drafts: st.drafts, showTask: true, onDone: () => { schedule(0); app.refresh(); } }));
    }
  }

  function schedule(delay) {
    clearTimeout(st.timer);
    st.timer = setTimeout(load, delay === undefined ? 300 : delay);
  }

  load();
  document.title = "待拍板 · A-Agent";

  return {
    onEvent(event) {
      if (event.type === "decision.opened" || event.type === "decision.resolved" || event.type === "task.updated") schedule();
    },
    destroy() { st.dead = true; clearTimeout(st.timer); },
  };
}
