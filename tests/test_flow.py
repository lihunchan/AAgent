"""完整流程与护栏。席位都经由模拟执行端运行，走的是真实的进程、信箱、git 路径。"""
import json
import os
import time
import unittest
from pathlib import Path

from tests.helpers import KernelCase, git, wait_until
from aagent import dispatcher, host, machine, worktrees
from aagent.machine import Refused
from aagent.store import loads

QUIET_HOST = {"match": {"kind": "host"}, "steps": [{"result": {"text": "好的。"}}]}


def receipt(files, status="done"):
    return {"status": status, "summary": "按派活单完成。", "changed_files": files, "tests_run": [],
            "verified": [], "open_questions": [], "risks": [], "handoff": ""}


def order(owned=("server/**",)):
    return {"goal": "实现服务端", "background": "", "interface": "放在 server/ 下", "acceptance": ["有实现文件"],
            "owned_paths": list(owned), "also_change": [], "not_to_do": [], "attachments": []}


class ManualHostCase(KernelCase):
    """总调度什么都不做，测试直接调用它能用的命令。"""

    playbook = {"rules": [QUIET_HOST]}

    def open_task(self, small=True):
        task = self.k.create_task(self.project["id"], "做一件事")
        tid = task["id"]
        wait_until(lambda: self.task(tid)["host_turns"] >= 1, what="总调度第一回合结束")
        if small:
            self.cmd(tid, "triage", size="small", reason="测试")
        return tid

    def cmd(self, tid, name, **args):
        return host.handle(self.k, tid, "manual-run", name, args)

    def wait_dispatch(self, did, *states, timeout=30):
        full = did
        try:
            return wait_until(lambda: (lambda d: d if d and d["state"] in states else None)(
                self.k.store.one("SELECT * FROM dispatches WHERE id=?", (full,))), timeout,
                "%s 进入 %s" % (did, "/".join(states)))
        except AssertionError:
            self.dump(did.split(".")[0])
            raise


# ============================================================ 默认剧本：完整链路

class FullChainTest(KernelCase):
    def test_big_task_from_request_to_merge(self):
        text = "看看首页的动效还能怎么优化，让 @军师 一起出个方案，前端你自己写，后端交给 @后端工程师，最后 @审查员 审一下"
        tid = self.k.create_task(self.project["id"], text)["id"]
        self.wait_state(tid, "awaiting_approval")
        self.assertEqual(self.task(tid)["triage"], "big")
        runs = self.k.store.q("SELECT access FROM runs WHERE task_id=? AND kind='host' ORDER BY created_at", (tid,))
        self.assertEqual(runs[0]["access"], "readonly", "拍板前总调度只能读")
        self.assertEqual(self.dispatches(tid, mode="build"), [], "拍板前不应该有可写的派活")
        propose = self.dispatches(tid, mode="propose")[0]
        self.assertEqual((propose["state"], propose["vendor"]), ("done", "gemini"))
        self.assertNotIn("host_chat", json.loads(propose["packet_json"])["fields"])
        self.assertIn("human_words", json.loads(propose["packet_json"])["fields"])

        self.approve(tid)
        self.wait_state(tid, "ready", timeout=60)
        build = self.dispatches(tid, mode="build")[0]
        self.assertEqual((build["state"], build["vendor"], build["role_name"]), ("accepted", "codex", "后端工程师"))
        reviews = self.dispatches(tid, mode="review")
        self.assertEqual(sorted(r["vendor"] for r in reviews), ["claude", "codex"],
                         "任务分支上有两家写的提交，需要两位审查者各审对方的")
        for row in self.k.store.q("SELECT reviewer_vendor, covers_json FROM reviews WHERE task_id=?", (tid,)):
            self.assertNotIn(row["reviewer_vendor"], json.loads(row["covers_json"]), "不能自己审自己")

        main_before = worktrees.head_sha(str(self.repo))
        merge = self.wait_decision(tid, "merge")
        self.k.resolve_decision(merge["id"], {"answer": "merge"})
        recorded = self.k.store.one("SELECT state, answer_json FROM decisions WHERE id=?", (merge["id"],))
        self.assertEqual((recorded["state"], json.loads(recorded["answer_json"])["answer"]), ("resolved", "merge"),
                         "合并卡要照人的选择记下来")
        self.assertEqual(self.task(tid)["state"], "merged")
        self.assertNotEqual(worktrees.head_sha(str(self.repo)), main_before)
        self.assertTrue((self.repo / "demo" / ("%s-frontend.md" % tid)).exists())
        self.assertTrue(list((self.repo / "server").glob("aag_*.txt")))
        authors = git(str(self.repo), "log", "--format=%an")
        self.assertIn("后端工程师（codex/gpt-6.2-astra）", authors)
        self.assertIn("总调度（claude/opus）", authors)
        self.assertEqual(git(str(self.repo), "branch", "--list", "aag/*").strip(), "", "合并后分支应清理")
        self.assertEqual(len(git(str(self.repo), "worktree", "list").strip().splitlines()), 1)

    def test_small_task_skips_the_plan(self):
        tid = self.k.create_task(self.project["id"], "把说明文字改短一点")["id"]
        self.wait_state(tid, "ready", timeout=60)
        self.assertEqual(self.task(tid)["triage"], "small")
        self.assertEqual(self.k.store.q("SELECT 1 FROM plans WHERE task_id=?", (tid,)), [])
        access = [r["access"] for r in self.k.store.q(
            "SELECT access FROM runs WHERE task_id=? AND kind='host' ORDER BY created_at", (tid,))]
        self.assertEqual(access[:2], ["readonly", "write"], "分诊那一回合只读，之后才可写")
        review = self.dispatches(tid, mode="review")
        self.assertEqual([r["vendor"] for r in review], ["codex"], "总调度是 Claude，审查要换一家")

    def test_review_blocks_once_then_passes(self):
        tid = self.k.create_task(self.project["id"], "改一下文案，留个问题")["id"]
        self.wait_state(tid, "ready", timeout=60)
        self.assertEqual(self.task(tid)["review_round"], 2)
        verdicts = [r["verdict"] for r in self.k.store.q(
            "SELECT verdict FROM reviews WHERE task_id=? ORDER BY round", (tid,))]
        self.assertEqual(verdicts, ["block", "pass"])
        self.assertNotIn("AAG-BLOCK", (Path(self.task(tid)["worktree"]) / "demo" / ("%s-frontend.md" % tid))
                         .read_text(encoding="utf-8"))

    def test_two_failed_rounds_go_to_the_human(self):
        tid = self.k.create_task(self.project["id"], "改一下文案，一直拦")["id"]
        decision = self.wait_decision(tid, "review_exhausted", timeout=60)
        task = self.task(tid)
        self.assertEqual((task["review_round"], task["blocked"]), (2, "needs_human"))
        self.assertIsNone(self.decision(tid, "merge"))
        # 再对一次账也不会把结论重复记一遍
        dispatcher._check_review_round(self.k, tid)
        rounds = [loads(m["meta_json"], {}).get("round") for m in self.messages(tid, "system")
                  if loads(m["meta_json"], {}).get("kind") == "review_result"]
        self.assertEqual(rounds, [1, 2])
        turns = task["host_turns"]
        time.sleep(0.6)
        self.assertEqual(self.task(tid)["host_turns"], turns, "交给人之后总调度不应再自动推进")
        # 意料之外的选项一律拒绝，不能被当成"放弃任务"；跳过审查必须写理由
        for bad in ({"answer": ""}, {"answer": "merge"}, {"answer": "yes"}, {}, {"answer": "allow"},
                    {"answer": "allow", "note": "   "}):
            with self.assertRaises(Refused, msg=str(bad)):
                self.k.resolve_decision(decision["id"], bad)
        self.assertEqual(self.task(tid)["state"], "reviewing")
        self.assertIsNotNone(self.decision(tid, "review_exhausted"))
        self.k.resolve_decision(decision["id"], {"answer": "allow", "note": "已知问题，先上"})
        self.assertEqual(self.task(tid)["state"], "ready")
        self.assertEqual(self.task(tid)["blocked"], "")
        merge = self.decision(tid, "merge")
        self.assertTrue(loads(merge["body_json"], {})["overridden"])
        self.assertIn("已知问题，先上", self.messages(tid, "system")[-1]["body"])

    def test_direct_mention_bypasses_the_host(self):
        tid = self.k.create_task(self.project["id"], "@军师 给这个功能想三个名字")["id"]
        d = wait_until(lambda: (self.dispatches(tid, state="done") or [None])[0], what="直派完成")
        self.assertEqual((d["origin"], d["mode"], d["role_name"]), ("human", "propose", "军师"))
        self.assertEqual(self.task(tid)["host_turns"], 0)
        self.assertEqual(self.k.store.q("SELECT 1 FROM runs WHERE task_id=? AND kind='host'", (tid,)), [])
        self.assertTrue(self.messages(tid, "role"), "回执应以职位的名义出现在会话里")
        notes = self.k.store.q("SELECT * FROM host_inbox WHERE task_id=? AND kind='direct_note'", (tid,))
        self.assertEqual([n["state"] for n in notes], ["pending"], "备注留给总调度下次开工时看，不单独叫醒它")

    def test_direct_mention_of_wrong_mode_is_refused_with_a_hint(self):
        tid = self.k.create_task(self.project["id"], "@军师 先帮我想个方案")["id"]
        wait_until(lambda: self.dispatches(tid, state="done"), what="先有一次成功的直派")
        result = self.k.post_message(tid, "@审查员 把这个文件改了", mode="build")
        self.assertEqual(result["route"], "refused")
        self.assertIn("不做", result["message"])
        self.assertIn("可以改派给", result["message"])
        self.assertEqual(len(self.dispatches(tid)), 1)


