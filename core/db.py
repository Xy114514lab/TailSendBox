"""Thread-safe SQLite task queue and clipboard notes store for TailSendBox."""
from __future__ import annotations

import sqlite3
import threading
import time
import uuid
from pathlib import Path

try:
    from core.config import DB_PATH
except ImportError:
    from config import DB_PATH

ACTIVE_STATUSES = ("pending", "sending")
DONE_STATUSES = ("delivered", "done")


class QueueDB:
    def __init__(self, db_path: str | Path | None = None):
        self.db_path = Path(db_path) if db_path is not None else Path(DB_PATH)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self.db_path), check_same_thread=False, timeout=10.0
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self.init_db()

    def init_db(self) -> None:
        with self._lock:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS tasks (
                    id TEXT PRIMARY KEY,
                    file_path TEXT NOT NULL,
                    file_name TEXT NOT NULL,
                    size INTEGER NOT NULL,
                    mtime REAL NOT NULL,
                    sha256 TEXT NOT NULL DEFAULT '',
                    source TEXT NOT NULL DEFAULT 'manual',
                    target_device TEXT NOT NULL,
                    mode TEXT NOT NULL DEFAULT 'auto',
                    status TEXT NOT NULL DEFAULT 'pending',
                    channel_used TEXT NOT NULL DEFAULT '',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    download_count INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT NOT NULL DEFAULT '',
                    next_retry_at REAL NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    delivered_at REAL NOT NULL DEFAULT 0
                )
                """
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status, next_retry_at)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_tasks_sig ON tasks(file_path, size, mtime)"
            )
            # Safe additive migrations for v2.2 multi-target relay batches
            existing_cols = {
                row["name"]
                for row in self._conn.execute("PRAGMA table_info(tasks)").fetchall()
            }
            if "batch_id" not in existing_cols:
                self._conn.execute("ALTER TABLE tasks ADD COLUMN batch_id TEXT NOT NULL DEFAULT ''")
            if "sender_device" not in existing_cols:
                self._conn.execute("ALTER TABLE tasks ADD COLUMN sender_device TEXT NOT NULL DEFAULT ''")
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_tasks_batch ON tasks(batch_id)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_tasks_target ON tasks(target_device, status)"
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS text_notes (
                    id TEXT PRIMARY KEY,
                    content TEXT NOT NULL,
                    source TEXT NOT NULL DEFAULT 'web',
                    created_at REAL NOT NULL
                )
                """
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_notes_created ON text_notes(created_at DESC)"
            )
            self._conn.commit()

    @staticmethod
    def _as_dict(row: sqlite3.Row | None) -> dict | None:
        return dict(row) if row is not None else None

    # ---------- file tasks ----------

    def add_task(
        self,
        file_path: str | Path,
        target_device: str,
        mode: str = "auto",
        source: str = "manual",
        sha256: str = "",
        batch_id: str = "",
        sender_device: str = "",
    ) -> dict:
        path = Path(file_path)
        st = path.stat()
        size, mtime = st.st_size, st.st_mtime
        with self._lock:
            existing = self._conn.execute(
                """
                SELECT * FROM tasks
                WHERE file_path=? AND target_device=? AND size=? AND mtime=?
                  AND status IN ('pending','sending')
                ORDER BY created_at DESC LIMIT 1
                """,
                (str(path), str(target_device), size, mtime),
            ).fetchone()
            if existing is not None:
                return dict(existing)
            task_id = uuid.uuid4().hex[:8]
            now = time.time()
            self._conn.execute(
                """
                INSERT INTO tasks (
                    id, file_path, file_name, size, mtime, sha256, source,
                    target_device, mode, status, created_at, updated_at,
                    batch_id, sender_device
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    task_id,
                    str(path),
                    path.name,
                    size,
                    mtime,
                    sha256 or "",
                    source or "manual",
                    str(target_device),
                    mode or "auto",
                    "pending",
                    now,
                    now,
                    str(batch_id or ""),
                    str(sender_device or ""),
                ),
            )
            self._conn.commit()
            return dict(
                self._conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            )

    def count_file_refs(self, file_path: str | Path, exclude_task_id: str = "") -> int:
        """Count how many other tasks still reference this backing file path."""
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM tasks WHERE file_path=? AND id!=?",
                (str(file_path), str(exclude_task_id)),
            ).fetchone()
            return int(row["n"]) if row else 0

    def list_tasks_for_target(self, aliases: list[str], include_done: bool = False) -> list[dict]:
        """List tasks specifically addressed to any of the caller's device aliases."""
        lowered = [str(a).strip().casefold() for a in aliases if str(a).strip()]
        if not lowered:
            return []
        with self._lock:
            rows = self.list_tasks(include_done=include_done)
        return [
            t for t in rows
            if str(t.get("target_device") or "").strip().casefold() in lowered
        ]

    def list_tasks(self, include_done: bool = True) -> list[dict]:
        with self._lock:
            if include_done:
                rows = self._conn.execute(
                    "SELECT * FROM tasks ORDER BY created_at DESC"
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM tasks WHERE status NOT IN ('delivered','done') "
                    "ORDER BY created_at DESC"
                ).fetchall()
            return [dict(row) for row in rows]

    def has_task_signature(self, file_path: str, size: int, mtime: float) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM tasks WHERE file_path=? AND size=? AND ABS(mtime - ?) < 0.001 LIMIT 1",
                (str(file_path), int(size), float(mtime)),
            ).fetchone()
            return row is not None

    def get_task(self, task_id: str) -> dict | None:
        with self._lock:
            return self._as_dict(
                self._conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            )

    def get_pending_tasks(self, now: float | None = None, max_attempts: int | None = None) -> list[dict]:
        now = time.time() if now is None else now
        with self._lock:
            if max_attempts is not None and max_attempts > 0:
                rows = self._conn.execute(
                    "SELECT * FROM tasks WHERE status IN ('pending','failed') "
                    "AND next_retry_at<=? AND attempts<? ORDER BY created_at ASC",
                    (now, int(max_attempts)),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM tasks WHERE status IN ('pending','failed') "
                    "AND next_retry_at<=? ORDER BY created_at ASC",
                    (now,),
                ).fetchall()
            return [dict(row) for row in rows]

    def reset_stale_sending(self) -> int:
        """Reset tasks stuck in 'sending' (e.g. after an unclean shutdown) back to 'pending'."""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE tasks SET status='pending', next_retry_at=0, updated_at=? "
                "WHERE status='sending'",
                (time.time(),),
            )
            self._conn.commit()
            return cur.rowcount

    def mark_sending(self, task_id: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE tasks SET status='sending', attempts=attempts+1, "
                "last_error='', updated_at=? WHERE id=?",
                (time.time(), task_id),
            )
            self._conn.commit()

    def mark_delivered(self, task_id: str, channel: str) -> None:
        now = time.time()
        with self._lock:
            self._conn.execute(
                "UPDATE tasks SET status='delivered', channel_used=?, delivered_at=?, "
                "last_error='', updated_at=? WHERE id=?",
                (channel or "", now, now, task_id),
            )
            self._conn.commit()

    def mark_failed(self, task_id: str, error: str, backoff_sec: float = 30) -> None:
        now = time.time()
        with self._lock:
            self._conn.execute(
                "UPDATE tasks SET status='failed', last_error=?, next_retry_at=?, "
                "updated_at=? WHERE id=?",
                (str(error), now + backoff_sec, now, task_id),
            )
            self._conn.commit()

    def reset_for_manual_retry(self, task_id: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE tasks SET status='pending', attempts=0, last_error='', "
                "next_retry_at=0, updated_at=? WHERE id=?",
                (time.time(), task_id),
            )
            self._conn.commit()

    def reset_retry_for_device(self, device_name: str) -> int:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE tasks SET status='pending', next_retry_at=0, updated_at=? "
                "WHERE target_device=? AND status='failed'",
                (time.time(), str(device_name)),
            )
            self._conn.commit()
            return cur.rowcount

    def inc_download_count(self, task_id: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE tasks SET download_count=download_count+1, updated_at=? WHERE id=?",
                (time.time(), task_id),
            )
            self._conn.commit()

    def mark_status(self, task_id: str, status: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE tasks SET status=?, updated_at=? WHERE id=?",
                (status, time.time(), task_id),
            )
            self._conn.commit()

    def delete_task(self, task_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM tasks WHERE id=?", (task_id,))
            self._conn.commit()
            return cur.rowcount > 0

    def clear_completed(self) -> list[dict]:
        """Remove all delivered/done task records and return them."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM tasks WHERE status IN ('delivered','done')"
            ).fetchall()
            self._conn.execute(
                "DELETE FROM tasks WHERE status IN ('delivered','done')"
            )
            self._conn.commit()
            return [dict(row) for row in rows]

    def stats(self) -> dict:
        with self._lock:
            rows = self._conn.execute(
                "SELECT status, COUNT(*) AS n FROM tasks GROUP BY status"
            ).fetchall()
        counts = {row["status"]: row["n"] for row in rows}
        result = {"total": sum(counts.values())}
        for status in ("pending", "sending", "delivered", "failed", "done"):
            result[status] = counts.get(status, 0)
        return result

    # ---------- clipboard / text notes ----------

    def add_note(self, content: str, source: str = "web") -> dict:
        text = str(content or "").strip()
        if not text:
            raise ValueError("empty note content")
        note_id = uuid.uuid4().hex[:8]
        now = time.time()
        with self._lock:
            self._conn.execute(
                "INSERT INTO text_notes (id, content, source, created_at) VALUES (?,?,?,?)",
                (note_id, text, source or "web", now),
            )
            self._conn.commit()
            return dict(
                self._conn.execute("SELECT * FROM text_notes WHERE id=?", (note_id,)).fetchone()
            )

    def list_notes(self, limit: int = 50) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM text_notes ORDER BY created_at DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
            return [dict(row) for row in rows]

    def delete_note(self, note_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM text_notes WHERE id=?", (note_id,))
            self._conn.commit()
            return cur.rowcount > 0

    def close(self) -> None:
        with self._lock:
            self._conn.close()
