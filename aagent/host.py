"""总调度会话：信箱与泵、每回合的消息、回合结束后的处理、总调度能用的命令。

所有要送给总调度的东西先进 host_inbox。泵只在"没有活着的总调度回合、信箱里有可送条目"
时起一个回合；出了成功的结果才算送达。
"""
import json
import re
import shlex
import uuid
from typing import Any, Dict, List, Optional

from . import dispatcher, machine, packer, roles as roles_mod, schemas
from .adapters.base import FAILURE_LABEL, RunSpec
from .config import VENDOR_LABELS
from .machine import Refused, short_id
from .schemas import MODE_LABEL
from .store import dumps, loads

HOST_KEY = "host:"


# ====================================================================== 泵

def pump(k: Any) -> None:
    now = k.now()
    tasks = k.store.q(
        "SELECT * FROM tasks WHERE state IN (%s) AND blocked IN ('', 'host_unavailable')"
        % machine.placeholders(machine.TASK_OPEN), machine.TASK_OPEN)
    for task in tasks:
        tid = task["id"]
        pending = k.store.q("SELECT * FROM host_inbox WHERE task_id=? AND state='pending' ORDER BY id", (tid,))
        if not pending:
            continue
        if k.busy("turn:" + tid):
            continue
        if k.store.one("SELECT 1 FROM runs WHERE session_key=? AND state IN ('starting','running')",
                       (HOST_KEY + tid,)) is not None:
            continue
        deliver = _deliverable(k, tid, pending, now)
        if not any(row["kind"] != "direct_note" for row in deliver):
            continue        # 只有备注：不值得单独叫醒一次
        has_human = any(row["kind"] == "human" for row in deliver)
        newest = max(row["created_at"] for row in deliver)
        if not has_human and now - newest < float(k.guards["inbox_debounce_s"]):
            continue        # 等一等，把接连到达的通知合并成一回合
        auto = int(task["auto_turns"])
        if not has_human and auto >= int(k.guards["max_auto_turns"]):
            # 上限在两回合之间被调低了：不再自动开下一回合，交给人
            with k.store.tx() as tx:
                machine.open_decision(tx, tid, "limit", "总调度已经连续自动推进了 %d 回合" % auto,
                                      {"ref": "auto_turns", "turns": auto})
            continue
        project = k.project(task["project_id"])
        if task["state"] == "working" and not project["is_git"]:
            if not k.inplace_available(k.store, project["id"], tid) or _build_in_progress(k.store, tid):
                continue
        role = roles_mod.host_role(k.roles(project["path"]))
        seat = roles_mod.resolve_seat(role, k.cfg, vendor_ok=k.vendor_ok) if role else None
        if seat is None:
            if task["blocked"] != "host_unavailable":
                reason = _why_unavailable(k, role)
                with k.store.tx() as tx:
                    machine.set_blocked(tx, tid, "host_unavailable", reason)
            continue
        if task["blocked"] == "host_unavailable":
            with k.store.tx() as tx:
                machine.set_blocked(tx, tid, "", "")
        k.submit("turn:" + tid, start_turn, k, tid, [row["id"] for row in deliver], seat)


def _why_unavailable(k: Any, role: Any) -> str:
    if role is None:
        return "没有启用的总调度职位"
    parts = []
    for vendor in dict.fromkeys(s["vendor"] for s in role.seats):
        state = k.vendor_state(vendor)
        parts.append("%s：%s" % (state.get("label", vendor), state.get("detail") or state.get("state")))
    return "；".join(parts) + "。你可以直接 @ 其他职位。"


def _deliverable(k: Any, task_id: str, pending: List[Dict[str, Any]], now: float) -> List[Dict[str, Any]]:
    """同一组派活要等这一组全部结束（或等够了）才通知。"""
    out = []
    hold = float(k.guards["group_hold_s"])
    for row in pending:
        group = row["hold_group"]
        if group and now - row["created_at"] < hold:
            still = k.store.val(
                "SELECT COUNT(*) FROM dispatches WHERE task_id=? AND group_id=? AND state IN (%s)"
                % machine.placeholders(machine.DISPATCH_LIVE), (task_id, group) + machine.DISPATCH_LIVE, 0)
            if still:
                continue
        out.append(row)
    return out


READONLY_REASON = {
    "triage": "还没分诊，或方案还没拍板",
    "awaiting_approval": "方案在等用户拍板",
    "reviewing": "审查正在进行",
    "ready": "已通过审查，等用户合并",
}


