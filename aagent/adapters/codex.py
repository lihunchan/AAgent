"""Codex 适配器：用本机已登录的 ChatGPT 订阅，无头调用 `codex exec`。

调用参数只写在这个文件里。几条不能松的约定：

- --ignore-user-config：不加载用户配置。用户配置里的插件、MCP、全局规则会带来很大的固定开销，
  全局规则还可能鼓励再派子代理。登录态不受影响。
- --ignore-rules：不加载用户和项目的 execpolicy 规则文件。项目里的规则是仓库内容。
- -c agents.enabled=false：关掉再派子代理，守住"派活深度 1"。
- 只读用 -s read-only，可写用 -s workspace-write -C <工作树>：系统级沙箱，默认断网。
- -s、-C 是 exec 自己的参数，续接时必须写在 resume 之前。
- 不加 --ephemeral：会话要留着，返工时续接。
"""
import json
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .. import schemas
from .base import (AuthenticationError, CliAdapter, Launch, ParseState, RunResult, RunSpec, clean_env, ev,
                   result_from_state)

REQUIRED_EXEC_FLAGS = ("--json", "--ignore-user-config", "--ignore-rules", "--skip-git-repo-check",
                       "--output-schema", "--output-last-message", "--sandbox", "--cd", "--model", "--config",
                       "--color")
REQUIRED_RESUME_FLAGS = ("--json", "--ignore-user-config", "--ignore-rules", "--skip-git-repo-check",
                         "--output-schema", "--output-last-message", "--model", "--config")
REQUIRED_LOGIN_COMMAND = ("login", "status")
REQUIRED_LOGIN = ("login",)      # 在终端里交给人完成的登录

AUTH_HINTS = ("401", "unauthorized", "not logged in", "codex login", "authentication", "token expired",
              "refresh token")
LIMIT_HINTS = ("usage limit", "rate limit", "rate_limit", "429", "too many requests", "quota")
UNIT_SECONDS = {"second": 1, "minute": 60, "hour": 3600, "day": 86400}


def classify_text(text: str) -> str:
    low = (text or "").lower()
    if any(hint in low for hint in LIMIT_HINTS):
        return "rate_limit"
    if any(hint in low for hint in AUTH_HINTS):
        return "auth"
    return ""


def retry_seconds(text: str) -> float:
    """从"try again in 2 hours 5 minutes"这样的提示里取等待时间。取不到返回 0。"""
    match = re.search(r"(?:try again|retry|resets?)\s+in\s+((?:\d+\s*(?:second|minute|hour|day)s?[\s,and]*)+)",
                      text or "", re.I)
    if not match:
        return 0.0
    total = 0.0
    for amount, unit in re.findall(r"(\d+)\s*(second|minute|hour|day)", match.group(1), re.I):
        total += int(amount) * UNIT_SECONDS[unit.lower()]
    return total


def _missing(help_text: str, flags: Tuple[str, ...]) -> List[str]:
    return [flag for flag in flags if not re.search(r"(?<![\w-])%s(?![\w-])" % re.escape(flag), help_text)]


