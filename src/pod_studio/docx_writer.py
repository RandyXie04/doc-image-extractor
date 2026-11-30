# -*- coding: utf-8 -*-
"""
DocxSerializer (Deep Module for OpenXML Document Assembly)
==========================================================
Encapsulates all OpenXML / python-docx assembly complexity:
- Safe template style merging (`merge_styles_from_template`) with w:name deduplication,
  styleId conflict remapping, recursive basedOn/link closure, and cross-doc numPr stripping
- Deterministic built-in style alias resolution and strict missing-style/image errors
- Heading hierarchy mapping
- Markdown table parsing and formatting
- Multi-image inline embedding with {width=XX%} scaling (5.8 in baseline)
- Inline <sup>/<sub> OpenXML run rendering
- Pandoc custom-style fence (::: {custom-style="..."}) translation
"""

from __future__ import annotations

import copy
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set

import docx
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.shared import Inches

from .section_ast import SectionUnit

_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_W = f"{{{_W_NS}}}"

_INLINE_IMAGE_RE = re.compile(r'!\[([^\]]*)\]\(([^)]+)\)(?:\{([^}]*)\})?')
_WIDTH_PCT_RE = re.compile(r'width\s*=\s*(\d+(?:\.\d+)?)%', re.IGNORECASE)
_SUP_SUB_RE = re.compile(r'<(sup|sub)>(.*?)</\1>', re.IGNORECASE | re.DOTALL)

_BUILTIN_STYLE_ALIAS_GROUPS: List[tuple[str, ...]] = [
    ("Table Grid", "表格格線", "TableGrid"),
    ("Normal", "內文", "標準"),
    ("Heading 1", "標題 1", "Heading1"),
    ("Heading 2", "標題 2", "Heading2"),
    ("Heading 3", "標題 3", "Heading3"),
]

_ALIAS_LOOKUP: Dict[str, tuple[str, ...]] = {}
for _grp in _BUILTIN_STYLE_ALIAS_GROUPS:
    for _alias in _grp:
        _ALIAS_LOOKUP[_alias.lower()] = _grp


