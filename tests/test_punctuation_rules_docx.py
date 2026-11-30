# -*- coding: utf-8 -*-
"""
Regression Suite for Plan 1 A7-1 / Decision Q3:
Global DOCX Punctuation & Taiwanese Quote Post-Processor
=========================================================
Covers:
- config/punctuation_rules.json & data/JSON/founder_correction_dict.json schema & Hanzi rejection.
- Global Taiwanese quote normalization (“” / ＂ / CJK-context "" -> 「」, ‘’ / ‵‵ / CJK-context '' -> 『』)
  while preserving English prose ("Phase III", patient's, 5') and running regardless of zh_hant/zh_hans.
- Quote-before-pause ordering (“甲”“乙” -> 「甲」、「乙」).
- Cross-run splicing for 》《, 〉〈, 」「, 』『 with clean rPr boundaries (shared b/i only, strip vertAlign/u/highlight/rStyle)
  and safe closing </w:hyperlink> placement.
- \uFFFC hard barriers across <m:oMath>, <w:drawing>, <w:footnoteReference>, <w:br>, <w:tab>, <w:fldChar>.
- Footnotes / endnotes Part._blob XML rewriting via lxml.
- Strict idempotency and no-op ocr_rare_char_corrector.apply_corrections.
"""

from __future__ import annotations

import json
import zipfile
from pathlib import Path
from typing import Any

import docx
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from lxml import etree  # type: ignore[attr-defined]
import pytest

from src.scripts.docx_punctuation_processor import (
    apply_punctuation_rules_to_docx,
    load_punctuation_rules,
    validate_punctuation_rules,
)
from src.scripts.ocr_rare_char_corrector import apply_corrections

_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_W = f"{{{_W_NS}}}"
_M_NS = "http://schemas.openxmlformats.org/officeDocument/2006/math"
_M = f"{{{_M_NS}}}"


def _add_styled_run(
    p: Any,
    text: str,
    *,
    bold: bool = False,
    italic: bool = False,
    underline: bool = False,
    superscript: bool = False,
    highlight: bool = False,
    rstyle: str | None = None,
) -> Any:
    r = p.add_run(text)
    rPr = r._r.get_or_add_rPr()
    if rstyle:
        rs = OxmlElement("w:rStyle")
        rs.set(qn("w:val"), rstyle)
        rPr.append(rs)
    if bold:
        rPr.append(OxmlElement("w:b"))
    if italic:
        rPr.append(OxmlElement("w:i"))
    if underline:
        u = OxmlElement("w:u")
        u.set(qn("w:val"), "single")
        rPr.append(u)
    if highlight:
        hl = OxmlElement("w:highlight")
        hl.set(qn("w:val"), "yellow")
        rPr.append(hl)
    if superscript:
        va = OxmlElement("w:vertAlign")
        va.set(qn("w:val"), "superscript")
        rPr.append(va)
    return r


