"""内核：把账本、适配器、进程监管、对账循环组装在一起，并提供给人用的命令。

派活的生命周期在 dispatcher.py，总调度会话在 host.py，这里是骨架和人用入口。
"""
import hashlib
import hmac
import json
import os
import re
import secrets
import shlex
import subprocess
import threading
import time
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from . import dispatcher, host, machine, roles as roles_mod, worktrees
from .adapters import make_adapters
from .adapters.base import CliAdapter, FAILURE_LABEL, RunResult, clean_env
from .config import (VENDOR_LABELS, ensure_home, load_config, project_config, repo_config, sanitize_project_config,
                     save_secret, save_user_config)
from .machine import Refused
from .mailbox import Mailbox
from .procs import Supervisor, apply_stop_reason
from .schemas import MODE_LABEL
from .store import Store, dumps, loads, new_id

LOOP_INTERVAL_S = 0.25
STATUS_TTL_S = 60


def clean_bin(value: Any) -> str:
    """设置里的程序位置：留空表示自动查找；否则要写完整路径（可以 ~ 开头），或者 PATH 里的命令名。"""
    text = str(value or "").strip()
    if "\n" in text or "\0" in text:
        raise Refused("程序位置里不能有换行", 2)
    if text and "/" in text and not (text.startswith("/") or text.startswith("~/")):
        raise Refused("程序位置要写完整路径，以 / 或 ~/ 开头", 2)
    return text


def login_script(label: str, argv: List[str], receipt: Path) -> str:
    """在终端运行官方命令，回执只含退出码和程序路径。凭据由 CLI 管理。"""
    env = ["%s=%s" % (k, v) for k, v in clean_env().items() if k != "TERM"]
    return "\n".join([
        "#!/bin/sh",
        "umask 077",
        "receipt=" + shlex.quote(str(receipt)),
        "program=" + shlex.quote(argv[0]),
        "finish() {",
        "  rc=$?",
        '  if [ -f "$0" ]; then',
        '    printf "%s\\n%s" "$rc" "$program" > "$receipt.tmp" && /bin/mv -f "$receipt.tmp" "$receipt"',
        "  fi",
        "}",
        "trap finish 0",
        "trap 'exit 129' HUP", "trap 'exit 130' INT", "trap 'exit 143' TERM",
        "echo %s" % shlex.quote("正在打开 %s 的登录。按提示在浏览器里完成。" % label),
        'cd / || exit 1',
        '/usr/bin/env -i %s TERM="${TERM:-xterm-256color}" %s' % (shlex.join(env), shlex.join(argv)),
        "rc=$?",
        'if [ "$rc" -eq 0 ]; then',
        "  echo '登录命令已完成。回到 A-Agent 设置页查看账号状态。'",
        "else",
        '  echo "登录命令未完成（退出码 $rc）。请查看上面的提示。"',
        "fi",
        'exit "$rc"',
        "",
    ])


def _open_terminal(script: Path) -> None:
    # open 只等 LaunchServices 接受打开请求，登录本身在终端里继续。
    subprocess.run(["/usr/bin/open", "-a", "Terminal", str(script)], env=clean_env(), cwd="/",
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                   check=True, timeout=15)


