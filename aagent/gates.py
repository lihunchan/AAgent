"""门禁里"跑项目检查"这一部分。

内核亲自跑测试等于执行任意代码，而执行者可能改了测试脚本。所以检查命令默认放进
系统沙箱：只许写工作树和临时目录，网络只留本机回环。隔离失败时门禁停止。
"""
import json
import os
import signal
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from . import worktrees
from .adapters.base import clean_env

SANDBOX_EXEC = "/usr/bin/sandbox-exec"
TAIL_CHARS = 3000
DEFAULT_TIMEOUT = 600


def sandbox_profile(write_dirs: List[str]) -> str:
    allowed = " ".join('(subpath "%s")' % os.path.realpath(d).replace('"', '\\"')
                       for d in write_dirs if d)
    return "\n".join([
        "(version 1)",
        "(allow default)",
        "(deny network*)",
        '(allow network-outbound (remote ip "localhost:*"))',
        '(allow network-inbound (local ip "localhost:*"))',
        '(allow network-bind (local ip "localhost:*"))',
        "(allow network-outbound (remote unix-socket))",
        "(deny file-write*)",
        "(allow file-write* %s" % allowed,
        '  (literal "/dev/null") (literal "/dev/tty") (literal "/dev/dtracehelper")',
        '  (regex #"^/dev/fd/") (regex #"^/dev/ttys[0-9]+$"))',
    ])


def run_check(cmd: str, cwd: str, timeout_s: int = DEFAULT_TIMEOUT, sandbox: bool = True,
              extra_write: Optional[List[str]] = None) -> Dict[str, Any]:
    started = time.time()
    with tempfile.TemporaryDirectory(prefix="aag-check-") as tmpdir:
        env = clean_env({"TMPDIR": tmpdir, "CI": "1"})
        env["PATH"] = os.environ.get("PATH") or env["PATH"]
        argv = ["/bin/sh", "-c", cmd]
        if sandbox:
            profile = sandbox_profile([cwd, tmpdir] + list(extra_write or []))
            # 由隔离内的 shell 确认检查已实际开始。沙箱本身可以用不同语言报告启动失败。
            argv = [SANDBOX_EXEC, "-p", profile, "/bin/sh", "-c",
                    'echo AAG_CHECK_STARTED && exec "$@"', "aag-check"] + argv
        try:
            proc = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    start_new_session=True)
        except OSError as exc:
            return {"cmd": cmd, "passed": False, "code": 127, "tail": "无法启动检查：%s" % exc,
                    "duration_s": 0.0, "sandboxed": False, "timed_out": False, "launch_failed": True}
        timed_out = False
        try:
            raw, _ = proc.communicate(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            raw, _ = proc.communicate()
        output = raw or b""
        marker = b"AAG_CHECK_STARTED\n"
        launch_failed = sandbox and not output.startswith(marker)
        if sandbox and not launch_failed:
            output = output[len(marker):]
        text = output.decode("utf-8", "replace")
        return {
            "cmd": cmd,
            "passed": proc.returncode == 0 and not timed_out and not launch_failed,
            "code": proc.returncode,
            "tail": ("（超时）\n" if timed_out else "") + text[-TAIL_CHARS:],
            "duration_s": round(time.time() - started, 2),
            "sandboxed": sandbox and not launch_failed,
            "timed_out": timed_out,
            "launch_failed": launch_failed,
        }


def run_checks(checks: List[Dict[str, Any]], cwd: str, sandbox: bool = True,
               extra_write: Optional[List[str]] = None) -> List[Dict[str, Any]]:
    results = []
    for check in checks or []:
        cmd = str(check.get("cmd") or "").strip()
        if not cmd:
            continue
        result = run_check(cmd, cwd, int(check.get("timeout_s") or DEFAULT_TIMEOUT), sandbox, extra_write)
        result["name"] = str(check.get("name") or cmd)
        results.append(result)
    return results


def baseline(cache_dir: Path, sha: str, checks: List[Dict[str, Any]], repo: str,
             sandbox: bool = True, setup: Optional[Callable[[str], None]] = None,
             setup_config: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """基线始终跑在指定提交的独立检出中，包括恢复旧任务或项目中途变更检查配置时。"""
    if not checks:
        return []
    cache_dir.mkdir(parents=True, exist_ok=True)
    path = cache_dir / ("baseline-v2-%s.json" % sha)
    signature = json.dumps([checks, sandbox, setup_config], sort_keys=True, ensure_ascii=False)
    with worktrees.repo_lock(str(cache_dir)):
        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if data["signature"] == signature:
                    return data["results"]
            except (ValueError, OSError, KeyError, TypeError):
                pass
        checkout = str(cache_dir / "baseline-checkout")
        with worktrees.repo_lock(repo):
            if os.path.exists(checkout):
                worktrees.remove_worktree(repo, checkout)  # 服务上次可能在检查途中退出
            worktrees.git(["worktree", "add", "--detach", checkout, sha], repo)
        try:
            if setup is not None:
                setup(checkout)
            results = run_checks(checks, checkout, sandbox)
        finally:
            worktrees.remove_worktree(repo, checkout)
        if not any(row.get("launch_failed") for row in results):
            pending = path.with_suffix(".tmp")
            pending.write_text(json.dumps({"signature": signature, "results": results}, ensure_ascii=False),
                               encoding="utf-8")
            pending.replace(path)
        return results


def compare(before: List[Dict[str, Any]], after: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """给每条检查结果标上 new_failure：之前通过、现在不通过，或之前没跑过。"""
    passed_before = {r.get("cmd"): bool(r.get("passed")) for r in before or [] if not r.get("launch_failed")}
    out = []
    for result in after or []:
        item = dict(result)
        was = passed_before.get(result.get("cmd"))
        item["new_failure"] = (not result.get("passed")) and (was is not False or bool(result.get("launch_failed")))
        item["known_failure"] = (not result.get("passed")) and not item["new_failure"]
        out.append(item)
    return out


def new_failures(compared: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [c for c in compared if c.get("new_failure")]
