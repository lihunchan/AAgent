// 主框架：总览状态、侧栏、路由、事件流。各页面是独立模块，统一接口 { onEvent, destroy }。

import { h, clear, fill, fmtDay, fmtNum, toast, TASK_TONE, VENDOR_TONE, VENDOR_WORD } from "./dom.js";
import * as api from "./api.js";
import { createComposer } from "./composer.js";
import { mountTask } from "./task.js";
import { mountRoles } from "./roles.js";
import { mountInbox } from "./inbox.js";
import { mountSettings } from "./settings.js";

const shell = document.getElementById("app");
const sidebar = document.getElementById("sidebar");
const topbar = document.getElementById("topbar");
const main = document.getElementById("main");
const desktop = /\bAAgentDesktop\b/.test(navigator.userAgent);

// 窄窗口下侧栏是抽屉：点顶栏的菜单打开，点遮罩、按 Esc 或换页时收起
const closeMenu = () => shell.classList.remove("menu-open");
document.getElementById("scrim").addEventListener("click", closeMenu);
document.addEventListener("keydown", (event) => { if (event.key === "Escape") closeMenu(); });

const app = {
  state: null,
  page: null,
  route: { name: "", arg: "" },
  online: true,
  paired: true,
  refresh: () => scheduleRefresh(0),
  updateVendor(connection) {
    const index = app.state.vendors.findIndex((v) => v.vendor === connection.vendor);
    if (index >= 0) {
      app.state.vendors[index] = connection;
      renderSidebar();
    }
  },
  navigate: (hash) => { if (location.hash === hash) route(); else location.hash = hash; },
};

let refreshTimer = null;
let events = null;

function remember(key, value) {
  try {
    if (value === undefined) return window.localStorage.getItem(key) || "";
    window.localStorage.setItem(key, value);
  } catch (error) { /* 隐私模式下没有本地存储，忽略 */ }
  return "";
}

// ---------------------------------------------------------------- 状态
async function loadState() {
  try {
    app.state = await api.get("/api/state");
    app.paired = true;
  } catch (error) {
    if (error.status === 401) {
      app.paired = false;
      showPairing();
      return false;
    }
    if (!app.state) showOffline(error.message);
    return false;
  }
  renderSidebar();
  return true;
}

function scheduleRefresh(delay) {
  clearTimeout(refreshTimer);
  refreshTimer = setTimeout(async () => {
    const ok = await loadState();
    if (ok && app.page && app.page.onState) app.page.onState(app.state);
  }, delay === undefined ? 250 : delay);
}

function showPairing() {
  if (events) { events.close(); events = null; }
  if (app.page) { app.page.destroy(); app.page = null; }
  clear(sidebar);
  clear(topbar);
  fill(main, h("div", { class: "empty" },
    h("h2", { text: "需要配对" }),
    desktop ? h("p", { text: "请退出并重新打开 A-Agent，桌面窗口会自动配对。" })
      : [h("p", { text: "这个浏览器还没有和本机的 A-Agent 配对。回到终端，打开启动时打印的链接，或者运行下面的命令。" }),
        h("p", null, h("code", { text: "bin/aag open" }))]));
}

function showOffline(message) {
  clear(sidebar);
  fill(main, h("div", { class: "empty" },
    h("h2", { text: "连不上 A-Agent" }),
    h("p", { text: message || "服务可能已经退出。" }),
    h("p", null, h("button", { class: "btn", type: "button", onclick: boot }, "重试"))));
}

// ---------------------------------------------------------------- 侧栏
function taskItem(task) {
  const current = app.route.name === "task" && app.route.arg === task.id;
  let tone = TASK_TONE[task.state] || "";
  if (task.decisions > 0) tone = "warn";
  else if (task.blocked === "tripped" || task.blocked === "host_unavailable") tone = "bad";
  else if (task.busy) tone = "info";
  return h("a", { class: "task-item", href: `#/task/${task.id}`, "aria-current": current ? "page" : null, title: task.title },
    h("span", { class: "dot " + tone + (task.busy ? " pulse" : "") }),
    h("div", { class: "task-item-body" },
      h("div", { class: "task-item-title", text: task.title }),
      h("div", { class: "task-item-meta" },
        h("span", { text: task.label }),
        task.decisions > 0 ? h("span", { class: "need", text: "等你拍板" })
          : (task.blocked ? h("span", { text: task.blocked_label }) : null),
        h("span", { text: fmtDay(task.updated_at) }))));
}

function navItem(glyph, text, hash, name, count) {
  return h("a", { class: "nav-item", href: hash, "aria-current": app.route.name === name ? "page" : null },
    h("span", { class: "nav-glyph", "aria-hidden": "true", text: glyph }), h("span", { text }),
    count ? h("span", { class: "count", text: String(count), "aria-label": `${count} 件` }) : null);
}

