# -*- coding: utf-8 -*-
"""
Formula Extraction Enhancements (src/extraction/formula_enhancements.py)
========================================================================
Pure helper utilities for formula filtering, nested/multi-line detection
refinement, right-side equation number merging, structural inline complexity
classification, and high-DPI vector crop rendering.
"""

from __future__ import annotations

import re
import statistics
from typing import Any, List, Optional, Sequence, Tuple

import fitz  # PyMuPDF
import numpy as np
from PIL import Image

from src.extraction.contracts import FormulaDetectionContract

BoxTuple = Tuple[float, float, float, float]
_ParsedWord = Tuple[float, float, float, float, str, Optional[Tuple[int, int]]]

# Inline formula LaTeX whitelist: keep structures that cannot be cleanly typeset
# with plain text / basic single superscript-subscript in Word/InDesign.
COMPLEX_INLINE_LATEX_PATTERN: re.Pattern[str] = re.compile(
    r"\\(?:"
    r"d?t?c?frac|sqrt|sum|int|iint|iiint|oint|prod|coprod|lim|limsup|liminf|"
    r"binom|tbinom|dbinom|choose|begin\{|end\{|"
    r"overline|underline|widehat|widetilde|overbrace|underbrace|overset|underset|stackrel|"
    r"vec|overrightarrow|overleftarrow|matrix|pmatrix|bmatrix|vmatrix|cases|aligned|"
    r"left\s*[\(\[\{\|\\]|right\s*[\)\]\}\|\\]"
    r")",
    re.IGNORECASE,
)

# Inline formula Unicode/script fallback pattern for OCR engines (e.g. surya_rec2)
# that emit Unicode math operators instead of backslash LaTeX commands.
COMPLEX_INLINE_UNICODE_PATTERN: re.Pattern[str] = re.compile(
    r"[√∑∫∬∭∮∏∐⋃⋂]|(?:\^.*_|_.*\^)"
)

# Right-side equation number patterns, e.g. (1), (1.1), (2-3), [1.2], (1.1a), （3.2）
EQUATION_NUMBER_PATTERN: re.Pattern[str] = re.compile(
    r"^[\(\[（【]\s*\d+(?:[\.\-－]\d+)*[a-zA-Z]?\s*[\)\]）】]$"
)

_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")
_CJK_TRAILING_PUNCT_RE = re.compile(r"[。，；：、]$")


def should_keep_formula(class_id: int, latex_text: str) -> bool:
    """
    Filters formula extraction results by category and LaTeX/Unicode complexity.

    - `class_id == 1` (isolated): always retained (even when `latex_text` is empty,
      such as when Stage 3 recognition is skipped for isolated formulas).
    - `class_id == 0` (inline): retained when `latex_text` matches either
      `COMPLEX_INLINE_LATEX_PATTERN` or `COMPLEX_INLINE_UNICODE_PATTERN`.
    """
    if class_id == 1:
        return True

    cleaned = (latex_text or "").strip()
    if not cleaned:
        return False

    return bool(
        COMPLEX_INLINE_LATEX_PATTERN.search(cleaned)
        or COMPLEX_INLINE_UNICODE_PATTERN.search(cleaned)
    )


def _parse_pdf_words(
    words: Sequence[Sequence[Any]],
    origin_x: float,
    origin_y: float,
    scale: float,
) -> List[_ParsedWord]:
    parsed: List[_ParsedWord] = []
    for w in words:
        if len(w) < 5:
            continue
        text = str(w[4]).strip()
        if not text:
            continue
        wx0 = (float(w[0]) - origin_x) * scale
        wy0 = (float(w[1]) - origin_y) * scale
        wx1 = (float(w[2]) - origin_x) * scale
        wy1 = (float(w[3]) - origin_y) * scale
        line_key: Optional[Tuple[int, int]] = (
            (int(w[5]), int(w[6])) if len(w) >= 7 else None
        )
        parsed.append((wx0, wy0, wx1, wy1, text, line_key))
    return parsed


