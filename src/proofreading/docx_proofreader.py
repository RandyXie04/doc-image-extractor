# -*- coding: utf-8 -*-
"""
OpenXML Two-Stage Lossless Proofreading Engine (`src/proofreading/docx_proofreader.py`)
======================================================================================
Deterministic offline `.docx` proofreader preserving `<w:rPr>` formatting,
`<m:oMath>` equations, `<w:drawing>` images, `<w:tbl>` cells, hyperlinks,
footnotes, and endnotes via `\uFFFC` hard barriers:

- Stage 1: Optional OpenCC `s2twp` full-document conversion across split `<w:r>`.
- Stage 2: Prefix-Trie longest-match-first scan emitting stable `coord_id`s
           and lazy-paginated context snapshots under `proofread_sessions/{id}/`.
- Stage 3: Strict right-to-left in-place `<w:t>` replacement delivering clean `.docx`.
"""

from __future__ import annotations

import copy
import difflib
import json
import re
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

import docx
from lxml import etree  # type: ignore[attr-defined]

from config import PATHS
from src.proofreading.dictionary_store import ActiveRule, get_opencc_s2twp
from src.utils.openxml_text import (
    BARRIER as _BARRIER,
    TextSegment as _TextSegment,
    W as _W,
    cleanup_run_if_empty as _cleanup_run_if_empty,
    collect_paragraph_segments as _collect_paragraph_segments,
    safe_xml_parser as _safe_xml_parser,
    set_t_text as _set_t_text,
)

_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
_PART_FILENAMES = {
    "/word/footnotes.xml": "footnote",
    "/word/endnotes.xml": "endnote",
}
_SKIP_NOTE_TYPES = frozenset({"separator", "continuationSeparator", "continuationNotice"})


def _validate_session_id(session_id: str) -> str:
    if not _SESSION_ID_RE.fullmatch(session_id):
        raise ValueError(f"無效的校對工作階段識別碼: {session_id!r}")
    return session_id


def _resolve_session_dir(session_id: str, sessions_root: Optional[Path] = None) -> Path:
    clean_id = _validate_session_id(session_id)
    root = (Path(sessions_root) if sessions_root is not None else PATHS.proofread_sessions_dir).resolve()
    session_dir = (root / clean_id).resolve()
    if not session_dir.is_relative_to(root):
        raise ValueError("工作階段路徑存取受限")
    return session_dir


def _sanitize_stem(filename: str) -> str:
    stem = Path(filename).stem.strip()
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", stem).strip(" ._")
    return cleaned or "document"


def _iter_part_paragraphs(root: Any, part_name: str) -> Iterator[Any]:
    """Yield `<w:p>` elements deterministically across body, tables, footnotes, and endnotes."""
    if part_name == "body":
        yield from root.iter(f"{_W}p")
        return

    note_tag = f"{_W}{part_name}"
    for note_el in root.findall(f".//{note_tag}"):
        note_type = note_el.get(f"{_W}type")
        if note_type in _SKIP_NOTE_TYPES:
            continue
        yield from note_el.iter(f"{_W}p")


