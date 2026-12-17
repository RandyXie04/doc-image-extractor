# -*- coding: utf-8 -*-
"""
Offline Proofreading Workbench Router (`src/web/routers/proofreading_router.py`)
===============================================================================
FastAPI endpoints for P1 offline proofreading (`proofreading.html`):
- Dictionary category listing, NAS/local seed rescanning, and read-only search.
- `.docx` two-stage scan (file upload or handoff from OCR output `stem`).
- Lazy paginated occurrence inspection (50 items/page) & lossless Word export.
"""

from __future__ import annotations

import json
import re
import uuid
from pathlib import Path
from typing import List, Optional

from fastapi import APIRouter, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse

from config import CFG, PATHS
from src.proofreading.dictionary_store import (
    DuplicateTermError,
    GlossaryTermRecord,
    TermNotFoundError,
    get_dictionary_store,
)
from src.proofreading.docx_proofreader import (
    export_session_docx,
    get_session_occurrences,
    resolve_session_download_path,
    scan_docx_to_session,
)
from src.utils.file_guard import save_upload_file_safely
from src.web.schemas import (
    ProofreadingBackupStatusResponse,
    ProofreadingCategoriesResponse,
    ProofreadingCategoryItem,
    ProofreadingCrossCategoryWarning,
    ProofreadingDuplicateCheckResponse,
    ProofreadingExportRequest,
    ProofreadingExportResponse,
    ProofreadingImportConflictItem,
    ProofreadingOccurrencesPageResponse,
    ProofreadingRescanResponse,
    ProofreadingScanResponse,
    ProofreadingTermCreateRequest,
    ProofreadingTermDeleteResponse,
    ProofreadingTermItem,
    ProofreadingTermMutationResponse,
    ProofreadingTermSearchResponse,
    ProofreadingTermUpdateRequest,
)

router = APIRouter(prefix="/api/proofreading", tags=["proofreading"])

_DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
_SAFE_STEM_RE = re.compile(r"^[A-Za-z0-9_.\-\u4e00-\u9fff()（）\[\]【】 ]{1,200}$")


def _parse_category_ids(raw_category_ids: str) -> List[str]:
    stripped = (raw_category_ids or "").strip()
    if not stripped:
        return []
    if stripped.startswith("["):
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise HTTPException(status_code=400, detail=f"category_ids JSON 格式錯誤: {exc}") from exc
        if not isinstance(parsed, list):
            raise HTTPException(status_code=400, detail="category_ids 必須為陣列")
        return [str(item).strip() for item in parsed if str(item).strip()]
    return [part.strip() for part in stripped.split(",") if part.strip()]


@router.get("/categories", response_model=ProofreadingCategoriesResponse)
async def list_proofreading_categories() -> ProofreadingCategoriesResponse:
    """List seeded glossary categories; auto-seeds on first access if empty."""
    store = get_dictionary_store()
    store.ensure_seeded()
    _, source_mode = store.resolve_seed_dir()
    categories = store.list_categories()
    return ProofreadingCategoriesResponse(
        source_mode="nas" if source_mode == "nas" else "local_seed",
        categories=[
            ProofreadingCategoryItem(
                id=c.id,
                name=c.name,
                priority=c.priority,
                is_default_checked=c.is_default_checked,
                term_count=c.term_count,
                nas_sync_status=c.nas_sync_status,  # type: ignore[arg-type]
                last_exported_at=c.last_exported_at,
            )
            for c in categories
        ],
    )


@router.post("/dictionaries/rescan", response_model=ProofreadingRescanResponse)
async def rescan_proofreading_dictionaries() -> ProofreadingRescanResponse:
    """Import newly added seed CSV categories without overwriting existing SQLite categories."""
    store = get_dictionary_store()
    report = store.rescan_new_seed_categories()
    return ProofreadingRescanResponse(
        source_mode="nas" if report.source_mode == "nas" else "local_seed",
        imported_categories=report.imported_categories,
        skipped_categories=report.skipped_categories,
        imported_terms=report.imported_terms,
        skipped_rows=report.skipped_rows,
        conflict_count=len(report.conflicts),
        conflicts=[
            ProofreadingImportConflictItem(
                normalized_key=c.normalized_key,
                source_term=c.source_term,
                incoming_category=c.incoming_category,
                incoming_target=c.incoming_target,
                existing_category=c.existing_category,
                existing_target=c.existing_target,
            )
            for c in report.conflicts[:100]
        ],
    )


def _to_term_item(t: GlossaryTermRecord) -> ProofreadingTermItem:
    return ProofreadingTermItem(
        id=t.id,
        category_id=t.category_id,
        category_name=t.category_name,
        source_term=t.source_term,
        normalized_key=t.normalized_key,
        target_term=t.target_term,
        action_type=t.action_type,
        note=t.note,
        updated_by_label=t.updated_by_label,
        updated_at=t.updated_at,
    )


