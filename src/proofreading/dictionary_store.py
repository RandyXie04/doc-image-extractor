# -*- coding: utf-8 -*-
"""
Unified Proofreading Dictionary Store (`src/proofreading/dictionary_store.py`)
=============================================================================
Manages publisher glossaries inside `data/app.db` (`glossary_categories` and
`glossary_terms`):
- Auto-seeds `word_pairs.txt` into 2 default categories (`統一用字表` + `人工覆核提醒`),
  merging single-char Hanzi variants into `統一用字表` and dropping non-Hanzi
  single-char quotes / fullwidth digits already handled at extraction time.
- Detects cross-category `normalized_key` collisions during CSV/seed import and
  surfaces `ImportConflict` reports rather than silently accumulating runtime conflicts.
- Handles `UTF-8-BOM`, `UTF-8`, and Windows Excel `Big5 / CP950` cleanly.
"""

from __future__ import annotations

import csv
import io
import re
import threading
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Literal, Optional, Sequence, Tuple

import opencc  # type: ignore[import-untyped]

from config import CFG, PATHS
from src.utils.app_db import AppDatabase, get_app_db

ActionType = Literal["replace", "flag_review", "replace_and_flag"]

DEFAULT_UNIFIED_CATEGORY = "統一用字表"
FLAG_REVIEW_CATEGORY = "人工覆核提醒"

_CATEGORY_META_DEFAULTS: Dict[str, Tuple[int, int]] = {
    DEFAULT_UNIFIED_CATEGORY: (10, 1),
    FLAG_REVIEW_CATEGORY: (30, 1),
}
_SPECIALIZED_CATEGORY_PRIORITY = 50

_HANZI_CHAR_RE = re.compile(
    r"[\u4e00-\u9fff\u3400-\u4dbf\uf900-\ufaff\U00020000-\U0002ceaf]"
)

_HEADER_LEFT_TOKENS = frozenset({
    "原詞", "原词", "待修正", "待修正字詞", "待修正词",
    "錯誤詞", "错误词", "舊詞", "旧词", "簡體", "简体",
    "source", "source_term", "src", "left",
})
_HEADER_RIGHT_TOKENS = frozenset({
    "新詞", "新词", "標準用字", "标准用字", "目標詞", "目标词",
    "正確詞", "正确词", "繁體", "繁体", "社內標準用字",
    "target", "target_term", "dst", "right",
})

_OPENCC_LOCK = threading.RLock()
_OPENCC_INSTANCE: Optional[opencc.OpenCC] = None


def get_opencc_s2twp() -> opencc.OpenCC:
    """Return process-wide cached OpenCC('s2twp') converter."""
    global _OPENCC_INSTANCE
    with _OPENCC_LOCK:
        if _OPENCC_INSTANCE is None:
            _OPENCC_INSTANCE = opencc.OpenCC("s2twp")
        return _OPENCC_INSTANCE


def normalize_term_key(text: str) -> str:
    """Normalize a term using OpenCC s2twp for post-conversion matching."""
    cleaned = text.strip()
    if not cleaned:
        return ""
    return str(get_opencc_s2twp().convert(cleaned))


def _category_uuid(name: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_DNS, f"doc-image-extractor.glossary.{name}"))


