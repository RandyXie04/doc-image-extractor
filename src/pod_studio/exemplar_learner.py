# -*- coding: utf-8 -*-
"""
Exemplar Learner & Diff Aligner
===============================
Compares raw extraction files with human pre-processed golden exemplars (Golden Seed),
dynamically inferring layout blueprints (custom styles, recurring structural badges,
and text transformation rules) via deterministic LCS Diff Alignment without domain-specific hardcoding.
"""

from __future__ import annotations

import argparse
from collections import Counter
from pathlib import Path
import re
from typing import Any, Dict, FrozenSet, List, Optional, Set, Tuple
import docx

from .blueprint_schema import BookBlueprint, StyleTriggerRule, ValidationConfig
from .section_ast import SectionAST


EXCLUDED_BADGES: FrozenSet[str] = frozenset({"缺字"})

_NORMAL_STYLE_NAMES: FrozenSet[str] = frozenset(
    {"Normal", "Body Text", "內文", "標準", "正文"}
)

_GENERIC_STYLES_LOWER: FrozenSet[str] = frozenset(
    {
        "normal",
        "body text",
        "內文",
        "標準",
        "正文",
        "heading 1",
        "heading 2",
        "heading 3",
        "heading 4",
        "heading 5",
        "heading 6",
        "title",
        "subtitle",
        "標題 1",
        "標題 2",
        "標題 3",
        "標題 4",
        "標題 5",
        "標題 6",
        "标题 1",
        "标题 2",
        "标题 3",
        "标题 4",
        "标题 5",
        "标题 6",
    }
)

_STANDARD_STRUCTURAL_STYLES_LOWER: FrozenSet[str] = frozenset(
    {
        "normal",
        "body text",
        "內文",
        "標準",
        "正文",
        "heading 1",
        "heading 2",
        "heading 3",
        "heading 4",
        "heading 5",
        "heading 6",
        "heading 7",
        "heading 8",
        "heading 9",
        "標題 1",
        "標題 2",
        "標題 3",
        "標題 4",
        "標題 5",
        "標題 6",
        "标题 1",
        "标题 2",
        "标题 3",
        "标题 4",
        "标题 5",
        "标题 6",
        "title",
        "subtitle",
        "標題",
        "副標題",
        "标题",
        "副标题",
        "caption",
        "標號",
        "题注",
        "list paragraph",
        "list bullet",
        "list number",
        "清單段落",
        "列表段落",
        "quote",
        "intense quote",
        "引文",
        "table grid",
        "表格格線",
        "网格型",
    }
)

_IMAGE_XML_LOCAL_NAMES: FrozenSet[str] = frozenset({"drawing", "pict", "imagedata"})

_CIRCLED_CHAR_RE = re.compile(r"[①-⑳]")
_CIRCLED_LINE_START_RE = re.compile(r"(?m)^(?::::[^\n]*\n)?[\s\u3000]*[①-⑳]")


def is_pure_image_paragraph(p: Any) -> bool:
    """
    Read-only XML check: returns True iff the paragraph has no visible text
    and contains at least one descendant element whose local name is in
    {'drawing', 'pict', 'imagedata'}.
    """
    if (getattr(p, "text", "") or "").strip():
        return False
    el = getattr(p, "_element", None)
    if el is None:
        return False
    for child in el.iter():
        tag = getattr(child, "tag", None)
        if isinstance(tag, str):
            local = tag.rsplit("}", 1)[-1] if "}" in tag else tag
            if local in _IMAGE_XML_LOCAL_NAMES:
                return True
    return False


