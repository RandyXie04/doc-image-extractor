# -*- coding: utf-8 -*-
"""
tests/test_formula_enhancements.py
==================================
Unit tests for `src/extraction/formula_enhancements.py` and 300 DPI physical
export integration in `src/extraction/formula_exporter.py`:
  1. `should_keep_formula` inline complexity whitelist & isolated retention.
  2. `merge_isolated_formula_number` right-side equation number detection, spaced
     multi-token grouping, CropBox offset handling, dual-column gap guard, and
     scanned PDF / None graceful fallback.
  3. `render_high_dpi_formula_crop` & `export_highres_png` 300 DPI physical sizing,
     proportional InDesign fidelity, DPI floor (>= 200), embedded PNG DPI metadata,
     and raster fallback.
"""

from __future__ import annotations

from pathlib import Path

import fitz
from PIL import Image
import pytest

from src.extraction.contracts import FormulaDetectionContract
from src.extraction.formula_enhancements import (
    deduplicate_nested_isolated_detections,
    filter_non_formula_isolated_detections,
    is_complex_inline_formula,
    merge_isolated_formula_number,
    merge_multiline_isolated_detections,
    render_high_dpi_formula_crop,
    should_keep_formula,
)
from src.extraction.formula_exporter import export_highres_png


# ============================================================================
# 1. Inline Whitelist & Isolated Retention
# ============================================================================

class TestShouldKeepFormula:
    """Verifies inline complexity whitelist and unconditional isolated retention."""

    @pytest.mark.parametrize(
        "latex",
        [
            "",
            "   ",
            "x^2",
            "a_1",
            "+",
            "-",
            "=",
            "f(x) = ax + b",
            "E = mc^2",
        ],
    )
    def test_isolated_always_kept_even_when_empty_or_simple(self, latex: str) -> None:
        assert should_keep_formula(1, latex) is True

    @pytest.mark.parametrize(
        "latex",
        [
            "",
            "   ",
            "x^2",
            "a_1",
            "+",
            "-",
            "=",
            "f(x) = ax + b",
        ],
    )
    def test_simple_inline_filtered_out(self, latex: str) -> None:
        assert should_keep_formula(0, latex) is False

    @pytest.mark.parametrize(
        "latex",
        [
            r"\frac{a}{b}",
            r"\dfrac{1}{2}",
            r"\sqrt{x+1}",
            r"\sum_{i=1}^{n} x_i",
            r"\int_{0}^{1} x \, dx",
            r"\lim_{x \to 0} \frac{\sin x}{x}",
            r"\begin{pmatrix} 1 & 2 \\ 3 & 4 \end{pmatrix}",
            r"\left( x + y \right)",
            r"\overline{x}",
            r"\vec{v}",
            "√d_k",
            "G(t) = ∑_{i=1}^t g_i",
            "x_i^2",
        ],
    )
    def test_complex_inline_kept(self, latex: str) -> None:
        assert should_keep_formula(0, latex) is True


# ============================================================================
# 2. Right-Side Equation Number Merging
# ============================================================================

