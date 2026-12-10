# -*- coding: utf-8 -*-
"""
Unit & Integration Tests for Local Single-File MFR ONNX, Pinned-Tag Model Manifest,
and LaTeX Studio Zero-Token Recognition Endpoint.
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import io
import json
import urllib.error
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pytest
from httpx import ASGITransport, AsyncClient
from PIL import Image, ImageDraw

from config import CFG, PATHS
from src.extraction.formula_mfr_onnx import (
    FormulaMfrOnnxPredictor,
    _EmbeddedBpeDecoder,
    clean_mfr_latex,
)
from src.scripts import model_manager
from src.web.app import app
from src.web.routers import formula_router
from src.web.schemas import LatexStudioRecognizeResponse


@pytest.fixture(autouse=True)
def _clean_web_state(monkeypatch: pytest.MonkeyPatch):
    import src.web.app
    import src.web.dependencies

    monkeypatch.setattr(src.web.app, "CFG", dataclasses.replace(CFG, auth_enabled=False))
    src.web.dependencies._GPU_SEMAPHORE = asyncio.Semaphore(1)
    src.web.dependencies._OCR_SEMAPHORE = src.web.dependencies._GPU_SEMAPHORE
    monkeypatch.setattr(formula_router, "_FORMULA_MFR_PREDICTOR", None)
    yield
    monkeypatch.setattr(formula_router, "_FORMULA_MFR_PREDICTOR", None)


class TestModelsManifestAndPinnedDownload:
    """Verifies config/models_manifest.json and pinned-tag Release downloading."""

    def test_manifest_schema_and_pinned_tags(self) -> None:
        manifest = model_manager.load_models_manifest()
        assert manifest["schema_version"] == 1
        models = manifest["models"]
        assert "pdf_extract_mfd.onnx" in models
        assert "pdf_extract_mfr.onnx" in models
        for name in ("pdf_extract_mfd.onnx", "pdf_extract_mfr.onnx"):
            entry = models[name]
            assert entry["filename"] == name
            assert entry["release_tag"] == "models-v1"
            assert len(entry["sha256"]) == 64
            int(entry["sha256"], 16)
            assert entry["size_bytes"] > 0
            assert entry["required_on_startup"] is True

        mfr_disk = PATHS.models_dir / "pdf_extract_mfr.onnx"
        if mfr_disk.is_file():
            assert mfr_disk.stat().st_size == models["pdf_extract_mfr.onnx"]["size_bytes"]
            assert model_manager._verify_sha256(mfr_disk, models["pdf_extract_mfr.onnx"]["sha256"])

    def test_build_pinned_release_url(self) -> None:
        url = model_manager.build_pinned_release_url(
            "RandyXie04/doc-image-extractor", "models-v1", "pdf_extract_mfr.onnx"
        )
        assert (
            url
            == "https://github.com/RandyXie04/doc-image-extractor/releases/download/models-v1/pdf_extract_mfr.onnx"
        )

    def test_ensure_onnx_model_from_manifest_pinned_tag_and_sha256(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        payload = b"onnx-binary-payload-v1"
        digest = hashlib.sha256(payload).hexdigest()
        manifest_file = tmp_path / "models_manifest.json"
        manifest_file.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "github_repo": "RandyXie04/doc-image-extractor",
                    "models": {
                        "pdf_extract_mfr.onnx": {
                            "filename": "pdf_extract_mfr.onnx",
                            "release_tag": "models-v1",
                            "sha256": digest,
                            "size_bytes": len(payload),
                            "required_on_startup": True,
                            "upstream_fallback_url": "https://example.com/fallback.onnx",
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr(model_manager, "_get_exact_model_path", lambda _name: None)
        monkeypatch.setattr(
            model_manager,
            "load_models_manifest",
            lambda: json.loads(manifest_file.read_text(encoding="utf-8")),
        )

        called_urls: list[str] = []

        def fake_download(
            url: str,
            dest_path: Path,
            max_retries: int = 5,
            verify_hash: bool = True,
            expected_sha256: str | None = None,
        ) -> None:
            called_urls.append(url)
            dest_path.write_bytes(payload)
            assert verify_hash is True
            assert expected_sha256 == digest
            assert model_manager._verify_sha256(dest_path, digest)

        with patch.object(model_manager, "download_file_with_progress", side_effect=fake_download):
            result = model_manager.ensure_onnx_model_from_manifest(
                "pdf_extract_mfr.onnx", dest_dir=tmp_path
            )

        assert result is not None
        assert result == tmp_path / "pdf_extract_mfr.onnx"
        assert result.read_bytes() == payload
        assert called_urls == [
            "https://github.com/RandyXie04/doc-image-extractor/releases/download/models-v1/pdf_extract_mfr.onnx"
        ]

    def test_ensure_onnx_model_falls_back_to_upstream_on_404(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        payload = b"upstream-onnx-bytes"
        digest = hashlib.sha256(payload).hexdigest()
        monkeypatch.setattr(model_manager, "_get_exact_model_path", lambda _name: None)
        monkeypatch.setattr(
            model_manager,
            "load_models_manifest",
            lambda: {
                "schema_version": 1,
                "github_repo": "RandyXie04/doc-image-extractor",
                "models": {
                    "pdf_extract_mfr.onnx": {
                        "filename": "pdf_extract_mfr.onnx",
                        "release_tag": "models-v1",
                        "sha256": digest,
                        "size_bytes": len(payload),
                        "required_on_startup": True,
                        "upstream_fallback_url": "https://mirror.example.org/mfr.onnx",
                    }
                },
            },
        )

        attempts: list[str] = []

        def fake_download(url: str, dest_path: Path, **_kwargs) -> None:
            attempts.append(url)
            if "github.com" in url:
                raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)  # type: ignore[arg-type]
            dest_path.write_bytes(payload)

        with patch.object(model_manager, "download_file_with_progress", side_effect=fake_download):
            out = model_manager.ensure_onnx_model_from_manifest(
                "pdf_extract_mfr.onnx", dest_dir=tmp_path
            )

        assert out == tmp_path / "pdf_extract_mfr.onnx"
        assert attempts == [
            "https://github.com/RandyXie04/doc-image-extractor/releases/download/models-v1/pdf_extract_mfr.onnx",
            "https://mirror.example.org/mfr.onnx",
        ]

    def test_verify_sha256_rejects_corrupted_file(self, tmp_path: Path) -> None:
        bad_file = tmp_path / "corrupt.onnx"
        bad_file.write_bytes(b"corrupted")
        assert model_manager._verify_sha256(bad_file, "0" * 64) is False

    def test_ensure_manifest_models_skips_when_env_set(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SKIP_MODEL_DOWNLOAD", "1")
        assert model_manager.ensure_manifest_models() == {}


class TestFormulaMfrOnnxPredictorUnit:
    """Unit tests for MFR preprocessing, ByteLevel fallback decoding, and LaTeX cleanup."""

    def _build_dummy_char_meta(self) -> dict:
        return {
            "fast_tokenizer_file": {
                "version": "1.0",
                "added_tokens": [
                    {"id": 0, "content": "<s>", "special": True},
                    {"id": 1, "content": "<pad>", "special": True},
                    {"id": 2, "content": "</s>", "special": True},
                    {"id": 3, "content": "<unk>", "special": True},
                ],
                "normalizer": None,
                "pre_tokenizer": {"type": "ByteLevel", "add_prefix_space": False},
                "post_processor": None,
                "decoder": {"type": "ByteLevel", "add_prefix_space": True},
                "model": {
                    "type": "BPE",
                    "vocab": {
                        "<s>": 0,
                        "<pad>": 1,
                        "</s>": 2,
                        "<unk>": 3,
                        "\\frac": 4,
                        "{": 5,
                        "a": 6,
                        "}": 7,
                        "b": 8,
                        "Ġ": 9,
                    },
                    "merges": [],
                },
            }
        }

    def test_embedded_bpe_decoder_pure_python_fallback(self) -> None:
        decoder = _EmbeddedBpeDecoder(self._build_dummy_char_meta())
        decoder._fast_tokenizer = None  # Force pure-Python fallback path
        decoded = decoder.decode([0, 4, 9, 5, 6, 7, 5, 8, 7, 2, 6, 6])
        assert decoded == "\\frac {a}{b}"

    def test_clean_mfr_latex_balances_and_normalizes(self) -> None:
        # Unclosed single-row aligned is balanced, then unwrapped into flat single-line LaTeX
        raw = r"\ \begin{aligned} x ^ 2 + \frac { 1 } { 2 }"
        cleaned = clean_mfr_latex(raw)
        assert cleaned == r"x^2 + \frac{1}{2}"

        # Multi-row aligned is preserved intact
        multiline = r"\begin{aligned} a &= 1 \\ b &= 2 \\ \end{aligned}"
        cleaned_multi = clean_mfr_latex(multiline)
        assert r"\begin{aligned}" in cleaned_multi
        assert r"a &= 1 \\ b &= 2" in cleaned_multi

        unbalanced = r"\left( x + 1"
        assert clean_mfr_latex(unbalanced) == "( x + 1"

    def test_clean_mfr_latex_publisher_grade_repairs(self) -> None:
        # User screenshot case: dangling prescript, empty \boldsymbol{}, orphan '& {}', \left[\begin{matrix}...\right]
        screenshot_raw = (
            r"_{0}^{2} T\boldsymbol{} & {} = \left[ \begin{matrix}"
            r"{c_{\phi}} & {- s_{\phi}} & {0} & {x} \\ "
            r"{s_{\phi}} & {c_{\phi}} & {0} & {y} \\ "
            r"{0} & {0} & {1} & {0} \\ "
            r"{0} & {0} & {0} & {1} \\ \end{matrix} \right]"
        )
        repaired = clean_mfr_latex(screenshot_raw)
        assert repaired.startswith("{}_{0}^{2} T = \\begin{bmatrix}")
        assert "\\boldsymbol{}" not in repaired
        assert "& {}" not in repaired
        assert "\\\\ \\end{bmatrix}" not in repaired

        # PP-FormulaNet_plus-M single-row aligned + double-nested subscripts + prescript
        m_raw = (
            r"\begin{aligned} &^0_3\boldsymbol{T} = \begin{bmatrix}"
            r"c_{_{123}} & -s_{_{123}} & 0 & l_{_1}c_{_1} + l_{_2}c_{_{12}} \\"
            r"0 & 0 & 0 & 1\end{bmatrix}\\ \end{aligned}"
        )
        m_clean = clean_mfr_latex(m_raw)
        assert m_clean.startswith("{}^0_3\\boldsymbol{T} = \\begin{bmatrix}")
        assert "c_{123}" in m_clean
        assert "l_{1}c_{1}" in m_clean
        assert "c_{12}" in m_clean
        assert "_{_" not in m_clean

        # Spaced digits, decimals, Roman units, and over-braced infix operators
        assert clean_mfr_latex(r"1 8 5 \mathrm{m m} \times 1 5 . 3 \%") == r"185 \mathrm{mm} \times 15.3 \%"
        assert (
            clean_mfr_latex(r"e ( t ) { = } \theta _ { \mathrm { d } ( t ) } { - } \theta ( t )")
            == r"e ( t ) = \theta_{\mathrm{d} ( t )} - \theta ( t )"
        )

    def test_rgba_transparent_image_flattens_to_white(self) -> None:
        rgba = Image.new("RGBA", (80, 40), (0, 0, 0, 0))
        d = ImageDraw.Draw(rgba)
        d.line([(10, 20), (70, 20)], fill=(0, 0, 0, 255), width=3)
        rgb = FormulaMfrOnnxPredictor._to_rgb_pil(rgba)
        assert rgb.mode == "RGB"
        assert rgb.getpixel((0, 0)) == (255, 255, 255)

    def test_blank_image_short_circuits_without_session_run(self, tmp_path: Path) -> None:
        dummy_onnx = tmp_path / "dummy.onnx"
        dummy_onnx.write_bytes(b"stub")
        mock_sess = MagicMock()
        mock_inp = MagicMock()
        mock_inp.name = "x"
        mock_out = MagicMock()
        mock_out.name = "fetch_name_0"
        mock_sess.get_inputs.return_value = [mock_inp]
        mock_sess.get_outputs.return_value = [mock_out]
        mock_sess.get_providers.return_value = ["CPUExecutionProvider"]
        mock_meta = MagicMock()
        mock_meta.custom_metadata_map = {"character": json.dumps(self._build_dummy_char_meta())}
        mock_sess.get_modelmeta.return_value = mock_meta

        with patch("onnxruntime.InferenceSession", return_value=mock_sess):
            predictor = FormulaMfrOnnxPredictor(
                model_path=dummy_onnx, providers=["CPUExecutionProvider"]
            )

        blank_buf = io.BytesIO()
        Image.new("RGB", (120, 40), (255, 255, 255)).save(blank_buf, format="PNG")
        assert predictor.predict(blank_buf.getvalue()) == ""
        mock_sess.run.assert_not_called()

        # Non-blank formula crop runs ORT session and decodes tokens
        ink_img = Image.new("RGB", (160, 60), (255, 255, 255))
        ImageDraw.Draw(ink_img).text((20, 20), "a / b", fill=(0, 0, 0))
        tensor = predictor.preprocess(ink_img)
        assert tensor.shape == (1, 1, 384, 384)
        assert tensor.dtype == np.float32

        mock_sess.run.return_value = [np.array([[0, 4, 5, 6, 7, 5, 8, 7, 2]], dtype=np.int64)]
        assert predictor.predict(ink_img) == r"\frac{a}{b}"
        mock_sess.run.assert_called_once()

    def test_real_local_mfr_onnx_inference_if_present(self) -> None:
        onnx_path = PATHS.models_dir / "pdf_extract_mfr.onnx"
        if not onnx_path.is_file():
            pytest.skip("models/pdf_extract_mfr.onnx not present on disk.")
        img = Image.new("RGB", (320, 90), (255, 255, 255))
        ImageDraw.Draw(img).text((30, 35), "x + y = z", fill=(0, 0, 0))
        buf = io.BytesIO()
        img.save(buf, format="PNG")

        predictor = FormulaMfrOnnxPredictor(model_path=onnx_path, providers=["CPUExecutionProvider"])
        latex = predictor.predict(buf.getvalue())
        assert isinstance(latex, str)
        assert len(latex) > 0


class TestLatexStudioApiAndFrontendContract:
    """Verifies POST /api/latex_studio/recognize, plugin registry, and UI contract."""

    @pytest.mark.asyncio
    async def test_recognize_endpoint_success_and_schema(self, monkeypatch: pytest.MonkeyPatch) -> None:
        mock_pred = MagicMock()
        mock_pred.active_provider = "CPUExecutionProvider"
        mock_pred.predict.return_value = r"\frac{1}{2} x^{2}"
        monkeypatch.setattr(formula_router, "get_formula_mfr_predictor", lambda: mock_pred)

        buf = io.BytesIO()
        Image.new("RGB", (100, 40), (255, 255, 255)).save(buf, format="PNG")
        buf.seek(0)

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(
                "/api/latex_studio/recognize",
                files={"file": ("formula.png", buf.getvalue(), "image/png")},
            )

        assert resp.status_code == 200
        parsed = LatexStudioRecognizeResponse.model_validate(resp.json())
        assert parsed.latex == r"\frac{1}{2} x^{2}"
        assert "<math" in parsed.mathml
        assert parsed.engine == "pdf_extract_mfr.onnx"
        assert parsed.active_provider == "CPUExecutionProvider"

    @pytest.mark.asyncio
    async def test_recognize_endpoint_rejects_bad_ext_and_blank(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mock_pred = MagicMock()
        mock_pred.active_provider = "CPUExecutionProvider"
        mock_pred.predict.return_value = ""
        monkeypatch.setattr(formula_router, "get_formula_mfr_predictor", lambda: mock_pred)

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            bad_ext = await client.post(
                "/api/latex_studio/recognize",
                files={"file": ("notes.txt", b"hello", "text/plain")},
            )
            assert bad_ext.status_code == 400

            empty_file = await client.post(
                "/api/latex_studio/recognize",
                files={"file": ("empty.png", b"", "image/png")},
            )
            assert empty_file.status_code == 400

            blank_img = await client.post(
                "/api/latex_studio/recognize",
                files={"file": ("blank.png", b"not-empty-bytes", "image/png")},
            )
            assert blank_img.status_code == 422

    @pytest.mark.asyncio
    async def test_recognize_endpoint_returns_503_when_model_missing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _missing() -> None:
            raise FileNotFoundError("pdf_extract_mfr.onnx missing")

        monkeypatch.setattr(formula_router, "get_formula_mfr_predictor", _missing)

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(
                "/api/latex_studio/recognize",
                files={"file": ("formula.png", b"png-bytes", "image/png")},
            )
        assert resp.status_code == 503

    @pytest.mark.asyncio
    async def test_plugin_spec_and_latex_studio_html_presets(self) -> None:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/api/system/plugins")
        assert resp.status_code == 200
        plugins = {p["id"]: p for p in resp.json()["plugins"]}
        assert plugins["latex_studio"]["api_prefix"] == "/api/latex_studio/recognize"
        assert plugins["latex_studio"]["requires_gpu"] is True

        html_text = (PATHS.root / "src" / "web" / "static" / "latex_studio.html").read_text(
            encoding="utf-8"
        )
        assert 'id="ocrEngineSelect"' in html_text
        assert "ocrEngine: 'local_onnx'" in html_text
        assert "/api/latex_studio/recognize" in html_text
        assert "models: ['gemini-4-hydrogen', 'gemini-4-neon', 'gemini-4-argon']" in html_text
        assert "models: ['gpt-6.2-sol', 'gpt-6.2-astra', 'gpt-6-luna']" in html_text
        assert "models: ['claude-sonnet-5-5', 'claude-opus-5-5', 'claude-haiku-5-5']" in html_text
        assert "function dataUrlToBlob(" in html_text
        assert "fetch(srcDataUrl)" not in html_text

        bat_bytes = (PATHS.root / "start_app.bat").read_bytes()
        assert b"\r\n" in bat_bytes
        assert b"pdf_extract_mfr.onnx" in bat_bytes
        assert b"All 5 required models are present." in bat_bytes
