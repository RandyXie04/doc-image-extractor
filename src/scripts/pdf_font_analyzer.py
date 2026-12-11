# // ==============================================================================
# // pdf_font_analyzer.py: PDF 字體掃描與樣式對應工具
# // - 掃描 PDF 中所有字體名稱、字級與代表性範例文字
# // - 掃描行內字元格式（上標 / 下標 / 斜體）
# // - 讀取 template.docx 中的段落與字元樣式清單
# // - 讀取 / 寫入 fonts.json 字體與字元樣式對應表
# // ==============================================================================

import json
import os
import re
import zipfile
from typing import Any, Optional

# pyrefly: ignore [missing-import]
import fitz

from src.scripts.paragraph_reconstruction import (
    LineRecord,
    SpanRecord,
    _is_in_script_vertical_band,
    _line_core_y_bounds,
    compute_character_weighted_typography,
    stitch_physical_lines,
)
from src.utils.docx_style_profiles import read_docx_character_styles, read_docx_style_profiles
from src.utils.safe_xml import fromstring as safe_xml_fromstring


INLINE_FORMAT_CATEGORIES = ("inline_superscript", "inline_subscript", "inline_italic")
_INLINE_FORMAT_LABELS: dict[str, str] = {
    "inline_superscript": "行內上標",
    "inline_subscript": "行內下標",
    "inline_italic": "行內斜體",
}
_RESERVED_FONTS_JSON_KEYS = frozenset({"_inline_style_mapping", "_footnote_mode"})

_ITALIC_FONT_NAME_RE = re.compile(r"(?:italic|oblique|slant|ital\b|[-_,]it\b)", re.I)
_KAITI_FONT_NAME_RE = re.compile(r"(?:kaiti|kai_ti|fzkt|fzkai|stkaiti|fangsong|fang_song|fzfs|stfangsong|楷|仿宋)", re.I)
_CJK_IDEOGRAPH_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_CIRCLED_ONLY_RE = re.compile(r"^[\u2460-\u24ff\u2780-\u2793\u3251-\u325f\s]+$")
_BOTTOM_FN_MARKER_RE = re.compile(r"^\s*(?:[\u2460-\u24ff\u2780-\u2793\u3251-\u325f]|\[\d+\]|\d+[.)]?)\s*$")
_LATIN_CHAR_RE = re.compile(r"[A-Za-z]")

_FN_FAMILY_LABELS: dict[str, str] = {
    "circled": "圓圈數字 ① ② ③",
    "bracket": "方括號 [1] [2]",
    "hex_bracket": "六角括號 〔1〕 〔2〕",
    "superscript": "純數字上標 1 2",
}
_CLUSTER_CIRCLED_RE = re.compile(r"[\u2460-\u24ff\u2780-\u2793\u3251-\u325f]")
_CLUSTER_BRACKET_RE = re.compile(r"[\[［]\s*(\d{1,3})\s*[\]］]")
_CLUSTER_HEX_RE = re.compile(r"[〔【]\s*(\d{1,3})\s*[〕】]")
_CLUSTER_USUP_RE = re.compile(r"[\u2070\u00b9\u00b2\u00b3\u2074-\u2079]+")


