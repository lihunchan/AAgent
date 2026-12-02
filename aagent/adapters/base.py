"""适配器的公共类型。

一个适配器负责三件事：告诉内核怎么启动（build）、把一行原始输出翻译成归一化事件（parse）、
在进程结束后给出结果（finish）。parse 必须是纯函数式的：同样的输入行序列得到同样的状态，
这样服务重启后可以从头重放输出文件来恢复解析状态。
"""
import os
import re
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

# 适配器的失败种类，界面和护栏都按它分支。
FAILURES = ("rate_limit", "auth", "refusal", "empty", "timeout", "crashed", "interrupted", "unavailable")

FAILURE_LABEL = {
    "rate_limit": "被限流",
    "auth": "登录失效",
    "refusal": "模型拒答",
    "empty": "没有交回内容",
    "timeout": "超时",
    "crashed": "进程异常退出",
    "interrupted": "被中断",
    "unavailable": "不可用",
}

ENV_WHITELIST = ("HOME", "USER", "LOGNAME", "SHELL", "LANG", "TMPDIR", "TERM")


class AuthenticationError(RuntimeError):
    """本机执行端的登录方式不符合本次运行要求。"""


def clean_env(extra: Optional[Dict[str, str]] = None, path_prefix: Optional[List[str]] = None) -> Dict[str, str]:
    """按白名单重建子进程环境。

    不能直接继承：从 Claude 会话里启动时，环境里有几十个 CLAUDE_CODE_* 变量，
    其中 CLAUDE_CODE_SIMPLE 会让子进程进入精简模式并拒绝订阅登录；
    漏进一个 ANTHROPIC_API_KEY 则会悄悄改成按量计费。
    """
    env: Dict[str, str] = {}
    for key in ENV_WHITELIST:
        if key in os.environ:
            env[key] = os.environ[key]
    for key, value in os.environ.items():
        if key.startswith("LC_"):
            env[key] = value
    home = env.get("HOME") or str(Path.home())
    base_path = [str(Path(home) / ".local" / "bin"), "/usr/local/bin", "/opt/homebrew/bin",
                 "/usr/bin", "/bin", "/usr/sbin", "/sbin"]
    env["PATH"] = ":".join((path_prefix or []) + base_path)
    env.setdefault("LANG", "en_US.UTF-8")
    env.setdefault("TERM", "dumb")
    if extra:
        env.update({k: str(v) for k, v in extra.items()})
    return env


class RunSpec:
    """一次运行需要的全部信息。存进账本，崩溃后可以据此重新启动。"""

    FIELDS = ("run_id", "kind", "mode", "vendor", "model", "effort", "access", "cwd", "prompt",
              "system", "schema", "session", "resume", "add_dirs", "allow_commands", "timeout_s",
              "env", "task_id", "dispatch_id", "role_id", "role_name", "max_turns", "files_inline")

    def __init__(self, **kw: Any):
        self.run_id: str = kw.get("run_id", "")
        self.kind: str = kw.get("kind", "dispatch")          # host | dispatch
        self.mode: str = kw.get("mode", "")                  # host | build | propose | consult | review | verify
        self.vendor: str = kw.get("vendor", "")
        self.model: str = kw.get("model", "")
        self.effort: str = kw.get("effort", "")
        self.access: str = kw.get("access", "readonly")      # readonly | write
        self.cwd: str = kw.get("cwd", "")
        self.prompt: str = kw.get("prompt", "")
        self.system: str = kw.get("system", "")
        self.schema: str = kw.get("schema", "")              # schema 名，空表示自由文本
        self.session: str = kw.get("session", "")
        self.resume: bool = bool(kw.get("resume", False))
        self.add_dirs: List[str] = list(kw.get("add_dirs") or [])
        self.allow_commands: List[str] = list(kw.get("allow_commands") or [])
        self.timeout_s: int = int(kw.get("timeout_s") or 600)
        self.env: Dict[str, str] = dict(kw.get("env") or {})
        self.task_id: str = kw.get("task_id", "")
        self.dispatch_id: str = kw.get("dispatch_id", "")
        self.role_id: str = kw.get("role_id", "")
        self.role_name: str = kw.get("role_name", "")
        self.max_turns: int = int(kw.get("max_turns") or 0)
        self.files_inline: bool = bool(kw.get("files_inline", False))

    def to_dict(self) -> Dict[str, Any]:
        return {name: getattr(self, name) for name in self.FIELDS}

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "RunSpec":
        return cls(**{k: v for k, v in data.items() if k in cls.FIELDS})


class Launch:
    def __init__(self, argv: List[str], cwd: str, env: Dict[str, str], stdin_text: str = "",
                 files: Optional[Dict[str, str]] = None, cli_version: str = ""):
        self.argv = argv
        self.cwd = cwd
        self.env = env
        self.stdin_text = stdin_text
        self.files = files or {}
        self.cli_version = cli_version


