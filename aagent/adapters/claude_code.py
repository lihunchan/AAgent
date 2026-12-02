"""Claude Code 适配器：用本机已登录的订阅，无头调用 `claude -p`。

调用参数只写在这个文件里。几条不能松的约定：

- 净室启动（--safe-mode）：不加载用户和项目里的 hooks、插件、MCP、技能、CLAUDE.md。
  项目规范由内核放进提示词，三家看到的是同一份。
- 受限模式（--restricted）：不读用户、项目、本地的设置文件。项目里的
  .claude/settings.json 是仓库内容，不能让它给自己加允许规则。文件工具只能碰工作目录。
- 没人能回答权限弹窗（--permission-prompts none）：凡是要问的一律拒绝，
  被拒的动作从结果里取出来，进待拍板收件箱。
- 工具按回合给最小集合：只读回合没有 Edit、Write；只读职位连 Bash 都没有。
- 子进程环境按白名单重建，不继承宿主的 CLAUDE_CODE_*、ANTHROPIC_*。
"""
import glob
import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .. import schemas
from ..config import REPO_ROOT
from .base import (CliAdapter, Launch, ParseState, RunResult, RunSpec, clean_env, ev, executable,
                   result_from_state, version_key)

# 适配器依赖的参数。缺任何一个，上面的约定就不成立：status() 会把执行端标成不可用。
REQUIRED_FLAGS = (
    "--print", "--safe-mode", "--restricted", "--output-format", "--verbose", "--session-id", "--resume",
    "--model", "--effort", "--permission-mode", "--permission-prompts", "--tools", "--allowedTools",
    "--append-system-prompt", "--add-dir", "--settings", "--json-schema",
)
# 读登录状态、在终端里登录用的子命令。
REQUIRED_AUTH_STATUS = ("auth", "status", "--json")
REQUIRED_AUTH_LOGIN = ("auth", "login")

READ_TOOLS = ["Read", "Grep", "Glob"]
WRITE_TOOLS = ["Read", "Grep", "Glob", "Edit", "Write"]
EFFORTS = ("low", "medium", "high", "xhigh", "max")
# --model 认的别名，总是指向这一档最新的模型（见 claude --help 里 --model 的说明）。也可以写完整型号。
# 默认职位都用 opus，放在第一个，新加的席位默认选它。
MODEL_ALIASES = ("opus", "sonnet", "fable", "haiku")

# 沙箱里的命令不许读的地方（文件工具本来就出不了工作目录）。
SECRET_PATHS = ["~/.ssh", "~/.aws", "~/.gnupg", "~/.netrc", "~/.kube", "~/.config/gcloud",
                "~/.docker/config.json", "~/Library/Keychains"]

# apiKeySource 是这些值时，说明这次调用走的是 API key（按量计费），不是订阅登录。
KEY_SOURCES = ("user", "project", "org", "temporary")

AUTH_HINTS = ("/login", "not logged in", "authentication_error", "invalid api key", "oauth token",
              "unauthorized", "401", "credential")
LIMIT_HINTS = ("usage limit", "rate limit", "rate_limit", "429", "limit reached", "too many requests", "overloaded")


def classify_text(text: str) -> str:
    low = (text or "").lower()
    if any(hint in low for hint in LIMIT_HINTS):
        return "rate_limit"
    if any(hint in low for hint in AUTH_HINTS):
        return "auth"
    return ""


def _tool_detail(name: str, data: Any) -> str:
    if not isinstance(data, dict):
        return ""
    if name == "Bash":
        return str(data.get("command") or "").replace("\n", " ")[:200]
    for key in ("file_path", "path", "pattern", "url", "query", "description"):
        if data.get(key):
            return str(data[key])[:200]
    return ""


def command_rules(prefixes: List[str]) -> List[str]:
    """允许清单里的命令前缀 → 权限规则。带括号或换行的前缀写不成规则，跳过。"""
    rules = []
    for prefix in prefixes:
        prefix = str(prefix).strip()
        if not prefix or any(ch in prefix for ch in "()\n\r"):
            continue
        for rule in ("Bash(%s)" % prefix, "Bash(%s *)" % prefix):
            if rule not in rules:
                rules.append(rule)
    return rules


