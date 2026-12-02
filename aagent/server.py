"""本地服务：静态文件、人用接口、事件流。

安全边界：
- 只绑 127.0.0.1。
- 校验 Host，挡 DNS 重绑定。
- 接口要求浏览器会话（HttpOnly、SameSite=Strict 的 cookie，首次用一次性配对码换取，磁盘上只存哈希）。
- 改动类请求还要校验来源，并要求自定义请求头；不发任何 CORS 头。
- 响应带内容安全策略：模型输出即使夹带了脚本也不会被执行。
"""
import fcntl
import hashlib
import json
import os
import secrets
import signal
import subprocess
import sys
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
from urllib.parse import parse_qsl, urlsplit

from .api import Api, NotFound
from .config import REPO_ROOT
from .kernel import Kernel
from .machine import Refused

WEB_ROOT = (REPO_ROOT / "web").resolve()
COOKIE = "aag_s"
MAX_BODY = 2 * 1024 * 1024
SESSION_DAYS = 30
HEARTBEAT_S = 15

CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".json": "application/json; charset=utf-8",
    ".webmanifest": "application/manifest+json; charset=utf-8",
}

SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
                               "connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Opener-Policy": "same-origin",
}


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class Server:
    def __init__(self, kernel: Kernel, port: int = 0, host: str = "127.0.0.1"):
        self.k = kernel
        self.api = Api(kernel)
        self.pair_code = secrets.token_urlsafe(18)
        self.httpd = ThreadingHTTPServer((host, port), _make_handler(self))
        self.httpd.daemon_threads = True
        self.port = int(self.httpd.server_address[1])
        self.hosts = ("127.0.0.1:%d" % self.port, "localhost:%d" % self.port)
        self.origins = tuple("http://" + h for h in self.hosts)
        self._thread: Optional[threading.Thread] = None
        self._write_info()

    def _write_info(self) -> None:
        """把端口和当前配对码写到主目录（权限 0600），`aag open` 用它生成链接。"""
        path = self.k.home / "server.json"
        tmp = path.with_suffix(".tmp")
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"port": self.port, "pid": os.getpid(), "pair": self.pair_code}, fh)
        os.replace(str(tmp), str(path))

    def pair_url(self) -> str:
        return "http://127.0.0.1:%d/pair?code=%s" % (self.port, self.pair_code)

    def new_session(self) -> str:
        token = secrets.token_urlsafe(32)
        with self.k.store.tx() as tx:
            tx.x("INSERT INTO sessions(hash, created_at, last_seen) VALUES(?,?,?)",
                 (_hash(token), tx.now(), tx.now()))
            tx.x("DELETE FROM sessions WHERE last_seen < ?", (tx.now() - SESSION_DAYS * 86400,))
        self.pair_code = secrets.token_urlsafe(18)       # 配对码一次性
        self._write_info()
        return token

    def valid_session(self, token: str) -> bool:
        if not token:
            return False
        return self.k.store.one("SELECT 1 FROM sessions WHERE hash=?", (_hash(token),)) is not None

    def start_background(self) -> None:
        self._thread = threading.Thread(target=self.httpd.serve_forever, name="aag-http", daemon=True)
        self._thread.start()

    def serve_forever(self) -> None:
        self.httpd.serve_forever()

    def shutdown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        try:
            (self.k.home / "server.json").unlink()
        except OSError:
            pass


