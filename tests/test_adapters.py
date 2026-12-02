"""三个真实适配器的契约测试。

全部对着假 CLI 和假 Gemini 服务跑，不发起任何真实的厂商调用。
假 CLI 认识的参数照真实版本的帮助文本抄，适配器多传一个不认识的参数就会失败。
"""
import http.server
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from unittest import mock

from tests.helpers import git, make_repo, wait_until

from aagent import doctor
from aagent.api import Api
from aagent.adapters.base import ParseState, RunSpec
from aagent.adapters.claude_code import ClaudeCodeAdapter, command_rules
from aagent.adapters.codex import CodexAdapter, retry_seconds
from aagent.adapters.gemini_api import API_REVISION, GeminiApiAdapter
from aagent.config import DEFAULT_GUARDS, load_config, save_secret
from aagent.kernel import Kernel
from aagent.procs import Supervisor
from aagent.store import Store, dumps

FIXTURES = Path(__file__).resolve().parent / "fixtures"
FAKE_CLAUDE = str(FIXTURES / "fake_claude")
FAKE_CLAUDE_OLD = str(FIXTURES / "fake_claude_old")
FAKE_CODEX = str(FIXTURES / "fake_codex")
SECRET = "AIza-contract-test-key-93f1c0"


def value(argv: List[str], flag: str) -> str:
    return argv[argv.index(flag) + 1]


def values(argv: List[str], flag: str) -> List[str]:
    out, i = [], argv.index(flag) + 1
    while i < len(argv) and not argv[i].startswith("-"):
        out.append(argv[i])
        i += 1
    return out


def feed(adapter: Any, spec: RunSpec, lines: List[Any]) -> Any:
    state = adapter.new_state(spec)
    events: List[Dict[str, Any]] = []
    for line in lines:
        events += adapter.parse(line if isinstance(line, str) else json.dumps(line, ensure_ascii=False), state)
    return state, events


class TmpCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="aag-adapter-")).resolve()
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.run_dir = self.tmp / "run"
        self.run_dir.mkdir()
        self.addCleanup(shutil.rmtree, str(self.tmp), True)

    def cfg(self, **vendors: Any) -> Dict[str, Any]:
        return load_config(self.home, {"vendors": vendors})


# ====================================================================== Claude Code

class ClaudeArgvTest(TmpCase):
    def setUp(self) -> None:
        super().setUp()
        self.adapter = ClaudeCodeAdapter(self.cfg(claude={"bin": FAKE_CLAUDE}), self.home)

    def host(self, **kw: Any) -> RunSpec:
        base = dict(run_id="r1", kind="host", mode="host", vendor="claude", model="opus", effort="medium",
                    access="readonly", cwd=str(self.tmp), prompt="【本回合要处理】\n[人] 改个标题", system="守则",
                    session="11111111-2222-3333-4444-555555555555", add_dirs=[str(self.tmp / "scratch")],
                    allow_commands=["npm test", "make (all)"],
                    env={"AAG_DIR": "/s", "AAG_TOKEN": "tok", "AAG_TASK": "T-1"}, task_id="T-1")
        base.update(kw)
        return RunSpec(**base)

    def test_readonly_host_turn(self) -> None:
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "sk-leak", "ANTHROPIC_BASE_URL": "http://x",
                                          "CLAUDE_CODE_SIMPLE": "1", "CLAUDE_CODE_ENTRYPOINT": "desktop",
                                          "OPENAI_API_KEY": "sk-other"}):
            launch = self.adapter.build(self.host(), self.run_dir)
        argv = launch.argv
        self.assertEqual(argv[0], FAKE_CLAUDE)
        for flag in ("-p", "--safe-mode", "--restricted", "--verbose"):
            self.assertIn(flag, argv)
        self.assertEqual(value(argv, "--output-format"), "stream-json")
        self.assertEqual(value(argv, "--session-id"), "11111111-2222-3333-4444-555555555555")
        self.assertNotIn("--resume", argv)
        self.assertEqual((value(argv, "--model"), value(argv, "--effort")), ("opus", "medium"))
        self.assertEqual(value(argv, "--permission-mode"), "dontAsk")
        self.assertEqual(value(argv, "--permission-prompts"), "none")
        self.assertEqual(value(argv, "--tools"), "Read,Grep,Glob,Edit,Write,Bash")
        self.assertEqual(values(argv, "--allowedTools"), ["Bash(aag *)"], "只读回合不放行项目命令")
        self.assertEqual(value(argv, "--append-system-prompt"), "守则")
        self.assertEqual(values(argv, "--add-dir"), [str(self.tmp / "scratch")])
        self.assertNotIn("--json-schema", argv)
        for banned in ("--dangerously-skip-permissions", "--bare", "bypassPermissions"):
            self.assertNotIn(banned, argv)

        settings = json.loads(value(argv, "--settings"))
        self.assertTrue(settings["permissions"]["blockWritesOutsideWorkingDirectories"])
        self.assertEqual(settings["permissions"]["allow"], ["Edit(/%s/**)" % (self.tmp / "scratch")],
                         "只读回合能写的只有草稿目录：没放行的写入在 dontAsk 下一律被拒")
        self.assertTrue(settings["permissions"]["allow"][0].startswith("Edit(//"), "绝对路径的规则以 // 开头")
        sandbox = settings["sandbox"]
        self.assertTrue(sandbox["enabled"])
        self.assertTrue(sandbox["failIfUnavailable"])
        self.assertFalse(sandbox["allowUnsandboxedCommands"])
        self.assertEqual(sandbox["filesystem"]["denyWrite"], [str(self.tmp)], "只读回合命令也不许写工作树")
        self.assertIn(str(self.home / "secrets.json"), sandbox["filesystem"]["denyRead"])
        self.assertIn("~/.ssh", sandbox["filesystem"]["denyRead"])

        self.assertEqual(launch.stdin_text, "【本回合要处理】\n[人] 改个标题")
        self.assertEqual(launch.cwd, str(self.tmp))
        env = launch.env
        self.assertEqual(env["AAG_TOKEN"], "tok")
        self.assertTrue(env["PATH"].split(":")[0].endswith("/bin"))
        self.assertTrue((Path(env["PATH"].split(":")[0]) / "aag").exists(), "总调度要能找到 aag")
        leaked = [k for k in env if k.startswith(("ANTHROPIC_", "OPENAI_"))
                  or (k.startswith("CLAUDE_CODE_") and k not in ("CLAUDE_CODE_DISABLE_BACKGROUND_TASKS",
                                                                 "CLAUDE_CODE_DISABLE_AUTO_MEMORY"))]
        self.assertEqual(leaked, [], "宿主的厂商变量不能漏进子进程")

    def test_writable_host_turn_resumes_and_allows_project_commands(self) -> None:
        argv = self.adapter.build(self.host(access="write", resume=True), self.run_dir).argv
        self.assertEqual(value(argv, "--resume"), "11111111-2222-3333-4444-555555555555")
        self.assertNotIn("--session-id", argv)
        self.assertEqual(value(argv, "--permission-mode"), "acceptEdits")
        self.assertEqual(value(argv, "--tools"), "Read,Grep,Glob,Edit,Write,Bash")
        self.assertEqual(values(argv, "--allowedTools"), ["Bash(aag *)", "Bash(npm test)", "Bash(npm test *)"],
                         "带括号的前缀写不成规则，跳过")
        settings = json.loads(value(argv, "--settings"))
        self.assertNotIn("denyWrite", settings["sandbox"]["filesystem"])
        self.assertNotIn("allow", settings["permissions"], "可写回合靠 acceptEdits，不需要额外放行")

    def test_readonly_worker_gets_no_bash_and_a_schema(self) -> None:
        spec = RunSpec(run_id="r2", kind="dispatch", mode="review", vendor="claude", model="opus", effort="high",
                       access="readonly", cwd=str(self.tmp), prompt="审这个补丁", system="职位卡", schema="review",
                       session="aaaaaaaa-0000-0000-0000-000000000000", allow_commands=["npm test"])
        argv = self.adapter.build(spec, self.run_dir).argv
        self.assertEqual(value(argv, "--tools"), "Read,Grep,Glob")
        self.assertNotIn("--allowedTools", argv)
        self.assertEqual(value(argv, "--permission-mode"), "dontAsk")
        self.assertNotIn("sandbox", json.loads(value(argv, "--settings")))
        schema = json.loads(value(argv, "--json-schema"))
        self.assertIn("verdict", schema["properties"])
        self.assertNotIn("title", schema, "注解用的 title 不传")
        self.assertIn("title", schema["properties"]["blockers"]["items"]["properties"], "名叫 title 的字段要留着")

    def test_build_worker(self) -> None:
        spec = RunSpec(run_id="r3", kind="dispatch", mode="build", vendor="claude", model="opus", effort="bogus",
                       access="write", cwd=str(self.tmp), prompt="做这个", schema="receipt_build",
                       session="bbbbbbbb-0000-0000-0000-000000000000", allow_commands=["npm test"])
        argv = self.adapter.build(spec, self.run_dir).argv
        self.assertEqual(value(argv, "--tools"), "Read,Grep,Glob,Edit,Write,Bash")
        self.assertEqual(values(argv, "--allowedTools"), ["Bash(npm test)", "Bash(npm test *)"])
        self.assertNotIn("Bash(aag *)", argv, "职位不能调 aag：派活深度 1")
        self.assertNotIn("--effort", argv, "不认识的档位不传")
        self.assertNotIn("--append-system-prompt", argv)

    def test_sandbox_can_be_switched_off_in_config(self) -> None:
        adapter = ClaudeCodeAdapter(self.cfg(claude={"bin": FAKE_CLAUDE, "sandbox": False}), self.home)
        settings = json.loads(value(adapter.build(self.host(), self.run_dir).argv, "--settings"))
        self.assertNotIn("sandbox", settings)

    def test_command_rules(self) -> None:
        self.assertEqual(command_rules(["git status", " ", "a\nb", "x)"]), ["Bash(git status)", "Bash(git status *)"])

    def test_status(self) -> None:
        self.assertEqual(self.adapter.status()["state"], "ok")
        self.assertIn("2.1.333", self.adapter.status()["version"])
        old = ClaudeCodeAdapter(self.cfg(claude={"bin": FAKE_CLAUDE_OLD}), self.home)
        status = old.status()
        self.assertEqual(status["state"], "missing")
        self.assertIn("--restricted", status["detail"])
        with self.assertRaises(RuntimeError):
            old.build(self.host(), self.run_dir)
        gone = ClaudeCodeAdapter(self.cfg(claude={"bin": str(self.tmp / "nope")}), self.home)
        self.assertEqual(gone.status()["state"], "missing")
        with self.assertRaises(RuntimeError):
            gone.build(self.host(), self.run_dir)


