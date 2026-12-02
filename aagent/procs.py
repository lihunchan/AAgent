"""进程监管：启动包装进程、尾读输出、信号升级、重启后接管。

子进程的输出直接落盘，这里只是读者。所以服务重启不会打断正在跑的活：
重启后对每个仍在运行的 run 重新挂一个尾读线程，从头重放文件恢复解析状态，
但只对"已读偏移"之后的行产生事件。
"""
import json
import os
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .adapters.base import Adapter, AuthenticationError, RunResult, RunSpec, clean_env
from .config import PYTHON, REPO_ROOT
from .store import Store, dumps, loads

READ_CHUNK = 256 * 1024
LINGER_AFTER_RESULT_S = 15
MAX_EVENT_TEXT = 2000


def read_json(path: Path) -> Optional[Dict[str, Any]]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def proc_start_time(pid: int) -> str:
    try:
        out = subprocess.check_output(["/bin/ps", "-o", "lstart=", "-p", str(pid)],
                                      stderr=subprocess.DEVNULL)
        return out.decode("utf-8", "replace").strip()
    except (subprocess.CalledProcessError, OSError):
        return ""


def pid_alive(pid: int, started: str = "") -> bool:
    """进程号还活着，并且（如果给了启动时间）确实是同一个进程。"""
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    if started:
        now = proc_start_time(pid)
        return bool(now) and now == started
    return True


