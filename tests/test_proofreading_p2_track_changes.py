# -*- coding: utf-8 -*-
"""
P2 Word Native Track Changes & Simplified Chinese E2E Verification Suite
========================================================================
Covers:
1. Track Changes scoping: zero revisions on Stage 1 OpenCC conversion or
   excluded groups/occurrences; `<w:del>/<w:r>/<w:delText>` (no `<w:t>`)
   and `<w:ins>/<w:r>/<w:t>` emitted strictly for accepted glossary edits.
2. Bidirectional text conservation:
   - Accept All revisions == 100% P1 clean export text.
   - Reject All revisions == 100% Stage 1 OpenCC `base.docx` text.
3. Global `w:id` uniqueness above pre-existing bookmark/note IDs across body,
   tables, hyperlinks, footnotes, and endnotes, plus `<w:rPr>` style inheritance,
   `<m:oMath>`, and `<w:drawing>` preservation.
4. Full FastAPI HTTP upload -> scan -> export -> download E2E test using a
   realistic Simplified Chinese `.docx` manuscript against `word_pairs.txt`.
"""

from __future__ import annotations

import dataclasses
import io
import re
import sys
import zipfile
from pathlib import Path
from typing import Dict, List

import docx
from fastapi.testclient import TestClient
from lxml import etree  # type: ignore[attr-defined]

from config import CFG, PATHS
from src.proofreading.dictionary_store import DictionaryStore, reset_dictionary_store_for_tests
from src.proofreading.docx_proofreader import (
    export_session_docx,
    get_session_occurrences,
    scan_docx_to_session,
)
from src.utils.app_db import AppDatabase, reset_app_db_for_tests
from src.web.app import app

_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_W = f"{{{_W_NS}}}"
_M_NS = "http://schemas.openxmlformats.org/officeDocument/2006/math"
_M = f"{{{_M_NS}}}"
_WP_NS = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"
_WP = f"{{{_WP_NS}}}"

_ISO_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


def _inject_footnotes_and_endnotes(docx_path: Path, footnote_text: str, endnote_text: str) -> None:
    fn_xml = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:footnotes xmlns:w="{_W_NS}">
  <w:footnote w:type="separator" w:id="-1"><w:p><w:r><w:separator/></w:r></w:p></w:footnote>
  <w:footnote w:id="1">
    <w:p>
      <w:r><w:rPr><w:b/></w:rPr><w:t>{footnote_text}</w:t></w:r>
    </w:p>
  </w:footnote>
</w:footnotes>""".encode("utf-8")

    en_xml = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:endnotes xmlns:w="{_W_NS}">
  <w:endnote w:type="separator" w:id="-1"><w:p><w:r><w:separator/></w:r></w:p></w:endnote>
  <w:endnote w:id="1">
    <w:p>
      <w:r><w:rPr><w:i/></w:rPr><w:t>{endnote_text}</w:t></w:r>
    </w:p>
  </w:endnote>
</w:endnotes>""".encode("utf-8")

    buf = io.BytesIO()
    with zipfile.ZipFile(docx_path, "r") as zin, zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "[Content_Types].xml":
                ct_root = etree.fromstring(data)
                ct_ns = "http://schemas.openxmlformats.org/package/2006/content-types"
                for part_name, ctype in (
                    ("/word/footnotes.xml", "application/vnd.openxmlformats-officedocument.wordprocessingml.footnotes+xml"),
                    ("/word/endnotes.xml", "application/vnd.openxmlformats-officedocument.wordprocessingml.endnotes+xml"),
                ):
                    el = etree.SubElement(ct_root, f"{{{ct_ns}}}Override")
                    el.set("PartName", part_name)
                    el.set("ContentType", ctype)
                data = etree.tostring(ct_root, encoding="utf-8", xml_declaration=True, standalone=True)
            elif item.filename == "word/_rels/document.xml.rels":
                rel_root = etree.fromstring(data)
                rel_ns = "http://schemas.openxmlformats.org/package/2006/relationships"
                for rid, rtype, target in (
                    ("rIdFn99", "http://schemas.openxmlformats.org/officeDocument/2006/relationships/footnotes", "footnotes.xml"),
                    ("rIdEn99", "http://schemas.openxmlformats.org/officeDocument/2006/relationships/endnotes", "endnotes.xml"),
                ):
                    rel_el = etree.SubElement(rel_root, f"{{{rel_ns}}}Relationship")
                    rel_el.set("Id", rid)
                    rel_el.set("Type", rtype)
                    rel_el.set("Target", target)
                data = etree.tostring(rel_root, encoding="utf-8", xml_declaration=True, standalone=True)
            zout.writestr(item, data)
        zout.writestr("word/footnotes.xml", fn_xml)
        zout.writestr("word/endnotes.xml", en_xml)

    docx_path.write_bytes(buf.getvalue())


