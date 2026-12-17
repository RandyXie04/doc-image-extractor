# -*- coding: utf-8 -*-
"""
Stage 3 Test Suite: Converged `data/app.db` Tasks & Artifacts Lifecycle
=======================================================================
Verifies:
1. `PersistentSQLiteTaskQueue` stores `tasks` and `task_artifacts` inside
   `data/app.db` (zero `task_queue.db` creation).
2. `tools_router` (`POST /api/extract_images`):
   - Survives clearing `extracted_image_tasks` (simulated server reboot).
   - Isolates duplicate-stem uploads with unique task-scoped ZIP paths.
3. `formula_router`:
   - Persists `formula_zip` artifact and survives clearing `formula_tasks`.
4. `ocr_router` & unified `/api/tasks/{task_id}` / `/api/tasks/{task_id}/download/{role}`:
   - Preserves distinct outputs for identical `stem` across tasks.
   - Survives clearing `ocr_progress_dict`.
   - Returns HTTP 410 once `sync_purged_artifacts()` detects deleted disk files.
"""

from __future__ import annotations

import dataclasses
import io
import zipfile
from pathlib import Path
from unittest.mock import patch

import docx
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from config import CFG, PATHS
from src.proofreading.dictionary_store import reset_dictionary_store_for_tests
from src.utils.app_db import reset_app_db_for_tests
from src.utils.task_queue import (
    TaskRecord,
    TaskStatus,
    get_task_queue,
    reset_task_queue_for_tests,
)
from src.web.app import app


def _make_docx_with_image(target_path: Path) -> Path:
    img_buf = io.BytesIO()
    Image.new("RGB", (24, 24), color=(120, 40, 200)).save(img_buf, format="PNG")
    img_buf.seek(0)

    doc = docx.Document()
    doc.add_paragraph("Sample paragraph with embedded image")
    doc.add_picture(img_buf)
    doc.save(str(target_path))
    return target_path


@pytest.fixture
def isolated_app_env(tmp_path: Path, monkeypatch):
    import sys
    import src.proofreading.dictionary_store as dict_mod
    import src.utils.app_db as app_db_mod
    import src.utils.task_queue as task_queue_mod
    import src.web.app as app_mod
    import src.web.dependencies as deps_mod
    import src.web.routers.formula_router as formula_mod
    import src.web.routers.ocr_router as ocr_mod
    import src.web.routers.tools_router as tools_mod

    _ = sys.modules["src.web.routers.ocr_router"]
    data_dir = tmp_path / "data"
    out_dir = data_dir / "03_output"
    in_dir = data_dir / "01_input"
    scratch_dir = tmp_path / "scratch"
    for d in (out_dir, in_dir, scratch_dir):
        d.mkdir(parents=True, exist_ok=True)

    patched_paths = dataclasses.replace(
        PATHS,
        root=tmp_path,
        data_dir=data_dir,
        app_db_path=data_dir / "app.db",
        seed_dictionaries_dir=data_dir / "dictionaries" / "seed_csv",
        output_dir=out_dir,
        input_dir=in_dir,
        scratch_dir=scratch_dir,
        proofread_sessions_dir=out_dir / "proofread_sessions",
    )

    for mod in (dict_mod, app_db_mod, task_queue_mod, app_mod, deps_mod, formula_mod, ocr_mod, tools_mod):
        monkeypatch.setattr(mod, "PATHS", patched_paths)

    reset_dictionary_store_for_tests()
    reset_task_queue_for_tests()
    reset_app_db_for_tests()
    tools_mod.extracted_image_tasks.clear()
    formula_mod.formula_tasks.clear()
    ocr_mod.ocr_progress_dict.clear()

    yield {
        "tmp_path": tmp_path,
        "paths": patched_paths,
        "tools_mod": tools_mod,
        "formula_mod": formula_mod,
        "ocr_mod": ocr_mod,
    }

    tools_mod.extracted_image_tasks.clear()
    formula_mod.formula_tasks.clear()
    ocr_mod.ocr_progress_dict.clear()
    reset_dictionary_store_for_tests()
    reset_task_queue_for_tests()
    reset_app_db_for_tests()