class Kernel:
    def __init__(self, home: Optional[Path] = None, overrides: Optional[Dict[str, Any]] = None,
                 clock: Callable[[], float] = time.time):
        self.home = ensure_home(Path(home) if home else None)
        self.cfg = load_config(self.home, overrides)
        if self.cfg.get("demo"):
            # 演示模式：席位保留名义上的执行端（界面、提交标注、审查覆盖都按它算），实际经由模拟执行端运行
            for seat in self.cfg["seats"].values():
                seat["via"] = "mock"
        self.guards = self.cfg["guards"]
        self.store = Store(self.home / "aagent.db", clock)
        self.adapters = make_adapters(self.cfg, self.home)
        self.sup = Supervisor(self.store, self.adapters, self.home, self.guards, self._on_run_finished)
        self.pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="aag-work")
        self.mailbox = Mailbox(self)
        self.secret = self._load_secret()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._busy: set = set()
        self._busy_lock = threading.Lock()
        self._task_locks: Dict[str, threading.RLock] = {}
        self._worktree_locks: Dict[str, threading.Lock] = {}
        self._status_cache: Dict[str, Any] = {}
        self._probe_locks = {vendor: threading.RLock() for vendor in self.adapters}
        self._config_lock = threading.Lock()
        self._login_results: Dict[str, Any] = {}
        self._roles_cache: Dict[str, Any] = {}
        self.open_terminal: Callable[[Path], None] = _open_terminal     # 测试会换掉它
        self._threads: List[threading.Thread] = []
        self.store.on_commit(self._wake.set)

    # ------------------------------------------------------------ 生命周期
    def start(self) -> None:
        self._recover()
        loop = threading.Thread(target=self._loop, name="aag-loop", daemon=True)
        box = threading.Thread(target=self.mailbox.run, args=(self._stop,), name="aag-mailbox", daemon=True)
        self._threads = [loop, box]
        for thread in self._threads:
            thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        self.sup.shutdown()
        for thread in self._threads:
            thread.join(timeout=3)
        self.pool.shutdown(wait=False)
        self.store.close()

    def kick(self) -> None:
        self._wake.set()

    def now(self) -> float:
        return self.store.clock()

    def _recover(self) -> None:
        """上次没做完的慢动作退回到可以重做的状态。其余的由对账循环自己收敛。"""
        # 上次认领了却没来得及记成"运行中"的：包装进程已经起来的（留下了 pid.json）交给接管流程，
        # 没起来的放回去重新启动。
        half = [(row["id"], (self.home / "runs" / row["id"] / "pid.json").exists())
                for row in self.store.q("SELECT id FROM runs WHERE state='starting' AND pid=-1")]
        with self.store.tx() as tx:
            for run_id, started in half:
                if started:
                    tx.x("UPDATE runs SET state='running', dir=?, started_at=COALESCE(started_at, ?),"
                         " deadline=?, last_output=? WHERE id=? AND state='starting'",
                         (str(self.home / "runs" / run_id), tx.now(), tx.now() + 600, tx.now(), run_id))
                else:
                    tx.x("UPDATE runs SET pid=0 WHERE id=? AND state='starting'", (run_id,))
            # 已经了结的任务名下不该还有没处理的待拍板（旧账本里可能留着）
            marks = machine.placeholders(machine.TASK_OPEN)
            for row in tx.q("SELECT d.id, d.kind, d.task_id FROM decisions d JOIN tasks t ON t.id=d.task_id"
                            " WHERE d.state='open' AND t.state NOT IN (%s)" % marks, machine.TASK_OPEN):
                tx.x("UPDATE decisions SET state='resolved', answer_json=?, resolved_at=? WHERE id=?",
                     (dumps({"answer": "", "note": "任务已结束"}), tx.now(), row["id"]))
                tx.emit("decision.resolved", row["task_id"], payload={"id": row["id"], "kind": row["kind"], "answer": ""})
            for row in tx.q("SELECT id FROM dispatches WHERE state='preparing'"):
                machine.set_dispatch(tx, row["id"], ("preparing",), state="queued")
            for row in tx.q("SELECT id FROM dispatches WHERE state='merging'"):
                machine.set_dispatch(tx, row["id"], ("merging",), state="verified")
            for row in tx.q("SELECT id FROM tasks WHERE state IN ('closed','cancelled') AND"
                            " (EXISTS (SELECT 1 FROM dispatches d WHERE d.task_id=tasks.id AND d.state IN (%s))"
                            " OR EXISTS (SELECT 1 FROM runs r WHERE r.task_id=tasks.id"
                            " AND r.state IN ('starting','running')))" % machine.placeholders(machine.DISPATCH_OPEN),
                            machine.DISPATCH_OPEN):
                machine.cancel_task_work(tx, row["id"])
            # 升级前已写过的原地任务继续拥有项目，优先接管仍有活跃写进程的任务。
            tx.x("INSERT OR IGNORE INTO inplace_writers(project_id,task_id)"
                 " SELECT t.project_id,t.id FROM tasks t JOIN projects p ON p.id=t.project_id"
                 " JOIN runs r ON r.task_id=t.id WHERE p.is_git=0 AND t.state IN (%s) AND r.access='write'"
                 " ORDER BY (r.state='running') DESC, r.created_at" % marks, machine.TASK_OPEN)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.step()
            except Exception:
                self.log("对账循环出错：\n" + traceback.format_exc())
            self._wake.wait(LOOP_INTERVAL_S)
            self._wake.clear()

    def step(self) -> None:
        """对账循环的一轮：只看当前状态，把该发生的事各推进一步。"""
        self._spawn_runs()
        self._attach_runs()
        dispatcher.advance(self)
        host.pump(self)
        self.sup.tick()
        self._expire_cooldowns()

    def log(self, text: str) -> None:
        try:
            with open(str(self.home / "kernel.log"), "a", encoding="utf-8") as fh:
                fh.write("%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), text))
        except OSError:
            pass

    def submit(self, key: str, fn: Callable[..., Any], *args: Any) -> bool:
        """把一件慢动作交给工作线程。同一个 key 同时只跑一份。"""
        with self._busy_lock:
            if key in self._busy:
                return False
            self._busy.add(key)

        def work() -> None:
            try:
                fn(*args)
            except Exception:
                self.log("%s 出错：\n%s" % (key, traceback.format_exc()))
                try:
                    dispatcher.on_worker_crash(self, key, traceback.format_exc(limit=3))
                except Exception:
                    self.log("收尾也出错：\n" + traceback.format_exc())
            finally:
                with self._busy_lock:
                    self._busy.discard(key)
                self.kick()

        self.pool.submit(work)
        return True

    def busy(self, key: str) -> bool:
        with self._busy_lock:
            return key in self._busy

    def task_lock(self, task_id: str) -> threading.RLock:
        with self._busy_lock:
            if task_id not in self._task_locks:
                self._task_locks[task_id] = threading.RLock()
            return self._task_locks[task_id]

    def worktree_lock(self, task_id: str) -> threading.Lock:
        with self._busy_lock:
            if task_id not in self._worktree_locks:
                self._worktree_locks[task_id] = threading.Lock()
            return self._worktree_locks[task_id]

    def inplace_available(self, db: Any, project_id: str, task_id: str) -> bool:
        owner = db.one("SELECT t.id, t.state FROM inplace_writers w JOIN tasks t ON t.id=w.task_id"
                       " WHERE w.project_id=?", (project_id,))
        if owner and owner["id"] != task_id:
            if owner["state"] in machine.TASK_OPEN:
                return False
            old = owner["id"]
            with self._busy_lock:
                if ("submit:" + old in self._busy or "turn:" + old in self._busy
                        or any(key.startswith(("prep:" + old + ".", "gate:" + old + ".")) for key in self._busy)):
                    return False
        # 取消之后仍在退出的子进程，以及升级前已经启动的写回合。
        return db.one("SELECT 1 FROM runs r JOIN tasks t ON t.id=r.task_id WHERE t.project_id=?"
                      " AND t.id!=? AND r.access='write' AND (r.state='running' OR (r.state='starting' AND r.pid=-1))",
                      (project_id, task_id)) is None

    def reserve_inplace(self, tx: Any, project_id: str, task_id: str) -> bool:
        if not self.inplace_available(tx, project_id, task_id):
            return False
        tx.x("INSERT INTO inplace_writers(project_id,task_id) VALUES(?,?)"
             " ON CONFLICT(project_id) DO UPDATE SET task_id=excluded.task_id", (project_id, task_id))
        return True

    def snapshot_before_writing(self, task: Dict[str, Any]) -> None:
        """取得项目写入权后、首个写回合前才拍快照，排队期间其他任务的改动属于基线。"""
        with self.worktree_lock(task["id"]):
            snap = self.task_dir(task["id"]) / "snapshot-start.json"
            if not snap.exists():
                tmp = snap.with_suffix(".tmp")
                tmp.write_text(json.dumps(worktrees.snapshot(task["worktree"])), encoding="utf-8")
                tmp.replace(snap)

    # ------------------------------------------------------------ 密钥与令牌
    def _load_secret(self) -> bytes:
        row = self.store.one("SELECT value FROM meta WHERE key='hmac_secret'")
        if row is not None:
            return bytes.fromhex(row["value"])
        value = secrets.token_bytes(32)
        with self.store.tx() as tx:
            tx.x("INSERT OR IGNORE INTO meta(key, value) VALUES('hmac_secret', ?)", (value.hex(),))
        row = self.store.one("SELECT value FROM meta WHERE key='hmac_secret'")
        return bytes.fromhex(row["value"])

    def task_token(self, task_id: str, run_id: str) -> str:
        """总调度回合用的令牌：只在这个回合有效，只能调任务范围内的命令。"""
        msg = ("%s:%s" % (task_id, run_id)).encode("utf-8")
        return hmac.new(self.secret, msg, hashlib.sha256).hexdigest()[:40]

    # ------------------------------------------------------------ 目录
    def task_dir(self, task_id: str) -> Path:
        return self.home / "tasks" / task_id

    def scratch_dir(self, task_id: str) -> Path:
        path = self.task_dir(task_id) / "scratch"
        for sub in ("", "outbox", "inbox"):
            (path / sub).mkdir(parents=True, exist_ok=True)
        return path

    def materials_dir(self, dispatch_id: str) -> Path:
        task_id = dispatch_id.split(".", 1)[0]
        path = self.task_dir(task_id) / "materials" / machine.short_id(dispatch_id)
        path.mkdir(parents=True, exist_ok=True)
        return path

    # ------------------------------------------------------------ 职位与执行端
    def roles(self, project_path: Optional[str] = None) -> Dict[str, roles_mod.Role]:
        key = project_path or ""
        cached = self._roles_cache.get(key)
        if cached and time.time() - cached[0] < 2:
            return cached[1]
        if project_path:
            # 项目自带的职位卡是仓库内容，人在设置页打开之后才读
            row = self.store.one("SELECT config_json FROM projects WHERE path=?", (project_path,))
            if row is None or not project_config(row["config_json"]).get("repo_roles"):
                project_path = None
        loaded = roles_mod.load_roles(self.home, project_path)
        self._roles_cache[key] = (time.time(), loaded)
        return loaded

    def find_role(self, ref: str, project_path: Optional[str] = None) -> Optional[roles_mod.Role]:
        ref = (ref or "").strip().lstrip("@")
        for role in self.roles(project_path).values():
            if ref in (role.id, role.name):
                return role
        return None

    def vendor_state(self, vendor: str) -> Dict[str, Any]:
        """执行端现在能不能用。本地检查，不联网；结果缓存一分钟。"""
        vcfg = (self.cfg.get("vendors") or {}).get(vendor) or {}
        label = VENDOR_LABELS.get(vendor, vendor)
        if not vcfg.get("enabled", True):
            return {"vendor": vendor, "label": label, "state": "disabled",
                    "detail": "没有连接。用到它的职位会换备用席位", "until": 0}
        if self.cfg.get("demo") and vendor != "mock":
            state = {"vendor": vendor, "label": label, "state": "ok", "detail": "演示模式", "version": "演示", "until": 0}
            cool = self.store.one("SELECT until, reason FROM cooldowns WHERE vendor=?", (vendor,))
            if cool is not None and cool["until"] > self.now():
                state.update({"state": "cooling", "detail": cool["reason"], "until": cool["until"]})
            else:
                state.update(self._over_budget(vendor, vcfg) or {})
            return state
        if self.adapters.get(vendor) is None:
            return {"vendor": vendor, "label": label, "state": "missing", "detail": "没有适配器", "until": 0}
        status = self.vendor_probe(vendor)
        status.update({"vendor": vendor, "label": label, "until": 0})
        if status.get("state") == "ok":
            cool = self.store.one("SELECT until, reason FROM cooldowns WHERE vendor=?", (vendor,))
            if cool is not None and cool["until"] > self.now():
                status.update({"state": "cooling", "detail": cool["reason"], "until": cool["until"]})
        if status.get("state") == "ok":
            over = self._over_budget(vendor, vcfg)
            if over:
                status.update(over)
        return status

    def vendor_probe(self, vendor: str, fresh: bool = False, check_binary: bool = False) -> Dict[str, Any]:
        """适配器自己的本地检查（装没装、参数齐不齐、登没登录），不管设置里连没连接。缓存一分钟。"""
        adapter = self.adapters.get(vendor)
        if adapter is None:
            return {"state": "missing", "version": "", "detail": "没有适配器"}
        if self.cfg.get("demo") and vendor != "mock":
            return {"state": "ok", "version": "演示", "detail": "演示模式：由模拟执行端扮演", "demo": True}
        requested = time.monotonic()
        with self._probe_locks[vendor]:
            cached = self._status_cache.get(vendor)
            if cached is not None and requested - cached[0] < STATUS_TTL_S:
                checked = cached[1] if check_binary else cached[0]
                if not fresh or checked >= requested:
                    return dict(cached[2])
            if check_binary and isinstance(adapter, CliAdapter):
                adapter.clear_probes()
            try:
                status = adapter.status()
            except Exception as exc:
                status = {"state": "missing", "version": "", "detail": str(exc)}
            finished = time.monotonic()
            binary_checked = finished if check_binary else (cached[1] if cached else 0.0)
            self._status_cache[vendor] = (finished, binary_checked, status)
            return dict(status)

    def vendor_installs(self, vendor: str) -> List[Dict[str, Any]]:
        """这台机器上找到的安装，给设置页的“程序位置”下拉框用。演示模式不去找。"""
        adapter = self.adapters.get(vendor)
        if self.cfg.get("demo") or adapter is None or not hasattr(adapter, "installs"):
            return []
        try:
            return adapter.installs()
        except Exception:
            return []

    def _over_budget(self, vendor: str, vcfg: Dict[str, Any], reader: Any = None) -> Optional[Dict[str, Any]]:
        """按量计费的执行端有每日预算：今天估算的花费到了上限就停，明天零点自动恢复。"""
        budget = vcfg.get("daily_budget_usd")
        if budget is None:
            return None
        local = time.localtime(self.now())
        day_start = time.mktime((local.tm_year, local.tm_mon, local.tm_mday, 0, 0, 0, 0, 0, -1))
        spent = float((reader or self.store).val("SELECT SUM(cost_usd) FROM usage WHERE vendor=? AND ts>=?",
                                                 (vendor, day_start), 0.0) or 0.0)
        if spent < float(budget):
            return None
        return {"state": "cooling", "until": day_start + 86400, "budget": True,
                "detail": "今天的预算用完了（约 $%.2f / $%.2f），明天自动恢复；也可以到设置页调高" % (spent, float(budget))}

    def vendor_ok(self, vendor: str) -> bool:
        return self.vendor_state(vendor).get("state") == "ok"

    def invalidate_status(self, vendor: Optional[str] = None) -> None:
        for name in (self._probe_locks if vendor is None else (vendor,)):
            with self._probe_locks[name]:
                self._status_cache.pop(name, None)

    def _expire_cooldowns(self) -> None:
        rows = self.store.q("SELECT vendor FROM cooldowns WHERE until>0 AND until<=?", (self.now(),))
        if not rows:
            return
        with self.store.tx() as tx:
            for row in rows:
                tx.x("UPDATE cooldowns SET until=0, reason='' WHERE vendor=?", (row["vendor"],))
                tx.emit("vendor.updated", payload={"vendor": row["vendor"], "state": "ok"})

    def cool_down(self, tx: Any, vendor: str, until: float, reason: str) -> None:
        tx.x("INSERT INTO cooldowns(vendor, until, reason) VALUES(?,?,?) "
             "ON CONFLICT(vendor) DO UPDATE SET until=excluded.until, reason=excluded.reason",
             (vendor, until, reason))
        tx.emit("vendor.updated", payload={"vendor": vendor, "state": "cooling", "until": until})

    # ------------------------------------------------------------ 运行
    def new_run(self, tx: Any, spec: Any, session_key: str) -> str:
        """登记一次运行。真正起进程由对账循环做，所以这里崩溃也不会丢。"""
        tx.x("INSERT INTO runs(id, task_id, dispatch_id, kind, vendor, model, effort, access, session_key,"
             " state, spec_json, prompt_sha, created_at) VALUES(?,?,?,?,?,?,?,?,?, 'starting', ?,?,?)",
             (spec.run_id, spec.task_id, spec.dispatch_id, spec.kind, spec.vendor, spec.model,
              spec.effort, spec.access, session_key, dumps(spec.to_dict()),
              hashlib.sha256((spec.system + spec.prompt).encode("utf-8")).hexdigest()[:16], tx.now()))
        return spec.run_id

    def _spawn_runs(self) -> None:
        rows = self.store.q("SELECT * FROM runs WHERE state='starting' AND pid=0 ORDER BY created_at")
        if not rows:
            return
        live = self.store.q("SELECT vendor, kind FROM runs WHERE state='running'")
        per_vendor: Dict[str, int] = {}
        for row in live:
            per_vendor[row["vendor"]] = per_vendor.get(row["vendor"], 0) + 1
        dispatch_live = sum(1 for row in live if row["kind"] != "host")
        now = self.now()
        for run in rows:
            run_id, vendor = run["id"], run["vendor"]
            if self._return_unavailable(run, 0) or self._write_slot_busy(self.store, run_id):
                continue
            vmax = int(((self.cfg.get("vendors") or {}).get(vendor) or {}).get("max_parallel", 2))
            if per_vendor.get(vendor, 0) >= vmax:
                continue
            if run["kind"] != "host" and dispatch_live >= int(self.guards["max_parallel"]):
                continue
            cool = self.store.one("SELECT until, last_spawn FROM cooldowns WHERE vendor=?", (vendor,))
            if cool is not None:
                if cool["until"] > now:
                    continue
                if now - (cool["last_spawn"] or 0) < float(self.guards["spawn_gap_s"]) and vendor != "mock":
                    continue
            if not self._claim_run(run_id, vendor, now):
                continue
            per_vendor[vendor] = per_vendor.get(vendor, 0) + 1
            if run["kind"] != "host":
                dispatch_live += 1
            self.pool.submit(self._launch, run)

    def _write_slot_busy(self, db: Any, run_id: str, reserve: bool = False) -> bool:
        task = db.one("SELECT t.id, t.project_id FROM runs r JOIN tasks t ON t.id=r.task_id"
                      " JOIN projects p ON p.id=t.project_id WHERE r.id=? AND r.state='starting'"
                      " AND r.access='write' AND p.is_git=0",
                      (run_id,))
        if not task:
            return False
        if db.one("SELECT 1 FROM runs WHERE task_id=? AND id!=? AND access='write'"
                  " AND (state='running' OR (state='starting' AND pid=-1))", (task["id"], run_id)):
            return True
        # 旧账本中已登记的运行也必须取得项目写入权；正常的写回合已在准备时取得。
        if reserve:
            return not self.reserve_inplace(db, task["project_id"], task["id"])
        return not self.inplace_available(db, task["project_id"], task["id"])

    def _launch_problem(self, reader: Any, run_id: str, vendor: str) -> str:
        if vendor == "mock" and self.cfg.get("demo"):
            row = reader.one("SELECT d.vendor, t.host_seat_json FROM runs r"
                             " LEFT JOIN dispatches d ON d.id=r.dispatch_id"
                             " LEFT JOIN tasks t ON t.id=r.task_id WHERE r.id=?", (run_id,))
            if row:
                vendor = row["vendor"] or loads(row["host_seat_json"], {}).get("vendor") or vendor
        vcfg = (self.cfg.get("vendors") or {}).get(vendor) or {}
        if not vcfg.get("enabled", True):
            return "%s 没有连接" % VENDOR_LABELS.get(vendor, vendor)
        over = self._over_budget(vendor, vcfg, reader=reader)
        return over["detail"] if over else ""

    def _return_unavailable(self, run: Dict[str, Any], expected_pid: int) -> bool:
        """未启动就失去席位。释放运行名额，通知回泵，初次派活重新选席，返工保留原记录。"""
        if not self._launch_problem(self.store, run["id"], run["vendor"]):
            return False
        with self.store.tx() as tx:
            reason = self._launch_problem(tx, run["id"], run["vendor"])
            if not reason:
                return False
            result = RunResult(failure="unavailable", error=reason)
            ok = tx.x("UPDATE runs SET state='finished', ended_at=?, failure=?, result_json=?"
                      " WHERE id=? AND state='starting' AND pid=?",
                      (tx.now(), result.failure, dumps(result.to_dict()), run["id"], expected_pid)).rowcount
            if not ok:
                return True
            tx.emit("run.finished", run["task_id"], run["dispatch_id"], run["id"],
                    payload={"ok": False, "failure": result.failure, "kind": run["kind"]})
            if run["kind"] == "host":
                tx.x("UPDATE host_inbox SET state='pending', claimed_run='' WHERE state='claimed' AND claimed_run=?",
                     (run["id"],))
                machine.touch_task(tx, run["task_id"], host="idle")
            else:
                d = tx.one("SELECT origin, rework FROM dispatches WHERE id=?", (run["dispatch_id"],))
                if d and d["origin"] != "kernel" and not d["rework"]:
                    machine.set_dispatch(tx, run["dispatch_id"], ("running",), state="queued", note=reason)
                else:
                    dispatcher.on_run_finished(self, tx, run, result)
        return True

    def _claim_run(self, run_id: str, vendor: str, now: float) -> bool:
        """认领一次待启动的运行：在账本里把 pid 从 0 改成 -1，改成了的那一方才去起进程。

        只靠内存里记"正在启动"不够：对账循环手里的那批行可能是旧的，起进程的线程刚好在这之间做完，
        同一次运行就会被起出两个进程——真实模式下等于同一个活调了两次模型。
        """
        with self.store.tx() as tx:
            if self._launch_problem(tx, run_id, vendor) or self._write_slot_busy(tx, run_id, reserve=True):
                return False
            claimed = tx.x("UPDATE runs SET pid=-1 WHERE id=? AND state='starting' AND pid=0", (run_id,)).rowcount
            if claimed:
                tx.x("INSERT INTO cooldowns(vendor, last_spawn) VALUES(?,?) "
                     "ON CONFLICT(vendor) DO UPDATE SET last_spawn=excluded.last_spawn", (vendor, now))
        return bool(claimed)

    def _launch(self, run: Dict[str, Any]) -> None:
        try:
            with self.task_lock(run["task_id"]):
                if not self.store.one("SELECT 1 FROM runs WHERE id=? AND state='starting' AND pid=-1", (run["id"],)):
                    return
                if self._return_unavailable(run, -1):
                    return
                if self._write_slot_busy(self.store, run["id"]):
                    with self.store.tx() as tx:
                        tx.x("UPDATE runs SET pid=0 WHERE id=? AND state='starting' AND pid=-1", (run["id"],))
                    return
                self.sup.launch(run)
        except Exception:
            self.log("起进程出错 %s：\n%s" % (run["id"], traceback.format_exc()))
            self._on_run_finished(run["id"], RunResult(ok=False, failure="crashed", error="启动时出错"))
        finally:
            self.kick()

    def _attach_runs(self) -> None:
        for run in self.store.q("SELECT * FROM runs WHERE state='running'"):
            if run["stop_reason"] == "cancel" and not run["stop_stage"]:
                self.sup.stop(run["id"], "cancel")
            self.sup.ensure_attached(run)

    def _on_run_finished(self, run_id: str, result: RunResult) -> None:
        """一次运行结束。全部在一个事务里完成，不做 IO；后续的慢动作交给对账循环。"""
        with self.store.tx() as tx:
            run = tx.one("SELECT * FROM runs WHERE id=?", (run_id,))
            if run is None or run["state"] not in ("starting", "running"):
                return
            result = apply_stop_reason(result, run["stop_reason"])
            started = run["started_at"] or run["created_at"]
            tx.x("UPDATE runs SET state='finished', ended_at=?, failure=?, result_json=? WHERE id=?",
                 (tx.now(), result.failure, dumps(result.to_dict()), run_id))
            usage = result.usage or {}
            cost = float(usage.get("cost_usd") or 0)
            if result.cumulative_cost is not None and run["kind"] == "host":
                previous = tx.val("SELECT host_cost FROM tasks WHERE id=?", (run["task_id"],), 0.0)
                cost = max(0.0, float(result.cumulative_cost) - float(previous or 0))
                tx.x("UPDATE tasks SET host_cost=? WHERE id=?", (float(result.cumulative_cost), run["task_id"]))
            # 名义上的执行端：演示模式下实际跑的是模拟执行端，但用量和冷却都记在名义执行端名下
            if run["dispatch_id"]:
                nominal = tx.val("SELECT vendor FROM dispatches WHERE id=?", (run["dispatch_id"],), "") or run["vendor"]
            else:
                seat = loads(tx.val("SELECT host_seat_json FROM tasks WHERE id=?", (run["task_id"],), "{}"), {})
                nominal = seat.get("vendor") or run["vendor"]
            tx.x("INSERT INTO usage(ts, task_id, dispatch_id, run_id, vendor, model, input_tokens,"
                 " cached_tokens, output_tokens, cost_usd, duration_ms) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                 (tx.now(), run["task_id"], run["dispatch_id"], run_id, nominal, run["model"],
                  int(usage.get("input") or 0), int(usage.get("cached") or 0),
                  int(usage.get("output") or 0), cost, int((tx.now() - started) * 1000)))
            tx.emit("usage.recorded", run["task_id"], run["dispatch_id"], run_id,
                    payload={"vendor": nominal})
            self._vendor_feedback(tx, nominal, result)
            tx.emit("run.finished", run["task_id"], run["dispatch_id"], run_id,
                    payload={"ok": result.ok, "failure": result.failure, "kind": run["kind"]})
            if run["kind"] == "host":
                host.on_turn_finished(self, tx, run, result)
            else:
                dispatcher.on_run_finished(self, tx, run, result)

    def _vendor_feedback(self, tx: Any, vendor: str, result: RunResult) -> None:
        """被动记录执行端的健康状况：限流就冷却，连续失败就暂停一会儿。"""
        if result.failure == "rate_limit":
            until = result.reset_at if result.reset_at and result.reset_at > tx.now() \
                else tx.now() + float(self.guards["rate_limit_cooldown_s"])
            self.cool_down(tx, vendor, until, "被限流")
            return
        streak = int(tx.val("SELECT fail_streak FROM cooldowns WHERE vendor=?", (vendor,), 0))
        if result.ok or result.failure in ("timeout", "interrupted", "empty", "refusal"):
            if streak:
                tx.x("UPDATE cooldowns SET fail_streak=0 WHERE vendor=?", (vendor,))
            return
        streak += 1
        tx.x("INSERT INTO cooldowns(vendor, fail_streak) VALUES(?,?) "
             "ON CONFLICT(vendor) DO UPDATE SET fail_streak=excluded.fail_streak", (vendor, streak))
        if streak >= int(self.guards["vendor_fail_streak"]):
            self.cool_down(tx, vendor, tx.now() + float(self.guards["vendor_pause_s"]),
                           "连续 %d 次失败，暂停一会儿" % streak)
            tx.x("UPDATE cooldowns SET fail_streak=0 WHERE vendor=?", (vendor,))

    # ------------------------------------------------------------ 项目
    def add_project(self, path: str, name: str = "") -> Dict[str, Any]:
        real = os.path.realpath(os.path.expanduser(path or ""))
        if not os.path.isdir(real):
            raise Refused("找不到文件夹 %s" % path, 2)
        is_git = worktrees.is_repo(real)
        if is_git:
            real = os.path.realpath(worktrees.toplevel(real))
        base_branch = worktrees.current_branch(real) if is_git else ""
        with self.store.tx() as tx:
            existing = tx.one("SELECT * FROM projects WHERE path=?", (real,))
            if existing is not None:
                return existing
            pid = "P-%d" % tx.counter("project_seq")
            tx.x("INSERT INTO projects(id, name, path, is_git, base_branch, created_at) VALUES(?,?,?,?,?,?)",
                 (pid, name.strip() or os.path.basename(real), real, 1 if is_git else 0, base_branch, tx.now()))
            tx.emit("kernel.notice", payload={"text": "添加了项目 %s" % real})
            return tx.one("SELECT * FROM projects WHERE id=?", (pid,))

    def project(self, project_id: str) -> Dict[str, Any]:
        row = self.store.one("SELECT * FROM projects WHERE id=?", (project_id,))
        if row is None:
            raise Refused("没有项目 %s" % project_id, 2)
        row["config"] = project_config(row["config_json"])
        return row

    def repo_suggestion(self, project: Dict[str, Any]) -> Dict[str, Any]:
        """项目目录里自带的配置建议和职位卡。只是给人看的，采用之前不生效。"""
        values, digest, problem = repo_config(project["path"])
        roles_dir = Path(project["path"]) / ".aagent" / "roles"
        try:
            role_files = sorted(f.name for f in roles_dir.glob("*.md"))
        except OSError:
            role_files = []
        adopted = bool(digest) and project["config"].get("adopted_repo_config") == digest
        return {"present": bool(digest), "digest": digest, "adopted": adopted, "problem": problem,
                "values": values, "role_files": role_files}

    def project_of(self, task: Dict[str, Any]) -> Dict[str, Any]:
        return self.project(task["project_id"])

    def update_project(self, project_id: str, patch: Dict[str, Any]) -> Dict[str, Any]:
        """人在设置页改项目配置。带 adopt_repo_config（指纹）时，把项目自带的配置建议抄进账本。"""
        project = self.project(project_id)
        try:
            clean = sanitize_project_config(patch)
        except ValueError as exc:
            raise Refused(str(exc), 2)
        adopt = str(patch.get("adopt_repo_config") or "")
        if adopt:
            values, digest, problem = repo_config(project["path"])
            if problem:
                raise Refused(problem, 2)
            if not digest or digest != adopt:
                raise Refused("项目自带的配置文件刚才变了，刷新后重新看一眼再采用。")
            clean = dict(values)
            clean["adopted_repo_config"] = digest
        if "rules_file" in clean and clean["rules_file"]:
            if not (Path(project["path"]) / clean["rules_file"]).is_file():
                raise Refused("项目里没有 %s 这个文件" % clean["rules_file"], 2)
        with self.store.tx() as tx:
            row = tx.one("SELECT * FROM projects WHERE id=?", (project_id,))
            if row is None:
                raise Refused("没有项目 %s" % project_id, 2)
            cfg = loads(row["config_json"], {})
            if adopt and "allow_commands" in clean:      # 允许清单只增不减：之前人点过“允许”的不能被冲掉
                merged = list(cfg.get("allow_commands") or [])
                merged += [c for c in clean["allow_commands"] if c not in merged]
                clean["allow_commands"] = merged
            cfg.update(clean)
            base = clean.get("base_branch") or row["base_branch"]
            name = str(patch.get("name") or "").strip()[:60] or row["name"]
            tx.x("UPDATE projects SET config_json=?, base_branch=?, name=? WHERE id=?",
                 (dumps(cfg), base, name, project_id))
            tx.emit("kernel.notice", payload={"text": "项目 %s 的配置已更新" % name, "roles": True})
        self._roles_cache.clear()
        return self.project(project_id)

    # ------------------------------------------------------------ 任务就绪（建工作树）
    def ensure_task_ready(self, task_id: str) -> Dict[str, Any]:
        """保证任务有工作目录和草稿目录。会做 git 操作，只能在工作线程里调。"""
        with self.worktree_lock(task_id):
            task = self.store.one("SELECT * FROM tasks WHERE id=?", (task_id,))
            if task is None:
                raise Refused("没有任务 %s" % task_id, 2)
            if task["state"] not in machine.TASK_OPEN:
                raise Refused("任务已结束，不能准备工作目录。")
            self.scratch_dir(task_id)
            if task["worktree"] and os.path.isdir(task["worktree"]):
                return task
            project = self.project_of(task)
            pcfg = project["config"]
            if project["is_git"]:
                repo = project["path"]
                if not worktrees.has_commits(repo):
                    raise Refused("这个仓库还没有任何提交。先做一次初始提交，再开任务。")
                base_branch = project["base_branch"] or worktrees.current_branch(repo)
                base_sha = worktrees.head_sha(repo, base_branch or "HEAD")
                wt = str(self.home / "worktrees" / project["id"] / task_id)
                branch = "aag/%s" % task_id
                worktrees.add_worktree(repo, wt, branch, base_sha)
                dispatcher.setup_worktree(self, repo, wt, pcfg)
            else:
                wt, branch, base_sha = project["path"], "", ""
            with self.store.tx() as tx:
                tx.x("UPDATE tasks SET worktree=?, branch=?, base_sha=? WHERE id=?",
                     (wt, branch, base_sha, task_id))
                machine.touch_task(tx, task_id)
            return self.store.one("SELECT * FROM tasks WHERE id=?", (task_id,))

    # ------------------------------------------------------------ 人用命令
    def create_task(self, project_id: str, text: str, mode: str = "") -> Dict[str, Any]:
        text = (text or "").strip()
        if not text:
            raise Refused("说点什么再发", 2)
        project = self.project(project_id)
        title = text.replace("\n", " ")[:40]
        with self.store.tx() as tx:
            task_id = "T-%d" % tx.counter("task_seq")
            tx.x("INSERT INTO tasks(id, project_id, title, state, created_at, updated_at)"
                 " VALUES(?,?,?, 'triage', ?,?)", (task_id, project["id"], title, tx.now(), tx.now()))
            tx.emit("task.updated", task_id, payload={"state": "triage", "created": True})
        self.post_message(task_id, text, mode)
        return self.store.one("SELECT * FROM tasks WHERE id=?", (task_id,))

    def post_message(self, task_id: str, text: str, mode: str = "") -> Dict[str, Any]:
        """人发一条消息。以 @职位 开头且只提到这一个职位就是直派，否则交给总调度。"""
        text = (text or "").strip()
        if not text:
            raise Refused("说点什么再发", 2)
        task = self.store.one("SELECT * FROM tasks WHERE id=?", (task_id,))
        if task is None:
            raise Refused("没有任务 %s" % task_id, 2)
        if task["state"] not in machine.TASK_OPEN:
            raise Refused("这个任务%s了，不能再发消息。新开一个任务吧。" % machine.TASK_LABEL[task["state"]])
        project = self.project_of(task)
        roles = self.roles(project["path"])
        parsed = roles_mod.parse_mentions(text, roles)
        leading = roles.get(parsed["leading"]) if parsed["leading"] else None
        direct = (leading is not None and not leading.host and len(parsed["mentions"]) == 1)
        with self.store.tx() as tx:
            machine.post_message(tx, task_id, "human", "你", text, parsed["mentions"],
                                 {"route": "direct" if direct else "host"})
            tx.x("UPDATE tasks SET auto_turns=0 WHERE id=?", (task_id,))
            paused = tx.one("SELECT id FROM decisions WHERE task_id=? AND kind='interrupted' AND state='open'",
                            (task_id,))
            if paused is not None:      # 打断之后人又发话了：自动解除暂停
                machine.close_decision(tx, paused["id"], {"answer": "continue"})
                machine.unblock_if_clear(tx, task_id)
            if not direct:
                machine.inbox_put(tx, task_id, "human", "[人] " + text.replace("\n", " "))
                machine.touch_task(tx, task_id)
        if direct:
            use_mode = mode or leading.default_mode
            order = dispatcher.order_from_text(use_mode, parsed["rest"] or text)
            try:
                dispatch = dispatcher.create_dispatch(self, task_id, leading.id, use_mode, order,
                                                      origin="human")
            except Refused as exc:
                with self.store.tx() as tx:
                    machine.post_message(tx, task_id, "system", "内核", exc.message, meta={"level": "warn"})
                return {"route": "refused", "message": exc.message}
            return {"route": "direct", "dispatch": dispatch["id"]}
        self.kick()
        return {"route": "host"}

    def cancel_task(self, task_id: str) -> None:
        with self.task_lock(task_id), self.store.tx() as tx:
            task = machine.get_task(tx, task_id)
            if task["state"] not in machine.TASK_OPEN:
                return
            machine.set_task_state(tx, task_id, "cancelled")
            machine.set_blocked(tx, task_id, "", "")
            runs = tx.q("SELECT id FROM runs WHERE task_id=? AND state='running'", (task_id,))
        for run in runs:
            self.sup.stop(run["id"], "cancel")

    def close_task(self, task_id: str) -> None:
        with self.task_lock(task_id), self.store.tx() as tx:
            task = machine.get_task(tx, task_id)
            if task["state"] in machine.TASK_OPEN:
                machine.set_task_state(tx, task_id, "closed")
                machine.set_blocked(tx, task_id, "", "")

    def submit_by_human(self, task_id: str) -> Dict[str, Any]:
        """人直接送审。总调度不在场（断开、失败）时，直派的活采纳之后由人来走后面的门禁。"""
        return dispatcher.submit_task(self, task_id, actor="human")

    def interrupt_host(self, task_id: str) -> bool:
        run = self.store.one("SELECT id FROM runs WHERE session_key=? AND state='running'",
                             ("host:" + task_id,))
        if run is None:
            return False
        self.sup.stop(run["id"], "interrupt")
        return True

    def rotate_host(self, task_id: str) -> None:
        """换新会话：下一回合带着账本生成的简报重新开始。"""
        with self.store.tx() as tx:
            machine.get_task(tx, task_id)
            tx.x("UPDATE tasks SET host_session='', host_session_started=0, roster_sig='' WHERE id=?",
                 (task_id,))
            machine.post_message(tx, task_id, "system", "内核", "总调度下一回合会带着简报换一个新会话。")

    def resolve_decision(self, decision_id: str, answer: Dict[str, Any]) -> Dict[str, Any]:
        """处理待拍板收件箱里的一件事。"""
        row = self.store.one("SELECT * FROM decisions WHERE id=?", (decision_id,))
        if row is None or row["state"] != "open":
            raise Refused("这件事已经处理过了", 2)
        return dispatcher.resolve_decision(self, row, answer or {})

    # ------------------------------------------------------------ 设置
    def set_vendor_enabled(self, vendor: str, enabled: bool) -> None:
        if vendor not in (self.cfg.get("vendors") or {}):
            raise Refused("没有执行端 %s" % vendor, 2)
        with self._config_lock:
            save_user_config({"vendors": {vendor: {"enabled": bool(enabled)}}}, self.home)
            self.cfg["vendors"][vendor]["enabled"] = bool(enabled)
        self.invalidate_status(vendor)
        with self.store.tx() as tx:
            tx.emit("vendor.updated", payload={"vendor": vendor,
                                               "state": "ok" if enabled else "disabled"})

    def refresh_vendor(self, vendor: str) -> None:
        """只重查指定执行端的安装、参数与身份。"""
        if vendor not in self.adapters:
            raise Refused("没有执行端 %s" % vendor, 2)
        self.vendor_probe(vendor, fresh=True, check_binary=True)
        with self.store.tx() as tx:
            tx.emit("vendor.updated", payload={"vendor": vendor, "probe": True})

    def open_login(self, vendor: str) -> str:
        """在终端里打开官方 CLI 的登录命令，由人自己完成登录。A-Agent 不经手凭据。"""
        adapter = self.adapters.get(vendor)
        if not isinstance(adapter, CliAdapter):
            raise Refused("%s 不用在终端里登录" % VENDOR_LABELS.get(vendor, vendor), 2)
        if self.cfg.get("demo"):
            raise Refused("演示模式不用登录", 2)
        with self._probe_locks[vendor]:
            path = adapter.binary()
            if not path:
                raise Refused(adapter.not_found(), 2)
            argv = adapter.login_argv(path)
            folder = (self.home / "login" / vendor).resolve()
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            attempt = uuid.uuid4().hex
            target = folder / (attempt + ".command")
            fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o700)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(login_script(adapter.label, argv, target.with_suffix(".exit")))
            try:
                self.open_terminal(target)
            except (OSError, subprocess.SubprocessError) as exc:
                target.unlink(missing_ok=True)
                stderr = getattr(exc, "stderr", None)
                detail = stderr.decode("utf-8", "replace").strip()[:400] if isinstance(stderr, bytes) else ""
                raise Refused("打不开终端。可以在终端运行 %s。%s" % (shlex.join(argv), detail or exc), 2)
            # 较早的窗口只能写自己的回执。清掉上次调用的文件，保留本次供重启后的页面查询。
            for old in folder.iterdir():
                if not old.name.startswith(attempt) and re.fullmatch(r"[0-9a-f]{32}\.(command|exit|exit\.tmp)", old.name):
                    old.unlink(missing_ok=True)
            self._login_results.pop(vendor, None)
            return attempt

    def login_status(self, vendor: str, attempt: str) -> Dict[str, str]:
        if not isinstance(self.adapters.get(vendor), CliAdapter) or not re.fullmatch(r"[0-9a-f]{32}", attempt):
            raise Refused("没有这次登录", 2)
        with self._probe_locks[vendor]:
            cached = self._login_results.get(vendor)
            if cached and cached[0] == attempt:
                return dict(cached[1])
            target = self.home / "login" / vendor / (attempt + ".command")
            if not target.is_file():
                return {"state": "expired", "detail": "这次登录已失效，请查看当前登录窗口。"}
            try:
                receipt = target.with_suffix(".exit").read_text(encoding="utf-8")
            except FileNotFoundError:
                return {"state": "pending", "detail": "等待终端完成登录"}
            code, _, program = receipt.partition("\n")
            if code != "0":
                self.invalidate_status(vendor)  # 中断的登录也可能已经改变原账号状态
                result = {"state": "failed", "detail": "登录未完成，请查看终端提示（退出码 %s）。" % code}
            else:
                probe = self.vendor_probe(vendor, fresh=True)
                if not program or probe.get("path") != program:
                    result = {"state": "unconfirmed", "detail": "程序位置已变更，请重新检测当前程序。"}
                elif not probe.get("authenticated"):
                    result = {"state": "unconfirmed", "detail": "未能确认当前账号。请查看终端后重新检测。"}
                else:
                    result = {"state": "succeeded", "detail": "%s 已登录" % VENDOR_LABELS[vendor]}
            self._login_results[vendor] = (attempt, result)
        with self.store.tx() as tx:
            tx.emit("vendor.updated", payload={"vendor": vendor, "probe": True})
        return dict(result)

    def clear_cooldown(self, vendor: str) -> None:
        with self.store.tx() as tx:
            tx.x("UPDATE cooldowns SET until=0, reason='', fail_streak=0 WHERE vendor=?", (vendor,))
            tx.emit("vendor.updated", payload={"vendor": vendor, "state": "ok"})

    def update_settings(self, patch: Dict[str, Any]) -> None:
        clean: Dict[str, Any] = {}
        for vcfg in (patch.get("vendors") or {}).values() if isinstance(patch.get("vendors"), dict) else ():
            if isinstance(vcfg, dict) and "bin" in vcfg:
                clean_bin(vcfg["bin"])          # 先把形状不对的挡掉，免得改了一半
        if isinstance(patch.get("seats"), dict):
            clean["seats"] = {}
            for alias, change in patch["seats"].items():
                current = self.cfg["seats"].get(alias) or {}
                if current.get("vendor") == "gemini" and isinstance(change, dict) and change.get("model"):
                    model = str(change["model"])
                    adapter = self.adapters["gemini"]
                    if not adapter.has_price(model):
                        raise Refused(adapter.price_problem(model), 2)
            for alias, seat in patch["seats"].items():
                if alias in self.cfg["seats"] and isinstance(seat, dict):
                    item = {k: str(seat[k]) for k in ("model", "effort") if seat.get(k)}
                    if item:
                        clean["seats"][alias] = item
        if isinstance(patch.get("vendors"), dict):
            clean["vendors"] = {}
            for vendor, vcfg in patch["vendors"].items():
                if vendor in self.cfg["vendors"] and isinstance(vcfg, dict):
                    item = {}
                    if "bin" in vcfg and vendor in ("claude", "codex"):
                        item["bin"] = clean_bin(vcfg["bin"])
                    if "daily_budget_usd" in vcfg and vendor == "gemini":
                        item["daily_budget_usd"] = max(0.0, float(vcfg["daily_budget_usd"]))
                    if "max_parallel" in vcfg:
                        item["max_parallel"] = max(1, min(4, int(vcfg["max_parallel"])))
                    if item:
                        clean["vendors"][vendor] = item
        if clean:
            with self._config_lock:
                save_user_config(clean, self.home)
                for section, rows in clean.items():
                    for name, changes in rows.items():
                        self.cfg[section][name].update(changes)
            changed_vendors = set(clean.get("vendors", {}))
            changed_vendors.update(self.cfg["seats"][alias]["vendor"] for alias in clean.get("seats", {}))
            for vendor in changed_vendors:
                self.invalidate_status(vendor)
            self._roles_cache.clear()
            with self.store.tx() as tx:
                tx.emit("vendor.updated", payload={"vendor": "*"})

    def set_gemini_key(self, value: str) -> None:
        save_secret("gemini_api_key", (value or "").strip(), self.home)
        self.invalidate_status("gemini")
        with self.store.tx() as tx:
            tx.emit("vendor.updated", payload={"vendor": "gemini"})

    def save_role(self, data: Dict[str, Any]) -> Dict[str, Any]:
        text = roles_mod.render_card(data)
        role = roles_mod.parse_card(text, "自定义")
        problems = role.problems()
        if problems:
            raise Refused("职位卡有问题：" + "；".join(problems), 2)
        for alias in role.seats:
            if alias not in self.cfg["seats"]:
                raise Refused("席位别名 %s 不存在。可用的有：%s" % (alias, "、".join(self.cfg["seats"])), 2)
        path = self.home / "roles" / (role.id + ".md")
        path.write_text(text, encoding="utf-8")
        self._roles_cache.clear()
        with self.store.tx() as tx:
            tx.emit("kernel.notice", payload={"text": "职位 %s 已保存" % role.name, "roles": True})
        return role.public()