def _replace_span_in_segments(
    segments: Sequence[_TextSegment],
    rep_start: int,
    rep_end: int,
    replacement_text: str,
) -> None:
    """
    Apply `[rep_start, rep_end) -> replacement_text` directly on `<w:t>` elements,
    preserving `<w:rPr>` styles and `<w:hyperlink>` containment.
    MUST be invoked strictly right-to-left (`rep_start` descending).
    """
    if rep_start == rep_end:
        if not replacement_text:
            return
        target_seg: Optional[_TextSegment] = None
        for seg in segments:
            if seg.start <= rep_start < seg.end:
                target_seg = seg
                break
            if seg.end == rep_start:
                target_seg = seg
        if target_seg is None:
            return
        ins_off = max(0, min(len(target_seg.text), rep_start - target_seg.start))
        new_txt = target_seg.text[:ins_off] + replacement_text + target_seg.text[ins_off:]
        target_seg.text = new_txt
        target_seg.end = target_seg.start + len(new_txt)
        _set_t_text(target_seg.t_el, new_txt)
        return

    overlapping = [seg for seg in segments if seg.end > rep_start and seg.start < rep_end]
    if not overlapping:
        return

    first_seg = overlapping[0]
    last_seg = overlapping[-1]

    if first_seg is last_seg:
        s_off = max(0, rep_start - first_seg.start)
        e_off = min(len(first_seg.text), rep_end - first_seg.start)
        new_txt = first_seg.text[:s_off] + replacement_text + first_seg.text[e_off:]
        first_seg.text = new_txt
        first_seg.end = first_seg.start + len(new_txt)
        _set_t_text(first_seg.t_el, new_txt)
        if not new_txt:
            _cleanup_run_if_empty(first_seg.r_el)
        return

    s_off = max(0, rep_start - first_seg.start)
    e_off = min(len(last_seg.text), rep_end - last_seg.start)

    new_first = first_seg.text[:s_off] + replacement_text
    first_seg.text = new_first
    first_seg.end = first_seg.start + len(new_first)
    _set_t_text(first_seg.t_el, new_first)
    if not new_first:
        _cleanup_run_if_empty(first_seg.r_el)

    for mid_seg in overlapping[1:-1]:
        mid_seg.text = ""
        mid_seg.end = mid_seg.start
        mid_seg.t_el.text = ""
        _cleanup_run_if_empty(mid_seg.r_el)

    new_last = last_seg.text[e_off:]
    last_seg.text = new_last
    last_seg.end = last_seg.start + len(new_last)
    _set_t_text(last_seg.t_el, new_last)
    if not new_last:
        _cleanup_run_if_empty(last_seg.r_el)


class _RevisionIdAllocator:
    """Global `w:id` allocator scanning all XML parts so Track Changes never collide."""

    def __init__(self, doc: Any) -> None:
        self._next_id = self._scan_max_revision_id(doc) + 1

    @staticmethod
    def _max_id_in_tree(root: Any) -> int:
        max_id = 0
        id_attr = f"{_W}id"
        for el in root.iter():
            raw = el.get(id_attr)
            if raw is None:
                continue
            try:
                val = int(raw)
            except (TypeError, ValueError):
                continue
            if val > max_id:
                max_id = val
        return max_id

    @classmethod
    def _scan_max_revision_id(cls, doc: Any) -> int:
        max_id = cls._max_id_in_tree(doc.part._element)
        parser = _safe_xml_parser()
        pkg = getattr(doc.part, "package", None)
        for part in pkg.parts if pkg is not None else ():
            if part is doc.part:
                continue
            partname = str(getattr(part, "partname", ""))
            content_type = str(getattr(part, "content_type", ""))
            if not (partname.endswith(".xml") or content_type.endswith("+xml")):
                continue
            blob = getattr(part, "blob", None)
            if not blob:
                continue
            try:
                part_root = etree.fromstring(blob, parser=parser)
            except etree.XMLSyntaxError:
                continue
            part_max = cls._max_id_in_tree(part_root)
            if part_max > max_id:
                max_id = part_max
        return max_id

    def next_id(self) -> int:
        rev_id = self._next_id
        self._next_id += 1
        return rev_id


def _clone_rpr(r_el: Any) -> Any:
    if r_el is None:
        return None
    rpr = r_el.find(f"{_W}rPr")
    return copy.deepcopy(rpr) if rpr is not None else None


def _make_del_element(
    rev_id: int,
    author: str,
    iso_date: str,
    deleted_slices: Sequence[Tuple[Any, str]],
) -> Any:
    del_el = etree.Element(f"{_W}del")
    del_el.set(f"{_W}id", str(rev_id))
    del_el.set(f"{_W}author", author)
    del_el.set(f"{_W}date", iso_date)

    for src_r_el, slice_text in deleted_slices:
        if not slice_text:
            continue
        r_node = etree.SubElement(del_el, f"{_W}r")
        rpr = _clone_rpr(src_r_el)
        if rpr is not None:
            r_node.append(rpr)
        del_text_el = etree.SubElement(r_node, f"{_W}delText")
        _set_t_text(del_text_el, slice_text)
    return del_el


