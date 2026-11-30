"""Read paragraph and character style names and lightweight formatting metadata from DOCX."""

from __future__ import annotations

import re
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Union
from src.utils.safe_xml import fromstring as safe_xml_fromstring


W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_FILTERED_DEFAULT_CHAR_STYLE_NAMES = frozenset({
    "Default Paragraph Font",
    "預設段落字型",
    "默认段落字体",
})
_PANDOC_TOK_RE = re.compile(r"^[A-Za-z0-9_]+Tok$")


def _word_value(element: Any, attribute: str = "val") -> Any:
    return element.get(f"{W_NS}{attribute}") if element is not None else None


def _is_toggle_enabled(element: Any) -> bool:
    if element is None:
        return False
    val = _word_value(element)
    return val not in ("0", "false", "off")


def _parse_outline_level(raw_outline: Any) -> Optional[int]:
    """Convert 0-indexed OOXML outlineLvl (0..8) to 1-indexed (1..9); >=9 maps to None."""
    if raw_outline is None:
        return None
    s = str(raw_outline).strip()
    if not s.isdigit():
        return None
    val = int(s)
    if 0 <= val <= 8:
        return val + 1
    return None


def read_docx_style_profiles(path: Union[str, Path]) -> List[Dict[str, Any]]:
    """Return paragraph style names and 1-indexed outline, size, and bold properties."""
    profiles: List[Dict[str, Any]] = []
    with zipfile.ZipFile(path, "r") as archive:
        if "word/styles.xml" not in archive.namelist():
            return profiles
        root = safe_xml_fromstring(archive.read("word/styles.xml"))
    for style in root.findall(f"{W_NS}style"):
        if _word_value(style, "type") != "paragraph":
            continue
        name = _word_value(style.find(f"{W_NS}name"))
        if not name:
            continue
        ppr = style.find(f"{W_NS}pPr")
        rpr = style.find(f"{W_NS}rPr")
        outline = _word_value(ppr.find(f"{W_NS}outlineLvl")) if ppr is not None else None
        # Word permits outline level in paragraph properties; tolerate older
        # templates that put it directly below style.
        if outline is None:
            outline = _word_value(style.find(f"{W_NS}outlineLvl"))
        size = _word_value(rpr.find(f"{W_NS}sz")) if rpr is not None else None
        bold_element = rpr.find(f"{W_NS}b") if rpr is not None else None
        profiles.append({
            "name": name,
            "outline_level": _parse_outline_level(outline),
            "font_size_pt": float(size) / 2.0 if size is not None and size.isdigit() else None,
            "bold": _is_toggle_enabled(bold_element),
        })
    return profiles


def read_docx_character_styles(docx_path: Union[str, Path]) -> List[Dict[str, Any]]:
    """Return character styles (`w:type='character'`) excluding Default Paragraph Font and Pandoc *Tok."""
    char_styles: List[Dict[str, Any]] = []
    with zipfile.ZipFile(docx_path, "r") as archive:
        if "word/styles.xml" not in archive.namelist():
            return char_styles
        root = safe_xml_fromstring(archive.read("word/styles.xml"))

    for style in root.findall(f"{W_NS}style"):
        if _word_value(style, "type") != "character":
            continue
        style_id = _word_value(style, "styleId")
        name = _word_value(style.find(f"{W_NS}name"))
        if not style_id or not name:
            continue
        if name in _FILTERED_DEFAULT_CHAR_STYLE_NAMES:
            continue
        if _PANDOC_TOK_RE.match(name) or _PANDOC_TOK_RE.match(style_id):
            continue

        rpr = style.find(f"{W_NS}rPr")
        italic_el = rpr.find(f"{W_NS}i") if rpr is not None else None
        vert_align_el = rpr.find(f"{W_NS}vertAlign") if rpr is not None else None
        vert_align_raw = _word_value(vert_align_el)
        vert_align = str(vert_align_raw) if vert_align_raw else None

        char_styles.append({
            "style_id": style_id,
            "name": name,
            "is_italic": _is_toggle_enabled(italic_el),
            "vert_align": vert_align,
        })
    return char_styles
