# -*- coding: utf-8 -*-
"""
Shared Citation Detection & Footnote Marker Utilities
=====================================================
Centralizes literature citation regexes, footnote marker parsing, and
3-stage footnote anchor matching/replacement shared across the Vector PDF
pipeline (`book_layout_extractor.py`) and the OCR pipeline (`process_ocr.py`).
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

CIRCLED_MAP: Dict[str, int] = {
    '①': 1, '②': 2, '③': 3, '④': 4, '⑤': 5,
    '⑥': 6, '⑦': 7, '⑧': 8, '⑨': 9, '⑩': 10,
    '⑪': 11, '⑫': 12, '⑬': 13, '⑭': 14, '⑮': 15,
    '⑯': 16, '⑰': 17, '⑱': 18, '⑲': 19, '⑳': 20,
}

_SUPERSCRIPT_CHAR_MAP: Dict[str, int] = {
    '⁰': 0, '¹': 1, '²': 2, '³': 3, '⁴': 4,
    '⁵': 5, '⁶': 6, '⁷': 7, '⁸': 8, '⁹': 9,
}

FN_MARKER_PATTERN = (
    r'('
    r'[\u2460-\u24ff\u2780-\u2793\u3251-\u325f]|'
    r'(?![\[［〔【][MJDCGRPAKNSZ][\]］〕】](?:[.、/，,\s]|$))[\[［〔【]\s*(?:\d+|[a-jA-J])\s*[\]］〕】]|'
    r'(?<!\d)(?<!\d\s)(?<!第)(?<![卷页頁册冊部篇期])(?<![卷页頁册冊部篇期]\s)[\(（]\s*(?:\d+|[a-jA-J])\s*[\)）](?![:：;；])(?!\s*[:：;；])(?!\s*[页頁期卷条條])|'
    r'[\u2070\u00b9\u00b2\u00b3\u2074-\u2079]+|'
    r'(?<![a-zA-Z\d:：,，;；\-–—~～/\\第卷页頁册冊部篇期年版.])(?<![:：] )(?<![:：]  )(?<![:：]   )(?<![:：]    )(?<![:：]\u3000)(?<![:：]\t)(?<![,，] )(?<![,，]  )(?<![,，]   )(?<![,，]    )(?<![;；] )(?<![;；]  )(?<![;；]   )(?<![;；]    )(?<![\-–—~～] )(?<![\-–—~～]  )(?<![\-–—~～]   )(?<!第 )(?<!第  )(?<!第   )(?<!第    )(?<!\d )(?<!\d  )(?<![卷页頁册冊部篇期年版] )(?<![卷页頁册冊部篇期年版]  )(?<![卷页頁册冊部篇期年版]   )(?<![卷页頁册冊部篇期年版]    )(?<![Pp]\. )(?<![Pp]\.  )(?<![Pp]\.   )(?<![Pp]\.    )(?<![Pp][Pp]\. )(?<![Pp][Pp]\.  )(?<![Pp][Pp]\.   )(?<![Pp][Pp]\.    )(?<![Vv]ol\. )(?<![Vv]ol\.  )(?<![Nn]o\. )(?<![Nn]o\.  )(?<!\d\. )(?<!\d\.  )(?<!\d\.   )(?<!\d\.    )(?<!\]\. )(?<!\]\.  )(?<!\] )(?<!\]  )(?!(?:18|19|20)\d{2}[.、])\d{1,3}[.、](?!\s*[页頁期卷条條])(?![a-zA-Z0-9/])|'
    r'(?<![a-zA-Z0-9.])[a-jA-J][.、)）](?!\s*(?:e|g)\.)|(?:^|(?<=[\r\n]))\s*[a-jA-J]\s'
    r')'
)

_WEAK_MARKER_RE = re.compile(r'^[\d.、\s()（）]+$')
_WEAK_MARKER_CHECK_RE = re.compile(r'^(?:\d+[.、\s]?|[（(]\s*(?:\d+|[a-jA-J])\s*[)）][.、]?)$')
_WEAK_CANDIDATE_FULL_RE = re.compile(r'[\d.、\s]+|[\(（]\s*(?:\d+|[a-jA-J])\s*[\)）]')
_ALPHA_MARKER_RE = re.compile(r'^[a-zA-Z][.、\s)）]?$')
_UPPER_ALPHA_DOT_RE = re.compile(r'^[A-J]\.$')
_FOREIGN_INITIAL_AFTER_MID_RE = re.compile(r'^\s*(?:[\u4e00-\u9fff]|[A-Z]\.|[A-Z][a-z])')
_FOREIGN_INITIAL_AFTER_START_RE = re.compile(
    r'^\s*(?:[A-Z]\.|[\u4e00-\u9fff]{1,5}\s*(?:[:：,，(（《]|著|译|编))'
)
_FOREIGN_INITIAL_PRECEDING_RE = re.compile(r'(?:参见|参阅|转引自|引自)\s*$')
_DIGITS_RE = re.compile(r'\d+')
_FN_MARKER_SPLIT_RE = re.compile(FN_MARKER_PATTERN)
_STARTS_WITH_FN_MARKER_RE = re.compile(r'^\s*(' + FN_MARKER_PATTERN + r')\s*')
_FN_MARKER_PARSE_RE = re.compile(r'^\s*' + FN_MARKER_PATTERN + r'\s*')
_URL_OR_ASCII_TAIL_RE = re.compile(r'https?://[^\s]*$|www\.[^\s]*$|[a-zA-Z]$')
_CLOSING_FENCE_RE = re.compile(r'(\r?\n:::\s*(?:\[\^p\d+_\d+\]\s*)*)$')

STRONG_MARKER_FAMILIES = frozenset({"circled", "bracket", "hex_bracket", "superscript", "zhu"})
VALID_FOOTNOTE_MODES = frozenset({"none", "auto", "circled", "bracket", "hex_bracket", "superscript"})
LOCKED_FOOTNOTE_MODES = frozenset({"circled", "bracket", "hex_bracket", "superscript"})


def normalize_footnote_mode(footnote_mode: Optional[str], no_footnote: bool = False) -> str:
    """Normalize user-selected footnote mode with backward compatibility for legacy `no_footnote`."""
    raw = (footnote_mode or "").strip().lower()
    if raw in VALID_FOOTNOTE_MODES:
        return raw
    if raw in {"off", "disabled", "false"}:
        return "none"
    return "none" if no_footnote else "auto"


_REV_CIRCLED_MAP: Dict[int, str] = {}
for _ck, _cv in CIRCLED_MAP.items():
    _REV_CIRCLED_MAP.setdefault(_cv, _ck)


def int_to_unicode_superscript(num: int) -> str:
    """Convert a positive integer into Unicode superscript digits (e.g. 12 -> '¹²')."""
    sup_digits = "⁰¹²³⁴⁵⁶⁷⁸⁹"
    return "".join(sup_digits[int(ch)] for ch in str(abs(int(num))))

_CITATION_PRECEDING_RE = re.compile(
    r'(?:'
    r'[:：;；]|'
    r'[Pp]\.?|[Pp][Pp]\.?|[Vv]ol\.?|[Nn]o\.?|[Pp]ages?\.?|'
    r'第|[卷页頁册冊部篇期年版]|'
    r'[\-–—~～/\\]|\d+\s*[,，]|'
    r'\b(?:18|19|20)\d{2}[.、,，]?|'
    r'\[[A-Z]+(?:/[A-Z]+)?\]\.?'
    r')\s*$'
)

_CITATION_PATTERNS = (
    r'\[[A-Z]+(?:/[A-Z]+)?\]',
    r'(?:出版社|出版|Press)',
    r'(?:\d{4}\s*年\s*(?:版|第\s*\d+\s*[期版卷册])|\d{4}\s*(?:\(\d+\))?\s*[:：]\s*\d+)',
    r'(?:第\s*\d+\s*页|[Pp]\.?\s*\d+)',
    r'(?:参阅|参见|转引自|主编)',
)

_NON_CITATION_PROSE_WORDS_RE = re.compile(
    r'(?:著名|著称|显著|卓著|名著|巨著|专著|著有|译曰|传译|直译|意译|音译)'
)


def is_strong_citation_text(text: str) -> bool:
    """Check if text exhibits characteristics of a formal literature citation."""
    if not text:
        return False
    for pat in _CITATION_PATTERNS:
        if re.search(pat, text):
            return True
    cleaned_for_role = _NON_CITATION_PROSE_WORDS_RE.sub('', text)
    if re.search(r'《[^》]+》', text) and re.search(
        r'(?:\[[MJZD]\]|著|主编|编著|等编|译|\d{4}\s*(?:年\s*(?:版|第\s*\d+\s*[期版卷册])|[:：]\s*\d+|\(\d+\)\s*[:：])|第\s*\d+\s*页|[Pp]\.?\s*\d+|出版)',
        cleaned_for_role,
    ):
        return True
    return False


def _circled_to_int(marker_str: str) -> int:
    """Convert any footnote marker string to its integer index."""
    if not marker_str:
        return 1
    if marker_str in CIRCLED_MAP:
        return CIRCLED_MAP[marker_str]
    if any(c in _SUPERSCRIPT_CHAR_MAP for c in marker_str):
        digits = "".join(str(_SUPERSCRIPT_CHAR_MAP[c]) for c in marker_str if c in _SUPERSCRIPT_CHAR_MAP)
        if digits:
            return int(digits)
    alpha_m = re.search(r'[a-zA-Z]', marker_str)
    if alpha_m:
        return ord(alpha_m.group(0).lower()) - ord('a') + 1
    digs = _DIGITS_RE.findall(marker_str)
    return int(digs[0]) if digs else 1


def build_alpha_callout_pattern(alpha_char: str) -> re.Pattern:
    """Build regex matching standalone single-letter footnote callouts attached to CJK text."""
    return re.compile(
        r'(?<=[。，；！？、”’」』）)\]】\u4e00-\u9fff])(?<![a-zA-Z0-9])'
        + re.escape(alpha_char)
        + r'(?![a-zA-Z0-9])(?=[。，；！？、”’」』）)\]】\s\n]|$)'
    )


def build_weak_marker_pattern(marker_str: str) -> re.Pattern:
    """Build guarded regex for weak numeric/paren footnote markers."""
    return re.compile(
        r'(?<![a-zA-Z\d])'
        + re.escape(marker_str)
        + r'(?!\d)(?![:：;；])(?!\s*[:：;；])(?!\s*[页頁期卷条條])(?![a-zA-Z0-9/])'
    )


def is_preceded_by_citation_or_url(text: str, pos: int, preceding_context: str = "") -> bool:
    """Check whether position `pos` in `text` is preceded by citation page delimiters or URLs."""
    prefix = text[:pos]
    preceding = (preceding_context + " " + prefix).rstrip() if (preceding_context and not prefix.strip()) else prefix.rstrip()
    return bool(_CITATION_PRECEDING_RE.search(preceding) or _URL_OR_ASCII_TAIL_RE.search(preceding))


def get_footnote_marker_family(marker_str: str) -> str:
    """Classify a footnote marker string into its structural marker family."""
    m = (marker_str or "").strip()
    if not m:
        return "empty"
    if re.match(r'^[\u2460-\u24ff\u2780-\u2793\u3251-\u325f]', m):
        return "circled"
    if re.match(r'^[\[［]', m):
        return "bracket"
    if re.match(r'^[〔【]', m):
        return "hex_bracket"
    if re.match(r'^[⁰¹²³⁴⁵⁶⁷⁸⁹]', m) or re.fullmatch(r'\d+', m):
        return "superscript"
    if m.startswith("注"):
        return "zhu"
    if m.startswith(("(", "（")):
        return "paren"
    if re.match(r'^[a-jA-J]', m):
        return "alpha"
    return "dot"


def is_foreign_author_initial_match(fb_text: str, match: re.Match) -> bool:
    """Return True if a candidate '[A-J].' match is a foreign author initial (e.g. 'B. 格林', 'J. D.')."""
    m_txt = (match.group(1) if match.lastindex else match.group(0)).strip()
    if not _UPPER_ALPHA_DOT_RE.fullmatch(m_txt):
        return False
    prefix = fb_text[:match.start()]
    after = fb_text[match.end():]
    if _FOREIGN_INITIAL_PRECEDING_RE.search(prefix):
        return True
    if prefix.strip():
        return bool(_FOREIGN_INITIAL_AFTER_MID_RE.match(after))
    return bool(_FOREIGN_INITIAL_AFTER_START_RE.match(after))


def is_valid_footnote_split_match(fb_text: str, match: re.Match) -> bool:
    """Return True if a candidate footnote marker match is not a citation page number, URL segment, author initial, or alphanumeric layer code (e.g. T221⑦∶21)."""
    m_txt = match.group(1).strip() if match.lastindex else match.group(0).strip()
    if is_foreign_author_initial_match(fb_text, match):
        return False
    if re.match(r'^[\u2460-\u24ff\u2780-\u2793\u3251-\u325f]$', m_txt):
        prev_c = fb_text[match.start() - 1] if match.start() > 0 else ""
        next_c = fb_text[match.end()] if match.end() < len(fb_text) else ""
        if (prev_c and re.match(r'[A-Za-z0-9]', prev_c)) or (next_c and re.match(r'[∶:/\\\-]', next_c)):
            return False
    if not _WEAK_CANDIDATE_FULL_RE.fullmatch(m_txt):
        return True
    preceding = fb_text[:match.start()].rstrip()
    if _CITATION_PRECEDING_RE.search(preceding):
        return False
    if _URL_OR_ASCII_TAIL_RE.search(fb_text[:match.start()]):
        return False
    if re.match(r'^[a-zA-Z0-9/]', fb_text[match.end():]):
        return False
    return True


def filter_footnote_split_matches(
    fb_text: str,
    raw_matches: Sequence[re.Match],
    active_family: Optional[str] = None,
    body_texts: Optional[Sequence[str]] = None,
) -> Tuple[List[re.Match], Optional[str]]:
    """
    Filter candidate footnote split matches with marker-family locking and optional body-callout verification.
    Prevents intra-footnote sub-items like '(1)..(11)' inside a '①' note from splitting into fake footnotes.
    """
    valid_matches = [m for m in raw_matches if is_valid_footnote_split_match(fb_text, m)]
    accepted: List[re.Match] = []
    locked_family = active_family

    for m in valid_matches:
        m_txt = (m.group(1) if m.lastindex else m.group(0)).strip()
        fam = get_footnote_marker_family(m_txt)
        line_start = max(fb_text.rfind("\n", 0, m.start()), fb_text.rfind("\r", 0, m.start())) + 1
        is_line_start = not fb_text[line_start:m.start()].strip()

        if locked_family is None:
            if is_line_start or fam in STRONG_MARKER_FAMILIES:
                accepted.append(m)
                locked_family = fam
            elif body_texts is not None and has_body_callout_for_footnote(
                body_texts, m_txt, _circled_to_int(m_txt), locked_family=locked_family
            ):
                accepted.append(m)
                locked_family = fam
            continue

        if fam != locked_family:
            continue

        if fam not in STRONG_MARKER_FAMILIES and not is_line_start:
            if body_texts is not None and not has_body_callout_for_footnote(
                body_texts, m_txt, _circled_to_int(m_txt), locked_family=locked_family
            ):
                continue

        accepted.append(m)

    return accepted, locked_family


def is_citation_continuation_marker(marker_str: str, num_val: int, prev_content: str) -> bool:
    """Return True if `marker_str` is a 4-digit year or a page/URL continuation of `prev_content`."""
    if 1800 <= num_val <= 2100 and re.match(r'^\d{4}[.、]', marker_str):
        return True
    if prev_content and re.fullmatch(r'[\d.、\s]+', marker_str):
        if _CITATION_PRECEDING_RE.search(prev_content) or re.search(r'https?://[^\s]*$|www\.[^\s]*$', prev_content):
            return True
    return False


def _replace_weak_marker_occurrence(
    text: str, marker_str: str, fn_tag: str, preceding_context: str = ""
) -> Tuple[str, bool]:
    """Attempt guarded replacement of a weak marker (e.g. '1.' or '(1)') in `text`."""
    safe_pat = build_weak_marker_pattern(marker_str)
    for m in safe_pat.finditer(text):
        if is_preceded_by_citation_or_url(text, m.start(), preceding_context):
            continue
        return text[:m.start()] + fn_tag + text[m.end():], True
    return text, False


def _replace_exact_substring_marker(
    text: str,
    marker_str: str,
    fn_tag: str,
    preceding_context: str = "",
    require_citation_at_start: bool = False,
) -> Tuple[str, bool]:
    """Attempt guarded exact substring replacement for non-weak markers in `text`."""
    idx = 0
    is_weak_cand = bool(_WEAK_CANDIDATE_FULL_RE.fullmatch(marker_str))
    while True:
        idx = text.find(marker_str, idx)
        if idx == -1:
            return text, False
        if not is_weak_cand or not is_preceded_by_citation_or_url(text, idx, preceding_context):
            if require_citation_at_start and idx == 0 and not is_strong_citation_text(text):
                idx += len(marker_str)
                continue
            return text[:idx] + fn_tag + text[idx + len(marker_str):], True
        idx += len(marker_str)


def try_replace_primary_marker(
    text: str,
    marker_str: str,
    fn_tag: str,
    preceding_context: str = "",
    use_ocr_weak_check: bool = False,
    require_citation_at_start: bool = False,
) -> Tuple[str, bool]:
    """Stage 1: Replace primary footnote marker (alpha, weak numeric/paren, or exact bracket/circled)."""
    if not marker_str:
        return text, False
    if _ALPHA_MARKER_RE.search(marker_str.strip()):
        alpha_m = re.search(r'[a-zA-Z]', marker_str)
        if alpha_m:
            new_text, n_subs = build_alpha_callout_pattern(alpha_m.group(0)).subn(fn_tag, text, count=1)
            if n_subs > 0:
                return new_text, True
        return text, False
    is_weak = bool(_WEAK_MARKER_CHECK_RE.fullmatch(marker_str)) if use_ocr_weak_check else bool(_WEAK_MARKER_RE.match(marker_str))
    if is_weak:
        return _replace_weak_marker_occurrence(text, marker_str, fn_tag, preceding_context)
    if marker_str in text:
        return _replace_exact_substring_marker(text, marker_str, fn_tag, preceding_context, require_citation_at_start)
    return text, False


def try_replace_variant_marker(text: str, fn_id: int, fn_tag: str) -> Tuple[str, bool]:
    """Stage 2: Replace strong bracketed or circled variants matching `fn_id`."""
    variants = [
        f"[{fn_id}]",
        f"［{fn_id}］",
        f"〔{fn_id}〕",
        f"【{fn_id}】",
        f"[ {fn_id} ]",
        f"［ {fn_id} ］",
    ]
    rev_circled = [k for k, v in CIRCLED_MAP.items() if v == fn_id]
    if rev_circled:
        variants.append(rev_circled[0])
    for var in variants:
        if var in text:
            return text.replace(var, fn_tag, 1), True
    return text, False


def try_replace_alpha_fallback(text: str, fn_id: int, fn_tag: str) -> Tuple[str, bool]:
    """Stage 3: Replace letter superscript callouts ('a'..'z' / 'A'..'Z') for 1 <= fn_id <= 26."""
    if not (1 <= fn_id <= 26):
        return text, False
    for alpha_char in (chr(ord('a') + fn_id - 1), chr(ord('A') + fn_id - 1)):
        new_text, n_subs = build_alpha_callout_pattern(alpha_char).subn(fn_tag, text, count=1)
        if n_subs > 0:
            return new_text, True
    return text, False


def try_replace_same_family_marker(
    text: str,
    marker_str: str,
    fn_id: int,
    fn_tag: str,
    family: str,
    preceding_context: str = "",
    use_ocr_weak_check: bool = False,
    require_citation_at_start: bool = False,
) -> Tuple[str, bool]:
    """Replace a footnote marker strictly within `family` (no cross-family leakage)."""
    if marker_str:
        new_text, matched = try_replace_primary_marker(
            text,
            marker_str,
            fn_tag,
            preceding_context=preceding_context,
            use_ocr_weak_check=use_ocr_weak_check,
            require_citation_at_start=require_citation_at_start,
        )
        if matched:
            return new_text, True

    if fn_id is None:
        return text, False

    same_family_variants: List[str] = []
    if family == "circled":
        rev = _REV_CIRCLED_MAP.get(int(fn_id))
        if rev:
            same_family_variants.append(rev)
    elif family == "bracket":
        same_family_variants.extend([f"[{fn_id}]", f"［{fn_id}］", f"[ {fn_id} ]", f"［ {fn_id} ］"])
    elif family == "hex_bracket":
        same_family_variants.extend([f"〔{fn_id}〕", f"【{fn_id}】", f"〔 {fn_id} 〕", f"【 {fn_id} 】"])
    elif family == "superscript":
        sup_tok = int_to_unicode_superscript(int(fn_id))
        if sup_tok:
            same_family_variants.append(sup_tok)

    for var in same_family_variants:
        if var and var in text:
            return text.replace(var, fn_tag, 1), True

    return text, False


def _replace_fn_markers_in_text(
    text: str,
    page_footnotes: list,
    page_num: int,
    preceding_context: str = "",
    locked_family: Optional[str] = None,
    allow_cross_family_fallback: Optional[bool] = None,
) -> str:
    """Replace recognised footnote marker occurrences in `text` with Pandoc ref-tags.

    When `locked_family` is active or a footnote already uses a strong marker family,
    cross-family variant/alphabet blind fallbacks are disabled to protect inline citations
    and alphanumeric labels (e.g. `〔1〕`, `C 型`).
    """
    for fn in page_footnotes:
        if fn.get('matched'):
            continue
        m_str = fn.get('marker', '')
        fn_id = fn.get('id', 1)
        if not m_str and not fn_id:
            continue
        m_family = get_footnote_marker_family(m_str)
        if locked_family is not None:
            if m_family != locked_family and not (not m_str and locked_family not in STRONG_MARKER_FAMILIES):
                continue
        fn_tag = f"[^p{page_num}_{fn_id}]"
        effective_family = locked_family or (m_family if m_family != "empty" else None)

        if locked_family is not None or m_family in STRONG_MARKER_FAMILIES:
            text, matched = try_replace_same_family_marker(
                text,
                m_str,
                fn_id,
                fn_tag,
                family=effective_family or m_family,
                preceding_context=preceding_context,
            )
            if matched:
                fn['matched'] = True
            continue

        text, matched = try_replace_primary_marker(text, m_str, fn_tag, preceding_context=preceding_context)
        do_cross = (
            allow_cross_family_fallback
            if allow_cross_family_fallback is not None
            else (locked_family is None and m_family not in STRONG_MARKER_FAMILIES)
        )
        if not matched and do_cross and fn_id is not None:
            text, matched = try_replace_variant_marker(text, fn_id, fn_tag)
        if not matched and do_cross and fn_id is not None and m_family in {"empty", "alpha"}:
            text, matched = try_replace_alpha_fallback(text, fn_id, fn_tag)
        if matched:
            fn['matched'] = True
    return text


def has_body_callout_for_footnote(
    body_texts: Sequence[str],
    marker_str: str,
    fn_id: int,
    marker_detector: Any = None,
    use_ocr_weak_check: bool = False,
    locked_family: Optional[str] = None,
) -> bool:
    """Pure non-mutating probe checking whether any body block contains a matching callout for (marker_str, fn_id)."""
    m_clean = (marker_str or "").strip()
    fam = get_footnote_marker_family(m_clean) if m_clean else "empty"
    if locked_family is not None and fam != "empty" and fam != locked_family:
        return False

    for b_idx, b_txt in enumerate(body_texts):
        if not b_txt:
            continue
        prev_context = body_texts[b_idx - 1].rstrip() if b_idx > 0 else ""
        effective_family = locked_family or (fam if fam != "empty" else None)
        if locked_family is not None or fam in STRONG_MARKER_FAMILIES:
            _, matched = try_replace_same_family_marker(
                b_txt,
                m_clean,
                fn_id,
                "__Probe__",
                family=effective_family or fam,
                preceding_context=prev_context,
                use_ocr_weak_check=use_ocr_weak_check,
                require_citation_at_start=use_ocr_weak_check,
            )
            if matched:
                return True
            continue
        if m_clean:
            _, matched = try_replace_primary_marker(
                b_txt,
                m_clean,
                "__Probe__",
                preceding_context=prev_context,
                use_ocr_weak_check=use_ocr_weak_check,
                require_citation_at_start=use_ocr_weak_check,
            )
            if matched:
                return True
        if fn_id is not None:
            if fam != "alpha":
                _, matched = try_replace_variant_marker(b_txt, fn_id, "__Probe__")
                if matched:
                    return True
            if marker_detector is not None:
                if any(d.number == fn_id for d in marker_detector.detect(b_txt, "auto")):
                    return True
            if fam in {"alpha", "empty"} and marker_detector is None:
                _, matched = try_replace_alpha_fallback(b_txt, fn_id, "__Probe__")
                if matched:
                    return True
    return False


def append_footnote_tag_inside_markdown_block(md_block: str, fn_tag: str) -> str:
    """Insert a footnote reference tag inside a Pandoc fenced div (before closing :::) if present."""
    if not md_block:
        return fn_tag
    m = _CLOSING_FENCE_RE.search(md_block)
    if m:
        return md_block[:m.start()].rstrip() + fn_tag + m.group(1)
    return md_block.rstrip() + fn_tag


def has_ocr_marker_match_in_block(
    b_txt: str, marker_str: str, fn_id: int, prev_context: str = "", marker_detector: Any = None
) -> bool:
    """Check whether a single OCR body block contains a valid anchor for `marker_str` or `fn_id`."""
    _, matched = try_replace_primary_marker(
        b_txt,
        marker_str,
        "__Probe__",
        preceding_context=prev_context,
        use_ocr_weak_check=True,
        require_citation_at_start=True,
    )
    if matched:
        return True
    if marker_detector is not None:
        return any(d.number == fn_id for d in marker_detector.detect(b_txt, "auto"))
    return False