def _make_ins_element(
    rev_id: int,
    author: str,
    iso_date: str,
    style_r_el: Any,
    replacement_text: str,
) -> Any:
    ins_el = etree.Element(f"{_W}ins")
    ins_el.set(f"{_W}id", str(rev_id))
    ins_el.set(f"{_W}author", author)
    ins_el.set(f"{_W}date", iso_date)

    r_node = etree.SubElement(ins_el, f"{_W}r")
    rpr = _clone_rpr(style_r_el)
    if rpr is not None:
        r_node.append(rpr)
    t_el = etree.SubElement(r_node, f"{_W}t")
    _set_t_text(t_el, replacement_text)
    return ins_el


def _insert_after(anchor_el: Any, nodes: Sequence[Any]) -> None:
    parent = anchor_el.getparent()
    if parent is None:
        return
    pos = parent.index(anchor_el) + 1
    for node in nodes:
        if node is not None:
            parent.insert(pos, node)
            pos += 1


def _build_trailing_run(style_r_el: Any, suffix: str, trailing_nodes: Sequence[Any]) -> Any:
    if not suffix and not trailing_nodes:
        return None
    trailing_r = etree.Element(f"{_W}r")
    rpr = _clone_rpr(style_r_el)
    if rpr is not None:
        trailing_r.append(rpr)
    if suffix:
        t_el = etree.SubElement(trailing_r, f"{_W}t")
        _set_t_text(t_el, suffix)
    for node in trailing_nodes:
        trailing_r.append(node)
    return trailing_r


def _replace_segment_slice_tracked(
    seg: _TextSegment,
    s_off: int,
    e_off: int,
    *,
    replacement_text: Optional[str],
    allocator: _RevisionIdAllocator,
    author_name: str,
    iso_date: str,
) -> None:
    """Replace `[s_off, e_off)` inside a single `<w:t>` segment with `<w:del>` (+ optional `<w:ins>`)."""
    r_el = seg.r_el
    prefix = seg.text[:s_off]
    deleted = seg.text[s_off:e_off]
    suffix = seg.text[e_off:]

    r_children = list(r_el)
    t_idx = r_children.index(seg.t_el)
    trailing_nodes = r_children[t_idx + 1 :]

    seg.text = prefix
    seg.end = seg.start + len(prefix)
    _set_t_text(seg.t_el, prefix)

    del_el = _make_del_element(allocator.next_id(), author_name, iso_date, [(r_el, deleted)])
    ins_el = (
        _make_ins_element(allocator.next_id(), author_name, iso_date, r_el, replacement_text)
        if replacement_text
        else None
    )
    trailing_r = _build_trailing_run(r_el, suffix, trailing_nodes)
    _insert_after(r_el, [del_el, ins_el, trailing_r])

    if not prefix:
        _cleanup_run_if_empty(r_el)