class DiffAligner:
    """
    Compares raw and golden paragraphs in O(N+M) using exact-norm and 8-char prefix
    inverted indexes to automatically infer:
    1. Injected badges (e.g. 【導讀】, 【重點】)
    2. Applied custom styles (e.g. ::: {custom-style="提示框"} ...)
    3. Intentionally deleted lines (e.g. decorative running headers)
    """

    _BADGE_PREFIX_RE = re.compile(r"^(?:【([^】]+)】|\[([^\]]+)\]|〔([^〕]+)〕)")
    _CUSTOM_STYLE_RE = re.compile(
        r':::\s*\{\s*custom-style="([^"]+)"\s*\}\n?(.*?)\n?:::', re.DOTALL
    )
    _STRIP_STYLE_OPEN_RE = re.compile(r':::\s*\{\s*custom-style="[^"]+"\s*\}\n?')
    _STRIP_STYLE_CLOSE_RE = re.compile(r"\n?:::")
    _LEAD_HEADING_RE = re.compile(r"^[#\s]+")
    _LEAD_DECOR_RE = re.compile(r"^[#\s【】\[\]\d\.\-、]+")

    @classmethod
    def _clean_raw_para(cls, text: str) -> str:
        cleaned = cls._STRIP_STYLE_OPEN_RE.sub("", text)
        cleaned = cls._STRIP_STYLE_CLOSE_RE.sub("", cleaned)
        return cleaned.strip()

    @classmethod
    def _build_raw_indexes(
        cls, raw_paras: List[str]
    ) -> Tuple[List[str], Dict[str, List[int]], Dict[str, List[int]]]:
        """Normalizes raw paragraphs once and builds exact + 8-char prefix inverted indexes."""
        cleaned_raw: List[str] = []
        exact_map: Dict[str, List[int]] = {}
        prefix8_index: Dict[str, List[int]] = {}

        for idx, rp in enumerate(raw_paras):
            clean_rp = cls._clean_raw_para(rp)
            cleaned_raw.append(clean_rp)
            if not clean_rp:
                continue
            exact_map.setdefault(clean_rp, []).append(idx)

            seen_keys: Set[str] = set()
            for cand in (
                clean_rp,
                cls._LEAD_HEADING_RE.sub("", clean_rp).strip(),
                cls._LEAD_DECOR_RE.sub("", clean_rp).strip(),
            ):
                if len(cand) >= 2:
                    key = cand[:8]
                    if key not in seen_keys:
                        seen_keys.add(key)
                        prefix8_index.setdefault(key, []).append(idx)

        return cleaned_raw, exact_map, prefix8_index

    @classmethod
    def _lookup_candidates(
        cls,
        query: str,
        exact_map: Dict[str, List[int]],
        prefix8_index: Dict[str, List[int]],
    ) -> List[int]:
        """Returns deduplicated candidate indices into raw_paras in O(1) amortized time."""
        cand_indices: List[int] = []
        if query in exact_map:
            cand_indices.extend(exact_map[query])

        for variant in (
            query,
            cls._LEAD_HEADING_RE.sub("", query).strip(),
            cls._LEAD_DECOR_RE.sub("", query).strip(),
        ):
            if len(variant) >= 2:
                key = variant[:8]
                if key in prefix8_index:
                    cand_indices.extend(prefix8_index[key])

        if len(cand_indices) <= 1:
            return cand_indices
        return list(dict.fromkeys(cand_indices))

    @classmethod
    def align_paragraphs(cls, raw_text: str, golden_text: str) -> List[StyleTriggerRule]:
        """Infers transformation rules by comparing raw and golden paragraph streams in O(N+M)."""
        raw_paras = [p.strip() for p in raw_text.split("\n\n") if p.strip()]
        gold_paras = [p.strip() for p in golden_text.split("\n\n") if p.strip()]

        if not raw_paras or not gold_paras:
            return []

        cleaned_raw, exact_map, prefix8_index = cls._build_raw_indexes(raw_paras)

        inferred_rules: List[StyleTriggerRule] = []
        rule_signatures: Set[str] = set()

        # Step A: Find paragraphs in golden that have custom styles
        for gp in gold_paras:
            m_style = cls._CUSTOM_STYLE_RE.search(gp)
            if not m_style:
                continue
            style_name = m_style.group(1).strip()
            inner_text = m_style.group(2).strip()
            if not inner_text:
                continue

            for r_idx in cls._lookup_candidates(inner_text, exact_map, prefix8_index):
                clean_rp = cleaned_raw[r_idx]
                if clean_rp and (inner_text in clean_rp or clean_rp in inner_text):
                    clean_start = cls._LEAD_HEADING_RE.sub("", clean_rp).strip()
                    prefix = clean_start[:8]
                    if len(prefix) >= 2:
                        escaped = re.escape(prefix)
                        sig = f"style_{style_name}_{escaped}"
                        if sig not in rule_signatures:
                            rule_signatures.add(sig)
                            inferred_rules.append(
                                StyleTriggerRule(
                                    rule_id=f"rule_style_{len(inferred_rules) + 1}",
                                    target_docx_style=style_name,
                                    trigger_regex=f"^{escaped}",
                                    action="apply_style",
                                    priority=20,
                                )
                            )

        # Step B: Find injected badges (excluding 【缺字】)
        for gp in gold_paras:
            m_badge = cls._BADGE_PREFIX_RE.match(gp)
            if not m_badge:
                continue
            badge_name = (m_badge.group(1) or m_badge.group(2) or m_badge.group(3) or "").strip()
            if not badge_name or badge_name in EXCLUDED_BADGES:
                continue
            full_badge = f"【{badge_name}】"
            post_badge_text = gp[m_badge.end() :].strip()
            if not post_badge_text:
                continue

            snippet12 = post_badge_text[:12]
            for r_idx in cls._lookup_candidates(post_badge_text, exact_map, prefix8_index):
                rp = raw_paras[r_idx]
                if not rp.startswith(full_badge) and snippet12 in rp:
                    clean_start = cls._LEAD_DECOR_RE.sub("", post_badge_text).strip()
                    prefix = clean_start[:8]
                    if len(prefix) >= 2:
                        escaped = re.escape(prefix)
                        sig = f"badge_{badge_name}_{escaped}"
                        if sig not in rule_signatures:
                            rule_signatures.add(sig)
                            inferred_rules.append(
                                StyleTriggerRule(
                                    rule_id=f"rule_badge_{badge_name}_{len(inferred_rules) + 1}",
                                    action="inject_badge",
                                    inject_prefix_badge=full_badge,
                                    trigger_regex=f"^{escaped}",
                                    priority=10,
                                )
                            )

        return inferred_rules


DEFAULT_BOUNDARY_TAGS: Tuple[str, ...] = (
    "===HUMAN_EDITED_END===",
    "<!-- END_OF_SEED -->",
    "【人工整稿截止】",
    "【人工修改截止】",
    "===人工修改截止===",
)


