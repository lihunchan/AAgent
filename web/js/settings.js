// 设置页：连接（执行端）、席位别名、项目、护栏、用量。

import { h, fill, pill, fmtTime, fmtNum, toast, VENDOR_TONE, VENDOR_WORD } from "./dom.js";
import * as api from "./api.js";

const GUARD_LABEL = [
  ["max_review_rounds", "审查轮次上限", (v) => `${v} 轮，过不去交给你`],
  ["max_rework", "单个派活返工上限", (v) => `${v} 次`],
  ["max_dispatches_per_task", "每个任务派活上限", (v) => `${v} 次`],
  ["max_auto_turns", "总调度连续自动回合", (v) => `${v} 回合后停下问你`],
  ["max_parallel", "同时运行的派活", (v, g) => `${v} 个，其中可写 ${g.max_parallel_writers} 个`],
  ["small_task_max_lines", "小活体量绊线", (v, g) => `超过 ${v} 行或 ${g.small_task_max_files} 个文件`],
  ["breaker_repeat", "无进展熔断", (v) => `同一种失败出现 ${v} 次即停`],
  ["silence_s", "无输出判定卡住", (v) => `${Math.round(v / 60)} 分钟`],
  ["vendor_fail_streak", "执行端连续失败", (v, g) => `${v} 次后暂停 ${Math.round(g.vendor_pause_s / 60)} 分钟`],
];
const TIMEOUT_LABEL = { host: "总调度回合", build: "执行", review: "审查", verify: "核查", propose: "独立出方案", consult: "顾问" };

const lines = (text) => String(text || "").split("\n").map((s) => s.trim()).filter(Boolean);

