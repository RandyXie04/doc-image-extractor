# -*- coding: utf-8 -*-
"""
OCR Pipeline & Layout Reconstruction FastAPI Router (`src/web/routers/ocr_router.py`)
====================================================================================
Modularized from `src/web/app.py`.
Manages OCR subprocess execution, real-time progress tracking, font mapping,
and Word/Markdown output generation under the global GPU concurrency lock.
"""

from __future__ import annotations

import asyncio
from collections import deque
import json as _json
import logging
import os
import re
import shutil
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

import fitz  # PyMuPDF
from fastapi import APIRouter, BackgroundTasks, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import ValidationError

from src.utils.path_helper import strip_known_doc_extension
from src.utils.task_queue import (
    TaskRecord,
    TaskStatus,
    get_event_broadcaster,
    get_task_queue,
    resolve_artifact_path,
)
from src.web.dependencies import (
    CFG,
    PATHS,
    get_gpu_semaphore,
    save_upload_file_safely,
    track_background_task,
)
from src.web.schemas import (
    FontMappingSaveRequest,
    FontMappingSaveResponse,
    FontScanResponse,
    MarkdownRebuildRequest,
    MarkdownRebuildResponse,
    OcrProgressResponse,
    OcrRunStartResponse,
)

logger = logging.getLogger("ocr_router")
router = APIRouter(tags=["ocr_pipeline"])


def _resolve_ocr_output_dir() -> Path:
    """Resolve OCR output dir while honoring test path overrides on PATHS.output_dir."""
    default_prod_output = (Path(__file__).resolve().parents[3] / "data" / "03_output").resolve()
    if PATHS.output_dir.resolve() != default_prod_output:
        return PATHS.output_dir
    return PATHS.root / "data" / "03_output"


def _sanitize_file_id(file_id: Optional[str]) -> Optional[str]:
    if not file_id or not str(file_id).strip():
        return None
    raw_name = Path(str(file_id).strip()).name
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", raw_name).strip("._")
    return safe or None


def _get_font_mappings_dir() -> Path:
    return (PATHS.scratch_dir / "font_mappings").resolve()


def _get_session_fonts_path(file_id: Optional[str]) -> Optional[Path]:
    safe_id = _sanitize_file_id(file_id)
    if not safe_id:
        return None
    mappings_dir = _get_font_mappings_dir()
    target = (mappings_dir / f"{safe_id}.json").resolve()
    if not target.is_relative_to(mappings_dir):
        raise HTTPException(status_code=400, detail="無效的 file_id")
    return target


def _validate_output_stem(raw_stem: str) -> str:
    """Reject path separators, traversal tokens, or empty output stems."""
    candidate = str(raw_stem).strip()
    if (
        not candidate
        or candidate in (".", "..")
        or any(sep in candidate for sep in ("/", "\\", "..", ":"))
        or Path(candidate).name != candidate
    ):
        raise HTTPException(status_code=400, detail="無效的檔案名稱")
    return candidate


def _normalize_inline_style_mapping(raw_inline: Any) -> Dict[str, str]:
    if not isinstance(raw_inline, dict):
        return {}
    short_aliases = {
        "inline_superscript": "superscript",
        "inline_subscript": "subscript",
        "inline_italic": "italic",
    }
    normalized: Dict[str, str] = {}
    for canonical_key, short_key in short_aliases.items():
        val = raw_inline.get(canonical_key)
        if val is None and short_key in raw_inline:
            val = raw_inline.get(short_key)
        if isinstance(val, str) and val.strip():
            normalized[canonical_key] = val.strip()
        elif isinstance(val, dict):
            mode = str(val.get("mode") or "").strip().lower()
            if mode in ("direct", "ignore"):
                normalized[canonical_key] = mode
            elif val.get("style_id") and str(val["style_id"]).strip():
                normalized[canonical_key] = str(val["style_id"]).strip()
            elif val.get("style_name") and str(val["style_name"]).strip():
                normalized[canonical_key] = str(val["style_name"]).strip()
    return normalized


def _derive_style_mapping_from_session_json(session_data: Dict[str, Any]) -> Dict[str, Any]:
    role_to_key = {
        "h1": "h1",
        "h2": "h2",
        "h3": "h3",
        "h4": "h4",
        "正文": "body",
        "內文": "body",
        "body": "body",
        "圖說": "image_caption",
        "图说": "image_caption",
        "caption": "image_caption",
        "image_caption": "image_caption",
        "楷體": "kaiti",
        "楷体": "kaiti",
        "kaiti": "kaiti",
        "blockquote": "kaiti",
        "標粗": "bold",
        "标粗": "bold",
        "bold": "bold",
    }
    derived: Dict[str, Any] = {}
    for font_name, entry in session_data.items():
        if str(font_name).startswith("_") or not isinstance(entry, dict):
            continue
        docx_style = str(entry.get("docx_style") or "").strip()
        if not docx_style:
            continue
        raw_role = str(entry.get("role") or "").strip().lower()
        target_key = role_to_key.get(raw_role)
        if not target_key:
            if re.search(r"標題\s*1|heading\s*1", docx_style, re.I):
                target_key = "h1"
            elif re.search(r"標題\s*2|heading\s*2", docx_style, re.I):
                target_key = "h2"
            elif re.search(r"標題\s*3|heading\s*3", docx_style, re.I):
                target_key = "h3"
            elif re.search(r"標題\s*4|heading\s*4", docx_style, re.I):
                target_key = "h4"
            elif re.search(r"圖說|图说|caption", docx_style, re.I):
                target_key = "image_caption"
            elif re.search(r"楷|kai", docx_style, re.I):
                target_key = "kaiti"
            elif re.search(r"標粗|标粗|bold", docx_style, re.I):
                target_key = "bold"
            elif re.search(r"正文|內文|normal|body", docx_style, re.I):
                target_key = "body"
        if target_key and not derived.get(target_key):
            derived[target_key] = docx_style

    inline_map = _normalize_inline_style_mapping(session_data.get("_inline_style_mapping"))
    if inline_map:
        derived["inline_style_mapping"] = inline_map
    return derived


def _build_effective_style_mapping(
    base_mapping: Optional[Dict[str, Any]],
    session_fonts_path: Optional[Path],
) -> Dict[str, Any]:
    result: Dict[str, Any] = {}
    inline_map: Dict[str, str] = {}

    if isinstance(base_mapping, dict):
        key_aliases = {
            "h1": "h1",
            "h2": "h2",
            "h3": "h3",
            "h4": "h4",
            "body": "body",
            "kaiti": "kaiti",
            "image_caption": "image_caption",
            "caption": "image_caption",
            "bold": "bold",
        }
        for raw_k, raw_v in base_mapping.items():
            norm_k = key_aliases.get(str(raw_k).strip().lower())
            if norm_k and isinstance(raw_v, str) and raw_v.strip():
                result[norm_k] = raw_v.strip()
        inline_map.update(_normalize_inline_style_mapping(base_mapping.get("inline_style_mapping")))

    if session_fonts_path is not None and session_fonts_path.exists() and session_fonts_path.is_file():
        try:
            session_data = _json.loads(session_fonts_path.read_text(encoding="utf-8"))
        except Exception:
            session_data = {}
        if isinstance(session_data, dict):
            session_derived = _derive_style_mapping_from_session_json(session_data)
            for k in ("h1", "h2", "h3", "h4", "body", "kaiti", "image_caption", "bold"):
                val = session_derived.get(k)
                if isinstance(val, str) and val and not result.get(k):
                    result[k] = val
            session_inline = session_derived.get("inline_style_mapping")
            if isinstance(session_inline, dict):
                for ik, iv in session_inline.items():
                    if ik not in inline_map:
                        inline_map[ik] = iv

    if inline_map:
        result["inline_style_mapping"] = inline_map
    return result


