// DOM 小工具。所有内容都通过 textContent 或文本节点进入页面，不拼 HTML 字符串：
// 模型输出里即使夹带了标签，也只会被当成文字显示。

import { iconSvg } from "./icons.js";

export function h(tag, props, ...children) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(props || {})) {
    if (value === undefined || value === null || value === false) continue;
    if (key === "class") el.className = value;
    else if (key === "text") el.textContent = value;
    else if (key === "role_color") el.style.setProperty("--role", value);
    else if (key.startsWith("on") && typeof value === "function") el.addEventListener(key.slice(2), value);
    else if (key === "value") el.value = value;
    else if (key === "checked" || key === "disabled" || key === "selected" || key === "open") el[key] = Boolean(value);
    else el.setAttribute(key, value === true ? "" : String(value));
  }
  append(el, children);
  return el;
}

export function append(el, children) {
  for (const child of children.flat(Infinity)) {
    if (child === undefined || child === null || child === false) continue;
    el.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return el;
}

export function clear(el) {
  while (el.firstChild) el.removeChild(el.firstChild);
  return el;
}

// 清空后重新填充。和原生的 el.append 不同：会跳过 null、false，并展开数组。
export function fill(el, ...children) {
  return append(clear(el), children);
}

export function fmtTime(ts) {
  if (!ts) return "";
  const d = new Date(ts * 1000);
  return `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
}

export function fmtDay(ts) {
  if (!ts) return "";
  const d = new Date(ts * 1000);
  const now = new Date();
  if (d.toDateString() === now.toDateString()) return fmtTime(ts);
  return `${d.getMonth() + 1}月${d.getDate()}日`;
}

export function fmtDur(seconds) {
  const s = Math.max(0, Math.round(seconds || 0));
  if (s < 60) return `${s} 秒`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m} 分 ${String(s % 60).padStart(2, "0")} 秒`;
  return `${Math.floor(m / 60)} 小时 ${m % 60} 分`;
}

export function fmtNum(n) {
  n = Number(n || 0);
  if (n >= 1e6) return (n / 1e6).toFixed(1).replace(/\.0$/, "") + "M";
  if (n >= 1e3) return (n / 1e3).toFixed(1).replace(/\.0$/, "") + "k";
  return String(n);
}

export function pill(text, tone) {
  return h("span", { class: "pill" + (tone ? " " + tone : ""), text });
}

// 职位头像。who 带 name、color、icon：职位卡写了 icon 就画图标，没写或认不出就用名称的第一个字。
// 没给颜色就沿用外层的 --role。size：small（22px）、photo（工牌照片），不给就是常规大小。
export function avatar(who, size) {
  const role = who || {};
  return h("span", { class: "avatar" + (size ? " " + size : ""), role_color: role.color || null, "aria-hidden": "true" },
    iconSvg(role.icon) || (role.name || "?").trim().slice(0, 1));
}

export function bullets(items, ordered) {
  const rows = (items || []).filter((item) => String(item || "").trim());
  if (!rows.length) return h("span", { class: "faint", text: "（无）" });
  return h(ordered ? "ol" : "ul", { class: "list-tight" }, rows.map((item) => h("li", { text: String(item) })));
}

// ---- 极简 Markdown：段落、列表、代码块、行内代码、加粗。其余原样显示。 ----
function inline(text) {
  const out = [];
  const parts = String(text).split(/(`[^`\n]+`|\*\*[^*\n]+\*\*)/g);
  for (const part of parts) {
    if (!part) continue;
    if (part.length > 2 && part.startsWith("`") && part.endsWith("`")) out.push(h("code", { text: part.slice(1, -1) }));
    else if (part.length > 4 && part.startsWith("**") && part.endsWith("**")) out.push(h("b", { text: part.slice(2, -2) }));
    else out.push(document.createTextNode(part));
  }
  return out;
}

export function md(text) {
  const root = h("div", { class: "md" });
  const lines = String(text || "").replace(/\r/g, "").split("\n");
  let para = [];
  let list = null;
  let code = null;
  const flushPara = () => {
    if (!para.length) return;
    const p = h("p");
    para.forEach((line, index) => {
      if (index) p.append(h("br"));
      append(p, inline(line));
    });
    root.append(p);
    para = [];
  };
  const flushList = () => { list = null; };
  for (const line of lines) {
    if (code !== null) {
      if (line.trim().startsWith("```")) {
        root.append(h("pre", null, h("code", { text: code.join("\n") })));
        code = null;
      } else code.push(line);
      continue;
    }
    if (line.trim().startsWith("```")) { flushPara(); flushList(); code = []; continue; }
    const bullet = line.match(/^\s*[-*•]\s+(.*)$/);
    const number = line.match(/^\s*\d+[.、)]\s+(.*)$/);
    if (bullet || number) {
      flushPara();
      const tag = bullet ? "ul" : "ol";
      if (!list || list.tagName.toLowerCase() !== tag) { list = h(tag); root.append(list); }
      list.append(append(h("li"), inline((bullet || number)[1])));
      continue;
    }
    flushList();
    if (!line.trim()) { flushPara(); continue; }
    const heading = line.match(/^#{1,4}\s+(.*)$/);
    if (heading) { flushPara(); root.append(h("p", null, h("b", { text: heading[1] }))); continue; }
    para.push(line);
  }
  if (code !== null) root.append(h("pre", null, h("code", { text: code.join("\n") })));
  flushPara();
  return root;
}