class RunResult:
    def __init__(self, ok: bool = False, failure: str = "", text: str = "",
                 structured: Optional[Any] = None, session: str = "",
                 usage: Optional[Dict[str, Any]] = None, denials: Optional[List[Dict[str, Any]]] = None,
                 reset_at: float = 0.0, context: Optional[Dict[str, int]] = None, error: str = "",
                 cumulative_cost: Optional[float] = None):
        self.ok = ok
        self.failure = failure
        self.text = text
        self.structured = structured
        self.session = session
        self.usage = usage or {"input": 0, "cached": 0, "output": 0, "cost_usd": 0.0}
        self.denials = denials or []
        self.reset_at = reset_at
        self.context = context or {}
        self.error = error
        self.cumulative_cost = cumulative_cost

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok, "failure": self.failure, "text": self.text,
            "structured": self.structured, "session": self.session, "usage": self.usage,
            "denials": self.denials, "reset_at": self.reset_at, "context": self.context,
            "error": self.error, "cumulative_cost": self.cumulative_cost,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "RunResult":
        return cls(**{k: data.get(k) for k in (
            "ok", "failure", "text", "structured", "session", "usage", "denials", "reset_at",
            "context", "error", "cumulative_cost") if k in data})


class ParseState:
    """解析过程中的累积状态。只依赖已读入的行。"""

    def __init__(self) -> None:
        self.session = ""
        self.texts: List[str] = []
        self.final_text = ""
        self.structured: Optional[Any] = None
        self.usage: Dict[str, Any] = {"input": 0, "cached": 0, "output": 0, "cost_usd": 0.0}
        self.terminal = False
        self.ok = False
        self.failure = ""
        self.error = ""
        self.denials: List[Dict[str, Any]] = []
        self.reset_at = 0.0
        self.context: Dict[str, int] = {}
        self.cumulative_cost: Optional[float] = None
        self.extra: Dict[str, Any] = {}


def ev(kind: str, **payload: Any) -> Dict[str, Any]:
    """归一化事件。kind 只有 start、text、tool、notice、end 五种。"""
    out = {"kind": kind}
    out.update(payload)
    return out


class Adapter:
    vendor = ""
    label = ""
    in_process = False       # True 表示在服务进程里直接调用（Gemini），不经过包装进程
    efforts: Tuple[str, ...] = ()   # 职位卡里这一家能写的思考档位（模型清单里没写时用这个）
    inline_files = False     # True 表示接收方没有本地工具，文件内容要放进包裹
    resumable = True         # 能否用会话 ID 续接

    def models(self, local: bool = True) -> List[Dict[str, Any]]:
        """编辑职位时能选的模型，按推荐顺序：[{"id": 模型名, "efforts": [这个模型认的思考档位]}]。
        local=False 时不读本机文件（演示模式）。"""
        return []

    def __init__(self, cfg: Dict[str, Any], home: Any):
        self.cfg = cfg
        self.home = Path(home)

    def vendor_cfg(self) -> Dict[str, Any]:
        return (self.cfg.get("vendors") or {}).get(self.vendor) or {}

    def status(self) -> Dict[str, Any]:
        """本地检查，不联网。state 取：ok、missing、unconfigured、disabled。"""
        return {"state": "ok", "version": "", "detail": ""}

    def build(self, spec: RunSpec, run_dir: Path) -> Launch:
        raise NotImplementedError

    def new_state(self, spec: RunSpec) -> ParseState:
        st = ParseState()
        st.extra["want_structured"] = bool(spec.schema)
        st.extra["resume"] = bool(spec.resume)
        return st

    def parse(self, line: str, st: ParseState) -> List[Dict[str, Any]]:
        raise NotImplementedError

    def finish(self, st: ParseState, run_dir: Path, exit_code: Optional[int], stderr_tail: str) -> RunResult:
        raise NotImplementedError

    def call(self, spec: RunSpec, emit: Callable[[Dict[str, Any]], None],
             cancelled: Callable[[], bool]) -> RunResult:
        """in_process 适配器实现这个方法。"""
        raise NotImplementedError


def executable(path: str) -> bool:
    return bool(path) and os.path.isfile(path) and os.access(path, os.X_OK)


def version_key(text: str) -> Tuple[int, ...]:
    """"2.1.332" → (2, 1, 332)。读不懂的排在最后。"""
    parts = re.findall(r"\d+", text or "")
    return tuple(int(p) for p in parts[:4]) if parts else (-1,)