def _parse_bool_flag(raw: Any, default: bool = False) -> bool:
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    s = str(raw).strip().lower()
    if s in ("true", "1", "yes", "on"):
        return True
    if s in ("false", "0", "no", "off", ""):
        return False
    return default


def _emit_font_suggest_diag(log_line: str) -> None:
    """Emit a single-line diagnostic log to both standard logger and CMD stdout."""
    logger.info(log_line)
    print(log_line, flush=True)

# Shared in-memory OCR progress tracking for backward-compatible polling
ocr_progress_dict: Dict[str, Dict[str, Any]] = {}

# Zero-Log in-memory cold-start & stage telemetry ring buffer (numeric/enum only; never filenames or text)
ocr_cold_start_metrics: deque[Dict[str, Any]] = deque(maxlen=20)

_METRIC_FLOAT_FIELDS = (
    "t_spawn_s",
    "t_import_s",
    "t_cuda_s",
    "t_load_layout_s",
    "t_load_det_s",
    "t_load_rec_s",
    "t_warm_layout_s",
    "t_warm_det_s",
    "t_warm_rec_s",
    "t_infer_layout_s",
    "t_infer_det_s",
    "t_infer_rec_s",
    "t_post_s",
    "t_docx_s",
    "t_total_s",
    "peak_reserved_vram_mb",
)


def finalize_ocr_cold_start_metric(raw: Dict[str, Any]) -> Dict[str, Any]:
    """Sanitize and finalize a Zero-Log cold-start metric record (no filenames/paths/content)."""
    raw_engine = str(raw.get("engine") or "auto").strip().lower()
    engine = raw_engine if raw_engine in ("auto", "pymupdf", "suryaocr") else "auto"

    raw_device = str(raw.get("device") or "cpu").strip().lower()
    device = raw_device if raw_device in ("cuda", "cpu") else "cpu"

    try:
        pages = max(0, int(raw.get("pages", 0)))
    except (TypeError, ValueError):
        pages = 0

    cleaned: Dict[str, Any] = {
        "recorded_at": round(time.time(), 3),
        "engine": engine,
        "device": device,
        "pages": pages,
    }
    for key in _METRIC_FLOAT_FIELDS:
        try:
            cleaned[key] = max(0.0, round(float(raw.get(key, 0.0)), 4))
        except (TypeError, ValueError):
            cleaned[key] = 0.0

    t_fixed = round(
        cleaned["t_spawn_s"]
        + cleaned["t_import_s"]
        + cleaned["t_cuda_s"]
        + cleaned["t_load_layout_s"]
        + cleaned["t_load_det_s"]
        + cleaned["t_load_rec_s"]
        + cleaned["t_warm_layout_s"]
        + cleaned["t_warm_det_s"]
        + cleaned["t_warm_rec_s"]
        + cleaned["t_docx_s"],
        4,
    )
    t_total = cleaned["t_total_s"]
    cleaned["t_fixed_s"] = t_fixed
    cleaned["r_fixed_ratio"] = round(min(1.0, t_fixed / t_total), 4) if t_total > 0.0 else 0.0
    return cleaned


def is_meaningful_progress_line(line: str) -> bool:
    """
    Filters subprocess stdout lines so third-party library warnings (PyTorch, Surya, Pandoc)
    or Python tracebacks do not overwrite structured UI progress messages.
    """
    s = (line or "").strip()
    if not s:
        return False
    noise_prefixes = (
        "Traceback ",
        'File "',
        "UserWarning:",
        "FutureWarning:",
        "DeprecationWarning:",
        "RuntimeWarning:",
        "warnings.warn(",
    )
    if s.startswith(noise_prefixes) or "site-packages" in s:
        return False
    progress_markers = (
        "[INFO]",
        "[WARN]",
        "[ERROR]",
        "[PROGRESS]",
        "[STAGE]",
        "[EngineDispatcher]",
        "[FontMap]",
        "[AI-Kaiti]",
        "Page ",
        "頁",
        "完成",
        "提取",
        "建構",
        "正在",
        "處理",
    )
    return any(m in s for m in progress_markers)


@router.get("/api/ocr_progress/{filename_stem}", response_model=OcrProgressResponse)
async def get_ocr_progress(filename_stem: str) -> OcrProgressResponse:
    """Polling endpoint for OCR pipeline progress."""
    progress = ocr_progress_dict.get(filename_stem)
    if progress is None:
        try:
            queue = get_task_queue()
            rec = queue.get_task_by_stem(filename_stem)
            if rec:
                progress = {
                    "task_id": rec.task_id,
                    "progress": rec.progress,
                    "message": rec.message,
                    "status": rec.status,
                    "error": rec.error,
                }
        except Exception:
            pass
    if progress is None:
        progress = {"task_id": None, "progress": 0, "message": "Waiting...", "status": "processing", "error": None}
    return OcrProgressResponse(
        task_id=progress.get("task_id"),
        progress=int(progress.get("progress", 0)),
        message=str(progress.get("message", "")),
        status=progress.get("status", "processing"),
        error=progress.get("error"),
        created_at=progress.get("created_at"),
    )


@router.get("/api/ocr_events/{filename_stem}")
async def stream_ocr_events(filename_stem: str):
    """
    Server-Sent Events (SSE) streaming endpoint for real-time OCR progress.
    Eliminates client-side polling delays and database lock contention.
    """
    broadcaster = get_event_broadcaster()
    queue = get_task_queue()
    rec = queue.get_task_by_stem(filename_stem)
    task_id = rec.task_id if rec else ocr_progress_dict.get(filename_stem, {}).get("task_id")

    async def event_generator():
        if not task_id:
            if filename_stem in ocr_progress_dict:
                yield f"data: {_json.dumps(ocr_progress_dict[filename_stem], ensure_ascii=False)}\n\n"
            return

        sub_queue = broadcaster.subscribe(task_id)
        try:
            # Emit current known state first
            if rec:
                yield f"data: {_json.dumps(rec.to_dict(), ensure_ascii=False)}\n\n"
                if rec.status in ("completed", "failed", "cancelled"):
                    return
            elif filename_stem in ocr_progress_dict:
                yield f"data: {_json.dumps(ocr_progress_dict[filename_stem], ensure_ascii=False)}\n\n"
                if ocr_progress_dict[filename_stem].get("status") in ("completed", "failed", "cancelled"):
                    return

            while True:
                try:
                    data = await asyncio.wait_for(sub_queue.get(), timeout=15.0)
                    yield f"data: {_json.dumps(data, ensure_ascii=False)}\n\n"
                    if data.get("status") in ("completed", "failed", "cancelled"):
                        break
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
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


