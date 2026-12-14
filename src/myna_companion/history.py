"""SQLite persistence for dictation & rewrite history."""

from __future__ import annotations

import contextlib
import os
import sqlite3
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from myna_companion.paths import HISTORY_DB_PATH
from myna_companion.security_utils import ensure_private_dir


@dataclass(frozen=True)
class HistoryEntry:
    id: int
    created_at: float
    stt_engine: str
    raw_text: str
    rewritten_text: str | None
    profile_id: str | None
    profile_name: str | None
    llm_provider: str | None
    llm_model: str | None
    rewrite_latency_ms: int | None
    mode: str

    @property
    def effective_text(self) -> str:
        return self.rewritten_text if self.rewritten_text is not None else self.raw_text


class HistoryStore:
    def __init__(self, db_path: Path = HISTORY_DB_PATH, max_entries: int = 200) -> None:
        self._db_path = db_path
        self._max_entries = max_entries
        self._lock = threading.Lock()
        ensure_private_dir(self._db_path.parent)
        self._init_db()

    def set_max_entries(self, max_entries: int) -> None:
        self._max_entries = max(10, int(max_entries))

    def _chmod_db_files(self) -> None:
        for suffix in ("", "-wal", "-shm"):
            target = Path(f"{self._db_path}{suffix}")
            if target.exists():
                with contextlib.suppress(OSError):
                    os.chmod(target, 0o600)

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self._db_path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._lock:
            old_umask = os.umask(0o077)
            try:
                with self._connect() as conn:
                    conn.execute("PRAGMA journal_mode=WAL")
                    conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS entries (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            created_at REAL NOT NULL,
                            stt_engine TEXT NOT NULL,
                            raw_text TEXT NOT NULL,
                            rewritten_text TEXT,
                            profile_id TEXT,
                            profile_name TEXT,
                            llm_provider TEXT,
                            llm_model TEXT,
                            rewrite_latency_ms INTEGER,
                            mode TEXT NOT NULL
                        )
                        """
                    )
                    conn.commit()
            finally:
                os.umask(old_umask)
            self._chmod_db_files()

    @staticmethod
    def _row_to_entry(row: sqlite3.Row) -> HistoryEntry:
        return HistoryEntry(
            id=int(row["id"]),
            created_at=float(row["created_at"]),
            stt_engine=str(row["stt_engine"]),
            raw_text=str(row["raw_text"]),
            rewritten_text=row["rewritten_text"],
            profile_id=row["profile_id"],
            profile_name=row["profile_name"],
            llm_provider=row["llm_provider"],
            llm_model=row["llm_model"],
            rewrite_latency_ms=row["rewrite_latency_ms"],
            mode=str(row["mode"]),
        )

    def add_entry(
        self,
        *,
        stt_engine: str,
        raw_text: str,
        mode: str,
        rewritten_text: str | None = None,
        profile_id: str | None = None,
        profile_name: str | None = None,
        llm_provider: str | None = None,
        llm_model: str | None = None,
        rewrite_latency_ms: int | None = None,
        created_at: float | None = None,
    ) -> HistoryEntry:
        ts = time.time() if created_at is None else created_at
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO entries (
                    created_at, stt_engine, raw_text, rewritten_text,
                    profile_id, profile_name, llm_provider, llm_model,
                    rewrite_latency_ms, mode
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ts,
                    stt_engine,
                    raw_text,
                    rewritten_text,
                    profile_id,
                    profile_name,
                    llm_provider,
                    llm_model,
                    rewrite_latency_ms,
                    mode,
                ),
            )
            entry_id = int(cur.lastrowid)
            conn.execute(
                """
                DELETE FROM entries
                WHERE id NOT IN (
                    SELECT id FROM entries ORDER BY id DESC LIMIT ?
                )
                """,
                (self._max_entries,),
            )
            row = conn.execute("SELECT * FROM entries WHERE id = ?", (entry_id,)).fetchone()
            conn.commit()
            self._chmod_db_files()
        assert row is not None
        return self._row_to_entry(row)

    def update_rewrite(
        self,
        entry_id: int,
        *,
        rewritten_text: str,
        profile_id: str,
        profile_name: str,
        llm_provider: str,
        llm_model: str,
        rewrite_latency_ms: int,
    ) -> HistoryEntry | None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE entries
                SET rewritten_text = ?, profile_id = ?, profile_name = ?,
                    llm_provider = ?, llm_model = ?, rewrite_latency_ms = ?
                WHERE id = ?
                """,
                (
                    rewritten_text,
                    profile_id,
                    profile_name,
                    llm_provider,
                    llm_model,
                    rewrite_latency_ms,
                    entry_id,
                ),
            )
            row = conn.execute("SELECT * FROM entries WHERE id = ?", (entry_id,)).fetchone()
            conn.commit()
        return self._row_to_entry(row) if row is not None else None

    def get_entry(self, entry_id: int) -> HistoryEntry | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM entries WHERE id = ?", (entry_id,)).fetchone()
        return self._row_to_entry(row) if row is not None else None

    def get_latest(self) -> HistoryEntry | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM entries ORDER BY id DESC LIMIT 1").fetchone()
        return self._row_to_entry(row) if row is not None else None

    def count_entries(self, query: str = "") -> int:
        q = query.strip()
        with self._lock, self._connect() as conn:
            if q:
                escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                like = f"%{escaped}%"
                row = conn.execute(
                    """
                    SELECT COUNT(*) FROM entries
                    WHERE raw_text LIKE ? ESCAPE '\\'
                       OR COALESCE(rewritten_text, '') LIKE ? ESCAPE '\\'
                    """,
                    (like, like),
                ).fetchone()
            else:
                row = conn.execute("SELECT COUNT(*) FROM entries").fetchone()
        return int(row[0]) if row else 0

    def list_entries(self, limit: int = 100, query: str = "") -> list[HistoryEntry]:
        q = query.strip()
        with self._lock, self._connect() as conn:
            if q:
                escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                like = f"%{escaped}%"
                rows = conn.execute(
                    """
                    SELECT * FROM entries
                    WHERE raw_text LIKE ? ESCAPE '\\'
                       OR COALESCE(rewritten_text, '') LIKE ? ESCAPE '\\'
                    ORDER BY id DESC LIMIT ?
                    """,
                    (like, like, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM entries ORDER BY id DESC LIMIT ?", (limit,)
                ).fetchall()
        return [self._row_to_entry(r) for r in rows]

    def delete_entry(self, entry_id: int) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM entries WHERE id = ?", (entry_id,))
            conn.commit()
        return cur.rowcount > 0

    def clear_all(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM entries")
            conn.commit()