def _read_part_root(docx_path: Path, part_path: str) -> etree._Element:
    with zipfile.ZipFile(docx_path, "r") as zf:
        return etree.fromstring(zf.read(part_path))


def _simulate_accept_all(root: etree._Element) -> str:
    """Concatenate Word text when accepting all revisions (ignore `<w:del>`, keep `<w:ins>` & `<w:t>`)."""
    out: List[str] = []

    def _walk(node: etree._Element) -> None:
        if node.tag == f"{_W}del":
            return
        if node.tag == f"{_W}t":
            out.append(node.text or "")
            return
        for child in node:
            if isinstance(child.tag, str):
                _walk(child)

    _walk(root)
    return "".join(out)


def _simulate_reject_all(root: etree._Element) -> str:
    """Concatenate Word text when rejecting all revisions (ignore `<w:ins>`, keep `<w:delText>` & `<w:t>`)."""
    out: List[str] = []

    def _walk(node: etree._Element) -> None:
        if node.tag == f"{_W}ins":
            return
        if node.tag in (f"{_W}t", f"{_W}delText"):
            out.append(node.text or "")
            return
        for child in node:
            if isinstance(child.tag, str):
                _walk(child)

    _walk(root)
    return "".join(out)


def _extract_plain_w_t(root: etree._Element) -> str:
    return "".join(el.text or "" for el in root.iter(f"{_W}t"))