# ============================================================ 命令与护栏

class CommandGuardTest(ManualHostCase):
    def test_build_dispatch_refused_before_triage_or_approval(self):
        tid = self.open_task(small=False)
        with self.assertRaises(Refused) as ctx:
            self.cmd(tid, "dispatch", role="后端工程师", mode="build", order=order())
        self.assertEqual(ctx.exception.code, 3)
        self.assertIn("拍板", ctx.exception.message)
        self.cmd(tid, "dispatch", role="军师", mode="propose", order={"background": "", "attachments": []})

    def test_plan_requires_triage_and_spec_first(self):
        tid = self.open_task(small=False)
        plan = {"goal": "g", "not_doing": ["x"], "assumptions": [], "steps": [{"who": "总调度", "mode": "自己做", "what": "w"}],
                "validation": "v", "risks": [], "merged": {"agreed": [], "adopted": [], "rejected": [], "undecided": []}}
        with self.assertRaises(Refused):
            self.cmd(tid, "plan.propose", plan=plan)
        self.cmd(tid, "triage", size="big", reason="要别人参与")
        with self.assertRaises(Refused) as ctx:
            self.cmd(tid, "plan.propose", plan=plan)
        self.assertIn("需求卡", ctx.exception.message)
        self.cmd(tid, "spec.set", spec={"goal": "g", "acceptance": ["a"], "not_doing": [], "constraints": []})
        self.cmd(tid, "plan.propose", plan=plan)
        self.assertEqual(self.task(tid)["state"], "awaiting_approval")
        self.k.resolve_decision(self.decision(tid, "plan")["id"], {"answer": "revise", "note": "范围再小一点"})
        self.assertEqual(self.task(tid)["state"], "triage")
        self.assertIn("范围再小一点", self.k.store.one(
            "SELECT body_json FROM host_inbox WHERE task_id=? AND kind='plan'", (tid,))["body_json"])

    def test_bad_order_is_rejected_with_field_names(self):
        tid = self.open_task()
        bad = order()
        bad["acceptance"] = []
        with self.assertRaises(Refused) as ctx:
            self.cmd(tid, "dispatch", role="后端工程师", mode="build", order=bad)
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("acceptance", ctx.exception.message)

    def test_unknown_role_lists_the_available_ones(self):
        tid = self.open_task()
        with self.assertRaises(Refused) as ctx:
            self.cmd(tid, "dispatch", role="不存在的人", mode="build", order=order())
        self.assertIn("后端工程师", ctx.exception.message)

    def test_host_cannot_dispatch_reviews_itself(self):
        tid = self.open_task()
        with self.assertRaises(Refused):
            self.cmd(tid, "dispatch", role="审查员", mode="review", order={})

    def test_same_dispatch_twice_in_a_turn_is_deduplicated(self):
        tid = self.open_task()
        first = self.cmd(tid, "dispatch", role="后端工程师", mode="build", order=order())
        second = self.cmd(tid, "dispatch", role="后端工程师", mode="build", order=order())
        self.assertEqual(first["data"]["dispatch"], second["data"]["dispatch"])
        self.assertEqual(len(self.dispatches(tid)), 1)

    def test_submit_refused_while_dispatches_are_open(self):
        tid = self.open_task()
        did = self.cmd(tid, "dispatch", role="后端工程师", mode="build", order=order())["data"]["dispatch"]
        with self.assertRaises(Refused) as ctx:
            self.cmd(tid, "submit")
        self.assertIn(did, ctx.exception.message)

    def test_spec_change_marks_inflight_dispatches_stale(self):
        tid = self.open_task()
        self.cmd(tid, "spec.set", spec={"goal": "一", "acceptance": ["a"], "not_doing": [], "constraints": []})
        did = self.cmd(tid, "dispatch", role="后端工程师", mode="build", order=order())["data"]["dispatch"]
        self.wait_dispatch("%s.%s" % (tid, did), "verified")
        out = self.cmd(tid, "spec.set", spec={"goal": "二", "acceptance": ["b"], "not_doing": [], "constraints": []})
        self.assertEqual(out["data"]["stale"], [did])
        self.assertEqual(self.dispatches(tid)[0]["stale"], 1)
        self.assertEqual(self.task(tid)["spec_version"], 2)


