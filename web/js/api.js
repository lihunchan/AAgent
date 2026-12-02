// 人用接口的封装。改动类请求带自定义请求头，服务端据此拒绝跨站请求。

export class ApiError extends Error {
  constructor(status, message, code) {
    super(message);
    this.status = status;
    this.code = code;
  }
}

async function call(method, path, body) {
  const init = { method, credentials: "same-origin", headers: { "X-AAG": "1" } };
  if (body !== undefined) {
    init.headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(body);
  }
  let response;
  try {
    response = await fetch(path, init);
  } catch (error) {
    throw new ApiError(0, "连不上 A-Agent 服务。它可能已经退出了。");
  }
  let data = null;
  try {
    data = await response.json();
  } catch (error) {
    data = null;
  }
  if (!response.ok) throw new ApiError(response.status, (data && data.error) || `请求失败（${response.status}）`, data && data.code);
  return data;
}

export const get = (path) => call("GET", path);
export const post = (path, body) => call("POST", path, body || {});
export const put = (path, body) => call("PUT", path, body || {});

// 事件流：断线后浏览器会带着 Last-Event-ID 自动重连，服务端从那之后继续发。
export function connectEvents(after, onEvent, onStatus) {
  let source = null;
  let closed = false;
  let last = after || 0;
  const open = () => {
    if (closed) return;
    source = new EventSource(`/api/events?after=${last}`);
    source.onopen = () => onStatus && onStatus(true);
    source.onmessage = (message) => {
      try {
        const event = JSON.parse(message.data);
        last = event.seq;
        onEvent(event);
      } catch (error) { /* 忽略坏帧 */ }
    };
    source.onerror = () => {
      onStatus && onStatus(false);
      if (source.readyState === EventSource.CLOSED) {
        source.close();
        setTimeout(open, 2000);
      }
    };
  };
  open();
  return { close() { closed = true; if (source) source.close(); } };
}
