# core/session.py
"""SessionStore — session + task 元数据持久化 (SQLite WAL) + thread-local task context.

Tracks:
- sessions: user-level workspaces (id, name, created_at, status, log_dir)
- tasks: per-session execution units (top-level + sub-agent)

Thread-local context (set_task_context/get_task_context/clear_task_context)
allows dispatch handlers to know which session/task they belong to without
explicit parameter passing.
"""
from __future__ import annotations
import json
import logging
import time
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class WorkspaceDirty(Exception):
    """工作区忙碌（排队/活 top 任务/正在压缩），头/块操作拒绝。
    web_api 映射 409。"""


class HeadsError(Exception):
    """头/块操作的参数或目标错误（未知/重复 id、空 name 等）。
    web_api 映射 400/404。"""


# ── Thread-local task context ──
_context = threading.local()


def set_task_context(session_id: str, task_id: str) -> None:
    """Set current thread's session_id + task_id for dispatch tracking."""
    _context.session_id = session_id
    _context.task_id = task_id


def get_task_context() -> tuple[str | None, str | None]:
    """Return (session_id, task_id) of current thread, or (None, None)."""
    return getattr(_context, "session_id", None), getattr(_context, "task_id", None)


def get_call_context() -> dict:
    """Current immutable dispatch identity, independent of active/viewed session."""
    return dict(getattr(_context, "call", {}) or {})


@contextmanager
def call_scope(metadata: dict, progress_sink=None):
    """Bind a tool-call identity for nested progress reports, restoring the caller."""
    previous = getattr(_context, "call", None)
    previous_sink = getattr(_context, "progress_sink", None)
    _context.call = dict(metadata)
    _context.progress_sink = progress_sink or previous_sink
    try:
        yield
    finally:
        _context.call = previous
        _context.progress_sink = previous_sink


def report_tool_progress(event: dict) -> None:
    """Persist a call's progress and publish only to its existing parent event queue."""
    from core.checkpoint import pause_controller
    if event.get("phase") != "end":
        pause_controller.check(get_task_context()[1])
    metadata = get_call_context()
    if not metadata:
        return
    data = {**event, **metadata, "event_id": uuid.uuid4().hex, "at": _now()}
    tid = metadata.get("background_task_id")
    if tid:
        sink = getattr(_context, "progress_sink", None)
        if sink:
            sink(data)
    parent = metadata.get("parent_task_id")
    if parent and metadata.get("tool_call_id"):
        if not tid:
            get_session_store().append_call_event(parent, data)
        from core.event_bus import publish
        publish(parent, "sub_progress", data)
        if event.get("phase") in {"start", "end"}:
            publish(parent, "tool_" + event["phase"], data)


def parse_message_extra(m: dict) -> dict:
    """解析 chat_messages.extra JSON 元数据，失败/非 dict → {}。"""
    import json as _json
    raw = m.get("extra")
    if not raw:
        return {}
    try:
        data = _json.loads(raw)
        return data if isinstance(data, dict) else {}
    except (TypeError, ValueError):
        return {}


def clear_task_context() -> None:
    """Clear current thread's task context."""
    _context.session_id = None
    _context.task_id = None


def set_running_task_id(task_id: str) -> None:
    """Set the ID of the async task currently executing in this thread (for cancel polling)."""
    _context.running_task_id = task_id


def get_running_task_id() -> str | None:
    """Return the ID of the currently executing async task, or None."""
    return getattr(_context, 'running_task_id', None)


