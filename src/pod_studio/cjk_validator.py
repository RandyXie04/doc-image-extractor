# -*- coding: utf-8 -*-
"""
CJK Skeleton Invariant & Defensive Gatekeeper
=============================================
Enforces strict character-level conservation across transformation pipelines:
1. Zero-Deletion and Zero-Unauthorized-Rewrite guarantee on CJK and alphanumeric characters
   (excluding explicit whitelist).
2. Atomic PUA sentinel mapping for 【缺字】 (\uE000) and stripping of <sup>/<sub> inline tags.
3. Closed-Set Word style validation against template.docx / styles.xml.
4. Traffic light audit classification: GREEN (clean), YELLOW (injected/missing glyph), RED (dropped/replaced/invalid).
"""

from __future__ import annotations

import difflib
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set

MISSING_GLYPH_TOKEN = "【缺字】"
MISSING_GLYPH_SENTINEL = "\uE000"

# Regex matching core CJK unified ideographs, extensions, standard alphanumerics, and PUA missing-glyph sentinel
_CJK_SKELETON_RE = re.compile(
    r'[\u4e00-\u9fff\u3400-\u4dbf\U00020000-\U0002ceafA-Za-z0-9\uE000]'
)
_CUSTOM_STYLE_RE = re.compile(r'\{custom-style="([^"]+)"\}')
_PANDOC_FENCE_RE = re.compile(r':::\s*\{custom-style="([^"]+)"\}|:::')
_IMAGE_MD_RE = re.compile(r'!\[.*?\]\(.*?\)(?:\{.*?\})?')
_SUP_SUB_TAG_RE = re.compile(r'</?(?:sup|sub)>', re.IGNORECASE)


@dataclass
class CJKValidationResult:
    section_id: str
    section_title: str
    status: str                         # "GREEN" | "YELLOW" | "RED"
    raw_char_count: int
    processed_char_count: int
    dropped_fragments: List[str] = field(default_factory=list)
    added_fragments: List[str] = field(default_factory=list)
    replaced_fragments: List[str] = field(default_factory=list)
    invalid_styles: List[str] = field(default_factory=list)
    message: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class PODIntegrityValidator:
    """
    Production POD Defensive Boundary Gatekeeper:
    - Protects against LLM silent text dropping and hallucinated modifications.
    - Validates that all custom-style tags map to a known closed-set whitelist.
    """

    def __init__(
        self,
        valid_docx_styles: Optional[Iterable[str]] = None,
        allowed_injected_badges: Optional[Iterable[str]] = None,
    ):
        self.valid_docx_styles: Set[str] = set(valid_docx_styles or [])
        self.allowed_badges: Set[str] = {
            b for b in (allowed_injected_badges or [])
            if b and b not in (MISSING_GLYPH_TOKEN, "缺字")
        }

    def extract_skeleton(
        self,
        text: str,
        extra_allowed_badges: Optional[Iterable[str]] = None,
    ) -> str:
        """
        Strips markdown formatting, styles, images, <sup>/<sub> tags, and allowed injected badges,
        maps 【缺字】 to single PUA sentinel \uE000, leaving pure CJK/alphanumeric/sentinel sequence.
        """
        # 1. Remove Markdown custom-style fences, attributes, images, and inline sup/sub tags
        cleaned = _PANDOC_FENCE_RE.sub('', text)
        cleaned = _CUSTOM_STYLE_RE.sub('', cleaned)
        cleaned = _IMAGE_MD_RE.sub('', cleaned)
        cleaned = _SUP_SUB_TAG_RE.sub('', cleaned)

        # 2. Map 【缺字】 to single atomic PUA sentinel before badge stripping
        cleaned = cleaned.replace(MISSING_GLYPH_TOKEN, MISSING_GLYPH_SENTINEL)

        # 3. Remove known legitimately injected badges (e.g. 【導讀】, 【重點】)
        badges = self.allowed_badges
        if extra_allowed_badges:
            badges = badges | {
                b for b in extra_allowed_badges
                if b and b not in (MISSING_GLYPH_TOKEN, "缺字")
            }
        for badge in badges:
            cleaned = cleaned.replace(badge, '')

        # 4. Extract pure CJK, alphanumeric, and missing-glyph sentinel sequence
        return "".join(_CJK_SKELETON_RE.findall(cleaned))

    def validate_section(
        self,
        section_id: str,
        section_title: str,
        raw_text: str,
        processed_text: str,
        intentionally_deleted_texts: Optional[Sequence[str]] = None,
        extra_allowed_badges: Optional[Iterable[str]] = None,
    ) -> CJKValidationResult:
        """
        Validates character conservation and style conformance for an individual section.
        """
        baseline_raw = raw_text
        if intentionally_deleted_texts:
            for del_txt in intentionally_deleted_texts:
                baseline_raw = baseline_raw.replace(del_txt, '')

        raw_skel = self.extract_skeleton(baseline_raw, extra_allowed_badges=extra_allowed_badges)
        proc_skel = self.extract_skeleton(processed_text, extra_allowed_badges=extra_allowed_badges)

        # 1. Closed-set style validation
        used_styles = set(_CUSTOM_STYLE_RE.findall(processed_text))
        invalid_styles: Set[str] = set()
        if self.valid_docx_styles:
            # Allow standard built-in structural styles by default
            invalid_styles = used_styles - self.valid_docx_styles - {"Normal", "Table Caption", "Caption"}

        # 2. Sequence diff (autojunk=False avoids false replace on >=200-char sections)
        matcher = difflib.SequenceMatcher(None, raw_skel, proc_skel, autojunk=False)
        dropped_fragments: List[str] = []
        added_fragments: List[str] = []
        replaced_fragments: List[str] = []

        for tag, i1, i2, j1, j2 in matcher.get_opcodes():
            if tag == 'delete':
                dropped_fragments.append(raw_skel[i1:i2])
            elif tag == 'insert':
                added_fragments.append(proc_skel[j1:j2])
            elif tag == 'replace':
                replaced_fragments.append(f"{raw_skel[i1:i2]} -> {proc_skel[j1:j2]}")

        dropped_count = sum(len(x) for x in dropped_fragments)
        added_count = sum(len(x) for x in added_fragments)

        # 3. Traffic light classification
        # RED: Any character dropped, any unauthorized replace rewrite, OR invalid style used
        # YELLOW: Characters added (e.g. non-whitelisted additions) with zero dropped/replaced
        # GREEN: 100% skeleton conservation
        status = "GREEN"
        messages: List[str] = []

        if dropped_count > 0:
            status = "RED"
            messages.append(f"檢測到靜默掉字 {dropped_count} 字: {dropped_fragments[:3]}")
        if replaced_fragments:
            status = "RED"
            messages.append(f"檢測到未授權替換改寫 {len(replaced_fragments)} 處: {replaced_fragments[:3]}")
        if invalid_styles:
            status = "RED"
            messages.append(f"使用未定義樣式: {sorted(invalid_styles)}")

        if status != "RED":
            if added_count > 0:
                status = "YELLOW"
                messages.append(f"包含增補文字 {added_count} 字（需人工快速瀏覽）")

        if not messages:
            messages.append("漢字骨架 100% 守恆，樣式合規")

        return CJKValidationResult(
            section_id=section_id,
            section_title=section_title,
            status=status,
            raw_char_count=len(raw_skel),
            processed_char_count=len(proc_skel),
            dropped_fragments=dropped_fragments,
            added_fragments=added_fragments,
            replaced_fragments=replaced_fragments,
            invalid_styles=sorted(invalid_styles),
            message="; ".join(messages),
        )
