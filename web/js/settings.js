// 设置页：连接（执行端）、项目、护栏、用量。

import { h, fill, pill, fmtTime, fmtNum, toast, VENDOR_TONE, VENDOR_WORD } from "./dom.js";
import * as api from "./api.js";

// 护栏：每行一到两个数字框。part = [键, 前缀, 单位]，带 60 的按分钟显示、按秒存。
const GUARD_ROWS = [
  { label: "审查轮次上限", parts: [["max_review_rounds", "", "轮，过不去交给你"]] },
  { label: "单个派活返工上限", parts: [["max_rework", "", "次"]],
    hint: "同一件活最多做“上限 + 1”遍；0 表示不返工。同一个问题连续出现两次会提前停，不等次数用完。" },
  { label: "每个任务派活上限", parts: [["max_dispatches_per_task", "", "次"]] },
  { label: "总调度连续自动回合", parts: [["max_auto_turns", "", "回合后停下问你"]] },
  { label: "同时运行的派活", parts: [["max_parallel", "全局", "个，"], ["max_parallel_writers", "每个任务里可写最多", "个"]] },
  { label: "小活体量绊线", parts: [["small_task_max_lines", "超过", "行"], ["small_task_max_files", "或", "个文件"]] },
  { label: "无输出判定卡住", parts: [["silence_s", "", "分钟", 60]],
    hint: "对 Claude Code、Codex 这类命令行执行端生效。Gemini 是直接发请求，150 秒收不到任何数据就当断线。" },
  { label: "执行端连续失败", parts: [["vendor_fail_streak", "", "次后"], ["vendor_pause_s", "暂停", "分钟", 60]] },
];
const GUARD_ADVANCED = [
  { label: "启动间隔", parts: [["spawn_gap_s", "", "秒"]], hint: "同一家执行端两次启动之间至少隔多久" },
  { label: "打断后等待", parts: [["interrupt_grace_s", "", "秒"]], hint: "停一个运行时先打断它，等这么久还没停就发终止信号" },
  { label: "强制结束前等待", parts: [["term_grace_s", "", "秒"]], hint: "发终止信号后等这么久还没退出，就强制结束" },
  { label: "限流默认冷却", parts: [["rate_limit_cooldown_s", "", "分钟", 60]], hint: "撞到限流、对方又没说什么时候恢复时，冷却这么久" },
  { label: "成组派活最长等", parts: [["group_hold_s", "", "分钟", 60]], hint: "同一组派活等全部结束再一起通知总调度，最长等这么久；0 表示不等" },
  { label: "收件合并窗口", parts: [["inbox_debounce_s", "", "秒"]], hint: "系统消息在这段时间里攒成一批再叫醒总调度；你发的消息不等" },
  { label: "总调度连续失败", parts: [["host_delivery_attempts", "", "次后交给你"]] },
  { label: "派活后原地等待上限", parts: [["wait_cap_s", "", "秒"]], hint: "总调度派活后原地等回执最多这么久。它的 Bash 工具默认 2 分钟超时，所以最多 110 秒" },
];
// 一行里有两个数的，提示填错时要说清是哪一个
const PART_NAME = {
  max_parallel: "同时运行的派活总数", max_parallel_writers: "每个任务里可写的派活数",
  small_task_max_lines: "小活体量绊线的行数", small_task_max_files: "小活体量绊线的文件数",
  vendor_fail_streak: "执行端连续失败的次数", vendor_pause_s: "执行端暂停的时长",
};
const GUARD_NAME = Object.fromEntries([...GUARD_ROWS, ...GUARD_ADVANCED].flatMap((row) =>
  row.parts.map(([key]) => [key, PART_NAME[key] || row.label])));
const unitWord = (unit) => (unit.match(/^(回合|个文件|分钟|轮|次|个|行|秒)/) || [""])[0];
const shown = (value, scale) => String(scale ? Math.round((value / scale) * 100) / 100 : value);

const lines = (text) => String(text || "").split("\n").map((s) => s.trim()).filter(Boolean);

