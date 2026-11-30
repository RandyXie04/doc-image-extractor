# -*- coding: utf-8 -*-
"""Targeted tests for XML 1.0 control-character sanitization in POD DOCX writers."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import docx

from src.pod_studio.docx_writer import DocxSerializer
from src.pod_studio.pod_service import (
    _sanitize_xml_text,
    extract_raw_from_markdown,
    extract_raw_from_pdf,
)
from src.pod_studio.section_ast import ParagraphUnit, SectionUnit


def test_sanitize_xml_text_strips_illegal_control_chars_only() -> None:
    raw = "［1］\x07刘晓娟\x00\x0b\x0c\x1f\x7f\ufffe\uffff\t第一行\n第二行"
    assert _sanitize_xml_text(raw) == "［1］刘晓娟\t第一行\n第二行"


def test_extract_raw_from_pdf_vector_ast_sanitizes_control_chars(tmp_path: Path) -> None:
    pdf_path = tmp_path / "dummy.pdf"
    pdf_path.write_bytes(b"%PDF-1.4\n%%EOF\n")
    session_dir = tmp_path / "session"

    sec = SectionUnit(
        section_id="sec_001",
        title="参考文献\x07",
        level=2,
        paragraphs=[
            ParagraphUnit(
                para_id="sec_001_p001",
                raw_text="［1］\x07刘晓娟，范爱萍．盆腔炎诊治规范［J］．2015.",
            )
        ],
    )
    fake_book_ast = SimpleNamespace(sections=[sec], image_blocks=[])

    with (
        patch("src.pod_studio.pod_service.extract_book_vector_ast", return_value=fake_book_ast),
        patch("src.pod_studio.pod_service.SectionAdapter.to_sections", return_value=[sec]),
    ):
        _, _, raw_docx_path = extract_raw_from_pdf(
            pdf_path=pdf_path,
            session_dir=session_dir,
            use_vector_ast=True,
            enable_footnotes=False,
        )

    assert raw_docx_path.exists()
    doc = docx.Document(str(raw_docx_path))
    texts = [p.text for p in doc.paragraphs]
    assert "参考文献" in texts
    assert "［1］刘晓娟，范爱萍．盆腔炎诊治规范［J］．2015." in texts


def test_extract_raw_from_markdown_sanitizes_control_chars(tmp_path: Path) -> None:
    md_text = "## 标题\x07\n\n［2］\x07中华医学会\x00测试段落。"
    _, _, raw_docx_path = extract_raw_from_markdown(md_text, tmp_path / "md_session")

    assert raw_docx_path.exists()
    doc = docx.Document(str(raw_docx_path))
    texts = [p.text for p in doc.paragraphs]
    assert "标题" in texts
    assert "［2］中华医学会测试段落。" in texts


def test_docx_serializer_add_formatted_runs_sanitizes_control_chars() -> None:
    doc = docx.Document()
    p = doc.add_paragraph()
    DocxSerializer._add_formatted_runs(p, "正文\x0710<sup>9\x0b</sup>/L\x00")
    assert p.text == "正文109/L"
    assert any(r.font.superscript and r.text == "9" for r in p.runs)