@router.post("/api/upload_and_run_ocr", response_model=OcrRunStartResponse)
async def upload_and_run_ocr(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(None),
    file_id: Optional[str] = Form(None),
    filename_orig: Optional[str] = Form(None),
    style_mapping: Optional[str] = Form(None),
    engine: str = Form("auto"),
    header_ratio: float = Form(0.1),
    footer_ratio: float = Form(0.1),
    left_ratio: float = Form(0.0),
    right_ratio: float = Form(0.0),
    start_page: int = Form(0),
    end_page: int = Form(0),
    no_footnote: bool = Form(True),
    footnote_mode: Optional[str] = Form(None),
    repeat_table_header: bool = Form(False),
    ai_kaiti: bool = Form(False),
    ai_kaiti_threshold: float = Form(0.65),
) -> OcrRunStartResponse:
    """Launch full-automatic OCR layout pipeline under GPU concurrency guard."""
    from src.extraction.citation_and_footnote_utils import normalize_footnote_mode
    eff_footnote_mode = normalize_footnote_mode(footnote_mode, no_footnote=bool(no_footnote))
    eff_no_footnote = eff_footnote_mode == "none"
    normalized_orig: Optional[str] = None
    if filename_orig is not None and filename_orig != "":
        normalized_orig = strip_known_doc_extension(_validate_output_stem(filename_orig))
        normalized_orig = _validate_output_stem(normalized_orig)

    pdf_dir = PATHS.root / "data" / "database_text"
    pdf_dir.mkdir(parents=True, exist_ok=True)

    if file_id and (PATHS.input_dir / Path(file_id).name).exists():
        raw_pdf_path = PATHS.input_dir / Path(file_id).name
        filename_stem = normalized_orig or strip_known_doc_extension(Path(file_id).name)
    elif file and file.filename:
        clean_filename = Path(file.filename).name
        ext = os.path.splitext(clean_filename)[1].lower()
        if ext != ".pdf":
            raise HTTPException(status_code=400, detail="僅支援 PDF 檔案格式")
        raw_pdf_path = pdf_dir / clean_filename
        await save_upload_file_safely(file, raw_pdf_path, max_mb=CFG.max_upload_size_mb)
        filename_stem = strip_known_doc_extension(clean_filename)
    else:
        raise HTTPException(status_code=400, detail="請提供 PDF 檔案或檔案代碼")

    filename_stem = _validate_output_stem(filename_stem)
    resolved_output_dir = _resolve_ocr_output_dir().resolve()
    if (
        not (resolved_output_dir / f"{filename_stem}.md").resolve().is_relative_to(resolved_output_dir)
        or not (resolved_output_dir / f"{filename_stem}.docx").resolve().is_relative_to(resolved_output_dir)
    ):
        raise HTTPException(status_code=400, detail="無效的檔案名稱")

    session_fonts_path = _get_session_fonts_path(file_id)
    effective_fonts_json = session_fonts_path if session_fonts_path is not None else PATHS.fonts_json_path

    parsed_base_sm: Optional[Dict[str, Any]] = None
    if style_mapping:
        try:
            loaded_sm = _json.loads(style_mapping)
            if isinstance(loaded_sm, dict):
                parsed_base_sm = loaded_sm
        except Exception:
            parsed_base_sm = None

    effective_style_map = _build_effective_style_mapping(parsed_base_sm, session_fonts_path)

    task_id = str(uuid.uuid4())
    input_pdf_path = raw_pdf_path
    if header_ratio > 0 or footer_ratio > 0 or left_ratio > 0 or right_ratio > 0 or start_page > 0 or end_page > 0:
        try:
            with fitz.open(raw_pdf_path) as doc:
                total_pages = len(doc)
                if total_pages > 0:
                    s_page = min(max(1, start_page), total_pages) if start_page > 0 else 1
                    e_page = max(s_page, min(total_pages, end_page)) if end_page > 0 else total_pages

                    if s_page > 1 or e_page < total_pages:
                        doc.select(range(s_page - 1, e_page))
                        part_suffix = f"_part_{s_page}_to_{e_page}"
                        if not filename_stem.endswith(part_suffix):
                            filename_stem = _validate_output_stem(f"{filename_stem}{part_suffix}")
                            if (
                                not (resolved_output_dir / f"{filename_stem}.md").resolve().is_relative_to(resolved_output_dir)
                                or not (resolved_output_dir / f"{filename_stem}.docx").resolve().is_relative_to(resolved_output_dir)
                            ):
                                raise HTTPException(status_code=400, detail="無效的檔案名稱")

                for page in doc:
                    if header_ratio > 0 or footer_ratio > 0 or left_ratio > 0 or right_ratio > 0:
                        rect = page.rect
                        y_top = rect.height * max(0.0, min(header_ratio, 0.49))
                        f_r = footer_ratio if footer_ratio < 0.5 else (1.0 - footer_ratio)
                        y_bottom = rect.height * (1.0 - max(0.0, min(f_r, 0.49)))
                        x_left = rect.width * max(0.0, min(left_ratio, 0.49))
                        r_r = right_ratio if right_ratio < 0.5 else (1.0 - right_ratio)
                        x_right = rect.width * (1.0 - max(0.0, min(r_r, 0.49)))
                        page.set_cropbox(fitz.Rect(x_left, y_top, x_right, y_bottom))

                cropped_pdf_path = pdf_dir / f"cropped_{filename_stem}_{task_id[:8]}.pdf"
                doc.save(cropped_pdf_path)
            input_pdf_path = cropped_pdf_path
        except HTTPException:
            raise
        except Exception as crop_err:
            print(f"[Warning] PDF pre-crop/page-range failed: {crop_err}")
            input_pdf_path = raw_pdf_path

    queue = get_task_queue()
    queue.enqueue(
        TaskRecord(
            task_id=task_id,
            task_type="ocr",
            stem=filename_stem,
            source_file_id=file_id or None,
            status=TaskStatus.QUEUED.value,
            progress=0,
            message="正在初始化任務並排入佇列...",
            engine=engine,
            payload={
                "file_path": str(input_pdf_path),
                "raw_pdf_path": str(raw_pdf_path),
                "file_id": file_id or "",
                "session_fonts_json": str(session_fonts_path) if session_fonts_path else "",
                "repeat_table_header": bool(repeat_table_header),
                "ai_kaiti": ai_kaiti,
                "ai_kaiti_threshold": ai_kaiti_threshold,
                "no_footnote": eff_no_footnote,
                "footnote_mode": eff_footnote_mode,
            },
        )
    )

    ocr_progress_dict[filename_stem] = {
        "task_id": task_id,
        "progress": 0,
        "message": "正在初始化任務...",
        "status": "processing",
        "raw_pdf_path": str(raw_pdf_path),
        "file_id": file_id or "",
        "session_fonts_json": str(session_fonts_path) if session_fonts_path else "",
        "repeat_table_header": bool(repeat_table_header),
        "created_at": time.time(),
    }

    async def run_scripts_async(
        tid: str,
        pdf_path_str: str,
        stem: str,
        eff_style_map: Dict[str, Any],
        fonts_json_arg: str,
        eng: str,
        skip_footnotes: bool,
        fn_mode_arg: str,
        repeat_tbl_hdr: bool,
        ai_kaiti_on: bool,
        ai_kaiti_thresh: float,
    ):
        style_map_file_path: Path | None = None
        try:
            curr_rec = queue.get_task(tid)
            if curr_rec and curr_rec.status == TaskStatus.CANCELLED.value:
                ocr_progress_dict[stem]["status"] = "cancelled"
                ocr_progress_dict[stem]["message"] = "任務已由使用者取消"
                return

            ocr_progress_dict[stem]["message"] = "已排入轉檔佇列，等待運算資源..."
            queue.update_task(tid, status=TaskStatus.RUNNING.value, message="已排入轉檔佇列，等待運算資源...")
            async with get_gpu_semaphore():
                curr_rec = queue.get_task(tid)
                if curr_rec and curr_rec.status == TaskStatus.CANCELLED.value:
                    ocr_progress_dict[stem]["status"] = "cancelled"
                    ocr_progress_dict[stem]["message"] = "任務已由使用者取消"
                    return

                output_dir = _resolve_ocr_output_dir()
                backup_dir = output_dir / "backup_originals"
                output_dir.mkdir(parents=True, exist_ok=True)

                md_file = output_dir / f"{stem}.md"
                docx_file = output_dir / f"{stem}.docx"
                resolved_out = output_dir.resolve()
                if (
                    not md_file.resolve().is_relative_to(resolved_out)
                    or not docx_file.resolve().is_relative_to(resolved_out)
                ):
                    raise ValueError(f"不合法的輸出檔名: {stem!r}")

                for f_path in [md_file, docx_file]:
                    if f_path.exists():
                        backup_dir.mkdir(parents=True, exist_ok=True)
                        backup_path = backup_dir / f"{strip_known_doc_extension(f_path.name)}_{int(time.time())}_{tid[:6]}{f_path.suffix}"
                        try:
                            shutil.move(str(f_path), str(backup_path))
                        except Exception:
                            pass

                mappings_dir = _get_font_mappings_dir()
                mappings_dir.mkdir(parents=True, exist_ok=True)
                style_map_json_text = _json.dumps(eff_style_map, ensure_ascii=False, indent=2)
                style_map_file_path = mappings_dir / f"style_mapping_{tid}.json"
                style_map_file_path.write_text(style_map_json_text, encoding="utf-8")

                safe_stem_key = _sanitize_file_id(stem)
                if safe_stem_key and eff_style_map:
                    stem_sm_path = mappings_dir / f"_stem_{safe_stem_key}_style_mapping.json"
                    stem_sm_path.write_text(style_map_json_text, encoding="utf-8")

                cmd = [
                    sys.executable,
                    "-m",
                    "src.scripts.pdf_engine_dispatcher",
                    "--file",
                    pdf_path_str,
                    "--output_dir",
                    str(output_dir),
                    "--output_stem",
                    stem,
                    "--engine",
                    eng,
                    "--fonts_json",
                    fonts_json_arg,
                    "--preserve-inline-formatting",
                    "--strip-front-matter",
                    "--style_mapping_file",
                    str(style_map_file_path),
                    "--footnote_mode",
                    fn_mode_arg,
                ]
                if skip_footnotes:
                    cmd.append("--no_footnote")
                if ai_kaiti_on:
                    cmd.extend(["--ai_kaiti", "--ai_kaiti_threshold", str(ai_kaiti_thresh)])

                run_metrics: Dict[str, Any] = {"engine": eng}
                t_run_start = time.perf_counter()
                t_spawn_start = t_run_start
                first_stdout_seen = False

                try:
                    proc = await asyncio.create_subprocess_exec(
                        *cmd,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.STDOUT,
                        cwd=str(PATHS.root),
                    )
                    queue.register_runtime_handles(tid, proc=proc)

                    recent_error_lines: deque[str] = deque(maxlen=10)
                    if proc.stdout is not None:
                        async for raw_line in proc.stdout:
                            if not first_stdout_seen:
                                run_metrics["t_spawn_s"] = round(time.perf_counter() - t_spawn_start, 4)
                                first_stdout_seen = True
                            try:
                                line = raw_line.decode("utf-8", errors="replace").strip()
                            except Exception:
                                line = ""
                            if line:
                                if line.startswith("{") and '"metric"' in line:
                                    try:
                                        metric_payload = _json.loads(line).get("metric")
                                    except Exception:
                                        metric_payload = None
                                    if isinstance(metric_payload, dict):
                                        for m_key, m_val in metric_payload.items():
                                            if m_key in ("engine", "device") and isinstance(m_val, str):
                                                run_metrics[m_key] = m_val
                                            elif m_key == "pages":
                                                try:
                                                    run_metrics["pages"] = max(0, int(m_val))
                                                except (TypeError, ValueError):
                                                    pass
                                            elif m_key.startswith("t_") and m_key.endswith("_s"):
                                                try:
                                                    run_metrics[m_key] = max(0.0, float(m_val))
                                                except (TypeError, ValueError):
                                                    pass
                                            elif m_key.startswith("vram_") and m_key.endswith("_res_mb"):
                                                try:
                                                    run_metrics["peak_reserved_vram_mb"] = max(
                                                        float(run_metrics.get("peak_reserved_vram_mb", 0.0)),
                                                        float(m_val),
                                                    )
                                                except (TypeError, ValueError):
                                                    pass
                                    continue
                                if line.startswith("{") and "progress" in line:
                                    try:
                                        data = _json.loads(line)
                                        prog = int(data.get("progress", ocr_progress_dict[stem]["progress"]))
                                        msg = data.get("message", line)
                                        ocr_progress_dict[stem]["progress"] = prog
                                        ocr_progress_dict[stem]["message"] = msg
                                        queue.update_task(tid, progress=prog, message=msg)
                                        if any(k in msg for k in ("[ERROR]", "[FATAL]", "失敗", "失败", "Exception", "Error")):
                                            recent_error_lines.append(msg[:200])
                                    except Exception:
                                        pass
                                elif is_meaningful_progress_line(line):
                                    short_msg = line[:120]
                                    ocr_progress_dict[stem]["message"] = short_msg
                                    queue.update_task(tid, message=short_msg)
                                    if any(k in line for k in ("[ERROR]", "[FATAL]", "失敗", "失败", "Exception", "Error")):
                                        recent_error_lines.append(line[:200])
                                elif not line.startswith(("UserWarning:", "FutureWarning:", "DeprecationWarning:", "RuntimeWarning:", "warnings.warn(")):
                                    if any(k in line for k in ("Error", "Exception", "[ERROR]", "[FATAL]", "失敗", "失败")):
                                        recent_error_lines.append(line[:200])

                    await proc.wait()

                    curr_rec = queue.get_task(tid)
                    if curr_rec and curr_rec.status == TaskStatus.CANCELLED.value:
                        ocr_progress_dict[stem]["status"] = "cancelled"
                        ocr_progress_dict[stem]["message"] = "任務已由使用者取消"
                        return

                    if proc.returncode != 0:
                        last_msg = ocr_progress_dict[stem].get("message", "")
                        err_summary = recent_error_lines[-1] if recent_error_lines else last_msg
                        fail_msg = f"轉檔程序執行失敗 (代碼: {proc.returncode})"
                        if err_summary and not err_summary.startswith("{") and "轉檔程序執行失敗" not in err_summary:
                            fail_msg = f"{fail_msg}: {err_summary}"
                        ocr_progress_dict[stem]["status"] = "failed"
                        ocr_progress_dict[stem]["message"] = fail_msg
                        queue.update_task(
                            tid,
                            status=TaskStatus.FAILED.value,
                            message=fail_msg,
                            error=f"Process exited with {proc.returncode}: {err_summary}",
                        )
                        return

                    if not md_file.exists():
                        fail_msg = "轉檔程序異常結束：未生成 Markdown 輸出檔案"
                        ocr_progress_dict[stem]["status"] = "failed"
                        ocr_progress_dict[stem]["message"] = fail_msg
                        queue.update_task(tid, status=TaskStatus.FAILED.value, message=fail_msg, error=fail_msg)
                        return

                    docx_msg = "正在套用樣式並產生 Word (.docx) 文件..."
                    ocr_progress_dict[stem]["progress"] = 92
                    ocr_progress_dict[stem]["message"] = docx_msg
                    queue.update_task(tid, progress=92, message=docx_msg)

                    md_cmd = [
                        sys.executable,
                        "-m",
                        "src.scripts.md_to_docx",
                        "--files",
                        str(md_file),
                        "--skip-text-postprocess",
                        "--style-mapping-file",
                        str(style_map_file_path),
                    ]
                    if repeat_tbl_hdr:
                        md_cmd.append("--repeat-table-header")

                    t_docx_start = time.perf_counter()
                    md_proc = await asyncio.create_subprocess_exec(
                        *md_cmd,
                        cwd=str(PATHS.root),
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )
                    queue.register_runtime_handles(tid, proc=md_proc)
                    _, md_err = await md_proc.communicate()
                    run_metrics["t_docx_s"] = round(time.perf_counter() - t_docx_start, 4)

                    curr_rec = queue.get_task(tid)
                    if curr_rec and curr_rec.status == TaskStatus.CANCELLED.value:
                        ocr_progress_dict[stem]["status"] = "cancelled"
                        ocr_progress_dict[stem]["message"] = "任務已由使用者取消"
                        return

                    if md_proc.returncode != 0 or not docx_file.exists():
                        err_detail = md_err.decode(errors="replace").strip() if md_err else ""
                        fail_msg = f"Word (.docx) 文件產生失敗: {err_detail[:150]}" if err_detail else "Word (.docx) 文件產生失敗"
                        ocr_progress_dict[stem]["status"] = "failed"
                        ocr_progress_dict[stem]["message"] = fail_msg
                        queue.update_task(tid, status=TaskStatus.FAILED.value, message=fail_msg, error=fail_msg)
                        return

                    _register_ocr_task_artifacts(queue, tid, stem, output_dir, docx_file, md_file)
                    ocr_progress_dict[stem]["progress"] = 100
                    ocr_progress_dict[stem]["message"] = "轉檔完成！"
                    ocr_progress_dict[stem]["status"] = "completed"
                    queue.update_task(tid, status=TaskStatus.COMPLETED.value, progress=100, message="轉檔完成！")
                finally:
                    if first_stdout_seen:
                        run_metrics["t_total_s"] = round(time.perf_counter() - t_run_start, 4)
                        ocr_cold_start_metrics.append(finalize_ocr_cold_start_metric(run_metrics))
        except asyncio.CancelledError:
            ocr_progress_dict[stem]["status"] = "cancelled"
            ocr_progress_dict[stem]["message"] = "任務已由使用者取消"
            raise
        except Exception as err:
            err_msg = f"處理過程異常: {str(err)}"
            ocr_progress_dict[stem]["status"] = "failed"
            ocr_progress_dict[stem]["message"] = err_msg
            queue.update_task(tid, status=TaskStatus.FAILED.value, message=err_msg, error=str(err))
        finally:
            queue.unregister_runtime_handles(tid)
            if style_map_file_path is not None and style_map_file_path.exists():
                try:
                    style_map_file_path.unlink()
                except Exception:
                    pass
            if "cropped_" in os.path.basename(pdf_path_str) and os.path.exists(pdf_path_str):
                try:
                    os.unlink(pdf_path_str)
                except Exception:
                    pass

    t = asyncio.create_task(
        run_scripts_async(
            task_id,
            str(input_pdf_path),
            filename_stem,
            effective_style_map,
            str(effective_fonts_json),
            engine,
            eff_no_footnote,
            eff_footnote_mode,
            bool(repeat_table_header),
            ai_kaiti,
            ai_kaiti_threshold,
        )
    )
    queue.register_runtime_handles(task_id, task=t)
    track_background_task(t)

    return OcrRunStartResponse(message="OCR 管道已成功啟動", filename_stem=filename_stem, task_id=task_id)


