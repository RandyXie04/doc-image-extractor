# -*- coding: utf-8 -*-
"""
Comprehensive Regression & Contract Tests for:
- Single-system Footnote Mode selector (`none`, `auto`, `circled`, `bracket`, `hex_bracket`, `superscript`)
- Backward compatibility for legacy `no_footnote`
- Separation of `bracket` ([1]) vs `hex_bracket` (〔1〕) and non-footnote superscript preservation
- Pure numeric superscript (`superscript` mode) span geometry pairing
- Table superscript & trailing table-note preservation in-place
- Same-size non-superscript inline circled symbol guard (`T221⑦∶21`)
- Wrapped multi-line footnote first-line X sorting (p.3 geometry)
- Rare-character font-size inflation tolerance below separator rule (p.30 geometry)
- Orphan bottom footnote retention at page bottom without nested/duplicate IDs
- Side wrap-around figure + caption isolation (p.3 / p.4 / p.178 geometry)
- OCR channel parity (`process_ocr.py`)
- Cluster pre-scan (`scan_pdf_footnote_marker_clusters`) & API/UI bidirectional sync contracts
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
from typing import Any, Dict, List, cast
import unittest

from fastapi.testclient import TestClient
import fitz

from config import CFG

from src.extraction.citation_and_footnote_utils import (
    _replace_fn_markers_in_text,
    get_footnote_marker_family,
    has_body_callout_for_footnote,
    normalize_footnote_mode,
)
from src.scripts.book_layout_extractor import _parse_pdf_layout_flow, process_book_vector_pdf
from src.scripts.pdf_font_analyzer import (
    analyze_pdf_for_ui,
    load_footnote_mode,
    save_fonts_json,
    scan_pdf_footnote_marker_clusters,
)
from src.scripts.process_ocr import parse_footnote_entries, process_page_footnotes
from src.web.app import app
from src.web.dependencies import get_task_queue
from src.web.schemas import FontMappingSaveRequest, FontScanResponse


def _make_span(
    text: str,
    bbox: List[float],
    size: float = 10.3,
    font: str = "FZSSK--GBK1-0",
    flags: int = 0,
    origin: List[float] | None = None,
) -> Dict[str, Any]:
    return {
        "text": text,
        "bbox": list(bbox),
        "size": size,
        "font": font,
        "flags": flags,
        "origin": list(origin) if origin is not None else [bbox[0], bbox[3]],
    }


def _make_block(spans: List[Dict[str, Any]], bbox: List[float] | None = None) -> Dict[str, Any]:
    if bbox is None:
        x0 = min(s["bbox"][0] for s in spans)
        y0 = min(s["bbox"][1] for s in spans)
        x1 = max(s["bbox"][2] for s in spans)
        y1 = max(s["bbox"][3] for s in spans)
        bbox = [x0, y0, x1, y1]
    return {
        "type": 0,
        "bbox": list(bbox),
        "lines": [{"bbox": list(bbox), "wmode": 0, "dir": [1.0, 0.0], "spans": spans}],
    }


def _make_multiline_block(lines_spans: List[tuple[List[Dict[str, Any]], List[float]]]) -> Dict[str, Any]:
    lines = [
        {"bbox": list(lb), "wmode": 0, "dir": [1.0, 0.0], "spans": sp}
        for sp, lb in lines_spans
    ]
    bbox = [
        min(lb[0] for _, lb in lines_spans),
        min(lb[1] for _, lb in lines_spans),
        max(lb[2] for _, lb in lines_spans),
        max(lb[3] for _, lb in lines_spans),
    ]
    return {"type": 0, "bbox": bbox, "lines": lines}


class _MockDoc:
    def __init__(self, pages: List[Any]) -> None:
        self._pages = pages

    def __len__(self) -> int:
        return len(self._pages)

    def __getitem__(self, idx: int) -> Any:
        return self._pages[idx]


class _MockPage:
    def __init__(
        self,
        blocks: List[Dict[str, Any]],
        *,
        width: float = 550.0,
        height: float = 750.0,
        drawings: List[Dict[str, Any]] | None = None,
    ) -> None:
        self._blocks = blocks
        self.rect = fitz.Rect(0.0, 0.0, width, height)
        self.mediabox = fitz.Rect(0.0, 0.0, width, height)
        self.cropbox = fitz.Rect(0.0, 0.0, width, height)
        self._drawings = drawings or []

    def get_text(self, kind: str = "dict") -> Dict[str, Any]:
        return {"blocks": self._blocks}

    def get_drawings(self) -> List[Dict[str, Any]]:
        return self._drawings


class TestFootnoteFamilyLockingAndNormalization(unittest.TestCase):
    def test_normalize_footnote_mode_and_family_split(self) -> None:
        self.assertEqual(normalize_footnote_mode("none", no_footnote=False), "none")
        self.assertEqual(normalize_footnote_mode("circled", no_footnote=True), "circled")
        self.assertEqual(normalize_footnote_mode(None, no_footnote=True), "none")
        self.assertEqual(normalize_footnote_mode(None, no_footnote=False), "auto")
        self.assertEqual(normalize_footnote_mode("invalid", no_footnote=False), "auto")

        self.assertEqual(get_footnote_marker_family("[1]"), "bracket")
        self.assertEqual(get_footnote_marker_family("［12］"), "bracket")
        self.assertEqual(get_footnote_marker_family("〔1〕"), "hex_bracket")
        self.assertEqual(get_footnote_marker_family("【2】"), "hex_bracket")
        self.assertEqual(get_footnote_marker_family("①"), "circled")
        self.assertEqual(get_footnote_marker_family("¹"), "superscript")
        self.assertEqual(get_footnote_marker_family("12"), "superscript")

    def test_locked_family_blocks_cross_family_variant_and_alpha_hijack(self) -> None:
        fns = [
            {"id": 1, "marker": "①", "content": "note 1", "matched": False},
            {"id": 3, "marker": "③", "content": "note 3", "matched": False},
        ]
        body = "考古报告〔1〕指出，此类铜剑称为 C 型。另有①及③的讨论。"
        out = _replace_fn_markers_in_text(body, fns, page_num=51, locked_family="circled")
        self.assertIn("〔1〕", out)
        self.assertIn("C 型", out)
        self.assertIn("另有[^p51_1]及[^p51_3]", out)
        self.assertFalse(has_body_callout_for_footnote(["这里只有〔1〕和 C 型"], "①", 1, locked_family="circled"))

        # Running again on second line MUST NOT double-match already matched id=1
        out2 = _replace_fn_markers_in_text("后段还有①或[1]", fns, page_num=51, locked_family="circled")
        self.assertEqual(out2, "后段还有①或[1]")


class TestFTX1BoundaryGeometriesVectorPDF(unittest.TestCase):
    def test_p3_wrapped_footnote_x_sort_and_hex_citation_preservation(self) -> None:
        """Wrapped footnote line extending left (x0=92.3) must NOT precede standalone ① (x0=107.9)."""
        body = (
            "中国境内已知最早的石器，年代约为距今200万年上下。",
            "另外发现打制石球，直径7.6厘米",
        )
        blocks = [
            _make_block([_make_span(body[0] + "①" + "后续一段常规字数的正文内容，用于稳定确立正文基準字级为十点三磅。", [92.1, 100.0, 468.9, 120.0])]),
            _make_block([
                _make_span(body[1], [92.1, 130.0, 250.0, 150.0]),
                _make_span("〔2〕", [250.0, 126.0, 268.0, 140.0], size=5.9, font="E-BZ", flags=1),
                _make_span("。另外又有三件相似石球②和木矛尖③，补充常规叙述。", [268.0, 130.0, 468.9, 150.0]),
            ]),
            # Bottom footnotes separated by horizontal rule at y=578
            _make_block([_make_span("①", [107.9, 597.7, 115.7, 616.0], size=7.8, font="E-BZ", flags=1)]),
            _make_multiline_block([
                ([_make_span("见〔1〕。近期出土新石核，还需要更多材料未加以确认", [124.0, 597.7, 468.9, 616.0], size=7.8)], [124.0, 597.7, 468.9, 616.0]),
                ([_make_span("（见〔88〕〔89〕）。", [92.3, 609.6, 200.0, 628.0], size=7.8)], [92.3, 609.6, 200.0, 628.0]),
            ]),
            _make_block([_make_span("②", [107.9, 625.0, 115.7, 643.0], size=7.8, font="E-BZ", flags=1)]),
            _make_block([_make_span("见〔3〕第57页。", [124.0, 625.0, 260.0, 643.0], size=7.8)]),
            _make_block([_make_span("③", [107.9, 645.0, 115.7, 663.0], size=7.8, font="E-BZ", flags=1)]),
            _make_block([_make_span("见〔4〕上册第88页。", [124.0, 645.0, 260.0, 663.0], size=7.8)]),
        ]
        page = _MockPage(blocks, drawings=[{"rect": fitz.Rect(92.0, 578.0, 186.0, 578.5)}])
        pages, _, audit, _ = _parse_pdf_layout_flow(
            cast(Any, _MockDoc([page])),
            footnote_mode="circled",
            preserve_inline_formatting=True,
        )
        md = pages[0]
        self.assertEqual(audit["footnotes_matched"], 3)
        self.assertEqual(audit.get("footnotes_orphan_kept", 0), 0)
        self.assertIn("<sup>〔2〕</sup>", md)
        self.assertIn("[^p1_1]: 见〔1〕", md)
        self.assertIn("〔88〕〔89〕", md)
        self.assertNotIn("[^p1_88]", md)

    def test_p30_rare_char_font_size_jump_below_rule_and_orphan_bottom_footnote(self) -> None:
        """Rare char jumping to 10.3pt below rule still belongs to footnote; unmatched bottom footnote stays in body bottom."""
        blocks = [
            _make_block([_make_span("现知最早村落围墙，发现于湖南梦溪八十偩遗址①。这是足够长度的十点三磅常规正文。", [92.1, 100.0, 468.9, 120.0])]),
            _make_block([
                _make_span("①八十", [107.9, 600.0, 130.0, 616.0], size=7.8),
                _make_span("偩遗址发掘者认为属晚期阶段，另有罕见字排版升至大字级文本段落。", [130.0, 600.0, 460.0, 616.0], size=10.3),
            ]),
            _make_block([_make_span("⑨ 本条在当页正文无对应上标，应原位保留为页末普通段落。", [107.9, 625.0, 450.0, 641.0], size=7.8)]),
        ]
        page = _MockPage(blocks, drawings=[{"rect": fitz.Rect(92.0, 591.0, 186.0, 591.5)}])
        pages, _, audit, _ = _parse_pdf_layout_flow(
            cast(Any, _MockDoc([page])),
            footnote_mode="circled",
            preserve_inline_formatting=True,
        )
        md = pages[0]
        self.assertEqual(audit["footnotes_matched"], 1)
        self.assertEqual(audit["footnotes_orphan_kept"], 1)
        self.assertIn("[^p1_1]: 八十偩遗址", md)
        self.assertIn("⑨ 本条在当页正文无对应上标", md)
        self.assertNotIn("[^p1_9]", md)

    def test_p30_single_footnote_rare_char_font_size_jump_without_second_footnote(self) -> None:
        """Real FTX1 p.30 has ONLY ONE footnote below the rule whose avg size jumps to 10.1pt due to rare char."""
        blocks = [
            _make_block([_make_span(
                "现知中国最早的村落围墙，发现于湖南澧县梦溪八十偩新石器时代遗址，修筑的时间约为距今7500-7100年①。"
                "这是一段足够长的十点三磅常规正文用于稳定确立基准字级。",
                [92.1, 490.0, 468.9, 530.0],
            )]),
            _make_block([
                _make_span("①", [92.1, 597.7, 100.0, 613.0], size=7.76),
                _make_span("八十", [100.0, 597.7, 118.0, 613.0], size=7.76),
                _make_span("偩", [118.0, 597.7, 128.0, 613.0], size=7.76),
                _make_span("遗址的年代约为距今7500-7100年，", [128.0, 597.7, 300.0, 613.0], size=10.29),
                _make_span("发掘者认为属遗址晚期阶段，", [300.0, 597.7, 468.9, 613.0], size=10.29),
                _make_span("张学海认为对围墙进行了增筑。", [92.1, 615.0, 320.0, 631.0], size=10.29),
            ]),
        ]
        page = _MockPage(blocks, drawings=[{"rect": fitz.Rect(92.0, 591.6, 186.3, 591.6)}])
        pages, _, audit, _ = _parse_pdf_layout_flow(
            cast(Any, _MockDoc([page])),
            footnote_mode="circled",
            preserve_inline_formatting=True,
        )
        md = pages[0]
        self.assertEqual(audit["footnotes_matched"], 1)
        self.assertIn("7500-7100年[^p1_1]", md)
        self.assertIn("[^p1_1]: 八十偩遗址的年代约为距今7500-7100年", md)

    def test_shared_block_unmatched_entry_without_rule_kept_as_orphan(self) -> None:
        """When fn_rule_y is None and one bottom block holds matched ① and unmatched ②, ② must stay at page bottom."""
        blocks = [
            _make_block([_make_span("正文仅引用了第一条注释①，这是一段足够长的十点三磅常规正文。", [92.1, 100.0, 468.9, 120.0])]),
            _make_block([_make_span("① 第一条有正文对应。② 第二条正文无对应上标。", [92.1, 600.0, 420.0, 616.0], size=7.8)]),
        ]
        page = _MockPage(blocks, drawings=[])
        pages, _, audit, _ = _parse_pdf_layout_flow(
            cast(Any, _MockDoc([page])),
            footnote_mode="circled",
        )
        md = pages[0]
        self.assertEqual(audit["footnotes_matched"], 1)
        self.assertEqual(audit["footnotes_orphan_kept"], 1)
        self.assertIn("[^p1_1]: 第一条有正文对应。", md)
        self.assertIn("② 第二条正文无对应上标。", md)
        self.assertNotIn("[^p1_2]", md)

    def test_p82_same_size_inline_circled_code_not_hijacked(self) -> None:
        """Full body-size non-superscript circled symbol like T221⑦∶21 must NOT pair or convert."""
        blocks = [
            _make_block([_make_span("经检测小刀 (T221⑦∶21) 曾经轻微冷锻，另有真正脚注上标①与⑦的说明文字足够长。", [92.1, 100.0, 468.9, 120.0])]),
            _make_block([_make_span("① 真正第一条脚注内容。", [92.1, 600.0, 300.0, 616.0], size=7.8)]),
            _make_block([_make_span("⑦ 若仅出现于 T221⑦∶21 而不作为上标，第七条不得误配对。", [92.1, 620.0, 400.0, 636.0], size=7.8)]),
        ]
        # Replace second part of body so body has ONLY T221⑦∶21 and ① (no superscript ⑦)
        # Ensure body character count clearly outweighs bottom footnote characters so raw_body_size == 10.3pt
        blocks[0] = _make_block([_make_span(
            "关于青铜兵器铸造与冷锻加工工艺的检测报告显示，经检测小刀 (T221⑦∶21) 曾经轻微冷锻①，"
            "这是一段完整标准的十点三磅正文论述文字，用以确保全文字符直方图主字级精准收敛。",
            [92.1, 100.0, 468.9, 120.0],
        )])
        page = _MockPage(blocks, drawings=[{"rect": fitz.Rect(92.0, 580.0, 186.0, 580.5)}])
        pages, _, audit, _ = _parse_pdf_layout_flow(
            cast(Any, _MockDoc([page])),
            footnote_mode="circled",
        )
        md = pages[0]
        self.assertIn("(T221⑦∶21) 曾经轻微冷锻[^p1_1]", md)
        self.assertNotIn("[^p1_7]", md)
        self.assertIn("⑦ 若仅出现于 T221⑦∶21", md)

    def test_p160_table_superscript_and_trailing_table_note_stay_in_place(self) -> None:
        """Superscripts inside table cells and trailing table notes below table border must remain untouched."""
        with tempfile.TemporaryDirectory() as tmp:
            pdf_path = os.path.join(tmp, "table_note.pdf")
            doc: Any = fitz.open()
            p = doc.new_page(width=550, height=750)
            # Draw simple bordered table at y: 80..180
            p.draw_rect(fitz.Rect(90, 80, 460, 180), width=1)
            p.draw_line(fitz.Point(90, 130), fitz.Point(460, 130), width=1)
            p.draw_line(fitz.Point(240, 80), fitz.Point(240, 180), width=1)
            p.insert_text((100, 110), "Name", fontname="china-ss", fontsize=9.0)
            p.insert_text((250, 110), "Text", fontname="china-ss", fontsize=9.0)
            p.insert_text((100, 160), "ItemA①", fontname="china-ss", fontsize=9.0)
            p.insert_text((250, 160), "RowData", fontname="china-ss", fontsize=9.0)
            # Trailing table note directly beneath table bottom y=180
            p.insert_text((92, 194), "① TableNote: keep in place below table.", fontname="china-ss", fontsize=8.0)
            # Body text with real footnote ① (split into 2 lines inside page width=550 so text is never clipped)
            p.insert_text((92, 260), "这是足够长度的十点五磅标准正文段落，包含大量标准十点五磅汉字论述内容。", fontname="china-ss", fontsize=10.5)
            p.insert_text((92, 280), "关于古代金属工艺的讨论，详见正文脚注引用①需要转换。", fontname="china-ss", fontsize=10.5)
            # Bottom footnote separator & definition
            p.draw_line(fitz.Point(92, 580), fitz.Point(190, 580), width=0.5)
            p.insert_text((92, 600), "① 见《左传·昭公二十七年》。", fontname="china-ss", fontsize=8.0)
            doc.save(pdf_path)
            doc.close()

            out_md, audit = process_book_vector_pdf(
                pdf_path, tmp, footnote_mode="circled", preserve_inline_formatting=True, fonts_json_path=os.path.join(tmp, "no_fonts.json")
            )
            md = Path(out_md).read_text(encoding="utf-8")
            self.assertIn("ItemA①", md)
            self.assertIn("① TableNote: keep in place below table.", md)
            self.assertIn("[^p1_1]: 见《左传·昭公二十七年》。", md)
            self.assertEqual(audit["footnotes_matched"], 1)

    def test_p178_wraparound_figure_caption_isolated_from_prose(self) -> None:
        """Side wrap-around figure and its narrow caption must NOT weave into left prose mid-sentence."""
        blocks = [
            _make_block([_make_span("这是顶部的完整正文起始段落，包含足够十点三磅标准文字以确定全页字体基准。", [92.1, 60.0, 468.9, 80.0])]),
            # Left wrap-around prose alongside figure [324..464, y=100..235] with natural line spacing
            _make_block([_make_span("进入战国，列国铜剑的长度继续增加，形制亦渐趋统一。", [113.1, 100.0, 318.7, 115.0])]),
            _make_block([_make_span("长七十厘米左右的铜剑已不罕见，战国末", [92.1, 116.0, 318.7, 131.0])]),
            _make_block([_make_span("年更出现了长达九十厘米的青铜长剑", [92.1, 132.0, 318.7, 147.0])]),
            # Full width continuation right below wrap zone
            _make_block([_make_span("其实物已在兵马俑坑成批发现①。", [92.1, 240.0, 468.9, 255.0])]),
            # Side figure (type=1)
            {"type": 1, "bbox": [324.1, 100.0, 463.8, 175.0]},
            # Figure captions right below side figure
            _make_block([_make_span("图3-20 春秋晚期至战国时期的铜", [324.1, 182.0, 463.7, 198.0], size=8.8)]),
            _make_block([_make_span("剑1、2，A型；3、4，B型；5、6，", [324.1, 199.0, 463.8, 215.0], size=8.8)]),
            _make_block([_make_span("C 型。", [324.1, 216.0, 355.0, 232.0], size=8.8)]),
            # Page bottom footnote
            _make_block([_make_span("① 见秦始皇陵考古报告。", [92.1, 600.0, 300.0, 616.0], size=8.0)]),
        ]
        page = _MockPage(blocks, drawings=[{"rect": fitz.Rect(92.0, 580.0, 186.0, 580.5)}])
        pages, _, audit, _ = _parse_pdf_layout_flow(
            cast(Any, _MockDoc([page])),
            footnote_mode="circled",
        )
        md = pages[0]
        # Wrapped prose and full-width continuation must stay strictly BEFORE the isolated figure and its caption
        self.assertIn("长七十厘米左右的铜剑已不罕见，战国末年更出现了长达九十厘米的青铜长剑", md.replace(" ", ""))
        self.assertIn("成批发现[^p1_1]。", md)
        self.assertIn("图3-20", md)
        self.assertIn("C型。", md.replace(" ", ""))
        self.assertLess(md.index("长七十厘米"), md.index("图3-20"))
        self.assertLess(md.index("成批发现[^p1_1]。"), md.index("图3-20"))
        self.assertLess(md.index("图3-20"), md.replace(" ", "").index("C型。"))

    def test_pure_numeric_superscript_mode(self) -> None:
        """Pure numeric `superscript` mode matches raised numeric superscripts without harming year/cm numbers."""
        blocks = [
            _make_block([
                _make_span("遗址出土青铜器距今约2000年，长100cm，学术界讨论颇多", [92.1, 100.0, 350.0, 120.0], size=10.3, origin=[92.1, 116.0]),
                _make_span("1", [350.5, 96.0, 356.0, 107.0], size=6.0, flags=1, origin=[350.5, 106.0]),
                _make_span("。另外还有第二条结论", [357.0, 100.0, 468.0, 120.0], size=10.3, origin=[357.0, 116.0]),
                _make_span("2", [468.5, 96.0, 474.0, 107.0], size=6.0, flags=1, origin=[468.5, 106.0]),
                _make_span("。", [474.5, 100.0, 480.0, 120.0], size=10.3, origin=[474.5, 116.0]),
            ]),
            _make_block([_make_span("1 第一条纯数字上标注释内容。", [92.1, 600.0, 320.0, 616.0], size=8.0)]),
            _make_block([_make_span("2 第二条纯数字上标注释内容。", [92.1, 622.0, 320.0, 638.0], size=8.0)]),
        ]
        page = _MockPage(blocks, drawings=[{"rect": fitz.Rect(92.0, 580.0, 186.0, 580.5)}])
        pages, _, audit, _ = _parse_pdf_layout_flow(
            cast(Any, _MockDoc([page])),
            footnote_mode="superscript",
        )
        md = pages[0]
        self.assertEqual(audit["footnotes_matched"], 2)
        self.assertIn("2000年", md)
        self.assertIn("[^p1_1]", md)
        self.assertIn("[^p1_2]", md)


class TestOcrParityClusterScannerAndWebContracts(unittest.TestCase):
    def test_ocr_channel_single_family_lock_and_orphan_retention(self) -> None:
        page_info = {
            "page_idx": 0,
            "page_size": [1000.0, 1400.0],
            "para_blocks": [
                {"original_label": "text", "bbox": [100.0, 200.0, 900.0, 280.0], "surya_text": "正文引文〔1〕及正文注解①。"},
                {"original_label": "table", "bbox": [100.0, 300.0, 900.0, 450.0], "surya_text": "表内铜剑② | 备注"},
                {"original_label": "footnote", "bbox": [100.0, 1180.0, 900.0, 1260.0], "surya_text": "① 第一条精准脚注文献。\n② 此条仅在表格内出现，不得配对。"},
            ],
        }
        audit: list[dict[str, Any]] = []
        body_list, footnotes, _ = process_page_footnotes(
            page_info=page_info,
            page_num=1,
            previous_open_footnote=None,
            audit_records=audit,
            footnote_mode="circled",
        )
        self.assertEqual(len(footnotes), 1)
        self.assertEqual(footnotes[0]["id"], 1)
        joined_body = "\n".join(b["md"] for b in body_list)
        self.assertIn("〔1〕", joined_body)
        self.assertIn("[^p1_1]", joined_body)
        self.assertIn("表内铜剑②", joined_body)
        self.assertIn("② 此条仅在表格内出现", joined_body)

        # Standalone parse_footnote_entries respects locked_family
        entries = parse_footnote_entries("① 说明(1)条目\n② 说明", locked_family="circled")
        self.assertEqual([e["raw_marker"] for e in entries], ["①", "②"])

    def test_cluster_scanner_and_fonts_json_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pdf_path = os.path.join(tmp, "clusters.pdf")
            fonts_json = os.path.join(tmp, "session_fonts.json")
            doc: Any = fitz.open()
            p = doc.new_page(width=500, height=700)
            p.insert_text((70, 80), "这是标准中文正文论述文字内容，字号设定为十点五磅以确立基準。" * 2, fontname="china-ts", fontsize=10.5)
            p.insert_text((70, 120), "句中引用文献〔1〕与真实脚注①。", fontname="china-ts", fontsize=10.5)
            p.draw_line(fitz.Point(70, 560), fitz.Point(200, 560), width=0.5)
            p.insert_text((70, 585), "① 真正匹配的圆圈脚注定义。", fontname="china-ts", fontsize=8.0)
            doc.save(pdf_path)
            doc.close()

            clusters, rec_mode = scan_pdf_footnote_marker_clusters(pdf_path)
            self.assertEqual(rec_mode, "circled")
            circled_cl = [c for c in clusters if c["family"] == "circled"]
            self.assertTrue(circled_cl and circled_cl[0]["paired_count"] == 1 and circled_cl[0]["recommended"])
            hex_cl = [c for c in clusters if c["family"] == "hex_bracket"]
            self.assertTrue(hex_cl and hex_cl[0]["paired_count"] == 0 and not hex_cl[0]["recommended"])

            save_fonts_json(fonts_json, {"china-ts": {"role": "正文", "docx_style": "Normal", "mapped_by": "user"}}, footnote_mode="circled")
            self.assertEqual(load_footnote_mode(fonts_json), "circled")
            ui_data = analyze_pdf_for_ui(pdf_path, template_path=None, fonts_json_path=fonts_json)
            resp_model = FontScanResponse(**ui_data)
            self.assertEqual(resp_model.recommended_footnote_mode, "circled")
            self.assertEqual(resp_model.saved_footnote_mode, "circled")

    def test_wraparound_user_designated_caption_role_and_merged_caption(self) -> None:
        """User-designated 图說 font role (even >4 lines at body size) must isolate cleanly and merge caption lines."""
        blocks = [
            _make_block([_make_span("这是顶部的完整正文起始段落，包含足够十点三磅标准文字以确立基准。", [92.1, 60.0, 468.9, 80.0])]),
            _make_block([_make_span("左侧正文第一行正常叙述文物器型特征，", [92.1, 100.0, 310.0, 115.0])]),
            _make_block([_make_span("第二行继续描述其纹饰演变过程，", [92.1, 117.0, 310.0, 132.0])]),
            _make_block([_make_span("并已在最新发掘简报中确认。", [92.1, 134.0, 310.0, 149.0])]),
            {"type": 1, "bbox": [324.0, 100.0, 464.0, 175.0]},
            _make_block([_make_span("图2-1 第一行说明", [324.0, 182.0, 464.0, 196.0], size=10.3, font="CaptionFont")]),
            _make_block([_make_span("第二行详细补充", [324.0, 198.0, 464.0, 212.0], size=10.3, font="CaptionFont")]),
            _make_block([_make_span("第三行出土年份", [324.0, 214.0, 464.0, 228.0], size=10.3, font="CaptionFont")]),
            _make_block([_make_span("第四行尺寸数据", [324.0, 230.0, 464.0, 244.0], size=10.3, font="CaptionFont")]),
            _make_block([_make_span("第五行馆藏单位。", [324.0, 246.0, 464.0, 260.0], size=10.3, font="CaptionFont")]),
        ]
        page = _MockPage(blocks)
        font_map = {"CaptionFont": {"role": "圖說", "docx_style": "ImageCaption", "mapped_by": "user"}}
        pages, _, _, _ = _parse_pdf_layout_flow(
            cast(Any, _MockDoc([page])),
            font_role_map=font_map,
            footnote_mode="none",
        )
        md = pages[0]
        self.assertIn("左侧正文第一行正常叙述文物器型特征，第二行继续描述其纹饰演变过程，并已在最新发掘简报中确认。", md.replace(" ", ""))
        self.assertLess(md.index("并已在最新发掘简报中确认"), md.index("图2-1"))
        self.assertIn("第五行馆藏单位。", md)

    def test_web_api_and_ui_selector_contracts(self) -> None:
        from src.scripts.generate_ts_contracts import find_unresolved_ts_references, sync_typescript_contracts

        html_path = Path(__file__).resolve().parents[1] / "src" / "web" / "static" / "ocr_pipeline.html"
        html_src = html_path.read_text(encoding="utf-8")
        self.assertNotIn("noFootnoteToggle", html_src)
        self.assertIn('id="footnoteModeSelect"', html_src)
        self.assertIn('<option value="none" selected>無腳注純內文</option>', html_src)
        for opt in ("auto", "circled", "bracket", "hex_bracket", "superscript"):
            self.assertIn(f'<option value="{opt}"', html_src)
        self.assertIn('id="modalFootnoteModeSelect"', html_src)
        self.assertIn('id="footnoteClusterTableBody"', html_src)
        self.assertIn('syncFootnoteModeControls', html_src)

        contracts_path = sync_typescript_contracts(check_only=True)
        contracts_src = contracts_path.read_text(encoding="utf-8")
        self.assertIn("export interface FootnoteClusterItem", contracts_src)
        self.assertEqual(find_unresolved_ts_references(contracts_src), [])

        req_model = FontMappingSaveRequest(file_id="test_id.pdf", mapping={}, remove_keys=[], footnote_mode="hex_bracket")
        self.assertEqual(req_model.footnote_mode, "hex_bracket")

        auth_headers = {"X-API-Key": CFG.auth_password} if CFG.auth_enabled else {}
        queue = get_task_queue()
        with TestClient(app, headers=auth_headers) as client:
            save_resp = client.post(
                "/api/save_font_mapping",
                json={"file_id": None, "mapping": {}, "remove_keys": [], "footnote_mode": "circled"},
            )
            self.assertEqual(save_resp.status_code, 200)
            self.assertEqual(save_resp.json()["status"], "success")
            self.assertIsNotNone(queue)


if __name__ == "__main__":
    unittest.main()
