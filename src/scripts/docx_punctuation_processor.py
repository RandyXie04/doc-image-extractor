# -*- coding: utf-8 -*-
"""
DOCX Global Punctuation & Taiwanese Quote Post-Processor (A7-1 / Decision Q3)
=============================================================================
Applies global Taiwanese quote normalization and adjacent-quote pause insertion
directly on finalized .docx OpenXML parts (`word/document.xml`, `word/footnotes.xml`,
`word/endnotes.xml`) using `lxml.etree`.

Safety invariants:
1. Rule files reject flat Hanzi dictionaries and any key/value containing Hanzi
   or ASCII alphanumerics.
2. Non-<w:t> inline nodes (<m:oMath>, drawing, footnoteReference, tab, br, fldChar)
   act as hard `\\uFFFC` barriers so rules never splice across math, drawings, or fields.
3. Quote normalization runs first (converting “”/＂/CJK-context "" -> 「」 and
   ‘’/‵‵/CJK-context '' -> 『』 while preserving English prose like "Phase III",
   patient's, and 5'), followed by right-to-left splice for `common` rules.
4. Spliced runs preserve clean rPr boundaries (bold/italic only when both sides
   share them; vertAlign/u/highlight/rStyle stripped) and close hyperlinks safely.
"""

from __future__ import annotations

import copy
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import docx
from lxml import etree  # type: ignore[attr-defined]

try:
    from src.utils.path_helper import get_config_dir, get_data_dir
except ImportError:
    import sys

    _fallback_root = Path(__file__).resolve().parents[2]
    if str(_fallback_root) not in sys.path:
        sys.path.insert(0, str(_fallback_root))
    from src.utils.path_helper import get_config_dir, get_data_dir


_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_W = f"{{{_W_NS}}}"
_M_NS = "http://schemas.openxmlformats.org/officeDocument/2006/math"
_M = f"{{{_M_NS}}}"
_XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"

_BARRIER = "\uFFFC"

_HANZI_RE = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf\uf900-\ufaff\U00020000-\U0002ceaf]")
_ASCII_ALNUM_RE = re.compile(r"[A-Za-z0-9]")

_ALLOWED_TOP_LEVEL_KEYS = frozenset({"quote_map", "common", "zh_hant", "zh_hans"})
_RULE_BUCKET_KEYS = ("common", "zh_hant", "zh_hans")

_SKIP_META_TAGS = frozenset(
    {
        f"{_W}pPr",
        f"{_W}bookmarkStart",
        f"{_W}bookmarkEnd",
        f"{_W}proofErr",
        f"{_W}permStart",
        f"{_W}permEnd",
        f"{_W}moveFromRangeStart",
        f"{_W}moveFromRangeEnd",
        f"{_W}moveToRangeStart",
        f"{_W}moveToRangeEnd",
        f"{_W}customXmlInsRangeStart",
        f"{_W}customXmlInsRangeEnd",
        f"{_W}customXmlDelRangeStart",
        f"{_W}customXmlDelRangeEnd",
    }
)
_INLINE_WRAPPER_TAGS = frozenset(
    {
        f"{_W}ins",
        f"{_W}smartTag",
        f"{_W}sdtContent",
        f"{_W}sdt",
    }
)
_STRIP_RPR_TAGS = frozenset(
    {
        f"{_W}vertAlign",
        f"{_W}u",
        f"{_W}highlight",
        f"{_W}rStyle",
    }
)
_BOOL_FLAG_TAGS = frozenset(
    {
        f"{_W}b",
        f"{_W}bCs",
        f"{_W}i",
        f"{_W}iCs",
    }
)

DEFAULT_PUNCTUATION_RULES: Dict[str, Any] = {
    "quote_map": {
        "double": ["「", "」"],
        "single": ["『", "』"],
        "sources_double": ["“", "”", "＂"],
        "sources_single": ["‘", "’", "‵"],
        "ascii_paired_when_cjk": True,
    },
    "common": {
        "》《": "》、《",
        "〉〈": "〉、〈",
        "」「": "」、「",
        "』『": "』、『",
    },
    "zh_hant": {},
    "zh_hans": {},
}


@dataclass
class _TextSegment:
    start: int
    end: int
    text: str
    t_el: Any
    r_el: Any
    hyperlink_el: Any = None


def _safe_xml_parser() -> etree.XMLParser:
    return etree.XMLParser(resolve_entities=False, no_network=True, remove_blank_text=False)


