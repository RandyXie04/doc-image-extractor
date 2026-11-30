# -*- coding: utf-8 -*-
"""
Regression Suite for Plan 1 A7-2 / A7-3 / Decision Q2:
OCR Low-Confidence (< 0.60) Rare Character -> 【缺字】 Token Mechanism
=======================================================================
Covers:
- Contracts: MISSING_GLYPH_TOKEN == "【缺字】", RARE_CHAR_CONF_THRESHOLD == 0.60.
- Surya decoder forward-hook capture (_SuryaDecoderConfidenceCapture) & effective_char_conf
  (NFKC + s2t/t2s top-5 softmax aggregation).
- apply_rare_char_masking_to_pages:
  * zh_hans < 0.60 rare char (喎, 䪼, 䐜) -> 【缺字】
  * zh_hans < 0.60 common char (GB2312 L1 + clinical supplement) -> kept
  * >= 0.60 rare char -> kept
  * zh_hant < 0.60 "蘋" -> kept (Big5 L1); rare char -> 【缺字】
  * Hybrid vector segments without ocr_line_slices -> untouched
- _clean_hallucinations strips MISSING_GLYPH_TOKEN before repeat/diversity check.
- _CITATION_MARKER_RE ignores leading 【缺字】 while still matching genuine citations.
- generate_rare_char_review_report populates all standard keys without KeyError.
- ExemplarLearner & PodValidator/PODIntegrityValidator isolate 【缺字】 properly.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import docx
import pytest
import torch
import torch.nn as nn

from src.extraction.contracts import MISSING_GLYPH_TOKEN, RARE_CHAR_CONF_THRESHOLD
from src.pod_studio.blueprint_schema import BookBlueprint
from src.pod_studio.cjk_validator import PODIntegrityValidator
from src.pod_studio.exemplar_learner import EXCLUDED_BADGES, ExemplarLearner
from src.pod_studio.pod_validator import PodValidator
from src.pod_studio.section_ast import ParagraphUnit, SectionUnit
from src.scripts.dictionary_post_processor import postprocess_dictionary_markdown
from src.scripts.ocr_rare_char_corrector import generate_rare_char_review_report
from src.scripts.process_ocr import (
    _SuryaDecoderConfidenceCapture,
    _clean_hallucinations,
    apply_rare_char_masking_to_pages,
    compute_effective_char_conf,
)


def test_missing_glyph_contracts_and_effective_conf_equivalence():
    assert MISSING_GLYPH_TOKEN == "【缺字】"
    assert RARE_CHAR_CONF_THRESHOLD == 0.60

    # Split probability between simplified '证' and traditional '證' merges cleanly
    eff_split = compute_effective_char_conf("证", [("证", 0.53), ("證", 0.45), ("症", 0.01)])
    assert eff_split >= 0.97

    # Rare char '喎' with genuinely low probability remains < 0.60
    eff_rare = compute_effective_char_conf("喎", [("喎", 0.42), ("嘴", 0.35), ("哦", 0.10)])
    assert eff_rare < 0.60


def test_surya_decoder_forward_hook_capture_handles_padding_and_utf16():
    """Verify _SuryaDecoderConfidenceCapture captures per-char top-5 probabilities via with_kwargs=True."""
    vocab_size = 70000
    tok = SimpleNamespace(pad_id=0, eos_id=1, offset=3, special_token_start=65539)
    rec_proc = SimpleNamespace(tokenizer=tok)

    class _DummyDecoder(nn.Module):
        def forward(self, input_ids: torch.Tensor, prefill: bool = False) -> dict[str, torch.Tensor]:
            bsz = input_ids.shape[0]
            logits = torch.full((bsz, 1, vocab_size), -20.0)
            return {"logits": logits}

    dec = _DummyDecoder()
    capture = _SuryaDecoderConfidenceCapture(rec_proc)
    handle = dec.register_forward_hook(capture.hook, with_kwargs=True)
    try:
        # Batch of 2 with 1 real item (row 0) and 1 static-cache pad row (row 1 = pad_id 0)
        in_prefill = torch.tensor([[5, 6], [0, 0]])
        logits_step1 = torch.full((2, 1, vocab_size), -20.0)
        # Emit '喎' (U+558E -> tid = 3 + 0x558E = 21905) with low confidence (~0.45)
        tid_rare = 3 + ord("喎")
        tid_other = 3 + ord("嘴")
        logits_step1[0, 0, tid_rare] = 0.2
        logits_step1[0, 0, tid_other] = 0.0
        dec.register_forward_hook(lambda m, a, kw, o: {"logits": logits_step1}, with_kwargs=True)
        # Invoke hook directly via forward outputs with patched forward
    finally:
        handle.remove()

    # Drive capture.hook cleanly across prefill + decode + eos steps
    capture2 = _SuryaDecoderConfidenceCapture(rec_proc)
    step1_logits = torch.full((2, 1, vocab_size), -30.0)
    step1_logits[0, 0, tid_rare] = 1.0
    step1_logits[0, 0, tid_other] = 0.9  # softmax(tid_rare) ~= 0.525 < 0.60
    capture2.hook(dec, (), {"input_ids": torch.tensor([[5, 6], [0, 0]]), "prefill": True}, {"logits": step1_logits})

    step2_logits = torch.full((2, 1, vocab_size), -30.0)
    tid_common = 3 + ord("症")
    step2_logits[0, 0, tid_common] = 5.0  # softmax ~= 1.0
    capture2.hook(dec, (), {"input_ids": torch.tensor([[tid_rare], [0]]), "prefill": False}, {"logits": step2_logits})

    eos_logits = torch.full((2, 1, vocab_size), -30.0)
    eos_logits[0, 0, tok.eos_id] = 5.0
    capture2.hook(dec, (), {"input_ids": torch.tensor([[tid_common], [0]]), "prefill": False}, {"logits": eos_logits})

    seqs = capture2.extract_decoded_sequences()
    assert len(seqs) == 1  # static cache padding row 1 trimmed via real_batch=1
    text, confs = seqs[0]
    assert text == "喎症"
    assert len(confs) == 2
    assert confs[0] < 0.60
    assert confs[1] > 0.90


def test_apply_rare_char_masking_zh_hans_and_zh_hant_and_hybrid_preservation():
    """Verify Q2 rules across zh_hans, zh_hant ('蘋' kept), confidence threshold 0.60, and Hybrid vector safety."""
    # Case 1: zh_hans book
    pages_hans = [
        {
            "page_idx": 0,
            "para_blocks": [
                {
                    "original_label": "text",
                    "bbox": [60, 100, 400, 140],
                    "surya_text": "临床常见体征包括喎斜、䪼肿与瘙痒症。",
                    "ocr_line_slices": [
                        {
                            "text": "临床常见体征包括喎斜、䪼肿与瘙痒症。",
                            "bbox_pdf": [60.0, 100.0, 400.0, 120.0],
                            # '临','床','常','见','体','征','包','括': common (<0.60 on '临' must STILL keep)
                            # '喎': rare @ 0.45 -> 【缺字】
                            # '䪼': rare @ 0.72 -> kept (>= 0.60)
                            # '瘙': medical supplement @ 0.40 -> kept
                            "char_confs": [
                                0.40, 0.95, 0.95, 0.95, 0.95, 0.95, 0.95, 0.95,
                                0.45, 0.95, 0.95, 0.72, 0.95, 0.95, 0.40, 0.95, 0.95, 0.95,
                            ],
                            "line_conf": 0.85,
                        }
                    ],
                },
                {
                    # Hybrid vector block (no ocr_line_slices) must NEVER be masked
                    "original_label": "text",
                    "bbox": [60, 160, 400, 180],
                    "surya_text": "向量原文䐜字保留。",
                },
            ],
        }
    ]
    script_hans, findings_hans = apply_rare_char_masking_to_pages(pages_hans)
    assert script_hans == "zh_hans"
    assert pages_hans[0]["para_blocks"][0]["surya_text"] == "临床常见体征包括【缺字】斜、䪼肿与瘙痒症。"
    assert pages_hans[0]["para_blocks"][1]["surya_text"] == "向量原文䐜字保留。"
    assert len(findings_hans) == 1
    assert findings_hans[0]["char"] == "喎"
    assert findings_hans[0]["masked_as"] == MISSING_GLYPH_TOKEN
    assert findings_hans[0]["char_conf"] == 0.45
    assert findings_hans[0]["bbox"] == [60.0, 100.0, 400.0, 120.0]

    # Case 2: zh_hant book -> "蘋" is Big5 L1 common and MUST be kept even when conf < 0.60; "䐜" < 0.60 masked
    pages_hant = [
        {
            "page_idx": 1,
            "para_blocks": [
                {
                    "original_label": "text",
                    "bbox": [60, 100, 400, 140],
                    "surya_text": "繁體醫學文獻記載蘋果與䐜脹症狀。",
                    "ocr_line_slices": [
                        {
                            "text": "繁體醫學文獻記載蘋果與䐜脹症狀。",
                            "bbox_pdf": [60.0, 100.0, 400.0, 120.0],
                            "char_confs": [
                                0.95, 0.95, 0.95, 0.95, 0.95, 0.95, 0.95, 0.95,
                                0.42,  # '蘋' < 0.60 -> kept in zh_hant!
                                0.95, 0.95,
                                0.42,  # '䐜' < 0.60 -> 【缺字】
                                0.95, 0.95, 0.95, 0.95,
                            ],
                            "line_conf": 0.88,
                        }
                    ],
                }
            ],
        }
    ]
    script_hant, findings_hant = apply_rare_char_masking_to_pages(pages_hant)
    assert script_hant == "zh_hant"
    out_hant = pages_hant[0]["para_blocks"][0]["surya_text"]
    assert "蘋果" in out_hant
    assert "【缺字】脹" in out_hant
    assert [f["char"] for f in findings_hant] == ["䐜"]


def test_clean_hallucinations_and_dictionary_citation_protect_missing_glyph_token():
    """_clean_hallucinations strips 【缺字】 before diversity/repeat checks; _CITATION_MARKER_RE skips leading 【缺字】."""
    damaged_prose = (
        "第一例" + MISSING_GLYPH_TOKEN * 6 + "症患者經治療後臨床症狀明顯緩解。"
    )
    assert _clean_hallucinations(damaged_prose) == damaged_prose

    genuine_hallucination = "的" * 30
    assert _clean_hallucinations(genuine_hallucination) == ""

    md_in = (
        f"{MISSING_GLYPH_TOKEN}病人脈浮數，宜以清熱解毒法治之。\n\n"
        "〔按語〕本方出自《傷寒論》。"
    )
    md_out = postprocess_dictionary_markdown(md_in, style_mapping={"kaiti": "楷體引言"})
    lines = md_out.splitlines()
    assert lines[0] == f"{MISSING_GLYPH_TOKEN}病人脈浮數，宜以清熱解毒法治之。"
    assert '::: {custom-style="楷體引言"}' in md_out
    assert "〔按語〕本方出自《傷寒論》。" in md_out


def test_generate_rare_char_review_report_populates_all_keys(tmp_path: Path):
    """generate_rare_char_review_report never raises KeyError on minimal OCR findings and writes complete JSON/TXT."""
    txt_path = tmp_path / "book_rare_char_review.txt"
    json_path = tmp_path / "book_rare_char_review.json"
    minimal_finding = {
        "page": 3,
        "char": "喎",
        "bbox": [72.0, 144.0, 380.0, 162.0],
        "char_conf": 0.42,
        "line_conf": 0.81,
        "masked_as": MISSING_GLYPH_TOKEN,
        "context": "包括【喎→【缺字】】斜",
    }
    generate_rare_char_review_report(
        pdf_name="book.pdf",
        all_findings=[minimal_finding],
        correction_records=[],
        output_path=str(txt_path),
        json_output_path=str(json_path),
    )

    assert txt_path.exists()
    assert json_path.exists()
    txt = txt_path.read_text(encoding="utf-8")
    assert "待人工覆核可疑字元" in txt
    assert "喎" in txt
    assert MISSING_GLYPH_TOKEN in txt

    payload = json.loads(json_path.read_text(encoding="utf-8"))
    assert payload["summary"]["total_suspicious"] == 1
    finding = payload["findings"][0]
    for required_key in (
        "unicode",
        "char",
        "char_name",
        "category",
        "page_num",
        "bbox",
        "char_conf",
        "line_conf",
        "masked_as",
        "context",
    ):
        assert required_key in finding
    assert finding["unicode"] == f"U+{ord('喎'):04X}"
    assert finding["masked_as"] == MISSING_GLYPH_TOKEN


def test_exemplar_learner_and_pod_validator_isolate_missing_glyph(tmp_path: Path):
    """ExemplarLearner never learns 【缺字】 as a mandatory badge; PodValidator emits non-blocking WARNING."""
    assert "缺字" in EXCLUDED_BADGES

    raw_docx = tmp_path / "raw.docx"
    gold_docx = tmp_path / "gold.docx"
    d_raw = docx.Document()
    d_raw.add_paragraph("【缺字】患者出現皮膚紅斑。")
    d_raw.add_paragraph("【缺字】第二段保持缺字標記。")
    d_raw.save(str(raw_docx))

    d_gold = docx.Document()
    d_gold.add_paragraph("【缺字】患者出現皮膚紅斑。")
    d_gold.add_paragraph("【缺字】第二段保持缺字標記。")
    d_gold.save(str(gold_docx))

    bp = ExemplarLearner.learn_from_docx_pair(raw_docx, gold_docx)
    assert "缺字" not in bp.mandatory_section_badges
    assert all(r.inject_prefix_badge != MISSING_GLYPH_TOKEN for r in bp.style_rules)

    sec = SectionUnit(
        section_id="sec_001",
        title="第一章",
        level=1,
        raw_content="此處有【缺字】待補。",
        paragraphs=[ParagraphUnit(para_id="p0", raw_text="此處有【缺字】待補。", page_num=1)],
    )
    skel = PODIntegrityValidator().extract_skeleton(sec.raw_content)
    assert "\uE000" in skel

    report = PodValidator(BookBlueprint(book_name="GlyphCheck", template_styles_used=["Normal"])).validate_all([sec])
    assert report.is_valid is True
    assert report.yellow_count == 1
    assert any(v.check_type == "missing_glyph" and v.severity == "WARNING" for v in report.violations)
