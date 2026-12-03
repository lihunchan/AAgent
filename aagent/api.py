"""人用接口：把账本里的状态整理成界面要的形状，并把界面的操作转成内核命令。

这里只做读取和转发，不含业务规则；规则都在内核里。
"""
import os
import re
import time
from typing import Any, Dict, List, Optional, Tuple

from . import __version__, dispatcher, machine, roles as roles_mod
from .adapters.base import FAILURE_LABEL
from .config import DEFAULT_GUARDS, GUARD_LIMITS, VENDOR_LABELS, load_secrets
from .machine import Refused, short_id
from .schemas import MODE_LABEL
from .store import loads

DAY_S = 86400
TIMELINE_PAGE_SIZE = 800
CONNECTION_VENDORS = ("claude", "codex", "gemini")

# 时间线里怎么称呼待拍板的事，以及人的选择
DECISION_LABEL = {
    "plan": "方案", "merge": "合并主干", "acceptance": "直派的验收", "denied": "被拦下的命令",
    "question": "总调度的提问", "limit": "连续自动回合超限", "tripwire": "小活体量超限",
    "review_exhausted": "审查轮次用尽", "review_failed": "审查没有完成", "review_unavailable": "找不到审查者",
    "host_failed": "总调度回合失败", "interrupted": "已打断",
}
ANSWER_LABEL = {
    "approve": "拍板开工", "revise": "改一改", "hold": "先别做", "merge": "合并", "keep": "不合并",
    "accept": "采纳", "return": "退回", "drop": "弃用", "allow": "允许", "deny": "不允许",
    "answer": "已回答", "continue": "继续", "stop": "到此为止", "plan": "要求补方案", "again": "再修一轮",
    "abandon": "放弃任务", "retry": "重试",
}


class NotFound(Exception):
    pass


def _day_start(now: float) -> float:
    local = time.localtime(now)
    return time.mktime((local.tm_year, local.tm_mon, local.tm_mday, 0, 0, 0, 0, 0, -1))