INIT_BARE = {"type": "system", "subtype": "init", "session_id": "s-1", "apiKeySource": "none",
             "claude_code_version": "2.1.333", "tools": ["Read", "Bash"], "mcp_servers": [], "model": "claude-opus",
             "permissionMode": "dontAsk", "skills": [], "plugins": []}
INIT = dict(INIT_BARE, sandbox_enabled=True)
ASSISTANT = {"type": "assistant", "parent_tool_use_id": None, "session_id": "s-1", "message": {
    "role": "assistant", "usage": {"input_tokens": 12, "cache_read_input_tokens": 8000,
                                   "cache_creation_input_tokens": 400, "output_tokens": 88},
    "content": [{"type": "text", "text": "先看一下现状。"},
                {"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {"command": "aag status"}}]}}
RESULT = {"type": "result", "subtype": "success", "is_error": False, "result": "改好了，已经送审。",
          "session_id": "s-1", "num_turns": 4, "total_cost_usd": 0.42, "stop_reason": "end_turn",
          "usage": {"input_tokens": 100, "cache_read_input_tokens": 600, "cache_creation_input_tokens": 300,
                    "output_tokens": 240},
          "modelUsage": {"claude-opus": {"contextWindow": 1000000}, "claude-haiku": {"contextWindow": 200000}},
          "permission_denials": [{"tool_name": "Bash", "tool_use_id": "toolu_9",
                                  "tool_input": {"command": "npm install left-pad"}}]}


class ClaudeParseTest(TmpCase):
    def setUp(self) -> None:
        super().setUp()
        self.adapter = ClaudeCodeAdapter(self.cfg(claude={"bin": FAKE_CLAUDE}), self.home)
        self.host = RunSpec(run_id="r", kind="host", mode="host", vendor="claude")
        self.worker = RunSpec(run_id="r", kind="dispatch", mode="review", vendor="claude", schema="review")

    def finish(self, state: ParseState, stderr: str = "", code: Optional[int] = 0) -> Any:
        return self.adapter.finish(state, self.run_dir, code, stderr)

    def test_success(self) -> None:
        sub = dict(ASSISTANT, parent_tool_use_id="toolu_1")       # 子代理的消息不算总调度说的话
        state, events = feed(self.adapter, self.host, [INIT, ASSISTANT, sub, "not json at all", RESULT])
        self.assertEqual([e["kind"] for e in events], ["start", "text", "tool", "end"])
        self.assertEqual(events[2], {"kind": "tool", "name": "Bash", "detail": "aag status"})
        result = self.finish(state)
        self.assertTrue(result.ok)
        self.assertEqual(result.text, "改好了，已经送审。")
        self.assertEqual(result.session, "s-1")
        self.assertEqual(result.usage, {"input": 1000, "cached": 600, "output": 240, "cost_usd": 0.0},
                         "输入含缓存；订阅下的折算金额不当花费记")
        self.assertIsNone(result.cumulative_cost)
        self.assertEqual(result.context, {"used": 8500, "window": 1000000})
        self.assertEqual(result.denials, [{"tool_name": "Bash", "tool_input": {"command": "npm install left-pad"}}])

    def test_parse_is_replayable(self) -> None:
        lines = [INIT, ASSISTANT, RESULT]
        first = self.finish(feed(self.adapter, self.host, lines)[0]).to_dict()
        second = self.finish(feed(self.adapter, self.host, lines)[0]).to_dict()
        self.assertEqual(first, second, "重启后从头重放输出文件，要得到一样的结果")

    def test_structured_output(self) -> None:
        receipt = {"verdict": "pass", "blockers": [], "suggestions": [], "scope_checked": "全部"}
        state, _ = feed(self.adapter, self.worker, [INIT, dict(RESULT, structured_output=receipt, result="")])
        self.assertEqual(self.finish(state).structured, receipt)
        # 没给结构化字段，但正文里是 JSON：从正文里取
        state, _ = feed(self.adapter, self.worker, [INIT, dict(RESULT, result="```json\n%s\n```" % json.dumps(receipt))])
        self.assertEqual(self.finish(state).structured, receipt)
        # 两头都没有：算没交回内容
        state, _ = feed(self.adapter, self.worker, [INIT, dict(RESULT, result="我看完了，挺好的")])
        result = self.finish(state)
        self.assertEqual((result.ok, result.failure), (False, "empty"))

    def test_failure_kinds(self) -> None:
        def run(**patch: Any) -> Any:
            body = dict(RESULT, is_error=True, result="")
            body.update(patch)
            return self.finish(feed(self.adapter, self.host, [INIT, body])[0])

        self.assertEqual(run(subtype="error_max_turns", errors=["max turns"]).failure, "timeout")
        self.assertEqual(run(subtype="error_max_structured_output_retries").failure, "empty")
        self.assertEqual(run(subtype="error_during_execution", errors=["boom"]).failure, "crashed")
        self.assertEqual(run(subtype="error_during_execution", errors=["boom"]).error, "boom")
        self.assertEqual(run(subtype="success", result="Invalid API key · Please run /login").failure, "auth")
        limited = run(subtype="success", result="Claude AI usage limit reached|1796200000")
        self.assertEqual((limited.failure, limited.reset_at), ("rate_limit", 1796200000.0))
        self.assertEqual(run(subtype="error_during_execution", stop_reason="refusal").failure, "refusal")
        refused = self.finish(feed(self.adapter, self.host, [INIT, dict(RESULT, stop_reason="refusal")])[0])
        self.assertEqual((refused.ok, refused.failure), (False, "refusal"))

    def test_rate_limit_events(self) -> None:
        rejected = {"type": "rate_limit_event", "rate_limit_info": {"status": "rejected", "resetsAt": 1796300000,
                                                                    "rateLimitType": "five_hour"}}
        retry = {"type": "system", "subtype": "api_retry", "attempt": 2, "max_retries": 10, "error_status": 429}
        state, events = feed(self.adapter, self.host, [
            INIT, retry, rejected, dict(RESULT, subtype="error_during_execution", is_error=True, result="",
                                        errors=["request failed"])])
        self.assertEqual([e["kind"] for e in events], ["start", "notice", "notice", "end"])
        result = self.finish(state)
        self.assertEqual((result.failure, result.reset_at), ("rate_limit", 1796300000.0))
        warn = {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed_warning"}}
        state, events = feed(self.adapter, self.host, [INIT, warn, RESULT])
        self.assertTrue(self.finish(state).ok)
        self.assertEqual(events[1]["text"], "额度快用完了")

    def test_exit_without_result(self) -> None:
        state, _ = feed(self.adapter, self.host, [INIT, ASSISTANT])
        crashed = self.finish(state, stderr="Segmentation fault", code=139)
        self.assertEqual((crashed.ok, crashed.failure), (False, "crashed"))
        self.assertIn("Segmentation fault", crashed.error)
        state, _ = feed(self.adapter, self.host, ["Not logged in · Please run /login"])
        logged_out = self.finish(state, code=1)
        self.assertEqual(logged_out.failure, "auth")
        self.assertIn("/login", logged_out.error)

    def test_api_key_billing_is_aborted(self) -> None:
        state, events = feed(self.adapter, self.host, [dict(INIT, apiKeySource="user")])
        self.assertEqual([e["kind"] for e in events], ["start", "abort"])
        result = self.finish(state, code=130)
        self.assertEqual((result.ok, result.failure), (False, "auth"))
        self.assertIn("API key", result.error)
        relaxed = ClaudeCodeAdapter(self.cfg(claude={"bin": FAKE_CLAUDE, "require_subscription": False}), self.home)
        _state, events = feed(relaxed, self.host, [dict(INIT, apiKeySource="user")])
        self.assertEqual([e["kind"] for e in events], ["start"])

    def test_missing_sandbox_is_aborted(self) -> None:
        """要了沙箱，启动信息却说没开（设置被静默忽略）：带着 Bash 的回合不能继续。"""
        state, events = feed(self.adapter, self.host, [dict(INIT, sandbox_enabled=False)])
        self.assertEqual([e["kind"] for e in events], ["start", "abort"])
        result = self.finish(state, code=130)
        self.assertEqual((result.ok, result.failure), (False, "crashed"))
        self.assertIn("沙箱", result.error)
        _state, events = feed(self.adapter, self.host, [INIT_BARE])       # 老版本不报这个字段：同样按没开处理
        self.assertEqual([e["kind"] for e in events], ["start", "abort"])
        _state, events = feed(self.adapter, self.host, [INIT])
        self.assertEqual([e["kind"] for e in events], ["start"])
        _state, events = feed(self.adapter, self.worker, [INIT_BARE])     # 没有 Bash 的只读职位不要求沙箱
        self.assertEqual([e["kind"] for e in events], ["start"])
        off = ClaudeCodeAdapter(self.cfg(claude={"bin": FAKE_CLAUDE, "sandbox": False}), self.home)
        _state, events = feed(off, self.host, [INIT_BARE])                # 配置里关掉了：不要求
        self.assertEqual([e["kind"] for e in events], ["start"])

    def test_denials_are_reported_while_running(self) -> None:
        denied = {"type": "system", "subtype": "permission_denied", "tool_name": "Bash", "tool_use_id": "toolu_1",
                  "decision_reason": "no approval surface in this session"}
        _state, events = feed(self.adapter, self.host, [INIT, ASSISTANT, denied])
        self.assertEqual(events[-1], {"kind": "notice", "text": "被拦下：Bash aag status"})


class AbortRunTest(TmpCase):
    """发现走的是 API key 时，监管进程要立刻把它停掉，而不是等它跑完。"""

    def test_supervisor_stops_the_run(self) -> None:
        store = Store(self.home / "t.db")
        self.addCleanup(store.close)
        adapter = ClaudeCodeAdapter(self.cfg(claude={"bin": FAKE_CLAUDE}), self.home)
        done: Dict[str, Any] = {}
        guards = dict(DEFAULT_GUARDS, interrupt_grace_s=1, term_grace_s=1)
        sup = Supervisor(store, {"claude": adapter}, self.home, guards, lambda rid, res: done.setdefault(rid, res))
        self.addCleanup(sup.shutdown)
        spec = RunSpec(run_id="rabort", kind="host", mode="host", vendor="claude", model="opus", cwd=str(self.tmp),
                       prompt="hi", session="cccccccc-0000-0000-0000-000000000000", timeout_s=60,
                       env={"FAKE_KEY_SOURCE": "user", "FAKE_SCENARIO": "hang"})
        with store.tx() as tx:
            tx.x("INSERT INTO runs(id, task_id, kind, vendor, state, spec_json, session_key, created_at)"
                 " VALUES('rabort', 'T-1', 'host', 'claude', 'starting', ?, 'host:T-1', ?)",
                 (dumps(spec.to_dict()), tx.now()))
        sup.launch(store.one("SELECT * FROM runs WHERE id='rabort'"))

        def finished() -> Any:
            sup.tick()
            return done.get("rabort")

        result = wait_until(finished, 25, "被中止的运行收尾")
        self.assertEqual((result.ok, result.failure), (False, "auth"))
        self.assertEqual(store.one("SELECT stop_reason FROM runs WHERE id='rabort'")["stop_reason"], "abort")
        notices = [json.loads(e["payload_json"]) for e in store.q(
            "SELECT payload_json FROM events WHERE run_id='rabort' AND type='run.progress'")]
        self.assertTrue(any("API key" in n.get("text", "") for n in notices), "界面上要看得到为什么停")


# ====================================================================== Codex

class CodexTest(TmpCase):
    def setUp(self) -> None:
        super().setUp()
        self.adapter = CodexAdapter(self.cfg(codex={"bin": FAKE_CODEX}), self.home)

    def test_model_list_comes_from_codex_cache(self) -> None:
        self.adapter.search_home = self.tmp / "user"
        self.assertEqual(self.adapter.models(), [], "没有缓存就没有清单")
        cache = self.tmp / "user" / ".codex" / "models_cache.json"
        cache.parent.mkdir(parents=True)
        cache.write_text(json.dumps({"identity": {"email": "someone@example.com"}, "models": [
            {"slug": "gpt-new", "visibility": "list",
             "supported_reasoning_levels": [{"effort": "low"}, {"effort": "ultra"}, {"effort": "BAD LEVEL"}]},
            {"slug": "internal-only", "visibility": "hide", "supported_reasoning_levels": [{"effort": "low"}]},
            {"slug": "gpt-plain", "visibility": "list"},
            {"slug": "bad slug; rm", "visibility": "list"},
        ]}), encoding="utf-8")
        self.assertEqual(self.adapter.models(), [
            {"id": "gpt-new", "efforts": ["low", "ultra"]},
            {"id": "gpt-plain", "efforts": list(CodexAdapter.efforts)},
        ])
        self.assertEqual(self.adapter.models(local=False), [], "演示模式不读本机文件")
        cache.write_text("{broken", encoding="utf-8")
        self.assertEqual(self.adapter.models(), [])

    def test_model_lists_for_claude_and_gemini(self) -> None:
        claude = ClaudeCodeAdapter(self.cfg(), self.home).models()
        self.assertEqual([m["id"] for m in claude][:2], ["opus", "sonnet"])
        gemini = GeminiApiAdapter(self.cfg(), self.home)
        gemini.cfg["prices"]["free-lunch"] = "不是价格"
        self.assertIn("gemini-4-neon", [m["id"] for m in gemini.models()])
        self.assertNotIn("free-lunch", [m["id"] for m in gemini.models()], "没有有效价格的型号不能选")

    def spec(self, **kw: Any) -> RunSpec:
        base = dict(run_id="r1", kind="dispatch", mode="build", vendor="codex", model="gpt-6.2-astra", effort="high",
                    access="write", cwd=str(self.tmp), prompt="# 派活单\n目标：加接口", system="职位：后端工程师",
                    schema="receipt_build", add_dirs=["/somewhere/else"])
        base.update(kw)
        return RunSpec(**base)

    def test_first_run_argv(self) -> None:
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "sk-leak", "CODEX_HOME_X": "1"}):
            launch = self.adapter.build(self.spec(), self.run_dir)
        argv = launch.argv
        self.assertEqual(argv[:2], [FAKE_CODEX, "exec"])
        self.assertEqual(value(argv, "-s"), "workspace-write")
        self.assertEqual(value(argv, "-C"), str(self.tmp))
        for flag in ("--json", "--ignore-user-config", "--ignore-rules", "--skip-git-repo-check"):
            self.assertIn(flag, argv)
        self.assertNotIn("resume", argv)
        self.assertNotIn("--ephemeral", argv, "会话要留着，返工时续接")
        self.assertNotIn("--add-dir", argv, "不额外放开可写目录")
        self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", argv)
        configs = [argv[i + 1] for i, a in enumerate(argv) if a == "-c"]
        self.assertEqual(configs, ["agents.enabled=false", 'model_reasoning_effort="high"'])
        self.assertEqual(value(argv, "-m"), "gpt-6.2-astra")
        self.assertEqual(value(argv, "--output-schema"), str(self.run_dir / "schema.json"))
        self.assertEqual(value(argv, "-o"), str(self.run_dir / "last.json"))
        self.assertEqual(argv[-1], "-", "提示词从标准输入读")
        self.assertIn("changed_files", json.loads(launch.files["schema.json"])["properties"])
        self.assertEqual(launch.stdin_text, "职位：后端工程师\n\n# 派活单\n目标：加接口", "没有系统提示词入口，规则放最前面")
        self.assertNotIn("OPENAI_API_KEY", launch.env)

    def test_api_key_and_unconfirmed_login_refuse_to_launch(self) -> None:
        binary = self.tmp / "codex"
        shutil.copy2(FAKE_CODEX, binary)
        adapter = CodexAdapter(self.cfg(codex={"bin": str(binary)}), self.home)
        self.assertEqual(adapter.status()["state"], "ok")
        for login in ("Logged in using an API key", "Unknown login method"):
            binary.with_name("codex-login.txt").write_text(login)
            self.assertEqual(adapter.status()["state"], "unauthed")
            self.assertEqual(doctor.check_codex(adapter, True)["state"], "bad")
            with self.assertRaisesRegex(RuntimeError, "ChatGPT"):
                adapter.build(self.spec(), self.run_dir)

    def test_readonly_and_resume_argv(self) -> None:
        argv = self.adapter.build(self.spec(access="readonly", mode="review", schema="review"), self.run_dir).argv
        self.assertEqual(value(argv, "-s"), "read-only")
        launch = self.adapter.build(self.spec(resume=True, session="th-123", prompt="按这些意见返工"), self.run_dir)
        argv = launch.argv
        at = argv.index("resume")
        self.assertLess(argv.index("-s"), at, "-s 必须在 resume 之前")
        self.assertLess(argv.index("-C"), at, "-C 必须在 resume 之前")
        self.assertLess(argv.index("--color"), at)
        for flag in ("--json", "--ignore-user-config", "--output-schema", "-o", "-m"):
            self.assertGreater(argv.index(flag), at)
        self.assertEqual(argv[-2:], ["th-123", "-"])
        self.assertEqual(launch.stdin_text, "按这些意见返工", "续接时只发追加的话")

    def test_parse_success_and_structured_file(self) -> None:
        receipt = {"status": "done", "summary": "加好了", "changed_files": ["server/a.py"], "tests_run": [],
                   "verified": [], "open_questions": [], "risks": [], "handoff": ""}
        (self.run_dir / "last.json").write_text(json.dumps(receipt, ensure_ascii=False), encoding="utf-8")
        lines = [
            {"type": "thread.started", "thread_id": "th-9"},
            {"type": "turn.started"},
            {"type": "item.started", "item": {"id": "i1", "type": "command_execution", "command": "ls server"}},
            {"type": "item.completed", "item": {"id": "i1", "type": "command_execution", "command": "ls server",
                                                "exit_code": 0}},
            {"type": "item.completed", "item": {"id": "i2", "type": "reasoning", "text": "想一想"}},
            {"type": "item.completed", "item": {"id": "i3", "type": "file_change",
                                                "changes": [{"path": "server/a.py", "kind": "add"}]}},
            {"type": "error", "message": "stream disconnected, reconnecting 1/5"},
            {"type": "item.completed", "item": {"id": "i4", "type": "agent_message", "text": json.dumps(receipt)}},
            {"type": "turn.completed", "usage": {"input_tokens": 2400, "cached_input_tokens": 1200,
                                                 "output_tokens": 480, "reasoning_output_tokens": 100}},
        ]
        state, events = feed(self.adapter, self.spec(), lines)
        self.assertEqual([e["kind"] for e in events], ["start", "tool", "tool", "notice", "text", "end"],
                         "同一条命令只报一次；重连提示不是终态")
        result = self.adapter.finish(state, self.run_dir, 0, "")
        self.assertTrue(result.ok)
        self.assertEqual(result.session, "th-9")
        self.assertEqual(result.structured, receipt)
        self.assertEqual(result.usage, {"input": 2400, "cached": 1200, "output": 480, "cost_usd": 0.0})

    def test_failures(self) -> None:
        failed = [{"type": "thread.started", "thread_id": "t"},
                  {"type": "turn.failed", "error": {"message": "You've hit your usage limit. Try again in 2 hours 5 minutes."}}]
        state, _ = feed(self.adapter, self.spec(), failed)
        before = time.time()
        result = self.adapter.finish(state, self.run_dir, 1, "")
        self.assertEqual(result.failure, "rate_limit")
        self.assertAlmostEqual(result.reset_at - before, 7500, delta=5)

        state, _ = feed(self.adapter, self.spec(), [{"type": "error", "message": "401 Unauthorized: run codex login"}])
        logged_out = self.adapter.finish(state, self.run_dir, 1, "")
        self.assertEqual((logged_out.ok, logged_out.failure), (False, "auth"))
        self.assertIn("401", logged_out.error)

        state, _ = feed(self.adapter, self.spec(), [{"type": "thread.started", "thread_id": "t"}])
        crashed = self.adapter.finish(state, self.run_dir, 101, "thread 'main' panicked")
        self.assertEqual(crashed.failure, "crashed")

        done = [{"type": "thread.started", "thread_id": "t"},
                {"type": "item.completed", "item": {"id": "i", "type": "agent_message", "text": "我做完了"}},
                {"type": "turn.completed", "usage": {}}]
        state, _ = feed(self.adapter, self.spec(), done)
        empty = self.adapter.finish(state, self.run_dir, 0, "")
        self.assertEqual((empty.ok, empty.failure), (False, "empty"), "要结构化回执却只说了句话")

    def test_retry_seconds(self) -> None:
        self.assertEqual(retry_seconds("try again in 45 seconds"), 45)
        self.assertEqual(retry_seconds("Try again in 1 day 2 hours"), 93600)
        self.assertEqual(retry_seconds("no hint here"), 0)

    def test_status(self) -> None:
        self.assertEqual(self.adapter.status()["state"], "ok")
        gone = CodexAdapter(self.cfg(codex={"bin": "/nonexistent/codex"}), self.home)
        self.assertEqual(gone.status()["state"], "missing")
        with self.assertRaises(RuntimeError):
            gone.build(self.spec(), self.run_dir)


# ====================================================================== Gemini

def brain_receipt(mode: str, prompt: str) -> Any:
    """借模拟执行端的默认行为，生成一份这种协作方式的回执。"""
    import aagent.adapters.mock_cli as brain
    captured: Dict[str, Any] = {}
    with brain_lock:
        old = brain.out
        brain.out = lambda obj: captured.update(obj) if obj.get("t") == "result" else None
        try:
            ctx = brain.Ctx(SimpleNamespace(kind="dispatch", mode=mode, access="readonly", role="gemini", run="",
                                            task="", dispatch="g1", session="", resume=False, schema=""), "", prompt)
            ctx.delay = 0.0
            brain.default_behavior(ctx)
        finally:
            brain.out = old
    return captured.get("structured")


brain_lock = threading.Lock()


def mode_of(schema: Dict[str, Any]) -> str:
    props = set((schema or {}).get("properties") or {})
    for key, mode in (("cheapest_validation", "propose"), ("verdict", "review"), ("claims", "verify")):
        if key in props:
            return mode
    return "consult"


class FakeGemini:
    """本机的假 Interactions 接口。"""

    def __init__(self, key: str = SECRET):
        self.key = key
        self.requests: List[Dict[str, Any]] = []
        self.reply: Optional[Any] = None       # None 表示按请求里的 schema 自动回一份像样的回执
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                return

            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode("utf-8"))
                outer.requests.append({"path": self.path, "headers": dict(self.headers.items()), "body": body})
                if self.headers.get("x-goog-api-key") != outer.key:
                    return self.send(403, {"error": {"code": 403, "message": "API key not valid", "status": "PERMISSION_DENIED"}})
                reply = outer.reply
                if reply is None:
                    schema = (body.get("response_format") or {}).get("schema")
                    text = json.dumps(brain_receipt(mode_of(schema), body.get("input") or ""), ensure_ascii=False) \
                        if schema else "（模拟）想到三个方向。"
                    reply = (200, {"id": "int_1", "status": "completed", "steps": [
                        {"type": "thought", "summary": "…"},
                        {"type": "model_output", "content": [{"type": "text", "text": text}]}],
                        "usage": {"total_input_tokens": 2000, "total_cached_tokens": 500, "total_output_tokens": 300,
                                  "total_thought_tokens": 200, "total_tokens": 2500}}, {})
                status, payload, headers = reply
                self.send(status, payload, headers)

            def send(self, status: int, payload: Any, headers: Optional[Dict[str, str]] = None) -> None:
                raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                for name, val in (headers or {}).items():
                    self.send_header(name, val)
                self.end_headers()
                self.wfile.write(raw)

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.url = "http://127.0.0.1:%d" % self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


class GeminiTest(TmpCase):
    def setUp(self) -> None:
        super().setUp()
        self.server = FakeGemini()
        self.addCleanup(self.server.close)
        self.adapter = GeminiApiAdapter(self.cfg(gemini={"base_url": self.server.url}), self.home)
        self.events: List[Dict[str, Any]] = []

    def call(self, **kw: Any) -> Any:
        base = dict(run_id="r", kind="dispatch", mode="propose", vendor="gemini", model="gemini-4-neon",
                    effort="high", prompt="# 你的原话\n做个导出", system="职位：军师", schema="proposal", timeout_s=30)
        base.update(kw)
        return self.adapter.call(RunSpec(**base), self.events.append, lambda: False)

    def test_unconfigured_makes_no_request(self) -> None:
        self.assertEqual(self.adapter.status()["state"], "unconfigured")
        result = self.call()
        self.assertEqual((result.ok, result.failure), (False, "auth"))
        self.assertEqual(self.server.requests, [])

    def test_unknown_model_price_prevents_request(self) -> None:
        save_secret("gemini_api_key", SECRET, self.home)
        result = self.call(model="custom-model")
        self.assertEqual(result.failure, "unavailable")
        self.assertIn("prices", result.error)
        self.assertEqual(self.server.requests, [])
        self.adapter.cfg["prices"]["custom-model"] = [2.0, 8.0]
        result = self.call(model="custom-model")
        self.assertTrue(result.ok, result.error)
        self.assertGreater(result.usage["cost_usd"], 0)

    def test_success_request_shape_and_cost(self) -> None:
        save_secret("gemini_api_key", SECRET, self.home)
        self.assertEqual(self.adapter.status()["state"], "ok")
        self.assertTrue(self.adapter.inline_files and self.adapter.in_process and not self.adapter.resumable)
        result = self.call()
        self.assertTrue(result.ok, result.error)
        self.assertIn("cheapest_validation", result.structured)
        self.assertEqual(result.usage["input"], 2000)
        self.assertEqual(result.usage["cached"], 500)
        self.assertEqual(result.usage["output"], 500, "思考也按输出算")
        self.assertAlmostEqual(result.usage["cost_usd"], (2000 * 3 + 500 * 15) / 1e6)

        request = self.server.requests[0]
        self.assertEqual(request["path"], "/v1beta/interactions")
        headers = {k.lower(): v for k, v in request["headers"].items()}
        self.assertEqual(headers["x-goog-api-key"], SECRET)
        self.assertEqual(headers["api-revision"], API_REVISION)
        body = request["body"]
        self.assertIs(body["store"], False, "不让服务端留存")
        self.assertEqual(body["model"], "gemini-4-neon")
        self.assertEqual(body["system_instruction"], "职位：军师")
        self.assertEqual(body["input"], "# 你的原话\n做个导出")
        self.assertEqual(body["generation_config"]["thinking_level"], "high")
        self.assertEqual((body["response_format"]["type"], body["response_format"]["mime_type"]),
                         ("text", "application/json"))
        self.assertNotIn("title", body["response_format"]["schema"])
        self.assertNotIn("tools", body, "只做文字顾问，没有工具")
        self.assertNotIn("previous_interaction_id", body)
        blob = json.dumps(result.to_dict(), ensure_ascii=False) + json.dumps(self.events, ensure_ascii=False) \
            + json.dumps(body, ensure_ascii=False)
        self.assertNotIn(SECRET, blob, "密钥只在请求头里")

    def test_free_text_without_schema(self) -> None:
        save_secret("gemini_api_key", SECRET, self.home)
        result = self.call(schema="", effort="xhigh")
        self.assertTrue(result.ok)
        self.assertEqual(result.text, "（模拟）想到三个方向。")
        body = self.server.requests[0]["body"]
        self.assertNotIn("response_format", body)
        self.assertNotIn("thinking_level", body["generation_config"], "不认识的档位不传")

    def test_error_kinds(self) -> None:
        save_secret("gemini_api_key", SECRET, self.home)
        usage = {"total_input_tokens": 10, "total_output_tokens": 0}

        self.server.reply = (429, {"error": {"code": 429, "message": "Quota exceeded", "status": "RESOURCE_EXHAUSTED"}},
                             {"Retry-After": "30"})
        before = time.time()
        limited = self.call()
        self.assertEqual(limited.failure, "rate_limit")
        self.assertAlmostEqual(limited.reset_at - before, 30, delta=5)

        self.server.reply = (429, {"error": {"code": 429, "message": "slow down", "details": [{"retryDelay": "12s"}]}}, {})
        self.assertAlmostEqual(self.call().reset_at - time.time(), 12, delta=5)

        self.server.reply = (500, {"error": {"code": 500, "message": "internal"}}, {})
        self.assertEqual(self.call().failure, "crashed")

        self.server.reply = (200, {"status": "completed", "steps": [{"type": "thought"}], "usage": usage}, {})
        empty = self.call()
        self.assertEqual((empty.ok, empty.failure), (False, "empty"), "200 但没有内容也算没交回")

        self.server.reply = (200, {"status": "failed", "steps": [],
                                   "errors": [{"code": "x", "message": "blocked by safety filters"}]}, {})
        self.assertEqual(self.call().failure, "refusal")

        self.server.reply = (200, {"status": "incomplete", "usage": usage, "steps": [
            {"type": "model_output", "content": [{"type": "text", "text": "{\"summary\": \"半截"}]}]}, {})
        cut = self.call()
        self.assertEqual(cut.failure, "empty")
        self.assertIn("截断", cut.error)

        self.server.reply = (200, b"<html>gateway</html>", {})
        self.assertEqual(self.call().failure, "crashed")

        self.server.key = "another-key"
        self.server.reply = None
        denied = self.call()
        self.assertEqual(denied.failure, "auth")
        self.assertNotIn(SECRET, denied.error)

    def test_unreachable(self) -> None:
        save_secret("gemini_api_key", SECRET, self.home)
        adapter = GeminiApiAdapter(self.cfg(gemini={"base_url": "http://127.0.0.1:9"}), self.home)
        result = adapter.call(RunSpec(run_id="r", vendor="gemini", model="gemini-4-neon", prompt="x", timeout_s=10),
                              self.events.append, lambda: False)
        self.assertEqual((result.ok, result.failure), (False, "crashed"))
        self.assertIn("连不上", result.error)


# ====================================================================== 假 CLI 下的完整链路

class RealAdaptersChainTest(unittest.TestCase):
    """不是演示模式：内核经由三个真实适配器，驱动假 CLI 和假 Gemini 服务，走完整条链路。"""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="aag-chain-")).resolve()
        self.home = self.tmp / "home"
        self.repo = self.tmp / "repo"
        make_repo(self.repo)
        self.server = FakeGemini()
        self.k = Kernel(home=self.home, overrides={
            "vendors": {"claude": {"bin": FAKE_CLAUDE}, "codex": {"bin": FAKE_CODEX},
                        "gemini": {"base_url": self.server.url}},
            "guards": {"inbox_debounce_s": 0.05, "spawn_gap_s": 0.0}})
        save_secret("gemini_api_key", SECRET, self.home)
        self.k.invalidate_status()
        self.k.start()
        self.project = self.k.add_project(str(self.repo))

    def tearDown(self) -> None:
        try:
            self.k.stop()
            self.server.close()
        finally:
            shutil.rmtree(str(self.tmp), ignore_errors=True)

    def decision(self, tid: str, kind: str, timeout: float = 90) -> Dict[str, Any]:
        try:
            return wait_until(lambda: self.k.store.one(
                "SELECT * FROM decisions WHERE task_id=? AND kind=? AND state='open'", (tid, kind)), timeout,
                "出现待拍板 %s" % kind)
        except AssertionError:
            for row in self.k.store.q("SELECT kind, vendor, state, failure, substr(result_json,1,300) r FROM runs"):
                print("  运行", dict(row))
            for row in self.k.store.q("SELECT kind, title, state FROM decisions"):
                print("  待拍板", dict(row))
            for row in self.k.store.q("SELECT author, substr(body,1,120) b FROM messages"):
                print("  消息", dict(row))
            log = self.home / "kernel.log"
            print(log.read_text(encoding="utf-8")[-2000:] if log.exists() else "（没有 kernel.log）")
            raise

    def test_big_task_through_real_adapters(self) -> None:
        self.assertFalse(self.k.cfg.get("demo"))
        self.assertEqual([self.k.vendor_state(v)["state"] for v in ("claude", "codex", "gemini")], ["ok"] * 3)
        tid = self.k.create_task(self.project["id"], "给项目加导出功能，后端出接口，先出方案")["id"]

        plan = self.decision(tid, "plan")
        self.k.resolve_decision(plan["id"], {"answer": "approve"})
        merge = self.decision(tid, "merge", timeout=120)
        self.assertEqual(self.k.resolve_decision(merge["id"], {"answer": "merge"})["ok"], True)
        self.assertEqual(self.k.store.one("SELECT state FROM tasks WHERE id=?", (tid,))["state"], "merged")

        runs = self.k.store.q("SELECT * FROM runs ORDER BY created_at")
        self.assertTrue(all(r["failure"] == "" for r in runs), [(r["kind"], r["vendor"], r["failure"]) for r in runs])
        self.assertEqual({r["vendor"] for r in runs}, {"claude", "codex", "gemini"})
        hosts = [json.loads(r["argv_json"]) for r in runs if r["kind"] == "host"]
        self.assertIn("--session-id", hosts[0])
        self.assertEqual(value(hosts[0], "--permission-mode"), "dontAsk", "拍板前只读")
        self.assertTrue(all("--resume" in argv for argv in hosts[1:]), "之后的回合续接同一个会话")
        self.assertIn("acceptEdits", [value(argv, "--permission-mode") for argv in hosts[1:]])
        self.assertEqual(len({value(argv, "--resume") for argv in hosts[1:]} | {value(hosts[0], "--session-id")}), 1)

        dispatches = {d["id"]: d for d in self.k.store.q("SELECT * FROM dispatches WHERE task_id=?", (tid,))}
        by_mode: Dict[str, List[Dict[str, Any]]] = {}
        for d in dispatches.values():
            by_mode.setdefault(d["mode"], []).append(d)
        self.assertEqual([d["vendor"] for d in by_mode["propose"]], ["gemini"])
        self.assertEqual([d["vendor"] for d in by_mode["build"]], ["codex"])
        self.assertEqual(sorted(d["vendor"] for d in by_mode["review"]), ["claude", "codex"], "互相审，不自己审自己")
        build_run = [r for r in runs if r["dispatch_id"] == by_mode["build"][0]["id"]][0]
        self.assertEqual(value(json.loads(build_run["argv_json"]), "-s"), "workspace-write")
        for review in by_mode["review"]:
            argv = json.loads([r for r in runs if r["dispatch_id"] == review["id"]][0]["argv_json"])
            if review["vendor"] == "codex":
                self.assertEqual(value(argv, "-s"), "read-only")
            else:
                self.assertEqual(value(argv, "--tools"), "Read,Grep,Glob")

        # 军师只拿到原话和事实背景，请求不留存
        request = self.server.requests[0]["body"]
        self.assertIs(request["store"], False)
        self.assertIn("给项目加导出功能", request["input"])
        self.assertNotIn("【本回合要处理】", request["input"], "总调度的回合消息不能传给它")

        # 用量按名义执行端记账；只有按量计费的 Gemini 有估算花费
        usage = {row["vendor"]: row for row in self.k.store.q(
            "SELECT vendor, SUM(input_tokens) i, SUM(cost_usd) cost FROM usage GROUP BY vendor")}
        self.assertGreater(usage["gemini"]["cost"], 0)
        self.assertEqual(usage["claude"]["cost"], 0)
        self.assertGreater(usage["codex"]["i"], 0)

        # 主干上看得出每一笔是谁写的
        authors = git(str(self.repo), "log", "--format=%an")
        self.assertIn("后端工程师（codex/gpt-6.2-astra）", authors)
        self.assertIn("总调度（claude/opus）", authors)

        # 子进程环境：没有宿主的厂商变量；密钥没有落到任何地方
        for launch in self.home.glob("runs/*/launch.json"):
            env = json.loads(launch.read_text(encoding="utf-8"))["env"]
            bad = [k for k in env if k.startswith(("ANTHROPIC_", "OPENAI_", "GEMINI_", "GOOGLE_"))]
            self.assertEqual(bad, [], launch)
        leaks = []
        for path in self.home.rglob("*"):
            if path.is_file() and path.name != "secrets.json":
                try:
                    if SECRET.encode("utf-8") in path.read_bytes():
                        leaks.append(str(path))
                except OSError:
                    pass
        self.assertEqual(leaks, [], "密钥只应该在 secrets.json 里")

    def test_budget_stops_gemini_for_the_day(self) -> None:
        self.assertEqual(self.k.vendor_state("gemini")["state"], "ok")
        with self.k.store.tx() as tx:
            tx.x("INSERT INTO usage(ts, task_id, run_id, vendor, model, cost_usd) VALUES(?, 'T-0', 'r0', 'gemini', 'm', 2.5)",
                 (tx.now(),))
        state = self.k.vendor_state("gemini")
        self.assertEqual(state["state"], "cooling")
        self.assertIn("预算", state["detail"])
        self.assertGreater(state["until"], self.k.now())
        self.assertFalse(self.k.vendor_ok("gemini"))
        roles = self.k.roles()
        from aagent import roles as roles_mod
        self.assertIsNone(roles_mod.resolve_seat(roles["ideas"], self.k.cfg, vendor_ok=self.k.vendor_ok),
                          "军师只有 Gemini 一个席位，预算用完就不可用")
        self.k.update_settings({"vendors": {"gemini": {"daily_budget_usd": 10}}})
        self.assertEqual(self.k.vendor_state("gemini")["state"], "ok")

    def test_charged_empty_response_does_not_start_out_of_budget_rework(self):
        self.k.update_settings({"vendors": {"gemini": {"daily_budget_usd": 0.001}}})
        self.server.reply = (200, {"status": "completed", "steps": [], "usage": {"total_input_tokens": 2000}}, {})
        tid = self.k.create_task(self.project["id"], "@军师 想两个名字")["id"]
        failed = wait_until(lambda: self.k.store.one("SELECT * FROM dispatches WHERE task_id=? AND state='failed'",
                                                      (tid,)), what="返工因预算耗尽而结束")
        self.assertEqual(failed["rework"], 1)
        self.assertEqual(failed["failure"], "unavailable")
        self.assertEqual(len(self.server.requests), 1)
        self.assertEqual(self.k.store.val("SELECT COUNT(*) FROM runs WHERE state IN ('starting','running')"), 0)
        self.assertEqual(self.k.store.val("SELECT COUNT(*) FROM usage WHERE vendor='gemini'"), 1)