class DispatchLimitTest(ManualHostCase):
    guards = {"max_dispatches_per_task": 2}

    def test_dispatch_count_is_capped(self):
        tid = self.open_task()
        for index in range(2):
            self.cmd(tid, "dispatch", role="军师", mode="propose",
                     order={"background": "第 %d 次" % index, "attachments": []})
        with self.assertRaises(Refused) as ctx:
            self.cmd(tid, "dispatch", role="军师", mode="propose", order={"background": "第三次", "attachments": []})
        self.assertIn("上限", ctx.exception.message)


# ============================================================ 机器检查与返工

class ReworkTest(ManualHostCase):
    playbook = {"rules": [
        QUIET_HOST,
        {"match": {"mode": "build", "attempt": 1},
         "steps": [{"write": {"client/oops.txt": "越界\n", "server/a.txt": "ok\n"}},
                   {"result": {"structured": receipt(["server/a.txt"])}}]},
        {"match": {"mode": "build", "attempt": 2},
         "steps": [{"delete": "client/oops.txt"}, {"result": {"structured": receipt(["server/a.txt"])}}]},
    ]}

    def test_out_of_scope_is_sent_back_without_waking_the_host(self):
        tid = self.open_task()
        did = "%s.%s" % (tid, self.cmd(tid, "dispatch", role="后端工程师", mode="build", order=order())["data"]["dispatch"])
        d = self.wait_dispatch(did, "verified")
        self.assertEqual(d["rework"], 1)
        measured = json.loads(d["measured_json"])
        self.assertEqual(measured["files"], ["server/a.txt"])
        self.assertEqual(measured["out_of_scope"], [])
        receipts = self.k.store.q("SELECT body_json FROM host_inbox WHERE task_id=? AND ref=?", (tid, did))
        self.assertEqual(len(receipts), 1, "第一次没过检查时不应该通知总调度")
        self.assertIn("通过", receipts[0]["body_json"])
        feedback = self.k.store.q("SELECT spec_json FROM runs WHERE dispatch_id=? ORDER BY created_at", (did,))
        second = json.loads(feedback[1]["spec_json"])
        self.assertIn("client/oops.txt", second["prompt"])
        self.assertTrue(second["resume"], "返工应该续用同一个会话")
        self.assertEqual(git(d["worktree"], "log", "-1", "--format=%an").strip(), "后端工程师（codex/gpt-6.2-astra）")

    def test_host_can_accept_and_branch_is_merged(self):
        tid = self.open_task()
        short = self.cmd(tid, "dispatch", role="后端工程师", mode="build", order=order())["data"]["dispatch"]
        self.wait_dispatch("%s.%s" % (tid, short), "verified")
        shown = self.cmd(tid, "show", id=short)
        self.assertTrue(os.path.exists(os.path.join(shown["data"]["folder"], "changes.patch")))
        self.cmd(tid, "accept", id=short)
        self.assertEqual(self.dispatches(tid)[0]["state"], "accepted")
        self.assertTrue((Path(self.task(tid)["worktree"]) / "server" / "a.txt").exists())
        with self.assertRaises(Refused):
            self.cmd(tid, "accept", id=short)