def _make_handler(server: Server) -> Any:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "A-Agent"
        sys_version = ""

        def log_message(self, fmt: str, *args: Any) -> None:      # 不往终端刷访问日志
            return

        # ---- 输出 ----
        def _send(self, status: int, body: bytes, ctype: str, extra: Optional[Dict[str, str]] = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for key, value in SECURITY_HEADERS.items():
                self.send_header(key, value)
            for key, value in (extra or {}).items():
                self.send_header(key, value)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _json(self, status: int, payload: Any, extra: Optional[Dict[str, str]] = None) -> None:
            self._send(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                       "application/json; charset=utf-8", extra)

        # ---- 鉴权 ----
        def _cookie(self) -> str:
            raw = self.headers.get("Cookie") or ""
            for part in raw.split(";"):
                name, _, value = part.strip().partition("=")
                if name == COOKIE:
                    return value
            return ""

        def _authed(self) -> bool:
            return server.valid_session(self._cookie())

        def _same_origin(self) -> bool:
            origin = self.headers.get("Origin")
            if origin is not None and origin not in server.origins:
                return False
            site = self.headers.get("Sec-Fetch-Site")
            if site is not None and site not in ("same-origin", "none"):
                return False
            return self.headers.get("X-AAG") == "1"

        # ---- 路由 ----
        def do_GET(self) -> None:
            self._route("GET")

        def do_POST(self) -> None:
            self._route("POST")

        def do_PUT(self) -> None:
            self._route("PUT")

        def _route(self, method: str) -> None:
            try:
                if (self.headers.get("Host") or "") not in server.hosts:
                    self._json(403, {"error": "不认识的主机名"})
                    return
                parsed = urlsplit(self.path)
                path = parsed.path
                query = dict(parse_qsl(parsed.query))
                if path == "/pair" and method == "GET":
                    self._pair(query)
                elif path.startswith("/api/"):
                    self._api(method, path, query)
                elif method == "GET":
                    self._static(path)
                else:
                    self._json(405, {"error": "不支持的方法"})
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True
            except Exception:
                server.k.log("接口出错：\n" + traceback.format_exc())
                try:
                    self._json(500, {"error": "服务内部出错，详情在 kernel.log"})
                except Exception:
                    self.close_connection = True

        def _pair(self, query: Dict[str, str]) -> None:
            code = query.get("code") or ""
            if not code or not secrets.compare_digest(code, server.pair_code):
                self._send(403, "配对链接无效或已经用过。回到终端运行 bin/aag open 取一个新的。".encode("utf-8"),
                           "text/plain; charset=utf-8")
                return
            token = server.new_session()
            cookie = "%s=%s; Path=/; HttpOnly; SameSite=Strict; Max-Age=%d" % (
                COOKIE, token, SESSION_DAYS * 86400)
            self._send(302, b"", "text/plain; charset=utf-8", {"Location": "/", "Set-Cookie": cookie})

        def _api(self, method: str, path: str, query: Dict[str, str]) -> None:
            if not self._authed():
                self._json(401, {"error": "需要配对：回到终端，打开 A-Agent 启动时打印的链接，或运行 bin/aag open。"})
                return
            if method != "GET" and not self._same_origin():
                self._json(403, {"error": "来源不对"})
                return
            if path == "/api/events" and method == "GET":
                self._events(query)
                return
            body: Dict[str, Any] = {}
            if method != "GET":
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    length = -1
                if length < 0:
                    self.close_connection = True
                    self._json(400, {"error": "请求头里的长度不对"})
                    return
                if length > MAX_BODY:
                    # 把多出来的内容读掉再答复，浏览器才能看到这条提示而不是连接被掐断；实在太大就直接断开
                    self.close_connection = True
                    left = length if length <= 8 * MAX_BODY else 0
                    while left > 0:
                        chunk = self.rfile.read(min(left, 65536))
                        if not chunk:
                            break
                        left -= len(chunk)
                    self._json(413, {"error": "请求太大"})
                    return
                raw = self.rfile.read(length) if length else b""
                if raw:
                    try:
                        body = json.loads(raw.decode("utf-8"))
                    except (ValueError, UnicodeDecodeError):
                        self._json(400, {"error": "请求体不是合法的 JSON"})
                        return
                    if not isinstance(body, dict):
                        self._json(400, {"error": "请求体要是一个 JSON 对象"})
                        return
            try:
                payload = server.api.handle(method, path, query, body)
            except Refused as exc:
                self._json(400 if exc.code == 2 else 409, {"error": exc.message, "code": exc.code})
                return
            except NotFound:
                self._json(404, {"error": "没有这个接口或对象"})
                return
            self._json(200, payload if payload is not None else {"ok": True})

        def _events(self, query: Dict[str, str]) -> None:
            try:
                last = int(self.headers.get("Last-Event-ID") or query.get("after") or 0)
            except ValueError:
                last = 0
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.send_header("X-Accel-Buffering", "no")
            for key, value in SECURITY_HEADERS.items():
                self.send_header(key, value)
            self.end_headers()
            self.close_connection = True
            store = server.k.store
            try:
                self.wfile.write(b"retry: 1500\n\n")
                self.wfile.flush()
                while True:
                    events = store.events_after(last, 200)
                    if not events:
                        if not store.wait_events(last, HEARTBEAT_S):
                            self.wfile.write(b": ping\n\n")
                            self.wfile.flush()
                        continue
                    chunks = []
                    for event in events:
                        last = event["seq"]
                        data = json.dumps({
                            "seq": event["seq"], "type": event["type"], "task": event["task_id"],
                            "dispatch": event["dispatch_id"], "run": event["run_id"],
                            "actor": event["actor"], "payload": event["payload"], "ts": event["ts"],
                        }, ensure_ascii=False)
                        chunks.append("id: %d\ndata: %s\n\n" % (event["seq"], data))
                    self.wfile.write("".join(chunks).encode("utf-8"))
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError, ValueError):
                return

        def _static(self, path: str) -> None:
            rel = "index.html" if path in ("/", "") else path.lstrip("/")
            target = (WEB_ROOT / rel).resolve()
            if not str(target).startswith(str(WEB_ROOT) + os.sep) or not target.is_file():
                self._send(404, "没有这个页面".encode("utf-8"), "text/plain; charset=utf-8")
                return
            ctype = CONTENT_TYPES.get(target.suffix.lower(), "application/octet-stream")
            self._send(200, target.read_bytes(), ctype)

    return Handler