def _assert_no_hanzi_or_alnum(value: str, context: str) -> None:
    if _HANZI_RE.search(value):
        raise ValueError(
            f"Punctuation rule {context} must not contain Hanzi characters: {value!r}"
        )
    if _ASCII_ALNUM_RE.search(value):
        raise ValueError(
            f"Punctuation rule {context} must not contain ASCII alphanumeric characters: {value!r}"
        )


def validate_punctuation_rules(raw: Any) -> Dict[str, Any]:
    """
    Validates punctuation rule configuration.
    Rejects flat Hanzi/text dictionaries and any rule keys/values containing
    Hanzi or ASCII alphanumerics.
    """
    if not isinstance(raw, dict):
        raise ValueError("Punctuation rules configuration must be a JSON object.")

    for top_key, top_val in raw.items():
        if not isinstance(top_key, str):
            raise ValueError(f"Invalid non-string rule key: {top_key!r}")
        if top_key.startswith("_"):
            continue
        if top_key not in _ALLOWED_TOP_LEVEL_KEYS:
            raise ValueError(
                f"Rejected unrecognized or flat dictionary key {top_key!r}; "
                f"allowed keys are {sorted(_ALLOWED_TOP_LEVEL_KEYS)}."
            )
        if top_key == "quote_map":
            if not isinstance(top_val, dict):
                raise ValueError("'quote_map' must be an object.")
            for qk in ("double", "single"):
                if qk in top_val:
                    pair = top_val[qk]
                    if (
                        not isinstance(pair, list)
                        or len(pair) != 2
                        or not all(isinstance(item, str) and item for item in pair)
                    ):
                        raise ValueError(f"quote_map.{qk} must be a 2-element string list.")
                    for item in pair:
                        _assert_no_hanzi_or_alnum(item, f"quote_map.{qk}")
            for sk in ("sources_double", "sources_single"):
                if sk in top_val:
                    items = top_val[sk]
                    if not isinstance(items, list) or not all(
                        isinstance(item, str) and len(item) == 1 for item in items
                    ):
                        raise ValueError(f"quote_map.{sk} must be a list of single characters.")
                    for item in items:
                        _assert_no_hanzi_or_alnum(item, f"quote_map.{sk}")
            if "ascii_paired_when_cjk" in top_val and not isinstance(
                top_val["ascii_paired_when_cjk"], bool
            ):
                raise ValueError("quote_map.ascii_paired_when_cjk must be a boolean.")
        else:
            if not isinstance(top_val, dict):
                raise ValueError(f"Bucket {top_key!r} must be an object mapping punctuation strings.")
            for k, v in top_val.items():
                if not isinstance(k, str) or not k:
                    raise ValueError(f"Invalid rule key in {top_key!r}: {k!r}")
                if k.startswith("_"):
                    continue
                if not isinstance(v, str) or not v:
                    raise ValueError(f"Invalid rule value for {k!r} in {top_key!r}: {v!r}")
                _assert_no_hanzi_or_alnum(k, f"{top_key} key")
                _assert_no_hanzi_or_alnum(v, f"{top_key} value for {k!r}")

    normalized: Dict[str, Any] = {
        "quote_map": copy.deepcopy(raw.get("quote_map", DEFAULT_PUNCTUATION_RULES["quote_map"])),
        "common": dict(raw.get("common", {})),
        "zh_hant": dict(raw.get("zh_hant", {})),
        "zh_hans": dict(raw.get("zh_hans", {})),
    }
    return normalized


def resolve_punctuation_rules_path(rules_path: Optional[str | Path] = None) -> Optional[Path]:
    """
    Resolves punctuation rules JSON path:
    1. Explicit `rules_path` if provided.
    2. `config/punctuation_rules.json`
    3. `data/JSON/founder_correction_dict.json` or `data/Json/founder_correction_dict.json`
    """
    if rules_path is not None:
        return Path(rules_path)

    config_candidate = get_config_dir() / "punctuation_rules.json"
    if config_candidate.exists():
        return config_candidate

    data_dir = get_data_dir()
    for folder_name in ("JSON", "Json"):
        cand = data_dir / folder_name / "founder_correction_dict.json"
        if cand.exists():
            return cand
    return None


def load_punctuation_rules(rules_path: Optional[str | Path] = None) -> Dict[str, Any]:
    """Loads and validates punctuation rules from JSON (falling back to defaults if none exists)."""
    resolved = resolve_punctuation_rules_path(rules_path)
    if resolved is None:
        return copy.deepcopy(DEFAULT_PUNCTUATION_RULES)
    if not resolved.exists():
        if rules_path is not None:
            raise FileNotFoundError(f"Punctuation rules file not found: {resolved}")
        return copy.deepcopy(DEFAULT_PUNCTUATION_RULES)

    with open(resolved, "r", encoding="utf-8") as f:
        raw = json.load(f)
    return validate_punctuation_rules(raw)