def _collect_candidates_from_parsed_words(
    parsed_words: Sequence[_ParsedWord],
    scale: float,
) -> List[Tuple[BoxTuple, str]]:
    """
    Extracts `(box_px, matched_text)` equation-number candidates from parsed PDF words,
    combining spaced multi-token numbers such as `( 1.1 )`.
    """
    candidates: List[Tuple[BoxTuple, str]] = []
    n = len(parsed_words)
    dpi_ratio = scale / (150.0 / 72.0)

    for i in range(n):
        wx0, wy0, wx1, wy1, text, line_key = parsed_words[i]
        if EQUATION_NUMBER_PATTERN.match(text):
            candidates.append(((wx0, wy0, wx1, wy1), text))

        if text[0] not in ("(", "[", "（", "【"):
            continue

        joined_parts = [text]
        comb_x0, comb_y0, comb_x1, comb_y1 = wx0, wy0, wx1, wy1
        prev_x1 = wx1
        prev_y0, prev_y1 = wy0, wy1

        for j in range(i + 1, min(n, i + 5)):
            nx0, ny0, nx1, ny1, ntext, nline_key = parsed_words[j]
            if line_key is not None and nline_key is not None:
                if nline_key != line_key:
                    break
            else:
                overlap_y = min(prev_y1, ny1) - max(prev_y0, ny0)
                if overlap_y <= 0 or (nx0 - prev_x1) > 12.0 * dpi_ratio:
                    break

            if (nx0 - prev_x1) < -2.0 * scale or (nx0 - prev_x1) > 16.0 * dpi_ratio:
                break

            joined_parts.append(ntext)
            comb_x0 = min(comb_x0, nx0)
            comb_y0 = min(comb_y0, ny0)
            comb_x1 = max(comb_x1, nx1)
            comb_y1 = max(comb_y1, ny1)
            prev_x1 = nx1
            prev_y0, prev_y1 = ny0, ny1

            combined_text = "".join(joined_parts)
            if EQUATION_NUMBER_PATTERN.match(combined_text):
                candidates.append(((comb_x0, comb_y0, comb_x1, comb_y1), combined_text))
                break

    return candidates


def _collect_equation_number_candidates(
    words: Sequence[Sequence[Any]],
    origin_x: float,
    origin_y: float,
    scale: float,
) -> List[BoxTuple]:
    """
    Converts `pdf_page.get_text("words")` tuples into candidate equation-number
    pixel boxes, handling both single-token numbers and spaced multi-token numbers
    such as `( 1.1 )`.
    """
    parsed_words = _parse_pdf_words(words, origin_x, origin_y, scale)
    return [box for box, _ in _collect_candidates_from_parsed_words(parsed_words, scale)]


def _has_intervening_prose(
    parsed_words: Sequence[_ParsedWord],
    x1: float,
    y0: float,
    y1: float,
    cx0: float,
    cy0: float,
    cy1: float,
    scale: float,
) -> bool:
    """
    Checks whether non-trivial prose lies horizontally between formula right edge `x1`
    and equation-number candidate left edge `cx0` on the same vertical band.
    Prevents single-column wide-gap scanning from jumping across columns in 2-column layouts.
    """
    gap_pad = 4.0 * (scale / (150.0 / 72.0))
    if cx0 <= x1 + 2.0 * gap_pad:
        return False

    band_y0 = min(y0, cy0)
    band_y1 = max(y1, cy1)
    cjk_count = 0
    alnum_count = 0

    for wx0, wy0, wx1, wy1, text, _ in parsed_words:
        w_cx = (wx0 + wx1) / 2.0
        if w_cx <= x1 + gap_pad or w_cx >= cx0 - gap_pad:
            continue
        word_h = max(wy1 - wy0, 1.0)
        overlap_y = min(band_y1, wy1) - max(band_y0, wy0)
        if overlap_y < 0.35 * word_h:
            continue
        cjk_count += len(_CJK_CHAR_RE.findall(text))
        alnum_count += len(re.findall(r"[A-Za-z0-9]", text))
        if cjk_count >= 2 or alnum_count >= 4:
            return True

    return False