def test_track_changes_scope_and_bidirectional_conservation(tmp_path: Path) -> None:
    db = AppDatabase(db_path=tmp_path / "app.db")
    seed_dir = tmp_path / "seed"
    seed_dir.mkdir()
    (seed_dir / "統一用字表.csv").write_text(
        "\n".join([
            "原詞,新詞",
            "撒切爾夫人,柴契爾夫人",
            "大王,國王",
            "范仲淹測試,范文正公",
        ]),
        encoding="utf-8-sig",
    )
    (seed_dir / "人工覆核提醒.csv").write_text(
        "\n".join([
            "原詞,新詞",
            "衛生間,▼洗手間",
            "內耗,▼內耗",
        ]),
        encoding="utf-8-sig",
    )

    store = DictionaryStore(db=db, seed_dir=seed_dir)
    store.ensure_seeded()
    cats = store.list_categories()
    rules = store.load_active_rules([c.id for c in cats], opencc_enabled=True)

    src_docx = tmp_path / "simplified_scope.docx"
    doc = docx.Document()
    # Paragraph 0: OpenCC-only text (must have ZERO Track Changes)
    doc.add_paragraph("在软件开发与网络技术快速发展的今天，编辑团队正在检查现代出版流程。")
    # Paragraph 1: Hits replace + replace_and_flag + flag_review + repeated 大王 + excluded group
    doc.add_paragraph("大王在卫生间讨论撒切尔夫人与内耗问题，大王又谈到范仲淹测试。")
    doc.save(str(src_docx))

    sessions_root = tmp_path / "sessions"
    scan_res = scan_docx_to_session(
        src_docx,
        "simplified_scope.docx",
        rules,
        opencc_enabled=True,
        sessions_root=sessions_root,
    )
    sid = scan_res["session_id"]
    base_docx = sessions_root / sid / "base.docx"
    base_root = _read_part_root(base_docx, "word/document.xml")
    base_text = _extract_plain_w_t(base_root)

    # Exclude 1 occurrence of 大王 (the second one) and exclude the whole 范仲淹測試 group
    king_occs = get_session_occurrences(sid, "大王", sessions_root=sessions_root)["items"]
    assert len(king_occs) == 2
    excluded_occ = [king_occs[1]["coord_id"]]
    excluded_groups = ["范仲淹測試"]

    for write_flag in (True, False):
        clean_res = export_session_docx(
            sid,
            excluded_group_keys=excluded_groups,
            excluded_occurrence_ids=excluded_occ,
            write_flag_marker=write_flag,
            enable_track_changes=False,
            sessions_root=sessions_root,
        )
        clean_text = _extract_plain_w_t(_read_part_root(Path(clean_res["output_path"]), "word/document.xml"))

        tracked_res = export_session_docx(
            sid,
            excluded_group_keys=excluded_groups,
            excluded_occurrence_ids=excluded_occ,
            write_flag_marker=write_flag,
            enable_track_changes=True,
            author_name="資深責編",
            sessions_root=sessions_root,
        )
        assert tracked_res["track_changes_enabled"] is True
        tracked_root = _read_part_root(Path(tracked_res["output_path"]), "word/document.xml")
        paras = tracked_root.findall(f".//{_W}p")

        # Paragraph 0 (OpenCC-only) must contain ZERO Track Changes
        assert paras[0].findall(f".//{_W}del") == []
        assert paras[0].findall(f".//{_W}ins") == []
        assert "在軟體開發與網路技術快速發展的今天" in _extract_plain_w_t(paras[0])

        # Inspect <w:del> and <w:ins> structural invariants
        dels = tracked_root.findall(f".//{_W}del")
        inss = tracked_root.findall(f".//{_W}ins")
        expected_edits = 4 if write_flag else 3  # 大王[0], 衛生間, 撒切爾夫人 (+ 內耗 if write_flag)
        assert len(dels) == expected_edits
        assert len(inss) == expected_edits

        for d in dels:
            assert d.get(f"{_W}author") == "資深責編"
            assert _ISO_UTC_RE.fullmatch(d.get(f"{_W}date") or "") is not None
            assert d.findall(f".//{_W}delText")
            assert d.findall(f".//{_W}t") == []  # NEVER <w:t> inside <w:del>

        for ins in inss:
            assert ins.get(f"{_W}author") == "資深責編"
            assert _ISO_UTC_RE.fullmatch(ins.get(f"{_W}date") or "") is not None
            assert ins.findall(f".//{_W}t")

        # Excluded group ("范文正公") and excluded 2nd occurrence ("大王" stays "大王") must not appear in Track Changes
        del_texts = ["".join(t.text or "" for t in d.iter(f"{_W}delText")) for d in dels]
        ins_texts = ["".join(t.text or "" for t in i.iter(f"{_W}t")) for i in inss]
        assert "范仲淹測試" not in del_texts
        assert "范文正公" not in ins_texts
        assert del_texts.count("大王") == 1

        # Bidirectional conservation check
        assert _simulate_accept_all(tracked_root) == clean_text
        assert _simulate_reject_all(tracked_root) == base_text


