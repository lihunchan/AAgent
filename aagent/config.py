"""路径、默认值、配置读写。

运行数据全部在 AAG_HOME（默认 ~/.aagent）；仓库里只有代码和默认资源。
"""
import copy
import hashlib
import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
PYTHON = "/usr/bin/python3"

DEFAULT_GUARDS: Dict[str, Any] = {
    "max_review_rounds": 2,
    "max_rework": 2,
    "max_dispatches_per_task": 12,
    "max_auto_turns": 8,
    "max_parallel": 3,
    "max_parallel_writers": 2,
    "spawn_gap_s": 2.0,
    "timeout_s": {
        "host": 1200,
        "build": 1800,
        "review": 600,
        "verify": 600,
        "propose": 180,
        "consult": 180,
    },
    "silence_s": 300,
    "interrupt_grace_s": 20,
    "term_grace_s": 5,
    "host_max_turns": 60,
    "small_task_max_lines": 150,
    "small_task_max_files": 8,
    "breaker_repeat": 2,
    "vendor_fail_streak": 3,
    "vendor_pause_s": 600,
    "rate_limit_cooldown_s": 1800,
    "group_hold_s": 600,
    "inbox_debounce_s": 2.0,
    "host_delivery_attempts": 3,
    "wait_cap_s": 100,
}

DEFAULT_CONFIG: Dict[str, Any] = {
    "port": 4517,
    "vendors": {
        # bin 留空表示自动查找（PATH、桌面端自带的那份）；写绝对路径就只用那一个。
        # sandbox：给它的 Bash 开系统沙箱；require_subscription：发现走的是 API key 就中止
        "claude": {"enabled": True, "bin": "", "max_parallel": 2, "sandbox": True,
                   "require_subscription": True},
        "codex": {"enabled": True, "bin": "", "max_parallel": 2},
        "gemini": {"enabled": True, "max_parallel": 2, "daily_budget_usd": 2.0,
                   "base_url": "https://generativelanguage.googleapis.com"},
        "mock": {"enabled": True, "max_parallel": 3},
    },
    # 席位别名 → 执行端、模型、思考档位。职位卡引用别名，模型升级只改这里。
    "seats": {
        "claude.host": {"vendor": "claude", "model": "opus", "effort": "medium"},
        "claude.build": {"vendor": "claude", "model": "opus", "effort": "high"},
        "claude.readonly": {"vendor": "claude", "model": "opus", "effort": "high"},
        "codex.build": {"vendor": "codex", "model": "gpt-6.2-astra", "effort": "high"},
        "codex.review": {"vendor": "codex", "model": "gpt-6.2-sol", "effort": "high"},
        "gemini.creative": {"vendor": "gemini", "model": "gemini-4-neon", "effort": "high"},
    },
    # 每百万 token 的美元价格 [输入, 输出]，只用于估算 Gemini 花费。
    "prices": {
        "gemini-4-neon": [3.0, 15.0],
        "gemini-4-hydrogen": [1.5, 7.5],
        "gemini-4-carbon": [4.0, 20.0],
        "gemini-4-argon": [4.0, 20.0],
    },
    "guards": {},
    "demo": False,
}

VENDOR_LABELS = {
    "claude": "Claude Code",
    "codex": "Codex",
    "gemini": "Gemini API",
    "mock": "模拟",
}


def home() -> Path:
    raw = os.environ.get("AAG_HOME")
    return Path(raw).expanduser() if raw else Path.home() / ".aagent"


def ensure_home(base: Optional[Path] = None) -> Path:
    base = base or home()
    for sub in ("", "runs", "tasks", "worktrees", "roles"):
        (base / sub).mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(str(base), 0o700)
    except OSError:
        pass
    return base