# ====================================================================== 连接：自动查找、登录状态、终端登录

def place(src: str, dst: Path) -> str:
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, str(dst))
    return str(dst)


class ConnectionTest(TmpCase):
    """自动查找只看假的家目录和假的 PATH，不会找到这台机器上真装着的程序。"""

    def setUp(self) -> None:
        super().setUp()
        self.fake_home = self.tmp / "user"
        self.path_dir = self.tmp / "path"
        self.path_dir.mkdir()
        self.apps = self.tmp / "Applications"

    def isolate(self, adapter: Any) -> Any:
        adapter.search_path = str(self.path_dir)
        adapter.search_home = self.fake_home
        adapter.app_dirs = [str(self.apps)]
        return adapter

    def bundle(self, version: str, src: str = FAKE_CLAUDE) -> str:
        return place(src, self.fake_home / "Library" / "Application Support" / "Claude" / "claude-code" / version
                     / "0a1b2c" / "claude.app" / "Contents" / "MacOS" / "claude")

    def test_claude_found_in_desktop_bundle_newest_first(self) -> None:
        adapter = self.isolate(ClaudeCodeAdapter(self.cfg(claude={}), self.home))
        status = adapter.status()
        self.assertEqual(status["state"], "missing")
        self.assertIn("没有找到 Claude Code", status["detail"])
        self.bundle("2.1.9")
        newest = self.bundle("2.1.10")
        self.assertEqual(adapter.binary(), newest, "按版本号比，不按字母")
        status = adapter.status()
        self.assertEqual(status["state"], "ok")
        self.assertEqual((status["source"], status["auto"], status["path"]), ("Claude 桌面端自带", True, newest))
        self.assertEqual(status["account"], "Claude 订阅（max）")

    def test_auto_skips_incompatible_install(self) -> None:
        old = place(FAKE_CLAUDE_OLD, self.path_dir / "claude")
        bundled = self.bundle("2.1.333")
        adapter = self.isolate(ClaudeCodeAdapter(self.cfg(claude={"bin": "claude"}), self.home))
        installs = adapter.installs()
        self.assertEqual([(i["path"], i["ok"]) for i in installs], [(old, False), (bundled, True)])
        self.assertEqual(adapter.binary(), bundled, "命令行版参数不齐时用桌面端自带的那份")
        pinned = self.isolate(ClaudeCodeAdapter(self.cfg(claude={"bin": old}), self.home))
        self.assertEqual(pinned.status()["state"], "missing", "指定了位置就只用那一个")
        self.assertEqual(pinned.status()["source"], "指定位置")
        gone = self.isolate(ClaudeCodeAdapter(self.cfg(claude={"bin": str(self.tmp / "nope")}), self.home))
        self.assertIn("指定的程序不存在", gone.status()["detail"])

    def test_each_path_location_can_supply_the_compatible_cli(self) -> None:
        second = self.tmp / "second"
        for cls, name, good in ((ClaudeCodeAdapter, "claude", FAKE_CLAUDE), (CodexAdapter, "codex", FAKE_CODEX)):
            with self.subTest(name=name):
                bad = place(FAKE_CLAUDE_OLD, self.path_dir / name)
                compatible = place(good, second / name)
                adapter = self.isolate(cls(self.cfg(), self.home))
                adapter.search_path = os.pathsep.join(map(str, (self.path_dir, second, second)))
                self.assertEqual([(x["path"], x["ok"]) for x in adapter.installs()],
                                 [(bad, False), (compatible, True)])
                self.assertEqual(adapter.binary(), compatible)

    def test_incompatible_desktop_update_falls_back_to_previous_bundle(self) -> None:
        previous = self.bundle("2.1.9")
        latest = self.bundle("2.1.10", FAKE_CLAUDE_OLD)
        adapter = self.isolate(ClaudeCodeAdapter(self.cfg(), self.home))
        self.assertEqual([item["path"] for item in adapter.installs()], [latest, previous])
        self.assertEqual(adapter.status()["path"], previous)

    def test_claude_login_states(self) -> None:
        binary = Path(place(FAKE_CLAUDE, self.tmp / "bin" / "claude"))
        marker = binary.with_name("claude-auth.json")
        adapter = ClaudeCodeAdapter(self.cfg(claude={"bin": str(binary)}), self.home)
        self.assertEqual(adapter.status()["state"], "ok")
        self.assertEqual(doctor.check_claude(adapter, True)["state"], "ok")
        marker.write_text(json.dumps({"loggedIn": False, "authMethod": "none"}))
        status = adapter.status()
        self.assertEqual((status["state"], status["account"]), ("unauthed", "未登录"))
        self.assertEqual(doctor.check_claude(adapter, True)["state"], "bad")
        marker.write_text(json.dumps({"loggedIn": True, "authMethod": "console", "subscriptionType": None}))
        self.assertEqual(adapter.status()["state"], "unauthed", "API key 登录按量计费，默认不用")
        self.assertIn("API key", adapter.status()["detail"])
        lenient = ClaudeCodeAdapter(self.cfg(claude={"bin": str(binary), "require_subscription": False}), self.home)
        self.assertEqual(lenient.status()["state"], "ok")
        marker.write_text("not json")
        self.assertEqual(adapter.status()["state"], "ok", "读不到登录状态不拦，运行时还有一道检查")
        self.assertEqual(doctor.check_claude(adapter, True)["state"], "warn")

    def test_codex_found_in_path_then_chatgpt_app(self) -> None:
        bundled = place(FAKE_CODEX, self.apps / "ChatGPT.app" / "Contents" / "Resources" / "codex-cli" / "bin" / "codex")
        adapter = self.isolate(CodexAdapter(self.cfg(codex={}), self.home))
        status = adapter.status()
        self.assertEqual((status["state"], status["source"], status["account"]), ("ok", "ChatGPT 桌面端自带", "ChatGPT 订阅"))
        self.assertEqual(status["path"], bundled)
        cli = place(FAKE_CODEX, self.path_dir / "codex")
        self.assertEqual([i["source"] for i in adapter.installs()], ["命令行版", "ChatGPT 桌面端自带"])
        self.assertEqual(adapter.binary(), cli)

    def test_login_argv_stays_in_adapters(self) -> None:
        claude = ClaudeCodeAdapter(self.cfg(claude={"bin": FAKE_CLAUDE}), self.home)
        codex = CodexAdapter(self.cfg(codex={"bin": FAKE_CODEX}), self.home)
        self.assertEqual(claude.login_argv("/x/claude"), ["/x/claude", "auth", "login"])
        self.assertEqual(codex.login_argv("/x/codex"), ["/x/codex", "login"])