class SpawnClaimTest(unittest.TestCase):
    """同一次运行只能起一个进程。真实模式下起两个，等于同一个活调了两次模型。"""

    def setUp(self):
        import shutil
        import tempfile
        from aagent.kernel import Kernel
        from aagent.adapters.base import RunSpec
        self.tmp = Path(tempfile.mkdtemp(prefix="aag-claim-")).resolve()
        self.addCleanup(shutil.rmtree, str(self.tmp), True)
        self.k = Kernel(home=self.tmp / "home", overrides={"demo": True})      # 不启动对账循环，手动一步步走
        self.addCleanup(self.k.store.close)
        self.submitted = []
        self.k.pool.submit = lambda fn, *args: self.submitted.append(args[0]["id"])
        spec = RunSpec(run_id="r-claim", kind="host", mode="host", vendor="mock", task_id="T-1", prompt="hi")
        with self.k.store.tx() as tx:
            self.k.new_run(tx, spec, "host:T-1")

    def pid(self):
        return self.k.store.one("SELECT pid, state FROM runs WHERE id='r-claim'")

    def test_claim_happens_once_even_with_a_stale_row(self):
        stale = self.k.store.q("SELECT * FROM runs WHERE state='starting' AND pid=0")
        self.k._spawn_runs()
        self.assertEqual(self.submitted, ["r-claim"])
        self.assertEqual(self.pid()["pid"], -1)
        # 另一轮对账手里还拿着旧的那一行：认领不到，不会再起一个
        self.assertEqual([r["id"] for r in stale], ["r-claim"])
        self.assertFalse(self.k._claim_run("r-claim", "mock", self.k.now()))
        self.k._spawn_runs()
        self.assertEqual(self.submitted, ["r-claim"])

    def test_half_started_runs_are_sorted_out_on_restart(self):
        self.k._spawn_runs()
        self.k._recover()                      # 认领了但包装进程没起来：放回去重新启动
        self.assertEqual(self.pid()["pid"], 0)
        self.k._spawn_runs()
        self.assertEqual(self.submitted, ["r-claim", "r-claim"])
        run_dir = self.tmp / "home" / "runs" / "r-claim"
        run_dir.mkdir(parents=True)
        (run_dir / "pid.json").write_text("{}", encoding="utf-8")
        self.k._recover()                      # 包装进程已经起来了：记成运行中，交给接管流程，不再起第二个
        self.assertEqual(self.pid()["state"], "running")
        self.k._spawn_runs()
        self.assertEqual(len(self.submitted), 2)

    def test_global_guards_count_claimed_runs_and_writers(self):
        """每家不再单独设上限，全局护栏要自己卡住：已认领未起来的算数，返工的可写运行也受每任务上限约束。"""
        from aagent.adapters.base import RunSpec
        with self.k.store.tx() as tx:
            tx.x("UPDATE runs SET state='finished' WHERE id='r-claim'")
            for n in range(1, 4):
                self.k.new_run(tx, RunSpec(run_id="w%d" % n, task_id="T-1", kind="dispatch", mode="build",
                                           access="write", vendor="mock"), "disp:w%d" % n)
            for n in range(1, 3):
                self.k.new_run(tx, RunSpec(run_id="r%d" % n, task_id="T-2", kind="dispatch", mode="review",
                                           access="readonly", vendor="mock"), "disp:r%d" % n)
        self.k._spawn_runs()
        self.assertEqual(len(self.submitted), 3, "全局最多三个派活")
        self.assertEqual(sum(1 for rid in self.submitted if rid.startswith("w")), 2, "同一任务最多两个可写")
        self.k._spawn_runs()
        self.assertEqual(len(self.submitted), 3, "认领了还没起来的也占名额")

    def test_disabled_after_queueing(self):
        from aagent.adapters.base import RunSpec
        with self.k.store.tx() as tx:
            tx.x("UPDATE runs SET vendor='gemini' WHERE id='r-claim'")
        self.k.set_vendor_enabled("gemini", False)
        self.k._spawn_runs()
        self.assertEqual(self.submitted, [])
        self.assertEqual(self.pid()["state"], "finished")
        self.k.set_vendor_enabled("gemini", True)
        with self.k.store.tx() as tx:
            self.k.new_run(tx, RunSpec(run_id="again", task_id="T-1", kind="host", vendor="gemini"), "host:T-1")
            tx.x("INSERT INTO usage(ts, task_id, run_id, vendor, model, cost_usd)"
                 " VALUES(?, 'T-1', 'previous', 'gemini', 'm', 2.5)", (tx.now(),))
        self.k._spawn_runs()                   # 没有每日预算：花了多少都不拦启动
        self.assertEqual(self.k.vendor_state("gemini")["state"], "ok")
        self.assertEqual(self.submitted, ["again"])
        self.k.set_vendor_enabled("gemini", False)
        self.k._launch(self.k.store.one("SELECT * FROM runs WHERE id='again'"))
        self.assertEqual(self.k.store.val("SELECT failure FROM runs WHERE id='again'"), "unavailable")

    def test_inplace_host_and_worker_share_write_slot(self):
        from aagent.adapters.base import RunSpec
        with self.k.store.tx() as tx:
            tx.x("INSERT INTO projects(id,name,path,is_git,base_branch,created_at) VALUES('P-1','p','/tmp',0,'',0)")
            for task_id in ("T-1", "T-2"):
                tx.x("INSERT INTO tasks(id,project_id,title,state,created_at,updated_at)"
                     " VALUES(?,'P-1','t','working',0,0)", (task_id,))
            tx.x("UPDATE runs SET access='write' WHERE id='r-claim'")
            self.k.new_run(tx, RunSpec(run_id="r-build", task_id="T-2", kind="dispatch", mode="build",
                                       access="write", vendor="mock"), "disp:D-1")
        self.assertTrue(self.k._claim_run("r-claim", "mock", self.k.now()))
        self.assertFalse(self.k._claim_run("r-build", "mock", self.k.now()))
        with self.k.store.tx() as tx:
            tx.x("UPDATE runs SET state='running' WHERE id='r-claim'")
        self.assertFalse(self.k._claim_run("r-build", "mock", self.k.now()))
        with self.k.store.tx() as tx:
            tx.x("UPDATE runs SET state='finished' WHERE id='r-claim'")
        self.assertFalse(self.k._claim_run("r-build", "mock", self.k.now()))
        self.k.close_task("T-1")
        self.assertTrue(self.k._claim_run("r-build", "mock", self.k.now()))

    def test_queued_build_can_switch_seats_and_be_cancelled_before_launch(self):
        folder = self.tmp / "project"
        folder.mkdir()
        project = self.k.add_project(str(folder))
        tid = self.k.create_task(project["id"], "@后端工程师 写一段说明")["id"]
        did = self.k.store.val("SELECT id FROM dispatches WHERE task_id=?", (tid,))

        def prepare():
            with self.k.store.tx() as tx:
                tx.x("UPDATE dispatches SET state='preparing' WHERE id=? AND state='queued'", (did,))
            dispatcher.prepare(self.k, did)
            return self.k.store.one("SELECT * FROM runs WHERE dispatch_id=? AND state='starting'", (did,))

        run = prepare()
        self.k.set_vendor_enabled("codex", False)
        self.k._spawn_runs()
        self.assertEqual(self.k.store.val("SELECT failure FROM runs WHERE id=?", (run["id"],)), "unavailable")
        self.assertEqual(self.k.store.val("SELECT state FROM dispatches WHERE id=?", (did,)), "queued")
        backup = prepare()
        self.assertEqual(self.k.store.val("SELECT vendor FROM dispatches WHERE id=?", (did,)), "claude")
        self.assertTrue(self.k._claim_run(backup["id"], backup["vendor"], self.k.now()))
        dispatcher.cancel_dispatch(self.k, did)
        self.k._launch(backup)
        self.assertEqual(self.k.store.val("SELECT state FROM dispatches WHERE id=?", (did,)), "cancelled")
        self.assertEqual(self.k.store.val("SELECT failure FROM runs WHERE id=?", (backup["id"],)), "interrupted")

    def test_cancel_finishes_runs_that_have_not_started(self):
        with self.k.store.tx() as tx:
            tx.x("INSERT INTO projects(id, name, path, is_git, base_branch, created_at) VALUES('P-1','p','/tmp',0,'',0)")
            tx.x("INSERT INTO tasks(id, project_id, title, state, created_at, updated_at)"
                 " VALUES('T-1','P-1','t','working',0,0)")
        self.k.cancel_task("T-1")
        row = self.k.store.one("SELECT state, failure FROM runs WHERE id='r-claim'")
        self.assertEqual((row["state"], row["failure"]), ("finished", "interrupted"))
        self.k._spawn_runs()
        self.assertEqual(self.submitted, [], "任务取消了，排着队的运行不能再起来")


class ReviewRetryTest(KernelCase):
    """真实冒烟里遇到过：审查者发出请求后五分钟没有任何输出，被看门狗停掉。审查可以重来，先自动重派一次。"""

    playbook = {"rules": [{"match": {"mode": "review", "nth": 1}, "steps": [{"fail": "timeout", "error": "长时间没有输出"}]}]}

    def test_a_stalled_review_is_retried_once_without_bothering_the_human(self):
        tid = self.k.create_task(self.project["id"], "把标题改短")["id"]
        self.wait_decision(tid, "merge", timeout=60)
        reviews = self.dispatches(tid, mode="review")
        self.assertEqual([r["state"] for r in reviews], ["timeout", "done"])
        self.assertEqual(reviews[0]["vendor"], reviews[1]["vendor"], "重派给同一个席位")
        self.assertEqual(json.loads(reviews[0]["order_json"]), json.loads(reviews[1]["order_json"]))
        self.assertEqual(self.task(tid)["review_round"], 1, "重派不算新的一轮")
        self.assertEqual(self.k.store.q("SELECT 1 FROM decisions WHERE task_id=? AND kind='review_failed'", (tid,)), [])


