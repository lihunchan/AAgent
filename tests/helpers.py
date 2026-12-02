"""测试公用：临时目录、临时 git 仓库、内核工厂、等待条件。

所有测试都不发起真实的厂商调用：席位一律经由模拟执行端运行。
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 与用户的 git 配置隔离
os.environ["GIT_CONFIG_GLOBAL"] = "/dev/null"
os.environ["GIT_CONFIG_NOSYSTEM"] = "1"

from aagent.kernel import Kernel  # noqa: E402

GIT = "/usr/bin/git"
GIT_ID = ["-c", "user.name=测试者", "-c", "user.email=tester@localhost", "-c", "commit.gpgsign=false"]


def git(repo: str, *args: str) -> str:
    out = subprocess.run([GIT] + GIT_ID + list(args), cwd=repo, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, check=True)
    return out.stdout.decode("utf-8", "replace")


def make_repo(path: Path, files: Optional[Dict[str, str]] = None) -> str:
    path.mkdir(parents=True, exist_ok=True)
    git(str(path), "init", "-q", "-b", "main", ".")
    for rel, content in (files or {"README.md": "hello\n"}).items():
        target = path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    git(str(path), "add", "-A")
    git(str(path), "commit", "-q", "-m", "init")
    return str(path)


def wait_until(cond: Callable[[], Any], timeout: float = 30.0, what: str = "") -> Any:
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = cond()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError("等待超时：%s" % what)


class KernelCase(unittest.TestCase):
    """起一个演示模式的内核，带临时主目录和临时仓库。"""

    playbook: Optional[Dict[str, Any]] = None
    guards: Dict[str, Any] = {}
    use_git = True

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="aag-test-")).resolve()
        self.home = self.tmp / "home"
        self.repo = self.tmp / "repo"
        if self.use_git:
            make_repo(self.repo)
        else:
            self.repo.mkdir(parents=True)
            (self.repo / "README.md").write_text("hello\n", encoding="utf-8")
        self.k = self.make_kernel()
        self.k.start()
        self.project = self.k.add_project(str(self.repo))

    def make_kernel(self, playbook: Optional[Dict[str, Any]] = None,
                    extra: Optional[Dict[str, Any]] = None) -> Kernel:
        mock: Dict[str, Any] = {"delay": 0}
        book = playbook if playbook is not None else self.playbook
        if book is not None:
            path = self.tmp / "playbook.json"
            path.write_text(json.dumps(book, ensure_ascii=False), encoding="utf-8")
            mock["playbook"] = str(path)
        guards = {"inbox_debounce_s": 0.05}
        guards.update(self.guards)
        overrides: Dict[str, Any] = {"demo": True, "vendors": {"mock": mock}, "guards": guards}
        if extra:
            for key, value in extra.items():
                if isinstance(value, dict) and isinstance(overrides.get(key), dict):
                    overrides[key].update(value)
                else:
                    overrides[key] = value
        return Kernel(home=self.home, overrides=overrides)

    def tearDown(self) -> None:
        try:
            self.k.stop()
        finally:
            shutil.rmtree(str(self.tmp), ignore_errors=True)

    # ---- 便捷方法 ----
    def task(self, task_id: str) -> Dict[str, Any]:
        return self.k.store.one("SELECT * FROM tasks WHERE id=?", (task_id,))

    def dispatches(self, task_id: str, **where: Any) -> List[Dict[str, Any]]:
        rows = self.k.store.q("SELECT * FROM dispatches WHERE task_id=? ORDER BY seq", (task_id,))
        return [r for r in rows if all(r[key] == value for key, value in where.items())]

    def decision(self, task_id: str, kind: str) -> Optional[Dict[str, Any]]:
        return self.k.store.one("SELECT * FROM decisions WHERE task_id=? AND kind=? AND state='open'",
                                (task_id, kind))

    def messages(self, task_id: str, kind: str = "") -> List[Dict[str, Any]]:
        rows = self.k.store.q("SELECT * FROM messages WHERE task_id=? ORDER BY id", (task_id,))
        return [r for r in rows if not kind or r["author_kind"] == kind]

    def wait_state(self, task_id: str, *states: str, timeout: float = 40.0) -> Dict[str, Any]:
        try:
            return wait_until(lambda: self.task(task_id) if self.task(task_id)["state"] in states else None,
                              timeout, "任务进入 %s" % "/".join(states))
        except AssertionError:
            self.dump(task_id)
            raise

    def wait_decision(self, task_id: str, kind: str, timeout: float = 40.0) -> Dict[str, Any]:
        try:
            return wait_until(lambda: self.decision(task_id, kind), timeout, "出现待拍板 %s" % kind)
        except AssertionError:
            self.dump(task_id)
            raise

    def approve(self, task_id: str) -> None:
        row = self.wait_decision(task_id, "plan")
        self.k.resolve_decision(row["id"], {"answer": "approve"})

    def dump(self, task_id: str) -> None:
        """超时时把账本打出来，方便定位。"""
        task = self.task(task_id)
        print("\n任务：", {k: task[k] for k in ("state", "triage", "blocked", "blocked_note", "review_round",
                                             "host_turns", "auto_turns")})
        for d in self.dispatches(task_id):
            print("  派活", d["id"], d["role_name"], d["mode"], d["origin"], d["state"], d["rework"],
                  d["failure"], d["note"])
        for r in self.k.store.q("SELECT id, kind, vendor, state, failure, stop_reason, dispatch_id,"
                                " substr(result_json, 1, 160) r FROM runs WHERE task_id=? ORDER BY created_at", (task_id,)):
            print("  运行", r["id"], r["kind"], r["vendor"], r["state"], r["failure"], r["stop_reason"],
                  r["dispatch_id"], r["r"])
        for c in self.k.store.q("SELECT * FROM cooldowns"):
            print("  冷却", c)
        for row in self.k.store.q("SELECT kind, state, body_json FROM host_inbox WHERE task_id=?", (task_id,)):
            print("  信箱", row["kind"], row["state"], row["body_json"][:120])
        for row in self.k.store.q("SELECT kind, title, state FROM decisions WHERE task_id=?", (task_id,)):
            print("  待拍板", row["kind"], row["state"], row["title"])
        for m in self.messages(task_id):
            print("  消息", m["author_kind"], m["author"], m["body"][:80].replace("\n", " "))
        log = self.home / "kernel.log"
        if log.exists():
            print("  kernel.log：", log.read_text(encoding="utf-8")[-1500:])