def _is_cjk_context_char(ch: str) -> bool:
    """Returns True for CJK ideographs, CJK/fullwidth punctuation, and CJK typographic symbols."""
    if not ch or ch == _BARRIER:
        return False
    code = ord(ch)
    return (
        0x4E00 <= code <= 0x9FFF
        or 0x3400 <= code <= 0x4DBF
        or 0xF900 <= code <= 0xFAFF
        or 0x20000 <= code <= 0x2CEAF
        or 0x3000 <= code <= 0x303F
        or 0x3040 <= code <= 0x30FF
        or 0x3100 <= code <= 0x312F
        or (0xFF01 <= code <= 0xFF60 and ch != "＂" and ch != "＇")
        or 0xFFE0 <= code <= 0xFFEF
        or ch in ("—", "…", "·")
    )


def _is_ascii_alnum(ch: str) -> bool:
    return bool(ch) and ch.isascii() and ch.isalnum()


def _is_isolated_quote_alnum_guarded(vtext: str, idx: int, *, is_close: bool) -> bool:
    left_ch = vtext[idx - 1] if idx > 0 else ""
    right_ch = vtext[idx + 1] if idx + 1 < len(vtext) else ""
    if is_close and left_ch.isascii() and left_ch.isdigit():
        return True
    if _is_ascii_alnum(left_ch) and _is_ascii_alnum(right_ch):
        return True
    if _is_ascii_alnum(left_ch) and not _is_cjk_context_char(right_ch):
        return True
    if _is_ascii_alnum(right_ch) and not _is_cjk_context_char(left_ch):
        return True
    return False


def _is_single_apostrophe_or_prime(vtext: str, idx: int, *, stack_empty: bool) -> bool:
    left_ch = vtext[idx - 1] if idx > 0 else ""
    right_ch = vtext[idx + 1] if idx + 1 < len(vtext) else ""
    if _is_ascii_alnum(left_ch) and _is_ascii_alnum(right_ch):
        return True
    if stack_empty and left_ch.isascii() and left_ch.isdigit():
        return True
    if stack_empty and left_ch.isascii() and left_ch.isalpha():
        return True
    return False


