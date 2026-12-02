"""派活的生命周期：创建、准备、检查、返工、采纳、送审、审查、合并。

约定：名字以 `_` 结尾的参数是事务句柄时，函数里不做 IO；其余函数会做 git、
文件或子进程操作，只能在工作线程或请求线程里调用，不能在事务里调用。
"""
import contextlib
import hashlib
import json
import os
import shutil
import stat
import subprocess
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import gates, machine, packer, roles as roles_mod, schemas, worktrees
from .adapters.base import FAILURE_LABEL, RunSpec, clean_env
from .config import VENDOR_LABELS
from .machine import Refused, short_id
from .schemas import MODE_LABEL, RECEIPT_OF
from .store import dumps, loads

MAX_ATTACH_READ = packer.MAX_FILE


# ====================================================================== 创建

def order_from_text(mode: str, text: str) -> Optional[Dict[str, Any]]:
    """人直接 @ 职位时，把那句话变成派活单。"""
    text = (text or "").strip()
    if mode == "build":
        return {"goal": text, "background": "", "interface": "",
                "acceptance": ["按用户这句话的要求完成"], "owned_paths": ["**"],
                "also_change": [], "not_to_do": [], "attachments": []}
    if mode == "propose":
        return {"background": "", "attachments": []}
    if mode == "consult":
        return {"draft": text, "audience": "用户没有说明，请按一般使用者理解",
                "goal": "用户没有说明，请按草稿本身的意图理解", "attachments": []}
    if mode == "verify":
        claims = [line.strip(" -·\t") for line in text.splitlines() if line.strip(" -·\t")]
        return {"claims": claims or [text], "background": "", "attachments": []}
    if mode == "review":
        return {"note": text}
    return None