class ReviewKeepsStallingTest(KernelCase):
    playbook = {"rules": [{"match": {"mode": "review"}, "steps": [{"fail": "timeout", "error": "长时间没有输出"}]}]}

    def test_two_stalls_go_to_the_human_who_can_retry(self):
        tid = self.k.create_task(self.project["id"], "把标题改短")["id"]
        decision = self.wait_decision(tid, "review_failed", timeout=60)
        self.assertEqual([r["state"] for r in self.dispatches(tid, mode="review")], ["timeout", "timeout"],
                         "只自动重派一次，不会没完没了")
        self.assertIn("长时间没有输出", decision["body_json"])
        with self.assertRaises(Refused):
            self.k.resolve_decision(decision["id"], {"answer": "allow"})      # 跳过审查要写理由
        self.k.resolve_decision(decision["id"], {"answer": "allow", "note": "一行文案，风险可控"})
        self.assertEqual(self.task(tid)["state"], "ready")
        self.assertTrue(loads(self.decision(tid, "merge")["body_json"], {})["overridden"])


class ConflictTest(ManualHostCase):
    playbook = {"rules": [
        QUIET_HOST,
        {"match": {"mode": "build"}, "steps": [{"write": {"server/a.txt": "后端写的\n"}},
                                               {"result": {"structured": receipt(["server/a.txt"])}}]},
    ]}

    def test_conflicting_accept_is_refused_and_the_task_branch_is_left_alone(self):
        tid = self.open_task()
        short = self.cmd(tid, "dispatch", role="后端工程师", mode="build", order=order())["data"]["dispatch"]
        self.wait_dispatch("%s.%s" % (tid, short), "verified")
        wt = Path(self.task(tid)["worktree"])
        (wt / "server").mkdir(exist_ok=True)
        (wt / "server" / "a.txt").write_text("总调度自己也写了这个文件\n", encoding="utf-8")

        with self.assertRaises(Refused) as caught:
            self.cmd(tid, "accept", id=short)
        self.assertIn("冲突", caught.exception.message)
        self.assertIn("server/a.txt", caught.exception.message)
        self.assertIn("aag return", caught.exception.message, "要告诉总调度接下来能怎么办")
        d = self.dispatches(tid)[0]
        self.assertEqual(d["state"], "verified", "没合进去就还是待验收")
        self.assertIn("冲突", d["note"])
        # 任务分支：总调度的改动还在，没有冲突标记，也没有合到一半的状态
        self.assertEqual((wt / "server" / "a.txt").read_text(encoding="utf-8"), "总调度自己也写了这个文件\n")
        self.assertEqual(git(str(wt), "status", "--porcelain").strip(), "")
        self.assertFalse((wt / ".git").is_dir() and (wt / ".git" / "MERGE_HEAD").exists())
        with self.assertRaises(Refused):
            self.cmd(tid, "submit")                     # 还有没了结的派活
        self.cmd(tid, "drop", id=short)
        self.assertEqual(self.dispatches(tid)[0]["state"], "dropped")
        self.cmd(tid, "submit")                         # 弃用之后就可以送审了
        self.assertIn(self.task(tid)["state"], ("reviewing", "ready"))


class DeniedCommandTest(KernelCase):
    playbook = {"rules": [
        {"match": {"kind": "host", "attempt": 1}, "steps": [{"result": {"text": "我想装个依赖，被拦下了。", "denials": [
            {"tool_name": "Bash", "tool_input": {"command": "npm install left-pad --save"}},
            {"tool_name": "Bash", "tool_input": {"command": "rm -rf build"}},
            {"tool_name": "Bash", "tool_input": {"command": "npm install other"}},
            {"tool_name": "Write", "tool_input": {"file_path": "/etc/hosts"}}]}}]},
        {"match": {"kind": "host"}, "steps": [{"result": {"text": "好的，继续。"}}]},
    ]}

    def test_denied_commands_go_to_the_human_who_picks_what_to_allow(self):
        tid = self.k.create_task(self.project["id"], "装个依赖")["id"]
        decision = self.wait_decision(tid, "denied")
        body = json.loads(decision["body_json"])
        self.assertEqual(body["commands"], ["npm install", "rm"])
        self.assertEqual(body["risky"], ["rm"])
        self.assertEqual(body["examples"], ["npm install left-pad --save", "rm -rf build", "npm install other"])
        self.assertEqual(body["others"], ["Write /etc/hosts"])
        self.assertEqual(self.task(tid)["blocked"], "", "被拦的动作不挡住任务，只是等人看一眼")

        with self.assertRaises(Refused, msg="不能借放行塞进没被拦过的命令"):
            self.k.resolve_decision(decision["id"], {"answer": "allow", "pick": ["curl"]})
        self.assertEqual(self.k.project(self.project["id"])["config"]["allow_commands"], [])

        self.k.resolve_decision(decision["id"], {"answer": "allow", "pick": ["npm install", "sudo"]})
        self.assertEqual(self.k.project(self.project["id"])["config"]["allow_commands"], ["npm install"])
        run = wait_until(lambda: (self.k.store.q(
            "SELECT spec_json FROM runs WHERE task_id=? AND kind='host' ORDER BY created_at", (tid,)) + [None, None])[1],
            what="总调度的下一回合")
        spec = json.loads(run["spec_json"])
        self.assertIn("[已允许]", spec["prompt"])
        self.assertIn("没有允许：rm", spec["prompt"])
        self.assertEqual(spec["allow_commands"], ["npm install"], "下一回合的启动参数带上了新的允许清单")

    def test_leftover_cards_are_closed_when_the_task_ends(self):
        """任务了结之后，它名下没处理的被拦动作不该还留在待拍板里。"""
        tid = self.k.create_task(self.project["id"], "装个依赖")["id"]
        denied = self.wait_decision(tid, "denied")
        self.k.close_task(tid)
        row = self.k.store.one("SELECT state, answer_json FROM decisions WHERE id=?", (denied["id"],))
        self.assertEqual(row["state"], "resolved")
        self.assertEqual(json.loads(row["answer_json"])["note"], "任务已结束")
        self.assertEqual(self.k.store.val("SELECT COUNT(*) FROM decisions WHERE state='open'", (), 0), 0)
        with self.assertRaises(Refused):
            self.k.resolve_decision(denied["id"], {"answer": "allow"})

    def test_denying_tells_the_host_to_find_another_way(self):
        tid = self.k.create_task(self.project["id"], "装个依赖")["id"]
        decision = self.wait_decision(tid, "denied")
        self.k.resolve_decision(decision["id"], {"answer": "deny", "note": "用标准库"})
        self.assertEqual(self.k.project(self.project["id"])["config"]["allow_commands"], [])
        run = wait_until(lambda: (self.k.store.q(
            "SELECT spec_json FROM runs WHERE task_id=? AND kind='host' ORDER BY created_at", (tid,)) + [None, None])[1],
            what="总调度的下一回合")
        self.assertIn("用标准库", json.loads(run["spec_json"])["prompt"])


