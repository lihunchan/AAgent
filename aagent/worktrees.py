"""git 工作树、代提交、合并，以及非 git 项目用的文件快照。

规则：
- 对同一个仓库的 worktree add/remove、提交、合并全部串行（进程内互斥）。
- Agent 只改文件不提交；提交由内核做，作者写成"职位名（执行端/模型）"。
- 内核的 git 调用与用户的全局配置隔离：不跑钩子、不弹凭据、不签名。
"""
import hashlib
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

GIT = "/usr/bin/git"

_locks: Dict[str, threading.RLock] = {}
_locks_guard = threading.Lock()

KERNEL_NAME = "A-Agent"
KERNEL_EMAIL = "aagent@localhost"


class GitError(Exception):
    pass


def repo_lock(repo: str) -> threading.RLock:
    key = os.path.realpath(repo)
    with _locks_guard:
        if key not in _locks:
            _locks[key] = threading.RLock()
        return _locks[key]


def _env(extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    env = {
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": os.environ.get("HOME", ""),
        "LANG": "en_US.UTF-8",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_PAGER": "cat",
        "GIT_OPTIONAL_LOCKS": "0",
    }
    if os.environ.get("GIT_CONFIG_GLOBAL"):
        env["GIT_CONFIG_GLOBAL"] = os.environ["GIT_CONFIG_GLOBAL"]
    if os.environ.get("GIT_CONFIG_NOSYSTEM"):
        env["GIT_CONFIG_NOSYSTEM"] = os.environ["GIT_CONFIG_NOSYSTEM"]
    if extra:
        env.update(extra)
    return env


BASE_FLAGS = ["-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false",
              "-c", "core.quotepath=false", "-c", "advice.detachedHead=false"]


STALE_LOCK_S = 20


def _clear_stale_lock(err: str) -> bool:
    """被强杀的进程会留下 index.lock，后面的 git 命令全部失败。够旧的锁就清掉。"""
    match = re.search(r"Unable to create '(.+?\.lock)'", err)
    if not match:
        return False
    path = match.group(1)
    try:
        if time.time() - os.path.getmtime(path) < STALE_LOCK_S:
            return False        # 可能真的有别的 git 进程在用，不动它
        os.remove(path)
        return True
    except OSError:
        return False


def git(args: List[str], cwd: str, check: bool = True, env: Optional[Dict[str, str]] = None,
        timeout: int = 120, _retry: bool = True) -> Tuple[int, str, str]:
    try:
        proc = subprocess.run([GIT] + BASE_FLAGS + args, cwd=cwd, env=_env(env),
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise GitError("git %s 超时" % " ".join(args[:2]))
    except OSError as exc:
        raise GitError("无法运行 git：%s" % exc)
    out = proc.stdout.decode("utf-8", "replace")
    err = proc.stderr.decode("utf-8", "replace")
    if proc.returncode != 0 and _retry and ".lock" in err and _clear_stale_lock(err):
        return git(args, cwd, check, env, timeout, _retry=False)
    if check and proc.returncode != 0:
        raise GitError("git %s 失败：%s" % (" ".join(args[:3]), (err or out).strip()[:500]))
    return proc.returncode, out, err


# ---------------------------------------------------------------- 查询

def is_repo(path: str) -> bool:
    if not os.path.isdir(path):
        return False
    try:
        code, out, _ = git(["rev-parse", "--is-inside-work-tree"], path, check=False)
    except GitError:
        return False
    return code == 0 and out.strip() == "true"


def toplevel(path: str) -> str:
    return git(["rev-parse", "--show-toplevel"], path)[1].strip()


def has_commits(path: str) -> bool:
    return git(["rev-parse", "--verify", "-q", "HEAD"], path, check=False)[0] == 0


def current_branch(path: str) -> str:
    code, out, _ = git(["symbolic-ref", "--short", "-q", "HEAD"], path, check=False)
    return out.strip() if code == 0 else ""


def head_sha(path: str, ref: str = "HEAD") -> str:
    code, out, _ = git(["rev-parse", "--verify", "-q", ref], path, check=False)
    return out.strip() if code == 0 else ""


def branch_exists(repo: str, branch: str) -> bool:
    return git(["show-ref", "--verify", "-q", "refs/heads/" + branch], repo, check=False)[0] == 0


def status_files(wt: str) -> List[str]:
    """工作树里相对上次提交有变化的文件（含未跟踪的）。"""
    _, out, _ = git(["status", "--porcelain", "-z", "--untracked-files=all"], wt)
    files: List[str] = []
    parts = out.split("\0")
    index = 0
    while index < len(parts):
        entry = parts[index]
        index += 1
        if len(entry) < 4:
            continue
        code, path = entry[:2], entry[3:]
        if code[0] in ("R", "C"):
            if index < len(parts):
                files.append(parts[index])   # 重命名的原路径也算改动
                index += 1
        files.append(path)
    return sorted(set(f for f in files if f))


def changed_between(wt: str, base: str, head: str = "HEAD") -> List[str]:
    _, out, _ = git(["diff", "--no-renames", "--name-only", "-z", base, head], wt)
    return sorted(f for f in out.split("\0") if f)


def diff_stat(wt: str, base: str, head: str = "HEAD") -> Dict[str, int]:
    _, out, _ = git(["diff", "--numstat", base, head], wt)
    files = added = deleted = 0
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        files += 1
        added += int(parts[0]) if parts[0].isdigit() else 0
        deleted += int(parts[1]) if parts[1].isdigit() else 0
    return {"files": files, "added": added, "deleted": deleted, "lines": added + deleted}


def diff_text(wt: str, base: str, head: str = "HEAD", limit: int = 2 * 1024 * 1024) -> str:
    _, out, _ = git(["diff", "--no-color", base, head], wt)
    if len(out) > limit:
        return out[:limit] + "\n…（补丁过长，已截断）\n"
    return out


def log_range(wt: str, base: str, head: str = "HEAD") -> List[Dict[str, str]]:
    _, out, _ = git(["log", "--no-merges", "--format=%H%x1f%s%x1f%an%x1e", "%s..%s" % (base, head)], wt)
    commits = []
    for record in out.split("\x1e"):
        fields = record.strip("\n").split("\x1f")
        if len(fields) == 3 and fields[0]:
            commits.append({"sha": fields[0], "subject": fields[1], "author": fields[2]})
    commits.reverse()
    return commits


# ---------------------------------------------------------------- 工作树

def exclude_in_repo(repo: str, pattern: str) -> None:
    """把一条忽略规则写进 .git/info/exclude（不动用户跟踪的文件）。"""
    _, out, _ = git(["rev-parse", "--git-common-dir"], repo)
    common = out.strip()
    if not os.path.isabs(common):
        common = os.path.join(repo, common)
    path = os.path.join(common, "info", "exclude")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    existing = ""
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            existing = fh.read()
    if pattern not in existing.splitlines():
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(("" if existing.endswith("\n") or not existing else "\n") + pattern + "\n")


def add_worktree(repo: str, path: str, branch: str, start: str) -> None:
    """新建工作树和分支。已经存在且对得上就什么都不做。"""
    with repo_lock(repo):
        if os.path.isdir(path) and is_repo(path) and current_branch(path) == branch:
            return
        if os.path.exists(path):
            shutil.rmtree(path, ignore_errors=True)
        git(["worktree", "prune"], repo, check=False)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if branch_exists(repo, branch):
            git(["worktree", "add", "--force", path, branch], repo)
        else:
            git(["worktree", "add", "-b", branch, path, start], repo)
        # 加锁标记，防止被 prune 误删
        git(["worktree", "lock", "--reason", "A-Agent 使用中", path], repo, check=False)


def remove_worktree(repo: str, path: str, branch: str = "", delete_branch: bool = False) -> None:
    with repo_lock(repo):
        git(["worktree", "unlock", path], repo, check=False)
        git(["worktree", "remove", "--force", path], repo, check=False)
        if os.path.exists(path):
            shutil.rmtree(path, ignore_errors=True)
        git(["worktree", "prune"], repo, check=False)
        if delete_branch and branch and branch_exists(repo, branch):
            git(["branch", "-D", branch], repo, check=False)


def commit_all(wt: str, message: str, author: str, trailers: Optional[Dict[str, str]] = None,
               repo: str = "") -> str:
    """把工作树里的全部改动提交。没有改动时返回空字符串。"""
    with repo_lock(repo or wt):
        git(["add", "-A"], wt)
        if git(["diff", "--cached", "--quiet"], wt, check=False)[0] == 0:
            return ""
        body = message.strip()
        if trailers:
            body += "\n\n" + "\n".join("%s: %s" % (k, v) for k, v in trailers.items() if v)
        env = {"GIT_AUTHOR_NAME": author, "GIT_AUTHOR_EMAIL": KERNEL_EMAIL,
               "GIT_COMMITTER_NAME": KERNEL_NAME, "GIT_COMMITTER_EMAIL": KERNEL_EMAIL}
        git(["commit", "--no-verify", "-q", "-m", body], wt, env=env)
        return head_sha(wt)


def merge_branch(wt: str, branch: str, message: str, repo: str = "") -> Tuple[bool, List[str]]:
    """把 branch 并入当前工作树。冲突时中止并返回冲突文件。"""
    with repo_lock(repo or wt):
        env = {"GIT_AUTHOR_NAME": KERNEL_NAME, "GIT_AUTHOR_EMAIL": KERNEL_EMAIL,
               "GIT_COMMITTER_NAME": KERNEL_NAME, "GIT_COMMITTER_EMAIL": KERNEL_EMAIL}
        code, out, err = git(["merge", "--no-ff", "--no-edit", "-m", message, branch], wt,
                             check=False, env=env)
        if code == 0:
            return True, []
        _, conflicted, _ = git(["diff", "--name-only", "--diff-filter=U", "-z"], wt, check=False)
        files = sorted(f for f in conflicted.split("\0") if f)
        git(["merge", "--abort"], wt, check=False)
        if not files:
            raise GitError("合并失败：%s" % (err or out).strip()[:400])
        return False, files


def is_ancestor(repo: str, ancestor: str, descendant: str) -> bool:
    return git(["merge-base", "--is-ancestor", ancestor, descendant], repo, check=False)[0] == 0


def ff_merge(main: str, branch: str) -> Tuple[bool, str]:
    """在主检出里只做快进合并。合不了就原样返回 git 的说法，不动任何文件。"""
    with repo_lock(main):
        code, out, err = git(["merge", "--ff-only", branch], main, check=False)
        if code == 0:
            return True, ""
        return False, (err or out).strip()[:600]


# ---------------------------------------------------------------- 可写范围

def _pattern_regex(pattern: str) -> "re.Pattern":
    pattern = pattern.strip().lstrip("./")
    if pattern.endswith("/"):
        pattern += "**"
    out = []
    index = 0
    while index < len(pattern):
        if pattern.startswith("**/", index):
            out.append("(?:.*/)?")
            index += 3
        elif pattern.startswith("**", index):
            out.append(".*")
            index += 2
        elif pattern[index] == "*":
            out.append("[^/]*")
            index += 1
        elif pattern[index] == "?":
            out.append("[^/]")
            index += 1
        else:
            out.append(re.escape(pattern[index]))
            index += 1
    return re.compile("^" + "".join(out) + "$")


def in_scope(path: str, patterns: List[str]) -> bool:
    for pattern in patterns:
        pattern = pattern.strip()
        if not pattern:
            continue
        if _pattern_regex(pattern).match(path):
            return True
        plain = pattern.rstrip("/")
        if "*" not in plain and "?" not in plain and path.startswith(plain + "/"):
            return True   # 写的是目录名，目录下的文件都算
    return False


def out_of_scope(files: List[str], patterns: List[str]) -> List[str]:
    return [f for f in files if not in_scope(f, patterns)]


# ---------------------------------------------------------------- 非 git 项目的快照

SNAPSHOT_SKIP = {".git", "node_modules", ".aagent", "__pycache__", ".venv", "venv", "dist", "build",
                 ".next", ".DS_Store"}
SNAPSHOT_MAX_FILES = 20000


def snapshot(root: str) -> Dict[str, str]:
    """目录下每个文件的指纹。只用于没有 git 的项目。"""
    result: Dict[str, str] = {}
    for base, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in SNAPSHOT_SKIP]
        for name in files:
            if name in SNAPSHOT_SKIP:
                continue
            full = os.path.join(base, name)
            rel = os.path.relpath(full, root)
            try:
                st = os.stat(full)
            except OSError:
                continue
            if st.st_size <= 512 * 1024:
                digest = hashlib.sha1()
                try:
                    with open(full, "rb") as fh:
                        digest.update(fh.read())
                    result[rel] = digest.hexdigest()
                except OSError:
                    continue
            else:
                result[rel] = "%d:%d" % (st.st_size, st.st_mtime_ns)
            if len(result) >= SNAPSHOT_MAX_FILES:
                return result
    return result


def snapshot_diff(before: Dict[str, str], after: Dict[str, str]) -> List[str]:
    changed = [p for p, digest in after.items() if before.get(p) != digest]
    changed += [p for p in before if p not in after]
    return sorted(set(changed))