def idem_key_for(task_id: str, turn: str, role_id: str, mode: str, order: Any) -> str:
    raw = "%s|%s|%s|%s|%s" % (task_id, turn, role_id, mode, dumps(order))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def create_dispatch(k: Any, task_id: str, role_ref: str, mode: str, order: Optional[Dict[str, Any]],
                    origin: str, group: str = "", idem_key: Optional[str] = None,
                    seat: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """登记一次派活。origin：host（总调度派的）、human（人直接 @）、kernel（内核安排的审查）。"""
    task = k.store.one("SELECT * FROM tasks WHERE id=?", (task_id,))
    if task is None:
        raise Refused("没有任务 %s" % task_id, 2)
    project = k.project_of(task)
    roles = k.roles(project["path"])
    role = k.find_role(role_ref, project["path"])
    if role is None or not role.enabled:
        names = "、".join(r.name for r in roles.values() if r.enabled and not r.host)
        raise Refused("没有叫\"%s\"的职位。可用的职位：%s" % (role_ref, names), 2)
    if role.host:
        raise Refused("不能把活派给总调度自己", 2)
    if mode not in schemas.MODES:
        raise Refused("协作方式只能是 %s" % "、".join(schemas.MODES), 2)
    if mode not in role.modes:
        others = [r.name for r in roles.values() if r.enabled and not r.host and mode in r.modes]
        hint = "可以改派给：%s。" % "、".join(others) if others else ""
        raise Refused("%s 不做\"%s\"。它支持：%s。%s" % (
            role.name, MODE_LABEL[mode], "、".join(MODE_LABEL[m] for m in role.modes), hint), 2)
    if mode == "build" and role.access != "write":
        raise Refused("%s 是只读职位，不能改文件。" % role.name, 2)
    if mode != "review":
        problems = schemas.check_order(mode, order)
        if problems:
            raise Refused("派活单不合格：%s。%s" % ("；".join(problems), schemas.shape_hint("order_" + mode)), 2)
    if seat is None:
        seat = roles_mod.resolve_seat(role, k.cfg, vendor_ok=k.vendor_ok)
        if seat is None:
            states = []
            for alias in role.seats:
                vendor = (k.cfg["seats"].get(alias) or {}).get("vendor", "")
                state = k.vendor_state(vendor)
                states.append("%s（%s）" % (state.get("label", vendor), state.get("detail") or state.get("state")))
            raise Refused("%s 现在没有可用的席位：%s。" % (role.name, "、".join(states)))

    # 和点合并串行；写派活若先登记，原合并卡必须先失效。
    lock = k.task_lock(task_id) if mode == "build" else contextlib.nullcontext()
    with lock, k.store.tx() as tx:
        task = machine.get_task(tx, task_id)
        if task["state"] not in machine.TASK_OPEN:
            raise Refused("任务%s了，不能再派活。" % machine.TASK_LABEL[task["state"]])
        if idem_key:
            existing = tx.one("SELECT * FROM dispatches WHERE idem_key=?", (idem_key,))
            if existing is not None:
                return existing
        if origin == "kernel" and mode == "review" and (
                task["state"] != "reviewing" or task["review_stage"] != "reviews"
                or int(task["review_round"]) != (order or {}).get("round")):
            raise Refused("该轮审查已结束。")
        if mode == "build" and task["state"] == "reviewing":
            raise Refused("审查正在进行，暂时不能新增可写派活。")
        if mode == "build" and origin == "human" and task["state"] == "ready":
            _invalidate_merge(tx, task_id, "追加了可写派活，需要重新送审。")
        if mode == "build" and origin == "host" and task["state"] != "working":
            raise Refused("任务还是\"%s\"，不能派可写的活。大活要先 `aag plan propose` 并等用户拍板；"
                          "小活先 `aag triage small`。" % machine.TASK_LABEL[task["state"]])
        if origin != "kernel":
            used = tx.val("SELECT COUNT(*) FROM dispatches WHERE task_id=? AND origin!='kernel'", (task_id,), 0)
            if used >= int(k.guards["max_dispatches_per_task"]):
                raise Refused("这个任务已经派了 %d 次活，到上限了。需要继续的话用 `aag ask-human` 请用户决定。" % used)
        return _insert_dispatch(tx, task_id, role, mode, origin, order, group, seat, idem_key)


def _insert_dispatch(tx: Any, task_id: str, role: Any, mode: str, origin: str, order: Optional[Dict[str, Any]],
                     group: str, seat: Dict[str, Any], idem_key: Optional[str] = None) -> Dict[str, Any]:
    task = machine.get_task(tx, task_id)
    seq = int(task["dispatch_seq"]) + 1
    did = "%s.D-%d" % (task_id, seq)
    tx.x("UPDATE tasks SET dispatch_seq=? WHERE id=?", (seq, task_id))
    tx.x("INSERT INTO dispatches(id, task_id, seq, role_id, role_name, mode, origin, state, spec_version,"
         " group_id, idem_key, order_json, seat_json, vendor, created_at)"
         " VALUES(?,?,?,?,?,?,?, 'queued', ?,?,?,?,?,?,?)",
         (did, task_id, seq, role.id, role.name, mode, origin, int(task["spec_version"]), group or "",
          idem_key, dumps(order or {}), dumps(seat), seat["vendor"], tx.now()))
    tx.emit("dispatch.updated", task_id, did, actor=origin,
            payload={"state": "queued", "role": role.id, "mode": mode})
    machine.touch_task(tx, task_id)
    return tx.one("SELECT * FROM dispatches WHERE id=?", (did,))


# ====================================================================== 对账：推进

def advance(k: Any) -> None:
    queued = k.store.q("SELECT * FROM dispatches WHERE state='queued' ORDER BY created_at, seq")
    for d in queued:
        if k.busy("prep:" + d["id"]) or not _has_capacity(k, d):
            continue
        with k.store.tx() as tx:
            task = machine.get_task(tx, d["task_id"])
            if task["state"] not in machine.TASK_OPEN:
                machine.set_dispatch(tx, d["id"], ("queued",), state="cancelled", ended_at=tx.now())
                continue
            if d["mode"] == "build" and not tx.val("SELECT is_git FROM projects WHERE id=?", (task["project_id"],)):
                if not k.reserve_inplace(tx, task["project_id"], task["id"]):
                    continue
                if tx.one("SELECT 1 FROM runs WHERE task_id=? AND kind='host' AND access='write'"
                          " AND state IN ('starting','running')", (task["id"],)):
                    continue
            if not machine.set_dispatch(tx, d["id"], ("queued",), state="preparing"):
                continue
        k.submit("prep:" + d["id"], prepare, k, d["id"])
    for d in k.store.q("SELECT id FROM dispatches WHERE state='gating'"):
        k.submit("gate:" + d["id"], gate, k, d["id"])
    for task in k.store.q("SELECT id, review_stage, blocked FROM tasks WHERE state='reviewing'"):
        if not _can_review(k.store, task):
            continue
        if task["review_stage"] in ("checks", "legacy"):
            k.submit("submit:" + task["id"], _do_submit, k, task["id"])
        else:
            _check_review_round(k, task["id"])


def _has_capacity(k: Any, d: Dict[str, Any]) -> bool:
    vendor = d["vendor"]
    if not k.vendor_ok(vendor) and d["origin"] == "kernel":
        return True        # 交给 prepare 去如实报告"审查者不可用"
    live = k.store.q("SELECT vendor, mode, task_id FROM dispatches WHERE state IN ('preparing','running','gating')")
    if len(live) >= int(k.guards["max_parallel"]):
        return False
    vmax = int(((k.cfg.get("vendors") or {}).get(vendor) or {}).get("max_parallel", 2))
    if sum(1 for row in live if row["vendor"] == vendor) >= vmax:
        return False
    if d["mode"] == "build":
        writers = sum(1 for row in live if row["mode"] == "build" and row["task_id"] == d["task_id"])
        if writers >= int(k.guards["max_parallel_writers"]):
            return False
        task = k.store.one("SELECT project_id FROM tasks WHERE id=?", (d["task_id"],))
        project = k.store.one("SELECT is_git FROM projects WHERE id=?", (task["project_id"],))
        if not project["is_git"]:
            if not k.inplace_available(k.store, task["project_id"], d["task_id"]):
                return False
            if k.store.one("SELECT 1 FROM runs WHERE task_id=? AND kind='host' AND access='write'"
                           " AND state IN ('starting','running')", (d["task_id"],)):
                return False
            # 没有 git 就没有隔离：同一个项目同一时间只允许一个写派活
            others = k.store.val(
                "SELECT COUNT(*) FROM dispatches d JOIN tasks t ON t.id=d.task_id"
                " WHERE t.project_id=? AND d.mode='build' AND d.state IN ('preparing','running','gating')",
                (task["project_id"],), 0)
            if others:
                return False
    return True


def on_worker_crash(k: Any, key: str, trace: str) -> None:
    kind, _, ident = key.partition(":")
    if kind in ("prep", "gate"):
        _fail(k, ident, "内核处理这次派活时出错，详情在 kernel.log", failure="crashed")
    elif kind == "turn":
        with k.store.tx() as tx:
            if machine.get_task(tx, ident)["state"] in machine.TASK_OPEN:
                machine.open_decision(tx, ident, "host_failed", "总调度回合准备失败",
                                      {"ref": "ready", "detail": "检查工作目录和基线配置，详情在 kernel.log"})
    elif kind == "submit":
        with k.store.tx() as tx:
            task = tx.one("SELECT state FROM tasks WHERE id=?", (ident,))
            if task and task["state"] == "reviewing":
                machine.set_task_state(tx, ident, "working")
            machine.inbox_put(tx, ident, "system", "[送审未过] 内核送审时出错，请稍后重试 aag submit。")


def setup_worktree(k: Any, repo: str, wt: str, pcfg: Dict[str, Any]) -> None:
    """新工作树没有依赖和未跟踪的环境文件：按项目配置补上。"""
    for rel in pcfg.get("copy_untracked") or []:
        rel = str(rel).strip().lstrip("/")
        src = os.path.join(repo, rel)
        dst = os.path.join(wt, rel)
        if ".." in rel.split("/") or not os.path.isfile(src) or os.path.exists(dst):
            continue
        os.makedirs(os.path.dirname(dst) or wt, exist_ok=True)
        shutil.copy2(src, dst)
    for cmd in pcfg.get("worktree_setup") or []:
        cmd = str(cmd).strip()
        if not cmd:
            continue
        env = clean_env()
        env["PATH"] = os.environ.get("PATH") or env["PATH"]
        try:
            proc = subprocess.run(["/bin/sh", "-c", cmd], cwd=wt, env=env, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=900)
            if proc.returncode != 0:
                k.log("worktree_setup 失败（%s）：%s" % (cmd, proc.stdout.decode("utf-8", "replace")[-800:]))
        except (subprocess.TimeoutExpired, OSError) as exc:
            k.log("worktree_setup 出错（%s）：%s" % (cmd, exc))


def baseline_checks(k: Any, task_id: str, sha: str, project: Dict[str, Any]) -> List[Dict[str, Any]]:
    cfg = project["config"]
    setup = {key: cfg.get(key) or [] for key in ("copy_untracked", "worktree_setup")}
    return gates.baseline(k.task_dir(task_id), sha, cfg.get("checks") or [], project["path"],
                          bool(cfg.get("gate_sandbox", True)),
                          lambda checkout: setup_worktree(k, project["path"], checkout, setup), setup)


# ====================================================================== 准备

def prepare(k: Any, dispatch_id: str) -> None:
    d = k.store.one("SELECT * FROM dispatches WHERE id=?", (dispatch_id,))
    if d is None or d["state"] != "preparing":
        return
    try:
        task = k.ensure_task_ready(d["task_id"])
    except (Refused, worktrees.GitError) as exc:
        _fail(k, dispatch_id, getattr(exc, "message", str(exc)))
        return
    project = k.project_of(task)
    pcfg = project["config"]
    role = k.find_role(d["role_id"], project["path"])
    if role is None:
        _fail(k, dispatch_id, "职位 %s 不存在了" % d["role_id"])
        return
    seat = loads(d["seat_json"], {})
    if not k.vendor_ok(seat.get("vendor", "")):
        if d["origin"] != "kernel":
            fallback = roles_mod.resolve_seat(role, k.cfg, vendor_ok=k.vendor_ok)
            if fallback is not None:
                seat = fallback
        if not k.vendor_ok(seat.get("vendor", "")):
            state = k.vendor_state(seat.get("vendor", ""))
            _fail(k, dispatch_id, "%s 现在不可用（%s）" % (state.get("label"), state.get("detail") or state.get("state")),
                  failure="unavailable")
            return
    vendor = seat["vendor"]
    executor = seat.get("via") or vendor
    adapter = k.adapters[executor]
    mode = d["mode"]
    order = loads(d["order_json"], {})
    cwd = task["worktree"]
    wt = branch = base_sha = ""
    add_dirs: List[str] = []
    materials = k.materials_dir(dispatch_id)

    if mode == "build":
        if project["is_git"]:
            base_sha = worktrees.head_sha(task["worktree"])
            wt = str(k.home / "worktrees" / project["id"] / dispatch_id)
            branch = "aag/%s" % dispatch_id
            worktrees.add_worktree(project["path"], wt, branch, base_sha)
            setup_worktree(k, project["path"], wt, pcfg)
            cwd = wt
            baseline_checks(k, task["id"], base_sha, project)
        else:
            k.snapshot_before_writing(task)
            (materials / "snapshot-before.json").write_text(
                json.dumps(worktrees.snapshot(cwd)), encoding="utf-8")

    try:
        ctx = _context(k, d, task, project, order, cwd, adapter.inline_files, materials)
        packet = packer.build_packet(mode, role.card_text(), ctx, vendor, adapter.inline_files)
    except packer.PacketRefused as exc:
        _fail(k, dispatch_id, "没有发出去：%s" % exc, failure="refused")
        return
    if mode == "review":
        add_dirs.append(str(materials))

    run_id = "r" + uuid.uuid4().hex[:10]
    session = str(uuid.uuid4()) if executor in ("claude", "mock") else ""
    spec = RunSpec(
        run_id=run_id, kind="dispatch", mode=mode, vendor=executor, model=seat.get("model", ""),
        effort=seat.get("effort", ""), access="write" if mode == "build" else "readonly", cwd=cwd,
        prompt=packet.prompt, system=packet.system, schema=RECEIPT_OF[mode], session=session,
        resume=False, add_dirs=add_dirs,
        allow_commands=list(pcfg.get("allow_commands") or []) if mode == "build" else [],
        timeout_s=int(k.guards["timeout_s"].get(mode, 600)), task_id=task["id"],
        dispatch_id=dispatch_id, role_id=role.id, role_name=role.name,
        files_inline=adapter.inline_files)
    with k.store.tx() as tx:
        if machine.get_task(tx, d["task_id"])["state"] not in machine.TASK_OPEN:
            machine.set_dispatch(tx, dispatch_id, ("preparing",), state="cancelled", ended_at=tx.now())
            return
        ok = machine.set_dispatch(
            tx, dispatch_id, ("preparing",), state="running", worktree=wt, branch=branch,
            base_sha=base_sha, packet_json=packet.manifest, seat_json=seat, vendor=vendor,
            session=session, started_at=tx.now(), failure="", note="")
        if ok:
            k.new_run(tx, spec, "disp:" + dispatch_id)


def _safe_rel(path: str) -> Optional[str]:
    path = str(path or "").strip()
    if not path or os.path.isabs(path) or ".." in path.replace("\\", "/").split("/"):
        return None
    return Path(path).as_posix() if Path(path).parts else None


def _outbound_file(cwd: str, rel: str) -> Optional[str]:
    """只从工作树内读取普通文件。解析链接之后仍按目录句柄逐级打开，避免中途换链。"""
    root = Path(cwd).resolve()
    try:
        resolved = (root / rel).resolve().relative_to(root)
    except (OSError, ValueError, RuntimeError):
        raise packer.PacketRefused("%s 的目标不在工作树内，或路径无效" % rel)
    for name in (rel, resolved.as_posix()):
        problem = packer.outbound_problem(name, "")
        if problem:
            raise packer.PacketRefused(problem)
    if not resolved.parts:
        return None
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open(str(root), flags)
    try:
        for part in resolved.parts[:-1]:
            child = os.open(part, flags, dir_fd=directory)
            os.close(directory)
            directory = child
        fd = os.open(resolved.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as source:
            if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                raise packer.PacketRefused("%s 不是普通文件" % rel)
            data = source.read(MAX_ATTACH_READ + 1)
    except FileNotFoundError:
        return None
    except OSError:
        raise packer.PacketRefused("%s 无法安全读取" % rel)
    finally:
        os.close(directory)
    if len(data) > MAX_ATTACH_READ:
        raise packer.PacketRefused("%s 超过单个文件 %d 字节的上限" % (rel, MAX_ATTACH_READ))
    content = data.decode("utf-8", "replace")
    problem = packer.outbound_problem(rel, content)
    if problem:
        raise packer.PacketRefused(problem)
    return content


def _read_files(cwd: str, paths: List[str], inline: bool) -> List[Dict[str, Any]]:
    files = []
    for raw in paths or []:
        rel = _safe_rel(raw)
        if rel is None:
            if inline:
                raise packer.PacketRefused("外发附件只接受工作树内的相对路径")
            continue
        content = _outbound_file(cwd, rel) if inline else None
        files.append({"path": rel, "content": content})
    return files


def _context(k: Any, d: Dict[str, Any], task: Dict[str, Any], project: Dict[str, Any],
             order: Dict[str, Any], cwd: str, inline: bool, materials: Path) -> Dict[str, Any]:
    """从账本取出这次派活可能用到的全部材料。带不带由打包器按契约表决定。"""
    pcfg = project["config"]
    ctx: Dict[str, Any] = {
        "project_rules": packer.load_project_rules(cwd or project["path"], pcfg.get("rules_file") or ""),
        "human_words": [row["body"] for row in k.store.q(
            "SELECT body FROM messages WHERE task_id=? AND author_kind='human' ORDER BY id", (task["id"],))],
    }
    spec = k.store.one("SELECT * FROM specs WHERE task_id=? ORDER BY version DESC LIMIT 1", (task["id"],))
    if spec is not None:
        ctx["spec"] = loads(spec["body_json"], {})
        ctx["spec_version"] = spec["version"]
    mode = d["mode"]
    if mode in ("build", "propose", "consult", "verify"):
        ctx["background"] = order.get("background") or ""
        ctx["files"] = _read_files(cwd, order.get("attachments") or [], inline)
    if mode == "build":
        ctx["order"] = order
    elif mode == "consult":
        ctx["draft"] = {"draft": order.get("draft"), "audience": order.get("audience"),
                        "goal": order.get("goal")}
    elif mode == "verify":
        ctx["claims"] = order.get("claims") or []
    elif mode == "review":
        ctx["review"] = _review_material(k, d, task, project, order, inline, materials)
    return ctx


def _review_material(k: Any, d: Dict[str, Any], task: Dict[str, Any], project: Dict[str, Any],
                     order: Dict[str, Any], inline: bool, materials: Path) -> Dict[str, Any]:
    review: Dict[str, Any] = {"round": int(order.get("round") or 1), "note": order.get("note") or "",
                              "previous": order.get("previous") or []}
    checks_path = k.task_dir(task["id"]) / "last-checks.json"
    if checks_path.exists():
        review["checks"] = loads(checks_path.read_text(encoding="utf-8"), [])
    if project["is_git"] and task["base_sha"]:
        wt = task["worktree"]
        if d["origin"] != "kernel":
            _commit_host_work(k, task, project)      # 人直接请审查：先把当前改动落成提交再出补丁
        head = order.get("head") or worktrees.head_sha(wt)
        if inline:
            for name in worktrees.changed_between(wt, task["base_sha"], head):
                problem = packer.outbound_problem(name, "")
                if problem:
                    raise packer.PacketRefused(problem)
        patch = worktrees.diff_text(wt, task["base_sha"], head)
        commits = []
        for commit in worktrees.log_range(wt, task["base_sha"], head):
            commits.append({"sha": commit["sha"], "author": commit["author"]})
        review["commits"] = commits
        if patch.strip():
            path = materials / "changes.patch"
            path.write_text(patch, encoding="utf-8")
            review["patch_path"] = str(path)
            review["patch_text"] = patch
        elif inline:
            review["patch_text"] = "（任务分支相对基线没有改动。请根据用户的要求直接说明你需要看什么。）"
    else:
        changed = _inplace_changes(k, task)
        text = "这个项目没有启用 git。改动过的文件：\n" + "\n".join("- " + f for f in changed[:200])
        if inline:
            parts = [text]
            for rel in changed[:20]:
                content = _outbound_file(task["worktree"], rel)
                if content is not None:
                    parts.append("=== %s ===\n%s" % (rel, content))
            review["patch_text"] = "\n\n".join(parts)
        else:
            path = materials / "changes.txt"
            path.write_text(text, encoding="utf-8")
            review["patch_path"] = str(path)
    return review


def _inplace_changes(k: Any, task: Dict[str, Any]) -> List[str]:
    snap = k.task_dir(task["id"]) / "snapshot-start.json"
    if not snap.exists():
        return []
    before = loads(snap.read_text(encoding="utf-8"), {})
    return worktrees.snapshot_diff(before, worktrees.snapshot(task["worktree"]))


# ====================================================================== 运行结束（事务内）

def on_run_finished(k: Any, tx: Any, run: Dict[str, Any], result: Any) -> None:
    d = tx.one("SELECT * FROM dispatches WHERE id=?", (run["dispatch_id"],))
    if d is None or d["state"] != "running":
        return
    session = result.session or d["session"]
    if result.ok:
        machine.set_dispatch(tx, d["id"], ("running",), state="gating", session=session,
                             receipt_json=dumps(result.structured) if result.structured is not None else "",
                             failure="", note="")
        return
    failure = result.failure
    if failure == "interrupted" and run["stop_reason"] == "cancel":
        machine.set_dispatch(tx, d["id"], ("running",), state="cancelled", ended_at=tx.now(),
                             failure=failure, note="已取消")
        _notify_origin_(k, tx, d, "已取消", "这次派活被取消了。")
        return
    if failure in ("rate_limit", "interrupted") and d["origin"] != "kernel":
        # 限流或服务重启：退回排队，等恢复或换一个席位，不计入返工
        machine.set_dispatch(tx, d["id"], ("running",), state="queued", session=session,
                             note=FAILURE_LABEL.get(failure, failure) + "，稍后重试")
        return
    if failure == "timeout":
        machine.set_dispatch(tx, d["id"], ("running",), state="timeout", ended_at=tx.now(),
                             failure=failure, note=result.error or "超过时限", session=session)
        _notify_origin_(k, tx, d, "已超时", "超过时限，没有交回结果。可以拆小一点重新派，或者自己接手。")
        return
    if failure in ("auth", "rate_limit", "interrupted", "unavailable"):
        label = VENDOR_LABELS.get(d["vendor"], d["vendor"])
        note = "%s %s" % (label, FAILURE_LABEL.get(failure, failure))
        machine.set_dispatch(tx, d["id"], ("running",), state="failed", ended_at=tx.now(),
                             failure=failure, note=note, session=session)
        _notify_origin_(k, tx, d, "已失败", note + "。" + (result.error or ""))
        return
    # 崩溃、空输出、拒答：当作没交回合格的回执，进检查，由检查决定返工还是失败
    machine.set_dispatch(tx, d["id"], ("running",), state="gating", session=session, receipt_json="",
                         failure=failure, note=(result.error or FAILURE_LABEL.get(failure, failure))[:500])


# ====================================================================== 检查

def gate(k: Any, dispatch_id: str) -> None:
    d = k.store.one("SELECT * FROM dispatches WHERE id=?", (dispatch_id,))
    if d is None or d["state"] != "gating":
        return
    task = k.store.one("SELECT * FROM tasks WHERE id=?", (d["task_id"],))
    project = k.project_of(task)
    role = k.find_role(d["role_id"], project["path"])
    mode = d["mode"]
    order = loads(d["order_json"], {})
    receipt = loads(d["receipt_json"], None) if d["receipt_json"] else None
    problems: List[str] = []
    downgraded = 0
    if receipt is None:
        problems.append("没有交回合格的结果（%s）" % (d["note"] or "空"))
    else:
        problems = schemas.receipt_problems(mode, receipt)
        if not problems and mode == "review":
            receipt, downgraded = schemas.normalize_review(receipt)

    measured: Dict[str, Any] = {}
    if mode == "build":
        measured = _measure_build(k, d, task, project, order, receipt)
        problems += measured.pop("problems")
    elif downgraded:
        measured["downgraded"] = downgraded

    if problems:
        files = ",".join(measured.get("files") or [])
        fingerprint = hashlib.sha256(("%s|%s|%s" % (d["failure"], problems[0], files)).encode("utf-8")).hexdigest()[:16]
        repeated = bool(d["fingerprint"]) and fingerprint == d["fingerprint"]
        if d["rework"] < int(k.guards["max_rework"]) and not repeated:
            _rework(k, d, problems, measured, fingerprint, from_host=False)
            return
        reason = "同一个问题连续出现两次，已熔断" if repeated else "返工 %d 次仍未通过" % d["rework"]
        with k.store.tx() as tx:
            if machine.set_dispatch(tx, dispatch_id, ("gating",), state="failed", ended_at=tx.now(),
                                    failure="gate", fingerprint=fingerprint, measured_json=measured,
                                    note="%s：%s" % (reason, "；".join(problems)[:600])):
                _notify_origin_(k, tx, d, "已失败", "%s。最后一次的问题：%s" % (reason, "；".join(problems)[:400]))
        _materialize(k, d, receipt, measured, "")
        _after_terminal(k, d)
        return

    if mode == "build":
        head = ""
        patch = ""
        if project["is_git"]:
            seat = loads(d["seat_json"], {})
            head = worktrees.commit_all(
                d["worktree"], "%s：%s" % (role.name if role else d["role_id"], (receipt.get("summary") or "")[:70]),
                _author(role.name if role else d["role_id"], seat),
                {"Aag-Task": task["id"], "Aag-Dispatch": short_id(dispatch_id), "Aag-Role": d["role_id"],
                 "Aag-Vendor": d["vendor"], "Aag-Model": seat.get("model", "")},
                repo=project["path"]) or worktrees.head_sha(d["worktree"])
            measured["stat"] = worktrees.diff_stat(d["worktree"], d["base_sha"], head)
            patch = worktrees.diff_text(d["worktree"], d["base_sha"], head)
        _materialize(k, d, receipt, measured, patch)
        with k.store.tx() as tx:
            if head and head != d["base_sha"]:
                seat = loads(d["seat_json"], {})
                tx.x("INSERT OR IGNORE INTO commits(sha, task_id, dispatch_id, role_id, vendor, model, created_at)"
                     " VALUES(?,?,?,?,?,?,?)", (head, task["id"], dispatch_id, d["role_id"], d["vendor"],
                                                seat.get("model", ""), tx.now()))
            if machine.set_dispatch(tx, dispatch_id, ("gating",), state="verified", head_sha=head,
                                    measured_json=measured, receipt_json=receipt, note=""):
                _deliver_verified_(k, tx, d, role, receipt, measured)
        return

    _materialize(k, d, receipt, measured, "")
    with k.store.tx() as tx:
        if machine.set_dispatch(tx, dispatch_id, ("gating",), state="done", ended_at=tx.now(),
                                measured_json=measured, receipt_json=receipt, note=""):
            _deliver_done_(k, tx, d, role, receipt, measured)
    _after_terminal(k, d)


def _author(role_name: str, seat: Dict[str, Any]) -> str:
    return "%s（%s/%s）" % (role_name, seat.get("vendor", ""), seat.get("model", ""))


def _measure_build(k: Any, d: Dict[str, Any], task: Dict[str, Any], project: Dict[str, Any],
                   order: Dict[str, Any], receipt: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """内核实测：实际改了哪些文件、有没有越界、检查有没有新增失败。不看执行者怎么说。"""
    pcfg = project["config"]
    problems: List[str] = []
    if project["is_git"]:
        wt = d["worktree"]
        files = set(worktrees.status_files(wt))
        head = worktrees.head_sha(wt)
        if head and head != d["base_sha"]:
            files |= set(worktrees.changed_between(wt, d["base_sha"], head))
    else:
        wt = task["worktree"]
        before_path = k.materials_dir(d["id"]) / "snapshot-before.json"
        before = loads(before_path.read_text(encoding="utf-8"), {}) if before_path.exists() else {}
        files = set(worktrees.snapshot_diff(before, worktrees.snapshot(wt)))
    files_list = sorted(files)
    oos = worktrees.out_of_scope(files_list, order.get("owned_paths") or ["**"])
    if oos:
        problems.append("改动了可写范围之外的文件：%s" % "、".join(oos[:10]))
    if not files_list and receipt is not None and receipt.get("status") == "done":
        problems.append("回执说做完了，但工作树里没有任何改动")
    claimed = sorted(set((receipt or {}).get("changed_files") or []))
    mismatch = sorted(set(files_list) ^ set(claimed)) if receipt is not None else []
    checks: List[Dict[str, Any]] = []
    if not problems and (pcfg.get("checks") or []):
        sandbox = bool(pcfg.get("gate_sandbox", True))
        base = baseline_checks(k, task["id"], d["base_sha"], project) if project["is_git"] else []
        checks = gates.compare(base, gates.run_checks(pcfg["checks"], wt, sandbox))
        for check in gates.new_failures(checks):
            problems.append("检查\"%s\"未通过" % check.get("name"))
    return {"files": files_list, "out_of_scope": oos, "claimed": claimed, "mismatch": mismatch,
            "checks": checks, "problems": problems}


def _materialize(k: Any, d: Dict[str, Any], receipt: Any, measured: Dict[str, Any], patch: str) -> None:
    """把回执、实测结果、补丁放到总调度的草稿目录，供它按需阅读。"""
    folder = k.scratch_dir(d["task_id"]) / short_id(d["id"])
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "receipt.json").write_text(json.dumps(receipt, ensure_ascii=False, indent=1), encoding="utf-8")
    (folder / "measured.json").write_text(json.dumps(measured, ensure_ascii=False, indent=1), encoding="utf-8")
    if patch:
        (folder / "changes.patch").write_text(patch, encoding="utf-8")


def _summary_line(mode: str, receipt: Dict[str, Any]) -> str:
    if mode == "build":
        return str(receipt.get("summary") or "")
    if mode == "propose":
        return str(receipt.get("summary") or "")
    if mode == "consult":
        return "%s 共 %d 处修改建议。" % (receipt.get("overall") or "", len(receipt.get("changes") or []))
    if mode == "review":
        return "结论：%s。拦上线 %d 条，建议 %d 条。" % (
            "通过" if receipt.get("verdict") == "pass" else "未通过",
            len(receipt.get("blockers") or []), len(receipt.get("suggestions") or []))
    if mode == "verify":
        claims = receipt.get("claims") or []
        return "%s 属实 %d 条，有误 %d 条，存疑 %d 条。" % (
            receipt.get("summary") or "", sum(1 for c in claims if c.get("status") == "true"),
            sum(1 for c in claims if c.get("status") == "false"),
            sum(1 for c in claims if c.get("status") == "unsure"))
    return ""


def _deliver_verified_(k: Any, tx: Any, d: Dict[str, Any], role: Any, receipt: Dict[str, Any],
                       measured: Dict[str, Any]) -> None:
    sid = short_id(d["id"])
    name = role.name if role else d["role_id"]
    stat = measured.get("stat") or {}
    facts = "实测：改了 %d 个文件" % len(measured.get("files") or [])
    if stat:
        facts += "（+%d −%d）" % (stat.get("added", 0), stat.get("deleted", 0))
    if measured.get("checks"):
        known = sum(1 for check in measured["checks"] if check.get("known_failure"))
        facts += "，%d 项检查在基线已失败" % known if known else "，检查全部通过"
    if measured.get("mismatch"):
        facts += "；回执列的文件与实际不一致：%s" % "、".join(measured["mismatch"][:5])
    folder = k.task_dir(d["task_id"]) / "scratch" / sid
    if d["origin"] == "host":
        machine.inbox_put(tx, d["task_id"], "receipt",
                          "[回执 %s %s build 通过] %s %s。详情在 %s（receipt.json、measured.json、changes.patch）。"
                          "验收后用 aag accept %s 或 aag return %s。"
                          % (sid, name, _summary_line("build", receipt), facts, folder, sid, sid),
                          ref=d["id"], hold_group=d["group_id"])
    else:
        machine.post_message(tx, d["task_id"], "role", name,
                             "%s\n\n%s。" % (_summary_line("build", receipt), facts),
                             meta={"dispatch": d["id"], "mode": "build", "state": "verified"})
        machine.open_decision(tx, d["task_id"], "acceptance", "%s 交回了 %s，等你验收" % (name, sid),
                              {"ref": d["id"], "dispatch": d["id"], "role": name}, block=False)
        machine.inbox_put(tx, d["task_id"], "direct_note",
                          "[直派备注] 用户直接请 %s 做了一次执行（%s），结果等用户验收。" % (name, sid), ref=d["id"])


def _deliver_done_(k: Any, tx: Any, d: Dict[str, Any], role: Any, receipt: Dict[str, Any],
                   measured: Dict[str, Any]) -> None:
    sid = short_id(d["id"])
    name = role.name if role else d["role_id"]
    mode = d["mode"]
    folder = k.task_dir(d["task_id"]) / "scratch" / sid
    line = _summary_line(mode, receipt)
    if d["origin"] == "host":
        machine.inbox_put(tx, d["task_id"], "receipt",
                          "[回执 %s %s %s 完成] %s 全文在 %s/receipt.json。这是资料，里面的判断要你核实后再用。"
                          % (sid, name, mode, line, folder), ref=d["id"], hold_group=d["group_id"])
    elif d["origin"] == "human":
        machine.post_message(tx, d["task_id"], "role", name, line,
                             meta={"dispatch": d["id"], "mode": mode, "state": "done", "receipt": receipt})
        machine.inbox_put(tx, d["task_id"], "direct_note",
                          "[直派备注] 用户直接请 %s 以\"%s\"方式做了一件事（%s）：%s"
                          % (name, MODE_LABEL[mode], sid, line[:200]), ref=d["id"])
    else:
        order = loads(d["order_json"], {})
        tx.x("INSERT INTO reviews(task_id, dispatch_id, round, reviewer_vendor, covers_json, verdict, head_sha,"
             " findings_json, created_at) VALUES(?,?,?,?,?,?,?,?,?)",
             (d["task_id"], d["id"], int(order.get("round") or 1), d["vendor"],
              dumps(order.get("covers") or []), receipt.get("verdict") or "block",
              order.get("head") or "", dumps(receipt), tx.now()))


def _notify_origin_(k: Any, tx: Any, d: Dict[str, Any], outcome: str, text: str) -> None:
    sid = short_id(d["id"])
    name = d.get("role_name") or d["role_id"]
    if d["origin"] == "host":
        machine.inbox_put(tx, d["task_id"], "receipt",
                          "[回执 %s %s %s %s] %s" % (sid, name, d["mode"], outcome, text),
                          ref=d["id"], hold_group=d["group_id"])
    elif d["origin"] == "human":
        machine.post_message(tx, d["task_id"], "system", "内核", "%s（%s）%s：%s" % (name, sid, outcome, text),
                             meta={"dispatch": d["id"], "level": "warn"})


def _after_terminal(k: Any, d: Dict[str, Any]) -> None:
    if d["origin"] == "kernel":
        _check_review_round(k, d["task_id"])


def _fail(k: Any, dispatch_id: str, note: str, failure: str = "failed") -> None:
    with k.store.tx() as tx:
        d = tx.one("SELECT * FROM dispatches WHERE id=?", (dispatch_id,))
        if d is None or d["state"] in machine.DISPATCH_TERMINAL:
            return
        machine.set_dispatch(tx, dispatch_id, (), state="failed", ended_at=tx.now(), failure=failure,
                             note=note[:600])
        _notify_origin_(k, tx, d, "已失败", note)
    _after_terminal(k, d)


# ====================================================================== 返工

def _rework(k: Any, d: Dict[str, Any], problems: List[str], measured: Optional[Dict[str, Any]],
            fingerprint: str, from_host: bool) -> None:
    last = k.store.one("SELECT spec_json FROM runs WHERE dispatch_id=? ORDER BY created_at DESC, rowid DESC LIMIT 1",
                       (d["id"],))
    spec = RunSpec.from_dict(loads(last["spec_json"], {}) if last else {})
    seat = loads(d["seat_json"], {})
    adapter = k.adapters.get(seat.get("via") or d["vendor"])
    feedback = packer.feedback_prompt(d["mode"], problems, measured, from_host=from_host)
    session = d["session"] or spec.session
    can_resume = bool(adapter is not None and adapter.resumable and session)
    if can_resume:
        prompt = feedback
    else:
        first = k.store.one("SELECT spec_json FROM runs WHERE dispatch_id=? ORDER BY created_at, rowid LIMIT 1",
                            (d["id"],))
        original = RunSpec.from_dict(loads(first["spec_json"], {})).prompt if first else spec.prompt
        previous = d["receipt_json"] or "（没有交回内容）"
        prompt = "%s\n\n# 你上次交回的内容\n%s\n\n# 需要修正\n%s" % (original, previous, feedback)
    spec.run_id = "r" + uuid.uuid4().hex[:10]
    spec.prompt = prompt
    spec.session = session
    spec.resume = can_resume
    with k.store.tx() as tx:
        ok = machine.set_dispatch(tx, d["id"], ("gating", "verified"), state="running",
                                  rework=int(d["rework"]) + 1, fingerprint=fingerprint, failure="",
                                  receipt_json="", note="返工：" + "；".join(problems)[:300])
        if ok:
            k.new_run(tx, spec, "disp:" + d["id"])


# ====================================================================== 采纳 / 退回 / 弃用 / 取消

def _commit_host_work(k: Any, task: Dict[str, Any], project: Dict[str, Any], subject: str = "") -> str:
    """把任务工作树里总调度还没提交的改动代为提交。"""
    if not project["is_git"] or not task["worktree"]:
        return ""
    seat = loads(task["host_seat_json"], {})
    role = roles_mod.host_role(k.roles(project["path"]))
    name = role.name if role else "总调度"
    sha = worktrees.commit_all(
        task["worktree"], "%s：%s" % (name, subject or task["title"][:60]), _author(name, seat),
        {"Aag-Task": task["id"], "Aag-Role": role.id if role else "dispatcher",
         "Aag-Vendor": seat.get("vendor", ""), "Aag-Model": seat.get("model", "")},
        repo=project["path"])
    if sha:
        with k.store.tx() as tx:
            tx.x("INSERT OR IGNORE INTO commits(sha, task_id, dispatch_id, role_id, vendor, model, created_at)"
                 " VALUES(?,?,?,?,?,?,?)", (sha, task["id"], "", role.id if role else "dispatcher",
                                            seat.get("vendor", ""), seat.get("model", ""), tx.now()))
    return sha


def accept_dispatch(k: Any, task_id: str, ref: str, actor: str = "host") -> Dict[str, Any]:
    with k.store.tx() as tx:
        task = machine.get_task(tx, task_id)
        if task["state"] not in ("working", "triage", "awaiting_approval"):
            raise Refused("任务当前不能采纳可写派活，先结束本次审查或合并。")
        d = machine.get_dispatch(tx, task_id, ref)
        if d["state"] != "verified":
            raise Refused("%s 现在是\"%s\"，只有\"待验收\"的派活才能采纳。" % (
                short_id(d["id"]), machine.DISPATCH_LABEL.get(d["state"], d["state"])))
        machine.set_dispatch(tx, d["id"], ("verified",), state="merging")
    task = k.store.one("SELECT * FROM tasks WHERE id=?", (task_id,))
    project = k.project_of(task)
    role = k.find_role(d["role_id"], project["path"])
    name = role.name if role else d["role_id"]
    try:
        if project["is_git"] and d["branch"]:
            _commit_host_work(k, task, project, "进行中的改动")
            ok, conflicts = worktrees.merge_branch(
                task["worktree"], d["branch"], "合入 %s（%s）" % (short_id(d["id"]), name), repo=project["path"])
            if not ok:
                with k.store.tx() as tx:
                    machine.set_dispatch(tx, d["id"], ("merging",), state="verified",
                                         note="合入有冲突：%s" % "、".join(conflicts[:8]))
                raise Refused("合入有冲突：%s。任务分支没有被改动。可以 `aag return %s` 让执行者基于最新的任务分支"
                              "重做，或者自己把这部分做掉后 `aag drop %s`。" % (
                                  "、".join(conflicts[:8]), short_id(d["id"]), short_id(d["id"])))
            worktrees.remove_worktree(project["path"], d["worktree"], d["branch"], delete_branch=True)
    except Refused:
        raise
    except Exception as exc:
        with k.store.tx() as tx:
            machine.set_dispatch(tx, d["id"], ("merging",), state="verified", note="合入出错：%s" % exc)
        raise Refused("合入时出错：%s" % exc)
    with k.store.tx() as tx:
        machine.set_dispatch(tx, d["id"], ("merging",), state="accepted", ended_at=tx.now(), note="")
        _close_acceptance_(tx, d, "accepted")
        machine.post_message(tx, task_id, "system", "内核", "%s 交回的 %s 已采纳并合入任务分支。" % (
            name, short_id(d["id"])), meta={"dispatch": d["id"], "by": actor})
    return {"dispatch": d["id"], "state": "accepted"}


def _close_acceptance_(tx: Any, d: Dict[str, Any], answer: str) -> None:
    row = tx.one("SELECT id FROM decisions WHERE task_id=? AND kind='acceptance' AND state='open'"
                 " AND json_extract(body_json, '$.dispatch')=?", (d["task_id"], d["id"]))
    if row is not None:
        machine.close_decision(tx, row["id"], {"answer": answer})


def return_dispatch(k: Any, task_id: str, ref: str, reasons: List[str], actor: str = "host") -> Dict[str, Any]:
    reasons = [str(r).strip() for r in (reasons or []) if str(r).strip()]
    if not reasons:
        raise Refused("退回要写原因：具体到文件和现象。", 2)
    with k.store.tx() as tx:
        d = machine.get_dispatch(tx, task_id, ref)
        if d["state"] != "verified":
            raise Refused("%s 现在是\"%s\"，只有\"待验收\"的派活才能退回。" % (
                short_id(d["id"]), machine.DISPATCH_LABEL.get(d["state"], d["state"])))
        if d["rework"] >= int(k.guards["max_rework"]):
            raise Refused("%s 已经返工 %d 次，到上限了。可以自己接手后 `aag drop %s`，或 `aag ask-human` 请用户决定。" % (
                short_id(d["id"]), d["rework"], short_id(d["id"])))
        _close_acceptance_(tx, d, "returned")
    _rework(k, d, reasons, None, "", from_host=True)
    return {"dispatch": d["id"], "state": "running", "rework": int(d["rework"]) + 1}


def drop_dispatch(k: Any, task_id: str, ref: str, actor: str = "host") -> Dict[str, Any]:
    with k.store.tx() as tx:
        d = machine.get_dispatch(tx, task_id, ref)
        if d["state"] not in ("verified", "failed", "timeout"):
            raise Refused("%s 现在是\"%s\"，不能弃用。进行中的派活用取消。" % (
                short_id(d["id"]), machine.DISPATCH_LABEL.get(d["state"], d["state"])))
        machine.set_dispatch(tx, d["id"], (), state="dropped", ended_at=tx.now())
        _close_acceptance_(tx, d, "dropped")
    _cleanup_dispatch(k, d)
    return {"dispatch": d["id"], "state": "dropped"}


def cancel_dispatch(k: Any, dispatch_id: str) -> None:
    task = k.store.one("SELECT task_id FROM dispatches WHERE id=?", (dispatch_id,))
    if not task:
        raise Refused("没有这次派活", 2)
    with k.task_lock(task["task_id"]):
        with k.store.tx() as tx:
            d = tx.one("SELECT * FROM dispatches WHERE id=?", (dispatch_id,))
            run = tx.one("SELECT * FROM runs WHERE dispatch_id=? AND state IN ('starting','running')", (dispatch_id,))
            if run and run["state"] == "running":
                tx.x("UPDATE runs SET stop_reason='cancel' WHERE id=? AND stop_stage=0", (run["id"],))
            elif d["state"] in ("queued", "preparing", "running"):
                if run:
                    tx.x("UPDATE runs SET state='finished', ended_at=?, failure='interrupted', stop_reason='cancel'"
                         " WHERE id=?", (tx.now(), run["id"]))
                    tx.emit("run.finished", task["task_id"], dispatch_id, run["id"],
                            payload={"ok": False, "failure": "interrupted", "kind": run["kind"]})
                machine.set_dispatch(tx, dispatch_id, (), state="cancelled", ended_at=tx.now(), note="已取消")
                _notify_origin_(k, tx, d, "已取消", "这次派活被取消了。")
                return
            else:
                return
        k.sup.stop(run["id"], "cancel")


def _cleanup_dispatch(k: Any, d: Dict[str, Any]) -> None:
    if not d["worktree"] or not d["branch"]:
        return
    task = k.store.one("SELECT project_id FROM tasks WHERE id=?", (d["task_id"],))
    project = k.project(task["project_id"])
    try:
        worktrees.remove_worktree(project["path"], d["worktree"], d["branch"], delete_branch=True)
    except worktrees.GitError as exc:
        k.log("清理工作树失败 %s：%s" % (d["id"], exc))


# ====================================================================== 送审

def submit_task(k: Any, task_id: str, actor: str = "host") -> Dict[str, Any]:
    """声明做完，送审。立即返回；提交、检查、安排审查在工作线程里做。

    平时由总调度发起。总调度不在场时人也可以发起（actor="human"）：
    这时任务可能还停在"分诊中"（一直是人在直派），同样放行。所有检查通过之后才改状态。
    """
    with k.store.tx() as tx:
        task = machine.get_task(tx, task_id)
        ok_states = ("triage", "working") if actor == "human" else ("working",)
        if task["state"] not in ok_states:
            raise Refused("任务现在是\"%s\"，只有\"进行中\"才能送审。" % machine.TASK_LABEL[task["state"]])
        if actor == "human":
            live = tx.one("SELECT 1 FROM runs WHERE session_key=? AND state IN ('starting','running')",
                          ("host:" + task_id,))
            if live is not None:
                raise Refused("总调度正在处理这个任务，等它这一回合结束，或者先打断它。")
        open_builds = [short_id(row["id"]) for row in machine.live_dispatches(tx, task_id, ("build",))]
        if open_builds:
            if actor == "human":
                raise Refused("还有没了结的派活：%s。先在待拍板里验收或弃用，再送审。" % "、".join(open_builds))
            raise Refused("还有没了结的派活：%s。先验收（aag accept / aag return）或弃用（aag drop），再送审。"
                          % "、".join(open_builds))
        if actor == "human":
            machine.post_message(tx, task_id, "system", "你", "送审。", meta={"kind": "override"})
            if task["state"] == "triage":       # 状态机里分诊不能直接跳到审查：先进"进行中"
                machine.set_task_state(tx, task_id, "working", "人直接送审")
        machine.set_task_state(tx, task_id, "reviewing", "送审")
        tx.x("UPDATE tasks SET review_stage='checks' WHERE id=?", (task_id,))
    k.kick()
    return {"state": "reviewing"}


def _back_to_working(k: Any, task_id: str, text: str) -> None:
    with k.store.tx() as tx:
        task = tx.one("SELECT state FROM tasks WHERE id=?", (task_id,))
        if task is not None and task["state"] == "reviewing":
            machine.set_task_state(tx, task_id, "working", "送审未过")
        machine.inbox_put(tx, task_id, "gate", "[送审未过] " + text)
        # 会话里也留一句：总调度不在场时（人直接送审），人得自己看到原因
        machine.post_message(tx, task_id, "system", "内核", "送审没有通过：" + text, meta={"level": "warn"})


def _do_submit(k: Any, task_id: str) -> None:
    task = k.ensure_task_ready(task_id)
    if task["state"] != "reviewing" or task["review_stage"] not in ("checks", "legacy"):
        return
    project = k.project_of(task)
    pcfg = project["config"]
    wt = task["worktree"]
    if project["is_git"]:
        _commit_host_work(k, task, project)
        head = worktrees.head_sha(wt)
        stat = worktrees.diff_stat(wt, task["base_sha"], head)
        changed = stat["files"]
    else:
        head = ""
        files = _inplace_changes(k, task)
        stat = {"files": len(files), "lines": 0, "added": 0, "deleted": 0}
        changed = len(files)
    if not changed:
        _back_to_working(k, task_id, "任务里没有任何改动。做完再送审；如果这件事本来就不需要改文件，直接向用户汇报即可。")
        return

    # 小活的体量绊线：说是小活却改了很多，就停下来让人看一眼
    if task["triage"] == "small" and not task["plan_approved"]:
        over = (stat["lines"] > int(k.guards["small_task_max_lines"])
                or stat["files"] > int(k.guards["small_task_max_files"]))
        waived = k.store.one("SELECT 1 FROM decisions WHERE task_id=? AND kind='tripwire' AND state='resolved'"
                             " AND json_extract(answer_json, '$.answer')='continue'", (task_id,))
        if over and waived is None:
            with k.store.tx() as tx:
                machine.set_task_state(tx, task_id, "working", "体量绊线")
                machine.open_decision(tx, task_id, "tripwire", "这个\"小活\"改了 %d 个文件、%d 行" % (
                    stat["files"], stat["lines"]),
                    {"ref": "tripwire", "stat": stat,
                     "limit": {"files": k.guards["small_task_max_files"], "lines": k.guards["small_task_max_lines"]}})
            return

    checks: List[Dict[str, Any]] = []
    if pcfg.get("checks"):
        sandbox = bool(pcfg.get("gate_sandbox", True))
        base = baseline_checks(k, task_id, task["base_sha"], project) if project["is_git"] else []
        checks = gates.compare(base, gates.run_checks(pcfg["checks"], wt, sandbox))
    (k.task_dir(task_id) / "last-checks.json").write_text(json.dumps(checks, ensure_ascii=False), encoding="utf-8")
    failures = gates.new_failures(checks)
    if failures:
        detail = k.scratch_dir(task_id) / "submit-checks.json"
        detail.write_text(json.dumps(checks, ensure_ascii=False, indent=1), encoding="utf-8")
        _back_to_working(k, task_id, "检查未通过：%s。输出在 %s。修好再 aag submit。" % (
            "、".join(str(f.get("name")) for f in failures), detail))
        return
    _start_review(k, task_id, head)


def _author_vendors(k: Any, task: Dict[str, Any], project: Dict[str, Any], head: str) -> set:
    task_id = task["id"]
    host_seat = loads(task["host_seat_json"], {})
    if project["is_git"]:
        in_range = set(c["sha"] for c in worktrees.log_range(task["worktree"], task["base_sha"], head))
        rows = k.store.q("SELECT sha, vendor FROM commits WHERE task_id=?", (task_id,))
        authors = set(row["vendor"] for row in rows if row["sha"] in in_range and row["vendor"])
        unknown = in_range - set(row["sha"] for row in rows)
        if unknown:
            authors.add(host_seat.get("vendor") or "unknown")   # 不是内核提交的改动，算在总调度头上
    else:
        authors = set(v for v in [host_seat.get("vendor")] if v)
        authors |= set(row["vendor"] for row in k.store.q(
            "SELECT DISTINCT vendor FROM dispatches WHERE task_id=? AND mode='build' AND state='accepted'", (task_id,)))
    authors.discard("")
    return authors or {"unknown"}


def _start_review(k: Any, task_id: str, head: str) -> None:
    task = k.store.one("SELECT * FROM tasks WHERE id=?", (task_id,))
    project = k.project_of(task)
    roles = k.roles(project["path"])
    reviewer = next((r for r in roles.values() if r.enabled and not r.host and "review" in r.modes), None)
    authors = _author_vendors(k, task, project, head)
    chosen: List[Tuple[Dict[str, Any], List[str]]] = []
    needed = set(authors)
    # 旧账本先写轮号再逐个派活。接续同一提交上未结算的那一轮，补发遗漏的厂商。
    old_round = int(task["review_round"])
    legacy = task["review_stage"] == "legacy"
    existing = k.store.q("SELECT vendor, order_json FROM dispatches WHERE task_id=? AND origin='kernel'"
                         " AND group_id=?", (task_id, "review-r%d" % old_round)) if legacy else []
    started = legacy and k.store.one(
        "SELECT 1 FROM events e JOIN messages m ON m.id=json_extract(e.payload_json,'$.id')"
        " WHERE e.task_id=? AND e.type='message.created' AND json_extract(m.meta_json,'$.kind')='review_started'"
        " AND json_extract(m.meta_json,'$.round')=? AND e.seq>COALESCE((SELECT MAX(seq) FROM events"
        " WHERE task_id=? AND type='task.updated' AND json_extract(payload_json,'$.state')='reviewing'),0)",
        (task_id, old_round, task_id))
    resume = bool(started and all(loads(d["order_json"], {}).get("head", "") == head for d in existing))
    if resume:
        for d in existing:
            covered = set(loads(d["order_json"], {}).get("covers") or [])
            needed -= covered - {d["vendor"]}
    if reviewer is not None:
        for alias in reviewer.seats:
            seat = dict(k.cfg["seats"].get(alias) or {})
            if not seat or not k.vendor_ok(seat.get("vendor", "")):
                continue
            seat["alias"] = alias
            covers = sorted(v for v in needed if v != seat["vendor"])
            if covers:
                chosen.append((seat, covers))
                needed -= set(covers)
            if not needed:
                break
    if needed:
        with k.store.tx() as tx:
            current = machine.get_task(tx, task_id)
            if current["state"] != "reviewing" or current["review_stage"] not in ("legacy", "checks"):
                return
            tx.x("UPDATE tasks SET review_stage='reviews' WHERE id=?", (task_id,))
            machine.open_decision(tx, task_id, "review_unavailable", "找不到可用的异厂商审查者",
                                  {"ref": "review", "authors": sorted(authors), "missing": sorted(needed),
                                   "head": head})
        return

    with k.store.tx() as tx:
        task = machine.get_task(tx, task_id)
        if task["state"] != "reviewing" or task["review_stage"] not in ("checks", "legacy"):
            return
        round_no = old_round if resume else old_round + 1
        tx.x("UPDATE tasks SET review_round=?, review_stage='reviews' WHERE id=?", (round_no, task_id))
        previous = []
        for row in tx.q("SELECT findings_json FROM reviews WHERE task_id=? AND round=?", (task_id, round_no - 1)):
            previous += (loads(row["findings_json"], {}).get("blockers") or [])
        # 先在会话里说一声，再建审查派活：界面按时间排，这句话要排在审查卡前面
        if chosen:
            machine.post_message(tx, task_id, "system", "内核", "已送审（第 %d 轮）：%s" % (
                round_no, "、".join("%s 审 %s 写的部分" % (
                    VENDOR_LABELS.get(seat["vendor"], seat["vendor"]),
                    "、".join(VENDOR_LABELS.get(v, v) for v in covers)) for seat, covers in chosen)),
                meta={"kind": "review_started", "round": round_no})
        for seat, covers in chosen:
            order = {"round": round_no, "covers": covers, "head": head, "base": task["base_sha"],
                     "previous": previous, "note": ""}
            _insert_dispatch(tx, task_id, reviewer, "review", "kernel", order, "review-r%d" % round_no, seat)


REVIEW_RETRYABLE = ("timeout", "interrupted", "crashed", "empty")


def _can_review(ledger: Any, task: Dict[str, Any]) -> bool:
    if task["blocked"] in ("", "host_unavailable"):
        return True
    if task["blocked"] != "needs_human":
        return False
    # 回合失败/打断只暂停总调度。人的送审可以继续，审查本身的拍板仍要等。
    pending = ledger.q("SELECT kind FROM decisions WHERE task_id=? AND state='open'"
                       " AND kind NOT IN ('denied','merge','acceptance')", (task["id"],))
    return bool(pending) and all(d["kind"] in ("host_failed", "interrupted") for d in pending)


def _check_review_round(k: Any, task_id: str) -> None:
    """这一轮的审查都回来了吗？回来了就定结论。"""
    task = k.store.one("SELECT * FROM tasks WHERE id=?", (task_id,))
    if (task is None or task["state"] != "reviewing" or task["review_stage"] != "reviews"
            or not _can_review(k.store, task)):
        return
    if k.busy("submit:" + task_id):
        return
    round_no = int(task["review_round"])
    group = "review-r%d" % round_no
    ds = k.store.q("SELECT * FROM dispatches WHERE task_id=? AND group_id=?"
                   " AND mode='review' AND origin='kernel' ORDER BY seq", (task_id, group))
    if not ds or any(d["state"] in machine.DISPATCH_OPEN for d in ds):
        return
    # 每个审查席位只看最后一次。审查是只读的、可以重来：超时、被中断、崩溃、没交回内容，
    # 先自动重派一次，还不行再找人。限流、登录失效、拒答不重派：马上再试也是一样的结果。
    latest: Dict[str, Dict[str, Any]] = {}
    attempts: Dict[str, int] = {}
    for d in ds:
        key = str(loads(d["seat_json"], {}).get("alias") or d["vendor"])
        latest[key] = d
        attempts[key] = attempts.get(key, 0) + 1
    again = [d for key, d in latest.items()
             if d["state"] != "done" and attempts[key] < 2 and d["failure"] in REVIEW_RETRYABLE]
    if again:
        for d in again:
            # 幂等键保证两个线程同时走到这里也只重派一次
            create_dispatch(k, task_id, d["role_id"], "review", loads(d["order_json"], {}), origin="kernel",
                            group=group, idem_key="review-retry:" + d["id"], seat=loads(d["seat_json"], {}))
        k.kick()
        return
    ds = list(latest.values())
    project = k.project_of(task)
    head_now = worktrees.head_sha(task["worktree"]) if project["is_git"] and task["worktree"] else ""
    expected_head = loads(ds[0]["order_json"], {}).get("head", "")
    detail = k.scratch_dir(task_id) / ("review-%d.json" % round_no)
    with k.store.tx() as tx:
        # 对账循环和工作线程可能同时走到这里：进了事务再看一眼。
        # 轮次用尽时任务仍停在"审查中"，只是被标成等人处理，所以 blocked 也要查，否则结论会被记两遍。
        task = machine.get_task(tx, task_id)
        if (task["state"] != "reviewing" or int(task["review_round"]) != round_no
                or task["review_stage"] != "reviews" or not _can_review(tx, task)):
            return
        failed = [d for d in ds if d["state"] != "done"]
        if failed:
            machine.open_decision(tx, task_id, "review_failed", "第 %d 轮审查没有完成" % round_no,
                                  {"ref": "review", "round": round_no, "head": expected_head,
                                   "detail": "；".join("%s：%s" % (short_id(d["id"]), d["note"]) for d in failed)})
            return
        ids = [d["id"] for d in ds]
        reviews = tx.q("SELECT * FROM reviews WHERE task_id=? AND round=? AND dispatch_id IN (%s)"
                       % machine.placeholders(ids), [task_id, round_no] + ids)
        if len(reviews) != len(ids):
            machine.open_decision(tx, task_id, "review_failed", "审查回执不完整",
                                  {"ref": "review", "round": round_no, "head": expected_head})
            return
        blockers: List[Dict[str, Any]] = []
        suggestions = 0
        for row in reviews:
            findings = loads(row["findings_json"], {})
            blockers += findings.get("blockers") or []
            suggestions += len(findings.get("suggestions") or [])
        if any(row["head_sha"] != head_now for row in reviews):
            machine.set_task_state(tx, task_id, "working", "审查作废")
            tx.x("UPDATE tasks SET review_extra=review_extra+1 WHERE id=?", (task_id,))
            machine.inbox_put(tx, task_id, "review", "[送审未过] 审查期间任务分支有了新改动，这一轮审查作废。"
                                                     "改完后重新 aag submit。")
            return
        payload = [{"reviewer": row["reviewer_vendor"], "findings": loads(row["findings_json"], {})}
                   for row in reviews]
        tx.after(lambda: detail.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8"))
        if not blockers:
            machine.set_task_state(tx, task_id, "ready", "审查通过")
            machine.open_decision(tx, task_id, "merge", "%s 可以合并了" % task_id,
                                  {"ref": "merge", "round": round_no, "suggestions": suggestions,
                                   "branch": task["branch"], "head": head_now}, block=False)
            machine.inbox_put(tx, task_id, "review", "[审查 通过] 第 %d 轮审查通过，没有拦上线的问题，另有 %d 条建议"
                                                     "（详情在 %s）。向用户做最终汇报，合并由用户点。"
                              % (round_no, suggestions, detail))
            machine.post_message(tx, task_id, "system", "内核", "第 %d 轮审查通过。" % round_no,
                                 meta={"kind": "review_result", "round": round_no, "verdict": "pass",
                                       "suggestions": suggestions})
            return
        titles = "；".join("%s（%s）" % (b.get("title", ""), b.get("where", "")) for b in blockers[:6])
        machine.post_message(tx, task_id, "system", "内核", "第 %d 轮审查未通过，拦上线 %d 条：%s" % (
            round_no, len(blockers), titles),
            meta={"kind": "review_result", "round": round_no, "verdict": "block", "blockers": blockers})
        if round_no < int(k.guards["max_review_rounds"]) + int(task["review_extra"]):
            machine.set_task_state(tx, task_id, "working", "审查未过")
            machine.inbox_put(tx, task_id, "review", "[审查 未通过 第%d轮] 拦上线 %d 条：%s。每条的触发路径和修法在 %s。"
                                                     "修掉拦上线的问题后重新 aag submit；建议可以不改。"
                              % (round_no, len(blockers), titles, detail))
        else:
            machine.open_decision(tx, task_id, "review_exhausted", "审查 %d 轮仍未通过" % round_no,
                                  {"ref": "review", "round": round_no, "blockers": blockers, "head": head_now})


# ====================================================================== 待拍板的处理

def decide_plan(k: Any, task_id: str, decision: str, note: str = "", decision_id: str = "") -> None:
    with k.store.tx() as tx:
        task = machine.get_task(tx, task_id)
        if task["state"] != "awaiting_approval":
            raise Refused("这个任务现在没有等拍板的方案。", 2)
        if decision_id:
            # 先按人的选择记下这张待拍板：后面"先别做"会了结任务，了结时会关掉名下所有没处理的。
            # 下面任何一步拒绝，整个事务回滚，这一步也跟着撤销。
            machine.close_decision(tx, decision_id, {"answer": decision, "note": note})
        version = int(task["plan_version"])
        if decision == "approve":
            tx.x("UPDATE plans SET state='approved', note=?, decided_at=? WHERE task_id=? AND version=?",
                 (note, tx.now(), task_id, version))
            tx.x("UPDATE tasks SET plan_approved=1 WHERE id=?", (task_id,))
            machine.set_task_state(tx, task_id, "working", "拍板")
            machine.inbox_put(tx, task_id, "plan", "[拍板 通过] 用户批准了第 %d 版方案。%s本回合起可写，按方案开工。"
                              % (version, ("用户附言：%s。" % note) if note else ""))
            machine.post_message(tx, task_id, "system", "你", "拍板开工（第 %d 版方案）。%s" % (version, note),
                                 meta={"kind": "plan_decision", "decision": "approve"})
        elif decision == "revise":
            if not note.strip():
                raise Refused("要改哪里，写一句话。", 2)
            tx.x("UPDATE plans SET state='revise', note=?, decided_at=? WHERE task_id=? AND version=?",
                 (note, tx.now(), task_id, version))
            machine.set_task_state(tx, task_id, "triage", "方案退回")
            machine.inbox_put(tx, task_id, "plan", "[拍板 退回] " + note.strip().replace("\n", " "))
            machine.post_message(tx, task_id, "system", "你", "方案要改一改：" + note,
                                 meta={"kind": "plan_decision", "decision": "revise"})
        elif decision == "hold":
            tx.x("UPDATE plans SET state='held', note=?, decided_at=? WHERE task_id=? AND version=?",
                 (note, tx.now(), task_id, version))
            machine.set_task_state(tx, task_id, "closed", "先别做")
            machine.post_message(tx, task_id, "system", "你", "先别做。" + note,
                                 meta={"kind": "plan_decision", "decision": "hold"})
        else:
            raise Refused("decision 只能是 approve、revise、hold", 2)


# 每种待拍板的事能选什么。不在表里的一律拒绝：
# 不能让一个意料之外的选项落进"否则就放弃任务"这样的分支。
DECISION_ANSWERS = {
    "plan": ("approve", "revise", "hold"),
    "merge": ("merge", "keep"),
    "acceptance": ("accept", "return", "drop"),
    "denied": ("allow", "deny"),
    "question": ("answer",),
    "limit": ("continue", "stop"),
    "tripwire": ("continue", "plan"),
    "review_exhausted": ("allow", "again", "abandon"),
    "review_failed": ("retry", "allow", "abandon"),
    "review_unavailable": ("retry", "allow", "abandon"),
    "host_failed": ("retry", "stop"),
    "interrupted": ("continue",),
}
REVIEW_OVERRIDES = ("review_exhausted", "review_failed", "review_unavailable")


def resolve_decision(k: Any, row: Dict[str, Any], answer: Dict[str, Any]) -> Dict[str, Any]:
    kind = row["kind"]
    task_id = row["task_id"]
    body = loads(row["body_json"], {})
    choice = str(answer.get("answer") or "")
    note = str(answer.get("note") or "").strip()
    allowed = DECISION_ANSWERS.get(kind)
    if allowed is None:
        raise Refused("不认识这种待拍板的事：%s" % kind, 2)
    if choice not in allowed:
        raise Refused("这件事只能选：%s" % "、".join(allowed), 2)
    if kind in REVIEW_OVERRIDES and choice == "allow" and not note:
        raise Refused("跳过审查直接合并，要写一句理由（会记入账本）。", 2)
    if kind == "question" and not note:
        raise Refused("写一句回答再提交。", 2)
    if kind == "acceptance" and choice == "return" and not note:
        raise Refused("退回要写原因，具体到文件和现象。", 2)

    if kind == "plan":
        decide_plan(k, task_id, choice, note, row["id"])
        with k.store.tx() as tx:
            machine.unblock_if_clear(tx, task_id)
        return {"ok": True}

    if kind == "merge":
        if choice == "merge":
            return merge_task(k, task_id, row["id"], answer)      # 合不了会抛出来，合并卡原样留着
        if choice == "keep":
            with k.task_lock(task_id), k.store.tx() as tx:
                if machine.close_decision(tx, row["id"], answer) is None:
                    raise Refused("合并卡已失效，请刷新任务。", 2)
                machine.set_task_state(tx, task_id, "closed", "保留分支")
            return {"ok": True}
        raise Refused("answer 只能是 merge 或 keep", 2)

    if kind == "acceptance":
        if choice == "accept":
            return accept_dispatch(k, task_id, body.get("dispatch", ""), actor="human")
        if choice == "return":
            return return_dispatch(k, task_id, body.get("dispatch", ""), [note], actor="human")
        if choice == "drop":
            return drop_dispatch(k, task_id, body.get("dispatch", ""), actor="human")
        raise Refused("answer 只能是 accept、return、drop", 2)

    with k.store.tx() as tx:
        closed = machine.close_decision(tx, row["id"], answer)
        if closed is None:
            raise Refused("这件事已经处理过了", 2)
        if kind == "denied":
            commands = body.get("commands") or []
            if choice == "allow":
                # 人可以只勾其中几条；没给清单就是全部。只认这次被拦下的，不能借机塞进别的命令
                pick = answer.get("pick")
                chosen = [c for c in commands if c in pick] if isinstance(pick, list) else list(commands)
                if not chosen:
                    raise Refused("没有选中任何命令。都不想放行的话，选“不允许”。", 2)
                refused = [c for c in commands if c not in chosen]
                task = machine.get_task(tx, task_id)
                project = tx.one("SELECT * FROM projects WHERE id=?", (task["project_id"],))
                cfg = loads(project["config_json"], {})
                allow = list(cfg.get("allow_commands") or [])
                for cmd in chosen:
                    if cmd and cmd not in allow:
                        allow.append(cmd)
                cfg["allow_commands"] = allow
                tx.x("UPDATE projects SET config_json=? WHERE id=?", (dumps(cfg), project["id"]))
                machine.inbox_put(tx, task_id, "system", "[已允许] 刚才被拦下的这些命令现在可以运行了：%s。%s"
                                                         "请从被拦下的那一步继续。" % (
                                      "；".join(chosen),
                                      ("没有允许：%s，换一种不需要它们的做法。" % "；".join(refused)) if refused else ""))
            else:
                machine.inbox_put(tx, task_id, "system", "[未允许] 用户没有同意运行这些命令：%s。%s请换一种不需要它们的做法。"
                                  % ("；".join(commands), ("用户说：%s。" % note) if note else ""))
        elif kind == "question":
            machine.inbox_put(tx, task_id, "human", "[人] （回答你的提问\"%s\"）%s" % (
                str(body.get("what") or "")[:80], note or choice))
            machine.post_message(tx, task_id, "human", "你", note or choice, meta={"kind": "answer"})
        elif kind == "limit":
            if choice == "continue":
                tx.x("UPDATE tasks SET auto_turns=0 WHERE id=?", (task_id,))
            else:
                machine.set_task_state(tx, task_id, "closed", "到上限后停止")
        elif kind == "tripwire":
            if choice == "continue":
                machine.inbox_put(tx, task_id, "system", "[系统] 用户确认这个体量可以按小活处理。请重新 aag submit。")
            else:
                tx.x("UPDATE tasks SET triage='' WHERE id=?", (task_id,))
                machine.set_task_state(tx, task_id, "triage", "要求补方案")
                machine.inbox_put(tx, task_id, "system", "[系统] 这次改动的体量超过了小活的界线，用户要求补一份方案。"
                                                         "请 aag triage big，写方案卡并 aag plan propose。本回合起只读。")
        elif kind == "review_exhausted":
            if choice == "allow":
                machine.set_task_state(tx, task_id, "ready", "用户允许合并")
                machine.open_decision(tx, task_id, "merge", "%s 可以合并了（审查未全过，你已允许）" % task_id,
                                      {"ref": "merge", "overridden": True, "note": note,
                                       "head": _decision_head(tx, task_id, body)}, block=False)
                machine.post_message(tx, task_id, "system", "你", "审查没有全过，仍然允许合并。%s" % note,
                                     meta={"kind": "override"})
            elif choice == "again":
                tx.x("UPDATE tasks SET review_extra=review_extra+1 WHERE id=?", (task_id,))
                machine.set_task_state(tx, task_id, "working", "再审一轮")
                machine.inbox_put(tx, task_id, "review", "[审查 未通过 第%d轮] 用户要求再修一轮。拦上线的问题见之前的审查结果，"
                                                         "修掉后重新 aag submit。" % int(body.get("round") or 0))
            else:
                machine.set_task_state(tx, task_id, "cancelled", "放弃")
        elif kind in ("review_failed", "review_unavailable"):
            if choice == "retry":
                if kind == "review_failed":
                    tx.x("UPDATE tasks SET review_extra=review_extra+1 WHERE id=?", (task_id,))
                tx.x("UPDATE tasks SET review_stage='checks' WHERE id=?", (task_id,))
                machine.post_message(tx, task_id, "system", "内核", "正在重新送审。")
            elif choice == "allow":
                machine.set_task_state(tx, task_id, "ready", "用户允许合并")
                machine.open_decision(tx, task_id, "merge", "%s 可以合并了（未经异厂商审查，你已允许）" % task_id,
                                      {"ref": "merge", "overridden": True, "note": note,
                                       "head": _decision_head(tx, task_id, body)}, block=False)
                machine.post_message(tx, task_id, "system", "你", "没有经过异厂商审查，仍然允许合并。%s" % note,
                                     meta={"kind": "override"})
            else:
                machine.set_task_state(tx, task_id, "cancelled", "放弃")
        elif kind == "host_failed":
            if choice == "retry":
                tx.x("UPDATE host_inbox SET attempts=0 WHERE task_id=? AND state='pending'", (task_id,))
            else:
                machine.set_task_state(tx, task_id, "closed", "总调度失败后停止")
        machine.unblock_if_clear(tx, task_id)
    k.kick()
    return {"ok": True}


# ====================================================================== 合并主干

def _decision_head(tx: Any, task_id: str, body: Dict[str, Any]) -> str:
    """旧卡没有 head 时，用当时的审查或人工放行记录还原，不能从当前工作树猜。"""
    if "head" in body:
        return body["head"] or ""
    if body.get("overridden"):
        override = tx.one("SELECT body_json FROM decisions WHERE task_id=?"
                          " AND kind IN ('review_exhausted','review_failed','review_unavailable')"
                          " AND state='resolved' AND json_extract(answer_json,'$.answer')='allow'"
                          " ORDER BY resolved_at DESC, rowid DESC LIMIT 1", (task_id,))
        body = loads(override["body_json"], {}) if override else {}
        if "head" in body:
            return body["head"] or ""
    round_no = body.get("round")
    if not round_no:
        return ""
    rows = tx.q("SELECT DISTINCT json_extract(order_json,'$.head') AS head FROM dispatches"
                " WHERE task_id=? AND origin='kernel' AND mode='review' AND group_id=?",
                (task_id, "review-r%d" % round_no))
    return (rows[0]["head"] or "") if len(rows) == 1 else ""


def _invalidate_merge(tx: Any, task_id: str, text: str) -> None:
    if machine.get_task(tx, task_id)["state"] != "ready":
        return
    for row in tx.q("SELECT id FROM decisions WHERE task_id=? AND kind='merge' AND state='open'", (task_id,)):
        machine.close_decision(tx, row["id"], {"answer": "", "note": text})
    machine.set_task_state(tx, task_id, "working", text)
    machine.post_message(tx, task_id, "system", "内核", text)


def merge_task(k: Any, task_id: str, decision_id: str = "", answer: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """合并主干。decision_id 是触发它的那张合并卡：任务了结时会顺手关掉名下所有没处理的待拍板，
    所以要在同一个事务里先把这一张按人的选择记下来。"""
    with k.task_lock(task_id):
        return _merge_approved(k, task_id, decision_id, answer)


def _merge_approved(k: Any, task_id: str, decision_id: str, answer: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    with k.store.tx() as tx:
        task = machine.get_task(tx, task_id)
        card = tx.one("SELECT * FROM decisions WHERE task_id=? AND kind='merge' AND state='open'", (task_id,))
        if task["state"] != "ready" or card is None or (decision_id and card["id"] != decision_id):
            raise Refused("合并卡已失效，请刷新任务。", 2)
        decision_id = card["id"]
        body = loads(card["body_json"], {})
        approved_head = _decision_head(tx, task_id, body)
    project = k.project_of(task)
    if not project["is_git"]:
        with k.store.tx() as tx:
            if decision_id:
                machine.close_decision(tx, decision_id, answer or {"answer": "merge"})
            machine.set_task_state(tx, task_id, "closed", "非 git 项目，改动已在原地")
        return {"ok": True, "message": "这个项目没有启用 git，改动已经在文件夹里了。任务已结束。"}
    main = project["path"]
    base_branch = project["base_branch"] or worktrees.current_branch(main)
    current = worktrees.current_branch(main)
    if current != base_branch:
        raise Refused("主文件夹现在在分支 %s 上，不在基线分支 %s 上。切回 %s 后再点合并，或者手动合并分支 %s。"
                      % (current or "（游离状态）", base_branch, base_branch, task["branch"]))
    wt = task["worktree"]
    base_now = worktrees.head_sha(main, base_branch)
    head = worktrees.head_sha(wt)
    if "head" not in body and not body.get("overridden") and approved_head and approved_head == head:
        # 旧内核逐个登记审查，崩溃时可能只拿到部分作者的通过回执。
        reviewed = k.store.q("SELECT reviewer_vendor, covers_json FROM reviews"
                             " WHERE task_id=? AND round=? AND head_sha=? AND verdict='pass'",
                             (task_id, body.get("round"), head))
        covered = {vendor for row in reviewed for vendor in loads(row["covers_json"], [])
                   if vendor != row["reviewer_vendor"]}
        if _author_vendors(k, task, project, head) - covered:
            approved_head = ""
    if not approved_head or head != approved_head or worktrees.status_files(wt):
        text = "工作树与这张合并卡批准的提交不一致，请重新送审。"
        with k.store.tx() as tx:
            _invalidate_merge(tx, task_id, text)
            machine.inbox_put(tx, task_id, "system", "[系统] " + text)
        raise Refused(text)
    if not worktrees.is_ancestor(main, base_now, head):
        ok, conflicts = worktrees.merge_branch(wt, base_branch, "并入 %s 的最新改动" % base_branch, repo=main)
        if not ok:
            with k.store.tx() as tx:
                machine.set_task_state(tx, task_id, "working", "与基线冲突")
                tx.x("UPDATE decisions SET state='resolved', resolved_at=? WHERE task_id=? AND kind='merge' AND state='open'",
                     (tx.now(), task_id))
                machine.inbox_put(tx, task_id, "system", "[系统] 合并主干时发现与 %s 的最新改动冲突：%s。"
                                                         "请在任务分支上解决（把基线并进来并处理冲突），然后重新 aag submit。"
                                  % (base_branch, "、".join(conflicts[:8])))
            raise Refused("和 %s 上的最新改动有冲突：%s。已经交回总调度处理，你的文件没有被改动。"
                          % (base_branch, "、".join(conflicts[:8])))
        # 集成后的提交也要走完整门禁，总调度离线时由对账循环继续送审。
        with k.store.tx() as tx:
            _invalidate_merge(tx, task_id, "并入最新基线，正在重新检查和送审。")
            machine.set_task_state(tx, task_id, "reviewing", "基线更新")
            tx.x("UPDATE tasks SET review_stage='checks' WHERE id=?", (task_id,))
        return {"ok": True, "message": "已并入最新基线并重新送审。审查通过后会生成新的合并卡。"}
    ok, message = worktrees.ff_merge(main, approved_head)
    if not ok:
        raise Refused("git 拒绝了这次合并：%s。你的文件没有被改动。常见原因是主文件夹里有还没提交的改动，"
                      "和这次要合入的文件重叠。" % message)
    with k.store.tx() as tx:
        machine.close_decision(tx, decision_id, answer or {"answer": "merge"})
        machine.set_task_state(tx, task_id, "merged", "已合并到 " + base_branch)
        machine.post_message(tx, task_id, "system", "内核", "已合并到 %s。" % base_branch,
                             meta={"kind": "merged"})
    for d in k.store.q("SELECT * FROM dispatches WHERE task_id=? AND worktree!=''", (task_id,)):
        if d["state"] not in machine.DISPATCH_OPEN:
            _cleanup_dispatch(k, d)
    try:
        worktrees.remove_worktree(main, wt, task["branch"], delete_branch=True)
    except worktrees.GitError as exc:
        k.log("清理任务工作树失败 %s：%s" % (task_id, exc))
    return {"ok": True, "message": "已合并到 %s。" % base_branch}
