# // ==============================================================================
# // book_layout_extractor.py: High-precision Book Vector Layout Extractor
# // - Header / Footer stripping
# // - Footnote extraction, bidirectional anchor matching, and Pandoc syntax
# // - Heading level detection (H1, H2, H3) with custom Word style mapping
# // - Chinese line wrap reflow (smooth paragraph splicing without intra-break)
# // - Comprehensive conversion auditing and tracking
# // ==============================================================================

from __future__ import annotations

import os
import re
import json
import difflib
from pathlib import Path
from collections import Counter
from typing import Optional, Dict, Any, List, Tuple, Callable, Sequence, Set, TYPE_CHECKING

# pyrefly: ignore [missing-import]
import fitz
from src.scripts.gemma_layout_assistant import DEFAULT_GEMMA_MODEL, gemma_available, review_uncertain_layout

try:
    from src.utils.path_helper import strip_known_doc_extension
except ImportError:
    def strip_known_doc_extension(name: str) -> str:
        value = str(name or "").strip()
        lowered = value.lower()
        for ext in (".pdf", ".docx", ".doc", ".md", ".txt"):
            if lowered.endswith(ext) and len(value) > len(ext):
                return value[: -len(ext)]
        return value

if TYPE_CHECKING:
    from src.pod_studio.section_ast import BookAST, SectionAdapter, SectionUnit, ParagraphUnit

try:
    from src.founder_tools.core.toc_parser import (
        find_toc_pages_vector,
        parse_toc_entries_from_blocks_vector,
        build_toc_index,
    )
except ImportError:
    try:
        from founder_tools.core.toc_parser import (
            find_toc_pages_vector,
            parse_toc_entries_from_blocks_vector,
            build_toc_index,
        )
    except ImportError:
        find_toc_pages_vector = None
        parse_toc_entries_from_blocks_vector = None
        build_toc_index = None

try:
    from src.founder_tools.core.ai_kaiti_classifier import AIKaitiClassifier
except ImportError:
    AIKaitiClassifier = None

try:
    from src.extraction.table_reconstructor import (
        build_table_span_grid,
        clean_table_cell_text,
        extract_cell_text_with_scripts,
        find_bordered_pymupdf_tables,
        is_continuation_table_marker,
        is_standalone_page_number_text,
        is_valid_pymupdf_table,
        extract_reconstructed_tables_from_page,
        merge_gfm_tables_if_compatible,
        normalize_pymupdf_table_rows,
        rect_union_intersection_area,
        render_span_grid_to_html,
        split_trailing_table_notes,
    )
except ImportError:
    try:
        from extraction.table_reconstructor import (
            build_table_span_grid,
            clean_table_cell_text,
            extract_cell_text_with_scripts,
            find_bordered_pymupdf_tables,
            is_continuation_table_marker,
            is_standalone_page_number_text,
            is_valid_pymupdf_table,
            extract_reconstructed_tables_from_page,
            merge_gfm_tables_if_compatible,
            normalize_pymupdf_table_rows,
            rect_union_intersection_area,
            render_span_grid_to_html,
            split_trailing_table_notes,
        )
    except ImportError:
        build_table_span_grid = None
        clean_table_cell_text = None
        extract_cell_text_with_scripts = None
        find_bordered_pymupdf_tables = None
        is_continuation_table_marker = None
        is_standalone_page_number_text = None
        is_valid_pymupdf_table = None
        extract_reconstructed_tables_from_page = None
        merge_gfm_tables_if_compatible = None
        normalize_pymupdf_table_rows = None
        rect_union_intersection_area = None
        render_span_grid_to_html = None
        split_trailing_table_notes = None

try:
    from src.scripts.paragraph_reconstruction import update_delimiter_stack
except ImportError:
    try:
        from paragraph_reconstruction import update_delimiter_stack
    except ImportError:
        update_delimiter_stack = None

try:
    from src.scripts.paragraph_reconstruction import (
        LineRecord,
        SpanRecord,
        _line_core_y_bounds,
        stitch_physical_lines,
    )
except ImportError:
    try:
        from paragraph_reconstruction import (
            LineRecord,
            SpanRecord,
            _line_core_y_bounds,
            stitch_physical_lines,
        )
    except ImportError:
        LineRecord = None
        SpanRecord = None
        _line_core_y_bounds = None
        stitch_physical_lines = None

_DEFAULT_CONFIG_FONTS_JSON: str = os.path.normpath(
    os.path.join(os.path.dirname(__file__), '..', '..', 'config', 'fonts.json')
)
_fonts_json: Optional[str] = _DEFAULT_CONFIG_FONTS_JSON

from src.extraction.citation_and_footnote_utils import (
    CIRCLED_MAP,
    FN_MARKER_PATTERN,
    LOCKED_FOOTNOTE_MODES,
    STRONG_MARKER_FAMILIES,
    VALID_FOOTNOTE_MODES,
    _CITATION_PRECEDING_RE,
    _DIGITS_RE,
    _FN_MARKER_PARSE_RE,
    _FN_MARKER_SPLIT_RE,
    _STARTS_WITH_FN_MARKER_RE,
    _SUPERSCRIPT_CHAR_MAP,
    _WEAK_MARKER_RE,
    _circled_to_int,
    _replace_fn_markers_in_text,
    append_footnote_tag_inside_markdown_block,
    filter_footnote_split_matches,
    get_footnote_marker_family,
    has_body_callout_for_footnote,
    int_to_unicode_superscript,
    is_citation_continuation_marker,
    is_strong_citation_text,
    normalize_footnote_mode,
    try_replace_same_family_marker,
)

_PAGE_HEADER_PATTERNS = [
    re.compile(r'^[上下中]篇[:：|｜]'),
    re.compile(r'第[一二三四五六七八九十百]+章'),
    re.compile(r'^/\s*\d+'),
    re.compile(r'^\d+\s*/'),
    re.compile(r'^\d{1,4}$'),
    re.compile(r'^(?:目\s*录|目录|序|结语|主要参考文献|后\s*记|后记)\s*/'),
    re.compile(r'/\s*(?:目\s*录|目录|序|结语|主要参考文献|后\s*记|后记)')
]
_HEADER_DIGITS_RE = re.compile(r'^\d+$')
_FOOTER_PAGE_NUM_RE = re.compile(r'^\s*\d{1,4}\s*$')

_CJK_END_RE = re.compile(r'[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef]$')
_CJK_START_RE = re.compile(r'^[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef]')
_TOC_LINE_RE = re.compile(r'[\.…·\u0107\x08\-_]{2,}\s*\d+$')
_CLEAN_FOR_HEADING_RE = re.compile(r'[①-⑩\u2460-\u2473\s]')
_HEADING_PREFIX_CLEAN_RE = re.compile(r'^(?:第[一二三四五六七八九十百零\d]+[章节條条回讲講篇卷]|(?:Chapter|Part)\s*\d+|[一二三四五六七八九十百\d]+[、. \u3000]+|[（(][一二三四五六七八九十\d]+[)）]|\d+\.\d+(?:\.\d+)?)\s*', re.I)
_SENTENCE_PUNCT_RE = re.compile(r'[。，；？！“”‘’：:]')
_STYLE_HEADING1_RE = re.compile(r'標題\s*1|heading\s*1', re.I)
_STYLE_HEADING2_RE = re.compile(r'標題\s*2|heading\s*2', re.I)
_STYLE_HEADING3_RE = re.compile(r'標題\s*3|heading\s*3', re.I)
_STYLE_HEADING4_RE = re.compile(r'標題\s*4|heading\s*4', re.I)
_STYLE_CAPTION_RE = re.compile(r'圖說|图说|caption', re.I)
_STYLE_KAI_RE = re.compile(r'楷|kai', re.I)

_H1_PART_RE = re.compile(
    r'^(?:[上下中]\s*篇(?:[\s\u3000:：]+[^\n]+)?|第[一二三四五六七八九十百零\d]+[篇编編](?:[\s\u3000:：]+[^\n]+)?|Part\s*\d+(?:[\s\u3000:：]+[^\n]+)?)$',
    re.I,
)
_PART_DETECT_RE = re.compile(
    r'^(?:[上下中]\s*篇(?:[\s\u3000:：]+[^\n]+)?|第[一二三四五六七八九十百零\d]+[篇编編](?!论文|文章|报告|报道|文献|综述|研究|小说|日记|故事|消息)(?:[\s\u3000:：]+[^\n]+|[^\n]{0,20})?|Part\s*(?:\d+|[IVX]+)(?:[\s\u3000:：]+[^\n]+)?)$',
    re.I,
)
_H1_SPECIAL_RE = re.compile(r'^(?:目\s*录|目录|序|后\s*记|后记|结\s*语|结语|主要参考文献)$')
_H1_CHAPTER_RE = re.compile(
    r'^(?:第[一二三四五六七八九十百零\d]+[章卷]|Chapter\s*\d+)(?:[\s\u3000:：]+[^\n]+)?$',
    re.I,
)
_H2_SECTION_RE = re.compile(r'^第[一二三四五六七八九十百零\d]+[节節回讲講](?:[\s\u3000:：]+[^\n]+)?$')
_H2_NUM_RE = re.compile(r'^[一二三四五六七八九十百]+[、.· ][^\n]{2,30}$')
_H2_INT_SPACE_RE = re.compile(r'^\d+[\s\u3000]+[\u4e00-\u9fff]{2,15}$')
_H2_DECIMAL_RE = re.compile(r'^\d+\.\d+(?:[\s\u3000]+[^\n]{1,40})?$')
_H3_DECIMAL_RE = re.compile(r'^\d+\.\d+\.\d+(?:[\s\u3000]+[^\n]{1,40})?$')
_LIST_NUM_PREFIX_RE = re.compile(r'^\d+[、.．·](?!\d)')
_H3_SUB_RE1 = re.compile(r'^[（(][一二三四五六七八九十\d]+[)）]')
_CHART_TABLE_END_RE = re.compile(r'示意图|表$')
_CIRCLED_START_RE = re.compile(r'^[①-⑳]')
_IMG_PLACEHOLDER_RE = re.compile(r'!\[__IMG_PLACEHOLDER_(\d+)_(\d+)__\]\(\)')
_STANDALONE_HEADING_LINE_RE = re.compile(
    r'^(?:\d+[\s\u3000]+[\u4e00-\u9fff]{2,15}|\d+\.\d+(?:\.\d+)?[\s\u3000]+[\u4e00-\u9fff]{2,25}|第[一二三四五六七八九十百零\d]+[章节節篇卷][\s\u3000]*[^\n]{0,25})$'
)
_TRAILING_HEADING_SPLIT_RE = re.compile(
    r'^(.+[。！？）\)”’])\s*(\d+[\s\u3000]+[\u4e00-\u9fff]{2,15}|\d+\.\d+(?:\.\d+)?[\s\u3000]+[\u4e00-\u9fff]{2,25})$'
)
_TERMINAL_PUNCT_RE = re.compile(r'(?:[。！？!?…]+|(?<=[\u4e00-\u9fff])．|(?<!\d)(?:18|19|20)\d{2}．)[”’」』）)\]】]*$')
_TRAILING_MARK_RE = re.compile(r'(?:\[\d+(?:[-–,，]\d+)*\]|[①-⑳]|\^\[\d+\])+$')
_PARA_STRONG_START_PREFIX_RE = re.compile(
    r'^(?:'
    r'[\[［【]\s*\d+\s*[\]］】](?![，。；：、,.])'
    r'|[一二三四五六七八九十百]+[、.．](?![0-9%％])'
    r'|第[一二三四五六七八九十百零\d]+[章节節回讲講篇卷]'
    r'|[•●◆■※★]|-\s+'
    r')'
)
_PARA_WEAK_START_PREFIX_RE = re.compile(
    r'^(?:'
    r'(?!(?:18|19|20)\d{2}[.．])[（(]?[一二三四五六七八九十\d]+[)）]'
    r'|(?!(?:18|19|20)\d{2}[.．])\d+[、.．](?![0-9%％])'
    r'|[①-⑳]'
    r')'
)
_PARA_START_PREFIX_RE = re.compile(
    r'^(?:(?!(?:18|19|20)\d{2}[.．])[（(]?[一二三四五六七八九十\d]+[)）、.．](?![0-9%％])|[\[［【]\s*\d+\s*[\]］】](?![，。；：、,.])|[①-⑳]|[•●◆■※★\-])'
)
_CLINICAL_FIELD_LABEL_RE = (
    r'(?:主[诉訴]|现病史|現病史|既往史|个人史|個人史|婚育史|月经史|月經史|家族史|过敏史|過敏史|'
    r'体格检查|體格檢查|查[体體]|专科检查|專科檢查|辅助检查|輔助檢查|实验室检查|實驗室檢查|'
    r'影像学检查|影像學檢查|中医四诊|中醫四診|舌[脉脈]|西医诊断|西醫診斷|中医诊断|中醫診斷|'
    r'初步诊断|初步診斷|临床诊断|臨床診斷|[诊診][断斷]|辨[证證]|治[法则則]|方[药藥]|处方|處方|'
    r'[组組]成|方解|用法|煎服法|[调調][护護]|[医醫][嘱囑]|[诊診][疗療][经經][过過]|'
    r'治[疗療][经經][过過]|[复複二三四五][诊診]|按[语語]|[随隨][访訪]|[转轉][归歸]|[预預]后|'
    r'一般情况|一般情況|病例摘要|临床资料|臨床資料|病案摘要|基本情况|基本情況|'
    r'病例\s*(?:\d+|[一二三四五六七八九十]+)?)[：:]'
)
_PARA_SPLIT_LINE_RE = re.compile(
    rf'^(?:'
    rf'[一二三四五六七八九十百]+[、.．](?![0-9%％])'
    rf'|(?!(?:18|19|20)\d{{2}}[.．])\d+[.．](?![0-9%％])'
    rf'|[ⅠⅡⅢⅣⅤ]+(?:级|級)[：:]'
    rf'|(?!(?:18|19|20)\d{{2}}[.．])[（(][一二三四五六七八九十\d]+[)）]'
    rf'|[①-⑳]'
    rf'|{_CLINICAL_FIELD_LABEL_RE}'
    rf')'
)
_OPEN_PUNCT_RE = re.compile(r'[《“（(\[〈]$')
_REF_BRACKET_LABEL_RE = re.compile(r'^【(?:参考文献|參考文獻)】$')
_CONTROL_STRIP_RE = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f]')
_HANZI_CLASS = r'\u4e00-\u9fff\u3400-\u4dbf\uf900-\ufaff'
_HANZI_HANZI_SPACE_RE = re.compile(rf'(?<=[{_HANZI_CLASS}]) +(?=[{_HANZI_CLASS}])')
_HANZI_ALNUM_SPACE_RE = re.compile(
    rf'(?<=[{_HANZI_CLASS}]) +(?=[A-Za-z0-9])|(?<=[A-Za-z0-9]) +(?=[{_HANZI_CLASS}])'
)
_ITALIC_FONT_NAME_RE = re.compile(r'(?:italic|oblique|slant|\bital\b|[-_]it(?:al)?$|[-_]i$)', re.I)
_CJK_KAITI_FONT_RE = re.compile(r'(?:kai|楷|fangsong|仿宋|fzfs|fzkt)', re.I)
_CIRCLED_FN_ONLY_RE = re.compile(r'^[\u2460-\u2473\s]+$')
_FIG_CAPTION_PREFIX_RE = re.compile(
    r'^(?:图|圖|Fig(?:ure)?\.?)\s*\d+|^[（(]?[a-zA-Z\d][)）.]\s*\S',
    re.I,
)
_FRONT_MATTER_COPYRIGHT_GROUPS: Tuple[Tuple[str, ...], ...] = (
    ("图书在版编目", "圖書在版編目"),
    ("cip数据", "cip數據"),
    ("isbn",),
    ("印张", "印張"),
    ("字数", "字數"),
    ("开本", "開本"),
)



def _clean_control_chars(text: str) -> str:
    """Convert \x08{2,} leader runs to '...' before stripping control chars."""
    if not text:
        return ""
    text = re.sub(r'\x08{2,}', '...', text)
    return _CONTROL_STRIP_RE.sub('', text)


def _normalize_hanzi_spaces(text: str) -> str:
    """
    Strip spurious halfwidth spaces strictly between Hanzi <-> Hanzi/alnum,
    preserving English word spacing, fullwidth \u3000, and leading numbered heading spaces.
    """
    if not text or " " not in text:
        return text
    # Protect leading numbered heading space (e.g. '4 讨论', '4.1 讨论')
    prefix = ""
    rest = text
    m_lead = re.match(r'^(\s*\d+(?:\.\d+)* +)(?=[\u4e00-\u9fff])', text)
    if m_lead:
        prefix = m_lead.group(1)
        rest = text[len(prefix):]
    rest = _HANZI_HANZI_SPACE_RE.sub('', rest)
    rest = _HANZI_ALNUM_SPACE_RE.sub('', rest)
    return prefix + rest


def _is_standalone_merged_heading_line(
    ln_txt: str,
    ln_x1: float,
    ln_sz: float,
    page_text_max_x1: float,
) -> bool:
    if _STANDALONE_HEADING_LINE_RE.match(ln_txt):
        return True
    if (
        _H2_NUM_RE.match(ln_txt)
        and not _SENTENCE_PUNCT_RE.search(ln_txt)
        and not re.search(r'[、，；：。！？\-—]$', ln_txt)
        and (page_text_max_x1 <= 0.0 or ln_x1 < page_text_max_x1 - max(ln_sz * 2.0, 20.0))
    ):
        return True
    return False


