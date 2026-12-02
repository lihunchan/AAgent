// 输入框：@ 选人、走法提示、协作方式选择。
// 走法的判定和服务端一致：以 @职位 开头且全文只提到这一个职位 → 直派；否则交给总调度。

import { h, clear, avatar } from "./dom.js";

export function parseMentions(text, roles) {
  const names = [];
  for (const role of roles) {
    if (!role.enabled) continue;
    names.push([role.name, role]);
    names.push([role.id, role]);
  }
  names.sort((a, b) => b[0].length - a[0].length);
  const found = [];
  for (const [name, role] of names) {
    let from = 0;
    for (;;) {
      const index = text.indexOf("@" + name, from);
      if (index < 0) break;
      found.push([index, index + name.length + 1, role]);
      from = index + 1;
    }
  }
  found.sort((a, b) => a[0] - b[0] || b[1] - a[1]);
  const spans = [];
  for (const span of found) {
    if (spans.length && span[0] < spans[spans.length - 1][1]) continue;
    spans.push(span);
  }
  const mentions = [];
  for (const span of spans) if (!mentions.includes(span[2])) mentions.push(span[2]);
  const offset = text.length - text.trimStart().length;
  const leading = spans.length && spans[0][0] === offset ? spans[0][2] : null;
  return { mentions, leading };
}