def _compute_quote_replacements(vtext: str, quote_map: Dict[str, Any]) -> Dict[int, str]:
    """
    Computes single-character quote normalizations in vtext:
    - “” / ＂ -> 「」 (plus isolated “/”/＂ when safe)
    - ‘’ / ‵‵ -> 『』 (preserving English apostrophes/primes like patient’s, 5’)
    - Paired ASCII "" / '' -> 「」 / 『』 strictly when enclosed text or adjacent char is CJK/fullwidth
      (preserving English prose like "Phase III", patient's, 5').
    """
    replacements: Dict[int, str] = {}
    if not vtext:
        return replacements

    dbl_pair = quote_map.get("double", ["「", "」"])
    sgl_pair = quote_map.get("single", ["『", "』"])
    dbl_open, dbl_close = dbl_pair[0], dbl_pair[1]
    sgl_open, sgl_close = sgl_pair[0], sgl_pair[1]
    src_dbl = set(quote_map.get("sources_double", ["“", "”", "＂"]))
    src_sgl = set(quote_map.get("sources_single", ["‘", "’", "‵"]))
    ascii_paired_when_cjk = bool(quote_map.get("ascii_paired_when_cjk", True))

    # 1. Curly double quotes “ / ”
    if "“" in src_dbl or "”" in src_dbl:
        dbl_stack: List[int] = []
        for idx, ch in enumerate(vtext):
            if ch == "“" and "“" in src_dbl:
                dbl_stack.append(idx)
            elif ch == "”" and "”" in src_dbl:
                if dbl_stack:
                    oi = dbl_stack.pop()
                    replacements[oi] = dbl_open
                    replacements[idx] = dbl_close
                elif not _is_isolated_quote_alnum_guarded(vtext, idx, is_close=True):
                    replacements[idx] = dbl_close
        for oi in dbl_stack:
            if not _is_isolated_quote_alnum_guarded(vtext, oi, is_close=False):
                replacements[oi] = dbl_open

    # 2. Fullwidth symmetric double quote ＂
    if "＂" in src_dbl:
        fw_dbl_positions = [idx for idx, ch in enumerate(vtext) if ch == "＂"]
        for i in range(0, len(fw_dbl_positions) - 1, 2):
            replacements[fw_dbl_positions[i]] = dbl_open
            replacements[fw_dbl_positions[i + 1]] = dbl_close
        if len(fw_dbl_positions) % 2 == 1:
            odd_idx = fw_dbl_positions[-1]
            left_ch = vtext[odd_idx - 1] if odd_idx > 0 else ""
            is_open = odd_idx == 0 or left_ch.isspace() or left_ch in ("：", "，", "、", "；", "（", "(", "「", "『", "《", _BARRIER)
            if not _is_isolated_quote_alnum_guarded(vtext, odd_idx, is_close=not is_open):
                replacements[odd_idx] = dbl_open if is_open else dbl_close

    # 3. Curly single quotes ‘ / ’
    if "‘" in src_sgl or "’" in src_sgl:
        sgl_stack: List[int] = []
        for idx, ch in enumerate(vtext):
            if ch == "‘" and "‘" in src_sgl:
                sgl_stack.append(idx)
            elif ch == "’" and "’" in src_sgl:
                if _is_single_apostrophe_or_prime(vtext, idx, stack_empty=not sgl_stack):
                    continue
                if sgl_stack:
                    oi = sgl_stack.pop()
                    replacements[oi] = sgl_open
                    replacements[idx] = sgl_close
                elif not _is_isolated_quote_alnum_guarded(vtext, idx, is_close=True):
                    replacements[idx] = sgl_close
        for oi in sgl_stack:
            if not _is_isolated_quote_alnum_guarded(vtext, oi, is_close=False):
                replacements[oi] = sgl_open

    # 4. Symmetric single prime-quote ‵
    if "‵" in src_sgl:
        prime_positions = [idx for idx, ch in enumerate(vtext) if ch == "‵"]
        for i in range(0, len(prime_positions) - 1, 2):
            replacements[prime_positions[i]] = sgl_open
            replacements[prime_positions[i + 1]] = sgl_close
        if len(prime_positions) % 2 == 1:
            odd_idx = prime_positions[-1]
            left_ch = vtext[odd_idx - 1] if odd_idx > 0 else ""
            is_open = odd_idx == 0 or left_ch.isspace() or left_ch in ("：", "，", "、", "；", "（", "(", "「", "『", _BARRIER)
            if not _is_isolated_quote_alnum_guarded(vtext, odd_idx, is_close=not is_open):
                replacements[odd_idx] = sgl_open if is_open else sgl_close

    # 5. Paired ASCII straight quotes "" and '' strictly in CJK/fullwidth context
    if ascii_paired_when_cjk:
        open_dbl: Optional[int] = None
        for idx, ch in enumerate(vtext):
            if ch != '"':
                continue
            if open_dbl is None:
                if (
                    idx > 0
                    and vtext[idx - 1].isascii()
                    and vtext[idx - 1].isdigit()
                    and (idx + 1 >= len(vtext) or vtext[idx + 1].isspace() or vtext[idx + 1] in ",.;:)!?）】")
                ):
                    continue
                open_dbl = idx
            else:
                enclosed = vtext[open_dbl + 1 : idx]
                left_ch = vtext[open_dbl - 1] if open_dbl > 0 else ""
                right_ch = vtext[idx + 1] if idx + 1 < len(vtext) else ""
                if (
                    any(_is_cjk_context_char(c) for c in enclosed)
                    or _is_cjk_context_char(left_ch)
                    or _is_cjk_context_char(right_ch)
                ):
                    replacements[open_dbl] = dbl_open
                    replacements[idx] = dbl_close
                open_dbl = None

        open_sgl: Optional[int] = None
        for idx, ch in enumerate(vtext):
            if ch != "'":
                continue
            if _is_single_apostrophe_or_prime(vtext, idx, stack_empty=(open_sgl is None)):
                continue
            if open_sgl is None:
                open_sgl = idx
            else:
                enclosed = vtext[open_sgl + 1 : idx]
                left_ch = vtext[open_sgl - 1] if open_sgl > 0 else ""
                right_ch = vtext[idx + 1] if idx + 1 < len(vtext) else ""
                if (
                    any(_is_cjk_context_char(c) for c in enclosed)
                    or _is_cjk_context_char(left_ch)
                    or _is_cjk_context_char(right_ch)
                ):
                    replacements[open_sgl] = sgl_open
                    replacements[idx] = sgl_close
                open_sgl = None

    return replacements


def _set_t_text(t_el: Any, text: str) -> None:
    t_el.text = text
    if text[:1].isspace() or text[-1:].isspace():
        t_el.set(_XML_SPACE, "preserve")
    elif _XML_SPACE in t_el.attrib:
        del t_el.attrib[_XML_SPACE]