def _register_ocr_task_artifacts(
    queue: Any,
    task_id: str,
    stem: str,
    output_dir: Path,
    docx_file: Path,
    md_file: Path,
) -> None:
    """Persist isolated per-`task_id` copies and register OCR artifacts in `data/app.db`."""
    try:
        art_dir = output_dir / "task_artifacts" / task_id
        art_dir.mkdir(parents=True, exist_ok=True)
        if docx_file.exists():
            iso_docx = art_dir / f"{stem}.docx"
            shutil.copy2(docx_file, iso_docx)
            queue.register_artifact(
                task_id,
                artifact_role="output_docx",
                file_path=iso_docx,
                filename=f"{stem}.docx",
                mime_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            )
        if md_file.exists():
            iso_md = art_dir / f"{stem}.md"
            shutil.copy2(md_file, iso_md)
            queue.register_artifact(
                task_id,
                artifact_role="output_md",
                file_path=iso_md,
                filename=f"{stem}.md",
                mime_type="text/markdown; charset=utf-8",
            )
        rare_json = output_dir / f"{stem}_rare_char_review.json"
        if rare_json.exists():
            iso_rare = art_dir / rare_json.name
            shutil.copy2(rare_json, iso_rare)
            queue.register_artifact(
                task_id,
                artifact_role="rare_char_report",
                file_path=iso_rare,
                filename=rare_json.name,
                mime_type="application/json",
            )
    except Exception as exc:
        logger.warning("Failed registering OCR artifacts for task %s: %s", task_id, exc)