class DocxSerializer:
    """
    Deep serialization module converting SectionUnit lists into publisher-grade DOCX.
    """

    @staticmethod
    def resolve_style_name(
        doc: Any,
        requested_style: str,
        *,
        required: bool = True,
    ) -> Optional[str]:
        """
        Deterministically resolves a requested style name against doc.styles.
        Supports built-in locale aliases (e.g. Table Grid/表格格線/TableGrid, Normal/內文/標準).
        Raises RuntimeError when required=True and the style cannot be found.
        """
        by_name_exact: Dict[str, str] = {}
        by_name_lower: Dict[str, str] = {}
        by_id: Dict[str, str] = {}
        for st in doc.styles:
            name = getattr(st, "name", None)
            sid = getattr(st, "style_id", None)
            if name:
                by_name_exact[name] = name
                by_name_lower[name.lower()] = name
                if sid:
                    by_id[sid] = name
                    by_id[sid.lower()] = name

        req = requested_style.strip()
        if req in by_name_exact:
            return by_name_exact[req]
        if req.lower() in by_name_lower:
            return by_name_lower[req.lower()]
        if req in by_id:
            return by_id[req]
        if req.lower() in by_id:
            return by_id[req.lower()]

        alias_group = _ALIAS_LOOKUP.get(req.lower())
        if alias_group:
            for cand in alias_group:
                if cand in by_name_exact:
                    return by_name_exact[cand]
                if cand.lower() in by_name_lower:
                    return by_name_lower[cand.lower()]
                if cand in by_id:
                    return by_id[cand]
                if cand.lower() in by_id:
                    return by_id[cand.lower()]

        if required:
            raise RuntimeError(
                f"Requested Word style '{requested_style}' does not exist in target document styles.xml"
            )
        return None

    @staticmethod
    def merge_styles_from_template(
        target_doc: Any,
        template_docx_path: str | Path,
    ) -> None:
        """
        Safely merges missing <w:style> definitions from template_docx_path into target_doc:
        - Deduplicates by w:name (case-insensitive)
        - Remaps conflicting w:styleId values to avoid collisions
        - Recursively includes <w:basedOn> and <w:link> dependency closures
        - Strips cross-document invalid <w:numPr> elements to prevent Word corruption
        """
        tpl_path = Path(template_docx_path)
        if not tpl_path.exists():
            raise RuntimeError(f"Template DOCX not found for style merge: {tpl_path}")

        tpl_doc = docx.Document(str(tpl_path))
        target_styles_el = target_doc.styles.element
        tpl_styles_el = tpl_doc.styles.element

        existing_ids: Set[str] = set()
        existing_names: Dict[str, str] = {}  # name.lower() -> target styleId
        for st_el in target_styles_el.findall(f"{_W}style"):
            sid = st_el.get(f"{_W}styleId")
            if sid:
                existing_ids.add(sid)
            name_el = st_el.find(f"{_W}name")
            if name_el is not None:
                nval = name_el.get(f"{_W}val")
                if nval and sid:
                    existing_names[nval.lower()] = sid

        tpl_by_id: Dict[str, Any] = {}
        tpl_order: List[str] = []
        for st_el in tpl_styles_el.findall(f"{_W}style"):
            sid = st_el.get(f"{_W}styleId")
            if sid:
                tpl_by_id[sid] = st_el
                tpl_order.append(sid)

        def _get_style_name(st_el: Any) -> Optional[str]:
            name_el = st_el.find(f"{_W}name")
            return name_el.get(f"{_W}val") if name_el is not None else None

        # Collect all missing styles + recursive basedOn/link closure
        to_import_ids: List[str] = []
        visited: Set[str] = set()

        def _collect_with_deps(sid: str) -> None:
            if sid in visited or sid not in tpl_by_id:
                return
            visited.add(sid)
            st_el = tpl_by_id[sid]
            st_name = _get_style_name(st_el)
            if st_name and st_name.lower() in existing_names:
                return
            for ref_tag in ("basedOn", "link"):
                ref_el = st_el.find(f"{_W}{ref_tag}")
                if ref_el is not None:
                    ref_id = ref_el.get(f"{_W}val")
                    if ref_id:
                        _collect_with_deps(ref_id)
            to_import_ids.append(sid)

        for sid in tpl_order:
            st_el = tpl_by_id[sid]
            st_name = _get_style_name(st_el)
            if st_name and st_name.lower() in existing_names:
                continue
            if not st_name and sid in existing_ids:
                continue
            _collect_with_deps(sid)

        # Build styleId remap table (also maps template styles whose w:name already existed in target)
        id_remap: Dict[str, str] = {}
        for sid, st_el in tpl_by_id.items():
            st_name = _get_style_name(st_el)
            if st_name and st_name.lower() in existing_names:
                id_remap[sid] = existing_names[st_name.lower()]

        cloned_elements: List[Any] = []
        for orig_id in to_import_ids:
            st_el = tpl_by_id[orig_id]
            st_name = _get_style_name(st_el)
            if st_name and st_name.lower() in existing_names:
                id_remap[orig_id] = existing_names[st_name.lower()]
                continue

            cloned = copy.deepcopy(st_el)

            # Strip cross-document invalid <w:numPr> inside <w:pPr>
            ppr = cloned.find(f"{_W}pPr")
            if ppr is not None:
                for num_pr in list(ppr.findall(f"{_W}numPr")):
                    ppr.remove(num_pr)

            new_id = orig_id
            if new_id in existing_ids:
                suffix = 1
                cand = f"{orig_id}_tpl"
                while cand in existing_ids:
                    suffix += 1
                    cand = f"{orig_id}_tpl_{suffix}"
                new_id = cand
                cloned.set(f"{_W}styleId", new_id)

            existing_ids.add(new_id)
            id_remap[orig_id] = new_id
            if st_name:
                existing_names[st_name.lower()] = new_id
            cloned_elements.append(cloned)

        # Remap basedOn / link / next references and drop dangling refs
        for cloned in cloned_elements:
            for ref_tag in ("basedOn", "link", "next"):
                ref_el = cloned.find(f"{_W}{ref_tag}")
                if ref_el is not None:
                    old_ref = ref_el.get(f"{_W}val")
                    if old_ref in id_remap:
                        ref_el.set(f"{_W}val", id_remap[old_ref])
                    elif old_ref not in existing_ids:
                        cloned.remove(ref_el)
            target_styles_el.append(cloned)

    @staticmethod
    def _add_formatted_runs(paragraph: Any, text: str) -> None:
        """Adds runs to paragraph, translating inline <sup> and <sub> tags to OpenXML runs."""
        if not text:
            return
        text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ufffe\uffff]", "", text)
        if not text:
            return
        pos = 0
        for m in _SUP_SUB_RE.finditer(text):
            if m.start() > pos:
                paragraph.add_run(text[pos:m.start()])
            tag = m.group(1).lower()
            inner = m.group(2)
            run = paragraph.add_run(inner)
            if tag == "sup":
                run.font.superscript = True
            else:
                run.font.subscript = True
            pos = m.end()
        if pos < len(text):
            paragraph.add_run(text[pos:])

    @staticmethod
    def _render_paragraph_body(
        doc: Any,
        text: str,
        base_dir: Path,
        style_name: Optional[str] = None,
    ) -> Any:
        """
        Renders a paragraph body supporting multiple inline images with {width=XX%}
        and inline <sup>/<sub> formatting. Raises RuntimeError on missing/corrupt images
        or missing requested styles.
        """
        resolved_style: Optional[str] = None
        if style_name:
            resolved_style = DocxSerializer.resolve_style_name(doc, style_name, required=True)

        p = doc.add_paragraph(style=resolved_style) if resolved_style else doc.add_paragraph()

        img_matches = list(_INLINE_IMAGE_RE.finditer(text))
        if not img_matches:
            DocxSerializer._add_formatted_runs(p, text)
            return p

        # Check if paragraph contains only images and whitespace -> center align
        non_img_text = _INLINE_IMAGE_RE.sub("", text).strip()
        if not non_img_text:
            p.alignment = WD_ALIGN_PARAGRAPH.CENTER

        pos = 0
        for m in img_matches:
            if m.start() > pos:
                seg = text[pos:m.start()]
                if non_img_text:
                    DocxSerializer._add_formatted_runs(p, seg)

            img_rel = m.group(2).strip()
            attr_str = m.group(3) or ""
            img_candidate = Path(img_rel)
            img_full = img_candidate if img_candidate.is_absolute() else (base_dir / img_rel).resolve()
            if not img_full.exists():
                raise RuntimeError(f"Image file not found for DOCX serialization: {img_full}")

            width = Inches(4.5)
            m_pct = _WIDTH_PCT_RE.search(attr_str)
            if m_pct:
                pct = float(m_pct.group(1))
                width = Inches(5.8 * pct / 100.0)

            run = p.add_run()
            try:
                run.add_picture(str(img_full), width=width)
            except Exception as exc:
                raise RuntimeError(f"Failed to embed image '{img_full}': {exc}") from exc

            pos = m.end()

        if pos < len(text) and non_img_text:
            DocxSerializer._add_formatted_runs(p, text[pos:])

        return p

    @staticmethod
    def render_sections_to_docx(
        sections: Sequence[SectionUnit],
        output_docx_path: str | Path,
        template_docx_path: Optional[str | Path] = None,
        base_dir: Optional[str | Path] = None,
    ) -> Path:
        """
        Renders a list of SectionUnits into a target DOCX file.
        Hides all table, image, heading, and style injection details.
        """
        out_p = Path(output_docx_path).resolve()
        out_p.parent.mkdir(parents=True, exist_ok=True)
        base_p = Path(base_dir).resolve() if base_dir else out_p.parent

        if template_docx_path and Path(template_docx_path).exists():
            doc = docx.Document(str(template_docx_path))
            # Clear template body paragraphs and tables while preserving styles.xml, fonts, geometry
            for p in list(doc.paragraphs):
                parent = p._element.getparent()
                if parent is not None:
                    parent.remove(p._element)
            for t in list(doc.tables):
                parent = t._element.getparent()
                if parent is not None:
                    parent.remove(t._element)
        else:
            doc = docx.Document()

        table_grid_style = DocxSerializer.resolve_style_name(doc, "Table Grid", required=False)

        for sec in sections:
            if sec.title != "__PREAMBLE__":
                h_style = DocxSerializer.resolve_style_name(
                    doc, f"Heading {min(max(sec.level, 1), 3)}", required=False
                )
                p_head = doc.add_paragraph(style=h_style) if h_style else doc.add_paragraph()
                DocxSerializer._add_formatted_runs(p_head, sec.title)

            paras = sec.effective_content.split("\n\n")
            for p_txt in paras:
                p_strip = p_txt.strip()
                if not p_strip:
                    continue

                # 1. Heading match
                m_h = re.match(r'^(#+)\s+(.+)$', p_strip)
                if m_h:
                    h_txt = m_h.group(2).strip()
                    h_txt = re.sub(r'\{custom-style="[^"]+"\}', '', h_txt).strip()
                    if sec.title != "__PREAMBLE__" and h_txt == sec.title:
                        continue
                    h_lvl = min(len(m_h.group(1)), 3)
                    h_style = DocxSerializer.resolve_style_name(doc, f"Heading {h_lvl}", required=False)
                    p_h = doc.add_paragraph(style=h_style) if h_style else doc.add_paragraph()
                    DocxSerializer._add_formatted_runs(p_h, h_txt)
                    continue

                # 2. Table match: markdown table
                tbl_lines = [line.strip() for line in p_strip.splitlines() if line.strip()]
                if (
                    len(tbl_lines) >= 2
                    and tbl_lines[0].startswith('|')
                    and tbl_lines[0].endswith('|')
                    and re.match(r'^\|[\s\-:|]+\|$', tbl_lines[1])
                ):
                    rows_data: List[List[str]] = []
                    for line in tbl_lines:
                        if re.match(r'^\|[\s\-:|]+\|$', line):
                            continue
                        cells = [c.strip() for c in line.strip('|').split('|')]
                        rows_data.append(cells)
                    if rows_data:
                        max_cols = max(len(r) for r in rows_data)
                        tbl = doc.add_table(rows=len(rows_data), cols=max_cols)
                        tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
                        if table_grid_style:
                            tbl.style = table_grid_style
                        for r_idx, r_data in enumerate(rows_data):
                            row = tbl.rows[r_idx]
                            for c_idx, cell_val in enumerate(r_data):
                                if c_idx < len(row.cells):
                                    cell = row.cells[c_idx]
                                    cell.text = ""
                                    DocxSerializer._add_formatted_runs(cell.paragraphs[0], cell_val)
                        continue

                # 3. Custom-style block: ::: {custom-style="名稱"} ... :::
                m_st = re.search(
                    r':::\s*\{\s*custom-style="([^"]+)"\s*\}\n?(.*?)\n?:::',
                    p_strip,
                    re.DOTALL,
                )
                if m_st:
                    style_name = m_st.group(1).strip()
                    body = m_st.group(2).strip()
                    DocxSerializer._render_paragraph_body(
                        doc=doc,
                        text=body,
                        base_dir=base_p,
                        style_name=style_name,
                    )
                    continue

                # 4. Normal paragraph (supports multiple inline images + <sup>/<sub>)
                DocxSerializer._render_paragraph_body(
                    doc=doc,
                    text=p_strip,
                    base_dir=base_p,
                    style_name=None,
                )

        doc.save(str(out_p))
        try:
            from src.scripts.docx_punctuation_processor import apply_punctuation_rules_to_docx
        except ImportError:
            from scripts.docx_punctuation_processor import apply_punctuation_rules_to_docx
        apply_punctuation_rules_to_docx(out_p)
        return out_p