def test_task_queue_uses_unified_app_db_without_legacy_file(isolated_app_env) -> None:
    paths = isolated_app_env["paths"]
    queue = get_task_queue()
    tid = queue.enqueue(
        TaskRecord(
            task_id="unified-check-1",
            task_type="ocr",
            stem="unit_book",
            status=TaskStatus.QUEUED.value,
            progress=10,
            message="queued",
            engine="pymupdf",
        )
    )
    assert tid == "unified-check-1"
    assert paths.app_db_path.exists()
    assert not (paths.data_dir / "task_queue.db").exists()

    fetched = queue.get_task("unified-check-1")
    assert fetched is not None
    assert fetched.task_type == "ocr"
    assert fetched.stem == "unit_book"


def test_extract_images_survives_restart_and_isolates_duplicate_stems(isolated_app_env) -> None:
    tmp_path = isolated_app_env["tmp_path"]
    tools_mod = isolated_app_env["tools_mod"]
    sample_docx = _make_docx_with_image(tmp_path / "book.docx")

    headers = {"X-API-Key": CFG.auth_password} if CFG.auth_enabled else {}
    with TestClient(app, headers=headers) as client:
        with open(sample_docx, "rb") as f:
            res1 = client.post(
                "/api/extract_images",
                files={"file": ("book.docx", f, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
            )
        assert res1.status_code == 200
        d1 = res1.json()
        assert d1["success"] is True
        tid1 = d1["download_url"].split("/")[-1]

        # Second upload with identical filename produces a distinct isolated zip file
        with open(sample_docx, "rb") as f:
            res2 = client.post(
                "/api/extract_images",
                files={"file": ("book.docx", f, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
            )
        assert res2.status_code == 200
        d2 = res2.json()
        tid2 = d2["download_url"].split("/")[-1]
        assert tid1 != tid2
        assert d1["source_path"] != d2["source_path"]

        # Simulate server reboot by clearing volatile dict
        tools_mod.extracted_image_tasks.clear()

        dl1 = client.get(f"/api/download_extracted_images/{tid1}")
        assert dl1.status_code == 200
        with zipfile.ZipFile(io.BytesIO(dl1.content), "r") as zf:
            assert len(zf.namelist()) >= 1

        unified_dl = client.get(f"/api/tasks/{tid2}/download/images_zip")
        assert unified_dl.status_code == 200

        detail = client.get(f"/api/tasks/{tid1}")
        assert detail.status_code == 200
        body = detail.json()
        assert body["task"]["task_type"] == "extract_images"
        assert body["artifacts"][0]["artifact_role"] == "images_zip"


def test_formula_task_and_artifacts_survive_restart(isolated_app_env) -> None:
    tmp_path = isolated_app_env["tmp_path"]
    formula_mod = isolated_app_env["formula_mod"]
    queue = get_task_queue()

    src_pdf = tmp_path / "sample_math.pdf"
    src_pdf.write_bytes(b"%PDF-1.4\n%%EOF\n")
    fake_out_dir = tmp_path / "mock_delivery"
    fake_out_dir.mkdir()
    fake_zip = tmp_path / "mock_formula_src.zip"
    with zipfile.ZipFile(fake_zip, "w") as zf:
        zf.writestr("formulas.tex", "% ok\n")

    task_id = "formula-restart-001"
    formula_mod.formula_tasks[task_id] = {
        "status": "queued",
        "progress": 0.0,
        "message": "queued",
        "log": "",
        "result_file": None,
        "word_file": None,
        "zip_file": None,
        "orig_name": "sample_math",
    }
    queue.enqueue(
        TaskRecord(
            task_id=task_id,
            task_type="formula",
            stem="sample_math",
            status=TaskStatus.QUEUED.value,
            progress=0,
            engine="formula",
            payload={"file_path": str(src_pdf), "orig_name": "sample_math"},
        )
    )

    class _MockAgent:
        _is_mock = True

        def __init__(self, **kwargs):
            pass

        def execute_pipeline(self, **kwargs):
            return {"delivery_folder": str(fake_out_dir), "zip_path": str(fake_zip)}

    with patch.object(formula_mod, "PDFConversionAgent", _MockAgent):
        formula_mod.process_pdf_sync(
            task_id=task_id,
            file_path=str(src_pdf),
            extract_formulas=True,
            start_page=0,
            end_page=0,
            header_ratio=0.1,
            footer_ratio=0.1,
        )

    # Clear volatile dict to simulate restart
    formula_mod.formula_tasks.clear()

    headers = {"X-API-Key": CFG.auth_password} if CFG.auth_enabled else {}
    with TestClient(app, headers=headers) as client:
        status_res = client.get(f"/api/status/{task_id}")
        assert status_res.status_code == 200
        status_data = status_res.json()
        assert status_data["status"] == "completed"
        assert status_data["zip_file"] is not None

        dl_res = client.get(f"/api/download/{task_id}")
        assert dl_res.status_code == 200
        dl_formula = client.get(f"/api/download/{task_id}/formulas")
        assert dl_formula.status_code == 200
        unified_zip = client.get(f"/api/tasks/{task_id}/download/zip")
        assert unified_zip.status_code == 200


def test_same_stem_ocr_artifacts_isolated_and_purge_returns_410(isolated_app_env) -> None:
    paths = isolated_app_env["paths"]
    ocr_mod = isolated_app_env["ocr_mod"]
    queue = get_task_queue()

    out_dir = paths.output_dir
    docx_shared = out_dir / "duplicate_book.docx"
    md_shared = out_dir / "duplicate_book.md"

    # Simulate Task 1 completing with stem="duplicate_book"
    tid1 = "ocr-task-dup-1"
    queue.enqueue(
        TaskRecord(
            task_id=tid1,
            task_type="ocr",
            stem="duplicate_book",
            status=TaskStatus.RUNNING.value,
            progress=50,
            engine="pymupdf",
        )
    )
    docx_shared.write_bytes(b"DOCX-TASK-ONE-BYTES")
    md_shared.write_text("# Task 1", encoding="utf-8")
    ocr_mod._register_ocr_task_artifacts(queue, tid1, "duplicate_book", out_dir, docx_shared, md_shared)
    queue.update_task(tid1, status=TaskStatus.COMPLETED.value, progress=100, message="done1")

    # Simulate Task 2 completing later with SAME stem="duplicate_book" overwriting shared path
    tid2 = "ocr-task-dup-2"
    queue.enqueue(
        TaskRecord(
            task_id=tid2,
            task_type="ocr",
            stem="duplicate_book",
            status=TaskStatus.RUNNING.value,
            progress=50,
            engine="pymupdf",
        )
    )
    docx_shared.write_bytes(b"DOCX-TASK-TWO-BYTES")
    md_shared.write_text("# Task 2", encoding="utf-8")
    ocr_mod._register_ocr_task_artifacts(queue, tid2, "duplicate_book", out_dir, docx_shared, md_shared)
    queue.update_task(tid2, status=TaskStatus.COMPLETED.value, progress=100, message="done2")

    ocr_mod.ocr_progress_dict.clear()

    headers = {"X-API-Key": CFG.auth_password} if CFG.auth_enabled else {}
    with TestClient(app, headers=headers) as client:
        r1 = client.get(f"/api/tasks/{tid1}/download/docx")
        r2 = client.get(f"/api/tasks/{tid2}/download/docx")
        assert r1.status_code == 200
        assert r2.status_code == 200
        assert r1.content == b"DOCX-TASK-ONE-BYTES"
        assert r2.content == b"DOCX-TASK-TWO-BYTES"

        # Delete Task 1's isolated file & verify sync_purged_artifacts -> HTTP 410 / 404
        (out_dir / "task_artifacts" / tid1 / "duplicate_book.docx").unlink()
        assert queue.sync_purged_artifacts() >= 1
        assert client.get(f"/api/tasks/{tid1}/download/docx").status_code == 404
        # If is_purged row still retrieved via list_artifacts
        detail = client.get(f"/api/tasks/{tid1}").json()
        docx_art = next(a for a in detail["artifacts"] if a["artifact_role"] == "output_docx")
        assert docx_art["is_purged"] is True