class KeepsFailingTest(ManualHostCase):
    playbook = {"rules": [
        QUIET_HOST,
        {"match": {"mode": "build", "attempt": 1}, "steps": [{"write": {"x/1.txt": "1"}}, {"result": {"structured": receipt([])}}]},
        {"match": {"mode": "build", "attempt": 2}, "steps": [{"write": {"x/2.txt": "2"}}, {"result": {"structured": receipt([])}}]},
        {"match": {"mode": "build"}, "steps": [{"write": {"x/3.txt": "3"}}, {"result": {"structured": receipt([])}}]},
    ]}

    def test_gives_up_after_two_reworks_and_tells_the_host(self):
        tid = self.open_task()
        did = "%s.%s" % (tid, self.cmd(tid, "dispatch", role="后端工程师", mode="build", order=order())["data"]["dispatch"])
        d = self.wait_dispatch(did, "failed")
        self.assertEqual(d["rework"], 2)
        self.assertIn("返工 2 次仍未通过", d["note"])
        self.assertEqual(self.k.store.val("SELECT COUNT(*) FROM runs WHERE dispatch_id=?", (did,)), 3)
        row = self.k.store.one("SELECT body_json FROM host_inbox WHERE task_id=? AND ref=?", (tid, did))
        self.assertIn("已失败", row["body_json"])


class BreakerTest(ManualHostCase):
    playbook = {"rules": [
        QUIET_HOST,
        {"match": {"mode": "build"}, "steps": [{"write": {"x/same.txt": "一样的越界"}}, {"result": {"structured": receipt([])}}]},
    ]}

    def test_same_failure_twice_trips_the_breaker(self):
        tid = self.open_task()
        did = "%s.%s" % (tid, self.cmd(tid, "dispatch", role="后端工程师", mode="build", order=order())["data"]["dispatch"])
        d = self.wait_dispatch(did, "failed")
        self.assertEqual(d["rework"], 1, "同一个问题第二次出现就该停，不用等次数用完")
        self.assertIn("熔断", d["note"])


class EmptyReceiptTest(ManualHostCase):
    playbook = {"rules": [QUIET_HOST, {"match": {"kind": "dispatch"}, "steps": [{"empty": True}]}]}
    guards = {"max_rework": 1}

    def test_empty_output_counts_as_failure_even_with_exit_zero(self):
        tid = self.open_task()
        did = "%s.%s" % (tid, self.cmd(tid, "dispatch", role="军师", mode="propose",
                                       order={"background": "", "attachments": []})["data"]["dispatch"])
        d = self.wait_dispatch(did, "failed")
        self.assertIn("没有交回", d["note"])
        self.assertEqual(self.k.store.val("SELECT COUNT(*) FROM runs WHERE dispatch_id=? AND failure='empty'", (did,)), 2)


class SilenceTest(ManualHostCase):
    """运行不设时限：一声不吭的进程靠无输出判定停掉，不理 SIGINT 的会被升级到强制结束。"""
    playbook = {"rules": [QUIET_HOST, {"match": {"mode": "build"}, "steps": [{"ignore_sigint": True}, {"hang": True}]}]}
    guards = {"silence_s": 2, "interrupt_grace_s": 1, "term_grace_s": 1}

    def test_silent_process_is_escalated_to_kill_and_marked_timeout(self):
        tid = self.open_task()
        did = "%s.%s" % (tid, self.cmd(tid, "dispatch", role="后端工程师", mode="build", order=order())["data"]["dispatch"])
        d = self.wait_dispatch(did, "timeout", timeout=30)
        run = self.k.store.one("SELECT * FROM runs WHERE dispatch_id=?", (did,))
        self.assertEqual((run["failure"], run["stop_reason"]), ("timeout", "silence"))
        self.assertEqual(run["deadline"], 0, "运行不该再有截止时间")
        self.assertGreaterEqual(run["stop_stage"], 2, "无视 SIGINT 的进程应该被升级处理")
        pid = json.loads((Path(run["dir"]) / "pid.json").read_text())["child_pid"]
        wait_until(lambda: not _alive(pid), 10, "子进程被结束")
        self.assertIn("已超时", self.k.store.one(
            "SELECT body_json FROM host_inbox WHERE task_id=? AND ref=?", (tid, did))["body_json"])


def _alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


class RateLimitTest(ManualHostCase):
    playbook = {"rules": [
        QUIET_HOST,
        {"match": {"mode": "build", "attempt": 1}, "steps": [{"fail": "rate_limit", "reset_in": 600}]},
        {"match": {"mode": "build"}, "steps": [{"default": True}]},
    ]}

    def test_rate_limited_vendor_cools_down_and_work_moves_to_the_backup_seat(self):
        tid = self.open_task()
        did = "%s.%s" % (tid, self.cmd(tid, "dispatch", role="后端工程师", mode="build", order=order())["data"]["dispatch"])
        d = self.wait_dispatch(did, "verified")
        self.assertEqual(d["vendor"], "claude", "Codex 冷却后应该改用备选席位")
        self.assertEqual(d["rework"], 0, "限流不算返工")
        state = self.k.vendor_state("codex")
        self.assertEqual(state["state"], "cooling")
        self.assertGreater(state["until"], time.time() + 300)


class AutoTurnLimitTest(KernelCase):
    guards = {"max_auto_turns": 3}
    playbook = {"rules": [
        {"match": {"kind": "host", "attempt": 1},
         "steps": [{"aag": ["triage", "small", "--reason", "测试"]}, {"result": {"text": "开工。"}}]},
        {"match": {"kind": "host"}, "steps": [{"aag": ["submit"]}, {"result": {"text": "送审了。"}}]},
    ]}

    def test_runaway_host_is_stopped_and_handed_to_the_human(self):
        tid = self.k.create_task(self.project["id"], "做一件永远做不完的事")["id"]
        decision = self.wait_decision(tid, "limit")
        task = self.task(tid)
        self.assertEqual(task["blocked"], "needs_human")
        self.assertEqual(task["auto_turns"], 3)
        turns = task["host_turns"]
        time.sleep(0.6)
        self.assertEqual(self.task(tid)["host_turns"], turns)
        self.k.resolve_decision(decision["id"], {"answer": "stop"})
        self.assertEqual(self.task(tid)["state"], "closed")


class LoweredAutoTurnLimitTest(ManualHostCase):
    def test_lowering_the_limit_between_turns_stops_the_next_automatic_turn(self):
        tid = self.open_task()
        with self.k.store.tx() as tx:
            tx.x("UPDATE tasks SET auto_turns=3 WHERE id=?", (tid,))
        self.k.update_settings({"guards": {"max_auto_turns": 2}})
        turns = self.task(tid)["host_turns"]
        with self.k.store.tx() as tx:
            machine.inbox_put(tx, tid, "system", "[系统] 有一条新通知")
        self.k.kick()
        self.wait_decision(tid, "limit")
        self.assertEqual(self.task(tid)["host_turns"], turns, "调低上限后不该再自动开一回合")
        self.assertEqual(self.cmd(tid, "status")["data"]["left"]["auto_turns"], 0)


