# -*- coding: utf-8 -*-
"""
Regression Suite for Plan 1 (A1-A10, G0, Q1, Q5):
Auto-Editorial Layout Fidelity & Font/Style Pipeline
=====================================================
Covers:
- A1: Pure ATX headings without trailing {custom-style=...}; pure <w:drawing> -> 圖片,
      non-whitelist styles -> Normal, phantom <w:style> purged from styles.xml.
- A2: 1-indexed outlineLvl, simplified '节' TOC parsing, dynamic has_part_level
      (篇1/章2/节3/一、4 vs 章1/节2/一、3), --style-mapping-file H1..H4 swap,
      session-isolated fonts_json never mutating config/fonts.json.
- A3: Y-overlapping side-by-side figure assembly on one space-separated line
      (width=min(48, int(92/k))%, k=1 -> 80%), 1 FigureLayoutContract per subfigure,
      X-projected multi-col captions, DocxSerializer multi-image line rendering.
- A4: preserve_inline_formatting default False (Golden compat) vs True (footnote-first
      sup/sub/mixed-Latin italic, ignore filter, 標粗 whitelist), font analyzer
      docx_character_styles & inline_formats (incl. flags=0 same-font subscript),
      real styleId written to <w:rStyle>, table header bolding before tblHeader strip.
- A5: Single-column 3-line table allowed ONLY with top-rule 续表, knowledge boxes
      rejected, bottom-up single-col trailing note splitting.
- A6: Strong vs weak numbered start prefixes (intra-page + cross-page) and
      _PARA_SPLIT_LINE_RE clinical/grade splitting preserving wrapped lines.
- A8: \x08{2,} -> '...' before control char stripping, Hanzi<->alnum space cleanup
      preserving English & numbered headings, strip_front_matter opt-in (Q1).
- A10/Q5: Default repeat_table_header=False removes <w:tblHeader/> while preserving
      <w:cantSplit/>, header bolding, and multi-row continuation stripping.
"""

from __future__ import annotations

import json
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any

import docx
from docx.enum.style import WD_STYLE_TYPE
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
import fitz
from lxml import etree  # type: ignore[attr-defined]
from PIL import Image
import pypandoc
import pytest

from src.extraction.contracts import validate_layout_records
from src.extraction.table_reconstructor import (
    detect_three_line_table_regions,
    extract_reconstructed_tables_from_page,
    split_trailing_table_notes,
)
from src.founder_tools.core.toc_parser import parse_toc_entries_from_text
from src.pod_studio.docx_writer import DocxSerializer
from src.pod_studio.section_ast import ParagraphUnit, SectionUnit
from src.scripts.book_layout_extractor import (
    _clean_control_chars,
    _detect_regex_heading_level,
    _normalize_hanzi_spaces,
    _parse_pdf_layout_flow,
    extract_book_vector_ast,
    process_book_vector_pdf,
)
from src.scripts.md_to_docx import (
    apply_table_styles_to_docx,
    apply_template_style_whitelist_and_mappings_to_docx,
    extract_html_tables_for_pandoc,
    inject_html_tables_and_scripts_into_docx,
    isolate_markdown_image_lines,
    protect_inline_scripts_for_pandoc,
)
from src.scripts.pdf_font_analyzer import analyze_pdf_for_ui
from src.utils.path_helper import get_template_path


def _create_template_with_plan1_styles(path: Path) -> Path:
    """Create a realistic template.docx with non-trivial styleIds matching Plan 1 specs."""
    doc = docx.Document()
    # Start from real template if available so built-ins match Word structure,
    # otherwise construct explicit styles.
    tpl = get_template_path()
    if tpl.exists():
        doc = docx.Document(str(tpl))
    else:
        for name in ("圖片", "標粗", "章標題", "節標題", "小標題", "四級標題"):
            doc.styles.add_style(name, WD_STYLE_TYPE.PARAGRAPH)
        for cname in ("上標 字元", "下標 字元", "英文斜體"):
            doc.styles.add_style(cname, WD_STYLE_TYPE.CHARACTER)
    doc.save(str(path))
    return path


# ---------------------------------------------------------------------------
# A1: Clean ATX headings + pure <w:drawing> 圖片 + whitelist & phantom purge
# ---------------------------------------------------------------------------


