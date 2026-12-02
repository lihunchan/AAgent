"""账本：SQLite + 唯一写入口。

规则：
- 所有写操作都在 `with store.tx() as tx:` 里完成；事务里不做任何 IO。
- 事件只追加。提交之后才广播新序号、执行回调。
"""
import contextlib
import json
import os
import secrets
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS projects(
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  path TEXT NOT NULL UNIQUE,
  is_git INTEGER NOT NULL DEFAULT 0,
  base_branch TEXT NOT NULL DEFAULT '',
  config_json TEXT NOT NULL DEFAULT '{}',
  created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS inplace_writers(
  project_id TEXT PRIMARY KEY REFERENCES projects(id),
  task_id TEXT NOT NULL REFERENCES tasks(id)
);

CREATE TABLE IF NOT EXISTS tasks(
  id TEXT PRIMARY KEY,
  project_id TEXT NOT NULL,
  title TEXT NOT NULL,
  state TEXT NOT NULL,
  triage TEXT NOT NULL DEFAULT '',
  triage_reason TEXT NOT NULL DEFAULT '',
  blocked TEXT NOT NULL DEFAULT '',
  blocked_note TEXT NOT NULL DEFAULT '',
  host_role TEXT NOT NULL DEFAULT '',
  host_seat_json TEXT NOT NULL DEFAULT '{}',
  host_session TEXT NOT NULL DEFAULT '',
  host_session_started INTEGER NOT NULL DEFAULT 0,
  host_turns INTEGER NOT NULL DEFAULT 0,
  auto_turns INTEGER NOT NULL DEFAULT 0,
  host_cost REAL NOT NULL DEFAULT 0,
  host_context INTEGER NOT NULL DEFAULT 0,
  host_window INTEGER NOT NULL DEFAULT 0,
  host_last_turn REAL NOT NULL DEFAULT 0,
  roster_sig TEXT NOT NULL DEFAULT '',
  spec_version INTEGER NOT NULL DEFAULT 0,
  plan_version INTEGER NOT NULL DEFAULT 0,
  plan_approved INTEGER NOT NULL DEFAULT 0,
  review_round INTEGER NOT NULL DEFAULT 0,
  review_extra INTEGER NOT NULL DEFAULT 0,
  review_stage TEXT NOT NULL DEFAULT '',
  dispatch_seq INTEGER NOT NULL DEFAULT 0,
  worktree TEXT NOT NULL DEFAULT '',
  branch TEXT NOT NULL DEFAULT '',
  base_sha TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  closed_at REAL
);

CREATE TABLE IF NOT EXISTS specs(
  task_id TEXT NOT NULL, version INTEGER NOT NULL, body_json TEXT NOT NULL,
  author TEXT NOT NULL, created_at REAL NOT NULL,
  PRIMARY KEY(task_id, version)
);

CREATE TABLE IF NOT EXISTS plans(
  task_id TEXT NOT NULL, version INTEGER NOT NULL, body_json TEXT NOT NULL,
  state TEXT NOT NULL, note TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL, decided_at REAL,
  PRIMARY KEY(task_id, version)
);

CREATE TABLE IF NOT EXISTS messages(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id TEXT NOT NULL,
  author_kind TEXT NOT NULL,
  author TEXT NOT NULL,
  body TEXT NOT NULL,
  mentions_json TEXT NOT NULL DEFAULT '[]',
  meta_json TEXT NOT NULL DEFAULT '{}',
  created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS messages_task ON messages(task_id, id);

CREATE TABLE IF NOT EXISTS host_inbox(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  ref TEXT NOT NULL DEFAULT '',
  body_json TEXT NOT NULL DEFAULT '{}',
  state TEXT NOT NULL DEFAULT 'pending',
  claimed_run TEXT NOT NULL DEFAULT '',
  attempts INTEGER NOT NULL DEFAULT 0,
  hold_group TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS host_inbox_task ON host_inbox(task_id, state);

CREATE TABLE IF NOT EXISTS dispatches(
  id TEXT PRIMARY KEY,
  task_id TEXT NOT NULL,
  seq INTEGER NOT NULL,
  role_id TEXT NOT NULL,
  role_name TEXT NOT NULL DEFAULT '',
  mode TEXT NOT NULL,
  origin TEXT NOT NULL,
  state TEXT NOT NULL,
  spec_version INTEGER NOT NULL DEFAULT 0,
  stale INTEGER NOT NULL DEFAULT 0,
  group_id TEXT NOT NULL DEFAULT '',
  idem_key TEXT UNIQUE,
  order_json TEXT NOT NULL DEFAULT '{}',
  packet_json TEXT NOT NULL DEFAULT '{}',
  seat_json TEXT NOT NULL DEFAULT '{}',
  vendor TEXT NOT NULL DEFAULT '',
  session TEXT NOT NULL DEFAULT '',
  rework INTEGER NOT NULL DEFAULT 0,
  worktree TEXT NOT NULL DEFAULT '',
  branch TEXT NOT NULL DEFAULT '',
  base_sha TEXT NOT NULL DEFAULT '',
  head_sha TEXT NOT NULL DEFAULT '',
  receipt_json TEXT NOT NULL DEFAULT '',
  measured_json TEXT NOT NULL DEFAULT '',
  failure TEXT NOT NULL DEFAULT '',
  fingerprint TEXT NOT NULL DEFAULT '',
  note TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL,
  started_at REAL,
  ended_at REAL
);
CREATE INDEX IF NOT EXISTS dispatches_task ON dispatches(task_id, seq);
CREATE INDEX IF NOT EXISTS dispatches_state ON dispatches(state);

CREATE TABLE IF NOT EXISTS runs(
  id TEXT PRIMARY KEY,
  task_id TEXT NOT NULL,
  dispatch_id TEXT NOT NULL DEFAULT '',
  kind TEXT NOT NULL,
  vendor TEXT NOT NULL,
  model TEXT NOT NULL DEFAULT '',
  effort TEXT NOT NULL DEFAULT '',
  access TEXT NOT NULL DEFAULT 'readonly',
  session_key TEXT NOT NULL DEFAULT '',
  state TEXT NOT NULL,
  pid INTEGER NOT NULL DEFAULT 0,
  proc_started TEXT NOT NULL DEFAULT '',
  dir TEXT NOT NULL DEFAULT '',
  out_offset INTEGER NOT NULL DEFAULT 0,
  spec_json TEXT NOT NULL DEFAULT '{}',
  argv_json TEXT NOT NULL DEFAULT '[]',
  prompt_sha TEXT NOT NULL DEFAULT '',
  cli_version TEXT NOT NULL DEFAULT '',
  exit_code INTEGER,
  failure TEXT NOT NULL DEFAULT '',
  result_json TEXT NOT NULL DEFAULT '',
  deadline REAL NOT NULL DEFAULT 0,
  last_output REAL NOT NULL DEFAULT 0,
  stop_stage INTEGER NOT NULL DEFAULT 0,
  stop_at REAL NOT NULL DEFAULT 0,
  stop_reason TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL,
  started_at REAL,
  ended_at REAL
);
CREATE INDEX IF NOT EXISTS runs_state ON runs(state);
CREATE UNIQUE INDEX IF NOT EXISTS one_live_run ON runs(session_key)
  WHERE state IN ('starting','running') AND session_key != '';

CREATE TABLE IF NOT EXISTS events(
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL NOT NULL,
  task_id TEXT NOT NULL DEFAULT '',
  dispatch_id TEXT NOT NULL DEFAULT '',
  run_id TEXT NOT NULL DEFAULT '',
  type TEXT NOT NULL,
  actor TEXT NOT NULL DEFAULT 'kernel',
  payload_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS events_task ON events(task_id, seq);

CREATE TABLE IF NOT EXISTS usage(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL NOT NULL,
  task_id TEXT NOT NULL DEFAULT '',
  dispatch_id TEXT NOT NULL DEFAULT '',
  run_id TEXT NOT NULL DEFAULT '',
  vendor TEXT NOT NULL,
  model TEXT NOT NULL DEFAULT '',
  input_tokens INTEGER NOT NULL DEFAULT 0,
  cached_tokens INTEGER NOT NULL DEFAULT 0,
  output_tokens INTEGER NOT NULL DEFAULT 0,
  cost_usd REAL NOT NULL DEFAULT 0,
  duration_ms INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS usage_ts ON usage(ts);

CREATE TABLE IF NOT EXISTS decisions(
  id TEXT PRIMARY KEY,
  task_id TEXT NOT NULL DEFAULT '',
  kind TEXT NOT NULL,
  title TEXT NOT NULL,
  body_json TEXT NOT NULL DEFAULT '{}',
  state TEXT NOT NULL DEFAULT 'open',
  answer_json TEXT NOT NULL DEFAULT '{}',
  created_at REAL NOT NULL,
  resolved_at REAL
);
CREATE INDEX IF NOT EXISTS decisions_state ON decisions(state);

CREATE TABLE IF NOT EXISTS reviews(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id TEXT NOT NULL,
  dispatch_id TEXT NOT NULL,
  round INTEGER NOT NULL,
  reviewer_vendor TEXT NOT NULL,
  covers_json TEXT NOT NULL DEFAULT '[]',
  verdict TEXT NOT NULL,
  head_sha TEXT NOT NULL DEFAULT '',
  findings_json TEXT NOT NULL DEFAULT '{}',
  created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS commits(
  sha TEXT PRIMARY KEY,
  task_id TEXT NOT NULL,
  dispatch_id TEXT NOT NULL DEFAULT '',
  role_id TEXT NOT NULL DEFAULT '',
  vendor TEXT NOT NULL DEFAULT '',
  model TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS cooldowns(
  vendor TEXT PRIMARY KEY,
  until REAL NOT NULL DEFAULT 0,
  reason TEXT NOT NULL DEFAULT '',
  fail_streak INTEGER NOT NULL DEFAULT 0,
  last_spawn REAL NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS sessions(
  hash TEXT PRIMARY KEY,
  created_at REAL NOT NULL,
  last_seen REAL NOT NULL
);
"""

SCHEMA_VERSION = "2"


def dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def loads(text: Optional[str], default: Any = None) -> Any:
    if not text:
        return default
    try:
        return json.loads(text)
    except ValueError:
        return default


def new_id(prefix: str, nbytes: int = 5) -> str:
    return prefix + secrets.token_hex(nbytes)


class Tx:
    """事务内的句柄。只允许读写数据库和登记提交后的回调。"""

    def __init__(self, store: "Store", conn: sqlite3.Connection):
        self._store = store
        self._conn = conn
        self._after: List[Callable[[], None]] = []
        self.emitted = 0

    def now(self) -> float:
        return self._store.clock()

    def x(self, sql: str, args: Any = ()) -> sqlite3.Cursor:
        return self._conn.execute(sql, args)

    def q(self, sql: str, args: Any = ()) -> List[Dict[str, Any]]:
        return [dict(row) for row in self._conn.execute(sql, args).fetchall()]

    def one(self, sql: str, args: Any = ()) -> Optional[Dict[str, Any]]:
        row = self._conn.execute(sql, args).fetchone()
        return dict(row) if row is not None else None

    def val(self, sql: str, args: Any = (), default: Any = None) -> Any:
        row = self._conn.execute(sql, args).fetchone()
        return row[0] if row is not None and row[0] is not None else default

    def emit(self, type_: str, task_id: str = "", dispatch_id: str = "", run_id: str = "",
             actor: str = "kernel", payload: Optional[Dict[str, Any]] = None) -> int:
        cur = self._conn.execute(
            "INSERT INTO events(ts, task_id, dispatch_id, run_id, type, actor, payload_json)"
            " VALUES(?,?,?,?,?,?,?)",
            (self.now(), task_id or "", dispatch_id or "", run_id or "", type_, actor,
             dumps(payload or {})),
        )
        self.emitted += 1
        return int(cur.lastrowid)

    def after(self, fn: Callable[[], None]) -> None:
        self._after.append(fn)

    def counter(self, key: str) -> int:
        """全局自增计数器（任务号等）。"""
        cur = self.val("SELECT value FROM meta WHERE key=?", (key,), "0")
        nxt = int(cur) + 1
        self.x("INSERT INTO meta(key, value) VALUES(?,?) "
               "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(nxt)))
        return nxt


class Store:
    def __init__(self, path: Path, clock: Callable[[], float] = time.time):
        self.path = Path(path)
        self.clock = clock
        self._lock = threading.RLock()
        self._cond = threading.Condition()
        self._depth = 0
        self._listeners: List[Callable[[], None]] = []
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False,
                                     isolation_level=None, timeout=10)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.execute("PRAGMA foreign_keys=ON")
        with self._lock:
            self._conn.executescript(SCHEMA)
        with self.tx() as tx:
            columns = {column["name"] for column in tx.q("PRAGMA table_info(tasks)")}
            if "review_stage" not in columns:
                tx.x("ALTER TABLE tasks ADD COLUMN review_stage TEXT NOT NULL DEFAULT ''")
                tx.x("ALTER TABLE tasks ADD COLUMN review_extra INTEGER NOT NULL DEFAULT 0")
                # 旧版本的轮号可能因“再审一轮”被倒减。已使用的编号不能再次分配。
                for task in tx.q("SELECT id, review_round, state FROM tasks"):
                    highest = tx.val("SELECT MAX(CAST(json_extract(order_json, '$.round') AS INTEGER))"
                                     " FROM dispatches WHERE task_id=? AND origin='kernel' AND mode='review'",
                                     (task["id"],), 0)
                    extra = max(0, highest - task["review_round"])
                    stage = "legacy" if task["state"] == "reviewing" else ""
                    tx.x("UPDATE tasks SET review_round=review_round+?, review_extra=?, review_stage=? WHERE id=?",
                         (extra, extra, stage, task["id"]))
            tx.x("INSERT OR REPLACE INTO meta(key, value) VALUES('schema_version', ?)", (SCHEMA_VERSION,))
        try:
            os.chmod(str(self.path), 0o600)
        except OSError:
            pass
        self._last_seq = self._read_last_seq()

    # ---- 写 ----
    @contextlib.contextmanager
    def tx(self) -> Iterator[Tx]:
        with self._lock:
            if self._depth:
                raise RuntimeError("事务不能嵌套")
            self._depth += 1
            tx = Tx(self, self._conn)
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield tx
            except BaseException:
                self._conn.execute("ROLLBACK")
                self._depth -= 1
                raise
            else:
                self._conn.execute("COMMIT")
                self._depth -= 1
            if tx.emitted:
                self._last_seq = self._read_last_seq()
        # 锁外：广播与回调
        if tx.emitted:
            with self._cond:
                self._cond.notify_all()
        for fn in tx._after:
            try:
                fn()
            except Exception:  # 回调失败不影响已提交的事务
                pass
        for fn in list(self._listeners):
            try:
                fn()
            except Exception:
                pass

    def on_commit(self, fn: Callable[[], None]) -> None:
        """每次事务提交后调用（用来唤醒对账循环）。"""
        self._listeners.append(fn)

    # ---- 读 ----
    def q(self, sql: str, args: Any = ()) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(row) for row in self._conn.execute(sql, args).fetchall()]

    def one(self, sql: str, args: Any = ()) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(sql, args).fetchone()
            return dict(row) if row is not None else None

    def val(self, sql: str, args: Any = (), default: Any = None) -> Any:
        with self._lock:
            row = self._conn.execute(sql, args).fetchone()
            return row[0] if row is not None and row[0] is not None else default

    # ---- 事件 ----
    def _read_last_seq(self) -> int:
        row = self._conn.execute("SELECT COALESCE(MAX(seq), 0) FROM events").fetchone()
        return int(row[0])

    def last_seq(self) -> int:
        return self._last_seq

    def wait_events(self, after_seq: int, timeout: float) -> bool:
        """阻塞到有序号大于 after_seq 的事件，或超时。"""
        deadline = time.time() + timeout
        with self._cond:
            while self._last_seq <= after_seq:
                remaining = deadline - time.time()
                if remaining <= 0:
                    return False
                self._cond.wait(remaining)
        return True

    def events_after(self, seq: int, limit: int = 500, task_id: str = "") -> List[Dict[str, Any]]:
        if task_id:
            rows = self.q("SELECT * FROM events WHERE seq>? AND task_id=? ORDER BY seq LIMIT ?",
                          (seq, task_id, limit))
        else:
            rows = self.q("SELECT * FROM events WHERE seq>? ORDER BY seq LIMIT ?", (seq, limit))
        for row in rows:
            row["payload"] = loads(row.pop("payload_json"), {})
        return rows

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error:
                pass
            self._conn.close()
