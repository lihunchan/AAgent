"""环境检查：bin/aag doctor。

只做本机检查：找可执行文件、读版本、对照帮助文本核对参数、看本机的登录状态和文件权限。
不发起任何模型调用，不消耗额度，不查询任何一家的额度接口。
"""
import json
import os
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import __version__
from .adapters.base import clean_env
from .config import home as default_home, load_config, load_secrets

OK, WARN, BAD = "ok", "warn", "bad"
MARK = {OK: "✓", WARN: "!", BAD: "✗"}


def _run(argv: List[str], timeout: int = 20) -> Optional[subprocess.CompletedProcess]:
    try:
        return subprocess.run(argv, env=clean_env(), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, timeout=timeout, cwd="/")
    except (OSError, subprocess.TimeoutExpired):
        return None


def _mode(path: Path) -> Optional[int]:
    try:
        return stat.S_IMODE(os.stat(str(path)).st_mode)
    except OSError:
        return None


def check_runtime() -> List[Dict[str, str]]:
    out = []
    version = "%d.%d.%d" % sys.version_info[:3]
    out.append({"name": "Python", "state": OK if sys.version_info >= (3, 9) else BAD,
                "detail": "%s（%s）" % (version, sys.executable)})
    try:
        conn = sqlite3.connect(":memory:")
        conn.execute("SELECT json_extract('{\"a\":1}', '$.a')").fetchone()
        conn.close()
        out.append({"name": "SQLite", "state": OK, "detail": "%s，带 JSON 支持" % sqlite3.sqlite_version})
    except sqlite3.Error as exc:
        out.append({"name": "SQLite", "state": BAD, "detail": "不带 JSON 支持，账本用不了：%s" % exc})
    git = _run(["/usr/bin/git", "--version"])
    if git is not None and git.returncode == 0:
        out.append({"name": "git", "state": OK, "detail": git.stdout.decode("utf-8", "replace").strip()})
    else:
        out.append({"name": "git", "state": WARN, "detail": "没有找到 git。仍可用于不带 git 的文件夹，但无法隔离和回滚"})
    if os.access("/usr/bin/sandbox-exec", os.X_OK):
        out.append({"name": "检查命令的沙箱", "state": OK, "detail": "/usr/bin/sandbox-exec 可用"})
    else:
        out.append({"name": "检查命令的沙箱", "state": WARN,
                    "detail": "找不到 sandbox-exec，启用隔离的项目检查会停止"})
    return out