def _build_in_progress(db: Any, task_id: str) -> bool:
    return db.one("SELECT 1 FROM dispatches WHERE task_id=? AND mode='build'"
                  " AND state IN ('preparing','running','gating')", (task_id,)) is not None


def start_turn(k: Any, task_id: str, row_ids: List[int], seat: Dict[str, Any]) -> None:
    try:
        task = k.ensure_task_ready(task_id)
    except Exception as exc:
        with k.store.tx() as tx:
            if machine.get_task(tx, task_id)["state"] in machine.TASK_OPEN:
                machine.open_decision(tx, task_id, "host_failed", "任务准备不了工作目录",
                                      {"ref": "ready", "detail": getattr(exc, "message", str(exc))})
        return
    project = k.project_of(task)
    write_prepared = task["state"] == "working"
    if write_prepared:
        if project["is_git"]:
            dispatcher.baseline_checks(k, task_id, task["base_sha"], project)
        else:
            with k.store.tx() as tx:
                if machine.get_task(tx, task_id)["state"] != "working" or _build_in_progress(tx, task_id):
                    return
                if not k.reserve_inplace(tx, project["id"], task_id):
                    return
            k.snapshot_before_writing(task)
    roles = k.roles(project["path"])
    role = roles_mod.host_role(roles)
    if role is None:
        return
    scratch = str(k.scratch_dir(task_id))
    for stale in (k.scratch_dir(task_id) / "outbox").glob("*.json"):
        try:
            stale.unlink()
        except OSError:
            pass
    roster = roles_mod.roster_text(roles, k.cfg)
    roster_sig = roles_mod.roster_signature(roles, k.cfg)
    system = packer.host_rules(task_id, scratch)
    run_id = "r" + uuid.uuid4().hex[:10]
    marks = ",".join("?" for _ in row_ids)
    with k.store.tx() as tx:
        if tx.one("SELECT 1 FROM runs WHERE session_key=? AND state IN ('starting','running')",
                  (HOST_KEY + task_id,)) is not None:
            return
        rows = tx.q("SELECT * FROM host_inbox WHERE id IN (%s) AND state='pending' ORDER BY id" % marks, row_ids)
        if not rows:
            return
        task = machine.get_task(tx, task_id)
        if task["state"] not in machine.TASK_OPEN:
            return
        same_vendor = loads(task["host_seat_json"], {}).get("vendor") in ("", None, seat["vendor"])
        fresh = not task["host_session"] or not task["host_session_started"] or not same_vendor
        session = str(uuid.uuid4()) if fresh else task["host_session"]
        writable = task["state"] == "working"
        if writable and (not write_prepared or (not project["is_git"] and _build_in_progress(tx, task_id))):
            return
        prompt = turn_message(tx, k, task, rows, roster, writable, scratch,
                              include_roster=fresh or roster_sig != task["roster_sig"],
                              with_brief=fresh and int(task["host_turns"]) > 0)
        spec = RunSpec(
            run_id=run_id, kind="host", mode="host", vendor=seat.get("via") or seat["vendor"],
            model=seat.get("model", ""),
            effort=seat.get("effort", ""), access="write" if writable else "readonly",
            cwd=task["worktree"], prompt=prompt, system=system, session=session, resume=not fresh,
            add_dirs=[scratch], allow_commands=list(project["config"].get("allow_commands") or []),
            env={"AAG_DIR": scratch, "AAG_TOKEN": k.task_token(task_id, run_id), "AAG_TASK": task_id},
            task_id=task_id, role_id=role.id, role_name=role.name,
            max_turns=int(k.guards["host_max_turns"]))
        k.new_run(tx, spec, HOST_KEY + task_id)
        tx.x("UPDATE host_inbox SET state='claimed', claimed_run=? WHERE id IN (%s)" % marks,
             [run_id] + list(row_ids))
        tx.x("UPDATE tasks SET host_role=?, host_seat_json=?, host_session=?, host_session_started=?,"
             " roster_sig=? WHERE id=?",
             (role.id, dumps(seat), session, 0 if fresh else 1, roster_sig, task_id))
        machine.touch_task(tx, task_id, host="starting")