def _split_merged_heading_blocks(blocks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Splits multi-line text blocks when PyMuPDF merges a standalone heading line
    (e.g. '1　临床资料', '4 　讨论', '一、临床表现') or paragraph-splitting line
    (_PARA_SPLIT_LINE_RE: 'Ⅰ级：...', '主诉：...', '1．...') into an adjacent block,
    keeping subsequent wrapped lines attached to the new group.
    """
    page_text_max_x1 = 0.0
    for b in blocks:
        if b.get("type") != 0:
            continue
        for ln in b.get("lines", []):
            ln_txt = "".join(s.get("text", "") for s in ln.get("spans", [])).strip()
            if len(ln_txt) > 12:
                lb = ln.get("bbox") or b.get("bbox")
                if lb and len(lb) >= 4:
                    page_text_max_x1 = max(page_text_max_x1, float(lb[2]))

    expanded: List[Dict[str, Any]] = []
    for b in blocks:
        if b.get("type") != 0:
            expanded.append(b)
            continue
        lines = b.get("lines", [])
        if len(lines) <= 1:
            expanded.append(b)
            continue

        needs_split = False
        for idx, ln in enumerate(lines):
            ln_txt = "".join(s.get("text", "") for s in ln.get("spans", [])).strip()
            lb = ln.get("bbox") or b.get("bbox", [0, 0, 0, 0])
            ln_x1 = float(lb[2]) if len(lb) >= 4 else 0.0
            ln_szs = [float(s.get("size", 10.5) or 10.5) for s in ln.get("spans", [])]
            ln_sz = sum(ln_szs) / len(ln_szs) if ln_szs else 10.5
            if _is_standalone_merged_heading_line(ln_txt, ln_x1, ln_sz, page_text_max_x1):
                needs_split = True
                break
            if idx > 0 and _PARA_SPLIT_LINE_RE.match(ln_txt):
                needs_split = True
                break

        if not needs_split:
            expanded.append(b)
            continue

        cur_group: List[Dict[str, Any]] = []
        for ln in lines:
            ln_txt = "".join(s.get("text", "") for s in ln.get("spans", [])).strip()
            lb = ln.get("bbox") or b.get("bbox", [0, 0, 0, 0])
            ln_x1 = float(lb[2]) if len(lb) >= 4 else 0.0
            ln_szs = [float(s.get("size", 10.5) or 10.5) for s in ln.get("spans", [])]
            ln_sz = sum(ln_szs) / len(ln_szs) if ln_szs else 10.5

            if _is_standalone_merged_heading_line(ln_txt, ln_x1, ln_sz, page_text_max_x1):
                if cur_group:
                    grp_bbox = _union_bboxes([g.get("bbox") for g in cur_group if g.get("bbox")]) or b.get("bbox", [0, 0, 0, 0])
                    expanded.append({"type": 0, "bbox": grp_bbox, "lines": cur_group})
                    cur_group = []
                ln_bbox = list(ln.get("bbox", b.get("bbox", [0, 0, 0, 0])))
                expanded.append({"type": 0, "bbox": ln_bbox, "lines": [ln]})
                continue

            if cur_group and ln_txt and _PARA_SPLIT_LINE_RE.match(ln_txt):
                prev_ln = cur_group[-1]
                prev_txt = "".join(s.get("text", "") for s in prev_ln.get("spans", [])).strip()
                prev_bbox = prev_ln.get("bbox") or b.get("bbox", [0, 0, 0, 0])
                prev_x1 = float(prev_bbox[2]) if len(prev_bbox) >= 4 else 0.0
                prev_szs = [float(s.get("size", 10.5) or 10.5) for s in prev_ln.get("spans", [])]
                prev_sz = sum(prev_szs) / len(prev_szs) if prev_szs else 10.5

                prev_no_mark = _TRAILING_MARK_RE.sub('', prev_txt)
                prev_has_term = bool(_TERMINAL_PUNCT_RE.search(prev_no_mark) or _is_cross_page_terminal(prev_txt))
                prev_non_full = bool(page_text_max_x1 > 0.0 and prev_x1 < page_text_max_x1 - max(prev_sz * 2.0, 20.0))
                prev_is_short_item = bool(
                    _PARA_SPLIT_LINE_RE.match(prev_txt)
                    and len(prev_txt) <= 25
                    and not re.search(r'[，、\-—]$', prev_txt)
                )

                is_weak_split = bool(
                    _PARA_WEAK_START_PREFIX_RE.match(ln_txt)
                    and not _PARA_STRONG_START_PREFIX_RE.match(ln_txt)
                )
                group_txt = "".join("".join(s.get("text", "") for s in g.get("spans", [])).strip() for g in cur_group)
                group_first = "".join(s.get("text", "") for s in cur_group[0].get("spans", [])).strip()
                group_unclosed = (len(cur_group) <= 6) and _has_unclosed_delimiters(group_txt)
                group_hanging_bib = bool(
                    len(cur_group) <= 6
                    and re.match(r'^[\[［【]\s*\d+\s*[\]］】]', group_first)
                    and not prev_has_term
                )
                prev_hyphen = bool(re.search(r'[A-Za-z]-$', prev_txt))

                if (prev_has_term or prev_non_full or prev_is_short_item) and not (
                    is_weak_split and (group_unclosed or group_hanging_bib or prev_hyphen)
                ):
                    grp_bbox = _union_bboxes([g.get("bbox") for g in cur_group if g.get("bbox")]) or b.get("bbox", [0, 0, 0, 0])
                    expanded.append({"type": 0, "bbox": grp_bbox, "lines": cur_group})
                    cur_group = [ln]
                    continue

            cur_group.append(ln)

        if cur_group:
            grp_bbox = _union_bboxes([g.get("bbox") for g in cur_group if g.get("bbox")]) or b.get("bbox", [0, 0, 0, 0])
            expanded.append({"type": 0, "bbox": grp_bbox, "lines": cur_group})

    return expanded


def _normalize_title(text: str) -> str:
    """Normalize heading/TOC text for matching: strip whitespace, full-width digits, marker symbols."""
    text = re.sub(r'[\s①-⑩\u2460-\u2473]+', '', text.strip())
    text = text.translate(str.maketrans('０１２３４５６７８９．：', '0123456789.:'))
    return text


def _simple_similarity(a: str, b: str) -> float:
    """Character-level Jaccard similarity between two normalized strings."""
    if not a or not b:
        return 0.0
    set_a = set(a)
    set_b = set(b)
    intersection = set_a & set_b
    union = set_a | set_b
    return len(intersection) / len(union) if union else 0.0


def _union_bboxes(bboxes: Sequence[Optional[Sequence[float]]]) -> Optional[List[float]]:
    """Computes the minimal bounding box enclosing all valid non-empty bboxes."""
    valid_boxes = [b for b in bboxes if b and len(b) == 4 and b[2] > b[0] and b[3] > b[1]]
    if not valid_boxes:
        return None
    x0 = min(b[0] for b in valid_boxes)
    y0 = min(b[1] for b in valid_boxes)
    x1 = max(b[2] for b in valid_boxes)
    y1 = max(b[3] for b in valid_boxes)
    return [round(x0, 2), round(y0, 2), round(x1, 2), round(y1, 2)]


def _compute_dominant_font_and_size(
    blocks: Sequence[Dict[str, Any]],
    fallback_font: str = "",
    fallback_size: float = 10.5,
) -> Tuple[str, float]:
    """
    Computes dominant font name (by character count) and character-weighted average font size
    from contributing blocks and their spans.
    """
    font_counter: Counter = Counter()
    total_chars = 0
    size_weighted_sum = 0.0

    for b in blocks:
        for line in b.get("lines", []):
            for span in line.get("spans", []):
                txt = span.get("text", "")
                if not txt:
                    continue
                char_len = len(txt)
                total_chars += char_len
                raw_font = (span.get("font") or "").split("+", 1)[-1]
                if raw_font:
                    font_counter[raw_font] += char_len
                span_size = float(span.get("size", 0.0))
                if span_size > 0:
                    size_weighted_sum += span_size * char_len

    dominant_font = font_counter.most_common(1)[0][0] if font_counter else fallback_font
    if not dominant_font:
        dominant_font = fallback_font or "SimSun"

    avg_size = round(size_weighted_sum / total_chars, 2) if total_chars > 0 else fallback_size
    if avg_size <= 0.0:
        avg_size = fallback_size or 10.5

    return dominant_font, avg_size


def _is_part_heading_candidate(text: str) -> bool:
    """Return True when text looks like a structural Part heading ('上篇', '第一篇 总论', 'Part 1')."""
    s = _clean_control_chars(text).strip()
    if not s or len(s) > 35 or _TOC_LINE_RE.search(s):
        return False
    if _SENTENCE_PUNCT_RE.search(s) or re.search(r'[的了在和与。！？；，、/｜|]$', s):
        return False
    if re.search(r'[:：|｜/]', s) and len(s) <= 30 and re.match(r'^[上下中]篇[:：|｜]', s):
        return False
    return bool(_PART_DETECT_RE.match(s))


def _get_page_crop_info(page: Any) -> Dict[str, Any]:
    """Inspect cropbox vs mediabox to detect independent four-way (top/bottom/left/right) visual crops."""
    rect = getattr(page, "rect", None)
    page_h = float(getattr(rect, "height", 800.0) or 800.0)
    info: Dict[str, Any] = {
        "is_cropped": False,
        "crop_top": False,
        "crop_bottom": False,
        "crop_left": False,
        "crop_right": False,
        "orig_h": page_h,
        "crop_y0_offset": 0.0,
    }
    try:
        cb = getattr(page, "cropbox", None)
        mb = getattr(page, "mediabox", None)
        if cb is not None and mb is not None:
            crop_left = (float(cb.x0) - float(mb.x0)) > 3.0
            crop_right = (float(mb.x1) - float(cb.x1)) > 3.0
            crop_top = (float(cb.y0) - float(mb.y0)) > 3.0
            crop_bottom = (float(mb.y1) - float(cb.y1)) > 3.0
            orig_h = float(mb.height) if float(mb.height) > 0.0 else page_h
            info.update({
                "is_cropped": bool(crop_left or crop_right or crop_top or crop_bottom),
                "crop_top": crop_top,
                "crop_bottom": crop_bottom,
                "crop_left": crop_left,
                "crop_right": crop_right,
                "orig_h": orig_h,
                "crop_y0_offset": max(0.0, float(cb.y0) - float(mb.y0)),
            })
    except Exception:
        pass
    return info


def build_document_profile(doc: fitz.Document) -> dict:
    """
    毫秒級全書特徵探勘：
    1. 統計正文基準字級 (body_size / raw_body_size)、主字體 (body_font) 與動態階層標記 (has_part_level)
    2. 結合 PDF 原生書籤 (doc.get_toc()) 與目錄頁解析 (toc_parser) 建立全書標題索引
    """
    font_counter = Counter()
    size_counter = Counter()
    raw_size_counter = Counter()
    toc_index = {}
    is_native_toc = False
    has_part_level = False

    # 1A. 優先提取 PDF 內建書籤 (若有內建書籤，準確率 100% 且耗時 0ms)
    try:
        raw_toc = getattr(doc, "get_toc", lambda: [])()
    except Exception:
        raw_toc = []

    if raw_toc:
        for item in raw_toc:
            if len(item) >= 3:
                level, title, page_num = item[0], item[1], item[2]
                title_str = str(title).strip()
                if _is_part_heading_candidate(title_str):
                    has_part_level = True
                norm_t = _normalize_title(title_str)
                if norm_t:
                    toc_index[norm_t] = {"level": max(1, min(int(level), 4)), "page": int(page_num)}
        if toc_index:
            is_native_toc = True

    # 2. 抽樣前 35 頁統計「正文基準字體、字級」並偵測全書是否存在「篇」層級
    sample_indices = range(min(len(doc), 35))
    for p_idx in sample_indices:
        try:
            page = doc[p_idx]
            page_h = float(getattr(getattr(page, "rect", None), "height", 800.0) or 800.0)
            page_w = float(getattr(getattr(page, "rect", None), "width", 595.0) or 595.0)
            crop_top = bool(_get_page_crop_info(page).get("crop_top", False))
            page_dict = getattr(page, "get_text")("dict")
        except Exception:
            continue
        for b in page_dict.get("blocks", []):
            if b.get("type") != 0:
                continue
            bb = b.get("bbox", [0, 0, 0, 0])
            in_header_band = (not crop_top) and len(bb) >= 4 and float(bb[3]) <= page_h * 0.13
            for line in b.get("lines", []):
                line_text_parts = []
                line_max_sz = 0.0
                for span in line.get("spans", []):
                    raw_txt = span.get("text", "")
                    txt = raw_txt.strip()
                    if txt:
                        line_text_parts.append(raw_txt)
                    line_max_sz = max(line_max_sz, float(span.get("size", 0.0) or 0.0))
                    if len(txt) >= 5:  # 以長句統計正文特徵
                        raw_sz = float(span.get("size", 10.5) or 10.5)
                        sz = round(raw_sz * 2) / 2
                        fn = (span.get("font") or "").split("+", 1)[-1].lower()
                        size_counter[sz] += len(txt)
                        raw_size_counter[round(raw_sz, 2)] += len(txt)
                        font_counter[fn] += len(txt)
                if not has_part_level and line_text_parts and (
                    not in_header_band or (line_max_sz >= 12.5 and not is_page_header(b, page_h, page_w))
                ):
                    line_txt = "".join(line_text_parts).strip()
                    if _is_part_heading_candidate(line_txt):
                        has_part_level = True

    # 1B. 若無內建書籤，呼叫專案既有的 toc_parser 解析目錄頁（跨頁合併以統一 has_part_level）
    if not toc_index and find_toc_pages_vector and parse_toc_entries_from_blocks_vector and build_toc_index:
        try:
            toc_start, toc_end = find_toc_pages_vector(doc)
            if toc_start is not None:
                all_toc_blocks = []
                for p_idx in range(toc_start, (toc_end or toc_start) + 1):
                    blocks = getattr(doc[p_idx], "get_text")("dict").get("blocks", [])
                    all_toc_blocks.extend(blocks)
                if all_toc_blocks:
                    toc_entries = parse_toc_entries_from_blocks_vector(
                        all_toc_blocks,
                        has_part_level=True if has_part_level else None,
                    )
                    if toc_entries:
                        if any(
                            _PART_DETECT_RE.match(str(e.get("raw", "")).strip())
                            or _PART_DETECT_RE.match(str(e.get("title", "")).strip())
                            for e in toc_entries
                        ):
                            has_part_level = True
                        parsed_idx = build_toc_index(toc_entries)
                        if parsed_idx:
                            toc_index = parsed_idx
        except Exception:
            pass

    body_size = size_counter.most_common(1)[0][0] if size_counter else 10.5
    raw_body_size = raw_size_counter.most_common(1)[0][0] if raw_size_counter else body_size
    body_font = font_counter.most_common(1)[0][0] if font_counter else ""

    return {
        "body_size": body_size,
        "raw_body_size": raw_body_size,
        "body_font": body_font,
        "toc_index": toc_index,
        "is_native_toc": is_native_toc,
        "has_part_level": has_part_level,
    }


def _match_toc_heading(text: str, page_num: int, toc_index: dict, offset_holder: list) -> int:
    """
    將候選標題文字與 TOC 索引表做匹配，支援動態頁碼偏移量校準。
    offset_holder: [calibrated_offset] (None or int)
    """
    if not toc_index:
        return 0
    norm_t = _normalize_title(text)
    if not norm_t or len(norm_t) < 2:
        return 0

    # 1. 精確匹配
    if norm_t in toc_index:
        entry = toc_index[norm_t]
        expected_p = entry.get("page", 0)
        lvl = entry.get("level", 2)

        if offset_holder[0] is not None:
            if abs((expected_p + offset_holder[0]) - page_num) <= 3:
                return lvl
        else:
            if abs(expected_p - page_num) <= 2:
                offset_holder[0] = 0
                return lvl
            elif page_num >= expected_p:
                offset_holder[0] = page_num - expected_p
                return lvl

    # 2. Fuzzy 匹配 (針對標題有微小空白或符號差異)
    for toc_title, entry in toc_index.items():
        expected_p = entry.get("page", 0)
        lvl = entry.get("level", 2)
        if offset_holder[0] is not None:
            if abs((expected_p + offset_holder[0]) - page_num) > 3:
                continue
        elif abs(expected_p - page_num) > 3 and page_num < expected_p:
            continue

        sim = _simple_similarity(norm_t, toc_title)
        if sim >= 0.82:
            if offset_holder[0] is None and page_num >= expected_p:
                offset_holder[0] = page_num - expected_p
            return lvl

    return 0


def _table_to_markdown_and_notes(
    table,
    page_footnotes: list,
    page_num: int,
    page: Any = None,
) -> Tuple[str, List[str]]:
    """
    Convert a PyMuPDF Table object to (table_markup, trailing_note_paragraphs).
    - Preserves genuine cell superscripts/subscripts via page span geometry when available.
    - Detaches trailing empty rows and table-note rows ('注：...', etc.) out of the table.
    - Emits semantic HTML <table> with rowspan/colspan when merged cells exist,
      and standard GFM Pipe Table otherwise.
    """
    try:
        rows = table.extract()  # list[list[str|None]]
    except Exception:
        return "", []
    if not rows:
        return "", []

    # Resolve live PyMuPDF page safely (table.page may be a weakref)
    resolved_page = page
    if resolved_page is None:
        try:
            resolved_page = getattr(table, "page", None)
        except ReferenceError:
            resolved_page = None

    # Enrich cell text with superscript/subscript markup when geometry is available
    enriched_rows = rows
    t_rows = getattr(table, "rows", None)
    if (
        resolved_page is not None
        and extract_cell_text_with_scripts is not None
        and t_rows
        and len(t_rows) == len(rows)
    ):
        enriched_rows = []
        for r_idx, row in enumerate(rows):
            tr_cells = getattr(t_rows[r_idx], "cells", None)
            new_row = []
            for c_idx, cell_val in enumerate(row):
                box = tr_cells[c_idx] if (tr_cells and c_idx < len(tr_cells)) else None
                if box is not None and cell_val is not None:
                    new_row.append(
                        extract_cell_text_with_scripts(
                            resolved_page, box, fallback_text=str(cell_val)
                        )
                    )
                else:
                    new_row.append(cell_val)
            enriched_rows.append(new_row)

    if normalize_pymupdf_table_rows is not None:
        cleaned_rows = normalize_pymupdf_table_rows(enriched_rows, table_obj=table)
    else:
        cleaned_rows = [
            [
                clean_table_cell_text(c) if clean_table_cell_text is not None else (c or "").replace("\n", " ").strip()
                for c in row
            ]
            for row in enriched_rows
        ]

    note_paragraphs: List[str] = []
    if split_trailing_table_notes is not None:
        cleaned_rows, note_paragraphs = split_trailing_table_notes(cleaned_rows, table_obj=table)

    if not cleaned_rows:
        return "", [np_txt for np_txt in note_paragraphs if np_txt.strip()]

    # Preserve superscripts inside table cells and detached table notes in-place
    # (never extract or pair table superscripts / table notes as page-bottom footnotes)
    fn_rows = cleaned_rows
    fn_notes = [np_txt for np_txt in note_paragraphs if np_txt.strip()]

    if build_table_span_grid is not None and render_span_grid_to_html is not None:
        span_grid, has_merges = build_table_span_grid(fn_rows, table_obj=table)
        if has_merges:
            return render_span_grid_to_html(span_grid), fn_notes

    md_rows = []
    for r_idx, row in enumerate(fn_rows):
        cells = [cell_text.replace("|", "\\|") for cell_text in row]
        md_rows.append("| " + " | ".join(cells) + " |")
        if r_idx == 0:
            md_rows.append("|" + "|".join([" --- " for _ in cells]) + "|")

    return "\n".join(md_rows), fn_notes


def _table_to_markdown(table, page_footnotes: list, page_num: int, page: Any = None) -> str:
    """Convert a PyMuPDF Table object to Markdown/HTML table string plus detached trailing notes."""
    tbl_md, note_paragraphs = _table_to_markdown_and_notes(
        table, page_footnotes, page_num, page=page
    )
    if tbl_md and note_paragraphs:
        return tbl_md + "\n\n" + "\n\n".join(note_paragraphs)
    return tbl_md or "\n\n".join(note_paragraphs)

def clean_span_duplicates(spans):
    """Filter out duplicate spans caused by PDF shadow/fake-bold text rendering."""
    clean = []
    seen = set()
    for s in spans:
        txt = s.get('text', '')
        if not txt:
            continue
        bbox = tuple(round(v, 1) for v in s.get('bbox', [0, 0, 0, 0]))
        key = (bbox, txt)
        if key not in seen:
            seen.add(key)
            clean.append(s)
    return clean

def _normalize_symbol_font_spans(spans: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Map single alphabet letters in sequence symbol fonts (e.g. RopeSequenceNumber)
    to standard Unicode circled numbers ①..⑩ without breaking text flow."""
    for s in spans:
        font_name = (s.get("font") or "").lower()
        if any(kw in font_name for kw in ("ropesequencenumber", "sequencenumber", "circlednumber")):
            txt = s.get("text", "")
            if len(txt) == 1 and ('a' <= txt <= 'j' or 'A' <= txt <= 'J'):
                num = ord(txt.lower()) - ord('a') + 1
                s["text"] = chr(0x2460 + num - 1)
    return spans

def is_page_header(block, page_h, page_w):
    bbox = block.get('bbox', [0, 0, 0, 0])
    w = bbox[2] - bbox[0]
    # Side margin running header / edge cut label (narrow vertical text in extreme outer margins)
    if (bbox[0] > page_w * 0.88 or bbox[2] < page_w * 0.12) and w < 25:
        return True

    # Headers are strictly in top 13% of the page
    if bbox[3] > page_h * 0.13:
        return False
    
    text = "".join(s['text'] for l in block.get('lines', []) for s in l.get('spans', [])).strip()
    if not text:
        return False
        
    for pat in _PAGE_HEADER_PATTERNS:
        if pat.search(text):
            return True
    # If text is very short single page number or header text in extreme top margin
    if bbox[1] < page_h * 0.11 and (_HEADER_DIGITS_RE.match(text) or len(text) <= 30 and '/' in text):
        return True
    return False

def is_page_footer(block, page_h):
    bbox = block.get('bbox', [0, 0, 0, 0])
    # Footers are strictly in bottom 10%
    if bbox[1] < page_h * 0.90:
        return False
    text = "".join(s['text'] for l in block.get('lines', []) for s in l.get('spans', [])).strip()
    # Solitary page numbers
    if _FOOTER_PAGE_NUM_RE.match(text):
        return True
    return False


_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")


def _pymupdf_line_core_y_bounds(line: Dict[str, Any], fallback_bbox: Sequence[float]) -> Tuple[float, float]:
    """Return main-baseline (y0, y1) for a PyMuPDF line dict, excluding scripts and displaced outliers."""
    fb_y0 = float(fallback_bbox[1]) if len(fallback_bbox) >= 4 else 0.0
    fb_y1 = float(fallback_bbox[3]) if len(fallback_bbox) >= 4 else fb_y0
    lb = line.get("bbox")
    ln_y0 = float(lb[1]) if (lb and len(lb) >= 4) else fb_y0
    ln_y1 = float(lb[3]) if (lb and len(lb) >= 4) else fb_y1

    spans = [
        s for s in line.get("spans", [])
        if (s.get("text") or "").strip() and s.get("bbox") and len(s["bbox"]) >= 4
    ]
    if not spans:
        return (ln_y0, ln_y1)

    max_sz = max(float(s.get("size") or 0.0) for s in spans)
    if max_sz > 0.0:
        main_spans = [s for s in spans if float(s.get("size") or 0.0) >= max_sz * 0.90]
        if main_spans:
            spans = main_spans

    if len(spans) == 1:
        sb = spans[0]["bbox"]
        return (float(sb[1]), float(sb[3]))

    y0s = [float(s["bbox"][1]) for s in spans]
    y1s = [float(s["bbox"][3]) for s in spans]
    tol = max(2.0, max_sz * 0.25)
    if (max(y0s) - min(y0s)) <= tol and (max(y1s) - min(y1s)) <= tol:
        return (min(y0s), max(y1s))

    def _wmed(pairs: List[Tuple[float, int]]) -> float:
        ordered = sorted(pairs, key=lambda item: item[0])
        half = sum(w for _, w in ordered) * 0.5
        acc = 0.0
        for val, w in ordered:
            acc += w
            if acc > half:
                return val
        return ordered[-1][0]

    med_y0 = _wmed([(float(s["bbox"][1]), max(1, len((s.get("text") or "").strip()))) for s in spans])
    med_y1 = _wmed([(float(s["bbox"][3]), max(1, len((s.get("text") or "").strip()))) for s in spans])
    inliers = [
        s for s in spans
        if abs(float(s["bbox"][1]) - med_y0) <= tol and abs(float(s["bbox"][3]) - med_y1) <= tol
    ]
    if inliers:
        return (min(float(s["bbox"][1]) for s in inliers), max(float(s["bbox"][3]) for s in inliers))
    return (med_y0, med_y1)


def _block_first_line_core_y0(block: Dict[str, Any]) -> float:
    """
    Return the top reading-order Y anchor for a block or interleaved flow item.
    For text blocks, uses the first line's main-baseline span y0 so multi-line
    block height and raised superscripts do not invert reading order.
    """
    bbox = block.get("bbox", [0, 0, 0, 0])
    fallback_y0 = float(bbox[1]) if len(bbox) >= 4 else 0.0
    lines = block.get("lines")
    if lines is None and isinstance(block.get("data"), dict):
        lines = block["data"].get("lines")
    if not lines:
        return fallback_y0
    return _pymupdf_line_core_y_bounds(lines[0], bbox)[0]


def _block_last_line_core_y1(block: Dict[str, Any]) -> float:
    """Return the last line's main-baseline span y1 so lowered subscripts do not distort gap checks."""
    bbox = block.get("bbox", [0, 0, 0, 0])
    fallback_y1 = float(bbox[3]) if len(bbox) >= 4 else 0.0
    lines = block.get("lines")
    if lines is None and isinstance(block.get("data"), dict):
        lines = block["data"].get("lines")
    if not lines:
        return fallback_y1
    return _pymupdf_line_core_y_bounds(lines[-1], bbox)[1]


def _block_first_line_x0(block: Dict[str, Any]) -> float:
    """Return first non-empty line's x0 so multi-line wrapped tails extending left do not invert row sorting."""
    bbox = block.get("bbox", [0, 0, 0, 0])
    fallback_x0 = float(bbox[0]) if len(bbox) >= 1 else 0.0
    lines = block.get("lines")
    if lines is None and isinstance(block.get("data"), dict):
        lines = block["data"].get("lines")
    if not lines:
        return fallback_x0
    for ln in lines:
        ln_txt = "".join(s.get("text", "") for s in ln.get("spans", [])).strip()
        if ln_txt:
            lb = ln.get("bbox")
            if lb and len(lb) >= 1:
                return float(lb[0])
            break
    return fallback_x0


def _sort_blocks_by_row_and_x(blocks: List[Dict[str, Any]], y_tol: float = 5.0) -> List[Dict[str, Any]]:
    """Cluster blocks into horizontal bands within y_tol (by top baseline anchor) and sort left-to-right."""
    if len(blocks) <= 1:
        return list(blocks)
    y_keys = {id(b): _block_first_line_core_y0(b) for b in blocks}
    x_keys = {id(b): _block_first_line_x0(b) for b in blocks}
    by_y = sorted(
        blocks,
        key=lambda b: (
            y_keys[id(b)],
            x_keys[id(b)],
        ),
    )
    rows: List[List[Dict[str, Any]]] = []
    row_anchors: List[float] = []
    for b in by_y:
        yk = y_keys[id(b)]
        if rows and abs(yk - row_anchors[-1]) <= y_tol:
            rows[-1].append(b)
        else:
            rows.append([b])
            row_anchors.append(yk)
    ordered: List[Dict[str, Any]] = []
    for r in rows:
        r.sort(key=lambda b: x_keys[id(b)])
        ordered.extend(r)
    return ordered


def _extract_primary_font_key(lines: List[Dict[str, Any]], default_size: float = 10.5) -> Tuple[str, str, float]:
    """Return (font_key, clean_font_name, rounded_size) prioritizing CJK spans by character count."""
    best_cjk_fn = ""
    best_cjk_size = default_size
    best_cjk_len = -1
    best_any_fn = ""
    best_any_size = default_size
    best_any_len = -1
    for ln in lines:
        for sp in ln.get("spans", []):
            txt = (sp.get("text") or "").strip()
            raw_fn = (sp.get("font") or "").split("+", 1)[-1].strip()
            if not raw_fn or not txt:
                continue
            sz = round(float(sp.get("size", default_size) or default_size) * 2) / 2
            cjk_len = len(_CJK_CHAR_RE.findall(txt))
            if cjk_len > best_cjk_len:
                best_cjk_len = cjk_len
                best_cjk_fn = raw_fn
                best_cjk_size = sz
            if len(txt) > best_any_len:
                best_any_len = len(txt)
                best_any_fn = raw_fn
                best_any_size = sz
    chosen_fn = best_cjk_fn if best_cjk_len > 0 else best_any_fn
    chosen_sz = best_cjk_size if best_cjk_len > 0 else best_any_size
    if not chosen_fn:
        return "", "", default_size
    return f"{chosen_fn} ({chosen_sz}pt)", chosen_fn, chosen_sz


def _lookup_block_font_mapping(
    lines: List[Dict[str, Any]],
    font_role_map: Optional[Dict[str, Any]],
    is_toc_line: bool = False,
) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """Lookup (role, docx_style, mapped_by) prioritizing CJK spans over leading ASCII digits."""
    if not font_role_map or is_toc_line:
        return None, None, None
    ordered_spans = []
    for idx_l, _line in enumerate(lines):
        for idx_s, _span in enumerate(_line.get("spans", [])):
            txt = (_span.get("text") or "").strip()
            has_cjk = 1 if _CJK_CHAR_RE.search(txt) else 0
            ordered_spans.append((has_cjk, len(txt), -idx_l, -idx_s, _span))
    ordered_spans.sort(key=lambda item: (item[0], item[1], item[2], item[3]), reverse=True)

    for _, _, _, _, _span in ordered_spans:
        _raw_fn = (_span.get("font") or "").split("+", 1)[-1]
        if not _raw_fn:
            continue
        _size = round(_span.get("size", 0) * 2) / 2
        _candidates = [
            f"{_raw_fn} ({_size}pt)",
            f"{_raw_fn} ({_size:.1f}pt)",
            f"{_raw_fn}_{_size}",
            _raw_fn,
        ]
        for _cand in _candidates:
            if _cand in font_role_map:
                _entry = font_role_map[_cand]
                _role = _entry.get("role")
                _style = _entry.get("docx_style")
                _mapped_by = _entry.get("mapped_by")
                if _role or _style:
                    return _role, _style, _mapped_by
    return None, None, None


def _map_ai_review_to_font_suggestion(
    review: Dict[str, Any],
    style_mapping: Dict[str, str],
    sample_text: str,
) -> Optional[Dict[str, Any]]:
    """Convert a review_uncertain_layout decision into a persistable fonts.json suggestion."""
    role = review.get("role")
    level = review.get("level")
    ui_role: Optional[str] = None
    docx_style: Optional[str] = None
    if role == "heading":
        lvl = level if level in (1, 2, 3, 4) else 2
        ui_role = f"H{lvl}"
        docx_style = style_mapping.get(f"h{lvl}") or f"heading {lvl}"
    elif role == "quote":
        ui_role = "楷體"
        docx_style = style_mapping.get("kaiti") or None
    elif role == "caption":
        ui_role = "圖說"
        docx_style = style_mapping.get("image_caption") or None
    elif role == "body":
        ui_role = "正文"
        docx_style = style_mapping.get("body") or "Normal"
    if not ui_role:
        return None
    return {
        "role": ui_role,
        "docx_style": docx_style,
        "confidence": review.get("confidence"),
        "reason": review.get("reason", ""),
        "sample": sample_text[:60],
        "mapped_by": "ai_layout",
    }


def _parse_retained_ai_font_entry(fval: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    role_upper = str(fval.get("role") or "").upper()
    role_map = {
        "H1": ("heading", 1),
        "H2": ("heading", 2),
        "H3": ("heading", 3),
        "H4": ("heading", 4),
        "楷體": ("quote", None),
        "楷体": ("quote", None),
        "KAITI": ("quote", None),
        "QUOTE": ("quote", None),
        "正文": ("body", None),
        "內文": ("body", None),
        "BODY": ("body", None),
    }
    if role_upper not in role_map:
        return None
    role_name, level_val = role_map[role_upper]
    return {
        "role": role_name,
        "level": level_val,
        "confidence": fval.get("confidence", 0.85),
        "reason": fval.get("reason", "retained_ai_layout"),
        "source": "gemma",
    }


def _build_ai_font_decision_cache(font_role_map: Optional[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    cache: Dict[str, Dict[str, Any]] = {}
    if not font_role_map:
        return cache
    for fk, fval in font_role_map.items():
        if isinstance(fval, dict) and fval.get("mapped_by") == "ai_layout":
            parsed = _parse_retained_ai_font_entry(fval)
            if parsed is not None:
                cache[fk] = parsed
    return cache


def _init_layout_audit_data(
    pdf_name: str,
    total_pages: int,
    style_mapping: Dict[str, str],
    retained_font_suggestions: Dict[str, Dict[str, Any]],
    doc_profile: Dict[str, Any],
) -> Dict[str, Any]:
    body_size = doc_profile.get("body_size", 10.5)
    body_font = doc_profile.get("body_font", "")
    toc_index = doc_profile.get("toc_index", {})
    model_avail = gemma_available(DEFAULT_GEMMA_MODEL)
    if not model_avail:
        print(f"[WARN] 本機未安裝 {DEFAULT_GEMMA_MODEL}，標題與斷行使用確定性判定。", flush=True)
    return {
        "pdf_name": pdf_name,
        "total_pages": total_pages,
        "headers_removed": 0,
        "footers_removed": 0,
        "headings_detected": [],
        "footnotes_matched": 0,
        "footnotes_fallback": 0,
        "footnotes_detail": [],
        "paragraphs_reflowed": 0,
        "ai_layout": {
            "model": DEFAULT_GEMMA_MODEL,
            "model_available": model_avail,
            "confirmed_style_mapping": dict(style_mapping),
            "retained_font_suggestions": retained_font_suggestions,
            "decisions": [],
        },
        "doc_profile": {
            "body_size": body_size,
            "body_font": body_font,
            "toc_entries": len(toc_index),
            "is_native_toc": doc_profile.get("is_native_toc", False),
            "has_part_level": bool(doc_profile.get("has_part_level", False)),
        },
    }


def _block_overlaps_any_table(bbox_list: List[Any], block_bbox: Sequence[float]) -> bool:
    """Return True if block_bbox overlaps the union of known table regions by >30%."""
    if not bbox_list:
        return False
    b = fitz.Rect(block_bbox)
    b_area = max(b.width * b.height, 1.0)
    if rect_union_intersection_area is not None:
        b_coords = (float(b.x0), float(b.y0), float(b.x1), float(b.y1))
        tr_coords = [(float(tr.x0), float(tr.y0), float(tr.x1), float(tr.y1)) for tr in bbox_list]
        return rect_union_intersection_area(b_coords, tr_coords) / b_area > 0.30
    for tr in bbox_list:
        inter = b & tr
        if inter.is_empty:
            continue
        if (inter.width * inter.height) / b_area > 0.30:
            return True
    return False


def _table_overlaps_any_table(bbox_list: List[Any], table_bbox: Sequence[float]) -> bool:
    """Bidirectional union overlap check between a candidate table and already accepted table bboxes."""
    if _block_overlaps_any_table(bbox_list, table_bbox):
        return True
    if not bbox_list or rect_union_intersection_area is None:
        return False
    cand_rect = fitz.Rect(table_bbox)
    cand_coords = (float(cand_rect.x0), float(cand_rect.y0), float(cand_rect.x1), float(cand_rect.y1))
    for tr in bbox_list:
        tr_area = max(tr.width * tr.height, 1.0)
        tr_coords = (float(tr.x0), float(tr.y0), float(tr.x1), float(tr.y1))
        if rect_union_intersection_area(tr_coords, [cand_coords]) / tr_area > 0.30:
            return True
    return False


def _detect_three_line_tables(page: Any, blocks: List[Dict[str, Any]], table_bboxes: List[Any]) -> List[Any]:
    reconstructed_tables: List[Any] = []
    if extract_reconstructed_tables_from_page is None:
        return reconstructed_tables
    bordered_coords = [
        (float(r.x0), float(r.y0), float(r.x1), float(r.y1))
        for r in table_bboxes
    ]
    try:
        three_line_list = extract_reconstructed_tables_from_page(
            page, blocks=blocks, bordered_bboxes=bordered_coords
        )
    except Exception:
        return reconstructed_tables
    for rtbl in three_line_list:
        if not _table_overlaps_any_table(table_bboxes, rtbl.bbox):
            reconstructed_tables.append(rtbl)
            table_bboxes.append(fitz.Rect(rtbl.bbox))
    return reconstructed_tables


def _is_valid_bordered_table(t: Any, page_w: float, page_h: float) -> bool:
    if is_valid_pymupdf_table is None:
        return True
    try:
        cells = t.extract()
    except Exception:
        cells = []
    return bool(is_valid_pymupdf_table(cells, t.bbox, page_w, page_h))


def _detect_bordered_page_tables(page: Any, page_w: float, page_h: float, table_bboxes: List[Any]) -> List[Any]:
    page_tables: List[Any] = []
    try:
        tabs = (
            find_bordered_pymupdf_tables(page)
            if find_bordered_pymupdf_tables is not None
            else page.find_tables()
        )
    except Exception:
        return page_tables
    if not (tabs and tabs.tables):
        return page_tables
    for t in tabs.tables:
        if _table_overlaps_any_table(table_bboxes, t.bbox):
            continue
        if _is_valid_bordered_table(t, page_w, page_h):
            page_tables.append(t)
            table_bboxes.append(fitz.Rect(t.bbox))
    return page_tables


def _clean_block_spans_and_extract_text(block: Dict[str, Any]) -> str:
    for line in block.get("lines", []):
        cleaned_spans = clean_span_duplicates(line.get("spans", []))
        normalized_spans = _normalize_symbol_font_spans(cleaned_spans)
        # Collapse cross-span \x08{2,} runs -> '...' before stripping control characters
        idx = 0
        while idx < len(normalized_spans):
            sp = normalized_spans[idx]
            txt = sp.get("text", "")
            if txt and txt.endswith("\x08") and idx + 1 < len(normalized_spans):
                nxt_txt = normalized_spans[idx + 1].get("text", "")
                if nxt_txt.startswith("\x08"):
                    # Merge trailing \x08 run from current span and leading \x08 run from following spans
                    trail_count = len(txt) - len(txt.rstrip("\x08"))
                    j = idx + 1
                    lead_count = 0
                    while j < len(normalized_spans):
                        nt = normalized_spans[j].get("text", "")
                        if nt and all(ch == "\x08" for ch in nt):
                            lead_count += len(nt)
                            normalized_spans[j]["text"] = ""
                            j += 1
                        elif nt.startswith("\x08"):
                            l_run = len(nt) - len(nt.lstrip("\x08"))
                            lead_count += l_run
                            normalized_spans[j]["text"] = nt[l_run:]
                            break
                        else:
                            break
                    if trail_count + lead_count >= 2:
                        sp["text"] = txt[: len(txt) - trail_count] + "..."
            sp["text"] = _clean_control_chars(sp.get("text", ""))
            idx += 1
        line["spans"] = [s for s in normalized_spans if s.get("text", "")]
    return "".join(s.get("text", "") for l in block.get("lines", []) for s in l.get("spans", [])).strip()


def _estimate_body_column_x_bounds(
    blocks: List[Dict[str, Any]],
    page_w: float,
    page_h: float = 0.0,
    is_cropped: bool = False,
) -> Optional[Tuple[float, float]]:
    """Estimate horizontal bounds [col_x0, col_x1] of main prose lines to protect column-interior narrow blocks."""
    x0s: List[float] = []
    x1s: List[float] = []
    for b in blocks:
        if b.get("type") != 0:
            continue
        bb = b.get("bbox", [0, 0, 0, 0])
        if len(bb) < 4:
            continue
        if is_cropped and page_h > 0.0:
            cy = (float(bb[1]) + float(bb[3])) * 0.5
            cx = (float(bb[0]) + float(bb[2])) * 0.5
            if cy < 0.0 or cy > page_h or cx < 0.0 or cx > page_w:
                continue
        if (float(bb[2]) - float(bb[0])) >= page_w * 0.30:
            x0s.append(float(bb[0]))
            x1s.append(float(bb[2]))
    if not x0s:
        return None
    return (min(x0s), max(x1s))


def _is_outer_side_margin_block(
    bbox: Sequence[float],
    page_w: float,
    col_bounds: Optional[Tuple[float, float]] = None,
    crop_left: bool = False,
    crop_right: bool = False,
) -> bool:
    """Return True only when a narrow (<25pt) block lies outside the main text column on an uncropped side."""
    x0, x1 = float(bbox[0]), float(bbox[2])
    if (x1 - x0) >= 25.0:
        return False
    if col_bounds is not None:
        col_x0, col_x1 = col_bounds
        if x1 >= col_x0 - 5.0 and x0 <= col_x1 + 5.0:
            return False
        if (not crop_left and x1 < col_x0 - 6.0) or (not crop_right and x0 > col_x1 + 6.0):
            return True
        return False
    if (not crop_left and x1 < page_w * 0.12) or (not crop_right and x0 > page_w * 0.88):
        return True
    return False


def _detect_footnote_separator_y(
    page: Any,
    blocks: List[Dict[str, Any]],
    col_bounds: Optional[Tuple[float, float]],
    page_w: float,
    page_h: float,
    table_bboxes: List[Any],
    raw_body_size: float,
    locked_family: Optional[str] = None,
) -> Optional[float]:
    """Detect the topmost left-aligned vector footnote separator rule on the page (safe across crops)."""
    try:
        drawings = page.get_drawings()
    except Exception:
        return None
    if not drawings:
        return None

    col_x0 = col_bounds[0] if col_bounds is not None else 0.0
    img_rects = [
        b.get("bbox", [0, 0, 0, 0]) for b in blocks if b.get("type") == 1 and len(b.get("bbox", [])) >= 4
    ]
    candidates: List[float] = []

    for d in drawings:
        rect = d.get("rect")
        if rect is None:
            continue
        rx0, ry0, rx1, ry1 = float(rect.x0), float(rect.y0), float(rect.x1), float(rect.y1)
        rw = rx1 - rx0
        rh = ry1 - ry0
        if rh > 4.0 or rw < 25.0 or rw > page_w * 0.58:
            continue
        if ry0 < page_h * 0.18 or ry0 > page_h * 0.96:
            continue
        if rx1 > page_w + 5.0 or rx0 < -5.0:
            continue
        if col_bounds is not None:
            if not (col_x0 - 15.0 <= rx0 <= col_x0 + 45.0):
                continue
        elif rx0 > page_w * 0.45:
            continue
        if any(float(tb[1]) - 6.0 <= ry0 <= float(tb[3]) + 6.0 for tb in table_bboxes):
            continue
        if any(
            float(ib[1]) - 4.0 <= ry0 <= float(ib[3]) + 4.0 and rx0 >= float(ib[0]) - 5.0 and rx1 <= float(ib[2]) + 5.0
            for ib in img_rects
        ):
            continue

        has_text_above = False
        has_small_text_below = False
        for b in blocks:
            if b.get("type") != 0:
                continue
            bb = b.get("bbox", [0, 0, 0, 0])
            if col_bounds is not None and (float(bb[2]) < col_bounds[0] - 6.0 or float(bb[0]) > col_bounds[1] + 6.0):
                continue
            if float(bb[3]) <= ry0 + 4.0:
                has_text_above = True
            elif float(bb[1]) >= ry0 - 4.0:
                szs = [
                    float(s.get("size") or 0.0)
                    for l in b.get("lines", [])
                    for s in l.get("spans", [])
                    if (s.get("text") or "").strip()
                ]
                if szs:
                    avg_sz = sum(szs) / len(szs)
                    if avg_sz <= raw_body_size - 0.95:
                        has_small_text_below = True
                    elif avg_sz <= raw_body_size + 0.5 and min(szs) <= raw_body_size - 0.95:
                        b_txt = "".join(
                            s.get("text", "") for l in b.get("lines", []) for s in l.get("spans", [])
                        ).strip()
                        if b_txt and _block_starts_with_locked_marker(b, b_txt, locked_family, raw_body_size):
                            has_small_text_below = True
        if has_text_above and has_small_text_below:
            candidates.append(ry0)

    return min(candidates) if candidates else None


_TABLE_NOTE_PREFIX_RE = re.compile(
    r'^(?:注\s*[：:]|表注\s*[：:]|附注\s*[：:]|说明\s*[：:]|說明\s*[：:]|资料来源\s*[：:]|資料來源\s*[：:]|[\u2460-\u24ff]|[\[［〔【]\s*\d+\s*[\]］〕】]|\(\s*\d+\s*\))'
)


def _find_trailing_table_note_block_ids(
    blocks: List[Dict[str, Any]],
    table_bboxes: List[Any],
    raw_body_size: float,
    fn_rule_y: Optional[float] = None,
) -> Set[int]:
    """Identify table-note blocks situated immediately beneath table borders so their markers stay in-place."""
    if not table_bboxes or not blocks:
        return set()
    note_ids: Set[int] = set()
    sorted_text_blocks = sorted(
        [b for b in blocks if b.get("type") == 0],
        key=lambda b: float(b.get("bbox", [0, 0, 0, 0])[1]),
    )
    anchor_boxes: List[Tuple[float, float, float, float]] = [
        (float(tb[0]), float(tb[1]), float(tb[2]), float(tb[3])) for tb in table_bboxes
    ]
    for b in sorted_text_blocks:
        bx0, by0, bx1, by1 = [float(v) for v in b.get("bbox", [0, 0, 0, 0])[:4]]
        if _block_overlaps_any_table(table_bboxes, (bx0, by0, bx1, by1)):
            continue
        if fn_rule_y is not None and by0 >= fn_rule_y - 4.0:
            continue
        txt = "".join(s.get("text", "") for l in b.get("lines", []) for s in l.get("spans", [])).strip()
        if not txt or _FIG_CAPTION_PREFIX_RE.match(txt) or _is_standard_regex_heading_text(txt):
            continue
        weighted_sz_sum = 0.0
        char_len_sum = 0
        for l in b.get("lines", []):
            for s in l.get("spans", []):
                st = (s.get("text") or "").strip()
                if st:
                    weighted_sz_sum += float(s.get("size") or 0.0) * len(st)
                    char_len_sum += len(st)
        if char_len_sum <= 0:
            continue
        avg_sz = weighted_sz_sum / char_len_sum
        is_small = avg_sz <= raw_body_size - 0.9
        is_note_prefix = bool(_TABLE_NOTE_PREFIX_RE.match(txt))
        if not (is_small or is_note_prefix):
            continue
        for a_idx, (ax0, ay0, ax1, ay1) in enumerate(anchor_boxes):
            if not _x_intervals_overlap(ax0 - 15.0, ax1 + 15.0, bx0, bx1, tol=0.0):
                continue
            gap = by0 - ay1
            max_gap = max(24.0, raw_body_size * 2.4) if a_idx < len(table_bboxes) else max(12.0, raw_body_size * 1.2)
            if -4.0 <= gap <= max_gap:
                note_ids.add(id(b))
                anchor_boxes.append((bx0, by0, bx1, by1))
                break
    return note_ids


def _block_starts_with_locked_marker(
    block: Dict[str, Any],
    block_text: str,
    locked_family: Optional[str],
    raw_body_size: float,
) -> bool:
    """Return True if block starts with a footnote marker belonging to `locked_family` (or any marker if unlocked)."""
    m = _STARTS_WITH_FN_MARKER_RE.match(block_text)
    if locked_family is None:
        return bool(m) and not _H3_DECIMAL_RE.match(block_text) and not _H2_DECIMAL_RE.match(block_text)
    if m:
        m_txt = m.group(1).strip()
        if get_footnote_marker_family(m_txt) == locked_family:
            return True
    if locked_family == "superscript":
        spans = [
            s for l in block.get("lines", []) for s in l.get("spans", [])
            if (s.get("text") or "").strip()
        ]
        if spans:
            first_txt = str(spans[0].get("text") or "").strip()
            first_sz = float(spans[0].get("size") or raw_body_size)
            first_flags = int(spans[0].get("flags") or 0)
            if re.fullmatch(r'\d{1,3}', first_txt) and ((first_flags & 1) or first_sz <= raw_body_size * 0.88):
                return True
        if re.match(r'^\s*\d{1,3}(?=\s+[^\d])', block_text) and not re.match(r'^\s*(?:18|19|20)\d{2}\b', block_text):
            return True
    return False


def _is_footnote_sized_block(
    block: Dict[str, Any],
    raw_body_size: float,
    font_role_map: Optional[Dict[str, Any]] = None,
    *,
    fn_rule_y: Optional[float] = None,
    block_text: str = "",
    footnote_blocks: Optional[List[Dict[str, Any]]] = None,
    locked_family: Optional[str] = None,
) -> bool:
    """Require block font size strictly smaller than actual body size (>= 0.95pt gap) and not user-mapped heading/caption.

    Below an explicit `fn_rule_y` separator, tolerate local rare-glyph font-size inflation
    (`min(sizes) <= raw_body_size - 0.95` and `avg_size <= raw_body_size + 0.5`) when the block
    starts with the active marker family or continues a footnote below the rule.
    """
    sizes = [
        float(s.get("size") or 0.0)
        for l in block.get("lines", [])
        for s in l.get("spans", [])
        if (s.get("text") or "").strip()
    ]
    if not sizes:
        return False
    if font_role_map:
        mapped_role, _, _ = _lookup_block_font_mapping(block.get("lines", []), font_role_map, is_toc_line=False)
        if mapped_role in {"H1", "H2", "H3", "H4", "圖說", "图说"}:
            return False

    avg_size = sum(sizes) / len(sizes)
    if avg_size <= raw_body_size - 0.95:
        return True

    if fn_rule_y is not None:
        bbox = block.get("bbox", [0, 0, 0, 0])
        core_y0 = _block_first_line_core_y0(block)
        is_below_rule = bool(float(bbox[1]) >= fn_rule_y - 4.0 or core_y0 >= fn_rule_y - 2.5)
        if is_below_rule and avg_size <= raw_body_size + 0.5 and min(sizes) <= raw_body_size - 0.95:
            if _block_starts_with_locked_marker(block, block_text, locked_family, raw_body_size) or bool(footnote_blocks):
                return True
    return False


def _is_vector_footnote_candidate(
    block: Dict[str, Any],
    block_text: str,
    page_w: float,
    page_h: float,
    body_size: float,
    enable_footnotes: bool,
    footnote_blocks: List[Dict[str, Any]],
    *,
    raw_body_size: Optional[float] = None,
    font_role_map: Optional[Dict[str, Any]] = None,
    fn_rule_y: Optional[float] = None,
    col_bounds: Optional[Tuple[float, float]] = None,
    crop_info: Optional[Dict[str, Any]] = None,
    locked_family: Optional[str] = None,
) -> bool:
    if not enable_footnotes or block.get("_is_table_note"):
        return False
    eff_body_size = float(raw_body_size if raw_body_size is not None else body_size)
    bbox = block.get("bbox", [0, 0, 0, 0])
    c_info = crop_info or {}
    if _is_outer_side_margin_block(
        bbox,
        page_w,
        col_bounds=col_bounds,
        crop_left=bool(c_info.get("crop_left", False)),
        crop_right=bool(c_info.get("crop_right", False)),
    ):
        return False
    if not _is_footnote_sized_block(
        block,
        eff_body_size,
        font_role_map=font_role_map,
        fn_rule_y=fn_rule_y,
        block_text=block_text,
        footnote_blocks=footnote_blocks,
        locked_family=locked_family,
    ):
        return False

    if fn_rule_y is not None:
        core_y0 = _block_first_line_core_y0(block)
        return bool(float(bbox[1]) >= fn_rule_y - 4.0 or core_y0 >= fn_rule_y - 2.5)

    orig_h = float(c_info.get("orig_h", page_h) or page_h or 800.0)
    crop_y0_off = float(c_info.get("crop_y0_offset", 0.0) or 0.0)
    orig_y0_ratio = (crop_y0_off + float(bbox[1])) / orig_h
    if orig_y0_ratio < 0.50:
        return False

    if _block_starts_with_locked_marker(block, block_text, locked_family, eff_body_size):
        return True
    if footnote_blocks:
        cur_y0 = _block_first_line_core_y0(block)
        if any(abs(cur_y0 - _block_first_line_core_y0(fb)) <= 6.0 for fb in footnote_blocks):
            return True
        prev_bbox = footnote_blocks[-1].get("bbox", [0, 0, 0, 0])
        col_x0 = col_bounds[0] if col_bounds is not None else float(prev_bbox[0])
        if float(bbox[1]) >= float(prev_bbox[1]) - 3.0 and (
            abs(float(bbox[0]) - float(prev_bbox[0])) < 60.0 or abs(float(bbox[0]) - col_x0) < 60.0
        ):
            return True
    return False


def _partition_page_blocks(
    blocks: List[Dict[str, Any]],
    page_w: float,
    page_h: float,
    body_size: float,
    enable_footnotes: bool,
    strip_headers_heuristic: bool,
    table_bboxes: List[Any],
    audit_data: Dict[str, Any],
    is_cropped: bool = False,
    *,
    raw_body_size: Optional[float] = None,
    font_role_map: Optional[Dict[str, Any]] = None,
    fn_rule_y: Optional[float] = None,
    col_bounds: Optional[Tuple[float, float]] = None,
    crop_info: Optional[Dict[str, Any]] = None,
    locked_family: Optional[str] = None,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    body_blocks: List[Dict[str, Any]] = []
    footnote_blocks: List[Dict[str, Any]] = []
    figure_blocks: List[Dict[str, Any]] = []

    c_info = crop_info or {}
    crop_top = bool(c_info.get("crop_top", False))
    crop_bottom = bool(c_info.get("crop_bottom", False))
    crop_left = bool(c_info.get("crop_left", False))
    crop_right = bool(c_info.get("crop_right", False))
    eff_col_bounds = col_bounds if col_bounds is not None else _estimate_body_column_x_bounds(
        blocks, page_w, page_h=page_h, is_cropped=is_cropped
    )
    eff_raw_size = float(raw_body_size if raw_body_size is not None else body_size)
    table_note_ids = _find_trailing_table_note_block_ids(
        blocks, table_bboxes, eff_raw_size, fn_rule_y=fn_rule_y
    )

    for b in blocks:
        block_type = b.get("type")
        if block_type == 1:
            bbox_img = b.get("bbox", [0, 0, 0, 0])
            if is_cropped:
                cy_img = (float(bbox_img[1]) + float(bbox_img[3])) * 0.5
                if cy_img < 0.0 or cy_img > page_h:
                    continue
            is_hf = strip_headers_heuristic and (
                (not crop_top and is_page_header(b, page_h, page_w))
                or (not crop_bottom and is_page_footer(b, page_h))
            )
            if not is_hf and not (table_bboxes and _block_overlaps_any_table(table_bboxes, bbox_img)):
                figure_blocks.append(b)
            continue
        if block_type != 0:
            continue
        block_text = _clean_block_spans_and_extract_text(b)
        if not block_text:
            continue
        bbox = b.get("bbox", [0, 0, 0, 0])
        if is_cropped:
            cy = (float(bbox[1]) + float(bbox[3])) * 0.5
            cx = (float(bbox[0]) + float(bbox[2])) * 0.5
            if cy < 0.0 or cy > page_h or cx < 0.0 or cx > page_w:
                continue
        if _is_outer_side_margin_block(
            bbox, page_w, col_bounds=eff_col_bounds, crop_left=crop_left, crop_right=crop_right
        ):
            continue
        if strip_headers_heuristic and not crop_top and is_page_header(b, page_h, page_w):
            audit_data["headers_removed"] += 1
            continue
        if strip_headers_heuristic and not crop_bottom and is_page_footer(b, page_h):
            audit_data["footers_removed"] += 1
            continue
        if table_bboxes and _block_overlaps_any_table(table_bboxes, bbox):
            continue
        if id(b) in table_note_ids:
            nb = dict(b)
            nb["_is_table_note"] = True
            body_blocks.append(nb)
            continue
        if _is_vector_footnote_candidate(
            b,
            block_text,
            page_w,
            page_h,
            body_size,
            enable_footnotes,
            footnote_blocks,
            raw_body_size=raw_body_size,
            font_role_map=font_role_map,
            fn_rule_y=fn_rule_y,
            col_bounds=eff_col_bounds,
            crop_info=c_info,
            locked_family=locked_family,
        ):
            footnote_blocks.append(b)
        else:
            body_blocks.append(b)

    return body_blocks, footnote_blocks, figure_blocks


def _split_footnote_block_into_parts(
    fb_text: str,
    active_family: Optional[str] = None,
    body_texts: Optional[Sequence[str]] = None,
    fb_block: Optional[Dict[str, Any]] = None,
) -> Tuple[List[str], Optional[str]]:
    raw_matches = list(_FN_MARKER_SPLIT_RE.finditer(fb_text))
    valid_matches, new_family = filter_footnote_split_matches(
        fb_text, raw_matches, active_family=active_family, body_texts=body_texts
    )
    if not valid_matches and active_family == "superscript":
        m_sup = re.match(r'^(\s*)(\d{1,3})(?:\s+|(?=[A-Za-z\u4e00-\u9fff]))', fb_text)
        if m_sup and not re.match(r'^\s*(?:18|19|20)\d{2}\b', fb_text):
            return [m_sup.group(1), m_sup.group(2), fb_text[m_sup.end():]], "superscript"
        if fb_block is not None:
            spans = [
                s for l in fb_block.get("lines", []) for s in l.get("spans", [])
                if (s.get("text") or "").strip()
            ]
            if len(spans) >= 2:
                f_txt = str(spans[0].get("text") or "").strip()
                f_sz = float(spans[0].get("size") or 0.0)
                rest_sz = float(spans[1].get("size") or f_sz or 10.0)
                if re.fullmatch(r'\d{1,3}', f_txt) and ((int(spans[0].get("flags") or 0) & 1) or f_sz <= rest_sz * 0.88):
                    pos = fb_text.find(f_txt)
                    if pos != -1:
                        return [fb_text[:pos], f_txt, fb_text[pos + len(f_txt):]], "superscript"
    parts: List[str] = []
    last_end = 0
    for m in valid_matches:
        parts.append(fb_text[last_end:m.start()])
        parts.append(m.group(0))
        last_end = m.end()
    parts.append(fb_text[last_end:])
    return parts, new_family


def _consume_footnote_prefix(
    prefix: str,
    current_fn_entry: Optional[Dict[str, Any]],
    fb: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    if not prefix.strip():
        return current_fn_entry
    if re.match(r'^(?:注[释釋]?|脚[注釋]?|参考[文献獻]|References?|NOTES?)[:：]?\s*$', prefix.strip(), re.I):
        return current_fn_entry
    if current_fn_entry is not None:
        sep = " " if current_fn_entry["content"] else ""
        current_fn_entry["content"] = str(current_fn_entry["content"]) + sep + prefix.strip()
        if fb is not None:
            current_fn_entry.setdefault("source_blocks", []).append(fb)
        return current_fn_entry
    entry: Dict[str, Any] = {"id": 1, "marker": "", "content": prefix.strip()}
    if fb is not None:
        entry["source_blocks"] = [fb]
    return entry


def _parse_page_footnotes_from_blocks(
    footnote_blocks: List[Dict[str, Any]],
    body_texts: Optional[Sequence[str]] = None,
    locked_family: Optional[str] = None,
) -> List[Dict[str, Any]]:
    page_footnotes: List[Dict[str, Any]] = []
    current_fn_entry: Optional[Dict[str, Any]] = None
    active_family: Optional[str] = locked_family
    sorted_blocks = _sort_blocks_by_row_and_x(footnote_blocks, y_tol=5.0)

    for fb in sorted_blocks:
        fb_text = "".join(s.get("text", "") for l in fb.get("lines", []) for s in l.get("spans", [])).strip()
        if not fb_text:
            continue
        parts, new_family = _split_footnote_block_into_parts(
            fb_text, active_family=active_family, body_texts=body_texts, fb_block=fb
        )
        if locked_family is None and new_family is not None:
            active_family = new_family
        current_fn_entry = _consume_footnote_prefix(parts[0], current_fn_entry, fb=fb)

        for i in range(1, len(parts), 2):
            marker_str = parts[i].strip()
            content_str = parts[i + 1].strip() if (i + 1) < len(parts) else ""
            num = _circled_to_int(marker_str)
            prev_content = str(current_fn_entry.get("content", "")) if current_fn_entry else ""
            if current_fn_entry and is_citation_continuation_marker(marker_str, num, prev_content):
                sep = "" if prev_content.endswith((":", "：", ";", "；")) else " "
                current_fn_entry["content"] = (prev_content + sep + marker_str + (" " + content_str if content_str else "")).strip()
                current_fn_entry.setdefault("source_blocks", []).append(fb)
                continue
            if current_fn_entry:
                page_footnotes.append(current_fn_entry)
            current_fn_entry = {"id": num, "marker": marker_str, "content": content_str, "source_blocks": [fb]}

    if current_fn_entry:
        page_footnotes.append(current_fn_entry)
    return page_footnotes


def _compute_page_x_margins(body_blocks: List[Dict[str, Any]], page_w: float) -> Tuple[float, float]:
    normal_x0s: List[float] = []
    normal_x1s: List[float] = []
    for bb in body_blocks:
        lines = bb.get("lines", [])
        bb_text = "".join(s.get("text", "") for l in lines for s in l.get("spans", [])).strip()
        bbox = bb.get("bbox", [0, 0, 0, 0])
        is_centered = abs(((bbox[0] + bbox[2]) / 2.0) - (page_w / 2.0)) < (page_w * 0.12)
        if not is_centered and len(bb_text) > 10:
            normal_x0s.append(bbox[0])
            normal_x1s.append(bbox[2])
    base_x0 = min(normal_x0s) if normal_x0s else 65.0
    max_x1 = max(normal_x1s) if normal_x1s else (page_w - base_x0)
    return base_x0, max_x1


def _lines_share_physical_row(
    bbox_a: Sequence[float],
    bbox_b: Sequence[float],
    body_size: float,
    y_overlap_ratio: float = 0.45,
) -> bool:
    """Return True if two non-overlapping horizontal line bboxes occupy the same physical row."""
    x_ov = min(float(bbox_a[2]), float(bbox_b[2])) - max(float(bbox_a[0]), float(bbox_b[0]))
    min_w = min(max(0.0, float(bbox_a[2]) - float(bbox_a[0])), max(0.0, float(bbox_b[2]) - float(bbox_b[0])))
    if x_ov > 0.0 and min_w > 0.0:
        edge_tol = max(2.5, body_size * 0.25)
        if (
            x_ov > max(3.5, body_size * 0.50)
            or x_ov >= min_w * 0.85
            or (x_ov > edge_tol and x_ov > min_w * 0.50)
        ):
            return False
    h_a = max(0.0, float(bbox_a[3]) - float(bbox_a[1]))
    h_b = max(0.0, float(bbox_b[3]) - float(bbox_b[1]))
    min_h = min(h_a, h_b)
    if min_h > 0.0:
        overlap = min(float(bbox_a[3]), float(bbox_b[3])) - max(float(bbox_a[1]), float(bbox_b[1]))
        if overlap >= min_h * y_overlap_ratio:
            return True
    yc_a = (float(bbox_a[1]) + float(bbox_a[3])) / 2.0
    yc_b = (float(bbox_b[1]) + float(bbox_b[3])) / 2.0
    return abs(yc_a - yc_b) <= body_size * 0.55


def _line_record_core_bbox(lr: Any, body_size: float) -> Tuple[float, float, float, float]:
    """Return (x0, core_y0, x1, core_y1) for a LineRecord so scripts do not distort row checks."""
    bx = lr.bbox
    if _line_core_y_bounds is not None:
        cy0, cy1 = _line_core_y_bounds(lr, body_size)
        return (float(bx[0]), cy0, float(bx[2]), cy1)
    return (float(bx[0]), float(bx[1]), float(bx[2]), float(bx[3]))


def _line_record_to_pymupdf_line(
    lr: Any,
    orig_span_by_id: Dict[int, Dict[str, Any]],
    orig_span_by_sig: Dict[Tuple[str, Tuple[float, ...], str], Dict[str, Any]],
    orig_line_meta: Dict[str, Dict[str, Any]],
    body_size: float,
) -> Dict[str, Any]:
    """Convert a stitched LineRecord back to a PyMuPDF-compatible line dict."""
    py_spans: List[Dict[str, Any]] = []
    for sr in getattr(lr, "spans", []):
        sig = (sr.text, tuple(round(float(v), 2) for v in sr.bbox), sr.font_family)
        orig = orig_span_by_id.get(id(sr)) or orig_span_by_sig.get(sig)
        py_spans.append({
            "text": sr.text,
            "bbox": [round(float(v), 2) for v in sr.bbox],
            "font": sr.font_family,
            "size": float(sr.font_size),
            "flags": int(sr.font_flags),
            "origin": (
                list(orig["origin"])
                if (orig and "origin" in orig)
                else [round(float(sr.bbox[0]), 2), round(float(sr.bbox[3]), 2)]
            ),
        })

    # If stitch_physical_lines inserted ASCII space in lr.text without adding a space SpanRecord,
    # materialize synthetic space spans so span concatenation matches lr.text verbatim.
    lr_text = getattr(lr, "text", "") or ""
    if py_spans and lr_text:
        joined = "".join(sp["text"] for sp in py_spans)
        if joined != lr_text and joined.replace(" ", "") == lr_text.replace(" ", ""):
            synced_spans: List[Dict[str, Any]] = []
            pos = 0
            for sp in py_spans:
                sp_txt = sp["text"]
                if not sp_txt:
                    continue
                if pos < len(lr_text) and lr_text[pos] == " " and not sp_txt.startswith(" "):
                    prev_sp = synced_spans[-1] if synced_spans else sp
                    prev_bbox = prev_sp["bbox"]
                    sp_bbox = sp["bbox"]
                    synced_spans.append({
                        "text": " ",
                        "bbox": [
                            prev_bbox[2],
                            min(prev_bbox[1], sp_bbox[1]),
                            max(prev_bbox[2], sp_bbox[0]),
                            max(prev_bbox[3], sp_bbox[3]),
                        ],
                        "font": prev_sp["font"],
                        "size": prev_sp["size"],
                        "flags": prev_sp["flags"],
                        "origin": [prev_bbox[2], prev_bbox[3]],
                    })
                    pos += 1
                synced_spans.append(sp)
                pos += len(sp_txt)
            py_spans = synced_spans
    elif not py_spans and lr_text:
        py_spans = [{
            "text": lr_text,
            "bbox": [round(float(v), 2) for v in lr.bbox],
            "font": "",
            "size": float(body_size),
            "flags": 0,
            "origin": [round(float(lr.bbox[0]), 2), round(float(lr.bbox[3]), 2)],
        }]

    l_meta = orig_line_meta.get(getattr(lr, "line_id", ""), {})
    return {
        "bbox": [round(float(v), 2) for v in lr.bbox],
        "wmode": l_meta.get("wmode", 0),
        "dir": l_meta.get("dir", [1.0, 0.0]),
        "spans": py_spans,
    }

_STANDALONE_FN_CALLOUT_RE = re.compile(
    r'^\s*(?:[\[［〔【]\s*\d{1,3}\s*[\]］〕】]|[\u2460-\u2473\u3251-\u325f]|[\u2070\u00b9\u00b2\u00b3\u2074-\u2079]+)\s*$'
)
_PURE_SUP_DIGITS_RE = re.compile(r'^\s*[\u2070\u00b9\u00b2\u00b3\u2074-\u2079]+\s*$')


def _attach_detached_superscript_footnotes(
    body_blocks: List[Dict[str, Any]],
    body_size: float,
    page_footnotes: List[Dict[str, Any]],
    locked_family: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """
    僅在當頁存在頁底腳注時，將 PDF 行尾或行中被單獨切出的上標腳注區塊（如 [4]）精準黏回原句位置；
    嚴格排除數學指數、化學價數、度量單位（如 m²、10³）、表注與非當頁腳注編號。
    """
    if len(body_blocks) < 2 or not page_footnotes:
        return body_blocks

    valid_fn_ids: Set[int] = {
        int(fn["id"]) for fn in page_footnotes if fn.get("id") is not None
    }
    if not valid_fn_ids:
        return body_blocks

    detached_indices: Set[int] = set()
    for i, b in enumerate(body_blocks):
        if b.get("_is_table_note"):
            continue
        lines = b.get("lines", [])
        if len(lines) != 1:
            continue
        spans = lines[0].get("spans", [])
        txt = "".join(s.get("text", "") for s in spans).strip()
        is_std_callout = bool(_STANDALONE_FN_CALLOUT_RE.match(txt))
        is_sup_ascii_digit = bool(locked_family == "superscript" and re.fullmatch(r'\d{1,3}', txt))
        if not (is_std_callout or is_sup_ascii_digit):
            continue
        if locked_family is not None:
            m_fam = get_footnote_marker_family(txt)
            if m_fam != locked_family:
                continue

        # 防呆鎖 1：標記對應的數字必須確實存在於當頁頁底腳注清單中
        cand_id = _circled_to_int(txt)
        if cand_id not in valid_fn_ids:
            continue

        sizes = [float(s.get("size") or body_size) for s in spans if (s.get("text") or "").strip()]
        avg_sz = sum(sizes) / len(sizes) if sizes else body_size
        if avg_sz > body_size * 0.88:
            continue

        b_bbox = b.get("bbox", [0.0, 0.0, 0.0, 0.0])
        bx0, by0, bx1, by1 = float(b_bbox[0]), float(b_bbox[1]), float(b_bbox[2]), float(b_bbox[3])
        by_mid = (by0 + by1) * 0.5
        is_pure_sup_digit = bool(_PURE_SUP_DIGITS_RE.match(txt) or is_sup_ascii_digit)

        best_target: Optional[Tuple[Dict[str, Any], Dict[str, Any], int]] = None
        best_dist = 1e9
        for j, tgt_b in enumerate(body_blocks):
            if i == j or j in detached_indices or tgt_b.get("_is_table_note"):
                continue
            for tgt_ln in tgt_b.get("lines", []):
                tb = tgt_ln.get("bbox") or tgt_b.get("bbox", [0.0, 0.0, 0.0, 0.0])
                ty0, ty1 = _pymupdf_line_core_y_bounds(tgt_ln, tb)
                if not ((ty0 - body_size * 0.45) <= by_mid <= ty1 and by1 >= (ty0 - 2.0)):
                    continue

                tgt_spans = tgt_ln.get("spans", [])
                for s_idx, sp in enumerate(tgt_spans):
                    sb = sp.get("bbox")
                    if not sb or len(sb) < 4:
                        continue
                    sx1 = float(sb[2])
                    if bx0 >= sx1 - max(4.0, avg_sz * 0.8) and (bx0 - sx1) <= body_size * 2.5:
                        # 防呆鎖 2：若為純上標數字（如 ²、³），左方若緊鄰英文、數字或運算符（如 m²、10³、x²）則略過
                        if is_pure_sup_digit:
                            sp_txt = str(sp.get("text") or "").rstrip()
                            if sp_txt and re.search(r'[0-9A-Za-z\)\]\+\-=]$', sp_txt):
                                continue
                        dist = abs(by1 - (ty0 + ty1) * 0.5) + abs(bx0 - sx1) * 0.2
                        if dist < best_dist:
                            best_dist = dist
                            best_target = (tgt_b, tgt_ln, s_idx + 1)

        if best_target is not None:
            tgt_b, tgt_ln, insert_pos = best_target
            tgt_spans_list = tgt_ln.setdefault("spans", [])
            tgt_spans_list[insert_pos:insert_pos] = spans
            tgt_ln["bbox"] = _union_bboxes([tgt_ln.get("bbox"), b_bbox]) or tgt_ln.get("bbox")
            tgt_b["bbox"] = _union_bboxes([tgt_b.get("bbox"), b_bbox]) or tgt_b.get("bbox")
            detached_indices.add(i)

    if not detached_indices:
        return body_blocks
    return [b for idx, b in enumerate(body_blocks) if idx not in detached_indices]

def _collect_protected_wrap_caption_block_ids(
    body_blocks: List[Dict[str, Any]],
    figure_blocks: Optional[List[Dict[str, Any]]],
    body_size: float,
    page_w: float,
    font_role_map: Optional[Dict[str, Any]] = None,
) -> Set[int]:
    """Identify wrap-around figure caption blocks so `stitch_physical_lines` never stitches them onto adjacent prose."""
    if not body_blocks or not figure_blocks:
        return set()
    cap_ids: Set[int] = set()
    for fig in figure_blocks:
        fb = fig.get("bbox", [0.0, 0.0, 0.0, 0.0])
        fx0, fy0, fx1, fy1 = float(fb[0]), float(fb[1]), float(fb[2]), float(fb[3])
        fw = fx1 - fx0
        if fw <= 0.0 or fw >= page_w * 0.72:
            continue
        left_prose_x1: List[float] = []
        right_prose_x0: List[float] = []
        for bb in body_blocks:
            bx0, by0, bx1, by1 = [float(v) for v in bb.get("bbox", [0.0, 0.0, 0.0, 0.0])[:4]]
            if by1 <= fy0 + 2.0 or by0 >= fy1 + max(body_size * 4.5, 45.0):
                continue
            if bx1 <= fx0 + 6.0:
                left_prose_x1.append(bx1)
            elif bx0 >= fx1 - 6.0:
                right_prose_x0.append(bx0)
        if not left_prose_x1 and not right_prose_x0:
            continue
        prose_on_left = len(left_prose_x1) >= len(right_prose_x0)
        prose_edge = max(left_prose_x1) if prose_on_left else min(right_prose_x0)

        cands: List[Dict[str, Any]] = []
        for bb in body_blocks:
            bx0, by0, bx1, by1 = [float(v) for v in bb.get("bbox", [0.0, 0.0, 0.0, 0.0])[:4]]
            if by0 < fy1 - 6.0:
                continue
            if prose_on_left and bx0 < prose_edge - 4.0:
                continue
            if (not prose_on_left) and bx1 > prose_edge + 4.0:
                continue
            if _x_intervals_overlap(fx0 - 20.0, fx1 + 20.0, bx0, bx1, tol=0.0):
                cands.append(bb)
        cands.sort(key=lambda b: float(b.get("bbox", [0.0, 0.0])[1]))
        cur_bot = fy1
        for bb in cands:
            bx0, by0, bx1, by1 = [float(v) for v in bb.get("bbox", [0.0, 0.0, 0.0, 0.0])[:4]]
            if by0 - cur_bot > max(body_size * 3.0, 32.0):
                break
            lines = bb.get("lines", [])
            txt = "".join(s.get("text", "") for l in lines for s in l.get("spans", [])).strip()
            if not txt:
                continue
            if _is_standard_regex_heading_text(txt) or _TOC_LINE_RE.search(txt):
                break
            sizes = [float(s.get("size") or 0.0) for l in lines for s in l.get("spans", []) if (s.get("text") or "").strip()]
            avg_sz = (sum(sizes) / len(sizes)) if sizes else body_size
            mapped_role, mapped_style, _ = _lookup_block_font_mapping(lines, font_role_map, is_toc_line=False)
            is_mapped_cap = bool(
                (mapped_role and str(mapped_role).lower() in ("圖說", "图说", "caption"))
                or (mapped_style and _STYLE_CAPTION_RE.search(str(mapped_style)))
            )
            is_small = avg_sz <= body_size - 0.35
            is_narrow = len(lines) <= 4 and (bx1 - bx0) <= max(fw + 36.0, page_w * 0.45)
            if not (is_mapped_cap or is_small or _FIG_CAPTION_PREFIX_RE.match(txt) or is_narrow):
                break
            cap_ids.add(id(bb))
            cur_bot = max(cur_bot, by1)
    return cap_ids


def _stitch_body_lines_into_blocks(
    body_blocks: List[Dict[str, Any]],
    body_size: float,
    figure_blocks: Optional[List[Dict[str, Any]]] = None,
    page_w: float = 600.0,
    font_role_map: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """Expand body blocks into LineRecords, stitch physical line fragments, and repack into blocks."""
    if not body_blocks or stitch_physical_lines is None or LineRecord is None or SpanRecord is None:
        return list(body_blocks)

    protected_cap_ids = _collect_protected_wrap_caption_block_ids(
        body_blocks, figure_blocks, body_size, page_w, font_role_map=font_role_map
    )
    preserved_blocks: List[Dict[str, Any]] = []
    stitchable_blocks: List[Dict[str, Any]] = []
    for bb in body_blocks:
        if bb.get("_is_table_note") or id(bb) in protected_cap_ids:
            preserved_blocks.append(bb)
        else:
            stitchable_blocks.append(bb)
    if not stitchable_blocks:
        return list(body_blocks)

    line_records: List[Any] = []
    orig_span_by_id: Dict[int, Dict[str, Any]] = {}
    orig_span_by_sig: Dict[Tuple[str, Tuple[float, ...], str], Dict[str, Any]] = {}
    orig_line_meta: Dict[str, Dict[str, Any]] = {}

    for b_idx, block in enumerate(stitchable_blocks):
        block_id = f"b{b_idx}"
        blk_bbox = block.get("bbox", [0.0, 0.0, 0.0, 0.0])
        for l_idx, line in enumerate(block.get("lines", [])):
            span_records: List[Any] = []
            for sp in line.get("spans", []):
                txt = sp.get("text", "")
                if not txt:
                    continue
                sp_bbox = sp.get("bbox") or line.get("bbox") or blk_bbox
                sr = SpanRecord(
                    text=txt,
                    bbox=(float(sp_bbox[0]), float(sp_bbox[1]), float(sp_bbox[2]), float(sp_bbox[3])),
                    font_family=str(sp.get("font") or ""),
                    font_size=float(sp.get("size") or body_size or 10.5),
                    font_flags=int(sp.get("flags") or 0),
                )
                span_records.append(sr)
                orig_span_by_id[id(sr)] = sp
                orig_span_by_sig[(sr.text, tuple(round(v, 2) for v in sr.bbox), sr.font_family)] = sp
            if not span_records:
                continue
            dir_vec = line.get("dir", [1.0, 0.0])
            is_ltr_horizontal = (
                int(line.get("wmode", 0) or 0) == 0
                and (not isinstance(dir_vec, (list, tuple)) or len(dir_vec) < 1 or float(dir_vec[0]) >= 0.0)
            )
            if is_ltr_horizontal and len(span_records) > 1:
                if any(
                    span_records[i].bbox[0] < span_records[i - 1].bbox[0] - 1.0
                    for i in range(1, len(span_records))
                ):
                    span_records = [
                        sr for _, sr in sorted(
                            enumerate(span_records),
                            key=lambda pair: (round(pair[1].bbox[0], 1), pair[0]),
                        )
                    ]
            ln_bbox = line.get("bbox") or _union_bboxes([sr.bbox for sr in span_records]) or blk_bbox
            ln_id = f"{block_id}_l{l_idx}"
            orig_line_meta[ln_id] = {
                "wmode": line.get("wmode", 0),
                "dir": line.get("dir", [1.0, 0.0]),
            }
            line_records.append(
                LineRecord(
                    line_id=ln_id,
                    page_num=0,
                    text="".join(sr.text for sr in span_records),
                    bbox=(float(ln_bbox[0]), float(ln_bbox[1]), float(ln_bbox[2]), float(ln_bbox[3])),
                    spans=span_records,
                    block_id=block_id,
                    line_order=l_idx,
                )
            )

    if not line_records:
        return []

    stitched_lines = stitch_physical_lines(line_records, body_size=body_size)

    repacked_blocks: List[Dict[str, Any]] = []
    cur_block_id: Optional[str] = None
    cur_lrs: List[Any] = []
    cur_py_lines: List[Dict[str, Any]] = []

    def _flush_repacked() -> None:
        if not cur_py_lines:
            return
        blk_bbox = _union_bboxes([ln["bbox"] for ln in cur_py_lines]) or list(cur_py_lines[0]["bbox"])
        repacked_blocks.append({
            "type": 0,
            "bbox": blk_bbox,
            "lines": cur_py_lines,
        })

    for lr in stitched_lines:
        py_line = _line_record_to_pymupdf_line(
            lr, orig_span_by_id, orig_span_by_sig, orig_line_meta, body_size
        )
        same_block = bool(
            cur_lrs
            and lr.block_id
            and lr.block_id == cur_block_id
            and not _lines_share_physical_row(
                _line_record_core_bbox(cur_lrs[-1], body_size),
                _line_record_core_bbox(lr, body_size),
                body_size,
            )
        )
        if same_block:
            cur_lrs.append(lr)
            cur_py_lines.append(py_line)
        else:
            _flush_repacked()
            cur_block_id = lr.block_id
            cur_lrs = [lr]
            cur_py_lines = [py_line]

    _flush_repacked()
    if preserved_blocks:
        return _sort_blocks_by_row_and_x(repacked_blocks + preserved_blocks, y_tol=5.0)
    return repacked_blocks


def _y_overlap_ratio(box_a: Sequence[float], box_b: Sequence[float]) -> float:
    """Compute vertical overlap ratio min(h_a, h_b) denominator between two [x0, y0, x1, y1] boxes."""
    if len(box_a) < 4 or len(box_b) < 4:
        return 0.0
    h_a = max(0.0, float(box_a[3]) - float(box_a[1]))
    h_b = max(0.0, float(box_b[3]) - float(box_b[1]))
    min_h = min(h_a, h_b)
    if min_h <= 0.0:
        return 0.0
    ov = min(float(box_a[3]), float(box_b[3])) - max(float(box_a[1]), float(box_b[1]))
    return ov / min_h


def _x_intervals_overlap(a0: float, a1: float, b0: float, b1: float, tol: float = 4.0) -> bool:
    return min(a1, b1) - max(a0, b0) > -tol


def _organize_figure_groups_and_captions(
    flow_items: List[Dict[str, Any]],
    body_font: str,
    body_size: float,
) -> List[Dict[str, Any]]:
    """
    Group Y-overlapping (>= 0.4) figure flow items into horizontal figure_group entries
    and cluster multi-column captions directly below each figure group by X projection,
    strictly bounded to <= 2.5*body_size below the group/subfigure, font_size <= body_size,
    and <= 4 lines per column (or explicit figure/sub-figure caption prefix).
    """
    if not flow_items:
        return flow_items

    # Step 1: Group Y-overlapping (>= 0.4) figures without crossing tables or headings
    fig_indices = [i for i, it in enumerate(flow_items) if it.get("type") == "figure"]
    if not fig_indices:
        return flow_items

    consumed_fig_indices: Set[int] = set()
    grouped_items: List[Dict[str, Any]] = []
    fig_group_by_anchor_idx: Dict[int, Dict[str, Any]] = {}

    for idx_pos, i in enumerate(fig_indices):
        if i in consumed_fig_indices:
            continue
        anchor = flow_items[i]
        group_members = [anchor]
        consumed_fig_indices.add(i)
        anchor_bbox = list(anchor.get("bbox", [0.0, 0.0, 0.0, 0.0]))
        g_y0, g_y1 = float(anchor_bbox[1]), float(anchor_bbox[3])

        for j in fig_indices[idx_pos + 1:]:
            if j in consumed_fig_indices:
                continue
            # Do not merge across tables or obvious heading blocks
            intervening_blocker = any(
                flow_items[k].get("type") in ("table", "reconstructed_table")
                for k in range(i + 1, j)
            )
            if intervening_blocker:
                break
            cand = flow_items[j]
            cand_bbox = cand.get("bbox", [0.0, 0.0, 0.0, 0.0])
            if _y_overlap_ratio((0.0, g_y0, 0.0, g_y1), cand_bbox) >= 0.4:
                group_members.append(cand)
                consumed_fig_indices.add(j)
                g_y0 = min(g_y0, float(cand_bbox[1]))
                g_y1 = max(g_y1, float(cand_bbox[3]))

        group_members.sort(key=lambda it: float(it.get("bbox", [0.0])[0]))
        group_bbox = _union_bboxes([m.get("bbox") for m in group_members]) or anchor_bbox
        fig_group_by_anchor_idx[i] = {
            "type": "figure_group",
            "bbox": group_bbox,
            "data": [m["data"] for m in group_members],
            "sub_bboxes": [list(m.get("bbox", group_bbox)) for m in group_members],
        }

    for idx, it in enumerate(flow_items):
        if idx in fig_group_by_anchor_idx:
            grouped_items.append(fig_group_by_anchor_idx[idx])
        elif idx in consumed_fig_indices:
            continue
        else:
            grouped_items.append(it)

    # Step 2: Multi-column caption X-projection clustering below figure_group items
    out_items: List[Dict[str, Any]] = []
    skip_text_indices: Set[int] = set()
    n_items = len(grouped_items)

    for idx, item in enumerate(grouped_items):
        if idx in skip_text_indices:
            continue
        if item.get("type") != "figure_group":
            out_items.append(item)
            continue

        out_items.append(item)
        g_bbox = item["bbox"]
        g_x0, _, g_x1, g_y1 = float(g_bbox[0]), float(g_bbox[1]), float(g_bbox[2]), float(g_bbox[3])
        sub_bboxes: List[List[float]] = item.get("sub_bboxes", [list(g_bbox)])

        # Collect eligible caption text items right below this figure group
        cand_indices: List[int] = []
        col_clusters: List[Dict[str, Any]] = []  # [{"x0", "x1", "y1", "indices", "blocks"}]
        shared_items: List[Tuple[int, Dict[str, Any]]] = []
        aborted = False

        for k in range(idx + 1, n_items):
            nxt = grouped_items[k]
            if nxt.get("type") != "text":
                break
            blk = nxt["data"]
            blk_lines = blk.get("lines", [])
            if not blk_lines:
                break
            blk_bbox = blk.get("bbox", [0.0, 0.0, 0.0, 0.0])
            bx0, by0, bx1, by1 = float(blk_bbox[0]), float(blk_bbox[1]), float(blk_bbox[2]), float(blk_bbox[3])
            blk_text = "".join(s.get("text", "") for ln in blk_lines for s in ln.get("spans", [])).strip()
            if not blk_text:
                continue
            if _is_standard_regex_heading_text(blk_text) or _TOC_LINE_RE.search(blk_text) or _REF_BRACKET_LABEL_RE.match(blk_text):
                break
            _, blk_size = _compute_dominant_font_and_size([blk], body_font, body_size)
            if blk_size > body_size + 0.1:
                break
            if not _x_intervals_overlap(g_x0 - 15.0, g_x1 + 15.0, bx0, bx1, tol=0.0):
                break

            # Determine vertical anchor from overlapping subfigure(s) or group bottom
            overlapping_subs = [
                sb for sb in sub_bboxes
                if _x_intervals_overlap(float(sb[0]), float(sb[2]), bx0, bx1, tol=10.0)
            ]
            ref_y1 = max(float(sb[3]) for sb in overlapping_subs) if overlapping_subs else g_y1
            if by0 < ref_y1 - 4.0:
                continue

            hits = [
                c_i for c_i, cl in enumerate(col_clusters)
                if _x_intervals_overlap(cl["x0"], cl["x1"], bx0, bx1, tol=4.0)
            ]
            within_prox = (by0 - ref_y1) <= body_size * 2.5 or (by0 - g_y1) <= body_size * 2.5

            if len(hits) >= 2:
                # Shared overall caption spanning multiple columns below column captions
                prev_bot = max(cl["y1"] for cl in col_clusters)
                raw_sh_first = "".join(s.get("text", "") for s in blk_lines[0].get("spans", [])) if blk_lines else ""
                is_short_shared_cap = (
                    (len(blk_lines) <= 2 or bool(_FIG_CAPTION_PREFIX_RE.match(blk_text)))
                    and not re.match(r'^[\u3000\u2003]', raw_sh_first)
                    and not _PARA_STRONG_START_PREFIX_RE.match(blk_text)
                    and not _PARA_SPLIT_LINE_RE.match(blk_text)
                )
                if is_short_shared_cap and (by0 - prev_bot) <= body_size * 2.5 and not shared_items:
                    shared_items.append((k, blk))
                    cand_indices.append(k)
                else:
                    break
                continue

            if len(hits) == 1:
                cl = col_clusters[hits[0]]
                if shared_items:
                    break
                if (by0 - cl["y1"]) > body_size * 1.6 and not within_prox:
                    break
                cl["x0"] = min(cl["x0"], bx0)
                cl["x1"] = max(cl["x1"], bx1)
                cl["y1"] = max(cl["y1"], by1)
                cl["indices"].append(k)
                cl["blocks"].append(blk)
                cand_indices.append(k)
            else:
                if shared_items or not within_prox:
                    break
                col_clusters.append({
                    "x0": bx0,
                    "x1": bx1,
                    "y1": by1,
                    "indices": [k],
                    "blocks": [blk],
                })
                cand_indices.append(k)

        # Only activate X-projection clustering when >= 2 columns exist (or shared spans multiple columns)
        if len(col_clusters) < 2 or aborted:
            continue

        # Validate each column cluster: <= 4 lines OR matches figure/sub-figure prefix
        valid_clusters = True
        for cl in col_clusters:
            total_lines = sum(len(b.get("lines", [])) for b in cl["blocks"])
            first_ln = "".join(s.get("text", "") for s in cl["blocks"][0]["lines"][0].get("spans", [])).strip()
            if total_lines > 4 and not _FIG_CAPTION_PREFIX_RE.match(first_ln):
                valid_clusters = False
                break
        if not valid_clusters:
            continue

        for ci in cand_indices:
            skip_text_indices.add(ci)

        # Emit column clusters left-to-right, merging multi-block lines per column cleanly
        col_clusters.sort(key=lambda cl: cl["x0"])
        for cl in col_clusters:
            merged_lines = []
            for b in sorted(cl["blocks"], key=lambda blk: float(blk.get("bbox", [0.0, 0.0])[1])):
                merged_lines.extend(b.get("lines", []))
            merged_bbox = _union_bboxes([b.get("bbox") for b in cl["blocks"]]) or cl["blocks"][0].get("bbox", [0.0, 0.0, 0.0, 0.0])
            out_items.append({
                "type": "text",
                "bbox": merged_bbox,
                "data": {
                    "type": 0,
                    "bbox": merged_bbox,
                    "lines": merged_lines,
                    "_caption_cluster_flush": True,
                },
            })
        for _, sh_blk in shared_items:
            sh_copy = dict(sh_blk)
            sh_copy["_caption_cluster_flush"] = True
            out_items.append({
                "type": "text",
                "bbox": sh_blk.get("bbox", [0.0, 0.0, 0.0, 0.0]),
                "data": sh_copy,
            })

    return out_items


def _isolate_wraparound_figures_and_captions(
    flow_items: List[Dict[str, Any]],
    page_w: float,
    body_font: str,
    body_size: float,
    font_role_map: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """
    Detect side wrap-around figures (non-full-width figures overlapping vertically with a
    horizontally-disjoint prose column) and keep each figure bound with its underlying caption(s)
    so narrow captions (e.g. `图1-1`, `C 型。`) never interleave mid-sentence into wrapped prose.
    """
    if len(flow_items) < 2:
        return flow_items

    items = list(flow_items)
    processed_fig_ids: Set[int] = set()
    for _pass in range(len(items) + 1):
        reordered = False
        used_cap_indices: Set[int] = set()
        for f_idx, f_item in enumerate(items):
            if f_item.get("type") not in ("figure", "figure_group") or id(f_item) in processed_fig_ids:
                continue
            processed_fig_ids.add(id(f_item))
            fb = f_item.get("bbox", [0.0, 0.0, 0.0, 0.0])
            fx0, fy0, fx1, fy1 = float(fb[0]), float(fb[1]), float(fb[2]), float(fb[3])
            fw = fx1 - fx0
            if fw <= 0.0 or fw >= page_w * 0.72:
                continue

            # Identify horizontally-disjoint text blocks that overlap vertically with the figure band
            left_prose: List[int] = []
            right_prose: List[int] = []
            for t_idx, t_item in enumerate(items):
                if t_item.get("type") != "text" or t_idx in used_cap_indices:
                    continue
                tb = t_item.get("bbox", [0.0, 0.0, 0.0, 0.0])
                tx0, ty0, tx1, ty1 = float(tb[0]), float(tb[1]), float(tb[2]), float(tb[3])
                if ty1 <= fy0 + 2.0 or ty0 >= fy1 + max(body_size * 4.5, 45.0):
                    continue
                if tx1 <= fx0 + 6.0:
                    left_prose.append(t_idx)
                elif tx0 >= fx1 - 6.0:
                    right_prose.append(t_idx)

            if not left_prose and not right_prose:
                continue
            prose_on_left = len(left_prose) >= len(right_prose)
            side_indices = left_prose if prose_on_left else right_prose
            prose_boundary_x = (
                max(float(items[i]["bbox"][2]) for i in side_indices)
                if prose_on_left
                else min(float(items[i]["bbox"][0]) for i in side_indices)
            )

            # Collect caption text blocks directly under `f_item` inside the figure's column
            cap_indices: List[int] = []
            cur_bot = fy1
            cand_caps: List[Tuple[int, Dict[str, Any]]] = []
            for t_idx, t_item in enumerate(items):
                if t_item.get("type") != "text" or t_idx in used_cap_indices or t_idx in side_indices:
                    continue
                tb = t_item.get("bbox", [0.0, 0.0, 0.0, 0.0])
                tx0, ty0, tx1, ty1 = float(tb[0]), float(tb[1]), float(tb[2]), float(tb[3])
                if ty0 < fy1 - 6.0:
                    continue
                if prose_on_left and tx0 < prose_boundary_x - 4.0:
                    continue
                if not prose_on_left and tx1 > prose_boundary_x + 4.0:
                    continue
                if not _x_intervals_overlap(fx0 - 20.0, fx1 + 20.0, tx0, tx1, tol=0.0):
                    continue
                cand_caps.append((t_idx, t_item))

            cand_caps.sort(key=lambda pair: float(pair[1]["bbox"][1]))
            for t_idx, t_item in cand_caps:
                tb = t_item["bbox"]
                tx0, ty0, tx1, ty1 = float(tb[0]), float(tb[1]), float(tb[2]), float(tb[3])
                if ty0 - cur_bot > max(body_size * 3.0, 32.0):
                    break
                blk = t_item["data"]
                blk_lines = blk.get("lines", [])
                blk_text = "".join(s.get("text", "") for ln in blk_lines for s in ln.get("spans", [])).strip()
                if not blk_text:
                    continue
                if _is_standard_regex_heading_text(blk_text) or _TOC_LINE_RE.search(blk_text) or _REF_BRACKET_LABEL_RE.match(blk_text):
                    break
                mapped_role, mapped_style, _ = _lookup_block_font_mapping(blk_lines, font_role_map, is_toc_line=False)
                is_mapped_cap = bool(
                    (mapped_role and str(mapped_role).lower() in ("圖說", "图说", "caption"))
                    or (mapped_style and _STYLE_CAPTION_RE.search(str(mapped_style)))
                )
                _, blk_sz = _compute_dominant_font_and_size([blk], body_font, body_size)
                is_small_cap = blk_sz <= body_size - 0.35
                is_narrow_cap = len(blk_lines) <= 4 and (tx1 - tx0) <= max(fw + 36.0, page_w * 0.45)
                if not (is_mapped_cap or is_small_cap or _FIG_CAPTION_PREFIX_RE.match(blk_text) or is_narrow_cap):
                    break
                nb = dict(blk)
                nb["_caption_cluster_flush"] = True
                nb["_is_bound_figure_caption"] = True
                t_item["data"] = nb
                cap_indices.append(t_idx)
                used_cap_indices.add(t_idx)
                cur_bot = max(cur_bot, ty1)

            zone_y1 = cur_bot
            # Expand overlapping side-prose to any same-column text overlapping [fy0, zone_y1]
            wrap_prose_indices: Set[int] = set()
            for t_idx, t_item in enumerate(items):
                if t_item.get("type") != "text" or t_idx in cap_indices:
                    continue
                tb = t_item.get("bbox", [0.0, 0.0, 0.0, 0.0])
                tx0, ty0, tx1, ty1 = float(tb[0]), float(tb[1]), float(tb[2]), float(tb[3])
                if ty1 <= fy0 - 2.0 or ty0 >= zone_y1 + 2.0:
                    continue
                if (prose_on_left and tx1 <= fx0 + 6.0) or ((not prose_on_left) and tx0 >= fx1 - 6.0):
                    wrap_prose_indices.add(t_idx)

            if not wrap_prose_indices:
                continue

            fig_unit_set = {f_idx} | set(cap_indices)
            span_min = min(wrap_prose_indices | fig_unit_set)
            span_max = max(wrap_prose_indices | fig_unit_set)

            # Check if interleaving actually occurs inside [span_min .. span_max]
            between_prose = [i for i in range(span_min, span_max + 1) if i in wrap_prose_indices]
            sorted_cap_indices = sorted(cap_indices, key=lambda i: float(items[i]["bbox"][1]))
            merged_cap_items: List[Dict[str, Any]] = []
            for ci in sorted_cap_indices:
                c_item = items[ci]
                c_blk = c_item["data"]
                c_lines = c_blk.get("lines", [])
                c_bbox = c_item.get("bbox", [0.0, 0.0, 0.0, 0.0])
                c_first_raw = "".join(s.get("text", "") for s in c_lines[0].get("spans", [])) if c_lines else ""
                c_txt = "".join(s.get("text", "") for ln in c_lines for s in ln.get("spans", [])).strip()
                c_role, c_style, _ = _lookup_block_font_mapping(c_lines, font_role_map, is_toc_line=False)
                if merged_cap_items:
                    prev_ci_item = merged_cap_items[-1]
                    prev_blk = prev_ci_item["data"]
                    prev_bbox = prev_ci_item.get("bbox", [0.0, 0.0, 0.0, 0.0])
                    prev_role, prev_style, _ = _lookup_block_font_mapping(
                        prev_blk.get("lines", []), font_role_map, is_toc_line=False
                    )
                    v_gap = float(c_bbox[1]) - float(prev_bbox[3])
                    can_merge = (
                        v_gap <= body_size * 1.8
                        and not re.match(r'^[\u3000\u2003]|^ {2,4}', c_first_raw)
                        and not _FIG_CAPTION_PREFIX_RE.match(c_txt)
                        and (c_role, c_style) == (prev_role, prev_style)
                    )
                    if can_merge:
                        new_lines = list(prev_blk.get("lines", [])) + list(c_lines)
                        new_bbox = _union_bboxes([prev_bbox, c_bbox]) or prev_bbox
                        merged_blk = dict(prev_blk)
                        merged_blk["lines"] = new_lines
                        merged_blk["bbox"] = new_bbox
                        prev_ci_item["data"] = merged_blk
                        prev_ci_item["bbox"] = new_bbox
                        continue
                merged_cap_items.append(dict(c_item))
            # Pull in full-width unindented continuation paragraph right below zone if wrap_prose ended mid-sentence
            extra_cont_indices: List[int] = []
            if between_prose:
                prev_p_item = items[between_prose[-1]]
                while span_max + 1 < len(items):
                    if prev_p_item.get("type") != "text":
                        break
                    last_txt = "".join(
                        s.get("text", "") for ln in prev_p_item["data"].get("lines", []) for s in ln.get("spans", [])
                    ).strip()
                    last_no_mark = _TRAILING_MARK_RE.sub("", last_txt)
                    if not last_no_mark or _TERMINAL_PUNCT_RE.search(last_no_mark):
                        break
                    nxt_item = items[span_max + 1]
                    if nxt_item.get("type") != "text":
                        break
                    nxt_blk = nxt_item["data"]
                    nxt_lines = nxt_blk.get("lines", [])
                    nxt_first = "".join(s.get("text", "") for s in nxt_lines[0].get("spans", [])) if nxt_lines else ""
                    nxt_bx0 = float(nxt_lines[0].get("bbox", nxt_item["bbox"])[0]) if nxt_lines else float(nxt_item["bbox"][0])
                    last_bx0 = float(prev_p_item["bbox"][0])
                    if (
                        nxt_first.strip()
                        and not re.match(r'^[\u3000\u2003]|^ {2,4}', nxt_first)
                        and (nxt_bx0 - last_bx0) < max(10.0, body_size * 1.4)
                        and not _is_standard_regex_heading_text(nxt_first.strip())
                        and not nxt_blk.get("_is_table_note")
                        and not nxt_blk.get("_is_bound_figure_caption")
                    ):
                        extra_cont_indices.append(span_max + 1)
                        prev_p_item = nxt_item
                        span_max += 1
                    else:
                        break

            # Check if desired order/merged caption differs from current slice [span_min .. span_max]
            mid_other = [
                i for i in range(span_min, span_max + 1)
                if i not in fig_unit_set and i not in wrap_prose_indices and i not in extra_cont_indices
            ]
            prose_ordered = sorted(wrap_prose_indices, key=lambda i: float(items[i]["bbox"][1])) + extra_cont_indices
            desired_items = [items[i] for i in prose_ordered] + [items[f_idx]] + merged_cap_items + [items[i] for i in mid_other]
            if desired_items != items[span_min:span_max + 1]:
                items = items[:span_min] + desired_items + items[span_max + 1:]
                reordered = True
                break

        if not reordered:
            break
    return items


def _build_interleaved_flow_items(
    body_blocks: List[Dict[str, Any]],
    figure_blocks: List[Dict[str, Any]],
    page_tables: List[Any],
    reconstructed_tables: List[Any],
) -> List[Dict[str, Any]]:
    flow_items: List[Dict[str, Any]] = [
        {"type": "text", "bbox": bb.get("bbox", [0, 0, 0, 0]), "data": bb}
        for bb in body_blocks
    ]
    flow_items.extend(
        {"type": "figure", "bbox": fig_b.get("bbox", [0, 0, 0, 0]), "data": (block_idx, fig_b)}
        for block_idx, fig_b in enumerate(figure_blocks)
    )
    flow_items.extend(
        {"type": "table", "bbox": list(tbl.bbox), "data": tbl}
        for tbl in page_tables
    )
    flow_items.extend(
        {"type": "reconstructed_table", "bbox": list(rtbl.bbox), "data": rtbl}
        for rtbl in reconstructed_tables
    )
    return _sort_blocks_by_row_and_x(flow_items, y_tol=5.0)


def _is_standard_regex_heading_text(text: str) -> bool:
    return bool(
        _H1_PART_RE.match(text)
        or _H1_SPECIAL_RE.match(text)
        or _H1_CHAPTER_RE.match(text)
        or _H2_SECTION_RE.match(text)
        or _H2_DECIMAL_RE.match(text)
        or _H3_DECIMAL_RE.match(text)
        or _H2_INT_SPACE_RE.match(text)
    )


def _evaluate_ai_heading_candidate(
    candidate: Dict[str, Any],
    candidate_idx: int,
    page_num: int,
    page_w: float,
    body_size: float,
    body_font: str,
    font_role_map: Optional[Dict[str, Any]],
    ai_font_decision_cache: Dict[str, Dict[str, Any]],
    ai_heading_by_block: Dict[int, Dict[str, Any]],
    page_blocks_by_font_key: Dict[str, List[int]],
    page_queued_font_keys: set,
) -> Optional[Tuple[Dict[str, Any], Tuple[int, str, str]]]:
    candidate_lines = candidate.get("lines", [])
    candidate_text = "".join(s.get("text", "") for ln in candidate_lines for s in ln.get("spans", [])).strip()
    if not candidate_text or bool(_TOC_LINE_RE.search(candidate_text)):
        return None
    c_role, c_style, c_mapped_by = _lookup_block_font_mapping(candidate_lines, font_role_map, is_toc_line=False)
    if (c_role or c_style) and c_mapped_by != "ai_layout":
        return None
    cand_font_key, cand_clean_fn, cand_sz = _extract_primary_font_key(candidate_lines, body_size)
    if cand_font_key and cand_font_key in ai_font_decision_cache:
        cached_res = ai_font_decision_cache[cand_font_key]
        if cached_res.get("source") == "gemma":
            ai_heading_by_block[id(candidate)] = cached_res
        return None
    if _is_standard_regex_heading_text(candidate_text):
        return None
    candidate_bbox = candidate.get("bbox", [0, 0, 0, 0])
    candidate_sizes = [span.get("size", 0.0) for ln in candidate_lines for span in ln.get("spans", [])]
    candidate_size = sum(candidate_sizes) / len(candidate_sizes) if candidate_sizes else body_size
    candidate_bold = any(span.get("flags", 0) & 16 for ln in candidate_lines for span in ln.get("spans", []))
    candidate_center = abs(((candidate_bbox[0] + candidate_bbox[2]) / 2.0) - page_w / 2.0) < page_w * 0.12
    is_plain_body = bool(
        cand_clean_fn and body_font and cand_clean_fn.lower() == body_font.lower()
        and abs(cand_sz - body_size) < 0.5 and not candidate_bold and not candidate_center
    )
    if is_plain_body:
        return None
    is_heading_like = (
        2 <= len(candidate_text) <= 55
        and not re.search(r'[。！？；.]$', candidate_text)
        and not re.match(r'^(?:表|圖|图|Table|Figure)\s*\d+', candidate_text, re.IGNORECASE)
    )
    has_distinct_font = bool(cand_clean_fn and body_font and cand_clean_fn.lower() != body_font.lower())
    if not (is_heading_like and (candidate_bold or candidate_center or candidate_size > body_size + 0.3 or has_distinct_font)):
        return None
    if cand_font_key:
        page_blocks_by_font_key.setdefault(cand_font_key, []).append(id(candidate))
        if cand_font_key in page_queued_font_keys:
            return None
        page_queued_font_keys.add(cand_font_key)
    paragraph_id = f"pdf-{page_num}-{candidate_idx}"
    payload = {
        "paragraph_id": paragraph_id,
        "text": candidate_text,
        "font_size": round(candidate_size, 2),
        "is_bold": bool(candidate_bold),
        "is_centered": bool(candidate_center),
    }
    return payload, (id(candidate), cand_font_key, candidate_text)


def _record_gemma_heading_review_result(
    result: Dict[str, Any],
    meta: Optional[Tuple[int, str, str]],
    page_num: int,
    style_mapping: Dict[str, str],
    ai_heading_by_block: Dict[int, Dict[str, Any]],
    ai_font_decision_cache: Dict[str, Dict[str, Any]],
    page_blocks_by_font_key: Dict[str, List[int]],
    retained_font_suggestions: Dict[str, Dict[str, Any]],
    audit_data: Dict[str, Any],
) -> None:
    if result.get("source") == "gemma" and meta:
        blk_id, f_key, s_txt = meta
        ai_heading_by_block[blk_id] = result
        if f_key:
            ai_font_decision_cache[f_key] = result
            for other_id in page_blocks_by_font_key.get(f_key, []):
                ai_heading_by_block[other_id] = result
            sug = _map_ai_review_to_font_suggestion(result, style_mapping, s_txt)
            if sug and f_key not in retained_font_suggestions:
                retained_font_suggestions[f_key] = sug
        return
    if meta and meta[1]:
        ai_font_decision_cache[meta[1]] = result
    if result.get("ai_status") and result.get("ai_status") != "model_unavailable":
        audit_data["ai_layout"]["decisions"].append({
            "page": page_num,
            "type": "classification_status",
            "paragraph_id": result.get("paragraph_id"),
            "status": result["ai_status"],
        })


def _review_page_ai_heading_candidates(
    body_blocks: List[Dict[str, Any]],
    page_num: int,
    page_w: float,
    body_size: float,
    body_font: str,
    font_role_map: Optional[Dict[str, Any]],
    style_mapping: Dict[str, str],
    ai_font_decision_cache: Dict[str, Dict[str, Any]],
    retained_font_suggestions: Dict[str, Dict[str, Any]],
    audit_data: Dict[str, Any],
) -> Dict[int, Dict[str, Any]]:
    ai_heading_by_block: Dict[int, Dict[str, Any]] = {}
    ai_candidates: List[Dict[str, Any]] = []
    ai_candidate_meta: Dict[str, Tuple[int, str, str]] = {}
    page_blocks_by_font_key: Dict[str, List[int]] = {}
    page_queued_font_keys: set = set()

    for candidate_idx, candidate in enumerate(body_blocks):
        evaluated = _evaluate_ai_heading_candidate(
            candidate, candidate_idx, page_num, page_w, body_size, body_font,
            font_role_map, ai_font_decision_cache, ai_heading_by_block,
            page_blocks_by_font_key, page_queued_font_keys,
        )
        if evaluated is not None:
            payload, meta = evaluated
            ai_candidates.append(payload)
            ai_candidate_meta[payload["paragraph_id"]] = meta

    if ai_candidates:
        for result in review_uncertain_layout(ai_candidates[:12], model=DEFAULT_GEMMA_MODEL):
            pid = str(result.get("paragraph_id") or "")
            _record_gemma_heading_review_result(
                result, ai_candidate_meta.get(pid), page_num, style_mapping,
                ai_heading_by_block, ai_font_decision_cache, page_blocks_by_font_key,
                retained_font_suggestions, audit_data,
            )
    return ai_heading_by_block


def _splice_paragraph_lines(lines_list: List[str], audit_data: Dict[str, Any]) -> str:
    para_text = ""
    for line_txt in lines_list:
        if not para_text:
            para_text = line_txt
        elif para_text.endswith("-"):
            para_text += line_txt
            audit_data["paragraphs_reflowed"] += 1
        elif (
            para_text.endswith(("</sup>", "</sub>"))
            and line_txt.startswith(("/", "%", "°"))
        ):
            para_text += line_txt
            audit_data["paragraphs_reflowed"] += 1
        elif _CJK_END_RE.search(para_text) or _CJK_START_RE.search(line_txt):
            para_text += line_txt
            audit_data["paragraphs_reflowed"] += 1
        else:
            para_text += " " + line_txt
    return para_text


def _format_styled_paragraph_md(
    para_text: str,
    custom_style: Optional[str],
    is_kaiti: bool,
    style_mapping: Dict[str, str],
    preserve_inline_formatting: bool = False,
    template_style_names: Optional[Set[str]] = None,
) -> Tuple[str, str]:
    stripped = para_text.strip()
    if (
        preserve_inline_formatting
        and _REF_BRACKET_LABEL_RE.match(stripped)
        and not is_kaiti
        and (not custom_style or custom_style == style_mapping.get("body"))
    ):
        if template_style_names and "標粗" in template_style_names:
            return "標粗", f'::: {{custom-style="標粗"}}\n{stripped}\n:::'
        return "", f"**{stripped}**"
    if custom_style:
        return custom_style, f'::: {{custom-style="{custom_style}"}}\n{para_text}\n:::'
    if is_kaiti:
        kaiti_style = style_mapping.get("kaiti") or "楷體2"
        return kaiti_style, f'::: {{custom-style="{kaiti_style}"}}\n{para_text}\n:::'
    body_style = style_mapping.get("body")
    if body_style:
        return body_style, f'::: {{custom-style="{body_style}"}}\n{para_text}\n:::'
    return "", para_text


def _emit_trailing_heading_if_present(
    trailing_h_text: str,
    page_num: int,
    para_bbox: Any,
    dominant_font: str,
    avg_size: float,
    style_mapping: Dict[str, str],
    page_paragraphs: List[str],
    layout_records: List[Dict[str, Any]],
    audit_data: Dict[str, Any],
    has_part_level: bool = False,
) -> None:
    if not trailing_h_text:
        return
    if _H3_DECIMAL_RE.match(trailing_h_text):
        h_lvl = 4 if has_part_level else 3
    else:
        h_lvl = 3 if has_part_level else 2
    h_style = style_mapping.get(f"h{h_lvl}")
    h_md = f"{'#' * h_lvl} {trailing_h_text}"
    page_paragraphs.append(h_md)
    audit_data["headings_detected"].append({"page": page_num, "level": f"H{h_lvl}", "text": trailing_h_text})
    layout_records.append({
        "type": "heading",
        "page_num": page_num,
        "level": h_lvl,
        "title": trailing_h_text,
        "raw_text": h_md,
        "bbox": para_bbox,
        "font_name": dominant_font,
        "font_size": avg_size,
        "custom_style": h_style or "",
    })


def _flush_accumulated_paragraph(
    state: Dict[str, Any],
    page_num: int,
    body_font: str,
    body_size: float,
    style_mapping: Dict[str, str],
    page_paragraphs: List[str],
    layout_records: List[Dict[str, Any]],
    audit_data: Dict[str, Any],
    preserve_inline_formatting: bool = False,
    template_style_names: Optional[Set[str]] = None,
    has_part_level: bool = False,
) -> None:
    if not state["lines"]:
        return
    para_text = _splice_paragraph_lines(state["lines"], audit_data)
    trailing_h_text = ""
    m_trail = _TRAILING_HEADING_SPLIT_RE.match(para_text.strip())
    if m_trail:
        para_text = m_trail.group(1).strip()
        trailing_h_text = m_trail.group(2).strip()
    para_text = _normalize_hanzi_spaces(para_text)

    custom_style_val, para_md = _format_styled_paragraph_md(
        para_text,
        state["custom_style"],
        state["is_kaiti"],
        style_mapping,
        preserve_inline_formatting=preserve_inline_formatting,
        template_style_names=template_style_names,
    )
    page_paragraphs.append(para_md)

    para_bbox = _union_bboxes([b.get("bbox") for b in state["contributing_blocks"] if b.get("bbox")])
    dominant_font, avg_size = _compute_dominant_font_and_size(state["contributing_blocks"], body_font, body_size)
    para_rec: Dict[str, Any] = {
        "type": "paragraph",
        "page_num": page_num,
        "raw_text": para_text,
        "md_text": para_md,
        "bbox": para_bbox,
        "font_name": dominant_font,
        "font_size": avg_size,
        "custom_style": custom_style_val,
    }
    layout_records.append(para_rec)
    para_metas = state.get("para_metas_by_id")
    if isinstance(para_metas, dict):
        para_metas[id(para_rec)] = {
            "line_count": len(state["lines"]),
            "last_line_x1": state["last_line_x1"],
            "first_line_bbox": state.get("first_line_bbox"),
            "first_raw_line": state.get("first_raw_line", ""),
        }

    _emit_trailing_heading_if_present(
        trailing_h_text, page_num, para_bbox, dominant_font, avg_size,
        style_mapping, page_paragraphs, layout_records, audit_data,
        has_part_level=has_part_level,
    )
    state["last_flushed_para_text"] = trailing_h_text if trailing_h_text else para_text
    state["lines"] = []
    state["contributing_blocks"] = []
    state["is_kaiti"] = False
    state["custom_style"] = None
    state["first_line_bbox"] = None
    state["first_raw_line"] = ""
    state["prev_caption_cluster_flush"] = False


def _detect_font_mapped_heading_level(
    block_font_role: Optional[str], block_docx_style: Optional[str], is_toc_line: bool, is_ignored_font: bool
) -> int:
    if is_ignored_font or is_toc_line:
        return 0
    if block_font_role:
        role_upper = block_font_role.upper()
        if role_upper in ("H1", "H2", "H3", "H4"):
            return int(role_upper[1])
        return 0
    if block_docx_style:
        if _STYLE_HEADING1_RE.search(block_docx_style):
            return 1
        if _STYLE_HEADING2_RE.search(block_docx_style):
            return 2
        if _STYLE_HEADING3_RE.search(block_docx_style):
            return 3
        if _STYLE_HEADING4_RE.search(block_docx_style):
            return 4
    return 0


def _detect_regex_heading_level(
    bb_text: str,
    clean_for_heading: str,
    has_sentence_punct: bool,
    has_part_level: bool = False,
) -> int:
    if re.search(r'[。！？；，]$', bb_text):
        return 0
    if _H1_PART_RE.match(bb_text) or _H1_SPECIAL_RE.match(bb_text):
        return 1
    if _H1_CHAPTER_RE.match(bb_text):
        return 2 if has_part_level else 1
    if _H2_SECTION_RE.match(bb_text):
        return 3 if has_part_level else 2
    if has_sentence_punct:
        return 0
    if _H3_DECIMAL_RE.match(bb_text):
        return 4 if has_part_level else 3
    if _H2_DECIMAL_RE.match(bb_text) or _H2_INT_SPACE_RE.match(bb_text):
        return 3 if has_part_level else 2
    if _H2_NUM_RE.match(bb_text):
        return 4 if has_part_level else 3
    if _H3_SUB_RE1.match(bb_text) and 2 <= len(clean_for_heading) <= 30:
        return 5 if has_part_level else 4
    return 0


def _detect_geometric_heading_level(
    lines: List[Dict[str, Any]],
    bb_text: str,
    clean_content: str,
    bbox: Sequence[float],
    avg_size: float,
    body_size: float,
    body_font: str,
    is_centered: bool,
    base_x0: float,
    page_w: float,
) -> int:
    if _CHART_TABLE_END_RE.search(bb_text) or _CIRCLED_START_RE.search(bb_text) or re.match(r'^(?:[¡•●◆■※★\-]|·(?!·))', bb_text):
        return 0
    span_fonts = [(s.get("font") or "").split("+", 1)[-1].lower() for l in lines for s in l.get("spans", [])]
    is_heiti_or_bold = any(
        ("hei" in fn or "黑" in fn or "bold" in fn or "bd" in fn or "heavy" in fn or (s.get("flags", 0) & 16))
        for l in lines for s in l.get("spans", [])
        for fn in [(s.get("font") or "").lower()]
    )
    body_font_clean = body_font.lower() if body_font else ""
    cjk_span_fonts = [fn for fn in span_fonts if not any(w in fn for w in ("times", "arial", "helvetica", "georgia", "courier", "symbol"))]
    is_diff_font = bool(body_font_clean and cjk_span_fonts and any(fn != body_font_clean for fn in cjk_span_fonts))
    is_true_centered = bool(
        is_centered and (bbox[0] > base_x0 + 10.0) and abs(bbox[0] - (page_w - bbox[2])) < max(25.0, page_w * 0.08)
    )
    if avg_size >= body_size + 1.5 or (is_true_centered and avg_size >= body_size + 0.5):
        return 2
    if is_heiti_or_bold and (is_diff_font or avg_size >= body_size) and not re.search(r'[的了在]$', clean_content):
        return 3
    if is_true_centered and (is_heiti_or_bold or is_diff_font) and avg_size >= body_size - 0.5 and not re.search(r'[的了在]$', clean_content):
        return 2
    return 0


def _resolve_block_heading_level(
    bb: Dict[str, Any],
    lines: List[Dict[str, Any]],
    bb_text: str,
    bbox: Sequence[float],
    avg_size: float,
    page_num: int,
    page_w: float,
    base_x0: float,
    body_size: float,
    body_font: str,
    toc_index: Dict[str, Any],
    toc_page_offset: List[Any],
    block_font_role: Optional[str],
    block_docx_style: Optional[str],
    has_font_mapping: bool,
    is_ignored_font: bool,
    ai_heading_by_block: Dict[int, Dict[str, Any]],
    has_part_level: bool = False,
    preserve_inline_formatting: bool = False,
) -> Tuple[int, bool, Optional[Dict[str, Any]], bool]:
    is_toc_line = bool(_TOC_LINE_RE.search(bb_text))
    if preserve_inline_formatting and _REF_BRACKET_LABEL_RE.match(bb_text.strip()):
        return 0, False, None, is_toc_line
    clean_for_heading = _CLEAN_FOR_HEADING_RE.sub('', bb_text)
    clean_content = _HEADING_PREFIX_CLEAN_RE.sub('', clean_for_heading)
    has_sentence_punct = bool(_SENTENCE_PUNCT_RE.search(clean_content))
    is_centered = abs(((bbox[0] + bbox[2]) / 2.0) - (page_w / 2.0)) < (page_w * 0.12)

    heading_level = _detect_font_mapped_heading_level(block_font_role, block_docx_style, is_toc_line, is_ignored_font)
    if not heading_level and not is_toc_line and not has_font_mapping and not is_ignored_font:
        is_cand = (
            len(lines) <= 2 and 2 <= len(clean_for_heading) <= 35 and not has_sentence_punct
            and not _LIST_NUM_PREFIX_RE.match(bb_text)
            and not re.match(r'^(?:(?:[¡•●◆■※★\-]|·(?!·))|（?[一二三四五六七八九十\d]+）?[、.·\s]+[是為有在]|[圖表]\s*\d+[-_.]\d+[\s　]+[是為有在])', bb_text)
            and not re.match(r'^[圖图表]\s*\d+[\s\u3000]', bb_text)
        )
        if is_cand and toc_index:
            heading_level = _match_toc_heading(clean_for_heading, page_num, toc_index, toc_page_offset) or _match_toc_heading(bb_text, page_num, toc_index, toc_page_offset)
        if not heading_level:
            heading_level = _detect_regex_heading_level(
                bb_text, clean_for_heading, has_sentence_punct, has_part_level=has_part_level
            )
        if not heading_level and is_cand:
            heading_level = _detect_geometric_heading_level(
                lines, bb_text, clean_content, bbox, avg_size, body_size, body_font, is_centered, base_x0, page_w
            )

    ai_review = ai_heading_by_block.get(id(bb))
    ai_heading_applied = False
    if not heading_level and not has_font_mapping and not is_ignored_font and not is_toc_line and ai_review and ai_review.get("role") == "heading":
        heading_level = ai_review.get("level") or 0
        ai_heading_applied = heading_level in (1, 2, 3, 4)

    return heading_level, ai_heading_applied, ai_review, is_toc_line


def _lookup_caption_style_from_spans(
    lines: List[Dict[str, Any]], font_role_map: Optional[Dict[str, Any]]
) -> Optional[str]:
    if not font_role_map:
        return None
    for span in (sp for ln in lines for sp in ln.get("spans", [])):
        raw_fn = (span.get("font") or "").split("+", 1)[-1]
        size_v = round(span.get("size", 0) * 2) / 2
        for cand in (f"{raw_fn} ({size_v}pt)", f"{raw_fn} ({size_v:.1f}pt)", f"{raw_fn}_{size_v}", raw_fn):
            if cand in font_role_map and font_role_map[cand].get("docx_style"):
                return font_role_map[cand].get("docx_style")
    return None


def _emit_caption_block(
    bb: Dict[str, Any],
    lines: List[Dict[str, Any]],
    bb_text: str,
    bbox: Sequence[float],
    page_num: int,
    body_font: str,
    body_size: float,
    block_docx_style: Optional[str],
    style_mapping: Dict[str, str],
    font_role_map: Optional[Dict[str, Any]],
    page_paragraphs: List[str],
    layout_records: List[Dict[str, Any]],
) -> None:
    caption_style = block_docx_style or style_mapping.get("image_caption") or _lookup_caption_style_from_spans(lines, font_role_map)
    cap_md = f'::: {{custom-style="{caption_style}"}}\n{bb_text}\n:::' if caption_style else f'*{bb_text}*'
    page_paragraphs.append(cap_md)
    c_font, c_size = _compute_dominant_font_and_size([bb], body_font, body_size)
    layout_records.append({
        "type": "caption",
        "page_num": page_num,
        "raw_text": bb_text,
        "md_text": cap_md,
        "bbox": bbox,
        "font_name": c_font,
        "font_size": c_size,
        "custom_style": caption_style or "",
    })


def _resolve_rule_kaiti_status(
    block_font_role: Optional[str],
    block_docx_style: Optional[str],
    has_font_mapping: bool,
    is_ignored_font: bool,
    ai_review: Optional[Dict[str, Any]],
    total_chars: int,
    kaiti_chars: int,
) -> bool:
    if is_ignored_font:
        return False
    if block_font_role and block_font_role.lower() in ("楷體", "楷体", "kaiti", "blockquote"):
        return True
    if block_docx_style and bool(_STYLE_KAI_RE.search(block_docx_style)):
        return True
    if has_font_mapping:
        return False
    if ai_review and ai_review.get("source") == "gemma" and ai_review.get("role") == "quote":
        return True
    return total_chars > 0 and (kaiti_chars / total_chars) > 0.5


def _determine_block_kaiti_status(
    page: Any,
    lines: List[Dict[str, Any]],
    bb_text: str,
    bbox: Sequence[float],
    block_font_role: Optional[str],
    block_docx_style: Optional[str],
    has_font_mapping: bool,
    is_ignored_font: bool,
    ai_review: Optional[Dict[str, Any]],
    ai_kaiti_classifier: Any,
) -> bool:
    total_chars = 0
    kaiti_chars = 0
    block_font_names = set()
    for span in (sp for ln in lines for sp in ln.get("spans", [])):
        span_text = span.get("text", "").strip()
        if not span_text:
            continue
        total_chars += len(span_text)
        font_name = span.get("font", "").lower()
        if font_name:
            block_font_names.add(font_name)
        if "kai" in font_name or "楷" in font_name or "kt" in font_name:
            kaiti_chars += len(span_text)

    is_kaiti = _resolve_rule_kaiti_status(
        block_font_role, block_docx_style, has_font_mapping, is_ignored_font, ai_review, total_chars, kaiti_chars
    )
    if not is_kaiti and not has_font_mapping and not is_ignored_font and ai_kaiti_classifier is not None:
        try:
            is_kaiti = ai_kaiti_classifier.is_block_kaiti(
                page=page, block_bbox=bbox, block_text=bb_text, font_names=list(block_font_names),
            )
        except Exception:
            pass
    return is_kaiti


def _has_unclosed_delimiters(prev_clean: str) -> bool:
    prev_ends_with_open = bool(_OPEN_PUNCT_RE.search(prev_clean))
    unclosed_delims = update_delimiter_stack(prev_clean) if update_delimiter_stack else []
    has_unclosed_cjk_quote = bool(
        len(unclosed_delims) > 0
        or prev_clean.count('《') > prev_clean.count('》')
        or prev_clean.count('“') > prev_clean.count('”')
        or prev_clean.count('（') > prev_clean.count('）')
        or prev_clean.count('(') > prev_clean.count(')')
    )
    return prev_ends_with_open or has_unclosed_cjk_quote


def _evaluate_punctuation_and_indent_break(
    prev_clean: str,
    curr_clean: str,
    first_para_line: str,
    is_indented: bool,
    curr_has_space_indent: bool,
    indent_jump: bool,
    prev_block_was_short_line: bool,
    vertical_gap: float,
    avg_size: float,
) -> bool:
    if vertical_gap > avg_size * 1.5:
        return True
    prev_no_mark = _TRAILING_MARK_RE.sub('', prev_clean)
    prev_has_terminal = bool(_TERMINAL_PUNCT_RE.search(prev_no_mark))
    prev_ends_with_colon = bool(re.search(r'[：:]$', prev_no_mark))
    is_hanging_citation = bool(
        first_para_line
        and re.match(r'^[\[［【]\s*\d+\s*[\]］】]', first_para_line)
        and not re.match(r'^[\[［【]\s*\d+\s*[\]］】]', curr_clean)
    )
    if prev_has_terminal:
        return bool(is_indented or curr_has_space_indent or prev_block_was_short_line or vertical_gap > avg_size * 0.9)
    if prev_ends_with_colon and not is_hanging_citation and (is_indented or curr_has_space_indent or prev_block_was_short_line):
        return True
    if not is_hanging_citation and (is_indented or curr_has_space_indent) and indent_jump and prev_block_was_short_line:
        return True
    return False


def _should_flush_before_block(
    state: Dict[str, Any],
    bb_text: str,
    bbox: Sequence[float],
    avg_size: float,
    base_x0: float,
    max_x1: float,
    is_block_kaiti: bool,
    block_custom_style: Optional[str],
    ai_boundary_override: Any,
    page_num: int,
    audit_data: Dict[str, Any],
    first_line_x0: Optional[float] = None,
    raw_first_line: Optional[str] = None,
    first_line_y0: Optional[float] = None,
    is_caption_cluster: bool = False,
) -> bool:
    if not state["lines"]:
        return False
    if is_caption_cluster or state.get("prev_caption_cluster_flush"):
        return True
    if is_block_kaiti != state["is_kaiti"] or block_custom_style != state["custom_style"]:
        return True
    prev_clean = state["lines"][-1].strip()
    curr_clean = bb_text.strip()
    if curr_clean and (_PARA_STRONG_START_PREFIX_RE.match(curr_clean) or _REF_BRACKET_LABEL_RE.match(curr_clean)):
        return True

    effective_x0 = first_line_x0 if first_line_x0 is not None else bbox[0]
    effective_y0 = first_line_y0 if first_line_y0 is not None else bbox[1]
    space_probe = raw_first_line if raw_first_line is not None else bb_text
    is_indented = (effective_x0 - base_x0) >= max(10.0, avg_size * 1.4)
    curr_has_space_indent = bool(re.match(r'^(?:[\u3000\u2003]| {2,4})', space_probe))
    indent_jump = bool((effective_x0 - state["last_x0"]) >= 5.0)
    vertical_gap = (effective_y0 - state["last_y1"]) if state["last_y1"] > 0 else 0.0
    prev_ref_x1 = state["last_line_x1"] if state["last_line_x1"] > 0 else state["last_x1"]
    prev_short = bool(prev_ref_x1 > 0 and prev_ref_x1 < max_x1 - max(avg_size * 2.0, 20.0))

    accum_text = "".join(state["lines"])
    is_unclosed = len(state["lines"]) <= 6 and _has_unclosed_delimiters(accum_text)
    prev_no_mark = _TRAILING_MARK_RE.sub('', prev_clean)
    first_para_line = state["lines"][0].strip()
    is_hanging_bib = bool(
        first_para_line
        and re.match(r'^[\[［【]\s*\d+\s*[\]］】]', first_para_line)
        and not _TERMINAL_PUNCT_RE.search(prev_no_mark)
        and (not prev_no_mark.endswith(".") or bool(_CROSS_PAGE_ABBREV_DOT_RE.search(prev_no_mark)))
    )
    is_hyphen_wrap = bool(re.search(r'[A-Za-z0-9]-$', prev_clean))

    if curr_clean and _PARA_WEAK_START_PREFIX_RE.match(curr_clean):
        if not (is_unclosed or is_hanging_bib or is_hyphen_wrap):
            return True
    elif curr_clean and _PARA_SPLIT_LINE_RE.match(curr_clean):
        prev_has_term = bool(_TERMINAL_PUNCT_RE.search(prev_no_mark))
        prev_is_short_item = bool(_PARA_SPLIT_LINE_RE.match(prev_clean) and len(prev_clean) <= 25)
        if not (is_unclosed or is_hanging_bib or is_hyphen_wrap) and (
            prev_has_term or prev_short or vertical_gap > avg_size * 0.9 or prev_is_short_item
        ):
            return True

    prev_clean_content = _HEADING_PREFIX_CLEAN_RE.sub('', _CLEAN_FOR_HEADING_RE.sub('', prev_clean))
    prev_is_heading_like = bool(
        not is_unclosed and len(state["lines"]) == 1 and 2 <= len(prev_clean_content) <= 35
        and not _SENTENCE_PUNCT_RE.search(prev_clean_content) and prev_short
        and not re.search(r'[的了在和与]$', prev_clean_content)
    )

    if prev_is_heading_like:
        should_flush = True
    elif is_unclosed:
        should_flush = False
    else:
        should_flush = _evaluate_punctuation_and_indent_break(
            prev_clean, curr_clean, first_para_line,
            is_indented, curr_has_space_indent, indent_jump, prev_short, vertical_gap, avg_size,
        )

    if ai_boundary_override is not None and not is_unclosed and not prev_is_heading_like:
        ai_should_break = ai_boundary_override.get("should_break") if isinstance(ai_boundary_override, dict) else ai_boundary_override
        if type(ai_should_break) is bool:
            should_flush = ai_should_break
        audit_data["ai_layout"]["decisions"].append({
            "page": page_num,
            "type": "boundary",
            "source": "gemma",
            "previous": prev_clean[:120],
            "next": curr_clean[:120],
            "decision": "break" if should_flush else "merge",
            "confidence": ai_boundary_override.get("confidence") if isinstance(ai_boundary_override, dict) else None,
        })
    return should_flush


def _update_state_coords(
    state: Dict[str, Any],
    bbox: Sequence[float],
    last_line_x1: float = 0.0,
    reset_heading: bool = True,
    last_line_y1: Optional[float] = None,
) -> None:
    state["last_x0"] = bbox[0]
    state["last_x1"] = bbox[2]
    state["last_y1"] = last_line_y1 if last_line_y1 is not None else bbox[3]
    state["last_line_x1"] = last_line_x1
    if reset_heading:
        state["last_heading_text"] = ""


def _handle_non_text_flow_item(
    item: Dict[str, Any],
    state: Dict[str, Any],
    page_num: int,
    page_w: float,
    page_h: float,
    body_font: str,
    body_size: float,
    enable_footnotes: bool,
    page_footnotes: List[Dict[str, Any]],
    style_mapping: Dict[str, str],
    all_image_blocks: List[Dict[str, Any]],
    page_paragraphs: List[str],
    layout_records: List[Dict[str, Any]],
    audit_data: Dict[str, Any],
    page: Any = None,
    preserve_inline_formatting: bool = False,
    template_style_names: Optional[Set[str]] = None,
    has_part_level: bool = False,
) -> bool:
    itype = item["type"]
    if itype == "text":
        return False

    _flush_accumulated_paragraph(
        state, page_num, body_font, body_size, style_mapping, page_paragraphs, layout_records, audit_data,
        preserve_inline_formatting=preserve_inline_formatting,
        template_style_names=template_style_names,
        has_part_level=has_part_level,
    )
    item_bbox = item["bbox"]
    _update_state_coords(state, item_bbox, 0.0, reset_heading=True)

    if itype == "figure":
        block_idx, _ = item["data"]
        all_image_blocks.append({"page_num": page_num, "block_idx": block_idx, "bbox": item_bbox, "page_w": page_w, "page_h": page_h})
        fig_raw_md = f"![__IMG_PLACEHOLDER_{page_num}_{block_idx}__]()"
        page_paragraphs.append(fig_raw_md)
        layout_records.append({"type": "figure", "page_num": page_num, "block_idx": block_idx, "raw_md": fig_raw_md, "bbox": item_bbox, "font_name": "figure", "font_size": 10.5})
        return True
    if itype == "figure_group":
        sub_items = item["data"]
        sub_bboxes = item.get("sub_bboxes") or [item_bbox] * len(sub_items)
        placeholders: List[str] = []
        for (block_idx, _), sub_bbox in zip(sub_items, sub_bboxes):
            all_image_blocks.append({"page_num": page_num, "block_idx": block_idx, "bbox": sub_bbox, "page_w": page_w, "page_h": page_h})
            fig_raw_md = f"![__IMG_PLACEHOLDER_{page_num}_{block_idx}__]()"
            placeholders.append(fig_raw_md)
            layout_records.append({
                "type": "figure",
                "page_num": page_num,
                "block_idx": block_idx,
                "raw_md": fig_raw_md,
                "bbox": sub_bbox,
                "font_name": "figure",
                "font_size": 10.5,
            })
        if placeholders:
            page_paragraphs.append(" ".join(placeholders))
        return True
    if itype == "table":
        tbl_md, note_paragraphs = _table_to_markdown_and_notes(
            item["data"], page_footnotes, page_num, page=page
        )
        if tbl_md:
            page_paragraphs.append(tbl_md)
        layout_records.append({"type": "table", "page_num": page_num, "bbox": item_bbox, "raw_md": tbl_md or ""})
        for note_txt in note_paragraphs:
            page_paragraphs.append(note_txt)
            layout_records.append({
                "type": "paragraph",
                "page_num": page_num,
                "bbox": item_bbox,
                "raw_text": note_txt,
                "font_name": body_font,
                "font_size": max(body_size - 1.5, 8.0),
            })
        return True
    if itype == "reconstructed_table":
        rtbl = item["data"]
        tbl_md = rtbl.markdown
        if tbl_md:
            page_paragraphs.append(tbl_md)
        layout_records.append({
            "type": "table", "page_num": page_num, "bbox": item_bbox, "raw_md": tbl_md or "",
            "caption_text": getattr(rtbl, "caption_text", ""),
        })
    return True


def _emit_heading_block(
    bb: Dict[str, Any],
    bb_text: str,
    bbox: Sequence[float],
    cur_last_line_x1: float,
    heading_level: int,
    ai_heading_applied: bool,
    ai_review: Optional[Dict[str, Any]],
    block_docx_style: Optional[str],
    state: Dict[str, Any],
    page_num: int,
    body_font: str,
    body_size: float,
    style_mapping: Dict[str, str],
    page_paragraphs: List[str],
    layout_records: List[Dict[str, Any]],
    audit_data: Dict[str, Any],
    preserve_inline_formatting: bool = False,
    template_style_names: Optional[Set[str]] = None,
    has_part_level: bool = False,
) -> None:
    _flush_accumulated_paragraph(
        state, page_num, body_font, body_size, style_mapping, page_paragraphs, layout_records, audit_data,
        preserve_inline_formatting=preserve_inline_formatting,
        template_style_names=template_style_names,
        has_part_level=has_part_level,
    )
    prev_heading = state["last_heading_text"]
    _update_state_coords(state, bbox, cur_last_line_x1, reset_heading=False)
    if bb_text == prev_heading:
        return
    state["last_heading_text"] = bb_text
    audit_data["headings_detected"].append({
        "page": page_num,
        "level": f"H{heading_level}",
        "text": bb_text,
        "source": "gemma" if ai_heading_applied else "deterministic",
        "confidence": ai_review.get("confidence") if (ai_heading_applied and ai_review) else None,
        "reason": ai_review.get("reason", "") if (ai_heading_applied and ai_review) else "",
    })
    custom_style = block_docx_style or style_mapping.get(f"h{heading_level}")
    formatted_heading = f"{'#' * heading_level} {bb_text}"
    page_paragraphs.append(formatted_heading)
    h_font, h_size = _compute_dominant_font_and_size([bb], body_font, body_size)
    layout_records.append({
        "type": "heading",
        "page_num": page_num,
        "level": heading_level,
        "title": bb_text,
        "raw_text": formatted_heading,
        "bbox": bbox,
        "font_name": h_font,
        "font_size": h_size,
        "custom_style": custom_style or "",
    })


def _is_inline_category_ignored(
    inline_style_mapping: Optional[Dict[str, Any]],
    category: str,
) -> bool:
    if not isinstance(inline_style_mapping, dict):
        return False
    val = inline_style_mapping.get(category)
    if isinstance(val, str):
        return val.strip().lower() in ("ignore", "忽略", "none")
    if isinstance(val, dict):
        for k in ("mode", "action", "style_id", "style"):
            sub_v = val.get(k)
            if isinstance(sub_v, str) and sub_v.strip().lower() in ("ignore", "忽略"):
                return True
    return False


def _classify_line_spans_inline_kinds(
    spans: List[Dict[str, Any]],
    body_size: float,
    inline_style_mapping: Optional[Dict[str, Any]],
    is_block_kaiti: bool,
) -> List[str]:
    kinds = ["plain"] * len(spans)
    sup_ignored = _is_inline_category_ignored(inline_style_mapping, "inline_superscript")
    sub_ignored = _is_inline_category_ignored(inline_style_mapping, "inline_subscript")
    italic_ignored = _is_inline_category_ignored(inline_style_mapping, "inline_italic")

    non_ws = [sp for sp in spans if sp.get("text", "").strip()]
    if not non_ws:
        return kinds

    ref_size = max(float(sp.get("size") or body_size or 10.5) for sp in non_ws)
    norm_spans = [
        sp for sp in non_ws
        if float(sp.get("size") or ref_size) >= ref_size * 0.86 and not (int(sp.get("flags") or 0) & 1)
    ]
    if not norm_spans:
        norm_spans = [sp for sp in non_ws if float(sp.get("size") or ref_size) >= ref_size * 0.86]

    ref_y0s = sorted(float(sp["bbox"][1]) for sp in norm_spans if sp.get("bbox") and len(sp["bbox"]) >= 4)
    ref_y1s = sorted(float(sp["bbox"][3]) for sp in norm_spans if sp.get("bbox") and len(sp["bbox"]) >= 4)
    has_box_ref = bool(ref_y0s and ref_y1s and len(non_ws) >= 2)
    ref_y0 = ref_y0s[len(ref_y0s) // 2] if ref_y0s else 0.0
    ref_y1 = ref_y1s[len(ref_y1s) // 2] if ref_y1s else 0.0
    ref_mid_y = (ref_y0 + ref_y1) * 0.5
    ref_h = max(4.0, ref_y1 - ref_y0)

    ref_origs = sorted(
        float(sp["origin"][1]) for sp in norm_spans
        if sp.get("origin") and len(sp["origin"]) >= 2
    )
    ref_orig_y = ref_origs[len(ref_origs) // 2] if ref_origs else None

    for idx, sp in enumerate(spans):
        sp_txt = sp.get("text", "")
        if not sp_txt or not sp_txt.strip():
            continue
        sp_size = float(sp.get("size") or ref_size)
        sp_flags = int(sp.get("flags") or 0)
        sp_font = str(sp.get("font") or "").split("+", 1)[-1]
        is_cjk_punct_only = bool(re.match(r'^[\s，。、；：！？“”‘’（）《》【】]+$', sp_txt))

        if (
            has_box_ref
            and not is_cjk_punct_only
            and not _CIRCLED_FN_ONLY_RE.match(sp_txt)
        ):
            is_smaller = sp_size <= ref_size * 0.84
            is_sup_flag = bool((sp_flags & 1) and sp_size <= ref_size * 0.92)
            bbox = sp.get("bbox")
            if bbox and len(bbox) >= 4:
                sy0, sy1 = float(bbox[1]), float(bbox[3])
                s_mid_y = (sy0 + sy1) * 0.5
                orig = sp.get("origin")
                orig_dy = (float(orig[1]) - ref_orig_y) if (ref_orig_y is not None and orig and len(orig) >= 2) else None
                is_raised = (
                    (orig_dy is not None and orig_dy <= -max(1.2, ref_size * 0.14))
                    or (s_mid_y <= ref_mid_y - max(1.0, ref_h * 0.12) and sy1 <= ref_y1 - max(0.8, ref_h * 0.10))
                )
                is_lowered = (
                    (orig_dy is not None and orig_dy >= max(1.0, ref_size * 0.12))
                    or (s_mid_y >= ref_mid_y + max(1.0, ref_h * 0.10) and sy0 >= ref_y0 + max(0.8, ref_h * 0.10))
                )
                if (is_smaller and is_raised) or (is_sup_flag and s_mid_y <= ref_mid_y + 0.5):
                    kinds[idx] = "plain" if sup_ignored else "sup"
                    continue
                if is_smaller and is_lowered:
                    kinds[idx] = "plain" if sub_ignored else "sub"
                    continue
            elif is_sup_flag:
                kinds[idx] = "plain" if sup_ignored else "sup"
                continue

        if (
            not italic_ignored
            and not is_block_kaiti
            and not _CJK_KAITI_FONT_RE.search(sp_font)
            and (_ITALIC_FONT_NAME_RE.search(sp_font) or (sp_flags & 2))
            and re.search(r'[A-Za-z]', sp_txt)
            and not re.search(r'[\u4e00-\u9fff]', sp_txt)
        ):
            kinds[idx] = "italic"

    return kinds


def _mask_non_superscript_inline_circled(
    line: Dict[str, Any],
    body_size: float,
) -> Tuple[str, Dict[str, str]]:
    """Mask same-size non-superscript circled symbols inside alphanumeric codes (e.g. `T221⑦∶21`)."""
    spans = [sp for sp in line.get("spans", []) if sp.get("text", "")]
    raw_line = "".join(sp.get("text", "") for sp in spans)
    if not raw_line or not re.search(r'[\u2460-\u24ff\u2780-\u2793\u3251-\u325f]', raw_line):
        return raw_line, {}

    non_ws = [sp for sp in spans if sp.get("text", "").strip()]
    sizes = [float(sp.get("size") or 0.0) for sp in non_ws if float(sp.get("size") or 0.0) > 0]
    ref_size = max(sizes) if sizes else float(body_size or 10.5)
    norm_spans = [
        sp for sp in non_ws
        if float(sp.get("size") or ref_size) >= ref_size * 0.86 and not (int(sp.get("flags") or 0) & 1)
    ]
    ref_y0s = sorted(float(sp["bbox"][1]) for sp in norm_spans if sp.get("bbox") and len(sp["bbox"]) >= 4)
    ref_y1s = sorted(float(sp["bbox"][3]) for sp in norm_spans if sp.get("bbox") and len(sp["bbox"]) >= 4)
    ref_mid_y = ((ref_y0s[len(ref_y0s) // 2] + ref_y1s[len(ref_y1s) // 2]) * 0.5) if (ref_y0s and ref_y1s) else None
    ref_h = max(4.0, (ref_y1s[len(ref_y1s) // 2] - ref_y0s[len(ref_y0s) // 2])) if (ref_y0s and ref_y1s) else ref_size

    placeholders: Dict[str, str] = {}
    out_chars: List[str] = []
    pos = 0
    for sp in spans:
        sp_txt = sp.get("text", "")
        sp_size = float(sp.get("size") or ref_size)
        sp_flags = int(sp.get("flags") or 0)
        bbox = sp.get("bbox")
        is_raised = False
        if bbox and len(bbox) >= 4 and ref_mid_y is not None:
            s_mid = (float(bbox[1]) + float(bbox[3])) * 0.5
            is_raised = s_mid <= ref_mid_y - max(1.0, ref_h * 0.12)
        is_same_size_inline = (sp_size >= ref_size * 0.88) and not (sp_flags & 1) and not is_raised

        for ch_i, ch in enumerate(sp_txt):
            abs_i = pos + ch_i
            if is_same_size_inline and re.match(r'^[\u2460-\u24ff\u2780-\u2793\u3251-\u325f]$', ch):
                prev_c = raw_line[abs_i - 1] if abs_i > 0 else ""
                next_c = raw_line[abs_i + 1] if abs_i + 1 < len(raw_line) else ""
                if (prev_c and re.match(r'[A-Za-z0-9]', prev_c)) or (next_c and re.match(r'[∶:/\\\-]', next_c)):
                    ph = chr(0xF300 + len(placeholders))
                    while ph in raw_line or ph in placeholders:
                        ph = chr(ord(ph) + 1)
                    placeholders[ph] = ch
                    out_chars.append(ph)
                    continue
            out_chars.append(ch)
        pos += len(sp_txt)
    return "".join(out_chars), placeholders


def _replace_numeric_superscript_spans_in_line(
    line: Dict[str, Any],
    body_size: float,
    page_footnotes: List[Dict[str, Any]],
    page_num: int,
) -> Tuple[str, bool]:
    """Replace genuine raised ASCII numeric superscript spans matching `page_footnotes` in-place."""
    spans = [sp for sp in line.get("spans", []) if sp.get("text", "")]
    if not spans or not page_footnotes:
        return "".join(sp.get("text", "") for sp in spans), False
    non_ws = [sp for sp in spans if sp.get("text", "").strip()]
    sizes = [float(sp.get("size") or 0.0) for sp in non_ws if float(sp.get("size") or 0.0) > 0]
    ref_size = max(sizes) if sizes else float(body_size or 10.5)
    norm_spans = [
        sp for sp in non_ws
        if float(sp.get("size") or ref_size) >= ref_size * 0.86 and not (int(sp.get("flags") or 0) & 1)
    ]
    ref_y0s = sorted(float(sp["bbox"][1]) for sp in norm_spans if sp.get("bbox") and len(sp["bbox"]) >= 4)
    ref_y1s = sorted(float(sp["bbox"][3]) for sp in norm_spans if sp.get("bbox") and len(sp["bbox"]) >= 4)
    ref_mid_y = ((ref_y0s[len(ref_y0s) // 2] + ref_y1s[len(ref_y1s) // 2]) * 0.5) if (ref_y0s and ref_y1s) else None
    ref_h = max(4.0, (ref_y1s[len(ref_y1s) // 2] - ref_y0s[len(ref_y0s) // 2])) if (ref_y0s and ref_y1s) else ref_size

    out_parts: List[str] = []
    changed = False
    for idx, sp in enumerate(spans):
        sp_txt = sp.get("text", "")
        stripped = sp_txt.strip()
        if re.fullmatch(r'\d{1,3}', stripped):
            sp_size = float(sp.get("size") or ref_size)
            sp_flags = int(sp.get("flags") or 0)
            bbox = sp.get("bbox")
            is_raised = False
            if bbox and len(bbox) >= 4 and ref_mid_y is not None:
                s_mid = (float(bbox[1]) + float(bbox[3])) * 0.5
                is_raised = s_mid <= ref_mid_y - max(1.0, ref_h * 0.12)
            is_sup = bool((sp_flags & 1 and sp_size <= ref_size * 0.92) or (sp_size <= ref_size * 0.84 and is_raised))
            if is_sup:
                prev_txt = "".join(s.get("text", "") for s in spans[:idx]).rstrip()
                if not re.search(r'(?:\d|cm|mm|km|mg|kg|ml|g|l|m)\s*$', prev_txt, re.I):
                    cand_num = int(stripped)
                    matched_fn = next(
                        (
                            fn for fn in page_footnotes
                            if not fn.get("matched")
                            and fn.get("id") == cand_num
                            and get_footnote_marker_family(str(fn.get("marker", ""))) in {"superscript", "empty"}
                        ),
                        None,
                    )
                    if matched_fn is not None:
                        matched_fn["matched"] = True
                        fn_tag = f"[^p{page_num}_{cand_num}]"
                        out_parts.append(sp_txt.replace(stripped, fn_tag, 1))
                        changed = True
                        continue
        out_parts.append(sp_txt)
    return "".join(out_parts), changed


def _replace_fn_markers_in_line(
    line: Dict[str, Any],
    body_size: float,
    page_footnotes: List[Dict[str, Any]],
    page_num: int,
    preceding_context: str = "",
    locked_family: Optional[str] = None,
    skip_footnotes: bool = False,
) -> str:
    raw_line = "".join(sp.get("text", "") for sp in line.get("spans", []) if sp.get("text", ""))
    if skip_footnotes or not page_footnotes or not raw_line.strip():
        return raw_line
    masked_line, ph_map = _mask_non_superscript_inline_circled(line, body_size)
    if locked_family == "superscript" and not ph_map:
        sup_line, sup_changed = _replace_numeric_superscript_spans_in_line(line, body_size, page_footnotes, page_num)
        if sup_changed:
            masked_line = sup_line
    out_line = _replace_fn_markers_in_text(
        masked_line,
        page_footnotes,
        page_num,
        preceding_context=preceding_context,
        locked_family=locked_family,
    )
    for ph, orig in ph_map.items():
        out_line = out_line.replace(ph, orig)
    return out_line


def _format_line_with_inline_markup(
    line: Dict[str, Any],
    body_size: float,
    page_footnotes: List[Dict[str, Any]],
    page_num: int,
    preceding_ctx: str,
    inline_style_mapping: Optional[Dict[str, Any]],
    is_block_kaiti: bool,
    locked_family: Optional[str] = None,
    skip_footnotes: bool = False,
) -> str:
    spans = [sp for sp in line.get("spans", []) if sp.get("text", "")]
    if not spans:
        return ""
    raw_line = "".join(sp.get("text", "") for sp in spans)
    if not raw_line.strip():
        return ""

    # Run footnote marker substitution FIRST so footnote digits/markers become [^pN_M] plain tokens
    fn_line = _replace_fn_markers_in_line(
        line,
        body_size,
        page_footnotes,
        page_num,
        preceding_context=preceding_ctx,
        locked_family=locked_family,
        skip_footnotes=skip_footnotes,
    )
    span_kinds = _classify_line_spans_inline_kinds(spans, body_size, inline_style_mapping, is_block_kaiti)

    segments: List[Tuple[int, int, str]] = []
    pos = 0
    for sp, kind in zip(spans, span_kinds):
        txt = sp.get("text", "")
        end_pos = pos + len(txt)
        segments.append((pos, end_pos, kind))
        pos = end_pos

    if fn_line == raw_line:
        mapped_chunks: List[List[str]] = [[raw_line[s:e], k] for s, e, k in segments if s < e]
    else:
        fn_tokens: Dict[str, str] = {}

        def _mask_fn_token(m: re.Match[str]) -> str:
            ph = chr(0xF100 + len(fn_tokens))
            while ph in raw_line or ph in fn_tokens:
                ph = chr(ord(ph) + 1)
            fn_tokens[ph] = m.group(0)
            return ph

        fn_masked = re.sub(r'\[\^p\d+_\d+\]', _mask_fn_token, fn_line)
        mapped_chunks = []
        matcher = difflib.SequenceMatcher(None, raw_line, fn_masked, autojunk=False)
        for tag, i1, i2, j1, j2 in matcher.get_opcodes():
            if tag == "equal":
                for s, e, k in segments:
                    ov0 = max(s, i1)
                    ov1 = min(e, i2)
                    if ov0 < ov1:
                        mapped_chunks.append([raw_line[ov0:ov1], k])
            else:
                rep = fn_masked[j1:j2]
                for ch_ph, orig_fn in fn_tokens.items():
                    rep = rep.replace(ch_ph, orig_fn)
                if rep:
                    mapped_chunks.append([rep, "plain"])

    # Bridge single whitespace between consecutive italic spans (e.g. "*in vivo*")
    for idx in range(1, len(mapped_chunks) - 1):
        txt_c, kind_c = mapped_chunks[idx]
        if (
            kind_c == "plain"
            and txt_c
            and not txt_c.strip()
            and mapped_chunks[idx - 1][1] == "italic"
            and mapped_chunks[idx + 1][1] == "italic"
        ):
            mapped_chunks[idx][1] = "italic"

    merged_chunks: List[List[str]] = []
    for txt_c, kind_c in mapped_chunks:
        if not txt_c:
            continue
        if merged_chunks and merged_chunks[-1][1] == kind_c:
            merged_chunks[-1][0] += txt_c
        else:
            merged_chunks.append([txt_c, kind_c])

    out_parts: List[str] = []
    for txt_c, kind_c in merged_chunks:
        if kind_c == "plain":
            out_parts.append(txt_c)
            continue
        m_ws = re.match(r'^(\s*)(.*?)(\s*)$', txt_c, re.DOTALL)
        lead, core, trail = (m_ws.group(1), m_ws.group(2), m_ws.group(3)) if m_ws else ("", txt_c, "")
        if not core:
            out_parts.append(txt_c)
            continue
        if kind_c == "sup":
            out_parts.append(txt_c if _CIRCLED_FN_ONLY_RE.match(core) else f"{lead}<sup>{core}</sup>{trail}")
        elif kind_c == "sub":
            out_parts.append(txt_c if _CIRCLED_FN_ONLY_RE.match(core) else f"{lead}<sub>{core}</sub>{trail}")
        elif kind_c == "italic":
            if "*" in core or not re.search(r'[A-Za-z]', core):
                out_parts.append(txt_c)
            else:
                out_parts.append(f"{lead}*{core}*{trail}")
        else:
            out_parts.append(txt_c)

    return "".join(out_parts).strip()


def _append_block_lines_to_state(
    bb: Dict[str, Any],
    lines: List[Dict[str, Any]],
    state: Dict[str, Any],
    is_block_kaiti: bool,
    block_custom_style: Optional[str],
    page_footnotes: List[Dict[str, Any]],
    page_num: int,
    body_size: float = 10.5,
    preserve_inline_formatting: bool = False,
    inline_style_mapping: Optional[Dict[str, Any]] = None,
    locked_family: Optional[str] = None,
) -> None:
    if not state["lines"]:
        state["is_kaiti"] = is_block_kaiti
        state["custom_style"] = block_custom_style

    skip_fn = bool(bb.get("_is_table_note"))
    block_has_valid_line = False
    for line in lines:
        preceding_ctx = state["lines"][-1] if state["lines"] else state["last_flushed_para_text"]
        if preserve_inline_formatting:
            formatted_line = _format_line_with_inline_markup(
                line,
                body_size,
                page_footnotes,
                page_num,
                preceding_ctx,
                inline_style_mapping,
                is_block_kaiti,
                locked_family=locked_family,
                skip_footnotes=skip_fn,
            )
            if not formatted_line:
                continue
            state["lines"].append(formatted_line)
        else:
            raw_joined = "".join(s.get("text", "") for s in line.get("spans", [])).strip()
            if not raw_joined:
                continue
            replaced_line = _replace_fn_markers_in_line(
                line,
                body_size,
                page_footnotes,
                page_num,
                preceding_context=preceding_ctx,
                locked_family=locked_family,
                skip_footnotes=skip_fn,
            ).strip()
            state["lines"].append(replaced_line)
        block_has_valid_line = True
    if block_has_valid_line:
        state["contributing_blocks"].append(bb)


def _process_text_flow_item(
    item: Dict[str, Any],
    page: Any,
    state: Dict[str, Any],
    page_num: int,
    page_w: float,
    base_x0: float,
    max_x1: float,
    body_font: str,
    body_size: float,
    toc_index: Dict[str, Any],
    toc_page_offset: List[Any],
    font_role_map: Optional[Dict[str, Any]],
    style_mapping: Dict[str, str],
    ai_heading_by_block: Dict[int, Dict[str, Any]],
    ai_boundary_by_item: Dict[str, Any],
    ai_kaiti_classifier: Any,
    page_footnotes: List[Dict[str, Any]],
    page_paragraphs: List[str],
    layout_records: List[Dict[str, Any]],
    audit_data: Dict[str, Any],
    has_part_level: bool = False,
    preserve_inline_formatting: bool = False,
    inline_style_mapping: Optional[Dict[str, Any]] = None,
    template_style_names: Optional[Set[str]] = None,
    locked_family: Optional[str] = None,
) -> None:
    bb = item["data"]
    lines = bb.get("lines", [])
    if not lines:
        return
    raw_first_line = "".join(s.get("text", "") for s in lines[0].get("spans", []))
    first_line_bbox = list(lines[0].get("bbox", bb.get("bbox", [0, 0, 0, 0])))
    bb_text = "".join(s.get("text", "") for l in lines for s in l.get("spans", [])).strip()
    if len(bb_text) >= 4 and len(bb_text) % 2 == 0 and bb_text[:len(bb_text) // 2] == bb_text[len(bb_text) // 2:]:
        bb_text = bb_text[:len(bb_text) // 2]

    sizes = [s.get("size", 0) for l in lines for s in l.get("spans", [])]
    avg_size = sum(sizes) / len(sizes) if sizes else 10.0
    bbox = bb.get("bbox", [0, 0, 0, 0])
    cur_last_line_x1 = lines[-1].get("bbox", bbox)[2] if lines else bbox[2]
    is_toc_line = bool(_TOC_LINE_RE.search(bb_text))

    block_font_role, block_docx_style, block_mapped_by = _lookup_block_font_mapping(lines, font_role_map, is_toc_line=is_toc_line)
    if block_mapped_by == "ai_layout":
        block_font_role, block_docx_style = None, None
    is_ignored_font = bool(block_font_role and str(block_font_role).strip().lower() in ("忽略", "ignore", "none"))
    has_font_mapping = bool((block_font_role or block_docx_style) and not is_ignored_font)

    heading_level, ai_heading_applied, ai_review, _ = _resolve_block_heading_level(
        bb, lines, bb_text, bbox, avg_size, page_num, page_w, base_x0, body_size, body_font,
        toc_index, toc_page_offset, block_font_role, block_docx_style, has_font_mapping, is_ignored_font, ai_heading_by_block,
        has_part_level=has_part_level,
        preserve_inline_formatting=preserve_inline_formatting,
    )
    if heading_level > 0:
        _emit_heading_block(
            bb, bb_text, bbox, cur_last_line_x1, heading_level, ai_heading_applied, ai_review,
            block_docx_style, state, page_num, body_font, body_size, style_mapping, page_paragraphs, layout_records, audit_data,
            preserve_inline_formatting=preserve_inline_formatting,
            template_style_names=template_style_names,
            has_part_level=has_part_level,
        )
        return

    state["last_heading_text"] = ""
    is_block_caption = not is_ignored_font and bool(
        (block_font_role and block_font_role.lower() in ("圖說", "图说", "caption"))
        or (block_docx_style and _STYLE_CAPTION_RE.search(block_docx_style))
    )
    if is_block_caption:
        _flush_accumulated_paragraph(
            state, page_num, body_font, body_size, style_mapping, page_paragraphs, layout_records, audit_data,
            preserve_inline_formatting=preserve_inline_formatting,
            template_style_names=template_style_names,
            has_part_level=has_part_level,
        )
        _emit_caption_block(bb, lines, bb_text, bbox, page_num, body_font, body_size, block_docx_style, style_mapping, font_role_map, page_paragraphs, layout_records)
        _update_state_coords(state, bbox, cur_last_line_x1, reset_heading=False)
        return

    is_block_kaiti = _determine_block_kaiti_status(
        page, lines, bb_text, bbox, block_font_role, block_docx_style, has_font_mapping, is_ignored_font, ai_review, ai_kaiti_classifier,
    )
    block_custom_style = block_docx_style if (has_font_mapping and not is_ignored_font) else None
    ai_boundary_key = item.get("ai_boundary_key")
    ai_boundary_override = ai_boundary_by_item.get(ai_boundary_key) if isinstance(ai_boundary_key, str) else None
    block_core_y0 = _block_first_line_core_y0(bb)
    block_core_y1 = _block_last_line_core_y1(bb)
    is_cap_cluster = bool(bb.get("_caption_cluster_flush"))
    if _should_flush_before_block(
        state, bb_text, bbox, avg_size, base_x0, max_x1, is_block_kaiti, block_custom_style,
        ai_boundary_override, page_num, audit_data,
        first_line_x0=first_line_bbox[0], raw_first_line=raw_first_line,
        first_line_y0=block_core_y0,
        is_caption_cluster=is_cap_cluster,
    ):
        _flush_accumulated_paragraph(
            state, page_num, body_font, body_size, style_mapping, page_paragraphs, layout_records, audit_data,
            preserve_inline_formatting=preserve_inline_formatting,
            template_style_names=template_style_names,
            has_part_level=has_part_level,
        )

    if not state["lines"]:
        state["first_line_bbox"] = first_line_bbox
        state["first_raw_line"] = raw_first_line

    _append_block_lines_to_state(
        bb, lines, state, is_block_kaiti, block_custom_style, page_footnotes, page_num,
        body_size=body_size,
        preserve_inline_formatting=preserve_inline_formatting,
        inline_style_mapping=inline_style_mapping,
        locked_family=locked_family,
    )
    state["prev_caption_cluster_flush"] = is_cap_cluster
    _update_state_coords(state, bbox, cur_last_line_x1, reset_heading=False, last_line_y1=block_core_y1)


def _finalize_page_footnotes(
    page_footnotes: List[Dict[str, Any]],
    page_num: int,
    page_paragraphs: List[str],
    layout_records: List[Dict[str, Any]],
    audit_data: Dict[str, Any],
    orphan_footnotes: Optional[List[Dict[str, Any]]] = None,
) -> None:
    """Emit matched footnotes with unique Pandoc IDs and retain unmatched bottom footnotes in page-bottom prose."""
    orphan_entries: List[Dict[str, Any]] = list(orphan_footnotes or [])
    matched_defs: List[Tuple[int, str, str]] = []
    seen_tags: Set[str] = set()

    for fn in page_footnotes:
        fn_id = fn["id"]
        fn_tag = f"[^p{page_num}_{fn_id}]"
        if not fn.get("matched", False) or fn_tag in seen_tags:
            orphan_entries.append(fn)
            continue
        seen_tags.add(fn_tag)
        audit_data["footnotes_matched"] += 1
        audit_data["footnotes_detail"].append({
            "page": page_num,
            "id": fn_id,
            "status": "MATCHED (雙向匹配精準錨定)",
            "content": str(fn.get("content", ""))[:60],
        })
        matched_defs.append((fn_id, fn_tag, str(fn.get("content", ""))))

    for orph in orphan_entries:
        m_str = str(orph.get("marker", "")).strip()
        c_str = str(orph.get("content", "")).strip()
        raw_para = f"{m_str} {c_str}".strip() if (m_str and c_str) else (m_str or c_str)
        if not raw_para:
            continue
        page_paragraphs.append(raw_para)
        layout_records.append({
            "type": "paragraph",
            "page_num": page_num,
            "bbox": [0.0, 0.0, 0.0, 0.0],
            "raw_text": raw_para,
            "font_name": "footnote_orphan",
            "font_size": 9.0,
        })
        audit_data["footnotes_orphan_kept"] = int(audit_data.get("footnotes_orphan_kept", 0)) + 1
        audit_data["footnotes_detail"].append({
            "page": page_num,
            "id": orph.get("id", 0),
            "status": "ORPHAN_BOTTOM_KEPT_IN_BODY (頁底無正文對應上標，原位保留於頁末內文)",
            "content": raw_para[:60],
        })

    for fn_id, fn_tag, content_txt in matched_defs:
        page_paragraphs.append(f"{fn_tag}: {content_txt}")
        layout_records.append({
            "type": "footnote",
            "page_num": page_num,
            "fn_id": fn_id,
            "tag": fn_tag,
            "content": content_txt,
        })


_CUSTOM_STYLE_DIV_RE = re.compile(
    r'^:::\s*\{custom-style="([^"]+)"\}\s*\n(.*?)\n:::(\s*(?:\[\^p\d+_\d+\]\s*)*)$',
    re.DOTALL,
)
_CROSS_PAGE_ABBREV_DOT_RE = re.compile(
    r'(?:\b(?:p|pp|vol|no|fig|dr|mr|ms|vs|etc|ed|eds|st|ch|sec)|et\s+al|e\.g|i\.e|\b[A-Za-z]\.(?:[A-Za-z]\.)*)\.$',
    re.IGNORECASE,
)


def _unwrap_styled_div(md_text: str) -> Tuple[str, Optional[str], str]:
    """Strip an outer Pandoc custom-style div and return (inner_text, style_name, trailing_tags)."""
    m = _CUSTOM_STYLE_DIV_RE.match(md_text or "")
    if m:
        return m.group(2).strip(), m.group(1), m.group(3).strip()
    return (md_text or "").strip(), None, ""


def _is_cross_page_terminal(text: str) -> bool:
    """Return True if *text* ends with sentence-terminal punctuation rather than a mid-sentence wrap."""
    cleaned = re.sub(r'(?:\[\^p\d+_\d+\])+\s*$', '', text).rstrip()
    no_mark = _TRAILING_MARK_RE.sub('', cleaned)
    if _TERMINAL_PUNCT_RE.search(no_mark):
        return True
    core = re.sub(r'[”’」』）)\]】"\']+$', '', no_mark).rstrip()
    if core.endswith('.') and not _CROSS_PAGE_ABBREV_DOT_RE.search(core):
        return True
    return False


def _find_prev_nonempty_page(
    page_snapshots: List[Dict[str, Any]], start_idx: int
) -> Optional[Dict[str, Any]]:
    idx = start_idx
    while idx >= 0:
        if page_snapshots[idx]["records"]:
            return page_snapshots[idx]
        idx -= 1
    return None


def _get_last_body_record_and_md_idx(snap: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], int]:
    records = snap["records"]
    trailing_fn_count = 0
    for rec in reversed(records):
        if rec.get("type") == "footnote":
            trailing_fn_count += 1
        else:
            break
    body_idx = len(records) - 1 - trailing_fn_count
    md_idx = len(snap["paragraphs"]) - 1 - trailing_fn_count
    if body_idx < 0 or md_idx < 0:
        return None, -1
    return records[body_idx], md_idx


def _should_merge_cross_page_paragraphs(
    prev_snap: Dict[str, Any],
    curr_snap: Dict[str, Any],
    prev_rec: Dict[str, Any],
    curr_rec: Dict[str, Any],
    para_metas_by_id: Dict[int, Dict[str, Any]],
) -> bool:
    if prev_rec.get("type") != "paragraph" or curr_rec.get("type") != "paragraph":
        return False
    if prev_rec.get("custom_style", "") != curr_rec.get("custom_style", ""):
        return False
    if abs(float(prev_rec.get("font_size", 0.0)) - float(curr_rec.get("font_size", 0.0))) > 0.6:
        return False

    prev_text = str(prev_rec.get("raw_text", "")).strip()
    curr_text = str(curr_rec.get("raw_text", "")).strip()
    if not prev_text or not curr_text:
        return False
    if _TOC_LINE_RE.search(prev_text) or _TOC_LINE_RE.search(curr_text):
        return False

    prev_meta = para_metas_by_id.get(id(prev_rec), {})
    curr_meta = para_metas_by_id.get(id(curr_rec), {})

    prev_line_count = int(prev_meta.get("line_count", 1))
    prev_check = re.sub(r'(?:\[\^p\d+_\d+\])+\s*$', '', prev_text).rstrip()
    if _REF_BRACKET_LABEL_RE.match(prev_check) or _REF_BRACKET_LABEL_RE.match(curr_text):
        return False
    is_unclosed = (prev_line_count <= 6) and _has_unclosed_delimiters(prev_check)
    prev_no_mark = _TRAILING_MARK_RE.sub('', prev_check)
    prev_first_line = prev_text.splitlines()[0].strip() if prev_text else ""
    is_hanging_bib = bool(
        prev_first_line
        and re.match(r'^[\[［【]\s*\d+\s*[\]］】]', prev_first_line)
        and not _TERMINAL_PUNCT_RE.search(prev_no_mark)
        and (not prev_no_mark.endswith(".") or bool(_CROSS_PAGE_ABBREV_DOT_RE.search(prev_no_mark)))
    )
    is_hyphen_wrap = bool(re.search(r'[A-Za-z0-9]-$', prev_check))

    if _is_cross_page_terminal(prev_check) and not is_unclosed:
        return False

    prev_clean_content = _HEADING_PREFIX_CLEAN_RE.sub('', _CLEAN_FOR_HEADING_RE.sub('', prev_check))
    prev_last_x1 = float(prev_meta.get("last_line_x1", 0.0))
    prev_max_x1 = float(prev_meta.get("max_x1", prev_snap.get("max_x1", 0.0)))
    prev_body_size = float(prev_snap.get("body_size", 10.5))
    prev_is_short = bool(prev_last_x1 > 0 and prev_last_x1 < prev_max_x1 - max(prev_body_size * 2.0, 20.0))
    if (
        not is_unclosed and prev_line_count == 1 and 2 <= len(prev_clean_content) <= 35
        and not _SENTENCE_PUNCT_RE.search(prev_clean_content) and prev_is_short
        and not re.search(r'[的了在和与]$', prev_clean_content)
    ):
        return False

    if (
        not is_unclosed and prev_last_x1 > 0
        and prev_last_x1 < prev_max_x1 - max(prev_body_size * 4.0, 45.0)
        and not re.search(r'[，,、；;：:\-—]$', prev_check)
    ):
        return False

    if _PARA_STRONG_START_PREFIX_RE.match(curr_text):
        return False
    if _PARA_WEAK_START_PREFIX_RE.match(curr_text) and not (is_unclosed or is_hanging_bib or is_hyphen_wrap):
        return False
    if re.match(rf'^(?:[ⅠⅡⅢⅣⅤ]+(?:级|級)[：:]|{_CLINICAL_FIELD_LABEL_RE})', curr_text):
        return False

    curr_raw_first_line = str(curr_meta.get("first_raw_line", ""))
    if re.match(r'^(?:[\u3000\u2003]| {2,4})', curr_raw_first_line):
        return False

    curr_base_x0 = float(curr_snap.get("base_x0", 65.0))
    curr_page_w = float(curr_snap.get("page_w", 595.0))
    curr_body_size = float(curr_snap.get("body_size", 10.5))
    curr_first_bbox = curr_meta.get("first_line_bbox") or curr_rec.get("bbox") or [0.0, 0.0, 0.0, 0.0]
    if len(curr_first_bbox) >= 4 and (float(curr_first_bbox[0]) - curr_base_x0) >= max(10.0, curr_body_size * 1.4):
        return False

    if len(curr_first_bbox) >= 4:
        is_centered = abs(((float(curr_first_bbox[0]) + float(curr_first_bbox[2])) / 2.0) - (curr_page_w / 2.0)) < (curr_page_w * 0.12)
        if (
            is_centered and (float(curr_first_bbox[0]) > curr_base_x0 + 10.0)
            and abs(float(curr_first_bbox[0]) - (curr_page_w - float(curr_first_bbox[2]))) < max(25.0, curr_page_w * 0.08)
        ):
            return False

    curr_line_count = int(curr_meta.get("line_count", 1))
    curr_clean_content = _HEADING_PREFIX_CLEAN_RE.sub('', _CLEAN_FOR_HEADING_RE.sub('', curr_text))
    if (
        curr_line_count == 1 and 2 <= len(curr_clean_content) <= 35
        and not _SENTENCE_PUNCT_RE.search(curr_clean_content)
        and not re.search(r'[。！？!?…．.]$', curr_text)
    ):
        return False

    return True


def _merge_cross_page_layout_paragraphs(
    page_snapshots: List[Dict[str, Any]],
    para_metas_by_id: Dict[int, Dict[str, Any]],
    audit_data: Dict[str, Any],
) -> None:
    """Merge incomplete prose paragraphs across consecutive pages while preserving layout contracts."""
    if len(page_snapshots) < 2:
        return

    for idx in range(len(page_snapshots) - 1):
        prev_snap = _find_prev_nonempty_page(page_snapshots, idx)
        curr_snap = page_snapshots[idx + 1]
        if prev_snap is None or not curr_snap["records"] or not curr_snap["paragraphs"]:
            continue

        prev_rec, prev_md_idx = _get_last_body_record_and_md_idx(prev_snap)
        curr_rec = curr_snap["records"][0]
        if prev_rec is None or prev_md_idx < 0:
            continue

        if not _should_merge_cross_page_paragraphs(prev_snap, curr_snap, prev_rec, curr_rec, para_metas_by_id):
            continue

        prev_inner, style_name, trailing_tags = _unwrap_styled_div(prev_snap["paragraphs"][prev_md_idx])
        prev_raw = f"{prev_inner}{trailing_tags}" if trailing_tags else (prev_inner or str(prev_rec.get("raw_text", "")).strip())
        curr_inner, _, curr_trailing = _unwrap_styled_div(curr_snap["paragraphs"][0])
        curr_raw = f"{curr_inner}{curr_trailing}" if curr_trailing else (curr_inner or str(curr_rec.get("raw_text", "")).strip())

        if (
            prev_raw.endswith("-")
            or (prev_raw.endswith(("</sup>", "</sub>")) and curr_raw.startswith(("/", "%", "°")))
            or _CJK_END_RE.search(prev_raw)
            or _CJK_START_RE.search(curr_raw)
        ):
            merged_text = _normalize_hanzi_spaces(prev_raw + curr_raw)
            audit_data["paragraphs_reflowed"] += 1
        else:
            merged_text = _normalize_hanzi_spaces(prev_raw + " " + curr_raw)

        effective_style = style_name or str(prev_rec.get("custom_style", ""))
        merged_md = (
            f'::: {{custom-style="{effective_style}"}}\n{merged_text}\n:::'
            if effective_style
            else merged_text
        )

        prev_snap["paragraphs"][prev_md_idx] = merged_md
        prev_rec["raw_text"] = merged_text
        prev_rec["md_text"] = merged_md

        prev_meta = para_metas_by_id.setdefault(id(prev_rec), {})
        curr_meta = para_metas_by_id.get(id(curr_rec), {})
        prev_meta["line_count"] = int(prev_meta.get("line_count", 1)) + int(curr_meta.get("line_count", 1))
        prev_meta["last_line_x1"] = curr_meta.get("last_line_x1", prev_meta.get("last_line_x1", 0.0))
        prev_meta["max_x1"] = curr_snap.get("max_x1", prev_meta.get("max_x1", prev_snap.get("max_x1", 0.0)))

        curr_snap["paragraphs"].pop(0)
        curr_snap["records"].pop(0)


_MARGIN_FOOTER_PAGE_RE = re.compile(
    r"^(?:[·•\-—\s]*\d{1,4}[·•\-—\s]*|(?:第\s*)?\d{1,4}\s*[页頁]|\d+\s*/\s*\d+)$"
)
_CUSTOM_STYLE_ATTR_TAIL_RE = re.compile(r'\s*\{custom-style="[^"]+"\}\s*$')


def _extract_layout_record_plain_text(rec: Dict[str, Any]) -> str:
    rtype = rec.get("type")
    if rtype == "heading":
        return str(rec.get("title", "")).strip()
    raw = str(rec.get("raw_text", "")).strip()
    inner, _, _ = _unwrap_styled_div(raw)
    return inner.strip()


def _extract_para_md_plain_text(md_text: str) -> str:
    inner, _, _ = _unwrap_styled_div((md_text or "").strip())
    inner = inner.lstrip("#").strip()
    return _CUSTOM_STYLE_ATTR_TAIL_RE.sub("", inner).strip()


def _is_margin_running_footer_record(
    rec: Dict[str, Any], page_h: float, crop_bottom: bool = False
) -> bool:
    if rec.get("type") not in ("paragraph", "heading"):
        return False
    txt = _extract_layout_record_plain_text(rec)
    if not txt or "\n" in txt or len(txt) > 30:
        return False
    if is_standalone_page_number_text is not None and is_standalone_page_number_text(txt):
        return True
    if crop_bottom:
        return False
    bbox = rec.get("bbox")
    if not isinstance(bbox, (list, tuple)) or len(bbox) < 4:
        return False
    if float(bbox[1]) < page_h * 0.87:
        return False
    return bool(_MARGIN_FOOTER_PAGE_RE.match(txt))


def _is_margin_running_header_record(
    rec: Dict[str, Any],
    page_h: float,
    body_size: float,
    has_xu_biao_after: bool,
    crop_top: bool = False,
) -> bool:
    if rec.get("type") not in ("paragraph", "heading"):
        return False
    txt = _extract_layout_record_plain_text(rec)
    if not txt or "\n" in txt or len(txt) > 45:
        return False
    if is_standalone_page_number_text is not None and is_standalone_page_number_text(txt):
        return True
    if crop_top:
        return False
    bbox = rec.get("bbox")
    if not isinstance(bbox, (list, tuple)) or len(bbox) < 4:
        return False
    if float(bbox[3]) > page_h * 0.13:
        return False
    if re.match(r"^\s*表\s*\d+", txt) or re.search(r"[。！？!?…；;]$", txt):
        return False
    if re.match(r"^(?:\d+[.、．]|[（(]\d+[)）])", txt):
        return False
    fsize = float(rec.get("font_size") or body_size or 10.5)
    return bool(has_xu_biao_after or fsize <= max(body_size, 10.5) * 1.05)


def _merge_cross_page_layout_tables(page_snapshots: List[Dict[str, Any]]) -> None:
    """
    Merge split tables across consecutive page boundaries when intervening blocks
    between the trailing table and leading table contain at most a '续表'/'續表' marker
    (or zero body paragraphs, ignoring margin running headers/footers), column counts match,
    and either a continuation marker is present or the continuation table's first row repeats
    the prior header row.
    """
    if len(page_snapshots) < 2 or merge_gfm_tables_if_compatible is None or is_continuation_table_marker is None:
        return

    for idx in range(len(page_snapshots) - 1):
        skipped_footer_snaps: List[Dict[str, Any]] = []
        prev_snap: Optional[Dict[str, Any]] = None
        probe_idx = idx
        while probe_idx >= 0:
            cand = page_snapshots[probe_idx]
            if not cand["records"]:
                probe_idx -= 1
                continue
            cand_h = float(cand.get("page_h", 800.0))
            cand_cb = bool(cand.get("crop_bottom", False))
            if all(_is_margin_running_footer_record(r, cand_h, crop_bottom=cand_cb) for r in cand["records"]):
                skipped_footer_snaps.append(cand)
                probe_idx -= 1
                continue
            prev_snap = cand
            break

        curr_snap = page_snapshots[idx + 1]
        if prev_snap is None or not curr_snap["records"] or not curr_snap["paragraphs"]:
            continue

        prev_records = prev_snap["records"]
        prev_page_h = float(prev_snap.get("page_h", 800.0))
        prev_cb = bool(prev_snap.get("crop_bottom", False))
        prev_tbl_rec_idx: Optional[int] = None
        prev_trailing_footer_texts: List[str] = []
        for r_i in range(len(prev_records) - 1, -1, -1):
            rec = prev_records[r_i]
            if rec.get("type") == "table":
                prev_tbl_rec_idx = r_i
                break
            if _is_margin_running_footer_record(rec, prev_page_h, crop_bottom=prev_cb):
                prev_trailing_footer_texts.append(_extract_layout_record_plain_text(rec))
                continue
            break
        if prev_tbl_rec_idx is None:
            continue
        prev_rec = prev_records[prev_tbl_rec_idx]
        prev_raw_md = str(prev_rec.get("raw_md", "")).strip()
        if not prev_raw_md:
            continue

        curr_records = curr_snap["records"]
        curr_page_h = float(curr_snap.get("page_h", 800.0))
        curr_body_size = float(curr_snap.get("body_size", 10.5))
        curr_table_rec_idx: Optional[int] = None
        xu_biao_rec_indices: List[int] = []
        margin_hdr_rec_indices: List[int] = []
        allowed_leading_plain_texts: List[str] = []
        intervening_valid = True
        for r_i, rec in enumerate(curr_records):
            rtype = rec.get("type")
            if rtype == "table":
                curr_table_rec_idx = r_i
                break
            if rtype in ("paragraph", "heading"):
                txt_probe = _extract_layout_record_plain_text(rec)
                if is_continuation_table_marker(txt_probe):
                    xu_biao_rec_indices.append(r_i)
                    allowed_leading_plain_texts.append(txt_probe)
                    if len(xu_biao_rec_indices) > 1:
                        intervening_valid = False
                        break
                    continue
                next_rec = curr_records[r_i + 1] if (r_i + 1) < len(curr_records) else None
                has_xu_biao_next = bool(
                    next_rec is not None
                    and next_rec.get("type") in ("paragraph", "heading")
                    and is_continuation_table_marker(_extract_layout_record_plain_text(next_rec))
                )
                if _is_margin_running_header_record(
                    rec,
                    curr_page_h,
                    curr_body_size,
                    has_xu_biao_next,
                    crop_top=bool(curr_snap.get("crop_top", False)),
                ):
                    margin_hdr_rec_indices.append(r_i)
                    allowed_leading_plain_texts.append(txt_probe)
                    if len(margin_hdr_rec_indices) > 2:
                        intervening_valid = False
                        break
                    continue
            intervening_valid = False
            break

        if not intervening_valid or curr_table_rec_idx is None:
            continue

        curr_rec = curr_records[curr_table_rec_idx]
        curr_raw_md = str(curr_rec.get("raw_md", "")).strip()
        if not curr_raw_md:
            continue

        curr_paras = curr_snap["paragraphs"]
        curr_tbl_md_idx = next(
            (p_i for p_i, p_txt in enumerate(curr_paras) if p_txt.strip() == curr_raw_md),
            None,
        )
        if curr_tbl_md_idx is None:
            continue

        xu_biao_md_indices: List[int] = []
        allowed_hdr_set = set(allowed_leading_plain_texts)
        paras_before_valid = True
        for p_i in range(curr_tbl_md_idx):
            p_raw = str(curr_paras[p_i]).strip()
            if not p_raw:
                continue
            plain_p = _extract_para_md_plain_text(p_raw)
            if is_continuation_table_marker(plain_p):
                xu_biao_md_indices.append(p_i)
                if len(xu_biao_md_indices) > 1:
                    paras_before_valid = False
                    break
            elif plain_p in allowed_hdr_set:
                continue
            else:
                paras_before_valid = False
                break
        if not paras_before_valid:
            continue

        has_xu_biao = bool(
            xu_biao_rec_indices
            or xu_biao_md_indices
            or is_continuation_table_marker(str(curr_rec.get("caption_text", "")))
        )
        merged_md = merge_gfm_tables_if_compatible(
            prev_raw_md,
            curr_raw_md,
            has_continuation_marker=has_xu_biao,
        )
        if merged_md is None:
            continue

        prev_paras = prev_snap["paragraphs"]
        prev_tbl_md_idx = next(
            (p_i for p_i in range(len(prev_paras) - 1, -1, -1) if prev_paras[p_i].strip() == prev_raw_md),
            None,
        )
        if prev_tbl_md_idx is None:
            continue

        # Verify trailing paragraphs on prev_snap match only the bridged margin footers
        trailing_para_count = len(prev_paras) - 1 - prev_tbl_md_idx
        trailing_rec_count = len(prev_records) - 1 - prev_tbl_rec_idx
        if trailing_para_count != trailing_rec_count:
            continue
        if trailing_para_count > 0:
            allowed_footer_set = set(prev_trailing_footer_texts)
            if not all(_extract_para_md_plain_text(prev_paras[k]) in allowed_footer_set for k in range(prev_tbl_md_idx + 1, len(prev_paras))):
                continue

        prev_paras[prev_tbl_md_idx] = merged_md
        prev_rec["raw_md"] = merged_md

        for _ in range(trailing_rec_count):
            prev_paras.pop()
            prev_records.pop()

        for f_snap in skipped_footer_snaps:
            f_snap["records"].clear()
            f_snap["paragraphs"].clear()

        for p_i in range(curr_tbl_md_idx, -1, -1):
            curr_paras.pop(p_i)
        for r_i in range(curr_table_rec_idx, -1, -1):
            curr_records.pop(r_i)


def _body_blocks_have_numeric_superscript_callout(
    body_blocks: Sequence[Dict[str, Any]],
    fn_id: int,
    body_size: float,
) -> bool:
    """Probe PyMuPDF span geometry in `body_blocks` for a raised numeric superscript matching `fn_id`."""
    target = str(int(fn_id))
    for bb in body_blocks:
        if bb.get("_is_table_note"):
            continue
        for ln in bb.get("lines", []):
            spans = [sp for sp in ln.get("spans", []) if sp.get("text", "")]
            if not spans:
                continue
            non_ws = [sp for sp in spans if sp.get("text", "").strip()]
            sizes = [float(sp.get("size") or 0.0) for sp in non_ws if float(sp.get("size") or 0.0) > 0]
            ref_size = max(sizes) if sizes else float(body_size or 10.5)
            norm_spans = [
                sp for sp in non_ws
                if float(sp.get("size") or ref_size) >= ref_size * 0.86 and not (int(sp.get("flags") or 0) & 1)
            ]
            ref_y0s = sorted(float(sp["bbox"][1]) for sp in norm_spans if sp.get("bbox") and len(sp["bbox"]) >= 4)
            ref_y1s = sorted(float(sp["bbox"][3]) for sp in norm_spans if sp.get("bbox") and len(sp["bbox"]) >= 4)
            ref_mid_y = ((ref_y0s[len(ref_y0s) // 2] + ref_y1s[len(ref_y1s) // 2]) * 0.5) if (ref_y0s and ref_y1s) else None
            ref_h = max(4.0, (ref_y1s[len(ref_y1s) // 2] - ref_y0s[len(ref_y0s) // 2])) if (ref_y0s and ref_y1s) else ref_size
            for idx, sp in enumerate(spans):
                if sp.get("text", "").strip() != target:
                    continue
                sp_size = float(sp.get("size") or ref_size)
                sp_flags = int(sp.get("flags") or 0)
                bbox = sp.get("bbox")
                is_raised = False
                if bbox and len(bbox) >= 4 and ref_mid_y is not None:
                    s_mid = (float(bbox[1]) + float(bbox[3])) * 0.5
                    is_raised = s_mid <= ref_mid_y - max(1.0, ref_h * 0.12)
                if (sp_flags & 1 and sp_size <= ref_size * 0.92) or (sp_size <= ref_size * 0.84 and is_raised):
                    prev_txt = "".join(s.get("text", "") for s in spans[:idx]).rstrip()
                    if not re.search(r'(?:\d|cm|mm|km|mg|kg|ml|g|l|m)\s*$', prev_txt, re.I):
                        return True
    return False


def _resolve_page_footnotes_and_restore(
    body_blocks: List[Dict[str, Any]],
    footnote_blocks: List[Dict[str, Any]],
    enable_footnotes: bool,
    fn_rule_y: Optional[float],
    open_footnote_ctx: Optional[List[Optional[Dict[str, Any]]]],
    *,
    locked_family: Optional[str] = None,
    body_size: float = 10.5,
    orphan_footnotes_out: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], bool]:
    """
    Resolve parsed footnote candidates against body callouts:
    - Merge unmarked continuation below separator rule into previous page's open footnote.
    - Strictly pair each bottom footnote with a non-table body callout matching `locked_family`.
    - Retain orphan bottom footnotes (below separator rule with no body callout) at bottom of page body.
    - Restore unverified/non-selected candidate blocks back to `body_blocks` in reading order.
    """
    if not enable_footnotes or not footnote_blocks:
        return body_blocks, [], False

    non_table_note_body = [bb for bb in body_blocks if not bb.get("_is_table_note")]
    body_texts = [
        "\n".join(_mask_non_superscript_inline_circled(ln, body_size)[0].strip() for ln in bb.get("lines", [])).strip()
        for bb in non_table_note_body
    ]
    raw_footnotes = _parse_page_footnotes_from_blocks(
        footnote_blocks, body_texts=body_texts, locked_family=locked_family
    )
    continued_prev = False
    consumed_continuation_ids: Set[int] = set()

    if (
        fn_rule_y is not None
        and raw_footnotes
        and not str(raw_footnotes[0].get("marker", "")).strip()
        and open_footnote_ctx is not None
        and open_footnote_ctx[0] is not None
    ):
        cont_fn = raw_footnotes.pop(0)
        consumed_continuation_ids.update(id(b) for b in cont_fn.get("source_blocks", []))
        cont_text = str(cont_fn.get("content", "")).strip()
        if cont_text:
            ctx = open_footnote_ctx[0]
            prev_snap = ctx["snap"]
            prev_tag = ctx["fn_tag"]
            prefix_tag = f"{prev_tag}: "
            for p_i in range(len(prev_snap["paragraphs"]) - 1, -1, -1):
                if prev_snap["paragraphs"][p_i].startswith(prefix_tag):
                    prev_snap["paragraphs"][p_i] = prev_snap["paragraphs"][p_i].rstrip() + " " + cont_text
                    break
            for r_i in range(len(prev_snap["records"]) - 1, -1, -1):
                rec = prev_snap["records"][r_i]
                if rec.get("type") == "footnote" and rec.get("tag") == prev_tag:
                    rec["content"] = (str(rec.get("content", "")).rstrip() + " " + cont_text).strip()
                    break
            continued_prev = True

    verified_footnotes: List[Dict[str, Any]] = []
    unverified_entries: List[Dict[str, Any]] = []
    seen_verified_ids: Set[int] = set()

    for fn in raw_footnotes:
        m_str = str(fn.get("marker", "")).strip()
        fn_id = fn.get("id")
        if not m_str:
            unverified_entries.append(fn)
            continue
        m_fam = get_footnote_marker_family(m_str)
        if locked_family is not None and m_fam != locked_family:
            unverified_entries.append(fn)
            continue

        int_id = int(fn_id) if fn_id is not None else 1
        has_callout = has_body_callout_for_footnote(
            body_texts, m_str, int_id, locked_family=locked_family
        )
        if not has_callout and (locked_family == "superscript" or m_fam == "superscript"):
            has_callout = _body_blocks_have_numeric_superscript_callout(
                non_table_note_body, int_id, body_size
            )

        if has_callout and int_id not in seen_verified_ids:
            seen_verified_ids.add(int_id)
            verified_footnotes.append(fn)
        elif fn_rule_y is not None and orphan_footnotes_out is not None and m_fam in STRONG_MARKER_FAMILIES:
            orphan_footnotes_out.append(fn)
        else:
            unverified_entries.append(fn)

    if unverified_entries:
        consumed_ids = {id(b) for fn in verified_footnotes for b in fn.get("source_blocks", [])}
        if orphan_footnotes_out:
            consumed_ids.update(id(b) for fn in orphan_footnotes_out for b in fn.get("source_blocks", []))
        consumed_ids.update(consumed_continuation_ids)
        restored_seen: Set[int] = set()
        restored_blocks: List[Dict[str, Any]] = []
        for fn in unverified_entries:
            fn_blocks = fn.get("source_blocks", [])
            if (
                orphan_footnotes_out is not None
                and fn_blocks
                and any(id(b) in consumed_ids for b in fn_blocks)
                and str(fn.get("marker", "")).strip()
                and get_footnote_marker_family(str(fn.get("marker", "")).strip()) in STRONG_MARKER_FAMILIES
                and (locked_family is None or get_footnote_marker_family(str(fn.get("marker", "")).strip()) == locked_family)
            ):
                orphan_footnotes_out.append(fn)
                continue
            for b in fn_blocks:
                bid = id(b)
                if bid not in consumed_ids and bid not in restored_seen:
                    restored_seen.add(bid)
                    restored_blocks.append(b)
        if restored_blocks:
            body_blocks = _sort_blocks_by_row_and_x(list(body_blocks) + restored_blocks, y_tol=5.0)

    return body_blocks, verified_footnotes, continued_prev


def _process_single_pdf_page_layout(
    page: Any,
    page_num: int,
    body_size: float,
    body_font: str,
    toc_index: Dict[str, Any],
    toc_page_offset: List[Any],
    style_mapping: Dict[str, Any],
    font_role_map: Optional[Dict[str, Any]],
    enable_footnotes: bool,
    strip_headers_heuristic: bool,
    ai_kaiti_classifier: Any,
    ai_font_decision_cache: Dict[str, Dict[str, Any]],
    retained_font_suggestions: Dict[str, Dict[str, Any]],
    final_md_pages: List[str],
    all_image_blocks: List[Dict[str, Any]],
    layout_records: List[Dict[str, Any]],
    audit_data: Dict[str, Any],
    para_metas_by_id: Optional[Dict[int, Dict[str, Any]]] = None,
    page_snapshots: Optional[List[Dict[str, Any]]] = None,
    has_part_level: bool = False,
    preserve_inline_formatting: bool = False,
    inline_style_mapping: Optional[Dict[str, Any]] = None,
    template_style_names: Optional[Set[str]] = None,
    raw_body_size: Optional[float] = None,
    open_footnote_ctx: Optional[List[Optional[Dict[str, Any]]]] = None,
    locked_family: Optional[str] = None,
) -> None:
    page_h = page.rect.height
    page_w = page.rect.width
    blocks = _split_merged_heading_blocks(page.get_text("dict").get("blocks", []))

    table_bboxes: List[Any] = []
    page_tables = _detect_bordered_page_tables(page, page_w, page_h, table_bboxes)
    reconstructed_tables = _detect_three_line_tables(page, blocks, table_bboxes)

    crop_info = _get_page_crop_info(page)
    is_cropped = bool(crop_info["is_cropped"])
    eff_raw_body_size = float(raw_body_size if raw_body_size is not None else body_size)
    col_bounds = _estimate_body_column_x_bounds(blocks, page_w, page_h=page_h, is_cropped=is_cropped)
    fn_rule_y = (
        _detect_footnote_separator_y(
            page, blocks, col_bounds, page_w, page_h, table_bboxes, eff_raw_body_size, locked_family=locked_family
        )
        if enable_footnotes
        else None
    )

    body_blocks, footnote_blocks, figure_blocks = _partition_page_blocks(
        blocks,
        page_w,
        page_h,
        body_size,
        enable_footnotes,
        strip_headers_heuristic,
        table_bboxes,
        audit_data,
        is_cropped=is_cropped,
        raw_body_size=eff_raw_body_size,
        font_role_map=font_role_map,
        fn_rule_y=fn_rule_y,
        col_bounds=col_bounds,
        crop_info=crop_info,
        locked_family=locked_family,
    )
    orphan_footnotes: List[Dict[str, Any]] = []
    body_blocks, page_footnotes, continued_prev = _resolve_page_footnotes_and_restore(
        body_blocks,
        footnote_blocks,
        enable_footnotes,
        fn_rule_y,
        open_footnote_ctx,
        locked_family=locked_family,
        body_size=eff_raw_body_size,
        orphan_footnotes_out=orphan_footnotes,
    )
    eff_page_locked_family = locked_family
    if eff_page_locked_family is None and page_footnotes:
        f_fam = get_footnote_marker_family(str(page_footnotes[0].get("marker", "")))
        if f_fam in STRONG_MARKER_FAMILIES:
            eff_page_locked_family = f_fam
    if enable_footnotes and page_footnotes:
        body_blocks = _attach_detached_superscript_footnotes(
            body_blocks, body_size, page_footnotes, locked_family=eff_page_locked_family
        )
    body_blocks = _stitch_body_lines_into_blocks(
        body_blocks, body_size, figure_blocks=figure_blocks, page_w=page_w, font_role_map=font_role_map
    )
    base_x0, max_x1 = _compute_page_x_margins(body_blocks, page_w)
    flow_items = _build_interleaved_flow_items(body_blocks, figure_blocks, page_tables, reconstructed_tables)
    flow_items = _organize_figure_groups_and_captions(flow_items, body_font, body_size)
    flow_items = _isolate_wraparound_figures_and_captions(
        flow_items, page_w, body_font, body_size, font_role_map=font_role_map
    )
    ai_heading_by_block = _review_page_ai_heading_candidates(
        body_blocks, page_num, page_w, body_size, body_font, font_role_map,
        style_mapping, ai_font_decision_cache, retained_font_suggestions, audit_data,
    )

    page_paragraphs: List[str] = []
    page_records: List[Dict[str, Any]] = []
    ai_boundary_by_item: Dict[str, Any] = {}
    state: Dict[str, Any] = {
        "lines": [],
        "contributing_blocks": [],
        "is_kaiti": False,
        "custom_style": None,
        "last_x0": 0.0,
        "last_x1": 0.0,
        "last_y1": 0.0,
        "last_line_x1": 0.0,
        "last_heading_text": "",
        "last_flushed_para_text": "",
        "first_line_bbox": None,
        "first_raw_line": "",
        "prev_caption_cluster_flush": False,
        "para_metas_by_id": para_metas_by_id,
    }

    for item in flow_items:
        if _handle_non_text_flow_item(
            item, state, page_num, page_w, page_h, body_font, body_size, enable_footnotes,
            page_footnotes, style_mapping, all_image_blocks, page_paragraphs, page_records, audit_data,
            page=page,
            preserve_inline_formatting=preserve_inline_formatting,
            template_style_names=template_style_names,
            has_part_level=has_part_level,
        ):
            continue
        _process_text_flow_item(
            item, page, state, page_num, page_w, base_x0, max_x1, body_font, body_size,
            toc_index, toc_page_offset, font_role_map, style_mapping, ai_heading_by_block,
            ai_boundary_by_item, ai_kaiti_classifier, page_footnotes, page_paragraphs, page_records, audit_data,
            has_part_level=has_part_level,
            preserve_inline_formatting=preserve_inline_formatting,
            inline_style_mapping=inline_style_mapping,
            template_style_names=template_style_names,
            locked_family=eff_page_locked_family,
        )

    _flush_accumulated_paragraph(
        state, page_num, body_font, body_size, style_mapping, page_paragraphs, page_records, audit_data,
        preserve_inline_formatting=preserve_inline_formatting,
        template_style_names=template_style_names,
        has_part_level=has_part_level,
    )
    _finalize_page_footnotes(
        page_footnotes,
        page_num,
        page_paragraphs,
        page_records,
        audit_data,
        orphan_footnotes=orphan_footnotes,
    )
    if page_snapshots is not None:
        wide_boxes = [
            b.get("bbox", [0, 0, 0, 0])
            for b in body_blocks
            if (b.get("bbox", [0, 0, 0, 0])[2] - b.get("bbox", [0, 0, 0, 0])[0]) >= page_w * 0.35
        ]
        snap_base_x0 = min((bx[0] for bx in wide_boxes), default=base_x0)
        snap_max_x1 = max((bx[2] for bx in wide_boxes), default=max_x1)
        page_snapshots.append({
            "page_num": page_num,
            "page_w": page_w,
            "page_h": page_h,
            "base_x0": snap_base_x0,
            "max_x1": snap_max_x1,
            "body_size": body_size,
            "crop_top": bool(crop_info["crop_top"]),
            "crop_bottom": bool(crop_info["crop_bottom"]),
            "paragraphs": page_paragraphs,
            "records": page_records,
        })
        if open_footnote_ctx is not None:
            if page_footnotes:
                last_fn_tag = f"[^p{page_num}_{page_footnotes[-1]['id']}]"
                open_footnote_ctx[0] = {
                    "snap": page_snapshots[-1],
                    "fn_tag": last_fn_tag,
                }
            elif not continued_prev:
                open_footnote_ctx[0] = None
    else:
        layout_records.extend(page_records)
        if page_paragraphs:
            final_md_pages.append("\n\n".join(page_paragraphs))
        if open_footnote_ctx is not None and not continued_prev:
            open_footnote_ctx[0] = None


def _detect_front_matter_page_indices(doc: fitz.Document) -> Set[int]:
    """
    Identify 0-based page indices belonging strictly to TOC pages or leading
    copyright/CIP pages (pages 1..6 matching >= 3 copyright keywords).
    Never truncates forward to Chapter 1.
    """
    skip_indices: Set[int] = set()
    total_pages = len(doc)
    if find_toc_pages_vector is not None:
        try:
            toc_start, toc_end = find_toc_pages_vector(doc)
            if toc_start is not None:
                end_i = toc_end if toc_end is not None else toc_start
                for p_i in range(max(0, int(toc_start)), min(total_pages, int(end_i) + 1)):
                    skip_indices.add(p_i)
        except Exception:
            pass

    for p_i in range(min(total_pages, 6)):
        if p_i in skip_indices:
            continue
        try:
            page_text = _clean_control_chars(str(getattr(doc[p_i], "get_text")("text") or ""))
        except Exception:
            continue
        compact = re.sub(r'\s+', '', page_text).lower()
        hits = sum(
            1 for kw_group in _FRONT_MATTER_COPYRIGHT_GROUPS
            if any(kw.lower() in compact for kw in kw_group)
        )
        if hits >= 3:
            skip_indices.add(p_i)
    return skip_indices


def _load_font_and_inline_mappings(
    fonts_json_path: Optional[str],
    style_mapping: Dict[str, Any],
    explicit_inline_mapping: Optional[Dict[str, Any]],
) -> Tuple[Dict[str, Any], Dict[str, Any], Optional[str]]:
    active_fonts = fonts_json_path if fonts_json_path is not None else _fonts_json
    if active_fonts is None:
        active_fonts = _DEFAULT_CONFIG_FONTS_JSON

    font_role_map: Dict[str, Any] = {}
    inline_from_fonts: Dict[str, Any] = {}

    for mod_prefix in ("src.scripts.pdf_font_analyzer", "scripts.pdf_font_analyzer"):
        try:
            mod = __import__(mod_prefix, fromlist=["get_font_role_map", "load_inline_style_mapping"])
            get_fn = getattr(mod, "get_font_role_map", None)
            if callable(get_fn):
                raw_map = get_fn(active_fonts)
                if isinstance(raw_map, dict):
                    font_role_map = {
                        k: v for k, v in raw_map.items()
                        if isinstance(k, str) and not k.startswith("_")
                    }
            load_inline_fn = getattr(mod, "load_inline_style_mapping", None)
            if callable(load_inline_fn):
                raw_inline = load_inline_fn(active_fonts)
                if isinstance(raw_inline, dict):
                    inline_from_fonts = raw_inline
            break
        except Exception:
            continue

    if not inline_from_fonts and active_fonts and os.path.isfile(active_fonts):
        is_default_cfg = (
            os.path.normcase(os.path.abspath(active_fonts))
            == os.path.normcase(os.path.abspath(_DEFAULT_CONFIG_FONTS_JSON))
        )
        if not is_default_cfg:
            try:
                with open(active_fonts, "r", encoding="utf-8") as f:
                    raw_json = json.load(f)
                if isinstance(raw_json, dict) and isinstance(raw_json.get("_inline_style_mapping"), dict):
                    inline_from_fonts = dict(raw_json["_inline_style_mapping"])
            except Exception:
                pass

    merged_inline: Dict[str, Any] = {}
    if inline_from_fonts:
        merged_inline.update(inline_from_fonts)
    sm_inline = style_mapping.get("inline_style_mapping") if isinstance(style_mapping, dict) else None
    if isinstance(sm_inline, dict):
        merged_inline.update(sm_inline)
    if isinstance(explicit_inline_mapping, dict):
        merged_inline.update(explicit_inline_mapping)

    return font_role_map, merged_inline, active_fonts


def _parse_pdf_layout_flow(
    doc: fitz.Document,
    pdf_name: str = "",
    style_mapping: Optional[Dict[str, Any]] = None,
    font_role_map: Optional[Dict[str, Any]] = None,
    enable_footnotes: bool = True,
    ai_kaiti_classifier: Optional[Any] = None,
    progress_callback: Optional[Callable[[int, str], None]] = None,
    page_range: Optional[Tuple[int, int]] = None,
    strip_headers_heuristic: bool = False,
    preserve_inline_formatting: bool = False,
    inline_style_mapping: Optional[Dict[str, Any]] = None,
    template_style_names: Optional[Set[str]] = None,
    strip_front_matter: bool = False,
    footnote_mode: Optional[str] = None,
) -> Tuple[List[str], List[Dict[str, Any]], Dict[str, Any], List[Dict[str, Any]]]:
    """
    純記憶體版面與流式閱讀解析核心 (Pure Parsing Core)。
    """
    style_map = style_mapping or {}
    total_pages = len(doc)

    doc_profile = build_document_profile(doc)
    body_size = doc_profile.get("body_size", 10.5)
    raw_body_size = float(doc_profile.get("raw_body_size", body_size) or body_size)
    body_font = doc_profile.get("body_font", "")
    toc_index = doc_profile.get("toc_index", {})
    toc_page_offset = [0 if doc_profile.get("is_native_toc") else None]
    has_part_level = bool(doc_profile.get("has_part_level", False))
    if toc_index:
        print(f"[DocProfile] 成功建立標題索引共 {len(toc_index)} 筆 (原生書籤: {doc_profile.get('is_native_toc')})，正文基準: {body_size}pt / '{body_font}'")

    front_matter_skip_indices = _detect_front_matter_page_indices(doc) if strip_front_matter else set()

    retained_font_suggestions: Dict[str, Dict[str, Any]] = {}
    ai_font_decision_cache = _build_ai_font_decision_cache(font_role_map)
    audit_data = _init_layout_audit_data(pdf_name, total_pages, style_map, retained_font_suggestions, doc_profile)

    final_md_pages: List[str] = []
    all_image_blocks: List[Dict[str, Any]] = []
    layout_records: List[Dict[str, Any]] = []
    para_metas_by_id: Dict[int, Dict[str, Any]] = {}
    page_snapshots: List[Dict[str, Any]] = []
    open_footnote_ctx: List[Optional[Dict[str, Any]]] = [None]

    start_page_idx = max(0, page_range[0] - 1) if page_range else 0
    end_page_idx = min(total_pages, page_range[1]) if page_range else total_pages

    eff_footnote_mode = normalize_footnote_mode(footnote_mode, no_footnote=not enable_footnotes)
    eff_enable_footnotes = eff_footnote_mode != "none"
    locked_family: Optional[str] = eff_footnote_mode if eff_footnote_mode in LOCKED_FOOTNOTE_MODES else None
    audit_data["footnote_mode"] = eff_footnote_mode
    audit_data["footnote_locked_family"] = locked_family

    for page_idx in range(start_page_idx, end_page_idx):
        if page_idx in front_matter_skip_indices:
            continue
        page_num = page_idx + 1
        if progress_callback:
            progress_callback(int((page_num / total_pages) * 85), f"[INFO] 正在解析第 {page_num}/{total_pages} 頁 (版面/樣式/腳注抽取)...")
        _process_single_pdf_page_layout(
            doc[page_idx], page_num, body_size, body_font, toc_index, toc_page_offset,
            style_map, font_role_map, eff_enable_footnotes, strip_headers_heuristic,
            ai_kaiti_classifier, ai_font_decision_cache, retained_font_suggestions,
            final_md_pages, all_image_blocks, layout_records, audit_data,
            para_metas_by_id=para_metas_by_id, page_snapshots=page_snapshots,
            has_part_level=has_part_level,
            preserve_inline_formatting=preserve_inline_formatting,
            inline_style_mapping=inline_style_mapping,
            template_style_names=template_style_names,
            raw_body_size=raw_body_size,
            open_footnote_ctx=open_footnote_ctx,
            locked_family=locked_family,
        )

    _merge_cross_page_layout_tables(page_snapshots)
    _merge_cross_page_layout_paragraphs(page_snapshots, para_metas_by_id, audit_data)
    for snap in page_snapshots:
        if snap["paragraphs"]:
            final_md_pages.append("\n\n".join(snap["paragraphs"]))
        layout_records.extend(snap["records"])

    try:
        from src.extraction.contracts import validate_layout_records
        validate_layout_records(layout_records)
    except Exception as val_err:
        print(f"[Warning] Layout records contract validation notice: {val_err}")

    return final_md_pages, all_image_blocks, audit_data, layout_records


def process_book_vector_pdf(
    pdf_path,
    output_dir,
    output_stem=None,
    style_mapping=None,
    progress_callback=None,
    no_footnote: bool = False,
    ai_kaiti=None,
    ai_kaiti_threshold=None,
    enable_footnotes: bool = True,
    isolate_images_by_stem: Optional[bool] = None,
    fonts_json_path: Optional[str] = None,
    preserve_inline_formatting: bool = False,
    inline_style_mapping: Optional[Dict[str, Any]] = None,
    template_style_names: Optional[Set[str]] = None,
    strip_front_matter: bool = False,
    footnote_mode: Optional[str] = None,
):
    """
    Extract vector PDF with:
    1. Header / footer removal
    2. Footnote parsing, anchor substitution, and footnote block formatting
    3. Heading level classification (H1-H4) + custom Word style mapping
    4. Paragraph reflow (eliminating PDF line-wrap broken sentences)
    5. Returns audit report data dict
    """
    eff_mode = normalize_footnote_mode(
        footnote_mode, no_footnote=bool(no_footnote or (not enable_footnotes))
    )
    enable_footnotes = eff_mode != "none"
    no_footnote = eff_mode == "none"

    if style_mapping is None:
        style_mapping = {}
    if isinstance(style_mapping, str):
        try:
            style_mapping = json.loads(style_mapping)
        except Exception:
            style_mapping = {}

    font_role_map, effective_inline_mapping, _active_fonts = _load_font_and_inline_mappings(
        fonts_json_path, style_mapping, inline_style_mapping
    )
    if font_role_map:
        print(f"[FontMap] 已載入人工字體對應表，共 {len(font_role_map)} 筆")

    stem = (
        strip_known_doc_extension(output_stem)
        if output_stem
        else strip_known_doc_extension(os.path.basename(pdf_path))
    )
    os.makedirs(output_dir, exist_ok=True)
    out_md_path = os.path.join(output_dir, f"{stem}.md")

    # ── AI Kaiti Classifier 初始化（若啟用且可用）──
    ai_kaiti_classifier = None
    try:
        from config import CFG, AI
        should_enable = ai_kaiti if ai_kaiti is not None else CFG.ai_kaiti_enabled
        if should_enable and AIKaitiClassifier is not None:
            threshold = float(ai_kaiti_threshold if ai_kaiti_threshold is not None else getattr(CFG, "ai_kaiti_threshold", 0.65))
            ai_kaiti_classifier = AIKaitiClassifier(
                api_key=AI.gemini_key or "",
                model=CFG.ai_kaiti_model,
                min_confidence=threshold,
            )
            if ai_kaiti_classifier.is_available:
                print(f"[AI-Kaiti] Gemini Vision 楷體辨識已啟用 (信心閾值: {threshold})")
            else:
                print("[AI-Kaiti] Gemini API Key 未設定，楷體 AI 辨識已停用")
                ai_kaiti_classifier = None
    except ImportError:
        pass

    norm_template_styles = set(template_style_names) if template_style_names is not None else None

    doc = fitz.open(pdf_path)
    try:
        final_md_pages, all_image_blocks, audit_data, _ = _parse_pdf_layout_flow(
            doc=doc,
            pdf_name=os.path.basename(pdf_path),
            style_mapping=style_mapping,
            font_role_map=font_role_map,
            enable_footnotes=enable_footnotes,
            ai_kaiti_classifier=ai_kaiti_classifier,
            progress_callback=progress_callback,
            preserve_inline_formatting=preserve_inline_formatting,
            inline_style_mapping=effective_inline_mapping,
            template_style_names=norm_template_styles,
            strip_front_matter=strip_front_matter,
            footnote_mode=eff_mode,
        )
    finally:
        doc.close()

    retained_suggestions = audit_data.get("ai_layout", {}).get("retained_font_suggestions")
    _active_fonts_out = fonts_json_path if fonts_json_path is not None else _fonts_json
    is_real_config_fonts = bool(
        _active_fonts_out
        and os.path.normcase(os.path.abspath(_active_fonts_out))
        == os.path.normcase(os.path.abspath(_DEFAULT_CONFIG_FONTS_JSON))
    )
    if retained_suggestions and _active_fonts_out and not is_real_config_fonts:
        try:
            from src.scripts.pdf_font_analyzer import save_ai_layout_suggestions_to_fonts_json
            saved_cnt = save_ai_layout_suggestions_to_fonts_json(_active_fonts_out, retained_suggestions)
            if saved_cnt > 0:
                print(f"[FontMap] 已保留 {saved_cnt} 筆 AI 版面預判字型建議至 fonts.json 供人工審核")
        except Exception:
            pass

    # Write final Markdown file
    full_markdown = "\n\n".join(final_md_pages)

    # ── Phase 2: Image Extraction for PyMuPDF (with per-book namespace isolation) ──
    use_stem_subdir = isolate_images_by_stem if isolate_images_by_stem is not None else bool(output_stem)
    images_dir = os.path.join(output_dir, "images", stem) if use_stem_subdir else os.path.join(output_dir, "images")
    image_path_map = {}
    if all_image_blocks:
        try:
            from src.scripts.pdf_image_extractor import extract_pdf_images
            image_path_map = extract_pdf_images(
                pdf_path=pdf_path,
                image_blocks=all_image_blocks,
                output_dir=images_dir,
                progress_callback=progress_callback
            )
            if progress_callback:
                progress_callback(85, f"[INFO] 成功提取 {len(image_path_map)} 張圖片。")
        except Exception as img_err:
            if progress_callback:
                progress_callback(85, f"[WARN] 圖片提取失敗: {img_err}")

    # ── Replace image placeholders with actual paths (A3 line-grouped widths) ──
    def _replace_image_placeholder_lines(text: str) -> str:
        ends_nl = text.endswith("\n")
        out_lines: List[str] = []
        for ln in text.splitlines():
            if "_IMG_PLACEHOLDER_" not in ln:
                out_lines.append(ln)
                continue
            matches = list(_IMG_PLACEHOLDER_RE.finditer(ln))
            if not matches:
                out_lines.append(ln)
                continue
            valid_keys = {
                (int(m.group(1)), int(m.group(2)))
                for m in matches
                if image_path_map.get((int(m.group(1)), int(m.group(2))))
            }
            k = len(valid_keys)
            if k == 0:
                out_lines.append(_IMG_PLACEHOLDER_RE.sub("", ln).strip())
                continue
            width_pct = 80 if k == 1 else min(48, int(92 / k))

            def _repl_match(m: re.Match[str]) -> str:
                key = (int(m.group(1)), int(m.group(2)))
                saved_path = image_path_map.get(key)
                if not saved_path:
                    return ""
                img_rel = os.path.relpath(saved_path, output_dir).replace("\\", "/")
                return f"![]({img_rel}){{width={width_pct}%}}"

            replaced_ln = _IMG_PLACEHOLDER_RE.sub(_repl_match, ln)
            if not _IMG_PLACEHOLDER_RE.sub("", ln).strip():
                replaced_ln = " ".join(replaced_ln.split())
            out_lines.append(replaced_ln)
        joined = "\n".join(out_lines)
        return f"{joined}\n" if ends_nl and not joined.endswith("\n") else joined

    full_markdown = _replace_image_placeholder_lines(full_markdown)
    
    # ── 統一後處理深模組 ──
    from src.extraction.post_processor import postprocess_markdown
    
    full_markdown, rare_char_stats = postprocess_markdown(
        markdown_text=full_markdown,
        pdf_name=os.path.basename(pdf_path),
        output_dir=output_dir,
        style_mapping=style_mapping,
        progress_callback=progress_callback,
        enable_dictionary_postprocess=False
    )
    
    audit_data["rare_char_corrections"] = rare_char_stats.get("corrections_applied", 0)
    audit_data["rare_char_suspicious"] = rare_char_stats.get("suspicious_chars_found", 0)
    
    with open(out_md_path, "w", encoding="utf-8") as f:
        f.write(full_markdown)
    
    # ── AI Kaiti 統計輸出 ──
    if ai_kaiti_classifier is not None:
        stats_summary = ai_kaiti_classifier.get_stats_summary()
        print(f"[AI-Kaiti] {stats_summary}")
        audit_data["ai_kaiti_stats"] = ai_kaiti_classifier.stats
        if progress_callback:
            progress_callback(90, f"[AI-Kaiti] {stats_summary}")
        
    return out_md_path, audit_data


def build_book_ast(
    layout_records: List[Dict[str, Any]],
    image_blocks: List[Dict[str, Any]],
    audit_data: Dict[str, Any],
    pdf_name: str = "",
    total_pages: int = 0,
    doc_profile: Optional[Dict[str, Any]] = None,
    split_level: int = 2,
) -> BookAST:
    """
    Pure builder transforming structured layout records into a BookAST instance
    comprising SectionUnit and ParagraphUnit hierarchies.
    """
    if doc_profile is None:
        doc_profile = audit_data.get("doc_profile", {})

    sections: List[SectionUnit] = []
    current_sec: Optional[SectionUnit] = None
    sec_counter = 0

    def start_new_section(title: str, level: int) -> SectionUnit:
        nonlocal sec_counter
        sec_id = f"sec_{sec_counter:03d}"
        sec_counter += 1
        sec = SectionUnit(
            section_id=sec_id,
            title=title,
            level=level,
            paragraphs=[],
        )
        sections.append(sec)
        return sec

    for rec in layout_records:
        rtype = rec.get("type")
        page_num = rec.get("page_num", 1)

        if rtype == "heading" and rec.get("level", 2) <= split_level:
            # Starts a new section
            heading_title = rec.get("title", "")
            heading_level = rec.get("level", 2)
            current_sec = start_new_section(heading_title, heading_level)

            # Record the heading as paragraph #1 of the section
            p_id = f"{current_sec.section_id}_p001"
            p = ParagraphUnit(
                para_id=p_id,
                raw_text=rec.get("raw_text", f"{'#' * heading_level} {heading_title}"),
                page_num=page_num,
                bbox=rec.get("bbox"),
                font_name=rec.get("font_name", ""),
                font_size=rec.get("font_size", 0.0),
                custom_style=rec.get("custom_style", ""),
            )
            current_sec.paragraphs.append(p)
            continue

        # If no section has been created yet, start a preamble section
        if current_sec is None:
            current_sec = start_new_section("__PREAMBLE__", 0)

        p_idx = len(current_sec.paragraphs) + 1
        p_id = f"{current_sec.section_id}_p{p_idx:03d}"

        if rtype == "heading":
            h_level = rec.get("level", 3)
            h_title = rec.get("title", "")
            p = ParagraphUnit(
                para_id=p_id,
                raw_text=rec.get("raw_text", f"{'#' * h_level} {h_title}"),
                page_num=page_num,
                bbox=rec.get("bbox"),
                font_name=rec.get("font_name", ""),
                font_size=rec.get("font_size", 0.0),
                custom_style=rec.get("custom_style", ""),
            )
            current_sec.paragraphs.append(p)

        elif rtype == "paragraph":
            p = ParagraphUnit(
                para_id=p_id,
                raw_text=rec.get("raw_text", ""),
                page_num=page_num,
                bbox=rec.get("bbox"),
                font_name=rec.get("font_name", ""),
                font_size=rec.get("font_size", 0.0),
                custom_style=rec.get("custom_style", ""),
            )
            current_sec.paragraphs.append(p)

        elif rtype == "caption":
            p = ParagraphUnit(
                para_id=p_id,
                raw_text=rec.get("raw_text", ""),
                page_num=page_num,
                bbox=rec.get("bbox"),
                font_name=rec.get("font_name", ""),
                font_size=rec.get("font_size", 0.0),
                custom_style=rec.get("custom_style", ""),
            )
            current_sec.paragraphs.append(p)

        elif rtype == "figure":
            p = ParagraphUnit(
                para_id=p_id,
                raw_text=f"![__IMG_PLACEHOLDER_{page_num}_{rec.get('block_idx', 0)}__]()",
                page_num=page_num,
                bbox=rec.get("bbox"),
                font_name="image",
                font_size=0.0,
            )
            current_sec.paragraphs.append(p)

        elif rtype == "table":
            p = ParagraphUnit(
                para_id=p_id,
                raw_text=rec.get("raw_md", ""),
                page_num=page_num,
                bbox=rec.get("bbox"),
                font_name="table",
                font_size=0.0,
                caption_text=rec.get("caption_text", ""),
            )
            current_sec.paragraphs.append(p)

        elif rtype == "footnote":
            p = ParagraphUnit(
                para_id=p_id,
                raw_text=f"{rec.get('tag', '')}: {rec.get('content', '')}",
                page_num=page_num,
                bbox=None,
                font_name="footnote",
                font_size=0.0,
            )
            current_sec.paragraphs.append(p)

    # Empty document fallback
    if not sections:
        sections.append(SectionUnit(
            section_id="sec_001",
            title="__DOCUMENT__",
            level=1,
            paragraphs=[],
        ))

    for sec in sections:
        sec.raw_content = sec.effective_content

    return BookAST(
        sections=sections,
        image_blocks=image_blocks,
        audit_data=audit_data,
        pdf_name=pdf_name,
        total_pages=total_pages,
        doc_profile=doc_profile or {},
    )


def extract_book_vector_ast(
    pdf_path: str | Path,
    style_mapping: Optional[Dict[str, Any]] = None,
    progress_callback: Optional[Callable[[int, str], None]] = None,
    no_footnote: bool = False,
    ai_kaiti: Optional[bool] = None,
    ai_kaiti_threshold: Optional[float] = None,
    enable_footnotes: bool = True,
    split_level: int = 2,
    page_range: Optional[Tuple[int, int]] = None,
    fonts_json_path: Optional[str] = None,
    preserve_inline_formatting: bool = False,
    inline_style_mapping: Optional[Dict[str, Any]] = None,
    template_style_names: Optional[Set[str]] = None,
    strip_front_matter: bool = False,
    footnote_mode: Optional[str] = None,
) -> BookAST:
    """
    Extracts vector PDF into a structured BookAST in pure memory.

    Guarantees:
    - Pure read-only operation: performs zero file writes and zero directory creation.
    - Preserves paragraph bbox (72-DPI points), 1-based page_num, font_name, font_size.
    - Strictly releases fitz.Document resource handle on both normal return and exception.
    - Returns exactly one BookAST instance.
    """
    pdf_path_str = str(pdf_path)
    if not os.path.isfile(pdf_path_str):
        raise FileNotFoundError(f"PDF file not found: {pdf_path_str}")

    eff_mode = normalize_footnote_mode(
        footnote_mode, no_footnote=bool(no_footnote or (not enable_footnotes))
    )
    enable_footnotes = eff_mode != "none"
    no_footnote = eff_mode == "none"

    style_map: Dict[str, Any] = {}
    if isinstance(style_mapping, dict):
        style_map = style_mapping
    elif isinstance(style_mapping, str):
        try:
            parsed_sm = json.loads(style_mapping)
            if isinstance(parsed_sm, dict):
                style_map = parsed_sm
        except Exception:
            style_map = {}

    font_role_map, effective_inline_mapping, _ = _load_font_and_inline_mappings(
        fonts_json_path, style_map, inline_style_mapping
    )

    ai_kaiti_classifier = None
    if ai_kaiti and AIKaitiClassifier is not None:
        try:
            from config import CFG, AI
            threshold = float(ai_kaiti_threshold if ai_kaiti_threshold is not None else getattr(CFG, "ai_kaiti_threshold", 0.65))
            ai_kaiti_classifier = AIKaitiClassifier(
                api_key=AI.gemini_key or "",
                model=CFG.ai_kaiti_model,
                min_confidence=threshold,
            )
            if not ai_kaiti_classifier.is_available:
                ai_kaiti_classifier = None
        except Exception:
            ai_kaiti_classifier = None

    norm_template_styles = set(template_style_names) if template_style_names is not None else None

    doc = fitz.open(pdf_path_str)
    try:
        _final_md_pages, all_image_blocks, audit_data, layout_records = _parse_pdf_layout_flow(
            doc=doc,
            pdf_name=os.path.basename(pdf_path_str),
            style_mapping=style_map,
            font_role_map=font_role_map,
            enable_footnotes=enable_footnotes,
            ai_kaiti_classifier=ai_kaiti_classifier,
            progress_callback=progress_callback,
            page_range=page_range,
            preserve_inline_formatting=preserve_inline_formatting,
            inline_style_mapping=effective_inline_mapping,
            template_style_names=norm_template_styles,
            strip_front_matter=strip_front_matter,
            footnote_mode=eff_mode,
        )
        total_pages = len(doc)
    finally:
        doc.close()

    return build_book_ast(
        layout_records=layout_records,
        image_blocks=all_image_blocks,
        audit_data=audit_data,
        pdf_name=os.path.basename(pdf_path_str),
        total_pages=total_pages,
        doc_profile=audit_data.get("doc_profile", {}),
        split_level=split_level,
    )


if not TYPE_CHECKING:
    try:
        from src.pod_studio.section_ast import BookAST, SectionAdapter, SectionUnit, ParagraphUnit
    except ImportError:
        try:
            from pod_studio.section_ast import BookAST, SectionAdapter, SectionUnit, ParagraphUnit
        except ImportError:
            BookAST = Any
            SectionAdapter = Any
            SectionUnit = Any
            ParagraphUnit = Any


__all__ = [
    "process_book_vector_pdf",
    "extract_book_vector_ast",
    "build_book_ast",
    "BookAST",
    "SectionAdapter",
    "SectionUnit",
    "ParagraphUnit",
]