def test_track_changes_global_id_uniqueness_styles_tables_hyperlinks_math_notes(tmp_path: Path) -> None:
    db = AppDatabase(db_path=tmp_path / "app.db")
    seed_dir = tmp_path / "seed"
    seed_dir.mkdir()
    (seed_dir / "統一用字表.csv").write_text(
        "\n".join([
            "原詞,新詞",
            "軟體,軟體模組",
            "大王,國王",
            "範仲淹,范仲淹",
            "內耗,▼內耗",
        ]),
        encoding="utf-8-sig",
    )
    store = DictionaryStore(db=db, seed_dir=seed_dir)
    store.ensure_seeded()
    unified_id = store.list_categories()[0].id
    rules = store.load_active_rules([unified_id], opencc_enabled=True)

    src_docx = tmp_path / "rich_tracked.docx"
    doc = docx.Document()
    p0 = doc.add_paragraph()

    # Pre-existing bookmark w:id="5" -> revisions MUST start strictly > 5
    bm_start = etree.Element(f"{_W}bookmarkStart")
    bm_start.set(f"{_W}id", "5")
    bm_start.set(f"{_W}name", "anchor_five")
    p0._p.append(bm_start)

    r_bold = p0.add_run("请参考")
    r_bold.bold = True
    r_split1 = p0.add_run("软")
    r_split1.italic = True
    r_split2 = p0.add_run("体")
    r_split2.bold = True
    p0.add_run("设计")

    bm_end = etree.Element(f"{_W}bookmarkEnd")
    bm_end.set(f"{_W}id", "5")
    p0._p.append(bm_end)

    # Inline <m:oMath> and <w:drawing>
    omath = etree.Element(f"{_M}oMath")
    mr = etree.SubElement(omath, f"{_M}r")
    mt = etree.SubElement(mr, f"{_M}t")
    mt.text = "E=mc^2"
    p0._p.append(omath)

    r_draw = etree.Element(f"{_W}r")
    drawing = etree.SubElement(r_draw, f"{_W}drawing")
    etree.SubElement(drawing, f"{_WP}inline")
    p0._p.append(r_draw)

    # Hyperlink containing match "範仲淹"
    hlink = etree.SubElement(p0._p, f"{_W}hyperlink")
    hr = etree.SubElement(hlink, f"{_W}r")
    hr_pr = etree.SubElement(hr, f"{_W}rPr")
    etree.SubElement(hr_pr, f"{_W}b")
    ht = etree.SubElement(hr, f"{_W}t")
    ht.text = "範仲淹連結"

    tbl = doc.add_table(rows=1, cols=1)
    tbl.cell(0, 0).text = "大王和內耗問題：大王。"
    doc.save(str(src_docx))
    _inject_footnotes_and_endnotes(src_docx, "註腳裡的軟體與範仲淹", "尾註裡的軟體")

    sessions_root = tmp_path / "sessions"
    scan_res = scan_docx_to_session(
        src_docx,
        "rich_tracked.docx",
        rules,
        opencc_enabled=True,
        sessions_root=sessions_root,
    )
    sid = scan_res["session_id"]

    clean_out = Path(export_session_docx(sid, write_flag_marker=True, enable_track_changes=False, sessions_root=sessions_root)["output_path"])
    tracked_res = export_session_docx(sid, write_flag_marker=True, enable_track_changes=True, sessions_root=sessions_root)
    tracked_out = Path(tracked_res["output_path"])

    # Clean re-read via python-docx
    reopened = docx.Document(str(tracked_out))
    assert len(reopened.paragraphs) >= 1
    assert len(reopened.tables) == 1

    base_docx = sessions_root / sid / "base.docx"
    revision_ids: List[int] = []

    for part_name in ("word/document.xml", "word/footnotes.xml", "word/endnotes.xml"):
        base_root = _read_part_root(base_docx, part_name)
        clean_root = _read_part_root(clean_out, part_name)
        tracked_root = _read_part_root(tracked_out, part_name)

        assert _simulate_accept_all(tracked_root) == _extract_plain_w_t(clean_root)
        assert _simulate_reject_all(tracked_root) == _extract_plain_w_t(base_root)

        for tag in (f"{_W}del", f"{_W}ins"):
            for el in tracked_root.findall(f".//{tag}"):
                revision_ids.append(int(el.get(f"{_W}id")))

    assert len(revision_ids) >= 10
    assert all(rid > 5 for rid in revision_ids)
    assert len(revision_ids) == len(set(revision_ids))

    doc_root = _read_part_root(tracked_out, "word/document.xml")
    assert doc_root.find(f".//{_M}oMath") is not None
    assert doc_root.find(f".//{_W}drawing") is not None

    # Hyperlink container must hold its own <w:del> and <w:ins> cleanly
    out_hlink = doc_root.find(f".//{_W}hyperlink")
    assert out_hlink is not None
    assert out_hlink.find(f".//{_W}del") is not None
    assert out_hlink.find(f".//{_W}ins") is not None
    assert out_hlink.find(f".//{_W}ins/{_W}r/{_W}rPr/{_W}b") is not None

    # Split-run "软件" inherited italic on first <w:r> inside <w:del> and <w:ins>
    first_para_del = doc_root.findall(f".//{_W}p")[0].find(f"{_W}del")
    first_para_ins = doc_root.findall(f".//{_W}p")[0].find(f"{_W}ins")
    assert first_para_del is not None and first_para_del.find(f"{_W}r/{_W}rPr/{_W}i") is not None
    assert first_para_ins is not None and first_para_ins.find(f"{_W}r/{_W}rPr/{_W}i") is not None


