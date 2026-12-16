# -*- coding: utf-8 -*-
"""
Unified Local SQLite Database (`src/utils/app_db.py`)
=====================================================
Single-file WAL-mode SQLite persistence hub (`data/app.db`) for offline-LAN
<= 10 concurrent users (ADR-001).

Enforces on every connection:
- PRAGMA journal_mode = WAL
- PRAGMA synchronous = NORMAL
- PRAGMA foreign_keys = ON
- PRAGMA busy_timeout = 5000
- PRAGMA temp_store = MEMORY
"""

from __future__ import annotations

import contextlib
import sqlite3
import threading
from pathlib import Path
from typing import Iterator, Optional

from config import PATHS

_SCHEMA_SQL = """
-- ── 1. Authentication & Roles (Stage 4 / P4) ────────────────────────────────
CREATE TABLE IF NOT EXISTS users (
    id                      TEXT PRIMARY KEY,
    email                   TEXT NOT NULL UNIQUE,
    display_name            TEXT NOT NULL,
    department              TEXT NOT NULL DEFAULT '',
    role                    TEXT NOT NULL DEFAULT 'editor'
                            CHECK (role IN ('editor', 'admin_dev')),
    password_hash           TEXT NOT NULL,
    must_change_password    INTEGER NOT NULL DEFAULT 0 CHECK (must_change_password IN (0, 1)),
    is_active               INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    created_at              TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    last_login_at           TEXT
);

CREATE TABLE IF NOT EXISTS auth_sessions (
    id              TEXT PRIMARY KEY,
    user_id         TEXT NOT NULL,
    csrf_token      TEXT NOT NULL,
    expires_at      TEXT NOT NULL,
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_sessions_user ON auth_sessions(user_id);

CREATE TABLE IF NOT EXISTS auth_invite_keys (
    id                  TEXT PRIMARY KEY,
    email               TEXT NOT NULL,
    display_name        TEXT NOT NULL,
    department          TEXT NOT NULL DEFAULT '',
    purpose             TEXT NOT NULL CHECK (purpose IN ('register', 'reset_password')),
    status              TEXT NOT NULL DEFAULT 'pending'
                        CHECK (status IN ('pending', 'approved', 'rejected', 'used')),
    key_sha256          TEXT,
    is_used             INTEGER NOT NULL DEFAULT 0 CHECK (is_used IN (0, 1)),
    approved_by_user_id TEXT,
    expires_at          TEXT,
    created_at          TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    FOREIGN KEY (approved_by_user_id) REFERENCES users(id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS idx_invite_email_status ON auth_invite_keys(email, status);

-- ── 2. Tasks, Artifacts, Templates & Font Profiles (Stage 3 / Stage 4) ──────
CREATE TABLE IF NOT EXISTS docx_templates (
    id                      TEXT PRIMARY KEY,
    owner_user_id           TEXT,
    name                    TEXT NOT NULL,
    file_path               TEXT NOT NULL,
    file_sha256             TEXT NOT NULL,
    styles_snapshot_json    TEXT NOT NULL DEFAULT '[]',
    is_default              INTEGER NOT NULL DEFAULT 0 CHECK (is_default IN (0, 1)),
    created_at              TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    FOREIGN KEY (owner_user_id) REFERENCES users(id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS idx_templates_owner ON docx_templates(owner_user_id);

CREATE TABLE IF NOT EXISTS tasks (
    id              TEXT PRIMARY KEY,
    user_id         TEXT,
    task_type       TEXT NOT NULL
                    CHECK (task_type IN ('ocr', 'formula', 'extract_images', 'founder_repair', 'proofreading')),
    stem            TEXT NOT NULL,
    source_file_id  TEXT,
    engine          TEXT NOT NULL DEFAULT 'auto',
    status          TEXT NOT NULL DEFAULT 'queued'
                    CHECK (status IN ('queued', 'running', 'completed', 'failed', 'cancelled')),
    progress        INTEGER NOT NULL DEFAULT 0 CHECK (progress BETWEEN 0 AND 100),
    message         TEXT NOT NULL DEFAULT '',
    params_json     TEXT NOT NULL DEFAULT '{}',
    error_detail    TEXT,
    expires_at      TEXT,
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS idx_tasks_status_created ON tasks(status, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_tasks_user_created   ON tasks(user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_tasks_stem           ON tasks(stem);

CREATE TABLE IF NOT EXISTS task_artifacts (
    id              TEXT PRIMARY KEY,
    task_id         TEXT NOT NULL,
    artifact_role   TEXT NOT NULL
                    CHECK (artifact_role IN (
                        'source_pdf', 'output_md', 'output_docx',
                        'formula_zip', 'images_zip', 'proofread_docx',
                        'audit_json', 'rare_char_report'
                    )),
    filename        TEXT NOT NULL,
    rel_path        TEXT NOT NULL,
    mime_type       TEXT NOT NULL,
    size_bytes      INTEGER NOT NULL DEFAULT 0,
    is_purged       INTEGER NOT NULL DEFAULT 0 CHECK (is_purged IN (0, 1)),
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_artifacts_task ON task_artifacts(task_id, artifact_role);

CREATE TABLE IF NOT EXISTS font_mapping_profiles (
    id                  TEXT PRIMARY KEY,
    user_id             TEXT,
    template_id         TEXT,
    task_id             TEXT,
    profile_scope       TEXT NOT NULL DEFAULT 'session'
                        CHECK (profile_scope IN ('global_default', 'template_preset', 'session')),
    mapping_json        TEXT NOT NULL DEFAULT '{}',
    inline_style_json   TEXT NOT NULL DEFAULT '{}',
    footnote_mode       TEXT NOT NULL DEFAULT 'none',
    created_at          TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at          TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    FOREIGN KEY (user_id)     REFERENCES users(id) ON DELETE SET NULL,
    FOREIGN KEY (template_id) REFERENCES docx_templates(id) ON DELETE SET NULL,
    FOREIGN KEY (task_id)     REFERENCES tasks(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_font_profiles_task     ON font_mapping_profiles(task_id);
CREATE INDEX IF NOT EXISTS idx_font_profiles_template ON font_mapping_profiles(template_id);

-- ── 3. Proofreading Glossaries (Stage 2 / P1 & Stage 4 / P3) ────────────────
CREATE TABLE IF NOT EXISTS glossary_categories (
    id                  TEXT PRIMARY KEY,
    name                TEXT NOT NULL UNIQUE,
    priority            INTEGER NOT NULL DEFAULT 10,
    is_default_checked  INTEGER NOT NULL DEFAULT 0 CHECK (is_default_checked IN (0, 1)),
    nas_sync_status     TEXT NOT NULL DEFAULT 'synced'
                        CHECK (nas_sync_status IN ('synced', 'pending', 'failed')),
    last_exported_at    TEXT,
    created_at          TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE TABLE IF NOT EXISTS glossary_terms (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    category_id         TEXT NOT NULL,
    source_term         TEXT NOT NULL,
    normalized_key      TEXT NOT NULL,
    target_term         TEXT NOT NULL,
    action_type         TEXT NOT NULL DEFAULT 'replace'
                        CHECK (action_type IN ('replace', 'flag_review', 'replace_and_flag')),
    note                TEXT NOT NULL DEFAULT '',
    updated_by_user_id  TEXT,
    updated_by_label    TEXT NOT NULL DEFAULT '線上編輯',
    created_at          TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at          TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    CHECK (
        trim(source_term) != ''
        AND trim(target_term) != ''
        AND (action_type = 'flag_review' OR source_term != target_term)
    ),
    UNIQUE (category_id, normalized_key),
    FOREIGN KEY (category_id)        REFERENCES glossary_categories(id) ON DELETE CASCADE,
    FOREIGN KEY (updated_by_user_id) REFERENCES users(id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS idx_glossary_norm_key ON glossary_terms(normalized_key);
CREATE INDEX IF NOT EXISTS idx_glossary_source   ON glossary_terms(source_term);
CREATE INDEX IF NOT EXISTS idx_glossary_action   ON glossary_terms(action_type);

-- ── 4. Telemetry & Audit Logs ───────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS operation_logs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id         TEXT,
    task_id         TEXT,
    event_type      TEXT NOT NULL,
    detail_json     TEXT NOT NULL DEFAULT '{}',
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE SET NULL,
    FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS idx_oplogs_type_created ON operation_logs(event_type, created_at DESC);
"""


