// 职位页：工牌墙、职位详情、编辑。

import { h, clear, fill, pill, avatar, fmtDur, toast, openDrawer } from "./dom.js";
import * as api from "./api.js";

const SECTIONS = [
  ["职责", "负责什么"],
  ["不负责", "不负责什么（写清楚，别人才知道不该找它）"],
  ["移交", "遇到不归它管的事，该交给谁"],
  ["交回", "交回结果时要包含什么"],
];
const DISPATCH_MODES = ["propose", "consult", "build", "review", "verify"];

export function mountRoles(root, app) {
  const st = { data: null, dead: false, timer: null };
  const page = h("div", { class: "page" });
  root.append(page);

  async function load() {
    if (st.dead) return;
    try {
      st.data = await api.get("/api/roles");
    } catch (error) {
      toast(error.message, true);
      return;
    }
    render();
  }

  function seatText(alias) {
    const seat = st.data.seats[alias];
    if (!seat) return `${alias}（不存在）`;
    const vendor = st.data.vendor_labels[seat.vendor] || seat.vendor;
    return `${alias} → ${seat.model} · ${vendor}` + (seat.effort ? ` · ${seat.effort}` : "");
  }

  function badge(role) {
    return h("button", { class: "badge-card" + (role.enabled ? "" : " off"), type: "button", role_color: role.color,
      onclick: () => openRole(role), "aria-label": `${role.name}，${role.tagline}` },
    h("span", { class: "lanyard", "aria-hidden": "true" }),
    h("span", { class: "badge-photo", "aria-hidden": "true", text: role.name.slice(0, 1) }),
    h("span", { class: "badge-name" }, role.name, role.host ? h("span", { class: "tag", text: "主持" }) : null),
    h("span", { class: "badge-tagline", text: role.tagline }),
    h("span", { class: "row wrap badge-pills" },
      pill(role.access === "write" ? "可写" : "只读", role.access === "write" ? "info" : ""),
      role.enabled && !role.available ? pill("席位不可用", "warn") : null),
    h("span", { class: "badge-foot", text: role.seat_label }));
  }

  function render() {
    const roles = st.data.roles;
    const on = roles.filter((r) => r.enabled);
    const off = roles.filter((r) => !r.enabled);
    fill(page, 
      h("div", { class: "page-head" },
        h("h1", { text: "职位" }),
        h("span", { class: "sub grow", text: "给人看的地图：谁管什么、能不能改文件、背后是哪个模型。" }),
        h("button", { class: "btn", type: "button", onclick: () => openEditor(null) }, "新建职位")),
      on.length > 5 ? h("div", { class: "banner info", text: `现在启用了 ${on.length} 个职位。超过 5 个，人就很难记住谁管什么；想扩展能力，优先换协作方式而不是加职位。` }) : null,
      h("div", { class: "badge-grid" }, on.map(badge)),
      off.length ? [h("div", { class: "section-title", text: "未启用的模板" }), h("div", { class: "badge-grid" }, off.map(badge))] : null);
  }

  // ---------------------------------------------------------- 详情
  function openRole(role) {
    const stats = role.stats || {};
    const rate = stats.ok ? Math.round((stats.first_pass / stats.ok) * 100) + "%" : "—";
    const body = h("div", { class: "stack" },
      h("div", { class: "row" }, avatar(role.name, role.color),
        h("div", { class: "grow" }, h("b", { text: role.name }), h("div", { class: "muted small", text: role.tagline })),
        pill(role.access === "write" ? "可写" : "只读", role.access === "write" ? "info" : ""),
        role.enabled ? null : pill("未启用")),
      h("div", { class: "card" }, h("div", { class: "card-body pad" },
        SECTIONS.map(([key]) => (role.sections[key] ? [h("div", { class: "label", text: key }), h("div", { class: "pre", text: role.sections[key] })] : null)))),
      h("div", { class: "card" }, h("div", { class: "card-body pad" },
        h("div", { class: "label", text: "协作方式" }),
        h("div", { class: "row wrap" }, role.modes.map((mode) => pill((role.mode_labels[mode] || mode) + (mode === role.default_mode && role.modes.length > 1 ? "（默认）" : "")))),
        h("div", { class: "label", text: "席位（按顺序找第一个可用的）" }),
        h("ul", { class: "list-tight" }, role.seats.map((alias) => h("li", { text: seatText(alias) }))),
        h("div", { class: "small faint", text: "席位别名在设置页改：模型升级只动那一行，职位卡不用改。" }))),
      role.host ? null : h("div", { class: "card" }, h("div", { class: "card-body pad" },
        h("div", { class: "label", text: "被派活的记录" }),
        stats.total ? h("div", { class: "stat-row" },
          h("div", { class: "stat" }, h("b", { text: String(stats.total) }), h("span", { text: "派活" })),
          h("div", { class: "stat" }, h("b", { text: String(stats.ok) }), h("span", { text: "做成" })),
          h("div", { class: "stat" }, h("b", { text: rate }), h("span", { text: "一次通过" })),
          h("div", { class: "stat" }, h("b", { text: String(stats.rework) }), h("span", { text: "返工" })),
          h("div", { class: "stat" }, h("b", { text: stats.avg_s ? fmtDur(stats.avg_s) : "—" }), h("span", { text: "平均用时" })))
          : h("div", { class: "faint small", text: "还没有被派过活。" }))),
      h("div", { class: "small faint", text: "来源：" + (role.source || "") }),
      h("div", { class: "row" },
        h("button", { class: "btn", type: "button", onclick: () => openEditor(role) }, "编辑"),
        role.host ? null : h("button", { class: "btn ghost", type: "button", onclick: () => toggle(role) }, role.enabled ? "停用" : "启用")));
    openDrawer(role.name, body);
  }

  function payloadOf(role, patch) {
    return Object.assign({
      id: role.id, name: role.name, tagline: role.tagline, order: role.order, host: role.host, enabled: role.enabled,
      access: role.access, modes: role.modes, default_mode: role.default_mode, seats: role.seats, color: role.color,
      sections: role.sections,
    }, patch || {});
  }

  async function save(payload) {
    try {
      await api.put("/api/roles", payload);
      toast(`职位 ${payload.name} 已保存`);
      document.getElementById("drawer-root").replaceChildren();
      app.refresh();
      await load();
      return true;
    } catch (error) {
      toast(error.message, true);
      return false;
    }
  }

  function toggle(role) {
    return save(payloadOf(role, { enabled: !role.enabled }));
  }

  // ---------------------------------------------------------- 编辑
  function openEditor(role) {
    const fresh = !role;
    const base = role || {
      id: "", name: "", tagline: "", order: 50, host: false, enabled: true, access: "readonly",
      modes: ["consult"], default_mode: "consult", seats: [], color: "#64748b", sections: {},
    };
    const field = (text, control, hint) => h("label", { class: "field" }, h("span", { text }), control,
      hint ? h("span", { class: "faint small", text: hint }) : null);

    const id = h("input", { class: "input", type: "text", value: base.id, disabled: !fresh, placeholder: "例如 tester", spellcheck: "false" });
    const name = h("input", { class: "input", type: "text", value: base.name, placeholder: "例如 测试员" });
    const tagline = h("input", { class: "input", type: "text", value: base.tagline, placeholder: "一句话说清它管什么" });
    const color = h("input", { class: "input color", type: "color", value: /^#[0-9a-fA-F]{6}$/.test(base.color) ? base.color : "#64748b" });
    const access = h("select", { class: "input", disabled: base.host },
      h("option", { value: "readonly", selected: base.access !== "write" }, "只读：只能看，不能改文件"),
      h("option", { value: "write", selected: base.access === "write" }, "可写：可以在自己的工作树里改文件"));
    const seats = h("input", { class: "input", type: "text", value: base.seats.join(", "), placeholder: "codex.review, claude.readonly", spellcheck: "false" });
    const defaultMode = h("select", { class: "input" });
    const modeBoxes = DISPATCH_MODES.map((mode) => {
      const box = h("input", { type: "checkbox", checked: base.modes.includes(mode), value: mode });
      box.addEventListener("change", syncModes);
      return [mode, box];
    });
    const sections = SECTIONS.map(([key, hint]) => {
      const area = h("textarea", { class: "input", rows: 3 });
      area.value = base.sections[key] || "";
      return [key, hint, area];
    });

    function checkedModes() {
      if (base.host) return ["host"];
      return modeBoxes.filter(([mode, box]) => box.checked && !(mode === "build" && access.value !== "write")).map(([mode]) => mode);
    }

    function syncModes() {
      for (const [mode, box] of modeBoxes) {
        if (mode !== "build") continue;
        box.disabled = access.value !== "write";
        if (box.disabled) box.checked = false;
      }
      const modes = checkedModes();
      const keep = modes.includes(defaultMode.value) ? defaultMode.value : (modes.includes(base.default_mode) ? base.default_mode : modes[0]);
      clear(defaultMode);
      for (const mode of modes) defaultMode.append(h("option", { value: mode, selected: mode === keep }, st.data.modes[mode] || mode));
    }
    access.addEventListener("change", syncModes);
    syncModes();

    const saveButton = h("button", { class: "btn accent", type: "button" }, "保存");
    saveButton.addEventListener("click", async () => {
      const modes = checkedModes();
      const payload = {
        id: id.value.trim(), name: name.value.trim(), tagline: tagline.value.trim(), order: base.order,
        host: base.host, enabled: base.enabled, access: access.value, modes,
        default_mode: defaultMode.value || modes[0] || "",
        seats: seats.value.split(/[,，\s]+/).map((s) => s.trim()).filter(Boolean),
        color: color.value,
        sections: Object.fromEntries(sections.map(([key, , area]) => [key, area.value.trim()])),
      };
      saveButton.disabled = true;
      const ok = await save(payload);
      if (!ok) saveButton.disabled = false;
    });

    const body = h("div", { class: "stack" },
      fresh ? h("div", { class: "banner info", text: "加职位之前先想一下：是不是换一种协作方式就够了？职位越多，越难记住谁管什么。" }) : null,
      field("标识", id, fresh ? "小写字母开头，只用小写字母、数字、连字符。保存后不能改。" : ""),
      field("名称", name, "@ 的时候用的就是这个名字"),
      field("一句话职责", tagline),
      h("div", { class: "row" }, field("颜色", color), h("div", { class: "grow" }, field("权限", access))),
      base.host ? null : h("div", { class: "field" }, h("span", { text: "协作方式" }),
        h("div", { class: "row wrap" }, modeBoxes.map(([mode, box]) => h("label", { class: "check" }, box, st.data.modes[mode] || mode))),
        h("span", { class: "faint small", text: "只读职位不能勾执行。方式决定它拿到什么上下文，比职位名更重要。" })),
      base.host ? null : field("默认方式", defaultMode, "直接 @ 它而不选方式时用这个"),
      field("席位别名", seats, "按优先顺序，用逗号分隔。可用的有：" + Object.keys(st.data.seats).join("、")),
      sections.map(([key, hint, area]) => field(key, area, hint)),
      h("div", { class: "row" }, saveButton,
        h("span", { class: "faint small", text: "保存为你自己的职位卡，覆盖同名的默认卡。" })));
    openDrawer(fresh ? "新建职位" : `编辑 ${base.name}`, body);
    (fresh ? id : name).focus();
  }

  load();
  document.title = "职位 · A-Agent";

  return {
    onEvent(event) {
      if (event.type === "vendor.updated" || event.type === "dispatch.updated" || (event.type === "kernel.notice" && event.payload && event.payload.roles)) {
        clearTimeout(st.timer);
        st.timer = setTimeout(() => { if (!document.querySelector(".drawer")) load(); }, 400);
      }
    },
    destroy() { st.dead = true; clearTimeout(st.timer); },
  };
}
