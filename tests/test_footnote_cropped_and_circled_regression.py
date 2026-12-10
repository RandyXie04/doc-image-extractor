# -*- coding: utf-8 -*-
"""
Regression suite for ADR-017 / BUG-021:
1. Four-way crop awareness (cropbox vs mediabox) preventing side-margin filter
   from dropping standalone circled footnote markers (①..④) and short wrapped tails.
2. Pure supplementary prose footnotes (without publisher/year/page metadata) via
   bidirectional callout pairing in both Vector PDF and OCR pipelines.
3. Tall footnotes starting above 0.65 * page_h (with separator rule and top crop)
   plus intra-footnote (1)..(11) sub-items and foreign author initials (B. 格林).
4. Unmarked lower-page body lines (10.29pt vs rounded 10.5pt) with years/book titles
   ('1500 年左', '1988 年', '最著名的...《总会仙倡》') and back-matter unmarked bibliography
   remaining intact as body prose (0 false-positive footnotes).
5. Cross-page unmarked continuation below separator rule merging into prior page's
   matched footnote (including pure supplementary prose).
6. Pandoc fenced-div safe anchor insertion (never producing ':::[^pX_Y]').
7. Scanned OCR pipeline synchronization (process_ocr.py).
"""

from __future__ import annotations

from typing import Any, Dict, List, cast
import unittest

import fitz

from src.extraction.citation_and_footnote_utils import (
    append_footnote_tag_inside_markdown_block,
    is_strong_citation_text,
)
from src.scripts.book_layout_extractor import _parse_pdf_layout_flow
from src.scripts.process_ocr import parse_footnote_entries, process_page_footnotes


def _make_span(text: str, bbox: List[float], size: float = 10.29, font: str = "FZSSK--GBK1-0") -> Dict[str, Any]:
    return {
        "text": text,
        "bbox": list(bbox),
        "size": size,
        "font": font,
        "flags": 0,
        "origin": [bbox[0], bbox[3]],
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
        width: float = 394.0,
        height: float = 532.0,
        mediabox: fitz.Rect | None = None,
        cropbox: fitz.Rect | None = None,
        drawings: List[Dict[str, Any]] | None = None,
    ) -> None:
        self._blocks = blocks
        self.rect = fitz.Rect(0.0, 0.0, width, height)
        self.mediabox = mediabox or fitz.Rect(0.0, 0.0, 518.35, 572.40)
        self.cropbox = cropbox or self.mediabox
        self._drawings = drawings or []

    def get_text(self, kind: str = "dict") -> Dict[str, Any]:
        if kind == "dict":
            return {"blocks": self._blocks}
        return {"blocks": self._blocks}

    def get_drawings(self) -> List[Dict[str, Any]]:
        return self._drawings