def _find_aligned_equation_numbers(
    pdf_page_obj: Optional[Any],
    box: BoxTuple,
    dpi: float = 150.0,
    max_horizontal_gap_ratio: float = 0.72,
    parsed_words: Optional[Sequence[_ParsedWord]] = None,
    candidates: Optional[Sequence[Tuple[BoxTuple, str]]] = None,
    strict_vertical: bool = False,
) -> List[Tuple[BoxTuple, str]]:
    """
    Single source of truth for locating equation-number candidates aligned to the
    right of `box` (with partial left-overlap tolerance and intervening-prose guard).
    """
    if pdf_page_obj is None or dpi <= 0:
        return []

    rect = getattr(pdf_page_obj, "rect", None)
    if rect is None:
        return []

    scale = float(dpi) / 72.0
    origin_x = float(getattr(rect, "x0", 0.0))
    origin_y = float(getattr(rect, "y0", 0.0))
    page_width_px = float(rect.width) * scale
    page_height_px = float(rect.height) * scale
    if page_width_px <= 0.0 or page_height_px <= 0.0:
        return []

    if parsed_words is None:
        try:
            raw_words = pdf_page_obj.get_text("words")
        except Exception:
            return []
        if not raw_words:
            return []
        parsed_words = _parse_pdf_words(raw_words, origin_x, origin_y, scale)

    if not parsed_words:
        return []

    if candidates is None:
        candidates = _collect_candidates_from_parsed_words(parsed_words, scale)

    x0, y0, x1, y1 = box
    box_height = max(y1 - y0, 1.0)
    max_gap_px = page_width_px * max_horizontal_gap_ratio
    dpi_ratio = scale / (150.0 / 72.0)

    aligned: List[Tuple[BoxTuple, str]] = []
    for (cx0, cy0, cx1, cy1), text in candidates:
        cand_w = max(cx1 - cx0, 1.0)
        cand_h = max(cy1 - cy0, 1.0)

        # Allow partial left-overlap with the right edge of wide formulas (e.g. "（" clipped)
        left_overlap_tol = max(15.0 * dpi_ratio, 0.65 * cand_w)
        if cx1 <= x1 - 2.0 * dpi_ratio:
            continue
        if cx0 < x1 - left_overlap_tol:
            continue
        if cx0 < x0 + (x1 - x0) * 0.4:
            continue
        if (cx0 - x1) > max_gap_px:
            continue

        overlap_y = min(y1, cy1) - max(y0, cy0)
        center_diff = abs(((y0 + y1) / 2.0) - ((cy0 + cy1) / 2.0))
        if strict_vertical:
            vert_ok = overlap_y >= 0.25 * cand_h or center_diff <= min(0.5 * box_height, 0.85 * cand_h)
        else:
            vert_ok = overlap_y >= 0.25 * cand_h or center_diff <= min(
                0.5 * box_height, 1.0 * cand_h + 6.0 * dpi_ratio
            )
        if not vert_ok:
            continue

        if _has_intervening_prose(parsed_words, x1, y0, y1, cx0, cy0, cy1, scale):
            continue

        aligned.append(((cx0, cy0, cx1, cy1), text))

    aligned.sort(key=lambda item: (item[0][1], item[0][0]))
    return aligned


def merge_isolated_formula_number(
    pdf_page_obj: Optional[Any],
    box: BoxTuple,
    class_id: int,
    dpi: float = 150.0,
    max_horizontal_gap_ratio: float = 0.72,
) -> BoxTuple:
    """
    Scans the PDF text layer to the right of an isolated formula (`class_id == 1`)
    and merges a horizontally aligned equation number (e.g. `(1.1)`, `[2]`) into
    the returned pixel bounding box.
    """
    if class_id != 1 or pdf_page_obj is None or dpi <= 0:
        return box

    aligned = _find_aligned_equation_numbers(
        pdf_page_obj,
        box,
        dpi=dpi,
        max_horizontal_gap_ratio=max_horizontal_gap_ratio,
        strict_vertical=False,
    )
    if not aligned:
        return box

    best_box, _ = min(aligned, key=lambda item: item[0][0])
    x0, y0, x1, y1 = box
    bx0, by0, bx1, by1 = best_box

    scale = float(dpi) / 72.0
    rect = pdf_page_obj.rect
    page_width_px = float(rect.width) * scale
    page_height_px = float(rect.height) * scale

    merged_x0 = max(0.0, min(x0, bx0))
    merged_y0 = max(0.0, min(y0, by0))
    merged_x1 = min(page_width_px, max(x1, bx1))
    merged_y1 = min(page_height_px, max(y1, by1))

    if merged_x1 <= merged_x0 or merged_y1 <= merged_y0:
        return box

    return (merged_x0, merged_y0, merged_x1, merged_y1)


def _page_words_and_candidates(
    pdf_page_obj: Optional[Any],
    dpi: float,
) -> Tuple[List[_ParsedWord], List[Tuple[BoxTuple, str]]]:
    if pdf_page_obj is None or dpi <= 0:
        return [], []
    rect = getattr(pdf_page_obj, "rect", None)
    if rect is None:
        return [], []
    try:
        raw_words = pdf_page_obj.get_text("words")
    except Exception:
        return [], []
    if not raw_words:
        return [], []
    scale = float(dpi) / 72.0
    origin_x = float(getattr(rect, "x0", 0.0))
    origin_y = float(getattr(rect, "y0", 0.0))
    parsed = _parse_pdf_words(raw_words, origin_x, origin_y, scale)
    cands = _collect_candidates_from_parsed_words(parsed, scale)
    return parsed, cands


def _extract_pdf_clip_text(
    pdf_page_obj: Any,
    x0_px: float,
    y0_px: float,
    x1_px: float,
    y1_px: float,
    dpi: float,
) -> str:
    rect = pdf_page_obj.rect
    px_to_pt = 72.0 / float(dpi)
    clip = fitz.Rect(
        float(rect.x0) + x0_px * px_to_pt,
        float(rect.y0) + y0_px * px_to_pt,
        float(rect.x0) + x1_px * px_to_pt,
        float(rect.y0) + y1_px * px_to_pt,
    ).intersect(rect)
    if clip.is_empty:
        return ""
    try:
        return str(pdf_page_obj.get_text("text", clip=clip)).strip()
    except Exception:
        return ""