class AppDatabase:
    """Thread-safe SQLite database module backed by a single WAL file."""

    def __init__(self, db_path: Optional[Path] = None) -> None:
        self.db_path = Path(db_path) if db_path is not None else PATHS.app_db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.init_schema()

    def connect(self) -> sqlite3.Connection:
        """Open a configured SQLite connection with required PRAGMAs applied."""
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=10.0,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA busy_timeout = 5000;")
        conn.execute("PRAGMA temp_store = MEMORY;")
        return conn

    @contextlib.contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        """Yield a read-ready connection and guarantee closure on exit."""
        conn = self.connect()
        try:
            yield conn
        finally:
            conn.close()

    @contextlib.contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Serialize write transactions with an in-process lock and automatic commit/rollback."""
        with self._lock:
            conn = self.connect()
            try:
                with conn:
                    yield conn
            finally:
                conn.close()

    def init_schema(self) -> None:
        """Create all 10 core tables and indexes idempotently."""
        with self._lock:
            conn = self.connect()
            try:
                conn.executescript(_SCHEMA_SQL)
            finally:
                conn.close()


_APP_DB_LOCK = threading.RLock()
_APP_DB_INSTANCE: Optional[AppDatabase] = None


def get_app_db(db_path: Optional[Path] = None) -> AppDatabase:
    """Return the singleton AppDatabase instance (re-initializing if db_path differs)."""
    global _APP_DB_INSTANCE
    resolved = Path(db_path) if db_path is not None else PATHS.app_db_path
    with _APP_DB_LOCK:
        if _APP_DB_INSTANCE is None or _APP_DB_INSTANCE.db_path.resolve() != resolved.resolve():
            _APP_DB_INSTANCE = AppDatabase(db_path=resolved)
        return _APP_DB_INSTANCE


def reset_app_db_for_tests() -> None:
    """Reset the cached AppDatabase singleton (intended strictly for test isolation)."""
    global _APP_DB_INSTANCE
    with _APP_DB_LOCK:
        _APP_DB_INSTANCE = None
