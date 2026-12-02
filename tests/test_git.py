"""工作树、代提交、合并、门禁沙箱。用临时仓库，与用户的 git 配置隔离。"""
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.helpers import git, make_repo
from aagent import gates, worktrees


class WorktreeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="aag-git-")).resolve()
        self.repo = make_repo(self.tmp / "repo", {"README.md": "hello\n", "src/a.py": "a = 1\n"})
        self.wt = str(self.tmp / "wt" / "T-1")
        self.base = worktrees.head_sha(self.repo)

    def tearDown(self):
        shutil.rmtree(str(self.tmp), ignore_errors=True)

    def test_add_is_idempotent_and_isolated(self):
        worktrees.add_worktree(self.repo, self.wt, "aag/T-1", self.base)
        worktrees.add_worktree(self.repo, self.wt, "aag/T-1", self.base)      # 再来一次不出错
        self.assertEqual(worktrees.current_branch(self.wt), "aag/T-1")
        Path(self.wt, "src/a.py").write_text("a = 2\n", encoding="utf-8")
        self.assertEqual(Path(self.repo, "src/a.py").read_text(encoding="utf-8"), "a = 1\n")

    def test_worktree_survives_prune_because_locked(self):
        worktrees.add_worktree(self.repo, self.wt, "aag/T-1", self.base)
        git(self.repo, "worktree", "prune")
        self.assertTrue(worktrees.is_repo(self.wt))

    def test_status_files_sees_untracked_and_modified(self):
        worktrees.add_worktree(self.repo, self.wt, "aag/T-1", self.base)
        Path(self.wt, "src/a.py").write_text("a = 2\n", encoding="utf-8")
        Path(self.wt, "新文件.md").write_text("x\n", encoding="utf-8")
        os.remove(os.path.join(self.wt, "README.md"))
        self.assertEqual(worktrees.status_files(self.wt), ["README.md", "src/a.py", "新文件.md"])

    def test_commit_records_role_as_author_with_trailers(self):
        worktrees.add_worktree(self.repo, self.wt, "aag/T-1", self.base)
        self.assertEqual(worktrees.commit_all(self.wt, "空提交", "后端工程师（codex/x）", repo=self.repo), "")
        Path(self.wt, "src/b.py").write_text("b = 1\n", encoding="utf-8")
        sha = worktrees.commit_all(self.wt, "后端工程师：加 b", "后端工程师（codex/gpt）",
                                   {"Aag-Task": "T-1", "Aag-Vendor": "codex"}, repo=self.repo)
        self.assertTrue(sha)
        log = git(self.wt, "log", "-1", "--format=%an|%cn|%B")
        self.assertIn("后端工程师（codex/gpt）|A-Agent|", log)
        self.assertIn("Aag-Task: T-1", log)
        self.assertIn("Aag-Vendor: codex", log)
        self.assertEqual(worktrees.changed_between(self.wt, self.base, sha), ["src/b.py"])
        self.assertEqual(worktrees.diff_stat(self.wt, self.base, sha)["files"], 1)

    def test_user_hooks_do_not_run_for_kernel_commits(self):
        worktrees.add_worktree(self.repo, self.wt, "aag/T-1", self.base)
        hook = Path(self.repo, ".git/hooks/pre-commit")
        hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        hook.chmod(0o755)
        Path(self.wt, "x.txt").write_text("x\n", encoding="utf-8")
        self.assertTrue(worktrees.commit_all(self.wt, "内核提交", "总调度（claude/opus）", repo=self.repo))

    def test_stale_index_lock_is_cleared_but_fresh_one_is_respected(self):
        worktrees.add_worktree(self.repo, self.wt, "aag/T-1", self.base)
        git_dir = git(self.wt, "rev-parse", "--absolute-git-dir").strip()
        lock = Path(git_dir, "index.lock")
        Path(self.wt, "x.txt").write_text("x\n", encoding="utf-8")
        lock.write_text("", encoding="utf-8")
        with self.assertRaises(worktrees.GitError):          # 刚出现的锁：可能有人在用，不动
            worktrees.commit_all(self.wt, "提交", "总调度", repo=self.repo)
        self.assertTrue(lock.exists())
        old = lock.stat().st_mtime - 3600
        os.utime(str(lock), (old, old))                      # 被强杀的进程留下的旧锁：清掉后重试
        self.assertTrue(worktrees.commit_all(self.wt, "提交", "总调度", repo=self.repo))
        self.assertFalse(lock.exists())

    def test_merge_conflict_aborts_and_reports_files(self):
        worktrees.add_worktree(self.repo, self.wt, "aag/T-1", self.base)
        other = str(self.tmp / "wt" / "T-1.D-1")
        worktrees.add_worktree(self.repo, other, "aag/T-1.D-1", self.base)
        Path(self.wt, "src/a.py").write_text("a = 'task'\n", encoding="utf-8")
        worktrees.commit_all(self.wt, "task", "总调度", repo=self.repo)
        Path(other, "src/a.py").write_text("a = 'dispatch'\n", encoding="utf-8")
        worktrees.commit_all(other, "dispatch", "后端工程师", repo=self.repo)
        before = worktrees.head_sha(self.wt)
        ok, files = worktrees.merge_branch(self.wt, "aag/T-1.D-1", "合入", repo=self.repo)
        self.assertFalse(ok)
        self.assertEqual(files, ["src/a.py"])
        self.assertEqual(worktrees.head_sha(self.wt), before)              # 任务分支没有被改动
        self.assertEqual(worktrees.status_files(self.wt), [])              # 也没有留下半截合并

    def test_clean_merge(self):
        worktrees.add_worktree(self.repo, self.wt, "aag/T-1", self.base)
        other = str(self.tmp / "wt" / "T-1.D-1")
        worktrees.add_worktree(self.repo, other, "aag/T-1.D-1", self.base)
        Path(other, "server.py").write_text("s = 1\n", encoding="utf-8")
        worktrees.commit_all(other, "dispatch", "后端工程师", repo=self.repo)
        ok, files = worktrees.merge_branch(self.wt, "aag/T-1.D-1", "合入 D-1", repo=self.repo)
        self.assertTrue(ok)
        self.assertTrue(Path(self.wt, "server.py").exists())

    def test_ff_merge_refused_when_main_has_overlapping_changes(self):
        worktrees.add_worktree(self.repo, self.wt, "aag/T-1", self.base)
        Path(self.wt, "src/a.py").write_text("a = 2\n", encoding="utf-8")
        worktrees.commit_all(self.wt, "task", "总调度", repo=self.repo)
        Path(self.repo, "src/a.py").write_text("a = '我手上没提交的改动'\n", encoding="utf-8")
        ok, message = worktrees.ff_merge(self.repo, "aag/T-1")
        self.assertFalse(ok)
        self.assertTrue(message)
        self.assertEqual(Path(self.repo, "src/a.py").read_text(encoding="utf-8"), "a = '我手上没提交的改动'\n")

    def test_ff_merge_succeeds_on_clean_main(self):
        worktrees.add_worktree(self.repo, self.wt, "aag/T-1", self.base)
        Path(self.wt, "src/a.py").write_text("a = 2\n", encoding="utf-8")
        worktrees.commit_all(self.wt, "task", "总调度", repo=self.repo)
        ok, _ = worktrees.ff_merge(self.repo, "aag/T-1")
        self.assertTrue(ok)
        self.assertEqual(Path(self.repo, "src/a.py").read_text(encoding="utf-8"), "a = 2\n")

    def test_remove_cleans_branch(self):
        worktrees.add_worktree(self.repo, self.wt, "aag/T-1", self.base)
        worktrees.remove_worktree(self.repo, self.wt, "aag/T-1", delete_branch=True)
        self.assertFalse(os.path.exists(self.wt))
        self.assertFalse(worktrees.branch_exists(self.repo, "aag/T-1"))

    def test_snapshot_diff_for_non_git_projects(self):
        folder = self.tmp / "plain"
        folder.mkdir()
        (folder / "a.txt").write_text("1", encoding="utf-8")
        (folder / "b.txt").write_text("1", encoding="utf-8")
        before = worktrees.snapshot(str(folder))
        (folder / "a.txt").write_text("2", encoding="utf-8")
        (folder / "c.txt").write_text("1", encoding="utf-8")
        (folder / "b.txt").unlink()
        self.assertEqual(worktrees.snapshot_diff(before, worktrees.snapshot(str(folder))),
                         ["a.txt", "b.txt", "c.txt"])


class GateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="aag-gate-")).resolve()
        self.cwd = self.tmp / "wt"
        self.cwd.mkdir()

    def tearDown(self):
        shutil.rmtree(str(self.tmp), ignore_errors=True)

    def test_sandbox_allows_writes_inside_and_denies_outside(self):
        inside = gates.run_check("echo ok > inside.txt && cat inside.txt", str(self.cwd))
        self.assertTrue(inside["passed"], inside)
        self.assertTrue(inside["sandboxed"])
        outside = self.tmp / "outside.txt"
        result = gates.run_check("echo no > '%s'" % outside, str(self.cwd))
        self.assertFalse(result["passed"])
        self.assertFalse(outside.exists())

    def test_sandbox_can_be_turned_off(self):
        outside = self.tmp / "outside.txt"
        result = gates.run_check("echo yes > '%s'" % outside, str(self.cwd), sandbox=False)
        self.assertTrue(result["passed"])
        self.assertFalse(result["sandboxed"])
        self.assertTrue(outside.exists())

    def test_timeout_kills_and_marks(self):
        result = gates.run_check("sleep 30", str(self.cwd), timeout_s=1)
        self.assertFalse(result["passed"])
        self.assertTrue(result["timed_out"])
        self.assertLess(result["duration_s"], 10)

    def test_only_new_failures_count(self):
        before = [{"cmd": "lint", "passed": False}, {"cmd": "test", "passed": True}]
        after = [{"cmd": "lint", "passed": False}, {"cmd": "test", "passed": False}, {"cmd": "types", "passed": False}]
        compared = gates.compare(before, after)
        self.assertEqual([c["cmd"] for c in gates.new_failures(compared)], ["test", "types"])
        self.assertTrue(compared[0]["known_failure"])

    def test_baseline_is_cached_per_commit(self):
        repo = make_repo(self.cwd)
        base = worktrees.head_sha(repo)
        checks = [{"cmd": "test ! -f added.txt"}]
        (self.cwd / "added.txt").touch()
        git(repo, "add", "added.txt")
        git(repo, "commit", "-qm", "change")
        head = worktrees.head_sha(repo)
        with patch.object(gates, "run_checks", wraps=gates.run_checks) as measured:
            for _ in range(2):
                self.assertTrue(gates.baseline(self.tmp / "cache", base, checks, repo, False)[0]["passed"])
            self.assertEqual(measured.call_count, 1)
            self.assertFalse(gates.baseline(self.tmp / "cache", head, checks, repo, False)[0]["passed"])
            self.assertEqual(measured.call_count, 2)
        self.assertEqual(len(git(repo, "worktree", "list").splitlines()), 1)

    def test_missing_sandbox_blocks_even_if_baseline_also_failed(self):
        with patch.object(gates, "SANDBOX_EXEC", str(self.tmp / "missing")):
            result = gates.run_check("touch ran", str(self.cwd))
        self.assertFalse((self.cwd / "ran").exists())
        self.assertTrue(result["launch_failed"])
        self.assertTrue(gates.compare([result], [result])[0]["new_failure"])


if __name__ == "__main__":
    unittest.main()