class ExemplarLearner:
    """Extracts typography and semantic transformation blueprints from human golden seeds."""

    BOUNDARY_TAGS: Tuple[str, ...] = DEFAULT_BOUNDARY_TAGS
    is_pure_image_paragraph = staticmethod(is_pure_image_paragraph)

    @classmethod
    def strip_boundary_tags(cls, text: str) -> str:
        """Removes built-in manual boundary tags from text."""
        cleaned = text
        for tag in cls.BOUNDARY_TAGS:
            cleaned = cleaned.replace(tag, "")
        return cleaned.strip()

    @classmethod
    def is_pure_boundary_tag(cls, text: str) -> bool:
        """Returns True if the paragraph text consists solely of a boundary marker tag."""
        stripped = text.strip()
        return bool(stripped) and stripped in cls.BOUNDARY_TAGS

    @classmethod
    def _extract_badges_from_text(cls, text: str) -> List[str]:
        """Extracts candidate structural badges or prefixes from text (excluding 【缺字】)."""
        badges: List[str] = []
        # Pattern 1: Bracketed badges 【...】, [...], 〔...〕
        bracket_matches = re.findall(
            r"(?:^|[\n\r])\s*(?:【([^】]{2,10})】|\[([^\]]{2,10})\]|〔([^〕]{2,10})〕)",
            text,
        )
        for m in bracket_matches:
            b = (m[0] or m[1] or m[2] or "").strip()
            if b and len(b) <= 8 and b not in EXCLUDED_BADGES:
                badges.append(b)

        # Pattern 2: Standard prefix labels like 導讀：, 摘要：, 提示：, 注意：, 範例：
        prefix_matches = re.findall(
            r"(?:^|[\n\r])\s*([問答QA材料步驟作法解析案情評析提示注意要點導讀摘要重點範例]{1,6})[：:]",
            text,
        )
        for p in prefix_matches:
            p_clean = p.strip()
            if p_clean and p_clean not in EXCLUDED_BADGES:
                badges.append(p_clean)

        return badges

    @classmethod
    def _detect_book_type(cls, learned_badges: List[str]) -> str:
        """Infers the book archetype based on recurring badges."""
        badge_set = set(learned_badges)
        if any(b in badge_set for b in ("問", "答", "Q", "A", "問題", "解答")):
            return "qa_dialogue"
        elif any(b in badge_set for b in ("導讀", "重點", "摘要", "提示", "範例", "說明", "解析")):
            return "technical_manual"
        elif not learned_badges:
            return "narrative"
        return "general"

    @classmethod
    def _should_enable_circled_num_split(
        cls,
        gold_text: str,
        contrast_text: Optional[str] = None,
    ) -> Tuple[bool, int]:
        """
        Determines whether split_circled_num_rule should be emitted (P10).
        Requires line-start ratio >= 0.6 and count >= 2 in truncated exemplar zone,
        and contrast zone (raw_doc/raw_md, or untouched tail) must contain inline
        circled numbers (ratio < 0.6) unless contrast zone has zero circled numbers.
        """
        total_gold = len(_CIRCLED_CHAR_RE.findall(gold_text))
        line_start_gold = len(_CIRCLED_LINE_START_RE.findall(gold_text))
        if line_start_gold < 2 or total_gold == 0:
            return False, line_start_gold
        if (line_start_gold / total_gold) < 0.6:
            return False, line_start_gold

        if contrast_text:
            total_contrast = len(_CIRCLED_CHAR_RE.findall(contrast_text))
            if total_contrast > 0:
                line_start_contrast = len(_CIRCLED_LINE_START_RE.findall(contrast_text))
                if (line_start_contrast / total_contrast) >= 0.6:
                    return False, line_start_gold

        return True, line_start_gold

    @classmethod
    def learn_from_docx_pair(
        cls,
        raw_docx_path: str | Path,
        golden_docx_path: str | Path,
        sample_chapters: int = 3,
        manual_boundary_anchor: Optional[str] = None,
        manual_boundary_idx: Optional[int] = None,
    ) -> BookBlueprint:
        """Learns blueprint dynamically from raw and golden DOCX files (P8-P12)."""
        raw_doc = (
            docx.Document(str(raw_docx_path))
            if raw_docx_path and Path(raw_docx_path).exists()
            else None
        )
        gold_doc = docx.Document(str(golden_docx_path))

        # ── Step 1 (P8): Resolve last_modified_idx FIRST ──
        custom_style_indices: List[int] = []
        modified_indices: List[int] = []
        builtin_tag_matches: List[Tuple[int, str]] = []
        raw_paras_texts = [p.text.strip() for p in raw_doc.paragraphs] if raw_doc else []

        for i, p in enumerate(gold_doc.paragraphs):
            s_name = p.style.name if p.style and p.style.name else "Normal"
            txt = p.text.strip()
            is_img_para = not txt and is_pure_image_paragraph(p)
            if not txt and not is_img_para:
                continue
            if txt:
                for tag in cls.BOUNDARY_TAGS:
                    if tag in txt:
                        builtin_tag_matches.append((i, tag))

                if cls.is_pure_boundary_tag(txt):
                    continue

            is_non_normal = s_name not in _NORMAL_STYLE_NAMES
            is_true_custom = s_name.strip().lower() not in _GENERIC_STYLES_LOWER
            is_diff = False
            if raw_doc and i < len(raw_paras_texts):
                raw_p_style = raw_doc.paragraphs[i].style
                raw_s = (
                    raw_p_style.name
                    if raw_p_style is not None and raw_p_style.name
                    else "Normal"
                )
                if txt != raw_paras_texts[i] or s_name != raw_s:
                    is_diff = True

            if is_true_custom:
                custom_style_indices.append(i)
            if is_non_normal or is_diff:
                modified_indices.append(i)

        boundary_source = "auto_heuristic"
        resolved_anchor = (manual_boundary_anchor or "").strip()

        if manual_boundary_idx is not None and int(manual_boundary_idx) >= 0:
            last_modified_idx = min(
                int(manual_boundary_idx), max(0, len(gold_doc.paragraphs) - 1)
            )
            boundary_source = "manual_idx"
        elif resolved_anchor:
            anchor_matches = [
                i for i, p in enumerate(gold_doc.paragraphs) if resolved_anchor in p.text
            ]
            if anchor_matches:
                last_modified_idx = anchor_matches[-1]
                boundary_source = "manual_anchor"
            elif builtin_tag_matches:
                last_modified_idx, resolved_anchor = builtin_tag_matches[-1]
                boundary_source = "builtin_tag"
            elif custom_style_indices:
                last_modified_idx = max(custom_style_indices)
            else:
                last_modified_idx = max(modified_indices) if modified_indices else 0
        elif builtin_tag_matches:
            last_modified_idx, resolved_anchor = builtin_tag_matches[-1]
            boundary_source = "builtin_tag"
        else:
            if custom_style_indices:
                last_modified_idx = max(custom_style_indices)
            else:
                last_modified_idx = max(modified_indices) if modified_indices else 0

        # Extract context snippet at the boundary for LLM confirmation
        boundary_context_text = ""
        if gold_doc.paragraphs and 0 <= last_modified_idx < len(gold_doc.paragraphs):
            for back_i in range(last_modified_idx, -1, -1):
                cand_txt = cls.strip_boundary_tags(gold_doc.paragraphs[back_i].text)
                if cand_txt:
                    boundary_context_text = cand_txt[:120]
                    break

        # ── Step 2 (P8): Strictly restrict learning to truncated exemplar zone ──
        truncated_paras = (
            gold_doc.paragraphs[: last_modified_idx + 1] if gold_doc.paragraphs else []
        )

        exemplar_styles_used: Set[str] = set()
        heading_hierarchy: Dict[str, str] = {}
        all_text_chunks: List[str] = []
        style_samples: Dict[str, List[str]] = {}
        pure_image_styles: List[str] = []

        for p in truncated_paras:
            s_name = p.style.name if p.style and p.style.name else "Normal"
            if is_pure_image_paragraph(p):
                pure_image_styles.append(s_name)
                exemplar_styles_used.add(s_name)
                continue

            txt = p.text.strip()
            if not txt or cls.is_pure_boundary_tag(txt):
                continue
            cleaned_txt = cls.strip_boundary_tags(txt)
            if not cleaned_txt:
                continue

            all_text_chunks.append(cleaned_txt)
            exemplar_styles_used.add(s_name)

            if s_name.lower().startswith("heading") or "標題" in s_name or "标题" in s_name:
                level_match = re.search(r"\d+", s_name)
                level_num = level_match.group(0) if level_match else "1"
                heading_hierarchy[f"H{level_num}"] = s_name

            if s_name not in _NORMAL_STYLE_NAMES:
                style_samples.setdefault(s_name, []).append(cleaned_txt)

        # Split style sets (P8):
        # - metadata["exemplar_styles_used"] = truncated exemplar styles only
        # - template_styles_used = truncated exemplar styles U standard structural styles present in gold_doc
        gold_standard_styles: Set[str] = set()
        for p in gold_doc.paragraphs:
            s_name = p.style.name if p.style and p.style.name else "Normal"
            if s_name.strip().lower() in _STANDARD_STRUCTURAL_STYLES_LOWER:
                gold_standard_styles.add(s_name)
        template_styles_whitelist = exemplar_styles_used | gold_standard_styles

        # P12: Pure-image paragraph dominant non-Normal style in truncated zone
        image_paragraph_style: str = ""
        if pure_image_styles:
            dom_img_style, img_count = Counter(pure_image_styles).most_common(1)[0]
            if (
                dom_img_style not in _NORMAL_STYLE_NAMES
                and (img_count / len(pure_image_styles)) >= 0.6
            ):
                image_paragraph_style = dom_img_style

        full_golden_text = "\n".join(all_text_chunks)

        # Extract sections strictly from truncated zone for gold_doc
        raw_sections = cls._split_docx_by_h2(raw_doc) if raw_doc else {}
        gold_sections = cls._split_docx_by_h2(gold_doc, max_para_idx=last_modified_idx)

        # Count badge occurrences strictly across truncated gold_sections
        badge_counts: Dict[str, int] = {}
        candidate_badges = cls._extract_badges_from_text(full_golden_text)
        distinct_badges = list(dict.fromkeys(candidate_badges))

        for sec_content in gold_sections.values():
            sec_badges = set(cls._extract_badges_from_text(sec_content))
            for b in sec_badges:
                badge_counts[b] = badge_counts.get(b, 0) + 1

        sec_count = max(len([t for t in gold_sections if t != "__PREAMBLE__"]), 1)
        threshold = 1 if sec_count <= 2 else max(2, int(sec_count * 0.6))
        mandatory_badges = [b for b, count in badge_counts.items() if count >= threshold]

        book_type = cls._detect_book_type(distinct_badges)

        # Few-shots and Diff-Aligned rules
        few_shots: List[Dict[str, str]] = []
        all_inferred_rules: List[StyleTriggerRule] = []
        clean_re = re.compile(
            r"^(?:第[一二三四五六七八九十百零\d]+[章节條条回讲講篇卷]|(?:Chapter|Part)\s*\d+|[一二三四五六七八九十百\d]+[、.· ]|[（(][一二三四五六七八九十\d]+[)）]|\d+\.\d+(?:\.\d+)?)\s*",
            re.I,
        )

        for title, gold_md in gold_sections.items():
            if title == "__PREAMBLE__":
                continue
            raw_match = raw_sections.get(title)
            if not raw_match:
                clean_title = clean_re.sub(
                    "", re.sub(r"[\s①-⑩\u2460-\u2473\u3000]+", "", title)
                ).strip()
                for r_title, r_content in raw_sections.items():
                    if r_title == "__PREAMBLE__":
                        continue
                    clean_r = clean_re.sub(
                        "", re.sub(r"[\s①-⑩\u2460-\u2473\u3000]+", "", r_title)
                    ).strip()
                    if (
                        clean_title
                        and clean_r
                        and len(clean_title) >= 2
                        and len(clean_r) >= 2
                    ):
                        if clean_title in clean_r or clean_r in clean_title:
                            raw_match = r_content
                            break
                    elif (
                        len(title) >= 4
                        and len(r_title) >= 4
                        and (title in r_title or r_title in title)
                    ):
                        raw_match = r_content
                        break

            if raw_match:
                few_shots.append(
                    {
                        "unit_title": title,
                        "raw_input": raw_match,
                        "golden_output": gold_md,
                    }
                )
                rules_from_sec = DiffAligner.align_paragraphs(raw_match, gold_md)
                all_inferred_rules.extend(rules_from_sec)
                if len(few_shots) >= sample_chapters:
                    break

        if not all_inferred_rules and raw_sections:
            all_raw_text = "\n\n".join(raw_sections.values())
            rules_from_fallback = DiffAligner.align_paragraphs(
                all_raw_text, full_golden_text
            )
            all_inferred_rules.extend(rules_from_fallback)

        # ── Generalized Keyword & Content Trigger Rule Induction (truncated zone only) ──
        for s_name, texts in style_samples.items():
            # 1. Recurring short keyword labels (excluding 缺字 / 【缺字】)
            kw_candidates: Set[str] = set()
            for t in texts:
                m = re.match(r"^([^\s　：:()（）]{2,8})(?:[\s　：:]|$)", t)
                if m:
                    kw = m.group(1).strip()
                    if kw in EXCLUDED_BADGES or "缺字" in kw:
                        continue
                    if not re.match(
                        r"^(?:第[一二三四五六七八九十百\d]+|[一二三四五六七八九十百\d]+[、.· ]|[（(])",
                        kw,
                    ):
                        kw_candidates.add(kw)
            clean_kws = [
                k
                for k in kw_candidates
                if len(k) <= 8
                and not re.search(r"《|“|”", k)
                and k not in EXCLUDED_BADGES
                and "缺字" not in k
            ]
            if clean_kws and len(clean_kws) <= 10:
                pattern = (
                    r"^(?:"
                    + "|".join(re.escape(k) for k in sorted(clean_kws, key=len, reverse=True))
                    + r")(?:[\s　：:]|$)"
                )
                all_inferred_rules.append(
                    StyleTriggerRule(
                        rule_id=f"rule_kw_{s_name}",
                        target_docx_style=s_name,
                        trigger_regex=pattern,
                        action="apply_style",
                        priority=8,
                    )
                )

            # 2. Quotes / ancient literature quotes
            quote_matches = [t for t in texts if re.match(r"^(?:《.+?》|“)", t)]
            if len(quote_matches) >= 2 or (
                len(quote_matches) >= 1 and len(quote_matches) == len(texts)
            ):
                all_inferred_rules.append(
                    StyleTriggerRule(
                        rule_id=f"rule_quote_{s_name}",
                        target_docx_style=s_name,
                        trigger_regex=r"^(?:《.+?》|“)",
                        action="apply_style",
                        priority=9,
                    )
                )

            # 3. Dosage / recipe ingredient lists
            dosage_matches = [
                t
                for t in texts
                if re.search(r"\d+\s*(?:g|克|枚|片|根|钱)", t)
                and len(re.findall(r"[，,、\s]", t)) >= 2
            ]
            if len(dosage_matches) >= 2 or (
                len(dosage_matches) >= 1 and len(dosage_matches) == len(texts)
            ):
                all_inferred_rules.append(
                    StyleTriggerRule(
                        rule_id=f"rule_dosage_{s_name}",
                        target_docx_style=s_name,
                        trigger_regex=r"\d+\s*(?:g|克|枚|片|根|钱)",
                        action="apply_style",
                        priority=11,
                    )
                )

            # 4. Notes and annotations
            if any(re.match(r"^(?:注|附註|附注|註|Note)[：:]", t) for t in texts):
                all_inferred_rules.append(
                    StyleTriggerRule(
                        rule_id=f"rule_note_{s_name}",
                        target_docx_style=s_name,
                        trigger_regex=r"^(?:注|附註|附注|註|Note)[：:]",
                        action="apply_style",
                        priority=10,
                    )
                )

        # ── Step 3 (P9): Non-colliding structural pattern induction via Counter majority vote ──
        # Tuple format: (pat_name, pat_regex, priority, min_count, min_ratio)
        structural_patterns: List[Tuple[str, str, int, int, float]] = [
            ("pattern_part_heading", r"^第[一二三四五六七八九十百零\d]+[篇卷部]", 12, 2, 0.6),
            ("pattern_chapter_heading", r"^第[一二三四五六七八九十百零\d]+章", 13, 2, 0.6),
            (
                "pattern_section_heading",
                r"^第[一二三四五六七八九十百零\d]+[節节條条回讲講]",
                14,
                2,
                0.6,
            ),
            ("pattern_chinese_num", r"^[一二三四五六七八九十百]+[、.· ]", 15, 2, 0.6),
            ("pattern_chinese_paren_num", r"^[（(][一二三四五六七八九十百零]+[)）]", 15, 2, 0.6),
            ("pattern_arabic_paren_num", r"^[（(]\d+[)）](?!\s*[.、])", 15, 2, 0.6),
            (
                "pattern_fig_caption",
                r"^[圖图]\s*\d+(?:\s*[-_.−－‐–—]\s*\d+)*(?:[\s\u3000]+|$)",
                12,
                2,
                0.6,
            ),
            (
                "pattern_tbl_caption",
                r"^附?表\s*[A-Za-z]?\d+(?:\s*[-_.−－‐–—]\s*\d+)*(?:[\s\u3000]+|$)",
                12,
                2,
                0.6,
            ),
            ("pattern_composition", r"^【(?:组成|組成)】", 10, 2, 0.6),
            ("pattern_arabic_num", r"^\d+[\.、]\s*[^\d]", 14, 2, 0.6),
            (
                "pattern_paren_author",
                r"^[（(](?!(?:續|续|見|见|參|参|圖|图|表|註|注|單位|单位))(?![一二三四五六七八九十百零]+[)）])[^\s\d()（）,.，。、：:；;！？!?—\-–·…《》「」『』\"']{2,10}[)）]$",
                16,
                3,
                0.7,
            ),
        ]

        # Pre-extract (cleaned_text, style_name) once from truncated_paras
        truncated_text_styles: List[Tuple[str, str]] = []
        for p in truncated_paras:
            raw_t = p.text.strip()
            if not raw_t or cls.is_pure_boundary_tag(raw_t):
                continue
            cleaned_t = cls.strip_boundary_tags(raw_t)
            if not cleaned_t:
                continue
            s_name = p.style.name if p.style and p.style.name else "Normal"
            truncated_text_styles.append((cleaned_t, s_name))

        for pat_name, pat_regex, pat_priority, min_count, min_ratio in structural_patterns:
            matched_all_styles = [
                s_name
                for cleaned_t, s_name in truncated_text_styles
                if re.match(pat_regex, cleaned_t)
            ]
            if not matched_all_styles:
                continue
            dom_style, count = Counter(matched_all_styles).most_common(1)[0]
            ratio = count / len(matched_all_styles)
            if (
                dom_style not in _NORMAL_STYLE_NAMES
                and count >= min_count
                and ratio >= min_ratio
            ):
                all_inferred_rules.append(
                    StyleTriggerRule(
                        rule_id=f"rule_struct_{pat_name}",
                        action="apply_style",
                        target_docx_style=dom_style,
                        trigger_regex=pat_regex,
                        priority=pat_priority,
                    )
                )

        # ── Step 4 (P10): Multiline line-start ratio check for split_circled_num_rule ──
        if raw_doc is not None:
            contrast_text = "\n".join(
                p.text.strip() for p in raw_doc.paragraphs if p.text.strip()
            )
        else:
            contrast_text = "\n".join(
                p.text.strip()
                for p in gold_doc.paragraphs[last_modified_idx + 1 :]
                if p.text.strip()
            )

        enable_numbering, _circled_line_count = cls._should_enable_circled_num_split(
            full_golden_text, contrast_text=contrast_text
        )

        if enable_numbering:
            all_inferred_rules.insert(
                0,
                StyleTriggerRule(
                    rule_id="split_circled_num_rule",
                    action="split_circled_num",
                    trigger_regex=r"[①-⑳]",
                    priority=5,
                ),
            )

        val_config = ValidationConfig(
            enable_flowcheck=True,
            max_shrink_ratio=0.40,
            enable_badge_check=bool(mandatory_badges),
            enable_numbering_check=enable_numbering,
            enable_style_check=True,
        )

        # Deduplicate rules by signature
        seen_rules: Set[Tuple[str, str, str, str]] = set()
        deduped_rules: List[StyleTriggerRule] = []
        for r in all_inferred_rules:
            sig = (r.action, r.target_docx_style, r.inject_prefix_badge, r.trigger_regex)
            if sig not in seen_rules:
                seen_rules.add(sig)
                deduped_rules.append(r)

        style_definitions = {s: texts[:4] for s, texts in style_samples.items()}
        paragraph_few_shots = [
            {"text": t[:100], "style": s}
            for s, texts in style_samples.items()
            for t in texts[:3]
        ]

        metadata: Dict[str, Any] = {
            "source_golden": str(golden_docx_path),
            "gold_section_count": len(gold_sections),
            "seed_last_modified_idx": last_modified_idx,
            "seed_modified_count": len(modified_indices),
            "seed_total_paragraphs": len(gold_doc.paragraphs),
            "boundary_source": boundary_source,
            "manual_boundary_anchor": resolved_anchor,
            "manual_boundary_idx": manual_boundary_idx,
            "boundary_context_text": boundary_context_text,
            "exemplar_styles_used": sorted(exemplar_styles_used),
            "style_definitions": style_definitions,
            "paragraph_few_shots": paragraph_few_shots,
        }
        if image_paragraph_style:
            metadata["image_paragraph_style"] = image_paragraph_style

        return BookBlueprint(
            book_name=Path(golden_docx_path)
            .stem.replace("_前處理", "")
            .replace("_golden", ""),
            book_type=book_type,
            template_styles_used=sorted(template_styles_whitelist),
            heading_hierarchy=heading_hierarchy,
            mandatory_section_badges=mandatory_badges,
            style_rules=deduped_rules,
            few_shot_examples=few_shots,
            validation_config=val_config,
            metadata=metadata,
        )

    @classmethod
    def learn_from_md_pair(
        cls,
        raw_md_path: str | Path,
        golden_md_path: str | Path,
        sample_chapters: int = 3,
        manual_boundary_anchor: Optional[str] = None,
        manual_boundary_idx: Optional[int] = None,
    ) -> BookBlueprint:
        """Learns blueprint dynamically from raw and golden Markdown files (P5, P8, P10)."""
        raw_text = Path(raw_md_path).read_text(encoding="utf-8")
        full_gold_text = Path(golden_md_path).read_text(encoding="utf-8")

        boundary_source = "auto_heuristic"
        resolved_anchor = (manual_boundary_anchor or "").strip()
        boundary_context_text = ""
        untouched_tail_md = ""

        # Split into non-empty paragraphs for consistent paragraph-index boundary handling (P5)
        gold_paras_all = [
            p.strip() for p in re.split(r"\n\s*\n", full_gold_text) if p.strip()
        ]
        last_modified_idx = max(0, len(gold_paras_all) - 1)

        if manual_boundary_idx is not None and int(manual_boundary_idx) >= 0:
            boundary_source = "manual_idx"
            last_modified_idx = min(
                int(manual_boundary_idx), max(0, len(gold_paras_all) - 1)
            )
            gold_text = "\n\n".join(gold_paras_all[: last_modified_idx + 1])
            untouched_tail_md = "\n\n".join(gold_paras_all[last_modified_idx + 1 :])
            if gold_paras_all:
                boundary_context_text = cls.strip_boundary_tags(
                    gold_paras_all[last_modified_idx]
                )[:120]
        elif resolved_anchor and resolved_anchor in full_gold_text:
            boundary_source = "manual_anchor"
            idx_pos = full_gold_text.rfind(resolved_anchor)
            gold_text = full_gold_text[: idx_pos + len(resolved_anchor)]
            untouched_tail_md = full_gold_text[idx_pos + len(resolved_anchor) :]
            boundary_context_text = cls.strip_boundary_tags(gold_text[-120:])
            truncated_paras_md = [
                p.strip() for p in re.split(r"\n\s*\n", gold_text) if p.strip()
            ]
            last_modified_idx = max(0, len(truncated_paras_md) - 1)
        else:
            gold_text = full_gold_text
            for tag in cls.BOUNDARY_TAGS:
                if tag in full_gold_text:
                    boundary_source = "builtin_tag"
                    resolved_anchor = tag
                    idx_pos = full_gold_text.rfind(tag)
                    gold_text = full_gold_text[:idx_pos]
                    untouched_tail_md = full_gold_text[idx_pos + len(tag) :]
                    boundary_context_text = cls.strip_boundary_tags(gold_text[-120:])
                    truncated_paras_md = [
                        p.strip() for p in re.split(r"\n\s*\n", gold_text) if p.strip()
                    ]
                    last_modified_idx = max(0, len(truncated_paras_md) - 1)
                    break

        gold_text = cls.strip_boundary_tags(gold_text)

        raw_units = SectionAST.from_markdown(raw_text, split_level=2)
        gold_units = SectionAST.from_markdown(gold_text, split_level=2)

        raw_sections = {s.title: s.raw_content for s in raw_units}
        h2_gold_sections = {s.title: s.raw_content for s in gold_units if s.level >= 2}
        gold_sections = (
            h2_gold_sections
            if h2_gold_sections
            else {s.title: s.raw_content for s in gold_units if s.title != "__PREAMBLE__"}
        )

        used_styles = set(
            re.findall(r':::\s*\{\s*custom-style="([^"]+)"\s*\}', gold_text)
        )

        # Extract badges and count frequencies strictly from truncated gold_text / gold_sections
        badge_counts: Dict[str, int] = {}
        candidate_badges = cls._extract_badges_from_text(gold_text)
        distinct_badges = list(dict.fromkeys(candidate_badges))

        for sec_content in gold_sections.values():
            sec_badges = set(cls._extract_badges_from_text(sec_content))
            for b in sec_badges:
                badge_counts[b] = badge_counts.get(b, 0) + 1

        sec_count = max(len(gold_sections), 1)
        threshold = 1 if sec_count <= 2 else max(2, int(sec_count * 0.6))
        mandatory_badges = [b for b, count in badge_counts.items() if count >= threshold]

        book_type = cls._detect_book_type(distinct_badges)

        # P10: Check multiline line-start ratio with contrast zone
        contrast_md = raw_text if raw_text.strip() else untouched_tail_md
        enable_numbering, _circled_line_count = cls._should_enable_circled_num_split(
            gold_text, contrast_text=contrast_md
        )

        few_shots: List[Dict[str, str]] = []
        all_inferred_rules: List[StyleTriggerRule] = []

        for title, gold_content in gold_sections.items():
            if title == "__PREAMBLE__":
                continue
            if title in raw_sections:
                few_shots.append(
                    {
                        "unit_title": title,
                        "raw_input": raw_sections[title],
                        "golden_output": gold_content,
                    }
                )
                rules_from_sec = DiffAligner.align_paragraphs(
                    raw_sections[title], gold_content
                )
                all_inferred_rules.extend(rules_from_sec)
                if len(few_shots) >= sample_chapters:
                    break

        if enable_numbering:
            all_inferred_rules.insert(
                0,
                StyleTriggerRule(
                    rule_id="split_circled_num_rule",
                    action="split_circled_num",
                    trigger_regex=r"[①-⑳]",
                    priority=5,
                ),
            )

        val_config = ValidationConfig(
            enable_flowcheck=True,
            max_shrink_ratio=0.40,
            enable_badge_check=bool(mandatory_badges),
            enable_numbering_check=enable_numbering,
            enable_style_check=True,
        )

        seen_rules: Set[Tuple[str, str, str, str]] = set()
        deduped_rules: List[StyleTriggerRule] = []
        for r in all_inferred_rules:
            sig = (r.action, r.target_docx_style, r.inject_prefix_badge, r.trigger_regex)
            if sig not in seen_rules:
                seen_rules.add(sig)
                deduped_rules.append(r)

        return BookBlueprint(
            book_name=Path(golden_md_path)
            .stem.replace("_前處理", "")
            .replace("_golden", ""),
            book_type=book_type,
            template_styles_used=sorted(used_styles),
            heading_hierarchy={"H1": "Heading 1", "H2": "Heading 2"},
            mandatory_section_badges=mandatory_badges,
            style_rules=deduped_rules,
            few_shot_examples=few_shots,
            validation_config=val_config,
            metadata={
                "source_golden": str(golden_md_path),
                "gold_section_count": len(gold_sections),
                "seed_last_modified_idx": last_modified_idx,
                "boundary_source": boundary_source,
                "manual_boundary_anchor": resolved_anchor,
                "manual_boundary_idx": manual_boundary_idx,
                "boundary_context_text": boundary_context_text,
                "exemplar_styles_used": sorted(used_styles),
            },
        )

    @classmethod
    def _split_docx_by_h2(
        cls,
        doc: Any,
        max_para_idx: Optional[int] = None,
    ) -> Dict[str, str]:
        """Parses a docx document into sections keyed by H2 heading text, optionally truncated at max_para_idx."""
        sections: Dict[str, List[str]] = {}
        curr_title = "__PREAMBLE__"
        sections[curr_title] = []

        paras = (
            doc.paragraphs[: max_para_idx + 1]
            if max_para_idx is not None
            else doc.paragraphs
        )

        for p in paras:
            raw_txt = p.text.strip()
            if not raw_txt or cls.is_pure_boundary_tag(raw_txt):
                continue
            txt = cls.strip_boundary_tags(raw_txt)
            if not txt:
                continue
            s_name = p.style.name if p.style and p.style.name else "Normal"
            is_h2 = s_name in ("Heading 2", "標題 2", "标题 2", "Heading 2 Char") or (
                s_name.startswith("Heading") and "2" in s_name
            )

            if is_h2:
                curr_title = txt
                sections[curr_title] = [f"## {txt}"]
            else:
                if s_name not in _NORMAL_STYLE_NAMES:
                    sections[curr_title].append(
                        f'::: {{custom-style="{s_name}"}}\n{txt}\n:::'
                    )
                else:
                    sections[curr_title].append(txt)

        return {k: "\n\n".join(v) for k, v in sections.items() if v}


