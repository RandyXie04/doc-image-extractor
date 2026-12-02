# -*- coding: utf-8 -*-
"""
POD Studio FastAPI Router (`src/web/routers/pod_router.py`)
===========================================================
Modularized from `src/web/app.py`.
All endpoints enforce strict Pydantic v2 `response_model` contracts from `src/web/schemas.py`.
Heavy CPU/PDF extraction and VLM inference run in dedicated threadpool tasks to prevent event loop starvation.
"""

from __future__ import annotations

import asyncio
import glob
import json
import logging
import os
import shutil
import uuid
from pathlib import Path
from typing import List, Literal, Optional

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse

from src.pod_studio.blueprint_schema import BookBlueprint
from src.pod_studio.pod_service import (
    compile_blueprint_from_seed,
    extract_raw_from_markdown,
    extract_raw_from_pdf,
    propagate_and_validate_session,
)
from src.pod_studio.section_ast import ParagraphUnit, SectionAST, SectionUnit
from src.pod_studio.vlm_continuation_engine import SecureVLMContinuationEngine
from src.scripts.pdf_engine_dispatcher import is_vector_pdf
from src.utils.path_helper import strip_known_doc_extension
from src.web.dependencies import CFG, PATHS, get_gpu_semaphore, save_upload_file_safely
from src.web.schemas import (
    PodAuditSummary,
    PodCompileBlueprintResponse,
    PodExtractRawResponse,
    PodHandoffResponse,
    PodPropagateResponse,
    PodSectionPreview,
    PodVlmContinuationResponse,
)

logger = logging.getLogger(__name__)
router = APIRouter(tags=["pod_studio"])

_POD_FINAL_DOCX_MD = frozenset({"Book_POD_Final.docx", "Book_POD_Final.md"})
_VLM_FINAL_DOCX_MD = frozenset({"Book_VLM_Continued.docx", "Book_VLM_Continued.md"})
_POD_ALWAYS_ALLOWED = frozenset({
    "audit_report.json",
    "vlm_audit_report.json",
    "book_blueprint.json",
    "Book_seed.docx",
    "Book_raw.docx",
    "Book_raw.md",
    "Book_raw_ast.json",
    "source_book.pdf",
})


