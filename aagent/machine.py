"""状态机的基础部分：状态词表、允许的迁移、事务内的小工具。

这里的函数都只接收事务句柄，不做 IO。状态迁移用"带期望状态的更新"实现，
所以迟到或重复的结果只会生效一次。
"""
from typing import Any, Dict, Iterable, List, Optional

from .store import Tx, dumps, loads, new_id


class Refused(Exception):
    """命令被拒绝。code 2 表示输入不对，3 表示被护栏或当前状态拒绝。

    message 要写清发生了什么、下一步该怎么做，它会原样显示给总调度或用户。
    """

    def __init__(self, message: str, code: int = 3, data: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.message = message
        self.code = code
        self.data = data or {}


TASK_LABEL = {
    "triage": "分诊中",
    "awaiting_approval": "待拍板",
    "working": "进行中",
    "reviewing": "审查中",
    "ready": "待合并",
    "merged": "已合并",
    "closed": "已结束",
    "cancelled": "已取消",
}
TASK_OPEN = ("triage", "awaiting_approval", "working", "reviewing", "ready")

BLOCKED_LABEL = {
    "": "",
    "needs_human": "待处理",
    "tripped": "已熔断",
    "host_unavailable": "总调度暂不可用",
}

TASK_NEXT = {
    "triage": ("working", "awaiting_approval", "closed", "cancelled"),
    "awaiting_approval": ("working", "triage", "closed", "cancelled"),
    "working": ("reviewing", "triage", "ready", "closed", "cancelled"),
    "reviewing": ("working", "ready", "closed", "cancelled"),
    "ready": ("merged", "working", "closed", "cancelled"),
    "merged": (),
    "closed": ("triage",),
    "cancelled": (),
}

DISPATCH_LABEL = {
    "queued": "排队中",
    "preparing": "准备中",
    "running": "进行中",
    "gating": "检查中",
    "verified": "待验收",
    "merging": "合入中",
    "accepted": "已采纳",
    "done": "已完成",
    "dropped": "已弃用",
    "failed": "已失败",
    "timeout": "已超时",
    "cancelled": "已取消",
}
DISPATCH_LIVE = ("queued", "preparing", "running", "gating")        # 还在路上
DISPATCH_OPEN = DISPATCH_LIVE + ("verified", "merging")            # 还没有了结
DISPATCH_TERMINAL = ("accepted", "done", "dropped", "failed", "timeout", "cancelled")


def placeholders(items: Iterable[Any]) -> str:
    return ",".join("?" for _ in items)


def short_id(dispatch_id: str) -> str:
    """T-12.D-3 → D-3。给人和总调度看的都是短号。"""
    return dispatch_id.split(".", 1)[1] if "." in dispatch_id else dispatch_id


def get_task(tx: Tx, task_id: str) -> Dict[str, Any]:
    task = tx.one("SELECT * FROM tasks WHERE id=?", (task_id,))
    if task is None:
        raise Refused("没有任务 %s" % task_id, 2)
    return task


def get_dispatch(tx: Tx, task_id: str, ref: str) -> Dict[str, Any]:
    """按短号（D-3）或全号找派活。"""
    ref = (ref or "").strip()
    full = ref if "." in ref else "%s.%s" % (task_id, ref)
    row = tx.one("SELECT * FROM dispatches WHERE id=? AND task_id=?", (full, task_id))
    if row is None:
        raise Refused("这个任务里没有派活 %s。用 aag status 看有哪些。" % ref, 2)
    return row


def touch_task(tx: Tx, task_id: str, **payload: Any) -> None:
    tx.x("UPDATE tasks SET updated_at=? WHERE id=?", (tx.now(), task_id))
    tx.emit("task.updated", task_id, payload=payload)


def set_task_state(tx: Tx, task_id: str, new: str, note: str = "") -> None:
    task = get_task(tx, task_id)
    old = task["state"]
    if old == new:
        return
    if new not in TASK_NEXT.get(old, ()):
        raise Refused("任务当前是\"%s\"，不能变成\"%s\"" % (TASK_LABEL.get(old, old), TASK_LABEL.get(new, new)))
    closed = tx.now() if new in ("merged", "closed", "cancelled") else None
    tx.x("UPDATE tasks SET state=?, updated_at=?, closed_at=? WHERE id=?",
         (new, tx.now(), closed, task_id))
    tx.emit("task.updated", task_id, payload={"state": new, "from": old, "note": note})
    if closed is not None:
        if new in ("cancelled", "closed"):
            cancel_task_work(tx, task_id)
        # 任务了结了，它名下还没处理的待拍板（比如被拦下的命令）也就不用再问人了
        for row in tx.q("SELECT id, kind FROM decisions WHERE task_id=? AND state='open'", (task_id,)):
            tx.x("UPDATE decisions SET state='resolved', answer_json=?, resolved_at=? WHERE id=?",
                 (dumps({"answer": "", "note": "任务已结束"}), tx.now(), row["id"]))
            tx.emit("decision.resolved", task_id, payload={"id": row["id"], "kind": row["kind"], "answer": ""})


def cancel_task_work(tx: Tx, task_id: str) -> None:
    tx.x("UPDATE host_inbox SET state='dropped' WHERE task_id=? AND state IN ('pending','claimed')", (task_id,))
    for row in live_dispatches(tx, task_id):
        set_dispatch(tx, row["id"], DISPATCH_OPEN, state="cancelled", ended_at=tx.now(), note="任务已结束")
    tx.x("UPDATE runs SET state='finished', failure='interrupted', ended_at=?, stop_reason='cancel'"
         " WHERE task_id=? AND state='starting'", (tx.now(), task_id))
    tx.x("UPDATE runs SET stop_reason='cancel' WHERE task_id=? AND state='running'", (task_id,))


def set_blocked(tx: Tx, task_id: str, blocked: str, note: str = "") -> None:
    tx.x("UPDATE tasks SET blocked=?, blocked_note=?, updated_at=? WHERE id=?",
         (blocked, note, tx.now(), task_id))
    tx.emit("task.updated", task_id, payload={"blocked": blocked, "note": note})


def set_dispatch(tx: Tx, dispatch_id: str, expect: Iterable[str], **fields: Any) -> bool:
    """带期望状态的更新。当前状态不在 expect 里就什么都不做并返回 False。"""
    expect = tuple(expect)
    row = tx.one("SELECT task_id, state FROM dispatches WHERE id=?", (dispatch_id,))
    if row is None or (expect and row["state"] not in expect):
        return False
    if not fields:
        return True
    cols = ", ".join("%s=?" % key for key in fields)
    values = [dumps(v) if isinstance(v, (dict, list)) else v for v in fields.values()]
    tx.x("UPDATE dispatches SET %s WHERE id=?" % cols, values + [dispatch_id])
    tx.emit("dispatch.updated", row["task_id"], dispatch_id,
            payload={"state": fields.get("state", row["state"])})
    return True


def post_message(tx: Tx, task_id: str, author_kind: str, author: str, body: str,
                 mentions: Optional[List[str]] = None, meta: Optional[Dict[str, Any]] = None) -> int:
    """author_kind：human、host、role、system。"""
    cur = tx.x("INSERT INTO messages(task_id, author_kind, author, body, mentions_json, meta_json, created_at)"
               " VALUES(?,?,?,?,?,?,?)",
               (task_id, author_kind, author, body, dumps(mentions or []), dumps(meta or {}), tx.now()))
    mid = int(cur.lastrowid)
    tx.emit("message.created", task_id, actor=author, payload={"id": mid, "author_kind": author_kind})
    return mid


def inbox_put(tx: Tx, task_id: str, kind: str, text: str, ref: str = "", hold_group: str = "",
              data: Optional[Dict[str, Any]] = None) -> int:
    """往总调度的信箱里放一条。text 是它在回合消息里看到的那一行。"""
    body = dict(data or {})
    body["text"] = text
    cur = tx.x("INSERT INTO host_inbox(task_id, kind, ref, body_json, state, hold_group, created_at)"
               " VALUES(?,?,?,?,'pending',?,?)",
               (task_id, kind, ref, dumps(body), hold_group, tx.now()))
    return int(cur.lastrowid)


def open_decision(tx: Tx, task_id: str, kind: str, title: str, body: Dict[str, Any],
                  block: bool = True) -> str:
    """放一件事进待拍板收件箱。同一任务同一种类已有未处理的就复用。"""
    if task_id and get_task(tx, task_id)["state"] not in TASK_OPEN:
        raise Refused("任务已结束，不能再创建待拍板事项。")
    existing = tx.one("SELECT id FROM decisions WHERE task_id=? AND kind=? AND state='open'"
                      " AND json_extract(body_json, '$.ref') IS ?",
                      (task_id, kind, body.get("ref")))
    if existing is not None:
        tx.x("UPDATE decisions SET title=?, body_json=? WHERE id=?", (title, dumps(body), existing["id"]))
        tx.emit("decision.opened", task_id, payload={"id": existing["id"], "kind": kind})
        return existing["id"]
    did = new_id("q", 4)
    tx.x("INSERT INTO decisions(id, task_id, kind, title, body_json, state, created_at)"
         " VALUES(?,?,?,?,?,'open',?)", (did, task_id, kind, title, dumps(body), tx.now()))
    tx.emit("decision.opened", task_id, payload={"id": did, "kind": kind})
    if block and task_id:
        set_blocked(tx, task_id, "needs_human", title)
    return did


def close_decision(tx: Tx, decision_id: str, answer: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    row = tx.one("SELECT * FROM decisions WHERE id=?", (decision_id,))
    if row is None or row["state"] != "open":
        return None
    tx.x("UPDATE decisions SET state='resolved', answer_json=?, resolved_at=? WHERE id=?",
         (dumps(answer), tx.now(), decision_id))
    tx.emit("decision.resolved", row["task_id"], payload={"id": decision_id, "kind": row["kind"],
                                                          "answer": str(answer.get("answer") or "")})
    row["body"] = loads(row["body_json"], {})
    return row


def unblock_if_clear(tx: Tx, task_id: str) -> None:
    """没有未处理的待拍板事项了，就解除"待处理"。"""
    if not task_id:
        return
    task = tx.one("SELECT blocked FROM tasks WHERE id=?", (task_id,))
    if task is None or task["blocked"] != "needs_human":
        return
    remaining = tx.val("SELECT COUNT(*) FROM decisions WHERE task_id=? AND state='open'"
                       " AND kind NOT IN ('merge','acceptance')", (task_id,), 0)
    if not remaining:
        set_blocked(tx, task_id, "", "")


def live_dispatches(tx: Tx, task_id: str, modes: Optional[Iterable[str]] = None) -> List[Dict[str, Any]]:
    sql = ("SELECT * FROM dispatches WHERE task_id=? AND state IN (%s)" % placeholders(DISPATCH_OPEN))
    args: List[Any] = [task_id] + list(DISPATCH_OPEN)
    if modes:
        modes = tuple(modes)
        sql += " AND mode IN (%s)" % placeholders(modes)
        args += list(modes)
    return tx.q(sql + " ORDER BY seq", args)