def filter_non_formula_isolated_detections(
    detections: List[FormulaDetectionContract],
    page_image: Image.Image,
    pdf_page_obj: Optional[Any] = None,
    dpi: float = 150.0,
    filter_colored_diagrams: bool = True,
    max_chroma_ratio: float = 0.025,
    max_number_gap_ratio: float = 0.72,
) -> List[FormulaDetectionContract]:
    """
    Filters false-positive isolated detections:
      1. Colored diagram crops (`chroma > 40` exceeding `max_chroma_ratio`) are dropped.
      2. Unnumbered wrapped CJK prose tails (ending in `。`, `，`, `；`, `：`, `、` with
         CJK prose directly above) are reclassified to `inline` (`class_id == 0`) so they
         pass through inline complexity filtering.
    """
    if not detections:
        return []

    parsed_words, cands = _page_words_and_candidates(pdf_page_obj, dpi)
    img_w, img_h = page_image.size
    px_to_pt = 72.0 / float(dpi) if dpi > 0 else 72.0 / 150.0
    pad_x_px = 6.0 / px_to_pt
    pad_above_px = 18.0 / px_to_pt

    filtered: List[FormulaDetectionContract] = []
    for det in detections:
        if filter_colored_diagrams:
            bx0 = max(0, min(img_w, int(round(det.box[0]))))
            by0 = max(0, min(img_h, int(round(det.box[1]))))
            bx1 = max(0, min(img_w, int(round(det.box[2]))))
            by1 = max(0, min(img_h, int(round(det.box[3]))))
            if bx1 > bx0 and by1 > by0:
                crop_rgb = page_image.crop((bx0, by0, bx1, by1)).convert("RGB")
                arr = np.asarray(crop_rgb, dtype=np.int16)
                chroma = arr.max(axis=2) - arr.min(axis=2)
                white_bg_ratio = float((arr.min(axis=2) > 230).mean())
                if white_bg_ratio >= 0.15 and float((chroma > 40).mean()) > max_chroma_ratio:
                    continue

        if det.class_id == 1 and pdf_page_obj is not None:
            aligned_nums = _find_aligned_equation_numbers(
                pdf_page_obj,
                det.box,
                dpi=dpi,
                max_horizontal_gap_ratio=max_number_gap_ratio,
                parsed_words=parsed_words,
                candidates=cands,
                strict_vertical=True,
            )
            if not aligned_nums:
                inner_txt = _extract_pdf_clip_text(
                    pdf_page_obj,
                    det.box[0] - 2.0 / px_to_pt,
                    det.box[1] - 1.0 / px_to_pt,
                    det.box[2] + pad_x_px,
                    det.box[3] + 1.0 / px_to_pt,
                    dpi=dpi,
                )
                if inner_txt and _CJK_TRAILING_PUNCT_RE.search(inner_txt):
                    above_txt = _extract_pdf_clip_text(
                        pdf_page_obj,
                        0.0,
                        max(0.0, det.box[1] - pad_above_px),
                        det.box[2] + 80.0 / px_to_pt,
                        det.box[1] + 1.0 / px_to_pt,
                        dpi=dpi,
                    )
                    if len(_CJK_CHAR_RE.findall(above_txt)) >= 4:
                        filtered.append(
                            FormulaDetectionContract(
                                box=det.box,
                                score=det.score,
                                category="inline",
                                class_id=0,
                            )
                        )
                        continue

        filtered.append(det)

    return filtered


def _box_area(box: BoxTuple) -> float:
    return max(0.0, box[2] - box[0]) * max(0.0, box[3] - box[1])


def _intersection_area(a: BoxTuple, b: BoxTuple) -> float:
    ix0 = max(a[0], b[0])
    iy0 = max(a[1], b[1])
    ix1 = min(a[2], b[2])
    iy1 = min(a[3], b[3])
    if ix1 <= ix0 or iy1 <= iy0:
        return 0.0
    return (ix1 - ix0) * (iy1 - iy0)


def _distinct_number_keys(
    aligned: Sequence[Tuple[BoxTuple, str]],
) -> List[Tuple[int, int, str]]:
    seen: List[Tuple[int, int, str]] = []
    for (cx0, cy0, _, _), txt in aligned:
        key = (int(round(cx0)), int(round(cy0)), txt)
        if key not in seen:
            seen.append(key)
    return seen