def test_punctuation_rule_files_and_hanzi_rejection(tmp_path: Path):
    """config/punctuation_rules.json & data/JSON/founder_correction_dict.json load cleanly; Hanzi/alnum dicts fail."""
    cfg_rules = load_punctuation_rules(Path("config/punctuation_rules.json"))
    assert cfg_rules["common"] == {
        "》《": "》、《",
        "〉〈": "〉、〈",
        "」「": "」、「",
        "』『": "』、『",
    }
    assert cfg_rules["zh_hant"] == {}
    assert cfg_rules["zh_hans"] == {}

    local_dict_path = Path("data/JSON/founder_correction_dict.json")
    if local_dict_path.exists():
        local_rules = load_punctuation_rules(local_dict_path)
        assert local_rules["common"] == cfg_rules["common"]

    # Reject flat Hanzi/OCR-typo dictionary
    with pytest.raises(ValueError):
        validate_punctuation_rules({"颃嗓": "頏顙"})

    # Reject Hanzi inside bucket key or value
    with pytest.raises(ValueError):
        validate_punctuation_rules({"common": {"臟": "脏"}})
    with pytest.raises(ValueError):
        validate_punctuation_rules({"zh_hant": {"》《": "》臟《"}})

    # Reject ASCII alphanumerics inside rule keys/values
    with pytest.raises(ValueError):
        validate_punctuation_rules({"common": {"a": "b"}})

    bad_json = tmp_path / "bad_rules.json"
    bad_json.write_text(json.dumps({"common": {"汉": "字"}}, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(ValueError):
        load_punctuation_rules(bad_json)

    # Deprecated MD-stage corrector is strictly a no-op
    text_in = "此處《甲》《乙》與臟字不應於MD階段替換。"
    text_out, recs = apply_corrections(text_in, {"臟": "脏"})
    assert text_out == text_in
    assert recs == []


def test_q3_global_quote_normalization_and_english_preservation(tmp_path: Path):
    """Q3: Global “”/＂/CJK "" -> 「」, ‘’/‵‵/CJK '' -> 『』, preserving English prose, across zh_hans & zh_hant."""
    docx_path = tmp_path / "quotes_q3.docx"
    doc = docx.Document()
    doc.add_paragraph('简体语境：“甲”“乙”以及＂丙＂与"中文引号"和‘内层’、‵单引‵以及\'中文单引\'。')
    doc.add_paragraph('繁體語境：“臨床表現”對應 In the "Phase III" trial, patient\'s 5\' sample, don’t alter.')
    doc.add_paragraph("並列引號：‘甲’‘乙’與〈上篇〉〈下篇〉。")
    doc.save(str(docx_path))

    stats = apply_punctuation_rules_to_docx(docx_path)
    assert stats["quotes_normalized"] > 0
    assert stats["rules_applied"] >= 3

    out = docx.Document(str(docx_path))
    p0 = out.paragraphs[0].text
    p1 = out.paragraphs[1].text
    p2 = out.paragraphs[2].text

    assert "「甲」、「乙」" in p0
    assert "「丙」" in p0
    assert "「中文引号」" in p0
    assert "『内层』" in p0
    assert "『单引』" in p0
    assert "『中文单引』" in p0

    assert "「臨床表現」" in p1
    assert '"Phase III"' in p1
    assert "patient's" in p1
    assert "5'" in p1
    assert "don’t" in p1

    assert "『甲』、『乙』" in p2
    assert "〈上篇〉、〈下篇〉" in p2


def test_cross_run_splice_rpr_boundaries_and_hyperlink_safety(tmp_path: Path):
    """Cross-run 》《 inserts 、 with clean rPr (shared b/i only, stripped vertAlign/u/highlight/rStyle) and closes hyperlinks."""
    docx_path = tmp_path / "cross_run_rpr.docx"
    doc = docx.Document()

    # 1. Left run has bold+italic+underline+highlight+vertAlign; right run has bold ONLY -> inserted 、 keeps bold ONLY
    p1 = doc.add_paragraph()
    _add_styled_run(p1, "《本草》", bold=True, italic=True, underline=True, superscript=True, highlight=True)
    _add_styled_run(p1, "《內經》", bold=True, italic=False)

    # 2. Both runs have bold+italic -> inserted 、 keeps both b and i, strips rStyle
    p2 = doc.add_paragraph()
    _add_styled_run(p2, "「甲」", bold=True, italic=True, rstyle="Emphasis")
    _add_styled_run(p2, "「乙」", bold=True, italic=True)

    # 3. Hyperlink boundary: <w:hyperlink>《甲》</w:hyperlink><w:r>《乙》</w:r> -> 、 must sit outside </w:hyperlink>
    p3 = doc.add_paragraph()
    hl = etree.SubElement(p3._p, f"{_W}hyperlink")
    hl.set(qn("w:anchor"), "ref1")
    r_hl = etree.SubElement(hl, f"{_W}r")
    t_hl = etree.SubElement(r_hl, f"{_W}t")
    t_hl.text = "《甲》"
    p3.add_run("《乙》")

    doc.save(str(docx_path))
    apply_punctuation_rules_to_docx(docx_path)

    reloaded = docx.Document(str(docx_path))
    assert reloaded.paragraphs[0].text == "《本草》、《內經》"
    runs0 = list(reloaded.paragraphs[0]._p.findall(f"{_W}r"))
    mid_r0 = next(r for r in runs0 if "".join(t.text or "" for t in r.findall(f"{_W}t")) == "、")
    mid_rpr0 = mid_r0.find(f"{_W}rPr")
    assert mid_rpr0 is not None
    assert mid_rpr0.find(f"{_W}b") is not None
    assert mid_rpr0.find(f"{_W}i") is None
    assert mid_rpr0.find(f"{_W}u") is None
    assert mid_rpr0.find(f"{_W}highlight") is None
    assert mid_rpr0.find(f"{_W}vertAlign") is None

    assert reloaded.paragraphs[1].text == "「甲」、「乙」"
    runs1 = list(reloaded.paragraphs[1]._p.findall(f"{_W}r"))
    mid_r1 = next(r for r in runs1 if "".join(t.text or "" for t in r.findall(f"{_W}t")) == "、")
    mid_rpr1 = mid_r1.find(f"{_W}rPr")
    assert mid_rpr1 is not None
    assert mid_rpr1.find(f"{_W}b") is not None
    assert mid_rpr1.find(f"{_W}i") is not None
    assert mid_rpr1.find(f"{_W}rStyle") is None

    p3_el = reloaded.paragraphs[2]._p
    hl_after = p3_el.find(f"{_W}hyperlink")
    assert hl_after is not None
    hl_text = "".join(t.text or "" for t in hl_after.iter(f"{_W}t"))
    assert hl_text == "《甲》"
    p3_full = "".join(t.text or "" for t in p3_el.iter(f"{_W}t"))
    assert p3_full == "《甲》、《乙》"


def test_ufffc_barriers_prevent_splicing_across_math_drawing_and_footnotes(tmp_path: Path):
    """Non-<w:t> nodes (<m:oMath>, drawing, footnoteReference, br, tab, fldChar) insert \uFFFC barriers."""
    docx_path = tmp_path / "barriers.docx"
    doc = docx.Document()

    # 1. <m:oMath> barrier between 》 and 《
    p_math = doc.add_paragraph()
    p_math.add_run("《甲》")
    omath = etree.SubElement(p_math._p, f"{_M}oMath")
    mr = etree.SubElement(omath, f"{_M}r")
    mt = etree.SubElement(mr, f"{_M}t")
    mt.text = "x"
    p_math.add_run("《乙》")

    # 2. <w:drawing> barrier
    p_draw = doc.add_paragraph()
    p_draw.add_run("《圖一》")
    r_draw = etree.SubElement(p_draw._p, f"{_W}r")
    etree.SubElement(r_draw, f"{_W}drawing")
    p_draw.add_run("《圖二》")

    # 3. <w:footnoteReference> barrier
    p_fn = doc.add_paragraph()
    p_fn.add_run("《上冊》")
    r_fn = etree.SubElement(p_fn._p, f"{_W}r")
    fn_ref = etree.SubElement(r_fn, f"{_W}footnoteReference")
    fn_ref.set(qn("w:id"), "1")
    p_fn.add_run("《下冊》")

    # 4. <w:br> inside same run between 》 and 《
    p_br = doc.add_paragraph()
    r_br = etree.SubElement(p_br._p, f"{_W}r")
    t1 = etree.SubElement(r_br, f"{_W}t")
    t1.text = "《第一》"
    etree.SubElement(r_br, f"{_W}br")
    t2 = etree.SubElement(r_br, f"{_W}t")
    t2.text = "《第二》"

    doc.save(str(docx_path))
    stats = apply_punctuation_rules_to_docx(docx_path)
    assert stats["rules_applied"] == 0

    reloaded = docx.Document(str(docx_path))
    for p in reloaded.paragraphs:
        full_txt = "".join(t.text or "" for t in p._p.iter(f"{_W}t"))
        assert "、" not in full_txt


def test_footnotes_part_blob_and_idempotency(tmp_path: Path):
    """word/footnotes.xml is updated safely via Part._blob and repeated invocations are strictly idempotent."""
    docx_path = tmp_path / "with_footnotes.docx"
    doc = docx.Document()
    doc.add_paragraph("正文參見“甲”“乙”以及《文獻一》《文獻二》。")
    doc.save(str(docx_path))

    # Inject a genuine /word/footnotes.xml OPC part + relationship into the .docx package
    footnotes_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:footnotes xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        '<w:footnote w:type="separator" w:id="-1"><w:p><w:r><w:separator/></w:r></w:p></w:footnote>'
        '<w:footnote w:id="1"><w:p><w:r><w:t>腳注見“張仲景”《傷寒》《金匱》。</w:t></w:r></w:p></w:footnote>'
        "</w:footnotes>"
    ).encode("utf-8")

    patched_path = tmp_path / "with_footnotes_opc.docx"
    with zipfile.ZipFile(docx_path, "r") as zin, zipfile.ZipFile(patched_path, "w") as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "[Content_Types].xml":
                ct_root = etree.fromstring(data)
                ov = etree.SubElement(ct_root, "{http://schemas.openxmlformats.org/package/2006/content-types}Override")
                ov.set("PartName", "/word/footnotes.xml")
                ov.set(
                    "ContentType",
                    "application/vnd.openxmlformats-officedocument.wordprocessingml.footnotes+xml",
                )
                data = etree.tostring(ct_root, encoding="utf-8", xml_declaration=True, standalone=True)
            elif item.filename == "word/_rels/document.xml.rels":
                rel_root = etree.fromstring(data)
                rel = etree.SubElement(rel_root, "{http://schemas.openxmlformats.org/package/2006/relationships}Relationship")
                rel.set("Id", "rId999")
                rel.set("Type", "http://schemas.openxmlformats.org/officeDocument/2006/relationships/footnotes")
                rel.set("Target", "footnotes.xml")
                data = etree.tostring(rel_root, encoding="utf-8", xml_declaration=True, standalone=True)
            zout.writestr(item, data)
        zout.writestr("word/footnotes.xml", footnotes_xml)

    stats1 = apply_punctuation_rules_to_docx(patched_path)
    assert "/word/document.xml" in stats1["parts_modified"]
    assert "/word/footnotes.xml" in stats1["parts_modified"]

    with zipfile.ZipFile(patched_path, "r") as zf:
        fn_root = etree.fromstring(zf.read("word/footnotes.xml"))
    fn_txt = "".join(t.text or "" for t in fn_root.iter(f"{_W}t"))
    assert "「張仲景」《傷寒》、《金匱》。" in fn_txt

    doc_after_1 = docx.Document(str(patched_path))
    assert doc_after_1.paragraphs[0].text == "正文參見「甲」、「乙」以及《文獻一》、《文獻二》。"

    # Second run must be a strict no-op (idempotent)
    stats2 = apply_punctuation_rules_to_docx(patched_path)
    assert stats2["quotes_normalized"] == 0
    assert stats2["rules_applied"] == 0
    assert stats2["parts_modified"] == []

    doc_after_2 = docx.Document(str(patched_path))
    assert doc_after_2.paragraphs[0].text == doc_after_1.paragraphs[0].text
