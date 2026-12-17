# -*- coding: utf-8 -*-
"""
Task Queue Architecture (`src/utils/task_queue.py`)
===================================================
Converged single-file SQLite task & artifact tracking (`data/app.db` tables
`tasks` and `task_artifacts`) with SSE broadcasting (`TaskEventBroadcaster`)
and optional Celery adapter.
"""

from __future__ import annotations

import abc
import asyncio
import contextlib
import json
import os
import sqlite3
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

from config import CFG, PATHS
from src.utils.app_db import AppDatabase, get_app_db

_VALID_TASK_STATUSES = frozenset({"queued", "running", "completed", "failed", "cancelled"})
_VALID_TASK_TYPES = frozenset({"ocr", "formula", "extract_images", "founder_repair", "proofreading"})


def _to_iso_utc(ts: float) -> str:
    return datetime.fromtimestamp(float(ts), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _from_iso_or_epoch(val: Any) -> float:
    if val is None:
        return time.time()
    if isinstance(val, (int, float)):
        return float(val)
    raw = str(val).strip()
    if not raw:
        return time.time()
    try:
        return float(raw)
    except ValueError:
        pass
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return time.time()


def _normalize_task_status(status: str) -> str:
    norm = (status or "").strip().lower()
    if norm == "processing":
        return "running"
    if norm in _VALID_TASK_STATUSES:
        return norm
    return "queued"


def _infer_task_type(engine: str, explicit: Optional[str] = None) -> str:
    if explicit and explicit in _VALID_TASK_TYPES:
        return explicit
    eng = (engine or "").strip().lower()
    if eng == "formula":
        return "formula"
    if eng == "extract_images":
        return "extract_images"
    if eng == "founder_repair":
        return "founder_repair"
    if eng in ("opencc", "proofreading"):
        return "proofreading"
    return "ocr"


def _clamp_progress(progress: int | float) -> int:
    return max(0, min(100, int(progress)))


class TaskEventBroadcaster:
    """In-memory asynchronous pub/sub broadcaster for SSE streaming."""

    def __init__(self) -> None:
        self._subscribers: Dict[str, Set[asyncio.Queue]] = {}
        self._global_subscribers: Set[asyncio.Queue] = set()

    def subscribe(self, task_id: Optional[str] = None) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=100)
        if task_id:
            self._subscribers.setdefault(task_id, set()).add(q)
        else:
            self._global_subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue, task_id: Optional[str] = None) -> None:
        if task_id and task_id in self._subscribers:
            self._subscribers[task_id].discard(q)
            if not self._subscribers[task_id]:
                self._subscribers.pop(task_id, None)
        self._global_subscribers.discard(q)

    def publish(self, task_id: str, data: Dict[str, Any]) -> None:
        targets = list(self._subscribers.get(task_id, set())) + list(self._global_subscribers)
        for q in targets:
            try:
                q.put_nowait(data)
            except asyncio.QueueFull:
                try:
                    q.get_nowait()
                except Exception:
                    pass
                try:
                    q.put_nowait(data)
                except Exception:
                    pass
            except Exception:
                pass


_GLOBAL_BROADCASTER = TaskEventBroadcaster()


def get_event_broadcaster() -> TaskEventBroadcaster:
    return _GLOBAL_BROADCASTER


class TaskStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass
class TaskRecord:
    task_id: str
    stem: str
    status: str = TaskStatus.QUEUED.value
    progress: int = 0
    message: str = "已排隊等待處理..."
    engine: str = "auto"
    payload: Dict[str, Any] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    error: Optional[str] = None
    task_type: str = "ocr"
    source_file_id: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_db_row(cls, row: sqlite3.Row) -> TaskRecord:
        raw_params = row["params_json"]
        parsed_payload: Dict[str, Any] = {}
        if raw_params:
            try:
                loaded = json.loads(str(raw_params))
                if isinstance(loaded, dict):
                    parsed_payload = loaded
            except Exception:
                parsed_payload = {}
        return cls(
            task_id=str(row["id"]),
            stem=str(row["stem"]),
            status=str(row["status"]),
            progress=int(row["progress"]),
            message=str(row["message"] or ""),
            engine=str(row["engine"] or "auto"),
            payload=parsed_payload,
            created_at=_from_iso_or_epoch(row["created_at"]),
            updated_at=_from_iso_or_epoch(row["updated_at"]),
            error=str(row["error_detail"]) if row["error_detail"] is not None else None,
            task_type=str(row["task_type"] or "ocr"),
            source_file_id=str(row["source_file_id"]) if row["source_file_id"] else None,
        )

    @classmethod
    def from_row(cls, row: Any) -> TaskRecord:
        if isinstance(row, sqlite3.Row):
            return cls.from_db_row(row)
        return cls(
            task_id=row[0],
            stem=row[1],
            status=row[2],
            progress=row[3],
            message=row[4],
            engine=row[5],
            payload=json.loads(row[6]) if row[6] else {},
            created_at=_from_iso_or_epoch(row[7]),
            updated_at=_from_iso_or_epoch(row[8]),
            error=row[9],
        )


