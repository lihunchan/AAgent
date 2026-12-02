"""本地服务：静态文件、人用接口、事件流。

安全边界：
- 只绑 127.0.0.1。
- 校验 Host，挡 DNS 重绑定。
- 接口要求浏览器会话（HttpOnly、SameSite=Strict 的 cookie，首次用一次性配对码换取，磁盘上只存哈希）。
- 改动类请求还要校验来源，并要求自定义请求头；不发任何 CORS 头。
- 响应带内容安全策略：模型输出即使夹带了脚本也不会被执行。
"""
import errno
import fcntl
import hashlib
import json
import os
import secrets
import signal
import subprocess
import sys
import threading
import time
import traceback
from contextlib import ExitStack, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socketserver import TCPServer
from typing import Any, Dict, Iterator, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit

from .adapters.base import clean_env
from .api import Api, NotFound
from .config import REPO_ROOT, home as default_home
from .kernel import Kernel
from .machine import Refused

WEB_ROOT = (REPO_ROOT / "web").resolve()
COOKIE = "aag_s"
MAX_BODY = 2 * 1024 * 1024
SESSION_DAYS = 30
HEARTBEAT_S = 15
STARTUP_WAIT_S = 10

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


class LocalHTTPServer(ThreadingHTTPServer):
    def server_bind(self) -> None:
        # 调度台只监听回环地址。HTTPServer 在这里反查主机名，会让访达启动依赖 mDNS。
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address