# ── SessionStore ──
class SessionStore:
    def __init__(self, db_path: Path | str | None = None):
        """db_path 缺省取 paths.data_dir/cognitive/sessions.db（config.yaml）。"""
        if db_path is None:
            from core.config_loader import get_paths
            db_path = get_paths()["data_dir"] / "cognitive" / "sessions.db"
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self._db_path), check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.row_factory = sqlite3.Row
        self._write_lock = threading.RLock()
        self._compacting: set[str] = set()
        self._init_schema()

    def _init_schema(self):
        with self._write_lock:
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS sessions (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'active',
                    log_dir TEXT,
                    last_active_at TEXT NOT NULL
                )
            """)
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS tasks (
                    id TEXT PRIMARY KEY,
                    session_id TEXT,
                    parent_task_id TEXT,
                    type TEXT NOT NULL,
                    tool_name TEXT,
                    status TEXT NOT NULL DEFAULT 'running',
                    progress REAL NOT NULL DEFAULT 0.0,
                    trace_id TEXT,
                    result_summary TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY (session_id) REFERENCES sessions(id)
                )
            """)
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_tasks_session ON tasks(session_id)")
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_tasks_parent ON tasks(parent_task_id)")
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS tool_calls (
                    id TEXT PRIMARY KEY, session_id TEXT, parent_task_id TEXT,
                    started_at REAL NOT NULL, record_json TEXT NOT NULL
                )
            """)
            self._conn.execute("CREATE INDEX IF NOT EXISTS idx_tool_calls_session ON tool_calls(session_id, parent_task_id)")
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS llm_calls (
                    id TEXT PRIMARY KEY, session_id TEXT, parent_task_id TEXT,
                    started_at REAL NOT NULL, record_json TEXT NOT NULL
                )
            """)
            self._conn.execute("CREATE INDEX IF NOT EXISTS idx_llm_calls_session ON llm_calls(session_id, parent_task_id)")
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS checkpoints (
                    task_id TEXT NOT NULL,
                    step_key TEXT NOT NULL,
                    layer TEXT NOT NULL,
                    result_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (task_id, step_key)
                )
            """)
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS chat_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    task_id TEXT,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
            """)
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_chat_messages_session "
                "ON chat_messages(session_id)")
            # 幂等迁移：tasks 加 obs_json 列
            cols = [r[1] for r in self._conn.execute(
                "PRAGMA table_info(tasks)").fetchall()]
            if "obs_json" not in cols:
                self._conn.execute("ALTER TABLE tasks ADD COLUMN obs_json TEXT")
            if "rollback_head_id" not in cols:
                self._conn.execute("ALTER TABLE tasks ADD COLUMN rollback_head_id TEXT")
            for name, definition in {
                "runner_json": "TEXT",
                "progress_events_json": "TEXT NOT NULL DEFAULT '[]'",
                "execution_json": "TEXT",
                "result_json": "TEXT",
                "head_id": "TEXT",
            }.items():
                if name not in cols:
                    self._conn.execute(f"ALTER TABLE tasks ADD COLUMN {name} {definition}")
            # Preserve all existing columns/data while making background ownership optional.
            task_info = self._conn.execute("PRAGMA table_info(tasks)").fetchall()
            if next(c for c in task_info if c[1] == "session_id")[3]:
                sql = self._conn.execute(
                    "SELECT sql FROM sqlite_master WHERE type='table' AND name='tasks'").fetchone()[0]
                sql = sql.replace("CREATE TABLE tasks", "CREATE TABLE tasks_nullable", 1)
                sql = sql.replace("session_id TEXT NOT NULL", "session_id TEXT", 1)
                self._conn.execute(sql)
                names = ", ".join(c[1] for c in task_info)
                self._conn.execute(f"INSERT INTO tasks_nullable ({names}) SELECT {names} FROM tasks")
                self._conn.execute("DROP TABLE tasks")
                self._conn.execute("ALTER TABLE tasks_nullable RENAME TO tasks")
                self._conn.execute("CREATE INDEX idx_tasks_session ON tasks(session_id)")
            # 幂等迁移：sessions 加 history_summary 列（compact 摘要）
            cols = [r[1] for r in self._conn.execute(
                "PRAGMA table_info(sessions)").fetchall()]
            if "history_summary" not in cols:
                self._conn.execute(
                    "ALTER TABLE sessions "
                    "ADD COLUMN history_summary TEXT NOT NULL DEFAULT ''")
            # 幂等迁移：sessions 加 kb_expose 列（JSON 数组，NULL=暴露全部可用库）
            if "kb_expose" not in cols:
                self._conn.execute(
                    "ALTER TABLE sessions ADD COLUMN kb_expose TEXT")
            # 幂等迁移：sessions 加 closed_at 列（关闭时间，懒回收依据）
            if "closed_at" not in cols:
                self._conn.execute(
                    "ALTER TABLE sessions ADD COLUMN closed_at TEXT")
            # 幂等迁移：sessions 加 home_directory 列
            # （''=缺省，读时回落 Path.home()，避免迁移期平台路径固化）
            if "home_directory" not in cols:
                self._conn.execute(
                    "ALTER TABLE sessions "
                    "ADD COLUMN home_directory TEXT NOT NULL DEFAULT ''")
            if "qa_enabled" not in cols:
                self._conn.execute("ALTER TABLE sessions ADD COLUMN qa_enabled INTEGER NOT NULL DEFAULT 0")
            if "qa_timeout" not in cols:
                self._conn.execute("ALTER TABLE sessions ADD COLUMN qa_timeout REAL NOT NULL DEFAULT 300")
            if "llm_role" not in cols:
                self._conn.execute("ALTER TABLE sessions ADD COLUMN llm_role TEXT NOT NULL DEFAULT ''")
            if "execution_json" not in cols:
                self._conn.execute("ALTER TABLE sessions ADD COLUMN execution_json TEXT")
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS qa_questions (
                    id TEXT PRIMARY KEY, session_id TEXT NOT NULL,
                    task_id TEXT NOT NULL, head_id TEXT, head_name TEXT,
                    layer TEXT NOT NULL, tool_call_id TEXT NOT NULL,
                    question TEXT NOT NULL, answer TEXT,
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                    expires_at REAL NOT NULL
                )
            """)
            qa_columns = {row[1] for row in self._conn.execute("PRAGMA table_info(qa_questions)")}
            if "kind" not in qa_columns:
                self._conn.execute("ALTER TABLE qa_questions ADD COLUMN kind TEXT NOT NULL DEFAULT 'question'")
            self._conn.execute("CREATE INDEX IF NOT EXISTS idx_qa_session ON qa_questions(session_id)")
            # 幂等迁移：session_pins 表废弃（pin 机制文件化，W3c）
            self._conn.execute("DROP TABLE IF EXISTS session_pins")
            # 幂等迁移：chat_messages 加 archived 列（compact 归档）
            cols = [r[1] for r in self._conn.execute(
                "PRAGMA table_info(chat_messages)").fetchall()]
            if "archived" not in cols:
                self._conn.execute(
                    "ALTER TABLE chat_messages "
                    "ADD COLUMN archived INTEGER NOT NULL DEFAULT 0")
            # 幂等迁移：chat_messages 加 reasoning/extra/partial 列
            # （逐轮持久化：思维链 + tool_calls 元数据 + 流式草稿标记）
            if "reasoning" not in cols:
                self._conn.execute(
                    "ALTER TABLE chat_messages ADD COLUMN reasoning TEXT")
            if "extra" not in cols:
                self._conn.execute(
                    "ALTER TABLE chat_messages ADD COLUMN extra TEXT")
            if "partial" not in cols:
                self._conn.execute(
                    "ALTER TABLE chat_messages "
                    "ADD COLUMN partial INTEGER NOT NULL DEFAULT 0")
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS context_blocks (
                    id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    kind TEXT NOT NULL CHECK (kind IN ('full', 'summary')),
                    name TEXT NOT NULL DEFAULT '',
                    description TEXT NOT NULL DEFAULT '',
                    messages_json TEXT NOT NULL DEFAULT '[]',
                    summary_text TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                )
            """)
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS context_heads (
                    id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
            """)
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_context_heads_session "
                "ON context_heads(session_id)")
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS context_head_blocks (
                    head_id TEXT NOT NULL,
                    block_id TEXT NOT NULL,
                    seq INTEGER NOT NULL,
                    PRIMARY KEY (head_id, seq),
                    UNIQUE (head_id, block_id)
                )
            """)
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_context_blocks_session "
                "ON context_blocks(session_id)")
            # 幂等迁移：sessions 加 current_head_id 列（上下文头）
            cols = [r[1] for r in self._conn.execute(
                "PRAGMA table_info(sessions)").fetchall()]
            if "current_head_id" not in cols:
                self._conn.execute(
                    "ALTER TABLE sessions ADD COLUMN current_head_id TEXT")
            # 幂等迁移：context_blocks 加 messages_json 列（块行自包含消息）
            cols = [r[1] for r in self._conn.execute(
                "PRAGMA table_info(context_blocks)").fetchall()]
            if "messages_json" not in cols:
                self._conn.execute(
                    "ALTER TABLE context_blocks "
                    "ADD COLUMN messages_json TEXT NOT NULL DEFAULT '[]'")
            self._migrate_heads()
            # Approved upgrade: remove only legacy async snapshots, not chat/checkpoints.
            self._conn.execute("DELETE FROM tasks WHERE type = 'async' OR "
                               "(runner_json IS NOT NULL AND type != 'top')")
            self._conn.execute("UPDATE tasks SET runner_json = NULL WHERE runner_json IS NOT NULL")
            self._conn.commit()

    def _insert_head(self, session_id: str, name: str) -> str:
        head_id = uuid.uuid4().hex[:12]
        self._conn.execute(
            "INSERT INTO context_heads (id, session_id, name, created_at) "
            "VALUES (?, ?, ?, ?)",
            (head_id, session_id, name, _now()),
        )
        return head_id

    def _migrate_heads(self):
        """为还没有头的存量 session 建默认头（幂等）：history_summary 非空
        转 summary 块挂 seq=0；archived=0 消息留在 chat_messages = open
        （不自动切块，消息零改动）。"""
        rows = self._conn.execute(
            "SELECT id, history_summary FROM sessions").fetchall()
        for r in rows:
            has_head = self._conn.execute(
                "SELECT 1 FROM context_heads WHERE session_id = ? LIMIT 1",
                (r["id"],)).fetchone()
            if has_head:
                continue
            head_id = self._insert_head(r["id"], "默认")
            summary = r["history_summary"] or ""
            if summary:
                block_id = uuid.uuid4().hex[:12]
                name = "摘要 " + datetime.now().strftime("%Y-%m-%d %H:%M")
                self._conn.execute(
                    "INSERT INTO context_blocks "
                    "(id, session_id, kind, name, summary_text, created_at) "
                    "VALUES (?, ?, 'summary', ?, ?, ?)",
                    (block_id, r["id"], name, summary, _now()),
                )
                self._conn.execute(
                    "INSERT INTO context_head_blocks (head_id, block_id, seq) "
                    "VALUES (?, ?, 0)",
                    (head_id, block_id),
                )
            self._conn.execute(
                "UPDATE sessions SET current_head_id = ? WHERE id = ?",
                (head_id, r["id"]),
            )

    # ── Session CRUD ──
    def create_session(self, name: str, log_dir: str | None = None,
                       home_directory: str | None = None) -> dict:
        sid = uuid.uuid4().hex[:12]
        now = _now()
        home_directory = home_directory or ""
        with self._write_lock:
            self._conn.execute(
                "INSERT INTO sessions (id, name, created_at, status, log_dir, "
                "home_directory, last_active_at) VALUES (?, ?, ?, 'active', ?, ?, ?)",
                (sid, name, now, log_dir, home_directory, now),
            )
            head_id = self._insert_head(sid, "默认")
            self._conn.execute(
                "UPDATE sessions SET current_head_id = ? WHERE id = ?",
                (head_id, sid),
            )
            self._conn.commit()
        return {"id": sid, "name": name, "created_at": now,
                "status": "active", "log_dir": log_dir,
                "home_directory": home_directory, "last_active_at": now,
                "current_head_id": head_id}

    def list_sessions(self, include_closed: bool = False) -> list[dict]:
        with self._write_lock:
            if include_closed:
                rows = self._conn.execute(
                    "SELECT * FROM sessions ORDER BY last_active_at DESC"
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM sessions WHERE status = 'active' ORDER BY last_active_at DESC"
                ).fetchall()
            return [dict(r) for r in rows]

    def get_session(self, session_id: str) -> dict | None:
        with self._write_lock:
            row = self._conn.execute(
                "SELECT * FROM sessions WHERE id = ?", (session_id,)
            ).fetchone()
            return dict(row) if row else None

    def update_session(self, session_id: str, **fields) -> bool:
        if not fields:
            return False
        sets = []
        values = []
        for k, v in fields.items():
            if k == "last_active_at":
                continue
            sets.append(f"{k} = ?")
            values.append(v)
        sets.append("last_active_at = ?")
        values.append(_now())
        values.append(session_id)
        with self._write_lock:
            self._conn.execute(
                f"UPDATE sessions SET {', '.join(sets)} WHERE id = ?",
                values,
            )
            self._conn.commit()
            return self._conn.total_changes > 0

    def close_session(self, session_id: str) -> None:
        if not self.update_session(session_id, status="closed",
                                   closed_at=_now()):
            logger.warning("close_session: session %s not found or already closed", session_id)
        self._clear_session_runtime(session_id)

    def delete_session(self, session_id: str) -> None:
        with self._write_lock:
            task_ids = [row[0] for row in self._conn.execute(
                "SELECT id FROM tasks WHERE session_id = ?", (session_id,))]
            self._conn.execute(
                "DELETE FROM context_head_blocks WHERE head_id IN "
                "(SELECT id FROM context_heads WHERE session_id = ?)", (session_id,))
            self._conn.execute(
                "DELETE FROM context_heads WHERE session_id = ?", (session_id,))
            self._conn.execute(
                "DELETE FROM context_blocks WHERE session_id = ?", (session_id,))
            self._conn.execute(
                "DELETE FROM checkpoints WHERE task_id IN "
                "(SELECT id FROM tasks WHERE session_id = ?)", (session_id,))
            self._conn.execute(
                "DELETE FROM chat_messages WHERE session_id = ?", (session_id,))
            self._conn.execute("DELETE FROM tool_calls WHERE session_id = ?", (session_id,))
            self._conn.execute("DELETE FROM llm_calls WHERE session_id = ?", (session_id,))
            self._conn.execute(
                "DELETE FROM tasks WHERE session_id = ?", (session_id,))
            self._conn.execute("DELETE FROM qa_questions WHERE session_id = ?", (session_id,))
            self._conn.execute(
                "DELETE FROM sessions WHERE id = ?", (session_id,))
            self._conn.commit()
            from core.event_bus import discard_session
            from core.tools.custom_subagent import discard_session_agents
            discard_session_agents(session_id)
            from core.round_tree import discard_round_history
            discard_session(session_id, task_ids)
            discard_round_history(session_id)
        self._clear_session_runtime(session_id)

    @staticmethod
    def _clear_session_runtime(session_id: str) -> None:
        from core.layers.logging_setup import unregister_session_log_dir
        from core.prompt_snippets import clear_session
        from core.tools.registry import ToolRegistry
        ToolRegistry().clear_secondary_session(session_id)
        clear_session(session_id)
        unregister_session_log_dir(session_id)

    def reap_closed_sessions(self, retention_days: int = 90) -> list[str]:
        """启动时懒回收：物理删除 closed_at 超过 retention_days 的 session
        （DB 级联 + log_dir 目录）。返回被回收的 session id 列表。"""
        import shutil
        from datetime import datetime, timedelta, timezone
        # 与 _now() 同一格式（ISO，字典序可比较）
        cutoff = (datetime.now(timezone.utc)
                  - timedelta(days=retention_days)).isoformat()
        rows = self._conn.execute(
            "SELECT id, log_dir FROM sessions "
            "WHERE status = 'closed' AND closed_at IS NOT NULL "
            "AND closed_at < ?", (cutoff,)).fetchall()
        for r in rows:
            self.delete_session(r["id"])
            if r["log_dir"]:
                shutil.rmtree(r["log_dir"], ignore_errors=True)
        return [r["id"] for r in rows]

    # ── Task CRUD ──
    def register_task(self, task_id: str, session_id: str, type: str,
                      parent_task_id: str | None = None,
                      tool_name: str | None = None,
                      trace_id: str | None = None,
                      obs_json: str | None = None,
                      execution_json: str | None = None,
                      head_id: str | None = None) -> None:
        now = _now()
        with self._write_lock:
            if self.is_rolled_back(task_id):
                return
            if head_id is None and session_id:
                owner = self.get_session(session_id)
                head_id = (owner or {}).get("current_head_id")
            self._conn.execute(
                "INSERT OR REPLACE INTO tasks "
                "(id, session_id, parent_task_id, type, tool_name, status, progress, "
                " trace_id, result_summary, created_at, updated_at, obs_json, execution_json, head_id) "
                "VALUES (?, ?, ?, ?, ?, 'running', 0.0, ?, NULL, ?, ?, ?, ?, ?)",
                (task_id, session_id, parent_task_id, type, tool_name,
                 trace_id, now, now, obs_json, execution_json, head_id),
            )
            self._conn.commit()

    def update_task(self, task_id: str, **fields) -> bool:
        if not fields:
            return False
        sets = []
        values = []
        for k, v in fields.items():
            sets.append(f"{k} = ?")
            values.append(v)
        sets.append("updated_at = ?")
        values.append(_now())
        values.append(task_id)
        with self._write_lock:
            if self.is_rolled_back(task_id) and fields.get("status") != "cancelled":
                return False
            cur = self._conn.execute(
                f"UPDATE tasks SET {', '.join(sets)} WHERE id = ?",
                values,
            )
            self._conn.commit()
            return cur.rowcount > 0

    def is_rolled_back(self, task_id: str | None) -> bool:
        """Durable tombstone prevents late writes after rollback, including restart."""
        with self._write_lock:
            if not task_id:
                return False
            row = self._conn.execute(
                "SELECT rollback_head_id FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return bool(row and row[0])

    def rollback_task(self, session_id: str, head_id: str, task_id: str,
                      running: bool = False) -> dict:
        """Validate and remove only the last open task; persist an idempotent tombstone."""
        with self._write_lock:
            session = self.get_session(session_id)
            if session is None:
                raise KeyError("session not found")
            if session["current_head_id"] != head_id:
                raise ValueError("rollback target changed; refresh first")
            task = self.get_task(task_id)
            if task and task.get("rollback_head_id"):
                if task["session_id"] != session_id or task["rollback_head_id"] != head_id:
                    raise ValueError("rollback target changed; refresh first")
                return {"ok": True, "removed": 0, "task_id": task_id,
                        "status": task["status"]}
            row = self._conn.execute(
                "SELECT task_id FROM chat_messages WHERE session_id = ? "
                "AND archived = 0 AND role = 'user' ORDER BY id DESC LIMIT 1",
                (session_id,)).fetchone()
            if row is None:
                return {"ok": False, "removed": 0}
            if row[0] != task_id or (task and task["type"] != "top"):
                raise ValueError("rollback target changed; refresh first")
            if task is None:
                self.register_task(task_id, session_id, "top")
            status = "cancelling" if running else (
                task["status"] if task and task["status"] in {"done", "error"} else "cancelled")
            self._conn.execute(
                "UPDATE tasks SET rollback_head_id = ?, status = ?, updated_at = ? WHERE id = ?",
                (head_id, status, _now(), task_id))
            cur = self._conn.execute(
                "DELETE FROM chat_messages WHERE session_id = ? AND task_id = ? AND archived = 0",
                (session_id, task_id))
            self._conn.execute("DELETE FROM checkpoints WHERE task_id = ?", (task_id,))
            self._conn.commit()
            return {"ok": True, "removed": cur.rowcount, "task_id": task_id, "status": status}

    def list_tasks(self, session_id: str,
                   parent_task_id: str | None = None) -> list[dict]:
        with self._write_lock:
            if parent_task_id is None:
                rows = self._conn.execute(
                    "SELECT * FROM tasks WHERE session_id = ? ORDER BY created_at",
                    (session_id,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM tasks WHERE session_id = ? AND parent_task_id = ? "
                    "ORDER BY created_at",
                    (session_id, parent_task_id),
                ).fetchall()
            return [dict(r) for r in rows]

    def get_task(self, task_id: str) -> dict | None:
        with self._write_lock:
            row = self._conn.execute(
                "SELECT * FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            return dict(row) if row else None

    def save_call_record(self, record: dict) -> None:
        """Persist sync/async diagnostics independently of executable task retention."""
        self._save_diagnostic("tool_calls", record)

    def save_llm_record(self, record: dict) -> None:
        """Persist one logical model call's metadata, duration and usage summary."""
        self._save_diagnostic("llm_calls", record)

    def _save_diagnostic(self, table: str, record: dict) -> None:
        with self._write_lock:
            sid = record.get("session_id")
            if (sid and not self.get_session(sid)) or self.is_rolled_back(record.get("parent_task_id")):
                return
            self._conn.execute(f"INSERT OR REPLACE INTO {table} VALUES (?, ?, ?, ?, ?)",
                (record["id"], sid, record.get("parent_task_id"), record["started_at"],
                 json.dumps(record, ensure_ascii=False)))
            self._conn.commit()

    def get_call_record(self, record_id: str) -> dict | None:
        with self._write_lock:
            row = self._conn.execute("SELECT record_json FROM tool_calls WHERE id = ?", (record_id,)).fetchone()
            return json.loads(row[0]) if row else None

    def list_call_records(self, session_id=None, task_id=None, background_task_id=None,
                          *, include_payload=False) -> list[dict]:
        """Query durable tool diagnostics; payloads are opt-in for evidence export."""
        return self.page_call_records(session_id, task_id, background_task_id,
                                       limit=None, include_payload=include_payload)["calls"]

    def page_call_records(self, session_id=None, task_id=None, background_task_id=None, *,
                          offset=0, limit=100, task_ids=None, include_payload=False) -> dict:
        """Page stable diagnostic summaries in SQLite without reading full payloads."""
        clauses, values = [], []
        for column, value in (("session_id", session_id), ("parent_task_id", task_id),
                              ("json_extract(record_json, '$.background_task_id')", background_task_id)):
            if value is not None:
                clauses.append(f"{column} = ?")
                values.append(value)
        if task_ids is not None:
            if not task_ids:
                return {"calls": [], "total": 0, "offset": offset, "limit": limit}
            clauses.append("parent_task_id IN (" + ",".join("?" for _ in task_ids) + ")")
            values.extend(task_ids)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        projection = "record_json" if include_payload else "json_remove(record_json, '$.arguments_json', '$.result_json')"
        with self._write_lock:
            total = self._conn.execute("SELECT COUNT(*) FROM tool_calls" + where, values).fetchone()[0]
            rows = self._conn.execute(f"SELECT {projection} FROM tool_calls{where} ORDER BY started_at, id LIMIT ? OFFSET ?",
                                      [*values, limit if limit is not None else -1, offset]).fetchall()
        return {"calls": [json.loads(row[0]) for row in rows], "total": total, "offset": offset, "limit": limit}

    def list_llm_records(self, session_id=None, task_id=None, background_task_id=None) -> list[dict]:
        """Query durable model summaries; no prompt/response bodies are stored here."""
        return self._list_diagnostics("llm_calls", session_id, task_id, background_task_id)

    def _list_diagnostics(self, table, session_id, task_id, background_task_id):
        with self._write_lock:
            rows = self._conn.execute(f"SELECT record_json FROM {table} WHERE "
                "(? IS NULL OR session_id = ?) AND (? IS NULL OR parent_task_id = ?) "
                "AND (? IS NULL OR json_extract(record_json, '$.background_task_id') = ?) "
                "ORDER BY started_at, id",
                (session_id, session_id, task_id, task_id, background_task_id, background_task_id)).fetchall()
            return [json.loads(row[0]) for row in rows]

    def append_call_event(self, task_id: str, event: dict) -> None:
        """Store call events on their parent row; rolled-back parents never resurrect."""
        with self._write_lock:
            row = self.get_task(task_id)
            if row is None or row.get("rollback_head_id"):
                return
            events = json.loads(row["progress_events_json"] or "[]")
            if any(e["event_id"] == event["event_id"] for e in events):
                return
            events.append(event)
            self._conn.execute("UPDATE tasks SET progress_events_json = ? WHERE id = ?",
                               (json.dumps(events, ensure_ascii=False), task_id))
            self._conn.commit()

    def mark_interrupted_on_startup(self) -> int:
        """Mark ALL running/queued tasks as interrupted (crash recovery).

        In-memory execution (and the input pool) is gone after process
        restart by definition. Interrupted top tasks continue via checkpoints
        inherited by the next submit in the same session.
        """
        with self._write_lock:
            cur = self._conn.execute(
                "UPDATE tasks SET status = 'interrupted' "
                "WHERE status IN ('running', 'queued', 'cancelling') AND rollback_head_id IS NULL")
            self._conn.execute(
                "UPDATE tasks SET status = 'cancelled' WHERE rollback_head_id IS NOT NULL "
                "AND status = 'cancelling'")
            self._conn.execute("UPDATE qa_questions SET status = 'interrupted', updated_at = ? WHERE status = 'pending'",
                               (_now(),))
            # A restart does not reveal when an interrupted call actually stopped.
            # Keep finish/duration unknown and never restore executable async jobs.
            interrupted_at = time.time()
            for table in ("tool_calls", "llm_calls"):
                rows = self._conn.execute(f"SELECT id, record_json FROM {table} WHERE "
                    "json_extract(record_json, '$.status') IN ('running', 'queued', 'cancelling')").fetchall()
                for row in rows:
                    record = json.loads(row["record_json"])
                    record.update(status="interrupted", interrupted_at=interrupted_at,
                                  error="process restarted before call completion was recorded")
                    self._conn.execute(f"UPDATE {table} SET record_json = ? WHERE id = ?",
                        (json.dumps(record, ensure_ascii=False), row["id"]))
            self._conn.commit()
            return cur.rowcount

    # Web QA uses its own rows; answers never become ordinary chat messages.
    def get_llm_role(self, session_id: str) -> str:
        with self._write_lock:
            row = self._conn.execute("SELECT llm_role FROM sessions WHERE id = ?", (session_id,)).fetchone()
            if row is None:
                raise KeyError("session not found")
            return row["llm_role"] or ""

    def set_llm_role(self, session_id: str, role: str) -> dict:
        value = "" if role == "default" else str(role or "").strip()
        with self._write_lock, self._conn:
            if self._conn.execute("UPDATE sessions SET llm_role = ? WHERE id = ?",
                                  (value, session_id)).rowcount != 1:
                raise KeyError("session not found")
        return {"role": value, "effective": "next_l1_request"}

    def get_qa_config(self, session_id: str) -> dict:
        with self._write_lock:
            row = self._conn.execute("SELECT qa_enabled, qa_timeout FROM sessions WHERE id = ?",
                                     (session_id,)).fetchone()
            if row is None:
                raise KeyError("session not found")
            return {"enabled": bool(row["qa_enabled"]), "timeout": row["qa_timeout"]}

    def set_qa_config(self, session_id: str, enabled: bool, timeout: float = 300) -> dict:
        from core.task_runner import validate_timeout
        cap = validate_timeout(timeout)
        if not isinstance(enabled, bool) or cap is None:
            raise ValueError("enabled must be boolean and timeout must be positive")
        with self._write_lock, self._conn:
            if self._conn.execute("UPDATE sessions SET qa_enabled = ?, qa_timeout = ? WHERE id = ?",
                                  (int(enabled), cap, session_id)).rowcount != 1:
                raise KeyError("session not found")
            return {"enabled": enabled, "timeout": cap}

    def create_qa_question(self, session_id: str, task_id: str, identity: dict,
                           question: str, timeout: float, *, publication_approval: bool = False) -> dict:
        import time
        from core.task_runner import validate_timeout
        cap = validate_timeout(timeout)
        if cap is None or not isinstance(question, str) or not question.strip():
            raise ValueError("question must not be empty; timeout must be positive")
        if identity.get("layer") not in {"L1", "L2", "L3", "l1", "l2", "l3", "l0_5_1"} or not identity.get("tool_call_id"):
            raise ValueError("QA requires layer and tool_call_id")
        with self._write_lock, self._conn:
            if not self.get_qa_config(session_id)["enabled"] and not publication_approval:
                raise ValueError("Web ask_user is disabled for this session")
            task = self.get_task(task_id)
            if not task or task["session_id"] != session_id or task["status"] != "running":
                raise ValueError("QA requires a running task in the source session")
            qid, now = uuid.uuid4().hex, _now()
            self._conn.execute("""INSERT INTO qa_questions
                (id, session_id, task_id, head_id, head_name, layer, tool_call_id,
                 question, created_at, updated_at, expires_at, kind)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (qid, session_id, task_id, identity.get("head_id"), identity.get("head_name"),
                 identity["layer"], identity["tool_call_id"], question, now, now, time.time() + cap,
                 "publication_approval" if publication_approval else "question"))
            return self.get_qa_question(session_id, qid)

    def get_qa_question(self, session_id: str, question_id: str) -> dict | None:
        with self._write_lock:
            row = self._conn.execute("SELECT * FROM qa_questions WHERE id = ? AND session_id = ?",
                                     (question_id, session_id)).fetchone()
            return dict(row) if row else None

    def list_qa_questions(self, session_id: str) -> list[dict]:
        with self._write_lock:
            return [dict(row) for row in self._conn.execute(
                "SELECT * FROM qa_questions WHERE session_id = ? ORDER BY created_at, id", (session_id,))]

    def finish_qa_question(self, session_id: str, question_id: str, status: str,
                           answer: str | None = None) -> bool:
        """CAS pending -> terminal; answer rejects late, duplicate and wrong-session writes."""
        import time
        if status not in {"answered", "timed_out", "cancelled", "paused", "interrupted"}:
            raise ValueError("invalid QA terminal status")
        if status == "answered" and (not isinstance(answer, str) or not answer.strip()):
            raise ValueError("answer must not be empty")
        with self._write_lock, self._conn:
            row = self.get_qa_question(session_id, question_id)
            if row is None or row["status"] != "pending":
                return False
            if status == "answered":
                from core.checkpoint import CancelSignal, SuspendSignal, pause_controller
                try:
                    pause_controller.check(row["task_id"])
                except CancelSignal:
                    status = "cancelled"
                except SuspendSignal:
                    status = "paused"
                task = self.get_task(row["task_id"])
                if status == "answered" and (not task or task["status"] != "running"):
                    status = "interrupted"
                if status != "answered":
                    self._conn.execute("UPDATE qa_questions SET status = ?, updated_at = ? WHERE id = ? AND status = 'pending'",
                                       (status, _now(), question_id))
                    return False
            if status == "answered" and time.time() >= row["expires_at"]:
                self._conn.execute("UPDATE qa_questions SET status = 'timed_out', updated_at = ? WHERE id = ? AND status = 'pending'",
                                   (_now(), question_id))
                return False
            return self._conn.execute(
                "UPDATE qa_questions SET status = ?, answer = ?, updated_at = ? "
                "WHERE id = ? AND session_id = ? AND status = 'pending'",
                (status, answer if status == "answered" else None, _now(), question_id, session_id),
            ).rowcount == 1

    def _consume_queued_inputs(self, session_id: str, task_id: str,
                               head_id: str, input_ids: list[str]) -> list[dict]:
        """Atomically adopt queued user rows and retain source IDs as superseded aliases.

        Reinsert at the request boundary, after the preceding assistant/tool rows;
        keep original creation time and source input ID. The owning top task then
        controls persistence, recovery and rollback of the supplementary messages.
        """
        with self._write_lock:
            session = self.get_session(session_id)
            task = self.get_task(task_id)
            if (not session or session["current_head_id"] != head_id or not task
                    or task["session_id"] != session_id or task["status"] != "running"
                    or self.is_rolled_back(task_id)):
                raise ValueError("input owner changed before consumption")
            messages = []
            with self._conn:
                for source in input_ids:
                    alias = self.get_task(source)
                    if alias:
                        if alias["status"] == "superseded" and alias["parent_task_id"] == task_id:
                            continue
                        raise ValueError("queued input already belongs to another task")
                    rows = self._conn.execute(
                        "SELECT * FROM chat_messages WHERE session_id = ? AND task_id = ? "
                        "AND role = 'user' AND archived = 0 ORDER BY id", (session_id, source)).fetchall()
                    if len(rows) != 1:
                        raise ValueError("queued input message missing or ambiguous")
                    row = dict(rows[0])
                    extra = parse_message_extra(row)
                    extra["input_task_id"] = source
                    # Insert before deleting: AUTOINCREMENT/order also remains correct for a sole row.
                    self._conn.execute(
                        "INSERT INTO chat_messages (session_id, task_id, role, content, extra, created_at) "
                        "VALUES (?, ?, 'user', ?, ?, ?)",
                        (session_id, task_id, row["content"], json.dumps(extra), row["created_at"]))
                    self._conn.execute("DELETE FROM chat_messages WHERE id = ?", (row["id"],))
                    self._conn.execute(
                        "INSERT INTO tasks (id, session_id, parent_task_id, type, status, "
                        "result_summary, created_at, updated_at) VALUES (?, ?, ?, 'top', 'superseded', ?, ?, ?)",
                        (source, session_id, task_id, "Input consumed by " + task_id, row["created_at"], _now()))
                    messages.append({"role": "user", "content": row["content"]})
            return messages

    def _has_live_top_task(self, session_id: str) -> bool:
        """Shared persisted/compaction busy predicate; caller holds the store lock."""
        return session_id in self._compacting or self._conn.execute(
            "SELECT 1 FROM tasks WHERE session_id = ? AND type = 'top' "
            "AND status IN ('running', 'cancelling', 'paused', 'failed_resumable', 'interrupted') LIMIT 1",
            (session_id,)).fetchone() is not None

    def is_workspace_dirty(self, session_id: str, pool=None) -> bool:
        """工作区脏判定：该 session 正在压缩、InputPool 还有 queued，或 tasks 表存在
        type='top' 且 status ∈ {running, paused, failed_resumable, interrupted}。
        只保护 L1 顶层任务（子任务 type≠top 不计）。pool 可注入（测试），
        None 时取全局单例。"""
        with self._write_lock:
            if self._has_live_top_task(session_id):
                return True
            if pool is None:
                from core.input_pool import get_input_pool
                pool = get_input_pool()
            return bool(pool.list_queued(session_id))

    @contextmanager
    def compact_scope(self, session_id: str):
        """原子封口并标记压缩中；等待 LLM 不持锁，finally 解除切头保护。"""
        with self._write_lock:
            self.cut(session_id)
            self._compacting.add(session_id)
        try:
            yield
        finally:
            with self._write_lock:
                self._compacting.discard(session_id)

    # ── Context blocks ──
    def cut(self, session_id: str, name: str | None = None,
            exclude_task_id: str | None = None) -> dict | None:
        """封口当前头 open 节点为 kind=full 块（接到该头排列末尾），
        返回新块元数据 dict；open 为空返回 None（成功空操作）。
        open = 该 session archived=0 的 chat_messages 行（id 升序），
        只属于当前头。建块：open 行全列序列化进 messages_json
        （数组序 = id 升序）→ DELETE 这批 open 行（消息移入块内）。
        exclude_task_id：该任务的 open 行不封口、留在 chat_messages
        （submit 执行时切头用——当前任务 user 行随翻转归新头 open）。
        未知 session → HeadsError（写原语不适用读取方法的静默风格）。
        脏工作区 / open 内含活 top task_id → WorkspaceDirty。
        superseded 前驱已结束，可随恢复任务完成后一起封口。"""
        with self._write_lock:
            row = self._conn.execute(
                "SELECT current_head_id FROM sessions WHERE id = ?",
                (session_id,)).fetchone()
            if row is None:
                raise HeadsError(f"unknown session {session_id}")
            head_id = row["current_head_id"]
            from core.input_pool import get_input_pool
            pool = get_input_pool()
            # The service holds store/pool locks across execution-time head switching.
            # Ordinary cut keeps its existing public dirty-workspace predicate.
            switching = exclude_task_id is not None and any(
                it["session_id"] == session_id and it["task_id"] == exclude_task_id
                and it["status"] == "running" for it in getattr(pool, "_items", {}).values())
            if self.is_workspace_dirty(session_id) and not (
                    switching and not self._has_live_top_task(session_id)):
                raise WorkspaceDirty(f"session {session_id} workspace is dirty")
            queued = {it["task_id"] for it in pool.list_queued(session_id)} if switching else set()
            excluded = queued | ({exclude_task_id} if exclude_task_id else set())
            msgs = [m for m in self._conn.execute(
                "SELECT * FROM chat_messages WHERE session_id = ? "
                "AND archived = 0 ORDER BY id", (session_id,)).fetchall()
                if m["task_id"] not in excluded]
            for m in msgs:
                if m["task_id"] is None:
                    continue
                task = self.get_task(m["task_id"])
                if (task is not None and task["type"] == "top"
                        and task["status"] not in (
                            "done", "error", "cancelled", "superseded")):
                    raise WorkspaceDirty(
                        f"open node has live top task {m['task_id']}")
            if not msgs:
                return None
            block_id = uuid.uuid4().hex[:12]
            now = _now()
            block_name = name or "块 " + datetime.now().strftime("%Y-%m-%d %H:%M")
            messages_json = json.dumps(
                [dict(m) for m in msgs], ensure_ascii=False)
            self._conn.execute(
                "INSERT INTO context_blocks "
                "(id, session_id, kind, name, messages_json, created_at) "
                "VALUES (?, ?, 'full', ?, ?, ?)",
                (block_id, session_id, block_name, messages_json, now),
            )
            self._conn.executemany(
                "DELETE FROM chat_messages WHERE id = ?",
                [(m["id"],) for m in msgs],
            )
            next_seq = self._conn.execute(
                "SELECT COALESCE(MAX(seq) + 1, 0) FROM context_head_blocks "
                "WHERE head_id = ?", (head_id,)).fetchone()[0]
            self._conn.execute(
                "INSERT INTO context_head_blocks (head_id, block_id, seq) "
                "VALUES (?, ?, ?)",
                (head_id, block_id, next_seq),
            )
            self._conn.commit()
        return {"id": block_id, "session_id": session_id, "kind": "full",
                "name": block_name, "description": "",
                "messages_json": messages_json, "summary_text": "",
                "created_at": now}

    @staticmethod
    def _block_messages(row: sqlite3.Row) -> list[dict]:
        """解析块行 messages_json 为消息 dict 列表（kind=summary 为 []）。"""
        return json.loads(row["messages_json"])

    def _fuse_blocks(self, session_id: str,
                     block_ids: list[str]) -> list[dict]:
        """融合基座（内部函数，非公开原语）：选中 summary 块逐块复制
        （新 id，name/description/summary_text 照抄，保持相对顺序，排在
        融合块前）；选中 full 块融合成一个大 full 块（messages_json =
        各源块消息数组按 block_ids 参数序、块内数组序拼接，纯 JSON 层
        复制，不碰 chat_messages）。源块一律不动。空选择 → 空列表。
        融合块默认名 `融合 {本地 YYYY-MM-DD HH:MM}`。
        须在外层 _write_lock 内调用。"""
        if not block_ids:
            return []
        marks = ",".join("?" * len(block_ids))
        rows = {r["id"]: r for r in self._conn.execute(
            f"SELECT * FROM context_blocks WHERE id IN ({marks})",
            block_ids)}
        now = _now()
        new_blocks: list[dict] = []
        fused_msgs: list[dict] = []
        has_full = False
        for bid in block_ids:
            r = rows[bid]
            if r["kind"] == "summary":
                copy_id = uuid.uuid4().hex[:12]
                self._conn.execute(
                    "INSERT INTO context_blocks "
                    "(id, session_id, kind, name, description, summary_text, "
                    "created_at) VALUES (?, ?, 'summary', ?, ?, ?, ?)",
                    (copy_id, session_id, r["name"], r["description"],
                     r["summary_text"], now),
                )
                new_blocks.append({
                    "id": copy_id, "session_id": session_id,
                    "kind": "summary", "name": r["name"],
                    "description": r["description"],
                    "messages_json": "[]",
                    "summary_text": r["summary_text"], "created_at": now})
            else:
                has_full = True
                fused_msgs.extend(self._block_messages(r))
        if has_full:
            fused_id = uuid.uuid4().hex[:12]
            fused_name = "融合 " + datetime.now().strftime("%Y-%m-%d %H:%M")
            fused_json = json.dumps(fused_msgs, ensure_ascii=False)
            self._conn.execute(
                "INSERT INTO context_blocks "
                "(id, session_id, kind, name, messages_json, created_at) "
                "VALUES (?, ?, 'full', ?, ?, ?)",
                (fused_id, session_id, fused_name, fused_json, now),
            )
            new_blocks.append({
                "id": fused_id, "session_id": session_id, "kind": "full",
                "name": fused_name, "description": "",
                "messages_json": fused_json, "summary_text": "",
                "created_at": now})
        return new_blocks

    # ── Context heads ──
    def create_head(self, session_id: str, name: str,
                    block_ids: list[str] | None = None) -> dict:
        """拉新头并切换：auto-cut 封 open（块落旧当前头排列）→ 选定基座块
        （None=切完后当前头完整排列；给出=本 session 已有块、按参数顺序
        去重、空列表=无基座空白头；未知/他 session 块 → HeadsError）→
        `_fuse_blocks` 产新头排列 → 插新头（open 天然为空）→ 翻转
        current_head_id → reset_round_history(session_id)。
        name 空 → HeadsError；未知 session → HeadsError；脏 → WorkspaceDirty。
        返回新头元数据 dict（含 blocks 列表）。"""
        if not name:
            raise HeadsError("head name must not be empty")
        self.cut(session_id)
        with self._write_lock:
            if self.is_workspace_dirty(session_id):
                raise WorkspaceDirty(f"session {session_id} workspace is dirty")
            row = self._conn.execute(
                "SELECT current_head_id FROM sessions WHERE id = ?",
                (session_id,)).fetchone()
            if row is None:
                raise HeadsError(f"unknown session {session_id}")
            old_head_id = row["current_head_id"]
            if block_ids is None:
                selected = [r["block_id"] for r in self._conn.execute(
                    "SELECT block_id FROM context_head_blocks "
                    "WHERE head_id = ? ORDER BY seq", (old_head_id,))]
            else:
                selected = list(dict.fromkeys(block_ids))
            if selected:
                marks = ",".join("?" * len(selected))
                found = {r["id"] for r in self._conn.execute(
                    f"SELECT id FROM context_blocks WHERE session_id = ? "
                    f"AND id IN ({marks})", [session_id, *selected])}
                unknown = [b for b in selected if b not in found]
                if unknown:
                    raise HeadsError(
                        f"unknown block ids for session {session_id}: "
                        f"{unknown}")
            new_blocks = self._fuse_blocks(session_id, selected)
            head_id = self._insert_head(session_id, name)
            self._conn.executemany(
                "INSERT INTO context_head_blocks (head_id, block_id, seq) "
                "VALUES (?, ?, ?)",
                [(head_id, b["id"], seq)
                 for seq, b in enumerate(new_blocks)],
            )
            self._conn.execute(
                "UPDATE sessions SET current_head_id = ? WHERE id = ?",
                (head_id, session_id))
            self._conn.commit()
        from core.round_tree import reset_round_history
        reset_round_history(session_id)
        head = dict(self._conn.execute(
            "SELECT * FROM context_heads WHERE id = ?",
            (head_id,)).fetchone())
        head["blocks"] = new_blocks
        return head

    def arrange_head(self, session_id: str, head_id: str,
                     block_ids: list[str],
                     name: str | None = None) -> dict:
        """重组头排列，两分支。
        head_id ≠ 当前头（原位重排）：block_ids 全部为本 session 已有
        sealed 块且无重复（重复/未知/跨 session → HeadsError；空列表合法
        = 清空排列），块 id 原样覆盖式写入该头 context_head_blocks
        （seq 从 0 按参数序），直接引用共享、不复制不融合；不 reset
        RoundTree，不动 current_head_id。返回
        {"head_id": head_id, "created_new_head": False}。
        head_id = 当前头（特殊 create_head，产全新头实体）：name 显式传
        空串/纯空白 → HeadsError（校验在 auto-cut 前，与 create_head 空
        name 拒绝一致）；name=None → 默认名 `{旧头名} (重排)`。cut
        auto-cut（封口块落旧当前头排列，空则 no-op）→ block_ids 校验
        同上（严格拒绝重复，与 create_head 去重语义不同）→ _fuse_blocks
        → 插新头（open 天然为空）→ 翻转 current_head_id →
        reset_round_history(session_id)；旧头完整保留。注意：block_ids
        校验失败（重复/未知/跨 session）发生在 auto-cut 之后，被拒的
        调用仍会把 open 封口成块落旧头（与 create_head 同模式）。
        返回 {"head_id": 新头 id, "created_new_head": True,
        "name": 新头名, "blocks": 新头排列块 dict 列表}。
        公共前置：未知 session → HeadsError；未知/跨 session 头 →
        HeadsError；脏 → WorkspaceDirty。"""
        row = self._conn.execute(
            "SELECT current_head_id FROM sessions WHERE id = ?",
            (session_id,)).fetchone()
        if row is None:
            raise HeadsError(f"unknown session {session_id}")
        is_current = head_id == row["current_head_id"]
        if is_current:
            if name is not None and name.strip() == "":
                raise HeadsError("head name must not be empty")
            self.cut(session_id)
        with self._write_lock:
            hrow = self._conn.execute(
                "SELECT session_id, name FROM context_heads WHERE id = ?",
                (head_id,)).fetchone()
            if hrow is None or hrow["session_id"] != session_id:
                raise HeadsError(
                    f"unknown head {head_id} for session {session_id}")
            if self.is_workspace_dirty(session_id):
                raise WorkspaceDirty(
                    f"session {session_id} workspace is dirty")
            if len(set(block_ids)) != len(block_ids):
                raise HeadsError(f"duplicate block ids: {block_ids}")
            if block_ids:
                marks = ",".join("?" * len(block_ids))
                found = {r["id"] for r in self._conn.execute(
                    f"SELECT id FROM context_blocks WHERE session_id = ? "
                    f"AND id IN ({marks})", [session_id, *block_ids])}
                unknown = [b for b in block_ids if b not in found]
                if unknown:
                    raise HeadsError(
                        f"unknown block ids for session {session_id}: "
                        f"{unknown}")
            if not is_current:
                self._conn.execute(
                    "DELETE FROM context_head_blocks WHERE head_id = ?",
                    (head_id,))
                self._conn.executemany(
                    "INSERT INTO context_head_blocks (head_id, block_id, seq) "
                    "VALUES (?, ?, ?)",
                    [(head_id, bid, seq)
                     for seq, bid in enumerate(block_ids)])
                self._conn.commit()
                return {"head_id": head_id, "created_new_head": False}
            new_blocks = self._fuse_blocks(session_id, block_ids)
            new_name = (name if name is not None
                        else f"{hrow['name']} (重排)")
            new_head_id = self._insert_head(session_id, new_name)
            self._conn.executemany(
                "INSERT INTO context_head_blocks (head_id, block_id, seq) "
                "VALUES (?, ?, ?)",
                [(new_head_id, b["id"], seq)
                 for seq, b in enumerate(new_blocks)])
            self._conn.execute(
                "UPDATE sessions SET current_head_id = ? WHERE id = ?",
                (new_head_id, session_id))
            self._conn.commit()
        from core.round_tree import reset_round_history
        reset_round_history(session_id)
        return {"head_id": new_head_id, "created_new_head": True,
                "name": new_name, "blocks": new_blocks}

    def delete_head(self, session_id: str, head_id: str) -> None:
        """删除头（当前头除外）：删 context_heads 行 + 该头
        context_head_blocks 引用；不删块本体（可能被别头引用，块无 GC）；
        不碰 chat_messages（非当前头无 open，open 只属于当前头，无孤儿
        消息概念）。不 reset RoundTree。
        公共前置：未知 session → HeadsError；未知/跨 session 头 →
        HeadsError；脏 → WorkspaceDirty；head_id 为当前头 → HeadsError
        （先切走）。"""
        with self._write_lock:
            row = self._conn.execute(
                "SELECT current_head_id FROM sessions WHERE id = ?",
                (session_id,)).fetchone()
            if row is None:
                raise HeadsError(f"unknown session {session_id}")
            hrow = self._conn.execute(
                "SELECT session_id FROM context_heads WHERE id = ?",
                (head_id,)).fetchone()
            if hrow is None or hrow["session_id"] != session_id:
                raise HeadsError(
                    f"unknown head {head_id} for session {session_id}")
            if self.is_workspace_dirty(session_id):
                raise WorkspaceDirty(
                    f"session {session_id} workspace is dirty")
            if head_id == row["current_head_id"]:
                raise HeadsError(
                    f"cannot delete current head {head_id}")
            self._conn.execute(
                "DELETE FROM context_head_blocks WHERE head_id = ?",
                (head_id,))
            self._conn.execute(
                "DELETE FROM context_heads WHERE id = ?", (head_id,))
            self._conn.commit()

    def delete_block(self, session_id: str, block_id: str) -> dict:
        """删除 sealed 块：从所有引用它的头的 context_head_blocks 移除
        引用（共享语义下可多头），删 context_blocks 行——成员消息自包含
        在块行 messages_json 内，随之消失（不碰 chat_messages，无残留
        无复活）。不 reset RoundTree。
        返回 {"affected_heads": [{"id", "name", "removed": True,
        "now_empty": bool}, ...]}——now_empty = 移除后该头排列为空
        （告警语义：头不失效，open 继续可写）；无头引用（孤儿块）→
        空列表。
        公共前置：未知 session → HeadsError；未知/跨 session 块 →
        HeadsError；脏 → WorkspaceDirty。"""
        with self._write_lock:
            row = self._conn.execute(
                "SELECT 1 FROM sessions WHERE id = ?",
                (session_id,)).fetchone()
            if row is None:
                raise HeadsError(f"unknown session {session_id}")
            brow = self._conn.execute(
                "SELECT session_id FROM context_blocks WHERE id = ?",
                (block_id,)).fetchone()
            if brow is None or brow["session_id"] != session_id:
                raise HeadsError(
                    f"unknown block {block_id} for session {session_id}")
            if self.is_workspace_dirty(session_id):
                raise WorkspaceDirty(
                    f"session {session_id} workspace is dirty")
            heads = self._conn.execute(
                "SELECT h.id, h.name FROM context_head_blocks hb "
                "JOIN context_heads h ON h.id = hb.head_id "
                "WHERE hb.block_id = ? ORDER BY h.created_at, h.id",
                (block_id,)).fetchall()
            self._conn.execute(
                "DELETE FROM context_head_blocks WHERE block_id = ?",
                (block_id,))
            self._conn.execute(
                "DELETE FROM context_blocks WHERE id = ?", (block_id,))
            affected = []
            for h in heads:
                remaining = self._conn.execute(
                    "SELECT 1 FROM context_head_blocks WHERE head_id = ? "
                    "LIMIT 1", (h["id"],)).fetchone()
                affected.append({"id": h["id"], "name": h["name"],
                                 "removed": True,
                                 "now_empty": remaining is None})
            self._conn.commit()
        return {"affected_heads": affected}

    def update_block_meta(self, session_id: str, block_id: str,
                          name: str | None = None,
                          description: str | None = None) -> dict:
        """PATCH 块元信息：None 字段不动；name 空串/纯空白 → HeadsError
        （与 create_head/arrange 空名拒绝一致）；description 空串合法
        （清空）。豁免脏门（改元信息不碰 L1 内容，spec 决策）。
        未知 session/块、跨 session 块 → HeadsError。
        返回更新后的块行 dict。"""
        if name is not None and name.strip() == "":
            raise HeadsError("block name must not be empty")
        with self._write_lock:
            row = self._conn.execute(
                "SELECT 1 FROM sessions WHERE id = ?",
                (session_id,)).fetchone()
            if row is None:
                raise HeadsError(f"unknown session {session_id}")
            brow = self._conn.execute(
                "SELECT session_id FROM context_blocks WHERE id = ?",
                (block_id,)).fetchone()
            if brow is None or brow["session_id"] != session_id:
                raise HeadsError(
                    f"unknown block {block_id} for session {session_id}")
            sets, values = [], []
            if name is not None:
                sets.append("name = ?")
                values.append(name)
            if description is not None:
                sets.append("description = ?")
                values.append(description)
            if sets:
                values.append(block_id)
                self._conn.execute(
                    f"UPDATE context_blocks SET {', '.join(sets)} "
                    "WHERE id = ?", values)
                self._conn.commit()
            return dict(self._conn.execute(
                "SELECT * FROM context_blocks WHERE id = ?",
                (block_id,)).fetchone())

    def list_heads(self, session_id: str) -> dict:
        """头列表（只读，无脏门）：{"current_id": ..., "heads": [{"id",
        "name", "block_ids"（按 seq 序）, "open_count", "empty"（排列为
        空）}]}，头按 created_at, id 序。open 只属于当前头：当前头
        open_count = 该 session archived=0 的 chat_messages 行数，
        其余头恒 0。
        未知 session → {"current_id": None, "heads": []}（读取方法
        静默风格）。"""
        with self._write_lock:
            row = self._conn.execute(
                "SELECT current_head_id FROM sessions WHERE id = ?",
                (session_id,)).fetchone()
            if row is None:
                return {"current_id": None, "heads": []}
            current_id = row["current_head_id"]
            open_count = self._conn.execute(
                "SELECT COUNT(*) FROM chat_messages "
                "WHERE session_id = ? AND archived = 0",
                (session_id,)).fetchone()[0]
            heads = []
            for h in self._conn.execute(
                    "SELECT id, name FROM context_heads WHERE session_id = ? "
                    "ORDER BY created_at, id", (session_id,)):
                block_ids = [r["block_id"] for r in self._conn.execute(
                    "SELECT block_id FROM context_head_blocks "
                    "WHERE head_id = ? ORDER BY seq", (h["id"],))]
                heads.append({"id": h["id"], "name": h["name"],
                              "block_ids": block_ids,
                              "open_count": (open_count
                                             if h["id"] == current_id else 0),
                              "empty": not block_ids})
            return {"current_id": current_id, "heads": heads}

    def list_blocks(self, session_id: str) -> list[dict]:
        """session 全量块列表（只读，无脏门，按 created_at, id 序）。
        每块 {"id", "kind", "name", "description",
        "referenced_by": 0..N 头 {"id", "name"}（按头 created_at 序）,
        "message_count"（= len(messages_json)，summary 块恒 0）,
        "char_count"（口径：full = 块内消息 content 总长，summary
        = len(summary_text)）, "preview"（kind=summary 时 summary_text
        前 200 字，full 恒 ''）, "created_at"}。"""
        with self._write_lock:
            blocks = []
            for b in self._conn.execute(
                    "SELECT * FROM context_blocks WHERE session_id = ? "
                    "ORDER BY created_at, id", (session_id,)):
                referenced_by = [{"id": r["id"], "name": r["name"]}
                                 for r in self._conn.execute(
                        "SELECT h.id, h.name FROM context_head_blocks hb "
                        "JOIN context_heads h ON h.id = hb.head_id "
                        "WHERE hb.block_id = ? ORDER BY h.created_at, h.id",
                        (b["id"],))]
                msgs = self._block_messages(b)
                if b["kind"] == "summary":
                    char_count = len(b["summary_text"])
                    preview = b["summary_text"][:200]
                else:
                    char_count = sum(len(m["content"]) for m in msgs)
                    preview = ""
                blocks.append({
                    "id": b["id"], "kind": b["kind"], "name": b["name"],
                    "description": b["description"],
                    "referenced_by": referenced_by,
                    "message_count": len(msgs),
                    "char_count": char_count, "preview": preview,
                    "created_at": b["created_at"]})
            return blocks

    def _current_head_blocks(self, session_id: str) -> list[dict]:
        """当前头排列块行（seq 升序）：id/kind/name/summary_text/
        messages_json。内部用（TaskService._compact_session 读排列算
        prev_summary/待压全文）。未知 session → []（读取方法静默风格）。"""
        with self._write_lock:
            row = self._conn.execute(
                "SELECT current_head_id FROM sessions WHERE id = ?",
                (session_id,)).fetchone()
            if row is None:
                return []
            return [dict(r) for r in self._conn.execute(
                "SELECT b.id, b.kind, b.name, b.summary_text, b.messages_json "
                "FROM context_head_blocks hb "
                "JOIN context_blocks b ON b.id = hb.block_id "
                "WHERE hb.head_id = ? ORDER BY hb.seq",
                (row["current_head_id"],))]

    def _write_compact_summary(self, session_id: str,
                               summary_text: str) -> dict:
        """头级 compact 写回（内部用：TaskService._compact_session 成功
        路径，调用方保证 compact 已成功）：建 kind=summary 独立一等块
        （默认名 `摘要 {YYYY-MM-DD HH:MM}`，messages_json='[]'），当前头
        排列原位覆盖为仅该块——不产新头实体、不 reset RoundTree；被压
        full 块不删（别头引用不受影响）。未知 session → HeadsError。"""
        with self._write_lock:
            row = self._conn.execute(
                "SELECT current_head_id FROM sessions WHERE id = ?",
                (session_id,)).fetchone()
            if row is None:
                raise HeadsError(f"unknown session {session_id}")
            head_id = row["current_head_id"]
            block_id = uuid.uuid4().hex[:12]
            now = _now()
            block_name = "摘要 " + datetime.now().strftime("%Y-%m-%d %H:%M")
            self._conn.execute(
                "INSERT INTO context_blocks "
                "(id, session_id, kind, name, summary_text, created_at) "
                "VALUES (?, ?, 'summary', ?, ?, ?)",
                (block_id, session_id, block_name, summary_text, now),
            )
            self._conn.execute(
                "DELETE FROM context_head_blocks WHERE head_id = ?",
                (head_id,))
            self._conn.execute(
                "INSERT INTO context_head_blocks (head_id, block_id, seq) "
                "VALUES (?, ?, 0)",
                (head_id, block_id),
            )
            self._conn.commit()
        return {"id": block_id, "session_id": session_id, "kind": "summary",
                "name": block_name, "description": "",
                "messages_json": "[]", "summary_text": summary_text,
                "created_at": now}

    def assemble_l1_context(self, session_id: str,
                            head_id: str | None = None
                            ) -> tuple[str, list[dict]]:
        """组装目标头 L1 上下文，返回 (summary, messages) 原始行。
        head_id None → current_head_id；显式给出供预览（GET messages
        ?head_id=）。summary = 排列内 summary 块 summary_text 按 seq 序
        \\n\\n 拼接（无则空串；[此前对话摘要] 前缀由调用方加）。
        messages = 排列内 full 块 messages_json 按 seq 序展开 + open
        节点（chat_messages archived=0 行 id 升序；目标非当前头时不含
        open——open 只属于当前头）。archived=1 且未进任何块的旧行不进。
        未知 session → ("", [])（读取方法静默风格）；显式 head_id
        未知/跨 session → HeadsError。"""
        with self._write_lock:
            row = self._conn.execute(
                "SELECT current_head_id FROM sessions WHERE id = ?",
                (session_id,)).fetchone()
            if row is None:
                return "", []
            current_id = row["current_head_id"]
            target = head_id if head_id is not None else current_id
            if head_id is not None:
                hrow = self._conn.execute(
                    "SELECT session_id FROM context_heads WHERE id = ?",
                    (head_id,)).fetchone()
                if hrow is None or hrow["session_id"] != session_id:
                    raise HeadsError(
                        f"unknown head {head_id} for session {session_id}")
            summaries: list[str] = []
            messages: list[dict] = []
            for r in self._conn.execute(
                    "SELECT b.kind, b.summary_text, b.messages_json "
                    "FROM context_head_blocks hb "
                    "JOIN context_blocks b ON b.id = hb.block_id "
                    "WHERE hb.head_id = ? ORDER BY hb.seq", (target,)):
                if r["kind"] == "summary":
                    if r["summary_text"]:
                        summaries.append(r["summary_text"])
                else:
                    messages.extend(json.loads(r["messages_json"]))
            if target == current_id:
                messages.extend(self.get_messages(session_id, active_only=True))
            return "\n\n".join(summaries), messages

    def _set_current_head(self, session_id: str, head_id: str) -> None:
        """翻转 current_head_id（内部用：submit 执行时切头；调用方负责
        校验/封口/reset_round_history）。"""
        with self._write_lock:
            if session_id in self._compacting:
                raise WorkspaceDirty("正在压缩，暂时不能切换头")
            self._conn.execute(
                "UPDATE sessions SET current_head_id = ? WHERE id = ?",
                (head_id, session_id))
            self._conn.commit()

    # ── Checkpoint CRUD ──
    def put_checkpoint(self, task_id: str, step_key: str, layer: str,
                       result: dict) -> None:
        with self._write_lock:
            if self.is_rolled_back(task_id):
                return
            self._conn.execute(
                "INSERT OR REPLACE INTO checkpoints "
                "(task_id, step_key, layer, result_json, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (task_id, step_key, layer,
                 json.dumps(result, ensure_ascii=False), _now()),
            )
            self._conn.commit()

    def get_checkpoint(self, task_id: str, step_key: str) -> dict | None:
        with self._write_lock:
            row = self._conn.execute(
                "SELECT result_json FROM checkpoints WHERE task_id = ? AND step_key = ?",
                (task_id, step_key),
            ).fetchone()
            if row is None:
                return None
            return json.loads(row["result_json"])

    def delete_checkpoints(self, task_id: str) -> None:
        with self._write_lock:
            self._conn.execute(
                "DELETE FROM checkpoints WHERE task_id = ?", (task_id,))
            self._conn.commit()

    def transfer_checkpoints(self, from_task_id: str, to_task_id: str) -> int:
        """Move all checkpoints from one task to another. Returns rows moved."""
        with self._write_lock:
            if self.is_rolled_back(from_task_id) or self.is_rolled_back(to_task_id):
                return 0
            cur = self._conn.execute(
                "UPDATE checkpoints SET task_id = ? WHERE task_id = ?",
                (to_task_id, from_task_id))
            self._conn.commit()
            return cur.rowcount

    # ── Chat messages ──
    def add_message(self, session_id: str, role: str, content: str,
                    task_id: str | None = None,
                    reasoning: str | None = None,
                    extra: str | None = None,
                    partial: bool = False) -> int:
        """写入聊天消息，返回行 id（供流式草稿后续 update_message）。

        reasoning: assistant 思维链原文；extra: JSON 元数据（assistant 的
        tool_calls 列表 / tool 行的 tool_call_id+name）；partial=True 表示
        流式进行中草稿，完成时 update_message(partial=False)。
        """
        with self._write_lock:
            if self.is_rolled_back(task_id):
                return 0
            cur = self._conn.execute(
                "INSERT INTO chat_messages "
                "(session_id, task_id, role, content, reasoning, extra, "
                "partial, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (session_id, task_id, role, content, reasoning, extra,
                 1 if partial else 0, _now()),
            )
            self._conn.commit()
            return cur.lastrowid

    def update_message(self, msg_id: int, content: str | None = None,
                       reasoning: str | None = None,
                       extra: str | None = None,
                       partial: bool | None = None) -> None:
        """就地更新消息（流式草稿增量落库 / 完成转正）。None 字段不动。"""
        sets, values = [], []
        if content is not None:
            sets.append("content = ?")
            values.append(content)
        if reasoning is not None:
            sets.append("reasoning = ?")
            values.append(reasoning)
        if extra is not None:
            sets.append("extra = ?")
            values.append(extra)
        if partial is not None:
            sets.append("partial = ?")
            values.append(1 if partial else 0)
        if not sets:
            return
        values.append(msg_id)
        with self._write_lock:
            self._conn.execute(
                f"UPDATE chat_messages SET {', '.join(sets)} WHERE id = ?",
                values,
            )
            self._conn.commit()

    def get_task_draft(self, task_id: str) -> dict | None:
        """取任务最新的流式草稿（partial=1），无则 None。"""
        with self._write_lock:
            row = self._conn.execute(
                "SELECT * FROM chat_messages "
                "WHERE task_id = ? AND partial = 1 ORDER BY id DESC LIMIT 1",
                (task_id,),
            ).fetchone()
            return dict(row) if row else None

    def delete_message(self, msg_id: int) -> bool:
        """删除一条 chat 消息（撤销未执行的排队输入时清理 user 行）。"""
        with self._write_lock:
            cur = self._conn.execute(
                "DELETE FROM chat_messages WHERE id = ?", (msg_id,))
            self._conn.commit()
            return cur.rowcount > 0

    def has_task_assistant_message(self, task_id: str) -> bool:
        """任务是否已有 assistant 消息（逐轮落库后用于避免重复写最终回复）。"""
        with self._write_lock:
            row = self._conn.execute(
                "SELECT 1 FROM chat_messages "
                "WHERE task_id = ? AND role = 'assistant' LIMIT 1",
                (task_id,),
            ).fetchone()
            return row is not None

    def finalize_task_drafts(self, task_id: str, *, interrupted: bool = False) -> int:
        """任务的流式草稿全部转正（中断/异常退出的兜底，防残留 partial 行）。"""
        with self._write_lock:
            if interrupted:
                rows = self._conn.execute('SELECT id, extra FROM chat_messages WHERE task_id=? AND partial=1',
                                          (task_id,)).fetchall()
                for row in rows:
                    extra = parse_message_extra(dict(row))
                    extra['interrupted_draft'] = True
                    self._conn.execute('UPDATE chat_messages SET partial=0, extra=? WHERE id=?',
                                       (json.dumps(extra, ensure_ascii=False), row['id']))
                self._conn.commit()
                return len(rows)
            cur = self._conn.execute(
                "UPDATE chat_messages SET partial = 0 "
                "WHERE task_id = ? AND partial = 1",
                (task_id,),
            )
            self._conn.commit()
            return cur.rowcount

    def get_messages(self, session_id: str, limit: int | None = None,
                     active_only: bool = False) -> list[dict]:
        """读取聊天消息。active_only=True 时只返回未归档消息（compact 归档后
        注入 prompt 用）；默认含归档（前端聊天视图显示全部历史）。"""
        with self._write_lock:
            where = "WHERE session_id = ?"
            if active_only:
                where += " AND archived = 0"
            if limit is None:
                rows = self._conn.execute(
                    f"SELECT * FROM chat_messages {where} ORDER BY id",
                    (session_id,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    f"SELECT * FROM (SELECT * FROM chat_messages {where} "
                    "ORDER BY id DESC LIMIT ?) ORDER BY id",
                    (session_id, limit),
                ).fetchall()
            return [dict(r) for r in rows]

    def get_history_summary(self, session_id: str) -> str:
        """读取 session 的 compact 摘要（无则空串）。"""
        with self._write_lock:
            row = self._conn.execute(
                "SELECT history_summary FROM sessions WHERE id = ?",
                (session_id,)).fetchone()
            return (row["history_summary"] or "") if row else ""

    def set_history_summary(self, session_id: str, summary: str) -> None:
        """写入 session 的 compact 摘要。"""
        with self._write_lock:
            self._conn.execute(
                "UPDATE sessions SET history_summary = ? WHERE id = ?",
                (summary, session_id))
            self._conn.commit()

    def archive_messages(self, session_id: str) -> int:
        """把 session 全部未归档消息置 archived=1，返回归档条数。"""
        with self._write_lock:
            cur = self._conn.execute(
                "UPDATE chat_messages SET archived = 1 "
                "WHERE session_id = ? AND archived = 0",
                (session_id,))
            self._conn.commit()
            return cur.rowcount

    def close(self) -> None:
        self._conn.close()


# ── Module-level singleton ──
_store: SessionStore | None = None
_store_lock = threading.Lock()


def get_session_store() -> SessionStore:
    """Global singleton SessionStore."""
    global _store
    if _store is None:
        with _store_lock:
            if _store is None:
                _store = SessionStore()
    return _store


# ── Active session binding（进程运行时状态，不落库）──
# 单进程单活跃：任一时刻至多一个 session 被绑定为 active。
# 重启后由入口脚本绑定最近活跃的可见 session。
_active_session_id: str | None = None


def set_active_session(session_id: str | None) -> None:
    global _active_session_id
    _active_session_id = session_id


def get_active_session() -> str | None:
    return _active_session_id


def resolve_session_home(session_id: str | None = None) -> Path:
    """解析 session 的 home 目录：session_id 缺省时取 thread-local
    task context 的 session_id；有 session 且其 home_directory 非空 →
    Path(h).expanduser().resolve()；否则（无 session / 空值 /
    session 不存在）→ Path.home().resolve()。不 mkdir。"""
    if session_id is None:
        session_id = get_task_context()[0]
    if session_id:
        row = get_session_store().get_session(session_id)
        home = (row or {}).get("home_directory") or ""
        if home:
            return Path(home).expanduser().resolve()
    return Path.home().resolve()
