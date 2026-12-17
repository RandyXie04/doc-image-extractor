# -*- coding: utf-8 -*-
"""
P1 Proofreading Workbench & Unified SQLite (`data/app.db`) Test Suite
=====================================================================
Covers:
1. Unified `AppDatabase` WAL PRAGMAs and 10-table schema parity.
2. `Big5 (CP950)` and `UTF-8-BOM` CSV seeding, header/no-op filtering, and idempotent rescan.
3. Legacy `word_pairs.txt` 4-track split (`replace`, single-char dedup, `flag_review`, `replace_and_flag`).
4. Cross-run OpenCC `s2twp` + longest-match-first replacement & `opencc_enabled=False` isolation.
5. Lossless preservation of `<m:oMath>`, `<w:drawing>`, `<w:tbl>`, footnotes, endnotes, superscripts, bold/italic, hyperlinks.
6. Interactive exclusions (category toggle, group toggle, single `coord_id`), conflict resolution, `flag_review` safety, 50-item pagination.
7. FastAPI `/api/proofreading/*` integration + `ocr_stem` handoff + expired session 410.
8. 24-hour janitor protection (`app.py` & `startup_maintenance.py`) for `data/app.db` and `data/dictionaries/`.
"""

from __future__ import annotations

import dataclasses
import io
import os
import sqlite3
import time
import zipfile
from pathlib import Path
from typing import Dict

import docx
import pytest
from fastapi.testclient import TestClient
from lxml import etree  # type: ignore[attr-defined]

from config import CFG, PATHS
from src.proofreading.dictionary_store import (
    DEFAULT_UNIFIED_CATEGORY,
    FLAG_REVIEW_CATEGORY,
    DictionaryStore,
    reset_dictionary_store_for_tests,
)
from src.proofreading.docx_proofreader import (
    export_session_docx,
    get_session_occurrences,
    scan_docx_to_session,
)
from src.scripts.startup_maintenance import run_cleanup
from src.utils.app_db import AppDatabase, reset_app_db_for_tests
from src.web.app import app, run_full_cleanup

_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_W = f"{{{_W_NS}}}"
_M_NS = "http://schemas.openxmlformats.org/officeDocument/2006/math"
_M = f"{{{_M_NS}}}"
_R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_R = f"{{{_R_NS}}}"
_WP_NS = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"
_WP = f"{{{_WP_NS}}}"


def _build_rich_test_docx(target_path: Path, body_builder) -> Path:
    doc = docx.Document()
    body_builder(doc)
    doc.save(str(target_path))
    return target_path


def _inject_footnotes_and_endnotes(docx_path: Path, footnote_text: str, endnote_text: str) -> None:
    """Append valid Word footnote/endnote XML parts into a python-docx archive for OpenXML tests."""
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


def _extract_part_text(docx_path: Path, part_path: str) -> str:
    with zipfile.ZipFile(docx_path, "r") as zf:
        root = etree.fromstring(zf.read(part_path))
    return "".join(t.text or "" for t in root.iter(f"{_W}t"))


@pytest.fixture
def isolated_store(tmp_path: Path) -> DictionaryStore:
    db_path = tmp_path / "data" / "app.db"
    seed_dir = tmp_path / "data" / "dictionaries" / "seed_csv"
    seed_dir.mkdir(parents=True, exist_ok=True)
    db = AppDatabase(db_path=db_path)
    return DictionaryStore(db=db, seed_dir=seed_dir)


