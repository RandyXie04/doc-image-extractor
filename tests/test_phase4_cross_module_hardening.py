# -*- coding: utf-8 -*-
"""
Phase 4 Cross-Module Hardening Regression Tests (F-10 / F-11 / F-14)
======================================================================
- F-10: POD handoff preserves nested output/images/{stem}/ structure so DocxSerializer resolves relative image paths.
- F-11: Path-traversal defense on filename_orig / filename_stem / output_stem across ocr_router, pod_router, and pdf_engine_dispatcher.
- F-14: _detect_three_line_tables passes bordered_bboxes so page.find_tables() is not re-executed redundantly.
"""

from __future__ import annotations

import shutil
import uuid
from pathlib import Path
from typing import Any

import docx
import fitz
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from src.pod_studio.docx_writer import DocxSerializer
from src.pod_studio.section_ast import SectionAST
from src.scripts import pdf_engine_dispatcher
from src.scripts.book_layout_extractor import _detect_three_line_tables
from src.web.app import app
from src.web.dependencies import CFG, PATHS


def _get_api_client() -> TestClient:
    client = TestClient(app)
    if CFG.auth_enabled and CFG.auth_password:
        client.headers["X-API-Key"] = CFG.auth_password
    return client


def _make_minimal_pdf(path: Path) -> None:
    doc: Any = fitz.open()
    page = doc.new_page(width=500, height=700)
    page.insert_text((50, 80), "Phase 4 test PDF", fontsize=12)
    doc.save(str(path))
    doc.close()


# ---------------------------------------------------------------------------
# F-10: POD workspace image path resolution + traversal guard
# ---------------------------------------------------------------------------


def test_f10_pod_handoff_copies_nested_images_and_docx_serializer_renders(tmp_path: Path):
    """handoff_from_ocr copies output_dir/images/{stem}/ -> session_dir/images/{stem}/ for DocxSerializer."""
    stem = f"test_f10_{uuid.uuid4().hex[:8]}"
    out_docx = PATHS.output_dir / f"{stem}.docx"
    out_md = PATHS.output_dir / f"{stem}.md"
    nested_img_dir = PATHS.output_dir / "images" / stem
    fig_path = nested_img_dir / "fig_01.png"
    session_dir: Path | None = None

    try:
        PATHS.output_dir.mkdir(parents=True, exist_ok=True)
        nested_img_dir.mkdir(parents=True, exist_ok=True)

        d = docx.Document()
        d.add_heading("第一章 圖片測試", level=1)
        d.add_paragraph("圖片測試段落。")
        d.save(str(out_docx))

        out_md.write_text(
            f"# 第一章 圖片測試\n\n![](images/{stem}/fig_01.png){{width=50%}}\n",
            encoding="utf-8",
        )
        Image.new("RGB", (16, 16), color=(30, 120, 200)).save(str(fig_path))

        client = _get_api_client()
        resp = client.post("/api/pod/handoff_from_ocr", data={"filename_stem": stem})
        assert resp.status_code == 200
        sid = resp.json()["session_id"]
        created_session_dir = PATHS.output_dir / "pod_workspaces" / sid
        session_dir = created_session_dir

        copied_fig = created_session_dir / "images" / stem / "fig_01.png"
        assert copied_fig.exists()

        md_text = (created_session_dir / "Book_raw.md").read_text(encoding="utf-8")
        sections = SectionAST.from_markdown(md_text)
        rendered_docx = created_session_dir / "rendered.docx"
        DocxSerializer.render_sections_to_docx(
            sections,
            rendered_docx,
            base_dir=created_session_dir,
        )
        assert rendered_docx.exists()

        out_doc = docx.Document(str(rendered_docx))
        assert len(out_doc.inline_shapes) == 1
    finally:
        for p in (out_docx, out_md):
            if p.exists():
                p.unlink(missing_ok=True)
        if nested_img_dir.exists():
            shutil.rmtree(nested_img_dir, ignore_errors=True)
        if session_dir and session_dir.exists():
            shutil.rmtree(session_dir, ignore_errors=True)


