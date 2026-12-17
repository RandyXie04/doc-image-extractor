# -*- coding: utf-8 -*-
"""
Shared OpenXML Text Segment & Barrier Utilities (`src/utils/openxml_text.py`)
=============================================================================
Extracts virtual paragraph text and `<w:t>` run-segment maps from OpenXML
elements (`<w:p>`) while emitting hard `\\uFFFC` object-replacement barriers
across equations (`<m:oMath>`), drawings (`<w:drawing>`), footnotes, tabs,
breaks, and field characters.

Used by deterministic OpenXML consumers without coupling proofreading to
script-level punctuation postprocessors.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, List, Tuple

from lxml import etree  # type: ignore[attr-defined]

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
W = f"{{{W_NS}}}"
M_NS = "http://schemas.openxmlformats.org/officeDocument/2006/math"
M = f"{{{M_NS}}}"
XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"

BARRIER = "\uFFFC"

SKIP_META_TAGS = frozenset(
    {
        f"{W}pPr",
        f"{W}bookmarkStart",
        f"{W}bookmarkEnd",
        f"{W}proofErr",
        f"{W}permStart",
        f"{W}permEnd",
        f"{W}moveFromRangeStart",
        f"{W}moveFromRangeEnd",
        f"{W}moveToRangeStart",
        f"{W}moveToRangeEnd",
        f"{W}customXmlInsRangeStart",
        f"{W}customXmlInsRangeEnd",
        f"{W}customXmlDelRangeStart",
        f"{W}customXmlDelRangeEnd",
    }
)

INLINE_WRAPPER_TAGS = frozenset(
    {
        f"{W}ins",
        f"{W}smartTag",
        f"{W}sdtContent",
        f"{W}sdt",
    }
)


@dataclass
class TextSegment:
    """Mapping from a virtual paragraph string slice `[start, end)` to an OpenXML `<w:t>` node."""

    start: int
    end: int
    text: str
    t_el: Any
    r_el: Any
    hyperlink_el: Any = None


def safe_xml_parser() -> etree.XMLParser:
    """Return an XXE-safe lxml parser preserving exact whitespace."""
    return etree.XMLParser(resolve_entities=False, no_network=True, remove_blank_text=False)


def set_t_text(t_el: Any, text: str) -> None:
    """Write text onto `<w:t>` and manage `xml:space='preserve'` cleanly."""
    t_el.text = text
    if text[:1].isspace() or text[-1:].isspace():
        t_el.set(XML_SPACE, "preserve")
    elif XML_SPACE in t_el.attrib:
        del t_el.attrib[XML_SPACE]


def cleanup_run_if_empty(r_el: Any) -> None:
    """Remove empty `<w:t>` nodes and prune `<w:r>` only when no inline payloads remain."""
    for t_el in list(r_el.findall(f"{W}t")):
        if not t_el.text:
            r_el.remove(t_el)
    has_content = any(
        isinstance(c.tag, str) and c.tag != f"{W}rPr"
        for c in r_el
    )
    if not has_content:
        parent = r_el.getparent()
        if parent is not None:
            parent.remove(r_el)


def collect_paragraph_segments(p_el: Any) -> Tuple[str, List[TextSegment]]:
    """
    Collect virtual paragraph text and `<w:t>` segment map.
    All non-`<w:t>` inline nodes (`<m:oMath>`, drawing, footnoteReference, tab,
    br, fldChar, etc.) emit a hard `\\uFFFC` barrier.
    """
    buf: List[str] = []
    segments: List[TextSegment] = []
    vpos = 0

    def _walk(container: Any, hyperlink_el: Any = None) -> None:
        nonlocal vpos
        for el in container:
            if not isinstance(el.tag, str):
                continue
            tag = el.tag
            if tag in SKIP_META_TAGS:
                continue
            if tag == f"{M}oMath" or tag == f"{M}oMathPara":
                buf.append(BARRIER)
                vpos += 1
                continue
            if tag == f"{W}hyperlink":
                _walk(el, hyperlink_el=el)
                continue
            if tag in INLINE_WRAPPER_TAGS:
                if tag == f"{W}sdt":
                    sdt_content = el.find(f"{W}sdtContent")
                    if sdt_content is not None:
                        _walk(sdt_content, hyperlink_el=hyperlink_el)
                else:
                    _walk(el, hyperlink_el=hyperlink_el)
                continue
            if tag == f"{W}r":
                for r_child in el:
                    if not isinstance(r_child.tag, str):
                        continue
                    ctag = r_child.tag
                    if ctag == f"{W}rPr" or ctag == f"{W}lastRenderedPageBreak":
                        continue
                    if ctag == f"{W}t":
                        txt = r_child.text or ""
                        if txt:
                            seg = TextSegment(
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
                        buf.append(BARRIER)
                        vpos += 1
                continue
            buf.append(BARRIER)
            vpos += 1

    _walk(p_el, hyperlink_el=None)
    return "".join(buf), segments