def deduplicate_nested_isolated_detections(
    detections: List[FormulaDetectionContract],
    pdf_page_obj: Optional[Any] = None,
    dpi: float = 150.0,
    ios_threshold: float = 0.70,
    max_horizontal_gap_ratio: float = 0.72,
) -> List[FormulaDetectionContract]:
    """
    Resolves parent-child nested isolated boxes that standard IoU NMS leaves behind:
      - If a parent spans >= 2 distinct equation numbers and >= 2 contained children
        cover <= 1 number each, drops the parent and keeps the children.
      - Otherwise (single/multi-line system sharing <= 1 equation number), keeps the
        parent and drops redundant contained child fragments.
    """
    if len(detections) < 2:
        return list(detections)

    inline_dets = [d for d in detections if d.class_id == 0]
    iso_dets = [d for d in detections if d.class_id == 1]
    if len(iso_dets) < 2:
        return list(detections)

    parsed_words, cands = _page_words_and_candidates(pdf_page_obj, dpi)

    # Sort descending by area so parents precede children
    ordered = sorted(iso_dets, key=lambda d: _box_area(d.box), reverse=True)
    num_keys_per_idx: List[List[Tuple[int, int, str]]] = []
    for d in ordered:
        if pdf_page_obj is not None:
            aligned = _find_aligned_equation_numbers(
                pdf_page_obj,
                d.box,
                dpi=dpi,
                max_horizontal_gap_ratio=max_horizontal_gap_ratio,
                parsed_words=parsed_words,
                candidates=cands,
                strict_vertical=True,
            )
            num_keys_per_idx.append(_distinct_number_keys(aligned))
        else:
            num_keys_per_idx.append([])

    dropped = [False] * len(ordered)
    for i, parent in enumerate(ordered):
        if dropped[i]:
            continue
        p_area = _box_area(parent.box)
        children_idx: List[int] = []
        for j in range(i + 1, len(ordered)):
            if dropped[j]:
                continue
            c_area = _box_area(ordered[j].box)
            if p_area <= c_area:
                continue
            inter = _intersection_area(parent.box, ordered[j].box)
            if (inter / max(c_area, 1.0)) >= ios_threshold:
                children_idx.append(j)

        if not children_idx:
            continue

        parent_nums = num_keys_per_idx[i]
        single_num_children = [j for j in children_idx if len(num_keys_per_idx[j]) <= 1]
        if pdf_page_obj is not None and len(parent_nums) >= 2 and len(single_num_children) >= 2:
            dropped[i] = True
        else:
            for j in children_idx:
                dropped[j] = True

    kept = [d for idx, d in enumerate(ordered) if not dropped[idx]] + inline_dets
    kept.sort(key=lambda d: (d.box[1], d.box[0]))
    return kept


def merge_multiline_isolated_detections(
    detections: List[FormulaDetectionContract],
    pdf_page_obj: Optional[Any] = None,
    dpi: float = 150.0,
    max_vertical_gap_pt: float = 18.0,
    max_horizontal_gap_ratio: float = 0.72,
) -> List[FormulaDetectionContract]:
    """
    Vertically merges consecutive isolated formula boxes belonging to the same
    unbracketed multi-line equation system when:
      1. Vertical gap is within `[-5, max_vertical_gap_pt]` points,
      2. Horizontal spans overlap,
      3. No CJK prose (>= 3 chars) lies in the vertical gap between them, and
      4. Neither box carries a distinct equation number from the other (combined span
         covers <= 1 distinct equation number).
    """
    inline_dets = [d for d in detections if d.class_id == 0]
    iso_dets = sorted(
        [d for d in detections if d.class_id == 1],
        key=lambda d: (d.box[1], d.box[0]),
    )
    if len(iso_dets) < 2:
        return list(detections)

    px_to_pt = 72.0 / float(dpi) if dpi > 0 else 72.0 / 150.0
    parsed_words, cands = _page_words_and_candidates(pdf_page_obj, dpi)

    def _nums_for_box(box: BoxTuple) -> set[Tuple[int, int, str]]:
        if pdf_page_obj is None:
            return set()
        return set(
            _distinct_number_keys(
                _find_aligned_equation_numbers(
                    pdf_page_obj,
                    box,
                    dpi=dpi,
                    max_horizontal_gap_ratio=max_horizontal_gap_ratio,
                    parsed_words=parsed_words,
                    candidates=cands,
                    strict_vertical=True,
                )
            )
        )

    merged_isos: List[FormulaDetectionContract] = [iso_dets[0]]
    for nxt in iso_dets[1:]:
        curr = merged_isos[-1]
        gap_pt = (nxt.box[1] - curr.box[3]) * px_to_pt
        horiz_overlap = min(curr.box[2], nxt.box[2]) > max(curr.box[0], nxt.box[0])
        if not (-5.0 <= gap_pt <= max_vertical_gap_pt and horiz_overlap):
            merged_isos.append(nxt)
            continue

        union_box: BoxTuple = (
            min(curr.box[0], nxt.box[0]),
            min(curr.box[1], nxt.box[1]),
            max(curr.box[2], nxt.box[2]),
            max(curr.box[3], nxt.box[3]),
        )

        can_merge = True
        if pdf_page_obj is not None:
            if nxt.box[1] > curr.box[3]:
                between_txt = _extract_pdf_clip_text(
                    pdf_page_obj,
                    0.0,
                    curr.box[3],
                    float(pdf_page_obj.rect.width) / px_to_pt,
                    nxt.box[1],
                    dpi=dpi,
                )
                if len(_CJK_CHAR_RE.findall(between_txt)) >= 3:
                    can_merge = False

            if can_merge:
                nums_curr = _nums_for_box(curr.box)
                nums_nxt = _nums_for_box(nxt.box)
                nums_union = _nums_for_box(union_box)
                if (nums_curr and nums_nxt and nums_curr != nums_nxt) or len(nums_union) >= 2:
                    can_merge = False

        if can_merge:
            merged_isos[-1] = FormulaDetectionContract(
                box=union_box,
                score=max(curr.score, nxt.score),
                category="isolated",
                class_id=1,
            )
        else:
            merged_isos.append(nxt)

    combined = merged_isos + inline_dets
    combined.sort(key=lambda d: (d.box[1], d.box[0]))
    return combined