@router.get("/terms", response_model=ProofreadingTermSearchResponse)
async def search_proofreading_terms(
    q: str = "",
    category_id: Optional[str] = None,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> ProofreadingTermSearchResponse:
    """Search across all seeded glossary terms."""
    store = get_dictionary_store()
    store.ensure_seeded()
    total, items = store.search_terms(
        query=q,
        category_id=(category_id or "").strip() or None,
        limit=limit,
        offset=offset,
    )
    return ProofreadingTermSearchResponse(
        total=total,
        limit=limit,
        offset=offset,
        items=[_to_term_item(t) for t in items],
    )


@router.get("/terms/check-duplicate", response_model=ProofreadingDuplicateCheckResponse)
async def check_duplicate_proofreading_term(
    q: str = "",
    exclude_term_id: Optional[int] = Query(None, ge=1),
) -> ProofreadingDuplicateCheckResponse:
    """Check across all categories for matching `source_term` or OpenCC `normalized_key`."""
    store = get_dictionary_store()
    store.ensure_seeded()
    norm_key, matches = store.check_duplicates(q, exclude_term_id=exclude_term_id)
    return ProofreadingDuplicateCheckResponse(
        query=q.strip(),
        normalized_key=norm_key,
        matches=[_to_term_item(m) for m in matches],
    )


@router.post("/terms", response_model=ProofreadingTermMutationResponse)
async def create_proofreading_term(req: ProofreadingTermCreateRequest) -> ProofreadingTermMutationResponse:
    """Create a glossary term inside SQLite and queue non-blocking CSV backup."""
    store = get_dictionary_store()
    store.ensure_seeded()
    try:
        res = store.create_term(
            req.category_id,
            req.source_term,
            req.target_term,
            action_type=req.action_type,
            note=req.note,
            updated_by_label=req.updated_by_label,
        )
    except TermNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except DuplicateTermError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    return ProofreadingTermMutationResponse(
        term=_to_term_item(res.term),
        cross_category_warnings=[
            ProofreadingCrossCategoryWarning(
                term_id=w.term_id,
                category_id=w.category_id,
                category_name=w.category_name,
                source_term=w.source_term,
                target_term=w.target_term,
                action_type=w.action_type,
            )
            for w in res.cross_category_warnings
        ],
        backup_mode=res.backup_mode,
        nas_sync_status=res.nas_sync_status,
    )


@router.put("/terms/{term_id}", response_model=ProofreadingTermMutationResponse)
async def update_proofreading_term(
    term_id: int,
    req: ProofreadingTermUpdateRequest,
) -> ProofreadingTermMutationResponse:
    """Update a glossary term inside SQLite and queue non-blocking CSV backup."""
    store = get_dictionary_store()
    store.ensure_seeded()
    try:
        res = store.update_term(
            term_id,
            req.category_id,
            req.source_term,
            req.target_term,
            action_type=req.action_type,
            note=req.note,
            updated_by_label=req.updated_by_label,
        )
    except TermNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except DuplicateTermError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    return ProofreadingTermMutationResponse(
        term=_to_term_item(res.term),
        cross_category_warnings=[
            ProofreadingCrossCategoryWarning(
                term_id=w.term_id,
                category_id=w.category_id,
                category_name=w.category_name,
                source_term=w.source_term,
                target_term=w.target_term,
                action_type=w.action_type,
            )
            for w in res.cross_category_warnings
        ],
        backup_mode=res.backup_mode,
        nas_sync_status=res.nas_sync_status,
    )


@router.delete("/terms/{term_id}", response_model=ProofreadingTermDeleteResponse)
async def delete_proofreading_term(term_id: int) -> ProofreadingTermDeleteResponse:
    """Delete a glossary term inside SQLite and queue non-blocking CSV backup."""
    store = get_dictionary_store()
    store.ensure_seeded()
    try:
        res = store.delete_term(term_id)
    except TermNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    return ProofreadingTermDeleteResponse(
        deleted_term_id=res.deleted_term_id,
        category_id=res.category_id,
        backup_mode=res.backup_mode,
        nas_sync_status=res.nas_sync_status,
    )


@router.get("/backup/status", response_model=ProofreadingBackupStatusResponse)
async def get_proofreading_backup_status() -> ProofreadingBackupStatusResponse:
    """Inspect current CSV backup mode (`local_backup` vs `nas`) and pending queue."""
    store = get_dictionary_store()
    store.ensure_seeded()
    summary = store.get_backup_status()
    return ProofreadingBackupStatusResponse(
        backup_mode=summary.backup_mode,
        nas_configured=summary.nas_configured,
        pending_categories=summary.pending_categories,
        synced_categories=summary.synced_categories,
        last_exported_at=summary.last_exported_at,
        last_error=summary.last_error,
    )


@router.post("/backup/sync", response_model=ProofreadingBackupStatusResponse)
async def sync_proofreading_backups(force_all: bool = Query(False)) -> ProofreadingBackupStatusResponse:
    """Flush pending category CSV backups (or all categories when `force_all=true`)."""
    store = get_dictionary_store()
    store.ensure_seeded()
    summary = store.sync_pending_backups(force_all=force_all)
    return ProofreadingBackupStatusResponse(
        backup_mode=summary.backup_mode,
        nas_configured=summary.nas_configured,
        pending_categories=summary.pending_categories,
        synced_categories=summary.synced_categories,
        last_exported_at=summary.last_exported_at,
        last_error=summary.last_error,
    )


@router.post("/scan", response_model=ProofreadingScanResponse)
async def scan_docx_for_proofreading(
    file: Optional[UploadFile] = File(None),
    ocr_stem: Optional[str] = Form(None),
    opencc_enabled: bool = Form(True),
    category_ids: str = Form("[]"),
) -> ProofreadingScanResponse:
    """
    Scan an uploaded `.docx` or finished OCR `.docx` (`ocr_stem`) with optional
    OpenCC `s2twp` conversion and selected glossary categories.
    """
    store = get_dictionary_store()
    store.ensure_seeded()

    selected_ids = _parse_category_ids(category_ids)
    rules = store.load_active_rules(selected_ids, opencc_enabled=opencc_enabled)

    temp_upload_path: Optional[Path] = None
    try:
        if file is not None and (file.filename or "").strip():
            orig_filename = Path(file.filename or "document.docx").name
            if not orig_filename.lower().endswith(".docx"):
                raise HTTPException(status_code=400, detail="校對工作台僅支援 .docx Word 檔案")
            upload_dir = PATHS.proofread_sessions_dir / "_uploads"
            upload_dir.mkdir(parents=True, exist_ok=True)
            temp_upload_path = upload_dir / f"{uuid.uuid4().hex}_{orig_filename}"
            await save_upload_file_safely(file, temp_upload_path, max_mb=CFG.max_upload_size_mb)
            source_docx = temp_upload_path
        elif ocr_stem and ocr_stem.strip():
            stem_clean = ocr_stem.strip()
            if "/" in stem_clean or "\\" in stem_clean or ".." in stem_clean or not _SAFE_STEM_RE.fullmatch(stem_clean):
                raise HTTPException(status_code=400, detail="無效的整稿識別碼 (stem)")
            output_root = PATHS.output_dir.resolve()
            candidate = (output_root / f"{stem_clean}.docx").resolve()
            if not candidate.is_relative_to(output_root) or not candidate.exists():
                raise HTTPException(status_code=404, detail="找不到對應的全自動整稿 Word 檔案，可能已逾期清理")
            source_docx = candidate
            orig_filename = candidate.name
        else:
            raise HTTPException(status_code=400, detail="請上傳 .docx 檔案，或指定全自動整稿的 stem")

        result = scan_docx_to_session(
            source_docx,
            orig_filename,
            rules,
            opencc_enabled=opencc_enabled,
        )
        return ProofreadingScanResponse(status="success", **result)
    finally:
        if temp_upload_path is not None and temp_upload_path.exists():
            try:
                temp_upload_path.unlink()
            except OSError:
                pass


@router.get("/sessions/{session_id}/occurrences", response_model=ProofreadingOccurrencesPageResponse)
async def list_session_group_occurrences(
    session_id: str,
    group_key: str,
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
) -> ProofreadingOccurrencesPageResponse:
    """Return 50-item paginated occurrences for one matched term group."""
    try:
        page = get_session_occurrences(session_id, group_key, offset=offset, limit=limit)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=410, detail=str(exc)) from exc
    return ProofreadingOccurrencesPageResponse(status="success", **page)