class TestMergeIsolatedFormulaNumber:
    """Verifies right-side equation number scanning and geometric edge cases."""

    @pytest.mark.parametrize("eq_num", ["(1.1)", "[2]", "(3-1)", "（2.3a）"])
    def test_merges_right_side_equation_numbers(self, eq_num: str) -> None:
        doc = fitz.open()
        page = doc.new_page(width=595, height=842)
        dpi = 150.0
        scale = dpi / 72.0

        # Formula rect in points: (120, 200, 320, 230)
        # Equation number to the right at points (440, 220)
        font_name = "china-t" if "（" in eq_num else "helv"
        page.insert_text((440, 220), eq_num, fontname=font_name, fontsize=12)

        formula_box_px = (120.0 * scale, 200.0 * scale, 320.0 * scale, 230.0 * scale)
        merged = merge_isolated_formula_number(page, formula_box_px, class_id=1, dpi=dpi)

        assert merged[0] == pytest.approx(formula_box_px[0], abs=0.1)
        assert merged[2] > formula_box_px[2]
        assert merged[2] >= 440.0 * scale
        doc.close()

    def test_merges_spaced_multi_token_equation_number(self) -> None:
        doc = fitz.open()
        page = doc.new_page(width=595, height=842)
        dpi = 150.0
        scale = dpi / 72.0

        # Insert spaced tokens "( 1.1 )" on same baseline
        page.insert_text((440, 220), "(", fontsize=12)
        page.insert_text((446, 220), "1.1", fontsize=12)
        page.insert_text((466, 220), ")", fontsize=12)

        formula_box_px = (120.0 * scale, 200.0 * scale, 320.0 * scale, 230.0 * scale)
        merged = merge_isolated_formula_number(page, formula_box_px, class_id=1, dpi=dpi)

        assert merged[2] >= 466.0 * scale
        doc.close()

    def test_respects_nonzero_cropbox_offset(self) -> None:
        doc = fitz.open()
        page = doc.new_page(width=600, height=850)
        page.set_cropbox(fitz.Rect(50, 50, 550, 800))
        dpi = 150.0
        scale = dpi / 72.0

        # PyMuPDF normalizes page.rect to CropBox size (500x750); place "(1.2)" at (400, 170)
        page.insert_text((400, 170), "(1.2)", fontsize=12)
        formula_box_px = (100.0 * scale, 155.0 * scale, 280.0 * scale, 185.0 * scale)
        merged = merge_isolated_formula_number(page, formula_box_px, class_id=1, dpi=dpi)
        assert merged[2] >= 400.0 * scale
        doc.close()

        # Also verify explicit non-zero rect.x0 / rect.y0 origin offset subtraction
        class _OffsetRect:
            x0 = 50.0
            y0 = 50.0
            width = 500.0
            height = 750.0

        class _OffsetPage:
            rect = _OffsetRect()

            def get_text(self, option: str) -> list[tuple[float, float, float, float, str, int, int, int]]:
                return [(450.0, 208.0, 480.0, 224.0, "(1.2)", 0, 0, 0)]

        merged_offset = merge_isolated_formula_number(
            _OffsetPage(), formula_box_px, class_id=1, dpi=dpi
        )
        assert merged_offset[2] == pytest.approx((480.0 - 50.0) * scale, abs=0.1)

    def test_ignores_inline_class_zero(self) -> None:
        doc = fitz.open()
        page = doc.new_page(width=595, height=842)
        page.insert_text((440, 220), "(1.1)", fontsize=12)

        box = (100.0, 400.0, 300.0, 460.0)
        assert merge_isolated_formula_number(page, box, class_id=0, dpi=150.0) == box
        doc.close()

    def test_dual_column_gap_guard_skips_distant_number(self) -> None:
        doc = fitz.open()
        page = doc.new_page(width=600, height=800)
        dpi = 150.0
        scale = dpi / 72.0

        # Left column ends at x=200pt; number is far away at x=500pt (gap = 300pt = 50% width)
        page.insert_text((500, 220), "(9.1)", fontsize=12)
        formula_box_px = (50.0 * scale, 200.0 * scale, 200.0 * scale, 230.0 * scale)

        merged = merge_isolated_formula_number(
            page,
            formula_box_px,
            class_id=1,
            dpi=dpi,
            max_horizontal_gap_ratio=0.20,
        )
        assert merged == formula_box_px
        doc.close()

    def test_ignores_number_on_different_vertical_line(self) -> None:
        doc = fitz.open()
        page = doc.new_page(width=595, height=842)
        dpi = 150.0
        scale = dpi / 72.0

        # Number is 100pt lower than the formula
        page.insert_text((440, 340), "(1.1)", fontsize=12)
        formula_box_px = (120.0 * scale, 200.0 * scale, 320.0 * scale, 230.0 * scale)

        assert merge_isolated_formula_number(page, formula_box_px, class_id=1, dpi=dpi) == formula_box_px
        doc.close()

    def test_graceful_fallback_on_blank_pdf_and_none_page(self) -> None:
        box = (50.0, 100.0, 250.0, 140.0)
        assert merge_isolated_formula_number(None, box, class_id=1, dpi=150.0) == box

        doc = fitz.open()
        page = doc.new_page(width=595, height=842)
        assert merge_isolated_formula_number(page, box, class_id=1, dpi=150.0) == box
        doc.close()