def _replace_span_with_track_changes(
    segments: Sequence[_TextSegment],
    rep_start: int,
    rep_end: int,
    replacement_text: str,
    allocator: _RevisionIdAllocator,
    author_name: str,
    iso_date: str,
) -> bool:
    """
    Wrap `[rep_start, rep_end) -> replacement_text` as `<w:del>` + `<w:ins>`.
    MUST be invoked strictly right-to-left (`rep_start` descending).
    """
    if rep_start == rep_end:
        if not replacement_text:
            return False
        target_seg: Optional[_TextSegment] = None
        for seg in segments:
            if seg.start <= rep_start <= seg.end:
                target_seg = seg
                if seg.start <= rep_start < seg.end:
                    break
        if target_seg is None:
            return False
        ins_el = _make_ins_element(
            allocator.next_id(),
            author_name,
            iso_date,
            target_seg.r_el,
            replacement_text,
        )
        _insert_after(target_seg.r_el, [ins_el])
        return True

    overlapping = [seg for seg in segments if seg.end > rep_start and seg.start < rep_end]
    if not overlapping:
        return False

    first_seg = overlapping[0]
    last_seg = overlapping[-1]

    if first_seg is last_seg:
        s_off = max(0, rep_start - first_seg.start)
        e_off = min(len(first_seg.text), rep_end - first_seg.start)
        deleted = first_seg.text[s_off:e_off]
        if not deleted or deleted == replacement_text:
            return False
        _replace_segment_slice_tracked(
            first_seg,
            s_off,
            e_off,
            replacement_text=replacement_text or None,
            allocator=allocator,
            author_name=author_name,
            iso_date=iso_date,
        )
        return True

    s_off = max(0, rep_start - first_seg.start)
    e_off = min(len(last_seg.text), rep_end - last_seg.start)
    raw_slices: List[Tuple[_TextSegment, str]] = [(first_seg, first_seg.text[s_off:])]
    for mid_seg in overlapping[1:-1]:
        raw_slices.append((mid_seg, mid_seg.text))
    raw_slices.append((last_seg, last_seg.text[:e_off]))

    deleted_slices = [(seg.r_el, txt) for seg, txt in raw_slices if txt]
    if not deleted_slices:
        return False
    full_deleted = "".join(txt for _, txt in deleted_slices)
    if full_deleted == replacement_text:
        return False

    # Case B: multiple <w:t> inside a single <w:r>
    if first_seg.r_el is last_seg.r_el:
        r_el = first_seg.r_el
        prefix = first_seg.text[:s_off]
        suffix = last_seg.text[e_off:]
        r_children = list(r_el)
        trailing_nodes = r_children[r_children.index(last_seg.t_el) + 1 :]

        first_seg.text = prefix
        first_seg.end = first_seg.start + len(prefix)
        _set_t_text(first_seg.t_el, prefix)
        for seg, _ in raw_slices[1:]:
            seg.text = ""
            seg.end = seg.start
            seg.t_el.text = ""

        del_el = _make_del_element(allocator.next_id(), author_name, iso_date, deleted_slices)
        ins_el = (
            _make_ins_element(allocator.next_id(), author_name, iso_date, r_el, replacement_text)
            if replacement_text
            else None
        )
        trailing_r = _build_trailing_run(r_el, suffix, trailing_nodes)
        _insert_after(r_el, [del_el, ins_el, trailing_r])
        _cleanup_run_if_empty(r_el)
        return True

    # Case D: cross-container match (e.g. <w:p> and <w:hyperlink>) -> keep containers intact
    parents = {seg.r_el.getparent() for seg in overlapping}
    if len(parents) > 1 or None in parents:
        # Process from right to left so per-parent indices stay valid
        for idx in range(len(overlapping) - 1, -1, -1):
            seg = overlapping[idx]
            seg_s = s_off if idx == 0 else 0
            seg_e = e_off if idx == len(overlapping) - 1 else len(seg.text)
            if seg_s >= seg_e:
                continue
            _replace_segment_slice_tracked(
                seg,
                seg_s,
                seg_e,
                replacement_text=(replacement_text or None) if idx == 0 else None,
                allocator=allocator,
                author_name=author_name,
                iso_date=iso_date,
            )
        return True

    # Case C: multiple <w:r> sharing the same parent container (<w:p> or <w:hyperlink>)
    new_first = first_seg.text[:s_off]
    first_seg.text = new_first
    first_seg.end = first_seg.start + len(new_first)
    _set_t_text(first_seg.t_el, new_first)

    del_el = _make_del_element(allocator.next_id(), author_name, iso_date, deleted_slices)
    ins_el = (
        _make_ins_element(allocator.next_id(), author_name, iso_date, first_seg.r_el, replacement_text)
        if replacement_text
        else None
    )
    _insert_after(first_seg.r_el, [del_el, ins_el])

    for mid_seg in overlapping[1:-1]:
        mid_seg.text = ""
        mid_seg.end = mid_seg.start
        mid_seg.t_el.text = ""
        _cleanup_run_if_empty(mid_seg.r_el)

    new_last = last_seg.text[e_off:]
    last_seg.text = new_last
    last_seg.end = last_seg.start + len(new_last)
    _set_t_text(last_seg.t_el, new_last)
    if not new_last:
        _cleanup_run_if_empty(last_seg.r_el)

    if not new_first:
        _cleanup_run_if_empty(first_seg.r_el)
    return True


