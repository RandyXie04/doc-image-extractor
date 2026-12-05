# -*- coding: utf-8 -*-
"""
Frontend UI Hygiene, Accessibility & Path Privacy Regression Tests
==================================================================
Verifies:
1. Zero residual Emoji characters across all static HTML and JS files.
2. Critical DOM IDs and upload format/anchor constraints are preserved.
3. Removed step descriptions, redundant hints, and `.page-lead` elements stay absent.
4. `pod_studio.html` dropzone keyboard accessibility and native `<details>` audit items.
5. `output.js` masks host directory paths and displays basenames only.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
STATIC_DIR = REPO_ROOT / "src" / "web" / "static"

EMOJI_PATTERN = re.compile(
    r"[\U0001F300-\U0001F9FF\U0001FA00-\U0001FAFF\u2600-\u27BF\uFE0F]"
)


class TestFrontendUIHygiene(unittest.TestCase):
    """Static regression checks for cleaned UI copy, accessibility, and path privacy."""

    def test_no_residual_emojis_in_static_html_and_js(self) -> None:
        asset_files = sorted(
            [*STATIC_DIR.rglob("*.html"), *STATIC_DIR.rglob("*.js")]
        )
        self.assertGreater(len(asset_files), 0)

        offenders: list[str] = []
        for path in asset_files:
            content = path.read_text(encoding="utf-8")
            for line_no, line in enumerate(content.splitlines(), 1):
                matches = EMOJI_PATTERN.findall(line)
                if matches:
                    rel = path.relative_to(REPO_ROOT)
                    offenders.append(f"{rel}:{line_no} -> {matches}")

        self.assertEqual(offenders, [], f"Residual emojis found: {offenders}")

    def test_ocr_pipeline_required_ids_and_clean_copy(self) -> None:
        html = (STATIC_DIR / "ocr_pipeline.html").read_text(encoding="utf-8")

        for required_id in (
            'id="fileNameDisplay"',
            'id="preconditionAlert"',
            'id="preconditionText"',
            'id="gemmaFontSuggestBtn"',
        ):
            self.assertIn(required_id, html)

        self.assertIn('aria-current="step"', html)
        self.assertIn("點擊或拖曳上傳 PDF", html)
        self.assertIn("請先上傳 PDF", html)
        self.assertIn("進階版面與裁切設定", html)
        self.assertIn("頻率與版面分布", html)

        for forbidden in (
            "step1Desc",
            "step2Desc",
            "step3Desc",
            "step4Desc",
            "advancedSummaryText",
            "engineerSummaryText",
            "請先於左側",
            "頻率与",
            'class="empty-subtitle"',
        ):
            self.assertNotIn(forbidden, html)

    def test_pod_studio_accessibility_and_clean_markup(self) -> None:
        html = (STATIC_DIR / "pod_studio.html").read_text(encoding="utf-8")

        self.assertIn('id="seedDropZone" role="button" tabindex="0"', html)
        self.assertIn('id="pdfDropZone" role="button" tabindex="0"', html)
        self.assertIn("seedDropZone.onkeydown", html)
        self.assertIn("pdfDropZone.onkeydown", html)
        self.assertIn('<details class="audit-item"', html)
        self.assertIn('<summary class="audit-item-summary">', html)
        self.assertIn("【人工整稿截止】", html)
        self.assertIn("${toolbox.DOWNLOAD_ICON || ''}下載初稿 Word", html)

        for forbidden in (
            "比對人工修整章節並推導排版藍圖",
            "樣式外推與 CJK 骨架守恆驗收",
            "✓ <strong>審計合格",
        ):
            self.assertNotIn(forbidden, html)

    def test_page_lead_removed_and_constraints_preserved(self) -> None:
        for page_name in (
            "index.html",
            "formula.html",
            "founder_repair.html",
            "extract_images.html",
            "latex_studio.html",
        ):
            html = (STATIC_DIR / page_name).read_text(encoding="utf-8")
            self.assertNotIn('class="page-lead"', html, f"{page_name} still has .page-lead")

        for dual_format_page in ("founder_repair.html", "extract_images.html"):
            html = (STATIC_DIR / dual_format_page).read_text(encoding="utf-8")
            self.assertIn("支援 .pdf、.docx", html)

    def test_toolbox_css_has_no_global_hide_hack(self) -> None:
        css = (STATIC_DIR / "toolbox.css").read_text(encoding="utf-8")
        self.assertNotIn(".step-desc,\n.trigger-summary", css)
        self.assertIn("[data-theme=\"dark\"] .back-link", css)

    def test_output_js_exposes_basename_only_in_ui(self) -> None:
        js = (STATIC_DIR / "js" / "output.js").read_text(encoding="utf-8")
        self.assertIn("function extractBasename(", js)
        self.assertIn("const savedName = extractBasename(result.saved_path", js)
        self.assertIn("tb.escape(savedName)", js)
        self.assertIn("tb.notify('已儲存：' + savedName", js)
        self.assertIn("openFolder(result.saved_path)", js)
        self.assertNotIn("tb.escape(result.saved_path)", js)
        self.assertNotIn("'已儲存：' + result.saved_path", js)


    def test_latex_studio_shell_a11y_and_csp(self) -> None:
        html = (STATIC_DIR / "latex_studio.html").read_text(encoding="utf-8")

        for required in (
            '/static/sidebar.css',
            '/static/toolbox.css',
            '/static/sidebar.js',
            '/static/js/viewport_manager.js',
            "document.documentElement.setAttribute('data-theme',t)",
            '<header class="page-head',
            'class="back-link"',
            '<dialog id="apiModal"',
            '<dialog id="shortcutsModal"',
            'role="tablist"',
            'role="tab"',
            'role="tabpanel"',
            "connect-src 'self'",
        ):
            self.assertIn(required, html)

        self.assertNotIn("<main", html)
        self.assertFalse((STATIC_DIR / "LaTex-Live-AI-Studio.html").exists())


if __name__ == "__main__":
    unittest.main()
