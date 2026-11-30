# -*- coding: utf-8 -*-
"""
Plan 2 Verification Suite Part 1: Gatekeeper, Validator, API Delivery Block & Zero Silent Fallback
==================================================================================================
Covers:
- P1: Staging atomicity, blocked delivery omission, 409 on /api/pod/download, /api/native_save_file,
      /api/open_file_folder for blocked final deliverables while allowing audit_report.json & Book_seed.docx.
- P2: PodValidator.validate_final_docx (in-place text deletion, invalid style, dual-zone front seed
      preservation), SectionUnit.set_markdown_override, DocxSerializer.merge_styles_from_template.
- P3: replace rewrite -> RED + is_valid=False, autojunk=False on >200-char sections,
      【缺字】 -> \uE000 atomic sentinel + WARNING without blocking.
- P4: rule_first 100% offline zero LLM calls, hybrid_ai raises RuntimeError without model/service,
      no silent except:pass on missing custom styles or broken images.
- P7: section_audits lowercase traffic_light, accurate red/yellow/green counts including badge errors.
"""

from __future__ import annotations

import json
import shutil
import uuid
from pathlib import Path
from unittest.mock import patch

import docx
from docx.enum.style import WD_STYLE_TYPE
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from fastapi.testclient import TestClient
import pytest

from src.pod_studio.blueprint_schema import BookBlueprint
from src.pod_studio.cjk_validator import PODIntegrityValidator
from src.pod_studio.docx_writer import DocxSerializer
from src.pod_studio.pod_service import propagate_and_validate_session
from src.pod_studio.pod_validator import PodValidator
from src.pod_studio.propagation_engine import PropagationEngine
from src.pod_studio.section_ast import ParagraphUnit, SectionAST, SectionUnit
from src.web.app import app
from src.web.dependencies import CFG, PATHS


def _get_api_client() -> TestClient:
    client = TestClient(app)
    if CFG.auth_enabled and CFG.auth_password:
        client.headers["X-API-Key"] = CFG.auth_password
    return client


# ---------------------------------------------------------------------------
# P1: Staging atomicity & 409 delivery gate on all 3 endpoints
# ---------------------------------------------------------------------------


def test_p1_failed_validation_deletes_staging_and_omits_final_docx(tmp_path: Path):
    """When validation fails, stale Book_POD_Final.docx is removed, staging is deleted, and final_docx is None."""
    session_dir = tmp_path / "pod_p1_block"
    session_dir.mkdir(parents=True, exist_ok=True)

    # Pre-create a stale deliverable to ensure it is purged before execution
    stale_final = session_dir / "Book_POD_Final.docx"
    stale_final.write_bytes(b"stale-content")

    sections = [
        SectionUnit(
            section_id="sec_001",
            title="第一章 測試",
            level=1,
            paragraphs=[
                ParagraphUnit(
                    para_id="sec_001_p000",
                    raw_text="這是一段缺少必備徽標的測試內文。",
                    page_num=1,
                )
            ],
            raw_content="# 第一章 測試\n\n這是一段缺少必備徽標的測試內文。",
        )
    ]
    SectionAST.dump_book_ast_json(sections, session_dir / "Book_raw_ast.json")

    bp = BookBlueprint(
        book_name="P1BlockedTest",
        template_styles_used=["Normal"],
        mandatory_section_badges=["臨床要點"],
    )

    final_docx, report, _ = propagate_and_validate_session(
        session_dir=session_dir,
        engine_mode="rule_first",
        custom_blueprint=bp,
    )

    assert report.is_valid is False
    assert final_docx is None
    assert not (session_dir / "Book_POD_Final.docx").exists()
    assert not (session_dir / "_staging_pod_final.docx").exists()
    audit_path = session_dir / "audit_report.json"
    assert audit_path.exists()
    audit_data = json.loads(audit_path.read_text(encoding="utf-8"))
    assert audit_data["is_valid"] is False