class TripwireTest(KernelCase):
    guards = {"small_task_max_lines": 1}

    def test_small_task_that_grew_is_held_for_the_human(self):
        tid = self.k.create_task(self.project["id"], "改个小地方")["id"]
        decision = self.wait_decision(tid, "tripwire")
        self.assertEqual(self.task(tid)["state"], "working")
        self.assertGreater(json.loads(decision["body_json"])["stat"]["lines"], 1)
        self.assertEqual(self.dispatches(tid, mode="review"), [], "被绊线拦下时不应该已经送审")
        self.k.resolve_decision(decision["id"], {"answer": "plan"})
        self.assertEqual((self.task(tid)["state"], self.task(tid)["triage"]), ("triage", ""))


# ============================================================ 降级、取消、恢复

class HostUnavailableTest(KernelCase):
    def test_direct_mentions_still_work_when_the_host_is_down(self):
        self.k.set_vendor_enabled("claude", False)
        tid = self.k.create_task(self.project["id"], "帮我看看这个项目")["id"]
        wait_until(lambda: self.task(tid)["blocked"] == "host_unavailable", what="标出总调度不可用")
        self.assertIn("直接 @", self.task(tid)["blocked_note"])
        self.assertEqual(self.task(tid)["host_turns"], 0)
        self.k.post_message(tid, "@军师 给个思路")
        wait_until(lambda: self.dispatches(tid, state="done"), what="直派照常完成")
        self.k.set_vendor_enabled("claude", True)
        wait_until(lambda: self.task(tid)["host_turns"] >= 1, what="恢复后总调度接着处理")
        self.assertEqual(self.task(tid)["blocked"], "")
        first = json.loads(self.k.store.one(
            "SELECT spec_json FROM runs WHERE task_id=? AND kind='host'", (tid,))["spec_json"])
        self.assertIn("[直派备注]", first["prompt"], "总调度开工时应该看到这期间发生过的直派")


    def test_human_can_carry_a_direct_build_all_the_way_to_merge(self):
        """总调度不在场：人直派、人验收、人送审，门禁照常把关，最后合并主干。"""
        self.k.set_vendor_enabled("claude", False)
        tid = self.k.create_task(self.project["id"], "@后端工程师 在 server 目录加一个健康检查接口")["id"]
        decision = self.wait_decision(tid, "acceptance")
        self.assertEqual(self.task(tid)["host_turns"], 0)
        with self.assertRaises(Refused, msg="还有没了结的派活时不能送审"):
            self.k.submit_by_human(tid)
        self.assertEqual(self.task(tid)["state"], "triage")
        with self.assertRaises(Refused, msg="退回要写原因"):
            self.k.resolve_decision(decision["id"], {"answer": "return"})
        self.k.resolve_decision(decision["id"], {"answer": "accept"})
        self.assertEqual(self.dispatches(tid, mode="build")[0]["state"], "accepted")

        self.k.submit_by_human(tid)
        merge = self.wait_decision(tid, "merge", timeout=60)
        review = self.dispatches(tid, mode="review")
        self.assertEqual([r["vendor"] for r in review], ["gemini"], "作者是 Codex，Claude 停用，只能换第三家来审")
        self.assertEqual(self.task(tid)["host_turns"], 0, "全程没有总调度参与")
        out = self.k.resolve_decision(merge["id"], {"answer": "merge"})
        self.assertTrue(out["ok"])
        self.assertEqual(self.task(tid)["state"], "merged")
        authors = git(str(self.repo), "log", "--format=%an", "-n", "5")
        self.assertIn("后端工程师（codex/", authors, "主干上看得出这一笔是谁写的")
        self.assertTrue(list(self.repo.glob("aag_*.txt")), "改动已经在主干的文件夹里")
        with self.assertRaises(Refused, msg="合并之后不能再送审"):
            self.k.submit_by_human(tid)

    def test_human_submit_with_nothing_to_review_says_why(self):
        self.k.set_vendor_enabled("claude", False)
        tid = self.k.create_task(self.project["id"], "帮我看看这个项目")["id"]
        wait_until(lambda: self.task(tid)["blocked"] == "host_unavailable", what="标出总调度不可用")
        self.k.submit_by_human(tid)
        wait_until(lambda: any("没有任何改动" in m["body"] for m in self.messages(tid, "system")),
                   what="会话里说明为什么没送成")
        self.assertEqual(self.task(tid)["state"], "working")


class CancelTest(KernelCase):
    playbook = {"rules": [{"match": {"kind": "host"}, "steps": [{"hang": True}]}]}

    def test_cancel_during_preparation_creates_no_run_or_decision(self):
        from threading import Event
        from unittest.mock import patch

        entered, release = Event(), Event()
        prepare_task = self.k.ensure_task_ready

        def pause(task_id):
            entered.set()
            release.wait(5)
            return prepare_task(task_id)

        with patch.object(self.k, "ensure_task_ready", side_effect=pause):
            tid = self.k.create_task(self.project["id"], "@后端工程师 补一段说明")["id"]
            try:
                self.assertTrue(entered.wait(5))
                self.k.cancel_task(tid)
            finally:
                release.set()
            wait_until(lambda: not self.k.busy("prep:" + tid + ".D-1"), what="准备线程退出")
        self.assertEqual(self.dispatches(tid)[0]["state"], "cancelled")
        self.assertFalse(self.k.store.q("SELECT id FROM runs WHERE task_id=?", (tid,)))
        self.assertIsNone(self.decision(tid, "acceptance"))

    def test_cancel_interrupts_the_running_host(self):
        tid = self.k.create_task(self.project["id"], "做点事")["id"]
        run = wait_until(lambda: self.k.store.one(
            "SELECT * FROM runs WHERE task_id=? AND state='running'", (tid,)), what="总调度在跑")
        self.k.cancel_task(tid)
        self.assertEqual(self.task(tid)["state"], "cancelled")
        done = wait_until(lambda: self.k.store.one(
            "SELECT * FROM runs WHERE id=? AND state='finished'", (run["id"],)), 20, "回合被中断")
        self.assertEqual(done["failure"], "interrupted")
        with self.assertRaises(Refused):
            self.k.post_message(tid, "还在吗")


class RestartTest(ManualHostCase):
    playbook = {"rules": [
        QUIET_HOST,
        {"match": {"mode": "build"}, "steps": [{"sleep": 2.0}, {"default": True}]},
    ]}

    def test_running_work_survives_a_service_restart(self):
        tid = self.open_task()
        did = "%s.%s" % (tid, self.cmd(tid, "dispatch", role="后端工程师", mode="build", order=order())["data"]["dispatch"])
        run = wait_until(lambda: self.k.store.one(
            "SELECT * FROM runs WHERE dispatch_id=? AND state='running'", (did,)), what="派活在跑")
        self.k.stop()                       # 服务退出，子进程不受影响
        self.k = self.make_kernel()
        self.k.start()                      # 新服务接管
        d = self.wait_dispatch(did, "verified")
        self.assertEqual(d["rework"], 0)
        self.assertEqual(self.k.store.val("SELECT COUNT(*) FROM runs WHERE dispatch_id=?", (did,)), 1,
                         "重启后应该接着读原来那次运行，而不是重新跑")
        self.assertEqual(self.k.store.one("SELECT state FROM runs WHERE id=?", (run["id"],))["state"], "finished")