def turn_message(tx: Any, k: Any, task: Dict[str, Any], rows: List[Dict[str, Any]], roster: str,
                 writable: bool, scratch: str, include_roster: bool, with_brief: bool) -> str:
    inflight = machine.live_dispatches(tx, task["id"])
    flights = "、".join("%s %s（%s）" % (short_id(d["id"]), d["role_name"] or d["role_id"],
                                       machine.DISPATCH_LABEL.get(d["state"], d["state"]))
                       for d in inflight) or "无"
    triage = {"small": "小活", "big": "大活"}.get(task["triage"], "未分诊")
    lines = [
        "【任务状态】%s · %s · 分诊：%s · 需求第 %d 版 · 审查 %d/%d · 在途派活：%s" % (
            task["id"], machine.TASK_LABEL[task["state"]], triage, int(task["spec_version"]),
            int(task["review_round"]), int(k.guards["max_review_rounds"]) + int(task["review_extra"]), flights),
        "【本回合】可写" if writable else "【本回合】只读（%s）" % READONLY_REASON.get(task["state"], "当前状态不允许改文件"),
        "【草稿目录】" + scratch,
    ]
    if include_roster:
        lines += ["【可用职位】", roster or "（没有可派的职位）"]
    if with_brief:
        lines += ["【交接简报】你是接手这个任务的新会话，之前的进展如下。", brief_text(tx, task)]
    lines.append("【本回合要处理】")
    ordered = [r for r in rows if r["kind"] == "human"] + [r for r in rows if r["kind"] != "human"]
    for row in ordered:
        lines.append(str(loads(row["body_json"], {}).get("text") or "").strip())
    return "\n".join(lines)


def brief_text(tx: Any, task: Dict[str, Any]) -> str:
    """用账本生成交接简报：换届、换总调度、会话丢失后恢复，都用它。"""
    tid = task["id"]
    parts = []
    spec = tx.one("SELECT * FROM specs WHERE task_id=? ORDER BY version DESC LIMIT 1", (tid,))
    if spec is not None:
        parts.append(packer.spec_text(loads(spec["body_json"], {}), spec["version"]))
    plan = tx.one("SELECT * FROM plans WHERE task_id=? ORDER BY version DESC LIMIT 1", (tid,))
    if plan is not None:
        body = loads(plan["body_json"], {})
        steps = "\n".join("- %s（%s）：%s" % (s.get("who"), s.get("mode"), s.get("what"))
                          for s in body.get("steps") or [])
        parts.append("方案（第 %d 版，%s）：\n%s" % (plan["version"], plan["state"], steps))
    rows = tx.q("SELECT * FROM dispatches WHERE task_id=? AND origin!='kernel' ORDER BY seq", (tid,))
    if rows:
        parts.append("派过的活：\n" + "\n".join(
            "- %s %s %s：%s %s" % (short_id(d["id"]), d["role_name"], MODE_LABEL.get(d["mode"], d["mode"]),
                                  machine.DISPATCH_LABEL.get(d["state"], d["state"]), d["note"][:80])
            for d in rows))
    recent = tx.q("SELECT author_kind, author, body FROM messages WHERE task_id=? AND author_kind IN"
                  " ('human','host') ORDER BY id DESC LIMIT 6", (tid,))
    if recent:
        parts.append("最近的对话：\n" + "\n".join(
            "- %s：%s" % ("用户" if m["author_kind"] == "human" else "总调度", m["body"].replace("\n", " ")[:200])
            for m in reversed(recent)))
    return "\n\n".join(parts) or "（还没有记录）"


# ====================================================================== 回合结束（事务内）

RISKY_HEADS = ("rm", "sudo", "su", "curl", "wget", "nc", "ssh", "scp", "sh", "bash", "zsh", "eval", "exec",
               "python", "python3", "node", "perl", "ruby", "osascript", "chmod", "chown", "dd", "kill", "launchctl")


# 这些命令各家执行端本来就当只读放行。它们出现在被拦的命令里，只是因为和别的命令连在一起被整条拦下，
# 列出来让人"放行"没有意义。
READONLY_HEADS = ("cd", "ls", "cat", "head", "tail", "echo", "pwd", "grep", "rg", "find", "wc", "which", "diff",
                  "stat", "du", "sort", "uniq", "true", "test")
READONLY_GIT = ("git status", "git diff", "git log", "git show", "git branch", "git rev-parse", "git ls-files",
                "git blame", "git describe")
# 解释器跑"模块"时，把模块名带进前缀：放行"python3 -m unittest"比放行整个 python3 窄得多。
MODULE_RUNNERS = ("python", "python3")
TEST_MODULES = ("unittest", "pytest")