def _is_rpr_flag_on(rPr: Any, local_name: str) -> bool:
    if rPr is None:
        return False
    el = rPr.find(f"{_W}{local_name}")
    if el is None:
        return False
    val = el.get(f"{_W}val")
    return val not in ("0", "false", "off")


def _build_clean_rpr(left_r: Any, right_r: Any) -> Optional[Any]:
    """
    Constructs clean <w:rPr> for a spliced punctuation run:
    - Strips vertAlign, u, highlight, rStyle.
    - Keeps b / i ONLY when BOTH left and right runs have them active.
    """
    left_rpr = left_r.find(f"{_W}rPr") if left_r is not None else None
    right_rpr = right_r.find(f"{_W}rPr") if right_r is not None else None
    src_rpr = left_rpr if left_rpr is not None else right_rpr
    if src_rpr is None:
        return None

    base = copy.deepcopy(src_rpr)
    for child in list(base):
        if child.tag in _STRIP_RPR_TAGS or child.tag in _BOOL_FLAG_TAGS:
            base.remove(child)

    both_bold = _is_rpr_flag_on(left_rpr, "b") and _is_rpr_flag_on(right_rpr, "b")
    both_italic = _is_rpr_flag_on(left_rpr, "i") and _is_rpr_flag_on(right_rpr, "i")

    insert_at = 0
    rfonts = base.find(f"{_W}rFonts")
    if rfonts is not None:
        insert_at = list(base).index(rfonts) + 1
    if both_bold:
        base.insert(insert_at, etree.Element(f"{_W}b"))
        insert_at += 1
    if both_italic:
        base.insert(insert_at, etree.Element(f"{_W}i"))

    return base if len(base) > 0 else None


def _make_text_run(text: str, rPr: Optional[Any]) -> Any:
    r_el = etree.Element(f"{_W}r")
    if rPr is not None and len(rPr) > 0:
        r_el.append(copy.deepcopy(rPr))
    t_el = etree.SubElement(r_el, f"{_W}t")
    _set_t_text(t_el, text)
    return r_el


def _collect_paragraph_segments(p_el: Any) -> Tuple[str, List[_TextSegment]]:
    """
    Collects virtual paragraph text and <w:t> segment map.
    All non-<w:t> inline nodes (<m:oMath>, drawing, footnoteReference, tab, br, fldChar, etc.)
    emit a hard `\\uFFFC` barrier.
    """
    buf: List[str] = []
    segments: List[_TextSegment] = []
    vpos = 0

    def _walk(container: Any, hyperlink_el: Any = None) -> None:
        nonlocal vpos
        for el in container:
            if not isinstance(el.tag, str):
                continue
            tag = el.tag
            if tag in _SKIP_META_TAGS:
                continue
            if tag == f"{_M}oMath" or tag == f"{_M}oMathPara":
                buf.append(_BARRIER)
                vpos += 1
                continue
            if tag == f"{_W}hyperlink":
                _walk(el, hyperlink_el=el)
                continue
            if tag in _INLINE_WRAPPER_TAGS:
                if tag == f"{_W}sdt":
                    sdt_content = el.find(f"{_W}sdtContent")
                    if sdt_content is not None:
                        _walk(sdt_content, hyperlink_el=hyperlink_el)
                else:
                    _walk(el, hyperlink_el=hyperlink_el)
                continue
            if tag == f"{_W}r":
                for r_child in el:
                    if not isinstance(r_child.tag, str):
                        continue
                    ctag = r_child.tag
                    if ctag == f"{_W}rPr" or ctag == f"{_W}lastRenderedPageBreak":
                        continue
                    if ctag == f"{_W}t":
                        txt = r_child.text or ""
                        if txt:
                            seg = _TextSegment(
                                start=vpos,
                                end=vpos + len(txt),
                                text=txt,
                                t_el=r_child,
                                r_el=el,
                                hyperlink_el=hyperlink_el,
                            )
                            segments.append(seg)
                            buf.append(txt)
                            vpos += len(txt)
                    else:
                        buf.append(_BARRIER)
                        vpos += 1
                continue
            # All other inline elements (w:del, w:fldSimple, etc.) act as hard barriers
            buf.append(_BARRIER)
            vpos += 1

    _walk(p_el, hyperlink_el=None)
    return "".join(buf), segments


def _find_segment_at(segments: Sequence[_TextSegment], pos: int) -> Optional[_TextSegment]:
    for seg in segments:
        if seg.start <= pos < seg.end:
            return seg
    return None