class CodexAdapter(CliAdapter):
    vendor = "codex"
    label = "Codex"
    efforts = ("low", "medium", "high", "xhigh")     # 读不到模型清单时的保守取值
    MODELS_CACHE_MAX = 8 * 1024 * 1024
    command = "codex"
    login_hint = "装好 ChatGPT 桌面端或 Codex 命令行版，再点“重新检测”"

    def models(self, local: bool = True) -> List[Dict[str, Any]]:
        """Codex 自己缓存的模型清单（~/.codex/models_cache.json，Codex 运行时会自己更新）。
        只取它在选择器里列出的，每个模型带它支持的思考档位。只读这几个字段，不碰账号信息。"""
        if not local:
            return []
        path = self.search_home / ".codex" / "models_cache.json"
        try:
            stat = path.stat()
            if stat.st_size > self.MODELS_CACHE_MAX:
                return []
            key = (stat.st_mtime_ns, stat.st_size)
            cached = getattr(self, "_models_cache", None)
            if cached and cached[0] == key:
                return [dict(m) for m in cached[1]]
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        out = []
        for item in (data.get("models") if isinstance(data, dict) else None) or []:
            if not isinstance(item, dict) or item.get("visibility") != "list":
                continue
            slug = str(item.get("slug") or "").strip()
            if not re.match(r"^[A-Za-z0-9][\w.:/@\[\]-]{0,80}$", slug):
                continue
            levels = []
            for level in item.get("supported_reasoning_levels") or []:
                name = level.get("effort") if isinstance(level, dict) else level
                if isinstance(name, str) and re.match(r"^[a-z]{1,20}$", name) and name not in levels:
                    levels.append(name)
            out.append({"id": slug, "efforts": levels or list(self.efforts)})
        self._models_cache = (key, out)
        return [dict(m) for m in out]

    # ------------------------------------------------------------ 本地检查
    def locations(self) -> List[Tuple[str, str]]:
        out = super().locations()
        for apps in self.app_dirs:
            out.append((os.path.join(apps, "ChatGPT.app", "Contents", "Resources", "codex-cli", "bin", "codex"),
                        "ChatGPT 桌面端自带"))
        return out

    def inspect(self, path: str, info: Dict[str, Any]) -> None:
        def run(args: List[str]) -> str:
            result = self.run_cli(path, args)
            result.check_returncode()
            return result.stdout.decode("utf-8", "replace")

        version = run(["--version"]).strip()
        version_lines = [line for line in version.splitlines() if line.lower().startswith("codex")]
        info["version"] = version_lines[-1][:60] if version_lines else version[:60]
        missing = _missing(run(["exec", "--help"]), REQUIRED_EXEC_FLAGS)
        missing += ["resume " + flag for flag in _missing(run(["exec", "resume", "--help"]), REQUIRED_RESUME_FLAGS)]
        info["missing_flags"] = missing

    def login_problem(self, path: str) -> str:
        # 登录可在相邻两次派活之间改变，不能随 --help 的结果一起缓存。
        try:
            result = self.run_cli(path, list(REQUIRED_LOGIN_COMMAND))
        except (OSError, subprocess.TimeoutExpired):
            return "无法确认 Codex 的登录方式。点“登录”，用 ChatGPT 订阅账号登录"
        lines = [line.strip().lower() for line in result.stdout.decode("utf-8", "replace").splitlines()]
        if result.returncode == 0 and "logged in using chatgpt" in lines:
            return ""
        if any("api key" in line for line in lines):
            return "现在用的是 API key。A-Agent 只用 ChatGPT 订阅登录：点“登录”换成订阅账号"
        return "没有确认 ChatGPT 订阅登录。点“登录”，在打开的终端窗口里登录"

    def status(self) -> Dict[str, Any]:
        info = self.probe()
        out: Dict[str, Any] = {"version": info["version"], "account": ""}
        out.update(self.where(info["path"]))
        if info["error"]:
            out.update(state="missing", detail=info["error"])
            return out
        if info["missing_flags"]:
            out.update(state="missing", detail="这个版本缺少适配器依赖的参数：%s。升级后再检测，或运行 bin/aag doctor 看详情"
                       % "、".join(info["missing_flags"]))
            return out
        problem = self.login_problem(info["path"])
        out["authenticated"] = not problem
        if problem:
            out.update(state="unauthed", detail=problem, account="未登录")
        else:
            out.update(state="ok", detail="已用 ChatGPT 订阅登录", account="ChatGPT 订阅")
        return out

    def login_argv(self, path: str) -> List[str]:
        return [path] + list(REQUIRED_LOGIN)

    # ------------------------------------------------------------ 启动
    def build(self, spec: RunSpec, run_dir: Path) -> Launch:
        info = self.probe()
        if info["error"] or not info["path"]:
            raise RuntimeError(info["error"] or "找不到 codex 可执行文件")
        if info["missing_flags"]:
            raise RuntimeError("codex %s 缺少参数 %s" % (info["version"], "、".join(info["missing_flags"])))
        problem = self.login_problem(info["path"])
        if problem:
            raise AuthenticationError(problem)
        sandbox = "workspace-write" if spec.access == "write" else "read-only"
        last = str(run_dir / "last.json")
        files: Dict[str, str] = {}
        # exec 自己的参数：沙箱和工作目录。续接时这些必须在 resume 之前。
        argv = [info["path"], "exec", "--color", "never", "-s", sandbox, "-C", spec.cwd]
        resume = bool(spec.resume and spec.session)
        if resume:
            argv.append("resume")
        argv += ["--json", "--ignore-user-config", "--ignore-rules", "--skip-git-repo-check",
                 "-c", "agents.enabled=false"]
        if spec.model:
            argv += ["-m", spec.model]
        if spec.effort:
            argv += ["-c", 'model_reasoning_effort="%s"' % re.sub(r"[^a-z]", "", spec.effort.lower())]
        if spec.schema:
            files["schema.json"] = json.dumps(schemas.for_vendor(spec.schema, self.vendor), ensure_ascii=False)
            argv += ["--output-schema", str(run_dir / "schema.json")]
        argv += ["-o", last]
        if resume:
            argv.append(spec.session)
            stdin = spec.prompt
        else:
            # Codex 没有单独的系统提示词入口：规则放在提示词最前面
            stdin = (spec.system.strip() + "\n\n" + spec.prompt) if spec.system.strip() else spec.prompt
        argv.append("-")                          # 提示词从标准输入读
        env = clean_env(spec.env)
        return Launch(argv, spec.cwd, env, stdin_text=stdin, files=files, cli_version=info["version"])

    # ------------------------------------------------------------ 解析
    def parse(self, line: str, st: ParseState) -> List[Dict[str, Any]]:
        try:
            obj = json.loads(line)
        except ValueError:
            obj = None
        if not isinstance(obj, dict):
            raw = st.extra.setdefault("raw", [])
            raw.append(line[:400])
            del raw[:-8]
            return []
        kind = str(obj.get("type") or "")

        if kind == "thread.started":
            st.session = str(obj.get("thread_id") or st.session)
            return [ev("start")]

        if kind.startswith("item."):
            item = obj.get("item") if isinstance(obj.get("item"), dict) else {}
            item_type = str(item.get("type") or "")
            item_id = str(item.get("id") or "")
            seen = st.extra.setdefault("seen", [])
            done = kind == "item.completed"
            if item_type == "agent_message" and done:
                text = str(item.get("text") or "")
                if text.strip():
                    st.texts.append(text)
                    st.extra["last_message"] = text
                    return [ev("text", text=text)]
                return []
            if item_type == "command_execution":
                if item_id and item_id in seen:
                    return []
                if item_id:
                    seen.append(item_id)
                    del seen[:-200]
                return [ev("tool", name="shell", detail=str(item.get("command") or "").replace("\n", " ")[:200])]
            if item_type == "file_change" and done:
                paths = [str(c.get("path") or "") for c in (item.get("changes") or []) if isinstance(c, dict)]
                return [ev("tool", name="edit", detail="、".join(p for p in paths if p)[:200])]
            if item_type in ("mcp_tool_call", "web_search") and done:
                return [ev("tool", name=item_type, detail=str(item.get("tool") or item.get("query") or "")[:200])]
            if item_type == "error" and done:
                message = str(item.get("message") or "")
                st.extra["last_error"] = message
                return [ev("notice", text=message[:300])]
            return []

        if kind == "turn.completed":
            usage = obj.get("usage") if isinstance(obj.get("usage"), dict) else {}
            st.usage = {"input": int(usage.get("input_tokens") or 0),
                        "cached": int(usage.get("cached_input_tokens") or 0),
                        "output": int(usage.get("output_tokens") or 0), "cost_usd": 0.0}
            st.terminal, st.ok = True, True
            return [ev("end")]

        if kind == "turn.failed":
            error = obj.get("error") if isinstance(obj.get("error"), dict) else {}
            message = str(error.get("message") or obj.get("message") or st.extra.get("last_error") or "")
            st.terminal, st.ok = True, False
            st.error = message[:600] or "这一回合失败了"
            st.failure = classify_text(message) or "crashed"
            return [ev("end")]

        if kind == "error":
            # 重连之类的提示也走这个事件，不能当成终态：记下来，进程退出时再定性
            message = str(obj.get("message") or "")
            st.extra["last_error"] = message
            return [ev("notice", text=message[:300])]
        return []

    def finish(self, st: ParseState, run_dir: Path, exit_code: Optional[int], stderr_tail: str) -> RunResult:
        want = bool(st.extra.get("want_structured"))
        last = ""
        try:
            last = (run_dir / "last.json").read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            last = ""
        final = last.strip() or str(st.extra.get("last_message") or "")
        st.final_text = final
        if want and st.ok:
            st.structured = schemas.parse_json_text(final)
        result = result_from_state(st, exit_code, stderr_tail, want)
        if not result.ok:
            clues = "\n".join([result.error, str(st.extra.get("last_error") or ""),
                               "\n".join(st.extra.get("raw") or []), stderr_tail or ""])
            if not st.terminal:
                hint = classify_text(clues)
                if hint:
                    result.failure = hint
                if st.extra.get("last_error"):
                    result.error = str(st.extra["last_error"])[:600]
            if result.failure == "rate_limit":
                wait = retry_seconds(clues)
                if wait:
                    result.reset_at = time.time() + wait
        return result