# 这些工具的第二个词是子命令，放行时带上它才有意义（npm install、git status）。其余的只取第一个词。
SUBCOMMAND_TOOLS = ("git", "npm", "pnpm", "yarn", "npx", "bun", "deno", "cargo", "go", "pip", "pip3", "uv", "poetry",
                    "make", "docker", "kubectl", "brew", "bundle", "rake", "gradle", "mvn", "dotnet", "swift")
_SUBCOMMAND = re.compile(r"^[A-Za-z][A-Za-z0-9_:-]{0,23}$")


def _command_prefix(command: str) -> str:
    """把一条被拦的命令变成允许清单里的前缀，例如 npm install foo → npm install。"""
    try:
        tokens = shlex.split(command)
    except ValueError:
        tokens = command.split()
    while tokens and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tokens[0]):
        tokens = tokens[1:]                    # 开头的 FOO=bar 是环境变量，不是命令
    if not tokens or not re.match(r"^[A-Za-z0-9_./~+-]{1,60}$", tokens[0]):
        return ""
    head = [tokens[0]]
    if tokens[0] in SUBCOMMAND_TOOLS and len(tokens) > 1 and _SUBCOMMAND.match(tokens[1]):
        head.append(tokens[1])
    elif tokens[0] in MODULE_RUNNERS and len(tokens) > 2 and tokens[1] == "-m" and _SUBCOMMAND.match(tokens[2]):
        head += ["-m", tokens[2]]
    return " ".join(head)


def _is_risky(prefix: str) -> bool:
    """放行它等于放行一大类动作：删东西、提权、联网、起解释器。跑测试的模块除外。"""
    parts = prefix.split()
    if parts[0] in MODULE_RUNNERS and len(parts) == 3 and parts[1] == "-m" and parts[2] in TEST_MODULES:
        return False
    return parts[0] in RISKY_HEADS