def _apply_opencc_to_paragraph(p_el: Any, converter: Any) -> int:
    """Convert contiguous barrier-separated chunks with OpenCC s2twp across split runs."""
    vtext, segments = _collect_paragraph_segments(p_el)
    if not vtext or not segments:
        return 0

    edits: List[Tuple[int, int, str]] = []
    idx = 0
    n = len(vtext)

    while idx < n:
        if vtext[idx] == _BARRIER:
            idx += 1
            continue
        end = idx
        while end < n and vtext[end] != _BARRIER:
            end += 1

        chunk = vtext[idx:end]
        converted = str(converter.convert(chunk))
        if converted != chunk:
            matcher = difflib.SequenceMatcher(None, chunk, converted, autojunk=False)
            for tag, i1, i2, j1, j2 in matcher.get_opcodes():
                if tag != "equal":
                    edits.append((idx + i1, idx + i2, converted[j1:j2]))
        idx = end

    if not edits:
        return 0

    edits.sort(key=lambda item: (item[0], item[1]), reverse=True)
    for rep_start, rep_end, rep_text in edits:
        _replace_span_in_segments(segments, rep_start, rep_end, rep_text)
    return len(edits)


def _apply_opencc_to_docx(docx_path: Path) -> int:
    """Run Stage 1 OpenCC s2twp conversion across document, footnotes, and endnotes."""
    converter = get_opencc_s2twp()
    doc = docx.Document(str(docx_path))
    total_changes = 0
    parts_modified = False

    for p_el in _iter_part_paragraphs(doc.part._element, "body"):
        total_changes += _apply_opencc_to_paragraph(p_el, converter)
    if total_changes > 0:
        parts_modified = True

    parser = _safe_xml_parser()
    pkg = getattr(doc.part, "package", None)
    for part in pkg.parts if pkg is not None else ():
        part_name = _PART_FILENAMES.get(str(getattr(part, "partname", "")))
        if not part_name:
            continue
        blob = getattr(part, "blob", None)
        if not blob:
            continue
        part_root = etree.fromstring(blob, parser=parser)
        part_changes = 0
        for p_el in _iter_part_paragraphs(part_root, part_name):
            part_changes += _apply_opencc_to_paragraph(p_el, converter)
        if part_changes > 0:
            part._blob = etree.tostring(
                part_root,
                encoding="utf-8",
                xml_declaration=True,
                standalone=True,
            )
            total_changes += part_changes
            parts_modified = True

    if parts_modified:
        doc.save(str(docx_path))
    return total_changes


def _build_trie(keys: Iterable[str]) -> Dict[str, Any]:
    root: Dict[str, Any] = {}
    for key in keys:
        if not key or _BARRIER in key:
            continue
        node = root
        for ch in key:
            node = node.setdefault(ch, {})
        node[""] = key
    return root


def _scan_paragraph_with_trie(
    part_name: str,
    para_idx: int,
    vtext: str,
    trie: Dict[str, Any],
) -> List[Dict[str, Any]]:
    hits: List[Dict[str, Any]] = []
    pos = 0
    n = len(vtext)

    while pos < n:
        if vtext[pos] == _BARRIER:
            pos += 1
            continue

        node: Dict[str, Any] = trie
        cur = pos
        best_key: Optional[str] = None
        best_end = pos

        while cur < n:
            ch = vtext[cur]
            if ch not in node:
                break
            node = node[ch]
            cur += 1
            if "" in node:
                best_key = str(node[""])
                best_end = cur

        if best_key is not None:
            ctx_before = vtext[max(0, pos - 24) : pos].replace(_BARRIER, " ")
            ctx_after = vtext[best_end : min(n, best_end + 24)].replace(_BARRIER, " ")
            hits.append(
                {
                    "coord_id": f"{part_name}:{para_idx}:{pos}:{best_end}",
                    "part": part_name,
                    "para_idx": para_idx,
                    "start": pos,
                    "end": best_end,
                    "matched_text": best_key,
                    "context_before": ctx_before,
                    "context_after": ctx_after,
                }
            )
            pos = best_end
        else:
            pos += 1

    return hits