# ---------------------------------------------------------------- 启动

def _seed_demo(kernel: Kernel) -> None:
    """演示模式第一次启动：建一个可以随便折腾的小仓库。"""
    if kernel.store.one("SELECT 1 FROM projects") is not None:
        return
    repo = kernel.home / "demo-project"
    if not repo.exists():
        repo.mkdir(parents=True)
        (repo / "README.md").write_text("# 演示项目\n\n这是 A-Agent 演示模式自动创建的仓库，可以随便折腾。\n",
                                        encoding="utf-8")
        env = dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null", GIT_TERMINAL_PROMPT="0")
        ident = ["-c", "user.name=演示", "-c", "user.email=demo@localhost", "-c", "commit.gpgsign=false"]
        for args in (["init", "-q", "-b", "main", "."], ["add", "-A"], ["commit", "-q", "-m", "初始提交"]):
            subprocess.run(["/usr/bin/git"] + ident + args, cwd=str(repo), env=env, check=False,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    kernel.add_project(str(repo), "演示项目")


def serve(port: int = 0, demo: bool = False, open_browser: bool = True, home: Optional[str] = None) -> int:
    if demo and not home and not os.environ.get("AAG_HOME"):
        home = str(Path.home() / ".aagent-demo")       # 演示数据不和真实账本混在一起
    # 演示模式把模拟执行端放慢一点，界面上才看得清每一步
    overrides = {"demo": True, "vendors": {"mock": {"delay": 0.7}}} if demo else None
    kernel = Kernel(home=Path(home) if home else None, overrides=overrides)
    lock = open(str(kernel.home / "server.lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        sys.stderr.write("已经有一个 A-Agent 在用这个数据目录（%s）。运行 bin/aag open 打开它。\n" % kernel.home)
        return 1
    try:
        server = Server(kernel, port or int(kernel.cfg.get("port") or 4517))
    except OSError as exc:
        sys.stderr.write("端口被占用，换一个：bin/aag serve --port <端口>（%s）\n" % exc)
        return 1
    if demo:
        _seed_demo(kernel)
    kernel.start()
    url = server.pair_url()
    sys.stdout.write("A-Agent 已启动%s\n  %s\n这个链接带一次性配对码，只在本机有效。按 Ctrl+C 退出。\n"
                     % ("（演示模式：所有职位都由模拟执行端扮演）" if demo else "", url))
    sys.stdout.flush()
    if open_browser:
        subprocess.Popen(["/usr/bin/open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    # Ctrl+C 和 kill 都走同一条干净退出的路。
    # 从脚本里放到后台启动时，SIGINT 会被继承成"忽略"，这里显式恢复。
    def _quit(signum: int, frame: Any) -> None:
        raise KeyboardInterrupt()

    signal.signal(signal.SIGINT, _quit)
    signal.signal(signal.SIGTERM, _quit)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        kernel.stop()
    return 0


def open_running(home: Optional[str] = None, demo: bool = False, show_only: bool = False) -> int:
    from .config import home as default_home
    base = Path(home) if home else (Path.home() / ".aagent-demo" if demo else default_home())
    try:
        info = json.loads((base / "server.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        sys.stderr.write("没有找到正在运行的 A-Agent（%s）。先运行 bin/aag serve。\n" % base)
        return 1
    url = "http://127.0.0.1:%d/pair?code=%s" % (int(info["port"]), info["pair"])
    sys.stdout.write(url + "\n")
    if not show_only:
        subprocess.Popen(["/usr/bin/open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return 0