@dataclass
class TaskArtifactRecord:
    id: str
    task_id: str
    artifact_role: str
    filename: str
    rel_path: str
    mime_type: str
    size_bytes: int = 0
    is_purged: bool = False
    created_at: float = field(default_factory=time.time)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "task_id": self.task_id,
            "artifact_role": self.artifact_role,
            "filename": self.filename,
            "rel_path": self.rel_path,
            "mime_type": self.mime_type,
            "size_bytes": self.size_bytes,
            "is_purged": self.is_purged,
            "created_at": self.created_at,
        }

    @classmethod
    def from_db_row(cls, row: sqlite3.Row) -> TaskArtifactRecord:
        return cls(
            id=str(row["id"]),
            task_id=str(row["task_id"]),
            artifact_role=str(row["artifact_role"]),
            filename=str(row["filename"]),
            rel_path=str(row["rel_path"]),
            mime_type=str(row["mime_type"]),
            size_bytes=int(row["size_bytes"] or 0),
            is_purged=bool(row["is_purged"]),
            created_at=_from_iso_or_epoch(row["created_at"]),
        )


def resolve_artifact_path(artifact: TaskArtifactRecord) -> Path:
    """Resolve stored artifact path safely against `PATHS.root` (or explicit external test path)."""
    candidate = Path(artifact.rel_path)
    if candidate.is_absolute():
        return candidate.resolve()
    root_resolved = PATHS.root.resolve()
    resolved = (root_resolved / candidate).resolve()
    if not resolved.is_relative_to(root_resolved):
        raise ValueError(f"產出物路徑超出專案工作目錄範圍: {artifact.rel_path!r}")
    return resolved


class BaseTaskQueue(abc.ABC):
    """Abstract Base Class for Task Queue implementations."""

    @abc.abstractmethod
    def enqueue(self, task: TaskRecord) -> str:
        """Enqueue a new task record."""

    @abc.abstractmethod
    def get_task(self, task_id: str) -> Optional[TaskRecord]:
        """Retrieve task by task_id."""

    @abc.abstractmethod
    def get_task_by_stem(self, stem: str) -> Optional[TaskRecord]:
        """Retrieve latest task by filename stem."""

    @abc.abstractmethod
    def update_task(
        self,
        task_id: str,
        *,
        status: Optional[str] = None,
        progress: Optional[int] = None,
        message: Optional[str] = None,
        error: Optional[str] = None,
    ) -> None:
        """Update status, progress, or message of a task."""

    @abc.abstractmethod
    def list_tasks(self, limit: int = 50, status: Optional[str] = None) -> List[TaskRecord]:
        """List recent tasks."""

    @abc.abstractmethod
    def cancel_task(self, task_id: str) -> bool:
        """Cancel a pending or running task."""

    @abc.abstractmethod
    def recover_interrupted_tasks(self) -> int:
        """Mark interrupted running/queued tasks as failed after reboot."""

    @abc.abstractmethod
    def cleanup_expired_tasks(self, max_age_seconds: int = 86400) -> int:
        """Purge completed, failed, or cancelled tasks older than max_age_seconds."""

    @abc.abstractmethod
    def get_active_payload_paths(self) -> Set[Path]:
        """Retrieve file paths currently held by queued or running tasks."""

    @abc.abstractmethod
    def register_artifact(
        self,
        task_id: str,
        *,
        artifact_role: str,
        file_path: Path,
        filename: Optional[str] = None,
        mime_type: str = "application/octet-stream",
    ) -> TaskArtifactRecord:
        """Persist or replace an output/input artifact record linked to `task_id`."""

    @abc.abstractmethod
    def get_artifact(self, task_id: str, artifact_role: Optional[str] = None) -> Optional[TaskArtifactRecord]:
        """Retrieve an unpurged artifact record for `task_id`."""

    @abc.abstractmethod
    def list_artifacts(self, task_id: str) -> List[TaskArtifactRecord]:
        """List all artifacts registered under `task_id`."""

    @abc.abstractmethod
    def sync_purged_artifacts(self) -> int:
        """Mark artifact rows as `is_purged = 1` when their disk files are gone."""

    def register_runtime_handles(self, task_id: str, *, task: Any = None, proc: Any = None) -> None:
        """Register live asyncio.Task or subprocess handle for true cancellation."""

    def unregister_runtime_handles(self, task_id: str) -> None:
        """Unregister runtime handles when a task finishes."""


