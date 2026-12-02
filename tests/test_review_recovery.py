"""审查必须完整覆盖同一提交，送审进度可以从账本恢复。只运行模拟席位。"""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from aagent import dispatcher, machine, worktrees
from aagent.machine import Refused
from aagent.store import Store
from tests.helpers import KernelCase, git, wait_until
from tests.test_flow import ManualHostCase, order


class ReviewWorkflowTest(KernelCase):
    def test_host_already_unavailable_when_human_starts_review(self):
        self.k.set_vendor_enabled("claude", False)
        tid = self.k.create_task(self.project["id"], "请查看项目")["id"]
        wait_until(lambda: self.task(tid)["blocked"] == "host_unavailable")
        self.k.post_message(tid, "@后端工程师 加上项目说明")
        self.k.resolve_decision(self.wait_decision(tid, "acceptance")["id"], {"answer": "accept"})
        self.k.submit_by_human(tid)
        card = self.wait_decision(tid, "merge")
        self.assertEqual(self.dispatches(tid, mode="review")[0]["vendor"], "gemini")
        self.assertEqual(self.task(tid)["host_turns"], 0)
        self.k.resolve_decision(card["id"], {"answer": "merge"})
        self.assertEqual(self.task(tid)["state"], "merged")

    def test_additional_work_retires_the_original_merge_card(self):
        tid = self.k.create_task(self.project["id"], "缩短说明")["id"]
        card = self.wait_decision(tid, "merge")
        self.assertEqual(json.loads(card["body_json"])["head"], worktrees.head_sha(self.task(tid)["worktree"]))
        result = self.k.post_message(tid, "@后端工程师 补充配置样例")
        self.assertEqual(result["route"], "direct")
        self.assertEqual(self.task(tid)["state"], "working")
        with self.assertRaises(Refused):
            self.k.resolve_decision(card["id"], {"answer": "merge"})
        self.k.resolve_decision(self.wait_decision(tid, "acceptance")["id"], {"answer": "accept"})
        self.k.submit_by_human(tid)
        newer = self.wait_decision(tid, "merge")
        self.assertNotEqual(json.loads(card["body_json"])["head"], json.loads(newer["body_json"])["head"])

    def test_human_retry_works_without_a_dispatcher(self):
        self.k.set_vendor_enabled("claude", False)
        self.k.set_vendor_enabled("gemini", False)
        tid = self.k.create_task(self.project["id"], "@后端工程师 增加项目说明")["id"]
        self.k.resolve_decision(self.wait_decision(tid, "acceptance")["id"], {"answer": "accept"})
        self.k.submit_by_human(tid)
        card = self.wait_decision(tid, "review_unavailable")
        self.k.set_vendor_enabled("gemini", True)
        self.k.resolve_decision(card["id"], {"answer": "retry"})
        self.wait_decision(tid, "merge")
        self.assertEqual(self.task(tid)["host_turns"], 0)

    def test_merge_rechecks_task_head_and_preserves_work(self):
        tid = self.k.create_task(self.project["id"], "缩短说明")["id"]
        card = self.wait_decision(tid, "merge")
        wt = self.task(tid)["worktree"]
        (Path(wt) / "extra.txt").write_text("新修改\n")
        git(wt, "add", "extra.txt")
        git(wt, "commit", "-qm", "follow-up")
        before = worktrees.head_sha(str(self.repo))
        with self.assertRaises(Refused):
            self.k.resolve_decision(card["id"], {"answer": "merge"})
        self.assertEqual(worktrees.head_sha(str(self.repo)), before)
        self.assertTrue((Path(wt) / "extra.txt").exists())
        self.assertIsNone(self.decision(tid, "merge"))

    def test_base_advancing_requires_review_of_integrated_commit(self):
        tid = self.k.create_task(self.project["id"], "缩短说明")["id"]
        card = self.wait_decision(tid, "merge")
        (self.repo / "base.txt").write_text("基线新增\n")
        git(str(self.repo), "add", "base.txt")
        git(str(self.repo), "commit", "-qm", "base update")
        before = worktrees.head_sha(str(self.repo))
        self.k.resolve_decision(card["id"], {"answer": "merge"})
        self.assertEqual(worktrees.head_sha(str(self.repo)), before)
        newer = self.wait_decision(tid, "merge")
        self.assertNotEqual(json.loads(card["body_json"])["head"], json.loads(newer["body_json"])["head"])
        self.k.resolve_decision(newer["id"], {"answer": "merge"})
        self.assertEqual(worktrees.head_sha(str(self.repo)), json.loads(newer["body_json"])["head"])

    def test_legacy_card_without_head_uses_recorded_coverage(self):
        tid = self.k.create_task(self.project["id"], "缩短说明")["id"]
        card = self.wait_decision(tid, "merge")
        with self.k.store.tx() as tx:
            tx.x("UPDATE decisions SET body_json=json_remove(body_json,'$.head') WHERE id=?", (card["id"],))
        self.k.resolve_decision(card["id"], {"answer": "merge"})
        self.assertEqual(self.task(tid)["state"], "merged")