def test_a1_clean_atx_headings_and_docx_whitelist_enforcement(tmp_path: Path):
    """PDF extraction emits clean ATX headings; md_to_docx maps pure drawings to 圖片 and purges phantom styles."""
    pdf_path = tmp_path / "a1_book.pdf"
    img_path = tmp_path / "fig1.png"
    Image.new("RGB", (80, 60), (20, 120, 200)).save(str(img_path))

    pdoc: Any = fitz.open()
    page = pdoc.new_page(width=500, height=700)
    page.insert_text((70, 70), "第一章 緒論", fontsize=16, fontname="china-ss")
    page.insert_text((70, 100), "第一节 臨床概況", fontsize=13.5, fontname="china-ss")
    page.insert_image(fitz.Rect(70, 120, 230, 220), filename=str(img_path))
    page.insert_text((70, 240), "圖1-1 病變示意圖", fontsize=9.5, fontname="china-ss")
    pdoc.save(str(pdf_path))
    pdoc.close()

    md_path, _ = process_book_vector_pdf(str(pdf_path), str(tmp_path / "out_md"))
    md_text = Path(md_path).read_text(encoding="utf-8")
    assert "# 第一章 緒論" in md_text
    assert "## 第一节 臨床概況" in md_text
    assert "{custom-style=" not in md_text

    # Build a synthetic template with custom styleIds ('a' for Normal, 'affff4' for 圖片)
    tpl_path = tmp_path / "tpl_a1.docx"
    _create_template_with_plan1_styles(tpl_path)

    # Convert MD (containing Pandoc BodyText/FirstParagraph + pure drawing) via md_to_docx CLI
    sample_md = tmp_path / "sample_a1.md"
    sample_md.write_text(
        f"# 第一章 緒論\n\n## 第一节 臨床概況\n\n![]({img_path.as_posix()}){{width=80%}}\n\n一般正文段落。\n",
        encoding="utf-8",
    )
    out_docx = tmp_path / "out_a1.docx"
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "src.scripts.md_to_docx",
            "--files",
            str(sample_md),
            "--output",
            str(out_docx),
            "--template",
            str(tpl_path),
            "--skip-text-postprocess",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout

    reloaded = docx.Document(str(out_docx))
    pure_draw_paras = [
        p for p in reloaded.paragraphs
        if not p.text.strip() and p._p.findall(f".//{qn('w:drawing')}")
    ]
    assert len(pure_draw_paras) == 1
    assert pure_draw_paras[0].style is not None
    assert pure_draw_paras[0].style.name in ("圖片", "Normal")
    if any(s.name == "圖片" for s in reloaded.styles):
        assert pure_draw_paras[0].style.name == "圖片"

    # Body paragraph must not remain BodyText / FirstParagraph and phantom styles must be purged
    body_p = [p for p in reloaded.paragraphs if "一般正文段落" in p.text][0]
    assert body_p.style is not None
    assert body_p.style.name == "Normal"
    with zipfile.ZipFile(out_docx, "r") as zf:
        styles_root = etree.fromstring(zf.read("word/styles.xml"))
    out_style_names = {
        el.find(qn("w:name")).get(qn("w:val"))
        for el in styles_root.findall(qn("w:style"))
        if el.find(qn("w:name")) is not None
    }
    assert "BodyText" not in out_style_names
    assert "FirstParagraph" not in out_style_names


# ---------------------------------------------------------------------------
# A2: Simplified '节', dynamic has_part_level, H1-H4 swap & font isolation
# ---------------------------------------------------------------------------