def test_p1_api_endpoints_block_failed_deliverable_and_allow_audit_and_seed(tmp_path: Path):
    """/api/pod/download, /api/native_save_file, /api/open_file_folder return 409 on blocked final deliverables."""
    session_id = f"pod_test_p1_{uuid.uuid4().hex[:8]}"
    session_dir = PATHS.output_dir / "pod_workspaces" / session_id
    session_dir.mkdir(parents=True, exist_ok=True)

    try:
        # Write blocked audit reports + dummy deliverables + allowed artifacts
        (session_dir / "audit_report.json").write_text(
            json.dumps({"is_valid": False, "red_count": 1}, ensure_ascii=False),
            encoding="utf-8",
        )
        (session_dir / "vlm_audit_report.json").write_text(
            json.dumps({"validation_passed": False}, ensure_ascii=False),
            encoding="utf-8",
        )
        for fname in ("Book_POD_Final.docx", "Book_VLM_Continued.docx", "Book_seed.docx"):
            d = docx.Document()
            d.add_paragraph("test")
            d.save(str(session_dir / fname))

        client = _get_api_client()
        rel_pod_final = f"data/03_output/pod_workspaces/{session_id}/Book_POD_Final.docx"
        rel_vlm_final = f"data/03_output/pod_workspaces/{session_id}/Book_VLM_Continued.docx"

        # 1. /api/pod/download blocks final deliverables when audit failed
        r_dl_pod = client.get(f"/api/pod/download/{session_id}/Book_POD_Final.docx")
        assert r_dl_pod.status_code == 409

        r_dl_vlm = client.get(f"/api/pod/download/{session_id}/Book_VLM_Continued.docx")
        assert r_dl_vlm.status_code == 409

        # 2. /api/pod/download allows audit_report.json & Book_seed.docx
        r_dl_audit = client.get(f"/api/pod/download/{session_id}/audit_report.json")
        assert r_dl_audit.status_code == 200

        r_dl_seed = client.get(f"/api/pod/download/{session_id}/Book_seed.docx")
        assert r_dl_seed.status_code == 200

        # 3. /api/native_save_file blocks final deliverables with 409
        dest_file = tmp_path / "copied_final.docx"
        r_save = client.post(
            "/api/native_save_file",
            json={
                "source_path": rel_pod_final,
                "destination_path": str(dest_file),
            },
        )
        assert r_save.status_code == 409
        assert not dest_file.exists()

        r_save_vlm = client.post(
            "/api/native_save_file",
            json={
                "source_path": rel_vlm_final,
                "destination_path": str(dest_file),
            },
        )
        assert r_save_vlm.status_code == 409

        # 4. /api/open_file_folder blocks final deliverables with 409
        r_open = client.post("/api/open_file_folder", json={"path": rel_pod_final})
        assert r_open.status_code == 409

        # 5. Once audit passes, /api/pod/download allows Book_POD_Final.docx
        (session_dir / "audit_report.json").write_text(
            json.dumps({"is_valid": True, "red_count": 0}, ensure_ascii=False),
            encoding="utf-8",
        )
        r_dl_ok = client.get(f"/api/pod/download/{session_id}/Book_POD_Final.docx")
        assert r_dl_ok.status_code == 200
    finally:
        shutil.rmtree(session_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# P2: validate_final_docx, SectionUnit.set_markdown_override, merge_styles_from_template
# ---------------------------------------------------------------------------


def test_p2_validate_final_docx_catches_deleted_text_and_invalid_style(tmp_path: Path):
    """validate_final_docx detects both in-place text deletion and undefined pStyle in final .docx."""
    raw_sections = [
        SectionUnit(
            section_id="sec_001",
            title="第一章 皮膚解剖",
            level=1,
            paragraphs=[
                ParagraphUnit(para_id="p0", raw_text="表皮由角質層、顆粒層、棘層與基底層組成。", page_num=1),
                ParagraphUnit(para_id="p1", raw_text="真皮富含膠原纖維與彈性纖維。", page_num=1),
            ],
        )
    ]
    bp = BookBlueprint(book_name="P2Test", template_styles_used=["Normal"])
    validator = PodValidator(bp)

    # Case A: Deleted text in final .docx
    deleted_docx = tmp_path / "deleted.docx"
    d1 = docx.Document()
    d1.add_paragraph("表皮由角質層組成。")  # deleted 顆粒層、棘層與基底層
    d1.add_paragraph("真皮富含膠原纖維與彈性纖維。")
    d1.save(str(deleted_docx))

    rep_del = validator.validate_final_docx(deleted_docx, raw_sections)
    assert rep_del.is_valid is False
    assert rep_del.red_count >= 1

    # Case B: Undefined pStyle in final .docx
    bad_style_docx = tmp_path / "bad_style.docx"
    d2 = docx.Document()
    p = d2.add_paragraph("表皮由角質層、顆粒層、棘層與基底層組成。")
    pPr = p._p.get_or_add_pPr()
    pStyle = OxmlElement("w:pStyle")
    pStyle.set(qn("w:val"), "GhostUndefinedStyleXYZ")
    pPr.append(pStyle)
    d2.add_paragraph("真皮富含膠原纖維與彈性纖維。")
    d2.save(str(bad_style_docx))

    rep_style = validator.validate_final_docx(bad_style_docx, raw_sections)
    assert rep_style.is_valid is False
    assert any(
        v.severity == "ERROR" and ("style" in v.check_type.lower() or "GhostUndefinedStyleXYZ" in v.message)
        for v in rep_style.violations
    )


def test_p2_validate_final_docx_preserves_human_edited_front_zone(tmp_path: Path):
    """Dual-zone verification preserves human edits in 0..last_modified_idx and catches tampering in front zone."""
    raw_sections = [
        SectionUnit(
            section_id="sec_001",
            title="第一章",
            level=1,
            paragraphs=[
                ParagraphUnit(para_id="p0", raw_text="原始生稿第一句話。", page_num=1),
                ParagraphUnit(para_id="p1", raw_text="原始生稿第二句話。", page_num=1),
                ParagraphUnit(para_id="p2", raw_text="後段自動排版段落保持原字不變。", page_num=2),
            ],
        )
    ]

    # Human edited paragraphs 0..1 in Book_seed.docx
    seed_docx = tmp_path / "Book_seed.docx"
    d_seed = docx.Document()
    d_seed.add_paragraph("人工精修後的第一句話完全不同。")
    d_seed.add_paragraph("人工精修後的第二句話。")
    d_seed.add_paragraph("後段自動排版段落保持原字不變。")
    d_seed.save(str(seed_docx))

    # Good final docx: preserves front zone 0..1 identically, keeps tail intact
    good_final = tmp_path / "good_final.docx"
    shutil.copy2(seed_docx, good_final)

    bp = BookBlueprint(book_name="DualZone", template_styles_used=["Normal"])
    validator = PodValidator(bp)
    rep_ok = validator.validate_final_docx(
        good_final,
        raw_sections,
        seed_docx_path=seed_docx,
        last_modified_idx=1,
    )
    assert rep_ok.is_valid is True

    # Tampered front zone in final docx -> must be caught as invalid
    tampered_final = tmp_path / "tampered_final.docx"
    d_bad = docx.Document(str(seed_docx))
    d_bad.paragraphs[0].text = "被洗掉的前段文字。"
    d_bad.save(str(tampered_final))

    rep_bad = validator.validate_final_docx(
        tampered_final,
        raw_sections,
        seed_docx_path=seed_docx,
        last_modified_idx=1,
    )
    assert rep_bad.is_valid is False


def test_p2_section_unit_set_markdown_override_updates_effective_content():
    """SectionUnit.set_markdown_override updates paragraphs so effective_content never shadows overrides."""
    sec = SectionUnit(
        section_id="sec_001",
        title="測試節",
        level=2,
        paragraphs=[
            ParagraphUnit(para_id="sec_001_p000", raw_text="舊段落內容。", page_num=3, bbox=[1.0, 2.0, 3.0, 4.0])
        ],
    )
    assert "舊段落內容" in sec.effective_content

    sec.set_markdown_override("【臨床要點】新覆寫內容。\n\n第二段覆寫內容。")
    assert "【臨床要點】新覆寫內容" in sec.effective_content
    assert "第二段覆寫內容" in sec.effective_content
    assert "舊段落內容" not in sec.effective_content
    assert len(sec.paragraphs) >= 2


def test_p2_merge_styles_from_template_merges_custom_styles_cleanly(tmp_path: Path):
    """DocxSerializer.merge_styles_from_template copies missing styles and strips cross-doc numPr."""
    tpl_path = tmp_path / "template.docx"
    tpl_doc = docx.Document()
    custom_style = tpl_doc.styles.add_style("重點提示框", WD_STYLE_TYPE.PARAGRAPH)
    # Inject a cross-doc w:numPr inside the custom style's pPr to verify stripping
    pPr = custom_style.element.find(qn("w:pPr"))
    if pPr is None:
        pPr = OxmlElement("w:pPr")
        custom_style.element.append(pPr)
    numPr = OxmlElement("w:numPr")
    numId = OxmlElement("w:numId")
    numId.set(qn("w:val"), "99")
    numPr.append(numId)
    pPr.append(numPr)
    tpl_doc.save(str(tpl_path))

    target_doc = docx.Document()
    assert "重點提示框" not in [s.name for s in target_doc.styles]

    DocxSerializer.merge_styles_from_template(target_doc, tpl_path)
    assert "重點提示框" in [s.name for s in target_doc.styles]

    # Verify cross-doc numPr was stripped
    merged_style = target_doc.styles["重點提示框"]
    merged_pPr = merged_style.element.find(qn("w:pPr"))
    if merged_pPr is not None:
        assert merged_pPr.find(qn("w:numPr")) is None

    # Verify style can be assigned and saved cleanly
    p = target_doc.add_paragraph("測試套用合併樣式")
    p.style = target_doc.styles["重點提示框"]
    out_path = tmp_path / "merged_out.docx"
    target_doc.save(str(out_path))
    reloaded = docx.Document(str(out_path))
    assert reloaded.paragraphs[0].style.name == "重點提示框"


# ---------------------------------------------------------------------------
# P3: replace rewrite -> RED, autojunk=False, 【缺字】 -> \uE000 sentinel
# ---------------------------------------------------------------------------


def test_p3_replace_rewrite_triggers_red_and_invalid():
    """Replacing a medical instruction with opposite meaning triggers RED + is_valid=False."""
    raw = "患者應每日口服藥物兩次，切勿自行停藥。"
    rewritten = "患者應每週注射藥物一次，可以隨時停藥。"

    cjk_val = PODIntegrityValidator(valid_docx_styles={"Normal"})
    res = cjk_val.validate_section("sec_001", "醫囑", raw, rewritten)
    assert res.status == "RED"
    assert len(res.replaced_fragments) > 0

    sec = SectionUnit(
        section_id="sec_001",
        title="醫囑",
        level=2,
        raw_content=raw,
        processed_content=rewritten,
        paragraphs=[ParagraphUnit(para_id="p0", raw_text=rewritten)],
    )
    bp = BookBlueprint(book_name="MedicalTest", template_styles_used=["Normal"])
    report = PodValidator(bp).validate_all([sec])
    assert report.is_valid is False
    assert report.red_count == 1
    assert any(v.check_type == "cjk_skeleton" and v.severity == "ERROR" for v in report.violations)


def test_p3_autojunk_false_prevents_false_replace_on_long_section():
    """Sections >200 chars with high-frequency characters must not trigger false replace/drop."""
    repeated_clause = "皮膚病變的診斷與治療原則需要結合臨床表現與病理檢查結果綜合判斷。"
    long_raw = "".join(f"第{i}條：{repeated_clause}" for i in range(1, 15))
    cjk_val = PODIntegrityValidator(valid_docx_styles={"Normal", "重點"})
    assert len(cjk_val.extract_skeleton(long_raw)) > 300

    processed = f'::: {{custom-style="重點"}}\n{long_raw}\n:::'
    res = cjk_val.validate_section("sec_long", "長章節", long_raw, processed)
    assert res.status == "GREEN"
    assert res.replaced_fragments == []
    assert res.dropped_fragments == []


def test_p3_missing_glyph_sentinel_and_warning_without_blocking():
    """【缺字】 maps to \uE000 atomic sentinel; keeping it emits WARNING without blocking, deleting it blocks."""
    skel = PODIntegrityValidator().extract_skeleton("此處有【缺字】待校對。")
    assert "\uE000" in skel
    assert "缺字" not in skel

    raw = "此處有【缺字】待校對。"
    bp = BookBlueprint(book_name="GlyphTest", template_styles_used=["Normal"])

    # Keeping 【缺字】 -> WARNING (YELLOW), is_valid=True
    sec_keep = SectionUnit(
        section_id="sec_001",
        title="缺字節",
        level=2,
        raw_content=raw,
        paragraphs=[ParagraphUnit(para_id="p0", raw_text=raw)],
    )
    rep_keep = PodValidator(bp).validate_all([sec_keep])
    assert rep_keep.is_valid is True
    assert rep_keep.yellow_count == 1
    assert any(v.check_type == "missing_glyph" and v.severity == "WARNING" for v in rep_keep.violations)
    assert rep_keep.section_audits[0]["traffic_light"] == "yellow"

    # Deleting 【缺字】 -> RED, is_valid=False
    sec_del = SectionUnit(
        section_id="sec_001",
        title="缺字節",
        level=2,
        raw_content=raw,
        paragraphs=[ParagraphUnit(para_id="p0", raw_text="此處有待校對。")],
    )
    rep_del = PodValidator(bp).validate_all([sec_del])
    assert rep_del.is_valid is False
    assert rep_del.red_count == 1


# ---------------------------------------------------------------------------
# P4: rule_first offline, hybrid_ai raises RuntimeError, no silent except:pass
# ---------------------------------------------------------------------------


def test_p4_rule_first_offline_zero_llm_calls(monkeypatch: pytest.MonkeyPatch):
    """rule_first mode never probes GEMINI_API_KEY or Ollama and returns deterministic Normal for unmatched."""
    monkeypatch.setenv("GEMINI_API_KEY", "fake-should-never-be-used")
    bp = BookBlueprint(book_name="OfflineTest", template_styles_used=["Normal"])
    engine = PropagationEngine(bp)

    with patch("src.utils.ollama_client.ollama_structured_chat", side_effect=AssertionError("Ollama must not be called")), \
         patch("src.utils.ollama_client.is_ollama_available", side_effect=AssertionError("Ollama must not be probed")):
        result = engine.classify_paragraphs_hybrid(
            paragraphs=[(0, "這是一段完全不命中任何規則的普通內文。")],
            ai_client=None,
            model=None,
            engine_mode="rule_first",
        )

    assert result == {0: "Normal"}


def test_p4_hybrid_ai_raises_runtime_error_when_no_model_or_service(monkeypatch: pytest.MonkeyPatch):
    """hybrid_ai raises RuntimeError when no model/service/key is available instead of silently falling back."""
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("DEFAULT_AI_MODEL", raising=False)
    bp = BookBlueprint(book_name="HybridFailTest", template_styles_used=["Normal"])
    engine = PropagationEngine(bp)

    with patch("src.utils.ollama_client.is_ollama_available", return_value=False), \
         patch.object(PropagationEngine, "_resolve_gemini_api_key", return_value=None):
        with pytest.raises(RuntimeError):
            engine.classify_paragraphs_hybrid(
                paragraphs=[(0, "需要 AI 分類的未命中段落。")],
                ai_client=None,
                model=None,
                engine_mode="hybrid_ai",
            )


def test_p4_docx_serializer_raises_on_missing_custom_style_or_corrupt_image(tmp_path: Path):
    """DocxSerializer raises RuntimeError on missing custom style or missing/corrupt image."""
    # Case 1: Missing custom style
    sec_bad_style = SectionUnit(
        section_id="sec_001",
        title="測試",
        level=1,
        paragraphs=[
            ParagraphUnit(para_id="p0", raw_text="測試文字", custom_style="不存在的自訂樣式XYZ")
        ],
    )
    with pytest.raises(RuntimeError):
        DocxSerializer.render_sections_to_docx(
            sections=[sec_bad_style],
            output_docx_path=tmp_path / "bad_style_out.docx",
            base_dir=tmp_path,
        )

    # Case 2: Missing image file
    sec_bad_img = SectionUnit(
        section_id="sec_002",
        title="測試圖",
        level=1,
        paragraphs=[
            ParagraphUnit(para_id="p0", raw_text="![圖1](nonexistent_image.png)")
        ],
    )
    with pytest.raises(RuntimeError):
        DocxSerializer.render_sections_to_docx(
            sections=[sec_bad_img],
            output_docx_path=tmp_path / "bad_img_out.docx",
            base_dir=tmp_path,
        )


# ---------------------------------------------------------------------------
# P7: section_audits lowercase traffic_light & accurate counts incl. badge errors
# ---------------------------------------------------------------------------


def test_p7_section_audits_lowercase_traffic_light_and_badge_error_counts():
    """Intact CJK skeleton with missing mandatory badge must yield traffic_light='red' and red_count=1."""
    raw = "這是一段骨架完好但缺少必備徽標的內文。"
    sec = SectionUnit(
        section_id="sec_001",
        title="臨床表現",
        level=2,
        raw_content=raw,
        paragraphs=[ParagraphUnit(para_id="p0", raw_text=raw)],
    )
    bp = BookBlueprint(
        book_name="AuditPanelTest",
        template_styles_used=["Normal"],
        mandatory_section_badges=["診斷要點"],
    )
    report = PodValidator(bp).validate_all([sec])

    assert report.is_valid is False
    assert report.red_count == 1
    assert report.green_count == 0
    assert report.yellow_count == 0
    assert len(report.section_audits) == 1

    audit = report.section_audits[0]
    assert audit["traffic_light"] == "red"
    assert audit["title"] == "臨床表現"
    assert audit["paragraph_count"] == 1
    assert audit["char_count"] > 0
    assert len(audit["violations"]) >= 1
