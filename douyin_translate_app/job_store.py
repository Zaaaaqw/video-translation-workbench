from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


class WorkflowJobStore:
    """Small durable store for one-click workflow jobs."""

    _UPDATABLE_FIELDS = {
        "share_text",
        "mode",
        "status",
        "stage",
        "progress",
        "message",
        "error",
        "video_id",
        "result",
    }

    def __init__(self, database_path: str | Path):
        self.database_path = Path(database_path)
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._initialize()

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat(timespec="microseconds")

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.database_path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 10000")
        return connection

    def _initialize(self) -> None:
        with self._lock, closing(self._connect()) as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS workflow_jobs (
                    job_id TEXT PRIMARY KEY,
                    share_text TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    status TEXT NOT NULL,
                    stage TEXT NOT NULL,
                    progress INTEGER NOT NULL,
                    message TEXT NOT NULL,
                    error TEXT NOT NULL,
                    video_id TEXT,
                    result_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            connection.commit()

    @staticmethod
    def _row_to_job(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        result = dict(row)
        result["result"] = json.loads(result.pop("result_json") or "{}")
        return result

    def create(self, share_text: str, mode: str) -> dict[str, Any]:
        now = self._now()
        job_id = uuid.uuid4().hex
        with self._lock, closing(self._connect()) as connection:
            connection.execute(
                """
                INSERT INTO workflow_jobs (
                    job_id, share_text, mode, status, stage, progress,
                    message, error, video_id, result_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    share_text,
                    mode,
                    "queued",
                    "capture",
                    0,
                    "等待处理",
                    "",
                    None,
                    "{}",
                    now,
                    now,
                ),
            )
            connection.commit()
        return self.get(job_id)  # type: ignore[return-value]

    def get(self, job_id: str) -> dict[str, Any] | None:
        with self._lock, closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT * FROM workflow_jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
        return self._row_to_job(row)

    def list(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock, closing(self._connect()) as connection:
            rows = connection.execute(
                "SELECT * FROM workflow_jobs ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
        return [self._row_to_job(row) for row in rows]  # type: ignore[misc]

    def update(self, job_id: str, **fields: Any) -> dict[str, Any]:
        unknown = set(fields) - self._UPDATABLE_FIELDS
        if unknown:
            raise ValueError(f"不支持的字段: {', '.join(sorted(unknown))}")
        if not fields:
            job = self.get(job_id)
            if job is None:
                raise KeyError(job_id)
            return job

        values = dict(fields)
        if "result" in values:
            values["result_json"] = json.dumps(
                values.pop("result"), ensure_ascii=False, separators=(",", ":")
            )
        values["updated_at"] = self._now()
        assignments = ", ".join(f"{name} = ?" for name in values)
        parameters = [*values.values(), job_id]

        with self._lock, closing(self._connect()) as connection:
            cursor = connection.execute(
                f"UPDATE workflow_jobs SET {assignments} WHERE job_id = ?", parameters
            )
            if cursor.rowcount == 0:
                raise KeyError(job_id)
            connection.commit()
        return self.get(job_id)  # type: ignore[return-value]

    def delete(self, job_id: str) -> bool:
        with self._lock, closing(self._connect()) as connection:
            cursor = connection.execute("DELETE FROM workflow_jobs WHERE job_id = ?", (job_id,))
            connection.commit()
            return cursor.rowcount > 0

    def mark_running_interrupted(self) -> int:
        with self._lock, closing(self._connect()) as connection:
            cursor = connection.execute(
                """
                UPDATE workflow_jobs
                SET status = 'interrupted', stage = 'interrupted',
                    message = '服务重启，任务已中断', updated_at = ?
                WHERE status = 'running'
                """,
                (self._now(),),
            )
            connection.commit()
            return cursor.rowcount
