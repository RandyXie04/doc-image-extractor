# -*- coding: utf-8 -*-
"""
Unit and integration tests for SecureVLMContinuationEngine
"""

import os
import sys
import json
import asyncio
import unittest
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
import docx
import fitz
import pytest

# Ensure root directory is on sys.path
root_dir = Path(__file__).parent.parent.resolve()
if str(root_dir) not in sys.path:
    sys.path.insert(0, str(root_dir))

from src.pod_studio.vlm_continuation_engine import (
    SecureVLMContinuationEngine,
    ContinuationResult,
    VisualExemplarPair,
)
from src.pod_studio.section_ast import SectionUnit, ParagraphUnit, SectionAST
from src.pod_studio.visual_fallback_repair import repair_corrupted_section_with_vlm
from src.pod_studio.blueprint_schema import BookBlueprint


class TestVLMContinuation(unittest.TestCase):

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.temp_dir.name)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_engine_initialization(self):
        """驗證引擎初始化與工作區隔離建立"""
        t1 = self.tmp_path / "t1"
        engine = SecureVLMContinuationEngine(workspace_base=t1, max_concurrency=3)
        self.assertTrue(engine.workspace_base.exists())
        self.assertEqual(engine.max_concurrency, 3)
        self.assertEqual(engine.dpi, 150)

    def test_exemplar_extraction_and_alignment(self):
        """驗證從人工精修 DOCX 與生稿 AST 比對定位切分點"""
        t2 = self.tmp_path / "t2"
        engine = SecureVLMContinuationEngine(workspace_base=t2)

        # 1. 建立測試 PDF
        pdf_path = t2 / "test_book.pdf"
        t2.mkdir(parents=True, exist_ok=True)
        doc = fitz.open()
        p1 = doc.new_page()
        p1.insert_text((50, 50), "第一章 數位出版緒論\n這是第一章內文，由人工精修。")
        p2 = doc.new_page()
        p2.insert_text((50, 50), "第二章 版面自動化排版\n這是第二章待接續內文。")
        doc.save(str(pdf_path))
        doc.close()

        # 2. 建立生稿 AST
        sec1 = SectionUnit(
            section_id="sec_001",
            title="第一章 數位出版緒論",
            level=1,
            paragraphs=[
                ParagraphUnit(para_id="p1", raw_text="這是第一章內文，由人工精修。", page_num=1)
            ]
        )
        sec2 = SectionUnit(
            section_id="sec_002",
            title="第二章 版面自動化排版",
            level=1,
            paragraphs=[
                ParagraphUnit(para_id="p2", raw_text="這是第二章待接續內文。", page_num=2)
            ]
        )
        raw_sections = [sec1, sec2]
        ast_path = t2 / "Book_raw_ast.json"
        SectionAST.dump_book_ast_json(raw_sections, ast_path)

        # 3. 建立前 10% 人工精修 DOCX (僅包含第一章)
        seed_docx = t2 / "Book_seed.docx"
        doc_seed = docx.Document()
        doc_seed.add_heading("第一章 數位出版緒論", level=1)
        doc_seed.add_paragraph("【導讀】這是第一章內文，由人工精修。")
        doc_seed.save(str(seed_docx))

        # 4. 執行示範萃取與切分比對
        exemplars, seed_count = engine.extract_seed_exemplars_sync(
            pdf_path=pdf_path,
            raw_sections=raw_sections,
            seed_docx_path=seed_docx,
        )

        self.assertEqual(seed_count, 1)
        self.assertEqual(len(exemplars), 1)
        self.assertEqual(exemplars[0].section_title, "第一章 數位出版緒論")
        self.assertGreater(len(exemplars[0].page_image_bytes), 0)

    def test_execute_continuation_flow(self):
        """驗證非同步完整接續流程與 DOCX/MD/JSON 產出"""
        t3 = self.tmp_path / "t3"
        engine = SecureVLMContinuationEngine(workspace_base=t3)

        pdf_path = t3 / "test_book.pdf"
        t3.mkdir(parents=True, exist_ok=True)
        doc = fitz.open()
        p1 = doc.new_page()
        p1.insert_text((50, 50), "第1節 緒論")
        p2 = doc.new_page()
        p2.insert_text((50, 50), "第2節 排版原理")
        doc.save(str(pdf_path))
        doc.close()

        sec1 = SectionUnit(
            section_id="sec_001",
            title="第1節 緒論",
            level=2,
            paragraphs=[ParagraphUnit(para_id="p1", raw_text="緒論內容", page_num=1)]
        )
        sec2 = SectionUnit(
            section_id="sec_002",
            title="第2節 排版原理",
            level=2,
            paragraphs=[ParagraphUnit(para_id="p2", raw_text="排版原理與自動化規格", page_num=2)]
        )
        ast_path = t3 / "Book_raw_ast.json"
        SectionAST.dump_book_ast_json([sec1, sec2], ast_path)

        seed_docx = t3 / "Book_seed.docx"
        doc_seed = docx.Document()
        doc_seed.add_heading("第1節 緒論", level=2)
        doc_seed.add_paragraph("緒論內容")
        doc_seed.save(str(seed_docx))

        session_workspace = t3 / "test_session_123"

        mock_vlm_response = json.dumps(
            [{"para_id": "p2", "style": "Normal", "prepend_badge": ""}],
            ensure_ascii=False,
        )
        with patch(
            "src.utils.ollama_client.async_ollama_chat",
            new_callable=AsyncMock,
            return_value=mock_vlm_response,
        ):
            result = asyncio.run(
                engine.execute_continuation(
                    pdf_path=pdf_path,
                    raw_ast_path=ast_path,
                    seed_docx_path=seed_docx,
                    target_session_dir=session_workspace,
                    model_name="mock_test_model",
                )
            )

        self.assertEqual(result.session_id, "test_session_123")
        self.assertEqual(result.total_sections, 2)
        self.assertEqual(result.seed_sections_count, 1)
        self.assertEqual(result.continued_sections_count, 1)
        self.assertTrue(result.validation_passed)
        self.assertTrue(Path(result.completed_docx_path).exists())
        self.assertTrue(Path(result.completed_md_path).exists())
        self.assertTrue((session_workspace / "vlm_audit_report.json").exists())

    def test_execute_continuation_blocked_omits_final_docx(self):
        """驗證驗收失敗時刪除 staging 檔案且不產出 Book_VLM_Continued.docx"""
        t4 = self.tmp_path / "t4"
        engine = SecureVLMContinuationEngine(workspace_base=t4)

        pdf_path = t4 / "test_book_blocked.pdf"
        t4.mkdir(parents=True, exist_ok=True)
        doc = fitz.open()
        p1 = doc.new_page()
        p1.insert_text((50, 50), "第1節 緒論")
        p2 = doc.new_page()
        p2.insert_text((50, 50), "第2節 排版原理")
        doc.save(str(pdf_path))
        doc.close()

        sec1 = SectionUnit(
            section_id="sec_001",
            title="第1節 緒論",
            level=2,
            paragraphs=[ParagraphUnit(para_id="p1", raw_text="緒論內容", page_num=1)],
        )
        sec2 = SectionUnit(
            section_id="sec_002",
            title="第2節 排版原理",
            level=2,
            paragraphs=[ParagraphUnit(para_id="p2", raw_text="排版原理與自動化規格", page_num=2)],
        )
        ast_path = t4 / "Book_raw_ast.json"
        SectionAST.dump_book_ast_json([sec1, sec2], ast_path)

        seed_docx = t4 / "Book_seed.docx"
        doc_seed = docx.Document()
        doc_seed.add_heading("第1節 緒論", level=2)
        doc_seed.add_paragraph("緒論內容")
        doc_seed.save(str(seed_docx))

        session_workspace = t4 / "test_session_blocked"
        # Return an invalid custom style to force PodValidator RED block
        mock_vlm_response = json.dumps(
            [{"para_id": "p2", "style": "NonExistentStyleBlocked", "prepend_badge": ""}],
            ensure_ascii=False,
        )
        with patch(
            "src.utils.ollama_client.async_ollama_chat",
            new_callable=AsyncMock,
            return_value=mock_vlm_response,
        ):
            try:
                result = asyncio.run(
                    engine.execute_continuation(
                        pdf_path=pdf_path,
                        raw_ast_path=ast_path,
                        seed_docx_path=seed_docx,
                        target_session_dir=session_workspace,
                        model_name="mock_test_model",
                    )
                )
            except RuntimeError:
                # Zero Silent Fallback may raise RuntimeError on missing custom style
                self.assertFalse((session_workspace / "Book_VLM_Continued.docx").exists())
                return

        self.assertFalse(result.validation_passed)
        self.assertEqual(result.completed_docx_path, "")
        self.assertFalse((session_workspace / "Book_VLM_Continued.docx").exists())
        self.assertTrue((session_workspace / "vlm_audit_report.json").exists())