def scan_pdf_fonts(pdf_path: str, max_samples: int = 3, max_sample_len: int = 60) -> list[dict]:
    """
    掃描 PDF，回傳每種字體的：
      - name      : 字體名稱（去掉 PDF 子集前綴，如 ABCDEF+FontName → FontName）
      - full_name : 原始完整字體名
      - size_pt   : 該字體最常見的字級（取眾數四捨五入至 0.5pt）
      - occurrence_count : 出現次數（span 數）
      - page_count : 涵蓋頁數
      - position_summary : 頁面位置分布（top/middle/bottom 比例與置中比例）
      - sample_texts : 最多 max_samples 句代表性文字
    """
    font_data: dict[str, dict] = {}

    with fitz.open(pdf_path) as doc:
        for page_idx in range(len(doc)):
            page: Any = doc[page_idx]
            page_h = max(1.0, float(page.rect.height))
            page_w = max(1.0, float(page.rect.width))
            blocks = page.get_text("dict").get("blocks", [])
            for block in blocks:
                if block.get("type") != 0:
                    continue
                for line in block.get("lines", []):
                    line_bbox = line.get("bbox", block.get("bbox", [0, 0, 0, 0]))
                    for span in line.get("spans", []):
                        raw_font = span.get("font", "") or ""
                        text = (span.get("text") or "").strip()
                        size = round(span.get("size", 0) * 2) / 2  # round to nearest 0.5

                        if not raw_font or not text:
                            continue

                        # 去掉 PDF 子集前綴（格式：XXXXXX+FontName）
                        clean_name = raw_font.split("+", 1)[-1] if "+" in raw_font else raw_font

                        font_key = f"{clean_name}_{size}"

                        if font_key not in font_data:
                            font_data[font_key] = {
                                "clean_name": clean_name,
                                "full_name": raw_font,
                                "size": size,
                                "texts": [],
                                "occurrence_count": 0,
                                "pages": set(),
                                "pos_counts": {"top": 0, "middle": 0, "bottom": 0},
                                "centered_count": 0,
                            }

                        entry = font_data[font_key]
                        entry["occurrence_count"] += 1
                        entry["pages"].add(page_idx + 1)

                        span_bbox = span.get("bbox") or line_bbox
                        if span_bbox and len(span_bbox) >= 4:
                            y_center = (float(span_bbox[1]) + float(span_bbox[3])) / 2.0
                            x_center = (float(span_bbox[0]) + float(span_bbox[2])) / 2.0
                            y_ratio = y_center / page_h
                            if y_ratio < 0.25:
                                entry["pos_counts"]["top"] += 1
                            elif y_ratio > 0.75:
                                entry["pos_counts"]["bottom"] += 1
                            else:
                                entry["pos_counts"]["middle"] += 1
                            if abs(x_center - (page_w / 2.0)) < (page_w * 0.12):
                                entry["centered_count"] += 1
                        else:
                            entry["pos_counts"]["middle"] += 1

                        # 積累非重複的樣本句子
                        if text not in entry["texts"] and len(text) >= 2:
                            entry["texts"].append(text)

    result = []
    for font_key, data in font_data.items():
        clean_name = data["clean_name"]
        size_mode = data["size"]
        occ_count = data["occurrence_count"]
        page_count = len(data["pages"])
        pos_counts = data["pos_counts"]
        total_pos = max(1, sum(pos_counts.values()))
        dominant_zone = max(pos_counts.items(), key=lambda kv: kv[1])[0]
        position_summary = {
            "top_ratio": round(pos_counts["top"] / total_pos, 2),
            "middle_ratio": round(pos_counts["middle"] / total_pos, 2),
            "bottom_ratio": round(pos_counts["bottom"] / total_pos, 2),
            "centered_ratio": round(data["centered_count"] / total_pos, 2),
            "dominant_zone": dominant_zone,
        }

        samples = []
        texts = data["texts"]
        if texts:
            step = max(1, len(texts) // max_samples)
            for i in range(0, len(texts), step):
                if len(samples) >= max_samples:
                    break
                samples.append(texts[i][:max_sample_len])

        result.append({
            "name": f"{clean_name} ({size_mode}pt)",  # Combine name and size for the identifier
            "full_name": data["full_name"],
            "size_pt": size_mode,
            "occurrence_count": occ_count,
            "page_count": page_count,
            "position_summary": position_summary,
            "sample_texts": samples,
        })

    # 依字級由大到小排序，方便人工從標題到內文對應
    result.sort(key=lambda x: x["size_pt"], reverse=True)
    return result


def _clean_pdf_font_name(raw_font: str) -> str:
    return raw_font.split("+", 1)[-1] if "+" in raw_font else raw_font


def _is_span_italic(clean_font_name: str, font_flags: int) -> bool:
    if (font_flags & 2) != 0:
        return True
    return bool(_ITALIC_FONT_NAME_RE.search(clean_font_name))


def _has_script_token_content(text: str) -> bool:
    return any(ch.isalnum() or ch in "+-−–×·*†‡§′″°~" for ch in text)


def _classify_inline_span(
    sp: SpanRecord,
    sp_idx: int,
    *,
    non_empty_count: int,
    core_y0: float,
    core_y1: float,
    host_size: float,
    page_h: float,
    line_has_non_italic: bool,
    skip_italic_for_block: bool,
) -> Optional[str]:
    tok = (sp.text or "").strip()
    if not tok:
        return None
    sp_size = float(sp.font_size)
    sp_y0, sp_y1 = float(sp.bbox[1]), float(sp.bbox[3])
    core_cy = (core_y0 + core_y1) * 0.5
    sp_cy = (sp_y0 + sp_y1) * 0.5
    offset_tol = max(0.75, host_size * 0.07)

    # 1. Superscript / Subscript detection (core-y baseline + script band)
    if (
        non_empty_count >= 2
        and host_size >= 7.0
        and sp_size <= host_size * 0.85
        and (host_size - sp_size) >= 1.0
        and _has_script_token_content(tok)
        and _is_in_script_vertical_band((core_y0, core_y1), (sp_y0, sp_y1), host_size)
    ):
        is_bottom_fn_start = sp_idx == 0 and core_y0 > page_h * 0.72 and bool(_BOTTOM_FN_MARKER_RE.match(tok))
        if (
            not _CIRCLED_ONLY_RE.match(tok)
            and not is_bottom_fn_start
            and (
                ((core_cy - sp_cy) >= offset_tol and sp_y1 <= core_y1 - offset_tol)
                or ((sp.font_flags & 1) != 0 and (core_cy - sp_cy) >= 0.35 and sp_y1 < core_y1)
            )
        ):
            return "inline_superscript"
        if (sp_cy - core_cy) >= offset_tol and sp_y0 >= core_y0 + offset_tol:
            return "inline_subscript"

    # 2. Inline mixed-run italic detection (excludes full CJK Kaiti / full-italic paragraphs)
    clean_name = _clean_pdf_font_name(sp.font_family)
    if not skip_italic_for_block and line_has_non_italic and _is_span_italic(clean_name, sp.font_flags):
        if _KAITI_FONT_NAME_RE.search(clean_name) and _CJK_IDEOGRAPH_RE.search(tok):
            return None
        if _LATIN_CHAR_RE.search(tok) or not _CJK_IDEOGRAPH_RE.search(tok):
            return "inline_italic"

    return None


def scan_pdf_inline_formats(
    pdf_path: str,
    max_pages: Optional[int] = None,
    max_samples: int = 5,
    max_sample_len: int = 60,
) -> list[dict]:
    """
    掃描 PDF 物理行（結合核心基線與 script 垂直帶判定），偵測行內：
      - inline_superscript（行內上標，排除獨立圓圈腳注）
      - inline_subscript（行內下標，容許同字型同 flags=0 的單字元縮小下移片語）
      - inline_italic（混排於正文行內之斜體片段，排除整段中文楷體）
    """
    stats: dict[str, dict[str, Any]] = {
        cat: {
            "category": cat,
            "label": _INLINE_FORMAT_LABELS[cat],
            "occurrence_count": 0,
            "pages": set(),
            "samples": [],
            "font_names": [],
        }
        for cat in INLINE_FORMAT_CATEGORIES
    }

    with fitz.open(pdf_path) as doc:
        for page_idx in range(len(doc)):
            page: Any = doc[page_idx]
            if max_pages is not None and max_pages > 0 and page_idx >= max_pages:
                break
            page_h = max(1.0, float(page.rect.height))
            blocks = page.get_text("dict").get("blocks", [])
            page_lines: list[LineRecord] = []
            block_meta: dict[str, dict[str, Any]] = {}

            for b_idx, block in enumerate(blocks):
                if block.get("type") != 0:
                    continue
                blk_id = f"p{page_idx + 1}_b{b_idx}"
                b_total = 0
                b_italic = 0
                b_kaiti = 0
                b_has_cjk = False
                for l_idx, line in enumerate(block.get("lines", [])):
                    raw_spans = line.get("spans", [])
                    span_recs: list[SpanRecord] = []
                    for sp in raw_spans:
                        sp_text = sp.get("text") or ""
                        sp_size = float(sp.get("size", 0.0) or 0.0)
                        sp_bbox_raw = sp.get("bbox") or line.get("bbox") or block.get("bbox") or [0, 0, 0, 0]
                        if not sp_text or sp_size <= 0.0 or len(sp_bbox_raw) < 4:
                            continue
                        raw_font = sp.get("font", "") or ""
                        flags = int(sp.get("flags", 0) or 0)
                        sp_bbox = (
                            float(sp_bbox_raw[0]),
                            float(sp_bbox_raw[1]),
                            float(sp_bbox_raw[2]),
                            float(sp_bbox_raw[3]),
                        )
                        span_recs.append(
                            SpanRecord(
                                text=sp_text,
                                bbox=sp_bbox,
                                font_family=raw_font,
                                font_size=sp_size,
                                font_flags=flags,
                            )
                        )
                        stripped_len = len(sp_text.strip())
                        if stripped_len > 0:
                            b_total += stripped_len
                            clean_fn = _clean_pdf_font_name(raw_font)
                            if _is_span_italic(clean_fn, flags):
                                b_italic += stripped_len
                            if _KAITI_FONT_NAME_RE.search(clean_fn):
                                b_kaiti += stripped_len
                            if _CJK_IDEOGRAPH_RE.search(sp_text):
                                b_has_cjk = True
                    if not span_recs or not any(s.text.strip() for s in span_recs):
                        continue
                    lb = line.get("bbox") or block.get("bbox") or [0, 0, 0, 0]
                    line_bbox = (float(lb[0]), float(lb[1]), float(lb[2]), float(lb[3]))
                    page_lines.append(
                        LineRecord(
                            line_id=f"{blk_id}_l{l_idx}",
                            page_num=page_idx + 1,
                            text="".join(s.text for s in span_recs),
                            bbox=line_bbox,
                            spans=span_recs,
                            block_id=blk_id,
                            line_order=len(page_lines),
                        )
                    )
                if b_total > 0:
                    block_meta[blk_id] = {
                        "skip_italic": (
                            (b_has_cjk and b_kaiti >= b_total * 0.6)
                            or (b_italic >= b_total * 0.85)
                        )
                    }

            if not page_lines:
                continue

            _, page_body_size, _ = compute_character_weighted_typography(page_lines, fallback_size=10.5)
            stitched_lines = stitch_physical_lines(page_lines, body_size=page_body_size)

            for ln in stitched_lines:
                non_empty = [s for s in ln.spans if s.text and s.text.strip()]
                if not non_empty:
                    continue
                max_sz = max(float(s.font_size) for s in non_empty)
                host_spans = [s for s in non_empty if float(s.font_size) >= max_sz * 0.88]
                host_size = max((float(s.font_size) for s in host_spans), default=max_sz)
                core_y0, core_y1 = _line_core_y_bounds(ln, max(host_size, page_body_size))
                line_has_non_italic = any(
                    not _is_span_italic(_clean_pdf_font_name(s.font_family), s.font_flags)
                    for s in non_empty
                )
                skip_italic_blk = block_meta.get(ln.block_id, {}).get("skip_italic", False)

                # Compute character offsets of each span inside reconstructed line text
                line_full_text = "".join(s.text for s in ln.spans)
                span_ranges: list[tuple[int, int, Optional[str], SpanRecord]] = []
                cursor = 0
                non_empty_cursor = 0
                for sp in ln.spans:
                    start_off = cursor
                    end_off = cursor + len(sp.text)
                    cursor = end_off
                    if not sp.text.strip():
                        span_ranges.append((start_off, end_off, None, sp))
                        continue
                    cat = _classify_inline_span(
                        sp,
                        non_empty_cursor,
                        non_empty_count=len(non_empty),
                        core_y0=core_y0,
                        core_y1=core_y1,
                        host_size=host_size,
                        page_h=page_h,
                        line_has_non_italic=line_has_non_italic,
                        skip_italic_for_block=skip_italic_blk,
                    )
                    non_empty_cursor += 1
                    span_ranges.append((start_off, end_off, cat, sp))

                # Group consecutive spans of the same inline category (e.g., L[4~5], *Homo sapiens*)
                idx = 0
                while idx < len(span_ranges):
                    s_off, e_off, cat, sp = span_ranges[idx]
                    if cat is None:
                        idx += 1
                        continue
                    group_end = e_off
                    group_fonts = {_clean_pdf_font_name(sp.font_family)}
                    nxt = idx + 1
                    while nxt < len(span_ranges):
                        _, n_end, n_cat, n_sp = span_ranges[nxt]
                        if n_cat == cat:
                            group_end = n_end
                            group_fonts.add(_clean_pdf_font_name(n_sp.font_family))
                            nxt += 1
                        elif (
                            cat == "inline_italic"
                            and n_cat is None
                            and not n_sp.text.strip()
                            and nxt + 1 < len(span_ranges)
                            and span_ranges[nxt + 1][2] == cat
                        ):
                            nxt += 1
                        else:
                            break

                    tok_raw = line_full_text[s_off:group_end]
                    lead_ws = len(tok_raw) - len(tok_raw.lstrip())
                    trail_ws = len(tok_raw) - len(tok_raw.rstrip())
                    tok_start = s_off + lead_ws
                    tok_end = group_end - trail_ws
                    tok_text = line_full_text[tok_start:tok_end]

                    entry = stats[cat]
                    entry["occurrence_count"] += 1
                    entry["pages"].add(page_idx + 1)
                    for fn in sorted(group_fonts):
                        if fn and fn not in entry["font_names"]:
                            entry["font_names"].append(fn)

                    if tok_text and len(entry["samples"]) < max_samples:
                        left_ctx = line_full_text[max(0, tok_start - 10) : tok_start].lstrip()
                        right_ctx = line_full_text[tok_end : min(len(line_full_text), tok_end + 10)].rstrip()
                        if cat in ("inline_superscript", "inline_subscript"):
                            left_ctx = left_ctx.rstrip()
                            right_ctx = right_ctx.lstrip()
                        sample = f"{left_ctx}[{tok_text}]{right_ctx}"[:max_sample_len]
                        if sample not in entry["samples"]:
                            entry["samples"].append(sample)

                    idx = nxt

    results: list[dict] = []
    for cat in INLINE_FORMAT_CATEGORIES:
        data = stats[cat]
        if data["occurrence_count"] <= 0:
            continue
        results.append({
            "category": data["category"],
            "label": data["label"],
            "occurrence_count": data["occurrence_count"],
            "page_count": len(data["pages"]),
            "sample_texts": data["samples"],
            "font_names": data["font_names"],
        })
    return results


def match_default_inline_character_styles(
    char_styles: list[dict[str, Any]],
) -> dict[str, Optional[dict[str, Any]]]:
    """
    從範本字元樣式清單依屬性 (vert_align / is_italic) 與樣式名稱智慧預選預設對應，
    回傳 {category: {style_id, name, ...} | None}。
    """
    matches: dict[str, Optional[dict[str, Any]]] = {cat: None for cat in INLINE_FORMAT_CATEGORIES}
    if not char_styles:
        return matches

    def _is_fn_ref(name_lower: str) -> bool:
        return any(k in name_lower for k in ("footnote", "endnote", "註腳", "注脚", "尾註", "尾注", "reference", "annotation"))

    # Superscript ranking
    best_sup: Optional[tuple[int, dict[str, Any]]] = None
    best_sub: Optional[tuple[int, dict[str, Any]]] = None
    best_ita: Optional[tuple[int, dict[str, Any]]] = None

    for st in char_styles:
        name = str(st.get("name") or "").strip()
        if not name:
            continue
        name_l = name.lower()
        va = st.get("vert_align")
        is_italic = bool(st.get("is_italic"))
        is_fn = _is_fn_ref(name_l)

        # Superscript match
        sup_score = 0
        if re.match(r"^(?:上標|上标|superscript)(?:\s*字元|\s*字符)?$", name_l):
            sup_score = 100 if va == "superscript" else 90
        elif va == "superscript" and not is_fn:
            sup_score = 80 if ("上標" in name_l or "上标" in name_l or "sup" in name_l) else 60
        elif ("上標" in name_l or "上标" in name_l or "superscript" in name_l) and not is_fn:
            sup_score = 50
        if sup_score > 0 and (best_sup is None or sup_score > best_sup[0]):
            best_sup = (sup_score, st)

        # Subscript match
        sub_score = 0
        if re.match(r"^(?:下標|下标|subscript)(?:\s*字元|\s*字符)?$", name_l):
            sub_score = 100 if va == "subscript" else 90
        elif va == "subscript" and not is_fn:
            sub_score = 80 if ("下標" in name_l or "下标" in name_l or "sub" in name_l) else 60
        elif ("下標" in name_l or "下标" in name_l or "subscript" in name_l) and not is_fn:
            sub_score = 50
        if sub_score > 0 and (best_sub is None or sub_score > best_sub[0]):
            best_sub = (sub_score, st)

        # Italic match
        ita_score = 0
        if re.match(r"^(?:英文斜體|英文斜体|斜體|斜体|italic)(?:\s*字元|\s*字符)?$", name_l):
            ita_score = 100 if is_italic else 85
        elif ("斜體" in name_l or "斜体" in name_l or "italic" in name_l) and not is_fn:
            ita_score = 80 if is_italic else 55
        elif is_italic and not is_fn and not any(
            k in name_l for k in ("quote", "引文", "註解", "注釋", "caption", "圖說", "標題", "heading")
        ):
            ita_score = 65 if "emphasis" in name_l else 50
        if ita_score > 0 and (best_ita is None or ita_score > best_ita[0]):
            best_ita = (ita_score, st)

    if best_sup is not None:
        matches["inline_superscript"] = best_sup[1]
    if best_sub is not None:
        matches["inline_subscript"] = best_sub[1]
    if best_ita is not None:
        matches["inline_italic"] = best_ita[1]
    return matches


def _is_default_fonts_json_path(fonts_json_path: Optional[str]) -> bool:
    if not fonts_json_path:
        return True
    norm = os.path.normpath(fonts_json_path).replace("\\", "/")
    return norm in ("config/fonts.json", "fonts.json")


def _read_raw_fonts_json(fonts_json_path: Optional[str], *, allow_default_fallback: bool = True) -> dict:
    resolved = fonts_json_path or ""
    if not resolved or not os.path.exists(resolved):
        if allow_default_fallback and _is_default_fonts_json_path(fonts_json_path):
            for alt in ("config/fonts.json", "fonts.json"):
                if os.path.exists(alt):
                    resolved = alt
                    break
            else:
                return {}
        else:
            return {}
    try:
        with open(resolved, "r", encoding="utf-8") as f:
            raw = json.load(f)
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def load_inline_style_mapping(fonts_json_path: Optional[str]) -> dict[str, str]:
    """讀取指定 fonts.json 中保留的 `_inline_style_mapping` 設定（嚴格尊重 session 路徑）。"""
    raw = _read_raw_fonts_json(fonts_json_path, allow_default_fallback=False)
    inline_raw = raw.get("_inline_style_mapping")
    if not isinstance(inline_raw, dict):
        return {}
    result: dict[str, str] = {}
    for cat in INLINE_FORMAT_CATEGORIES:
        val = inline_raw.get(cat)
        if isinstance(val, str) and val.strip():
            result[cat] = val.strip()
        elif isinstance(val, dict):
            target = val.get("style_id") or val.get("mode") or val.get("target")
            if isinstance(target, str) and target.strip():
                result[cat] = target.strip()
    return result


def read_docx_styles(template_path: str) -> list[str]:
    """
    從 template.docx 讀取所有段落樣式名稱。
    回傳清單（保留原始順序）。
    """
    styles = []
    W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    try:
        with zipfile.ZipFile(template_path, "r") as z:
            if "word/styles.xml" in z.namelist():
                tree = safe_xml_fromstring(z.read("word/styles.xml"))
                for s in tree.findall(f"{W_NS}style"):
                    if s.get(f"{W_NS}type") == "paragraph":
                        name_el = s.find(f"{W_NS}name")
                        if name_el is not None:
                            val = name_el.get(f"{W_NS}val")
                            if val:
                                styles.append(val)
    except Exception as e:
        print(f"[FontAnalyzer] 讀取 template.docx 樣式失敗 ({type(e).__name__})")
    return styles


def load_fonts_json(fonts_json_path: str) -> dict:
    """
    讀取 fonts.json。
    同時支援舊格式（字體名 → 純字串值）與新格式（字體名 → {role, docx_style, ...}）。
    忽略 `_inline_style_mapping` 等 `_` 開頭保留鍵，且對明確指定的 session 路徑不跨書 fallback。
    統一回傳新格式 dict。
    """
    raw = _read_raw_fonts_json(fonts_json_path, allow_default_fallback=True)
    if not raw:
        return {}

    normalized = {}
    for key, val in raw.items():
        if not isinstance(key, str) or key in _RESERVED_FONTS_JSON_KEYS or key.startswith("_"):
            continue
        if isinstance(val, dict):
            normalized[key] = val
        elif isinstance(val, str):
            # 舊格式：值為範例文字，保留為 sample，role 未設定
            normalized[key] = {
                "role": None,
                "docx_style": None,
                "sample": val,
                "mapped_by": "legacy",
            }
    return normalized


def load_footnote_mode(fonts_json_path: str) -> Optional[str]:
    """Read persisted `_footnote_mode` from `fonts.json` if present and valid."""
    raw = _read_raw_fonts_json(fonts_json_path, allow_default_fallback=False)
    val = raw.get("_footnote_mode")
    if isinstance(val, str) and val.strip():
        return val.strip().lower()
    return None


def scan_pdf_footnote_marker_clusters(pdf_path: str, max_samples: int = 3) -> tuple[list[dict[str, Any]], str]:
    """
    Scan candidate superscript / footnote marker clusters across the PDF grouped by
    (family, font_name, size_pt), computing body_count, page-bottom bottom_count,
    and bidirectional same-page paired_count for manual review in the UI modal.
    Returns (clusters, recommended_footnote_mode).
    """
    from src.extraction.citation_and_footnote_utils import CIRCLED_MAP, _SUPERSCRIPT_CHAR_MAP

    def _sup_to_int(tok: str) -> int:
        digits = "".join(str(_SUPERSCRIPT_CHAR_MAP[c]) for c in tok if c in _SUPERSCRIPT_CHAR_MAP)
        return int(digits) if digits else 1

    # Pass 1: Determine dominant raw body font size via character histogram
    size_char_hist: dict[float, int] = {}
    with fitz.open(pdf_path) as doc:
        sample_step = 1 if len(doc) <= 80 else max(1, len(doc) // 60)
        for p_idx in range(0, len(doc), sample_step):
            for b in getattr(doc[p_idx], "get_text")("dict").get("blocks", []):
                if b.get("type") != 0:
                    continue
                for ln in b.get("lines", []):
                    for sp in ln.get("spans", []):
                        txt = (sp.get("text") or "").strip()
                        if txt:
                            sz = round(float(sp.get("size") or 0.0), 1)
                            if 6.0 <= sz <= 24.0:
                                size_char_hist[sz] = size_char_hist.get(sz, 0) + len(txt)
        body_size = max(size_char_hist.items(), key=lambda kv: kv[1])[0] if size_char_hist else 10.5

        clusters: dict[tuple[str, str, float], dict[str, Any]] = {}
        bottom_pairs_by_fam: dict[str, set[tuple[int, int]]] = {}
        bottom_count_by_fam: dict[str, int] = {}

        def _ensure_cluster(fam: str, font_n: str, sz_pt: float) -> dict[str, Any]:
            key = (fam, font_n, sz_pt)
            if key not in clusters:
                clusters[key] = {
                    "family": fam,
                    "family_label": _FN_FAMILY_LABELS.get(fam, fam),
                    "font_name": font_n,
                    "size_pt": sz_pt,
                    "body_count": 0,
                    "bottom_count": 0,
                    "paired_count": 0,
                    "sample_texts": [],
                    "recommended": False,
                    "_body_pairs": set(),
                }
            return clusters[key]

        for p_idx in range(len(doc)):
            page = doc[p_idx]
            page_num = p_idx + 1
            page_h = float(page.rect.height or 800.0)
            page_w = float(page.rect.width or 600.0)

            # Fast separator-rule + table-box probe (only check drawings/tables when vector rules exist)
            fn_rule_y: Optional[float] = None
            table_rects: list[tuple[float, float, float, float]] = []
            drawings = page.get_drawings()
            if drawings:
                rule_cands: list[float] = []
                for dr in drawings:
                    r = dr.get("rect")
                    if not r:
                        continue
                    rw = float(r.x1 - r.x0)
                    rh = float(r.y1 - r.y0)
                    if rh <= 2.5 and 25.0 <= rw <= page_w * 0.50 and (page_h * 0.45) <= float(r.y0) <= (page_h * 0.90):
                        rule_cands.append(float(r.y0))
                if rule_cands:
                    fn_rule_y = min(rule_cands)
                if len(drawings) >= 4:
                    try:
                        tf = getattr(page, "find_tables")()
                        for t in getattr(tf, "tables", []) or []:
                            tb = getattr(t, "bbox", None)
                            if tb and len(tb) >= 4:
                                table_rects.append((float(tb[0]), float(tb[1]), float(tb[2]), float(tb[3])))
                    except Exception:
                        pass

            def _in_table(bb: Any) -> bool:
                if not table_rects or not bb or len(bb) < 4:
                    return False
                cx = (float(bb[0]) + float(bb[2])) * 0.5
                cy = (float(bb[1]) + float(bb[3])) * 0.5
                return any(tx0 - 2.0 <= cx <= tx1 + 2.0 and ty0 - 2.0 <= cy <= ty1 + 2.0 for tx0, ty0, tx1, ty1 in table_rects)

            for b in getattr(page, "get_text")("dict").get("blocks", []):
                if b.get("type") != 0:
                    continue
                bbox = b.get("bbox", [0.0, 0.0, 0.0, 0.0])
                by0 = float(bbox[1])
                if by0 < page_h * 0.06 or by0 > page_h * 0.93 or _in_table(bbox):
                    continue
                b_txt = "".join(s.get("text", "") for ln in b.get("lines", []) for s in ln.get("spans", [])).strip()
                if not b_txt:
                    continue
                b_sizes = [float(s.get("size") or 0.0) for ln in b.get("lines", []) for s in ln.get("spans", []) if (s.get("text") or "").strip()]
                b_avg_sz = (sum(b_sizes) / len(b_sizes)) if b_sizes else body_size
                b_min_sz = min(b_sizes) if b_sizes else body_size
                is_bottom_zone = (
                    (fn_rule_y is not None and by0 >= fn_rule_y - 4.0 and b_min_sz <= body_size - 0.8)
                    or (fn_rule_y is None and by0 >= page_h * 0.55 and b_avg_sz <= body_size - 0.85)
                )

                if is_bottom_zone:
                    # Check trailing table note guard before classifying as page-bottom footnote
                    is_near_table = any(
                        tx0 - 15.0 <= float(bbox[2]) and float(bbox[0]) <= tx1 + 15.0 and 0.0 <= (by0 - ty1) <= 28.0
                        for tx0, ty0, tx1, ty1 in table_rects
                    )
                    if is_near_table and (fn_rule_y is None or by0 < fn_rule_y - 4.0):
                        continue
                    stripped = b_txt.lstrip()
                    for m_c in _CLUSTER_CIRCLED_RE.finditer(stripped[:4]):
                        ch = m_c.group(0)
                        if stripped.startswith(ch):
                            nid = CIRCLED_MAP.get(ch, 1)
                            bottom_count_by_fam["circled"] = bottom_count_by_fam.get("circled", 0) + 1
                            bottom_pairs_by_fam.setdefault("circled", set()).add((page_num, nid))
                            break
                    m_br = _CLUSTER_BRACKET_RE.match(stripped)
                    if m_br:
                        nid = int(m_br.group(1))
                        bottom_count_by_fam["bracket"] = bottom_count_by_fam.get("bracket", 0) + 1
                        bottom_pairs_by_fam.setdefault("bracket", set()).add((page_num, nid))
                    m_hx = _CLUSTER_HEX_RE.match(stripped)
                    if m_hx:
                        nid = int(m_hx.group(1))
                        bottom_count_by_fam["hex_bracket"] = bottom_count_by_fam.get("hex_bracket", 0) + 1
                        bottom_pairs_by_fam.setdefault("hex_bracket", set()).add((page_num, nid))
                    m_us = _CLUSTER_USUP_RE.match(stripped)
                    if m_us:
                        nid = _sup_to_int(m_us.group(0))
                        bottom_count_by_fam["superscript"] = bottom_count_by_fam.get("superscript", 0) + 1
                        bottom_pairs_by_fam.setdefault("superscript", set()).add((page_num, nid))
                    elif re.match(r"^\d{1,3}\s+(?=[^\d])", stripped) and not re.match(r"^(?:18|19|20)\d{2}\b", stripped):
                        nid = int(re.match(r"^(\d{1,3})", stripped).group(1))  # type: ignore[union-attr]
                        bottom_count_by_fam["superscript"] = bottom_count_by_fam.get("superscript", 0) + 1
                        bottom_pairs_by_fam.setdefault("superscript", set()).add((page_num, nid))
                    continue

                # Body zone span inspection
                for ln in b.get("lines", []):
                    spans = [s for s in ln.get("spans", []) if s.get("text", "")]
                    if not spans:
                        continue
                    ln_txt = "".join(s.get("text", "") for s in spans)
                    ln_non_ws = [s for s in spans if s.get("text", "").strip()]
                    ln_sizes = [float(s.get("size") or 0.0) for s in ln_non_ws if float(s.get("size") or 0.0) > 0]
                    ref_sz = max(ln_sizes) if ln_sizes else body_size
                    pos = 0
                    for sp_i, sp in enumerate(spans):
                        sp_txt = sp.get("text", "")
                        sp_len = len(sp_txt)
                        sp_font = (sp.get("font") or "Unknown").split("+")[-1]
                        sp_sz = round(float(sp.get("size") or ref_sz), 1)
                        sp_flags = int(sp.get("flags") or 0)
                        is_small_or_sup = bool((sp_flags & 1) or sp_sz <= body_size * 0.88)

                        # 1. Circled markers
                        for mc in _CLUSTER_CIRCLED_RE.finditer(sp_txt):
                            abs_p = pos + mc.start()
                            prev_c = ln_txt[abs_p - 1] if abs_p > 0 else ""
                            next_c = ln_txt[abs_p + 1] if abs_p + 1 < len(ln_txt) else ""
                            if not is_small_or_sup and ((prev_c and re.match(r"[A-Za-z0-9]", prev_c)) or (next_c and re.match(r"[∶:/\\\-]", next_c))):
                                continue
                            cl = _ensure_cluster("circled", sp_font, sp_sz)
                            cl["body_count"] += 1
                            nid = CIRCLED_MAP.get(mc.group(0), 1)
                            cl["_body_pairs"].add((page_num, nid))
                            if len(cl["sample_texts"]) < max_samples:
                                snip = ln_txt[max(0, abs_p - 10):min(len(ln_txt), abs_p + 14)].strip()
                                if snip and snip not in cl["sample_texts"]:
                                    cl["sample_texts"].append(snip)

                        # 2. Square bracket [N]
                        for mbr in _CLUSTER_BRACKET_RE.finditer(sp_txt):
                            cl = _ensure_cluster("bracket", sp_font, sp_sz)
                            cl["body_count"] += 1
                            cl["_body_pairs"].add((page_num, int(mbr.group(1))))
                            if len(cl["sample_texts"]) < max_samples:
                                abs_p = pos + mbr.start()
                                snip = ln_txt[max(0, abs_p - 10):min(len(ln_txt), abs_p + 16)].strip()
                                if snip and snip not in cl["sample_texts"]:
                                    cl["sample_texts"].append(snip)

                        # 3. Hexagonal bracket 〔N〕
                        for mhx in _CLUSTER_HEX_RE.finditer(sp_txt):
                            cl = _ensure_cluster("hex_bracket", sp_font, sp_sz)
                            cl["body_count"] += 1
                            cl["_body_pairs"].add((page_num, int(mhx.group(1))))
                            if len(cl["sample_texts"]) < max_samples:
                                abs_p = pos + mhx.start()
                                snip = ln_txt[max(0, abs_p - 10):min(len(ln_txt), abs_p + 16)].strip()
                                if snip and snip not in cl["sample_texts"]:
                                    cl["sample_texts"].append(snip)

                        # 4. Raised pure numeric superscript (or Unicode superscript)
                        stripped_sp = sp_txt.strip()
                        if _CLUSTER_USUP_RE.fullmatch(stripped_sp):
                            cl = _ensure_cluster("superscript", sp_font, sp_sz)
                            cl["body_count"] += 1
                            cl["_body_pairs"].add((page_num, _sup_to_int(stripped_sp)))
                            if len(cl["sample_texts"]) < max_samples:
                                snip = ln_txt[max(0, pos - 10):min(len(ln_txt), pos + sp_len + 10)].strip()
                                if snip and snip not in cl["sample_texts"]:
                                    cl["sample_texts"].append(snip)
                        elif re.fullmatch(r"\d{1,3}", stripped_sp) and is_small_or_sup:
                            prev_t = "".join(s.get("text", "") for s in spans[:sp_i]).rstrip()
                            if not re.search(r"(?:\d|cm|mm|km|mg|kg|ml|g|l|m)\s*$", prev_t, re.I):
                                cl = _ensure_cluster("superscript", sp_font, sp_sz)
                                cl["body_count"] += 1
                                cl["_body_pairs"].add((page_num, int(stripped_sp)))
                                if len(cl["sample_texts"]) < max_samples:
                                    snip = ln_txt[max(0, pos - 10):min(len(ln_txt), pos + sp_len + 10)].strip()
                                    if snip and snip not in cl["sample_texts"]:
                                        cl["sample_texts"].append(snip)

                        pos += sp_len

    out_clusters: list[dict[str, Any]] = []
    for cl in clusters.values():
        fam = cl["family"]
        b_pairs = bottom_pairs_by_fam.get(fam, set())
        paired = len(cl["_body_pairs"] & b_pairs)
        cl["bottom_count"] = bottom_count_by_fam.get(fam, 0)
        cl["paired_count"] = paired
        cl.pop("_body_pairs", None)
        out_clusters.append(cl)

    out_clusters.sort(key=lambda c: (-c["paired_count"], -c["bottom_count"], -c["body_count"]))
    recommended_mode = "none"
    if out_clusters and out_clusters[0]["paired_count"] > 0:
        out_clusters[0]["recommended"] = True
        recommended_mode = str(out_clusters[0]["family"])

    return out_clusters, recommended_mode


def save_fonts_json(
    fonts_json_path: str,
    mapping: dict,
    remove_keys: Optional[list] = None,
    inline_style_mapping: Optional[dict] = None,
    footnote_mode: Optional[str] = None,
) -> None:
    """將字體角色與行內字元樣式對應表寫入 fonts.json（尊重明確 session 路徑，不污染全域預設）。"""
    raw_existing = _read_raw_fonts_json(fonts_json_path, allow_default_fallback=False)
    existing_fonts: dict[str, Any] = {}
    for k, v in raw_existing.items():
        if not isinstance(k, str) or k in _RESERVED_FONTS_JSON_KEYS or k.startswith("_"):
            continue
        if isinstance(v, dict):
            existing_fonts[k] = v
        elif isinstance(v, str):
            existing_fonts[k] = {
                "role": None,
                "docx_style": None,
                "sample": v,
                "mapped_by": "legacy",
            }

    if remove_keys:
        for k in remove_keys:
            if isinstance(k, str) and not k.startswith("_"):
                existing_fonts.pop(k, None)

    preserved_inline = raw_existing.get("_inline_style_mapping")
    if isinstance(preserved_inline, dict):
        inline_store: dict[str, Any] = dict(preserved_inline)
    else:
        inline_store = {}

    if isinstance(mapping, dict):
        for k, v in mapping.items():
            if k == "_inline_style_mapping":
                if isinstance(v, dict):
                    inline_store.update(v)
                continue
            if isinstance(k, str) and k.startswith("_"):
                continue
            existing_fonts[k] = v

    if inline_style_mapping is not None and isinstance(inline_style_mapping, dict):
        for cat in INLINE_FORMAT_CATEGORIES:
            val = inline_style_mapping.get(cat)
            if isinstance(val, str) and val.strip():
                inline_store[cat] = val.strip()

    if inline_store:
        existing_fonts["_inline_style_mapping"] = inline_store

    preserved_fn_mode = raw_existing.get("_footnote_mode")
    if isinstance(footnote_mode, str) and footnote_mode.strip():
        existing_fonts["_footnote_mode"] = footnote_mode.strip().lower()
    elif isinstance(mapping, dict) and isinstance(mapping.get("_footnote_mode"), str):
        existing_fonts["_footnote_mode"] = str(mapping["_footnote_mode"]).strip().lower()
    elif isinstance(preserved_fn_mode, str) and preserved_fn_mode.strip():
        existing_fonts["_footnote_mode"] = preserved_fn_mode.strip().lower()

    parent_dir = os.path.dirname(os.path.abspath(fonts_json_path))
    if parent_dir:
        os.makedirs(parent_dir, exist_ok=True)
    with open(fonts_json_path, "w", encoding="utf-8") as f:
        json.dump(existing_fonts, f, ensure_ascii=False, indent=2)


def save_ai_layout_suggestions_to_fonts_json(fonts_json_path: str, suggestions: dict) -> int:
    """Persist AI layout suggestions (mapped_by='ai_layout') without overwriting user-confirmed entries."""
    if not suggestions or not isinstance(suggestions, dict):
        return 0
    raw_existing = _read_raw_fonts_json(fonts_json_path, allow_default_fallback=False)
    existing = load_fonts_json(fonts_json_path) if os.path.exists(fonts_json_path) else {}
    updated = 0
    for font_name, info in suggestions.items():
        if not font_name or font_name.startswith("_") or not isinstance(info, dict):
            continue
        prev = existing.get(font_name)
        if isinstance(prev, dict) and prev.get("mapped_by") == "user" and (prev.get("role") or prev.get("docx_style")):
            continue
        role = info.get("role")
        docx_style = info.get("docx_style")
        if not role and not docx_style:
            continue
        merged_style = docx_style if docx_style is not None else (prev.get("docx_style") if isinstance(prev, dict) else None)
        entry: dict = {
            "role": role,
            "docx_style": merged_style,
            "mapped_by": info.get("mapped_by") or "ai_layout",
        }
        if info.get("confidence") is not None:
            entry["confidence"] = info.get("confidence")
        if info.get("reason"):
            entry["reason"] = info.get("reason")
        if info.get("sample"):
            entry["sample"] = info.get("sample")
        existing[font_name] = entry
        updated += 1
    if updated > 0:
        if isinstance(raw_existing.get("_inline_style_mapping"), dict):
            existing["_inline_style_mapping"] = raw_existing["_inline_style_mapping"]
        parent_dir = os.path.dirname(os.path.abspath(fonts_json_path))
        if parent_dir:
            os.makedirs(parent_dir, exist_ok=True)
        with open(fonts_json_path, "w", encoding="utf-8") as f:
            json.dump(existing, f, ensure_ascii=False, indent=2)
    return updated


def get_font_role_map(fonts_json_path: str) -> dict[str, dict]:
    """
    供 book_layout_extractor 呼叫：
    回傳 {font_name: {role, docx_style}} 的對應表，
    包含已由人工設定 role 或 docx_style 的項目（忽略保留 `_` 鍵）。
    """
    raw = load_fonts_json(fonts_json_path)
    result = {}
    for name, data in raw.items():
        if name.startswith("_") or name in _RESERVED_FONTS_JSON_KEYS:
            continue
        if isinstance(data, dict) and (data.get("role") or data.get("docx_style")) and data.get("mapped_by") != "legacy":
            result[name] = data
    return result


def derive_style_mapping_from_fonts(
    fonts_json_path: str,
    base_style_mapping: Optional[dict] = None,
    active_font_names: Optional[list | set] = None,
) -> dict:
    """
    從 fonts.json 的字體審閱確認值推導通用角色樣式對應表 (h1, h2, h3, h4, body, image_caption, kaiti)，
    作為獨立 Word 樣式角色對應 UI 收斂後的內部相容 fallback。
    若呼叫端已明確傳入 base_style_mapping 的非空欄位，優先保留呼叫端設定。
    若提供 active_font_names，僅從當前 PDF 出現的字體群組推導。
    """
    merged: dict = {}
    if isinstance(base_style_mapping, dict):
        for k, v in base_style_mapping.items():
            if isinstance(v, str) and v.strip():
                merged[k] = v.strip()

    role_to_key = {
        "h1": "h1",
        "h2": "h2",
        "h3": "h3",
        "h4": "h4",
        "正文": "body",
        "內文": "body",
        "body": "body",
        "圖說": "image_caption",
        "图说": "image_caption",
        "caption": "image_caption",
        "image_caption": "image_caption",
        "楷體": "kaiti",
        "楷体": "kaiti",
        "kaiti": "kaiti",
        "blockquote": "kaiti",
    }

    active_set = {str(x) for x in active_font_names} if active_font_names is not None else None
    font_map = get_font_role_map(fonts_json_path)
    for font_name, entry in font_map.items():
        if font_name in _RESERVED_FONTS_JSON_KEYS or font_name.startswith("_"):
            continue
        if active_set is not None and font_name not in active_set:
            continue
        if not isinstance(entry, dict):
            continue
        docx_style = (entry.get("docx_style") or "").strip()
        if not docx_style:
            continue
        raw_role = (entry.get("role") or "").strip()
        target_key = role_to_key.get(raw_role.lower()) if raw_role else None
        if not target_key:
            if re.search(r"標題\s*1|heading\s*1", docx_style, re.I):
                target_key = "h1"
            elif re.search(r"標題\s*2|heading\s*2", docx_style, re.I):
                target_key = "h2"
            elif re.search(r"標題\s*3|heading\s*3", docx_style, re.I):
                target_key = "h3"
            elif re.search(r"標題\s*4|heading\s*4", docx_style, re.I):
                target_key = "h4"
            elif re.search(r"圖說|图说|caption", docx_style, re.I):
                target_key = "image_caption"
            elif re.search(r"楷|kai", docx_style, re.I):
                target_key = "kaiti"
            elif re.search(r"正文|內文|normal|body", docx_style, re.I):
                target_key = "body"
        if target_key and not merged.get(target_key):
            merged[target_key] = docx_style

    return merged


def analyze_pdf_for_ui(pdf_path: str, template_path: Optional[str], fonts_json_path: str) -> dict:
    """
    整合入口：掃描 PDF 字體與行內字元格式、讀取 docx 段落與字元樣式、讀取已存的對應表，
    回傳供前端 Modal 使用的 JSON。
    掃描階段不自動呼叫 Gemma（Gemma 採按需觸發）。
    """
    fonts = scan_pdf_fonts(pdf_path)
    inline_formats_raw = scan_pdf_inline_formats(pdf_path)
    footnote_clusters, recommended_footnote_mode = scan_pdf_footnote_marker_clusters(pdf_path)
    saved_footnote_mode = load_footnote_mode(fonts_json_path)
    docx_styles = read_docx_styles(template_path) if template_path else []
    docx_style_profiles = []
    docx_character_styles: list[dict[str, Any]] = []
    if template_path:
        try:
            docx_style_profiles = read_docx_style_profiles(template_path)
        except Exception:
            docx_style_profiles = []
        try:
            docx_character_styles = read_docx_character_styles(template_path)
        except Exception:
            docx_character_styles = []
    existing_mapping = load_fonts_json(fonts_json_path)
    saved_inline_mapping = load_inline_style_mapping(fonts_json_path)

    # 合併現有對應（讓已設定過的字體在 UI 中預選，未設定者預設為「auto」）
    for font in fonts:
        name = font["name"]
        if name in existing_mapping:
            existing = existing_mapping[name]
            role = existing.get("role") if isinstance(existing, dict) else None
            docx_style = existing.get("docx_style") if isinstance(existing, dict) else None
            mapped_by = existing.get("mapped_by") if isinstance(existing, dict) else None
            font["current_role"] = role if (role or docx_style) else "auto"
            font["current_docx_style"] = docx_style
            font["mapped_by"] = mapped_by
            if mapped_by == "ai_layout":
                font["ai_layout_retained"] = True
                font["ai_layout_confidence"] = existing.get("confidence")
                font["ai_layout_reason"] = existing.get("reason")
        else:
            font["current_role"] = "auto"
            font["current_docx_style"] = None
            font["mapped_by"] = None
        font_str = font["name"].lower()
        if any(k in font_str for k in ["kaiti", "kai_ti", "fzkt", "fzkai", "stkaiti", "kai", "楷"]):
            font["suggested_role"] = "楷體"
        elif any(k in font_str for k in ["fangsong", "fang_song", "fzfs", "stfangsong", "仿宋"]):
            font["suggested_role"] = "楷體"
        elif any(k in font_str for k in ["songti", "song_ti", "fzss", "fzsong", "stsong", "simsun", "nsimsun", "mingliu", "宋"]):
            font["suggested_role"] = "正文"
        elif any(k in font_str for k in ["heiti", "hei_ti", "fzht", "fzhei", "stheiti", "simhei", "yahei", "黑"]):
            font["suggested_role"] = "H2" if font.get("size_pt", 0) >= 12.0 else "正文"
        else:
            font["suggested_role"] = None
        font["gemma_status"] = "not_run"

    # 智慧預選字元樣式對應，並回填 inline_formats / inline_style_mapping
    smart_char_matches = match_default_inline_character_styles(docx_character_styles)
    valid_char_ids = {s["style_id"] for s in docx_character_styles if s.get("style_id")}
    char_name_to_id = {s["name"]: s["style_id"] for s in docx_character_styles if s.get("name") and s.get("style_id")}

    inline_style_mapping: dict[str, str] = {}
    for cat in INLINE_FORMAT_CATEGORIES:
        matched_style = smart_char_matches.get(cat)
        default_target = matched_style["style_id"] if matched_style else "direct"
        saved_target = saved_inline_mapping.get(cat)
        if saved_target in ("direct", "ignore"):
            inline_style_mapping[cat] = saved_target
        elif saved_target and (not valid_char_ids or saved_target in valid_char_ids):
            inline_style_mapping[cat] = saved_target
        elif saved_target and saved_target in char_name_to_id:
            inline_style_mapping[cat] = char_name_to_id[saved_target]
        else:
            inline_style_mapping[cat] = default_target

    inline_formats: list[dict[str, Any]] = []
    for item in inline_formats_raw:
        cat = item["category"]
        matched_style = smart_char_matches.get(cat)
        inline_formats.append({
            **item,
            "suggested_style_id": matched_style["style_id"] if matched_style else None,
            "suggested_style_name": matched_style["name"] if matched_style else None,
            "current_target": inline_style_mapping.get(cat, "direct"),
        })

    # 固定預設角色清單（作為 fallback，若 docx 無樣式時使用）
    default_roles = ["H1", "H2", "H3", "H4", "圖說", "楷體", "正文", "忽略"]

    return {
        "fonts": fonts,
        "docx_styles": docx_styles,
        "docx_style_profiles": docx_style_profiles,
        "docx_character_styles": docx_character_styles,
        "inline_formats": inline_formats,
        "inline_style_mapping": inline_style_mapping,
        "default_roles": default_roles,
        "footnote_clusters": footnote_clusters,
        "recommended_footnote_mode": recommended_footnote_mode,
        "saved_footnote_mode": saved_footnote_mode,
    }


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="掃描 PDF 字體並輸出 JSON")
    parser.add_argument("pdf_path", help="PDF 檔案路徑")
    parser.add_argument("--template", help="template.docx 路徑（選用）", default=None)
    parser.add_argument("--fonts_json", help="fonts.json 路徑", default="config/fonts.json")
    args = parser.parse_args()

    result = analyze_pdf_for_ui(
        pdf_path=args.pdf_path,
        template_path=args.template,
        fonts_json_path=args.fonts_json,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
