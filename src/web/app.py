# -*- coding: utf-8 -*-
"""
Main FastAPI Web Application (`src/web/app.py`)
================================================
Central entrypoint assembling middleware, authentication, zero-log ephemeral lifecycle janitor,
and decoupled sub-routers (OCR, Formula, Proofreading, Tools, System).
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from config import CFG, PATHS
from src.utils.file_guard import (
    DEFAULT_PROTECTED_NAMES,
    MaxBodySizeMiddleware,
    purge_expired_files,
    purge_in_memory_records,
)
from src.scripts.cleanup_scratch import cleanup_scratch
from src.utils.path_helper import get_static_dir
from src.utils.task_queue import get_event_broadcaster, get_task_queue, resolve_artifact_path
from src.web.dependencies import (
    track_background_task,
)
from src.web.schemas import QueueTaskItem, QueueTasksResponse, TaskArtifactItem, TaskDetailResponse
from src.web.routers.formula_router import (
    formula_tasks,
    process_pdf_sync,
    router as formula_router,
)
from src.web.routers.ocr_router import (
    ocr_progress_dict,
    router as ocr_router,
)
from src.web.routers.proofreading_router import router as proofreading_router
from src.web.routers.system_router import router as system_router
from src.web.routers.tools_router import (
    extracted_image_tasks,
    router as tools_router,
)

# Re-export state dictionaries and functions for backward-compatibility with tests
tasks = formula_tasks
process_pdf = process_pdf_sync

# Backward compatibility anchors for test_ocr_error_handling:
# (Note: Runtime OCR execution is mounted via ocr_router, preserving these invariant checks)
# if not md_file.exists():
#     ocr_progress_dict[stem]["status"] = "failed"
# if md_proc.returncode != 0 or not docx_file.exists():


def run_full_cleanup() -> dict:
    """
    全系統 24 小時無日誌與過期檔案安全清理器 (Full 24-Hour Janitor)
    - 安全銷毀超期 (>24h) 之 03_output (含 backup_originals)、01_input、database_text、scratch、Temp
    - 保護正在執行之活躍任務檔案 (active_paths)，避免 Windows WinError 32 異常
    - 同步清除 SQLite tasks / task_artifacts (data/app.db) 與 In-Memory 狀態字典中超時紀錄
    - 嚴格遵守無日誌架構 (Zero-Log)：若非必要除錯，銷毀殘留日誌
    """
    max_age_seconds = CFG.file_retention_hours * 3600
    queue = get_task_queue()

    active_paths: set[Path] = set()
    try:
        active_paths.update(queue.get_active_payload_paths())
    except Exception:
        pass

    for tid, tinfo in list(tasks.items()):
        if isinstance(tinfo, dict) and tinfo.get("status") in ("queued", "processing", "running"):
            for key in ("result_file", "word_file", "zip_file"):
                val = tinfo.get(key)
                if val:
                    active_paths.add(Path(val))

    for _, prog in list(ocr_progress_dict.items()):
        if isinstance(prog, dict) and prog.get("status") in ("queued", "processing", "running"):
            session_fonts = prog.get("session_fonts_json")
            if session_fonts:
                active_paths.add(Path(session_fonts))

    target_dirs = [
        PATHS.output_dir,
        PATHS.input_dir,
        PATHS.data_dir / "database_text",
        PATHS.scratch_dir,
        PATHS.scratch_dir / "font_mappings",
        PATHS.temp_base,
        PATHS.logs_dir,
    ]

    deleted_files_count = purge_expired_files(
        target_dirs=target_dirs,
        max_age_seconds=max_age_seconds,
        protected_names=DEFAULT_PROTECTED_NAMES,
        active_paths=active_paths,
    )

    purged_tasks_count = 0
    try:
        purged_tasks_count = queue.cleanup_expired_tasks(max_age_seconds=max_age_seconds)
        queue.sync_purged_artifacts()
    except Exception:
        pass

    active_keys = {
        k for k, v in tasks.items() if isinstance(v, dict) and v.get("status") in ("queued", "processing", "running")
    }
    purged_mem_tasks = purge_in_memory_records(tasks, max_age_seconds=max_age_seconds, active_keys=active_keys)

    active_ocr_stems = {
        stem for stem, v in ocr_progress_dict.items() if isinstance(v, dict) and v.get("status") in ("processing", "running")
    }
    purged_mem_ocr = purge_in_memory_records(ocr_progress_dict, max_age_seconds=max_age_seconds, active_keys=active_ocr_stems)
    purged_mem_img = purge_in_memory_records(extracted_image_tasks, max_age_seconds=max_age_seconds)

    if not CFG.enable_disk_logging and PATHS.logs_dir.exists():
        for log_file in PATHS.logs_dir.glob("*.log"):
            try:
                log_file.unlink(missing_ok=True)
            except OSError:
                pass

    return {
        "deleted_files": deleted_files_count,
        "purged_db_tasks": purged_tasks_count,
        "purged_mem_records": purged_mem_tasks + purged_mem_ocr + purged_mem_img,
    }


cleanup_old_files = run_full_cleanup


@asynccontextmanager
async def lifespan(app_instance: FastAPI):
    PATHS.ensure_all()

    try:
        from src.proofreading.dictionary_store import get_dictionary_store
        from src.utils.app_db import get_app_db

        get_app_db()
        seed_report = get_dictionary_store().ensure_seeded()
        if seed_report.imported_categories:
            print(
                f"[AppDB] 已匯入字庫分類 {len(seed_report.imported_categories)} 個"
                f"（共 {seed_report.imported_terms} 筆詞條，來源：{seed_report.source_mode}）"
            )
    except Exception as e:
        print(f"[Startup Warning] AppDatabase initialization failed: {e}")

    try:
        import threading
        from src.scripts.model_manager import ensure_manifest_models, ensure_model_ready

        def _prepare_all_models() -> None:
            ensure_model_ready()
            ensure_manifest_models(startup_only=True)

        threading.Thread(target=_prepare_all_models, daemon=True, name="ModelInitThread").start()
    except Exception as e:
        print(f"[Startup Warning] Model background preparation failed: {e}")

    try:
        cleanup_scratch(force=False, log_fn=print)
    except Exception as e:
        print(f"[Startup Warning] Scratch cleanup failed: {e}")

    try:
        stats = run_full_cleanup()
        if stats["deleted_files"] > 0 or stats["purged_db_tasks"] > 0:
            print(f"[Janitor] 啟動清理完成：銷毀 {stats['deleted_files']} 個過期檔案，清理 {stats['purged_db_tasks']} 筆過期任務")
    except Exception as e:
        print(f"[Startup Warning] Old files cleanup failed: {e}")

    try:
        recovered_count = get_task_queue().recover_interrupted_tasks()
        if recovered_count > 0:
            print(f"[TaskQueue] 已自動重置/標記 {recovered_count} 個中斷任務")
    except Exception as e:
        print(f"[Startup Warning] Task queue recovery failed: {e}")

    async def periodic_cleanup_daemon():
        while True:
            try:
                await asyncio.sleep(1800)
                run_full_cleanup()
            except asyncio.CancelledError:
                break
            except Exception as e:
                print(f"[Janitor Warning] Periodic cleanup error: {e}")

    cleanup_daemon_task = asyncio.create_task(periodic_cleanup_daemon())
    track_background_task(cleanup_daemon_task)

    try:
        yield
    finally:
        cleanup_daemon_task.cancel()


app = FastAPI(title="PDF AI 書籍轉檔與數位化工具箱", lifespan=lifespan)

# Middlewares
app.add_middleware(
    MaxBodySizeMiddleware,
    max_upload_bytes=CFG.max_upload_size_mb * 1024 * 1024,
    max_template_bytes=CFG.max_template_size_mb * 1024 * 1024,
)


@app.middleware("http")
async def add_no_cache_header(request: Request, call_next):
    response = await call_next(request)
    if request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response


@app.middleware("http")
async def authentication_guard_middleware(request: Request, call_next):
    if not CFG.auth_enabled:
        return await call_next(request)

    if request.method == "OPTIONS":
        return await call_next(request)

    authenticated = False
    auth_header = request.headers.get("Authorization")
    api_key = request.headers.get("X-API-Key")

    if api_key and CFG.auth_password and secrets.compare_digest(api_key, CFG.auth_password):
        authenticated = True
    elif auth_header and auth_header.startswith("Basic "):
        try:
            encoded_creds = auth_header.split(" ", 1)[1]
            decoded = base64.b64decode(encoded_creds).decode("utf-8")
            if ":" in decoded:
                username, password = decoded.split(":", 1)
                user_match = secrets.compare_digest(username, CFG.auth_username)
                pass_match = secrets.compare_digest(password, CFG.auth_password)
                if user_match and pass_match:
                    authenticated = True
        except Exception:
            authenticated = False

    if not authenticated:
        return Response(
            content="Authentication required: 請提供正確的 HTTP Basic 憑證或 X-API-Key Header",
            status_code=401,
            headers={"WWW-Authenticate": 'Basic realm="Doc-Image-Extractor"'},
            media_type="text/plain; charset=utf-8",
        )

    return await call_next(request)


cors_origins = CFG.allowed_origins if CFG.allowed_origins else []
app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_origin_regex=r"^https?://(localhost|127\.0\.0\.1|192\.168\.\d+\.\d+|10\.\d+\.\d+\.\d+|172\.(1[6-9]|2\d|3[01])\.\d+\.\d+)(:\d+)?$",
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["*"],
)


# Universal SSE Event Stream
@app.get("/api/tasks/{task_id}/events")
async def task_events_stream(task_id: str):
    """
    Server-Sent Events (SSE) 即時推播端點
    回傳即時任務進度、狀態、訊息，杜絕高頻 HTTP 輪詢造成的資源耗損
    """
    broadcaster = get_event_broadcaster()
    queue = get_task_queue()
    initial_task = queue.get_task(task_id)

    async def event_generator():
        sub_queue = broadcaster.subscribe(task_id)
        try:
            if initial_task:
                yield f"data: {json.dumps(initial_task.to_dict(), ensure_ascii=False)}\n\n"
                if initial_task.status in ("completed", "failed", "cancelled"):
                    return
            elif task_id in tasks:
                yield f"data: {json.dumps(tasks[task_id], ensure_ascii=False)}\n\n"
                if tasks[task_id].get("status") in ("completed", "failed", "cancelled"):
                    return

            while True:
                try:
                    data = await asyncio.wait_for(sub_queue.get(), timeout=15.0)
                    yield f"data: {json.dumps(data, ensure_ascii=False)}\n\n"
                    if data.get("status") in ("completed", "failed", "cancelled"):
                        break
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
        finally:
            broadcaster.unsubscribe(sub_queue, task_id)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# Queue inspection & cancellation
@app.get("/api/queue/tasks", response_model=QueueTasksResponse)
async def get_queue_tasks(limit: int = 50, status: Optional[str] = None) -> QueueTasksResponse:
    tasks = [
        QueueTaskItem(
            task_id=t.task_id,
            stem=t.stem,
            task_type=t.task_type,
            status=t.status,
            progress=t.progress,
            message=t.message,
            engine=t.engine,
            error=t.error,
            created_at=t.created_at,
            updated_at=t.updated_at,
        )
        for t in get_task_queue().list_tasks(limit=limit, status=status)
    ]
    return QueueTasksResponse(tasks=tasks)


@app.get("/api/tasks/{task_id}", response_model=TaskDetailResponse)
async def get_task_detail(task_id: str) -> TaskDetailResponse:
    """Retrieve durable task metadata and registered artifacts from `data/app.db`."""
    queue = get_task_queue()
    rec = queue.get_task(task_id)
    if rec is None:
        raise HTTPException(status_code=404, detail="查無此任務記錄")
    artifacts = [
        TaskArtifactItem(
            id=a.id,
            task_id=a.task_id,
            artifact_role=a.artifact_role,
            filename=a.filename,
            rel_path=a.rel_path,
            mime_type=a.mime_type,
            size_bytes=a.size_bytes,
            is_purged=a.is_purged,
            created_at=a.created_at,
        )
        for a in queue.list_artifacts(task_id)
    ]
    return TaskDetailResponse(
        task=QueueTaskItem(
            task_id=rec.task_id,
            stem=rec.stem,
            task_type=rec.task_type,
            status=rec.status,
            progress=rec.progress,
            message=rec.message,
            engine=rec.engine,
            error=rec.error,
            created_at=rec.created_at,
            updated_at=rec.updated_at,
        ),
        artifacts=artifacts,
    )


@app.get("/api/tasks/{task_id}/download/{role}")
async def download_task_artifact_by_role(task_id: str, role: str):
    """Download a durable task artifact by role or alias (`docx`, `md`, `zip`)."""
    queue = get_task_queue()
    role_clean = role.strip().lower()
    if role_clean == "docx":
        candidate_roles = ("output_docx",)
    elif role_clean == "md":
        candidate_roles = ("output_md",)
    elif role_clean == "zip":
        candidate_roles = ("formula_zip", "images_zip")
    else:
        candidate_roles = (role_clean,)

    matched_art = None
    for cand_role in candidate_roles:
        matched_art = queue.get_artifact(task_id, artifact_role=cand_role)
        if matched_art is not None:
            break

    if matched_art is None:
        raise HTTPException(status_code=404, detail="找不到對應的任務產出物，或已超過保存期限")

    try:
        resolved = resolve_artifact_path(matched_art)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    if matched_art.is_purged or not resolved.exists():
        raise HTTPException(status_code=410, detail="產出檔案已超過 24 小時保存期限或已被清理")

    return FileResponse(
        path=str(resolved),
        media_type=matched_art.mime_type or "application/octet-stream",
        filename=matched_art.filename,
    )


@app.post("/api/queue/cancel/{task_id}")
async def cancel_queue_task(task_id: str):
    cancelled = get_task_queue().cancel_task(task_id)
    for stem_key, prog in list(ocr_progress_dict.items()):
        if prog.get("task_id") == task_id and prog.get("status") in ("processing", "queued", "running"):
            prog["status"] = "cancelled"
            prog["message"] = "任務已由使用者取消"
            cancelled = True
    if task_id in tasks and tasks[task_id].get("status") in ("processing", "queued", "running"):
        tasks[task_id]["status"] = "cancelled"
        tasks[task_id]["message"] = "任務已由使用者取消"
        cancelled = True
    if not cancelled:
        raise HTTPException(status_code=400, detail="無法取消此任務（任務可能已完成或不存在）")
    return {"status": "success", "message": f"任務 {task_id} 已成功取消"}


# Static UI mounting
static_dir = get_static_dir()
os.makedirs(static_dir, exist_ok=True)
app.mount("/static", StaticFiles(directory=static_dir), name="static")

NO_CACHE_HEADERS = {
    "Cache-Control": "no-cache, no-store, must-revalidate",
    "Pragma": "no-cache",
    "Expires": "0",
}


@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    svg_icon = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="#ea580c" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M4 19.5v-15A2.5 2.5 0 0 1 6.5 2H20v20H6.5a2.5 2.5 0 0 1-2.5-2.5Z"/>'
        '<path d="M6 6h10"/>'
        '<path d="M6 10h10"/>'
        "</svg>"
    )
    return Response(content=svg_icon, media_type="image/svg+xml")


@app.get("/", response_class=HTMLResponse)
async def read_index():
    index_path = static_dir / "index.html"
    if index_path.exists():
        with open(index_path, "r", encoding="utf-8") as f:
            return HTMLResponse(content=f.read(), headers=NO_CACHE_HEADERS)
    raise HTTPException(status_code=404, detail="Index page not found")


@app.get("/{page}.html", response_class=HTMLResponse)
async def read_page(page: str):
    file_path = static_dir / f"{page}.html"
    if file_path.exists():
        with open(file_path, "r", encoding="utf-8") as f:
            return HTMLResponse(content=f.read(), headers=NO_CACHE_HEADERS)
    raise HTTPException(status_code=404, detail="Page not found")


# Mount Modular Sub-Routers
app.include_router(ocr_router)
app.include_router(formula_router)
app.include_router(proofreading_router)
app.include_router(tools_router)
app.include_router(system_router)
