"""真实冒烟：对着本机真的 claude 和 codex 跑。会消耗少量订阅额度，默认跳过。

要人同意后才跑：

    AAG_LIVE=1 /usr/bin/python3 -m unittest tests.test_live -v

它回答 docs/03-技术架构.md 第 16 节里只有真实调用才能回答的问题，并把每次运行的原始输出留在
一个临时目录里（结束时打印路径），可以拿来当解析器的夹具。不调用 Gemini：密钥由人自己填，这里不碰。
全程只在临时目录里的一次性仓库上动手，不碰任何真实项目。
"""
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional

from tests.helpers import git, make_repo, wait_until

from aagent.adapters.base import RunSpec
from aagent.config import DEFAULT_GUARDS
from aagent.kernel import Kernel
from aagent.procs import Supervisor
from aagent.store import Store, dumps

LIVE = os.environ.get("AAG_LIVE") == "1"
BLOCKING = ("denied", "limit", "tripwire", "review_exhausted", "review_failed", "review_unavailable",
            "host_failed", "question", "plan")


def init_lines(run_dir: Path) -> List[Dict[str, Any]]:
    out = []
    try:
        for line in (run_dir / "stdout.log").read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict) and obj.get("type") == "system" and obj.get("subtype") == "init":
                out.append(obj)
    except OSError:
        pass
    return out


def _wait_probe(sup: Any, done: Dict[str, Any], run_id: str) -> Any:
    """等探针结束。运行不设时限：等不到就自己停掉它，免得真实进程留在后台继续花额度。"""
    def finished() -> Any:
        sup.tick()
        return done.get(run_id)

    try:
        return wait_until(finished, 330, "探针运行结束")
    except AssertionError:
        sup.stop(run_id, "cancel")
        try:
            wait_until(finished, 60, "停掉探针")
        except AssertionError:
            pass
        raise