function renderSidebar() {
  const s = app.state;
  if (!s) return;
  const open = s.tasks.filter((t) => t.open);
  const done = s.tasks.filter((t) => !t.open).slice(0, 8);
  const usage = Object.values(s.usage || {});
  const calls = usage.reduce((sum, u) => sum + u.calls, 0);
  const tokens = usage.reduce((sum, u) => sum + u.input + u.output, 0);
  const cost = usage.reduce((sum, u) => sum + (u.cost_usd || 0), 0);
  const keepScroll = sidebar.scrollTop;

  fill(sidebar, 
    h("div", { class: "brand" },
      h("img", { src: "/icon.svg", alt: "" }),
      h("div", { class: "grow" },
        h("div", { class: "brand-name", text: "A-Agent" }),
        h("div", { class: "brand-sub", text: "调度台" })),
      s.demo ? h("span", { class: "tag", title: "所有职位都由模拟执行端扮演，不会调用任何厂商", text: "演示" }) : null),
    h("a", { class: "btn primary block", href: "#/" }, "新任务"),
    h("nav", { class: "nav", "aria-label": "页面" },
      navItem("◎", "待拍板", "#/inbox", "inbox", s.inbox),
      navItem("▣", "职位", "#/roles", "roles"),
      navItem("⚙", "设置", "#/settings", "settings")),
    h("div", { class: "side-title", text: "进行中" }),
    open.length ? h("div", { class: "task-list" }, open.map(taskItem))
      : h("div", { class: "side-empty", text: "没有进行中的任务" }),
    done.length ? [h("div", { class: "side-title", text: "已结束" }), h("div", { class: "task-list" }, done.map(taskItem))] : null,
    h("div", { class: "side-foot" },
      s.vendors.map((v) => h("div", { class: "vendor-row", title: v.detail || "" },
        h("span", { class: "dot " + (VENDOR_TONE[v.state] || "") }),
        h("span", { class: "grow", text: v.label }),
        h("span", { text: VENDOR_WORD[v.state] || v.state }))),
      h("div", { class: "vendor-row faint" },
        h("span", { class: "grow", text: calls ? `今天 ${calls} 次调用 · ${fmtNum(tokens)} token` + (cost ? ` · 约 $${cost.toFixed(2)}` : "") : "今天还没有调用" })),
      app.online ? null : h("div", { class: "vendor-row" }, h("span", { class: "dot bad" }), h("span", { text: "连接断开，正在重连" }))));
  sidebar.scrollTop = keepScroll;

  fill(topbar,
    h("button", { class: "btn ghost small", type: "button", "aria-label": "打开导航", onclick: () => shell.classList.toggle("menu-open") }, "☰"),
    h("span", { class: "brand-name grow", text: "A-Agent" }),
    s.inbox ? h("a", { class: "pill info", href: "#/inbox", text: `待拍板 ${s.inbox}` }) : null,
    h("a", { class: "btn small", href: "#/" }, "新任务"));
}

// ---------------------------------------------------------------- 新任务页
const EXAMPLES = [
  ["小活，总调度自己做", "把 README 的标题改短一点"],
  ["大活，先出方案等你拍板", "给演示项目加一个导出功能：页面上加按钮，后端出接口，先出方案"],
  ["审查拦一轮，修完再过", "把 README 开头改成一句话介绍，故意留个问题看审查拦不拦"],
  ["不经过总调度，直接点人", "@军师 给这个项目的首页想三个改进方向"],
];