class Api:
    def __init__(self, kernel: Any):
        self.k = kernel

    # ------------------------------------------------------------ 路由
    def handle(self, method: str, path: str, query: Dict[str, str], body: Dict[str, Any]) -> Any:
        k = self.k
        parts = [p for p in path.split("/") if p]          # ["api", ...]
        if len(parts) < 2 or parts[0] != "api":
            raise NotFound()
        head = parts[1]
        rest = parts[2:]

        if method == "GET":
            if head == "state" and not rest:
                return self.state()
            if head == "tasks" and len(rest) == 1:
                return self.task_view(rest[0])
            if head == "tasks" and len(rest) == 2 and rest[1] == "timeline":
                try:
                    after = int(query.get("after") or 0)
                    if not 0 <= after < 2 ** 63:
                        raise ValueError()
                except ValueError:
                    raise Refused("时间线的起始序号无效", 2)
                return self.timeline(rest[0], after)
            if head == "dispatches" and len(rest) == 1:
                return self.dispatch_view(rest[0])
            if head == "decisions" and not rest:
                return {"decisions": self.decisions()}
            if head == "roles" and not rest:
                return self.roles_view()
            if head == "settings" and not rest:
                return self.settings_view()
            if head == "vendors" and len(rest) == 1:
                return {"connection": self.connection(rest[0])}
            if head == "vendors" and len(rest) == 3 and rest[1] == "login":
                return k.login_status(rest[0], rest[2])
            if head == "usage" and not rest:
                return {"usage": self.usage_today()}
            if head == "doctor" and not rest:
                k.invalidate_status()
                return {"vendors": self.vendors()}
            raise NotFound()

        if method in ("POST", "PUT"):
            if head == "projects" and not rest:
                return {"project": self._project(k.add_project(str(body.get("path") or ""), str(body.get("name") or "")))}
            if head == "projects" and len(rest) == 1:
                return {"project": self._project(k.update_project(rest[0], body), detail=True)}
            if head == "tasks" and not rest:
                task = k.create_task(str(body.get("project_id") or ""), str(body.get("text") or ""),
                                     str(body.get("mode") or ""))
                return {"task": task["id"]}
            if head == "tasks" and len(rest) == 2:
                tid, action = rest
                if action == "messages":
                    return k.post_message(tid, str(body.get("text") or ""), str(body.get("mode") or ""))
                if action == "interrupt":
                    return {"ok": k.interrupt_host(tid)}
                if action == "cancel":
                    k.cancel_task(tid)
                    return {"ok": True}
                if action == "close":
                    k.close_task(tid)
                    return {"ok": True}
                if action == "rotate":
                    k.rotate_host(tid)
                    return {"ok": True}
                if action == "submit":
                    return k.submit_by_human(tid)
            if head == "dispatches" and len(rest) == 2 and rest[1] == "cancel":
                dispatcher.cancel_dispatch(k, rest[0])
                return {"ok": True}
            if head == "decisions" and len(rest) == 2 and rest[1] == "resolve":
                answer: Dict[str, Any] = {"answer": str(body.get("answer") or ""),
                                          "note": str(body.get("note") or "")}
                if isinstance(body.get("pick"), list):
                    answer["pick"] = [str(item) for item in body["pick"][:50]]
                return k.resolve_decision(rest[0], answer)
            if head == "roles" and not rest:
                return {"role": k.save_role(body)}
            if head == "settings" and not rest:
                k.update_settings(body)
                return self.settings_view()
            if head == "vendors" and len(rest) == 2:
                vendor, action = rest
                if action in ("enable", "disable"):
                    k.set_vendor_enabled(vendor, action == "enable")
                elif action == "clear":
                    k.clear_cooldown(vendor)
                elif action == "refresh":
                    k.refresh_vendor(vendor)
                    connection = self.connection(vendor)
                    return {"connection": connection, "vendors": [connection]}
                elif action == "login":
                    return {"attempt": k.open_login(vendor)}
                else:
                    raise NotFound()
                if query.get("scope") == "connection":
                    return {"connection": self.connection(vendor)}
                return {"vendors": self.vendors()}
            if head == "secrets" and rest == ["gemini"]:
                k.set_gemini_key(str(body.get("value") or ""))
                return {"ok": True, "configured": bool(load_secrets(k.home).get("gemini_api_key"))}
        raise NotFound()

    # ------------------------------------------------------------ 总览
    def vendors(self) -> List[Dict[str, Any]]:
        return [self.vendor(vendor) for vendor in CONNECTION_VENDORS]

    def vendor(self, vendor: str) -> Dict[str, Any]:
        if vendor not in CONNECTION_VENDORS:
            raise NotFound()
        state = self.k.vendor_state(vendor)
        vcfg = self.k.cfg["vendors"][vendor]
        state["enabled"] = bool(vcfg.get("enabled", True))
        return state

    def _project(self, row: Dict[str, Any], detail: bool = False) -> Dict[str, Any]:
        project = self.k.project(row["id"])
        out = {"id": project["id"], "name": project["name"], "path": project["path"],
               "is_git": bool(project["is_git"]), "base_branch": project["base_branch"],
               "config": project["config"]}
        if detail:      # 项目目录里自带的配置建议：只有设置页要看
            out["repo"] = self.k.repo_suggestion(project)
        return out

    def _task_summary(self, task: Dict[str, Any], counts: Dict[str, int], live: set) -> Dict[str, Any]:
        return {
            "id": task["id"], "title": task["title"], "state": task["state"],
            "label": machine.TASK_LABEL.get(task["state"], task["state"]),
            "blocked": task["blocked"], "blocked_label": machine.BLOCKED_LABEL.get(task["blocked"], ""),
            "project_id": task["project_id"], "updated_at": task["updated_at"],
            "created_at": task["created_at"], "open": task["state"] in machine.TASK_OPEN,
            "decisions": counts.get(task["id"], 0), "busy": task["id"] in live,
        }

    def roles_public(self, project_path: Optional[str] = None) -> List[Dict[str, Any]]:
        out = []
        for role in self.k.roles(project_path).values():
            item = role.public()
            seat = roles_mod.resolve_seat(role, self.k.cfg, vendor_ok=self.k.vendor_ok)
            fallback = roles_mod.resolve_seat(role, self.k.cfg)
            item["seat"] = seat or fallback
            item["seat_label"] = roles_mod.seat_label(seat or fallback)
            item["available"] = seat is not None
            item["mode_labels"] = {m: MODE_LABEL.get(m, m) for m in role.modes}
            out.append(item)
        return out

    def state(self) -> Dict[str, Any]:
        k = self.k
        tasks = k.store.q("SELECT * FROM tasks ORDER BY updated_at DESC LIMIT 300")
        counts = {row["task_id"]: row["n"] for row in k.store.q(
            "SELECT task_id, COUNT(*) n FROM decisions WHERE state='open' GROUP BY task_id")}
        live = set(row["task_id"] for row in k.store.q("SELECT DISTINCT task_id FROM runs WHERE state IN ('starting','running')"))
        projects = [self._project(row) for row in k.store.q("SELECT * FROM projects ORDER BY created_at")]
        for project in projects:
            if project["config"].get("repo_roles"):
                project["roles"] = self.roles_public(project["path"])
        return {
            "version": __version__,
            "demo": bool(k.cfg.get("demo")),
            "seq": k.store.last_seq(),
            "projects": projects,
            "tasks": [self._task_summary(task, counts, live) for task in tasks],
            "roles": self.roles_public(),
            "vendors": self.vendors(),
            "inbox": sum(counts.values()),
            "usage": self.usage_today(),
            "modes": MODE_LABEL,
            "guards": {key: k.guards[key] for key in ("max_review_rounds", "max_rework", "max_auto_turns",
                                                      "max_dispatches_per_task", "small_task_max_lines",
                                                      "small_task_max_files")},
        }

    def usage_today(self) -> Dict[str, Any]:
        since = _day_start(self.k.now())
        rows = self.k.store.q(
            "SELECT vendor, COUNT(*) calls, SUM(input_tokens) i, SUM(cached_tokens) c, SUM(output_tokens) o,"
            " SUM(cost_usd) cost FROM usage WHERE ts>=? GROUP BY vendor", (since,))
        out = {}
        for row in rows:
            out[row["vendor"]] = {"calls": row["calls"], "input": row["i"] or 0, "cached": row["c"] or 0,
                                  "output": row["o"] or 0, "cost_usd": round(row["cost"] or 0, 4),
                                  "label": VENDOR_LABELS.get(row["vendor"], row["vendor"])}
        return out

    # ------------------------------------------------------------ 任务
    def _work_seconds(self, where: str, arg: str) -> Dict[str, float]:
        """每个派活实际运行了多久（各次运行相加）。等验收、等合并的时间不算在内。"""
        rows = self.k.store.q(
            "SELECT dispatch_id, SUM(COALESCE(ended_at, ?) - started_at) s FROM runs"
            " WHERE %s=? AND dispatch_id!='' AND started_at IS NOT NULL GROUP BY dispatch_id" % where,
            (self.k.now(), arg))
        return {row["dispatch_id"]: max(0.0, float(row["s"] or 0)) for row in rows}

    def _dispatch_summary(self, d: Dict[str, Any], roles: Dict[str, roles_mod.Role],
                          work: Optional[Dict[str, float]] = None) -> Dict[str, Any]:
        seat = loads(d["seat_json"], {})
        role = roles.get(d["role_id"])
        receipt = loads(d["receipt_json"], None) if d["receipt_json"] else None
        return {
            "work_s": round((work or {}).get(d["id"], 0.0), 1),
            "id": d["id"], "short": short_id(d["id"]), "role_id": d["role_id"],
            "role_name": d["role_name"] or d["role_id"], "color": role.color if role else "#64748b",
            "icon": role.icon if role else "",
            "mode": d["mode"], "mode_label": MODE_LABEL.get(d["mode"], d["mode"]), "origin": d["origin"],
            "state": d["state"], "label": machine.DISPATCH_LABEL.get(d["state"], d["state"]),
            "vendor": d["vendor"], "vendor_label": VENDOR_LABELS.get(d["vendor"], d["vendor"]),
            "model": seat.get("model", ""), "rework": d["rework"], "stale": bool(d["stale"]),
            "note": d["note"], "group": d["group_id"], "created_at": d["created_at"],
            "started_at": d["started_at"], "ended_at": d["ended_at"],
            "summary": dispatcher._summary_line(d["mode"], receipt) if isinstance(receipt, dict) else "",
            "open": d["state"] in machine.DISPATCH_OPEN,
        }

    def task_view(self, task_id: str) -> Dict[str, Any]:
        k = self.k
        task = k.store.one("SELECT * FROM tasks WHERE id=?", (task_id,))
        if task is None:
            raise NotFound()
        project = k.project(task["project_id"])
        roles = k.roles(project["path"])
        spec = k.store.one("SELECT * FROM specs WHERE task_id=? ORDER BY version DESC LIMIT 1", (task_id,))
        plan = k.store.one("SELECT * FROM plans WHERE task_id=? ORDER BY version DESC LIMIT 1", (task_id,))
        messages = [{
            "id": m["id"], "author_kind": m["author_kind"], "author": m["author"], "body": m["body"],
            "mentions": loads(m["mentions_json"], []), "meta": loads(m["meta_json"], {}),
            "created_at": m["created_at"],
        } for m in k.store.q("SELECT * FROM messages WHERE task_id=? ORDER BY id", (task_id,))]
        work = self._work_seconds("task_id", task_id)
        dispatches = [self._dispatch_summary(d, roles, work) for d in k.store.q(
            "SELECT * FROM dispatches WHERE task_id=? ORDER BY seq", (task_id,))]
        decisions = [self._decision(row) for row in k.store.q(
            "SELECT * FROM decisions WHERE task_id=? AND state='open' ORDER BY created_at", (task_id,))]
        run = k.store.one("SELECT * FROM runs WHERE session_key=? AND state IN ('starting','running')"
                          " ORDER BY created_at DESC LIMIT 1", ("host:" + task_id,))
        activity: List[Dict[str, Any]] = []
        if run is not None:
            for event in k.store.q("SELECT payload_json FROM events WHERE run_id=? AND type='run.progress'"
                                   " ORDER BY seq DESC LIMIT 4", (run["id"],)):
                activity.append(loads(event["payload_json"], {}))
            activity.reverse()
        host_role = roles_mod.host_role(roles)
        seat = loads(task["host_seat_json"], {}) or (roles_mod.resolve_seat(host_role, k.cfg) if host_role else {})
        host_ok = host_role is not None and roles_mod.resolve_seat(host_role, k.cfg, vendor_ok=k.vendor_ok) is not None
        # 什么时候让人自己送审：总调度不在场，或者这个任务里有人直派并采纳了的活
        human_builds = any(d["origin"] == "human" and d["mode"] == "build" and d["state"] == "accepted"
                           for d in dispatches)
        open_builds = any(d["mode"] == "build" and d["open"] for d in dispatches)
        waiting_for = ""
        if not project["is_git"] and (task["state"] == "working" or open_builds):
            waiting_for = k.store.val("SELECT w.task_id FROM inplace_writers w JOIN tasks t ON t.id=w.task_id"
                                      " WHERE w.project_id=? AND w.task_id!=? AND t.closed_at IS NULL",
                                      (project["id"], task_id), "")
        can_submit = (task["state"] in ("triage", "working") and run is None and not open_builds
                      and (human_builds or not host_ok or task["blocked"] == "host_unavailable"))
        usage = {}
        for row in k.store.q("SELECT vendor, COUNT(*) calls, SUM(input_tokens) i, SUM(output_tokens) o,"
                             " SUM(cost_usd) cost FROM usage WHERE task_id=? GROUP BY vendor", (task_id,)):
            usage[row["vendor"]] = {"calls": row["calls"], "input": row["i"] or 0, "output": row["o"] or 0,
                                    "cost_usd": round(row["cost"] or 0, 4),
                                    "label": VENDOR_LABELS.get(row["vendor"], row["vendor"])}
        return {
            "task": {
                "id": task["id"], "title": task["title"], "state": task["state"],
                "label": machine.TASK_LABEL.get(task["state"], task["state"]),
                "open": task["state"] in machine.TASK_OPEN,
                "blocked": task["blocked"], "blocked_label": machine.BLOCKED_LABEL.get(task["blocked"], ""),
                "blocked_note": task["blocked_note"], "triage": task["triage"],
                "triage_reason": task["triage_reason"], "writable": task["state"] == "working",
                "spec_version": task["spec_version"], "plan_version": task["plan_version"],
                "plan_approved": bool(task["plan_approved"]), "review_round": task["review_round"],
                "branch": task["branch"], "worktree": task["worktree"], "created_at": task["created_at"],
                "updated_at": task["updated_at"], "can_submit": can_submit, "waiting_for_writer": waiting_for,
            },
            "project": {"id": project["id"], "name": project["name"], "path": project["path"],
                        "is_git": bool(project["is_git"]), "base_branch": project["base_branch"]},
            "spec": {"version": spec["version"], "body": loads(spec["body_json"], {})} if spec else None,
            "plan": {"version": plan["version"], "state": plan["state"], "note": plan["note"],
                     "body": loads(plan["body_json"], {})} if plan else None,
            "messages": messages,
            "dispatches": dispatches,
            "decisions": decisions,
            "host": {
                "running": run is not None, "run_id": run["id"] if run else "",
                "access": run["access"] if run else "", "since": (run["started_at"] or run["created_at"]) if run else 0,
                "activity": activity, "seat": seat, "seat_label": roles_mod.seat_label(seat) if seat else "",
                "name": host_role.name if host_role else "总调度",
                "color": host_role.color if host_role else "#6b7280", "icon": host_role.icon if host_role else "",
                "available": host_ok,
                "turns": task["host_turns"], "auto_turns": task["auto_turns"],
                "context": {"used": task["host_context"], "window": task["host_window"]},
                "pending": k.store.val("SELECT COUNT(*) FROM host_inbox WHERE task_id=? AND state='pending'"
                                       " AND kind!='direct_note'", (task_id,), 0),
            },
            "usage": usage,
            "roles": [r for r in self.roles_public(project["path"]) if r["enabled"]],
            "seq": k.store.last_seq(),
        }

    def _decision(self, row: Dict[str, Any]) -> Dict[str, Any]:
        return {"id": row["id"], "task_id": row["task_id"], "kind": row["kind"], "title": row["title"],
                "body": loads(row["body_json"], {}), "created_at": row["created_at"]}

    def decisions(self) -> List[Dict[str, Any]]:
        titles = {row["id"]: row["title"] for row in self.k.store.q("SELECT id, title FROM tasks")}
        out = []
        for row in self.k.store.q("SELECT * FROM decisions WHERE state='open' ORDER BY created_at"):
            item = self._decision(row)
            item["task_title"] = titles.get(row["task_id"], "")
            if row["kind"] == "plan":
                plan = self.k.store.one("SELECT body_json, version FROM plans WHERE task_id=? ORDER BY version DESC LIMIT 1",
                                        (row["task_id"],))
                if plan is not None:
                    item["plan"] = loads(plan["body_json"], {})
            out.append(item)
        return out

    # ------------------------------------------------------------ 派活详情
    def dispatch_view(self, dispatch_id: str) -> Dict[str, Any]:
        k = self.k
        d = k.store.one("SELECT * FROM dispatches WHERE id=?", (dispatch_id,))
        if d is None:
            raise NotFound()
        task = k.store.one("SELECT * FROM tasks WHERE id=?", (d["task_id"],))
        project = k.project(task["project_id"])
        out = self._dispatch_summary(d, k.roles(project["path"]), self._work_seconds("dispatch_id", dispatch_id))
        out["order"] = loads(d["order_json"], {})
        out["packet"] = loads(d["packet_json"], {})
        out["receipt"] = loads(d["receipt_json"], None) if d["receipt_json"] else None
        out["measured"] = loads(d["measured_json"], None) if d["measured_json"] else None
        out["failure"] = d["failure"]
        out["failure_label"] = FAILURE_LABEL.get(d["failure"], d["failure"])
        out["runs"] = [{
            "id": r["id"], "state": r["state"], "failure": r["failure"],
            "failure_label": FAILURE_LABEL.get(r["failure"], r["failure"]), "started_at": r["started_at"],
            "ended_at": r["ended_at"], "vendor": r["vendor"], "model": r["model"],
        } for r in k.store.q("SELECT * FROM runs WHERE dispatch_id=? ORDER BY created_at", (dispatch_id,))]
        patch = ""
        for folder in (k.scratch_dir(d["task_id"]) / short_id(dispatch_id), k.materials_dir(dispatch_id)):
            path = folder / "changes.patch"
            if path.exists():
                try:
                    patch = path.read_text(encoding="utf-8", errors="replace")[:400000]
                except OSError:
                    patch = ""
                break
        out["patch"] = patch
        out["activity"] = [loads(e["payload_json"], {}) for e in k.store.q(
            "SELECT payload_json FROM events WHERE dispatch_id=? AND type='run.progress' ORDER BY seq DESC LIMIT 30",
            (dispatch_id,))][::-1]
        return out

    # ------------------------------------------------------------ 时间线
    def timeline(self, task_id: str, after: int) -> Dict[str, Any]:
        if self.k.store.one("SELECT 1 FROM tasks WHERE id=?", (task_id,)) is None:
            raise NotFound()
        names = {d["id"]: "%s %s" % (short_id(d["id"]), d["role_name"]) for d in self.k.store.q(
            "SELECT id, role_name FROM dispatches WHERE task_id=?", (task_id,))}
        events = []
        page = self.k.store.events_after(after, TIMELINE_PAGE_SIZE + 1, task_id)
        rows = page[:TIMELINE_PAGE_SIZE]
        for event in rows:
            text = self._describe(event, names)
            if text is None:
                continue
            events.append({"seq": event["seq"], "ts": event["ts"], "type": event["type"], "actor": event["actor"],
                           "dispatch": short_id(event["dispatch_id"]) if event["dispatch_id"] else "",
                           "text": text})
        # 游标跟着账本走，即使整页都是不展示的进度事件也能继续向后读。
        return {"events": events, "next_after": rows[-1]["seq"] if rows else after,
                "has_more": len(page) > len(rows)}

    @staticmethod
    def _describe(event: Dict[str, Any], names: Dict[str, str]) -> Optional[str]:
        kind, payload = event["type"], event["payload"]
        who = names.get(event["dispatch_id"], "")
        if kind == "task.updated":
            if payload.get("created"):
                return "任务创建"
            if payload.get("state"):
                note = ("（%s）" % payload["note"]) if payload.get("note") else ""
                return "任务 → %s%s" % (machine.TASK_LABEL.get(payload["state"], payload["state"]), note)
            if "blocked" in payload:
                label = machine.BLOCKED_LABEL.get(payload["blocked"], "")
                return ("标记：%s。%s" % (label, payload.get("note") or "")) if label else "解除阻塞"
            return None
        if kind == "dispatch.updated":
            return "%s → %s" % (who or "派活", machine.DISPATCH_LABEL.get(payload.get("state"), payload.get("state")))
        if kind == "run.started":
            return "%s 开始运行（%s）" % (who or "总调度", VENDOR_LABELS.get(payload.get("vendor"), payload.get("vendor")))
        if kind == "run.finished":
            if payload.get("ok"):
                return "%s 运行结束" % (who or "总调度")
            return "%s 运行结束：%s" % (who or "总调度", FAILURE_LABEL.get(payload.get("failure"), payload.get("failure")))
        if kind == "run.progress":
            if payload.get("kind") == "tool":
                return "%s：%s %s" % (who or "总调度", payload.get("name") or "", (payload.get("detail") or "")[:120])
            return None
        if kind == "decision.opened":
            return "等你拍板：%s" % DECISION_LABEL.get(payload.get("kind"), payload.get("kind") or "")
        if kind == "decision.resolved":
            what = DECISION_LABEL.get(payload.get("kind"), payload.get("kind") or "")
            answer = ANSWER_LABEL.get(payload.get("answer"), "")
            return "你处理了：%s%s" % (what, ("（%s）" % answer) if answer else "")
        if kind == "message.created":
            return None
        if kind == "usage.recorded":
            return None
        return None

    # ------------------------------------------------------------ 职位与设置
    def roles_view(self) -> Dict[str, Any]:
        stats: Dict[str, Dict[str, Any]] = {}
        rows = self.k.store.q(
            "SELECT role_id, COUNT(*) total,"
            " SUM(CASE WHEN state IN ('accepted','done') THEN 1 ELSE 0 END) ok,"
            " SUM(CASE WHEN state IN ('accepted','done') AND rework=0 THEN 1 ELSE 0 END) first_pass,"
            " SUM(rework) rework,"
            " AVG(CASE WHEN ended_at IS NOT NULL AND started_at IS NOT NULL THEN ended_at-started_at END) avg_s"
            " FROM dispatches GROUP BY role_id")
        for row in rows:
            stats[row["role_id"]] = {"total": row["total"], "ok": row["ok"] or 0,
                                     "first_pass": row["first_pass"] or 0, "rework": row["rework"] or 0,
                                     "avg_s": round(row["avg_s"] or 0, 1)}
        roles = self.roles_public()
        for role in roles:
            role["stats"] = stats.get(role["id"], {"total": 0, "ok": 0, "first_pass": 0, "rework": 0, "avg_s": 0})
        return {"roles": roles, "seat_vendors": self.seat_vendors(roles), "modes": MODE_LABEL,
                "vendor_labels": VENDOR_LABELS}

    def seat_vendors(self, roles: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """编辑职位时席位的可选项：每家能选的模型，以及每个模型认的思考档位。
        职位里已经写着、但不在清单里的模型也列上，免得打开编辑就被换掉。"""
        out = []
        for vendor in roles_mod.SEAT_VENDORS:
            adapter = self.k.adapters.get(vendor)
            fallback = list(adapter.efforts) if adapter else []
            models = [dict(m) for m in self.k.model_choices(vendor)]
            known = set(m["id"] for m in models)
            for role in roles:
                for seat in role["seats"]:
                    if seat["vendor"] == vendor and seat["model"] not in known:
                        known.add(seat["model"])
                        models.append({"id": seat["model"], "efforts": fallback})
            out.append({"vendor": vendor, "label": VENDOR_LABELS[vendor], "efforts": fallback, "models": models})
        return out

    def connection(self, vendor: str) -> Dict[str, Any]:
        """设置页“连接”一栏：开关、本机检查的结果、找到的安装、可改的设置。"""
        k = self.k
        item = self.vendor(vendor)
        vcfg = k.cfg["vendors"][vendor]
        item["probe"] = k.vendor_probe(vendor)
        item["cli"] = vendor in ("claude", "codex")
        item["installs"] = k.vendor_installs(vendor) if item["cli"] else []
        item["config"] = {key: vcfg[key] for key in ("bin",) if key in vcfg}
        return item

    def connections(self) -> List[Dict[str, Any]]:
        return [self.connection(vendor) for vendor in CONNECTION_VENDORS]

    def settings_view(self) -> Dict[str, Any]:
        k = self.k
        return {
            "vendors": self.vendors(),
            "connections": self.connections(),
            "vendor_cfg": {v: {key: cfg.get(key) for key in ("enabled", "bin") if key in cfg}
                           for v, cfg in k.cfg["vendors"].items() if v != "mock"},
            "gemini_key": bool(load_secrets(k.home).get("gemini_api_key")),
            "projects": [self._project(row, detail=True)
                         for row in k.store.q("SELECT * FROM projects ORDER BY created_at")],
            "guards": {key: k.guards[key] for key in GUARD_LIMITS},
            "guard_limits": GUARD_LIMITS,
            "guard_defaults": {key: DEFAULT_GUARDS[key] for key in GUARD_LIMITS},
            "home": str(k.home),
            "demo": bool(k.cfg.get("demo")),
            "usage": self.usage_today(),
        }
