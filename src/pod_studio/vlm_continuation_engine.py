# -*- coding: utf-8 -*-
"""
POD VLM Continuation & Infilling Engine
=======================================
安全合規：NIST CSF (Protect/Detect) / ISO 27001
職責：
1. 結合階段一之原版 PDF 頁面截圖 (150 DPI，單/雙頁滑動視窗) 與粗糙 OCR 文字骨架。
2. 結合階段二之前 5%~10% 人工後處理 DOCX (Golden Seed)，支援全書初稿型與截斷切片型雙形態自動分流。
3. 調度 Gemini 或本機 Ollama 視覺模型，輸出結構化 JSON IndexTagging 指令並透過 PropagationEngine.apply_index_tagging 套用，禁止重寫正文。
4. 強制執行暫存檔驗證與 PodValidator 100% 骨架守恆檢驗，未通過不釋出完稿。
"""

from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass, field
import json
import os
from pathlib import Path
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union
import uuid

import docx
import fitz

from src.pod_studio.blueprint_schema import (
    BookBlueprint,
    IndexTaggingInstruction,
    ValidationConfig,
)
from src.pod_studio.docx_writer import DocxSerializer
from src.pod_studio.exemplar_learner import (
    DEFAULT_BOUNDARY_TAGS,
    EXCLUDED_BADGES,
    ExemplarLearner,
)
from src.pod_studio.pod_validator import PodValidator
from src.pod_studio.propagation_engine import PropagationEngine
from src.pod_studio.section_ast import ParagraphUnit, SectionAST, SectionUnit


_NORMAL_STYLES = frozenset({"Normal", "Body Text", "內文", "標準", "正文"})
_GENERIC_STYLES_LOWER = frozenset(
    {
        "normal",
        "body text",
        "內文",
        "標準",
        "正文",
        "heading 1",
        "heading 2",
        "heading 3",
        "heading 4",
        "heading 5",
        "heading 6",
        "title",
        "subtitle",
        "標題 1",
        "標題 2",
        "標題 3",
        "标题 1",
        "标题 2",
        "标题 3",
    }
)


def _normalize_match_text(text: str) -> str:
    """Strips boundary tags, leading badges, markdown headings, and whitespace for alignment."""
    cleaned = ExemplarLearner.strip_boundary_tags(text)
    cleaned = re.sub(r"^(?:【[^】]+】|\[[^\]]+\]|〔[^〕]+〕)\s*", "", cleaned)
    cleaned = re.sub(r"^#+\s*", "", cleaned)
    cleaned = re.sub(r"\s+", "", cleaned)
    return cleaned


@dataclass
class VisualExemplarPair:
    """前 5%~10% 範本之多模態對齊結構"""

    section_title: str
    page_num: int
    raw_ocr_skeleton: str
    golden_markdown: str
    page_image_bytes: bytes


@dataclass
class ContinuationResult:
    """接續處理結果"""

    session_id: str
    total_sections: int
    seed_sections_count: int
    continued_sections_count: int
    completed_docx_path: str
    completed_md_path: str
    validation_passed: bool
    character_retention_rate: float
    violations: List[str]
    section_summaries: List[Dict[str, Any]] = field(default_factory=list)
    processed_sections: List[SectionUnit] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d.pop("processed_sections", None)
        return d


