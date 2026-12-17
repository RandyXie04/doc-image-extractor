# -*- coding: utf-8 -*-
"""
P3 Dictionary Online Dedup CRUD & Fault-Tolerant Backup Test Suite
==================================================================
Covers:
1. Full online CRUD (`POST` / `PUT` / `DELETE /api/proofreading/terms`),
   422 validation (blank fields, invalid `src == dst`), `flag_review` equality
   allowance, 409 same-category duplicate rejection, and immediate rescan reflection.
2. Real-time cross-category duplicate lookup (`/api/proofreading/terms/check-duplicate`)
   and cross-category warning + specialized priority override (`priority=50 > 10`).
3. Local fallback `UTF-8-BOM` CSV backup (`待修正字詞,社內標準用字,備註,最後修改人,最後更新時間`).
4. Fault injection: offline NAS share and Windows Excel lock (`WinError 32` / `PermissionError`)
   preserve HTTP 200 & SQLite ACID integrity, mark category `pending` without orphan `.tmp`
   files, and recover cleanly to `synced` on manual/next sync.
"""

from __future__ import annotations

import codecs
import csv
import dataclasses
import io
import json
import os
import sys
import zipfile
from pathlib import Path

import docx
from fastapi.testclient import TestClient
from lxml import etree  # type: ignore[attr-defined]

from config import CFG, PATHS
from src.proofreading.dictionary_store import (
    DictionaryStore,
    get_dictionary_store,
    reset_dictionary_store_for_tests,
)
from src.utils.app_db import AppDatabase, reset_app_db_for_tests
from src.web.app import app

_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_W = f"{{{_W_NS}}}"


def _setup_isolated_env(tmp_path: Path, monkeypatch, *, nas_backup_dir: str = ""):
    import src.proofreading.dictionary_store as dict_mod
    import src.proofreading.docx_proofreader as proof_mod
    import src.utils.app_db as app_db_mod
    import src.web.routers.proofreading_router  # noqa: F401

    router_mod = sys.modules["src.web.routers.proofreading_router"]
    db_path = tmp_path / "data" / "app.db"
    seed_dir = tmp_path / "data" / "dictionaries" / "seed_csv"
    backups_dir = tmp_path / "data" / "dictionaries" / "backups"
    out_dir = tmp_path / "data" / "03_output"
    sessions_dir = out_dir / "proofread_sessions"
    seed_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)

    patched_paths = dataclasses.replace(
        PATHS,
        root=tmp_path,
        app_db_path=db_path,
        dictionaries_dir=tmp_path / "data" / "dictionaries",
        seed_dictionaries_dir=seed_dir,
        dictionary_backups_dir=backups_dir,
        output_dir=out_dir,
        proofread_sessions_dir=sessions_dir,
    )
    patched_cfg = dataclasses.replace(CFG, proofreading_nas_backup_dir=nas_backup_dir)

    for mod in (app_db_mod, dict_mod, proof_mod, router_mod):
        monkeypatch.setattr(mod, "PATHS", patched_paths)
    for mod in (dict_mod, router_mod):
        monkeypatch.setattr(mod, "CFG", patched_cfg)

    reset_app_db_for_tests()
    reset_dictionary_store_for_tests()
    return patched_paths


def _make_docx_bytes(text: str) -> bytes:
    doc = docx.Document()
    doc.add_paragraph(text)
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _extract_docx_text(raw: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(raw), "r") as zf:
        root = etree.fromstring(zf.read("word/document.xml"))
    return "".join(el.text or "" for el in root.iter(f"{_W}t"))


