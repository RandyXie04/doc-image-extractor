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
import re
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from config import CFG
from src.scripts import process_ocr
from src.web.app import app
from src.web.routers.ocr_router import finalize_ocr_cold_start_metric, ocr_cold_start_metrics

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _parse_version_tuple(raw: str) -> tuple[int, ...]:
    return tuple(int(part) for part in raw.strip().split("."))


def _extract_req_spec(req_text: str, pkg_name: str) -> str:
    pattern = re.compile(rf"^\s*{re.escape(pkg_name)}([^\s#]+)", re.IGNORECASE | re.MULTILINE)
    match = pattern.search(req_text)
    assert match is not None, f"Missing requirement entry for {pkg_name}"
    return match.group(1).strip()


def _assert_bounded_range(
    req_text: str,
    pkg_name: str,
    min_lower: str,
    expected_upper: str,
) -> None:
    spec = _extract_req_spec(req_text, pkg_name)
    lower_match = re.search(r">=([0-9]+(?:\.[0-9]+)*)", spec)
    upper_match = re.search(r"<([0-9]+(?:\.[0-9]+)*)", spec)
    assert lower_match is not None, f"{pkg_name} missing '>=' lower bound in '{spec}'"
    assert upper_match is not None, f"{pkg_name} missing '<' upper bound in '{spec}'"
    lower_ver = _parse_version_tuple(lower_match.group(1))
    upper_ver = _parse_version_tuple(upper_match.group(1))
    assert lower_ver >= _parse_version_tuple(min_lower), (
        f"{pkg_name} lower bound {lower_match.group(1)} < {min_lower}"
    )
    assert upper_ver == _parse_version_tuple(expected_upper), (
        f"{pkg_name} upper bound {upper_match.group(1)} != {expected_upper}"
    )
    assert lower_ver < upper_ver, f"{pkg_name} lower bound {lower_ver} >= upper bound {upper_ver}"


def test_b0_dependency_baseline_and_dependabot_guardrails() -> None:
    req_txt = (PROJECT_ROOT / "requirements.txt").read_text(encoding="utf-8")
    req_ci = (PROJECT_ROOT / "requirements-ci.txt").read_text(encoding="utf-8")
    dependabot = (PROJECT_ROOT / ".github" / "dependabot.yml").read_text(encoding="utf-8")

    # Core runtime exact locks matching startup_maintenance.run_preflight (< 4.50) & start_app.bat
    assert _extract_req_spec(req_txt, "surya-ocr") == "==0.7.0"
    assert _extract_req_spec(req_txt, "transformers") == "==4.48.3"
    assert _extract_req_spec(req_txt, "PyMuPDF") == "==1.26.4"

    # Range-pinned runtime dependencies must keep compatible upper bounds
    _assert_bounded_range(req_txt, "huggingface_hub", min_lower="0.24.0", expected_upper="1.0.0")
    _assert_bounded_range(req_txt, "Pillow", min_lower="10.2.0", expected_upper="11.0.0")
    _assert_bounded_range(req_txt, "opencv-python", min_lower="4.9.0.80", expected_upper="5.0.0.0")
    _assert_bounded_range(req_txt, "torch", min_lower="2.6.0", expected_upper="2.8.0")

    # CI requirements must share exact PyMuPDF pin and compatible upper bounds
    assert _extract_req_spec(req_ci, "PyMuPDF") == "==1.26.4"
    _assert_bounded_range(req_ci, "Pillow", min_lower="10.2.0", expected_upper="11.0.0")
    _assert_bounded_range(req_ci, "opencv-python-headless", min_lower="4.9.0.80", expected_upper="5.0.0.0")
    _assert_bounded_range(req_ci, "numpy", min_lower="2.0.0", expected_upper="2.4.0")

    # Dependabot guardrails against repeating #36 cross-major breakage & #119 exact-pin drift
    assert 'versioning-strategy: "increase-if-necessary"' in dependabot
    ignore_blocks: dict[str, str] = {}
    for match in re.finditer(
        r'^\s*-\s*dependency-name:\s*"([^"]+)"(.*?)(?=^\s*-\s*dependency-name:|\n\s*-\s*package-ecosystem:|\Z)',
        dependabot,
        flags=re.MULTILINE | re.DOTALL,
    ):
        ignore_blocks[match.group(1)] = match.group(2)

    for exact_locked in ("surya-ocr", "transformers", "pymupdf"):
        block = ignore_blocks.get(exact_locked, "")
        for update_type in (
            "version-update:semver-major",
            "version-update:semver-minor",
            "version-update:semver-patch",
        ):
            assert update_type in block, (
                f"Dependabot must ignore '{update_type}' for exact-pinned '{exact_locked}'"
            )

    for bounded_pkg in (
        "huggingface-hub",
        "huggingface_hub",
        "pillow",
        "opencv-python",
        "opencv-python-headless",
        "torch",
        "numpy",
    ):
        assert bounded_pkg in ignore_blocks, f"Dependabot missing ignore block for '{bounded_pkg}'"


def test_b0_bounded_range_helper_rejects_unbounded_or_cross_major() -> None:
    _assert_bounded_range("Pillow>=10.4.0,<11.0.0\n", "Pillow", min_lower="10.2.0", expected_upper="11.0.0")
    with pytest.raises(AssertionError):
        _assert_bounded_range("Pillow>=13.0.0\n", "Pillow", min_lower="10.2.0", expected_upper="11.0.0")
    with pytest.raises(AssertionError):
        _assert_bounded_range("opencv-python>=5.1.0.95\n", "opencv-python", min_lower="4.9.0.80", expected_upper="5.0.0.0")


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