# ============================================================================
# 3. Physical 300 DPI Rendering & Export
# ============================================================================

class TestHighDpiPhysicalExport:
    """Verifies physical 300 DPI output dimensions, InDesign proportion fidelity, and metadata."""

    def test_vector_crop_physical_dimensions_and_dpi_metadata(self, tmp_path: Path) -> None:
        doc = fitz.open()
        page = doc.new_page(width=595, height=842)
        # 144pt x 72pt = 2" x 1" -> at 300 DPI must be 600px x 300px
        page.draw_rect(fitz.Rect(72, 72, 216, 144), color=(0, 0, 1), fill=(0, 0, 1))

        detect_dpi = 150.0
        scale = detect_dpi / 72.0
        box_px = (72.0 * scale, 72.0 * scale, 216.0 * scale, 144.0 * scale)

        crop_img, actual_dpi = render_high_dpi_formula_crop(
            page, box_px, detect_dpi=detect_dpi, target_dpi=300
        )
        assert actual_dpi == 300
        assert abs(crop_img.width - 600) <= 2
        assert abs(crop_img.height - 300) <= 2

        out_png = tmp_path / "vector_300dpi.png"
        export_highres_png(
            out_png,
            Image.new("RGB", (300, 150), (255, 255, 255)),
            box_px,
            pdf_page=page,
            dpi=detect_dpi,
            target_dpi=300,
        )
        with Image.open(out_png) as im:
            assert abs(im.width - 600) <= 2
            assert abs(im.height - 300) <= 2
            dpi_x, dpi_y = im.info["dpi"]
            assert dpi_x == pytest.approx(300.0, abs=1.0)
            assert dpi_y == pytest.approx(300.0, abs=1.0)
        doc.close()

    def test_proportional_indesign_fidelity_across_different_widths(self, tmp_path: Path) -> None:
        doc = fitz.open()
        page = doc.new_page(width=595, height=842)
        detect_dpi = 150.0
        scale = detect_dpi / 72.0

        # Formula A: 1 inch wide (72pt); Formula B: 3 inches wide (216pt)
        box_a_px = (50 * scale, 100 * scale, 122 * scale, 136 * scale)
        box_b_px = (50 * scale, 200 * scale, 266 * scale, 236 * scale)

        out_a = tmp_path / "eq_a.png"
        out_b = tmp_path / "eq_b.png"
        dummy = Image.new("RGB", (10, 10), (255, 255, 255))

        export_highres_png(out_a, dummy, box_a_px, pdf_page=page, dpi=detect_dpi, target_dpi=300)
        export_highres_png(out_b, dummy, box_b_px, pdf_page=page, dpi=detect_dpi, target_dpi=300)

        with Image.open(out_a) as im_a, Image.open(out_b) as im_b:
            assert abs(im_a.width - 300) <= 2
            assert abs(im_b.width - 900) <= 2
            assert (im_b.width / im_a.width) == pytest.approx(3.0, abs=0.02)
        doc.close()

    def test_target_dpi_floor_at_200(self) -> None:
        doc = fitz.open()
        page = doc.new_page(width=595, height=842)
        detect_dpi = 150.0
        scale = detect_dpi / 72.0
        box_px = (72.0 * scale, 72.0 * scale, 144.0 * scale, 144.0 * scale)

        crop_img, actual_dpi = render_high_dpi_formula_crop(
            page, box_px, detect_dpi=detect_dpi, target_dpi=100
        )
        assert actual_dpi == 200
        assert abs(crop_img.width - 200) <= 2
        doc.close()

    def test_raster_fallback_scales_by_dpi_ratio_and_writes_metadata(self, tmp_path: Path) -> None:
        crop = Image.new("RGB", (100, 40), (240, 240, 240))
        out_png = tmp_path / "raster_300dpi.png"

        export_highres_png(
            out_png,
            crop,
            (0, 0, 100, 40),
            pdf_page=None,
            dpi=150.0,
            target_dpi=300,
        )
        with Image.open(out_png) as im:
            assert im.size == (200, 80)
            dpi_x, dpi_y = im.info["dpi"]
            assert dpi_x == pytest.approx(300.0, abs=1.0)
            assert dpi_y == pytest.approx(300.0, abs=1.0)