def _seed_live_or_fallback_glossary(seed_dir: Path) -> None:
    repo_seed = PATHS.root / ".agents" / "P1~P5計畫書" / "word_pairs.txt"
    if repo_seed.exists():
        (seed_dir / "word_pairs.txt").write_bytes(repo_seed.read_bytes())
        return
    (seed_dir / "word_pairs.txt").write_text(
        "\n".join([
            "撒切爾夫人\t柴契爾夫人",
            "筆記型電腦\t筆記型電腦",
            "獼猴桃\t奇異果",
            "色拉油\t沙拉油",
            "土豆\t馬鈴薯",
            "酸奶\t優酪乳",
            "西紅柿\t番茄",
            "衛生間\t▼洗手間",
            "孤獨症\t▼自閉症",
            "祖國\t▼祖國",
            "國產\t▼國產",
        ]),
        encoding="utf-8",
    )


def test_simplified_chinese_docx_full_http_proofread_e2e(tmp_path: Path, monkeypatch) -> None:
    import src.proofreading.dictionary_store as dict_mod
    import src.proofreading.docx_proofreader as proof_mod
    import src.utils.app_db as app_db_mod
    import src.web.routers.proofreading_router  # noqa: F401

    router_mod = sys.modules["src.web.routers.proofreading_router"]
    db_path = tmp_path / "data" / "app.db"
    seed_dir = tmp_path / "data" / "dictionaries" / "seed_csv"
    out_dir = tmp_path / "data" / "03_output"
    sessions_dir = out_dir / "proofread_sessions"
    seed_dir.mkdir(parents=True)
    out_dir.mkdir(parents=True)
    _seed_live_or_fallback_glossary(seed_dir)

    patched_paths = dataclasses.replace(
        PATHS,
        root=tmp_path,
        app_db_path=db_path,
        seed_dictionaries_dir=seed_dir,
        output_dir=out_dir,
        proofread_sessions_dir=sessions_dir,
    )
    for mod in (app_db_mod, dict_mod, proof_mod, router_mod):
        monkeypatch.setattr(mod, "PATHS", patched_paths)

    reset_app_db_for_tests()
    reset_dictionary_store_for_tests()

    # Build a rich Simplified Chinese manuscript .docx
    manuscript_path = tmp_path / "simplified_manuscript.docx"
    doc = docx.Document()
    doc.add_heading("第一章 现代出版与历史文献校对测试", level=1)
    doc.add_paragraph("在软件开发与网络技术快速发展的今天，编辑团队常常需要处理来自不同地区的简体中文书稿。")

    p_terms = doc.add_paragraph()
    r_a = p_terms.add_run("在图书馆里使用笔记本电脑查阅")
    r_a.bold = True
    p_terms.add_run("撒切尔夫人的传记时，桌面放着新鲜的猕猴桃、色拉油、土豆、西红柿与酸奶。")

    omath = etree.Element(f"{_M}oMath")
    mr = etree.SubElement(omath, f"{_M}r")
    mt = etree.SubElement(mr, f"{_M}t")
    mt.text = "a^2+b^2=c^2"
    p_terms._p.append(omath)

    tbl = doc.add_table(rows=1, cols=2)
    tbl.cell(0, 0).text = "卫生间与孤独症属于人工覆核提醒替换词。"
    tbl.cell(0, 1).text = "祖国与国产属于人工覆核提醒仅标示词。"
    doc.save(str(manuscript_path))

    headers = {"X-API-Key": CFG.auth_password} if CFG.auth_enabled else {}
    with TestClient(app, headers=headers) as client:
        cat_res = client.get("/api/proofreading/categories")
        assert cat_res.status_code == 200
        cats = cat_res.json()["categories"]
        checked_ids = [c["id"] for c in cats if c["is_default_checked"]]
        assert len(checked_ids) >= 1

        with manuscript_path.open("rb") as fh:
            scan_res = client.post(
                "/api/proofreading/scan",
                files={"file": ("simplified_manuscript.docx", fh, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
                data={"opencc_enabled": "true", "category_ids": str(checked_ids).replace("'", '"')},
            )
        assert scan_res.status_code == 200
        scan_json = scan_res.json()
        sid = scan_json["session_id"]
        assert scan_json["opencc_changes"] > 0
        assert scan_json["total_groups"] >= 8

        groups_by_target = {g["target_term"]: g for g in scan_json["groups"]}
        for expected_target in ("柴契爾夫人", "奇異果", "沙拉油", "馬鈴薯", "番茄", "優酪乳", "洗手間", "自閉症"):
            assert expected_target in groups_by_target

        occ_res = client.get(f"/api/proofreading/sessions/{sid}/occurrences?group_key=撒切爾夫人")
        assert occ_res.status_code == 200
        assert occ_res.json()["total"] == 1

        # First export P1 clean copy
        clean_exp = client.post(
            "/api/proofreading/export",
            json={
                "session_id": sid,
                "excluded_group_keys": [],
                "excluded_occurrence_ids": [],
                "write_flag_marker": True,
                "enable_track_changes": False,
            },
        )
        assert clean_exp.status_code == 200
        assert clean_exp.json()["track_changes_enabled"] is False
        clean_bytes = client.get(clean_exp.json()["download_url"]).content
        clean_docx = tmp_path / "clean_out.docx"
        clean_docx.write_bytes(clean_bytes)

        # Then export P2 Track Changes copy
        tracked_exp = client.post(
            "/api/proofreading/export",
            json={
                "session_id": sid,
                "excluded_group_keys": [],
                "excluded_occurrence_ids": [],
                "write_flag_marker": True,
                "enable_track_changes": True,
            },
        )
        assert tracked_exp.status_code == 200
        tracked_json = tracked_exp.json()
        assert tracked_json["track_changes_enabled"] is True
        assert tracked_json["applied_count"] >= 10
        assert tracked_json["flagged_count"] >= 4

        dl_res = client.get(tracked_json["download_url"])
        assert dl_res.status_code == 200
        tracked_docx = tmp_path / "tracked_out.docx"
        tracked_docx.write_bytes(dl_res.content)

        base_root = _read_part_root(sessions_dir / sid / "base.docx", "word/document.xml")
        clean_root = _read_part_root(clean_docx, "word/document.xml")
        tracked_root = _read_part_root(tracked_docx, "word/document.xml")

        # Pure OpenCC paragraph has zero Track Changes
        paras = tracked_root.findall(f".//{_W}p")
        assert paras[1].findall(f".//{_W}del") == []
        assert paras[1].findall(f".//{_W}ins") == []
        assert "在軟體開發與網路技術快速發展的今天" in _extract_plain_w_t(paras[1])

        assert tracked_root.find(f".//{_M}oMath") is not None
        assert _simulate_accept_all(tracked_root) == _extract_plain_w_t(clean_root)
        assert _simulate_reject_all(tracked_root) == _extract_plain_w_t(base_root)
        assert "▼洗手間" in _simulate_accept_all(tracked_root)
        assert "▼祖國" in _simulate_accept_all(tracked_root)
        assert "柴契爾夫人" in _simulate_accept_all(tracked_root)

    reset_dictionary_store_for_tests()
    reset_app_db_for_tests()