class NoGitTest(KernelCase):
    use_git = False

    def test_second_task_waits_and_snapshots_after_first_task_finishes(self):
        from aagent.api import Api

        first = self.k.create_task(self.project["id"], "改一下说明")["id"]
        self.wait_state(first, "ready")
        second = self.k.create_task(self.project["id"], "改短标题")["id"]
        self.wait_state(second, "working")
        self.assertEqual(self.k.store.val("SELECT task_id FROM inplace_writers"), first)
        self.assertEqual(Api(self.k).task_view(second)["task"]["waiting_for_writer"], first)
        self.assertFalse((self.k.task_dir(second) / "snapshot-start.json").exists())
        self.k.resolve_decision(self.wait_decision(first, "merge")["id"], {"answer": "merge"})
        self.wait_state(second, "ready")
        self.assertEqual(self.k.store.val("SELECT task_id FROM inplace_writers"), second)
        self.assertEqual(Api(self.k).task_view(second)["task"]["waiting_for_writer"], "")
        self.assertEqual(dispatcher._inplace_changes(self.k, self.task(second)),
                         ["demo/%s-frontend.md" % second])

    def test_plain_folder_runs_in_place_without_branches(self):
        self.assertEqual(self.project["is_git"], 0)
        tid = self.k.create_task(self.project["id"], "改一下说明")["id"]
        self.wait_state(tid, "ready", timeout=60)
        self.assertEqual(self.task(tid)["worktree"], str(self.repo))
        self.assertTrue((self.repo / "demo" / ("%s-frontend.md" % tid)).exists())
        out = self.k.resolve_decision(self.wait_decision(tid, "merge")["id"], {"answer": "merge"})
        self.assertIn("没有启用 git", out["message"])
        self.assertEqual(self.task(tid)["state"], "closed")


class MergeRefusedTest(KernelCase):
    def test_host_changes_cannot_be_used_as_their_own_baseline(self):
        self.k.update_project(self.project["id"], {"checks": ["test ! -d demo"], "gate_sandbox": False})
        tid = self.k.create_task(self.project["id"], "缩短标题")["id"]
        path = self.k.task_dir(tid) / "last-checks.json"
        wait_until(lambda: any("检查未通过" in m["body"] for m in self.messages(tid, "system")),
                   what="新失败阻止送审")
        self.assertTrue(json.loads(path.read_text())[0]["new_failure"])
        self.assertEqual(self.task(tid)["state"], "working")
        self.assertIsNone(self.decision(tid, "merge"))

    def test_merge_is_refused_when_it_would_overwrite_the_users_files(self):
        tid = self.k.create_task(self.project["id"], "把说明文字改短一点")["id"]
        self.wait_state(tid, "ready", timeout=60)
        mine = self.repo / "demo" / ("%s-frontend.md" % tid)
        mine.parent.mkdir(exist_ok=True)
        mine.write_text("我自己还没提交的内容\n", encoding="utf-8")
        with self.assertRaises(Refused) as ctx:
            self.k.resolve_decision(self.wait_decision(tid, "merge")["id"], {"answer": "merge"})
        self.assertIn("没有被改动", ctx.exception.message)
        self.assertEqual(mine.read_text(encoding="utf-8"), "我自己还没提交的内容\n")
        self.assertEqual(self.task(tid)["state"], "ready")
        self.assertIsNotNone(self.decision(tid, "merge"), "合并卡还在，清理后可以再点")


# ============================================================ 信箱与派活深度

class MailboxTest(KernelCase):
    playbook = {"rules": [
        {"match": {"kind": "host"}, "steps": [{"sleep": 4.0}, {"result": {"text": "好的。"}}]},
        {"match": {"mode": "build"}, "steps": [{"aag": ["dispatch", "军师", "--mode", "propose", "--file", "/dev/null"]},
                                              {"aag": ["status"]}, {"default": True}]},
    ]}

    def _ask(self, tid, token, cmd="ping"):
        scratch = self.k.scratch_dir(tid)
        rid = os.urandom(6).hex()
        tmp = scratch / "outbox" / (rid + ".tmp")
        tmp.write_text(json.dumps({"id": rid, "token": token, "cmd": cmd, "args": {}}), encoding="utf-8")
        os.replace(str(tmp), str(scratch / "outbox" / (rid + ".json")))
        reply = scratch / "inbox" / (rid + ".json")
        wait_until(reply.exists, 10, "信箱应答")
        return json.loads(reply.read_text(encoding="utf-8"))

    def test_token_is_checked_per_turn(self):
        tid = self.k.create_task(self.project["id"], "做点事")["id"]
        run = wait_until(lambda: self.k.store.one(
            "SELECT * FROM runs WHERE task_id=? AND kind='host' AND state='running'", (tid,)), what="总调度在跑")
        bad = self._ask(tid, "0" * 40)
        self.assertEqual((bad["ok"], bad["code"]), (False, 3))
        good = self._ask(tid, self.k.task_token(tid, run["id"]))
        self.assertTrue(good["ok"])
        other_turn = self._ask(tid, self.k.task_token(tid, "别的回合"))
        self.assertFalse(other_turn["ok"], "令牌只在签发它的那个回合有效")
        unknown = self._ask(tid, self.k.task_token(tid, run["id"]), cmd="merge")
        self.assertEqual(unknown["code"], 2, "总调度没有合并、拍板这类命令")


class DepthTest(ManualHostCase):
    playbook = {"rules": [
        QUIET_HOST,
        {"match": {"mode": "build"}, "steps": [{"aag": ["status"]}, {"default": True}]},
    ]}

    def test_roles_cannot_dispatch_because_they_hold_no_token(self):
        tid = self.open_task()
        did = "%s.%s" % (tid, self.cmd(tid, "dispatch", role="后端工程师", mode="build", order=order())["data"]["dispatch"])
        self.wait_dispatch(did, "verified")
        events = self.k.store.q("SELECT payload_json FROM events WHERE dispatch_id=? AND type='run.progress'", (did,))
        tools = [json.loads(e["payload_json"]) for e in events]
        aag = [t for t in tools if t.get("kind") == "tool" and str(t.get("name", "")).startswith("aag")]
        self.assertTrue(aag, "模拟的执行者确实尝试调用了 aag")
        self.assertIn("只能在总调度的回合里用", aag[0]["detail"])
        self.assertEqual(len(self.dispatches(tid)), 1)
        spec = json.loads(self.k.store.one("SELECT spec_json FROM runs WHERE dispatch_id=?", (did,))["spec_json"])
        self.assertNotIn("AAG_TOKEN", spec["env"])


if __name__ == "__main__":
    unittest.main()