# ============================================================================
# 4. Audit Fixes v2: Wide Gap, Overlap, Nested Dedup, Multiline, Inline & FP
# ============================================================================

class TestEquationNumberEdgeCasesV2:
    """Verifies long single-column gaps, dual-column prose guard, and left-overlap."""

    def test_merges_wide_single_column_gap_up_to_65_percent(self) -> None:
        doc = fitz.open()
        page = doc.new_page(width=600, height=800)
        dpi = 150.0
        scale = dpi / 72.0

        # Short left-aligned formula ends at x=120pt (20%); number at x=495pt (gap = 62.5%)
        page.insert_text((495, 220), "(2.14)", fontsize=12)
        formula_box_px = (60.0 * scale, 200.0 * scale, 120.0 * scale, 230.0 * scale)

        merged = merge_isolated_formula_number(page, formula_box_px, class_id=1, dpi=dpi)
        assert merged[2] >= 495.0 * scale
        doc.close()

    def test_dual_column_intervening_prose_blocks_merge(self) -> None:
        doc = fitz.open()
        page = doc.new_page(width=600, height=800)
        dpi = 150.0
        scale = dpi / 72.0

        # Left column formula ends at x=180pt; right column has prose at x=320pt and number at x=510pt
        page.insert_text((320, 220), "where x denotes state", fontsize=11)
        page.insert_text((510, 220), "(4.2)", fontsize=12)
        formula_box_px = (60.0 * scale, 200.0 * scale, 180.0 * scale, 230.0 * scale)

        merged = merge_isolated_formula_number(page, formula_box_px, class_id=1, dpi=dpi)
        assert merged == formula_box_px
        doc.close()

    def test_partial_left_overlap_completes_equation_number(self) -> None:
        doc = fitz.open()
        page = doc.new_page(width=541, height=754)
        dpi = 150.0
        scale = dpi / 72.0

        # Simulate p223_eq_00000: wide formula ends at 892.9px while "(12.1)" starts at 880.6px
        num_x_pt = 880.6 / scale
        page.insert_text((num_x_pt, 524), "(12.1)", fontsize=12)
        formula_box_px = (195.0, 505.0 * scale, 892.9, 530.0 * scale)

        merged = merge_isolated_formula_number(page, formula_box_px, class_id=1, dpi=dpi)
        assert merged[2] > formula_box_px[2]
        assert merged[2] >= (num_x_pt + 25.0) * scale
        doc.close()