@pytest.mark.parametrize("bad_stem", ["../../evil", r"..\evil", "sub/evil", "sub\\evil", "..", "."])
def test_f10_pod_handoff_rejects_traversal_filename_stem(bad_stem: str):
    """handoff_from_ocr rejects path traversal in filename_stem with HTTP 400."""
    client = _get_api_client()
    resp = client.post("/api/pod/handoff_from_ocr", data={"filename_stem": bad_stem})
    assert resp.status_code == 400


# ---------------------------------------------------------------------------
# F-11: Output stem path-traversal defense (ocr_router & pdf_engine_dispatcher)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_orig", ["../../evil", r"..\evil", "sub/evil", "sub\\evil", ".."])
def test_f11_upload_and_run_ocr_rejects_traversal_filename_orig(bad_orig: str):
    """POST /api/upload_and_run_ocr rejects path traversal in filename_orig with HTTP 400."""
    file_id = f"test_f11_{uuid.uuid4().hex[:8]}.pdf"
    PATHS.input_dir.mkdir(parents=True, exist_ok=True)
    in_pdf = PATHS.input_dir / file_id

    try:
        _make_minimal_pdf(in_pdf)
        client = _get_api_client()
        resp = client.post(
            "/api/upload_and_run_ocr",
            data={"file_id": file_id, "filename_orig": bad_orig},
        )
        assert resp.status_code == 400
    finally:
        if in_pdf.exists():
            in_pdf.unlink(missing_ok=True)


@pytest.mark.parametrize("bad_stem", ["../../evil", r"..\evil", "sub/evil", "sub\\evil", "..", "."])
def test_f11_dispatcher_validate_safe_stem_rejects_traversal(tmp_path: Path, bad_stem: str):
    """_validate_safe_stem raises ValueError for traversal stems."""
    with pytest.raises(ValueError):
        pdf_engine_dispatcher._validate_safe_stem(bad_stem, str(tmp_path))


def test_f11_dispatcher_main_rejects_traversal_and_writes_nothing_outside(tmp_path: Path):
    """pdf_engine_dispatcher.main rejects --output_stem '../../evil' before running engines."""
    pdf_path = tmp_path / "sample.pdf"
    out_dir = tmp_path / "out"
    out_dir.mkdir(parents=True, exist_ok=True)
    _make_minimal_pdf(pdf_path)

    with pytest.raises(ValueError):
        pdf_engine_dispatcher.main(
            [
                "--file",
                str(pdf_path),
                "--output_dir",
                str(out_dir),
                "--output_stem",
                "../../evil",
                "--engine",
                "pymupdf",
            ]
        )

    assert not (tmp_path / "evil.md").exists()
    assert not (tmp_path.parent / "evil.md").exists()


# ---------------------------------------------------------------------------
# F-14: _detect_three_line_tables skips redundant page.find_tables()
# ---------------------------------------------------------------------------


class _NoFindTablesPageProxy:
    """Proxy wrapping a real fitz.Page that records find_tables() invocations."""

    def __init__(self, page: Any) -> None:
        self._page = page
        self.find_tables_calls = 0

    def find_tables(self, *args: Any, **kwargs: Any) -> Any:
        self.find_tables_calls += 1
        return self._page.find_tables(*args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._page, name)


def test_f14_detect_three_line_tables_does_not_call_find_tables():
    """_detect_three_line_tables passes bordered_bboxes so page.find_tables() is never re-run."""
    doc: Any = fitz.open()
    try:
        page = doc.new_page(width=500, height=700)
        # Draw 3 horizontal rules wider than 35% of page width so segment extraction is non-empty
        for y in (100.0, 130.0, 200.0):
            page.draw_line(fitz.Point(50.0, y), fitz.Point(450.0, y))

        proxy = _NoFindTablesPageProxy(page)
        result = _detect_three_line_tables(proxy, blocks=[], table_bboxes=[])
        assert isinstance(result, list)
        assert proxy.find_tables_calls == 0
    finally:
        doc.close()