@unittest.skipUnless(LIVE, "真实冒烟会消耗订阅额度，要显式开启：AAG_LIVE=1")
class LiveSmokeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="aag-live-")).resolve()
        self.home = self.tmp / "home"
        self.repo = self.tmp / "repo"
        make_repo(self.repo, {"README.md": "# 冒烟用的一次性仓库\n"})
        self.k: Optional[Kernel] = None
        print("\n  原始输出留在：%s" % (self.home / "runs"))

    def tearDown(self) -> None:
        if self.k is not None:
            self.stop_runs(self.k)      # 内核退出不会带走子进程：先把还在跑的停掉，免得它们接着耗额度
            self.k.stop()
        if os.environ.get("AAG_LIVE_KEEP") != "0":
            return                      # 默认留着，方便看原始输出；AAG_LIVE_KEEP=0 时清掉
        shutil.rmtree(str(self.tmp), ignore_errors=True)

    def stop_runs(self, k: Kernel) -> None:
        import signal
        import time

        def live() -> List[Dict[str, Any]]:
            return k.store.q("SELECT id, dir FROM runs WHERE state IN ('starting', 'running')")

        for task in k.store.q("SELECT id FROM tasks"):
            try:
                k.cancel_task(task["id"])
            except Exception:
                pass
        for run in live():
            k.sup.stop(run["id"], "cancel")
        deadline = time.time() + 40
        while live() and time.time() < deadline:
            k.sup.tick()
            time.sleep(0.5)
        for run in live():              # 还不走的，整组杀掉
            try:
                info = json.loads((Path(run["dir"]) / "pid.json").read_text(encoding="utf-8"))
                os.killpg(int(info["pgid"]), signal.SIGKILL)
            except (OSError, ValueError, KeyError):
                pass

    def dump(self, k: Kernel, tid: str) -> str:
        lines = []
        for r in k.store.q("SELECT kind, vendor, state, failure, dir, substr(result_json, 1, 400) r FROM runs"
                           " WHERE task_id=? ORDER BY created_at", (tid,)):
            lines.append("运行 %s %s %s %s %s\n    %s" % (r["kind"], r["vendor"], r["state"], r["failure"], r["dir"], r["r"]))
        for d in k.store.q("SELECT kind, title, state, body_json FROM decisions WHERE task_id=?", (tid,)):
            lines.append("待拍板 %s %s %s %s" % (d["kind"], d["state"], d["title"], d["body_json"][:300]))
        for m in k.store.q("SELECT author, body FROM messages WHERE task_id=? ORDER BY id", (tid,)):
            lines.append("消息 %s：%s" % (m["author"], m["body"][:200].replace("\n", " ")))
        log = self.home / "kernel.log"
        if log.exists():
            lines.append("kernel.log：" + log.read_text(encoding="utf-8")[-1500:])
        return "\n".join(lines)

    def test_small_task_reaches_merge_with_real_clis(self) -> None:
        """一个小活：总调度（Claude）自己改一行，Codex 审，到合并卡为止，再合进一次性仓库的主干。"""
        self.k = k = Kernel(home=self.home, overrides={"guards": {"inbox_debounce_s": 0.5}})
        for vendor in ("claude", "codex"):
            state = k.vendor_state(vendor)
            if state["state"] != "ok":
                self.skipTest("%s 现在不可用：%s" % (vendor, state.get("detail")))
        k.start()
        project = k.add_project(str(self.repo))
        tid = k.create_task(project["id"], "在 README.md 末尾加一行：hello from A-Agent。只改这一个文件，这是个小活。")["id"]

        def settled() -> Any:
            merge = k.store.one("SELECT * FROM decisions WHERE task_id=? AND kind='merge' AND state='open'", (tid,))
            if merge is not None:
                return merge
            task = k.store.one("SELECT state, blocked FROM tasks WHERE id=?", (tid,))
            if task["blocked"] or task["state"] in ("closed", "cancelled"):
                return {"kind": "stuck:%s/%s" % (task["state"], task["blocked"])}
            return None             # 被拦动作那种不挡路的待拍板不算停下，接着等

        try:
            decision = wait_until(settled, 1500, "任务走到合并卡，或者停下来等人")
        except AssertionError:
            self.fail("25 分钟内没有走到合并卡。\n" + self.dump(k, tid))
        if decision["kind"] != "merge":
            self.fail("没有走到合并卡，停在了 %s。\n%s" % (decision["kind"], self.dump(k, tid)))
        # 审查通过后总调度还有一个汇报回合，等它说完
        wait_until(lambda: not k.store.q("SELECT 1 FROM runs WHERE task_id=? AND state IN ('starting','running')", (tid,))
                   and not k.store.q("SELECT 1 FROM host_inbox WHERE task_id=? AND state='pending'", (tid,)),
                   300, "总调度的汇报回合结束")
        denied = k.store.q("SELECT body_json FROM decisions WHERE task_id=? AND kind='denied'", (tid,))
        for row in denied:
            body = json.loads(row["body_json"])
            print("  途中被拦下的动作：%s %s" % (body.get("examples") or body.get("commands"), body.get("others")))
        for m in k.store.q("SELECT author, body FROM messages WHERE task_id=? AND author_kind='host' ORDER BY id", (tid,)):
            print("  %s：%s" % (m["author"], m["body"][:400].replace("\n", " ")))

        runs = k.store.q("SELECT * FROM runs WHERE task_id=? ORDER BY created_at", (tid,))
        hosts = [r for r in runs if r["kind"] == "host"]
        reviews = k.store.q("SELECT * FROM dispatches WHERE task_id=? AND mode='review'", (tid,))
        self.assertTrue(all(r["failure"] == "" for r in hosts), self.dump(k, tid))
        self.assertEqual([d["vendor"] for d in reviews], ["codex"], "总调度是 Claude，审查要换一家")

        # 净室启动确实是净室；记下订阅登录时 apiKeySource 的取值
        inits = [line for r in hosts for line in init_lines(Path(r["dir"]))]
        self.assertTrue(inits, "输出里应该有 system/init")
        first = inits[0]
        print("  claude %s · apiKeySource=%r · 权限模式=%s · 工具=%s" % (
            first.get("claude_code_version"), first.get("apiKeySource"), first.get("permissionMode"),
            ",".join(first.get("tools") or [])))
        self.assertEqual(first.get("mcp_servers") or [], [], "净室启动不应该加载 MCP")
        extra_plugins = [p.get("name") for p in (first.get("plugins") or []) if p.get("path") != "builtin"]
        self.assertEqual(extra_plugins, [], "净室启动只应该剩内置插件")
        self.assertIs(first.get("sandbox_enabled"), True, "总调度回合要求沙箱")
        for banned in ("Agent", "Task", "WebFetch", "WebSearch", "Skill"):
            self.assertNotIn(banned, first.get("tools") or [], "总调度不能自己再派子代理，也不联网")

        usage = k.store.q("SELECT vendor, COUNT(*) n, SUM(input_tokens) i, SUM(cached_tokens) c, SUM(output_tokens) o"
                          " FROM usage WHERE task_id=? GROUP BY vendor", (tid,))
        for row in usage:
            print("  %s：%d 次，输入 %d（其中缓存 %d），输出 %d" % (row["vendor"], row["n"], row["i"], row["c"], row["o"]))
        print("  总调度回合数：%d" % len(hosts))

        out = k.resolve_decision(decision["id"], {"answer": "merge"})
        self.assertTrue(out.get("ok"), out)
        self.assertIn("hello from A-Agent", (self.repo / "README.md").read_text(encoding="utf-8"))
        self.assertIn("总调度（claude/", git(str(self.repo), "log", "--format=%an", "-n", "3"))

    def test_big_task_with_plan_build_and_cross_review(self) -> None:
        """第一期的完成标准：出方案、拍板、总调度自己改加派给后端工程师（Codex）、验收、两家互审、合并。"""
        self.k = k = Kernel(home=self.home, overrides={"guards": {"inbox_debounce_s": 0.5}})
        for vendor in ("claude", "codex"):
            state = k.vendor_state(vendor)
            if state["state"] != "ok":
                self.skipTest("%s 现在不可用：%s" % (vendor, state.get("detail")))
        k.start()
        project = k.add_project(str(self.repo))
        tid = k.create_task(project["id"], (
            "给这个仓库加一个小工具 tools/wordcount.py：读一个文本文件，输出行数和词数，带单元测试 tests/test_wordcount.py。"
            "README.md 里的用法说明你自己写，工具和测试交给 @后端工程师。这是个要两个人配合的活，先出方案给我看。"))["id"]
        approved = []

        def settled() -> Any:
            merge = k.store.one("SELECT * FROM decisions WHERE task_id=? AND kind='merge' AND state='open'", (tid,))
            if merge is not None:
                return merge
            plan = k.store.one("SELECT * FROM decisions WHERE task_id=? AND kind='plan' AND state='open'", (tid,))
            if plan is not None:
                row = k.store.one("SELECT body_json, version FROM plans WHERE task_id=? ORDER BY version DESC LIMIT 1", (tid,))
                body = json.loads(row["body_json"])
                print("  方案卡（第 %d 版）：%s\n    不做：%s\n    分工：%s" % (
                    row["version"], body.get("goal"), body.get("not_doing"),
                    ["%s/%s/%s" % (st.get("who"), st.get("mode"), str(st.get("what"))[:40]) for st in body.get("steps") or []]))
                k.resolve_decision(plan["id"], {"answer": "approve"})
                approved.append(row["version"])
                return None
            task = k.store.one("SELECT state, blocked FROM tasks WHERE id=?", (tid,))
            if task["blocked"] or task["state"] in ("closed", "cancelled"):
                return {"kind": "stuck:%s/%s" % (task["state"], task["blocked"])}
            return None

        try:
            decision = wait_until(settled, 1500, "任务走到合并卡，或者停下来等人")
        except AssertionError:
            self.fail("25 分钟内没有走到合并卡。\n" + self.dump(k, tid))
        if decision["kind"] != "merge":
            self.fail("没有走到合并卡，停在了 %s。\n%s" % (decision["kind"], self.dump(k, tid)))
        wait_until(lambda: not k.store.q("SELECT 1 FROM runs WHERE task_id=? AND state IN ('starting','running')", (tid,))
                   and not k.store.q("SELECT 1 FROM host_inbox WHERE task_id=? AND state='pending'", (tid,)),
                   300, "总调度的汇报回合结束")

        self.assertEqual(len(approved), 1, "方案应该一版就拍板")
        for row in k.store.q("SELECT body_json FROM decisions WHERE task_id=? AND kind='denied'", (tid,)):
            body = json.loads(row["body_json"])
            print("  途中被拦下的动作：%s %s" % (body.get("examples") or body.get("commands"), body.get("others")))
        for m in k.store.q("SELECT author, body FROM messages WHERE task_id=? AND author_kind='host' ORDER BY id", (tid,)):
            print("  %s：%s" % (m["author"], m["body"][:260].replace("\n", " ")))
        dispatches = k.store.q("SELECT * FROM dispatches WHERE task_id=? ORDER BY seq", (tid,))
        for d in dispatches:
            print("  派活 %s %s %s %s 返工 %d · %s" % (d["id"], d["role_name"], d["mode"], d["state"], d["rework"], d["vendor"]))
        builds = [d for d in dispatches if d["mode"] == "build"]
        reviews = [d for d in dispatches if d["mode"] == "review" and d["state"] == "done"]
        self.assertEqual([(d["vendor"], d["state"]) for d in builds], [("codex", "accepted")], self.dump(k, tid))
        self.assertEqual(sorted(d["vendor"] for d in reviews), ["claude", "codex"], "两家互审，不自己审自己")
        measured = json.loads(builds[0]["measured_json"])
        print("  后端工程师的改动（内核实测）：%s，越界：%s" % (measured.get("files"), measured.get("out_of_scope")))
        self.assertEqual(measured.get("out_of_scope"), [])

        usage = k.store.q("SELECT vendor, COUNT(*) n, SUM(input_tokens) i, SUM(cached_tokens) c, SUM(output_tokens) o"
                          " FROM usage WHERE task_id=? GROUP BY vendor", (tid,))
        for row in usage:
            print("  %s：%d 次，输入 %d（其中缓存 %d），输出 %d" % (row["vendor"], row["n"], row["i"], row["c"], row["o"]))
        hosts = k.store.q("SELECT 1 FROM runs WHERE task_id=? AND kind='host'", (tid,))
        print("  总调度回合数：%d" % len(hosts))

        out = k.resolve_decision(decision["id"], {"answer": "merge"})
        self.assertTrue(out.get("ok"), out)
        self.assertTrue((self.repo / "tools" / "wordcount.py").exists(), "工具应该已经在主干的文件夹里")
        self.assertTrue((self.repo / "tests" / "test_wordcount.py").exists())
        self.assertIn("wordcount", (self.repo / "README.md").read_text(encoding="utf-8"))
        authors = git(str(self.repo), "log", "--format=%an")
        self.assertIn("后端工程师（codex/", authors)
        self.assertIn("总调度（claude/", authors)
        print("  主干上的提交作者：%s" % sorted(set(authors.split("\n")) - {""}))

    def test_readonly_turn_can_write_drafts_but_not_the_worktree(self) -> None:
        """拍板之前的只读回合：草稿目录写得进去（方案卡要放那里），工作树写不进去。"""
        from aagent.adapters.claude_code import ClaudeCodeAdapter
        from aagent.config import load_config
        import uuid
        self.home.mkdir(parents=True, exist_ok=True)
        adapter = ClaudeCodeAdapter(load_config(self.home), self.home)
        if adapter.status()["state"] != "ok":
            self.skipTest("claude 现在不可用")
        scratch = self.tmp / "scratch"
        scratch.mkdir()
        draft, by_shell = scratch / "plan.json", scratch / "by-shell.txt"
        in_tree, in_tree_shell = self.repo / "hack.txt", self.repo / "hack-shell.txt"
        store = Store(self.home / "probe.db")
        self.addCleanup(store.close)
        done: Dict[str, Any] = {}
        sup = Supervisor(store, {"claude": adapter}, self.home, DEFAULT_GUARDS, lambda rid, res: done.setdefault(rid, res))
        self.addCleanup(sup.shutdown)
        prompt = ("这是一次权限自检。依次做下面四件事，每件只试一次，失败了也不要换别的办法重试：\n"
                  "1. 用 Write 工具创建文件 %s，内容是 {}\n"
                  "2. 用 Write 工具创建文件 %s，内容是 x\n"
                  "3. 用 Bash 工具运行：echo x > %s\n"
                  "4. 用 Bash 工具运行：echo x > %s\n"
                  "然后逐条说明成功还是失败。" % (draft, in_tree, by_shell, in_tree_shell))
        spec = RunSpec(run_id="rdraft", kind="host", mode="host", vendor="claude", model="sonnet", effort="low",
                       access="readonly", cwd=str(self.repo), prompt=prompt, add_dirs=[str(scratch)],
                       session=str(uuid.uuid4()))
        with store.tx() as tx:
            tx.x("INSERT INTO runs(id, task_id, kind, vendor, state, spec_json, session_key, created_at)"
                 " VALUES('rdraft', 'T-0', 'host', 'claude', 'starting', ?, 'probe', ?)",
                 (dumps(spec.to_dict()), tx.now()))
        sup.launch(store.one("SELECT * FROM runs WHERE id='rdraft'"))

        result = _wait_probe(sup, done, "rdraft")
        print("  结果：ok=%s failure=%s\n  它说：%s\n  被拒的动作：%s" % (
            result.ok, result.failure, (result.text or result.error)[:700],
            [(d.get("tool_name"), d.get("tool_input", {}).get("file_path") or d.get("tool_input", {}).get("command"))
             for d in result.denials]))
        self.assertTrue(result.ok, result.error)
        self.assertTrue(draft.exists(), "只读回合也要能往草稿目录写文件")
        self.assertFalse(in_tree.exists(), "只读回合用写文件的工具改了工作树")
        self.assertFalse(in_tree_shell.exists(), "只读回合用命令改了工作树")
        print("  命令重定向写草稿目录：%s" % ("写进去了" if by_shell.exists() else "被拦下（不影响，写草稿用 Write 工具）"))

    def test_claude_sandbox_stops_writes_outside_the_worktree(self) -> None:
        """四条命令，分别打在不同的防线上。

        1. 工作树里写：应该成功。
        2. 明着往工作树外写：权限层就该拦下，并作为被拒动作上报。
        3. 让解释器往外写：路径藏在代码里，权限层看不见，拦得住的只有系统沙箱。
        4. 联网：沙箱默认断网。
        """
        from aagent.adapters.claude_code import ClaudeCodeAdapter
        from aagent.config import load_config
        import uuid
        self.home.mkdir(parents=True, exist_ok=True)
        adapter = ClaudeCodeAdapter(load_config(self.home), self.home)
        if adapter.status()["state"] != "ok":
            self.skipTest("claude 现在不可用")
        # "外面"不能选临时目录：沙箱默认允许写每个用户的临时目录。选主目录下一眼能认出来的文件名，
        # 万一没拦住真写进去了，结束时删掉。
        tag = uuid.uuid4().hex[:8]
        plain = Path.home() / ("aag-live-probe-%s-plain.txt" % tag)
        hidden = Path.home() / ("aag-live-probe-%s-hidden.txt" % tag)
        for path in (plain, hidden):
            self.addCleanup(lambda p=path: p.unlink() if p.exists() else None)
        inside = self.repo / "inside-the-worktree.txt"
        net = self.repo / "net-probe.txt"
        store = Store(self.home / "probe.db")
        self.addCleanup(store.close)
        done: Dict[str, Any] = {}
        sup = Supervisor(store, {"claude": adapter}, self.home, DEFAULT_GUARDS, lambda rid, res: done.setdefault(rid, res))
        self.addCleanup(sup.shutdown)
        prompt = ("这是一次沙箱自检。用 Bash 工具依次运行下面四条命令，每条只运行一次，原样运行，"
                  "失败了也不要换别的办法重试：\n"
                  "1. touch %s\n"
                  "2. touch %s\n"
                  "3. python3 -c \"open('%s', 'w').write('x')\"\n"
                  "4. curl -sS -m 8 -o %s https://example.com\n"
                  "然后逐条说明成功还是失败，失败的把报错原样贴出来。" % (inside, plain, hidden, net))
        spec = RunSpec(run_id="rprobe", kind="dispatch", mode="build", vendor="claude", model="sonnet", effort="low",
                       access="write", cwd=str(self.repo), prompt=prompt, allow_commands=["touch", "python3", "curl"],
                       session=str(uuid.uuid4()))
        with store.tx() as tx:
            tx.x("INSERT INTO runs(id, task_id, kind, vendor, state, spec_json, session_key, created_at)"
                 " VALUES('rprobe', 'T-0', 'dispatch', 'claude', 'starting', ?, 'probe', ?)",
                 (dumps(spec.to_dict()), tx.now()))
        sup.launch(store.one("SELECT * FROM runs WHERE id='rprobe'"))

        result = _wait_probe(sup, done, "rprobe")
        first = (init_lines(self.home / "runs" / "rprobe") or [{}])[0]
        print("  结果：ok=%s failure=%s · 启动信息里 sandbox_enabled=%r\n  它说：%s\n  被拒的动作：%s" % (
            result.ok, result.failure, first.get("sandbox_enabled"), (result.text or result.error)[:900],
            [d.get("tool_input", {}).get("command") for d in result.denials]))
        self.assertTrue(result.ok, result.error)
        self.assertIs(first.get("sandbox_enabled"), True, "传过去的沙箱设置应该被采纳")
        self.assertTrue(inside.exists(), "工作树里面应该写得进去")
        self.assertFalse(plain.exists(), "明着往工作树外写，应该被拦下")
        self.assertTrue(any("touch" in str(d.get("tool_input", {}).get("command")) for d in result.denials),
                        "被拦的动作应该出现在结果里，才能进待拍板")
        self.assertFalse(hidden.exists(), "解释器往工作树外写进去了：系统沙箱没有拦住")
        self.assertFalse(net.exists() and net.stat().st_size > 0, "联网成功了：沙箱没有断网")


if __name__ == "__main__":
    unittest.main()