export function mountSettings(root, app) {
  const st = { data: null, dead: false, timer: null, dirty: false, revision: 0, guardsOpen: false, guardsDirty: false, guardEl: null };
  const toggling = new Set(), uncertain = new Set(), logins = new Map(), reads = new Map();
  const page = h("div", { class: "page" });
  root.append(page);
  page.addEventListener("input", (event) => {
    if (event.target.matches('[role="switch"]')) return;
    if (event.target.closest(".guard-card")) {
      st.guardsDirty = true;
      return;
    }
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
  // 每家一张卡：开关决定连不连；程序和账号两行是本机检查的结果；高级设置里改程序位置。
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
    const fresh = next.querySelector("details");
    if (details && fresh) {
      if (details.dataset.edited) fresh.replaceWith(details);
      else fresh.open = details.open;
    }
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
    }

    let note = null;
    if (c.state === "cooling") {
      note = h("div", { class: "banner", text: (c.detail || "冷却中") + (c.until ? `（到 ${fmtTime(c.until)}）` : "") });
    } else if (!probe.demo && c.cli && probe.detail && (!ready || !probe.authenticated)) {
      note = h("div", { class: "banner" + (probe.state === "missing" ? " bad" : ""), text: probe.detail });
    } else if (!c.enabled && ready) {
      note = h("div", { class: "small faint", text: "已经准备好了，打开开关就能用。" });
    }

    // 高级设置：只有命令行版能改程序位置，其余没有可改的就不显示
    const picker = c.cli && !probe.demo ? binPicker(c) : null;
    const save = () => run(async () => {
      await api.put("/api/settings", { vendors: { [c.vendor]: { bin: picker.value() } } });
      await api.post(`/api/vendors/${c.vendor}/refresh`);
    }, `${c.label} 的设置已保存`);
    const advanced = picker ? h("details", { class: "conn-more" }, h("summary", { text: "高级设置" }),
      h("div", { class: "form-grid top" },
        field("程序位置", picker.el, probe.path ? `正在用：${probe.path}` : "自动查找会看 PATH 和桌面端自带的那份")),
      h("div", { class: "row" }, h("button", { class: "btn small", type: "button", onclick: save }, "保存"))) : null;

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
      c.cli || unknown || c.state === "cooling" ? h("div", { class: "card-foot" },
        (c.cli && !probe.demo) || unknown ? h("button", { class: "btn ghost small", type: "button", title: "重新检测连接状态",
          disabled: toggling.has(c.vendor), onclick: () => readConnection(c.vendor,
            () => api.post(`/api/vendors/${c.vendor}/refresh`)) }, "重新检测") : null,
        c.state === "cooling" ? h("button", { class: "btn small", type: "button",
          onclick: () => run(() => api.post(`/api/vendors/${c.vendor}/clear`), `${c.label} 已解除冷却`) }, "解除冷却") : null) : null);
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

  // ---------------------------------------------------------- 护栏
  // 护栏卡有自己的草稿标记：保存护栏只换这一张卡，别处保存后整页重画时，没保存的护栏草稿原样留着。
  function guardCard(d) {
    const limits = d.guard_limits || {};
    const inputs = {};
    const box = ([key, prefix, unit, scale]) => {
      const [low, high] = limits[key] || [0, 0];
      const range = `${shown(low, scale)}–${shown(high, scale)}`;
      const original = shown(d.guards[key], scale);
      const input = h("input", { class: "input num", type: "number", inputmode: scale ? "decimal" : "numeric",
        min: shown(low, scale), max: shown(high, scale), step: scale ? "any" : "1", value: original,
        title: `可填 ${range} ${unitWord(unit)}`, "aria-label": `${GUARD_NAME[key]}，可填 ${range} ${unitWord(unit)}` });
      input.addEventListener("input", () => input.classList.remove("bad"));
      inputs[key] = { input, scale, unit: unitWord(unit), original };
      return [prefix ? h("span", { text: prefix }) : null, input, h("span", { text: unit })];
    };
    const rows = (list) => h("dl", { class: "kv guards" }, list.map((row) => [
      h("dt", { text: row.label }),
      h("dd", null, h("div", { class: "guard-line" }, row.parts.map(box)),
        row.hint ? h("div", { class: "small faint", text: row.hint }) : null)]));

    // 只交改过的项：别的页面刚保存的值不会被这里的旧值盖回去。先在页面上挡掉填错的，内核那边还会再核一遍
    const collect = () => {
      const out = {};
      for (const [key, { input, scale, unit, original }] of Object.entries(inputs)) {
        const raw = input.value.trim();
        if (raw === original) continue;
        const number = Number(raw);
        const exact = scale ? number * scale : number;
        const [low, high] = limits[key];
        let problem = "";
        if (!raw || !Number.isFinite(number)) problem = "要填数字";
        else if (!scale && !Number.isInteger(number)) problem = "要填整数";
        else if (exact < low || exact > high) problem = `只能填 ${shown(low, scale)} 到 ${shown(high, scale)} ${unit}`;
        if (problem) {
          input.classList.add("bad");
          input.focus();
          throw new Error(`${GUARD_NAME[key]}${problem}`);
        }
        out[key] = Math.round(exact);
      }
      const merged = { ...d.guards, ...out };
      if (("max_parallel" in out || "max_parallel_writers" in out) && merged.max_parallel_writers > merged.max_parallel) {
        inputs.max_parallel_writers.input.classList.add("bad");
        throw new Error("每个任务里可写的派活数不能超过同时运行的总数");
      }
      return out;
    };
    const save = async () => {
      try {
        const patch = collect();
        if (!Object.keys(patch).length) {
          st.guardsDirty = false;
          toast("护栏没有改动");
          return;
        }
        const data = await api.put("/api/settings", { guards: patch });
        if (st.dead) return;
        st.data.guards = data.guards;
        st.guardsDirty = false;
        const fresh = guardCard(st.data);
        card.replaceWith(fresh);
        st.guardEl = fresh;
        toast("护栏已保存，立即生效");
      } catch (error) {
        toast(error.message, true);
      }
    };
    const reset = () => {
      for (const [key, { input, scale }] of Object.entries(inputs)) {
        input.value = shown(d.guard_defaults[key], scale);
        input.classList.remove("bad");
      }
      st.guardsDirty = true;
      toast("已填回默认值，点“保存护栏”才生效");
    };

    const card = h("div", { class: "card guard-card" },
      h("div", { class: "card-body pad stack" },
        rows(GUARD_ROWS),
        h("details", { class: "guard-more", open: st.guardsOpen,
          ontoggle: (event) => { st.guardsOpen = event.currentTarget.open; } },
          h("summary", { text: "高级" }), rows(GUARD_ADVANCED)),
        h("div", { class: "small faint", text: "护栏由内核强制执行，模型改不了。保存后立即生效，不用重启；已经在进行的任务从下一次判断起按新值算。运行不设时限，长时间没有输出才会被当作卡住停掉。" })),
      h("div", { class: "card-foot" },
        h("button", { class: "btn small accent", type: "button", onclick: save }, "保存护栏"),
        h("button", { class: "btn ghost small", type: "button", onclick: reset }, "恢复默认")));
    return card;
  }

  // ---------------------------------------------------------- 汇总
  function render() {
    const d = st.data;
    const guards = st.guardsDirty && st.guardEl ? st.guardEl : guardCard(d);
    st.guardEl = guards;
    const usage = Object.values(d.usage || {});
    fill(page, 
      h("div", { class: "page-head" }, h("h1", { text: "设置" }),
        d.demo ? h("span", { class: "sub", text: "演示模式：所有职位都由模拟执行端扮演，这里的改动只影响演示数据。" }) : null),

      h("div", { class: "section-title first", text: "连接" }),
      h("div", { class: "stack" }, (d.connections || []).map(connectionCard)),
      h("div", { class: "small faint note", text: "Claude Code 和 Codex 用各自官方命令行的登录态，A-Agent 不保存、不代理它们的凭据，也不主动查询任何一家的额度；只在撞到限流时被动记下来并冷却。断开后，用到它的职位会换备用席位，没有备用的显示不可用。" }),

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
      guards,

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
      if (event.type === "vendor.updated" || event.type === "usage.recorded" || event.type === "settings.updated") {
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