@router.get("/api/download_ocr_result/{filename_stem}/{ext}")
async def download_ocr_result(filename_stem: str, ext: str):
    """Download converted Word docx or Markdown md file."""
    ext = ext.lower().lstrip(".")
    if ext not in ["docx", "md"]:
        raise HTTPException(status_code=400, detail="不支援的檔案格式")

    safe_stem = _validate_output_stem(filename_stem)
    output_dir = _resolve_ocr_output_dir()
    file_path = output_dir / f"{safe_stem}.{ext}"
    if not file_path.resolve().is_relative_to(output_dir.resolve()):
        raise HTTPException(status_code=400, detail="無效的檔案名稱")

    media_type = "application/vnd.openxmlformats-officedocument.wordprocessingml.document" if ext == "docx" else "text/markdown; charset=utf-8"
    if file_path.exists():
        return FileResponse(path=str(file_path), media_type=media_type, filename=f"{safe_stem}.{ext}")

    queue = get_task_queue()
    rec = queue.get_task_by_stem(safe_stem)
    if rec is not None:
        role = "output_docx" if ext == "docx" else "output_md"
        art = queue.get_artifact(rec.task_id, artifact_role=role)
        if art is not None and not art.is_purged:
            resolved = resolve_artifact_path(art)
            if resolved.exists():
                return FileResponse(path=str(resolved), media_type=art.mime_type or media_type, filename=art.filename)

    raise HTTPException(status_code=404, detail="檔案不存在或已過期")