class TestNestedDeduplicationAndMultilineMerge:
    """Verifies parent-child IoS deduplication and unbracketed multi-line merging."""

    def test_drops_parent_when_covering_two_numbered_children(self) -> None:
        doc = fitz.open()
        page = doc.new_page(width=600, height=800)
        dpi = 150.0
        scale = dpi / 72.0

        page.insert_text((480, 120), "(2.34)", fontsize=12)
        page.insert_text((480, 165), "(2.35)", fontsize=12)

        parent = FormulaDetectionContract(
            box=(80.0 * scale, 100.0 * scale, 320.0 * scale, 180.0 * scale),
            score=0.90,
            category="isolated",
            class_id=1,
        )
        child1 = FormulaDetectionContract(
            box=(82.0 * scale, 102.0 * scale, 315.0 * scale, 132.0 * scale),
            score=0.92,
            category="isolated",
            class_id=1,
        )
        child2 = FormulaDetectionContract(
            box=(82.0 * scale, 147.0 * scale, 260.0 * scale, 177.0 * scale),
            score=0.91,
            category="isolated",
            class_id=1,
        )

        kept = deduplicate_nested_isolated_detections([parent, child1, child2], page, dpi=dpi)
        assert len(kept) == 2
        assert kept[0].box == child1.box
        assert kept[1].box == child2.box
        doc.close()

    def test_keeps_parent_when_single_multiline_system_with_fragment(self) -> None:
        doc = fitz.open()
        page = doc.new_page(width=600, height=800)
        dpi = 150.0
        scale = dpi / 72.0

        page.insert_text((480, 145), "(16.3)", fontsize=12)
        parent = FormulaDetectionContract(
            box=(80.0 * scale, 100.0 * scale, 320.0 * scale, 220.0 * scale),
            score=0.95,
            category="isolated",
            class_id=1,
        )
        child_frag = FormulaDetectionContract(
            box=(85.0 * scale, 185.0 * scale, 180.0 * scale, 212.0 * scale),
            score=0.88,
            category="isolated",
            class_id=1,
        )

        kept = deduplicate_nested_isolated_detections([parent, child_frag], page, dpi=dpi)
        assert len(kept) == 1
        assert kept[0].box == parent.box
        doc.close()

    def test_merges_multiline_system_sharing_single_number_and_blocks_distinct(self) -> None:
        doc = fitz.open()
        page = doc.new_page(width=600, height=800)
        dpi = 150.0
        scale = dpi / 72.0

        # Case A: 2-line system sharing (19.2)
        page.insert_text((480, 125), "(19.2)", fontsize=12)
        l1 = FormulaDetectionContract(
            box=(100.0 * scale, 100.0 * scale, 260.0 * scale, 125.0 * scale),
            score=0.92,
            category="isolated",
            class_id=1,
        )
        l2 = FormulaDetectionContract(
            box=(100.0 * scale, 132.0 * scale, 210.0 * scale, 152.0 * scale),
            score=0.89,
            category="isolated",
            class_id=1,
        )

        # Case B: Two separate equations (2.34) and (2.35) separated by 10pt
        page.insert_text((480, 315), "(2.34)", fontsize=12)
        page.insert_text((480, 345), "(2.35)", fontsize=12)
        e1 = FormulaDetectionContract(
            box=(100.0 * scale, 300.0 * scale, 240.0 * scale, 322.0 * scale),
            score=0.94,
            category="isolated",
            class_id=1,
        )
        e2 = FormulaDetectionContract(
            box=(100.0 * scale, 332.0 * scale, 220.0 * scale, 354.0 * scale),
            score=0.93,
            category="isolated",
            class_id=1,
        )

        # Case C: Two unnumbered boxes separated by Chinese prose
        page.insert_text((100, 535), "這是中間中文說明文字", fontname="china-t", fontsize=11)
        c1 = FormulaDetectionContract(
            box=(100.0 * scale, 500.0 * scale, 220.0 * scale, 520.0 * scale),
            score=0.90,
            category="isolated",
            class_id=1,
        )
        c2 = FormulaDetectionContract(
            box=(100.0 * scale, 538.0 * scale, 220.0 * scale, 558.0 * scale),
            score=0.90,
            category="isolated",
            class_id=1,
        )

        merged = merge_multiline_isolated_detections([l1, l2, e1, e2, c1, c2], page, dpi=dpi)
        assert len(merged) == 5
        assert merged[0].box == (100.0 * scale, 100.0 * scale, 260.0 * scale, 152.0 * scale)
        assert merged[1].box == e1.box
        assert merged[2].box == e2.box
        assert merged[3].box == c1.box
        assert merged[4].box == c2.box
        doc.close()


