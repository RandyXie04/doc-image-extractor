# -*- coding: utf-8 -*-
"""
POD Validator (Completion Gatekeeper)
=====================================
CLI-friendly validation gatekeeper for Antigravity, Claude Code, and Codex.
Enforces book-specific quality gates without rigid hardcoded assumptions:
- CJK Skeleton Invariant: zero silent-dropping and zero unauthorized rewrites (autojunk=False)
- Missing Glyph Audit: flags 【缺字】 placeholders as WARNING (downgrading GREEN -> YELLOW)
- Badges: validates mandatory structural badges (excluding 【缺字】)
- Numbering: validates continuity of circled or ordered numbers
- Styles: validates custom-style tags and final .docx DOM pStyle/rStyle against word/styles.xml
- Final DOCX DOM Gatekeeper: interleaves <w:p> and <w:tbl> in document order with dual-zone verification
"""

from __future__ import annotations

import argparse
import re
import sys
import zipfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

import docx

from src.utils.safe_xml import fromstring as safe_xml_fromstring

from .blueprint_schema import BookBlueprint, ValidationConfig
from .cjk_validator import CJKValidationResult, MISSING_GLYPH_TOKEN, PODIntegrityValidator
from .section_ast import SectionAST, SectionUnit

_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_W = f"{{{_W_NS}}}"

_BOUNDARY_TAGS: Tuple[str, ...] = (
    "【人工整稿截止】",
    "【人工編輯截止】",
    "【人工整稿終點】",
    "[MANUAL_BOUNDARY]",
    "[POD_BOUNDARY]",
)


def _strip_boundary_tags(text: str) -> str:
    cleaned = text
    for tag in _BOUNDARY_TAGS:
        cleaned = cleaned.replace(tag, "")
    return cleaned.strip()


def _is_pure_boundary_tag(text: str) -> bool:
    stripped = text.strip()
    return bool(stripped) and stripped in _BOUNDARY_TAGS


def _section_raw_text(sec: SectionUnit) -> str:
    if sec.raw_content.strip():
        return sec.raw_content
    if sec.paragraphs:
        return "\n\n".join(p.raw_text for p in sec.paragraphs if p.raw_text.strip())
    return ""


@dataclass
class ValidationViolation:
    section_id: str
    title: str
    check_type: str         # "cjk_skeleton" | "missing_glyph" | "flowcheck" | "badge" | "numbering" | "style"
    message: str
    severity: str = "ERROR" # "ERROR" | "WARNING"

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class ValidationReport:
    total_sections: int
    passed_sections: int
    failed_sections: int
    green_count: int = 0
    yellow_count: int = 0
    red_count: int = 0
    violations: List[ValidationViolation] = field(default_factory=list)
    section_audits: List[Dict[str, Any]] = field(default_factory=list)
    strict_mode: bool = False

    @property
    def is_valid(self) -> bool:
        if self.strict_mode:
            return len(self.violations) == 0
        return self.failed_sections == 0 and not any(v.severity == "ERROR" for v in self.violations)

    def summary(self) -> str:
        status_sym = "✅ PASS" if self.is_valid else "❌ FAIL"
        lines = [
            f"=== POD Validation Report: {status_sym} ===",
            f"Total Sections: {self.total_sections} | Passed: {self.passed_sections} | Failed: {self.failed_sections}",
            f"Audit Traffic Lights: 🟢 Green: {self.green_count} | 🟡 Yellow: {self.yellow_count} | 🔴 Red: {self.red_count}",
            f"Total Violations: {len(self.violations)}",
        ]
        if self.violations:
            lines.append("\nViolations Breakdown:")
            for v in self.violations:
                lines.append(f"  [{v.severity}] [{v.check_type.upper()}] {v.section_id} ({v.title}): {v.message}")
        return "\n".join(lines)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "is_valid": self.is_valid,
            "total_sections": self.total_sections,
            "passed_sections": self.passed_sections,
            "failed_sections": self.failed_sections,
            "green_count": self.green_count,
            "yellow_count": self.yellow_count,
            "red_count": self.red_count,
            "violations": [v.to_dict() for v in self.violations],
            "section_audits": self.section_audits,
        }


