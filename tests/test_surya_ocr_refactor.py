# -*- coding: utf-8 -*-
"""
Regression Suite for SuryaOCR 8GB Convergence & Complexity-Layout Pipeline
=========================================================================
Covers Phases 0-3 and F-12:
1. 8GB VRAM batch clamping (rec<=8, det<=4, layout==4) + PYTORCH_CUDA_ALLOC_CONF + hardware_probe.
2. _SuryaDecoderConfidenceCapture topk(5) + logsumexp numerical equivalence & _flush_active EOS truncation.
3. _HALLUCINATION_REPEAT_RE & _finalize_page_blocks table/TOC preservation vs genuine repetition clearing.
4. HTML <table> preservation in _format_ocr_table_markdown, build_ocr_layout_contracts, and detached trailing notes.
5. sort_blocks_2d_reading_order double-column gutter with full-width spanning dividers vs 2-col cards.
6. _merge_wrapping_paragraphs & _is_heading_like: cross-column guard, multi-line indent guard, numeral prose.
7. _resolve_safe_output_stem path traversal guard.
8. Lazy MarkerDetector loading in _classify_ocr_footnote_entry & _replace_ocr_footnote_in_item.
9. detect_three_line_table_regions / extract_reconstructed_tables_from_page bordered_bboxes skip.
10. _has_all_local_surya_checkpoints offline verification including legacy Segformer rejection.
"""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import fitz
import pytest
import torch

from src.extraction.table_reconstructor import (
    detect_three_line_table_regions,
    extract_reconstructed_tables_from_page,
)
from src.scripts import hardware_probe, process_ocr