class TestFootnoteCroppedAndCircledRegression(unittest.TestCase):
    """Comprehensive regression tests for cropped PDFs, circled footnotes, and bidirectional pairing."""

    def test_four_way_cropped_standalone_circled_markers_and_wrapped_tail(self) -> None:
        """
        Four-way cropped page (left/right/top/bottom cropped) with standalone ①..④ blocks
        inside left margin (< 0.12 * page_w) and a narrow wrapped tail ('88 页。', < 25pt):
        all 4 circled footnotes must convert independently and keep full tail text.
        """
        # Cropped width=394.0 -> 0.12*394=47.28; standalone markers at x=[33.7, 41.5] (w=7.76)
        # Wrapped tail '88 页。' at x=[12.9, 37.1] (w=24.2 < 25pt)
        blocks = [
            _make_block([_make_span("顶行正文第一句不因上裁切被当成页眉而丢失。①这里是一段足够长度的正常出版物正文内文样本，用于确立全书正文基准字级为十点二九磅。", [12.9, 12.0, 381.1, 24.0])]),
            _make_block([_make_span("第二句包含第二个注标。②以及第三个注标。③接着继续补充一段常规论述文字，使正文总字数远大于页底脚注区。", [12.9, 45.0, 381.1, 57.0])]),
            _make_block([_make_span("末行正文包含第四个注标。④也不因下裁切丢失。最后再补足一段平稳结束的段落文字以确保正文统计准确无误。", [12.9, 492.0, 381.1, 504.0])]),
            # Footnote separator rule at y=390
            # Standalone ①..④ + text + wrapped short tail + B. 格林 (tests _consume_footnote_prefix!)
            _make_block([_make_span("①", [33.7, 402.0, 41.46, 420.0], size=7.76)]),
            _make_block([_make_span("参见陈冲(主编): 《中外舞蹈知识百科辞典》, 第86—", [52.2, 400.5, 381.1, 421.0], size=8.73)]),
            _make_block([_make_span("88 页。", [12.9, 415.0, 37.1, 435.0], size=8.73)]),
            _make_block([_make_span("②", [33.7, 430.0, 41.46, 448.0], size=7.76)]),
            _make_block([_make_span("B. 格林: 《宇宙的琴弦》, 李泳译, 湖南科学技术出版社2007 年版。", [52.2, 428.5, 381.1, 449.0], size=8.73)]),
            _make_block([_make_span("③", [33.7, 455.0, 41.46, 473.0], size=7.76)]),
            _make_block([_make_span("纯补充说明文字，没有任何书名或出版年份資訊。", [52.2, 453.5, 381.1, 474.0], size=8.73)]),
            _make_block([_make_span("④", [33.7, 475.0, 41.46, 490.0], size=7.76)]),
            _make_block([_make_span("第四条独立注释内容。", [52.2, 473.5, 220.0, 490.0], size=8.73)]),
        ]
        page = _MockPage(
            blocks,
            width=394.0,
            height=532.0,
            mediabox=fitz.Rect(0.0, 0.0, 518.35, 572.40),
            cropbox=fitz.Rect(62.2, 20.0, 456.2, 552.0),
            drawings=[{"rect": fitz.Rect(12.8, 390.0, 105.0, 390.5)}],
        )
        pages, _, audit, _ = _parse_pdf_layout_flow(
            cast(Any, _MockDoc([page])), enable_footnotes=True, strip_headers_heuristic=True
        )
        md = "\n\n".join(pages)

        self.assertEqual(audit["footnotes_matched"], 4)
        self.assertEqual(audit["footnotes_fallback"], 0)
        self.assertIn("顶行正文第一句不因上裁切被当成页眉而丢失。[^p1_1]", md)
        self.assertIn("末行正文包含第四个注标。[^p1_4]也不因下裁切丢失。", md)
        for k in (1, 2, 3, 4):
            self.assertIn(f"[^p1_{k}]:", md)
        for ch in ("①", "②", "③", "④"):
            self.assertNotIn(ch, md)
        self.assertIn("第86—88页。", md.replace(" ", ""))
        self.assertIn("[^p1_2]: B. 格林: 《宇宙的琴弦》", md)
        self.assertIn("[^p1_3]: 纯补充说明文字，没有任何书名或出版年份資訊。", md)

    def test_pure_supplementary_prose_footnotes_without_separator_rule(self) -> None:
        """
        Pure supplementary prose footnotes (zero bibliography/year/publisher signals)
        must convert 100% via bidirectional callout pairing even without a separator rule
        (tested with ①/② on page 1 and [1]/[2] on page 2).
        """
        p1_blocks = [
            _make_block([_make_span("正文阐述此处观点。①另见后文对比分析。②这段话是标准十点三磅正文，需要包含足够的汉字数量以便全书基准字级统计能够准确识别出正文主体字体与字号。", [50.0, 60.0, 450.0, 74.0])]),
            _make_block([_make_span("①此处为作者补充说明第一行，", [50.0, 440.0, 430.0, 452.0], size=8.5)]),
            _make_block([_make_span("接续第二行说明文字，完全不含书名或出版年份。", [50.0, 455.0, 420.0, 467.0], size=8.5)]),
            _make_block([_make_span("②另一段纯补充性解释。", [50.0, 472.0, 300.0, 484.0], size=8.5)]),
        ]
        p2_blocks = [
            _make_block([_make_span("第二页使用方括号注标进行补充说明。[1]以及第二条纯文字注。[2]补充足够长度的常规正文文字以确保主文字级统计稳健可靠。", [50.0, 60.0, 450.0, 74.0])]),
            _make_block([_make_span("[1] 第一条方括号纯补充说明。", [50.0, 455.0, 300.0, 467.0], size=8.5)]),
            _make_block([_make_span("[2] 第二条方括号纯补充说明。", [50.0, 472.0, 300.0, 484.0], size=8.5)]),
        ]
        p1 = _MockPage(p1_blocks, width=500.0, height=600.0, cropbox=fitz.Rect(0.0, 0.0, 500.0, 600.0), mediabox=fitz.Rect(0.0, 0.0, 500.0, 600.0))
        p2 = _MockPage(p2_blocks, width=500.0, height=600.0, cropbox=fitz.Rect(0.0, 0.0, 500.0, 600.0), mediabox=fitz.Rect(0.0, 0.0, 500.0, 600.0))
        pages, _, audit, _ = _parse_pdf_layout_flow(cast(Any, _MockDoc([p1, p2])), enable_footnotes=True)
        md = "\n\n".join(pages)

        self.assertEqual(audit["footnotes_matched"], 4)
        self.assertEqual(audit["footnotes_fallback"], 0)
        self.assertIn("正文阐述此处观点。[^p1_1]另见后文对比分析。[^p1_2]", md)
        self.assertIn("[^p1_1]: 此处为作者补充说明第一行， 接续第二行说明文字，完全不含书名或出版年份。", md)
        self.assertIn("[^p1_2]: 另一段纯补充性解释。", md)
        self.assertIn("[^p2_1]: 第一条方括号纯补充说明。", md)
        self.assertIn("[^p2_2]: 第二条方括号纯补充说明。", md)

    def test_tall_footnote_above_65_percent_and_intraline_subitems_not_split(self) -> None:
        """
        Tall footnote starting above 0.65 * page_h (amplified by top crop) with separator rule
        and intra-footnote '(1)..(11)' sub-items + 'B. 格林' must stay as a single footnote.
        """
        blocks = [
            _make_block([_make_span("唯识学以六经十一论为理论基础。①这里是正文长度样本以建立基准字级，并补充足够的论述文字以确保主文字级在全页统计中占据绝对优势地位，避免统计被小字脚注覆盖，再多加一句完整论述以拉开字数差距。", [12.9, 40.0, 381.1, 52.0])]),
            _make_block([_make_span("①六经包括: (1) 《华严经》: 有二译。(2) 《解深密经》: 有二译。", [33.7, 295.0, 381.1, 310.0], size=8.73)]),
            _make_block([_make_span("十一论包括: (1) 《瑜伽师地论》: 百卷。(2) 《显扬圣教论》: 参见 B. 格林观点。", [12.9, 312.0, 381.1, 326.0], size=8.73)]),
        ]
        page = _MockPage(
            blocks,
            width=394.0,
            height=532.0,  # 295 / 532 = 0.554 (< 0.65!)
            mediabox=fitz.Rect(0.0, 0.0, 518.35, 572.40),
            cropbox=fitz.Rect(62.2, 28.6, 456.2, 560.6),
            drawings=[{"rect": fitz.Rect(12.8, 285.0, 105.0, 285.5)}],
        )
        pages, _, audit, _ = _parse_pdf_layout_flow(cast(Any, _MockDoc([page])), enable_footnotes=True)
        md = "\n\n".join(pages)

        self.assertEqual(audit["footnotes_matched"], 1)
        self.assertNotIn("[^p1_2]", md)
        self.assertNotIn("[^p1_11]", md)
        self.assertIn("[^p1_1]: 六经包括: (1) 《华严经》: 有二译。(2) 《解深密经》: 有二译。 十一论包括: (1) 《瑜伽师地论》: 百卷。(2) 《显扬圣教论》: 参见 B. 格林观点。", md)

    def test_unmarked_body_prose_and_back_matter_bibliography_never_converted(self) -> None:
        """
        10.29pt body text (which rounds to body_size=10.5pt) in bottom 35% containing years/book titles
        ('1500 年左', '1988 年', '最著名的...《总会仙倡》'), numbered body list, and 9.0pt unmarked
        bibliography at page bottom without separator rule must produce ZERO footnotes.
        """
        blocks = [
            _make_block([_make_span("在经历了漫长的原始社会之后, 大禹的儿子启建立了我国第一个奴隶制国", [12.9, 380.0, 381.1, 392.0], size=10.29)]),
            _make_block([_make_span("家———夏。从夏朝开始, 一直到公元前476 年, 我国奴隶社会延续了1500 年左", [12.9, 396.0, 381.1, 408.0], size=10.29)]),
            _make_block([_make_span("右的时间。1988 年考古学家发现岩画。汉代最著名的假面舞是《总会仙倡》。", [12.9, 412.0, 381.1, 424.0], size=10.29)]),
            _make_block([_make_span("1. 以生产劳动为内容的新秧歌。", [12.9, 430.0, 260.0, 442.0], size=10.29)]),
            _make_block([_make_span("荀子: 《荀子》, 方勇、李波译注, 中华书局2011 年版。", [12.9, 460.0, 381.1, 472.0], size=9.0)]),
        ]
        page = _MockPage(blocks, width=394.0, height=572.0, cropbox=fitz.Rect(0.0, 0.0, 394.0, 572.0), mediabox=fitz.Rect(0.0, 0.0, 394.0, 572.0))
        pages, _, audit, _ = _parse_pdf_layout_flow(cast(Any, _MockDoc([page])), enable_footnotes=True)
        md = "\n\n".join(pages)

        self.assertEqual(audit["footnotes_matched"], 0)
        self.assertEqual(audit["footnotes_fallback"], 0)
        self.assertNotIn("[^p1_", md)
        self.assertIn("奴隶制国家———夏", md.replace(" ", "").replace("奴隶制国家", "奴隶制国家"))
        self.assertIn("荀子: 《荀子》", md)
        self.assertFalse(is_strong_citation_text("家———夏。从夏朝开始, 一直到公元前476 年, 我国奴隶社会延续了1500 年左"))
        self.assertFalse(is_strong_citation_text("最著名的假面舞是《总会仙倡》"))

    def test_cross_page_unmarked_continuation_merged_into_previous_footnote(self) -> None:
        """
        Unmarked small-font continuation below separator rule on Page 2 must append to
        Page 1's matched footnote (even for pure supplementary prose), with no bogus [^p2_1].
        """
        p1 = _MockPage(
            [
                _make_block([_make_span("第一页正文引用了重要补充。①这里补足一段標準长度正文确立字级。", [50.0, 60.0, 450.0, 74.0], size=10.5)]),
                _make_block([_make_span("①这是跨页纯补充说明的前半部分，", [50.0, 480.0, 430.0, 492.0], size=8.5)]),
            ],
            width=500.0,
            height=600.0,
            mediabox=fitz.Rect(0.0, 0.0, 500.0, 600.0),
            cropbox=fitz.Rect(0.0, 0.0, 500.0, 600.0),
            drawings=[{"rect": fitz.Rect(50.0, 470.0, 160.0, 470.5)}],
        )
        p2 = _MockPage(
            [
                _make_block([_make_span("第二页继续正文讨论，不包含新的脚注重号。", [50.0, 60.0, 450.0, 74.0], size=10.5)]),
                _make_block([_make_span("这是跨页续接的后半部分说明文字，不带任何注标。", [50.0, 490.0, 430.0, 502.0], size=8.5)]),
            ],
            width=500.0,
            height=600.0,
            mediabox=fitz.Rect(0.0, 0.0, 500.0, 600.0),
            cropbox=fitz.Rect(0.0, 0.0, 500.0, 600.0),
            drawings=[{"rect": fitz.Rect(50.0, 480.0, 160.0, 480.5)}],
        )
        pages, _, audit, records = _parse_pdf_layout_flow(cast(Any, _MockDoc([p1, p2])), enable_footnotes=True)
        md = "\n\n".join(pages)

        self.assertEqual(audit["footnotes_matched"], 1)
        self.assertNotIn("[^p2_1]", md)
        self.assertIn("[^p1_1]: 这是跨页纯补充说明的前半部分， 这是跨页续接的后半部分说明文字，不带任何注标。", md)
        fn_recs = [r for r in records if r.get("type") == "footnote"]
        self.assertEqual(len(fn_recs), 1)
        self.assertIn("后半部分说明文字", fn_recs[0]["content"])

    def test_append_footnote_tag_inside_markdown_fenced_div(self) -> None:
        """Fallback anchor insertion must place [^pX_Y] before closing ::: fence, never outside."""
        div = '::: {custom-style="Normal"}\n一段正文內容。\n:::'
        out = append_footnote_tag_inside_markdown_block(div, "[^p10_1]")
        self.assertEqual(out, '::: {custom-style="Normal"}\n一段正文內容。[^p10_1]\n:::')
        self.assertNotIn(":::[^p10_1]", out)

    def test_ocr_pipeline_rejects_unmarked_year_prose_and_preserves_b_green_and_supplementary(self) -> None:
        """
        OCR pipeline must NOT extract '1500 年左' at page bottom, must NOT split 'B. 格林',
        and MUST convert pure supplementary prose footnotes with matching body markers.
        """
        parsed = parse_footnote_entries("① 参见 B. 格林: 《宇宙的琴弦》。\n② 纯补充说明文字。")
        self.assertEqual(len(parsed), 2)
        self.assertEqual(parsed[0]["id"], 1)
        self.assertEqual(parsed[1]["id"], 2)

        page_info = {
            "page_idx": 0,
            "page_size": [1000.0, 1400.0],
            "para_blocks": [
                {
                    "original_label": "text",
                    "bbox": [100.0, 200.0, 900.0, 320.0],
                    "surya_text": "正文论述物理概念①与补充观点②。",
                    "type": None,
                },
                {
                    "original_label": "text",
                    "bbox": [100.0, 1080.0, 900.0, 1150.0],
                    "surya_text": "我国奴隶社会延续了1500 年左右的时间，1988 年又有新发现。",
                    "type": None,
                },
                {
                    "original_label": "footnote",
                    "bbox": [100.0, 1180.0, 900.0, 1280.0],
                    "surya_text": "① 参见 B. 格林观点。\n② 纯补充说明文字，无版本页码。",
                    "type": None,
                },
            ],
        }
        body_list, final_footnotes, _ = process_page_footnotes(
            page_info=page_info, page_num=1, previous_open_footnote=None, audit_records=[], enable_footnotes=True
        )
        self.assertEqual(len(final_footnotes), 2)
        self.assertEqual(final_footnotes[0]["id"], 1)
        self.assertIn("B. 格林", final_footnotes[0]["content"])
        self.assertEqual(final_footnotes[1]["id"], 2)
        self.assertIn("纯补充说明文字", final_footnotes[1]["content"])

        body_md = "\n".join(item["md"] for item in body_list)
        self.assertIn("物理概念[^p1_1]与补充观点[^p1_2]。", body_md)
        self.assertIn("延续了1500 年左右的时间", body_md)


if __name__ == "__main__":
    unittest.main()