def _read_text_with_fallback(file_path: Path) -> str:
    """Decode text using utf-8-sig -> utf-8 -> cp950 (Big5) without mojibake."""
    raw = file_path.read_bytes()
    last_err: Optional[Exception] = None
    for enc in ("utf-8-sig", "utf-8", "cp950"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError as exc:
            last_err = exc
    raise ValueError(f"無法識別檔案編碼（僅支援 UTF-8-BOM / UTF-8 / Big5 CP950）: {file_path}") from last_err


def _is_header_row(col0: str, col1: str) -> bool:
    left = col0.strip().lstrip("\ufeff").lower()
    right = col1.strip().lower()
    return left in _HEADER_LEFT_TOKENS and right in _HEADER_RIGHT_TOKENS


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


@dataclass(frozen=True)
class CategorySummary:
    id: str
    name: str
    priority: int
    is_default_checked: bool
    term_count: int
    nas_sync_status: str = "synced"
    last_exported_at: Optional[str] = None


@dataclass(frozen=True)
class GlossaryTermRecord:
    id: int
    category_id: str
    category_name: str
    source_term: str
    normalized_key: str
    target_term: str
    action_type: ActionType
    note: str = ""
    updated_by_label: str = "線上編輯"
    updated_at: str = ""


@dataclass(frozen=True)
class ConflictCandidate:
    category_id: str
    category_name: str
    priority: int
    source_term: str
    target_term: str
    action_type: ActionType
    note: str = ""


@dataclass(frozen=True)
class ActiveRule:
    match_key: str
    source_display: str
    target_term: str
    action_type: ActionType
    category_id: str
    category_name: str
    has_conflict: bool
    candidates: Tuple[ConflictCandidate, ...]


@dataclass(frozen=True)
class ImportConflict:
    normalized_key: str
    source_term: str
    incoming_category: str
    incoming_target: str
    existing_category: str
    existing_target: str


@dataclass
class SeedImportReport:
    source_mode: str = "local_seed"
    imported_categories: List[str] = field(default_factory=list)
    skipped_categories: List[str] = field(default_factory=list)
    imported_terms: int = 0
    skipped_rows: int = 0
    conflicts: List[ImportConflict] = field(default_factory=list)


@dataclass(frozen=True)
class _PreparedTermRow:
    category_name: str
    source_term: str
    normalized_key: str
    target_term: str
    action_type: ActionType
    note: str


class DictionaryStore:
    """Repository for glossary categories, terms, seed imports, and active matching rules."""

    def __init__(
        self,
        db: Optional[AppDatabase] = None,
        seed_dir: Optional[Path] = None,
        nas_dir: Optional[Path] = None,
    ) -> None:
        self.db = db if db is not None else get_app_db()
        self._seed_dir = Path(seed_dir) if seed_dir is not None else PATHS.seed_dictionaries_dir
        self._nas_dir_override = Path(nas_dir) if nas_dir is not None else None
        self._seed_lock = threading.RLock()

    def resolve_seed_dir(self) -> Tuple[Path, str]:
        """Resolve NAS seed folder when configured and reachable; otherwise fall back to local seed_csv."""
        if self._nas_dir_override is not None:
            if self._nas_dir_override.exists() and self._nas_dir_override.is_dir():
                return (self._nas_dir_override, "nas")
        else:
            env_nas = CFG.proofreading_nas_dict_dir.strip()
            if env_nas:
                nas_path = Path(env_nas)
                try:
                    if nas_path.exists() and nas_path.is_dir():
                        return (nas_path, "nas")
                except OSError:
                    pass
        return (self._seed_dir, "local_seed")

    def _classify_pair(
        self,
        raw_src: str,
        raw_dst: str,
        note: str,
        *,
        default_category: str,
        split_tracks: bool,
    ) -> Optional[_PreparedTermRow]:
        src = raw_src.strip()
        dst = raw_dst.strip()
        note_clean = note.strip()
        if not src or not dst:
            return None
        if src == dst:
            return None

        if dst.startswith("▼"):
            clean_dst = dst.lstrip("▼").strip()
            if not clean_dst:
                return None
            norm_key = normalize_term_key(src)
            target_cat = FLAG_REVIEW_CATEGORY if split_tracks else default_category
            action: ActionType = (
                "flag_review"
                if (src == clean_dst or norm_key == clean_dst)
                else "replace_and_flag"
            )
            return _PreparedTermRow(
                category_name=target_cat,
                source_term=src,
                normalized_key=norm_key,
                target_term=clean_dst,
                action_type=action,
                note=note_clean,
            )

        norm_key = normalize_term_key(src)
        if len(src) == 1 and len(dst) == 1:
            if not _HANZI_CHAR_RE.fullmatch(src):
                # Drop curly quotes and fullwidth digits handled at extraction/punctuation stages
                return None
            if norm_key == dst:
                return None

        return _PreparedTermRow(
            category_name=default_category,
            source_term=src,
            normalized_key=norm_key,
            target_term=dst,
            action_type="replace",
            note=note_clean,
        )

    def _existing_category_names(self) -> set[str]:
        with self.db.connection() as conn:
            rows = conn.execute("SELECT name FROM glossary_categories").fetchall()
            return {str(r["name"]) for r in rows}

    def find_cross_category_conflicts(
        self,
        normalized_keys: Sequence[str],
        *,
        exclude_category_name: Optional[str] = None,
    ) -> Dict[str, Tuple[str, str]]:
        """
        Check whether any `normalized_key` already exists in another category.
        Returns `{normalized_key: (existing_category_name, existing_target_term)}`.
        """
        unique_keys = [k for k in dict.fromkeys(normalized_keys) if k]
        if not unique_keys:
            return {}

        conflicts: Dict[str, Tuple[str, str]] = {}
        chunk_size = 500
        with self.db.connection() as conn:
            for idx in range(0, len(unique_keys), chunk_size):
                batch = unique_keys[idx : idx + chunk_size]
                placeholders = ",".join("?" for _ in batch)
                params: List[object] = list(batch)
                exclude_sql = ""
                if exclude_category_name:
                    exclude_sql = " AND c.name != ?"
                    params.append(exclude_category_name)

                rows = conn.execute(
                    f"""
                    SELECT t.normalized_key, c.name AS category_name, t.target_term
                    FROM glossary_terms t
                    JOIN glossary_categories c ON c.id = t.category_id
                    WHERE t.normalized_key IN ({placeholders}) {exclude_sql}
                    ORDER BY c.priority DESC, t.id ASC
                    """,
                    params,
                ).fetchall()
                for r in rows:
                    key = str(r["normalized_key"])
                    if key not in conflicts:
                        conflicts[key] = (str(r["category_name"]), str(r["target_term"]))
        return conflicts

    def _insert_grouped_rows(
        self,
        grouped_rows: Dict[str, List[_PreparedTermRow]],
        *,
        source_mode: str,
        skip_if_exists: bool,
        skipped_base: int = 0,
    ) -> SeedImportReport:
        report = SeedImportReport(source_mode=source_mode, skipped_rows=skipped_base)
        existing_cats = self._existing_category_names()

        # Import 人工覆核提醒 before 統一用字表 so ▼ review rules take precedence on overlaps
        ordered_cat_names = sorted(
            grouped_rows.keys(),
            key=lambda name: (0 if name == FLAG_REVIEW_CATEGORY else (2 if name == DEFAULT_UNIFIED_CATEGORY else 1), name),
        )

        for cat_name in ordered_cat_names:
            rows = grouped_rows[cat_name]
            if not rows:
                continue
            if skip_if_exists and cat_name in existing_cats:
                report.skipped_categories.append(cat_name)
                continue

            existing_conflicts = self.find_cross_category_conflicts(
                [r.normalized_key for r in rows],
                exclude_category_name=cat_name,
            )
            filtered_rows: List[_PreparedTermRow] = []
            for r in rows:
                conflict_hit = existing_conflicts.get(r.normalized_key)
                if conflict_hit is not None:
                    existing_cat, existing_target = conflict_hit
                    report.conflicts.append(
                        ImportConflict(
                            normalized_key=r.normalized_key,
                            source_term=r.source_term,
                            incoming_category=cat_name,
                            incoming_target=r.target_term,
                            existing_category=existing_cat,
                            existing_target=existing_target,
                        )
                    )
                    report.skipped_rows += 1
                    continue
                filtered_rows.append(r)

            if not filtered_rows:
                continue

            priority, is_default = _CATEGORY_META_DEFAULTS.get(
                cat_name,
                (10, 1) if cat_name == DEFAULT_UNIFIED_CATEGORY else (_SPECIALIZED_CATEGORY_PRIORITY, 0),
            )
            cat_id = _category_uuid(cat_name)

            # Prioritize rows whose normalized_key differs from target_term so
            # OpenCC-redundant rows never shadow genuine dictionary overrides on collision.
            ordered_rows = sorted(
                enumerate(filtered_rows),
                key=lambda item: (0 if item[1].normalized_key != item[1].target_term else 1, item[0]),
            )

            with self.db.transaction() as conn:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO glossary_categories
                        (id, name, priority, is_default_checked, nas_sync_status)
                    VALUES (?, ?, ?, ?, 'synced')
                    """,
                    (cat_id, cat_name, priority, is_default),
                )
                row_cat = conn.execute(
                    "SELECT id FROM glossary_categories WHERE name = ?",
                    (cat_name,),
                ).fetchone()
                resolved_cat_id = str(row_cat["id"]) if row_cat is not None else cat_id

                before_changes = conn.total_changes
                conn.executemany(
                    """
                    INSERT OR IGNORE INTO glossary_terms
                        (category_id, source_term, normalized_key, target_term, action_type, note, updated_by_label)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            resolved_cat_id,
                            r.source_term,
                            r.normalized_key,
                            r.target_term,
                            r.action_type,
                            r.note,
                            "初始種子匯入",
                        )
                        for _, r in ordered_rows
                    ],
                )
                inserted_here = conn.total_changes - before_changes
                report.imported_terms += inserted_here
                report.skipped_rows += len(ordered_rows) - inserted_here

            report.imported_categories.append(cat_name)
            existing_cats.add(cat_name)

        return report

    def import_legacy_word_pairs(
        self,
        file_path: Path,
        *,
        skip_if_categories_exist: bool = True,
        source_mode: str = "local_seed",
    ) -> SeedImportReport:
        """Import legacy 7,607-row TSV (`word_pairs.txt`) into 統一用字表 + 人工覆核提醒."""
        content = _read_text_with_fallback(file_path)
        grouped: Dict[str, List[_PreparedTermRow]] = {}
        skipped = 0

        for line in content.splitlines():
            if not line.strip():
                skipped += 1
                continue
            cols = line.rstrip("\r\n").split("\t")
            if len(cols) < 2:
                skipped += 1
                continue
            if _is_header_row(cols[0], cols[1]):
                skipped += 1
                continue
            note = cols[2] if len(cols) >= 3 else ""
            prepared = self._classify_pair(
                cols[0],
                cols[1],
                note,
                default_category=DEFAULT_UNIFIED_CATEGORY,
                split_tracks=True,
            )
            if prepared is None:
                skipped += 1
                continue
            grouped.setdefault(prepared.category_name, []).append(prepared)

        return self._insert_grouped_rows(
            grouped,
            source_mode=source_mode,
            skip_if_exists=skip_if_categories_exist,
            skipped_base=skipped,
        )

    def import_csv_file(
        self,
        file_path: Path,
        *,
        skip_if_exists: bool = True,
        source_mode: str = "local_seed",
    ) -> SeedImportReport:
        """Import a categorized `.csv` glossary file using stem as category name."""
        category_name = file_path.stem.strip()
        if not category_name:
            return SeedImportReport(source_mode=source_mode)

        content = _read_text_with_fallback(file_path)
        reader = csv.reader(io.StringIO(content))
        grouped: Dict[str, List[_PreparedTermRow]] = {}
        skipped = 0

        for row_idx, cols in enumerate(reader):
            if len(cols) < 2:
                if any(c.strip() for c in cols):
                    skipped += 1
                continue
            if row_idx == 0 and _is_header_row(cols[0], cols[1]):
                skipped += 1
                continue
            note = cols[2] if len(cols) >= 3 else ""
            prepared = self._classify_pair(
                cols[0],
                cols[1],
                note,
                default_category=category_name,
                split_tracks=False,
            )
            if prepared is None:
                skipped += 1
                continue
            grouped.setdefault(prepared.category_name, []).append(prepared)

        return self._insert_grouped_rows(
            grouped,
            source_mode=source_mode,
            skip_if_exists=skip_if_exists,
            skipped_base=skipped,
        )

    def ensure_seeded(self) -> SeedImportReport:
        """Auto-seed missing categories on first startup or empty database."""
        with self._seed_lock:
            return self.rescan_new_seed_categories()

    def rescan_new_seed_categories(self) -> SeedImportReport:
        """Scan seed directory for `.csv` and `word_pairs.txt` and import only missing categories."""
        with self._seed_lock:
            seed_dir, source_mode = self.resolve_seed_dir()
            combined = SeedImportReport(source_mode=source_mode)
            if not seed_dir.exists() or not seed_dir.is_dir():
                return combined

            legacy_tsv = seed_dir / "word_pairs.txt"
            if legacy_tsv.exists() and legacy_tsv.is_file():
                sub = self.import_legacy_word_pairs(
                    legacy_tsv,
                    skip_if_categories_exist=True,
                    source_mode=source_mode,
                )
                combined.imported_categories.extend(sub.imported_categories)
                combined.skipped_categories.extend(sub.skipped_categories)
                combined.imported_terms += sub.imported_terms
                combined.skipped_rows += sub.skipped_rows
                combined.conflicts.extend(sub.conflicts)

            for csv_path in sorted(seed_dir.glob("*.csv")):
                sub = self.import_csv_file(
                    csv_path,
                    skip_if_exists=True,
                    source_mode=source_mode,
                )
                combined.imported_categories.extend(sub.imported_categories)
                combined.skipped_categories.extend(sub.skipped_categories)
                combined.imported_terms += sub.imported_terms
                combined.skipped_rows += sub.skipped_rows
                combined.conflicts.extend(sub.conflicts)

            return combined

    def list_categories(self) -> List[CategorySummary]:
        """List all glossary categories ordered with 統一用字表 first."""
        with self.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT
                    c.id,
                    c.name,
                    c.priority,
                    c.is_default_checked,
                    c.nas_sync_status,
                    c.last_exported_at,
                    COUNT(t.id) AS term_count
                FROM glossary_categories c
                LEFT JOIN glossary_terms t ON t.category_id = c.id
                GROUP BY c.id
                ORDER BY
                    CASE WHEN c.name = ? THEN 0 WHEN c.name = ? THEN 1 ELSE 2 END,
                    c.is_default_checked DESC,
                    c.priority ASC,
                    c.name ASC
                """,
                (DEFAULT_UNIFIED_CATEGORY, FLAG_REVIEW_CATEGORY),
            ).fetchall()

        return [
            CategorySummary(
                id=str(r["id"]),
                name=str(r["name"]),
                priority=int(r["priority"]),
                is_default_checked=bool(r["is_default_checked"]),
                term_count=int(r["term_count"]),
                nas_sync_status=str(r["nas_sync_status"]),
                last_exported_at=str(r["last_exported_at"]) if r["last_exported_at"] else None,
            )
            for r in rows
        ]

    def search_terms(
        self,
        query: str = "",
        category_id: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> Tuple[int, List[GlossaryTermRecord]]:
        """Read-only parameterized search across all categories or one category."""
        clauses: List[str] = []
        params: List[object] = []

        q_clean = query.strip()
        if q_clean:
            pattern = f"%{_escape_like(q_clean)}%"
            clauses.append(
                "(t.source_term LIKE ? ESCAPE '\\' "
                "OR t.normalized_key LIKE ? ESCAPE '\\' "
                "OR t.target_term LIKE ? ESCAPE '\\' "
                "OR t.note LIKE ? ESCAPE '\\')"
            )
            params.extend([pattern, pattern, pattern, pattern])

        if category_id:
            clauses.append("t.category_id = ?")
            params.append(category_id)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        safe_limit = max(1, min(int(limit), 200))
        safe_offset = max(0, int(offset))

        with self.db.connection() as conn:
            count_row = conn.execute(
                f"SELECT COUNT(*) AS cnt FROM glossary_terms t {where_sql}",
                params,
            ).fetchone()
            total = int(count_row["cnt"]) if count_row is not None else 0

            rows = conn.execute(
                f"""
                SELECT
                    t.id,
                    t.category_id,
                    c.name AS category_name,
                    t.source_term,
                    t.normalized_key,
                    t.target_term,
                    t.action_type,
                    t.note,
                    t.updated_by_label,
                    t.updated_at
                FROM glossary_terms t
                JOIN glossary_categories c ON c.id = t.category_id
                {where_sql}
                ORDER BY c.priority DESC, LENGTH(t.source_term) DESC, t.id ASC
                LIMIT ? OFFSET ?
                """,
                [*params, safe_limit, safe_offset],
            ).fetchall()

        items = [
            GlossaryTermRecord(
                id=int(r["id"]),
                category_id=str(r["category_id"]),
                category_name=str(r["category_name"]),
                source_term=str(r["source_term"]),
                normalized_key=str(r["normalized_key"]),
                target_term=str(r["target_term"]),
                action_type=r["action_type"],  # type: ignore[arg-type]
                note=str(r["note"]),
                updated_by_label=str(r["updated_by_label"]),
                updated_at=str(r["updated_at"]),
            )
            for r in rows
        ]
        return (total, items)

    def load_active_rules(
        self,
        category_ids: Sequence[str],
        *,
        opencc_enabled: bool,
    ) -> Dict[str, ActiveRule]:
        """
        Compile active longest-match lookup rules for selected categories.
        Higher category priority overrides lower priority (`統一用字表` = 10 < specialized = 50).
        """
        unique_cat_ids = [cid for cid in dict.fromkeys(str(c).strip() for c in category_ids) if cid]
        if not unique_cat_ids:
            return {}

        placeholders = ",".join("?" for _ in unique_cat_ids)
        with self.db.connection() as conn:
            rows = conn.execute(
                f"""
                SELECT
                    t.category_id,
                    c.name AS category_name,
                    c.priority AS category_priority,
                    t.source_term,
                    t.normalized_key,
                    t.target_term,
                    t.action_type,
                    t.note
                FROM glossary_terms t
                JOIN glossary_categories c ON c.id = t.category_id
                WHERE t.category_id IN ({placeholders})
                """,
                unique_cat_ids,
            ).fetchall()

        candidates_by_key: Dict[str, List[ConflictCandidate]] = {}

        for r in rows:
            action: ActionType = r["action_type"]
            src = str(r["source_term"])
            norm_key = str(r["normalized_key"])
            target = str(r["target_term"])
            cand = ConflictCandidate(
                category_id=str(r["category_id"]),
                category_name=str(r["category_name"]),
                priority=int(r["category_priority"]),
                source_term=src,
                target_term=target,
                action_type=action,
                note=str(r["note"]),
            )

            if opencc_enabled:
                if not norm_key:
                    continue
                if action == "replace" and norm_key == target:
                    continue
                candidates_by_key.setdefault(norm_key, []).append(cand)
            else:
                if src and not (action == "replace" and src == target):
                    candidates_by_key.setdefault(src, []).append(cand)
                if norm_key and norm_key != src and not (action == "replace" and norm_key == target):
                    candidates_by_key.setdefault(norm_key, []).append(cand)

        active_rules: Dict[str, ActiveRule] = {}
        for match_key, all_cands in candidates_by_key.items():
            max_prio = max(c.priority for c in all_cands)
            top_cands = [c for c in all_cands if c.priority == max_prio]

            dedup_map: Dict[Tuple[str, str, str], ConflictCandidate] = {}
            for c in top_cands:
                dedup_map[(c.category_id, c.target_term, c.action_type)] = c

            unique_cands = tuple(
                sorted(dedup_map.values(), key=lambda c: (-c.priority, c.category_name, c.target_term))
            )
            distinct_outcomes = {(c.target_term, c.action_type) for c in unique_cands}
            chosen = unique_cands[0]

            active_rules[match_key] = ActiveRule(
                match_key=match_key,
                source_display=match_key,
                target_term=chosen.target_term,
                action_type=chosen.action_type,
                category_id=chosen.category_id,
                category_name=chosen.category_name,
                has_conflict=len(distinct_outcomes) > 1,
                candidates=unique_cands,
            )

        return active_rules


_DICT_STORE_LOCK = threading.RLock()
_DICT_STORE_INSTANCE: Optional[DictionaryStore] = None


def get_dictionary_store() -> DictionaryStore:
    """Return singleton DictionaryStore bound to the active AppDatabase."""
    global _DICT_STORE_INSTANCE
    current_db = get_app_db()
    with _DICT_STORE_LOCK:
        if _DICT_STORE_INSTANCE is None or _DICT_STORE_INSTANCE.db is not current_db:
            _DICT_STORE_INSTANCE = DictionaryStore(db=current_db)
        return _DICT_STORE_INSTANCE


def reset_dictionary_store_for_tests() -> None:
    """Reset the cached DictionaryStore singleton (intended strictly for test isolation)."""
    global _DICT_STORE_INSTANCE
    with _DICT_STORE_LOCK:
        _DICT_STORE_INSTANCE = None