def test_vlm_repair_gemini_missing_api_key_raises_runtime_error(tmp_path):
    pdf = tmp_path / "test.pdf"
    with fitz.open() as doc:
        doc.new_page().insert_text((50, 50), "test")
        doc.save(str(pdf))

    bp = BookBlueprint(book_name="t")
    with patch.dict(os.environ, {}, clear=True):
        if "GEMINI_API_KEY" in os.environ:
            del os.environ["GEMINI_API_KEY"]
        with pytest.raises(RuntimeError, match="GEMINI_API_KEY is not set"):
            repair_corrupted_section_with_vlm(
                pdf_path=pdf,
                page_num=1,
                corrupted_raw_md="raw",
                blueprint=bp,
                model="gemini-3.8-flash",
            )


def test_vlm_repair_gemini_failure_raises_runtime_error(tmp_path):
    pdf = tmp_path / "test.pdf"
    with fitz.open() as doc:
        doc.new_page().insert_text((50, 50), "test")
        doc.save(str(pdf))

    bp = BookBlueprint(book_name="t")
    mock_client = MagicMock()
    mock_client.models.generate_content.side_effect = Exception("API Quota Exceeded")
    with pytest.raises(RuntimeError, match="Gemini VLM repair execution failed"):
        repair_corrupted_section_with_vlm(
            pdf_path=pdf,
            page_num=1,
            corrupted_raw_md="raw",
            blueprint=bp,
            ai_client=mock_client,
            model="gemini-3.8-flash",
        )


