# -*- coding: utf-8 -*-
"""
Regression Suite for Batch 0 (B0): Baseline Dependencies, Dependabot Guardrails & Zero-Log Telemetry
====================================================================================================
Verifies:
1. requirements.txt / requirements-ci.txt / requirements-dev.txt stay aligned with Surya 0.7.0 & Transformers < 4.50.
2. .github/dependabot.yml blocks breaking major/minor bumps on locked OCR/ML dependencies.
3. Zero-Log cold-start metric sanitization strips forbidden filename/content keys and computes R accurately.
4. /api/dev/ocr_metrics enforces local-dev isolation and serves sanitized OcrColdStartMetricsResponse.
5. process_ocr._emit_metric outputs single-line JSON {"metric": ...} without progress noise.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from config import CFG
from src.scripts import process_ocr
from src.web.app import app
from src.web.routers.ocr_router import finalize_ocr_cold_start_metric, ocr_cold_start_metrics

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def test_b0_dependency_baseline_and_dependabot_guardrails() -> None:
    req_txt = (PROJECT_ROOT / "requirements.txt").read_text(encoding="utf-8")
    req_ci = (PROJECT_ROOT / "requirements-ci.txt").read_text(encoding="utf-8")
    dependabot = (PROJECT_ROOT / ".github" / "dependabot.yml").read_text(encoding="utf-8")

    # Core runtime lock matching startup_maintenance.run_preflight (< 4.50) & local Surya 0.7.0 models
    assert "surya-ocr==0.7.0" in req_txt
    assert "transformers==4.48.3" in req_txt
    assert "huggingface_hub>=0.24.0,<1.0.0" in req_txt
    assert "Pillow>=10.2.0,<11.0.0" in req_txt
    assert "opencv-python>=4.10.0,<5.0.0.0" in req_txt
    assert "torch>=2.6.0,<2.8.0" in req_txt
    assert "PyMuPDF==1.26.4" in req_txt

    # CI requirements must share compatible upper bounds
    assert "PyMuPDF==1.26.4" in req_ci
    assert "Pillow>=10.2.0,<11.0.0" in req_ci
    assert "opencv-python-headless>=4.10.0,<5.0.0.0" in req_ci
    assert "numpy>=2.0.0,<2.4.0" in req_ci

    # Dependabot guardrails against repeating #36 cross-major breakage
    assert 'dependency-name: "surya-ocr"' in dependabot
    assert 'dependency-name: "transformers"' in dependabot
    assert '>= 4.50.0' in dependabot
    assert 'dependency-name: "pillow"' in dependabot
    assert 'dependency-name: "opencv-python"' in dependabot


def test_b0_zero_log_metric_sanitization_and_fixed_cost_ratio() -> None:
    raw = {
        "engine": "suryaocr",
        "device": "cuda",
        "pages": 10,
        "t_spawn_s": 1.2,
        "t_import_s": 8.5,
        "t_cuda_s": 1.3,
        "t_load_layout_s": 2.0,
        "t_load_det_s": 1.5,
        "t_load_rec_s": 3.0,
        "t_warm_layout_s": 0.4,
        "t_warm_det_s": 0.3,
        "t_warm_rec_s": 0.8,
        "t_infer_layout_s": 2.0,
        "t_infer_det_s": 1.0,
        "t_infer_rec_s": 5.0,
        "t_post_s": 1.0,
        "t_docx_s": 1.0,
        "t_total_s": 30.0,
        "peak_reserved_vram_mb": 1525.75,
        # Forbidden Zero-Log fields that must never survive sanitization
        "filename": "confidential_book.pdf",
        "stem": "confidential_book",
        "path": "C:/secret/book.pdf",
        "text": "sensitive manuscript paragraph",
    }

    sanitized = finalize_ocr_cold_start_metric(raw)
    for forbidden in ("filename", "stem", "path", "text"):
        assert forbidden not in sanitized

    expected_fixed = round(1.2 + 8.5 + 1.3 + 2.0 + 1.5 + 3.0 + 0.4 + 0.3 + 0.8 + 1.0, 4)
    assert sanitized["t_fixed_s"] == expected_fixed
    assert sanitized["r_fixed_ratio"] == round(expected_fixed / 30.0, 4)
    assert sanitized["engine"] == "suryaocr"
    assert sanitized["device"] == "cuda"
    assert sanitized["pages"] == 10
    assert sanitized["peak_reserved_vram_mb"] == 1525.75


def test_b0_process_ocr_emit_metric_json(capsys: pytest.CaptureFixture[str]) -> None:
    process_ocr._emit_metric(stage="init", device="cpu", t_cuda_s=0.0, t_import_s=0.1234)
    out = capsys.readouterr().out.strip()
    payload = json.loads(out)
    assert "progress" not in payload
    assert payload == {
        "metric": {
            "stage": "init",
            "device": "cpu",
            "t_cuda_s": 0.0,
            "t_import_s": 0.1234,
        }
    }


def test_b0_dev_ocr_metrics_endpoint_local_dev_and_auth() -> None:
    headers = {"X-API-Key": CFG.auth_password} if CFG.auth_enabled else {}
    orig_items = list(ocr_cold_start_metrics)
    try:
        ocr_cold_start_metrics.clear()
        ocr_cold_start_metrics.append(
            finalize_ocr_cold_start_metric(
                {
                    "engine": "pymupdf",
                    "device": "cpu",
                    "pages": 5,
                    "t_spawn_s": 0.5,
                    "t_docx_s": 0.5,
                    "t_total_s": 2.0,
                }
            )
        )
        client = TestClient(app)
        resp = client.get("/api/dev/ocr_metrics", headers=headers)
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "success"
        assert body["count"] == 1
        assert body["items"][0]["engine"] == "pymupdf"
        assert body["items"][0]["t_fixed_s"] == 1.0
        assert body["items"][0]["r_fixed_ratio"] == 0.5

        with patch("src.web.routers.system_router.is_local_dev_request", return_value=False):
            denied = client.get("/api/dev/ocr_metrics", headers=headers)
            assert denied.status_code == 403
    finally:
        ocr_cold_start_metrics.clear()
        ocr_cold_start_metrics.extend(orig_items)