def check_pod_deliverable_gate(target_path: Path) -> None:
    """
    Pre-Delivery Gatekeeper (P1):
    Enforces validation pass before delivering final POD artifacts inside
    `pod_workspaces/<session_id>/`. Always allows audit reports, blueprints,
    seed/raw drafts, and non-POD files.
    """
    resolved = Path(target_path).resolve()
    if resolved.parent.parent.name != "pod_workspaces":
        return

    filename = resolved.name
    if filename in _POD_ALWAYS_ALLOWED:
        return

    session_dir = resolved.parent
    if filename in _POD_FINAL_DOCX_MD:
        audit_path = session_dir / "audit_report.json"
        if not audit_path.exists():
            raise HTTPException(
                status_code=409,
                detail="驗收報告 (audit_report.json) 不存在，已阻斷完稿交付",
            )
        try:
            audit_data = json.loads(audit_path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise HTTPException(
                status_code=409,
                detail=f"驗收報告解析失敗，已阻斷完稿交付: {exc}",
            )
        if not isinstance(audit_data, dict) or audit_data.get("is_valid") is not True:
            red_count = audit_data.get("red_count", 0) if isinstance(audit_data, dict) else 0
            raise HTTPException(
                status_code=409,
                detail=f"POD 驗收未通過（紅燈 {red_count} 篇），已阻斷完稿交付；請下載 audit_report.json 檢視違規明細",
            )
        return

    if filename in _VLM_FINAL_DOCX_MD:
        vlm_audit_path = session_dir / "vlm_audit_report.json"
        if not vlm_audit_path.exists():
            raise HTTPException(
                status_code=409,
                detail="視覺接續驗收報告 (vlm_audit_report.json) 不存在，已阻斷完稿交付",
            )
        try:
            vlm_data = json.loads(vlm_audit_path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise HTTPException(
                status_code=409,
                detail=f"視覺接續驗收報告解析失敗，已阻斷完稿交付: {exc}",
            )
        if not isinstance(vlm_data, dict) or vlm_data.get("validation_passed") is not True:
            raise HTTPException(
                status_code=409,
                detail="VLM 視覺接續驗收未通過，已阻斷完稿交付；請下載 vlm_audit_report.json 檢視違規明細",
            )


def build_ast_from_docx(docx_path: Path) -> List[SectionUnit]:
    """
    Build SectionUnit AST from a DOCX in DOM order:
    - Splits sections only on real Heading 1 / Heading 2 styles.
    - Interleaves `<w:p>` and `<w:tbl>` cells in document order.
    - Falls back to a single `__DOCUMENT__` section when no headings exist.
    """
    import docx
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    doc = docx.Document(str(docx_path))
    body = doc.element.body
    sections: List[SectionUnit] = []
    current_sec: Optional[SectionUnit] = None
    para_counter = 0

    def _ensure_section(title: str = "__DOCUMENT__", level: int = 1) -> SectionUnit:
        nonlocal current_sec
        if current_sec is None:
            current_sec = SectionUnit(
                section_id=f"sec_{len(sections):03d}",
                title=title,
                level=level,
                paragraphs=[],
            )
            sections.append(current_sec)
        return current_sec

    for child in body:
        tag = child.tag.rsplit("}", 1)[-1] if "}" in child.tag else child.tag
        if tag == "p":
            p = Paragraph(child, doc)
            text = (p.text or "").strip()
            if not text:
                continue
            style_name = (p.style.name if p.style and p.style.name else "Normal").strip()
            lower_style = style_name.lower()
            heading_level: Optional[int] = None
            if lower_style in ("heading 1", "標題 1", "heading1"):
                heading_level = 1
            elif lower_style in ("heading 2", "標題 2", "heading2"):
                heading_level = 2

            if heading_level is not None:
                current_sec = SectionUnit(
                    section_id=f"sec_{len(sections):03d}",
                    title=text,
                    level=heading_level,
                    paragraphs=[],
                )
                sections.append(current_sec)
                continue

            sec = _ensure_section()
            sec.paragraphs.append(
                ParagraphUnit(
                    para_id=f"p_{para_counter}",
                    raw_text=text,
                    custom_style=style_name,
                )
            )
            para_counter += 1
        elif tag == "tbl":
            tbl = Table(child, doc)
            rows_text: List[str] = []
            for row in tbl.rows:
                cells = [(cell.text or "").strip().replace("\n", " ") for cell in row.cells]
                if any(cells):
                    rows_text.append("| " + " | ".join(cells) + " |")
            if rows_text:
                sec = _ensure_section()
                sec.paragraphs.append(
                    ParagraphUnit(
                        para_id=f"p_{para_counter}",
                        raw_text="\n".join(rows_text),
                        font_name="table",
                    )
                )
                para_counter += 1

    if not sections:
        sections.append(
            SectionUnit(
                section_id="sec_000",
                title="__DOCUMENT__",
                level=1,
                paragraphs=[],
                raw_content="",
            )
        )

    for sec in sections:
        sec.raw_content = "\n\n".join(p.raw_text for p in sec.paragraphs if p.raw_text.strip())
    return sections


def _build_ast_for_non_vector(
    session_dir: Path,
    seed_path: Optional[Path],
    ast_path: Path,
    split_level: int = 2,
) -> int:
    """Build Book_raw_ast.json for scanned PDFs or DOCX-only sessions."""
    raw_md = session_dir / "Book_raw.md"
    raw_docx = session_dir / "Book_raw.docx"
    sections: List[SectionUnit] = []

    if raw_md.exists():
        md_text = raw_md.read_text(encoding="utf-8")
        sections = SectionAST.from_markdown(md_text, split_level=split_level)
    elif raw_docx.exists():
        sections = build_ast_from_docx(raw_docx)
    elif seed_path and seed_path.exists():
        if seed_path.suffix.lower() == ".docx":
            sections = build_ast_from_docx(seed_path)
        elif seed_path.suffix.lower() in (".md", ".txt"):
            md_text = seed_path.read_text(encoding="utf-8")
            sections = SectionAST.from_markdown(md_text, split_level=split_level)

    if sections:
        SectionAST.dump_book_ast_json(sections, ast_path)
        return sum(1 for sec in sections for p in sec.paragraphs if p.font_name == "table")
    return 0


def _validate_filename_stem(raw_stem: str) -> str:
    """Validate filename_stem against path traversal and resolve clean stem within PATHS.output_dir."""
    candidate = str(raw_stem).strip()
    if (
        not candidate
        or candidate in (".", "..")
        or any(sep in candidate for sep in ("/", "\\", "..", ":"))
        or Path(candidate).name != candidate
    ):
        raise HTTPException(status_code=400, detail="無效的檔案名稱")

    clean_stem = strip_known_doc_extension(candidate)
    if (
        not clean_stem
        or clean_stem in (".", "..")
        or any(sep in clean_stem for sep in ("/", "\\", "..", ":"))
    ):
        raise HTTPException(status_code=400, detail="無效的檔案名稱")

    resolved_out = PATHS.output_dir.resolve()
    docx_target = (resolved_out / f"{clean_stem}.docx").resolve()
    images_target = (resolved_out / "images" / clean_stem).resolve()
    if not docx_target.is_relative_to(resolved_out) or not images_target.is_relative_to(resolved_out):
        raise HTTPException(status_code=400, detail="無效的檔案名稱")

    return clean_stem


@router.post("/api/pod/handoff_from_ocr", response_model=PodHandoffResponse)
async def pod_handoff_from_ocr(
    filename_stem: str = Form(...),
    file_id: Optional[str] = Form(None),
) -> PodHandoffResponse:
    """
    主流程無縫串接：由全自動整稿（第 1 步）完成後，一鍵建立 POD 工作區（第 2 步）。
    自動移轉產出 Word (Book_seed.docx) 與原始 PDF (source_book.pdf)，免去使用者重複手動下載與上傳。
    """
    clean_stem = _validate_filename_stem(filename_stem)
    session_id = f"pod_{uuid.uuid4().hex[:12]}"
    session_dir = PATHS.output_dir / "pod_workspaces" / session_id
    session_dir.mkdir(parents=True, exist_ok=True)

    candidate_docx = PATHS.output_dir / f"{clean_stem}.docx"
    if not candidate_docx.exists():
        raise HTTPException(status_code=404, detail=f"找不到整稿初稿檔案: {clean_stem}.docx，請先確認第 1 步全自動整稿是否完成")

    target_raw_docx = session_dir / "Book_raw.docx"
    target_seed = session_dir / "Book_seed.docx"
    shutil.copy2(candidate_docx, target_raw_docx)
    shutil.copy2(candidate_docx, target_seed)

    candidate_md = PATHS.output_dir / f"{clean_stem}.md"
    if candidate_md.exists() and candidate_md.is_file():
        shutil.copy2(candidate_md, session_dir / "Book_raw.md")

    nested_img_dir = PATHS.output_dir / "images" / clean_stem
    if nested_img_dir.exists() and nested_img_dir.is_dir():
        shutil.copytree(nested_img_dir, session_dir / "images" / clean_stem, dirs_exist_ok=True)
    else:
        for candidate_img_dir in (
            PATHS.output_dir / f"{clean_stem}_images",
            PATHS.output_dir / clean_stem / "images",
        ):
            if candidate_img_dir.exists() and candidate_img_dir.is_dir():
                shutil.copytree(candidate_img_dir, session_dir / "images", dirs_exist_ok=True)
                break

    target_pdf_name = ""
    candidate_pdfs: list[Path] = []
    if file_id:
        safe_fid = Path(file_id).name
        if safe_fid:
            candidate_pdfs.append(PATHS.input_dir / safe_fid)

    try:
        from src.web.routers.ocr_router import ocr_progress_dict

        prog_entry = ocr_progress_dict.get(clean_stem) or {}
        if prog_entry.get("raw_pdf_path"):
            candidate_pdfs.append(Path(prog_entry["raw_pdf_path"]))
        if prog_entry.get("file_id"):
            candidate_pdfs.append(PATHS.input_dir / Path(str(prog_entry["file_id"])).name)
    except Exception:
        pass

    try:
        from src.utils.task_queue import get_task_queue

        rec = get_task_queue().get_task_by_stem(clean_stem)
        if rec and isinstance(rec.payload, dict):
            for key in ("raw_pdf_path", "file_path"):
                val = rec.payload.get(key)
                if val:
                    candidate_pdfs.append(Path(str(val)))
            if rec.payload.get("file_id"):
                candidate_pdfs.append(PATHS.input_dir / Path(str(rec.payload["file_id"])).name)
    except Exception:
        pass

    candidate_pdfs.extend([
        PATHS.root / "data" / "database_text" / f"{clean_stem}.pdf",
        PATHS.input_dir / f"{clean_stem}.pdf",
    ])
    for p in PATHS.input_dir.glob(f"*{glob.escape(clean_stem)}*.pdf"):
        candidate_pdfs.append(p)

    for c_pdf in candidate_pdfs:
        if c_pdf and c_pdf.exists() and c_pdf.is_file():
            shutil.copy2(c_pdf, session_dir / "source_book.pdf")
            target_pdf_name = "source_book.pdf"
            break

    total_paras = 0
    try:
        import docx

        doc = docx.Document(str(target_seed))
        total_paras = len(doc.paragraphs)
    except Exception:
        pass

    return PodHandoffResponse(
        status="success",
        session_id=session_id,
        docx_name="Book_seed.docx",
        pdf_name=target_pdf_name or "未偵測到對應 PDF (可手動補充)",
        total_paragraphs=total_paras,
        message=f"已成功為《{clean_stem}》建立 POD 工作區 (Session: {session_id})",
    )


@router.post("/api/pod/1_extract_raw", response_model=PodExtractRawResponse)
async def pod_1_extract_raw(
    file: UploadFile = File(...),
    split_level: int = Form(2),
) -> PodExtractRawResponse:
    """
    階段一：生稿剖析 API
    上傳 PDF 或 MD 原稿，輸出 Book_raw.docx 與包含幾何座標的 Book_raw_ast.json。
    """
    session_id = f"pod_{uuid.uuid4().hex[:12]}"
    session_dir = PATHS.output_dir / "pod_workspaces" / session_id
    session_dir.mkdir(parents=True, exist_ok=True)

    input_path = session_dir / (file.filename or "input_book.pdf")
    await save_upload_file_safely(file, input_path, max_mb=CFG.max_upload_size_mb)

    ext = input_path.suffix.lower()
    if ext == ".pdf":
        is_vec = await asyncio.to_thread(is_vector_pdf, input_path)
        if is_vec:
            try:
                sections, ast_path, raw_docx_path = await asyncio.to_thread(
                    extract_raw_from_pdf,
                    input_path,
                    session_dir,
                    split_level=split_level,
                    use_vector_ast=True,
                    enable_footnotes=False,
                )
            except Exception as exc:
                logger.exception("pod_1_extract_raw vector PDF extraction failed")
                raise HTTPException(status_code=500, detail=f"向量 PDF 剖析失敗: {exc}")
        else:
            sections, ast_path, raw_docx_path = await asyncio.to_thread(
                extract_raw_from_pdf,
                input_path,
                session_dir,
                split_level=split_level,
                use_vector_ast=False,
                enable_footnotes=False,
            )
    elif ext in (".md", ".txt"):
        md_text = input_path.read_text(encoding="utf-8")
        sections, ast_path, raw_docx_path = await asyncio.to_thread(
            extract_raw_from_markdown, md_text, session_dir, split_level=split_level
        )
    else:
        raise HTTPException(status_code=400, detail="生稿僅支援 .pdf 或 .md 檔案")

    return PodExtractRawResponse(
        status="success",
        session_id=session_id,
        raw_docx_name=raw_docx_path.name,
        ast_json_name=ast_path.name,
        total_sections=len(sections),
        sections_preview=[
            PodSectionPreview(id=s.section_id, title=s.title, paragraphs=len(s.paragraphs))
            for s in sections[:10]
        ],
    )


@router.post("/api/pod/2_compile_blueprint", response_model=PodCompileBlueprintResponse)
async def pod_2_compile_blueprint(
    seed_file: UploadFile = File(...),
    pdf_file: Optional[UploadFile] = File(None),
    session_id: Optional[str] = Form(None),
    manual_boundary_anchor: Optional[str] = Form(None),
    manual_boundary_idx: Optional[int] = Form(None),
) -> PodCompileBlueprintResponse:
    """
    範本學習與藍圖合成 API
    比對人工精修範本推導樣式定義與狀態機轉換規則。
    若提供原始 PDF (pdf_file)，則直接解析完整幾何結構與三線表，建立 Book_raw_ast.json。
    """
    if not session_id:
        session_id = f"pod_{uuid.uuid4().hex[:12]}"
    session_dir = PATHS.output_dir / "pod_workspaces" / session_id
    session_dir.mkdir(parents=True, exist_ok=True)

    seed_path = session_dir / (seed_file.filename or "Book_seed.docx")
    await save_upload_file_safely(seed_file, seed_path, max_mb=CFG.max_template_size_mb)

    ast_path = session_dir / "Book_raw_ast.json"
    has_source_pdf = False
    detected_tables_count = 0
    source_pdf_path: Optional[Path] = None

    if pdf_file and pdf_file.filename:
        source_pdf_path = session_dir / "source_book.pdf"
        await save_upload_file_safely(pdf_file, source_pdf_path, max_mb=CFG.max_upload_size_mb)
    elif (session_dir / "source_book.pdf").exists():
        source_pdf_path = session_dir / "source_book.pdf"

    if source_pdf_path and source_pdf_path.exists():
        is_vec = await asyncio.to_thread(is_vector_pdf, source_pdf_path)
        if is_vec:
            try:
                sections, _, _ = await asyncio.to_thread(
                    extract_raw_from_pdf,
                    source_pdf_path,
                    session_dir,
                    split_level=2,
                    use_vector_ast=True,
                    enable_footnotes=False,
                )
            except Exception as exc:
                logger.exception("pod_2_compile_blueprint vector PDF AST extraction failed")
                raise HTTPException(
                    status_code=500,
                    detail=f"向量 PDF AST 抽取失敗: {exc}",
                )
            has_source_pdf = True
            detected_tables_count = sum(
                1 for sec in sections for p in sec.paragraphs if p.font_name == "table"
            )
        else:
            has_source_pdf = True
            detected_tables_count = await asyncio.to_thread(
                _build_ast_for_non_vector,
                session_dir,
                seed_path,
                ast_path,
                2,
            )
    elif not ast_path.exists():
        detected_tables_count = await asyncio.to_thread(
            _build_ast_for_non_vector,
            session_dir,
            seed_path,
            ast_path,
            2,
        )

    blueprint = await asyncio.to_thread(
        compile_blueprint_from_seed,
        session_dir,
        seed_path,
        manual_boundary_anchor=manual_boundary_anchor,
        manual_boundary_idx=manual_boundary_idx,
    )
    if has_source_pdf:
        blueprint.metadata["has_source_pdf"] = True
        blueprint.metadata["detected_tables_count"] = detected_tables_count
        blueprint.save(session_dir / "book_blueprint.json")

    return PodCompileBlueprintResponse(
        status="success",
        session_id=session_id,
        blueprint=blueprint.to_dict(),
        inferred_rules_count=len(blueprint.style_rules),
        mandatory_badges=blueprint.mandatory_section_badges,
        detected_styles=blueprint.template_styles_used,
        boundary_idx=blueprint.metadata.get("seed_last_modified_idx", 0),
        boundary_source=blueprint.metadata.get("boundary_source", "auto_heuristic"),
        manual_boundary_anchor=blueprint.metadata.get("manual_boundary_anchor", ""),
        boundary_context_text=blueprint.metadata.get("boundary_context_text", ""),
        total_paragraphs=blueprint.metadata.get("seed_total_paragraphs", 0),
        has_source_pdf=has_source_pdf,
        detected_tables_count=detected_tables_count,
    )


@router.post("/api/pod/3_propagate_and_validate", response_model=PodPropagateResponse)
async def pod_3_propagate_and_validate(
    session_id: str = Form(...),
    engine_mode: str = Form("rule_first"),
    template_file: Optional[UploadFile] = File(None),
    blueprint_json: Optional[str] = Form(None),
    model: Optional[str] = Form(None),
    max_continuation_sections: Optional[int] = Form(None),
    manual_boundary_anchor: Optional[str] = Form(None),
    manual_boundary_idx: Optional[int] = Form(None),
) -> PodPropagateResponse:
    """
    階段三：批量擴散與硬性驗收 API (支援 Dual-Engine: rule_first 與 vlm_continuation)
    """
    session_dir = PATHS.output_dir / "pod_workspaces" / session_id
    if not session_dir.exists():
        raise HTTPException(status_code=404, detail="Session 不存在或已過期")

    template_path = None
    if template_file and template_file.filename:
        template_path = session_dir / "template.docx"
        await save_upload_file_safely(template_file, template_path, max_mb=CFG.max_template_size_mb)
    elif (session_dir / "template.docx").exists():
        template_path = session_dir / "template.docx"

    custom_bp = None
    if blueprint_json:
        try:
            custom_bp = BookBlueprint.from_json(blueprint_json)
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"自訂 Blueprint JSON 格式錯誤: {e}")

    if engine_mode not in ("rule_first", "hybrid_ai", "vlm_continuation"):
        raise HTTPException(status_code=400, detail=f"不支援的擴散引擎模式: {engine_mode}")
    resolved_mode: Literal["rule_first", "hybrid_ai", "vlm_continuation"] = (
        "vlm_continuation"
        if engine_mode == "vlm_continuation"
        else ("hybrid_ai" if engine_mode == "hybrid_ai" else "rule_first")
    )
    effective_model = None if resolved_mode == "rule_first" else model

    pdf_files = list(session_dir.glob("*.pdf"))
    pdf_path = pdf_files[0] if pdf_files else None

    try:
        async with get_gpu_semaphore():
            final_docx_path, report, _ = await asyncio.to_thread(
                propagate_and_validate_session,
                session_dir=session_dir,
                engine_mode=resolved_mode,
                template_docx_path=template_path,
                custom_blueprint=custom_bp,
                pdf_path=pdf_path,
                model=effective_model,
                max_sections=max_continuation_sections,
                manual_boundary_anchor=manual_boundary_anchor,
                manual_boundary_idx=manual_boundary_idx,
            )
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

    is_valid = bool(report.is_valid)
    response_status: Literal["success", "blocked"] = "success" if is_valid else "blocked"
    final_docx_name = final_docx_path.name if (is_valid and final_docx_path is not None) else None
    return PodPropagateResponse(
        status=response_status,
        session_id=session_id,
        engine_mode=resolved_mode,
        is_valid=is_valid,
        final_docx_name=final_docx_name,
        audit_summary=PodAuditSummary(
            total_sections=report.total_sections,
            passed_sections=report.passed_sections,
            failed_sections=report.failed_sections,
            green_count=report.green_count,
            yellow_count=report.yellow_count,
            red_count=report.red_count,
            violations_count=len(report.violations),
        ),
        audit_report=report.to_dict(),
    )


@router.get("/api/pod/download/{session_id}/{filename}")
async def pod_download_file(session_id: str, filename: str):
    """下載 POD 工作區之產出物 (Book_raw.docx, Book_POD_Final.docx, audit_report.json 等)"""
    session_dir = (PATHS.output_dir / "pod_workspaces" / session_id).resolve()
    if not session_dir.exists():
        raise HTTPException(status_code=404, detail="Session 不存在")

    target_file = (session_dir / filename).resolve()
    if not target_file.is_relative_to(session_dir):
        raise HTTPException(status_code=404, detail="檔案不存在或存取受限")

    check_pod_deliverable_gate(target_file)

    if not target_file.exists():
        raise HTTPException(status_code=404, detail="檔案不存在或存取受限")

    media_type = "application/octet-stream"
    if filename.endswith(".docx"):
        media_type = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    elif filename.endswith(".json"):
        media_type = "application/json"
    elif filename.endswith(".md"):
        media_type = "text/markdown"

    return FileResponse(path=str(target_file), media_type=media_type, filename=filename)


@router.post("/api/pod/vlm_continuation", response_model=PodVlmContinuationResponse)
async def pod_vlm_continuation(
    session_id: Optional[str] = Form(None),
    pdf_file: Optional[UploadFile] = File(None),
    seed_file: UploadFile = File(...),
    template_file: Optional[UploadFile] = File(None),
    model_name: str = Form(os.getenv("OLLAMA_MODEL", "qwen3.5:4b")),
    max_continuation_sections: Optional[int] = Form(None),
    split_level: int = Form(2),
    manual_boundary_anchor: Optional[str] = Form(None),
    manual_boundary_idx: Optional[int] = Form(None),
) -> PodVlmContinuationResponse:
    """
    POD 視覺整稿接續 API (VLM Continuation & Infilling)
    結合階段一 PDF 與前 5%~10% 人工精修 DOCX (Golden Seed)，
    利用 Gemini 或 Ollama 視覺多模態模型接續完成全書排版。
    """
    if session_id:
        session_dir = (PATHS.output_dir / "pod_workspaces" / session_id).resolve()
        if not session_dir.exists():
            raise HTTPException(status_code=404, detail="指定 Session 不存在或已過期")
    else:
        session_id = f"pod_vlm_{uuid.uuid4().hex[:12]}"
        session_dir = PATHS.output_dir / "pod_workspaces" / session_id
        session_dir.mkdir(parents=True, exist_ok=True)

    pdf_path = None
    if pdf_file and pdf_file.filename:
        pdf_path = session_dir / pdf_file.filename
        await save_upload_file_safely(pdf_file, pdf_path, max_mb=CFG.max_upload_size_mb)
    else:
        existing_pdfs = list(session_dir.glob("*.pdf"))
        if existing_pdfs:
            pdf_path = existing_pdfs[0]

    if not pdf_path or not pdf_path.exists():
        raise HTTPException(status_code=400, detail="請提供原始 PDF 檔案")

    seed_path = session_dir / (seed_file.filename or "Book_seed.docx")
    await save_upload_file_safely(seed_file, seed_path, max_mb=CFG.max_template_size_mb)

    ast_path = session_dir / "Book_raw_ast.json"
    if not ast_path.exists():
        is_vec = await asyncio.to_thread(is_vector_pdf, pdf_path)
        if is_vec:
            try:
                _, ast_path, _ = await asyncio.to_thread(
                    extract_raw_from_pdf,
                    pdf_path,
                    session_dir,
                    split_level=split_level,
                    use_vector_ast=True,
                    enable_footnotes=False,
                )
            except Exception as e:
                logger.exception("pod_vlm_continuation vector PDF extraction failed")
                raise HTTPException(status_code=500, detail=f"向量 PDF 生稿剖析失敗: {e}")
        else:
            await asyncio.to_thread(
                _build_ast_for_non_vector,
                session_dir,
                seed_path,
                ast_path,
                split_level,
            )

    template_path = None
    if template_file and template_file.filename:
        template_path = session_dir / "template.docx"
        await save_upload_file_safely(template_file, template_path, max_mb=CFG.max_template_size_mb)
    elif (session_dir / "template.docx").exists():
        template_path = session_dir / "template.docx"

    engine = SecureVLMContinuationEngine(
        workspace_base=PATHS.output_dir / "pod_workspaces"
    )

    try:
        async with get_gpu_semaphore():
            result = await engine.execute_continuation(
                pdf_path=pdf_path,
                raw_ast_path=ast_path,
                seed_docx_path=seed_path,
                template_docx_path=template_path,
                model_name=model_name,
                max_continuation_sections=max_continuation_sections,
                target_session_dir=session_dir,
                manual_boundary_anchor=manual_boundary_anchor,
                manual_boundary_idx=manual_boundary_idx,
            )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"視覺接續流程執行異常: {str(e)}")

    is_valid = bool(getattr(result, "validation_passed", False))
    vlm_status: Literal["success", "blocked"] = "success" if is_valid else "blocked"
    return PodVlmContinuationResponse(
        status=vlm_status,
        session_id=session_id,
        result=result.to_dict(),
        download_docx_url=f"/api/pod/download/{session_id}/Book_VLM_Continued.docx" if is_valid else None,
        download_md_url=f"/api/pod/download/{session_id}/Book_VLM_Continued.md" if is_valid else None,
        audit_report_url=f"/api/pod/download/{session_id}/vlm_audit_report.json",
    )