class CliAdapter(Adapter):
    """走本机官方 CLI 的执行端（Claude Code、Codex）的公共部分：找程序、核对参数、读登录状态。

    设置里的程序位置（vendors.<名>.bin）留空，或者写成 CLI 自己的名字，就是自动查找：
    按 locations() 的顺序找，取第一个参数齐全的。写绝对路径就只用那一个。
    """

    command = ""             # CLI 的名字：claude、codex
    login_hint = ""          # 没装时给人的提示

    def __init__(self, cfg: Dict[str, Any], home: Any):
        super().__init__(cfg, home)
        self._probes: Dict[str, Tuple[Tuple[int, int, int, int], Dict[str, Any]]] = {}
        self._probe_lock = threading.Lock()
        # 自动查找看的地方。测试会换成临时目录，免得找到这台机器上真装着的程序。
        self.search_path = clean_env()["PATH"]
        self.search_home = Path.home()
        self.app_dirs = ["/Applications", str(Path.home() / "Applications")]

    # ------------------------------------------------------------ 找程序
    def bin_setting(self) -> str:
        return str(self.vendor_cfg().get("bin") or "").strip()

    def auto_bin(self) -> bool:
        value = self.bin_setting()
        return not value or value == self.command

    def locations(self) -> List[Tuple[str, str]]:
        """自动查找时依次看的位置：（路径，来源）。"""
        return [(os.path.join(directory, self.command), "命令行版")
                for directory in self.search_path.split(os.pathsep) if os.path.isabs(directory)]

    def candidates(self) -> List[Tuple[str, str]]:
        out = []
        seen = set()
        for path, source in self.locations():
            if not executable(path):
                continue
            real = os.path.realpath(path)
            if real in seen:
                continue
            seen.add(real)
            out.append((path, source))
        return out

    def installs(self) -> List[Dict[str, Any]]:
        """这台机器上找到的安装，按优先顺序。"""
        out = []
        for path, source in self.candidates():
            info = self.probe_path(path)
            out.append({"path": path, "source": source, "version": info["version"],
                        "ok": not info["error"] and not info["missing_flags"]})
        return out

    def binary(self) -> Optional[str]:
        return self.probe()["path"] or None

    def where(self, path: str) -> Dict[str, Any]:
        """正在用的程序从哪来，给设置页显示。"""
        if not path:
            return {"path": "", "source": "", "auto": self.auto_bin()}
        if not self.auto_bin():
            return {"path": path, "source": "指定位置", "auto": False}
        for candidate, source in self.candidates():
            if candidate == path:
                return {"path": path, "source": source, "auto": True}
        return {"path": path, "source": "", "auto": True}

    def not_found(self) -> str:
        if self.auto_bin():
            return "没有找到 %s。%s" % (self.label, self.login_hint)
        return "设置里指定的程序不存在或不能运行：%s" % self.bin_setting()

    def probe(self) -> Dict[str, Any]:
        if self.auto_bin():
            candidates = self.candidates()
        else:
            name = os.path.expanduser(self.bin_setting())
            path = shutil.which(name, path=self.search_path) if "/" not in name else name
            candidates = [(path, "指定位置")] if path and os.path.isabs(path) and executable(path) else []
        first = None
        for path, _ in candidates:
            info = self.probe_path(path)
            if not info["error"] and not info["missing_flags"]:
                return info
            if first is None:
                first = info
        return first or {"path": "", "version": "", "missing_flags": [], "error": self.not_found()}

    def clear_probes(self) -> None:
        with self._probe_lock:
            self._probes.clear()

    def probe_path(self, path: str) -> Dict[str, Any]:
        """缓存同一文件的能力，临时启动失败留给下一次检测重试。"""
        info: Dict[str, Any] = {"path": path, "version": "", "missing_flags": [], "error": ""}
        with self._probe_lock:
            try:
                stat = os.stat(path)
                key = (stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_size)
                cached = self._probes.get(path)
                if cached is not None and cached[0] == key:
                    return cached[1]
                self.inspect(path, info)
            except (OSError, subprocess.SubprocessError) as exc:
                info["error"] = "运行不了 %s：%s" % (path, exc)
            else:
                self._probes[path] = (key, info)
        return info

    def inspect(self, path: str, info: Dict[str, Any]) -> None:
        """子类填 info 里的 version、missing_flags。"""
        raise NotImplementedError

    def run_cli(self, path: str, args: List[str], timeout: int = 20) -> subprocess.CompletedProcess:
        return subprocess.run([path] + list(args), env=clean_env(), stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout, cwd="/")

    # ------------------------------------------------------------ 登录
    def login_argv(self, path: str) -> List[str]:
        """在终端里交给人完成的登录命令。A-Agent 自己不碰凭据。"""
        raise NotImplementedError


def result_from_state(st: ParseState, exit_code: Optional[int], stderr_tail: str,
                      want_structured: bool) -> RunResult:
    """多数 CLI 适配器共用的收尾逻辑。"""
    text = st.final_text or "\n".join(t for t in st.texts if t).strip()
    failure = st.failure
    ok = st.ok and not failure
    error = st.error
    if not st.terminal:
        ok = False
        if not failure:
            failure = "crashed"
        if not error:
            error = (stderr_tail or "").strip()[-600:] or "进程在给出结果之前退出（退出码 %s）" % exit_code
    elif ok and want_structured and st.structured is None:
        ok, failure = False, "empty"
        error = error or "没有交回结构化结果"
    elif ok and not want_structured and not text.strip():
        ok, failure = False, "empty"
        error = error or "没有交回内容"
    return RunResult(ok=ok, failure=failure, text=text, structured=st.structured, session=st.session,
                     usage=st.usage, denials=st.denials, reset_at=st.reset_at, context=st.context,
                     error=error, cumulative_cost=st.cumulative_cost)