def _merge(base: Dict[str, Any], over: Dict[str, Any]) -> Dict[str, Any]:
    out = copy.deepcopy(base)
    for key, value in over.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def load_config(base: Optional[Path] = None, overrides: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    base = base or home()
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    path = base / "config.json"
    if path.exists():
        try:
            cfg = _merge(cfg, json.loads(path.read_text(encoding="utf-8")))
        except (ValueError, OSError):
            pass
    if overrides:
        cfg = _merge(cfg, overrides)
    cfg["guards"] = _merge(DEFAULT_GUARDS, cfg.get("guards") or {})
    return cfg


def save_user_config(patch: Dict[str, Any], base: Optional[Path] = None) -> None:
    """把用户改动合并写回 config.json（只存与默认值不同的部分由调用方决定）。"""
    base = base or home()
    path = base / "config.json"
    current: Dict[str, Any] = {}
    if path.exists():
        try:
            current = json.loads(path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            current = {}
    merged = _merge(current, patch)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(str(tmp), str(path))


def load_secrets(base: Optional[Path] = None) -> Dict[str, str]:
    base = base or home()
    path = base / "secrets.json"
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return {str(k): str(v) for k, v in data.items() if v}
    except (ValueError, OSError):
        return {}


def save_secret(name: str, value: str, base: Optional[Path] = None) -> None:
    base = base or home()
    path = base / "secrets.json"
    data = load_secrets(base)
    if value:
        data[name] = value
    else:
        data.pop(name, None)
    tmp = path.with_suffix(".json.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    os.replace(str(tmp), str(path))
    os.chmod(str(path), 0o600)


DEFAULT_PROJECT_CONFIG: Dict[str, Any] = {
    "base_branch": "",
    "checks": [],            # [{"name": "测试", "cmd": "npm test", "timeout_s": 600}]
    "worktree_setup": [],    # 新工作树建好后内核运行的命令
    "copy_untracked": [],    # 要复制进新工作树的未跟踪文件
    "allow_commands": [],    # 允许总调度和可写职位运行的命令前缀
    "gate_sandbox": True,    # 检查命令是否放进系统沙箱
    "rules_file": "",        # 留空则依次找 AGENTS.md、CLAUDE.md
    "repo_roles": False,     # 是否使用项目自带的职位卡（.aagent/roles/）
    "adopted_repo_config": "",   # 已采用的项目自带配置的指纹
}

# 项目自带配置（.aagent/project.json）里允许出现的键。
REPO_CONFIG_KEYS = ("base_branch", "checks", "worktree_setup", "copy_untracked", "allow_commands", "rules_file")


def _strings(value: Any, what: str, limit: int = 50) -> List[str]:
    if not isinstance(value, list):
        raise ValueError("%s要是一个列表" % what)
    return [str(v).strip() for v in value if str(v).strip()][:limit]


def _relative(value: Any, what: str) -> str:
    text = str(value or "").strip()
    if text and (os.path.isabs(text) or text.startswith("~") or ".." in text.replace("\\", "/").split("/")):
        raise ValueError("%s要写项目内的相对路径" % what)
    return text


def sanitize_project_config(patch: Dict[str, Any]) -> Dict[str, Any]:
    """把一份项目配置整理成内核认的形状。形状不对抛 ValueError。只返回 patch 里出现过的键。"""
    out: Dict[str, Any] = {}
    if "checks" in patch:
        if not isinstance(patch["checks"], list):
            raise ValueError("检查命令要是一个列表")
        checks = []
        for item in patch["checks"][:20]:
            if isinstance(item, str):
                item = {"cmd": item}
            if not isinstance(item, dict):
                raise ValueError("检查命令的每一项要有 cmd")
            cmd = str(item.get("cmd") or "").strip()
            if not cmd:
                continue
            check: Dict[str, Any] = {"name": (str(item.get("name") or "").strip() or cmd)[:40], "cmd": cmd}
            try:
                timeout = int(item.get("timeout_s") or 0)
            except (TypeError, ValueError):
                timeout = 0
            if timeout > 0:
                check["timeout_s"] = min(timeout, 3600)
            checks.append(check)
        out["checks"] = checks
    if "worktree_setup" in patch:
        out["worktree_setup"] = _strings(patch["worktree_setup"], "工作树准备命令", 20)
    if "allow_commands" in patch:
        out["allow_commands"] = _strings(patch["allow_commands"], "允许清单")
    if "copy_untracked" in patch:
        out["copy_untracked"] = [_relative(v, "要复制的文件") for v in _strings(patch["copy_untracked"], "要复制的文件")]
    if "rules_file" in patch:
        out["rules_file"] = _relative(patch["rules_file"], "规范文件")
    if "base_branch" in patch:
        out["base_branch"] = str(patch["base_branch"] or "").strip()
    if "gate_sandbox" in patch:
        out["gate_sandbox"] = bool(patch["gate_sandbox"])
    if "repo_roles" in patch:
        out["repo_roles"] = bool(patch["repo_roles"])
    return out


def project_config(stored: Optional[str]) -> Dict[str, Any]:
    """项目配置 = 默认值 + 账本里存的。

    项目目录里的 .aagent/project.json 不在这里读：它是仓库内容，可能来自别人，
    只有人在设置页点了“采用”，才会把它的内容抄进账本（见 repo_config）。
    """
    cfg = copy.deepcopy(DEFAULT_PROJECT_CONFIG)
    if stored:
        try:
            saved = json.loads(stored)
        except ValueError:
            saved = {}
        if isinstance(saved, dict):
            for key, value in saved.items():
                if key in DEFAULT_PROJECT_CONFIG:
                    cfg[key] = copy.deepcopy(value)
    return cfg


def repo_config(project_path: str) -> Tuple[Dict[str, Any], str, str]:
    """读项目自带的配置建议，返回（整理后的内容，指纹，问题）。没有这个文件时指纹为空。"""
    path = Path(project_path) / ".aagent" / "project.json"
    try:
        raw = path.read_bytes()
    except OSError:
        return {}, "", ""
    digest = hashlib.sha256(raw).hexdigest()
    try:
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("最外层要是一个对象")
        values = sanitize_project_config({k: v for k, v in data.items() if k in REPO_CONFIG_KEYS})
    except (ValueError, UnicodeDecodeError) as exc:
        return {}, digest, "读不懂这个文件：%s" % exc
    return values, digest, ""