class PersistentSQLiteTaskQueue(BaseTaskQueue):
    """
    Durable SQLite-backed task & artifact repository inside `data/app.db` (`tasks` & `task_artifacts`).
    """

    def __init__(self, db_path: Optional[Path] = None) -> None:
        if db_path is None:
            self.db: AppDatabase = get_app_db()
        else:
            self.db = AppDatabase(db_path=db_path)
        self.db_path = self.db.db_path
        self._active_processes: Dict[str, Any] = {}
        self._active_async_tasks: Dict[str, Any] = {}
        self.recover_interrupted_tasks()

    def register_runtime_handles(self, task_id: str, *, task: Any = None, proc: Any = None) -> None:
        if task is not None:
            self._active_async_tasks[task_id] = task
        if proc is not None:
            self._active_processes[task_id] = proc

    def unregister_runtime_handles(self, task_id: str) -> None:
        self._active_processes.pop(task_id, None)
        self._active_async_tasks.pop(task_id, None)

    @contextlib.contextmanager
    def _get_connection(self):
        with self.db.connection() as conn:
            yield conn

    def recover_interrupted_tasks(self) -> int:
        with self.db.transaction() as conn:
            cursor = conn.execute(
                """
                UPDATE tasks
                SET status = 'failed',
                    message = '伺服器重啟：任務已中斷，請點選重新執行',
                    error_detail = 'Server restart while task was executing',
                    updated_at = ?
                WHERE status IN ('running', 'queued')
                """,
                (_to_iso_utc(time.time()),),
            )
            return int(cursor.rowcount)

    def enqueue(self, task: TaskRecord) -> str:
        norm_status = _normalize_task_status(task.status)
        inferred_type = _infer_task_type(task.engine, task.task_type)
        clamped_progress = _clamp_progress(task.progress)
        created_iso = _to_iso_utc(task.created_at)
        updated_iso = _to_iso_utc(task.updated_at)
        expires_iso = _to_iso_utc(task.created_at + CFG.file_retention_hours * 3600)
        source_fid = task.source_file_id or (
            str(task.payload.get("file_id")) if isinstance(task.payload, dict) and task.payload.get("file_id") else None
        )

        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO tasks (
                    id, task_type, stem, source_file_id, engine, status, progress,
                    message, params_json, error_detail, expires_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    task_type = excluded.task_type,
                    stem = excluded.stem,
                    source_file_id = excluded.source_file_id,
                    engine = excluded.engine,
                    status = excluded.status,
                    progress = excluded.progress,
                    message = excluded.message,
                    params_json = excluded.params_json,
                    error_detail = excluded.error_detail,
                    expires_at = excluded.expires_at,
                    updated_at = excluded.updated_at
                """,
                (
                    task.task_id,
                    inferred_type,
                    task.stem,
                    source_fid,
                    task.engine,
                    norm_status,
                    clamped_progress,
                    task.message,
                    json.dumps(task.payload, ensure_ascii=False),
                    task.error,
                    expires_iso,
                    created_iso,
                    updated_iso,
                ),
            )

        _GLOBAL_BROADCASTER.publish(
            task.task_id,
            {
                "task_id": task.task_id,
                "stem": task.stem,
                "task_type": inferred_type,
                "status": norm_status,
                "progress": clamped_progress,
                "message": task.message,
                "error": task.error,
                "timestamp": time.time(),
            },
        )
        return task.task_id

    def get_task(self, task_id: str) -> Optional[TaskRecord]:
        with self.db.connection() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is not None:
                return TaskRecord.from_db_row(row)
        return None

    def get_task_by_stem(self, stem: str) -> Optional[TaskRecord]:
        with self.db.connection() as conn:
            row = conn.execute(
                "SELECT * FROM tasks WHERE stem = ? ORDER BY created_at DESC LIMIT 1",
                (stem,),
            ).fetchone()
            if row is not None:
                return TaskRecord.from_db_row(row)
        return None

    def update_task(
        self,
        task_id: str,
        *,
        status: Optional[str] = None,
        progress: Optional[int] = None,
        message: Optional[str] = None,
        error: Optional[str] = None,
    ) -> None:
        updates: List[str] = []
        params: List[Any] = []
        if status is not None:
            updates.append("status = ?")
            params.append(_normalize_task_status(status))
        if progress is not None:
            updates.append("progress = ?")
            params.append(_clamp_progress(progress))
        if message is not None:
            updates.append("message = ?")
            params.append(message)
        if error is not None:
            updates.append("error_detail = ?")
            params.append(error)

        if not updates:
            return

        updates.append("updated_at = ?")
        params.append(_to_iso_utc(time.time()))
        params.append(task_id)

        sql = f"UPDATE tasks SET {', '.join(updates)} WHERE id = ? AND status != 'cancelled'"  # nosec B608
        with self.db.transaction() as conn:
            cursor = conn.execute(sql, tuple(params))
            if cursor.rowcount == 0:
                return

        rec = self.get_task(task_id)
        if rec is not None:
            _GLOBAL_BROADCASTER.publish(
                task_id,
                {
                    "task_id": rec.task_id,
                    "stem": rec.stem,
                    "task_type": rec.task_type,
                    "status": rec.status,
                    "progress": rec.progress,
                    "message": rec.message,
                    "error": rec.error,
                    "timestamp": time.time(),
                },
            )
        else:
            _GLOBAL_BROADCASTER.publish(
                task_id,
                {
                    "task_id": task_id,
                    "status": _normalize_task_status(status) if status is not None else None,
                    "progress": _clamp_progress(progress) if progress is not None else None,
                    "message": message,
                    "error": error,
                    "timestamp": time.time(),
                },
            )

    def list_tasks(self, limit: int = 50, status: Optional[str] = None) -> List[TaskRecord]:
        with self.db.connection() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM tasks WHERE status = ? ORDER BY created_at DESC LIMIT ?",
                    (_normalize_task_status(status), limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM tasks ORDER BY created_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [TaskRecord.from_db_row(r) for r in rows]

    def cancel_task(self, task_id: str) -> bool:
        with self.db.transaction() as conn:
            cursor = conn.execute(
                "UPDATE tasks SET status = 'cancelled', message = '任務已由使用者取消', updated_at = ? WHERE id = ? AND status IN ('queued', 'running')",
                (_to_iso_utc(time.time()), task_id),
            )
            updated = cursor.rowcount > 0

        proc = self._active_processes.pop(task_id, None)
        if proc is not None:
            try:
                proc.terminate()
                updated = True
            except Exception:
                pass

        async_task = self._active_async_tasks.pop(task_id, None)
        if async_task is not None:
            try:
                async_task.cancel()
                updated = True
            except Exception:
                pass

        if updated:
            rec = self.get_task(task_id)
            if rec is not None:
                _GLOBAL_BROADCASTER.publish(
                    task_id,
                    {
                        "task_id": rec.task_id,
                        "stem": rec.stem,
                        "task_type": rec.task_type,
                        "status": rec.status,
                        "progress": rec.progress,
                        "message": rec.message,
                        "error": rec.error,
                        "timestamp": time.time(),
                    },
                )
        return updated

    def cleanup_expired_tasks(self, max_age_seconds: int = 86400) -> int:
        cutoff_iso = _to_iso_utc(time.time() - max_age_seconds)
        with self.db.transaction() as conn:
            cursor = conn.execute(
                """
                DELETE FROM tasks
                WHERE status IN ('completed', 'failed', 'cancelled')
                  AND updated_at < ?
                """,
                (cutoff_iso,),
            )
            return int(cursor.rowcount)

    def get_active_payload_paths(self) -> Set[Path]:
        active_paths: Set[Path] = set()
        with self.db.connection() as conn:
            rows = conn.execute(
                "SELECT params_json FROM tasks WHERE status IN ('queued', 'running')"
            ).fetchall()
            for r in rows:
                raw_payload = r["params_json"]
                if not raw_payload:
                    continue
                try:
                    payload = json.loads(str(raw_payload))
                    if isinstance(payload, dict):
                        for key in ("file_path", "raw_pdf_path"):
                            fp = payload.get(key)
                            if fp:
                                active_paths.add(Path(str(fp)))
                except Exception:
                    pass

            art_rows = conn.execute(
                """
                SELECT a.* FROM task_artifacts a
                JOIN tasks t ON t.id = a.task_id
                WHERE t.status IN ('queued', 'running') AND a.is_purged = 0
                """
            ).fetchall()
            for ar in art_rows:
                try:
                    active_paths.add(resolve_artifact_path(TaskArtifactRecord.from_db_row(ar)))
                except Exception:
                    pass
        return active_paths

    def register_artifact(
        self,
        task_id: str,
        *,
        artifact_role: str,
        file_path: Path,
        filename: Optional[str] = None,
        mime_type: str = "application/octet-stream",
    ) -> TaskArtifactRecord:
        resolved = Path(file_path).resolve()
        root_resolved = PATHS.root.resolve()
        try:
            rel_path = resolved.relative_to(root_resolved).as_posix()
        except ValueError:
            rel_path = str(resolved)

        size_bytes = resolved.stat().st_size if resolved.exists() and resolved.is_file() else 0
        display_name = filename or resolved.name
        artifact_id = str(uuid.uuid4())
        now_ts = time.time()
        created_iso = _to_iso_utc(now_ts)

        with self.db.transaction() as conn:
            conn.execute(
                "DELETE FROM task_artifacts WHERE task_id = ? AND artifact_role = ?",
                (task_id, artifact_role),
            )
            conn.execute(
                """
                INSERT INTO task_artifacts (
                    id, task_id, artifact_role, filename, rel_path,
                    mime_type, size_bytes, is_purged, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)
                """,
                (
                    artifact_id,
                    task_id,
                    artifact_role,
                    display_name,
                    rel_path,
                    mime_type,
                    int(size_bytes),
                    created_iso,
                ),
            )

        return TaskArtifactRecord(
            id=artifact_id,
            task_id=task_id,
            artifact_role=artifact_role,
            filename=display_name,
            rel_path=rel_path,
            mime_type=mime_type,
            size_bytes=int(size_bytes),
            is_purged=False,
            created_at=now_ts,
        )

    def get_artifact(self, task_id: str, artifact_role: Optional[str] = None) -> Optional[TaskArtifactRecord]:
        with self.db.connection() as conn:
            if artifact_role is not None:
                row = conn.execute(
                    """
                    SELECT * FROM task_artifacts
                    WHERE task_id = ? AND artifact_role = ? AND is_purged = 0
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    (task_id, artifact_role),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT * FROM task_artifacts
                    WHERE task_id = ? AND is_purged = 0
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    (task_id,),
                ).fetchone()
            return TaskArtifactRecord.from_db_row(row) if row is not None else None

    def list_artifacts(self, task_id: str) -> List[TaskArtifactRecord]:
        with self.db.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM task_artifacts WHERE task_id = ? ORDER BY created_at ASC",
                (task_id,),
            ).fetchall()
            return [TaskArtifactRecord.from_db_row(r) for r in rows]

    def sync_purged_artifacts(self) -> int:
        purged_ids: List[str] = []
        with self.db.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM task_artifacts WHERE is_purged = 0"
            ).fetchall()
            for row in rows:
                art = TaskArtifactRecord.from_db_row(row)
                try:
                    disk_path = resolve_artifact_path(art)
                    if not disk_path.exists():
                        purged_ids.append(art.id)
                except Exception:
                    purged_ids.append(art.id)

        if not purged_ids:
            return 0

        with self.db.transaction() as conn:
            placeholders = ",".join("?" for _ in purged_ids)
            conn.execute(
                f"UPDATE task_artifacts SET is_purged = 1 WHERE id IN ({placeholders})",  # nosec B608
                tuple(purged_ids),
            )
        return len(purged_ids)