class LoginScriptTest(TmpCase):
    def kernel(self, **over: Any) -> Kernel:
        overrides = {"vendors": {"claude": {"bin": FAKE_CLAUDE}, "codex": {"bin": FAKE_CODEX}}}
        overrides.update(over)
        k = Kernel(home=self.home, overrides=overrides)
        for vendor in ("claude", "codex"):
            adapter = k.adapters[vendor]
            adapter.search_home = self.tmp / "user"
            adapter.search_path = str(self.tmp / "path")
            adapter.app_dirs = []
        self.addCleanup(k.store.close)
        return k

    def test_open_login_writes_script_and_opens_terminal(self) -> None:
        from aagent.machine import Refused
        k = self.kernel()
        opened: List[Path] = []
        k.open_terminal = opened.append
        attempt = k.open_login("claude")
        self.assertEqual(len(opened), 1)
        script = opened[0]
        self.assertEqual(script, self.home / "login" / "claude" / (attempt + ".command"))
        self.assertEqual(os.stat(str(script)).st_mode & 0o777, 0o700)
        text = script.read_text(encoding="utf-8")
        self.assertIn("env -i ", text, "环境按白名单重建")
        self.assertIn("%s auth login" % FAKE_CLAUDE, text)
        self.assertNotIn("ANTHROPIC", text)
        k.open_login("codex")
        self.assertIn("%s login" % FAKE_CODEX, opened[1].read_text(encoding="utf-8"))
        with self.assertRaises(Refused):
            k.open_login("gemini")

    def test_relogin_waits_for_its_own_command_and_confirms_current_account(self) -> None:
        k = self.kernel()
        api = Api(k)
        opened = []
        k.open_terminal = opened.append
        self.assertTrue(k.vendor_probe("claude")["authenticated"])  # 先前的登录仍然有效
        first = api.handle("POST", "/api/vendors/claude/login", {}, {})["attempt"]
        second = api.handle("POST", "/api/vendors/claude/login", {}, {})["attempt"]
        poll = lambda attempt: api.handle("GET", "/api/vendors/claude/login/" + attempt, {}, {})["state"]
        self.assertEqual(poll(first), "expired")
        with mock.patch.object(k.adapters["claude"], "status", wraps=k.adapters["claude"].status) as probe:
            self.assertEqual(poll(second), "pending")
            self.assertEqual(probe.call_count, 0)
            subprocess.run([str(opened[-1])], check=True, stdout=subprocess.PIPE)
            self.assertEqual(poll(second), "succeeded")
            self.assertEqual(poll(second), "succeeded")
            self.assertEqual(probe.call_count, 1)

    def test_login_exit_code_and_unknown_identity_are_not_success(self) -> None:
        k = self.kernel()
        opened = []
        k.open_terminal = opened.append
        with mock.patch.object(k.adapters["claude"], "login_argv", return_value=["/usr/bin/false"]):
            failed = k.open_login("claude")
        self.assertEqual(subprocess.run([str(opened[-1])], stdout=subprocess.PIPE).returncode, 1)
        self.assertEqual(k.login_status("claude", failed)["state"], "failed")
        unknown = k.open_login("claude")
        subprocess.run([str(opened[-1])], stdout=subprocess.PIPE, check=True)
        with mock.patch.object(k.adapters["claude"], "login_info",
                               return_value={"known": False, "logged_in": False, "subscription": False, "plan": ""}):
            self.assertEqual(k.login_status("claude", unknown)["state"], "unconfirmed")

    def test_failed_terminal_launcher_is_reported_by_login_endpoint(self) -> None:
        from aagent.machine import Refused
        k = self.kernel()
        k.adapters["claude"].probe()
        with mock.patch("aagent.kernel.subprocess.run", side_effect=subprocess.CalledProcessError(1, "open")) as launch:
            with self.assertRaisesRegex(Refused, "打不开终端"):
                Api(k).handle("POST", "/api/vendors/claude/login", {}, {})
        self.assertEqual(launch.call_args.args[0][:3], ["/usr/bin/open", "-a", "Terminal"])
        self.assertTrue(launch.call_args.kwargs["check"])
        self.assertEqual(list((self.home / "login" / "claude").glob("*.command")), [])

    def test_refresh_recovers_both_timeout_and_cached_capability_failure(self) -> None:
        k = self.kernel()
        api = Api(k)
        a = k.adapters["claude"]
        with mock.patch.object(a, "inspect", side_effect=subprocess.TimeoutExpired("fake", 20)):
            self.assertEqual(k.vendor_probe("claude")["state"], "missing")
        with mock.patch.object(k.adapters["codex"], "status", side_effect=AssertionError("刷新了无关执行端")) as other:
            with mock.patch.object(a, "inspect", side_effect=lambda path, info: info.update(missing_flags=["--safe-mode"])):
                result = api.handle("POST", "/api/vendors/claude/refresh", {}, {})
                self.assertEqual(result["connection"]["state"], "missing")
            result = api.handle("POST", "/api/vendors/claude/refresh", {}, {})
            self.assertEqual(result["connection"]["state"], "ok")
            other.assert_not_called()

    def test_login_refused_when_nothing_found_or_demo(self) -> None:
        from aagent.machine import Refused
        k = self.kernel(vendors={"claude": {"bin": str(self.tmp / "nope")}})
        k.open_terminal = lambda path: self.fail("不该打开终端")
        with self.assertRaisesRegex(Refused, "指定的程序不存在"):
            k.open_login("claude")
        demo = Kernel(home=self.tmp / "demo", overrides={"demo": True})
        self.addCleanup(demo.store.close)
        demo.open_terminal = lambda path: self.fail("不该打开终端")
        with self.assertRaises(Refused):
            demo.open_login("claude")

    def test_bin_setting_shape(self) -> None:
        from aagent.kernel import clean_bin
        from aagent.machine import Refused
        for ok in ("", "  ", "claude", "/opt/claude", "~/bin/claude"):
            self.assertEqual(clean_bin(ok), ok.strip())
        for bad in ("bin/claude", "./claude", "/a\nb"):
            with self.assertRaises(Refused):
                clean_bin(bad)


