# -*- coding: utf-8 -*-
"""
Visual Fallback Repair
======================
Renders 150 DPI block/page screenshots using PyMuPDF to provide visual context
for sections or paragraphs with vector-outlined missing badges or OCR corruption,
enabling targeted multimodal VLM repair without full-book OCR overhead.
"""

from __future__ import annotations
import fitz
from pathlib import Path
from typing import Dict, List, Any, Optional, Sequence

from .blueprint_schema import BookBlueprint


def render_page_crop(
    pdf_path: str | Path,
    page_num: int,
    bbox: Optional[Sequence[float]] = None,
    dpi: int = 150,
) -> bytes:
    """
    Renders a page or a padded bounding box to PNG bytes.
    1-indexed page_num.
    """
    with fitz.open(str(pdf_path)) as doc:
        if page_num < 1 or page_num > len(doc):
            raise IndexError(f"Page {page_num} out of bounds (1..{len(doc)})")
        page: Any = doc[page_num - 1]
        page_rect = page.rect

        if bbox:
            x0, y0, x1, y1 = bbox
            pad = 10.0
            clip = fitz.Rect(
                max(x0 - pad, page_rect.x0),
                max(y0 - pad, page_rect.y0),
                min(x1 + pad, page_rect.x1),
                min(y1 + pad, page_rect.y1),
            )
        else:
            clip = page_rect

        mat = fitz.Matrix(dpi / 72.0, dpi / 72.0)
        pix = page.get_pixmap(matrix=mat, clip=clip)
        return pix.tobytes("png")


def build_vlm_repair_prompt(
    corrupted_raw_md: str,
    golden_few_shots: List[Dict[str, str]],
    missing_badges: Optional[List[str]] = None,
) -> str:
    """Constructs prompt for multimodal LLM visual repair."""
    prompt_lines = [
        "你是一位專精於中文圖書出版與 POD 數位整稿的專家。",
        "附圖為書籍原版 PDF 頁面局部截圖。原書中部分特殊標題、印章徽標（如【導讀】、【重點】、【解析】）可能因美編轉曲或向量裝飾而在生稿中遺失，或者存在排版欄位錯位。",
        "",
        "### 【標準排版範本 (Golden Reference)】",
    ]

    for ex in golden_few_shots[:2]:
        prompt_lines.extend([
            f"**範本單元：{ex.get('unit_title', '參考單元')}**",
            "```markdown",
            ex.get("golden_output", "").strip(),
            "```",
            "",
        ])

    missing_notice = ""
    filtered_badges = [b for b in (missing_badges or []) if b.strip() != "缺字"]
    if filtered_badges:
        missing_notice = f"\n自動化檢測發現此區塊可能缺少以下必備標籤：{', '.join([f'【{b}】' for b in filtered_badges])}，請在原圖中核對並補回。\n"

    prompt_lines.extend([
        f"### 【待修復生稿】{missing_notice}",
        "```markdown",
        corrupted_raw_md.strip(),
        "```",
        "",
        "### 任務要求：",
        "1. 對照 PDF 原圖，僅補回遺失的結構標題、印章徽標（如【導讀】、【注意事項】、【重點解析】）與段落樣式標記，嚴禁改寫、替換或刪減既有內文字元。",
        "2. 遇有「【缺字】」標記時必須原樣保留，嚴禁猜測補字、改寫或刪除。",
        "3. 嚴格套用 Pandoc `::: {custom-style=\"樣式名\"}` 標記。",
        "4. 直接回傳修復完成的 Markdown 內文，不需附加無關對話說明。",
    ])

    return "\n".join(prompt_lines)


def repair_corrupted_section_with_vlm(
    pdf_path: str | Path,
    page_num: int,
    corrupted_raw_md: str,
    blueprint: BookBlueprint,
    ai_client: Optional[Any] = None,
    bbox: Optional[Sequence[float]] = None,
    missing_badges: Optional[List[str]] = None,
    model: Optional[str] = None,
) -> str:
    """
    Executes visual fallback repair.
    If ai_client is not passed, attempts to initialize via GEMINI_API_KEY.
    Defaults to model 'gemini-3.8-flash'.
    """
    import os

    target_model = model or os.getenv("DEFAULT_AI_MODEL") or os.getenv("GEMINI_MODEL") or "gemini-3.8-flash"

    image_bytes = render_page_crop(pdf_path, page_num, bbox=bbox, dpi=150)
    prompt = build_vlm_repair_prompt(
        corrupted_raw_md=corrupted_raw_md,
        golden_few_shots=blueprint.few_shot_examples,
        missing_badges=missing_badges,
    )

    # 1. Gemini VLM 推論
    if "gemini" in target_model.lower():
        if ai_client is None:
            api_key = os.getenv("GEMINI_API_KEY")
            if not api_key:
                raise RuntimeError("GEMINI_API_KEY is not set for Gemini VLM repair.")
            try:
                from google import genai
                ai_client = genai.Client(api_key=api_key)
            except Exception as e:
                raise RuntimeError(f"Failed to initialize Gemini client: {e}") from e

        try:
            if hasattr(ai_client, "models") and hasattr(ai_client.models, "generate_content"):
                from src.utils.ollama_client import normalize_gemini_model_name

                resp = ai_client.models.generate_content(
                    model=normalize_gemini_model_name(target_model),
                    contents=[image_bytes, prompt],
                )
                text = getattr(resp, "text", "") or ""
                if not text.strip():
                    raise RuntimeError(f"Gemini VLM returned an empty response for model '{target_model}'.")
                return text.strip()
            elif hasattr(ai_client, "generate_content"):
                resp = ai_client.generate_content([prompt, {"mime_type": "image/png", "data": image_bytes}])
                text = getattr(resp, "text", "") or ""
                if not text.strip():
                    raise RuntimeError(f"Gemini VLM returned an empty response for model '{target_model}'.")
                return text.strip()
            elif callable(ai_client):
                res = ai_client(prompt, image_bytes)
                if not res or not str(res).strip():
                    raise RuntimeError("Custom ai_client returned an empty response.")
                return str(res).strip()
            else:
                raise RuntimeError(f"Unsupported ai_client type: {type(ai_client)}")
        except Exception as e:
            if isinstance(e, RuntimeError):
                raise
            raise RuntimeError(f"Gemini VLM repair execution failed: {e}") from e

    # 2. 本機離線 Ollama 視覺多模態修復 (完全離線隔離)
    try:
        from src.utils.ollama_client import ollama_chat

        repaired_text = ollama_chat(
            prompt=prompt,
            images=[image_bytes],
            model=target_model,
            think=False,
            timeout=120.0,
            strip_fence=True,
        )
        if not repaired_text or not repaired_text.strip():
            raise RuntimeError(f"Ollama VLM returned an empty response for model '{target_model}'.")
        return repaired_text.strip()
    except Exception as e:
        if isinstance(e, RuntimeError):
            raise
        raise RuntimeError(f"Ollama VLM repair failed: {e}") from e