def _serialize_rule_group(rule: ActiveRule, count: int) -> Dict[str, Any]:
    return {
        "group_key": rule.match_key,
        "source_display": rule.source_display,
        "target_term": rule.target_term,
        "action_type": rule.action_type,
        "category_id": rule.category_id,
        "category_name": rule.category_name,
        "count": count,
        "has_conflict": rule.has_conflict,
        "candidates": [
            {
                "category_id": c.category_id,
                "category_name": c.category_name,
                "priority": c.priority,
                "source_term": c.source_term,
                "target_term": c.target_term,
                "action_type": c.action_type,
                "note": c.note,
            }
            for c in rule.candidates
        ],
    }


def scan_docx_to_session(
    source_docx: Path,
    orig_filename: str,
    rules: Dict[str, ActiveRule],
    *,
    opencc_enabled: bool,
    sessions_root: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Create a proofreading session:
    1. Copy `.docx` to `session_dir/base.docx` and optionally run OpenCC `s2twp`.
    2. Scan body, tables, footnotes, and endnotes using longest-match-first Trie.
    3. Persist `snapshot.json` and return lightweight aggregated term groups.
    """
    if not source_docx.exists():
        raise FileNotFoundError(f"找不到待校對 Word 檔案: {source_docx}")

    root = Path(sessions_root) if sessions_root is not None else PATHS.proofread_sessions_dir
    session_id = uuid.uuid4().hex
    session_dir = root / session_id
    session_dir.mkdir(parents=True, exist_ok=True)

    base_docx = session_dir / "base.docx"
    shutil.copy2(source_docx, base_docx)

    opencc_changes = _apply_opencc_to_docx(base_docx) if opencc_enabled else 0

    trie = _build_trie(rules.keys())
    occurrences_by_group: Dict[str, List[Dict[str, Any]]] = {}

    if trie:
        doc = docx.Document(str(base_docx))
        for para_idx, p_el in enumerate(_iter_part_paragraphs(doc.part._element, "body")):
            vtext, _ = _collect_paragraph_segments(p_el)
            if not vtext:
                continue
            for hit in _scan_paragraph_with_trie("body", para_idx, vtext, trie):
                occurrences_by_group.setdefault(str(hit["matched_text"]), []).append(hit)

        parser = _safe_xml_parser()
        pkg = getattr(doc.part, "package", None)
        for part in pkg.parts if pkg is not None else ():
            part_name = _PART_FILENAMES.get(str(getattr(part, "partname", "")))
            if not part_name:
                continue
            blob = getattr(part, "blob", None)
            if not blob:
                continue
            part_root = etree.fromstring(blob, parser=parser)
            for para_idx, p_el in enumerate(_iter_part_paragraphs(part_root, part_name)):
                vtext, _ = _collect_paragraph_segments(p_el)
                if not vtext:
                    continue
                for hit in _scan_paragraph_with_trie(part_name, para_idx, vtext, trie):
                    occurrences_by_group.setdefault(str(hit["matched_text"]), []).append(hit)

    action_order = {"replace_and_flag": 0, "replace": 1, "flag_review": 2}
    groups_list = [
        _serialize_rule_group(rules[gkey], len(occs))
        for gkey, occs in occurrences_by_group.items()
        if gkey in rules and occs
    ]
    groups_list.sort(
        key=lambda g: (
            0 if g["has_conflict"] else 1,
            action_order.get(str(g["action_type"]), 9),
            -int(g["count"]),
            str(g["group_key"]),
        )
    )

    total_hits = sum(int(g["count"]) for g in groups_list)
    snapshot = {
        "session_id": session_id,
        "orig_filename": orig_filename,
        "safe_stem": _sanitize_stem(orig_filename),
        "opencc_enabled": opencc_enabled,
        "opencc_changes": opencc_changes,
        "groups": {g["group_key"]: g for g in groups_list},
        "occurrences_by_group": occurrences_by_group,
    }
    (session_dir / "snapshot.json").write_text(
        json.dumps(snapshot, ensure_ascii=False),
        encoding="utf-8",
    )

    return {
        "session_id": session_id,
        "filename": orig_filename,
        "opencc_enabled": opencc_enabled,
        "opencc_changes": opencc_changes,
        "total_groups": len(groups_list),
        "total_occurrences": total_hits,
        "groups": groups_list,
    }


def _load_snapshot(session_id: str, sessions_root: Optional[Path] = None) -> Tuple[Path, Dict[str, Any]]:
    session_dir = _resolve_session_dir(session_id, sessions_root=sessions_root)
    snapshot_path = session_dir / "snapshot.json"
    if not snapshot_path.exists():
        raise FileNotFoundError("校對工作階段已過期或不存在，請重新上傳或掃描文件。")
    data = json.loads(snapshot_path.read_text(encoding="utf-8"))
    return session_dir, data


def get_session_occurrences(
    session_id: str,
    group_key: str,
    *,
    offset: int = 0,
    limit: int = 50,
    sessions_root: Optional[Path] = None,
) -> Dict[str, Any]:
    """Return paginated occurrence details for one matched term group."""
    _, snapshot = _load_snapshot(session_id, sessions_root=sessions_root)
    all_occs: List[Dict[str, Any]] = snapshot.get("occurrences_by_group", {}).get(group_key, [])
    safe_offset = max(0, int(offset))
    safe_limit = max(1, min(int(limit), 200))
    page_items = all_occs[safe_offset : safe_offset + safe_limit]
    return {
        "session_id": session_id,
        "group_key": group_key,
        "total": len(all_occs),
        "offset": safe_offset,
        "limit": safe_limit,
        "has_more": (safe_offset + len(page_items)) < len(all_occs),
        "items": page_items,
    }


def export_session_docx(
    session_id: str,
    *,
    excluded_group_keys: Sequence[str] = (),
    excluded_occurrence_ids: Sequence[str] = (),
    conflict_resolutions: Optional[Dict[str, str]] = None,
    write_flag_marker: bool = True,
    enable_track_changes: bool = False,
    author_name: str = "校對系統",
    sessions_root: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Stage 3: Apply accepted dictionary rules strictly right-to-left on a copy
    of `base.docx` and emit either a clean `.docx` (P1) or a Word native
    `<w:del>`/`<w:ins>` Track Changes `.docx` (P2).
    """
    session_dir, snapshot = _load_snapshot(session_id, sessions_root=sessions_root)
    base_docx = session_dir / "base.docx"
    if not base_docx.exists():
        raise FileNotFoundError("校對基準 Word 檔案已遺失或逾期清理，請重新掃描。")

    safe_stem = str(snapshot.get("safe_stem") or "document")
    out_filename = f"{safe_stem}_proofread.docx"
    out_path = session_dir / out_filename
    shutil.copy2(base_docx, out_path)

    excluded_groups = set(excluded_group_keys)
    excluded_coords = set(excluded_occurrence_ids)
    resolutions = conflict_resolutions or {}

    groups_meta: Dict[str, Dict[str, Any]] = snapshot.get("groups", {})
    occ_map: Dict[str, List[Dict[str, Any]]] = snapshot.get("occurrences_by_group", {})

    # Bucket active edits per (part_name, para_idx)
    edits_by_para: Dict[Tuple[str, int], List[Tuple[int, int, str, str]]] = {}
    applied_count = 0
    flagged_count = 0

    for gkey, group in groups_meta.items():
        if gkey in excluded_groups:
            continue
        action_type = str(group.get("action_type", "replace"))
        chosen_target = str(group.get("target_term", ""))
        if gkey in resolutions:
            requested = str(resolutions[gkey])
            valid_targets = {str(c["target_term"]) for c in group.get("candidates", [])}
            if valid_targets and requested not in valid_targets:
                raise ValueError(f"無效的衝突裁決目標詞 {requested!r}（詞條：{gkey}）")
            chosen_target = requested

        if action_type == "flag_review":
            if not write_flag_marker:
                continue
            replacement_text = f"▼{chosen_target}"
        elif action_type == "replace_and_flag":
            replacement_text = f"▼{chosen_target}" if write_flag_marker else chosen_target
        else:
            replacement_text = chosen_target

        for occ in occ_map.get(gkey, []):
            coord_id = str(occ["coord_id"])
            if coord_id in excluded_coords:
                continue
            key = (str(occ["part"]), int(occ["para_idx"]))
            edits_by_para.setdefault(key, []).append(
                (int(occ["start"]), int(occ["end"]), replacement_text, action_type)
            )

    if edits_by_para:
        doc = docx.Document(str(out_path))
        parts_modified = False
        allocator = _RevisionIdAllocator(doc) if enable_track_changes else None
        iso_date = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if enable_track_changes else ""
        clean_author = (author_name or "").strip() or "校對系統"

        def _apply_para_edits(p_el: Any, para_edits: List[Tuple[int, int, str, str]]) -> bool:
            nonlocal applied_count, flagged_count
            _, segments = _collect_paragraph_segments(p_el)
            para_edits.sort(key=lambda item: (item[0], item[1]), reverse=True)
            touched = False
            for rep_start, rep_end, rep_text, act in para_edits:
                if enable_track_changes and allocator is not None:
                    changed = _replace_span_with_track_changes(
                        segments,
                        rep_start,
                        rep_end,
                        rep_text,
                        allocator,
                        clean_author,
                        iso_date,
                    )
                    if not changed:
                        continue
                else:
                    _replace_span_in_segments(segments, rep_start, rep_end, rep_text)
                applied_count += 1
                if act in ("flag_review", "replace_and_flag"):
                    flagged_count += 1
                touched = True
            return touched

        for para_idx, p_el in enumerate(_iter_part_paragraphs(doc.part._element, "body")):
            para_edits = edits_by_para.get(("body", para_idx))
            if not para_edits:
                continue
            if _apply_para_edits(p_el, para_edits):
                parts_modified = True

        parser = _safe_xml_parser()
        pkg = getattr(doc.part, "package", None)
        for part in pkg.parts if pkg is not None else ():
            part_name = _PART_FILENAMES.get(str(getattr(part, "partname", "")))
            if not part_name:
                continue
            blob = getattr(part, "blob", None)
            if not blob:
                continue
            part_root = etree.fromstring(blob, parser=parser)
            part_touched = False
            for para_idx, p_el in enumerate(_iter_part_paragraphs(part_root, part_name)):
                para_edits = edits_by_para.get((part_name, para_idx))
                if not para_edits:
                    continue
                if _apply_para_edits(p_el, para_edits):
                    part_touched = True
            if part_touched:
                part._blob = etree.tostring(
                    part_root,
                    encoding="utf-8",
                    xml_declaration=True,
                    standalone=True,
                )
                parts_modified = True

        if parts_modified:
            doc.save(str(out_path))

    return {
        "session_id": session_id,
        "filename": out_filename,
        "output_path": out_path,
        "applied_count": applied_count,
        "flagged_count": flagged_count,
        "track_changes_enabled": bool(enable_track_changes),
    }


def resolve_session_download_path(session_id: str, sessions_root: Optional[Path] = None) -> Tuple[Path, str]:
    """Safely locate the exported `_proofread.docx` inside an active session folder."""
    session_dir, snapshot = _load_snapshot(session_id, sessions_root=sessions_root)
    safe_stem = str(snapshot.get("safe_stem") or "document")
    expected = (session_dir / f"{safe_stem}_proofread.docx").resolve()
    if not expected.is_relative_to(session_dir.resolve()) or not expected.exists():
        raise FileNotFoundError("尚未產生校對後 Word，或檔案已被過期清理。")
    return expected, expected.name