export function createComposer(opts) {
  const state = { roles: opts.roles || [], mode: "", sending: false, items: [], selected: 0, token: null };

  const textarea = h("textarea", {
    rows: opts.big ? 3 : 1, placeholder: opts.placeholder || "说点什么，或者 @ 一个职位",
    "aria-label": "消息", spellcheck: "false",
  });
  const hint = h("div", { class: "route-hint" });
  const sendButton = h("button", { class: "btn primary send", title: "发送（回车）", "aria-label": "发送" }, "↑");
  const pop = h("div", { class: "mention-pop hidden", role: "listbox", "aria-label": "选择职位" });
  const box = h("div", { class: "composer-box" }, textarea, h("div", { class: "composer-row" }, hint, sendButton));
  const el = h("div", { class: "composer" }, h("div", { class: "composer-inner" }, pop, box));

  const mentionable = () => state.roles.filter((role) => role.enabled && !role.host);

  function route() {
    const text = textarea.value;
    const { mentions, leading } = parseMentions(text, state.roles);
    if (leading && !leading.host && mentions.length === 1) return { kind: "direct", role: leading };
    return { kind: "host", mentions: mentions.filter((role) => !role.host) };
  }

  function renderHint() {
    clear(hint);
    if (opts.disabledReason) { hint.append(opts.disabledReason); return; }
    if (!textarea.value.trim()) { hint.append(h("span", { class: "faint", text: opts.idleHint || "回车发送，Shift + 回车换行，@ 选职位" })); return; }
    const r = route();
    if (r.kind === "direct") {
      const modes = r.role.modes.filter((mode) => mode !== "host");
      if (!modes.includes(state.mode)) state.mode = r.role.default_mode;
      hint.append("直接派给 ", h("b", { text: r.role.name }), "，不经过总调度");
      if (modes.length > 1) {
        for (const mode of modes) {
          hint.append(h("button", {
            class: "chip", type: "button", "aria-pressed": String(mode === state.mode),
            onclick: () => { state.mode = mode; renderHint(); textarea.focus(); },
          }, r.role.mode_labels[mode] || mode));
        }
      } else {
        hint.append(h("span", { class: "tag", text: r.role.mode_labels[modes[0]] || modes[0] }));
      }
      if (!r.role.available) hint.append(h("span", { class: "pill warn", text: "席位现在不可用" }));
      else if (state.mode === "build") hint.append(h("span", { class: "faint", text: "交回后由你验收" }));
    } else {
      hint.append("交给", h("b", { text: opts.hostName || "总调度" }), "安排");
      if (r.mentions.length) hint.append(h("span", { class: "faint", text: "提到了 " + r.mentions.map((m) => m.name).join("、") }));
      const hostRole = state.roles.find((role) => role.host && role.enabled);
      if (hostRole && !hostRole.available) hint.append(h("span", { class: "pill warn", text: "总调度现在不可用，可以用 @ 开头直接点一个职位" }));
    }
  }

  function autosize() {
    textarea.style.height = "auto";
    textarea.style.height = Math.min(textarea.scrollHeight, 220) + "px";
  }

  function closePop() {
    state.items = [];
    state.token = null;
    pop.classList.add("hidden");
    clear(pop);
  }

  function renderPop() {
    clear(pop);
    if (!state.items.length) { pop.classList.add("hidden"); return; }
    pop.classList.remove("hidden");
    state.items.forEach((role, index) => {
      pop.append(h("div", {
        class: "mention-item", role: "option", "aria-selected": String(index === state.selected),
        onmousedown: (event) => { event.preventDefault(); pick(role); },
        onmouseenter: () => { state.selected = index; renderPop(); },
      },
      avatar(role.name, role.color, true),
      h("span", { class: "name", text: role.name }),
      role.access === "readonly" ? h("span", { class: "tag", text: "只读" }) : null,
      h("span", { class: "faint small grow", text: role.tagline }),
      role.available ? h("span", { class: "faint small", text: role.seat_label }) : h("span", { class: "pill warn", text: "席位不可用" })));
    });
  }

  function updatePop() {
    const caret = textarea.selectionStart;
    const before = textarea.value.slice(0, caret);
    const match = before.match(/@([^\s@，。、；：,.;:]*)$/);
    if (!match) { closePop(); return; }
    const query = match[1].toLowerCase();
    state.token = { start: caret - match[0].length, end: caret };
    state.items = mentionable().filter((role) =>
      !query || role.name.toLowerCase().includes(query) || role.id.startsWith(query));
    if (state.selected >= state.items.length) state.selected = 0;
    renderPop();
  }

  function pick(role) {
    if (!state.token) return;
    const value = textarea.value;
    const insert = "@" + role.name + " ";
    textarea.value = value.slice(0, state.token.start) + insert + value.slice(state.token.end);
    const caret = state.token.start + insert.length;
    textarea.setSelectionRange(caret, caret);
    closePop();
    autosize();
    renderHint();
    textarea.focus();
  }

  async function send() {
    const text = textarea.value.trim();
    if (!text || state.sending || opts.disabledReason) return;
    const r = route();
    state.sending = true;
    sendButton.disabled = true;
    try {
      await opts.onSend(text, r.kind === "direct" ? state.mode : "", r);
      textarea.value = "";
      state.mode = "";
      autosize();
    } catch (error) {
      // 没发出去：输入的内容原样留着，提示由 onSend 负责
    } finally {
      state.sending = false;
      sendButton.disabled = Boolean(opts.disabledReason);
      renderHint();
    }
  }

  textarea.addEventListener("input", () => { autosize(); updatePop(); renderHint(); });
  textarea.addEventListener("click", updatePop);
  textarea.addEventListener("blur", () => setTimeout(closePop, 120));
  textarea.addEventListener("keydown", (event) => {
    // 输入法正在选字时的回车是"确认选字"，不是发送
    if (event.isComposing || event.keyCode === 229) return;
    if (state.items.length) {
      if (event.key === "ArrowDown") { state.selected = (state.selected + 1) % state.items.length; renderPop(); event.preventDefault(); return; }
      if (event.key === "ArrowUp") { state.selected = (state.selected - 1 + state.items.length) % state.items.length; renderPop(); event.preventDefault(); return; }
      if (event.key === "Enter" || event.key === "Tab") { pick(state.items[state.selected]); event.preventDefault(); return; }
      if (event.key === "Escape") { closePop(); event.preventDefault(); return; }
    }
    if (event.key === "Enter" && !event.shiftKey) { event.preventDefault(); send(); }
  });
  sendButton.addEventListener("click", send);

  renderHint();
  return {
    el,
    focus: () => textarea.focus(),
    setValue: (value) => { textarea.value = value; autosize(); renderHint(); textarea.focus(); },
    setRoles: (roles, resetMode = false) => {
      state.roles = roles || [];
      if (resetMode) state.mode = "";
      if (state.token) updatePop();
      renderHint();
    },
    setDisabled: (reason) => {
      opts.disabledReason = reason || "";
      textarea.disabled = Boolean(reason);
      sendButton.disabled = Boolean(reason) || state.sending;
      renderHint();
    },
    setHostName: (name) => { opts.hostName = name; renderHint(); },
  };
}