@router.post("/export", response_model=ProofreadingExportResponse)
async def export_proofread_docx(req: ProofreadingExportRequest) -> ProofreadingExportResponse:
    """Apply accepted edits right-to-left and prepare clean `.docx` for download."""
    try:
        result = export_session_docx(
            req.session_id,
            excluded_group_keys=req.excluded_group_keys,
            excluded_occurrence_ids=req.excluded_occurrence_ids,
            conflict_resolutions=req.conflict_resolutions,
            write_flag_marker=req.write_flag_marker,
            enable_track_changes=req.enable_track_changes,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=410, detail=str(exc)) from exc

    out_path = Path(result["output_path"]).resolve()
    root_resolved = PATHS.root.resolve()
    try:
        source_rel = out_path.relative_to(root_resolved).as_posix()
    except ValueError:
        source_rel = f"data/03_output/proofread_sessions/{req.session_id}/{result['filename']}"

    return ProofreadingExportResponse(
        status="success",
        session_id=req.session_id,
        filename=str(result["filename"]),
        source_path=source_rel,
        download_url=f"/api/proofreading/sessions/{req.session_id}/download",
        applied_count=int(result["applied_count"]),
        flagged_count=int(result["flagged_count"]),
        track_changes_enabled=bool(result.get("track_changes_enabled", req.enable_track_changes)),
    )


@router.get("/sessions/{session_id}/download")
async def download_proofread_docx(session_id: str) -> FileResponse:
    """Download the exported clean `.docx` from an active proofreading session."""
    try:
        out_path, filename = resolve_session_download_path(session_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    return FileResponse(
        path=str(out_path),
        media_type=_DOCX_MIME,
        filename=filename,
    )