class CeleryTaskQueueAdapter(BaseTaskQueue):
    """
    Celery / Redis Distributed Task Queue Adapter.
    Delegates to Celery cluster when CELERY_BROKER_URL or REDIS_URL is configured.
    Falls back gracefully to SQLite queue if Celery worker is unreachable.
    """

    def __init__(self, broker_url: str, fallback_queue: PersistentSQLiteTaskQueue) -> None:
        self.broker_url = broker_url
        self.fallback = fallback_queue
        self._celery_app = None
        self._init_celery()

    def _init_celery(self) -> None:
        try:
            import importlib
            celery_mod = importlib.import_module("celery")
            self._celery_app = celery_mod.Celery("doc_image_extractor", broker=self.broker_url)
        except (ImportError, Exception):
            self._celery_app = None

    def enqueue(self, task: TaskRecord) -> str:
        self.fallback.enqueue(task)
        if self._celery_app:
            try:
                self._celery_app.send_task("tasks.run_ocr_pipeline", kwargs=task.to_dict(), task_id=task.task_id)
            except Exception as e:
                print(f"[TaskQueue] Celery broker unreachable: {e}, falling back to local queue")
        return task.task_id

    def get_task(self, task_id: str) -> Optional[TaskRecord]:
        return self.fallback.get_task(task_id)

    def get_task_by_stem(self, stem: str) -> Optional[TaskRecord]:
        return self.fallback.get_task_by_stem(stem)

    def update_task(
        self,
        task_id: str,
        *,
        status: Optional[str] = None,
        progress: Optional[int] = None,
        message: Optional[str] = None,
        error: Optional[str] = None,
    ) -> None:
        self.fallback.update_task(task_id, status=status, progress=progress, message=message, error=error)

    def list_tasks(self, limit: int = 50, status: Optional[str] = None) -> List[TaskRecord]:
        return self.fallback.list_tasks(limit=limit, status=status)

    def cancel_task(self, task_id: str) -> bool:
        if self._celery_app:
            try:
                self._celery_app.control.revoke(task_id, terminate=True)
            except Exception:
                pass
        return self.fallback.cancel_task(task_id)

    def recover_interrupted_tasks(self) -> int:
        return self.fallback.recover_interrupted_tasks()

    def cleanup_expired_tasks(self, max_age_seconds: int = 86400) -> int:
        return self.fallback.cleanup_expired_tasks(max_age_seconds)

    def get_active_payload_paths(self) -> Set[Path]:
        return self.fallback.get_active_payload_paths()

    def register_artifact(
        self,
        task_id: str,
        *,
        artifact_role: str,
        file_path: Path,
        filename: Optional[str] = None,
        mime_type: str = "application/octet-stream",
    ) -> TaskArtifactRecord:
        return self.fallback.register_artifact(
            task_id,
            artifact_role=artifact_role,
            file_path=file_path,
            filename=filename,
            mime_type=mime_type,
        )

    def get_artifact(self, task_id: str, artifact_role: Optional[str] = None) -> Optional[TaskArtifactRecord]:
        return self.fallback.get_artifact(task_id, artifact_role=artifact_role)

    def list_artifacts(self, task_id: str) -> List[TaskArtifactRecord]:
        return self.fallback.list_artifacts(task_id)

    def sync_purged_artifacts(self) -> int:
        return self.fallback.sync_purged_artifacts()

    def register_runtime_handles(self, task_id: str, *, task: Any = None, proc: Any = None) -> None:
        self.fallback.register_runtime_handles(task_id, task=task, proc=proc)

    def unregister_runtime_handles(self, task_id: str) -> None:
        self.fallback.unregister_runtime_handles(task_id)


