"""模拟适配器：启动一个真正的子进程（mock_cli），按脚本吐事件。

用它而不是进程内的假对象，是为了让演示模式和测试走的进程管理路径
（包装进程、落盘、尾读、信号）和真实执行端完全一样。
"""
import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..config import PYTHON, REPO_ROOT
from .base import Adapter, Launch, ParseState, RunResult, RunSpec, clean_env, ev, result_from_state


class MockAdapter(Adapter):
    vendor = "mock"
    label = "模拟"

    def status(self) -> Dict[str, Any]:
        return {"state": "ok", "version": "mock-1", "detail": "演示与测试用"}

    def build(self, spec: RunSpec, run_dir: Path) -> Launch:
        argv = [PYTHON, "-B", "-m", "aagent.adapters.mock_cli",
                "--kind", spec.kind, "--mode", spec.mode, "--access", spec.access,
                "--role", spec.role_id, "--run", spec.run_id,
                "--task", spec.task_id, "--dispatch", spec.dispatch_id]
        if spec.session:
            argv += ["--session", spec.session]
        if spec.resume:
            argv += ["--resume"]
        if spec.schema:
            argv += ["--schema", spec.schema]
        extra = {"PYTHONPATH": str(REPO_ROOT), "AAG_MOCK_HOME": str(self.home)}
        playbook = self.vendor_cfg().get("playbook")
        if playbook:
            extra["AAG_MOCK_PLAYBOOK"] = str(playbook)
        delay = self.vendor_cfg().get("delay")
        if delay is not None:
            extra["AAG_MOCK_DELAY"] = str(delay)
        extra.update(spec.env)
        env = clean_env(extra, path_prefix=[str(REPO_ROOT / "bin")])
        stdin = spec.system + "\n=====MOCK-SPLIT=====\n" + spec.prompt
        return Launch(argv, spec.cwd, env, stdin_text=stdin, cli_version="mock-1")

    def parse(self, line: str, st: ParseState) -> List[Dict[str, Any]]:
        try:
            obj = json.loads(line)
        except ValueError:
            return [ev("notice", text="无法解析的输出行")]
        kind = obj.get("t")
        if kind == "start":
            st.session = obj.get("session") or st.session
            return [ev("start")]
        if kind == "text":
            text = str(obj.get("text") or "")
            st.texts.append(text)
            return [ev("text", text=text)]
        if kind == "tool":
            return [ev("tool", name=obj.get("name") or "", detail=obj.get("detail") or "")]
        if kind == "notice":
            return [ev("notice", text=str(obj.get("text") or ""))]
        if kind == "result":
            st.terminal = True
            st.ok = bool(obj.get("ok"))
            st.failure = obj.get("failure") or ""
            st.error = obj.get("error") or ""
            st.final_text = obj.get("text") or ""
            st.structured = obj.get("structured")
            usage = obj.get("usage") or {}
            st.usage = {"input": int(usage.get("input") or 0), "cached": int(usage.get("cached") or 0),
                        "output": int(usage.get("output") or 0), "cost_usd": float(usage.get("cost_usd") or 0)}
            st.denials = obj.get("denials") or []
            st.reset_at = float(obj.get("reset_at") or 0)
            st.context = obj.get("context") or {}
            return [ev("end")]
        return []

    def finish(self, st: ParseState, run_dir: Path, exit_code: Optional[int], stderr_tail: str) -> RunResult:
        return result_from_state(st, exit_code, stderr_tail, bool(st.extra.get("want_structured")))