export function patchView(text) {
  const pre = h("pre", { class: "patch" });
  for (const line of String(text || "").split("\n")) {
    let cls = "";
    if (line.startsWith("+++") || line.startsWith("---") || line.startsWith("diff ")) cls = "file";
    else if (line.startsWith("@@")) cls = "hunk";
    else if (line.startsWith("+")) cls = "add";
    else if (line.startsWith("-")) cls = "del";
    pre.append(cls ? h("span", { class: cls, text: line }) : document.createTextNode(line), "\n");
  }
  return pre;
}

export function toast(text, bad) {
  const root = document.getElementById("toast-root");
  const el = h("div", { class: "toast" + (bad ? " bad" : ""), text });
  root.append(el);
  setTimeout(() => el.remove(), bad ? 7000 : 3200);
}

// ---- 抽屉 ----
export function openDrawer(title, body, onClose) {
  const root = document.getElementById("drawer-root");
  clear(root);
  const close = () => { clear(root); document.removeEventListener("keydown", onKey); if (onClose) onClose(); };
  const onKey = (event) => { if (event.key === "Escape") close(); };
  document.addEventListener("keydown", onKey);
  const drawer = h("aside", { class: "drawer", role: "dialog", "aria-label": title },
    h("div", { class: "drawer-head" },
      h("h2", { class: "grow", text: title }),
      h("button", { class: "btn ghost small", onclick: close, text: "关闭" })),
    h("div", { class: "drawer-body" }, body));
  root.append(h("div", { class: "drawer-backdrop", onclick: close }), drawer);
  return { close, body: drawer.querySelector(".drawer-body") };
}

export const TASK_TONE = {
  triage: "", awaiting_approval: "warn", working: "info", reviewing: "info",
  ready: "ok", merged: "ok", closed: "", cancelled: "",
};

export const DISPATCH_TONE = {
  queued: "", preparing: "info", running: "info", gating: "info", verified: "warn", merging: "info",
  accepted: "ok", done: "ok", dropped: "", failed: "bad", timeout: "bad", cancelled: "",
};

export const VENDOR_TONE = { ok: "ok", cooling: "warn", disabled: "", missing: "bad", unconfigured: "warn", unauthed: "warn" };
export const VENDOR_WORD = { ok: "已连接", cooling: "冷却中", disabled: "未连接", missing: "未安装", unconfigured: "未配置", unauthed: "未登录" };
