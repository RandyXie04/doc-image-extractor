#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
OCR 生僻字後處理與可疑字元偵測模組
=============================================================================
功能說明：
1. 套用 founder_correction_dict.json 靜態校正字典，修復已知的 OCR 錯字。
2. 套用 clean_founder_text()，修復方正排版 CMap 編碼亂碼。
3. 偵測 OCR 輸出中的可疑字元（PUA 區、彝文區、CJK 相容區、替換字元 U+FFFD、
   零寬字元、罕見控制字元等），產出頁級覆核報告。
4. 產出格式化的 rare_char_review_report.txt 人工覆核清單。
"""

import os
import json
import datetime
import unicodedata
from pathlib import Path


from typing import Any, Optional

from src.extraction.contracts import MISSING_GLYPH_TOKEN

try:
    from src.utils.path_helper import strip_known_doc_extension
except ImportError:
    def strip_known_doc_extension(name: str) -> str:
        value = str(name or "").strip()
        lowered = value.lower()
        for ext in (".pdf", ".docx", ".doc", ".md", ".txt"):
            if lowered.endswith(ext) and len(value) > len(ext):
                return value[: -len(ext)]
        return value


def load_correction_dict(data_dir: str) -> dict:
    """載入標點規則／舊相容字典路徑（漢字替換已停用）。"""
    for sub in ("JSON", "Json"):
        dict_path = Path(data_dir) / sub / "founder_correction_dict.json"
        if dict_path.exists():
            try:
                with open(dict_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                return data if isinstance(data, dict) else {}
            except Exception as e:
                print(f"[Warning] 讀取 founder_correction_dict.json 失敗: {e}")
    return {}


def apply_corrections(text: str, corrections: dict) -> tuple:
    """
    A7-1 改制後此函式改為 no-op（嚴禁於 .md 階段替換任何漢字），
    標點規則改由 `docx_punctuation_processor.apply_punctuation_rules_to_docx` 於 .docx 完成後執行。
    """
    _ = corrections
    return text, []


def apply_founder_cleanup(text: str) -> str:
    """
    套用 clean_founder_text() 修復方正排版 CMap 編碼亂碼。
    若模組不可用則略過。
    """
    try:
        from src.founder_tools.fix_founder_fonts import clean_founder_text
        return clean_founder_text(text)
    except ImportError:
        return text


# ────────────────────────────────────────────────────────────────
# 可疑字元偵測規則
# ────────────────────────────────────────────────────────────────

# Unicode 範圍定義
_SUSPICIOUS_RANGES = [
    # PUA (Private Use Area) — 方正排版殘留
    (0xE000, 0xF8FF, "PUA 私用區 (方正排版殘留)"),
    # Supplementary PUA
    (0xF0000, 0xFFFFF, "PUA 補充區-A"),
    (0x100000, 0x10FFFF, "PUA 補充區-B"),
    # 彝文音節區 — 常見方正 GBK 映射錯誤
    (0xA000, 0xA4CF, "彝文音節區 (疑似方正 GBK 映射錯誤)"),
    # CJK 相容表意文字 — 可能是 OCR 誤判
    (0xF900, 0xFAFF, "CJK 相容表意文字區"),
]

# 單個特殊字元
_SUSPICIOUS_CHARS = {
    '\uFFFD': '替換字元 U+FFFD (OCR 無法辨識)',
    '\u200B': '零寬空格 U+200B',
    '\u200C': '零寬非連接符 U+200C',
    '\u200D': '零寬連接符 U+200D',
    '\uFEFF': 'BOM 標記 U+FEFF',
    '\u00AD': '軟連字號 U+00AD',
}


def _classify_char(ch: str):
    """判斷字元是否為可疑字元，回傳分類說明或 None。"""
    # 先檢查特殊單字元
    if ch in _SUSPICIOUS_CHARS:
        return _SUSPICIOUS_CHARS[ch]

    code = ord(ch)
    for start, end, desc in _SUSPICIOUS_RANGES:
        if start <= code <= end:
            return desc

    return None


def _resolve_char_metadata(ch: str) -> tuple[str, str]:
    if not ch:
        return "", "UNKNOWN"
    if len(ch) == 1:
        code_str = f"U+{ord(ch):04X}"
        try:
            name = unicodedata.name(ch, "UNKNOWN")
        except ValueError:
            name = "UNKNOWN"
        return code_str, name
    code_str = " ".join(f"U+{ord(c):04X}" for c in ch)
    return code_str, "MULTI_CHAR"


def normalize_rare_char_finding(raw: dict[str, Any]) -> dict[str, Any]:
    """Ensure every finding dict carries all standard audit keys without KeyError."""
    ch = str(raw.get("char") or raw.get("predicted_char") or "")
    auto_unicode, auto_name = _resolve_char_metadata(ch)

    raw_page = raw.get("page_num") if raw.get("page_num") is not None else raw.get("page", 0)
    try:
        page_num = int(raw_page) if raw_page is not None else 0
    except (TypeError, ValueError):
        page_num = 0

    raw_bbox = raw.get("bbox")
    bbox = [float(v) for v in raw_bbox[:4]] if isinstance(raw_bbox, (list, tuple)) and len(raw_bbox) >= 4 else None

    def _opt_float(val: Any) -> Optional[float]:
        if val is None:
            return None
        try:
            return round(float(val), 4)
        except (TypeError, ValueError):
            return None

    masked_as_raw = raw.get("masked_as")
    masked_as = str(masked_as_raw) if masked_as_raw else None
    default_category = (
        f"低信心生僻字 (已標記{MISSING_GLYPH_TOKEN})"
        if masked_as == MISSING_GLYPH_TOKEN
        else "可疑字元"
    )

    normalized: dict[str, Any] = {
        "page": page_num,
        "page_num": page_num,
        "unicode": str(raw.get("unicode") or auto_unicode),
        "char": ch,
        "char_name": str(raw.get("char_name") or auto_name),
        "category": str(raw.get("category") or default_category),
        "bbox": bbox,
        "char_conf": _opt_float(raw.get("char_conf")),
        "line_conf": _opt_float(raw.get("line_conf")),
        "masked_as": masked_as,
        "context": str(raw.get("context") or ""),
    }
    if "position" in raw:
        normalized["position"] = raw["position"]
    return normalized


def detect_suspicious_chars(text: str, page_num: int = 0, context_radius: int = 15) -> list:
    """
    掃描文字中的可疑字元，回傳偵測記錄列表。
    每筆記錄均包含完整標準鍵：
    page, page_num, char, unicode, char_name, category, bbox, char_conf, line_conf, masked_as, position, context
    """
    findings = []
    if not text:
        return findings

    for i, ch in enumerate(text):
        category = _classify_char(ch)
        if category:
            start = max(0, i - context_radius)
            end = min(len(text), i + context_radius + 1)
            context = text[start:end].replace('\n', '↵')

            marker_pos = i - start
            context_marked = context[:marker_pos] + f"【{ch}】" + context[marker_pos + 1:]

            unicode_str, char_name = _resolve_char_metadata(ch)
            findings.append(
                normalize_rare_char_finding({
                    "page": page_num,
                    "page_num": page_num,
                    "char": ch,
                    "unicode": unicode_str,
                    "char_name": char_name,
                    "category": category,
                    "bbox": None,
                    "char_conf": None,
                    "line_conf": None,
                    "masked_as": None,
                    "position": i,
                    "context": context_marked,
                })
            )

    return findings


def generate_rare_char_review_report(
    pdf_name: str,
    all_findings: list,
    correction_records: list,
    output_path: str,
    json_output_path: Optional[str] = None,
):
    """
    產出格式化的生僻字/可疑字元人工覆核報告。
    所有記錄自動補齊標準鍵 (`unicode`, `char`, `char_name`, `category`,
    `page_num`, `bbox`, `char_conf`, `line_conf`, `masked_as`, `context`)。
    """
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    normalized_findings = [
        normalize_rare_char_finding(f) for f in (all_findings or []) if isinstance(f, dict)
    ]

    # 統計
    total_suspicious = len(normalized_findings)
    total_corrected = sum(r.get("count", 0) for r in correction_records) if correction_records else 0
    pages_with_issues = len({f["page_num"] for f in normalized_findings}) if normalized_findings else 0

    # 按分類統計
    category_counts: dict[str, int] = {}
    for f in normalized_findings:
        cat = f["category"]
        category_counts[cat] = category_counts.get(cat, 0) + 1

    lines = [
        "=" * 80,
        "OCR 生僻字與可疑字元人工覆核報告",
        f"生成時間：{now_str}",
        f"來源文件：{pdf_name}",
        "=" * 80,
        "",
        "【統計總覽】",
        f"  靜態字典已自動修正 ：{total_corrected} 處",
        f"  待人工覆核可疑字元 ：{total_suspicious} 處",
        f"  涉及頁數           ：{pages_with_issues} 頁",
        "",
    ]

    # 已修正記錄
    if correction_records:
        lines.append("【靜態字典自動修正明細】")
        lines.append("-" * 60)
        for r in correction_records:
            lines.append(f"  「{r.get('bad', '')}」 → 「{r.get('good', '')}」 （共 {r.get('count', 0)} 處）")
        lines.append("")

    # 按分類列出
    if category_counts:
        lines.append("【可疑字元分類統計】")
        lines.append("-" * 60)
        for cat, cnt in sorted(category_counts.items(), key=lambda x: -x[1]):
            lines.append(f"  {cat}: {cnt} 處")
        lines.append("")

    # 逐頁列出可疑字元
    if normalized_findings:
        lines.append("【逐頁可疑字元明細】")
        lines.append(f"說明：以下字元包含低信心生僻字（原位標記為 {MISSING_GLYPH_TOKEN}）或可疑亂碼。")
        lines.append("      請比對原始 PDF 後於 .md / .docx 或 POD Studio 中直接人工補字修正。")
        lines.append("-" * 60)
        lines.append("")

        current_page = -1
        for f in normalized_findings:
            if f["page_num"] != current_page:
                current_page = f["page_num"]
                lines.append(f"  ── 第 {current_page} 頁 ──")

            detail_parts = [
                f"    [{f['unicode']}] 原猜測「{f['char']}」 ({f['char_name']})",
                f"分類: {f['category']}",
            ]
            if f["masked_as"]:
                detail_parts.append(f"標記: {f['masked_as']}")
            if f["char_conf"] is not None:
                detail_parts.append(f"字信心: {f['char_conf']:.2f}")
            if f["line_conf"] is not None:
                detail_parts.append(f"行信心: {f['line_conf']:.2f}")
            if f["bbox"]:
                bbox_str = ",".join(f"{v:.1f}" for v in f["bbox"])
                detail_parts.append(f"座標: [{bbox_str}]")
            lines.append(" | ".join(detail_parts))
            lines.append(f"    上下文: ...{f['context']}...")
            lines.append("")
    else:
        lines.append("【結果】本次 OCR 未偵測到低信心生僻字或可疑字元，文字品質良好。")
        lines.append("")

    # 使用指南
    lines.extend([
        "=" * 80,
        "【如何覆核與補字？】",
        "",
        f"1. 在產出的 Markdown / Word 中搜尋 {MISSING_GLYPH_TOKEN}（POD Studio 亦會以黃燈標示）。",
        "2. 依本報告記錄之頁碼、PDF 座標、原猜測字與前後文比對原始 PDF。",
        "3. 直接人工填入正確字元即可；系統嚴禁靜態字典自動猜字替換。",
        "=" * 80,
        "",
    ])

    os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
    with open(output_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))

    if json_output_path:
        os.makedirs(os.path.dirname(os.path.abspath(json_output_path)), exist_ok=True)
        json_data = {
            "pdf_name": pdf_name,
            "generated_at": now_str,
            "summary": {
                "total_corrected": total_corrected,
                "total_suspicious": total_suspicious,
                "pages_with_issues": pages_with_issues,
            },
            "category_counts": category_counts,
            "corrections": correction_records,
            "findings": normalized_findings,
        }
        with open(json_output_path, "w", encoding="utf-8") as f:
            json.dump(json_data, f, ensure_ascii=False, indent=2)


def postprocess_ocr_markdown(
    markdown_text: str,
    data_dir: str,
    pdf_name: str = "",
    output_dir: str = "",
    page_separator: str = "\n\n",
) -> tuple:
    """
    OCR Markdown 文字的完整後處理流程：
    1. 載入並套用靜態校正字典
    2. 套用方正亂碼修復
    3. 偵測可疑字元
    4. 產出覆核報告

    Args:
        markdown_text: OCR 輸出的原始 Markdown 文字
        data_dir: 專案 data 目錄路徑 (用於讀取字典)
        pdf_name: 來源 PDF 檔名 (用於報告)
        output_dir: 報告輸出目錄
        page_separator: 頁面分隔符號 (用於估算頁碼)

    Returns:
        (修正後的 Markdown 文字, 修正統計 dict)
    """
    # 1. 載入並套用靜態校正字典
    corrections = load_correction_dict(data_dir)
    markdown_text, correction_records = apply_corrections(markdown_text, corrections)

    # 2. 套用方正亂碼修復
    markdown_text = apply_founder_cleanup(markdown_text)

    # 3. 偵測可疑字元 (逐頁)
    # 嘗試按雙換行分頁來估算頁碼
    pages = markdown_text.split(page_separator) if page_separator in markdown_text else [markdown_text]
    all_findings = []
    for page_idx, page_text in enumerate(pages):
        page_num = page_idx + 1
        findings = detect_suspicious_chars(page_text, page_num=page_num)
        all_findings.extend(findings)

    # 4. 產出覆核報告
    report_path = None
    json_report_path = None
    if output_dir:
        stem = strip_known_doc_extension(Path(pdf_name).name) if pdf_name else ""
        report_filename = f"{stem}_rare_char_review.txt" if stem else "rare_char_review_report.txt"
        json_filename = f"{stem}_rare_char_review.json" if stem else "rare_char_review.json"
        report_path = os.path.join(output_dir, report_filename)
        json_report_path = os.path.join(output_dir, json_filename)
        generate_rare_char_review_report(
            pdf_name=pdf_name,
            all_findings=all_findings,
            correction_records=correction_records,
            output_path=report_path,
            json_output_path=json_report_path,
        )

    stats = {
        "corrections_applied": sum(r["count"] for r in correction_records) if correction_records else 0,
        "suspicious_chars_found": len(all_findings),
        "correction_details": correction_records,
        "report_path": report_path,
        "json_report_path": json_report_path,
    }

    return markdown_text, stats