export function mountSettings(root, app) {
  const st = { data: null, dead: false, timer: null, dirty: false, revision: 0 };
  const toggling = new Set(), uncertain = new Set(), logins = new Map(), reads = new Map();
  const page = h("div", { class: "page" });
  root.append(page);
  page.addEventListener("input", (event) => {
    if (event.target.matches('[role="switch"]')) return;
    st.dirty = true;
    const details = event.target.closest("details");
    if (details) details.dataset.edited = "yes";
  });

  async function load(force) {
    if (st.dead) return;
    if (st.dirty && !force) return;          // 表单里有没保存的改动时不重画
    const revision = ++st.revision;
    try {
      const data = await api.get("/api/settings");
      if (st.dead || revision !== st.revision || (st.dirty && !force)) return;
      st.data = data;
    } catch (error) {
      toast(error.message, true);
      return;
    }
    uncertain.clear();
    st.dirty = false;
    render();
  }

  async function run(fn, done) {
    try {
      await fn();
      if (done) toast(done);
      app.refresh();
      await load(true);
    } catch (error) {
      toast(error.message, true);
    }
  }

  const field = (text, control, hint) => h("label", { class: "field" }, h("span", { text }), control,
    hint ? h("span", { class: "faint small", text: hint }) : null);

  // ---------------------------------------------------------- 连接
  // 每家一张卡：开关决定连不连；程序和账号两行是本机检查的结果；高级设置里改程序位置和并发。
  const AUTO = "";
  // "2.1.332 (Claude Code)"、"codex-cli 0.171.0" 只留版本号
  const shortVersion = (text) => { const m = String(text || "").match(/\d+\.\d+[\w.-]*/); return m ? m[0] : (text || "版本未知"); };
  const CUSTOM = "\u0000custom";

  function showConnection(connection) {
    if (st.dead || !st.data) return;
    const index = st.data.connections.findIndex((item) => item.vendor === connection.vendor);
    if (index < 0) return;
    ++st.revision;   // 更早开始的整页请求不能盖掉刚得到的结果
    st.data.connections[index] = connection;
    app.updateVendor(connection);
    const old = page.querySelector(`[data-vendor="${connection.vendor}"]`);
    if (!old) return;
    const next = connectionCard(connection);
    const details = old.querySelector("details");
    if (details.dataset.edited) next.querySelector("details").replaceWith(details);
    else next.querySelector("details").open = details.open;
    const key = old.querySelector('input[type="password"]');
    if (key && key.value) next.querySelector('input[type="password"]').value = key.value;
    old.replaceWith(next);
  }

  async function changeConnection(c, on) {
    if (toggling.has(c.vendor)) return;
    reads.delete(c.vendor);   // 之前发出的读取不能回写旧的开关位置
    toggling.add(c.vendor);
    showConnection(c);  // 请求期间保持最后确认的位置，并禁用开关
    let current = c;
    try {
      const data = await api.post(`/api/vendors/${c.vendor}/${on ? "enable" : "disable"}?scope=connection`);
      current = data.connection;
      if (!st.dead) toast(`${c.label} ${current.enabled ? "已启用" : "已断开"}`);
    } catch (error) {
      try {
        current = (await api.get(`/api/vendors/${c.vendor}`)).connection;
      } catch {
        uncertain.add(c.vendor);
      }
      if (!st.dead) toast(error.message, true);
    } finally {
      toggling.delete(c.vendor);
      showConnection(current);
    }
  }

  async function readConnection(vendor, request) {
    if (toggling.has(vendor)) return;
    const token = {};
    reads.set(vendor, token);
    try {
      const { connection } = await request();
      if (reads.get(vendor) !== token || st.dead) return;
      uncertain.delete(vendor);
      showConnection(connection);
    } catch (error) {
      if (!st.dead && reads.get(vendor) === token) toast(error.message, true);
    } finally {
      if (reads.get(vendor) === token) reads.delete(vendor);
    }
  }

  async function startLogin(c) {
    if (logins.has(c.vendor)) return;
    const watch = { timer: null };
    logins.set(c.vendor, watch);
    showConnection(c);
    const url = `/api/vendors/${c.vendor}/login`;
    const active = () => !st.dead && logins.get(c.vendor) === watch;
    try {
      const { attempt } = await api.post(url);
      if (!active()) return;
      toast("登录窗口已打开，请在终端完成登录。");
      const deadline = Date.now() + 180000;
      async function poll() {
        if (!active()) return;
        let result;
        try {
          result = await api.get(`${url}/${encodeURIComponent(attempt)}`);
        } catch {
          // 暂时断线时继续查询同一次登录
        }
        if (!active()) return;
        if ((!result || result.state === "pending") && Date.now() < deadline) {
          watch.timer = setTimeout(poll, 4000);
          return;
        }
        const done = result && result.state !== "pending";
        toast(done ? result.detail : "仍未确认登录，请查看终端后重新检测。", !done || result.state !== "succeeded");
        logins.delete(c.vendor);
        showConnection(st.data.connections.find((item) => item.vendor === c.vendor));
        await readConnection(c.vendor, () => api.get(`/api/vendors/${c.vendor}`));
      }
      watch.timer = setTimeout(poll, 4000);
    } catch (error) {
      if (!active()) return;
      logins.delete(c.vendor);
      showConnection(st.data.connections.find((item) => item.vendor === c.vendor));
      toast(error.message, true);
    }
  }

  function binPicker(c) {
    const current = (c.config.bin || "").trim();
    const auto = !current || current === (c.vendor === "claude" ? "claude" : "codex");
    const known = c.installs.some((i) => i.path === current);
    const select = h("select", { class: "input", "aria-label": `${c.label} 的程序位置` },
      h("option", { value: AUTO, selected: auto }, "自动查找（推荐）"),
      c.installs.map((i) => h("option", { value: i.path, selected: !auto && i.path === current },
        `${i.source} · ${shortVersion(i.version)}${i.ok ? "" : "（版本不兼容）"}`)),
      h("option", { value: CUSTOM, selected: !auto && !known }, "指定其他位置…"));
    const custom = h("input", { class: "input mono", type: "text", spellcheck: "false", placeholder: "/完整/路径/" + (c.vendor === "claude" ? "claude" : "codex"),
      value: !auto && !known ? current : "", "aria-label": `${c.label} 的程序完整路径` });
    const sync = () => { custom.hidden = select.value !== CUSTOM; };
    select.addEventListener("change", () => { sync(); if (!custom.hidden) custom.focus(); });
    sync();
    return { el: h("div", { class: "stack tight" }, select, custom),
      value: () => (select.value === CUSTOM ? custom.value.trim() : select.value) };
  }

  function geminiKey() {
    const has = st.data.gemini_key;
    const key = h("input", { class: "input mono grow", type: "password", autocomplete: "off",
      placeholder: has ? "已配置，填新的会覆盖" : "粘贴 AI Studio 的 API key", "aria-label": "Gemini API key" });
    return h("div", { class: "stack tight" },
      h("div", { class: "row" }, key,
        h("button", { class: "btn small", type: "button", onclick: () => {
          const value = key.value.trim();
          if (!value) { key.focus(); return; }
          run(() => api.put("/api/secrets/gemini", { value }), "密钥已保存在本机");
        } }, "保存密钥"),
        has ? h("button", { class: "btn ghost small danger", type: "button", onclick: () => {
          if (window.confirm("清除本机保存的 Gemini API key？")) run(() => api.put("/api/secrets/gemini", { value: "" }), "密钥已清除");
        } }, "清除") : null),
      h("div", { class: "small faint", text: "只存在本机的 secrets.json（权限 0600），不进账本、不进日志、不传给任何职位的进程。按量计费，建议在 AI Studio 里设消费上限。请求一律不让服务端留存。" }));
  }

  const BLURB = {
    claude: "通过本机的 Claude Code 命令行，用你的 Claude 订阅干活。",
    codex: "通过本机的 Codex 命令行，用你的 ChatGPT 订阅干活。",
    gemini: "直接调用 Gemini API，用你自己的 API key，按量计费。",
  };

  function connectionCard(c) {
    const probe = c.probe || {};
    const cfg = c.config || {};
    const ready = probe.state === "ok";

    const unknown = uncertain.has(c.vendor);
    const toggle = h("input", { type: "checkbox", role: "switch", class: "switch", checked: c.enabled,
      disabled: toggling.has(c.vendor) || unknown,
      "aria-label": `连接 ${c.label}`,
      onchange: () => changeConnection(c, toggle.checked) });
    toggle.indeterminate = unknown;

    // 本机检查的结果，不管开关开没开都显示，方便先装好、登好再打开。
    const rows = [];
    if (c.cli) {
      const login = h("button", { class: "btn small" + (probe.state === "unauthed" ? " accent" : " ghost"), type: "button",
        title: "在终端里打开官方的登录命令。凭据由它自己保存，A-Agent 不经手",
        disabled: logins.has(c.vendor), onclick: () => startLogin(c) },
        logins.has(c.vendor) ? "等待登录" : (probe.state === "unauthed" ? "登录" : "重新登录"));
      rows.push(["程序", probe.demo ? h("span", { text: "演示模式" })
        : probe.path ? h("span", { title: probe.path }, `${probe.source || "已找到"} · ${shortVersion(probe.version)}`)
          : h("span", { class: "muted", text: "没有找到" })]);
      rows.push(["账号", h("div", { class: "row wrap" },
        h("span", { class: probe.authenticated ? "" : "muted",
          text: probe.demo ? "演示模式" : (probe.account || (ready ? "待确认" : "—")) }),
        !probe.demo && probe.path && (probe.state === "unauthed" || ready) ? login : null)]);
    } else {
      rows.push(["API key", geminiKey()]);
      rows.push(["每日预算", h("span", { text: `$${cfg.daily_budget_usd === undefined ? 2 : cfg.daily_budget_usd}，用完当天就停，零点恢复` })]);
    }

    let note = null;
    if (c.state === "cooling") {
      note = h("div", { class: "banner", text: (c.detail || "冷却中") + (c.until ? `（到 ${fmtTime(c.until)}）` : "") });
    } else if (!probe.demo && c.cli && probe.detail && (!ready || !probe.authenticated)) {
      note = h("div", { class: "banner" + (probe.state === "missing" ? " bad" : ""), text: probe.detail });
    } else if (!c.enabled && ready) {
      note = h("div", { class: "small faint", text: "已经准备好了，打开开关就能用。" });
    }

    // 高级设置
    const parallel = h("select", { class: "input", "aria-label": `${c.label} 的同时运行上限` }, [1, 2, 3, 4].map((n) =>
      h("option", { value: String(n), selected: Number(cfg.max_parallel || 2) === n }, `${n} 个`)));
    const picker = c.cli && !probe.demo ? binPicker(c) : null;
    const budget = c.vendor === "gemini" ? h("input", { class: "input", type: "number", min: "0", step: "0.5",
      value: String(cfg.daily_budget_usd === undefined ? 2 : cfg.daily_budget_usd), "aria-label": "每日预算（美元）" }) : null;
    const save = () => {
      const patch = { max_parallel: Number(parallel.value) };
      if (picker) patch.bin = picker.value();
      if (budget) patch.daily_budget_usd = Number(budget.value || 0);
      run(async () => {
        await api.put("/api/settings", { vendors: { [c.vendor]: patch } });
        if (picker) await api.post(`/api/vendors/${c.vendor}/refresh`);
      }, `${c.label} 的设置已保存`);
    };
    const advanced = h("details", { class: "conn-more" }, h("summary", { text: "高级设置" }),
      h("div", { class: "form-grid top" },
        picker ? field("程序位置", picker.el, probe.path ? `正在用：${probe.path}` : "自动查找会看 PATH 和桌面端自带的那份") : null,
        budget ? field("每日预算（美元）", budget, "超了就停并提示") : null,
        field("同时运行上限", parallel)),
      h("div", { class: "row" }, h("button", { class: "btn small", type: "button", onclick: save }, "保存")));

    return h("div", { class: "card conn" + (c.enabled ? "" : " off"), "data-vendor": c.vendor },
      h("div", { class: "card-head" },
        h("div", { class: "grow conn-name" },
          h("span", { class: "title", text: c.label }),
          h("span", { class: "small muted", text: BLURB[c.vendor] || "" })),
        unknown ? pill("待确认", "warn") : pill(VENDOR_WORD[c.state] || c.state, VENDOR_TONE[c.state] || ""),
        toggle),
      h("div", { class: "card-body stack" },
        h("dl", { class: "kv" }, rows.map(([text, value]) => [h("dt", { text }), h("dd", null, value)])),
        note,
        advanced),
      c.cli || unknown || (c.state === "cooling" && !c.budget) ? h("div", { class: "card-foot" },
        (c.cli && !probe.demo) || unknown ? h("button", { class: "btn ghost small", type: "button", title: "重新检测连接状态",
          disabled: toggling.has(c.vendor), onclick: () => readConnection(c.vendor,
            () => api.post(`/api/vendors/${c.vendor}/refresh`)) }, "重新检测") : null,
        c.state === "cooling" && !c.budget ? h("button", { class: "btn small", type: "button",
          onclick: () => run(() => api.post(`/api/vendors/${c.vendor}/clear`), `${c.label} 已解除冷却`) }, "解除冷却") : null) : null);
  }

  // ---------------------------------------------------------- 席位
  function seatsCard() {
    const rows = Object.entries(st.data.seats).map(([alias, seat]) => {
      const model = h("input", { class: "input mono", type: "text", value: seat.model || "", spellcheck: "false", "aria-label": `${alias} 的模型` });
      const effort = h("input", { class: "input", type: "text", value: seat.effort || "", list: "effort-list", spellcheck: "false", "aria-label": `${alias} 的思考档位` });
      return { alias, seat, model, effort };
    });
    const vendorLabel = Object.fromEntries(st.data.vendors.map((v) => [v.vendor, v.label]));
    return h("div", { class: "card" },
      h("div", { class: "card-body pad" },
        h("datalist", { id: "effort-list" }, ["low", "medium", "high", "xhigh"].map((value) => h("option", { value }))),
        h("table", { class: "table" },
          h("thead", null, h("tr", null, ["别名", "执行端", "模型", "思考档位"].map((text) => h("th", { text })))),
          h("tbody", null, rows.map((row) => h("tr", null,
            h("td", { class: "mono", text: row.alias }), h("td", { text: vendorLabel[row.seat.vendor] || row.seat.vendor }),
            h("td", null, row.model), h("td", null, row.effort)))))),
      h("div", { class: "card-foot" },
        h("button", { class: "btn small", type: "button", onclick: () => {
          const seats = {};
          for (const row of rows) {
            const model = row.model.value.trim();
            const effort = row.effort.value.trim();
            if (model !== (row.seat.model || "") || effort !== (row.seat.effort || "")) seats[row.alias] = { model, effort };
          }
          if (!Object.keys(seats).length) { toast("没有改动"); return; }
          run(() => api.put("/api/settings", { seats }), "席位已保存");
        } }, "保存席位"),
        h("span", { class: "faint small", text: "职位卡引用的是别名。模型升级只改这里一行，职位不用重配。" })));
  }

  // ---------------------------------------------------------- 项目
  // 项目目录里的 .aagent/project.json 是仓库内容，可能来自别人：只给人看，点了采用才抄进账本。
  function repoNotice(p, repo) {
    if (!repo.present || repo.adopted) return null;
    if (repo.problem) return h("div", { class: "banner", text: "项目自带的 .aagent/project.json 没有采用。" + repo.problem });
    const v = repo.values || {};
    const rows = [];
    if ((v.checks || []).length) rows.push(["检查命令", v.checks.map((c) => c.cmd)]);
    if ((v.worktree_setup || []).length) rows.push(["新工作树建好后运行", v.worktree_setup]);
    if ((v.allow_commands || []).length) rows.push(["允许运行的命令前缀", v.allow_commands]);
    if ((v.copy_untracked || []).length) rows.push(["复制进工作树的文件", v.copy_untracked]);
    if (v.rules_file) rows.push(["规范文件", [v.rules_file]]);
    if (v.base_branch) rows.push(["基线分支", [v.base_branch]]);
    return h("div", { class: "card decision" },
      h("div", { class: "card-head" }, h("span", { class: "title", text: "这个项目自带一份配置，还没有采用" })),
      h("div", { class: "card-body stack" },
        h("div", { class: "small muted", text: "它在项目的 .aagent/project.json 里。里面的命令会以你的身份在本机运行，先看一眼，信得过再采用。" }),
        rows.length ? rows.map(([text, items]) => h("div", null, h("div", { class: "label", text }),
          h("ul", { class: "list-tight mono" }, items.map((item) => h("li", { text: item })))))
          : h("div", { class: "faint", text: "文件里没有可用的设置。" })),
      h("div", { class: "card-foot" },
        h("button", { class: "btn small accent", type: "button",
          onclick: () => run(() => api.put(`/api/projects/${p.id}`, { adopt_repo_config: repo.digest }), "已采用项目自带的配置") }, "采用这份配置"),
        h("span", { class: "faint small", text: "文件以后变了，会再问你一次。" })));
  }

  function projectCard(p) {
    const cfg = p.config || {};
    const name = h("input", { class: "input", type: "text", value: p.name });
    const base = p.is_git ? h("input", { class: "input mono", type: "text", value: p.base_branch || "", spellcheck: "false" }) : null;
    const area = (value, rows, placeholder) => {
      const el = h("textarea", { class: "input mono", rows: rows || 2, placeholder: placeholder || "", spellcheck: "false" });
      el.value = value;
      return el;
    };
    const checks = area((cfg.checks || []).map((c) => (c.name && c.name !== c.cmd ? `${c.name}: ${c.cmd}` : c.cmd)).join("\n"), 3, "测试: python3 -m unittest discover -s tests -q");
    const allow = area((cfg.allow_commands || []).join("\n"), 2, "npm test");
    const setup = area((cfg.worktree_setup || []).join("\n"), 2, "npm ci");
    const copy = area((cfg.copy_untracked || []).join("\n"), 2, ".env.local");
    const rules = h("input", { class: "input mono", type: "text", value: cfg.rules_file || "", placeholder: "留空则依次找 AGENTS.md、CLAUDE.md", spellcheck: "false" });
    const sandbox = h("input", { type: "checkbox", checked: cfg.gate_sandbox !== false });
    const repo = p.repo || {};
    const repoRoles = h("input", { type: "checkbox", checked: cfg.repo_roles === true });

    const saveProject = () => {
      const old = Object.fromEntries((cfg.checks || []).map((c) => [c.cmd, c]));
      const parsed = lines(checks.value).map((line) => {
        const match = line.match(/^([^:：]{1,24})[:：]\s*(.+)$/);
        const item = match ? { name: match[1].trim(), cmd: match[2].trim() } : { name: line, cmd: line };
        if (old[item.cmd] && old[item.cmd].timeout_s) item.timeout_s = old[item.cmd].timeout_s;
        return item;
      });
      const patch = {
        name: name.value.trim() || p.name, checks: parsed, allow_commands: lines(allow.value),
        worktree_setup: lines(setup.value), copy_untracked: lines(copy.value),
        rules_file: rules.value.trim(), gate_sandbox: sandbox.checked, repo_roles: repoRoles.checked,
      };
      if (base) patch.base_branch = base.value.trim();
      run(() => api.put(`/api/projects/${p.id}`, patch), `项目 ${patch.name} 已保存`);
    };

    return h("div", { class: "card" },
      h("div", { class: "card-head" },
        h("span", { class: "title", text: p.name }), h("span", { class: "faint small", text: p.id }),
        h("span", { class: "grow" }), p.is_git ? pill("git 仓库", "ok") : pill("未启用 git", "warn")),
      h("div", { class: "card-body stack" },
        h("div", { class: "mono muted", text: p.path }),
        p.is_git ? null : h("div", { class: "small muted", text: "没有 git 的文件夹里，改动直接落在原地，无法隔离和回滚，同一时间只允许一个写任务。" }),
        repoNotice(p, repo),
        h("details", null, h("summary", { text: "项目配置" }),
          h("div", { class: "form-grid top" },
            field("名称", name),
            base ? field("基线分支", base, "任务分支从这里拉出，合并也合回这里") : null,
            field("规范文件", rules, "三家执行端看到的是同一份"),
            field("检查命令", checks, "一行一条，“名称: 命令”。开工前后各跑一次，只有新出现的失败才算在执行者头上"),
            field("允许运行的命令前缀", allow, "一行一条。总调度和可写职位只能运行这些开头的命令，其余的会被拦下来问你"),
            field("新工作树建好后运行", setup, "一行一条，比如装依赖"),
            field("复制进工作树的未跟踪文件", copy, "一行一个相对路径"),
            h("label", { class: "check" }, sandbox, "检查命令放进系统沙箱运行（不能联网，只能写工作树和临时目录）"),
            (repo.role_files || []).length || cfg.repo_roles
              ? h("label", { class: "check" }, repoRoles, `使用项目自带的职位卡（.aagent/roles/ 下 ${(repo.role_files || []).length} 张）。职位卡会进提示词，只在信得过这个仓库时打开`)
              : null),
          h("div", { class: "row" }, h("button", { class: "btn small", type: "button", onclick: saveProject }, "保存项目配置")))));
  }

  // ---------------------------------------------------------- 汇总
  function render() {
    const d = st.data;
    const g = d.guards;
    const usage = Object.values(d.usage || {});
    fill(page, 
      h("div", { class: "page-head" }, h("h1", { text: "设置" }),
        d.demo ? h("span", { class: "sub", text: "演示模式：所有职位都由模拟执行端扮演，这里的改动只影响演示数据。" }) : null),

      h("div", { class: "section-title first", text: "连接" }),
      h("div", { class: "stack" }, (d.connections || []).map(connectionCard)),
      h("div", { class: "small faint note", text: "Claude Code 和 Codex 用各自官方命令行的登录态，A-Agent 不保存、不代理它们的凭据，也不主动查询任何一家的额度；只在撞到限流时被动记下来并冷却。断开后，用到它的职位会换备用席位，没有备用的显示不可用。" }),

      h("div", { class: "section-title", text: "席位别名" }),
      seatsCard(),

      h("div", { class: "section-title", text: "项目" }),
      d.projects.length ? h("div", { class: "stack" }, d.projects.map(projectCard))
        : h("div", { class: "faint", text: "还没有项目。在“新任务”页添加一个文件夹。" }),

      h("div", { class: "section-title", text: "今天的用量" }),
      h("div", { class: "card" }, h("div", { class: "card-body pad" },
        usage.length ? h("table", { class: "table" },
          h("thead", null, h("tr", null, ["执行端", "调用", "输入", "其中缓存", "输出", "估算花费"].map((text) => h("th", { text })))),
          h("tbody", null, usage.map((u) => h("tr", null,
            h("td", { text: u.label }), h("td", { text: String(u.calls) }), h("td", { text: fmtNum(u.input) }),
            h("td", { text: fmtNum(u.cached) }), h("td", { text: fmtNum(u.output) }),
            h("td", { text: u.cost_usd ? `$${u.cost_usd}` : "—" })))))
          : h("div", { class: "faint", text: "今天还没有调用。" }),
        h("div", { class: "small faint note", text: "这是 A-Agent 自己记的账，订阅额度以各家官方页面为准。花费只对按量计费的 Gemini 做估算。" }))),

      h("div", { class: "section-title", text: "护栏" }),
      h("div", { class: "card" }, h("div", { class: "card-body pad" },
        h("dl", { class: "kv" },
          GUARD_LABEL.map(([key, text, show]) => [h("dt", { text }), h("dd", { text: show(g[key], g) })]),
          h("dt", { text: "超时" }),
          h("dd", { text: Object.entries(g.timeout_s || {}).map(([key, value]) => `${TIMEOUT_LABEL[key] || key} ${Math.round(value / 60)} 分钟`).join("，") })),
        h("div", { class: "small faint note", text: "护栏由内核强制执行，模型改不了。要调整，编辑数据目录下的 config.json 里的 guards，然后重启。" }))),

      h("div", { class: "section-title", text: "数据" }),
      h("div", { class: "card" }, h("div", { class: "card-body pad" },
        h("dl", { class: "kv" },
          h("dt", { text: "数据目录" }), h("dd", { class: "mono", text: d.home }),
          h("dt", { text: "里面有" }), h("dd", { text: "账本（aagent.db）、每次运行的原始输出、工作树、你自己的职位卡、密钥文件" })))));
  }

  load(true);
  document.title = "设置 · A-Agent";

  return {
    onEvent(event) {
      if (event.type === "vendor.updated" && event.payload.probe) {
        const vendor = event.payload.vendor;
        if (!logins.has(vendor) && !reads.has(vendor)) {
          readConnection(vendor, () => api.get(`/api/vendors/${vendor}`));
        }
        return;
      }
      if (event.type === "vendor.updated" || event.type === "usage.recorded") {
        clearTimeout(st.timer);
        st.timer = setTimeout(() => load(false), 500);
      }
    },
    destroy() {
      st.dead = true;
      clearTimeout(st.timer);
      for (const watch of logins.values()) clearTimeout(watch.timer);
      logins.clear();
    },
  };
}
