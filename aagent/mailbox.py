"""文件信箱：总调度的 `aag` 命令和内核之间的传输。

`aag` 往草稿目录的 outbox/ 写一个请求文件，等 inbox/ 里出现同名的应答文件。
不用回环网络的原因：各家的命令沙箱默认都断网，文件在任何沙箱下都通。

只扫描"当前有活着的总调度回合"的任务，并核对请求里的回合令牌。
职位的进程拿不到令牌，草稿目录也不在它的可写范围内，所以派活深度天然是 1。
"""
import hmac
import json
import os
import re
import time
import traceback
from pathlib import Path
from typing import Any, Dict, Optional

from . import host
from .machine import Refused

SCAN_INTERVAL_S = 0.15
REQUEST_ID = re.compile(r"^[a-f0-9]{8,40}$")
MAX_REQUEST_BYTES = 2 * 1024 * 1024


class Mailbox:
    def __init__(self, kernel: Any):
        self.k = kernel
        self._deferred: Dict[str, Dict[str, Any]] = {}

    def run(self, stop: Any) -> None:
        while not stop.is_set():
            try:
                self.scan()
            except Exception:
                self.k.log("信箱扫描出错：\n" + traceback.format_exc())
            stop.wait(SCAN_INTERVAL_S)

    def scan(self) -> None:
        live = self.k.store.q("SELECT id, task_id FROM runs WHERE kind='host' AND state='running'")
        seen = set()
        for run in live:
            outbox = self.k.scratch_dir(run["task_id"]) / "outbox"
            try:
                names = sorted(os.listdir(str(outbox)))
            except OSError:
                continue
            for name in names:
                if not name.endswith(".json"):
                    continue
                path = outbox / name
                seen.add(str(path))
                self._serve(run["task_id"], run["id"], path)
        for key in [key for key in self._deferred if key not in seen]:
            self._deferred.pop(key, None)       # 回合已经结束，没人在等了

    def _serve(self, task_id: str, run_id: str, path: Path) -> None:
        key = str(path)
        rid = path.name[:-5]
        if not REQUEST_ID.match(rid):
            self._discard(path)
            return
        deferred = self._deferred.get(key)
        if deferred is not None:
            response = host.poll_deferred(self.k, task_id, deferred)
            if response is None:
                return
            self._reply(task_id, rid, path, response)
            return
        try:
            if path.stat().st_size > MAX_REQUEST_BYTES:
                self._reply(task_id, rid, path, _err(2, "请求太大了"))
                return
            request = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            if time.time() - _mtime(path) > 2:
                self._reply(task_id, rid, path, _err(2, "请求文件不是合法的 JSON"))
            return
        token = str(request.get("token") or "")
        if not hmac.compare_digest(token, self.k.task_token(task_id, run_id)):
            self._reply(task_id, rid, path, _err(3, "令牌无效：这条命令不属于当前的总调度回合。"))
            return
        try:
            response = host.handle(self.k, task_id, run_id, str(request.get("cmd") or ""),
                                   request.get("args") or {})
        except Refused as exc:
            response = {"ok": False, "code": exc.code, "message": exc.message, "data": exc.data}
        except Exception as exc:
            self.k.log("处理 aag %s 出错：\n%s" % (request.get("cmd"), traceback.format_exc()))
            response = _err(70, "内核处理这条命令时出错：%s" % exc)
        if "defer" in response:
            self._deferred[key] = response["defer"]
            return
        self._reply(task_id, rid, path, response)

    def _reply(self, task_id: str, rid: str, request_path: Path, response: Dict[str, Any]) -> None:
        inbox = self.k.scratch_dir(task_id) / "inbox"
        tmp = inbox / (rid + ".json.tmp")
        tmp.write_text(json.dumps(response, ensure_ascii=False), encoding="utf-8")
        os.replace(str(tmp), str(inbox / (rid + ".json")))
        self._deferred.pop(str(request_path), None)
        self._discard(request_path)

    @staticmethod
    def _discard(path: Path) -> None:
        try:
            path.unlink()
        except OSError:
            pass


def _err(code: int, message: str) -> Dict[str, Any]:
    return {"ok": False, "code": code, "message": message, "data": {}}


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return time.time()