def _split_run_after_t(r_el: Any, t_el: Any, tail_t_text: Optional[str] = None) -> Optional[Any]:
    """
    Splits `r_el` after `t_el`, moving any subsequent child nodes (and optional `tail_t_text`)
    into a newly created trailing `<w:r>` inserted immediately after `r_el`.
    Returns the trailing `<w:r>`, or None if there is no trailing content.
    """
    children = list(r_el)
    t_idx = children.index(t_el)
    trailing_nodes = children[t_idx + 1 :]
    if tail_t_text is None and not trailing_nodes:
        return None

    rPr = r_el.find(f"{_W}rPr")
    right_r = etree.Element(f"{_W}r")
    if rPr is not None and len(rPr) > 0:
        right_r.append(copy.deepcopy(rPr))
    if tail_t_text:
        rt = etree.SubElement(right_r, f"{_W}t")
        _set_t_text(rt, tail_t_text)
    for node in trailing_nodes:
        r_el.remove(node)
        right_r.append(node)

    parent = r_el.getparent()
    if parent is not None:
        parent_children = list(parent)
        parent.insert(parent_children.index(r_el) + 1, right_r)
    return right_r


def _insert_after(anchor_el: Any, new_el: Any) -> None:
    parent = anchor_el.getparent()
    if parent is not None:
        idx = list(parent).index(anchor_el)
        parent.insert(idx + 1, new_el)


def _insert_before(anchor_el: Any, new_el: Any) -> None:
    parent = anchor_el.getparent()
    if parent is not None:
        idx = list(parent).index(anchor_el)
        parent.insert(idx, new_el)


def _cleanup_run_if_empty(r_el: Any) -> None:
    for t_el in list(r_el.findall(f"{_W}t")):
        if not t_el.text:
            r_el.remove(t_el)
    has_content = any(
        isinstance(c.tag, str) and c.tag != f"{_W}rPr"
        for c in r_el
    )
    if not has_content:
        parent = r_el.getparent()
        if parent is not None:
            parent.remove(r_el)