def test_app_database_pragmas_and_ten_tables(tmp_path: Path) -> None:
    db_path = tmp_path / "data" / "app.db"
    db = AppDatabase(db_path=db_path)

    with db.connection() as conn:
        journal = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        fk = conn.execute("PRAGMA foreign_keys;").fetchone()[0]
        busy = conn.execute("PRAGMA busy_timeout;").fetchone()[0]
        tables = {
            row["name"]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }

    assert str(journal).lower() == "wal"
    assert int(fk) == 1
    assert int(busy) == 5000
    expected_tables = {
        "users",
        "auth_sessions",
        "auth_invite_keys",
        "docx_templates",
        "tasks",
        "task_artifacts",
        "font_mapping_profiles",
        "glossary_categories",
        "glossary_terms",
        "operation_logs",
    }
    assert expected_tables.issubset(tables)

    # flag_review permits source_term == target_term, whereas replace forbids identical pairs
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO glossary_categories (id, name, priority, is_default_checked) VALUES ('c1', 'T', 10, 0)"
        )
        conn.execute(
            """
            INSERT INTO glossary_terms (category_id, source_term, normalized_key, target_term, action_type)
            VALUES ('c1', '內耗', '內耗', '內耗', 'flag_review')
            """
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO glossary_terms (category_id, source_term, normalized_key, target_term, action_type)
                VALUES ('c1', '測試', '測試', '測試', 'replace')
                """
            )


def test_docx_proofreader_is_decoupled_from_punctuation_processor() -> None:
    proofreader_src = (PATHS.root / "src" / "proofreading" / "docx_proofreader.py").read_text(encoding="utf-8")
    assert "docx_punctuation_processor" not in proofreader_src
    assert "src.utils.openxml_text" in proofreader_src


def test_csv_encoding_cp950_utf8bom_and_idempotent_rescan(tmp_path: Path) -> None:
    db = AppDatabase(db_path=tmp_path / "app.db")
    seed_dir = tmp_path / "seed_csv"
    seed_dir.mkdir()

    # CP950 (Big5) CSV with header row and identical invalid row
    big5_csv = seed_dir / "IT.csv"
    big5_csv.write_bytes(
        "原詞,新詞,備註\r\n信息安全,資訊安全,台灣慣用語\r\n一樣詞,一樣詞,應略過\r\n".encode("cp950")
    )

    # UTF-8-BOM CSV with unified dictionary category (shares normalized_key "資訊安全" with IT.csv)
    utf8_bom_csv = seed_dir / "統一用字表.csv"
    utf8_bom_csv.write_bytes(
        "\ufeff原詞,標準用字,備註\n信息安全,訊息安全,通用設定\n範仲淹,范仲淹,歷史人名\n".encode("utf-8")
    )

    store = DictionaryStore(db=db, seed_dir=seed_dir)
    report1 = store.ensure_seeded()
    assert set(report1.imported_categories) == {"IT", "統一用字表"}
    # IT imports "信息安全"; 統一用字表 imports "範仲淹" and intercepts "信息安全" as cross-category conflict
    assert report1.imported_terms == 2
    assert len(report1.conflicts) == 1
    assert report1.conflicts[0].existing_category == "IT"
    assert report1.conflicts[0].incoming_category == "統一用字表"

    cats = store.list_categories()
    assert cats[0].name == "統一用字表"
    assert cats[0].is_default_checked is True
    assert cats[0].priority == 10
    it_cat = next(c for c in cats if c.name == "IT")
    assert it_cat.is_default_checked is False
    assert it_cat.priority == 50

    # Add a brand-new CSV category and rescan: existing categories must NOT be overwritten
    (seed_dir / "Medical.csv").write_text("原詞,新詞\n癌症,惡性腫瘤\n", encoding="utf-8-sig")
    report2 = store.rescan_new_seed_categories()
    assert report2.imported_categories == ["Medical"]
    assert set(report2.skipped_categories) == {"IT", "統一用字表"}
    assert report2.imported_terms == 1
    assert report2.conflicts == []


def test_legacy_word_pairs_2_category_split(tmp_path: Path) -> None:
    db = AppDatabase(db_path=tmp_path / "app.db")
    seed_dir = tmp_path / "seed"
    seed_dir.mkdir()

    sample_tsv = seed_dir / "word_pairs.txt"
    sample_tsv.write_text(
        "\n".join([
            "歷\t歷",                     # Identical -> drop
            "么\t麼",                     # Single-char deduped by OpenCC s2twp('么') == '麼' -> skipped
            "“\t「",                      # Non-Hanzi quote -> drop (handled by docx_punctuation_processor)
            "１\t1",                      # Non-Hanzi fullwidth digit -> drop (handled at extraction)
            "墻\t牆",                     # Hanzi single-char variant -> merged into 統一用字表
            "範仲淹\t范仲淹",             # Multi-char -> 統一用字表 replace
            "內耗\t▼內耗",                # ▼ + same -> 人工覆核提醒 flag_review
            "衛生間\t▼洗手間",            # ▼ + different -> 人工覆核提醒 replace_and_flag (no ▼ stored)
        ]),
        encoding="utf-8",
    )

    store = DictionaryStore(db=db, seed_dir=seed_dir)
    report = store.ensure_seeded()
    assert set(report.imported_categories) == {
        DEFAULT_UNIFIED_CATEGORY,
        FLAG_REVIEW_CATEGORY,
    }
    cats = store.list_categories()
    assert all(c.is_default_checked is True for c in cats)

    _, terms = store.search_terms(limit=50)
    by_src: Dict[str, tuple[str, str, str]] = {
        t.source_term: (t.category_name, t.target_term, t.action_type) for t in terms
    }
    assert "歷" not in by_src
    assert "“" not in by_src
    assert "１" not in by_src
    assert by_src["墻"] == (DEFAULT_UNIFIED_CATEGORY, "牆", "replace")
    assert by_src["範仲淹"] == (DEFAULT_UNIFIED_CATEGORY, "范仲淹", "replace")
    assert by_src["內耗"] == (FLAG_REVIEW_CATEGORY, "內耗", "flag_review")
    assert by_src["衛生間"] == (FLAG_REVIEW_CATEGORY, "洗手間", "replace_and_flag")

    # Verify real 7,607-row publisher seed file imports into ONLY 2 categories with 0 cross-category duplicates
    repo_seed = PATHS.root / ".agents" / "P1~P5計畫書" / "word_pairs.txt"
    if repo_seed.exists():
        real_db = AppDatabase(db_path=tmp_path / "real_app.db")
        real_store = DictionaryStore(db=real_db, seed_dir=repo_seed.parent)
        real_report = real_store.import_legacy_word_pairs(repo_seed)
        assert set(real_report.imported_categories) == {DEFAULT_UNIFIED_CATEGORY, FLAG_REVIEW_CATEGORY}
        assert real_report.imported_terms > 6000
        with real_db.connection() as conn:
            dup_count = conn.execute(
                """
                SELECT COUNT(*) FROM (
                    SELECT normalized_key
                    FROM glossary_terms
                    GROUP BY normalized_key
                    HAVING COUNT(DISTINCT category_id) > 1
                )
                """
            ).fetchone()[0]
        assert int(dup_count) == 0


def test_cross_run_opencc_longest_match_and_lossless_openxml(tmp_path: Path) -> None:
    db = AppDatabase(db_path=tmp_path / "app.db")
    seed_dir = tmp_path / "seed"
    seed_dir.mkdir()
    (seed_dir / "統一用字表.csv").write_text(
        "\n".join([
            "原詞,新詞",
            "撒切爾夫人,柴契爾夫人",
            "柴契爾,柴契爾短稱",  # shorter key to prove longest-match-first ("撒切爾夫人" beats prefix if both match; let's test "大王" vs "大王烏賊")
            "大王,國王",
            "大王烏賊,巨型烏賊",
            "範仲淹,范仲淹",
            "軟體,軟體模組",  # post-s2twp normalized key matching split <w:r> "软"+"体"
            "內耗,▼內耗",
        ]),
        encoding="utf-8-sig",
    )
    (seed_dir / "IT.csv").write_text("原詞,新詞\n資訊安全,資安防護\n", encoding="utf-8-sig")

    store = DictionaryStore(db=db, seed_dir=seed_dir)
    store.ensure_seeded()
    cats = store.list_categories()
    unified_id = next(c.id for c in cats if c.name == "統一用字表")

    src_docx = tmp_path / "source.docx"

    def build_doc(doc: docx.Document) -> None:
        # Paragraph 0: split runs across simplified word "软"+"体", bold run, superscript, math, drawing, hyperlink
        p0 = doc.add_paragraph()
        r1 = p0.add_run("请参考")
        r1.bold = True
        r2 = p0.add_run("软")
        r2.italic = True
        p0.add_run("体与")
        r3 = p0.add_run("大王乌贼")
        r3.bold = True
        r_sup = p0.add_run("2")
        r_sup.font.superscript = True

        # Inline <m:oMath> barrier + <w:drawing> barrier + <w:hyperlink>
        omath = etree.Element(f"{_M}oMath")
        mr = etree.SubElement(omath, f"{_M}r")
        mt = etree.SubElement(mr, f"{_M}t")
        mt.text = "x+y"
        p0._p.append(omath)

        r_draw = etree.Element(f"{_W}r")
        drawing = etree.SubElement(r_draw, f"{_W}drawing")
        etree.SubElement(drawing, f"{_WP}inline")
        p0._p.append(r_draw)

        hlink = etree.SubElement(p0._p, f"{_W}hyperlink")
        hr = etree.SubElement(hlink, f"{_W}r")
        ht = etree.SubElement(hr, f"{_W}t")
        ht.text = "範仲淹連結"

        # Table cell
        tbl = doc.add_table(rows=1, cols=1)
        tbl.cell(0, 0).text = "大王和內耗問題：歷史與大王。"

    _build_rich_test_docx(src_docx, build_doc)
    _inject_footnotes_and_endnotes(src_docx, "註腳裡的軟體與範仲淹", "尾註裡的軟體")

    sessions_root = tmp_path / "sessions"
    rules = store.load_active_rules([unified_id], opencc_enabled=True)
    scan_res = scan_docx_to_session(
        src_docx,
        "source.docx",
        rules,
        opencc_enabled=True,
        sessions_root=sessions_root,
    )

    groups_by_key = {g["group_key"]: g for g in scan_res["groups"]}
    assert "大王烏賊" in groups_by_key
    assert groups_by_key["大王"]["count"] == 2  # table has "大王" twice, body "大王烏賊" matched longest instead!
    assert "內耗" in groups_by_key
    assert groups_by_key["內耗"]["action_type"] == "flag_review"
    assert "軟體" in groups_by_key
    assert groups_by_key["軟體"]["count"] == 3  # body + footnote + endnote

    # Exclude 1 single occurrence of "大王" in table & default write_flag_marker=False
    occ_page = get_session_occurrences(
        scan_res["session_id"],
        "大王",
        sessions_root=sessions_root,
    )
    assert occ_page["total"] == 2
    second_occ_coord = occ_page["items"][1]["coord_id"]

    exported = export_session_docx(
        scan_res["session_id"],
        excluded_occurrence_ids=[second_occ_coord],
        write_flag_marker=False,
        sessions_root=sessions_root,
    )
    out_docx = Path(exported["output_path"])
    assert out_docx.exists()

    # Check OpenXML invariants preserved & replacements accurate
    with zipfile.ZipFile(out_docx, "r") as zf:
        doc_root = etree.fromstring(zf.read("word/document.xml"))
    body_text = "".join(t.text or "" for t in doc_root.iter(f"{_W}t"))
    assert "請參考軟體模組與巨型烏賊" in body_text
    assert "范仲淹連結" in body_text
    assert "國王和內耗問題：歷史與大王。" in body_text  # first 大王 replaced, second 大王 excluded, 內耗 untouched without ▼
    assert doc_root.find(f".//{_M}oMath") is not None
    assert doc_root.find(f".//{_W}drawing") is not None
    assert doc_root.find(f".//{_W}hyperlink") is not None
    assert any(va.get(f"{_W}val") == "superscript" for va in doc_root.iter(f"{_W}vertAlign"))
    assert "註腳裡的軟體模組與范仲淹" in _extract_part_text(out_docx, "word/footnotes.xml")
    assert "尾註裡的軟體模組" in _extract_part_text(out_docx, "word/endnotes.xml")

    # Verify opencc_enabled=False leaves simplified text untouched
    off_rules = store.load_active_rules([unified_id], opencc_enabled=False)
    scan_off = scan_docx_to_session(
        src_docx,
        "source.docx",
        off_rules,
        opencc_enabled=False,
        sessions_root=sessions_root,
    )
    assert scan_off["opencc_changes"] == 0
    off_out = Path(
        export_session_docx(scan_off["session_id"], sessions_root=sessions_root)["output_path"]
    )
    assert "请参考" in _extract_part_text(off_out, "word/document.xml")


def test_import_conflict_gate_write_flag_and_pagination(tmp_path: Path) -> None:
    db = AppDatabase(db_path=tmp_path / "app.db")
    seed_dir = tmp_path / "seed"
    seed_dir.mkdir()
    (seed_dir / "IT.csv").write_text("原詞,新詞\n資訊安全,資安A\n", encoding="utf-8-sig")
    (seed_dir / "Medical.csv").write_text(
        "原詞,新詞\n資訊安全,資安B\n臨床試驗,人體試驗\n內耗,▼內耗\n",
        encoding="utf-8-sig",
    )

    store = DictionaryStore(db=db, seed_dir=seed_dir)
    report = store.ensure_seeded()
    assert len(report.conflicts) == 1
    assert report.conflicts[0].normalized_key == "資訊安全"
    assert report.conflicts[0].existing_category == "IT"
    assert report.conflicts[0].existing_target == "資安A"
    assert report.conflicts[0].incoming_category == "Medical"
    assert report.conflicts[0].incoming_target == "資安B"

    cats = store.list_categories()
    it_id = next(c.id for c in cats if c.name == "IT")
    med_id = next(c.id for c in cats if c.name == "Medical")

    src_docx = tmp_path / "multi_occ.docx"

    def build_many(doc: docx.Document) -> None:
        for i in range(65):
            doc.add_paragraph(f"第{i}段探討資訊安全、臨床試驗與內耗。")

    _build_rich_test_docx(src_docx, build_many)
    sessions_root = tmp_path / "sessions"
    rules = store.load_active_rules([it_id, med_id], opencc_enabled=True)
    # Conflict blocked at import time -> active rules carry no runtime conflict!
    assert rules["資訊安全"].has_conflict is False
    assert rules["資訊安全"].target_term == "資安A"

    scan = scan_docx_to_session(
        src_docx,
        "multi_occ.docx",
        rules,
        opencc_enabled=False,
        sessions_root=sessions_root,
    )
    page1 = get_session_occurrences(scan["session_id"], "資訊安全", offset=0, limit=50, sessions_root=sessions_root)
    page2 = get_session_occurrences(scan["session_id"], "資訊安全", offset=50, limit=50, sessions_root=sessions_root)
    assert page1["total"] == 65
    assert len(page1["items"]) == 50
    assert page1["has_more"] is True
    assert len(page2["items"]) == 15
    assert page2["has_more"] is False

    # Export with write_flag_marker=True verifies ▼ flag mutation & non-conflicting replacement
    exported = export_session_docx(
        scan["session_id"],
        write_flag_marker=True,
        sessions_root=sessions_root,
    )
    body_text = _extract_part_text(Path(exported["output_path"]), "word/document.xml")
    assert "探討資安A、人體試驗與▼內耗" in body_text
    assert "資安B" not in body_text


def test_proofreading_api_endpoints_and_ocr_stem_handoff(tmp_path: Path, monkeypatch) -> None:
    import sys
    import src.proofreading.dictionary_store as dict_mod
    import src.proofreading.docx_proofreader as proof_mod
    import src.utils.app_db as app_db_mod
    import src.web.routers.proofreading_router  # ensure module is loaded in sys.modules

    router_mod = sys.modules["src.web.routers.proofreading_router"]

    db_path = tmp_path / "data" / "app.db"
    seed_dir = tmp_path / "data" / "dictionaries" / "seed_csv"
    out_dir = tmp_path / "data" / "03_output"
    sessions_dir = out_dir / "proofread_sessions"
    seed_dir.mkdir(parents=True)
    out_dir.mkdir(parents=True)
    (seed_dir / "統一用字表.csv").write_text("原詞,新詞\n範仲淹,范仲淹\n", encoding="utf-8-sig")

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

    headers = {"X-API-Key": CFG.auth_password} if CFG.auth_enabled else {}
    with TestClient(app, headers=headers) as client:
        cat_res = client.get("/api/proofreading/categories")
        assert cat_res.status_code == 200
        cats = cat_res.json()["categories"]
        assert len(cats) == 1
        cat_id = cats[0]["id"]

        term_res = client.get("/api/proofreading/terms?q=範仲淹")
        assert term_res.status_code == 200
        assert term_res.json()["total"] == 1

        # Test OCR stem handoff flow
        ocr_docx = out_dir / "demo_book.docx"
        _build_rich_test_docx(ocr_docx, lambda d: d.add_paragraph("历史上的範仲淹"))

        scan_res = client.post(
            "/api/proofreading/scan",
            data={
                "ocr_stem": "demo_book",
                "opencc_enabled": "true",
                "category_ids": f'["{cat_id}"]',
            },
        )
        assert scan_res.status_code == 200
        scan_json = scan_res.json()
        sid = scan_json["session_id"]
        assert scan_json["opencc_changes"] >= 1
        assert scan_json["groups"][0]["group_key"] == "範仲淹"

        occ_res = client.get(f"/api/proofreading/sessions/{sid}/occurrences?group_key=範仲淹")
        assert occ_res.status_code == 200
        assert occ_res.json()["total"] == 1

        exp_res = client.post(
            "/api/proofreading/export",
            json={"session_id": sid, "excluded_group_keys": [], "excluded_occurrence_ids": []},
        )
        assert exp_res.status_code == 200
        dl_res = client.get(exp_res.json()["download_url"])
        assert dl_res.status_code == 200
        dl_path = tmp_path / "dl.docx"
        dl_path.write_bytes(dl_res.content)
        assert "歷史上的范仲淹" in _extract_part_text(dl_path, "word/document.xml")

        # Verify rescan intercepts cross-category conflicts from new CSV imports
        (seed_dir / "古籍.csv").write_text("原詞,新詞\n範仲淹,范仲淹別名\n太史公,司馬遷\n", encoding="utf-8-sig")
        rescan_res = client.post("/api/proofreading/dictionaries/rescan")
        assert rescan_res.status_code == 200
        rescan_json = rescan_res.json()
        assert rescan_json["imported_categories"] == ["古籍"]
        assert rescan_json["imported_terms"] == 1
        assert rescan_json["conflict_count"] == 1
        assert rescan_json["conflicts"][0]["existing_category"] == "統一用字表"
        assert rescan_json["conflicts"][0]["source_term"] == "範仲淹"

        # Expired / missing session returns HTTP 410 on occurrences & export
        expired_res = client.get("/api/proofreading/sessions/deadbeef12345678/occurrences?group_key=x")
        assert expired_res.status_code == 410

    reset_dictionary_store_for_tests()
    reset_app_db_for_tests()


def test_24h_janitor_never_deletes_app_db_or_dictionaries(tmp_path: Path, monkeypatch) -> None:
    import src.web.app as app_mod

    data_dir = tmp_path / "data"
    dict_dir = data_dir / "dictionaries" / "seed_csv"
    out_dir = data_dir / "03_output"
    in_dir = data_dir / "01_input"
    scratch_dir = tmp_path / "scratch"
    temp_dir = tmp_path / "temp"
    logs_dir = tmp_path / "logs"
    for p in (dict_dir, out_dir, in_dir, scratch_dir, temp_dir, logs_dir):
        p.mkdir(parents=True, exist_ok=True)

    app_db = data_dir / "app.db"
    app_db.write_bytes(b"sqlite")
    seed_csv = dict_dir / "IT.csv"
    seed_csv.write_text("a,b\n", encoding="utf-8")
    old_output = out_dir / "expired.docx"
    old_output.write_bytes(b"old")

    stale_ts = time.time() - (72 * 3600)
    for f in (app_db, seed_csv, old_output):
        os.utime(f, (stale_ts, stale_ts))

    patched_paths = dataclasses.replace(
        PATHS,
        root=tmp_path,
        data_dir=data_dir,
        output_dir=out_dir,
        input_dir=in_dir,
        scratch_dir=scratch_dir,
        temp_base=temp_dir,
        logs_dir=logs_dir,
    )
    monkeypatch.setattr(app_mod, "PATHS", patched_paths)

    run_full_cleanup()
    assert app_db.exists()
    assert seed_csv.exists()
    assert not old_output.exists()

    # Recreate expired output & verify startup_maintenance CLI cleanup respects PROTECTED_DATA_NAMES too
    old_output.write_bytes(b"old2")
    os.utime(old_output, (stale_ts, stale_ts))
    run_cleanup(mode="restart", project_root=tmp_path, temp_dir_override=temp_dir)
    assert app_db.exists()
    assert seed_csv.exists()
    assert not old_output.exists()