_GLOBAL_QUEUE_LOCK = threading.RLock()
_GLOBAL_QUEUE: Optional[BaseTaskQueue] = None


def get_task_queue() -> BaseTaskQueue:
    """Factory retrieving the configured task queue instance backed by `data/app.db`."""
    global _GLOBAL_QUEUE
    with _GLOBAL_QUEUE_LOCK:
        target_db = PATHS.app_db_path.resolve()
        if _GLOBAL_QUEUE is not None:
            sqlite_backing = (
                _GLOBAL_QUEUE.fallback
                if isinstance(_GLOBAL_QUEUE, CeleryTaskQueueAdapter)
                else _GLOBAL_QUEUE
            )
            if (
                isinstance(sqlite_backing, PersistentSQLiteTaskQueue)
                and sqlite_backing.db_path.resolve() != target_db
            ):
                _GLOBAL_QUEUE = None

        if _GLOBAL_QUEUE is None:
            sqlite_q = PersistentSQLiteTaskQueue()
            broker_url = os.getenv("CELERY_BROKER_URL") or os.getenv("REDIS_URL")
            if broker_url:
                try:
                    import importlib
                    importlib.import_module("celery")
                    _GLOBAL_QUEUE = CeleryTaskQueueAdapter(broker_url, sqlite_q)
                except (ImportError, Exception):
                    _GLOBAL_QUEUE = sqlite_q
            else:
                _GLOBAL_QUEUE = sqlite_q
        return _GLOBAL_QUEUE


def reset_task_queue_for_tests() -> None:
    """Reset the cached global task queue (intended strictly for test isolation)."""
    global _GLOBAL_QUEUE
    with _GLOBAL_QUEUE_LOCK:
        _GLOBAL_QUEUE = None