def test_8gb_vram_batch_clamping_and_hardware_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify <=8.5GB VRAM clamps rec<=8, det<=4, layout==4 and sets PYTORCH_CUDA_ALLOC_CONF."""
    fake_props = SimpleNamespace(total_memory=8 * (1024**3), name="NVIDIA GeForce RTX 3060")
    monkeypatch.delenv("PYTORCH_CUDA_ALLOC_CONF", raising=False)

    with (
        patch("torch.cuda.is_available", return_value=True),
        patch("torch.cuda.get_device_properties", return_value=fake_props),
        patch("torch.cuda.get_device_name", return_value="NVIDIA GeForce RTX 3060"),
    ):
        assert hardware_probe.get_ocr_accelerator_config() == ("cuda", 8, 4)
        torch_acc = hardware_probe.get_torch_accelerator()
        assert torch_acc["batch_size_rec"] == 8
        assert torch_acc["batch_size_det"] == 4

        orig_configured = process_ocr._ACCELERATOR_CONFIGURED
        orig_vals = (
            process_ocr._device,
            process_ocr._rec_batch,
            process_ocr._det_batch,
            process_ocr._layout_batch,
        )
        try:
            process_ocr._ACCELERATOR_CONFIGURED = False
            with patch("src.scripts.hardware_probe.get_ocr_accelerator_config", return_value=("cuda", 16, 16)):
                dev, rec_b, det_b = process_ocr._ensure_accelerator_configured()
            assert dev == "cuda"
            assert rec_b == 8
            assert det_b == 4
            assert process_ocr._layout_batch == 4
            assert os.environ["PYTORCH_CUDA_ALLOC_CONF"] == "max_split_size_mb:128"
            assert os.environ["LAYOUT_BATCH_SIZE"] == "4"
        finally:
            process_ocr._ACCELERATOR_CONFIGURED = orig_configured
            (
                process_ocr._device,
                process_ocr._rec_batch,
                process_ocr._det_batch,
                process_ocr._layout_batch,
            ) = orig_vals


def test_confidence_capture_topk_logsumexp_equivalence_and_flush() -> None:
    """Verify topk(5)+logsumexp matches full softmax within 1e-5 and _flush_active truncates EOS across batches."""
    vocab_size = 66000
    tok = SimpleNamespace(pad_id=0, eos_id=1, offset=3, special_token_start=65539)
    rec_proc = SimpleNamespace(tokenizer=tok)
    capture = process_ocr._SuryaDecoderConfidenceCapture(rec_proc)

    torch.manual_seed(42)
    # Batch 1: 2 items, prefill + 1 decode + EOS
    step1_logits = torch.randn(2, 1, vocab_size) * 0.5
    tid_a = 3 + ord("中")
    tid_b = 3 + ord("醫")
    step1_logits[0, 0, tid_a] = 5.0
    step1_logits[1, 0, tid_b] = 4.5
    expected_probs_0 = torch.softmax(step1_logits[0, 0].float(), dim=-1)
    expected_p_a = float(expected_probs_0[tid_a].item())

    capture.hook(None, (), {"input_ids": torch.tensor([[5, 6], [5, 6]]), "prefill": True}, {"logits": step1_logits})

    step2_logits = torch.full((2, 1, vocab_size), -25.0)
    step2_logits[0, 0, tok.eos_id] = 6.0  # item 0 stops at step 2
    tid_c = 3 + ord("藥")
    step2_logits[1, 0, tid_c] = 6.0       # item 1 continues
    capture.hook(None, (), {"input_ids": torch.tensor([[tid_a], [tid_b]]), "prefill": False}, {"logits": step2_logits})

    step3_logits = torch.full((2, 1, vocab_size), -25.0)
    step3_logits[0, 0, tid_c] = 6.0       # trailing token after EOS on item 0 must be ignored
    step3_logits[1, 0, tok.eos_id] = 6.0  # item 1 stops at step 3
    capture.hook(None, (), {"input_ids": torch.tensor([[1], [tid_c]]), "prefill": False}, {"logits": step3_logits})

    # Batch 2 triggers _flush_active() on Batch 1
    b2_logits = torch.full((1, 1, vocab_size), -25.0)
    b2_logits[0, 0, tid_a] = 7.0
    capture.hook(None, (), {"input_ids": torch.tensor([[5, 6]]), "prefill": True}, {"logits": b2_logits})

    seqs = capture.extract_decoded_sequences()
    assert len(seqs) == 3
    assert seqs[0][0] == "中"
    assert abs(seqs[0][1][0] - expected_p_a) < 1e-5
    assert seqs[1][0] == "醫藥"
    assert seqs[2][0] == "中"


def test_hallucination_regex_and_finalize_preserve_tables_and_toc() -> None:
    """Verify TOC dot-leaders, 6+ col GFM tables, and HTML tables are preserved while real loops clear."""
    toc_line = "第一章 臨床基礎................................. 12"
    gfm_6col = "| A | B | C | D | E | F |\n|---|---|---|---|---|---|\n| 1 | 2 | 3 | 4 | 5 | 6 |"
    html_tbl = "<table><thead><tr><th>甲</th></tr></thead><tbody><tr><td>--------</td></tr></tbody></table>"
    real_hallucination = "的" * 30
    ngram_hallucination = "我們" * 12

    rec = {
        "page_idx": 0,
        "img_150_w": 500.0,
        "img_150_h": 700.0,
        "blocks": [
            {"original_label": "text", "bbox": [40, 40, 460, 65], "surya_text": toc_line},
            {"original_label": "table", "bbox": [40, 80, 460, 180], "surya_text": gfm_6col},
            {"original_label": "table", "bbox": [40, 200, 460, 280], "surya_text": html_tbl},
            {"original_label": "text", "bbox": [40, 300, 460, 330], "surya_text": real_hallucination, "ocr_line_slices": [{"text": real_hallucination}]},
            {"original_label": "text", "bbox": [40, 350, 460, 380], "surya_text": ngram_hallucination},
        ],
    }
    finalized = process_ocr._finalize_page_blocks(rec)
    texts = [b["surya_text"] for b in finalized["para_blocks"]]
    assert toc_line in texts
    assert gfm_6col in texts
    assert html_tbl in texts
    assert real_hallucination not in texts
    assert ngram_hallucination not in texts


def test_html_table_preservation_and_trailing_notes_zero_drop() -> None:
    """Verify HTML <table> survives _format_ocr_table_markdown + contracts and trailing notes emit as text."""
    html_with_spaces = "<table>\n<thead><tr><th rowspan=\"2\">項目</th><th>組別  A\tB</th></tr></thead>\n<tbody><tr><td>1</td><td>2  3</td></tr></tbody>\n</table>"
    assert process_ocr._format_ocr_table_markdown(html_with_spaces) == html_with_spaces

    reconciled = process_ocr._reconcile_layout_and_det_lines(
        layout_bboxes=[{"bbox": [40.0, 100.0, 460.0, 280.0], "label": "Table"}],
        det_bboxes=[],
        page_w=500.0,
        page_h=700.0,
        table_zones_150=[
            {
                "bbox": [40.0, 100.0, 460.0, 260.0],
                "markdown": html_with_spaces,
                "notes": ["注：本表數據來自臨床對照組統計。"],
            }
        ],
    )
    assert len(reconciled) == 2
    assert reconciled[0]["original_label"] == "table"
    assert reconciled[0]["surya_text"] == html_with_spaces
    assert reconciled[1]["original_label"] == "text"
    assert reconciled[1]["surya_text"] == "注：本表數據來自臨床對照組統計。"

    contracts = process_ocr.build_ocr_layout_contracts([
        {
            "page_num": 1,
            "body": [
                {"orig_idx": 0, "md": html_with_spaces, "block": reconciled[0]},
                {"orig_idx": 1, "md": reconciled[1]["surya_text"], "block": reconciled[1]},
            ],
            "footnotes": [],
        }
    ])
    assert contracts[0].type == "table"
    assert contracts[1].type == "paragraph"


def test_double_column_gutter_reading_order_with_spanning_divider() -> None:
    """Verify double-column pages sort Left->Right within sections split by spanning full-width blocks."""
    blocks = [
        {"bbox": [265, 160, 460, 260], "original_label": "text", "surya_text": "R1"},
        {"bbox": [40, 160, 235, 260], "original_label": "text", "surya_text": "L1"},
        {"bbox": [265, 280, 460, 380], "original_label": "text", "surya_text": "R2"},
        {"bbox": [40, 280, 235, 380], "original_label": "text", "surya_text": "L2"},
        {"bbox": [40, 400, 460, 440], "original_label": "section-header", "surya_text": "跨欄大標題"},
        {"bbox": [265, 460, 460, 560], "original_label": "text", "surya_text": "R3"},
        {"bbox": [40, 460, 235, 560], "original_label": "text", "surya_text": "L3"},
        {"bbox": [265, 580, 460, 660], "original_label": "text", "surya_text": "R4"},
        {"bbox": [40, 580, 235, 660], "original_label": "text", "surya_text": "L4"},
    ]
    ordered = process_ocr.sort_blocks_2d_reading_order(blocks, page_w=500.0, page_h=700.0)
    assert [b["surya_text"] for b in ordered] == [
        "L1", "L2", "R1", "R2", "跨欄大標題", "L3", "L4", "R3", "R4"
    ]


def test_merge_wrapping_paragraphs_guards_column_indent_and_numerals() -> None:
    """Verify cross-column guard, multi-line first-line indent guard, and numeral prose merging."""
    # 1. Cross-column blocks must NOT merge even if y_gap is within threshold
    cross_col = [
        {"bbox": [40.0, 100.0, 230.0, 120.0], "original_label": "text", "surya_text": "左欄未結束的長句子延續"},
        {"bbox": [270.0, 125.0, 460.0, 150.0], "original_label": "text", "surya_text": "右欄內容不可跨欄合併。"},
    ]
    assert len(process_ocr._merge_wrapping_paragraphs(cross_col, page_w=500.0)) == 2

    # 2. Multi-line paragraph with indented first line must NOT merge into preceding unfinished line
    indented = [
        {
            "bbox": [40.0, 100.0, 460.0, 145.0],
            "line_bboxes_150": [[80.0, 100.0, 460.0, 120.0], [40.0, 125.0, 320.0, 145.0]],
            "original_label": "text",
            "surya_text": "前段文字於圖旁折行暫時未見句號",
        },
        {
            "bbox": [40.0, 155.0, 460.0, 200.0],
            "line_bboxes_150": [[80.0, 155.0, 460.0, 175.0], [40.0, 180.0, 460.0, 200.0]],
            "original_label": "text",
            "surya_text": "新起一段首行縮排兩格的獨立正文內容。",
        },
    ]
    assert len(process_ocr._merge_wrapping_paragraphs(indented, page_w=500.0)) == 2

    # 3. Numeral-prefixed prose ("一年前..." / "30例患者...") merges mid-sentence while real headings stay blocked
    numeral_prose = [
        {
            "bbox": [40.0, 100.0, 460.0, 120.0],
            "line_bboxes_150": [[40.0, 100.0, 460.0, 120.0]],
            "original_label": "text",
            "surya_text": "一年前患者曾於外院接受多次常規治療後",
        },
        {
            "bbox": [40.0, 125.0, 460.0, 145.0],
            "line_bboxes_150": [[40.0, 125.0, 460.0, 145.0]],
            "original_label": "text",
            "surya_text": "30例患者症狀均獲得顯著改善。",
        },
    ]
    merged_num = process_ocr._merge_wrapping_paragraphs(numeral_prose, page_w=500.0)
    assert len(merged_num) == 1
    assert merged_num[0]["surya_text"] == "一年前患者曾於外院接受多次常規治療後 30例患者症狀均獲得顯著改善。"
    assert process_ocr._is_heading_like("（一）组方思路", {}, 500.0) is True
    assert process_ocr._is_heading_like("双参灵百汤", {}, 500.0) is True


def test_resolve_safe_output_stem_blocks_traversal(tmp_path: Path) -> None:
    """Verify _resolve_safe_output_stem rejects path traversal and accepts valid stems."""
    out_dir = str(tmp_path)
    for bad in ("../../evil", r"..\evil", "sub/name", r"sub\name", ".", "..", ""):
        with pytest.raises(ValueError):
            process_ocr._resolve_safe_output_stem(bad, str(tmp_path / "book.pdf"), out_dir)

    stem, out_path = process_ocr._resolve_safe_output_stem("valid_book_01", str(tmp_path / "book.pdf"), out_dir)
    assert stem == "valid_book_01"
    assert Path(out_path).resolve() == (tmp_path / "valid_book_01.md").resolve()


def test_lazy_marker_detector_in_footnote_helpers() -> None:
    """Verify footnote classification and replacement succeed even if _DETECTORS_LOADED starts False."""
    orig_loaded = process_ocr._DETECTORS_LOADED
    try:
        process_ocr._DETECTORS_LOADED = False
        audit: list[dict[str, Any]] = []
        entry = {"id": 1, "raw_marker": "①", "content": "張仲景. 傷寒論[M]. 北京: 人民衛生出版社, 2005."}
        ok = process_ocr._classify_ocr_footnote_entry(entry, ["此方見於原文記載①。"], 1, audit)
        assert ok is True
        p_item = {"md": "此方見於原文記載①。"}
        replaced = process_ocr._replace_ocr_footnote_in_item(p_item, "①", 1, "[^p1_1]", "")
        assert replaced is True
        assert p_item["md"] == "此方見於原文記載[^p1_1]。"
    finally:
        process_ocr._DETECTORS_LOADED = orig_loaded


def test_bordered_bboxes_param_skips_redundant_find_tables() -> None:
    """Verify passing bordered_bboxes bypasses page.find_tables() inside table_reconstructor."""
    doc: Any = fitz.open()
    page = doc.new_page(width=500, height=700)
    page.draw_line(fitz.Point(60, 120), fitz.Point(440, 120))
    page.draw_line(fitz.Point(60, 145), fitz.Point(440, 145))
    page.draw_line(fitz.Point(60, 200), fitz.Point(440, 200))

    with patch.object(page, "find_tables", side_effect=AssertionError("find_tables must not run")) as mock_ft:
        regs = detect_three_line_table_regions(page, bordered_bboxes=[])
        tbls = extract_reconstructed_tables_from_page(page, bordered_bboxes=[])
        assert isinstance(regs, list)
        assert isinstance(tbls, list)
        mock_ft.assert_not_called()
    doc.close()


def test_has_all_local_surya_checkpoints_with_legacy_segformer_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify _has_all_local_surya_checkpoints rejects incomplete/legacy checkpoint envs."""
    for name in ("surya_rec2", "surya_det3", "surya_layout0"):
        d = tmp_path / name
        d.mkdir(parents=True, exist_ok=True)
        (d / "model.safetensors").write_bytes(b"weights")

    for var in (
        "RECOGNITION_MODEL_CHECKPOINT",
        "DETECTOR_MODEL_CHECKPOINT",
        "LAYOUT_MODEL_CHECKPOINT",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("SURYA_PT_PATH", str(tmp_path))

    # Case 1: Legacy Segformer layout -> LAYOUT_MODEL_CHECKPOINT stays unset -> False
    (tmp_path / "surya_layout0" / "config.json").write_text('{"architectures": ["SegformerForRegressionMask"]}', encoding="utf-8")
    process_ocr._configure_local_surya_checkpoints()
    assert process_ocr._has_all_local_surya_checkpoints() is False

    # Case 2: Valid SuryaLayoutModel -> all 3 env vars populated -> True
    (tmp_path / "surya_layout0" / "config.json").write_text('{"architectures": ["SuryaLayoutModel"]}', encoding="utf-8")
    process_ocr._configure_local_surya_checkpoints()
    assert process_ocr._has_all_local_surya_checkpoints() is True