# ====================================================================== 环境检查

class DoctorTest(TmpCase):
    def write_config(self, **vendors: Any) -> None:
        (self.home / "config.json").write_text(json.dumps({"vendors": vendors}), encoding="utf-8")

    def by_name(self, report: Dict[str, Any]) -> Dict[str, Dict[str, str]]:
        return {c["name"]: c for c in report["checks"]}

    def test_all_good_except_missing_key(self) -> None:
        self.write_config(claude={"bin": FAKE_CLAUDE}, codex={"bin": FAKE_CODEX})
        report = doctor.collect(str(self.home))
        checks = self.by_name(report)
        self.assertEqual(checks["Codex"]["state"], "ok")
        self.assertIn("ChatGPT 订阅", checks["Codex"]["detail"])
        self.assertIn("参数齐全", checks["Claude Code"]["detail"])
        self.assertEqual(checks["Gemini API"]["state"], "warn")
        self.assertNotEqual(report["state"], "bad")
        self.assertFalse((self.home / "aagent.db").exists(), "检查命令只看不动")

    def test_incompatible_cli_is_a_hard_stop(self) -> None:
        self.write_config(claude={"bin": FAKE_CLAUDE_OLD}, codex={"bin": str(self.tmp / "no-codex")})
        save_secret("gemini_api_key", SECRET, self.home)
        os.chmod(str(self.home / "secrets.json"), 0o644)
        report = doctor.collect(str(self.home))
        checks = self.by_name(report)
        self.assertEqual(report["state"], "bad")
        self.assertIn("--restricted", checks["Claude Code"]["detail"])
        self.assertEqual(checks["Codex"]["state"], "bad")
        self.assertEqual(checks["密钥文件"]["state"], "bad")
        self.assertEqual(checks["Gemini API"]["state"], "ok")
        self.assertNotIn(SECRET, json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    unittest.main()