def estimate_page_body_line_height_px(
    pdf_page_obj: Optional[Any],
    dpi: float = 150.0,
) -> float:
    """
    Estimates median body-text line height in pixels at `dpi` from the PDF text layer,
    falling back to `24.0 * (dpi / 150.0)` when unavailable.
    """
    fallback = 24.0 * (float(dpi) / 150.0 if dpi > 0 else 1.0)
    if pdf_page_obj is None or dpi <= 0:
        return fallback

    scale = float(dpi) / 72.0
    heights_pt: List[float] = []
    try:
        pdict = pdf_page_obj.get_text("dict")
    except Exception:
        return fallback

    for blk in pdict.get("blocks", []):
        for ln in blk.get("lines", []):
            spans = ln.get("spans", [])
            non_space = sum(len(str(sp.get("text", "")).strip()) for sp in spans)
            if non_space < 4:
                continue
            bbox = ln.get("bbox")
            if not bbox or len(bbox) < 4:
                continue
            h_pt = float(bbox[3]) - float(bbox[1])
            if 6.0 <= h_pt <= 28.0:
                heights_pt.append(h_pt)

    if not heights_pt:
        return fallback

    return float(statistics.median(heights_pt)) * scale


def _has_visual_fraction_or_multiline_ink(crop: Image.Image) -> bool:
    """
    Detects horizontal fraction bars (or vertically separated multi-band ink)
    inside a cropped inline formula image.
    """
    if crop.width < 6 or crop.height < 8:
        return False
    gray = np.asarray(crop.convert("L"))
    dark = gray < 180
    ys, xs = np.where(dark)
    if len(xs) == 0:
        return False

    ink_w = max(int(xs.max() - xs.min() + 1), 1)
    y_min, y_max = int(ys.min()), int(ys.max())
    if (y_max - y_min + 1) < 8:
        return False

    # Look for a thin horizontal bar near vertical middle with ink both above and below it
    mid_start = y_min + max(2, int(0.2 * (y_max - y_min + 1)))
    mid_end = y_max - max(2, int(0.2 * (y_max - y_min + 1)))
    if mid_end <= mid_start:
        return False

    for y in range(mid_start, mid_end + 1):
        row = dark[y, xs.min() : xs.max() + 1]
        # Longest contiguous dark run in row
        max_run = 0
        cur_run = 0
        for px in row:
            if px:
                cur_run += 1
                if cur_run > max_run:
                    max_run = cur_run
            else:
                cur_run = 0
        if max_run >= max(6, int(0.35 * ink_w)):
            above_has_ink = bool(dark[y_min:y, xs.min() : xs.max() + 1].sum() >= 3)
            below_has_ink = bool(dark[y + 1 : y_max + 1, xs.min() : xs.max() + 1].sum() >= 3)
            if above_has_ink and below_has_ink:
                return True

    return False