@router.get("/api/get_markdown/{filename_stem}")
async def get_markdown(filename_stem: str):
    """Retrieve Markdown text for outline editor inspection."""
    safe_stem = _validate_output_stem(filename_stem)
    output_dir = _resolve_ocr_output_dir()
    md_file = output_dir / f"{safe_stem}.md"
    if not md_file.resolve().is_relative_to(output_dir.resolve()):
        raise HTTPException(status_code=400, detail="無效的檔案名稱")
    if not md_file.exists():
        raise HTTPException(status_code=404, detail="Markdown 檔案不存在")
    content = md_file.read_text(encoding="utf-8")
    return {"filename_stem": safe_stem, "content": content}


async def _parse_rebuild_request(request: Request) -> MarkdownRebuildRequest:
    content_type = (request.headers.get("content-type") or "").lower()
    raw_payload: Dict[str, Any]
    if "application/json" in content_type:
        try:
            body_json = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=422, detail=f"無效的 JSON 格式: {exc}")
        if not isinstance(body_json, dict):
            raise HTTPException(status_code=422, detail="請求主體必須為 JSON 物件")
        raw_payload = body_json
    elif "multipart/form-data" in content_type or "application/x-www-form-urlencoded" in content_type:
        form = await request.form()
        raw_sm = form.get("style_mapping")
        parsed_sm: Optional[Dict[str, Any]] = None
        if isinstance(raw_sm, str) and raw_sm.strip():
            try:
                loaded = _json.loads(raw_sm)
                if isinstance(loaded, dict):
                    parsed_sm = loaded
            except Exception:
                parsed_sm = None
        raw_fid = form.get("file_id")
        raw_payload = {
            "content": form.get("content"),
            "repeat_table_header": _parse_bool_flag(form.get("repeat_table_header"), False),
            "file_id": str(raw_fid) if isinstance(raw_fid, str) and raw_fid.strip() else None,
            "style_mapping": parsed_sm,
        }
    else:
        raw_body = await request.body()
        try:
            body_json = _json.loads(raw_body.decode("utf-8"))
        except Exception as exc:
            raise HTTPException(status_code=422, detail=f"無法解析請求內容: {exc}")
        if not isinstance(body_json, dict):
            raise HTTPException(status_code=422, detail="請求主體必須為 JSON 物件")
        raw_payload = body_json

    try:
        return MarkdownRebuildRequest.model_validate(raw_payload)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=exc.errors())