@pytest.mark.asyncio
async def test_vlm_continuation_gemini_missing_key_raises_runtime_error(tmp_path):
    engine = SecureVLMContinuationEngine(workspace_base=tmp_path)
    with patch.dict(os.environ, {}, clear=True):
        if "GEMINI_API_KEY" in os.environ:
            del os.environ["GEMINI_API_KEY"]
        with pytest.raises(RuntimeError, match="GEMINI_API_KEY is not set"):
            await engine._call_vlm_infer(
                prompt="test prompt",
                image_bytes=b"dummy_png",
                model_name="gemini-2.5-flash",
            )


@pytest.mark.asyncio
async def test_vlm_continuation_gemini_failure_raises_runtime_error(tmp_path):
    engine = SecureVLMContinuationEngine(workspace_base=tmp_path)
    with patch.dict(os.environ, {"GEMINI_API_KEY": "fake_key"}):
        with patch("google.genai.Client") as mock_client_cls:
            mock_client = mock_client_cls.return_value
            mock_client.models.generate_content.side_effect = Exception("Inference Timeout")
            with pytest.raises(RuntimeError, match="Gemini VLM inference failed"):
                await engine._call_vlm_infer(
                    prompt="test prompt",
                    image_bytes=b"dummy_png",
                    model_name="gemini-2.5-flash",
                )


if __name__ == "__main__":
    unittest.main()