class Server:
    def __init__(self, kernel: Kernel, port: int = 0, host: str = "127.0.0.1"):
        self.k = kernel
        self.api = Api(kernel)
        self.pair_code = secrets.token_urlsafe(18)
        self._pair_lock = threading.Lock()
        self.httpd = LocalHTTPServer((host, port), _make_handler(self))
        self.httpd.daemon_threads = True
        self.port = int(self.httpd.server_address[1])
        self.hosts = ("127.0.0.1:%d" % self.port, "localhost:%d" % self.port)
        self.origins = tuple("http://" + h for h in self.hosts)
        self._thread: Optional[threading.Thread] = None
        self._closing = threading.Event()

    def _write_info(self) -> None:
        """把端口和当前配对码写到主目录（权限 0600），`aag open` 用它生成链接。"""
        path = self.k.home / "server.json"
        tmp = path.with_suffix(".tmp")
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"port": self.port, "pid": os.getpid(), "pair": self.pair_code,
                       "demo": bool(self.k.cfg.get("demo"))}, fh)
        os.replace(str(tmp), str(path))

    def pair_url(self) -> str:
        return "http://127.0.0.1:%d/pair?code=%s" % (self.port, self.pair_code)

    def exchange_pair(self, code: str) -> Optional[str]:
        with self._pair_lock:
            if self._closing.is_set() or not code.isascii() or not secrets.compare_digest(code, self.pair_code):
                return None
            token = secrets.token_urlsafe(32)
            with self.k.store.tx() as tx:
                tx.x("INSERT INTO sessions(hash, created_at, last_seen) VALUES(?,?,?)",
                     (_hash(token), tx.now(), tx.now()))
                tx.x("DELETE FROM sessions WHERE last_seen < ?", (tx.now() - SESSION_DAYS * 86400,))
            self.pair_code = secrets.token_urlsafe(18)
            self._write_info()
            return token

    def valid_session(self, token: str) -> bool:
        if not token:
            return False
        return self.k.store.one("SELECT 1 FROM sessions WHERE hash=?", (_hash(token),)) is not None

    def start_background(self) -> None:
        thread = threading.Thread(target=self.httpd.serve_forever, name="aag-http", daemon=True)
        thread.start()
        self._thread = thread
        with self._pair_lock:
            self._write_info()

    def shutdown(self) -> None:
        self._closing.set()
        if self._thread is not None:
            self.httpd.shutdown()
            self._thread.join()
        self.httpd.server_close()
        with self._pair_lock:
            (self.k.home / "server.json").unlink(missing_ok=True)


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
            token = server.exchange_pair(code)
            if token is None:
                self._send(403, "配对链接无效或已经用过。回到终端运行 bin/aag open 取一个新的。".encode("utf-8"),
                           "text/plain; charset=utf-8")
                return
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
                while not server._closing.is_set():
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
        env = clean_env({"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_TERMINAL_PROMPT": "0"})
        ident = ["-c", "user.name=演示", "-c", "user.email=demo@localhost", "-c", "commit.gpgsign=false"]
        for args in (["init", "-q", "-b", "main", "."], ["add", "-A"], ["commit", "-q", "-m", "初始提交"]):
            subprocess.run(["/usr/bin/git"] + ident + args, cwd=str(repo), env=env, check=False,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    kernel.add_project(str(repo), "演示项目")


def _service_home(home: Optional[str], demo: bool) -> Path:
    if home:
        return Path(home).expanduser()
    if demo and not os.environ.get("AAG_HOME"):
        return Path.home() / ".aagent-demo"
    return default_home()


def _running_url(base: Path, require_demo: bool = False) -> Optional[str]:
    """交给窗口前，确认记录中的进程同时打开了这个目录的锁和指定监听端口。

    系统 lsof 也能识别旧版命令行服务。核实期间不向这个端口发送配对码或浏览器 cookie。
    """
    try:
        info = json.loads((base / "server.json").read_text(encoding="utf-8"))
        pid, port, code = info["pid"], info["port"], info["pair"]
        if (type(pid) is not int or pid <= 0 or type(port) is not int or not 0 < port < 65536
                or not isinstance(code, str) or not code):
            return None
        cmd = ["/usr/sbin/lsof", "-nP", "-a", "-p", str(pid), "-t"]
        for selector in ([str((base / "server.lock").resolve())],
                         ["-iTCP@127.0.0.1:%d" % port, "-sTCP:LISTEN"]):
            result = subprocess.run(cmd + selector, env=clean_env(), cwd="/", timeout=2,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if result.returncode != 0:
                return None
        if require_demo and info.get("demo") is not True:
            raise ServiceError("这个数据目录中已有服务，无法确认它使用模拟执行端。请先退出该服务，再打开演示模式。")
        return "http://127.0.0.1:%d/pair?%s" % (port, urlencode({"code": code}))
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
        return None


class ServiceError(RuntimeError):
    pass


@contextmanager
def _local_service(base: Path, demo: bool, port: int, desktop: bool) -> Iterator[str]:
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    with ExitStack() as cleanup:
        lock = cleanup.enter_context((base / "server.lock").open("ab"))
        deadline = time.monotonic() + STARTUP_WAIT_S
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if not desktop:
                    raise ServiceError("已经有一个 A-Agent 在用这个数据目录（%s）。运行 bin/aag open 打开它。" % base)
            url = _running_url(base, require_demo=demo)
            if url:
                yield url
                return
            if time.monotonic() >= deadline:
                raise ServiceError("数据目录 %s 正由另一个进程使用，暂时无法连接。请稍后重新打开 A-Agent。" % base)
            time.sleep(0.1)

        # 只有锁的所有者能打开账本、执行恢复、清理运行信息。
        (base / "server.json").unlink(missing_ok=True)
        overrides = {"demo": True, "vendors": {"mock": {"delay": 0.7}}} if demo else None
        kernel = Kernel(home=base, overrides=overrides)
        cleanup.callback(kernel.stop)
        wanted_port = port or int(kernel.cfg.get("port") or 4517)
        try:
            server = Server(kernel, wanted_port)
        except OSError as exc:
            if exc.errno != errno.EADDRINUSE:
                raise
            if not desktop:
                raise ServiceError("端口被占用，换一个：bin/aag serve --port <端口>（%s）" % exc) from exc
            server = Server(kernel, 0)
        cleanup.callback(server.shutdown)
        if demo:
            _seed_demo(kernel)
        kernel.start()
        server.start_background()
        yield server.pair_url()


@contextmanager
def desktop_service(home: Optional[str] = None, demo: bool = False) -> Iterator[str]:
    """在本窗口的生命周期内运行本地服务；已有服务由原进程继续管理。"""
    with _local_service(_service_home(home, demo), demo, 0, desktop=True) as url:
        yield url


def serve(port: int = 0, demo: bool = False, open_browser: bool = True, home: Optional[str] = None) -> int:
    stopped = threading.Event()

    def _quit(signum: int, frame: Any) -> None:
        stopped.set()

    # 注册好退出处理再发布运行信息。后台启动时 SIGINT 可能被继承为忽略。
    with ExitStack() as signals:
        for sig in (signal.SIGINT, signal.SIGTERM):
            old_handler = signal.signal(sig, _quit)
            signals.callback(signal.signal, sig, old_handler)
        try:
            with _local_service(_service_home(home, demo), demo, port, desktop=False) as url:
                sys.stdout.write("A-Agent 已启动%s\n  %s\n这个链接带一次性配对码，只在本机有效。按 Ctrl+C 退出。\n"
                                 % ("（演示模式：所有职位都由模拟执行端扮演）" if demo else "", url))
                sys.stdout.flush()
                if open_browser:
                    subprocess.Popen(["/usr/bin/open", url], env=clean_env(),
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                stopped.wait()
        except (ServiceError, OSError) as exc:
            sys.stderr.write("%s\n" % exc)
            return 1
    return 0


def open_running(home: Optional[str] = None, demo: bool = False, show_only: bool = False) -> int:
    base = _service_home(home, demo)
    url = _running_url(base)
    if not url:
        sys.stderr.write("没有找到正在运行的 A-Agent（%s）。先运行 bin/aag serve。\n" % base)
        return 1
    sys.stdout.write(url + "\n")
    if not show_only:
        subprocess.Popen(["/usr/bin/open", url], env=clean_env(),
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return 0
