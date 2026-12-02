"""`aag` 命令行。

两类命令：
- 总调度在回合里用的（status、triage、spec、plan、dispatch、show、accept、return、drop、
  submit、ask-human、help、ping）：通过文件信箱和内核说话，不联网、不碰数据库。
- 人用的（serve、doctor）：启动本地服务、检查环境。

总调度用的命令约定：标准输出一行 JSON；退出码 0 成功，2 输入不对，3 被拒绝，69 内核无应答。
"""
import argparse
import json
import os
import secrets
import sys
import time
from typing import Any, Dict, List, Optional

DEFAULT_TIMEOUT = 45
POLL_S = 0.05


def _emit(response: Dict[str, Any]) -> int:
    sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return int(response.get("code") or 0)


def _fail(code: int, message: str) -> int:
    return _emit({"ok": False, "code": code, "message": message, "data": {}})


def request(cmd: str, args: Dict[str, Any], timeout: float = DEFAULT_TIMEOUT) -> int:
    base = os.environ.get("AAG_DIR")
    token = os.environ.get("AAG_TOKEN")
    if not base or not token:
        return _fail(69, "这条命令只能在总调度的回合里用（环境里没有 AAG_DIR 和 AAG_TOKEN）。")
    outbox = os.path.join(base, "outbox")
    inbox = os.path.join(base, "inbox")
    if not os.path.isdir(outbox) or not os.path.isdir(inbox):
        return _fail(69, "找不到草稿目录里的信箱：%s" % base)
    rid = secrets.token_hex(8)
    tmp = os.path.join(outbox, rid + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"id": rid, "token": token, "cmd": cmd, "args": args}, fh, ensure_ascii=False)
    os.replace(tmp, os.path.join(outbox, rid + ".json"))
    reply = os.path.join(inbox, rid + ".json")
    deadline = time.time() + timeout
    while time.time() < deadline:
        if os.path.exists(reply):
            try:
                with open(reply, "r", encoding="utf-8") as fh:
                    response = json.load(fh)
            except (OSError, ValueError):
                time.sleep(POLL_S)
                continue
            try:
                os.remove(reply)
            except OSError:
                pass
            return _emit(response)
        time.sleep(POLL_S)
    try:
        os.remove(os.path.join(outbox, rid + ".json"))
    except OSError:
        pass
    return _fail(69, "内核 %d 秒内没有应答。不要重复执行同一条命令，先用 aag status 看看状态。" % int(timeout))


def _load_json(path: Optional[str], kind: str = "") -> Any:
    """读一份 JSON。path 为 - 时从标准输入读。格式不对时把该有的样子一并告诉对方。"""
    from .schemas import shape_hint
    hint = shape_hint(kind)
    if not path:
        raise ValueError("要用 --file 给出 JSON 文件的路径（先用 Write 工具把它写进草稿目录）。" + hint)
    try:
        if path == "-":
            return json.loads(sys.stdin.read())
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except OSError as exc:
        raise ValueError("读不到文件 %s：%s" % (path, exc))
    except ValueError as exc:
        raise ValueError("%s 不是合法的 JSON（%s）。%s" % ("标准输入" if path == "-" else path, exc, hint))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="aag", description="A-Agent 命令行")
    sub = parser.add_subparsers(dest="cmd")

    sub.add_parser("ping")
    sub.add_parser("help")
    sub.add_parser("status")

    p = sub.add_parser("triage")
    p.add_argument("size", choices=["small", "big"])
    p.add_argument("--reason", default="")

    p = sub.add_parser("spec")
    p.add_argument("action", choices=["set", "show"])
    p.add_argument("--file")
    # 需求卡结构简单，可以不写文件，直接用参数给
    p.add_argument("--goal", default="")
    p.add_argument("--accept", action="append", default=[])
    p.add_argument("--not", action="append", default=[], dest="not_doing")
    p.add_argument("--limit", action="append", default=[], dest="constraints")

    p = sub.add_parser("plan")
    p.add_argument("action", choices=["propose"])
    p.add_argument("--file")

    p = sub.add_parser("dispatch")
    p.add_argument("role")
    p.add_argument("--mode", required=True)
    p.add_argument("--file")
    p.add_argument("--group", default="")
    p.add_argument("--wait", type=float, default=0)

    for name in ("show", "accept", "drop"):
        p = sub.add_parser(name)
        p.add_argument("id")

    p = sub.add_parser("return")
    p.add_argument("id")
    p.add_argument("--file")
    p.add_argument("--reason", action="append", default=[])

    sub.add_parser("submit")

    p = sub.add_parser("ask-human")
    p.add_argument("--what", default="")

    p = sub.add_parser("serve", help="启动本地服务")
    p.add_argument("--port", type=int, default=0)
    p.add_argument("--demo", action="store_true", help="演示模式：所有席位都用模拟执行端")
    p.add_argument("--no-browser", action="store_true")
    p.add_argument("--home", default="")

    p = sub.add_parser("open", help="打开正在运行的 A-Agent（生成新的配对链接）")
    p.add_argument("--home", default="")
    p.add_argument("--demo", action="store_true")
    p.add_argument("--print", action="store_true", dest="show_only", help="只打印链接，不打开浏览器")

    p = sub.add_parser("doctor", help="检查本机环境，不联网")
    p.add_argument("--home", default="")
    p.add_argument("--json", action="store_true")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    cmd = args.cmd
    if not cmd:
        parser.print_help()
        return 2
    try:
        if cmd == "serve":
            from .server import serve
            return serve(port=args.port, demo=args.demo, open_browser=not args.no_browser,
                         home=args.home or None)
        if cmd == "open":
            from .server import open_running
            return open_running(args.home or None, args.demo, args.show_only)
        if cmd == "doctor":
            from .doctor import run_doctor
            return run_doctor(home=args.home or None, as_json=args.json)
        if cmd in ("ping", "help", "status", "submit"):
            return request(cmd, {})
        if cmd == "triage":
            return request("triage", {"size": args.size, "reason": args.reason})
        if cmd == "spec":
            if args.action == "show":
                return request("spec.show", {})
            if args.goal and not args.file:
                spec = {"goal": args.goal, "acceptance": list(args.accept), "not_doing": list(args.not_doing),
                        "constraints": list(args.constraints)}
            else:
                spec = _load_json(args.file, "spec")
            return request("spec.set", {"spec": spec})
        if cmd == "plan":
            return request("plan.propose", {"plan": _load_json(args.file, "plan")})
        if cmd == "dispatch":
            order = _load_json(args.file, "order_" + args.mode)
            wait = max(0.0, float(args.wait or 0))
            return request("dispatch", {"role": args.role, "mode": args.mode, "order": order,
                                        "group": args.group, "wait": wait},
                           timeout=max(DEFAULT_TIMEOUT, wait + 20))
        if cmd in ("show", "accept", "drop"):
            return request(cmd, {"id": args.id}, timeout=120 if cmd == "accept" else DEFAULT_TIMEOUT)
        if cmd == "return":
            reasons = list(args.reason or [])
            if args.file:
                data = _load_json(args.file, "return")
                reasons += list(data.get("reasons") or []) if isinstance(data, dict) else list(data)
            return request("return", {"id": args.id, "reasons": reasons})
        if cmd == "ask-human":
            return request("ask-human", {"what": args.what})
    except ValueError as exc:
        return _fail(2, str(exc))
    return _fail(2, "没有这条命令：%s" % cmd)


if __name__ == "__main__":
    sys.exit(main())