def test_a2_dynamic_heading_hierarchy_and_session_fonts_isolation(tmp_path: Path):
    """TOC simplified '节', dynamic has_part_level (with/without 篇), H1-H4 swap, and read-only config/fonts.json."""
    toc_entries = parse_toc_entries_from_text(
        ["第一篇 总论 1", "第一章 导言 3", "第一节 临床基础 5", "一、病因分析 7"],
        has_part_level=True,
    )
    by_title = {e["title"]: e["level"] for e in toc_entries}
    assert by_title["第一篇总论"] == 1
    assert by_title["第一章导言"] == 2
    assert by_title["第一节临床基础"] == 3
    assert by_title["一、病因分析"] == 4

    assert _detect_regex_heading_level("第一篇 总论", "第一篇 总论", False, has_part_level=True) == 1
    assert _detect_regex_heading_level("第一章 导言", "第一章 导言", False, has_part_level=True) == 2
    assert _detect_regex_heading_level("第一节 临床基础", "第一节 临床基础", False, has_part_level=True) == 3
    assert _detect_regex_heading_level("一、病因分析", "一、病因分析", False, has_part_level=True) == 4

    # Without 篇: 章=1, 节=2, 一、=3
    assert _detect_regex_heading_level("第一章 导言", "第一章 导言", False, has_part_level=False) == 1
    assert _detect_regex_heading_level("第一节 临床基础", "第一节 临床基础", False, has_part_level=False) == 2
    assert _detect_regex_heading_level("一、病因分析", "一、病因分析", False, has_part_level=False) == 3

    # Non-cascading H1..H4 style swap via apply_template_style_whitelist_and_mappings_to_docx
    tpl_path = tmp_path / "tpl_h4.docx"
    tpl_doc = docx.Document()
    for name in ("自訂篇標", "自訂章標", "自訂節標", "自訂條標"):
        tpl_doc.styles.add_style(name, WD_STYLE_TYPE.PARAGRAPH)
    tpl_doc.save(str(tpl_path))

    test_docx = tmp_path / "headings_h4.docx"
    pypandoc.convert_text(
        "# 第一篇\n\n## 第一章\n\n### 第一节\n\n#### 一、條目\n",
        "docx",
        format="gfm",
        outputfile=str(test_docx),
        extra_args=[f"--reference-doc={tpl_path}"],
    )
    apply_template_style_whitelist_and_mappings_to_docx(
        str(test_docx),
        template_path=str(tpl_path),
        style_mapping={
            "h1": "自訂篇標",
            "h2": "自訂章標",
            "h3": "自訂節標",
            "h4": "自訂條標",
        },
    )
    swapped = docx.Document(str(test_docx))
    assert [p.style.name if p.style is not None else None for p in swapped.paragraphs[:4]] == [
        "自訂篇標",
        "自訂章標",
        "自訂節標",
        "自訂條標",
    ]

    # Verify config/fonts.json is never mutated by session processing
    cfg_fonts_before = Path("config/fonts.json").read_bytes()
    session_fonts = tmp_path / "session_fonts.json"
    session_fonts.write_text(
        json.dumps(
            {
                "SimSun (10.5pt)": {"role": "正文", "docx_style": "Normal", "mapped_by": "user"},
                "_inline_style_mapping": {"inline_superscript": "direct"},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    pdf_a2 = tmp_path / "a2_part.pdf"
    pdoc: Any = fitz.open()
    pg = pdoc.new_page(width=500, height=700)
    pg.insert_text((70, 70), "第一篇 基礎篇", fontsize=17, fontname="china-ss")
    pg.insert_text((70, 110), "第一章 總論", fontsize=15, fontname="china-ss")
    pg.insert_text((70, 150), "正文測試段落內容。", fontsize=10.5, fontname="china-ss")
    pdoc.save(str(pdf_a2))
    pdoc.close()

    process_book_vector_pdf(str(pdf_a2), str(tmp_path / "out_a2"), fonts_json_path=str(session_fonts))
    assert Path("config/fonts.json").read_bytes() == cfg_fonts_before


# ---------------------------------------------------------------------------
# A3: Side-by-side figures + X-projected multi-col captions + DocxSerializer
# ---------------------------------------------------------------------------


def test_a3_side_by_side_figures_and_multicolumn_captions(tmp_path: Path):
    """Y-overlapping figures emit 1 line with dynamic width %, 1 FigureLayoutContract each, and X-col captions."""
    pdf_path = tmp_path / "side_by_side.pdf"
    img1 = tmp_path / "left.png"
    img2 = tmp_path / "right.png"
    Image.new("RGB", (60, 60), (220, 40, 40)).save(str(img1))
    Image.new("RGB", (60, 60), (40, 180, 40)).save(str(img2))

    pdoc: Any = fitz.open()
    page = pdoc.new_page(width=520, height=720)
    page.insert_text((60, 60), "這是一段正文基準文字，用來確立全書正文尺寸與左邊界。", fontsize=10.5, fontname="china-ss")
    # Two side-by-side figures at same Y (60..240 and 270..450)
    page.insert_image(fitz.Rect(60, 120, 240, 220), filename=str(img1))
    page.insert_image(fitz.Rect(270, 122, 450, 222), filename=str(img2))
    # Two X-aligned captions directly below each image (within 2.5 * 10.5)
    page.insert_text((75, 238), "图1-1a 左侧皮损表现", fontsize=9.0, fontname="china-ss")
    page.insert_text((285, 238), "图1-1b 右侧病理特征", fontsize=9.0, fontname="china-ss")
    page.insert_text((60, 300), "圖後接續正文段落，與上方圖說間距較大。", fontsize=10.5, fontname="china-ss")
    pdoc.save(str(pdf_path))
    pdoc.close()

    with fitz.open(str(pdf_path)) as doc_obj:
        md_pages, _, _, layout_records = _parse_pdf_layout_flow(doc_obj, enable_footnotes=False)

    validated = validate_layout_records(layout_records)
    fig_recs = [r for r in validated if r.type == "figure"]
    assert len(fig_recs) == 2

    joined_md = "\n\n".join(md_pages)
    img_lines = [ln for ln in joined_md.splitlines() if "![__IMG_PLACEHOLDER_" in ln]
    assert len(img_lines) == 1
    assert img_lines[0].count("![__IMG_PLACEHOLDER_") == 2

    # End-to-end process_book_vector_pdf assigns dynamic width=min(48, int(92/2))% = 46%
    out_md_path, _ = process_book_vector_pdf(str(pdf_path), str(tmp_path / "out_a3"), enable_footnotes=False)
    final_md = Path(out_md_path).read_text(encoding="utf-8")
    final_img_lines = [ln for ln in final_md.splitlines() if "![" in ln and "width=46%" in ln]
    assert len(final_img_lines) == 1
    assert final_img_lines[0].count("width=46%") == 2

    # Captions appear cleanly without interleaving (and A8 strips spurious alnum<->Hanzi space)
    assert "图1-1a左侧皮损表现" in final_md
    assert "图1-1b右侧病理特征" in final_md

    # isolate_markdown_image_lines keeps space-separated side-by-side images on one line
    isolated = isolate_markdown_image_lines(
        f"前段。\n![]({img1.as_posix()}){{width=46%}} ![]({img2.as_posix()}){{width=46%}}\n後段。"
    )
    assert f"![]({img1.as_posix()}){{width=46%}} ![]({img2.as_posix()}){{width=46%}}" in isolated

    # DocxSerializer renders both inline images inside ONE paragraph with 5.8 * 0.46 inches width
    sec = SectionUnit(
        section_id="sec_fig",
        title="組圖測試",
        level=1,
        paragraphs=[
            ParagraphUnit(
                para_id="p_figs",
                raw_text=f"![]({img1.name}){{width=46%}} ![]({img2.name}){{width=46%}}",
                page_num=1,
            )
        ],
    )
    pod_docx = tmp_path / "pod_multi_img.docx"
    DocxSerializer.render_sections_to_docx([sec], pod_docx, base_dir=tmp_path)
    pod_doc = docx.Document(str(pod_docx))
    drawing_paras = [p for p in pod_doc.paragraphs if p._p.findall(f".//{qn('w:drawing')}")]
    assert len(drawing_paras) == 1
    assert len(drawing_paras[0]._p.findall(f".//{qn('w:drawing')}")) == 2


# ---------------------------------------------------------------------------
# A4: Inline sup/sub/italic, font analysis char styles, real styleId, tbl bold
# ---------------------------------------------------------------------------


def test_a4_inline_formatting_font_analysis_and_real_rstyle_ids(tmp_path: Path):
    """A4: footnote-first sup/sub/italic, flags=0 subscript scan, real styleId in <w:rStyle>, and table bolding."""
    pdf_path = tmp_path / "a4_inline.pdf"
    pdoc: Any = fitz.open()
    page = pdoc.new_page(width=550, height=750)

    # Establish body baseline
    page.insert_text((70, 70), "這是標準正文基準段落文字，提供足夠字數以確立字型與字級基準。", fontsize=10.5, fontname="china-ss")
    # Superscript 10^9/L + subscript E_2 (flags=0 same font) + inline italic *KIT*
    page.insert_text((70, 110), "白細胞計數 10", fontsize=10.5, fontname="china-ss")
    page.insert_text((145, 104), "9", fontsize=6.5, fontname="china-ss")
    page.insert_text((150, 110), "/L，指標 E", fontsize=10.5, fontname="china-ss")
    page.insert_text((205, 114), "2", fontsize=6.5, fontname="china-ss")
    page.insert_text((210, 110), " 與 ", fontsize=10.5, fontname="china-ss")
    page.insert_text((228, 110), "KIT", fontsize=10.5, fontname="heit")
    page.insert_text((250, 110), " 基因突變①。", fontsize=10.5, fontname="china-ss")
    # Footnote at bottom matching ①
    page.insert_text((70, 620), "① 張三. 臨床血液學研究[J]. 中華醫學雜誌, 2022, 102(1): 12-15.", fontsize=9.0, fontname="china-ss")
    # Reference bracket header
    page.insert_text((70, 160), "【参考文献】", fontsize=10.5, fontname="china-ss")
    pdoc.save(str(pdf_path))
    pdoc.close()

    # 1. Low-level default preserve_inline_formatting=False stays clean
    ast_default = extract_book_vector_ast(pdf_path, enable_footnotes=True)
    raw_default = "\n".join(p.raw_text for s in ast_default.sections for p in s.paragraphs)
    assert "<sup>" not in raw_default
    assert "<sub>" not in raw_default

    # 2. Opt-in preserve_inline_formatting=True preserves footnotes FIRST, emits sup/sub/*italic* and 標粗
    md_inline_path, _ = process_book_vector_pdf(
        str(pdf_path),
        str(tmp_path / "out_inline"),
        enable_footnotes=True,
        preserve_inline_formatting=True,
        template_style_names={"Normal", "標粗"},
    )
    md_inline = Path(md_inline_path).read_text(encoding="utf-8")
    assert "<sup>9</sup>" in md_inline
    assert "<sub>2</sub>" in md_inline
    assert "*KIT*" in md_inline
    assert "[^p1_1]" in md_inline
    assert "<sup>①</sup>" not in md_inline
    assert '::: {custom-style="標粗"}\n【参考文献】\n:::' in md_inline

    # Ignore setting skips inline italic
    md_ignored_path, _ = process_book_vector_pdf(
        str(pdf_path),
        str(tmp_path / "out_ignored"),
        enable_footnotes=True,
        preserve_inline_formatting=True,
        inline_style_mapping={"inline_italic": "ignore"},
        template_style_names={"Normal"},
    )
    md_ignored = Path(md_ignored_path).read_text(encoding="utf-8")
    assert "*KIT*" not in md_ignored
    assert "**【参考文献】**" in md_ignored

    # 3. Font analysis returns docx_character_styles & inline_formats (incl. flags=0 subscript)
    tpl_path = tmp_path / "tpl_a4.docx"
    _create_template_with_plan1_styles(tpl_path)
    ui_data = analyze_pdf_for_ui(str(pdf_path), str(tpl_path), str(tmp_path / "session_a4.json"))
    char_map = {c["name"]: c["style_id"] for c in ui_data["docx_character_styles"]}
    assert "上標 字元" in char_map
    assert "下標 字元" in char_map
    assert "英文斜體" in char_map
    detected_cats = {item["category"] for item in ui_data["inline_formats"]}
    assert {"inline_superscript", "inline_subscript", "inline_italic"}.issubset(detected_cats)

    # 4. md_to_docx writes REAL style_id (e.g. affc, affe, afff1) into <w:rStyle> & bolds table headers
    md_for_docx = (
        "數值 10<sup>9</sup>/L 與 E<sub>2</sub>，基因 *KIT* 與 *中文斜體* 測試。\n\n"
        "| 項目 | 指標 |\n| --- | --- |\n| 甲 | 10 |\n"
    )
    rw, hts = extract_html_tables_for_pandoc(md_for_docx)
    rw = protect_inline_scripts_for_pandoc(rw)
    out_docx = tmp_path / "a4_styled.docx"
    pypandoc.convert_text(
        rw,
        "docx",
        format="markdown-implicit_figures-subscript+raw_html+tex_math_dollars",
        outputfile=str(out_docx),
        extra_args=[f"--reference-doc={tpl_path}"],
    )
    inline_map = {
        "inline_superscript": char_map["上標 字元"],
        "inline_subscript": char_map["下標 字元"],
        "inline_italic": char_map["英文斜體"],
    }
    inject_html_tables_and_scripts_into_docx(
        str(out_docx),
        hts,
        repeat_table_header=False,
        inline_style_mapping=inline_map,
        _defer_tbl_header_strip=True,
    )
    apply_table_styles_to_docx(str(out_docx), repeat_table_header=False)
    apply_template_style_whitelist_and_mappings_to_docx(
        str(out_docx),
        template_path=str(tpl_path),
        style_mapping={"inline_style_mapping": inline_map},
    )

    reloaded = docx.Document(str(out_docx))
    p0 = reloaded.paragraphs[0]
    rstyles = [
        rs.get(qn("w:val"))
        for rs in p0._p.findall(f".//{qn('w:rStyle')}")
    ]
    assert char_map["上標 字元"] in rstyles
    assert char_map["下標 字元"] in rstyles
    assert char_map["英文斜體"] in rstyles
    # Display names must NEVER be written directly into w:rStyle
    assert "英文斜體" not in rstyles
    assert "上標 字元" not in rstyles

    # Non-CJK *KIT* got 英文斜體 while *中文斜體* did NOT receive 英文斜體
    for r_el in p0._p.findall(qn("w:r")):
        txt = "".join(t.text or "" for t in r_el.findall(qn("w:t")))
        rPr = r_el.find(qn("w:rPr"))
        rs = rPr.find(qn("w:rStyle")) if rPr is not None else None
        if "中文斜體" in txt and rs is not None:
            assert rs.get(qn("w:val")) != char_map["英文斜體"]

    # GFM table header row bolded (<w:b/>) even though <w:tblHeader/> is stripped (A10/Q5)
    tbl0 = reloaded.tables[0]._tbl
    trs = tbl0.findall(qn("w:tr"))
    assert all(tr.find(qn("w:trPr")).find(qn("w:tblHeader")) is None for tr in trs)
    assert all(tr.find(qn("w:trPr")).find(qn("w:cantSplit")) is not None for tr in trs)
    hdr_runs = list(trs[0].iter(qn("w:r")))
    assert all(
        r.find(qn("w:rPr")) is not None and r.find(qn("w:rPr")).find(qn("w:b")) is not None
        for r in hdr_runs
    )


# ---------------------------------------------------------------------------
# A5: Single-column 3-line table ONLY with top-rule 续表 + bottom-up notes
# ---------------------------------------------------------------------------


def test_a5_single_column_three_line_table_and_bottom_up_notes(tmp_path: Path):
    """Single-col 3-line table reconstructs when 续表 is above top rule, rejects plain knowledge boxes, splits bottom notes."""
    pdf_path = tmp_path / "single_col_table.pdf"
    pdoc: Any = fitz.open()
    page = pdoc.new_page(width=500, height=700)

    # 1. Single-column table with '续表' above top rule (y=80)
    page.insert_text((70, 72), "续表", fontsize=10.0, fontname="china-ss")
    page.draw_line(fitz.Point(70, 82), fitz.Point(430, 82), width=1.0)
    page.draw_line(fitz.Point(70, 102), fitz.Point(430, 102), width=0.5)
    page.draw_line(fitz.Point(70, 182), fitz.Point(430, 182), width=1.0)
    page.insert_text((80, 96), "單欄臨床評估項目", fontsize=9.5, fontname="china-ss")
    page.insert_text((80, 120), "項目一：注：早期可見輕度紅斑。", fontsize=9.5, fontname="china-ss")
    page.insert_text((80, 145), "項目二：需持續觀察四週。", fontsize=9.5, fontname="china-ss")
    page.insert_text((80, 170), "注：以上項目均須記錄。", fontsize=9.5, fontname="china-ss")

    # 2. Single-column knowledge box WITHOUT 续表 (must NOT reconstruct as single-col table)
    page.insert_text((70, 260), "臨床小貼士", fontsize=10.5, fontname="china-ss")
    page.draw_line(fitz.Point(70, 275), fitz.Point(430, 275), width=1.0)
    page.draw_line(fitz.Point(70, 295), fitz.Point(430, 295), width=0.5)
    page.draw_line(fitz.Point(70, 355), fitz.Point(430, 355), width=1.0)
    page.insert_text((80, 289), "知識要點標題", fontsize=9.5, fontname="china-ss")
    page.insert_text((80, 320), "知識框單欄文字內容。", fontsize=9.5, fontname="china-ss")

    pdoc.save(str(pdf_path))
    pdoc.close()

    with fitz.open(str(pdf_path)) as opened:
        pg = opened[0]
        regions = detect_three_line_table_regions(pg)
        assert len(regions) == 2
        assert "续表" in regions[0].caption_text
        assert regions[1].caption_text == ""

        tables = extract_reconstructed_tables_from_page(pg)
        assert len(tables) == 1
        assert len(tables[0].headers) == 1
        assert tables[0].headers[0] == "單欄臨床評估項目"

    # Single-col trailing note splitting must stop at bottom note block without slicing middle data
    rows_1col = [
        ["單欄項目"],
        ["注：此為表中條目內容。"],
        ["第二列有效數據列。"],
        ["注：表尾正式附註。"],
        ["·續前條註解。"],
    ]
    body_rows, notes = split_trailing_table_notes(rows_1col)
    assert body_rows == [["單欄項目"], ["注：此為表中條目內容。"], ["第二列有效數據列。"]]
    assert notes == ["注：表尾正式附註。", "·續前條註解。"]


# ---------------------------------------------------------------------------
# A6: Strong vs weak start prefixes + _PARA_SPLIT_LINE_RE clinical fields
# ---------------------------------------------------------------------------


def test_a6_bidirectional_paragraph_boundaries_and_clinical_splits(tmp_path: Path):
    """Weak prefixes stay merged inside unclosed parens/bib; strong prefixes & clinical labels flush cleanly."""
    pdf_path = tmp_path / "a6_boundaries.pdf"
    pdoc: Any = fitz.open()
    page = pdoc.new_page(width=550, height=750)
    # 1. Weak prefix (11) inside unclosed paren / wrapped year stays merged; [2] strong prefix flushes
    page.insert_text((70, 80), "該多中心研究發表於（2021，29", fontsize=10.5, fontname="china-ss")
    page.insert_text((70, 96), "（11）：102-108）。", fontsize=10.5, fontname="china-ss")
    page.insert_text((70, 120), "[1] 王明. 皮膚病學[M]. 北京:", fontsize=10.5, fontname="china-ss")
    page.insert_text((90, 136), "1. 人民衛生出版社, 2020.", fontsize=10.5, fontname="china-ss")
    page.insert_text((70, 152), "[2] 李華. 臨床皮膚科手冊[M]. 上海: 科學出版社, 2021.", fontsize=10.5, fontname="china-ss")

    # 2. Clinical labels & grades split while preserving wrapped continuation lines
    page.insert_text((70, 200), "Ⅰ级：局部僅見輕度紅斑，無滲出表現。", fontsize=10.5, fontname="china-ss")
    page.insert_text((70, 216), "Ⅱ级：皮膚出現明顯水皰與糜爛，伴疼痛感，", fontsize=10.5, fontname="china-ss")
    page.insert_text((70, 232), "且邊界較為模糊需局部濕敷。", fontsize=10.5, fontname="china-ss")
    page.insert_text((70, 248), "主诉：反覆皮疹伴瘙癢三週。", fontsize=10.5, fontname="china-ss")
    pdoc.save(str(pdf_path))
    pdoc.close()

    md_path, _ = process_book_vector_pdf(str(pdf_path), str(tmp_path / "out_a6"))
    md_text = Path(md_path).read_text(encoding="utf-8")
    paras = [p.strip() for p in md_text.split("\n\n") if p.strip()]

    assert any("2021，29（11）：102-108" in p for p in paras)
    assert any(p.startswith("[1]") and "人民衛生出版社" in p for p in paras)
    assert any(p.startswith("[2]") for p in paras)
    assert any("Ⅰ级：局部僅見輕度紅斑" in p and "Ⅱ级：" not in p for p in paras)
    assert any("Ⅱ级：皮膚出現明顯水皰與糜爛，伴疼痛感，且邊界較為模糊需局部濕敷。" in p for p in paras)
    assert any("主诉：反覆皮疹伴瘙癢三週。" in p for p in paras)


# ---------------------------------------------------------------------------
# A8: Control chars, Hanzi<->alnum spacing & strip_front_matter opt-in (Q1)
# ---------------------------------------------------------------------------


def test_a8_control_chars_hanzi_spaces_and_strip_front_matter(tmp_path: Path):
    """\\x08{2,}->'...', Hanzi<->alnum space removal keeps English/headings, strip_front_matter is opt-in."""
    assert _clean_control_chars("第一章\x08\x08\x08 12\x03\x07") == "第一章... 12"
    assert _normalize_hanzi_spaces("维A 酸治疗，Clinical trial Phase III") == "维A酸治疗，Clinical trial Phase III"
    assert _normalize_hanzi_spaces("4 讨论\u3000正文") == "4 讨论\u3000正文"

    pdf_path = tmp_path / "a8_front_matter.pdf"
    pdoc: Any = fitz.open()
    # Page 1: Copyright CIP page (>=3 keywords)
    p1 = pdoc.new_page(width=500, height=700)
    p1.insert_text((70, 80), "图书在版编目（CIP）数据", fontsize=11.0, fontname="china-ss")
    p1.insert_text((70, 110), "ISBN 978-7-117-00000-0", fontsize=10.0, fontname="china-ss")
    p1.insert_text((70, 140), "开本 787×1092  印张 20  字数 450千字", fontsize=10.0, fontname="china-ss")
    # Page 2: Printed TOC
    p2 = pdoc.new_page(width=500, height=700)
    p2.insert_text((200, 80), "目 录", fontsize=15.0, fontname="china-ss")
    p2.insert_text((70, 130), "前 言 ........................................ 1", fontsize=10.5, fontname="china-ss")
    p2.insert_text((70, 160), "核心診治要點 .................................. 2", fontsize=10.5, fontname="china-ss")
    # Page 3: Preface + unnumbered Chapter 1 content
    p3 = pdoc.new_page(width=500, height=700)
    p3.insert_text((70, 80), "前 言", fontsize=14.0, fontname="china-ss")
    p3.insert_text((70, 120), "本書收錄维A 酸與 Clinical trial Phase III 之臨床病例。", fontsize=10.5, fontname="china-ss")
    pdoc.save(str(pdf_path))
    pdoc.close()

    # Default strip_front_matter=False keeps CIP and TOC pages
    md_keep_path, _ = process_book_vector_pdf(str(pdf_path), str(tmp_path / "out_keep"))
    md_keep = Path(md_keep_path).read_text(encoding="utf-8")
    assert "ISBN 978-7-117-00000-0" in md_keep

    # Opt-in strip_front_matter=True strips CIP and TOC pages while preserving Preface + content
    md_strip_path, _ = process_book_vector_pdf(
        str(pdf_path), str(tmp_path / "out_strip"), strip_front_matter=True
    )
    md_strip = Path(md_strip_path).read_text(encoding="utf-8")
    assert "ISBN 978-7-117-00000-0" not in md_strip
    assert "前 言" in md_strip
    assert "维A酸" in md_strip
    assert "Clinical trial Phase III" in md_strip


# ---------------------------------------------------------------------------
# A9 & Q5 & UI/Router: Atomic rebuild, repeat_table_header & session fonts
# ---------------------------------------------------------------------------


def test_a9_atomic_rebuild_preserves_prior_docx_on_failure_and_applies_q5_and_a7(tmp_path: Path):
    """A9/Q5/A7-1: Failed md_to_docx rebuild returns HTTP 500 & keeps prior .docx; valid rebuild respects repeat_table_header."""
    import shutil
    import uuid
    from unittest.mock import patch
    from fastapi.testclient import TestClient

    from config import CFG, PATHS
    from src.web.app import app

    stem = f"a9_q5_{uuid.uuid4().hex[:8]}"
    out_dir = PATHS.output_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    prior_docx = out_dir / f"{stem}.docx"
    md_file = out_dir / f"{stem}.md"

    prior_doc = docx.Document()
    prior_doc.add_paragraph("原始初稿保留內容，失敗時絕不可遺失。")
    prior_doc.save(str(prior_docx))
    prior_bytes = prior_docx.read_bytes()

    client = TestClient(app)
    if CFG.auth_enabled and CFG.auth_password:
        client.headers["X-API-Key"] = CFG.auth_password

    class _FailProc:
        returncode = 1

        async def communicate(self):
            return b"", b"Simulated Pandoc/DOCX rebuild crash"

    try:
        # 1. Simulate md_to_docx subprocess failure -> HTTP 500, zero temp files, prior .docx preserved verbatim
        with patch("asyncio.create_subprocess_exec", return_value=_FailProc()):
            resp_fail = client.post(
                f"/api/update_and_rebuild_docx/{stem}",
                json={"content": "# 重建失敗測試\n\n新內容。"},
            )
        assert resp_fail.status_code == 500
        assert prior_docx.exists()
        assert prior_docx.read_bytes() == prior_bytes
        assert list(out_dir.glob(f"{stem}.rebuilding_*.docx")) == []

        # 2. Real rebuild with default repeat_table_header=False -> zero <w:tblHeader/>, keeps <w:cantSplit/> & A7-1 punctuation
        md_payload = "# 第一章\n\n參見“臨床手冊”《甲》《乙》。\n\n| 欄位A | 欄位B |\n| --- | --- |\n| 數值1 | 數值2 |\n"
        resp_ok = client.post(
            f"/api/update_and_rebuild_docx/{stem}",
            json={"content": md_payload},
        )
        assert resp_ok.status_code == 200
        assert resp_ok.json()["status"] == "success"
        assert list(out_dir.glob(f"{stem}.rebuilding_*.docx")) == []

        rebuilt_default = docx.Document(str(prior_docx))
        assert any("「臨床手冊」《甲》、《乙》。" in p.text for p in rebuilt_default.paragraphs)
        tbl_def = rebuilt_default.tables[0]._tbl
        trs_def = tbl_def.findall(qn("w:tr"))
        assert all(tr.find(qn("w:trPr")).find(qn("w:tblHeader")) is None for tr in trs_def)
        assert all(tr.find(qn("w:trPr")).find(qn("w:cantSplit")) is not None for tr in trs_def)

        # 3. Rebuild with explicit repeat_table_header=True via Form -> restores <w:tblHeader/> on header row 0 only
        resp_rep = client.post(
            f"/api/update_and_rebuild_docx/{stem}",
            data={"content": md_payload, "repeat_table_header": "true"},
        )
        assert resp_rep.status_code == 200
        rebuilt_rep = docx.Document(str(prior_docx))
        trs_rep = rebuilt_rep.tables[0]._tbl.findall(qn("w:tr"))
        assert trs_rep[0].find(qn("w:trPr")).find(qn("w:tblHeader")) is not None
        assert all(tr.find(qn("w:trPr")).find(qn("w:tblHeader")) is None for tr in trs_rep[1:])
    finally:
        for p in (prior_docx, md_file):
            if p.exists():
                p.unlink(missing_ok=True)
        for p in out_dir.glob(f"{stem}.rebuilding_*.docx"):
            p.unlink(missing_ok=True)
        stem_sm = PATHS.scratch_dir / "font_mappings" / f"_stem_{stem}_style_mapping.json"
        if stem_sm.exists():
            stem_sm.unlink(missing_ok=True)


def test_q5_and_a4_font_modal_and_ui_controls_router_contract(tmp_path: Path):
    """Verify UI controls (#repeatTableHeaderToggle unchecked, #inlineFormatSection) and session font endpoints."""
    import uuid
    from fastapi.testclient import TestClient

    from config import CFG, PATHS
    from src.web.app import app

    client = TestClient(app)
    if CFG.auth_enabled and CFG.auth_password:
        client.headers["X-API-Key"] = CFG.auth_password

    html_resp = client.get("/ocr_pipeline.html")
    assert html_resp.status_code == 200
    html = html_resp.text
    assert 'id="repeatTableHeaderToggle"' in html
    assert "表格跨頁重複標題列" in html
    assert 'id="repeatTableHeaderToggle" value="true"' in html
    assert 'id="repeatTableHeaderToggle" value="true" checked' not in html
    assert 'id="inlineFormatSection"' in html
    assert 'id="inlineFormatTableBody"' in html
    assert "行內字元格式對應（斜體 / 上標 / 下標）" in html

    # Verify /api/scan_fonts + /api/save_font_mapping isolate by file_id without touching config/fonts.json
    file_id = f"plan1_ui_{uuid.uuid4().hex[:8]}.pdf"
    PATHS.input_dir.mkdir(parents=True, exist_ok=True)
    in_pdf = PATHS.input_dir / file_id
    cfg_fonts_before = Path("config/fonts.json").read_bytes()

    pdoc: Any = fitz.open()
    pg = pdoc.new_page(width=500, height=700)
    pg.insert_text((70, 90), "白細胞 10", fontsize=10.5, fontname="china-ss")
    pg.insert_text((125, 84), "9", fontsize=6.5, fontname="china-ss")
    pg.insert_text((130, 90), "/L 與 E", fontsize=10.5, fontname="china-ss")
    pg.insert_text((168, 94), "2", fontsize=6.5, fontname="china-ss")
    pg.insert_text((174, 90), " 表現。", fontsize=10.5, fontname="china-ss")
    pdoc.save(str(in_pdf))
    pdoc.close()

    session_stem = file_id
    session_json = PATHS.scratch_dir / "font_mappings" / f"{session_stem}.json"
    session_sm = PATHS.scratch_dir / "font_mappings" / f"{session_stem}_style_mapping.json"
    try:
        scan_resp = client.post("/api/scan_fonts", json={"file_id": file_id, "filename_orig": file_id})
        assert scan_resp.status_code == 200
        scan_data = scan_resp.json()
        assert "docx_character_styles" in scan_data
        assert "inline_formats" in scan_data
        assert "inline_style_mapping" in scan_data
        assert "H4" in scan_data["default_roles"]

        save_resp = client.post(
            "/api/save_font_mapping",
            json={
                "file_id": file_id,
                "mapping": {"SimSun (10.5pt)": {"role": "正文", "docx_style": "Normal", "mapped_by": "user"}},
                "inline_style_mapping": {
                    "inline_superscript": "affc",
                    "inline_subscript": "affe",
                    "inline_italic": "afff1",
                },
            },
        )
        assert save_resp.status_code == 200
        assert session_json.exists()
        assert session_sm.exists()
        sm_obj = json.loads(session_sm.read_text(encoding="utf-8"))
        assert sm_obj["inline_style_mapping"]["inline_superscript"] == "affc"
        assert Path("config/fonts.json").read_bytes() == cfg_fonts_before
    finally:
        for p in (in_pdf, session_json, session_sm):
            if p.exists():
                p.unlink(missing_ok=True)