function mountHome(root) {
  const s = app.state;
  let projectId = remember("aag.project");
  if (!s.projects.some((p) => p.id === projectId)) projectId = s.projects.length ? s.projects[0].id : "";

  const pathInput = h("input", { class: "input", type: "text", placeholder: "/Users/你/项目文件夹", "aria-label": "项目文件夹路径", spellcheck: "false" });
  const addButton = h("button", { class: "btn", type: "button" }, "添加");
  const chooseFolder = desktop ? h("button", { class: "btn", type: "button", onclick: () => {
    const path = window.prompt("AAgentDesktop.chooseProjectFolder");
    if (path) { pathInput.value = path; addButton.focus(); }
  } }, "选择文件夹…") : null;
  const addForm = h("div", { class: "project-add" + (s.projects.length ? " hidden" : "") },
    h("div", { class: "row" }, pathInput, chooseFolder, addButton),
    h("div", { class: "small faint", text: (desktop ? "选择项目文件夹，也可以填写完整路径。" : "填文件夹的完整路径。")
      + "A-Agent 只在你添加的文件夹和它的工作树里动文件；是 git 仓库的话，每个任务会在仓库外单独开一个工作树。" }));
  const select = h("select", { class: "input inline", "aria-label": "项目" },
    s.projects.map((p) => h("option", { value: p.id, selected: p.id === projectId }, p.name + (p.is_git ? "" : "（未启用 git）"))));

  async function addProject() {
    const path = pathInput.value.trim();
    if (!path) { pathInput.focus(); return; }
    addButton.disabled = true;
    try {
      const out = await api.post("/api/projects", { path });
      remember("aag.project", out.project.id);
      toast(`已添加项目 ${out.project.name}`);
      await loadState();
      route(true);
    } catch (error) {
      toast(error.message, true);
      addButton.disabled = false;
    }
  }
  addButton.addEventListener("click", addProject);
  pathInput.addEventListener("keydown", (event) => { if (event.key === "Enter" && !event.isComposing) addProject(); });

  const composer = createComposer({
    roles: [], big: true,
    placeholder: "描述你要做的事，或者 @ 一个职位直接派活",
    idleHint: "回车发送，Shift + 回车换行，@ 选职位",
    onSend: async (text, mode) => {
      if (!projectId) { toast("先添加一个项目文件夹。", true); throw new Error("no project"); }
      try {
        const out = await api.post("/api/tasks", { project_id: projectId, text, mode });
        await loadState();
        app.navigate(`#/task/${out.task}`);
      } catch (error) {
        toast(error.message, true);
        throw error;
      }
    },
  });

  function syncRoster(state, resetMode = false) {
    const project = state.projects.find((p) => p.id === projectId);
    const roles = project ? (project.roles || state.roles) : [];
    composer.setRoles(roles, resetMode);
    const host = roles.find((r) => r.host && r.enabled);
    composer.setHostName(host ? host.name : "总调度");
    composer.setDisabled(project ? "" : "先添加一个项目文件夹。");
  }
  select.addEventListener("change", () => {
    projectId = select.value;
    remember("aag.project", projectId);
    syncRoster(app.state, true);
  });
  syncRoster(s);

  root.append(h("div", { class: "home" }, h("div", { class: "home-inner" },
    h("h1", { text: "要做什么？" }),
    h("p", { class: "lead", text: "跟总调度说需求，或者用 @ 直接点一个职位。小活它自己做，大活先给你方案，拍板之后才动手。" }),
    s.projects.length ? h("div", { class: "project-row" },
      h("span", { class: "muted", text: "项目" }), select,
      h("button", { class: "btn ghost small", type: "button", onclick: () => { addForm.classList.toggle("hidden"); pathInput.focus(); } }, "添加项目")) : null,
    addForm,
    composer.el,
    s.demo ? h("div", { class: "examples" },
      h("div", { class: "small faint", text: "演示模式下可以试试这几句（都由模拟执行端扮演，不会调用任何厂商）：" }),
      EXAMPLES.map(([tag, text]) => h("button", { class: "example", type: "button", onclick: () => composer.setValue(text) },
        h("span", { class: "tag", text: tag }), " ", text))) : null)));
  if (s.projects.length) composer.focus(); else pathInput.focus();
  document.title = "A-Agent 调度台";
  return { onEvent() {}, onState: syncRoster, destroy() {} };
}

// ---------------------------------------------------------------- 路由
function parseRoute() {
  const parts = location.hash.replace(/^#\/?/, "").split("/");
  if (parts[0] === "task" && parts[1]) return { name: "task", arg: decodeURIComponent(parts[1]) };
  if (["roles", "inbox", "settings"].includes(parts[0])) return { name: parts[0], arg: "" };
  return { name: "home", arg: "" };
}

function route(force) {
  if (!app.state) return;
  const next = parseRoute();
  if (!force && app.page && next.name === app.route.name && next.arg === app.route.arg) return;
  // 设置页只更新被检测的执行端。回到新任务页时重新取得职位与备用席位的对应关系。
  if (app.route.name === "settings" && next.name === "home") scheduleRefresh(0);
  if (app.page) app.page.destroy();
  document.getElementById("drawer-root").replaceChildren();
  closeMenu();
  app.route = next;
  clear(main);
  if (next.name === "task") app.page = mountTask(main, next.arg, app);
  else if (next.name === "roles") app.page = mountRoles(main, app);
  else if (next.name === "inbox") app.page = mountInbox(main, app);
  else if (next.name === "settings") app.page = mountSettings(main, app);
  else app.page = mountHome(main);
  renderSidebar();
}

// ---------------------------------------------------------------- 事件流
function onEvent(event) {
  if (app.page) app.page.onEvent(event);
  if (event.type === "run.progress") return;
  if (event.type === "vendor.updated" && event.payload.probe && app.route.name === "settings") return;
  scheduleRefresh();
}

function onStatus(online) {
  if (online === app.online) return;
  app.online = online;
  if (online) scheduleRefresh(0);
  else {
    renderSidebar();
    // 断线也可能是会话失效：问一次总览，401 就转到配对提示
    api.get("/api/state").catch((error) => { if (error.status === 401) { app.paired = false; showPairing(); } });
  }
}

async function boot() {
  const ok = await loadState();
  if (!ok) return;
  route(true);
  if (events) events.close();
  events = api.connectEvents(app.state.seq, onEvent, onStatus);
}

window.addEventListener("hashchange", () => route());
boot();
