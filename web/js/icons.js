// 职位头像用的图标。职位卡里写 icon: <id>，界面按 id 画出来；没写或认不出就用名称的第一个字。
// 全部画在 24×24 的格子里，只用线条（描边颜色跟着职位颜色走），小到 22px 也认得出。
// 前八个给默认职位用，后面的留给自定义职位挑。

export const ROLE_ICONS = [
  { id: "hub", label: "调度", paths: [
    "M14.6 12.5a2.6 2.6 0 1 1-5.2 0 2.6 2.6 0 1 1 5.2 0",
    "M14 5.5a2 2 0 1 1-4 0 2 2 0 1 1 4 0",
    "M7 18.5a2 2 0 1 1-4 0 2 2 0 1 1 4 0",
    "M21 18.5a2 2 0 1 1-4 0 2 2 0 1 1 4 0",
    "M12 9.9V7.5", "M10 14.2l-3.5 3", "M14 14.2l3.5 3",
  ] },
  { id: "window", label: "界面", paths: [
    "M5 4h14a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2z",
    "M3 8.5h18", "M6 6.25h.01", "M8.5 6.25h.01",
    "M10 11.2l7 2.8-3.1 1.1-1.1 3.1z",
  ] },
  { id: "database", label: "数据", paths: [
    "M5 6c0-1.66 3.13-3 7-3s7 1.34 7 3-3.13 3-7 3-7-1.34-7-3z",
    "M5 6v12c0 1.66 3.13 3 7 3s7-1.34 7-3V6",
    "M5 12c0 1.66 3.13 3 7 3s7-1.34 7-3",
  ] },
  { id: "shield", label: "把关", paths: [
    "M12 3l7 2.8v5.7c0 4.3-2.9 7.9-7 9.5-4.1-1.6-7-5.2-7-9.5V5.8z",
    "M9 12l2.1 2.1 4-4.2",
  ] },
  { id: "bulb", label: "点子", paths: [
    "M9 17v-1.2c0-.7-.3-1.25-.85-1.7A6 6 0 1 1 15.85 14.1c-.55.45-.85 1-.85 1.7V17z",
    "M10 20h4", "M10.3 12.6l1.7 1.5 1.7-1.5",
  ] },
  { id: "pen", label: "文字", paths: [
    "M17.4 4.4a1.6 1.6 0 0 1 2.2 2.2L8.6 17.6 4.5 19.5l1.9-4.1z",
    "M15.4 6.4l2.2 2.2", "M13 19.5h6.5",
  ] },
  { id: "book", label: "资料", paths: [
    "M12 6.5c-1.6-1.3-4-1.9-8-1.6v13c4-.3 6.4.3 8 1.6 1.6-1.3 4-1.9 8-1.6v-13c-4-.3-6.4.3-8 1.6z",
    "M12 6.5v13",
  ] },
  { id: "search", label: "核查", paths: [
    "M16.5 10.5a6 6 0 1 1-12 0 6 6 0 1 1 12 0",
    "M14.8 14.8 20 20", "M8 10.7l1.8 1.8 3.3-3.5",
  ] },
  { id: "flask", label: "测试", paths: [
    "M9.5 3h5", "M10.5 3v5.5l-5.2 9.1A2 2 0 0 0 7 20.6h10a2 2 0 0 0 1.7-3l-5.2-9.1V3", "M7.1 14.5h9.8",
  ] },
  { id: "chart", label: "图表", paths: [
    "M3.5 20.5h17", "M7.5 17v-5", "M12 17V6", "M16.5 17v-8",
  ] },
  { id: "terminal", label: "终端", paths: [
    "M5 4.5h14a2 2 0 0 1 2 2v11a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-11a2 2 0 0 1 2-2z",
    "M7 9.5l3 2.5-3 2.5", "M12.5 15h4.5",
  ] },
  { id: "globe", label: "语言", paths: [
    "M20.5 12a8.5 8.5 0 1 1-17 0 8.5 8.5 0 1 1 17 0", "M3.5 12h17",
    "M12 3.5c2.3 2.3 3.5 5.2 3.5 8.5s-1.2 6.2-3.5 8.5c-2.3-2.3-3.5-5.2-3.5-8.5S9.7 5.8 12 3.5z",
  ] },
  { id: "target", label: "目标", paths: [
    "M20.5 12a8.5 8.5 0 1 1-17 0 8.5 8.5 0 1 1 17 0", "M17 12a5 5 0 1 1-10 0 5 5 0 1 1 10 0", "M12 12h.01",
  ] },
  { id: "code", label: "代码", paths: [
    "M8.5 7.5 4 12l4.5 4.5", "M15.5 7.5 20 12l-4.5 4.5", "M13.2 5.5l-2.4 13",
  ] },
  { id: "chat", label: "对话", paths: [
    "M5 5h14a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2h-7l-4.5 3.5V17H5a2 2 0 0 1-2-2V7a2 2 0 0 1 2-2z",
    "M8.5 11h.01", "M12 11h.01", "M15.5 11h.01",
  ] },
  { id: "spark", label: "通用", paths: [
    "M11 5c.6 4.6 2.4 6.9 7 7.5-4.6.6-6.4 2.9-7 7.5-.6-4.6-2.4-6.9-7-7.5 4.6-.6 6.4-2.9 7-7.5z",
    "M18.5 3v3.5", "M16.75 4.75h3.5",
  ] },
];

const NS = "http://www.w3.org/2000/svg";
const BY_ID = new Map(ROLE_ICONS.map((icon) => [icon.id, icon]));

// 每次都新建节点：同一个图标可能同时出现在页面的好几处。
export function iconSvg(id) {
  const icon = BY_ID.get(id);
  if (!icon) return null;
  const svg = document.createElementNS(NS, "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("aria-hidden", "true");
  svg.setAttribute("focusable", "false");
  for (const d of icon.paths) {
    const path = document.createElementNS(NS, "path");
    path.setAttribute("d", d);
    svg.append(path);
  }
  return svg;
}