def _extract_math_spans_in_clip(
    pdf_page_obj: Any,
    clip: fitz.Rect,
) -> List[Tuple[str, float, Tuple[float, float, float, float]]]:
    math_spans: List[Tuple[str, float, Tuple[float, float, float, float]]] = []
    try:
        pdict = pdf_page_obj.get_text("dict", clip=clip)
    except Exception:
        return math_spans

    for blk in pdict.get("blocks", []):
        for ln in blk.get("lines", []):
            for sp in ln.get("spans", []):
                text = str(sp.get("text", "")).strip()
                if not text:
                    continue
                bbox = sp.get("bbox")
                if not bbox or len(bbox) < 4:
                    continue
                sx0, sy0, sx1, sy1 = (float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3]))
                scx = (sx0 + sx1) / 2.0
                scy = (sy0 + sy1) / 2.0
                # Center must lie inside clip (allowing 0.5pt vertical leeway), and skip CJK prose spans
                if not (clip.x0 <= scx <= clip.x1 and clip.y0 - 0.5 <= scy <= clip.y1 + 0.5):
                    continue
                if len(_CJK_CHAR_RE.findall(text)) >= 2:
                    continue
                if re.fullmatch(r"[，。；：、（）【】]+", text):
                    continue
                size = float(sp.get("size", 0.0))
                math_spans.append((text, size, (sx0, sy0, sx1, sy1)))

    return math_spans


def is_complex_inline_formula(
    crop: Image.Image,
    box_px: BoxTuple,
    pdf_page_obj: Optional[Any] = None,
    dpi: float = 150.0,
    median_body_line_h_px: Optional[float] = None,
) -> bool:
    """
    Classifies an inline formula detection (`class_id == 0`) using PDF structural
    signals and visual crop geometry without requiring LaTeX OCR:
      - Keeps: complex math operators (`√`, `∑`, `∫`, `∏`, ...), simultaneous
        superscript+subscript (`t_{x,·}^{(n)}`), >=3-tier nested scripts, stacked
        vertical math spans, PDF vector fraction/radical bars, or tall multi-level crops.
      - Drops: plain symbols, single superscript (`x^2`), or single subscript (`a_i`).
    """
    box_h = max(box_px[3] - box_px[1], 1.0)
    base_line_h = (
        median_body_line_h_px
        if median_body_line_h_px is not None
        else estimate_page_body_line_height_px(pdf_page_obj, dpi=dpi)
    )

    if pdf_page_obj is not None and dpi > 0:
        rect = getattr(pdf_page_obj, "rect", None)
        if rect is not None:
            px_to_pt = 72.0 / float(dpi)
            clip = fitz.Rect(
                float(rect.x0) + box_px[0] * px_to_pt,
                float(rect.y0) + box_px[1] * px_to_pt,
                float(rect.x0) + box_px[2] * px_to_pt,
                float(rect.y0) + box_px[3] * px_to_pt,
            ).intersect(rect)

            if not clip.is_empty and clip.width > 0 and clip.height > 0:
                math_spans = _extract_math_spans_in_clip(pdf_page_obj, clip)

                # Rule (a): Complex Unicode operators
                joined_math = "".join(sp[0] for sp in math_spans)
                if re.search(r"[√∑∫∬∭∮∏∐⋃⋂]", joined_math):
                    return True

                # Rule (b): Simultaneous sup+sub, >=3 font size tiers, or stacked spans
                sized_spans = [sp for sp in math_spans if sp[1] > 0.0]
                if len(sized_spans) >= 2:
                    base_size = max(sp[1] for sp in sized_spans)
                    primary_y_centers = [
                        (sp[2][1] + sp[2][3]) / 2.0
                        for sp in sized_spans
                        if sp[1] >= 0.85 * base_size
                    ]
                    if primary_y_centers:
                        base_y = float(statistics.median(primary_y_centers))
                        small_spans = [sp for sp in sized_spans if sp[1] <= 0.82 * base_size]
                        has_sup = any(
                            (base_y - (sp[2][1] + sp[2][3]) / 2.0) >= 0.16 * base_size
                            for sp in small_spans
                        )
                        has_sub = any(
                            ((sp[2][1] + sp[2][3]) / 2.0 - base_y) >= 0.16 * base_size
                            for sp in small_spans
                        )
                        if has_sup and has_sub:
                            return True

                    # 3+ distinct font size tiers (nested sub/sup, e.g. R^{n x d_{model}})
                    sorted_sizes = sorted(set(round(sp[1], 1) for sp in sized_spans))
                    tiers: List[float] = []
                    for sz in sorted_sizes:
                        if not tiers or (sz - tiers[-1]) >= 1.2:
                            tiers.append(sz)
                    if len(tiers) >= 3 and (tiers[-1] / max(tiers[0], 0.1)) >= 1.5:
                        return True

                    # Vertically stacked spans with overlapping horizontal span (e.g. a/b fraction)
                    for i in range(len(sized_spans)):
                        _, sz_a, (ax0, ay0, ax1, ay1) = sized_spans[i]
                        yc_a = (ay0 + ay1) / 2.0
                        for j in range(i + 1, len(sized_spans)):
                            _, sz_b, (bx0, by0, bx1, by1) = sized_spans[j]
                            yc_b = (by0 + by1) / 2.0
                            if min(ax1, bx1) > max(ax0, bx0) + 0.5:
                                if abs(yc_a - yc_b) >= 0.55 * max(sz_a, sz_b):
                                    return True

                # Rule (c): PDF vector fraction bar or tall radical/bracket drawing
                try:
                    drawings = pdf_page_obj.get_drawings()
                except Exception:
                    drawings = []
                for dr in drawings:
                    d_rect_raw = dr.get("rect")
                    if not d_rect_raw:
                        continue
                    d_rect = fitz.Rect(d_rect_raw)
                    if not d_rect.intersects(clip):
                        continue
                    d_cx = (d_rect.x0 + d_rect.x1) / 2.0
                    d_cy = (d_rect.y0 + d_rect.y1) / 2.0
                    if not (clip.x0 <= d_cx <= clip.x1):
                        continue
                    is_frac_bar = (
                        d_rect.width >= 6.0
                        and d_rect.height <= 2.5
                        and d_rect.width <= clip.width * 1.15
                        and (clip.y0 + 0.18 * clip.height) <= d_cy <= (clip.y1 - 0.18 * clip.height)
                    )
                    is_tall_symbol = (
                        d_rect.height >= 0.65 * clip.height
                        and d_rect.height <= clip.height * 1.35
                        and d_rect.width <= clip.width * 1.35
                        and (clip.y0 + 0.10 * clip.height) <= d_cy <= (clip.y1 - 0.10 * clip.height)
                        and clip.height >= 12.0
                        and box_h >= 1.20 * base_line_h
                    )
                    if is_frac_bar or is_tall_symbol:
                        return True

                # Rule (d): Path/image-only inline fraction or multi-level fallback (0 text spans)
                if not math_spans:
                    if _has_visual_fraction_or_multiline_ink(crop):
                        return True
                    if box_h >= 1.38 * base_line_h:
                        gray = np.asarray(crop.convert("L"))
                        ys, _ = np.where(gray < 180)
                        if len(ys) > 0 and (int(ys.max() - ys.min() + 1) >= 0.65 * crop.height):
                            return True
                return False

    # Raster-only fallback (no pdf_page_obj)
    if _has_visual_fraction_or_multiline_ink(crop):
        return True
    if box_h >= 1.38 * base_line_h:
        gray = np.asarray(crop.convert("L"))
        ys, _ = np.where(gray < 180)
        if len(ys) > 0 and (int(ys.max() - ys.min() + 1) >= 0.65 * crop.height):
            return True
    return False