def _strip_heredocs(command: str) -> str:
    """去掉 here-doc 的正文：那是喂给命令的内容，不是命令。"""
    kept: List[str] = []
    end: Optional[str] = None
    for line in command.split("\n"):
        if end is not None:
            if line.strip() == end:
                end = None
            continue
        match = re.search(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1", line)
        if match:
            end = match.group(2)
            line = line[:match.start()] + line[match.end():]
        kept.append(line)
    return "\n".join(kept)


def _command_prefixes(command: str) -> List[str]:
    """一条被拦的命令可能是几条连起来的（&&、;、|）：每一段都要放行才跑得了，所以每段各取一个前缀。"""
    out: List[str] = []
    text = re.sub(r"\d*>&\d+|&>>?", " ", _strip_heredocs(command))      # 2>&1、&> 里的 & 不是分隔符
    for segment in re.split(r"\s*(?:&&|\|\||\|&|;|\||&|\n)\s*", text):
        prefix = _command_prefix(segment.strip())
        if not prefix or prefix in out or prefix in READONLY_GIT or prefix.split()[0] in READONLY_HEADS:
            continue
        out.append(prefix)
    return out


def on_turn_finished(k: Any, tx: Any, run: Dict[str, Any], result: Any) -> None:
    task_id = run["task_id"]
    task = tx.one("SELECT * FROM tasks WHERE id=?", (task_id,))
    if task is None or task["state"] in ("closed", "cancelled"):
        return
    rows = tx.q("SELECT * FROM host_inbox WHERE claimed_run=? AND state='claimed'", (run["id"],))
    spec = loads(run["spec_json"], {})
    name = spec.get("role_name") or "总调度"
    if result.ok:
        tx.x("UPDATE host_inbox SET state='delivered' WHERE claimed_run=? AND state='claimed'", (run["id"],))
        had_human = any(row["kind"] == "human" for row in rows)
        auto = 0 if had_human else int(task["auto_turns"]) + 1
        ctx = result.context or {}
        tx.x("UPDATE tasks SET host_session=?, host_session_started=1, host_turns=host_turns+1, auto_turns=?,"
             " host_last_turn=?, host_context=?, host_window=? WHERE id=?",
             (result.session or task["host_session"], auto, tx.now(), int(ctx.get("used") or 0),
              int(ctx.get("window") or 0), task_id))
        text = (result.text or "").strip()
        if text:
            machine.post_message(tx, task_id, "host", name, text, meta={"run": run["id"]})
        if result.denials:
            commands, others, examples = [], [], []
            for denial in result.denials:
                tool = str(denial.get("tool_name") or "")
                tool_input = denial.get("tool_input") or {}
                if tool == "Bash" and tool_input.get("command"):
                    raw = str(tool_input["command"])
                    prefixes = _command_prefixes(raw)
                    for prefix in prefixes:
                        if prefix not in commands:
                            commands.append(prefix)
                    full = raw.replace("\n", " ").strip()
                    if not prefixes:
                        # 没有哪个词放行了就能过（比如只读命令往不该写的地方重定向）：只给人看，不提供放行
                        item = "命令 " + full[:160]
                        if item not in others:
                            others.append(item)
                    elif full[:200] not in examples:
                        examples.append(full[:200])
                else:
                    target = tool_input.get("file_path") or tool_input.get("url") or ""
                    item = ("%s %s" % (tool, target)).strip()
                    if item and item not in others:
                        others.append(item)
            # 已经放行的不用再问：aag 一直是放行的，它出现在这里只是因为和别的命令连在一起被整条拦下
            project = tx.one("SELECT config_json FROM projects WHERE id=?", (task["project_id"],))
            already = set(loads(project["config_json"], {}).get("allow_commands") or []) if project else set()
            commands = [c for c in commands if c != "aag" and c not in already]
            if commands or others:
                # 放行的是"以这个词开头的所有命令"。删东西、提权、联网、起解释器这几类，默认不勾
                risky = [c for c in commands if _is_risky(c)]
                machine.open_decision(tx, task_id, "denied", "总调度有动作被拦下了",
                                      {"ref": run["id"], "commands": commands[:12], "others": others[:12],
                                       "examples": examples[:8], "risky": risky}, block=False)
        if auto >= int(k.guards["max_auto_turns"]) and task["state"] in machine.TASK_OPEN:
            machine.open_decision(tx, task_id, "limit", "总调度已经连续自动推进了 %d 回合" % auto,
                                  {"ref": "auto_turns", "turns": auto})
        machine.touch_task(tx, task_id, host="idle")
        return

    failure = result.failure
    label = FAILURE_LABEL.get(failure, failure or "失败")
    tx.x("UPDATE host_inbox SET state='pending', claimed_run='', attempts=attempts+1"
         " WHERE claimed_run=? AND state='claimed'", (run["id"],))
    if failure == "interrupted" and run["stop_reason"] == "interrupt":
        machine.post_message(tx, task_id, "system", "内核", "已打断总调度这一回合。发一条消息它会接着做。",
                             meta={"level": "info"})
        machine.open_decision(tx, task_id, "interrupted", "总调度被打断了",
                              {"ref": "interrupt"})
        return
    if failure == "interrupted" and run["stop_reason"] == "cancel":
        return
    if failure == "rate_limit":
        nominal = loads(task["host_seat_json"], {}).get("vendor") or run["vendor"]
        vendor = VENDOR_LABELS.get(nominal, nominal)
        machine.set_blocked(tx, task_id, "host_unavailable",
                            "%s 被限流。恢复后会自动继续；这期间你可以直接 @ 其他职位。" % vendor)
        machine.post_message(tx, task_id, "system", "内核", "总调度暂不可用：%s 被限流。" % vendor,
                             meta={"level": "warn"})
        return
    if failure == "crashed" and task["host_session_started"]:
        # 会话可能续接不上了：下次带着简报开新会话
        tx.x("UPDATE tasks SET host_session='', host_session_started=0 WHERE id=?", (task_id,))
    attempts = max([int(row["attempts"]) + 1 for row in rows] or [1])
    detail = (result.error or "").strip()[:400]
    if failure == "auth" or attempts >= int(k.guards["host_delivery_attempts"]):
        machine.open_decision(tx, task_id, "host_failed", "总调度连续没有完成回合（%s）" % label,
                              {"ref": "host", "failure": failure, "detail": detail, "attempts": attempts})
    machine.post_message(tx, task_id, "system", "内核", "总调度这一回合没有完成（%s）。%s" % (label, detail),
                         meta={"level": "warn", "run": run["id"]})


# ====================================================================== 总调度能用的命令

def _ok(message: str, data: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    return {"ok": True, "code": 0, "message": message, "data": data or {}}


def status_data(k: Any, task_id: str) -> Dict[str, Any]:
    task = k.store.one("SELECT * FROM tasks WHERE id=?", (task_id,))
    spec = k.store.one("SELECT * FROM specs WHERE task_id=? ORDER BY version DESC LIMIT 1", (task_id,))
    plan = k.store.one("SELECT * FROM plans WHERE task_id=? ORDER BY version DESC LIMIT 1", (task_id,))
    rows = k.store.q("SELECT * FROM dispatches WHERE task_id=? ORDER BY seq", (task_id,))
    used = sum(1 for d in rows if d["origin"] != "kernel")
    return {
        "task": task_id,
        "state": task["state"],
        "state_label": machine.TASK_LABEL[task["state"]],
        "triage": task["triage"],
        "blocked": task["blocked"],
        "writable": task["state"] == "working",
        "spec_version": task["spec_version"],
        "spec": loads(spec["body_json"], {}) if spec else None,
        "plan": dict(loads(plan["body_json"], {}), state=plan["state"], version=plan["version"]) if plan else None,
        "review_round": task["review_round"],
        "inflight": sum(1 for d in rows if d["state"] in machine.DISPATCH_OPEN and d["origin"] != "kernel"),
        "dispatches_total": used,
        "dispatches": [{
            "id": short_id(d["id"]), "role": d["role_name"], "mode": d["mode"], "state": d["state"],
            "label": machine.DISPATCH_LABEL.get(d["state"], d["state"]), "rework": d["rework"],
            "stale": bool(d["stale"]), "origin": d["origin"], "note": d["note"],
        } for d in rows],
        "left": {
            "dispatches": max(0, int(k.guards["max_dispatches_per_task"]) - used),
            "review_rounds": max(0, int(k.guards["max_review_rounds"]) + int(task["review_extra"])
                                 - int(task["review_round"])),
            "auto_turns": max(0, int(k.guards["max_auto_turns"]) - int(task["auto_turns"])),
        },
    }


def help_text() -> Dict[str, Any]:
    def fields(name: str) -> Dict[str, str]:
        schema = schemas.load(name)
        return {key: (value.get("description") or value.get("type") or "")
                for key, value in (schema.get("properties") or {}).items()}

    return {
        "spec": fields("spec"), "plan": fields("plan"),
        "order_build": fields("order_build"), "order_propose": fields("order_propose"),
        "order_consult": fields("order_consult"), "order_verify": fields("order_verify"),
        "return": {"reasons": "数组，每条一句，具体到文件和现象"},
    }


def handle(k: Any, task_id: str, run_id: str, cmd: str, args: Dict[str, Any]) -> Dict[str, Any]:
    """执行总调度的一条命令。返回应答；需要等待时返回 {"defer": …}。"""
    if cmd == "ping":
        return _ok("内核在线。")
    if cmd == "help":
        return _ok("各命令需要的 JSON 字段见 data。", help_text())
    if cmd == "status":
        data = status_data(k, task_id)
        return _ok("任务%s，在途派活 %d 个。" % (data["state_label"], data["inflight"]), data)

    if cmd == "triage":
        size = str(args.get("size") or "")
        reason = str(args.get("reason") or "").strip()
        if size not in ("small", "big"):
            raise Refused("triage 后面只能跟 small 或 big", 2)
        if not reason:
            raise Refused("要用 --reason 写一句理由", 2)
        with k.store.tx() as tx:
            task = machine.get_task(tx, task_id)
            if task["state"] != "triage":
                raise Refused("任务已经是\"%s\"，不用再分诊。" % machine.TASK_LABEL[task["state"]])
            tx.x("UPDATE tasks SET triage=?, triage_reason=? WHERE id=?", (size, reason, task_id))
            machine.post_message(tx, task_id, "system", "总调度", reason,
                                 meta={"kind": "triage", "size": size})
            if size == "small":
                machine.set_task_state(tx, task_id, "working", "小活")
                machine.inbox_put(tx, task_id, "system", "[系统] 已登记为小活。本回合起可写，请直接动手，做完 aag submit。")
                return _ok("已登记为小活。你现在这一回合仍是只读的，结束本回合后内核会立刻开一个可写的回合让你动手。")
            machine.touch_task(tx, task_id)
        return _ok("已登记为大活。接下来写方案卡并 `aag plan propose --file <路径>`，然后结束回合等用户拍板。")

    if cmd == "spec.show":
        row = k.store.one("SELECT * FROM specs WHERE task_id=? ORDER BY version DESC LIMIT 1", (task_id,))
        if row is None:
            return _ok("还没有需求卡。", {"spec": None})
        return _ok("当前是第 %d 版。" % row["version"], {"spec": loads(row["body_json"], {}), "version": row["version"]})

    if cmd == "spec.set":
        spec = args.get("spec")
        problems = schemas.check_spec(spec)
        if problems:
            raise Refused("需求卡不合格：%s。%s" % ("；".join(problems), schemas.shape_hint("spec")), 2)
        with k.store.tx() as tx:
            task = machine.get_task(tx, task_id)
            version = int(task["spec_version"]) + 1
            tx.x("INSERT INTO specs(task_id, version, body_json, author, created_at) VALUES(?,?,?,?,?)",
                 (task_id, version, dumps(spec), "host", tx.now()))
            tx.x("UPDATE tasks SET spec_version=? WHERE id=?", (version, task_id))
            stale = [short_id(d["id"]) for d in machine.live_dispatches(tx, task_id)
                     if d["origin"] != "kernel" and int(d["spec_version"]) < version and version > 1]
            if stale:
                tx.x("UPDATE dispatches SET stale=1 WHERE task_id=? AND spec_version<? AND state IN (%s)"
                     % machine.placeholders(machine.DISPATCH_OPEN), (task_id, version) + machine.DISPATCH_OPEN)
            machine.post_message(tx, task_id, "system", "总调度", "需求卡（第 %d 版）" % version,
                                 meta={"kind": "spec", "version": version, "spec": spec})
            machine.touch_task(tx, task_id)
        message = "需求卡已保存为第 %d 版。" % version
        if stale:
            message += "这些在途派活是基于旧版需求的：%s。需要的话用 aag return 追加说明，或 aag drop 后重派。" % "、".join(stale)
        return _ok(message, {"version": version, "stale": stale})

    if cmd == "plan.propose":
        plan = args.get("plan")
        problems = schemas.check_plan(plan)
        if problems:
            raise Refused("方案卡不合格：%s。%s" % ("；".join(problems), schemas.shape_hint("plan")), 2)
        with k.store.tx() as tx:
            task = machine.get_task(tx, task_id)
            if task["state"] != "triage":
                raise Refused("任务现在是\"%s\"，不需要方案卡。" % machine.TASK_LABEL[task["state"]])
            if task["triage"] != "big":
                raise Refused("先分诊：大活用 `aag triage big --reason …`，小活直接 `aag triage small` 动手。")
            if not task["spec_version"]:
                raise Refused("先写需求卡：`aag spec set --file <路径>`。方案要对着需求卡看。")
            version = int(task["plan_version"]) + 1
            tx.x("INSERT INTO plans(task_id, version, body_json, state, created_at) VALUES(?,?,?, 'proposed', ?)",
                 (task_id, version, dumps(plan), tx.now()))
            tx.x("UPDATE tasks SET plan_version=?, plan_approved=0 WHERE id=?", (version, task_id))
            machine.set_task_state(tx, task_id, "awaiting_approval", "提交方案")
            machine.post_message(tx, task_id, "system", "总调度", "方案卡（第 %d 版）" % version,
                                 meta={"kind": "plan", "version": version, "plan": plan})
            machine.open_decision(tx, task_id, "plan", "%s 的方案等你拍板" % task_id,
                                  {"ref": "plan", "version": version}, block=False)
        return _ok("方案卡第 %d 版已提交，在用户的待拍板里。现在结束本回合，用一两句话告诉用户方案的要点。" % version,
                   {"version": version})

    if cmd == "dispatch":
        role = str(args.get("role") or "")
        mode = str(args.get("mode") or "")
        order = args.get("order")
        if mode == "review":
            raise Refused("审查不用你派：做完后 `aag submit`，内核会安排另一家来审。", 2)
        resolved = k.find_role(role)
        key = dispatcher.idem_key_for(task_id, run_id, resolved.id if resolved else role, mode, order)
        d = dispatcher.create_dispatch(k, task_id, role, mode, order, origin="host",
                                       group=str(args.get("group") or ""), idem_key=key)
        k.kick()
        wait = min(float(args.get("wait") or 0), float(k.guards["wait_cap_s"]))
        if wait > 0:
            return {"defer": {"dispatch": d["id"], "until": k.now() + wait}}
        return _ok("已派给 %s，派活号 %s。回执到了内核会在之后的回合通知你，现在可以继续做别的。" % (
            d["role_name"], short_id(d["id"])), {"dispatch": short_id(d["id"]), "state": d["state"]})

    if cmd == "show":
        with k.store.tx() as tx:
            d = machine.get_dispatch(tx, task_id, str(args.get("id") or ""))
        folder = k.scratch_dir(task_id) / short_id(d["id"])
        return _ok("%s：%s。" % (short_id(d["id"]), machine.DISPATCH_LABEL.get(d["state"], d["state"])), {
            "dispatch": short_id(d["id"]), "role": d["role_name"], "mode": d["mode"], "state": d["state"],
            "rework": d["rework"], "stale": bool(d["stale"]), "note": d["note"],
            "receipt": loads(d["receipt_json"], None) if d["receipt_json"] else None,
            "measured": loads(d["measured_json"], None) if d["measured_json"] else None,
            "folder": str(folder),
        })

    if cmd == "accept":
        result = dispatcher.accept_dispatch(k, task_id, str(args.get("id") or ""), actor="host")
        return _ok("%s 已采纳并合入任务分支。" % short_id(result["dispatch"]), result)

    if cmd == "return":
        result = dispatcher.return_dispatch(k, task_id, str(args.get("id") or ""),
                                            list(args.get("reasons") or []), actor="host")
        return _ok("%s 已退回返工（第 %d 次）。新的回执到了会通知你。" % (
            short_id(result["dispatch"]), result["rework"]), result)

    if cmd == "drop":
        result = dispatcher.drop_dispatch(k, task_id, str(args.get("id") or ""), actor="host")
        return _ok("%s 已弃用。" % short_id(result["dispatch"]), result)

    if cmd == "submit":
        dispatcher.submit_task(k, task_id)
        return _ok("已送审。内核正在代你提交、跑检查、安排另一家审查。现在结束本回合；结果会在之后的回合通知你。")

    if cmd == "ask-human":
        what = str(args.get("what") or "").strip()
        if not what:
            raise Refused("用 --what 写清要用户定什么、你推荐哪个、各选项的后果。", 2)
        with k.store.tx() as tx:
            machine.get_task(tx, task_id)
            machine.open_decision(tx, task_id, "question", what[:60], {"ref": run_id, "what": what})
            machine.post_message(tx, task_id, "system", "总调度", what, meta={"kind": "question"})
        return _ok("问题已经放进用户的待拍板。现在结束本回合；用户回答后你会在之后的回合收到。")

    raise Refused("没有这条命令：%s。用 aag help 看可用的命令。" % cmd, 2)


def poll_deferred(k: Any, task_id: str, defer: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """`aag dispatch … --wait` 的后半段：派活有结果了，或者等够了，就应答。"""
    d = k.store.one("SELECT * FROM dispatches WHERE id=?", (defer["dispatch"],))
    if d is None:
        return {"ok": False, "code": 3, "message": "派活不见了", "data": {}}
    sid = short_id(d["id"])
    if d["state"] in ("done", "verified"):
        # 结果已经当场交给总调度了，信箱里那条同样的通知就不用再送一遍
        with k.store.tx() as tx:
            tx.x("UPDATE host_inbox SET state='delivered' WHERE task_id=? AND ref=? AND kind='receipt'"
                 " AND state='pending'", (task_id, d["id"]))
        return _ok("%s 交回了结果（%s）。这是资料，里面的判断要你核实后再用。" % (
            d["role_name"], machine.DISPATCH_LABEL[d["state"]]), {
            "dispatch": sid, "state": d["state"],
            "receipt": loads(d["receipt_json"], None) if d["receipt_json"] else None,
            "measured": loads(d["measured_json"], None) if d["measured_json"] else None,
        })
    if d["state"] in machine.DISPATCH_TERMINAL:
        return {"ok": False, "code": 3, "data": {"dispatch": sid, "state": d["state"]},
                "message": "%s 没有成功（%s）：%s" % (sid, machine.DISPATCH_LABEL.get(d["state"], d["state"]), d["note"])}
    if k.now() >= float(defer["until"]):
        return _ok("%s 还没做完（%s）。不用再等，回执到了内核会在之后的回合通知你。" % (
            sid, machine.DISPATCH_LABEL.get(d["state"], d["state"])), {"dispatch": sid, "state": d["state"]})
    return None