def main():
    parser = argparse.ArgumentParser(description="Exemplar Learner CLI for POD Studio")
    parser.add_argument(
        "--raw", required=True, help="Path to raw input file (.docx or .md)"
    )
    parser.add_argument(
        "--golden",
        required=True,
        help="Path to human pre-processed golden file (.docx or .md)",
    )
    parser.add_argument(
        "--output",
        default="book_blueprint.json",
        help="Path to save output blueprint JSON",
    )
    parser.add_argument(
        "--samples",
        type=int,
        default=3,
        help="Number of few-shot sample chapters to extract",
    )
    args = parser.parse_args()

    raw_p = Path(args.raw)
    gold_p = Path(args.golden)

    if raw_p.suffix.lower() == ".docx" and gold_p.suffix.lower() == ".docx":
        blueprint = ExemplarLearner.learn_from_docx_pair(
            raw_p, gold_p, sample_chapters=args.samples
        )
    else:
        blueprint = ExemplarLearner.learn_from_md_pair(
            raw_p, gold_p, sample_chapters=args.samples
        )

    blueprint.save(args.output)
    print(f"Successfully learned blueprint from {gold_p.name} -> {args.output}")
    print(f"  - Book Archetype: {blueprint.book_type}")
    print(
        f"  - Styles used: {len(blueprint.template_styles_used)} ({', '.join(blueprint.template_styles_used[:5])})"
    )
    print(f"  - Mandatory Badges: {blueprint.mandatory_section_badges}")
    print(
        f"  - Validation Config: BadgeCheck={blueprint.validation_config.enable_badge_check}, NumberingCheck={blueprint.validation_config.enable_numbering_check}"
    )
    print(f"  - Style Rules: {len(blueprint.style_rules)}")
    print(f"  - Few-Shot Examples: {len(blueprint.few_shot_examples)}")


if __name__ == "__main__":
    main()