def render_high_dpi_formula_crop(
    pdf_page_obj: Any,
    box_px: BoxTuple,
    detect_dpi: float = 150.0,
    target_dpi: int = 300,
    pad_pt: float = 0.0,
) -> Tuple[Image.Image, int]:
    """
    Converts pixel coordinates from `detect_dpi` space back into PDF point space
    (respecting `pdf_page_obj.rect.x0` / `y0`) and vector-renders the clipped
    region at `max(target_dpi, 200)` DPI.

    Returns `(rgb_image, actual_dpi)`.
    Raises `ValueError` when the resulting clip rectangle is empty or invalid.
    """
    safe_target_dpi = max(int(target_dpi), 200)
    effective_detect_dpi = float(detect_dpi) if float(detect_dpi) > 0.0 else 150.0
    px_to_pt = 72.0 / effective_detect_dpi

    page_rect = pdf_page_obj.rect
    origin_x = float(page_rect.x0)
    origin_y = float(page_rect.y0)

    pt_x1 = origin_x + float(box_px[0]) * px_to_pt - float(pad_pt)
    pt_y1 = origin_y + float(box_px[1]) * px_to_pt - float(pad_pt)
    pt_x2 = origin_x + float(box_px[2]) * px_to_pt + float(pad_pt)
    pt_y2 = origin_y + float(box_px[3]) * px_to_pt + float(pad_pt)

    clip_rect = fitz.Rect(pt_x1, pt_y1, pt_x2, pt_y2).intersect(page_rect)
    if clip_rect.is_empty or clip_rect.width <= 0.0 or clip_rect.height <= 0.0:
        raise ValueError(
            f"Empty or out-of-bounds PDF clip rect derived from pixel box {box_px}"
        )

    scale = float(safe_target_dpi) / 72.0
    pix = pdf_page_obj.get_pixmap(
        matrix=fitz.Matrix(scale, scale),
        clip=clip_rect,
        alpha=False,
    )
    if pix.width <= 0 or pix.height <= 0:
        raise ValueError(f"Rendered pixmap has degenerate size {pix.width}x{pix.height}")

    img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
    return img, safe_target_dpi