def _splice_match_in_dom(
    vtext: str,
    segments: Sequence[_TextSegment],
    rep_start: int,
    rep_end: int,
    insert_text: str,
) -> None:
    """
    Applies a single splice `[rep_start, rep_end) -> insert_text` in the DOM.
    Callers MUST invoke matches from right to left so earlier segment indices remain valid.
    """
    left_idx = rep_start - 1 if rep_start > 0 else None
    right_idx = rep_end if rep_end < len(vtext) else None

    left_seg = (
        _find_segment_at(segments, left_idx)
        if left_idx is not None and vtext[left_idx] != _BARRIER
        else None
    )
    right_seg = (
        _find_segment_at(segments, right_idx)
        if right_idx is not None and vtext[right_idx] != _BARRIER
        else None
    )

    clean_rpr = _build_clean_rpr(
        left_seg.r_el if left_seg is not None else None,
        right_seg.r_el if right_seg is not None else None,
    )
    new_mid_r = _make_text_run(insert_text, clean_rpr) if insert_text else None

    # Pure insertion (rep_start == rep_end)
    if rep_start == rep_end:
        if new_mid_r is None:
            return
        inside_seg = _find_segment_at(segments, rep_start)
        if inside_seg is not None and inside_seg.start < rep_start < inside_seg.end:
            offset = rep_start - inside_seg.start
            left_txt = inside_seg.text[:offset]
            right_txt = inside_seg.text[offset:]
            inside_seg.text = left_txt
            _set_t_text(inside_seg.t_el, left_txt)
            _split_run_after_t(inside_seg.r_el, inside_seg.t_el, tail_t_text=right_txt)
            _insert_after(inside_seg.r_el, new_mid_r)
            return

        # Boundary insertion between left_seg and right_seg
        if (
            left_seg is not None
            and left_seg.hyperlink_el is not None
            and (right_seg is None or right_seg.hyperlink_el is not left_seg.hyperlink_el)
        ):
            _insert_after(left_seg.hyperlink_el, new_mid_r)
            return
        if (
            right_seg is not None
            and right_seg.hyperlink_el is not None
            and (left_seg is None or left_seg.hyperlink_el is not right_seg.hyperlink_el)
        ):
            _insert_before(right_seg.hyperlink_el, new_mid_r)
            return
        if left_seg is not None and right_seg is not None and left_seg.r_el is right_seg.r_el:
            _split_run_after_t(left_seg.r_el, left_seg.t_el)
            _insert_after(left_seg.r_el, new_mid_r)
            return
        if left_seg is not None:
            _split_run_after_t(left_seg.r_el, left_seg.t_el)
            _insert_after(left_seg.r_el, new_mid_r)
            return
        if right_seg is not None:
            _insert_before(right_seg.r_el, new_mid_r)
            return
        return

    # General span replacement [rep_start, rep_end) -> insert_text
    overlapping = [seg for seg in segments if seg.end > rep_start and seg.start < rep_end]
    if not overlapping:
        return

    anchor_el = None
    insert_mode = "after"

    first_seg = overlapping[0]
    last_seg = overlapping[-1]

    if first_seg is last_seg:
        s_off = max(0, rep_start - first_seg.start)
        e_off = min(len(first_seg.text), rep_end - first_seg.start)
        prefix_txt = first_seg.text[:s_off]
        suffix_txt = first_seg.text[e_off:]
        if prefix_txt and suffix_txt:
            first_seg.text = prefix_txt
            _set_t_text(first_seg.t_el, prefix_txt)
            _split_run_after_t(first_seg.r_el, first_seg.t_el, tail_t_text=suffix_txt)
            anchor_el = first_seg.r_el
            insert_mode = "after"
        elif prefix_txt:
            first_seg.text = prefix_txt
            _set_t_text(first_seg.t_el, prefix_txt)
            _split_run_after_t(first_seg.r_el, first_seg.t_el)
            anchor_el = first_seg.r_el
            insert_mode = "after"
        elif suffix_txt:
            first_seg.text = suffix_txt
            _set_t_text(first_seg.t_el, suffix_txt)
            anchor_el = first_seg.r_el
            insert_mode = "before"
        else:
            if new_mid_r is not None:
                _insert_before(first_seg.r_el, new_mid_r)
                new_mid_r = None
            first_seg.text = ""
            first_seg.t_el.text = ""
            _cleanup_run_if_empty(first_seg.r_el)
    else:
        for seg in overlapping:
            if seg is first_seg and seg.start < rep_start:
                prefix_txt = seg.text[: rep_start - seg.start]
                seg.text = prefix_txt
                _set_t_text(seg.t_el, prefix_txt)
                _split_run_after_t(seg.r_el, seg.t_el)
                anchor_el = seg.hyperlink_el if (seg.hyperlink_el is not None and (right_seg is None or right_seg.hyperlink_el is not seg.hyperlink_el)) else seg.r_el
                insert_mode = "after"
            elif seg is last_seg and seg.end > rep_end:
                suffix_txt = seg.text[rep_end - seg.start :]
                seg.text = suffix_txt
                _set_t_text(seg.t_el, suffix_txt)
                if anchor_el is None:
                    anchor_el = seg.hyperlink_el if (seg.hyperlink_el is not None and (left_seg is None or left_seg.hyperlink_el is not seg.hyperlink_el)) else seg.r_el
                    insert_mode = "before"
            else:
                if anchor_el is None and new_mid_r is not None:
                    anchor_el = seg.hyperlink_el if (seg.hyperlink_el is not None and (left_seg is None or left_seg.hyperlink_el is not seg.hyperlink_el)) else seg.r_el
                    _insert_before(anchor_el, new_mid_r)
                    new_mid_r = None
                    anchor_el = None
                seg.text = ""
                seg.t_el.text = ""
                _cleanup_run_if_empty(seg.r_el)

    if new_mid_r is not None and anchor_el is not None:
        if insert_mode == "after":
            _insert_after(anchor_el, new_mid_r)
        else:
            _insert_before(anchor_el, new_mid_r)


def _process_paragraph_element(
    p_el: Any,
    quote_map: Dict[str, Any],
    active_rules: Dict[str, str],
    rule_re: Optional[re.Pattern[str]],
) -> Tuple[int, int]:
    """
    Processes a single `<w:p>` element in-place:
    1. Quote normalization (Taiwanese 「」/『』).
    2. Right-to-left splice for `common` rules.
    Returns (quotes_normalized, rules_applied).
    """
    vtext, segments = _collect_paragraph_segments(p_el)
    if not vtext or not segments:
        return 0, 0

    quotes_changed = 0
    quote_repl = _compute_quote_replacements(vtext, quote_map)
    if quote_repl:
        chars = list(vtext)
        touched_segs: Dict[int, _TextSegment] = {}
        for idx, new_ch in quote_repl.items():
            if chars[idx] == new_ch:
                continue
            seg = _find_segment_at(segments, idx)
            if seg is None:
                continue
            local_idx = idx - seg.start
            seg_chars = list(seg.text)
            seg_chars[local_idx] = new_ch
            seg.text = "".join(seg_chars)
            chars[idx] = new_ch
            touched_segs[id(seg)] = seg
            quotes_changed += 1
        for seg in touched_segs.values():
            _set_t_text(seg.t_el, seg.text)
        vtext = "".join(chars)

    rules_applied = 0
    if rule_re is not None and active_rules:
        matches = list(rule_re.finditer(vtext))
        for m in reversed(matches):
            src = m.group(0)
            dst = active_rules.get(src)
            if dst is None or src == dst:
                continue
            prefix_len = 0
            limit = min(len(src), len(dst))
            while prefix_len < limit and src[prefix_len] == dst[prefix_len]:
                prefix_len += 1
            suffix_len = 0
            rem_limit = min(len(src) - prefix_len, len(dst) - prefix_len)
            while (
                suffix_len < rem_limit
                and src[len(src) - 1 - suffix_len] == dst[len(dst) - 1 - suffix_len]
            ):
                suffix_len += 1

            rep_start = m.start() + prefix_len
            rep_end = m.end() - suffix_len
            insert_text = dst[prefix_len : len(dst) - suffix_len]
            _splice_match_in_dom(vtext, segments, rep_start, rep_end, insert_text)
            rules_applied += 1

    return quotes_changed, rules_applied