def check_home(base: Path) -> List[Dict[str, str]]:
    out = []
    mode = _mode(base)
    if mode is None:
        # 检查命令只看不动：目录不存在就照实说，不替人创建
        out.append({"name": "数据目录", "state": OK, "detail": "%s 还没有创建，第一次启动时会建好" % base})
    else:
        out.append({"name": "数据目录", "state": OK if mode == 0o700 else WARN,
                    "detail": "%s（权限 %s）" % (base, oct(mode)[2:]) + ("" if mode == 0o700 else "，应当是 700")})
    secrets = base / "secrets.json"
    if secrets.exists():
        smode = _mode(secrets)
        out.append({"name": "密钥文件", "state": OK if smode == 0o600 else BAD,
                    "detail": "权限 %s" % oct(smode or 0)[2:] + ("" if smode == 0o600 else "，必须是 600")})
    info = None
    try:
        info = json.loads((base / "server.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        info = None
    if info:
        alive = True
        try:
            os.kill(int(info.get("pid") or 0), 0)
        except (OSError, ValueError):
            alive = False
        out.append({"name": "本地服务", "state": OK,
                    "detail": ("正在运行，端口 %s" % info.get("port")) if alive else "上次没有正常退出（不影响下次启动）"})
    else:
        out.append({"name": "本地服务", "state": OK, "detail": "没有在运行。用 bin/aag serve 启动"})
    leaked = sorted(k for k in os.environ if k.startswith(("ANTHROPIC_", "CLAUDE_CODE_", "OPENAI_API", "GEMINI_API")))
    if leaked:
        out.append({"name": "当前环境变量", "state": OK,
                    "detail": "有 %d 个厂商相关的变量（如 %s）。子进程环境按白名单重建，不会继承它们"
                              % (len(leaked), leaked[0])})
    return out


def _where(info: Dict[str, Any], adapter: Any) -> str:
    source = adapter.where(info["path"]).get("source") or ""
    return "%s（%s）" % (info["version"], source) if source else info["version"]


def check_claude(adapter: Any, enabled: bool) -> Dict[str, str]:
    name = "Claude Code"
    if adapter is None:
        return {"name": name, "state": BAD, "detail": "适配器没有加载"}
    info = adapter.probe()
    if info["error"]:
        return {"name": name, "state": BAD if enabled else WARN,
                "detail": info["error"] + "。也可以在设置页的“连接”里指定程序位置"}
    if info["missing_flags"]:
        return {"name": name, "state": BAD,
                "detail": "%s 缺少适配器依赖的参数：%s。这个版本不能安全地无头运行，请升级或降级 claude"
                          % (info["version"], "、".join(info["missing_flags"]))}
    detail = "%s，参数齐全" % _where(info, adapter)
    state = OK
    login = adapter.login_info(info["path"])
    problem = adapter.login_problem(login)
    if not login["known"]:
        state, detail = WARN, detail + "；读不到登录状态（可在终端运行 claude auth status 自查）"
    elif problem:
        state, detail = (BAD if enabled else WARN), detail + "；" + problem
    else:
        detail += "；已用 %s 登录" % adapter.account(login)
    if not enabled:
        detail += "；已在设置里断开连接"
    return {"name": name, "state": state, "detail": detail}


def check_codex(adapter: Any, enabled: bool) -> Dict[str, str]:
    name = "Codex"
    if adapter is None:
        return {"name": name, "state": BAD, "detail": "适配器没有加载"}
    info = adapter.probe()
    if info["error"]:
        return {"name": name, "state": BAD if enabled else WARN,
                "detail": info["error"] + "。也可以在设置页的“连接”里指定程序位置"}
    if info["missing_flags"]:
        return {"name": name, "state": BAD,
                "detail": "%s 缺少适配器依赖的参数：%s。这个版本不能安全地无头运行"
                          % (info["version"], "、".join(info["missing_flags"]))}
    detail = "%s，参数齐全" % _where(info, adapter)
    state = OK
    problem = adapter.login_problem(info["path"])
    if problem:
        state, detail = (BAD if enabled else WARN), detail + "；" + problem
    else:
        detail += "；已用 ChatGPT 订阅登录"
    if not enabled:
        detail += "；已在设置里断开连接"
    return {"name": name, "state": state, "detail": detail}


def check_gemini(cfg: Dict[str, Any], base: Path, enabled: bool) -> Dict[str, str]:
    vcfg = (cfg.get("vendors") or {}).get("gemini") or {}
    has_key = bool(load_secrets(base).get("gemini_api_key"))
    budget = vcfg.get("daily_budget_usd")
    if not has_key:
        return {"name": "Gemini API", "state": WARN,
                "detail": "还没有填 API key：军师会显示“未配置”，其余职位照常可用。启动后到设置页自己填"}
    detail = "API key 已配置；每日预算 $%s；请求不留存" % budget
    if not enabled:
        detail += "；已在设置里断开连接"
    return {"name": "Gemini API", "state": OK, "detail": detail}


def collect(home: Optional[str] = None) -> Dict[str, Any]:
    base = Path(home).expanduser() if home else default_home()
    cfg = load_config(base)
    from .adapters import make_adapters
    adapters = make_adapters(cfg, base)
    vendors = cfg.get("vendors") or {}

    def enabled(name: str) -> bool:
        return bool((vendors.get(name) or {}).get("enabled", True))

    checks = check_runtime() + check_home(base)
    checks.append(check_claude(adapters.get("claude"), enabled("claude")))
    checks.append(check_codex(adapters.get("codex"), enabled("codex")))
    checks.append(check_gemini(cfg, base, enabled("gemini")))
    worst = BAD if any(c["state"] == BAD for c in checks) else (WARN if any(c["state"] == WARN for c in checks) else OK)
    return {"version": __version__, "home": str(base), "state": worst, "checks": checks}


def run_doctor(home: Optional[str] = None, as_json: bool = False) -> int:
    report = collect(home)
    if as_json:
        sys.stdout.write(json.dumps(report, ensure_ascii=False, indent=1) + "\n")
    else:
        sys.stdout.write("A-Agent %s 环境检查（只查本机，不联网、不消耗额度）\n\n" % report["version"])
        for check in report["checks"]:
            sys.stdout.write("  %s %s：%s\n" % (MARK[check["state"]], check["name"], check["detail"]))
        tail = {OK: "都正常。", WARN: "能用，带 ! 的几项看一眼。", BAD: "带 ✗ 的几项要先处理。"}[report["state"]]
        sys.stdout.write("\n%s\n" % tail)
    return 1 if report["state"] == BAD else 0