def test_p3_crud_lifecycle_validation_409_and_scan_reflection(tmp_path: Path, monkeypatch) -> None:
    paths = _setup_isolated_env(tmp_path, monkeypatch, nas_backup_dir="")
    (paths.seed_dictionaries_dir / "統一用字表.csv").write_text(
        "原詞,新詞\n撒切爾夫人,柴契爾夫人\n",
        encoding="utf-8-sig",
    )

    headers = {"X-API-Key": CFG.auth_password} if CFG.auth_enabled else {}
    with TestClient(app, headers=headers) as client:
        cats = client.get("/api/proofreading/categories").json()["categories"]
        unified_id = next(c["id"] for c in cats if c["name"] == "統一用字表")

        # 422 validation: blank / identical replace term
        bad_empty = client.post(
            "/api/proofreading/terms",
            json={"category_id": unified_id, "source_term": "  ", "target_term": "新詞", "action_type": "replace"},
        )
        assert bad_empty.status_code == 422

        bad_same = client.post(
            "/api/proofreading/terms",
            json={"category_id": unified_id, "source_term": "重複詞", "target_term": "重複詞", "action_type": "replace"},
        )
        assert bad_same.status_code == 422

        # flag_review permits source_term == target_term
        flag_ok = client.post(
            "/api/proofreading/terms",
            json={"category_id": unified_id, "source_term": "內耗", "target_term": "內耗", "action_type": "flag_review"},
        )
        assert flag_ok.status_code == 200
        assert flag_ok.json()["term"]["action_type"] == "flag_review"

        # Create a new replacement term
        created_res = client.post(
            "/api/proofreading/terms",
            json={
                "category_id": unified_id,
                "source_term": "新詞測試",
                "target_term": "社內標準詞",
                "action_type": "replace",
                "note": "P3 單元測試",
            },
        )
        assert created_res.status_code == 200
        created_json = created_res.json()
        assert created_json["backup_mode"] == "local_backup"
        term_id = created_json["term"]["id"]

        # Same-category duplicate normalized_key (Simplified variant) blocked with HTTP 409
        dup_res = client.post(
            "/api/proofreading/terms",
            json={"category_id": unified_id, "source_term": "新词测试", "target_term": "別的值"},
        )
        assert dup_res.status_code == 409

        # Real-time check-duplicate matches OpenCC normalized key
        chk = client.get("/api/proofreading/terms/check-duplicate?q=新词测试")
        assert chk.status_code == 200
        assert len(chk.json()["matches"]) == 1
        assert chk.json()["matches"][0]["id"] == term_id

        # Scan reflects newly created term immediately
        scan1 = client.post(
            "/api/proofreading/scan",
            files={"file": ("sample.docx", _make_docx_bytes("這段包含新词测试與內耗。"), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
            data={"opencc_enabled": "true", "category_ids": json.dumps([unified_id])},
        )
        assert scan1.status_code == 200
        targets1 = {g["group_key"]: g["target_term"] for g in scan1.json()["groups"]}
        assert targets1["新詞測試"] == "社內標準詞"

        # Update term and confirm immediate scan reflection
        upd_res = client.put(
            f"/api/proofreading/terms/{term_id}",
            json={
                "category_id": unified_id,
                "source_term": "新詞測試",
                "target_term": "社內修訂新版",
                "action_type": "replace",
                "note": "已更新",
            },
        )
        assert upd_res.status_code == 200
        scan2 = client.post(
            "/api/proofreading/scan",
            files={"file": ("sample2.docx", _make_docx_bytes("請看新词测试。"), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
            data={"opencc_enabled": "true", "category_ids": json.dumps([unified_id])},
        )
        assert scan2.status_code == 200
        assert scan2.json()["groups"][0]["target_term"] == "社內修訂新版"

        # Wait for local fallback CSV backup and validate UTF-8-BOM & column order
        assert get_dictionary_store().wait_for_backups(timeout=5.0) is True
        csv_file = paths.dictionary_backups_dir / "統一用字表.csv"
        assert csv_file.exists()
        raw_bytes = csv_file.read_bytes()
        assert raw_bytes.startswith(codecs.BOM_UTF8)
        rows = list(csv.reader(io.StringIO(raw_bytes.decode("utf-8-sig"))))
        assert rows[0] == ["待修正字詞", "社內標準用字", "備註", "最後修改人", "最後更新時間"]
        assert any(r[0] == "新詞測試" and r[1] == "社內修訂新版" for r in rows[1:])
        assert any(r[0] == "內耗" and r[1] == "▼內耗" for r in rows[1:])

        # Delete term and verify removal + backup status synced
        del_res = client.delete(f"/api/proofreading/terms/{term_id}")
        assert del_res.status_code == 200
        assert get_dictionary_store().wait_for_backups(timeout=5.0) is True

        search_after = client.get("/api/proofreading/terms?q=新詞測試")
        assert search_after.status_code == 200
        assert search_after.json()["total"] == 0

        st_res = client.get("/api/proofreading/backup/status")
        assert st_res.status_code == 200
        assert st_res.json()["backup_mode"] == "local_backup"
        assert st_res.json()["nas_configured"] is False
        assert "統一用字表" in st_res.json()["synced_categories"]

    reset_dictionary_store_for_tests()
    reset_app_db_for_tests()


def test_p3_cross_category_collision_warns_and_specialized_overrides(tmp_path: Path, monkeypatch) -> None:
    paths = _setup_isolated_env(tmp_path, monkeypatch, nas_backup_dir="")
    (paths.seed_dictionaries_dir / "統一用字表.csv").write_text(
        "原詞,新詞\n資訊保安,訊息保安\n",
        encoding="utf-8-sig",
    )
    (paths.seed_dictionaries_dir / "IT.csv").write_text(
        "原詞,新詞\n軟體工程,軟體系統\n",
        encoding="utf-8-sig",
    )

    headers = {"X-API-Key": CFG.auth_password} if CFG.auth_enabled else {}
    with TestClient(app, headers=headers) as client:
        cats = client.get("/api/proofreading/categories").json()["categories"]
        unified_id = next(c["id"] for c in cats if c["name"] == "統一用字表")
        it_id = next(c["id"] for c in cats if c["name"] == "IT")

        # OpenCC s2twp("信息安全") == "資訊保安", colliding with 統一用字表's key
        res = client.post(
            "/api/proofreading/terms",
            json={
                "category_id": it_id,
                "source_term": "信息安全",
                "target_term": "資安防護",
                "action_type": "replace",
                "note": "資訊書專業覆蓋",
            },
        )
        assert res.status_code == 200
        body = res.json()
        assert len(body["cross_category_warnings"]) == 1
        assert body["cross_category_warnings"][0]["category_name"] == "統一用字表"
        assert body["cross_category_warnings"][0]["target_term"] == "訊息保安"

        # When both categories are checked, IT (priority 50) overrides 統一用字表 (priority 10)
        scan = client.post(
            "/api/proofreading/scan",
            files={"file": ("it_book.docx", _make_docx_bytes("信息安全非常重要。"), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
            data={"opencc_enabled": "true", "category_ids": json.dumps([unified_id, it_id])},
        )
        assert scan.status_code == 200
        sid = scan.json()["session_id"]
        exp = client.post("/api/proofreading/export", json={"session_id": sid})
        assert exp.status_code == 200
        out_bytes = client.get(exp.json()["download_url"]).content
        assert "資安防護非常重要。" in _extract_docx_text(out_bytes)
        assert get_dictionary_store().wait_for_backups(timeout=5.0) is True

    reset_dictionary_store_for_tests()
    reset_app_db_for_tests()


def test_p3_nas_offline_and_winerror32_lock_fault_injection(tmp_path: Path, monkeypatch) -> None:
    # Fault A: Offline / non-existent NAS backup folder must NOT fail CRUD mutations
    db = AppDatabase(db_path=tmp_path / "fault_a.db")
    seed_a = tmp_path / "seed_a"
    seed_a.mkdir()
    (seed_a / "統一用字表.csv").write_text("原詞,新詞\n測試甲,測試乙\n", encoding="utf-8-sig")

    offline_nas = tmp_path / "offline_unc_share"
    store_a = DictionaryStore(
        db=db,
        seed_dir=seed_a,
        backup_dir=offline_nas,
        backup_mode_override="nas",
    )
    store_a.ensure_seeded()
    cat_a = store_a.list_categories()[0].id

    res_a = store_a.create_term(cat_a, "斷線詞", "斷線新詞")
    assert res_a.backup_mode == "nas"
    assert store_a.wait_for_backups(timeout=5.0) is True
    status_a = store_a.get_backup_status()
    assert status_a.backup_mode == "nas"
    assert status_a.nas_configured is True
    assert "統一用字表" in status_a.pending_categories
    assert not offline_nas.exists()

    # Fault B: WinError 32 / PermissionError on os.replace during NAS CSV backup
    nas_share = tmp_path / "live_nas_share"
    nas_share.mkdir()
    paths = _setup_isolated_env(tmp_path, monkeypatch, nas_backup_dir=str(nas_share))
    (paths.seed_dictionaries_dir / "統一用字表.csv").write_text("原詞,新詞\n範仲淹,范仲淹\n", encoding="utf-8-sig")

    real_replace = os.replace

    def _raise_winerror32(src, dst):
        raise PermissionError(32, "The process cannot access the file because it is being used by another process")

    monkeypatch.setattr(os, "replace", _raise_winerror32)

    headers = {"X-API-Key": CFG.auth_password} if CFG.auth_enabled else {}
    with TestClient(app, headers=headers) as client:
        cats = client.get("/api/proofreading/categories").json()["categories"]
        unified_id = cats[0]["id"]

        mut = client.post(
            "/api/proofreading/terms",
            json={"category_id": unified_id, "source_term": "鎖檔測試", "target_term": "鎖檔新詞"},
        )
        assert mut.status_code == 200
        assert get_dictionary_store().wait_for_backups(timeout=5.0) is True

        # No leftover .tmp files should remain in NAS directory
        assert [p.name for p in nas_share.glob("*.tmp")] == []

        locked_status = client.get("/api/proofreading/backup/status").json()
        assert locked_status["backup_mode"] == "nas"
        assert locked_status["nas_configured"] is True
        assert "統一用字表" in locked_status["pending_categories"]

        # Release Excel lock and trigger sync recovery
        monkeypatch.setattr(os, "replace", real_replace)
        synced = client.post("/api/proofreading/backup/sync").json()
        assert synced["pending_categories"] == []
        assert "統一用字表" in synced["synced_categories"]

        exported_csv = nas_share / "統一用字表.csv"
        assert exported_csv.exists()
        assert exported_csv.read_bytes().startswith(codecs.BOM_UTF8)
        content = exported_csv.read_text(encoding="utf-8-sig")
        assert "鎖檔測試,鎖檔新詞" in content

    reset_dictionary_store_for_tests()
    reset_app_db_for_tests()