class TestStructuralInlineClassifierAndNonFormulaFilters:
    """Verifies PDF structural inline classification and diagram / wrapped-prose filtering."""

    def test_structural_inline_keeps_complex_and_drops_simple(self) -> None:
        doc = fitz.open()
        page = doc.new_page(width=600, height=800)
        dpi = 150.0
        scale = dpi / 72.0

        # Body prose line for median line-height baseline (~14pt)
        page.insert_text((60, 80), "Body prose baseline line for median calculation.", fontsize=11)

        # 1. Complex Unicode operator: √d_k
        page.insert_text((100, 140), "√", fontname="china-t", fontsize=11)
        page.insert_text((112, 140), "d", fontsize=11)
        page.insert_text((119, 143), "k", fontsize=7)
        box_sqrt = (98.0 * scale, 126.0 * scale, 128.0 * scale, 146.0 * scale)

        # 2. Simultaneous superscript + subscript: t_{x,1}^{(n)}
        page.insert_text((100, 200), "t", fontsize=11)
        page.insert_text((105, 195), "(n)", fontsize=6.5)
        page.insert_text((105, 204), "x,1", fontsize=6.5)
        box_supsub = (98.0 * scale, 186.0 * scale, 120.0 * scale, 208.0 * scale)

        # 3. Stacked inline fraction with vector bar
        page.insert_text((102, 250), "a", fontsize=9)
        page.draw_line(fitz.Point(100, 254), fitz.Point(116, 254), width=0.8)
        page.insert_text((102, 264), "b", fontsize=9)
        box_frac = (98.0 * scale, 240.0 * scale, 118.0 * scale, 268.0 * scale)

        # 4. Simple superscript only: x^2
        page.insert_text((250, 140), "x", fontsize=11)
        page.insert_text((256, 136), "2", fontsize=7)
        box_simple_sup = (248.0 * scale, 126.0 * scale, 264.0 * scale, 144.0 * scale)

        # 5. Simple subscript only: d_k
        page.insert_text((250, 200), "d", fontsize=11)
        page.insert_text((257, 203), "k", fontsize=7)
        box_simple_sub = (248.0 * scale, 188.0 * scale, 264.0 * scale, 206.0 * scale)

        dummy_crop = Image.new("RGB", (40, 24), (255, 255, 255))
        assert is_complex_inline_formula(dummy_crop, box_sqrt, page, dpi=dpi) is True
        assert is_complex_inline_formula(dummy_crop, box_supsub, page, dpi=dpi) is True
        assert is_complex_inline_formula(dummy_crop, box_frac, page, dpi=dpi) is True
        assert is_complex_inline_formula(dummy_crop, box_simple_sup, page, dpi=dpi) is False
        assert is_complex_inline_formula(dummy_crop, box_simple_sub, page, dpi=dpi) is False
        doc.close()

    def test_filters_colored_diagram_and_reclassifies_wrapped_prose_tail(self) -> None:
        doc = fitz.open()
        page = doc.new_page(width=600, height=800)
        dpi = 150.0
        scale = dpi / 72.0

        # Wrapped prose tail on line below CJK prose
        page.insert_text((60, 200), "描述線性系統狀態轉移方程式如下：", fontname="china-t", fontsize=11)
        page.insert_text((60, 218), "Ax(t) + Bu(t)。", fontname="china-t", fontsize=11)

        pix = page.get_pixmap(dpi=int(dpi))
        page_img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)

        # Paint a vivid red/blue diagram at bottom region [50..250, 400..460] px
        from PIL import ImageDraw

        draw = ImageDraw.Draw(page_img)
        draw.ellipse((70, 410, 120, 450), fill=(90, 100, 210), outline=(220, 20, 20), width=4)

        det_diag = FormulaDetectionContract(
            box=(50.0, 400.0, 250.0, 460.0),
            score=0.88,
            category="isolated",
            class_id=1,
        )
        det_tail = FormulaDetectionContract(
            box=(58.0 * scale, 205.0 * scale, 218.0 * scale, 222.0 * scale),
            score=0.85,
            category="isolated",
            class_id=1,
        )

        kept = filter_non_formula_isolated_detections([det_diag, det_tail], page_img, page, dpi=dpi)
        assert len(kept) == 1
        assert kept[0].class_id == 0
        assert kept[0].category == "inline"
        doc.close()