class PodValidator:
    """Adaptive gatekeeper ensuring zero structural defects and CJK skeleton conservation."""

    CIRCLED_NUMS = ["①", "②", "③", "④", "⑤", "⑥", "⑦", "⑧", "⑨", "⑩"]

    def __init__(
        self,
        blueprint: BookBlueprint,
        template_docx_path: Optional[str | Path] = None,
        max_shrink_ratio: Optional[float] = None,
    ):
        self.blueprint = blueprint
        self.config: ValidationConfig = getattr(blueprint, "validation_config", ValidationConfig())

        self.max_shrink_ratio = max_shrink_ratio if max_shrink_ratio is not None else self.config.max_shrink_ratio
        self.template_styles: Set[str] = set(blueprint.template_styles_used)

        if template_docx_path and Path(template_docx_path).exists():
            extracted_styles = self.extract_styles_from_docx(template_docx_path)
            self.template_styles.update(extracted_styles)

        # Invariant gatekeeper (explicitly excluding 【缺字】 / 缺字 from allowed badges)
        allowed_badges = [
            f"【{b}】" for b in blueprint.mandatory_section_badges
            if b and b not in ("缺字", MISSING_GLYPH_TOKEN)
        ]
        for r in blueprint.style_rules:
            if r.inject_prefix_badge and r.inject_prefix_badge not in ("缺字", MISSING_GLYPH_TOKEN):
                allowed_badges.append(r.inject_prefix_badge)

        self.cjk_validator = PODIntegrityValidator(
            valid_docx_styles=self.template_styles,
            allowed_injected_badges=allowed_badges,
        )

    @staticmethod
    def extract_styles_from_docx(docx_path: str | Path) -> Set[str]:
        """Reads word/styles.xml from a .docx file and returns all valid style names and IDs."""
        styles: Set[str] = set()
        ns = {"w": _W_NS}
        try:
            with zipfile.ZipFile(str(docx_path), "r") as z:
                if "word/styles.xml" in z.namelist():
                    tree = safe_xml_fromstring(z.read("word/styles.xml"))
                    for style_elem in tree.findall("w:style", ns):
                        style_id = style_elem.get(f"{_W}styleId")
                        if style_id:
                            styles.add(style_id)
                        name_elem = style_elem.find("w:name", ns)
                        if name_elem is not None:
                            val = name_elem.get(f"{_W}val")
                            if val:
                                styles.add(val)
        except Exception:
            pass
        return styles

    @staticmethod
    def extract_style_ids_from_docx(docx_path: str | Path) -> Set[str]:
        """Reads word/styles.xml from a .docx file and returns all defined w:styleId values."""
        style_ids: Set[str] = set()
        ns = {"w": _W_NS}
        with zipfile.ZipFile(str(docx_path), "r") as z:
            if "word/styles.xml" in z.namelist():
                tree = safe_xml_fromstring(z.read("word/styles.xml"))
                for style_elem in tree.findall("w:style", ns):
                    style_id = style_elem.get(f"{_W}styleId")
                    if style_id:
                        style_ids.add(style_id)
        return style_ids

    @staticmethod
    def _extract_p_text_and_styles(p_el: Any) -> Tuple[str, Set[str]]:
        """Extracts concatenated text and referenced pStyle/rStyle IDs from a <w:p> element."""
        parts: List[str] = []
        used_styles: Set[str] = set()

        ppr = p_el.find(f"{_W}pPr")
        if ppr is not None:
            pstyle = ppr.find(f"{_W}pStyle")
            if pstyle is not None:
                val = pstyle.get(f"{_W}val")
                if val:
                    used_styles.add(val)

        for child in p_el.iter():
            tag = child.tag
            if tag == f"{_W}t" and child.text:
                parts.append(child.text)
            elif tag == f"{_W}tab":
                parts.append("\t")
            elif tag == f"{_W}br":
                parts.append("\n")
            elif tag == f"{_W}rStyle":
                val = child.get(f"{_W}val")
                if val:
                    used_styles.add(val)

        return "".join(parts), used_styles

    @classmethod
    def _extract_dom_blocks(cls, doc: Any) -> List[Tuple[str, str, Set[str], Optional[int]]]:
        """
        Traverses doc.element.body children in exact DOM order, interleaving <w:p> and <w:tbl>.
        Returns list of (kind, text, used_style_ids, direct_p_idx).
        direct_p_idx is the 0-based index among direct <w:p> children (matching python-docx doc.paragraphs).
        """
        blocks: List[Tuple[str, str, Set[str], Optional[int]]] = []
        p_idx = 0
        body = doc.element.body
        for child in body:
            if child.tag == f"{_W}p":
                txt, styles = cls._extract_p_text_and_styles(child)
                blocks.append(("p", txt, styles, p_idx))
                p_idx += 1
            elif child.tag == f"{_W}tbl":
                tbl_texts: List[str] = []
                tbl_styles: Set[str] = set()
                for tr in child.findall(f"{_W}tr"):
                    row_cells: List[str] = []
                    for tc in tr.findall(f"{_W}tc"):
                        cell_paras: List[str] = []
                        for p_el in tc.findall(f"{_W}p"):
                            ptxt, pstyles = cls._extract_p_text_and_styles(p_el)
                            tbl_styles.update(pstyles)
                            if ptxt.strip():
                                cell_paras.append(ptxt.strip())
                        if cell_paras:
                            row_cells.append(" ".join(cell_paras))
                    if row_cells:
                        tbl_texts.append(" | ".join(row_cells))
                blocks.append(("tbl", "\n".join(tbl_texts), tbl_styles, None))
        return blocks

    def validate_section(
        self,
        section: SectionUnit,
    ) -> Tuple[List[ValidationViolation], Optional[CJKValidationResult]]:
        """Validates a single section against configured quality dimensions."""
        violations: List[ValidationViolation] = []
        is_preamble = (section.title == "__PREAMBLE__" or section.level == 0)

        content = section.effective_content

        # Per-section allowed injected badges from paragraph metadata (excluding 【缺字】)
        per_sec_badges = [
            p.injected_badge
            for p in section.paragraphs
            if p.injected_badge and p.injected_badge not in (MISSING_GLYPH_TOKEN, "缺字")
        ]

        # 1. CJK Skeleton Conservation (Zero-deletion & zero-unauthorized-rewrite guarantee)
        cjk_res = self.cjk_validator.validate_section(
            section_id=section.section_id,
            section_title=section.title,
            raw_text=_section_raw_text(section),
            processed_text=content,
            intentionally_deleted_texts=self.blueprint.intentionally_deleted_patterns,
            extra_allowed_badges=per_sec_badges,
        )

        if cjk_res.dropped_fragments:
            violations.append(ValidationViolation(
                section_id=section.section_id,
                title=section.title,
                check_type="cjk_skeleton",
                message=f"檢測到漢字骨架遺失（疑似掉字）: 遺失 {len(cjk_res.dropped_fragments)} 處片段 {cjk_res.dropped_fragments[:3]}",
                severity="ERROR",
            ))

        if cjk_res.replaced_fragments:
            violations.append(ValidationViolation(
                section_id=section.section_id,
                title=section.title,
                check_type="cjk_skeleton",
                message=f"檢測到未授權文字改寫（replace）: {len(cjk_res.replaced_fragments)} 處片段 {cjk_res.replaced_fragments[:3]}",
                severity="ERROR",
            ))

        if cjk_res.invalid_styles:
            violations.append(ValidationViolation(
                section_id=section.section_id,
                title=section.title,
                check_type="style",
                message=f"使用了未在樣式庫定義的樣式: {cjk_res.invalid_styles}",
                severity="ERROR",
            ))

        if cjk_res.added_fragments:
            violations.append(ValidationViolation(
                section_id=section.section_id,
                title=section.title,
                check_type="cjk_skeleton",
                message=f"包含增補文字片段（需確認是否為預期之增補）: {cjk_res.added_fragments[:3]}",
                severity="WARNING",
            ))

        # 1b. Missing Glyph Placeholder Check (【缺字】 -> WARNING, downgrade GREEN -> YELLOW)
        missing_glyph_count = content.count(MISSING_GLYPH_TOKEN)
        if missing_glyph_count > 0:
            violations.append(ValidationViolation(
                section_id=section.section_id,
                title=section.title,
                check_type="missing_glyph",
                message=f"包含 {missing_glyph_count} 處【缺字】佔位標記，需人工覆核補字",
                severity="WARNING",
            ))
            if cjk_res.status == "GREEN":
                cjk_res.status = "YELLOW"

        # 2. Schema Check: Mandatory Badges (skipped on preamble; excludes "缺字" / 【缺字】)
        if not is_preamble and self.config.enable_badge_check and self.blueprint.mandatory_section_badges:
            existing_badges = set(re.findall(r'【([^】]+)】|\[([^\]]+)\]', content))
            prefix_badges = set(re.findall(
                r'(?:^|[\n\r])\s*([問答QA材料步驟作法解析案情評析提示注意要點導讀摘要重點範例]{1,6})[：:]',
                content,
            ))
            flattened_badges = {
                b for b in ({m[0] or m[1] for m in existing_badges} | prefix_badges)
                if b and b != "缺字"
            }

            for badge in self.blueprint.mandatory_section_badges:
                if badge in ("缺字", MISSING_GLYPH_TOKEN):
                    continue
                if badge not in flattened_badges:
                    violations.append(ValidationViolation(
                        section_id=section.section_id,
                        title=section.title,
                        check_type="badge",
                        message=f"缺少本篇必備排版標籤: 【{badge}】",
                        severity="ERROR",
                    ))

        # 3. Numbering Continuity Check (skipped on preamble)
        if not is_preamble and self.config.enable_numbering_check:
            found_circled = [c for c in self.CIRCLED_NUMS if c in content]
            if len(found_circled) >= 2:
                indices = [self.CIRCLED_NUMS.index(c) for c in found_circled]
                expected_indices = list(range(indices[0], indices[0] + len(indices)))
                if indices != expected_indices:
                    missing = [self.CIRCLED_NUMS[i] for i in expected_indices if i not in indices]
                    violations.append(ValidationViolation(
                        section_id=section.section_id,
                        title=section.title,
                        check_type="numbering",
                        message=f"圓圈數字斷號或缺漏: 出現 {found_circled}，缺失 {missing}",
                        severity="WARNING",
                    ))

        return violations, cjk_res

    @staticmethod
    def _build_section_audit_dict(
        section_id: str,
        title: str,
        cjk_res: Optional[CJKValidationResult],
        sec_violations: List[ValidationViolation],
        paragraph_count: int,
    ) -> Tuple[str, Dict[str, Any]]:
        """Computes unified lowercase traffic_light and structured audit item dictionary."""
        has_error = (cjk_res is not None and cjk_res.status == "RED") or any(
            v.severity == "ERROR" for v in sec_violations
        )
        has_warning = (cjk_res is not None and cjk_res.status == "YELLOW") or any(
            v.severity == "WARNING" for v in sec_violations
        )

        if has_error:
            traffic_light = "red"
        elif has_warning:
            traffic_light = "yellow"
        else:
            traffic_light = "green"

        raw_chars = cjk_res.raw_char_count if cjk_res else 0
        proc_chars = cjk_res.processed_char_count if cjk_res else 0

        msg_parts: List[str] = []
        if cjk_res and cjk_res.message:
            msg_parts.append(cjk_res.message)
        for v in sec_violations:
            if v.message and v.message not in msg_parts:
                msg_parts.append(v.message)
        message = "; ".join(msg_parts) if msg_parts else "漢字骨架 100% 守恆，樣式合規"

        audit_item: Dict[str, Any] = {
            "section_id": section_id,
            "title": title,
            "section_title": title,
            "traffic_light": traffic_light,
            "status": traffic_light.upper(),
            "char_count": proc_chars,
            "raw_char_count": raw_chars,
            "processed_char_count": proc_chars,
            "paragraph_count": paragraph_count,
            "violations": [v.to_dict() for v in sec_violations],
            "message": message,
        }
        return traffic_light, audit_item

    def validate_all(self, sections: Sequence[SectionUnit]) -> ValidationReport:
        """Validates all sections and aggregates the report with unified traffic light counts."""
        all_violations: List[ValidationViolation] = []
        section_audits: List[Dict[str, Any]] = []
        failed_count = 0
        green_count = 0
        yellow_count = 0
        red_count = 0

        for sec in sections:
            sec_violations, cjk_res = self.validate_section(sec)
            if sec.paragraphs:
                para_count = len([p for p in sec.paragraphs if not p.is_deleted])
            else:
                para_count = len([p for p in sec.effective_content.split("\n\n") if p.strip()])

            traffic_light, audit_item = self._build_section_audit_dict(
                section_id=sec.section_id,
                title=sec.title,
                cjk_res=cjk_res,
                sec_violations=sec_violations,
                paragraph_count=para_count,
            )
            section_audits.append(audit_item)

            if traffic_light == "red":
                red_count += 1
                failed_count += 1
            elif traffic_light == "yellow":
                yellow_count += 1
                if self.config.strict_mode:
                    failed_count += 1
            else:
                green_count += 1

            if sec_violations:
                all_violations.extend(sec_violations)

        total = len([s for s in sections if s.title != "__PREAMBLE__"])
        if total == 0 and len(sections) > 0:
            total = len(sections)
        passed = max(0, total - failed_count)

        return ValidationReport(
            total_sections=total,
            passed_sections=passed,
            failed_sections=failed_count,
            green_count=green_count,
            yellow_count=yellow_count,
            red_count=red_count,
            violations=all_violations,
            section_audits=section_audits,
            strict_mode=self.config.strict_mode,
        )

    def validate_final_docx(
        self,
        docx_path: Path | str,
        raw_sections: Sequence[SectionUnit],
        seed_docx_path: Optional[Path | str] = None,
        last_modified_idx: Optional[int] = None,
    ) -> ValidationReport:
        """
        Pre-delivery gatekeeper validating the actual final .docx DOM (interleaving <w:p> and <w:tbl>):
        1. Verifies all referenced <w:pStyle>/<w:rStyle> IDs exist in the final .docx word/styles.xml.
        2. Dual-zone skeleton verification when seed_docx_path is provided:
           - Front zone (0..last_modified_idx): 100% preservation against seed_docx_path (boundary tags stripped).
           - Back zone (> last_modified_idx): 100% CJK/alnum skeleton conservation against pre-propagation baseline
             (including upgraded table cells), autojunk=False, delete/replace -> ERROR.
        3. Single-zone skeleton verification against raw_sections when seed_docx_path is None.
        """
        final_p = Path(docx_path)
        if not final_p.exists():
            violation = ValidationViolation(
                section_id="__FINAL_DOCX__",
                title="Final DOCX Missing",
                check_type="flowcheck",
                message=f"最終交付檔案不存在: {final_p}",
                severity="ERROR",
            )
            return ValidationReport(
                total_sections=1,
                passed_sections=0,
                failed_sections=1,
                red_count=1,
                violations=[violation],
                section_audits=[
                    self._build_section_audit_dict("__FINAL_DOCX__", "Final DOCX Missing", None, [violation], 0)[1]
                ],
                strict_mode=self.config.strict_mode,
            )

        final_doc = docx.Document(str(final_p))
        final_dom_blocks = self._extract_dom_blocks(final_doc)
        defined_style_ids = self.extract_style_ids_from_docx(final_p)

        all_violations: List[ValidationViolation] = []
        section_audits: List[Dict[str, Any]] = []

        # 1. Verify all pStyle/rStyle references exist in final .docx word/styles.xml
        referenced_styles: Set[str] = set()
        for _, _, styles, _ in final_dom_blocks:
            referenced_styles.update(styles)
        missing_styles = sorted(referenced_styles - defined_style_ids)
        style_violations: List[ValidationViolation] = []
        if missing_styles:
            style_violations.append(ValidationViolation(
                section_id="__FINAL_DOCX_STYLES__",
                title="Final DOCX Styles",
                check_type="style",
                message=f"最終 .docx DOM 引用了不存在於 word/styles.xml 的樣式 ID: {missing_styles}",
                severity="ERROR",
            ))
            all_violations.extend(style_violations)

        # Collect per-paragraph injected badges from raw_sections
        extra_badges = [
            p.injected_badge
            for sec in raw_sections
            for p in sec.paragraphs
            if p.injected_badge and p.injected_badge not in (MISSING_GLYPH_TOKEN, "缺字")
        ]

        # Helper to record a zone audit result
        def _audit_zone(
            zone_id: str,
            zone_title: str,
            baseline_text: str,
            actual_text: str,
            para_count: int,
            *,
            strict_front_seed: bool = False,
            zone_extra_violations: Optional[List[ValidationViolation]] = None,
        ) -> None:
            z_violations: List[ValidationViolation] = list(zone_extra_violations or [])
            if strict_front_seed:
                zone_validator = PODIntegrityValidator(
                    valid_docx_styles=None,
                    allowed_injected_badges=[],
                )
                cjk_res = zone_validator.validate_section(
                    section_id=zone_id,
                    section_title=zone_title,
                    raw_text=baseline_text,
                    processed_text=actual_text,
                )
            else:
                cjk_res = self.cjk_validator.validate_section(
                    section_id=zone_id,
                    section_title=zone_title,
                    raw_text=baseline_text,
                    processed_text=actual_text,
                    intentionally_deleted_texts=self.blueprint.intentionally_deleted_patterns,
                    extra_allowed_badges=extra_badges,
                )

            if cjk_res.dropped_fragments:
                z_violations.append(ValidationViolation(
                    section_id=zone_id,
                    title=zone_title,
                    check_type="cjk_skeleton",
                    message=f"最終 DOCX 遺失漢字骨架（掉字）: {len(cjk_res.dropped_fragments)} 處 {cjk_res.dropped_fragments[:3]}",
                    severity="ERROR",
                ))
            if cjk_res.replaced_fragments:
                z_violations.append(ValidationViolation(
                    section_id=zone_id,
                    title=zone_title,
                    check_type="cjk_skeleton",
                    message=f"最終 DOCX 檢測到未授權文字改寫（replace）: {len(cjk_res.replaced_fragments)} 處 {cjk_res.replaced_fragments[:3]}",
                    severity="ERROR",
                ))
            if cjk_res.added_fragments:
                z_violations.append(ValidationViolation(
                    section_id=zone_id,
                    title=zone_title,
                    check_type="cjk_skeleton",
                    message=f"最終 DOCX 包含增補文字片段: {cjk_res.added_fragments[:3]}",
                    severity="WARNING",
                ))

            missing_glyph_cnt = actual_text.count(MISSING_GLYPH_TOKEN)
            if missing_glyph_cnt > 0:
                z_violations.append(ValidationViolation(
                    section_id=zone_id,
                    title=zone_title,
                    check_type="missing_glyph",
                    message=f"最終 DOCX 包含 {missing_glyph_cnt} 處【缺字】佔位標記，需人工覆核補字",
                    severity="WARNING",
                ))
                if cjk_res.status == "GREEN":
                    cjk_res.status = "YELLOW"

            _, audit_item = self._build_section_audit_dict(
                section_id=zone_id,
                title=zone_title,
                cjk_res=cjk_res,
                sec_violations=z_violations,
                paragraph_count=para_count,
            )
            section_audits.append(audit_item)
            all_violations.extend(z_violations)

        # Clean non-empty final DOM blocks
        final_nonempty = [
            (kind, _strip_boundary_tags(txt))
            for kind, txt, _, _ in final_dom_blocks
            if not _is_pure_boundary_tag(txt) and _strip_boundary_tags(txt)
        ]

        seed_p = Path(seed_docx_path) if seed_docx_path else None
        if seed_p is not None and seed_p.exists():
            seed_doc = docx.Document(str(seed_p))
            seed_dom_blocks = self._extract_dom_blocks(seed_doc)

            cut_idx = last_modified_idx
            if cut_idx is None and self.blueprint.metadata and "seed_last_modified_idx" in self.blueprint.metadata:
                try:
                    cut_idx = int(self.blueprint.metadata["seed_last_modified_idx"])
                except (TypeError, ValueError):
                    cut_idx = None

            if cut_idx is not None and cut_idx >= 0:
                seed_front_texts: List[str] = []
                seed_back_texts: List[str] = []
                in_back_zone = False

                for _, txt, _, p_idx in seed_dom_blocks:
                    if p_idx is not None and p_idx > cut_idx:
                        in_back_zone = True
                    if _is_pure_boundary_tag(txt):
                        continue
                    cleaned = _strip_boundary_tags(txt)
                    if not cleaned:
                        continue
                    if in_back_zone:
                        seed_back_texts.append(cleaned)
                    else:
                        seed_front_texts.append(cleaned)

                front_count = len(seed_front_texts)
                final_front_texts = [t for _, t in final_nonempty[:front_count]]
                final_back_texts = [t for _, t in final_nonempty[front_count:]]

                # Zone 1: Human-edited front zone (0..last_modified_idx)
                _audit_zone(
                    zone_id="zone_front_seed",
                    zone_title="Human Seed Front Zone",
                    baseline_text="\n\n".join(seed_front_texts),
                    actual_text="\n\n".join(final_front_texts),
                    para_count=len(final_front_texts),
                    strict_front_seed=True,
                )

                # Zone 2: Propagated back zone (> last_modified_idx)
                if seed_back_texts:
                    baseline_back_text = "\n\n".join(seed_back_texts)
                else:
                    # Truncated-slice seed: compare appended tail against raw_sections remainder
                    raw_full = "\n\n".join(
                        _strip_boundary_tags(_section_raw_text(s))
                        for s in raw_sections
                        if _strip_boundary_tags(_section_raw_text(s))
                    )
                    front_skel = self.cjk_validator.extract_skeleton("\n\n".join(seed_front_texts))
                    raw_skel_full = self.cjk_validator.extract_skeleton(raw_full)
                    if front_skel and raw_skel_full.startswith(front_skel):
                        baseline_back_text = raw_skel_full[len(front_skel):]
                    else:
                        baseline_back_text = raw_full if final_back_texts else ""

                if baseline_back_text or final_back_texts:
                    _audit_zone(
                        zone_id="zone_back_propagated",
                        zone_title="Propagated Back Zone",
                        baseline_text=baseline_back_text,
                        actual_text="\n\n".join(final_back_texts),
                        para_count=len(final_back_texts),
                        strict_front_seed=False,
                    )
            else:
                seed_all_texts = [
                    _strip_boundary_tags(txt)
                    for _, txt, _, _ in seed_dom_blocks
                    if not _is_pure_boundary_tag(txt) and _strip_boundary_tags(txt)
                ]
                _audit_zone(
                    zone_id="final_docx_body",
                    zone_title="Final DOCX Body",
                    baseline_text="\n\n".join(seed_all_texts),
                    actual_text="\n\n".join(t for _, t in final_nonempty),
                    para_count=len(final_nonempty),
                    strict_front_seed=False,
                )
        else:
            raw_baseline = "\n\n".join(
                _strip_boundary_tags(_section_raw_text(s))
                for s in raw_sections
                if _strip_boundary_tags(_section_raw_text(s))
            )
            _audit_zone(
                zone_id="final_docx_body",
                zone_title="Final DOCX Body",
                baseline_text=raw_baseline,
                actual_text="\n\n".join(t for _, t in final_nonempty),
                para_count=len(final_nonempty),
                strict_front_seed=False,
            )

        if style_violations:
            _, style_audit = self._build_section_audit_dict(
                section_id="__FINAL_DOCX_STYLES__",
                title="Final DOCX Styles",
                cjk_res=None,
                sec_violations=style_violations,
                paragraph_count=0,
            )
            section_audits.append(style_audit)

        green_count = sum(1 for a in section_audits if a["traffic_light"] == "green")
        yellow_count = sum(1 for a in section_audits if a["traffic_light"] == "yellow")
        red_count = sum(1 for a in section_audits if a["traffic_light"] == "red")
        failed_count = red_count + (yellow_count if self.config.strict_mode else 0)
        total = len(section_audits)
        passed = max(0, total - failed_count)

        return ValidationReport(
            total_sections=total,
            passed_sections=passed,
            failed_sections=failed_count,
            green_count=green_count,
            yellow_count=yellow_count,
            red_count=red_count,
            violations=all_violations,
            section_audits=section_audits,
            strict_mode=self.config.strict_mode,
        )