def _process_xml_root(
    root: Any,
    quote_map: Dict[str, Any],
    active_rules: Dict[str, str],
    rule_re: Optional[re.Pattern[str]],
) -> Tuple[int, int, int]:
    quotes_total = 0
    rules_total = 0
    paras_modified = 0
    for p_el in root.iter(f"{_W}p"):
        q_cnt, r_cnt = _process_paragraph_element(p_el, quote_map, active_rules, rule_re)
        if q_cnt or r_cnt:
            quotes_total += q_cnt
            rules_total += r_cnt
            paras_modified += 1
    return quotes_total, rules_total, paras_modified


def apply_punctuation_rules_to_docx(
    docx_path: str | Path,
    rules_path: Optional[str | Path] = None,
    report_stem: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Applies global punctuation & quote normalization rules to an existing `.docx`
    in-place across `word/document.xml`, `word/footnotes.xml`, and `word/endnotes.xml`.

    Strictly idempotent when invoked multiple times.
    """
    target_path = Path(docx_path)
    if not target_path.exists():
        raise FileNotFoundError(f"DOCX file not found for punctuation postprocessing: {target_path}")

    rules = load_punctuation_rules(rules_path)
    quote_map = rules.get("quote_map", DEFAULT_PUNCTUATION_RULES["quote_map"])

    active_rules: Dict[str, str] = {}
    for bucket in _RULE_BUCKET_KEYS:
        bucket_map = rules.get(bucket, {})
        if isinstance(bucket_map, dict):
            for k, v in bucket_map.items():
                if not k.startswith("_") and isinstance(v, str) and v:
                    active_rules[k] = v

    rule_re: Optional[re.Pattern[str]] = None
    if active_rules:
        keys_sorted = sorted(active_rules.keys(), key=len, reverse=True)
        rule_re = re.compile("|".join(re.escape(k) for k in keys_sorted))

    doc = docx.Document(str(target_path))
    total_quotes = 0
    total_rules = 0
    total_paras = 0
    parts_modified: List[str] = []

    # 1. Main document.xml via doc.part._element
    q_doc, r_doc, p_doc = _process_xml_root(doc.part._element, quote_map, active_rules, rule_re)
    if q_doc or r_doc:
        total_quotes += q_doc
        total_rules += r_doc
        total_paras += p_doc
        parts_modified.append("/word/document.xml")

    # 2. Footnotes and Endnotes via Part._blob (never part._element)
    parser = _safe_xml_parser()
    pkg = getattr(doc.part, "package", None)
    for part in (pkg.parts if pkg is not None else ()):
        partname = str(getattr(part, "partname", ""))
        if partname not in ("/word/footnotes.xml", "/word/endnotes.xml"):
            continue
        blob = getattr(part, "blob", None)
        if not blob:
            continue
        part_root = etree.fromstring(blob, parser=parser)
        q_pt, r_pt, p_pt = _process_xml_root(part_root, quote_map, active_rules, rule_re)
        if q_pt or r_pt:
            part._blob = etree.tostring(
                part_root,
                encoding="utf-8",
                xml_declaration=True,
                standalone=True,
            )
            total_quotes += q_pt
            total_rules += r_pt
            total_paras += p_pt
            parts_modified.append(partname)

    if parts_modified:
        doc.save(str(target_path))
        stem_tag = f" ({report_stem})" if report_stem else ""
        print(
            f"[Punctuation]{stem_tag} normalized {total_quotes} quote(s) and applied "
            f"{total_rules} pause rule(s) across {total_paras} paragraph(s)."
        )

    return {
        "quotes_normalized": total_quotes,
        "rules_applied": total_rules,
        "paragraphs_modified": total_paras,
        "parts_modified": parts_modified,
    }