class ClaudeCodeAdapter(CliAdapter):
    vendor = "claude"
    label = "Claude Code"
    efforts = EFFORTS

    def models(self, local: bool = True) -> List[Dict[str, Any]]:
        return [{"id": name, "efforts": list(EFFORTS)} for name in MODEL_ALIASES]
    command = "claude"
    login_hint = "装好 Claude 桌面端或 Claude Code 命令行版，再点“重新检测”"

    # ------------------------------------------------------------ 本地检查
    def locations(self) -> List[Tuple[str, str]]:
        out = super().locations()
        out.append((str(self.search_home / ".claude" / "local" / "claude"), "命令行版"))
        # Claude 桌面端自带一份，按版本放在应用数据目录里，升级后目录名会变，所以每次现找最新的。
        pattern = str(self.search_home / "Library" / "Application Support" / "Claude" / "claude-code"
                      / "*" / "*" / "claude.app" / "Contents" / "MacOS" / "claude")
        bundled = [p for p in glob.glob(pattern) if executable(p)]
        if bundled:
            def rank(p: str) -> Tuple[Tuple[int, ...], float]:
                try:
                    mtime = os.stat(p).st_mtime
                except OSError:
                    mtime = 0.0
                return version_key(Path(p).parents[4].name), mtime
            out.extend((path, "Claude 桌面端自带") for path in sorted(bundled, key=rank, reverse=True))
        return out

    def inspect(self, path: str, info: Dict[str, Any]) -> None:
        version = self.run_cli(path, ["--version"])
        version.check_returncode()
        info["version"] = version.stdout.decode("utf-8", "replace").strip().splitlines()[0][:60] \
            if version.stdout.strip() else ""
        help_result = self.run_cli(path, ["--help"])
        help_result.check_returncode()
        text = help_result.stdout.decode("utf-8", "replace")
        info["missing_flags"] = [flag for flag in REQUIRED_FLAGS
                                 if not re.search(r"(?<![\w-])%s(?![\w-])" % re.escape(flag), text)]

    def login_info(self, path: str) -> Dict[str, Any]:
        """本机的登录状态。只取登录方式和订阅类型，不读邮箱、组织这些身份信息。

        登录可在相邻两次派活之间改变，不随 --help 的结果一起缓存。
        """
        try:
            proc = self.run_cli(path, list(REQUIRED_AUTH_STATUS))
            data = json.loads(proc.stdout.decode("utf-8", "replace"))
            if proc.returncode != 0 and isinstance(data, dict) and data.get("loggedIn") is True:
                data = None
        except (OSError, subprocess.TimeoutExpired, ValueError):
            data = None
        if not isinstance(data, dict) or not isinstance(data.get("loggedIn"), bool):
            return {"known": False, "logged_in": False, "subscription": False, "plan": ""}
        method = str(data.get("authMethod") or "")
        plan = str(data.get("subscriptionType") or "")
        return {"known": True, "logged_in": bool(data.get("loggedIn")),
                "subscription": method == "claude.ai" or bool(plan), "plan": plan}

    def login_problem(self, login: Dict[str, Any]) -> str:
        if not login["known"]:
            return ""          # 读不到就不拦；真跑起来发现走的是 API key 会当场中止
        if not login["logged_in"]:
            return "还没有登录。点“登录”，在打开的终端窗口里用 Claude 订阅账号登录"
        if not login["subscription"] and self.vendor_cfg().get("require_subscription", True):
            return "现在用的是 API key（按量计费）。A-Agent 只用订阅登录：点“登录”换成 Claude 订阅账号"
        return ""

    @staticmethod
    def account(login: Dict[str, Any]) -> str:
        if not login["known"]:
            return ""
        if not login["logged_in"]:
            return "未登录"
        if login["subscription"]:
            return "Claude 订阅" + ("（%s）" % login["plan"] if login["plan"] else "")
        return "API key（按量计费）"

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
        login = self.login_info(info["path"])
        out["account"] = self.account(login)
        problem = self.login_problem(login)
        out["authenticated"] = login["known"] and login["logged_in"] and not problem
        if problem:
            out.update(state="unauthed", detail=problem)
        elif login["known"]:
            out.update(state="ok", detail="已用 %s 登录" % out["account"])
        else:
            out.update(state="ok", detail="读不到登录状态。真跑起来发现不是订阅登录会当场中止")
        return out

    def login_argv(self, path: str) -> List[str]:
        return [path] + list(REQUIRED_AUTH_LOGIN)

    # ------------------------------------------------------------ 启动
    def plan(self, spec: RunSpec) -> Dict[str, Any]:
        """这一回合给哪些工具、哪些命令、什么权限模式。"""
        writable = spec.access == "write"
        commands = command_rules(spec.allow_commands)
        if spec.kind == "host":
            # 总调度靠 Bash 调 aag。只读回合也要能往草稿目录写需求卡、方案卡、派活单，
            # 所以写文件的工具一直给，但权限模式是"没预先放行的一律拒绝"，而放行的只有草稿目录：
            # 工作树里的文件它写不了，项目命令也不放行。
            return {"tools": WRITE_TOOLS + ["Bash"],
                    "allowed": ["Bash(aag *)"] + (commands if writable else []),
                    "drafts": [] if writable else [d for d in spec.add_dirs if d],
                    "mode": "acceptEdits" if writable else "dontAsk", "bash": True, "writable": writable}
        if spec.mode == "build" and writable:
            return {"tools": WRITE_TOOLS + ["Bash"], "allowed": commands, "mode": "acceptEdits",
                    "bash": True, "writable": True}
        # 出方案、顾问、审查、核查：只看不动，连 Bash 都不给
        return {"tools": list(READ_TOOLS), "allowed": [], "mode": "dontAsk", "bash": False, "writable": False}

    def settings(self, spec: RunSpec, plan: Dict[str, Any]) -> Dict[str, Any]:
        settings: Dict[str, Any] = {"permissions": {"blockWritesOutsideWorkingDirectories": True}}
        if plan.get("drafts"):
            # 规则里的绝对路径要写成 //开头；Edit 规则管所有写文件的工具
            settings["permissions"]["allow"] = ["Edit(/%s/**)" % str(d).rstrip("/") for d in plan["drafts"]]
        if plan["bash"] and self.vendor_cfg().get("sandbox", True):
            deny_read = list(SECRET_PATHS) + [str(self.home / "secrets.json"), str(self.home / "aagent.db")]
            filesystem: Dict[str, Any] = {"denyRead": deny_read}
            if not plan["writable"] and spec.cwd:
                filesystem["denyWrite"] = [spec.cwd]      # 只读回合：命令也不许写工作树
            settings["sandbox"] = {
                "enabled": True,
                "failIfUnavailable": True,              # 沙箱起不来就别跑，不要悄悄裸奔
                "allowUnsandboxedCommands": False,      # 不许"沙箱里失败了就到外面重试"
                "filesystem": filesystem,
            }
        return settings

    def build(self, spec: RunSpec, run_dir: Path) -> Launch:
        info = self.probe()
        if info["error"] or not info["path"]:
            raise RuntimeError(info["error"] or "找不到 claude 可执行文件")
        if info["missing_flags"]:
            raise RuntimeError("claude %s 缺少参数 %s" % (info["version"], "、".join(info["missing_flags"])))
        plan = self.plan(spec)
        settings = self.settings(spec, plan)
        argv = [info["path"], "-p", "--safe-mode", "--restricted",
                "--output-format", "stream-json", "--verbose"]
        if spec.resume and spec.session:
            argv += ["--resume", spec.session]
        elif spec.session:
            argv += ["--session-id", spec.session]
        if spec.model:
            argv += ["--model", spec.model]
        if spec.effort in EFFORTS:
            argv += ["--effort", spec.effort]
        argv += ["--permission-mode", plan["mode"], "--permission-prompts", "none",
                 "--tools", ",".join(plan["tools"])]
        if plan["allowed"]:
            argv += ["--allowedTools"] + plan["allowed"]
        if spec.system:
            argv += ["--append-system-prompt", spec.system]
        dirs = [d for d in spec.add_dirs if d]
        if dirs:
            argv += ["--add-dir"] + dirs
        argv += ["--settings", json.dumps(settings, ensure_ascii=False)]
        files = {"settings.json": json.dumps(settings, ensure_ascii=False, indent=1)}
        if spec.schema:
            schema = json.dumps(schemas.for_vendor(spec.schema, self.vendor), ensure_ascii=False)
            argv += ["--json-schema", schema]
            files["schema.json"] = schema
        extra = {"CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1", "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"}
        extra.update(spec.env)
        env = clean_env(extra, path_prefix=[str(REPO_ROOT / "bin")])
        return Launch(argv, spec.cwd, env, stdin_text=spec.prompt, files=files, cli_version=info["version"])

    # ------------------------------------------------------------ 解析
    def new_state(self, spec: RunSpec) -> ParseState:
        st = super().new_state(spec)
        # 这一回合要不要沙箱。启动信息里会报告它开没开，对不上就中止。
        st.extra["want_sandbox"] = "sandbox" in self.settings(spec, self.plan(spec))
        return st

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
        kind = obj.get("type")

        if kind == "system":
            sub = obj.get("subtype")
            if sub == "init":
                st.session = obj.get("session_id") or st.session
                source = str(obj.get("apiKeySource") or "")
                st.extra["init"] = {
                    "version": obj.get("claude_code_version") or "", "model": obj.get("model") or "",
                    "permission_mode": obj.get("permissionMode") or "", "api_key_source": source,
                    "tools": list(obj.get("tools") or []),
                    "mcp_servers": len(obj.get("mcp_servers") or []), "plugins": len(obj.get("plugins") or []),
                    "skills": len(obj.get("skills") or []),
                }
                events = [ev("start")]
                if source in KEY_SOURCES and self.vendor_cfg().get("require_subscription", True):
                    # 走的是 API key：会悄悄变成按量计费。立刻叫停，不等它跑完。
                    st.extra["billing_abort"] = source
                    events.append(ev("abort", text="这次调用走的是 API key（%s）而不是订阅登录，已中止。" % source))
                elif st.extra.get("want_sandbox") and obj.get("sandbox_enabled") is not True:
                    # 无头模式下设置校验失败会被静默忽略。要了沙箱却没开，就不能让它带着 Bash 跑下去。
                    st.extra["sandbox_abort"] = True
                    events.append(ev("abort", text="要求给命令开沙箱，但 claude 报告沙箱没有开，已中止。"))
                return events
            if sub == "api_retry":
                status = obj.get("error_status")
                if status == 429 or obj.get("error") == "rate_limit":
                    st.extra["saw_limit"] = True
                return [ev("notice", text="接口重试第 %s 次%s" % (
                    obj.get("attempt") or "?", ("（状态 %s）" % status) if status else ""))]
            if sub == "compact_boundary":
                return [ev("notice", text="上下文已压缩")]
            if sub == "permission_denied":
                what = (st.extra.get("calls") or {}).get(str(obj.get("tool_use_id") or ""), "")
                return [ev("notice", text=("被拦下：%s %s" % (obj.get("tool_name") or "", what)).strip()[:300])]
            return []

        if kind == "rate_limit_event":
            info = obj.get("rate_limit_info") if isinstance(obj.get("rate_limit_info"), dict) else obj
            status = str(info.get("status") or "")
            resets = info.get("resetsAt")
            if status == "rejected":
                st.extra["saw_limit"] = True
                try:
                    st.reset_at = float(resets or 0)
                except (TypeError, ValueError):
                    st.reset_at = 0.0
                return [ev("notice", text="额度用完了，被限流")]
            if status == "allowed_warning":
                return [ev("notice", text="额度快用完了")]
            return []

        if kind == "assistant":
            if obj.get("parent_tool_use_id"):
                return []
            message = obj.get("message") if isinstance(obj.get("message"), dict) else {}
            events = []
            for block in message.get("content") or []:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "text" and str(block.get("text") or "").strip():
                    st.texts.append(block["text"])
                    events.append(ev("text", text=block["text"]))
                elif block.get("type") == "tool_use":
                    name = str(block.get("name") or "")
                    detail = _tool_detail(name, block.get("input"))
                    calls = st.extra.setdefault("calls", {})     # 记下最近的调用，被拦时能说清拦的是哪一条
                    calls[str(block.get("id") or "")] = detail
                    for stale in list(calls)[:-40]:
                        del calls[stale]
                    events.append(ev("tool", name=name, detail=detail))
            usage = message.get("usage") if isinstance(message.get("usage"), dict) else None
            if usage:
                st.extra["ctx_used"] = sum(int(usage.get(key) or 0) for key in (
                    "input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens"))
            return events

        if kind == "result":
            st.terminal = True
            st.session = obj.get("session_id") or st.session
            sub = str(obj.get("subtype") or "")
            text = obj.get("result") if isinstance(obj.get("result"), str) else ""
            errors = [str(e) for e in (obj.get("errors") or [])]
            st.final_text = text
            st.structured = obj.get("structured_output")
            usage = obj.get("usage") if isinstance(obj.get("usage"), dict) else {}
            cached = int(usage.get("cache_read_input_tokens") or 0)
            st.usage = {
                "input": int(usage.get("input_tokens") or 0) + cached
                         + int(usage.get("cache_creation_input_tokens") or 0),
                "cached": cached, "output": int(usage.get("output_tokens") or 0),
                "cost_usd": 0.0,       # 订阅下的金额只是折算值，不当真实花费记
            }
            windows = [int(m.get("contextWindow") or 0) for m in (obj.get("modelUsage") or {}).values()
                       if isinstance(m, dict)]
            st.context = {"used": int(st.extra.get("ctx_used") or 0), "window": max(windows) if windows else 0}
            st.denials = [{"tool_name": str(d.get("tool_name") or ""), "tool_input": d.get("tool_input") or {}}
                          for d in (obj.get("permission_denials") or []) if isinstance(d, dict)]
            ok = sub == "success" and not obj.get("is_error")
            st.ok = ok
            if not ok:
                detail = "；".join(errors) or text
                st.error = detail[:600] or sub
                if st.extra.get("saw_limit"):
                    st.failure = "rate_limit"
                elif str(obj.get("stop_reason") or "") == "refusal":
                    st.failure = "refusal"
                elif sub == "error_max_structured_output_retries":
                    st.failure = "empty"
                elif sub in ("error_max_turns", "error_max_budget_usd"):
                    st.failure = "timeout"
                else:
                    st.failure = classify_text(detail) or "crashed"
                if st.failure == "rate_limit" and not st.reset_at:
                    stamp = re.search(r"\|(\d{10})\b", detail)       # "…limit reached|<恢复时间>"
                    if stamp:
                        st.reset_at = float(stamp.group(1))
            elif str(obj.get("stop_reason") or "") == "refusal":
                st.ok, st.failure, st.error = False, "refusal", "模型拒绝了这个请求"
            return [ev("end")]
        return []

    def finish(self, st: ParseState, run_dir: Path, exit_code: Optional[int], stderr_tail: str) -> RunResult:
        want = bool(st.extra.get("want_structured"))
        if want and st.structured is None and st.final_text:
            st.structured = schemas.parse_json_text(st.final_text)     # 没给结构化字段时，从正文里再找一次
        result = result_from_state(st, exit_code, stderr_tail, want)
        if st.extra.get("billing_abort"):
            result.ok, result.failure = False, "auth"
            result.error = ("这次调用走的是 API key（%s）而不是订阅登录，已中止。检查本机 claude 的登录方式；"
                            "确实要用 API key 的话，在配置里把 vendors.claude.require_subscription 设成 false。"
                            % st.extra["billing_abort"])
        elif st.extra.get("sandbox_abort"):
            result.ok, result.failure = False, "crashed"
            result.error = ("要求给命令开沙箱，但 claude 报告沙箱没有开，已中止。可能是这个版本不认识传过去的设置。"
                            "运行 bin/aag doctor 看版本；确认不要沙箱的话，把 vendors.claude.sandbox 设成 false。")
        elif not st.terminal:
            hint = classify_text("\n".join(st.extra.get("raw") or []) + "\n" + (stderr_tail or ""))
            if hint:
                result.failure = hint
            if st.extra.get("raw") and not (stderr_tail or "").strip():
                result.error = "\n".join(st.extra["raw"])[-600:]
        return result