class SecureVLMContinuationEngine:
    """
    結合 Surya/PyMuPDF OCR 骨架與前 5%~10% 人工 DOCX 之視覺整稿接續引擎
    """

    def __init__(
        self,
        workspace_base: Path,
        max_concurrency: int = 2,
        dpi: int = 150,
    ) -> None:
        self.workspace_base = Path(workspace_base).resolve()
        self.workspace_base.mkdir(parents=True, exist_ok=True)
        self.max_concurrency = max(1, max_concurrency)
        self.dpi = dpi
        self._semaphore = asyncio.Semaphore(self.max_concurrency)

    def _render_page_image_sync(self, pdf_path: Path, page_num: int) -> bytes:
        """
        [防禦性設計] 同步渲染 PDF 頁面截圖，並確保 Document 資源及時釋放。
        失敗時直接拋出例外（零靜默降級）。
        """
        if not pdf_path or not pdf_path.exists():
            raise RuntimeError(f"PDF 檔案不存在，無法進行視覺渲染: {pdf_path}")

        try:
            with fitz.open(str(pdf_path)) as doc:
                if page_num < 1 or page_num > len(doc):
                    raise RuntimeError(
                        f"頁碼 {page_num} 超出 PDF 文件範圍 (1..{len(doc)})"
                    )
                page: Any = doc[page_num - 1]
                mat = fitz.Matrix(self.dpi / 72.0, self.dpi / 72.0)
                pix = page.get_pixmap(matrix=mat, alpha=False)
                img_bytes = pix.tobytes("png")
                if not img_bytes:
                    raise RuntimeError(f"PDF 第 {page_num} 頁渲染結果為空。")
                return img_bytes
        except RuntimeError:
            raise
        except Exception as err:
            raise RuntimeError(f"PDF 第 {page_num} 頁渲染失敗: {err}") from err

    async def render_page_image(self, pdf_path: Path, page_num: int) -> bytes:
        """非阻塞非同步渲染 PDF 頁面"""
        return await asyncio.to_thread(self._render_page_image_sync, pdf_path, page_num)

    @staticmethod
    def _resolve_seed_boundary_and_shape(
        seed_doc: Any,
        raw_sections: List[SectionUnit],
        manual_boundary_anchor: Optional[str] = None,
        manual_boundary_idx: Optional[int] = None,
    ) -> Tuple[int, int, int, bool, str]:
        """
        Resolves:
        - last_modified_idx: 0-based paragraph index in seed_doc.paragraphs
        - start_sec_idx: 0-based section index in raw_sections where VLM continuation begins
        - intra_section_offset: 0-based paragraph index inside raw_sections[start_sec_idx]
        - is_full_book_seed: True if seed_doc contains untouched tail paragraphs after the boundary
        - boundary_context_text: nearest non-empty text at/before last_modified_idx
        """
        paras = list(seed_doc.paragraphs)
        total_seed_paras = len(paras)
        anchor_str = (manual_boundary_anchor or "").strip()

        # Detect whether seed_doc covers the full book (contains later raw_sections)
        full_seed_norm = _normalize_match_text(
            "\n".join(p.text.strip() for p in paras if p.text.strip())
        )
        non_preamble_secs = [s for s in raw_sections if s.title != "__PREAMBLE__"]
        tail_present_in_seed = False
        if len(non_preamble_secs) >= 2:
            last_sec = non_preamble_secs[-1]
            last_title_norm = _normalize_match_text(last_sec.title)
            last_p_norm = (
                _normalize_match_text(last_sec.paragraphs[0].raw_text)[:16]
                if last_sec.paragraphs
                else ""
            )
            if (last_title_norm and last_title_norm in full_seed_norm) or (
                last_p_norm and last_p_norm in full_seed_norm
            ):
                tail_present_in_seed = True

        # Step 1: Resolve last_modified_idx (seed_doc paragraph index)
        explicit_boundary = False
        last_modified_idx = max(0, total_seed_paras - 1)

        if manual_boundary_idx is not None and int(manual_boundary_idx) >= 0:
            last_modified_idx = min(
                int(manual_boundary_idx), max(0, total_seed_paras - 1)
            )
            explicit_boundary = True
        elif anchor_str:
            anchor_matches = [
                i for i, p in enumerate(paras) if anchor_str in (p.text or "")
            ]
            if anchor_matches:
                last_modified_idx = anchor_matches[-1]
                explicit_boundary = True
        if not explicit_boundary:
            tag_matches = [
                i
                for i, p in enumerate(paras)
                if any(tag in (p.text or "") for tag in DEFAULT_BOUNDARY_TAGS)
            ]
            if tag_matches:
                last_modified_idx = tag_matches[-1]
                explicit_boundary = True

        if not explicit_boundary and tail_present_in_seed:
            # Full-book seed without explicit tag: detect last custom-styled paragraph
            custom_indices = [
                i
                for i, p in enumerate(paras)
                if (p.text or "").strip()
                and p.style
                and p.style.name
                and p.style.name.strip().lower() not in _GENERIC_STYLES_LOWER
            ]
            if custom_indices:
                last_modified_idx = max(custom_indices)

        # Determine seed shape: full-book vs truncated-slice
        has_untouched_tail = (
            total_seed_paras > 0
            and last_modified_idx < total_seed_paras - 1
            and any(
                ExemplarLearner.strip_boundary_tags(p.text or "")
                for p in paras[last_modified_idx + 1 :]
            )
        )
        is_full_book_seed = bool(has_untouched_tail or tail_present_in_seed)

        # Nearest non-empty context text at or before last_modified_idx
        boundary_context_text = ""
        for back_i in range(min(last_modified_idx, total_seed_paras - 1), -1, -1):
            cand = ExemplarLearner.strip_boundary_tags(paras[back_i].text or "")
            if cand:
                boundary_context_text = cand[:120]
                break

        # Step 2: Map last_modified_idx -> (start_sec_idx, intra_section_offset)
        if not raw_sections:
            return last_modified_idx, 0, 0, is_full_book_seed, boundary_context_text

        # Try matching boundary_context_text (or preceding paragraphs) to raw_sections
        mapped: Optional[Tuple[int, int]] = None
        if explicit_boundary or is_full_book_seed:
            for back_i in range(min(last_modified_idx, total_seed_paras - 1), -1, -1):
                cand_raw = ExemplarLearner.strip_boundary_tags(paras[back_i].text or "")
                cand_norm = _normalize_match_text(cand_raw)
                if len(cand_norm) < 2:
                    continue
                cand_snip = cand_norm[:20]

                # Search raw_sections paragraphs for exact or prefix match
                for sec_i, sec in enumerate(raw_sections):
                    for p_j, p_unit in enumerate(sec.paragraphs):
                        p_norm = _normalize_match_text(p_unit.raw_text)
                        if not p_norm:
                            continue
                        if (
                            cand_norm == p_norm
                            or (len(cand_snip) >= 6 and cand_snip in p_norm)
                            or (len(p_norm) >= 6 and p_norm[:20] in cand_norm)
                        ):
                            if p_j + 1 < len(sec.paragraphs):
                                mapped = (sec_i, p_j + 1)
                            else:
                                mapped = (sec_i + 1, 0)
                            break
                    if mapped is not None:
                        break

                    # Also check section title match
                    title_norm = _normalize_match_text(sec.title)
                    if title_norm and (
                        cand_norm == title_norm
                        or (len(title_norm) >= 4 and title_norm in cand_norm)
                    ):
                        mapped = (sec_i, 0)
                        break

                if mapped is not None:
                    break

            # Fallback for explicit manual_boundary_idx when text was heavily edited:
            # map cumulative paragraph count across raw_sections
            if mapped is None and manual_boundary_idx is not None:
                target_p_num = int(manual_boundary_idx)
                cum = 0
                for sec_i, sec in enumerate(raw_sections):
                    sec_para_count = max(1, len(sec.paragraphs))
                    if target_p_num < cum + sec_para_count:
                        offset_in_sec = target_p_num - cum
                        if offset_in_sec + 1 < len(sec.paragraphs):
                            mapped = (sec_i, offset_in_sec + 1)
                        else:
                            mapped = (sec_i + 1, 0)
                        break
                    cum += sec_para_count
                if mapped is None:
                    mapped = (len(raw_sections), 0)

        if mapped is None:
            # Truncated-slice seed mode: match consecutive sections present in truncated seed
            truncated_seed_norm = _normalize_match_text(
                "\n".join(
                    ExemplarLearner.strip_boundary_tags(p.text or "")
                    for p in paras[: last_modified_idx + 1]
                    if ExemplarLearner.strip_boundary_tags(p.text or "")
                )
            )
            seed_count = 0
            for sec in raw_sections:
                if sec.title == "__PREAMBLE__":
                    seed_count += 1
                    continue
                sec_title_norm = _normalize_match_text(sec.title)
                first_p_norm = (
                    _normalize_match_text(sec.paragraphs[0].raw_text)[:16]
                    if sec.paragraphs
                    else ""
                )
                if (sec_title_norm and sec_title_norm in truncated_seed_norm) or (
                    first_p_norm and first_p_norm in truncated_seed_norm
                ):
                    seed_count += 1
                else:
                    break
            mapped = (max(1, seed_count), 0)

        start_sec_idx, intra_section_offset = mapped
        return (
            last_modified_idx,
            start_sec_idx,
            intra_section_offset,
            is_full_book_seed,
            boundary_context_text,
        )

    def extract_seed_exemplars_sync(
        self,
        pdf_path: Path,
        raw_sections: List[SectionUnit],
        seed_docx_path: Path,
        max_exemplars: int = 2,
        manual_boundary_anchor: Optional[str] = None,
        manual_boundary_idx: Optional[int] = None,
    ) -> Tuple[List[VisualExemplarPair], int]:
        """
        比對人工精修 DOCX 與生稿 AST，識別出已人工精修的章節邊界 (seed_count)，
        並提取 Few-Shot 視覺示範對 (PDF 截圖 + 精修 Markdown)。
        PDF 頁面渲染失敗時直接拋出 RuntimeError（零靜默降級）。
        """
        if not seed_docx_path.exists() or not raw_sections:
            return [], 0

        seed_doc = docx.Document(str(seed_docx_path))
        (
            last_modified_idx,
            start_sec_idx,
            intra_offset,
            _is_full_book,
            _boundary_ctx,
        ) = self._resolve_seed_boundary_and_shape(
            seed_doc=seed_doc,
            raw_sections=raw_sections,
            manual_boundary_anchor=manual_boundary_anchor,
            manual_boundary_idx=manual_boundary_idx,
        )

        truncated_seed_paras = [
            ExemplarLearner.strip_boundary_tags(p.text or "")
            for p in seed_doc.paragraphs[: last_modified_idx + 1]
            if ExemplarLearner.strip_boundary_tags(p.text or "")
        ]
        full_seed_text = "\n\n".join(truncated_seed_paras)

        # Number of fully-covered seed sections (if intra_offset > 0, start_sec_idx is partially covered)
        exemplar_end_idx = min(
            len(raw_sections),
            start_sec_idx + (1 if intra_offset > 0 else 0),
        )

        exemplars: List[VisualExemplarPair] = []
        for sec_idx in range(exemplar_end_idx):
            sec = raw_sections[sec_idx]
            if sec.title == "__PREAMBLE__":
                continue
            if len(exemplars) >= max_exemplars:
                break
            if not sec.paragraphs:
                continue

            sec_page = sec.paragraphs[0].page_num if sec.paragraphs[0].page_num > 0 else 1
            page_img = self._render_page_image_sync(pdf_path, sec_page)

            sec_clean_title = re.sub(r"^[#\s]+", "", sec.title).strip()
            sec_raw_text = "\n\n".join(p.raw_text for p in sec.paragraphs)
            idx = full_seed_text.find(sec_clean_title)
            if idx != -1:
                golden_snip = full_seed_text[idx : idx + 1200]
            else:
                golden_snip = full_seed_text[:1200]

            exemplars.append(
                VisualExemplarPair(
                    section_title=sec.title,
                    page_num=sec_page,
                    raw_ocr_skeleton=sec_raw_text[:600],
                    golden_markdown=golden_snip,
                    page_image_bytes=page_img,
                )
            )

        return exemplars, max(0, start_sec_idx)

    @staticmethod
    def _group_paragraphs_into_page_windows(
        paragraphs: Sequence[ParagraphUnit],
        max_pages_per_batch: int = 2,
    ) -> List[Tuple[List[int], List[ParagraphUnit]]]:
        """
        Groups target paragraphs into 1-2 page sliding windows so VLM calls
        never stitch dozens of pages into one unreadable giant image (P5).
        """
        if not paragraphs:
            return []

        page_buckets: List[Tuple[int, List[ParagraphUnit]]] = []
        for p in paragraphs:
            p_num = p.page_num if p.page_num > 0 else 1
            if page_buckets and page_buckets[-1][0] == p_num:
                page_buckets[-1][1].append(p)
            else:
                page_buckets.append((p_num, [p]))

        windows: List[Tuple[List[int], List[ParagraphUnit]]] = []
        step = max(1, min(2, max_pages_per_batch))
        for i in range(0, len(page_buckets), step):
            chunk = page_buckets[i : i + step]
            pages = [pg for pg, _ in chunk]
            paras = [p for _, p_list in chunk for p in p_list]
            windows.append((pages, paras))
        return windows

    def _build_continuation_prompt(
        self,
        exemplars: List[VisualExemplarPair],
        current_section_title: str,
        current_ocr_draft: str,
        manual_boundary_anchor: Optional[str] = None,
        boundary_context_text: Optional[str] = None,
        paragraph_payload: Optional[List[Dict[str, Any]]] = None,
        available_styles: Optional[List[str]] = None,
    ) -> str:
        """
        建立引導 VLM 進行單/雙頁視覺比對並輸出結構化 JSON IndexTagging 指令的 Prompt (P5 + A7-3)。
        """
        styles_list = available_styles or ["Normal", "Heading 1", "Heading 2", "Heading 3"]
        prompt_parts: List[str] = [
            "你是一位專精於中文圖書出版與數位 POD 整稿的排版專家。",
            "任務：請比對附帶的 1–2 頁原版 PDF 頁面截圖，並參照【人工排版示範 (Golden Reference)】，",
            "僅針對下列段落輸出結構化 JSON IndexTagging 樣式與徽標標記指令，**嚴禁重寫或輸出正文內容**。",
            "",
            "### 【規範約束 (Mandatory Constraints)】",
            "1. 【零正文重寫】：絕不可改寫、增刪或重打書本正文，僅回傳每個段落的 `para_id`、`style` 與選填 `prepend_badge`。",
            "2. 【徽標補回】：若原版 PDF 中該段前有轉曲遺失之結構徽標（如【導讀】、【案例分析】、【重點提醒】），請於 `prepend_badge` 填入完整徽標；無則為 null。",
            "3. 【缺字原樣保留】：遇有「【缺字】」標記時必須原樣保留，嚴禁猜測補字、改寫、刪除，或將「【缺字】」作為 `prepend_badge`。",
            f"4. 【可用樣式清單】：{json.dumps(styles_list, ensure_ascii=False)}",
            '5. 【輸出格式】：僅輸出合法 JSON 陣列，嚴禁任何解釋或交談贅詞，格式如下：\n'
            '[{"para_id": "sec_002_p001", "style": "Heading 2", "prepend_badge": null}]',
            "",
        ]

        if manual_boundary_anchor or boundary_context_text:
            prompt_parts.append(
                "### 【人工精修截止定位錨點 (Human-Edited Boundary Anchor)】"
            )
            if manual_boundary_anchor:
                prompt_parts.append(f"- 人工指定定位標記/錨點：「{manual_boundary_anchor}」")
            if boundary_context_text:
                prompt_parts.append(f"- 人工最後確認段落內容：「{boundary_context_text}」")
            prompt_parts.extend(
                [
                    "- 嚴格定位確認：上述錨點之前均為人工已定稿區，請僅針對以下待標記段落回傳 JSON 指令，切勿處理定位點之前的段落。",
                    "",
                ]
            )

        prompt_parts.append("### 【人工精修範本參照】")
        for idx, ex in enumerate(exemplars, 1):
            prompt_parts.extend(
                [
                    f"--- 範例 {idx} ({ex.section_title}) ---",
                    "[範本輸出樣式]:",
                    ex.golden_markdown[:400] + "...",
                    "",
                ]
            )

        prompt_parts.append(f"### 【待標記單元：{current_section_title}】")
        if paragraph_payload:
            prompt_parts.extend(
                [
                    "[段落索引清單 (請逐段回傳 JSON IndexTagging 指令)]:",
                    "```json",
                    json.dumps(paragraph_payload, ensure_ascii=False, indent=2),
                    "```",
                ]
            )
        else:
            prompt_parts.extend(
                [
                    "[粗糙 OCR 草稿 (供對照參考)]:",
                    "```text",
                    current_ocr_draft.strip(),
                    "```",
                ]
            )

        prompt_parts.extend(["", "請立即輸出 JSON 陣列："])
        return "\n".join(prompt_parts)

    @staticmethod
    def _parse_index_tagging_response(raw_response: str) -> List[IndexTaggingInstruction]:
        """Parses structured JSON IndexTagging instructions from VLM output (Zero Silent Fallback)."""
        cleaned = (raw_response or "").strip()
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned).strip()
        try:
            parsed = json.loads(cleaned)
        except Exception as err:
            raise RuntimeError(
                f"VLM 回傳非合法 JSON IndexTagging 格式，拒絕靜默降級: {err}"
            ) from err

        if not isinstance(parsed, list):
            raise RuntimeError(
                f"VLM 回傳之 JSON 必須為陣列，實際收到 {type(parsed).__name__}，拒絕靜默降級。"
            )

        instructions: List[IndexTaggingInstruction] = []
        for item in parsed:
            if not isinstance(item, dict):
                continue
            p_id = str(item.get("para_id") or item.get("id") or "").strip()
            if not p_id:
                continue
            style_val = item.get("style")
            badge_val = item.get("prepend_badge")
            if isinstance(badge_val, str):
                b_clean = badge_val.strip("【】[] ")
                if not b_clean or b_clean in EXCLUDED_BADGES:
                    badge_val = None
            instructions.append(
                IndexTaggingInstruction(
                    para_id=p_id,
                    style=str(style_val).strip() if style_val else None,
                    prepend_badge=str(badge_val).strip() if badge_val else None,
                    delete=bool(item.get("delete", False)),
                    split_numbering=bool(item.get("split_numbering", False)),
                )
            )
        return instructions

    async def _call_vlm_infer(
        self,
        prompt: str,
        image_bytes: Union[bytes, Sequence[bytes]],
        model_name: str = "gemini-2.5-flash",
    ) -> str:
        """
        支援 Gemini API 與本機 Ollama 多模態呼叫（支援單頁或 1-2 頁影像清單），包含嚴格零靜默降級。
        """
        img_list: List[bytes] = (
            [image_bytes]
            if isinstance(image_bytes, (bytes, bytearray))
            else [bytes(b) for b in image_bytes if b]
        )
        if not img_list:
            raise RuntimeError("VLM 推論缺少有效頁面影像資料，拒絕靜默降級。")

        async with self._semaphore:
            api_key = os.getenv("GEMINI_API_KEY", "")

            # 1. Gemini API 推論
            if "gemini" in model_name.lower():
                if not api_key:
                    raise RuntimeError(
                        "GEMINI_API_KEY is not set for Gemini VLM continuation."
                    )

                try:
                    from google import genai
                    from google.genai import types
                    from src.utils.ollama_client import normalize_gemini_model_name

                    client = genai.Client(api_key=api_key)
                    parts: List[Any] = [
                        types.Part.from_bytes(data=img, mime_type="image/png")
                        for img in img_list
                    ]
                    parts.append(types.Part.from_text(text=prompt))

                    response = await asyncio.to_thread(
                        client.models.generate_content,
                        model=normalize_gemini_model_name(model_name),
                        contents=[types.Content(role="user", parts=parts)],
                    )
                    out_text = getattr(response, "text", "") or ""
                    out_text = re.sub(r"^```(?:json|markdown)?\n?", "", out_text.strip())
                    out_text = re.sub(r"\n?```$", "", out_text.strip())
                    if not out_text:
                        raise RuntimeError(
                            f"Gemini VLM returned an empty continuation for model '{model_name}'."
                        )
                    return out_text
                except Exception as err:
                    if isinstance(err, RuntimeError):
                        raise
                    raise RuntimeError(f"Gemini VLM inference failed: {err}") from err

            # 2. 本機 Ollama 視覺模型
            from src.utils.ollama_client import async_ollama_chat

            try:
                raw_resp = await async_ollama_chat(
                    prompt=prompt,
                    images=img_list,
                    model=model_name,
                    think=False,
                    timeout=180.0,
                    strip_fence=True,
                )
                if not raw_resp or not raw_resp.strip():
                    raise RuntimeError(
                        f"Ollama VLM returned an empty continuation for model '{model_name}'."
                    )
                return raw_resp.strip()
            except Exception as err:
                if isinstance(err, RuntimeError):
                    raise
                raise RuntimeError(f"Ollama VLM inference failed: {err}") from err

    @staticmethod
    def _strip_boundary_tags_in_doc(doc: Any) -> None:
        """Removes temporary boundary marker paragraphs or inline tags from a python-docx Document."""
        for p_obj in list(doc.paragraphs):
            p_txt = p_obj.text or ""
            if ExemplarLearner.is_pure_boundary_tag(p_txt):
                p_el = p_obj._element
                if p_el.getparent() is not None:
                    p_el.getparent().remove(p_el)
            elif any(tag in p_txt for tag in DEFAULT_BOUNDARY_TAGS):
                p_obj.text = ExemplarLearner.strip_boundary_tags(p_txt)

    @staticmethod
    def _assemble_full_book_seed_docx(
        seed_docx_path: Path,
        output_docx_path: Path,
        last_modified_idx: int,
        tagged_paragraphs: List[ParagraphUnit],
        template_docx_path: Optional[Path] = None,
    ) -> None:
        """
        Full-book seed mode (P5):
        Preserves paragraphs 0..last_modified_idx native DOM 100% intact, and applies
        VLM IndexTagging styles/badges in-place to paragraphs > last_modified_idx.
        """
        seed_doc = docx.Document(str(seed_docx_path))
        if template_docx_path and template_docx_path.exists():
            if hasattr(DocxSerializer, "merge_styles_from_template"):
                DocxSerializer.merge_styles_from_template(seed_doc, template_docx_path)

        # Build lookup from normalized text -> queue of tagged ParagraphUnits
        norm_to_units: Dict[str, List[ParagraphUnit]] = {}
        for pu in tagged_paragraphs:
            key = _normalize_match_text(pu.raw_text)
            if key:
                norm_to_units.setdefault(key, []).append(pu)

        available_style_names = {s.name for s in seed_doc.styles if s.name}

        for p_idx in range(last_modified_idx + 1, len(seed_doc.paragraphs)):
            p_obj = seed_doc.paragraphs[p_idx]
            raw_txt = ExemplarLearner.strip_boundary_tags(p_obj.text or "")
            if not raw_txt:
                continue
            key = _normalize_match_text(raw_txt)
            queue = norm_to_units.get(key)
            if not queue:
                continue
            pu = queue.pop(0)
            if pu.custom_style and pu.custom_style in available_style_names:
                p_obj.style = pu.custom_style
            if pu.injected_badge and not raw_txt.startswith(pu.injected_badge):
                if p_obj.runs:
                    p_obj.runs[0].text = f"{pu.injected_badge}{p_obj.runs[0].text}"
                else:
                    p_obj.text = f"{pu.injected_badge}{raw_txt}"

        SecureVLMContinuationEngine._strip_boundary_tags_in_doc(seed_doc)
        output_docx_path.parent.mkdir(parents=True, exist_ok=True)
        seed_doc.save(str(output_docx_path))

    @staticmethod
    def _assemble_truncated_slice_seed_docx(
        seed_docx_path: Path,
        output_docx_path: Path,
        continued_sections: List[SectionUnit],
        start_sec_idx: int,
        intra_section_offset: int,
        template_docx_path: Optional[Path] = None,
    ) -> None:
        """
        Truncated-slice seed mode (P5):
        Preserves seed_doc DOM 100% intact and appends only remaining continued sections/paragraphs.
        """
        seed_doc = docx.Document(str(seed_docx_path))
        if template_docx_path and template_docx_path.exists():
            if hasattr(DocxSerializer, "merge_styles_from_template"):
                DocxSerializer.merge_styles_from_template(seed_doc, template_docx_path)

        SecureVLMContinuationEngine._strip_boundary_tags_in_doc(seed_doc)
        available_style_names = {s.name for s in seed_doc.styles if s.name}

        for offset_i, sec in enumerate(continued_sections):
            abs_sec_idx = start_sec_idx + offset_i
            is_partial_first = abs_sec_idx == start_sec_idx and intra_section_offset > 0

            if not is_partial_first and sec.title != "__PREAMBLE__":
                h_lvl = min(max(sec.level, 1), 3)
                h_style = f"Heading {h_lvl}"
                if h_style in available_style_names:
                    seed_doc.add_paragraph(sec.title, style=h_style)
                else:
                    seed_doc.add_heading(sec.title, level=h_lvl)

            paras_to_append = (
                sec.paragraphs[intra_section_offset:]
                if is_partial_first
                else sec.paragraphs
            )
            for p_unit in paras_to_append:
                if p_unit.is_deleted:
                    continue
                txt = (
                    p_unit.processed_text
                    if p_unit.processed_text.strip()
                    else p_unit.raw_text
                ).strip()
                if not txt:
                    continue
                if p_unit.injected_badge and not txt.startswith(p_unit.injected_badge):
                    txt = f"{p_unit.injected_badge}{txt}"
                target_style = p_unit.custom_style
                if target_style and target_style in available_style_names:
                    seed_doc.add_paragraph(txt, style=target_style)
                else:
                    seed_doc.add_paragraph(txt)

        output_docx_path.parent.mkdir(parents=True, exist_ok=True)
        seed_doc.save(str(output_docx_path))

    def _save_sections_to_docx(
        self,
        sections: List[SectionUnit],
        output_docx_path: Path,
        template_docx_path: Optional[Path] = None,
    ) -> None:
        """
        將完成接續之 Section 列表寫入正式 DOCX，委派至 DocxSerializer 統一處理。
        """
        DocxSerializer.render_sections_to_docx(
            sections=sections,
            output_docx_path=output_docx_path,
            template_docx_path=template_docx_path,
        )

    async def execute_continuation(
        self,
        pdf_path: Path,
        raw_ast_path: Path,
        seed_docx_path: Path,
        template_docx_path: Optional[Path] = None,
        model_name: str = "gemini-2.5-flash",
        max_continuation_sections: Optional[int] = None,
        target_session_dir: Optional[Path] = None,
        manual_boundary_anchor: Optional[str] = None,
        manual_boundary_idx: Optional[int] = None,
    ) -> ContinuationResult:
        """
        執行前 5%~10% 後續段落的完整視覺接續流程 (P5 + P4 + P1 + A7-3)。
        """
        if target_session_dir:
            session_dir = Path(target_session_dir).resolve()
            session_id = session_dir.name
        else:
            session_id = f"pod_vlm_{uuid.uuid4().hex[:12]}"
            session_dir = self.workspace_base / session_id
        session_dir.mkdir(parents=True, exist_ok=True)

        output_docx_path = session_dir / "Book_VLM_Continued.docx"
        output_md_path = session_dir / "Book_VLM_Continued.md"
        staging_docx_path = session_dir / "_staging_Book_VLM_Continued.docx"
        staging_md_path = session_dir / "_staging_Book_VLM_Continued.md"

        # Clean stale deliverables before execution (P1)
        for stale in (
            output_docx_path,
            output_md_path,
            staging_docx_path,
            staging_md_path,
        ):
            if stale.exists():
                stale.unlink()

        # 1. 讀取 AST
        raw_sections = SectionAST.load_book_ast_json(raw_ast_path)
        if not raw_sections:
            raise ValueError(f"AST 檔案未包含任何有效單元: {raw_ast_path.name}")

        # 2. 解析 Seed 邊界與雙形態（全書初稿型 vs 截斷切片型）
        if not seed_docx_path.exists():
            raise FileNotFoundError(f"Seed DOCX 檔案不存在: {seed_docx_path}")

        seed_doc = await asyncio.to_thread(docx.Document, str(seed_docx_path))
        (
            last_modified_idx,
            start_sec_idx,
            intra_section_offset,
            is_full_book_seed,
            boundary_ctx,
        ) = self._resolve_seed_boundary_and_shape(
            seed_doc=seed_doc,
            raw_sections=raw_sections,
            manual_boundary_anchor=manual_boundary_anchor,
            manual_boundary_idx=manual_boundary_idx,
        )

        # Collect available styles from seed_doc (+ template if provided)
        available_styles_set = {s.name for s in seed_doc.styles if s.name}
        if template_docx_path and template_docx_path.exists():
            available_styles_set.update(
                PodValidator.extract_styles_from_docx(template_docx_path)
            )
        available_styles = sorted(available_styles_set) or [
            "Normal",
            "Heading 1",
            "Heading 2",
            "Heading 3",
        ]

        # 3. 提取 Few-Shot 視覺示範對（渲染失敗直接拋出 RuntimeError）
        exemplars, _seed_sec_cnt = await asyncio.to_thread(
            self.extract_seed_exemplars_sync,
            pdf_path,
            raw_sections,
            seed_docx_path,
            2,
            manual_boundary_anchor,
            manual_boundary_idx,
        )

        processed_sections: List[SectionUnit] = []
        continued_sections_slice: List[SectionUnit] = []
        tagged_paragraphs_all: List[ParagraphUnit] = []
        section_summaries: List[Dict[str, Any]] = []

        total_raw_chars = 0
        total_final_chars = 0
        continued_count = 0

        # 4. 遍歷章節，對未精修段落執行 1-2 頁滑動視窗 JSON IndexTagging
        for idx, sec in enumerate(raw_sections):
            if idx < start_sec_idx:
                processed_sections.append(sec)
                section_summaries.append(
                    {
                        "id": sec.section_id,
                        "title": sec.title,
                        "source": "human_seed",
                        "status": "PASS",
                    }
                )
                continue

            if (
                max_continuation_sections is not None
                and continued_count >= max_continuation_sections
            ):
                processed_sections.append(sec)
                section_summaries.append(
                    {
                        "id": sec.section_id,
                        "title": sec.title,
                        "source": "raw_unprocessed",
                        "status": "SKIPPED",
                    }
                )
                continue

            target_offset = intra_section_offset if idx == start_sec_idx else 0
            target_paras = [
                p for p in sec.paragraphs[target_offset:] if not p.is_deleted
            ]
            raw_text = "\n\n".join(p.raw_text for p in target_paras)
            raw_chars = len(re.sub(r"\s+", "", raw_text))
            total_raw_chars += raw_chars

            windows = self._group_paragraphs_into_page_windows(
                target_paras, max_pages_per_batch=2
            )
            section_instructions: List[IndexTaggingInstruction] = []

            for page_nums, batch_paras in windows:
                page_images: List[bytes] = []
                for p_num in page_nums:
                    img = await self.render_page_image(pdf_path, p_num)
                    page_images.append(img)

                batch_payload = [
                    {
                        "para_id": p.para_id,
                        "page_num": p.page_num,
                        "text_preview": p.raw_text[:80],
                    }
                    for p in batch_paras
                ]

                prompt = self._build_continuation_prompt(
                    exemplars=exemplars,
                    current_section_title=sec.title,
                    current_ocr_draft=raw_text,
                    manual_boundary_anchor=manual_boundary_anchor,
                    boundary_context_text=boundary_ctx,
                    paragraph_payload=batch_payload,
                    available_styles=available_styles,
                )

                raw_vlm_json = await self._call_vlm_infer(
                    prompt, page_images, model_name=model_name
                )
                batch_instructions = self._parse_index_tagging_response(raw_vlm_json)
                # Restrict instructions strictly to para_ids in this batch (never mutate front seed)
                valid_batch_ids = {p.para_id for p in batch_paras}
                section_instructions.extend(
                    inst for inst in batch_instructions if inst.para_id in valid_batch_ids
                )

            if section_instructions:
                PropagationEngine.apply_index_tagging(sec, section_instructions)

            tagged_paragraphs_all.extend(target_paras)
            continued_sections_slice.append(sec)

            final_chars = len(
                re.sub(r"[\s#:\-\{\}\[\]\(\)\=]+", "", sec.effective_content)
            )
            total_final_chars += final_chars
            continued_count += 1

            processed_sections.append(sec)
            section_summaries.append(
                {
                    "id": sec.section_id,
                    "title": sec.title,
                    "source": "vlm_continuation",
                    "status": "VLM_CONTINUED",
                    "raw_chars": raw_chars,
                    "final_chars": final_chars,
                }
            )

        # 5. 雙形態寫入 Staging DOCX 與 Markdown (P5 + P1)
        full_md_content = "\n\n".join(s.effective_content for s in processed_sections)
        staging_md_path.write_text(full_md_content, encoding="utf-8")

        if is_full_book_seed:
            await asyncio.to_thread(
                self._assemble_full_book_seed_docx,
                seed_docx_path,
                staging_docx_path,
                last_modified_idx,
                tagged_paragraphs_all,
                template_docx_path,
            )
        else:
            await asyncio.to_thread(
                self._assemble_truncated_slice_seed_docx,
                seed_docx_path,
                staging_docx_path,
                continued_sections_slice,
                start_sec_idx,
                intra_section_offset,
                template_docx_path,
            )

        # 6. PodValidator 100% 骨架守恆驗證（取代舊 90% 總長度比）
        bp_path = session_dir / "book_blueprint.json"
        if bp_path.exists():
            blueprint = BookBlueprint.load(bp_path)
            blueprint.template_styles_used = sorted(
                set(blueprint.template_styles_used) | set(available_styles)
            )
        else:
            blueprint = BookBlueprint(
                book_name=seed_docx_path.stem,
                template_styles_used=available_styles,
                validation_config=ValidationConfig(
                    enable_badge_check=False,
                    enable_numbering_check=False,
                    enable_style_check=True,
                ),
            )

        validator = PodValidator(
            blueprint=blueprint,
            template_docx_path=template_docx_path,
        )
        # Validate continued sections via AST gatekeeper
        sections_to_validate = continued_sections_slice or processed_sections
        report = validator.validate_all(sections_to_validate)
        validation_passed = report.is_valid
        violations: List[str] = [
            f"[{v.severity}] [{v.check_type.upper()}] {v.section_id} ({v.title}): {v.message}"
            for v in report.violations
        ]

        retention_rate = (
            (total_final_chars / total_raw_chars) if total_raw_chars > 0 else 1.0
        )

        # 7. Staging Promotion Gate (P1)
        if validation_passed:
            os.replace(str(staging_docx_path), str(output_docx_path))
            os.replace(str(staging_md_path), str(output_md_path))
            completed_docx_str = str(output_docx_path)
            completed_md_str = str(output_md_path)
        else:
            if staging_docx_path.exists():
                staging_docx_path.unlink()
            if staging_md_path.exists():
                staging_md_path.unlink()
            completed_docx_str = ""
            completed_md_str = ""

        result = ContinuationResult(
            session_id=session_id,
            total_sections=len(raw_sections),
            seed_sections_count=start_sec_idx,
            continued_sections_count=continued_count,
            completed_docx_path=completed_docx_str,
            completed_md_path=completed_md_str,
            validation_passed=validation_passed,
            character_retention_rate=round(retention_rate, 4),
            violations=violations,
            section_summaries=section_summaries,
            processed_sections=processed_sections,
        )

        # 保存審計報表
        report_path = session_dir / "vlm_audit_report.json"
        with open(report_path, "w", encoding="utf-8") as f:
            json.dump(result.to_dict(), f, ensure_ascii=False, indent=2)

        return result
