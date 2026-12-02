"""可选的成品冒烟测试：AAG_MACOS_APP 指向本机构建的 .app。全程使用临时演示数据。"""
import http.client
import json
import os
import sqlite3
import subprocess
import sys
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from tests.helpers import wait_until


@unittest.skipUnless(sys.platform == "darwin" and os.environ.get("AAG_MACOS_APP"),
                     "指定 AAG_MACOS_APP 后才打开原生测试窗口")
class MacBundleTest(unittest.TestCase):
    def exercise_demo(self, home: Path, port: int) -> None:
        with closing(sqlite3.connect((home / "aagent.db").as_uri() + "?mode=ro", uri=True)) as db:
            wait_until(lambda: db.execute("SELECT 1 FROM sessions").fetchone(), what="原生窗口打开并配对")
            with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=10)) as conn:
                code = json.loads((home / "server.json").read_text())["pair"]
                conn.request("GET", "/pair?code=" + code)
                response = conn.getresponse()
                self.assertEqual(response.status, 302)
                cookie = response.getheader("Set-Cookie").split(";")[0]
                response.read()
                conn.request("GET", "/api/state", headers={"Cookie": cookie})
                state = json.load(conn.getresponse())
                self.assertTrue(state["demo"])
                data = {"project_id": state["projects"][0]["id"], "text": "@军师 想三个名字"}
                conn.request("POST", "/api/tasks", json.dumps(data),
                             {"Content-Type": "application/json", "Cookie": cookie, "X-AAG": "1"})
                task = json.load(conn.getresponse())["task"]
            wait_until(lambda: db.execute("SELECT 1 FROM dispatches WHERE task_id=? AND state='done'",
                                          (task,)).fetchone(), what="包内执行端交回结果")
            self.assertEqual(db.execute("SELECT DISTINCT vendor FROM runs").fetchall(), [("mock",)])

    def test_moved_bundle_opens_runs_demo_and_quits(self) -> None:
        from ctypes import c_int
        from aagent.mac_window import Bool, UInteger, _Cocoa

        with TemporaryDirectory(prefix="A-Agent 移动测试 ") as tmp:
            app = Path(tmp) / "A-Agent.app"
            home = Path(tmp) / "演示数据"
            subprocess.run(["/usr/bin/ditto", os.environ["AAG_MACOS_APP"], str(app)], check=True)
            info_file = home / "server.json"
            cocoa = _Cocoa()

            def running_copy():
                apps = cocoa.send(cocoa.cls("NSRunningApplication"), "runningApplicationsWithBundleIdentifier:",
                                  cocoa.string("local.aagent.desktop"))
                for index in range(cocoa.send(apps, "count", result=UInteger)):
                    native = cocoa.send(apps, "objectAtIndex:", UInteger(index))
                    path = cocoa.text(cocoa.send(cocoa.send(native, "bundleURL"), "path"))
                    if path and Path(path).resolve() == app.resolve():
                        return native
                return None

            # -n 确保测试使用自己的窗口；-W 让测试能观察真正的应用退出。
            with subprocess.Popen(["/usr/bin/open", "-n", "-W", str(app), "--args",
                                   "--demo", "--home", str(home)], cwd=tmp) as opened:
                try:
                    native = wait_until(running_copy, what="系统识别移动后的测试应用")
                    try:
                        wait_until(info_file.exists, what="应用启动本地服务")
                        info = json.loads(info_file.read_text())
                        self.assertEqual(cocoa.send(native, "processIdentifier", result=c_int), info["pid"])
                        self.exercise_demo(home, info["port"])
                    finally:
                        cocoa.send(native, "terminate", result=Bool)
                    self.assertEqual(opened.wait(timeout=15), 0)
                    self.assertFalse(info_file.exists(), "退出时应释放本地服务")
                finally:
                    if opened.poll() is None:
                        native = running_copy()
                        if native:
                            cocoa.send(native, "forceTerminate", result=Bool)
                        opened.terminate()
            subprocess.run(["/usr/bin/codesign", "--verify", "--deep", "--strict", str(app)], check=True)
