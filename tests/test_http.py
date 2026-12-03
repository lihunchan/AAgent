"""本地服务：配对、会话、来源校验、静态文件、事件流、人用接口。"""
import http.client
import json
import os
import stat
import time
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from unittest.mock import patch
from typing import Any, Dict, List, Optional, Tuple

from tests.helpers import KernelCase, ROOT, wait_until

from aagent.server import COOKIE, WEB_ROOT, Server, ServiceError, desktop_service, open_running


class HttpCase(KernelCase):
    def setUp(self) -> None:
        super().setUp()
        self.server = Server(self.k, port=0)
        self.server.start_background()
        self.port = self.server.port
        self.cookie = ""
        self._conns: List[http.client.HTTPConnection] = []

    def tearDown(self) -> None:
        for conn in self._conns:
            conn.close()
        try:
            self.server.shutdown()
        finally:
            super().tearDown()

    def request(self, method: str, path: str, body: Any = None, headers: Optional[Dict[str, str]] = None,
                cookie: bool = True) -> Tuple[http.client.HTTPResponse, bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        hdrs: Dict[str, str] = {}
        if cookie and self.cookie:
            hdrs["Cookie"] = "%s=%s" % (COOKIE, self.cookie)
        data = None
        if body is not None:
            data = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
            hdrs["Content-Type"] = "application/json"
        hdrs.update(headers or {})
        conn.request(method, path, body=data, headers=hdrs)
        resp = conn.getresponse()
        raw = resp.read()
        conn.close()
        return resp, raw

    def pair(self) -> None:
        resp, _ = self.request("GET", "/pair?code=" + self.server.pair_code, cookie=False)
        self.assertEqual(resp.status, 302)
        self.cookie = (resp.getheader("Set-Cookie") or "").split(";")[0].split("=", 1)[1]

    def get(self, path: str) -> Any:
        resp, raw = self.request("GET", path)
        self.assertEqual(resp.status, 200, raw[:300])
        return json.loads(raw.decode("utf-8"))

    def send(self, method: str, path: str, body: Any = None, expect: int = 200) -> Any:
        resp, raw = self.request(method, path, body if body is not None else {}, {"X-AAG": "1"})
        self.assertEqual(resp.status, expect, raw[:300])
        return json.loads(raw.decode("utf-8"))


class PairingTest(HttpCase):
    def test_api_needs_pairing(self) -> None:
        resp, raw = self.request("GET", "/api/state")
        self.assertEqual(resp.status, 401)
        self.assertIn("配对", json.loads(raw.decode("utf-8"))["error"])

    def test_wrong_code_is_refused(self) -> None:
        resp, _ = self.request("GET", "/pair?code=nope")
        self.assertEqual(resp.status, 403)
        self.assertIsNone(resp.getheader("Set-Cookie"))

    def test_pair_sets_strict_httponly_cookie_and_code_is_single_use(self) -> None:
        code = self.server.pair_code
        resp, _ = self.request("GET", "/pair?code=" + code)
        self.assertEqual(resp.status, 302)
        cookie = resp.getheader("Set-Cookie") or ""
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        again, _ = self.request("GET", "/pair?code=" + code)
        self.assertEqual(again.status, 403)
        self.cookie = cookie.split(";")[0].split("=", 1)[1]
        self.assertIn("tasks", self.get("/api/state"))

    def test_session_is_stored_hashed_and_survives_a_new_server(self) -> None:
        self.pair()
        rows = self.k.store.q("SELECT hash FROM sessions")
        self.assertEqual(len(rows), 1)
        self.assertNotEqual(rows[0]["hash"], self.cookie)
        self.server.shutdown()
        self.server = Server(self.k, port=0)
        self.server.start_background()
        self.port = self.server.port
        self.assertIn("tasks", self.get("/api/state"))

    def test_forged_cookie_is_refused(self) -> None:
        self.pair()
        self.cookie = self.cookie[:-4] + "AAAA"
        resp, _ = self.request("GET", "/api/state")
        self.assertEqual(resp.status, 401)

    def test_server_info_file_is_private(self) -> None:
        info = self.home / "server.json"
        self.assertEqual(stat.S_IMODE(os.stat(str(info)).st_mode), 0o600)
        self.assertEqual(json.loads(info.read_text(encoding="utf-8"))["port"], self.port)


class OriginTest(HttpCase):
    def setUp(self) -> None:
        super().setUp()
        self.pair()

    def test_unknown_host_is_refused_even_for_static(self) -> None:
        for path in ("/", "/api/state", "/pair?code=" + self.server.pair_code):
            resp, _ = self.request("GET", path, headers={"Host": "evil.example:%d" % self.port})
            self.assertEqual(resp.status, 403, path)

    def test_mutation_needs_custom_header(self) -> None:
        resp, _ = self.request("POST", "/api/tasks", {"project_id": self.project["id"], "text": "改个标题"})
        self.assertEqual(resp.status, 403)
        self.assertEqual(self.k.store.val("SELECT COUNT(*) FROM tasks", (), 0), 0)

    def test_mutation_from_another_origin_is_refused(self) -> None:
        body = {"project_id": self.project["id"], "text": "改个标题"}
        for extra in ({"Origin": "http://evil.example"},
                      {"Origin": "http://localhost:3000"},
                      {"Sec-Fetch-Site": "cross-site"},
                      {"Sec-Fetch-Site": "same-site"}):
            headers = {"X-AAG": "1"}
            headers.update(extra)
            resp, _ = self.request("POST", "/api/tasks", body, headers)
            self.assertEqual(resp.status, 403, extra)
        self.assertEqual(self.k.store.val("SELECT COUNT(*) FROM tasks", (), 0), 0)

    def test_same_origin_mutation_goes_through(self) -> None:
        headers = {"X-AAG": "1", "Origin": "http://127.0.0.1:%d" % self.port, "Sec-Fetch-Site": "same-origin"}
        resp, raw = self.request("POST", "/api/tasks", {"project_id": self.project["id"], "text": "改个标题"}, headers)
        self.assertEqual(resp.status, 200, raw)
        self.assertTrue(json.loads(raw.decode("utf-8"))["task"].startswith("T-"))

    def test_no_cors_headers_anywhere(self) -> None:
        for path in ("/", "/api/state", "/js/app.js"):
            resp, _ = self.request("GET", path, headers={"Origin": "http://evil.example"})
            self.assertIsNone(resp.getheader("Access-Control-Allow-Origin"), path)

    def test_bad_requests(self) -> None:
        resp, _ = self.request("POST", "/api/tasks", b"{not json", {"X-AAG": "1"})
        self.assertEqual(resp.status, 400)
        resp, _ = self.request("POST", "/api/tasks", b"[1,2]", {"X-AAG": "1"})
        self.assertEqual(resp.status, 400)
        resp, _ = self.request("POST", "/api/nothing", {}, {"X-AAG": "1"})
        self.assertEqual(resp.status, 404)
        resp, _ = self.request("GET", "/api/tasks/T-999")
        self.assertEqual(resp.status, 404)
        resp, raw = self.request("POST", "/api/tasks", {"project_id": "P-999", "text": "x"}, {"X-AAG": "1"})
        self.assertEqual(resp.status, 400, raw)
        resp, _ = self.request("POST", "/api/tasks", b"x" * (2 * 1024 * 1024 + 10), {"X-AAG": "1"})
        self.assertEqual(resp.status, 413)


class StaticTest(HttpCase):
    def test_index_and_modules_are_served_with_csp(self) -> None:
        resp, raw = self.request("GET", "/")
        self.assertEqual(resp.status, 200)
        self.assertIn("text/html", resp.getheader("Content-Type"))
        csp = resp.getheader("Content-Security-Policy") or ""
        self.assertIn("script-src 'self'", csp)
        self.assertNotIn("unsafe-inline", csp)
        self.assertIn(b"/js/app.js", raw)
        for name in ("app", "api", "dom", "composer", "cards", "task", "roles", "inbox", "settings"):
            resp, raw = self.request("GET", "/js/%s.js" % name)
            self.assertEqual(resp.status, 200, name)
            self.assertIn("javascript", resp.getheader("Content-Type"))
            self.assertEqual(resp.getheader("X-Content-Type-Options"), "nosniff")

    def test_cannot_escape_the_web_folder(self) -> None:
        for path in ("/../AGENTS.md", "/js/../../AGENTS.md", "/..%2fAGENTS.md", "/%2e%2e/AGENTS.md",
                     "/js/../../aagent/config.py", "//etc/passwd", "/js"):
            resp, raw = self.request("GET", path)
            self.assertEqual(resp.status, 404, path)
            self.assertNotIn(b"A-Agent \xe4\xbb\x93\xe5\xba\x93", raw)

    def test_frontend_never_builds_html_from_strings(self) -> None:
        """模型输出只能当文本渲染：前端源码里不允许出现拼 HTML 的写法。"""
        banned = ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function")
        for path in sorted((WEB_ROOT / "js").glob("*.js")):
            code = "\n".join(line for line in path.read_text(encoding="utf-8").splitlines()
                             if not line.strip().startswith("//"))
            for word in banned:
                self.assertNotIn(word, code, "%s 里出现了 %s" % (path.name, word))


class EventStreamTest(HttpCase):
    def setUp(self) -> None:
        super().setUp()
        self.pair()

    def stream(self, after: Optional[int] = None, last_id: Optional[int] = None) -> http.client.HTTPResponse:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        self._conns.append(conn)
        headers = {"Cookie": "%s=%s" % (COOKIE, self.cookie)}
        if last_id is not None:
            headers["Last-Event-ID"] = str(last_id)
        conn.request("GET", "/api/events" + ("?after=%d" % after if after is not None else ""), headers=headers)
        resp = conn.getresponse()
        self.addCleanup(resp.close)
        self.assertEqual(resp.status, 200)
        self.assertIn("text/event-stream", resp.getheader("Content-Type"))
        return resp

    @staticmethod
    def read(resp: http.client.HTTPResponse, want: int) -> List[Dict[str, Any]]:
        events: List[Dict[str, Any]] = []
        deadline = time.time() + 15
        while len(events) < want and time.time() < deadline:
            line = resp.fp.readline().decode("utf-8")
            if line.startswith("data: "):
                events.append(json.loads(line[6:]))
        return events

    def test_stream_needs_pairing(self) -> None:
        resp, _ = self.request("GET", "/api/events", cookie=False)
        self.assertEqual(resp.status, 401)

    def test_events_arrive_in_order_and_resume_after_last_id(self) -> None:
        resp = self.stream(after=self.k.store.last_seq())
        task = self.send("POST", "/api/tasks", {"project_id": self.project["id"], "text": "把标题改短"})["task"]
        first = self.read(resp, 3)
        self.assertEqual(len(first), 3)
        seqs = [e["seq"] for e in first]
        self.assertEqual(seqs, sorted(seqs))
        self.assertTrue(any(e["type"] == "task.updated" and e["task"] == task for e in first))

        wait_until(lambda: self.k.store.last_seq() > seqs[-1] + 2, 20, "后续事件")
        resumed = self.read(self.stream(last_id=seqs[-1]), 2)
        self.assertEqual(resumed[0]["seq"], seqs[-1] + 1)
        self.assertEqual(resumed[1]["seq"], seqs[-1] + 2)


class ApiFlowTest(HttpCase):
    def setUp(self) -> None:
        super().setUp()
        self.pair()

    def test_big_task_from_browser_to_merge(self) -> None:
        state = self.get("/api/state")
        self.assertTrue(state["demo"])
        self.assertEqual([r["id"] for r in state["roles"] if r["enabled"]],
                         ["dispatcher", "frontend", "backend", "reviewer", "ideas"])
        text = "给项目加导出功能，后端出接口，先出方案"
        task = self.send("POST", "/api/tasks", {"project_id": state["projects"][0]["id"], "text": text})["task"]

        self.wait_decision(task, "plan")
        view = self.get("/api/tasks/" + task)
        self.assertEqual(view["task"]["label"], "待拍板")
        self.assertEqual(view["messages"][0]["author_kind"], "human")
        self.assertEqual(view["plan"]["state"], "proposed")
        inbox = self.get("/api/decisions")["decisions"]
        self.assertEqual([d["kind"] for d in inbox], ["plan"])
        self.assertIn("steps", inbox[0]["plan"])
        self.assertEqual(self.get("/api/state")["inbox"], 1)

        self.send("POST", "/api/decisions/%s/resolve" % inbox[0]["id"], {"answer": "approve"})
        self.send("POST", "/api/decisions/%s/resolve" % inbox[0]["id"], {"answer": "approve"}, expect=400)
        merge = self.wait_decision(task, "merge", timeout=90)
        view = self.get("/api/tasks/" + task)
        self.assertEqual(view["task"]["state"], "ready")
        build = [d for d in view["dispatches"] if d["mode"] == "build"][0]
        self.assertEqual(build["label"], "已采纳")
        detail = self.get("/api/dispatches/" + build["id"])
        self.assertIn("server/", detail["patch"])
        self.assertEqual(detail["measured"]["out_of_scope"], [])
        self.assertNotIn("host_chat", detail["packet"]["fields"])

        self.send("POST", "/api/decisions/%s/resolve" % merge["id"], {"answer": "merge"})
        self.wait_state(task, "merged")
        timeline = self.get("/api/tasks/%s/timeline" % task)["events"]
        self.assertEqual(timeline[0]["text"], "任务创建")
        self.assertTrue(any("已合并" in e["text"] for e in timeline))
        usage = self.get("/api/usage")["usage"]
        self.assertGreater(usage["claude"]["calls"], 0)
        self.assertGreater(usage["codex"]["calls"], 0)

    def test_direct_mention_and_refusal_over_http(self) -> None:
        task = self.send("POST", "/api/tasks", {"project_id": self.project["id"], "text": "@军师 想三个方向"})["task"]
        wait_until(lambda: self.dispatches(task, state="done"), 30, "军师交回")
        view = self.get("/api/tasks/" + task)
        self.assertEqual(view["dispatches"][0]["origin"], "human")
        self.assertEqual(view["dispatches"][0]["vendor"], "gemini")
        self.assertEqual(view["dispatches"][0]["icon"], "bulb", "派活卡片带职位头像")
        self.assertEqual(view["host"]["icon"], "hub")
        out = self.send("POST", "/api/tasks/%s/messages" % task, {"text": "@军师 帮我改一下 README", "mode": "build"})
        self.assertEqual(out["route"], "refused")
        self.assertIn("不做", out["message"])
        self.assertIn("后端工程师", out["message"])        # 告诉人可以改派给谁
        self.assertEqual(len(self.dispatches(task)), 1)

    def test_project_roster_and_first_message_use_the_same_role(self) -> None:
        pid = self.project["id"]
        role_dir = self.repo / ".aagent" / "roles"
        role_dir.mkdir(parents=True)
        card = (ROOT / "roles" / "ideas.md").read_text(encoding="utf-8")
        (role_dir / "ideas.md").write_text(card.replace("name: 军师", "name: 项目顾问"), encoding="utf-8")
        second = self.tmp / "another-project"
        second.mkdir()
        self.send("POST", "/api/projects", {"path": str(second)})

        state = self.get("/api/state")
        self.assertTrue(all("roles" not in p for p in state["projects"]))
        self.send("PUT", "/api/projects/" + pid, {"repo_roles": True})
        state = self.get("/api/state")
        project = next(p for p in state["projects"] if p["id"] == pid)
        other = next(p for p in state["projects"] if p["id"] != pid)
        self.assertNotIn("roles", other)
        self.assertIn("军师", [r["name"] for r in state["roles"]])
        role = next(r for r in project["roles"] if r["id"] == "ideas")
        self.assertEqual(role["name"], "项目顾问")
        tid = self.send("POST", "/api/tasks", {"project_id": pid, "text": "@" + role["name"] + " 想三个方向",
                                               "mode": role["default_mode"]})["task"]
        view = self.get("/api/tasks/" + tid)
        self.assertEqual(view["messages"][0]["meta"]["route"], "direct")
        self.assertEqual(view["dispatches"][0]["role_name"], role["name"])
        self.send("PUT", "/api/projects/" + pid, {"repo_roles": False})
        self.assertTrue(all("roles" not in p for p in self.get("/api/state")["projects"]))

    def test_timeline_pages_can_be_empty_and_resume_after_refresh(self) -> None:
        from aagent.api import TIMELINE_PAGE_SIZE
        self.send("POST", "/api/vendors/claude/disable")
        tid = self.send("POST", "/api/tasks", {"project_id": self.project["id"], "text": "等我补充说明"})["task"]
        wait_until(lambda: self.task(tid)["blocked"] == "host_unavailable")
        path = "/api/tasks/" + tid + "/timeline"
        initial = self.get(path)
        self.assertEqual(initial["events"][0]["text"], "任务创建")
        start = initial["next_after"]
        with self.k.store.tx() as tx:
            for _ in range(TIMELINE_PAGE_SIZE):
                tx.emit("run.progress", tid, payload={"kind": "text"})
            tx.emit("decision.opened", tid, payload={"kind": "merge"})
        middle = self.get(path + "?after=%d" % start)
        self.assertTrue(middle["has_more"])
        self.assertEqual(middle["events"], [])
        self.assertGreater(middle["next_after"], start)
        tail = self.get(path + "?after=%d" % middle["next_after"])
        self.assertFalse(tail["has_more"])
        self.assertEqual([e["text"] for e in tail["events"]], ["等你拍板：合并主干"])
        last = tail["next_after"]
        self.assertEqual(self.get(path + "?after=%d" % last),
                         {"events": [], "has_more": False, "next_after": last})
        with self.k.store.tx() as tx:
            tx.emit("decision.resolved", tid, payload={"kind": "merge", "answer": "merge"})
        refreshed = self.get(path + "?after=%d" % last)
        self.assertEqual([e["type"] for e in refreshed["events"]], ["decision.resolved"])
        self.assertGreater(refreshed["next_after"], last)
        self.assertEqual(self.request("GET", path + "?after=invalid")[0].status, 400)

    def test_secret_never_comes_back(self) -> None:
        secret = "AIza-test-key-0123456789"
        out = self.send("PUT", "/api/secrets/gemini", {"value": secret})
        self.assertTrue(out["configured"])
        for path in ("/api/settings", "/api/state", "/api/roles", "/api/doctor", "/api/usage"):
            resp, raw = self.request("GET", path)
            self.assertEqual(resp.status, 200, path)
            self.assertNotIn(secret.encode("utf-8"), raw, path)
        self.assertTrue(self.get("/api/settings")["gemini_key"])
        mode = stat.S_IMODE(os.stat(str(self.home / "secrets.json")).st_mode)
        self.assertEqual(mode, 0o600)
        self.assertFalse(self.send("PUT", "/api/secrets/gemini", {"value": ""})["configured"])

    def test_vendor_switch_and_settings(self) -> None:
        vendors = self.send("POST", "/api/vendors/claude/disable")["vendors"]
        self.assertEqual([v["state"] for v in vendors if v["vendor"] == "claude"], ["disabled"])
        roles = {r["id"]: r for r in self.get("/api/roles")["roles"]}
        self.assertFalse(roles["dispatcher"]["available"])
        self.assertTrue(roles["backend"]["available"])
        self.send("POST", "/api/vendors/claude/enable")
        self.send("POST", "/api/vendors/claude/explode", expect=404)
        self.send("POST", "/api/vendors/nobody/disable", expect=400)

        settings = self.send("PUT", "/api/settings", {"seats": {"codex.review": {"model": "gpt-7"}},
                                                    "vendors": {"gemini": {"daily_budget_usd": 5, "max_parallel": 9},
                                                                "claude": {"bin": "/opt/claude"}}})
        self.assertNotIn("seats", settings, "模型和思考档位写在职位里，设置页不再有席位")
        for key in ("daily_budget_usd", "max_parallel"):
            self.assertNotIn(key, settings["vendor_cfg"]["gemini"], "每日预算和每家的同时运行上限已经去掉")
        self.assertEqual(settings["vendor_cfg"]["claude"]["bin"], "/opt/claude")
        saved = json.loads((self.home / "config.json").read_text(encoding="utf-8"))
        self.assertNotIn("seats", saved)
        self.assertEqual(saved["vendors"].get("gemini", {}), {})

    def test_guards_are_edited_in_settings_and_take_effect_without_restart(self) -> None:
        settings = self.get("/api/settings")
        self.assertEqual(set(settings["guards"]), set(settings["guard_limits"]))
        for key in ("timeout_s", "breaker_repeat", "host_max_turns"):
            self.assertNotIn(key, settings["guard_limits"], "超时、熔断次数、单回合步数不在设置页上改")
        self.assertEqual(settings["guard_limits"]["max_rework"], [0, 5])
        self.assertEqual(settings["guard_defaults"]["silence_s"], 300)

        # 旧版本留在 config.json 里的超时和熔断键，第一次保存时清掉；手写的其他护栏保留
        path = self.home / "config.json"
        old = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        old["guards"] = {"timeout_s": {"build": 60}, "breaker_repeat": 3, "max_auto_turns": 5}
        path.write_text(json.dumps(old), encoding="utf-8")

        before = self.k.store.last_seq()
        settings = self.send("PUT", "/api/settings", {"guards": {"max_rework": 4, "silence_s": 120}})
        self.assertEqual((settings["guards"]["max_rework"], settings["guards"]["silence_s"]), (4, 120))
        self.assertIs(self.k.sup.guards, self.k.guards, "看门狗和内核用同一份护栏")
        self.assertEqual(self.k.sup.guards["silence_s"], 120)
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["guards"],
                         {"max_auto_turns": 5, "max_rework": 4, "silence_s": 120})
        self.assertIn("settings.updated", [e["type"] for e in self.k.store.events_after(before, 50)])

        for bad in ({"max_rework": 6}, {"max_rework": -1}, {"max_review_rounds": 1.5}, {"max_review_rounds": True},
                    {"max_review_rounds": "3"}, {"silence_s": 30}, {"timeout_s": {"build": 60}},
                    {"host_max_turns": 30}, {"max_parallel_writers": 4}, {"max_parallel": 1},
                    {"spawn_gap_s": float("inf")}):
            self.send("PUT", "/api/settings", {"guards": bad}, expect=400)
        self.send("PUT", "/api/settings", {"guards": [1]}, expect=400)
        self.assertEqual((self.k.guards["max_rework"], self.k.guards["max_parallel"]), (4, 3), "填错的一项也不存")

        self.send("PUT", "/api/settings", {"guards": {"max_parallel": 2, "max_parallel_writers": 1}})
        self.assertEqual((self.k.guards["max_parallel"], self.k.guards["max_parallel_writers"]), (2, 1))

        # 改回默认值就从 config.json 里拿掉，以后默认值变了也跟着变
        self.send("PUT", "/api/settings", {"guards": {"max_rework": 2, "silence_s": 300, "max_auto_turns": 8,
                                                      "max_parallel": 3, "max_parallel_writers": 2}})
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["guards"], {})

        # config.json 坏了就不保存，免得拿空配置把执行端等其他设置覆盖掉
        path.write_text('{"vendors": {"claude": {"bin": "/opt/claude"}', encoding="utf-8")
        self.send("PUT", "/api/settings", {"guards": {"max_rework": 3}}, expect=400)
        self.assertEqual(path.read_text(encoding="utf-8"), '{"vendors": {"claude": {"bin": "/opt/claude"}')
        self.assertEqual(self.k.guards["max_rework"], 2)

    def test_connections_panel(self) -> None:
        conns = {c["vendor"]: c for c in self.get("/api/settings")["connections"]}
        self.assertEqual(sorted(conns), ["claude", "codex", "gemini"])
        self.assertTrue(conns["claude"]["cli"] and conns["codex"]["cli"])
        self.assertFalse(conns["gemini"]["cli"])
        self.assertTrue(conns["claude"]["probe"]["demo"], "演示模式不去找真的程序")
        self.assertEqual(conns["claude"]["installs"], [])
        self.assertEqual(conns["claude"]["config"]["bin"], "", "默认自动查找")

        self.send("POST", "/api/vendors/codex/disable")
        conns = {c["vendor"]: c for c in self.get("/api/settings")["connections"]}
        self.assertEqual(conns["codex"]["state"], "disabled")
        self.assertEqual(conns["codex"]["probe"]["state"], "ok", "断开时照样显示本机检查的结果")
        self.send("POST", "/api/vendors/codex/enable")

        self.send("POST", "/api/vendors/claude/refresh")
        self.send("POST", "/api/vendors/nobody/refresh", expect=400)
        self.send("POST", "/api/vendors/claude/login", expect=400)       # 演示模式不用登录
        self.send("POST", "/api/vendors/gemini/login", expect=400)
        self.send("PUT", "/api/settings", {"vendors": {"claude": {"bin": "bin/claude"}}}, expect=400)
        self.assertEqual(self.get("/api/settings")["vendor_cfg"]["claude"]["bin"], "", "形状不对的整个不存")
        settings = self.send("PUT", "/api/settings", {"vendors": {"codex": {"bin": "  /opt/codex "}}})
        self.assertEqual(settings["vendor_cfg"]["codex"]["bin"], "/opt/codex")

    def test_connection_switch_readback_after_failed_and_successful_requests(self) -> None:
        self.assertTrue(self.get("/api/vendors/gemini")["connection"]["enabled"])
        with patch("aagent.kernel.save_user_config", side_effect=OSError("写入失败")):
            self.send("POST", "/api/vendors/gemini/disable?scope=connection", expect=500)
        self.assertTrue(self.get("/api/vendors/gemini")["connection"]["enabled"])
        data = self.send("POST", "/api/vendors/gemini/disable?scope=connection")
        self.assertFalse(data["connection"]["enabled"])
        self.assertFalse(self.get("/api/vendors/gemini")["connection"]["enabled"])
        self.send("POST", "/api/vendors/gemini/enable?scope=connection")
        self.assertTrue(self.get("/api/vendors/gemini")["connection"]["enabled"])

    def test_role_card_can_be_saved_and_is_validated(self) -> None:
        card = {"id": "tester", "name": "测试员", "tagline": "专门挑毛病", "order": 60, "host": False,
                "enabled": True, "access": "readonly", "modes": ["review"], "default_mode": "review",
                "seats": [{"vendor": "codex", "model": "gpt-6.2-sol", "effort": "high"},
                          {"vendor": "claude", "model": "sonnet", "effort": ""}], "color": "#0f766e", "icon": "flask",
                "sections": {"职责": "只看测试覆盖", "不负责": "不改代码", "移交": "交给后端工程师", "交回": "发现列表"}}
        self.assertEqual(self.send("PUT", "/api/roles", card)["role"]["name"], "测试员")
        roles = {r["id"]: r for r in self.get("/api/roles")["roles"]}
        self.assertEqual(roles["tester"]["sections"]["职责"], "只看测试覆盖")
        self.assertEqual(roles["tester"]["seat_label"], "gpt-6.2-sol · Codex")
        self.assertEqual(roles["tester"]["seats"], card["seats"])
        text = (self.home / "roles" / "tester.md").read_text(encoding="utf-8")
        self.assertIn("seats: codex gpt-6.2-sol high, claude sonnet\n", text)
        self.assertIn("icon: flask\n", text)
        self.assertEqual(roles["tester"]["icon"], "flask")
        view = self.get("/api/roles")
        options = {v["vendor"]: {m["id"]: m["efforts"] for m in v["models"]} for v in view["seat_vendors"]}
        self.assertEqual(sorted(options), ["claude", "codex", "gemini"])
        self.assertEqual(list(options["claude"])[:2], ["opus", "sonnet"])
        self.assertIn("max", options["claude"]["opus"])
        self.assertIn("gpt-6.2-sol", options["codex"], "职位里已经在用的模型也能选（演示模式不读本机的模型清单）")
        self.assertIn("gemini-4-neon", options["gemini"])

        # 档位按模型把关：Codex 的模型清单给了哪几档就只能选哪几档
        codex_models = [{"id": "gpt-new", "efforts": ["low", "ultra"]}]
        with patch.object(self.k, "model_choices", side_effect=lambda v: codex_models if v == "codex" else []):
            ok = dict(card, id="tester4", seats=[{"vendor": "codex", "model": "gpt-new", "effort": "ultra"}])
            self.assertEqual(self.send("PUT", "/api/roles", ok)["role"]["seats"][0]["effort"], "ultra")
            out = self.send("PUT", "/api/roles", dict(ok, seats=[
                {"vendor": "codex", "model": "gpt-new", "effort": "high"}]), expect=400)
            self.assertIn("gpt-new 的思考档位只能是 low、ultra", out["error"])
            options = {v["vendor"]: v for v in self.get("/api/roles")["seat_vendors"]}
            self.assertEqual(options["codex"]["models"][0], {"id": "gpt-new", "efforts": ["low", "ultra"]})

        bad = dict(card, id="tester2", modes=["review", "build"])
        out = self.send("PUT", "/api/roles", bad, expect=400)
        self.assertIn("只读职位不能有执行方式", out["error"])
        out = self.send("PUT", "/api/roles", dict(card, id="../x"), expect=400)
        self.assertIn("id", out["error"])
        for seats, why in (([], "至少要有一个席位"),
                           ([{"vendor": "nope", "model": "x"}], "nope"),
                           ([{"vendor": "codex", "model": ""}], "写模型"),
                           ([{"vendor": "codex", "model": "gpt 7"}], "不能带空格"),
                           ([{"vendor": "codex", "model": "gpt-7,claude"}], "不能带空格或逗号"),
                           ([{"vendor": "claude", "model": "opus", "effort": "turbo"}], "思考档位"),
                           ([{"vendor": "gemini", "model": "gemini-free"}], "prices")):
            out = self.send("PUT", "/api/roles", dict(card, id="tester3", seats=seats), expect=400)
            self.assertIn(why, out["error"])
        self.assertFalse((self.home / "roles" / "tester3.md").exists())
        self.assertFalse((self.home / "roles" / "tester2.md").exists())