def main():
    parser = argparse.ArgumentParser(description="POD Validator CLI Gatekeeper")
    parser.add_argument("--workspace", help="Path to section AST workspace")
    parser.add_argument("--markdown", help="Path to full Markdown file to validate")
    parser.add_argument("--blueprint", required=True, help="Path to BookBlueprint JSON")
    parser.add_argument("--template", help="Path to template.docx to verify style compliance")
    parser.add_argument("--max-shrink", type=float, help="Override max allowed text shrink ratio")
    parser.add_argument("--disable-badge-check", action="store_true", help="Disable mandatory badge check")
    parser.add_argument("--disable-numbering-check", action="store_true", help="Disable numbering continuity check")
    parser.add_argument("--strict", action="store_true", help="Fail even on warnings")
    args = parser.parse_args()

    bp = BookBlueprint.load(args.blueprint)

    if args.disable_badge_check:
        bp.validation_config.enable_badge_check = False
    if args.disable_numbering_check:
        bp.validation_config.enable_numbering_check = False
    if args.strict:
        bp.validation_config.strict_mode = True

    if args.workspace:
        sections = SectionAST.load_from_workspace(args.workspace)
    elif args.markdown:
        md_text = Path(args.markdown).read_text(encoding="utf-8")
        sections = SectionAST.from_markdown(md_text)
    else:
        print("Error: Specify either --workspace or --markdown")
        sys.exit(2)

    validator = PodValidator(
        blueprint=bp,
        template_docx_path=args.template,
        max_shrink_ratio=args.max_shrink,
    )

    report = validator.validate_all(sections)
    print(report.summary())

    if not report.is_valid:
        sys.exit(1)
    sys.exit(0)


if __name__ == "__main__":
    main()
