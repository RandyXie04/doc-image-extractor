# -*- coding: utf-8 -*-
"""
Vector Book AST Dataclasses (`src/extraction/book_ast.py`)
============================================================
Pure structural AST dataclasses (`ParagraphUnit`, `SectionUnit`, `BookAST`, `SectionAdapter`)
produced by `src/scripts/book_layout_extractor.py` (`extract_book_vector_ast` / `build_book_ast`).
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional


@dataclass
class ParagraphUnit:
    """Represents a fine-grained paragraph with optional PDF geometric coordinates."""

    para_id: str
    raw_text: str
    processed_text: str = ""
    page_num: int = 0
    bbox: Optional[List[float]] = None  # [x0, y0, x1, y1]
    font_name: str = ""
    font_size: float = 0.0
    custom_style: str = ""
    injected_badge: Optional[str] = None
    is_deleted: bool = False
    caption_text: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> ParagraphUnit:
        return cls(
            para_id=data.get("para_id", ""),
            raw_text=data.get("raw_text", ""),
            processed_text=data.get("processed_text", ""),
            page_num=data.get("page_num", 0),
            bbox=data.get("bbox"),
            font_name=data.get("font_name", ""),
            font_size=data.get("font_size", 0.0),
            custom_style=data.get("custom_style", ""),
            injected_badge=data.get("injected_badge"),
            is_deleted=data.get("is_deleted", False),
            caption_text=data.get("caption_text", ""),
        )


@dataclass
class SectionUnit:
    """Represents an isolated chunk/chapter/unit of a book in the AST."""

    section_id: str
    title: str
    level: int = 2
    raw_content: str = ""
    processed_content: str = ""
    paragraphs: List[ParagraphUnit] = field(default_factory=list)
    metadata: Dict[str, Any] = field(default_factory=dict)

    @property
    def effective_content(self) -> str:
        """Returns rendered content from paragraphs if populated, else processed_content or raw_content."""
        if self.paragraphs:
            chunks: List[str] = []
            for p in self.paragraphs:
                if p.is_deleted:
                    continue
                txt = p.processed_text if p.processed_text.strip() else p.raw_text
                if p.injected_badge and not txt.startswith(p.injected_badge):
                    txt = f"{p.injected_badge}{txt}"
                if p.custom_style and p.custom_style != "Normal" and "custom-style=" not in txt:
                    txt = f'::: {{custom-style="{p.custom_style}"}}\n{txt}\n:::'
                if txt.strip():
                    chunks.append(txt.strip())
            return "\n\n".join(chunks)

        return self.processed_content if self.processed_content.strip() else self.raw_content

    def set_markdown_override(self, md_text: str) -> None:
        """
        Synchronizes processed_content and re-parses md_text into self.paragraphs
        (preserving page_num/bbox/font metadata where possible) so effective_content
        remains single-source-of-truth via self.paragraphs and never shadows overrides.
        """
        self.processed_content = md_text
        stripped = md_text.strip()
        if not stripped:
            self.paragraphs = []
            return

        old_paras = list(self.paragraphs)
        old_by_norm: Dict[str, ParagraphUnit] = {}
        for op in old_paras:
            key = re.sub(r"\s+", "", op.raw_text)
            if key and key not in old_by_norm:
                old_by_norm[key] = op

        parsed_blocks = self._parse_markdown_blocks(stripped)
        new_paragraphs: List[ParagraphUnit] = []
        for idx, (style_name, body_text) in enumerate(parsed_blocks, 1):
            norm_key = re.sub(r"\s+", "", body_text)
            matched = old_by_norm.get(norm_key)
            if matched is None and (idx - 1) < len(old_paras):
                matched = old_paras[idx - 1]

            p_id = f"{self.section_id}_p{idx:03d}"
            if matched is not None:
                new_paragraphs.append(
                    ParagraphUnit(
                        para_id=p_id,
                        raw_text=matched.raw_text,
                        processed_text=body_text,
                        page_num=matched.page_num,
                        bbox=list(matched.bbox) if matched.bbox is not None else None,
                        font_name=matched.font_name,
                        font_size=matched.font_size,
                        custom_style=style_name,
                        injected_badge=None,
                        is_deleted=False,
                        caption_text=matched.caption_text,
                    )
                )
            else:
                new_paragraphs.append(
                    ParagraphUnit(
                        para_id=p_id,
                        raw_text=body_text,
                        processed_text=body_text,
                        custom_style=style_name,
                    )
                )

        self.paragraphs = new_paragraphs

    @staticmethod
    def _parse_markdown_blocks(md_text: str) -> List[tuple[str, str]]:
        """Parses markdown text (including Pandoc ::: {custom-style="..."} fences) into (style, text) blocks."""
        blocks: List[tuple[str, str]] = []
        fence_open_re = re.compile(r'^:::\s*\{\s*custom-style="([^"]+)"\s*\}\s*$')
        fence_close_re = re.compile(r"^:::\s*$")

        lines = md_text.splitlines()
        in_fence = False
        current_style = ""
        buf: List[str] = []

        def flush_buf(style: str) -> None:
            joined = "\n".join(buf).strip()
            buf.clear()
            if not joined:
                return
            for part in re.split(r"\n\s*\n", joined):
                part_s = part.strip()
                if part_s:
                    blocks.append((style, part_s))

        for line in lines:
            if not in_fence:
                m_open = fence_open_re.match(line.strip())
                if m_open:
                    flush_buf("")
                    in_fence = True
                    current_style = m_open.group(1).strip()
                    continue
                if not line.strip():
                    flush_buf("")
                else:
                    buf.append(line)
            else:
                if fence_close_re.match(line.strip()):
                    flush_buf(current_style)
                    in_fence = False
                    current_style = ""
                else:
                    buf.append(line)

        flush_buf(current_style if in_fence else "")
        return blocks

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["paragraphs"] = [p.to_dict() if isinstance(p, ParagraphUnit) else p for p in self.paragraphs]
        return d

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> SectionUnit:
        paras = [ParagraphUnit.from_dict(p) if isinstance(p, dict) else p for p in data.get("paragraphs", [])]
        return cls(
            section_id=data.get("section_id", ""),
            title=data.get("title", ""),
            level=data.get("level", 2),
            raw_content=data.get("raw_content", ""),
            processed_content=data.get("processed_content", ""),
            paragraphs=paras,
            metadata=dict(data.get("metadata", {})),
        )


@dataclass
class BookAST:
    """Represents the complete structured in-memory AST of a book."""

    sections: List[SectionUnit]
    image_blocks: List[Dict[str, Any]] = field(default_factory=list)
    audit_data: Dict[str, Any] = field(default_factory=dict)
    pdf_name: str = ""
    total_pages: int = 0
    doc_profile: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "pdf_name": self.pdf_name,
            "total_pages": self.total_pages,
            "doc_profile": self.doc_profile,
            "sections": [s.to_dict() for s in self.sections],
            "image_blocks": self.image_blocks,
            "audit_data": self.audit_data,
        }


class SectionAdapter:
    """Adapts a BookAST to existing consumers expecting List[SectionUnit]."""

    @staticmethod
    def to_sections(ast: Optional[BookAST]) -> List[SectionUnit]:
        if ast is None:
            return []
        return ast.sections