class ServeProcessTest(unittest.TestCase):
    """从命令行起服务：打印配对链接，能用；收到 kill 干净退出，不留下过期的运行信息。"""

    def test_serve_starts_pairs_and_exits_cleanly_on_sigterm(self) -> None:
        import shutil
        import signal
        import socket
        import subprocess
        import tempfile
        from pathlib import Path
        tmp = Path(tempfile.mkdtemp(prefix="aag-serve-")).resolve()
        self.addCleanup(shutil.rmtree, str(tmp), True)
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
        probe.close()
        root = Path(__file__).resolve().parent.parent
        proc = subprocess.Popen([str(root / "bin" / "aag"), "serve", "--demo", "--no-browser", "--port", str(port),
                                 "--home", str(tmp / "home")], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        self.addCleanup(lambda: proc.stdout and proc.stdout.close())
        info_path = tmp / "home" / "server.json"
        wait_until(info_path.exists, 20, "服务写出运行信息")
        info = json.loads(info_path.read_text(encoding="utf-8"))
        self.assertEqual(info["port"], port)
        with desktop_service(home=str(tmp / "home"), demo=True) as url:
            self.assertEqual(url, "http://127.0.0.1:%d/pair?code=%s" % (port, info["pair"]))
        self.assertIsNone(proc.poll(), "退出借用服务的窗口时，命令行服务继续运行")

        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.request("GET", "/pair?code=" + info["pair"])
        resp = conn.getresponse()
        resp.read()
        cookie = (resp.getheader("Set-Cookie") or "").split(";")[0]
        conn.request("GET", "/api/state", headers={"Cookie": cookie})
        state = json.loads(conn.getresponse().read().decode("utf-8"))
        conn.close()
        self.assertTrue(state["demo"])
        self.assertEqual([p["name"] for p in state["projects"]], ["演示项目"])

        proc.send_signal(signal.SIGTERM)
        self.assertEqual(proc.wait(timeout=20), 0, "kill 之后应该干净退出")
        self.assertFalse(info_path.exists(), "退出时清掉运行信息")
        output = proc.stdout.read().decode("utf-8") if proc.stdout else ""
        self.assertIn("/pair?code=", output)
        self.assertIn("演示模式", output)


class DesktopServiceTest(unittest.TestCase):
    def test_occupied_port_stale_file_restart_and_cli_open(self) -> None:
        import socket
        with TemporaryDirectory() as tmp, socket.socket() as other:
            base = Path(tmp)
            other.bind(("127.0.0.1", 0))
            other.listen()
            occupied = other.getsockname()[1]
            (base / "config.json").write_text(json.dumps({"port": occupied}))
            info_file = base / "server.json"
            info_file.write_text(json.dumps({"pid": os.getpid(), "port": occupied, "pair": "stale"}))
            with patch.dict(os.environ, {"AAG_HOME": tmp}):
                with desktop_service(demo=True) as url:
                    self.assertNotEqual(urlsplit(url).port, occupied)
                    with redirect_stdout(StringIO()) as output:
                        self.assertEqual(open_running(demo=True, show_only=True), 0)
                    self.assertEqual(output.getvalue().strip(), url)
                self.assertFalse(info_file.exists())
                with desktop_service(demo=True) as second_url:
                    self.assertNotEqual(url, second_url)

    def test_demo_never_attaches_to_a_live_service_using_real_adapters(self) -> None:
        with TemporaryDirectory() as tmp:
            with desktop_service(home=tmp):
                with self.assertRaisesRegex(ServiceError, "模拟执行端"):
                    with desktop_service(home=tmp, demo=True):
                        self.fail("演示窗口不应连接真实服务")

    def test_locked_home_with_stale_metadata_does_not_expose_pair_url(self) -> None:
        import fcntl
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            stale = '{"pid": 0, "port": 4517, "pair": "old"}'
            (base / "server.json").write_text(stale)
            with (base / "server.lock").open("ab") as lock, patch("aagent.server.STARTUP_WAIT_S", 0):
                fcntl.flock(lock, fcntl.LOCK_EX)
                with self.assertRaisesRegex(ServiceError, "暂时无法连接"):
                    with desktop_service(home=tmp):
                        self.fail("不能打开过期配对链接")
            self.assertEqual((base / "server.json").read_text(), stale)
            self.assertFalse((base / "aagent.db").exists())


if __name__ == "__main__":
    unittest.main()