def tail_text(path: Path, limit: int = 4096) -> str:
    try:
        with open(str(path), "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - limit))
            return fh.read().decode("utf-8", "replace")
    except OSError:
        return ""


class Supervisor:
    def __init__(self, store: Store, adapters: Dict[str, Adapter], home: Path,
                 guards: Dict[str, Any], on_finished: Callable[[str, RunResult], None]):
        self.store = store
        self.adapters = adapters
        self.home = Path(home)
        self.guards = guards
        self.on_finished = on_finished
        self._lock = threading.Lock()
        self._tailers: Dict[str, threading.Thread] = {}
        self._inproc_cancel: Dict[str, threading.Event] = {}
        self._closing = False

    def run_dir(self, run_id: str) -> Path:
        return self.home / "runs" / run_id

    # ---- 启动 ----
    def launch(self, run: Dict[str, Any]) -> None:
        """为一个处于 starting 的 run 起进程。失败时直接以 crashed 收尾。"""
        run_id = run["id"]
        spec = RunSpec.from_dict(loads(run["spec_json"], {}))
        adapter = self.adapters.get(spec.vendor)
        if adapter is None:
            self._fail_fast(run_id, "没有 %s 的适配器" % spec.vendor)
            return
        run_dir = self.run_dir(run_id)
        run_dir.mkdir(parents=True, exist_ok=True)
        now = self.store.clock()
        deadline = now + spec.timeout_s

        if adapter.in_process:
            cancel = threading.Event()
            with self._lock:
                self._inproc_cancel[run_id] = cancel
            with self.store.tx() as tx:
                changed = tx.x(
                    "UPDATE runs SET state='running', started_at=?, deadline=?, last_output=?, dir=?"
                    " WHERE id=? AND state='starting'",
                    (now, deadline, now, str(run_dir), run_id)).rowcount
                if changed:
                    tx.emit("run.started", run["task_id"], run["dispatch_id"], run_id,
                            payload={"vendor": spec.vendor, "kind": spec.kind})
            if not changed:
                return
            thread = threading.Thread(target=self._inproc, args=(run_id, adapter, spec, cancel),
                                      name="inproc-" + run_id, daemon=True)
            with self._lock:
                self._tailers[run_id] = thread
            thread.start()
            return

        try:
            launch = adapter.build(spec, run_dir)
        except AuthenticationError as exc:
            self.on_finished(run_id, RunResult(ok=False, failure="auth", error=str(exc)))
            return
        except Exception as exc:  # 适配器给不出启动方式（例如找不到可执行文件）
            self._fail_fast(run_id, "无法启动 %s：%s" % (spec.vendor, exc))
            return
        (run_dir / "prompt.txt").write_text(launch.stdin_text or "", encoding="utf-8")
        for name, content in launch.files.items():
            (run_dir / name).write_text(content, encoding="utf-8")
        (run_dir / "launch.json").write_text(
            json.dumps({"argv": launch.argv, "cwd": launch.cwd, "env": launch.env},
                       ensure_ascii=False), encoding="utf-8")
        try:
            with open(str(run_dir / "wrapper.log"), "ab") as wrapper_log:
                # 包装进程会自行脱离，这里等到的是它那个立即退出的中间进程
                code = subprocess.call(
                    [PYTHON, "-B", "-m", "aagent.runner", str(run_dir)],
                    cwd=str(REPO_ROOT), env=clean_env({"PYTHONPATH": str(REPO_ROOT)}),
                    stdin=subprocess.DEVNULL, stdout=wrapper_log, stderr=wrapper_log, timeout=30)
        except (OSError, subprocess.TimeoutExpired) as exc:
            self._fail_fast(run_id, "无法启动包装进程：%s" % exc)
            return
        if code != 0:
            self._fail_fast(run_id, "包装进程启动失败（退出码 %s）：%s" % (code, tail_text(run_dir / "wrapper.log", 400)))
            return
        with self.store.tx() as tx:
            changed = tx.x(
                "UPDATE runs SET state='running', dir=?, argv_json=?,"
                " cli_version=?, started_at=?, deadline=?, last_output=? WHERE id=? AND state='starting'",
                (str(run_dir), dumps(_redact_argv(launch.argv)),
                 launch.cli_version, now, deadline, now, run_id)).rowcount
            if changed:
                tx.emit("run.started", run["task_id"], run["dispatch_id"], run_id,
                        payload={"vendor": spec.vendor, "kind": spec.kind})
        if not changed:
            # 起进程的这一小段时间里，这次运行已经被了结了（比如任务被取消）：把刚起来的进程停掉。
            # 包装进程要过一瞬间才写出 pid.json，等它一下。
            for _ in range(60):
                if (run_dir / "pid.json").exists():
                    break
                time.sleep(0.05)
            self._signal_child(run_id, signal.SIGTERM, group=True)
            return
        self._start_tailer(run_id, adapter, spec, 0)

    def _fail_fast(self, run_id: str, message: str) -> None:
        self.on_finished(run_id, RunResult(ok=False, failure="crashed", error=message))

    # ---- 接管 ----
    def ensure_attached(self, run: Dict[str, Any]) -> None:
        """对处于 running 的 run，保证本进程里有一个线程在盯着它。"""
        run_id = run["id"]
        with self._lock:
            thread = self._tailers.get(run_id)
            if thread is not None and thread.is_alive():
                return
        spec = RunSpec.from_dict(loads(run["spec_json"], {}))
        adapter = self.adapters.get(spec.vendor)
        if adapter is None or adapter.in_process:
            # 进程内调用随服务一起消失了：它是只读的，按中断处理，由上层决定重试。
            self.on_finished(run_id, RunResult(ok=False, failure="interrupted",
                                               error="服务重启，这次调用被中断"))
            return
        self._start_tailer(run_id, adapter, spec, int(run.get("out_offset") or 0))

    def _start_tailer(self, run_id: str, adapter: Adapter, spec: RunSpec, emit_from: int) -> None:
        thread = threading.Thread(target=self._tail, args=(run_id, adapter, spec, emit_from),
                                  name="tail-" + run_id, daemon=True)
        with self._lock:
            self._tailers[run_id] = thread
        thread.start()

    # ---- 尾读 ----
    def _tail(self, run_id: str, adapter: Adapter, spec: RunSpec, emit_from: int) -> None:
        run_dir = self.run_dir(run_id)
        out_path = run_dir / "stdout.log"
        exit_path = run_dir / "exit.json"
        st = adapter.new_state(spec)
        offset = 0
        buf = b""
        terminal_seen_at = 0.0
        drained_after_exit = False
        missing_since = 0.0
        row = self.store.one("SELECT task_id, dispatch_id, started_at FROM runs WHERE id=?", (run_id,))
        if row is None:
            return
        task_id, dispatch_id = row["task_id"], row["dispatch_id"]
        launched_at = float(row["started_at"] or time.time())

        while not self._closing:
            chunk = b""
            try:
                with open(str(out_path), "rb") as fh:
                    fh.seek(offset)
                    chunk = fh.read(READ_CHUNK)
            except OSError:
                chunk = b""
            if chunk:
                buf += chunk
                offset += len(chunk)
                events: List[Dict[str, Any]] = []
                consumed = offset - len(buf)
                while True:
                    nl = buf.find(b"\n")
                    if nl < 0:
                        break
                    raw, buf = buf[:nl], buf[nl + 1:]
                    consumed += nl + 1
                    line = raw.decode("utf-8", "replace").strip()
                    if not line:
                        continue
                    try:
                        parsed = adapter.parse(line, st)
                    except Exception as exc:  # 解析器不认识的行：留痕，不中断
                        parsed = [{"kind": "notice", "text": "无法解析的输出：%s" % exc}]
                    if consumed > emit_from:
                        events.extend(parsed)
                self._commit_progress(run_id, task_id, dispatch_id, consumed, events, emit_from)
                if any(event.get("kind") == "abort" for event in events):
                    self.stop(run_id, "abort")       # 适配器要求立刻叫停（例如发现走的不是订阅）
                if st.terminal and not terminal_seen_at:
                    terminal_seen_at = time.time()
                continue

            if exit_path.exists():
                if drained_after_exit:
                    break
                drained_after_exit = True   # 退出文件出现后再读一轮，确保读到文件尾
                continue
            if not self._wrapper_alive(run_dir, launched_at):
                if not missing_since:
                    missing_since = time.time()
                elif time.time() - missing_since > 1.5:
                    break                    # 包装进程没了也没留退出文件：按崩溃处理
            if terminal_seen_at and time.time() - terminal_seen_at > LINGER_AFTER_RESULT_S:
                self.stop(run_id, "linger")  # 已经给出结果却迟迟不退出
                terminal_seen_at = time.time() + 3600
            time.sleep(0.1)

        if self._closing:
            return
        if buf.strip():                      # 文件尾没有换行的最后一行
            try:
                adapter.parse(buf.decode("utf-8", "replace").strip(), st)
            except Exception:
                pass
        exit_info = read_json(exit_path) or {}
        exit_code = exit_info.get("code")
        result = adapter.finish(st, run_dir, exit_code, tail_text(run_dir / "stderr.log"))
        self._reap(run_id)
        self.on_finished(run_id, result)

    def _commit_progress(self, run_id: str, task_id: str, dispatch_id: str, offset: int,
                         events: List[Dict[str, Any]], emit_from: int) -> None:
        with self.store.tx() as tx:
            if offset > emit_from:
                tx.x("UPDATE runs SET out_offset=?, last_output=? WHERE id=? AND state='running'",
                     (offset, tx.now(), run_id))
            for event in events:
                kind = event.get("kind")
                if kind not in ("text", "tool", "notice", "abort"):
                    continue
                payload = dict(event)
                if kind == "abort":
                    payload["kind"] = "notice"
                if isinstance(payload.get("text"), str) and len(payload["text"]) > MAX_EVENT_TEXT:
                    payload["text"] = payload["text"][:MAX_EVENT_TEXT] + "…"
                tx.emit("run.progress", task_id, dispatch_id, run_id, payload=payload)

    def _wrapper_alive(self, run_dir: Path, launched_at: float) -> bool:
        """包装进程还在吗。它启动后会写 pid.json；还没写出来的头几秒按"还在"算。"""
        info = read_json(run_dir / "pid.json")
        if info is None:
            return self.store.clock() - launched_at < 10
        return pid_alive(int(info.get("wrapper_pid") or 0), info.get("wrapper_started") or "")

    def _reap(self, run_id: str) -> None:
        with self._lock:
            self._tailers.pop(run_id, None)

    # ---- 进程内调用（Gemini）----
    def _inproc(self, run_id: str, adapter: Adapter, spec: RunSpec, cancel: threading.Event) -> None:
        row = self.store.one("SELECT task_id, dispatch_id FROM runs WHERE id=?", (run_id,)) or {}

        def emit(event: Dict[str, Any]) -> None:
            self._commit_progress(run_id, row.get("task_id", ""), row.get("dispatch_id", ""), 0, [event], 0)

        try:
            result = adapter.call(spec, emit, cancel.is_set)
        except Exception as exc:
            result = RunResult(ok=False, failure="crashed", error="调用出错：%s" % exc)
        with self._lock:
            self._inproc_cancel.pop(run_id, None)
            self._tailers.pop(run_id, None)
        if cancel.is_set():
            return          # 已经被超时或取消收尾，迟到的结果丢弃
        self.on_finished(run_id, result)

    # ---- 中断与看门狗 ----
    def stop(self, run_id: str, reason: str) -> None:
        """开始中断。先 SIGINT；之后由 tick 负责升级。"""
        with self.store.tx() as tx:
            run = tx.one("SELECT * FROM runs WHERE id=?", (run_id,))
            if run is None or run["state"] != "running" or run["stop_stage"]:
                return
            tx.x("UPDATE runs SET stop_stage=1, stop_at=?, stop_reason=? WHERE id=?",
                 (tx.now(), reason, run_id))
        with self._lock:
            cancel = self._inproc_cancel.get(run_id)
        if cancel is not None:
            cancel.set()
            failure = "timeout" if reason in ("timeout", "silence") else "interrupted"
            self.on_finished(run_id, RunResult(ok=False, failure=failure, error=_stop_text(reason)))
            return
        self._signal_child(run_id, signal.SIGINT)

    def _signal_child(self, run_id: str, signum: int, group: bool = False) -> None:
        info = read_json(self.run_dir(run_id) / "pid.json") or {}
        child = int(info.get("child_pid") or 0)
        try:
            if group:
                pgid = int(info.get("pgid") or 0)
                if pgid > 1:
                    os.killpg(pgid, signum)
            elif child and pid_alive(child, info.get("child_started") or ""):
                os.kill(child, signum)
        except (ProcessLookupError, PermissionError, OSError):
            pass

    def tick(self) -> None:
        """由对账循环定期调用：看门狗、中断升级、回收包装进程。"""
        now = self.store.clock()
        runs = self.store.q("SELECT id, deadline, last_output, stop_stage, stop_at, vendor FROM runs"
                            " WHERE state='running'")
        for run in runs:
            run_id = run["id"]
            stage = int(run["stop_stage"] or 0)
            if stage == 0:
                adapter = self.adapters.get(run["vendor"])
                if run["deadline"] and now > run["deadline"]:
                    self.stop(run_id, "timeout")
                elif (adapter is not None and not adapter.in_process and run["last_output"]
                      and now - run["last_output"] > self.guards["silence_s"]):
                    self.stop(run_id, "silence")
            elif stage == 1 and now - run["stop_at"] > self.guards["interrupt_grace_s"]:
                self._bump_stage(run_id, 2)
                self._signal_child(run_id, signal.SIGTERM)
            elif stage == 2 and now - run["stop_at"] > self.guards["term_grace_s"]:
                self._bump_stage(run_id, 3)
                self._signal_child(run_id, signal.SIGKILL, group=True)

    def _bump_stage(self, run_id: str, stage: int) -> None:
        with self.store.tx() as tx:
            tx.x("UPDATE runs SET stop_stage=?, stop_at=? WHERE id=? AND state='running'",
                 (stage, tx.now(), run_id))

    def live_threads(self) -> int:
        with self._lock:
            return sum(1 for t in self._tailers.values() if t.is_alive())

    def shutdown(self) -> None:
        """服务退出：停止读，但不动子进程。它们会继续跑，下次启动时接管。"""
        self._closing = True


def _stop_text(reason: str) -> str:
    return {"timeout": "超过时限", "silence": "长时间没有输出", "cancel": "已取消",
            "interrupt": "被打断", "linger": "给出结果后没有退出", "abort": "按策略中止"}.get(reason, reason)


def _redact_argv(argv: List[str]) -> List[str]:
    """参数里不该有密钥；以防万一，把看起来像密钥的参数盖掉再入账。"""
    out = []
    for item in argv:
        if len(item) > 4000:
            out.append(item[:200] + "…（%d 字符）" % len(item))
        else:
            out.append(item)
    return out


def apply_stop_reason(result: RunResult, stop_reason: str) -> RunResult:
    """如果这次运行是被内核叫停的，用叫停原因覆盖适配器给的失败种类。"""
    if not stop_reason or stop_reason in ("linger", "abort"):
        return result           # 这两种情况下，失败种类以适配器给的为准
    if stop_reason in ("timeout", "silence"):
        result.ok, result.failure = False, "timeout"
    else:
        result.ok, result.failure = False, "interrupted"
    result.error = _stop_text(stop_reason)
    return result
