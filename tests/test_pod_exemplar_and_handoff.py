# -*- coding: utf-8 -*-
"""
Plan 2 Verification Suite Part 2: VLM Continuation, Handoff, ExemplarLearner & In-Place Diffusion
=================================================================================================
Covers:
- P5: vlm_continuation manual_boundary_idx paragraph mapping, front human seed DOM preservation in
      both full-book and truncated-slice modes, JSON IndexTagging without text rewriting.
- P6: handoff_from_ocr -> 2_compile_blueprint reads existing source_book.pdf & Book_raw.docx;
      scanned PDF falls back to Book_raw.md / refactored build_ast_from_docx().
- P8–P12: Synthetic DOCX fixtures + optional real data/01_input AUTO/FULL first-chapter slice:
      truncated learning, O(N+M) DiffAligner, non-colliding Chapter/Section & （一）/（1）,
      表8−1 U+2212, 表13-1..表13-4 exact table matching without deleting "表13-3结果显示...",
      pure-image paragraph style diffusion preserving <w:drawing>, Normal demotion guard,
      split_circled_num_rule not splitting inline lists.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, patch

import docx
from docx.enum.style import WD_STYLE_TYPE
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from fastapi.testclient import TestClient
import fitz
import pytest

from src.pod_studio.blueprint_schema import BookBlueprint
from src.pod_studio.exemplar_learner import DiffAligner, ExemplarLearner
from src.pod_studio.pod_service import _upgrade_flattened_tables_and_split_headings_in_docx, propagate_and_validate_session
from src.pod_studio.section_ast import ParagraphUnit, SectionAST, SectionUnit
from src.pod_studio.vlm_continuation_engine import SecureVLMContinuationEngine
from src.web.app import app
from src.web.dependencies import CFG, PATHS


def _get_api_client() -> TestClient:
    client = TestClient(app)
    if CFG.auth_enabled and CFG.auth_password:
        client.headers["X-API-Key"] = CFG.auth_password
    return client


def _make_pdf(path: Path, pages: list[str]) -> None:
    doc = fitz.open()
    for text in pages:
        p = doc.new_page(width=500, height=700)
        p.insert_text((50, 80), text, fontsize=12, fontname="china-ss")
    doc.save(str(path))
    doc.close()


def _make_scanned_pdf(path: Path) -> None:
    """Create an image-only PDF with zero text layer."""
    doc = fitz.open()
    p = doc.new_page(width=400, height=600)
    # Draw a rectangle (no text)
    p.draw_rect(fitz.Rect(20, 20, 380, 580))
    doc.save(str(path))
    doc.close()


def _add_dummy_drawing_paragraph(doc: docx.Document, style_name: str) -> docx.text.paragraph.Paragraph:
    """Add a pure-image paragraph containing a <w:drawing> XML child and zero visible text."""
    p = doc.add_paragraph("")
    p.style = doc.styles[style_name]
    r = OxmlElement("w:r")
    drawing = OxmlElement("w:drawing")
    r.append(drawing)
    p._p.append(r)
    return p


# ---------------------------------------------------------------------------
# P5: vlm_continuation dual seed shapes, paragraph boundary mapping, JSON IndexTagging
# ---------------------------------------------------------------------------


def test_p5_vlm_continuation_full_book_seed_preserves_front_dom(tmp_path: Path):
    """Full-book seed preserves 0..last_modified_idx native DOM and applies JSON IndexTagging to tail."""
    engine = SecureVLMContinuationEngine(workspace_base=tmp_path)
    pdf_path = tmp_path / "book.pdf"
    _make_pdf(pdf_path, ["第一章 緒論\n前段人工精修內容。", "第二章 臨床診斷\n後段待標記段落內容。"])

    sec1 = SectionUnit(
        section_id="sec_001",
        title="第一章 緒論",
        level=1,
        paragraphs=[ParagraphUnit(para_id="sec_001_p000", raw_text="前段人工精修內容。", page_num=1)],
    )
    sec2 = SectionUnit(
        section_id="sec_002",
        title="第二章 臨床診斷",
        level=1,
        paragraphs=[ParagraphUnit(para_id="sec_002_p000", raw_text="後段待標記段落內容。", page_num=2)],
    )
    ast_path = tmp_path / "Book_raw_ast.json"
    SectionAST.dump_book_ast_json([sec1, sec2], ast_path)

    # Full-book seed: contains both chapters, with custom style on paragraph 1 (front zone)
    seed_docx = tmp_path / "Book_seed.docx"
    d_seed = docx.Document()
    d_seed.styles.add_style("重點框", WD_STYLE_TYPE.PARAGRAPH)
    d_seed.add_heading("第一章 緒論", level=1)
    p_human = d_seed.add_paragraph("前段人工精修內容（已精修保留）。")
    p_human.style = "重點框"
    d_seed.add_heading("第二章 臨床診斷", level=1)
    d_seed.add_paragraph("後段待標記段落內容。")
    d_seed.save(str(seed_docx))

    session_ws = tmp_path / "session_full_seed"
    mock_json = json.dumps(
        [{"para_id": "sec_002_p000", "style": "重點框", "prepend_badge": "【要點】"}],
        ensure_ascii=False,
    )

    with patch("src.utils.ollama_client.async_ollama_chat", new_callable=AsyncMock, return_value=mock_json):
        res = asyncio.run(
            engine.execute_continuation(
                pdf_path=pdf_path,
                raw_ast_path=ast_path,
                seed_docx_path=seed_docx,
                target_session_dir=session_ws,
                model_name="mock_vlm",
                manual_boundary_idx=1,
            )
        )

    assert res.validation_passed is True
    assert res.completed_docx_path
    out_doc = docx.Document(res.completed_docx_path)
    all_texts = [p.text for p in out_doc.paragraphs if p.text.strip()]
    # Front human seed preserved verbatim
    assert any("前段人工精修內容（已精修保留）。" in t for t in all_texts)
    # Tail not duplicated
    assert sum(1 for t in all_texts if "後段待標記段落內容。" in t) == 1


def test_p5_vlm_continuation_truncated_slice_seed_appends_tail(tmp_path: Path):
    """Truncated-slice seed preserves seed DOM and appends only remaining chapters via IndexTagging."""
    engine = SecureVLMContinuationEngine(workspace_base=tmp_path)
    pdf_path = tmp_path / "book_slice.pdf"
    _make_pdf(pdf_path, ["第一章 緒論\n第一章人工精修。", "第二章 治療原則\n第二章待接續正文。"])

    sec1 = SectionUnit(
        section_id="sec_001",
        title="第一章 緒論",
        level=1,
        paragraphs=[ParagraphUnit(para_id="sec_001_p000", raw_text="第一章人工精修。", page_num=1)],
    )
    sec2 = SectionUnit(
        section_id="sec_002",
        title="第二章 治療原則",
        level=1,
        paragraphs=[ParagraphUnit(para_id="sec_002_p000", raw_text="第二章待接續正文。", page_num=2)],
    )
    ast_path = tmp_path / "Book_raw_ast.json"
    SectionAST.dump_book_ast_json([sec1, sec2], ast_path)

    # Truncated slice seed: ONLY chapter 1
    seed_docx = tmp_path / "Book_seed_slice.docx"
    d_seed = docx.Document()
    d_seed.add_heading("第一章 緒論", level=1)
    d_seed.add_paragraph("第一章人工精修。")
    d_seed.save(str(seed_docx))

    session_ws = tmp_path / "session_slice_seed"
    mock_json = json.dumps(
        [{"para_id": "sec_002_p000", "style": "Normal", "prepend_badge": ""}],
        ensure_ascii=False,
    )

    with patch("src.utils.ollama_client.async_ollama_chat", new_callable=AsyncMock, return_value=mock_json):
        res = asyncio.run(
            engine.execute_continuation(
                pdf_path=pdf_path,
                raw_ast_path=ast_path,
                seed_docx_path=seed_docx,
                target_session_dir=session_ws,
                model_name="mock_vlm",
            )
        )

    assert res.validation_passed is True
    assert res.completed_docx_path
    out_doc = docx.Document(res.completed_docx_path)
    joined = "\n".join(p.text for p in out_doc.paragraphs)
    assert "第一章人工精修。" in joined
    assert "第二章待接續正文。" in joined


# ---------------------------------------------------------------------------
# P6: handoff_from_ocr -> 2_compile_blueprint & scanned PDF fallback
# ---------------------------------------------------------------------------


def test_p6_handoff_from_ocr_and_compile_blueprint_reads_existing_pdf():
    """handoff_from_ocr copies Book_raw.docx, Book_seed.docx, Book_raw.md, source_book.pdf; compile_blueprint uses existing PDF."""
    stem = f"test_p6_handoff_{uuid.uuid4().hex[:8]}"
    out_docx = PATHS.output_dir / f"{stem}.docx"
    out_md = PATHS.output_dir / f"{stem}.md"
    in_pdf = PATHS.input_dir / f"{stem}.pdf"
    session_dir: Path | None = None

    try:
        PATHS.output_dir.mkdir(parents=True, exist_ok=True)
        PATHS.input_dir.mkdir(parents=True, exist_ok=True)

        d = docx.Document()
        d.add_heading("第一章 測試交接", level=1)
        d.add_paragraph("這是向量 PDF 交接測試的段落文字。")
        d.save(str(out_docx))

        out_md.write_text("# 第一章 測試交接\n\n這是向量 PDF 交接測試的段落文字。\n", encoding="utf-8")
        _make_pdf(in_pdf, ["第一章 測試交接\n這是向量 PDF 交接測試的段落文字。"])

        client = _get_api_client()
        r_handoff = client.post("/api/pod/handoff_from_ocr", data={"filename_stem": stem})
        assert r_handoff.status_code == 200
        sid = r_handoff.json()["session_id"]
        session_dir = PATHS.output_dir / "pod_workspaces" / sid

        assert (session_dir / "Book_seed.docx").exists()
        assert (session_dir / "Book_raw.docx").exists()
        assert (session_dir / "Book_raw.md").exists()
        assert (session_dir / "source_book.pdf").exists()

        # Compile blueprint without re-uploading pdf_file
        with open(session_dir / "Book_seed.docx", "rb") as f_seed:
            r_compile = client.post(
                "/api/pod/2_compile_blueprint",
                data={"session_id": sid},
                files={"seed_file": ("Book_seed.docx", f_seed, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
            )
        assert r_compile.status_code == 200
        assert (session_dir / "Book_raw_ast.json").exists()
        assert (session_dir / "book_blueprint.json").exists()
    finally:
        for p in (out_docx, out_md, in_pdf):
            if p.exists():
                p.unlink(missing_ok=True)
        if session_dir and session_dir.exists():
            shutil.rmtree(session_dir, ignore_errors=True)


def test_p6_scanned_pdf_uses_book_raw_md_instead_of_empty_vector_ast():
    """Scanned image-only PDF must not produce a 0-char AST; compile_blueprint builds AST from Book_raw.md."""
    stem = f"test_p6_scanned_{uuid.uuid4().hex[:8]}"
    out_docx = PATHS.output_dir / f"{stem}.docx"
    out_md = PATHS.output_dir / f"{stem}.md"
    in_pdf = PATHS.input_dir / f"{stem}.pdf"
    session_dir: Path | None = None

    try:
        PATHS.output_dir.mkdir(parents=True, exist_ok=True)
        PATHS.input_dir.mkdir(parents=True, exist_ok=True)

        d = docx.Document()
        d.add_heading("第一章 掃描書章節", level=1)
        d.add_paragraph("掃描版 OCR 辨識出的文字內容。")
        d.save(str(out_docx))

        out_md.write_text("# 第一章 掃描書章節\n\n掃描版 OCR 辨識出的文字內容。\n", encoding="utf-8")
        _make_scanned_pdf(in_pdf)

        client = _get_api_client()
        r_handoff = client.post("/api/pod/handoff_from_ocr", data={"filename_stem": stem})
        assert r_handoff.status_code == 200
        sid = r_handoff.json()["session_id"]
        session_dir = PATHS.output_dir / "pod_workspaces" / sid

        with open(session_dir / "Book_seed.docx", "rb") as f_seed:
            r_compile = client.post(
                "/api/pod/2_compile_blueprint",
                data={"session_id": sid},
                files={"seed_file": ("Book_seed.docx", f_seed, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
            )
        assert r_compile.status_code == 200
        ast_sections = SectionAST.load_book_ast_json(session_dir / "Book_raw_ast.json")
        total_chars = sum(len(p.raw_text) for s in ast_sections for p in s.paragraphs)
        assert total_chars > 0
        assert any("掃描版 OCR 辨識出的文字內容" in p.raw_text for s in ast_sections for p in s.paragraphs)
    finally:
        for p in (out_docx, out_md, in_pdf):
            if p.exists():
                p.unlink(missing_ok=True)
        if session_dir and session_dir.exists():
            shutil.rmtree(session_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# P8–P12: Synthetic DOCX Fixtures
# ---------------------------------------------------------------------------


def test_p8_truncated_learning_and_fast_diff_aligner(tmp_path: Path):
    """Learning truncates at last_modified_idx while keeping built-in tail styles in template_styles_used."""
    gold_path = tmp_path / "truncated_gold.docx"
    d = docx.Document()
    d.styles.add_style("重點條目", WD_STYLE_TYPE.PARAGRAPH)
    # Front edited zone: 0..3
    for i in range(4):
        p = d.add_paragraph(f"（{i + 1}）人工精修條目 {i + 1}")
        p.style = "重點條目"
    # Untouched tail: 4..103 with Heading 3
    for i in range(100):
        p = d.add_paragraph(f"（{i + 10}）後段未修段落 {i}")
        p.style = "Heading 3"
    d.save(str(gold_path))

    bp = ExemplarLearner.learn_from_docx_pair(raw_docx_path="", golden_docx_path=gold_path)
    assert bp.metadata.get("seed_last_modified_idx") == 3
    # Exemplar styles reflect truncated zone, while template_styles_used allows Heading 3 in tail
    assert "重點條目" in bp.metadata.get("exemplar_styles_used", bp.template_styles_used)
    assert "Heading 3" in bp.template_styles_used

    # O(N+M) DiffAligner preserves badge induction
    raw_paras = "\n\n".join(f"第{i}段測試標準內文內容。" for i in range(250))
    gold_paras = "\n\n".join(
        f"【導讀】第{i}段測試標準內文內容。" if i < 5 else f"第{i}段測試標準內文內容。"
        for i in range(250)
    )
    aligned = DiffAligner.align_paragraphs(raw_paras, gold_paras)
    assert len(aligned) == 5
    assert all(r.inject_prefix_badge == "【導讀】" for r in aligned)


def test_p9_non_colliding_chapter_section_parens_and_unicode_minus(tmp_path: Path):
    """Chapter/Section and （一）/（1） do not collide; 表8−1 (U+2212) matches; （見圖2-1） not misclassified."""
    gold_path = tmp_path / "p9_gold.docx"
    d = docx.Document()
    for st in ("章標題", "節標題", "漢字括號", "數字括號", "表題樣式"):
        d.styles.add_style(st, WD_STYLE_TYPE.PARAGRAPH)

    for t in ("第一章 總論", "第二章 各論"):
        p = d.add_paragraph(t)
        p.style = "章標題"
    for t in ("第一节 基礎", "第二节 臨床"):
        p = d.add_paragraph(t)
        p.style = "節標題"
    for t in ("（一）病因", "（二）病理"):
        p = d.add_paragraph(t)
        p.style = "漢字括號"
    for t in ("（1）急性期", "（2）慢性期"):
        p = d.add_paragraph(t)
        p.style = "數字括號"
    for t in ("表8−1 劑量對照", "表8−2 療效統計"):  # U+2212 minus
        p = d.add_paragraph(t)
        p.style = "表題樣式"
    d.add_paragraph("（見圖2-1）")
    d.add_paragraph("（續上頁）")
    d.save(str(gold_path))

    bp = ExemplarLearner.learn_from_docx_pair(raw_docx_path="", golden_docx_path=gold_path)
    from src.pod_studio.propagation_engine import PropagationEngine

    engine = PropagationEngine(bp)
    classified = engine.classify_paragraphs_hybrid(
        [
            (0, "第三章 治療"),
            (1, "第三节 預後"),
            (2, "（三）併發症"),
            (3, "（3）恢復期"),
            (4, "表9−3 追蹤紀錄"),
            (5, "（見圖2-1）"),
        ],
        engine_mode="rule_first",
    )
    assert classified[0] == "章標題"
    assert classified[1] == "節標題"
    assert classified[2] == "漢字括號"
    assert classified[3] == "數字括號"
    assert classified[4] == "表題樣式"
    assert classified[5] == "Normal"


def test_p10_split_circled_num_rule_does_not_split_inline_lists(tmp_path: Path):
    """Inline circled numbers in exemplar (line-start ratio < 0.6) must not generate split_circled_num_rule."""
    gold_path = tmp_path / "p10_inline.docx"
    d = docx.Document()
    d.styles.add_style("內文精修", WD_STYLE_TYPE.PARAGRAPH)
    p1 = d.add_paragraph("治療原則包含：① 控制感染；② 局部保濕；③ 避免刺激。")
    p1.style = "內文精修"
    p2 = d.add_paragraph("注意事項如下：① 規律作息；② 忌食辛辣。")
    p2.style = "內文精修"
    d.save(str(gold_path))

    bp = ExemplarLearner.learn_from_docx_pair(raw_docx_path="", golden_docx_path=gold_path)
    rule_ids = {r.rule_id for r in bp.style_rules}
    assert "split_circled_num_rule" not in rule_ids


def test_p11_inplace_table_upgrade_exact_table_id_and_body_sentence_guard(tmp_path: Path):
    """表13-1..表13-4 match exact table IDs without deleting body sentence '表13-3结果显示...'."""
    seed_doc = docx.Document()
    seed_doc.add_paragraph("表13-1 基礎指標")
    seed_doc.add_paragraph("項目 數值")
    seed_doc.add_paragraph("表13-3结果显示疗效显著。")
    seed_doc.add_paragraph("表13-3 臨床分組對照")
    seed_doc.add_paragraph("組別 人數")
    seed_doc.add_paragraph("後續正常正文段落。")

    ast_sections = [
        SectionUnit(
            section_id="sec_tbl",
            title="表格測試",
            level=1,
            paragraphs=[
                ParagraphUnit(
                    para_id="t1",
                    raw_text="| 項目 | 數值 |\n| --- | --- |\n| A | 10 |",
                    font_name="table",
                    caption_text="表13-1 基礎指標",
                    page_num=1,
                ),
                ParagraphUnit(
                    para_id="t3",
                    raw_text="| 組別 | 人數 |\n| --- | --- |\n| 治療組 | 50 |",
                    font_name="table",
                    caption_text="表13-3 臨床分組對照",
                    page_num=1,
                ),
            ],
        )
    ]

    _upgrade_flattened_tables_and_split_headings_in_docx(
        seed_doc=seed_doc,
        ast_sections=ast_sections,
        last_modified_idx=-1,
        blueprint=BookBlueprint(book_name="P11Test", template_styles_used=["Normal"]),
    )

    body_texts = [p.text for p in seed_doc.paragraphs]
    assert "表13-3结果显示疗效显著。" in body_texts
    assert "後續正常正文段落。" in body_texts
    assert len(seed_doc.tables) == 2


def test_p12_normal_demotion_guard_and_pure_image_paragraph_diffusion(tmp_path: Path):
    """Pure-image paragraphs get image_paragraph_style without losing <w:drawing>; legitimate Headings are preserved."""
    session_dir = tmp_path / "pod_p12"
    session_dir.mkdir(parents=True, exist_ok=True)

    seed_doc = docx.Document()
    seed_doc.styles.add_style("圖片置中", WD_STYLE_TYPE.PARAGRAPH)
    seed_doc.styles.add_style("重點說明", WD_STYLE_TYPE.PARAGRAPH)

    # Front human-edited zone (0..2)
    p0 = seed_doc.add_paragraph("重點：前段範例")
    p0.style = "重點說明"
    _add_dummy_drawing_paragraph(seed_doc, "圖片置中")
    _add_dummy_drawing_paragraph(seed_doc, "圖片置中")

    # Tail zone (3..5)
    p_legit_h2 = seed_doc.add_paragraph("合法短標題")
    p_legit_h2.style = "Heading 2"
    p_bad_h2 = seed_doc.add_paragraph(
        "這是一段長度超過五十五個字元而且以句號結尾的誤判標題段落，應該在後段擴散時被安全降級為標準內文樣式以符合排版規範。"
    )
    p_bad_h2.style = "Heading 2"
    _add_dummy_drawing_paragraph(seed_doc, "Heading 2")

    seed_path = session_dir / "Book_seed.docx"
    seed_doc.save(str(seed_path))

    # Build matching raw AST
    sections = [
        SectionUnit(
            section_id="sec_001",
            title="測試",
            level=1,
            paragraphs=[
                ParagraphUnit(para_id=f"sec_001_p{i:03d}", raw_text=p.text, page_num=1)
                for i, p in enumerate(seed_doc.paragraphs)
            ],
        )
    ]
    SectionAST.dump_book_ast_json(sections, session_dir / "Book_raw_ast.json")

    bp = ExemplarLearner.learn_from_docx_pair(raw_docx_path="", golden_docx_path=seed_path)
    assert bp.metadata.get("image_paragraph_style") == "圖片置中"

    final_docx, report, _ = propagate_and_validate_session(
        session_dir=session_dir,
        engine_mode="rule_first",
        custom_blueprint=bp,
    )
    assert report.is_valid is True
    assert final_docx is not None and final_docx.exists()

    out_doc = docx.Document(str(final_docx))
    # Legitimate short Heading 2 preserved
    assert out_doc.paragraphs[3].style.name == "Heading 2"
    # Invalid long sentence Heading 2 demoted to Normal
    assert out_doc.paragraphs[4].style.name in ("Normal", "內文", "標準")
    # Tail pure-image paragraph receives 圖片置中 AND retains <w:drawing>
    assert out_doc.paragraphs[5].style.name == "圖片置中"
    assert out_doc.paragraphs[5]._p.findall(f".//{qn('w:drawing')}")


# ---------------------------------------------------------------------------
# P8–P12: Optional Real data/01_input First-Chapter Slice Test
# ---------------------------------------------------------------------------


def test_p8_to_p12_real_data_01_input_auto_and_full_first_chapter(tmp_path: Path):
    """Optional integration test on real data/01_input AUTO + FULL first-chapter slice (skips if absent)."""
    auto_path = Path("data/01_input/皮肤科诊治要点与病例精讲【全自動整稿】.docx")
    full_path = Path("data/01_input/皮肤科诊治要点与病例精讲【完整版】.docx")
    if not auto_path.exists() or not full_path.exists():
        pytest.skip("data/01_input AUTO/FULL fixtures not present in CI")

    # Slice both documents to first 120 paragraphs for fast, deterministic CI execution
    auto_doc = docx.Document(str(auto_path))
    full_doc = docx.Document(str(full_path))
    assert len(full_doc.paragraphs) > 50
    assert len(auto_doc.paragraphs) > 50

    for doc_obj in (auto_doc, full_doc):
        body = doc_obj.element.body
        kept = 0
        for child in list(body):
            tag = child.tag.split("}")[-1] if "}" in child.tag else child.tag
            if tag == "sectPr":
                continue
            if tag == "p":
                kept += 1
            if kept > 120:
                body.remove(child)

    auto_slice = tmp_path / "auto_ch1.docx"
    full_slice = tmp_path / "full_ch1.docx"
    auto_doc.save(str(auto_slice))
    full_doc.save(str(full_slice))

    bp = ExemplarLearner.learn_from_docx_pair(raw_docx_path=auto_slice, golden_docx_path=full_slice)
    # Must not spuriously generate split_circled_num_rule on inline medical lists
    rule_ids = {r.rule_id for r in bp.style_rules}
    assert "split_circled_num_rule" not in rule_ids
    # Must record seed_last_modified_idx cleanly
    assert isinstance(bp.metadata.get("seed_last_modified_idx"), int)