def _resolve_rebuild_style_mapping(
    filename_stem: str,
    explicit_style_mapping: Optional[Dict[str, Any]],
    file_id: Optional[str],
) -> Dict[str, Any]:
    resolved_file_id = file_id
    if not resolved_file_id:
        prog_entry = ocr_progress_dict.get(filename_stem) or {}
        if isinstance(prog_entry, dict) and prog_entry.get("file_id"):
            resolved_file_id = str(prog_entry["file_id"])
    if not resolved_file_id:
        try:
            rec = get_task_queue().get_task_by_stem(filename_stem)
            if rec and isinstance(rec.payload, dict) and rec.payload.get("file_id"):
                resolved_file_id = str(rec.payload["file_id"])
        except Exception:
            pass

    session_fonts_path = _get_session_fonts_path(resolved_file_id)
    effective = _build_effective_style_mapping(explicit_style_mapping, session_fonts_path)

    if not effective:
        safe_stem_key = _sanitize_file_id(filename_stem)
        if safe_stem_key:
            stem_sm_path = _get_font_mappings_dir() / f"_stem_{safe_stem_key}_style_mapping.json"
            if stem_sm_path.exists():
                try:
                    loaded = _json.loads(stem_sm_path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        effective = _build_effective_style_mapping(loaded, session_fonts_path)
                except Exception:
                    pass
    return effective


@router.post("/api/update_and_rebuild_docx/{filename_stem}", response_model=MarkdownRebuildResponse)
async def update_and_rebuild_docx(filename_stem: str, request: Request):
    """Save modified Markdown content and atomically re-trigger Word document conversion."""
    safe_stem = Path(filename_stem).name
    if not safe_stem or safe_stem != filename_stem or safe_stem in (".", ".."):
        raise HTTPException(status_code=400, detail="無效的檔案名稱")

    rebuild_req = await _parse_rebuild_request(request)

    output_dir = _resolve_ocr_output_dir()
    output_dir.mkdir(parents=True, exist_ok=True)
    md_file = output_dir / f"{safe_stem}.md"
    docx_file = output_dir / f"{safe_stem}.docx"
    temp_docx_file = output_dir / f"{safe_stem}.rebuilding_{uuid.uuid4().hex}.docx"

    md_file.write_text(rebuild_req.content, encoding="utf-8")

    mappings_dir = _get_font_mappings_dir()
    mappings_dir.mkdir(parents=True, exist_ok=True)
    temp_style_file = mappings_dir / f"_rebuild_sm_{uuid.uuid4().hex}.json"

    try:
        effective_style_map = _resolve_rebuild_style_mapping(
            filename_stem=safe_stem,
            explicit_style_mapping=rebuild_req.style_mapping,
            file_id=rebuild_req.file_id,
        )
        temp_style_file.write_text(
            _json.dumps(effective_style_map, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

        cmd: List[str] = [
            sys.executable,
            "-m",
            "src.scripts.md_to_docx",
            "--files",
            str(md_file),
            "--skip-text-postprocess",
            "--style-mapping-file",
            str(temp_style_file),
            "--output",
            str(temp_docx_file),
        ]
        if rebuild_req.repeat_table_header:
            cmd.append("--repeat-table-header")

        md_proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(PATHS.root),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, md_err = await md_proc.communicate()

        temp_valid = temp_docx_file.exists() and temp_docx_file.stat().st_size > 0
        if md_proc.returncode != 0 or not temp_valid:
            err_detail = md_err.decode(errors="replace").strip() if md_err else ""
            if temp_docx_file.exists():
                try:
                    temp_docx_file.unlink()
                except OSError:
                    pass
            raise HTTPException(
                status_code=500,
                detail=f"Word (.docx) 重新產生失敗: {err_detail[:150]}" if err_detail else "Word (.docx) 重新產生失敗",
            )

        os.replace(str(temp_docx_file), str(docx_file))
        queue = get_task_queue()
        existing_rec = queue.get_task_by_stem(safe_stem)
        if existing_rec is not None:
            _register_ocr_task_artifacts(queue, existing_rec.task_id, safe_stem, output_dir, docx_file, md_file)
    except HTTPException:
        raise
    except Exception as exc:
        if temp_docx_file.exists():
            try:
                temp_docx_file.unlink()
            except OSError:
                pass
        raise HTTPException(status_code=500, detail=f"Word (.docx) 重新產生失敗: {str(exc)[:150]}")
    finally:
        if temp_style_file.exists():
            try:
                temp_style_file.unlink()
            except OSError:
                pass

    return {"status": "success", "message": "已成功更新 Markdown 並重新套用樣式產生 Word 文件！"}


@router.post("/api/scan_fonts", response_model=FontScanResponse)
async def scan_fonts(request: Request):
    """
    掃描 PDF 字型與 template.docx 段落/字元樣式。
    前端在「字體審查」Modal 開啟前點擊調用。
    Body JSON: { "file_id": "...", "filename_orig": "..." }
    """
    from src.scripts.pdf_font_analyzer import analyze_pdf_for_ui
    from src.utils.path_helper import resolve_active_template_path

    data = await request.json()
    file_id: str = data.get("file_id", "")
    filename_orig: str = data.get("filename_orig", "")

    pdf_path = None
    if file_id:
        candidate = PATHS.input_dir / Path(file_id).name
        if candidate.exists():
            pdf_path = str(candidate)

    if not pdf_path and filename_orig:
        candidate2 = PATHS.root / "data" / "database_text" / filename_orig
        if Path(candidate2).exists():
            pdf_path = str(candidate2)

    if not pdf_path:
        raise HTTPException(status_code=404, detail="找不到 PDF 檔案，請先上傳 PDF。")

    active_template = resolve_active_template_path()
    template_path = str(active_template) if active_template else None

    session_fonts_path = _get_session_fonts_path(file_id)
    if session_fonts_path is not None and session_fonts_path.exists():
        fonts_json_path = str(session_fonts_path)
    else:
        fonts_json_path = str(PATHS.fonts_json_path)

    try:
        result = await asyncio.to_thread(
            analyze_pdf_for_ui,
            pdf_path,
            template_path,
            fonts_json_path,
        )
        return result
    except Exception as e:
        from src.scripts.gemma_layout_assistant import sanitize_diagnostic_text
        safe_err = sanitize_diagnostic_text(e)
        raise HTTPException(status_code=500, detail=f"字型分析失敗 ({type(e).__name__}): {safe_err}")


@router.post("/api/suggest_font_mappings")
async def suggest_font_mappings(request: Request):
    """
    按需觸發 Gemma 針對 PDF 字體群組與 DOCX 範本樣式提供角色與樣式建議。
    - 8K context (num_ctx=8192)
    - 序列批次推論
    - 受全域 GPU semaphore 排程保護，不與 Surya OCR 並行推論
    - 輸出隱私安全之單行 CMD 診斷紀錄（開始與結束狀態、模型、群組數、有效建議數、低信心數、耗時）
    """
    from src.scripts.gemma_layout_assistant import (
        DEFAULT_GEMMA_MODEL,
        GEMMA_FONT_NUM_CTX,
        format_font_suggestion_diag_log,
        resolve_font_suggestion_outcome,
        sanitize_diagnostic_text,
        suggest_pdf_font_group_mappings,
    )
    from src.scripts.pdf_font_analyzer import scan_pdf_fonts
    from src.utils.docx_style_profiles import read_docx_style_profiles
    from src.utils.path_helper import resolve_active_template_path

    req_id = uuid.uuid4().hex[:8]
    start_ts = time.perf_counter()
    model = CFG.ai_layout_model or DEFAULT_GEMMA_MODEL

    data = await request.json()
    file_id: str = data.get("file_id", "")
    filename_orig: str = data.get("filename_orig", "")
    supplied_fonts = data.get("fonts")
    supplied_styles = data.get("docx_style_profiles")

    if isinstance(supplied_fonts, list) and supplied_fonts:
        font_groups = supplied_fonts
    else:
        pdf_path = None
        if file_id:
            candidate = PATHS.input_dir / file_id
            if candidate.exists():
                pdf_path = str(candidate)
        if not pdf_path and filename_orig:
            candidate2 = PATHS.root / "data" / "database_text" / filename_orig
            if Path(candidate2).exists():
                pdf_path = str(candidate2)
        if not pdf_path:
            elapsed_ms = int(round((time.perf_counter() - start_ts) * 1000))
            _emit_font_suggest_diag(
                format_font_suggestion_diag_log("start", req_id=req_id, model=model, total_groups=0, template_styles=0)
            )
            _emit_font_suggest_diag(
                format_font_suggestion_diag_log(
                    "end",
                    req_id=req_id,
                    model=model,
                    total_groups=0,
                    status="request_error",
                    valid_suggestions=0,
                    low_confidence=0,
                    elapsed_ms=elapsed_ms,
                    error_type="FileNotFoundError",
                    error_msg="PDF file not found",
                )
            )
            raise HTTPException(status_code=404, detail="找不到 PDF 檔案，請先上傳 PDF。")
        font_groups = await asyncio.to_thread(scan_pdf_fonts, pdf_path)

    if isinstance(supplied_styles, list):
        docx_style_profiles = supplied_styles
    else:
        active_template = resolve_active_template_path()
        template_path = str(active_template) if active_template else None
        docx_style_profiles = []
        if template_path:
            try:
                docx_style_profiles = await asyncio.to_thread(read_docx_style_profiles, template_path)
            except Exception:
                docx_style_profiles = []

    total_groups = len(font_groups) if isinstance(font_groups, list) else 0
    _emit_font_suggest_diag(
        format_font_suggestion_diag_log(
            "start",
            req_id=req_id,
            model=model,
            total_groups=total_groups,
            template_styles=len(docx_style_profiles),
        )
    )

    try:
        async with get_gpu_semaphore():
            result = await asyncio.to_thread(
                suggest_pdf_font_group_mappings,
                font_groups=font_groups,
                docx_styles=docx_style_profiles,
                model=model,
                num_ctx=GEMMA_FONT_NUM_CTX,
            )
    except Exception as exc:
        elapsed_ms = int(round((time.perf_counter() - start_ts) * 1000))
        err_type = type(exc).__name__
        safe_err = sanitize_diagnostic_text(exc)
        _emit_font_suggest_diag(
            format_font_suggestion_diag_log(
                "end",
                req_id=req_id,
                model=model,
                total_groups=total_groups,
                status="inference_failed",
                valid_suggestions=0,
                low_confidence=0,
                elapsed_ms=elapsed_ms,
                error_type=err_type,
                error_msg=safe_err,
            )
        )
        return {
            "req_id": req_id,
            "status": "inference_failed",
            "outcome": "failed",
            "model": model,
            "num_ctx": GEMMA_FONT_NUM_CTX,
            "elapsed_ms": elapsed_ms,
            "message": "Gemma 推論失敗；已保留既有規則建議與人工選擇。",
            "stats": {
                "total_groups": total_groups,
                "valid_suggestions": 0,
                "low_confidence": 0,
                "elapsed_ms": elapsed_ms,
            },
            "error_type": err_type,
            "sanitized_error": safe_err,
            "suggestions": {
                str(g.get("name", "")): {
                    "font_name": str(g.get("name", "")),
                    "role": None,
                    "docx_style": None,
                    "confidence": None,
                    "reason": "Gemma 推論異常，保留規則與人工設定",
                    "status": "failed",
                    "source": "deterministic",
                }
                for g in (font_groups or [])
                if isinstance(g, dict) and g.get("name")
            },
        }

    elapsed_ms = int(round((time.perf_counter() - start_ts) * 1000))
    status = str(result.get("status") or "inference_failed")
    suggestions_map = result.get("suggestions") or {}
    stats = result.get("stats")
    if not isinstance(stats, dict):
        valid_cnt = sum(1 for v in suggestions_map.values() if isinstance(v, dict) and v.get("status") == "suggested")
        low_cnt = sum(1 for v in suggestions_map.values() if isinstance(v, dict) and v.get("status") == "low_confidence")
        stats = {
            "total_groups": total_groups,
            "valid_suggestions": valid_cnt,
            "low_confidence": low_cnt,
        }
    stats["elapsed_ms"] = elapsed_ms
    result["stats"] = stats
    result["req_id"] = req_id
    result["elapsed_ms"] = elapsed_ms
    result["outcome"] = result.get("outcome") or resolve_font_suggestion_outcome(status)

    _emit_font_suggest_diag(
        format_font_suggestion_diag_log(
            "end",
            req_id=req_id,
            model=str(result.get("model") or model),
            total_groups=stats.get("total_groups", total_groups),
            status=status,
            valid_suggestions=stats.get("valid_suggestions", 0),
            low_confidence=stats.get("low_confidence", 0),
            elapsed_ms=elapsed_ms,
            error_type=result.get("error_type"),
            error_msg=result.get("sanitized_error"),
        )
    )
    return result


@router.post("/api/save_font_mapping", response_model=FontMappingSaveResponse)
async def save_font_mapping_endpoint(payload: FontMappingSaveRequest) -> FontMappingSaveResponse:
    """
    儲存人工審查後的字型與行內字元格式對應至工作階段隔離設定檔
    (`PATHS.scratch_dir/font_mappings/{safe_file_id}.json`)，並產生 `--style-mapping-file` JSON。
    """
    import inspect
    from src.extraction.citation_and_footnote_utils import VALID_FOOTNOTE_MODES, normalize_footnote_mode
    from src.scripts.gemma_layout_assistant import sanitize_diagnostic_text
    from src.scripts.pdf_font_analyzer import save_fonts_json

    mapping_raw = payload.mapping or {}
    remove_keys = payload.remove_keys or []
    norm_inline = (
        _normalize_inline_style_mapping(payload.inline_style_mapping)
        if payload.inline_style_mapping is not None
        else None
    )
    norm_fn_mode: Optional[str] = None
    if isinstance(payload.footnote_mode, str) and payload.footnote_mode.strip():
        cand_mode = normalize_footnote_mode(payload.footnote_mode)
        if cand_mode in VALID_FOOTNOTE_MODES:
            norm_fn_mode = cand_mode

    if not mapping_raw and not remove_keys and norm_inline is None and norm_fn_mode is None:
        return FontMappingSaveResponse(
            status="success",
            saved=0,
            removed=0,
            message="無變更項目需要儲存",
        )

    mapping: Dict[str, Dict[str, Any]] = {}
    for font_name, info in mapping_raw.items():
        mapping[font_name] = {
            "role": info.role,
            "docx_style": info.docx_style,
            "mapped_by": info.mapped_by or "user",
        }

    session_fonts_path = _get_session_fonts_path(payload.file_id) or (
        _get_font_mappings_dir() / "default_session.json"
    )
    session_fonts_path.parent.mkdir(parents=True, exist_ok=True)

    try:
        save_sig = inspect.signature(save_fonts_json)
        if "inline_style_mapping" in save_sig.parameters:
            save_kwargs: Dict[str, Any] = {
                "remove_keys": remove_keys,
                "inline_style_mapping": norm_inline,
            }
            if "footnote_mode" in save_sig.parameters and norm_fn_mode is not None:
                save_kwargs["footnote_mode"] = norm_fn_mode
            save_fonts_json(str(session_fonts_path), mapping, **save_kwargs)
        else:
            if not session_fonts_path.exists():
                session_fonts_path.write_text("{}", encoding="utf-8")
            save_fonts_json(str(session_fonts_path), mapping, remove_keys=remove_keys)
            if norm_inline is not None or norm_fn_mode is not None:
                try:
                    cur_data = _json.loads(session_fonts_path.read_text(encoding="utf-8"))
                except Exception:
                    cur_data = {}
                if not isinstance(cur_data, dict):
                    cur_data = {}
                if norm_inline is not None:
                    cur_data["_inline_style_mapping"] = norm_inline
                if norm_fn_mode is not None:
                    cur_data["_footnote_mode"] = norm_fn_mode
                session_fonts_path.write_text(
                    _json.dumps(cur_data, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )

        effective_sm = _build_effective_style_mapping(None, session_fonts_path)
        style_mapping_out = session_fonts_path.parent / f"{session_fonts_path.stem}_style_mapping.json"
        style_mapping_out.write_text(
            _json.dumps(effective_sm, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except Exception as e:
        safe_err = sanitize_diagnostic_text(e)
        raise HTTPException(status_code=500, detail=f"儲存工作階段字型設定失敗 ({type(e).__name__}): {safe_err}")

    return FontMappingSaveResponse(
        status="success",
        saved=len(mapping),
        removed=len(remove_keys),
        message=f"已儲存字體與行內格式對應設定（更新 {len(mapping)} 筆，重置 {len(remove_keys)} 筆）",
    )