class ReviewRecoveryTest(ManualHostCase):
    guards = {"max_review_rounds": 1}

    def test_an_extra_round_only_considers_new_findings(self):
        tid = self.open_task()
        path = Path(self.task(tid)["worktree"]) / "sample.txt"
        path.write_text("AAG-BLOCK-ALWAYS\n")
        self.cmd(tid, "submit")
        card = self.wait_decision(tid, "review_exhausted")
        self.k.resolve_decision(card["id"], {"answer": "again"})
        path.write_text("整改完成\n")
        self.cmd(tid, "submit")
        self.wait_decision(tid, "merge")
        reviews = self.k.store.q("SELECT round, verdict FROM reviews WHERE task_id=? ORDER BY id", (tid,))
        self.assertEqual(reviews, [{"round": 1, "verdict": "block"}, {"round": 2, "verdict": "pass"}])

    def test_restart_after_submission_before_checks(self):
        tid = self.open_task()
        (Path(self.task(tid)["worktree"]) / "body.txt").write_text("改动\n")
        with patch.object(self.k, "submit", return_value=False):
            self.cmd(tid, "submit")
            self.assertEqual(self.task(tid)["review_stage"], "checks")
            self.k.stop()
        self.k = self.make_kernel()
        self.k.start()
        self.wait_decision(tid, "merge")
        self.assertEqual(len(self.dispatches(tid, mode="review")), 1)

    def test_partial_legacy_round_keeps_work_and_restores_missing_coverage(self):
        tid = self.open_task()
        d = self.cmd(tid, "dispatch", role="后端工程师", mode="build", order=order())["data"]["dispatch"]
        self.wait_dispatch(tid + "." + d, "verified")
        self.cmd(tid, "accept", id=d)
        task = self.task(tid)
        (Path(task["worktree"]) / "notes.txt").write_text("总调度的改动\n")
        head = dispatcher._commit_host_work(self.k, task, self.k.project_of(task))
        role = self.k.find_role("审查员")
        alias = next(a for a in role.seats if self.k.cfg["seats"][a]["vendor"] == "codex")
        seat = dict(self.k.cfg["seats"][alias], alias=alias)
        with self.k.store.tx() as tx:
            machine.set_task_state(tx, tid, "reviewing", "送审")
            tx.x("UPDATE tasks SET review_stage='legacy', review_round=1 WHERE id=?", (tid,))
            machine.post_message(tx, tid, "system", "内核", "已送审（第 1 轮）",
                                 meta={"kind": "review_started", "round": 1})
            dispatcher._insert_dispatch(tx, tid, role, "review", "kernel",
                                        {"head": head, "round": 1, "covers": ["claude"]},
                                        "review-r1", seat)
        self.wait_decision(tid, "merge")
        reviews = self.k.store.q("SELECT round, reviewer_vendor, head_sha FROM reviews WHERE task_id=?", (tid,))
        self.assertEqual(sorted((r["round"], r["reviewer_vendor"], r["head_sha"]) for r in reviews),
                         [(1, "claude", head), (1, "codex", head)])


class ReviewMigrationTest(unittest.TestCase):
    def test_old_ledger_marks_interrupted_review_for_reconciliation(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "ledger.db"
            conn = sqlite3.connect(str(db_path))
            conn.execute("CREATE TABLE tasks(id TEXT PRIMARY KEY, review_round INTEGER, state TEXT)")
            conn.execute("INSERT INTO tasks VALUES('T-1',0,'reviewing')")
            conn.commit()
            conn.close()
            store = Store(db_path)
            try:
                self.assertEqual(store.one("SELECT review_stage, review_extra FROM tasks WHERE id='T-1'"),
                                 {"review_stage": "legacy", "review_extra": 0})
            finally:
                store.close()
