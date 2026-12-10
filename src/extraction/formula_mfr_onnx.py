# -*- coding: utf-8 -*-
"""
Local Single-File MFR ONNX Predictor (`src/extraction/formula_mfr_onnx.py`)
===========================================================================
Deep module encapsulating local zero-token Mathematical Formula Recognition (MFR)
using single-file `models/pdf_extract_mfr.onnx` (PP-FormulaNet_plus-M ONNX):
  - Polymorphic input normalization (bytes, Path, PIL.Image, np.ndarray) with
    RGBA white-background alpha flattening and blank-image short-circuiting.
  - Ink-margin cropping, aspect-preserving resize/pad to 384x384, and
    UniMERNet grayscale normalization.
  - CUDA / DirectML / CPU ONNX Runtime execution with session caching and
    automatic CPU fallback.
  - Embedded BPE tokenizer decoding from ONNX `character` metadata (supporting
    both `tokenizers` and pure-Python ByteLevel fallback).
  - Symmetric LaTeX environment/bracket cleanup + `sanitize_latex()`.
"""

from __future__ import annotations

import io
import json
import logging
import math
import re
import unicodedata
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

import cv2
import numpy as np
import onnxruntime as ort
from PIL import Image, ImageOps

from config import PATHS
from src.extraction.formula_exporter import sanitize_latex
from src.extraction.formula_recognizer import is_blank_or_degenerate

logger = logging.getLogger(__name__)

DEFAULT_MFR_PROVIDERS = ("CUDAExecutionProvider", "DmlExecutionProvider", "CPUExecutionProvider")
DEFAULT_MFR_MODEL_CANDIDATES = (
    PATHS.models_dir / "pdf_extract_mfr.onnx",
    PATHS.bundle_root / "models" / "pdf_extract_mfr.onnx",
    Path("models/pdf_extract_mfr.onnx"),
)

_MFR_SESSION_CACHE: Dict[Tuple[str, Tuple[str, ...]], ort.InferenceSession] = {}

_ENV_TYPES = (
    "array",
    "matrix",
    "pmatrix",
    "bmatrix",
    "vmatrix",
    "Bmatrix",
    "Vmatrix",
    "cases",
    "aligned",
    "gathered",
    "align",
    "align*",
)
_ENV_BEGIN_PATTERNS = {env: re.compile(r"\\begin\{" + re.escape(env) + r"\}") for env in _ENV_TYPES}
_ENV_END_PATTERNS = {env: re.compile(r"\\end\{" + re.escape(env) + r"\}") for env in _ENV_TYPES}
_ENV_FORMAT_PATTERNS = {
    env: re.compile(r"\\begin\{" + re.escape(env) + r"\}\{([^}]*)\}") for env in _ENV_TYPES
}
_LEFT_CMD_RE = re.compile(r"\\left(?![a-zA-Z])")
_RIGHT_CMD_RE = re.compile(r"\\right(?![a-zA-Z])")
_UP_CMD_RE = re.compile(r"\\up([a-zA-Z]+)")
_UNSUPPORTED_CMD_RE = re.compile(
    r"\\(?:lefteqn|boldmath|ensuremath|centering|textsubscript|sides|textsl|textcent|emph|protect|null)\b"
)
_REPLACEMENTS: Tuple[Tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\\underbar"), r"\\underline"),
    (re.compile(r"\\Bar"), r"\\hat"),
    (re.compile(r"\\Hat"), r"\\hat"),
    (re.compile(r"\\Tilde"), r"\\tilde"),
    (re.compile(r"\\slash"), "/"),
    (re.compile(r"\\textperthousand"), "‰"),
    (re.compile(r"\\textunderscore"), r"\\_"),
    (re.compile(r"\\fint"), "⨏"),
)


@lru_cache(maxsize=1)
def _unicode_to_byte_map() -> Dict[str, int]:
    bs = (
        list(range(ord("!"), ord("~") + 1))
        + list(range(ord("¡"), ord("¬") + 1))
        + list(range(ord("®"), ord("ÿ") + 1))
    )
    cs = bs[:]
    n = 0
    for b in range(256):
        if b not in bs:
            bs.append(b)
            cs.append(256 + n)
            n += 1
    return {chr(c): b for b, c in zip(bs, cs)}


class _EmbeddedBpeDecoder:
    """Decodes int64 token ID sequences from ONNX `character` metadata."""

    def __init__(self, character_meta: Dict[str, Any]) -> None:
        self.eos_token_id = 2
        self._fast_tokenizer: Any = None
        self._id_to_token: Dict[int, str] = {}
        self._special_ids: set[int] = {0, 1, 2, 3}

        fast_tok_obj = character_meta.get("fast_tokenizer_file")
        if not isinstance(fast_tok_obj, dict):
            raise ValueError("Invalid ONNX character metadata: missing 'fast_tokenizer_file'.")

        vocab = fast_tok_obj.get("model", {}).get("vocab", {})
        if isinstance(vocab, dict):
            for tok, idx in vocab.items():
                if isinstance(idx, int):
                    self._id_to_token[idx] = str(tok)

        for item in fast_tok_obj.get("added_tokens", []) or []:
            if isinstance(item, dict) and isinstance(item.get("id"), int):
                tid = int(item["id"])
                content = str(item.get("content", ""))
                self._id_to_token[tid] = content
                if item.get("special"):
                    self._special_ids.add(tid)
                if content == "</s>":
                    self.eos_token_id = tid

        tok_cfg = character_meta.get("tokenizer_config_file")
        if isinstance(tok_cfg, dict):
            decoder_map = tok_cfg.get("added_tokens_decoder")
            if isinstance(decoder_map, dict):
                for raw_id, info in decoder_map.items():
                    if isinstance(info, dict):
                        try:
                            tid = int(raw_id)
                        except (TypeError, ValueError):
                            continue
                        content = str(info.get("content", ""))
                        self._id_to_token[tid] = content
                        if info.get("special"):
                            self._special_ids.add(tid)

        try:
            from tokenizers import AddedToken, Tokenizer as TokenizerFast

            buf = json.dumps(fast_tok_obj).encode("utf-8")
            tok = TokenizerFast.from_buffer(buf)
            if isinstance(tok_cfg, dict) and isinstance(tok_cfg.get("added_tokens_decoder"), dict):
                special_tokens: List[Union[str, AddedToken]] = []
                regular_tokens: List[Union[str, AddedToken]] = []
                for _, info in sorted(
                    tok_cfg["added_tokens_decoder"].items(),
                    key=lambda kv: int(kv[0]) if str(kv[0]).isdigit() else 0,
                ):
                    if not isinstance(info, dict):
                        continue
                    added = AddedToken(**info)
                    if info.get("special"):
                        special_tokens.append(added)
                    else:
                        regular_tokens.append(added)
                if regular_tokens:
                    tok.add_tokens(regular_tokens)
                if special_tokens:
                    tok.add_special_tokens(special_tokens)
            self._fast_tokenizer = tok
        except Exception:
            self._fast_tokenizer = None

    def decode(self, token_ids: Sequence[int]) -> str:
        """Decode a single 1D token ID sequence up to EOS into a raw LaTeX string."""
        trimmed: List[int] = []
        for raw_tid in token_ids:
            tid = int(raw_tid)
            if tid == self.eos_token_id:
                trimmed.append(tid)
                break
            trimmed.append(tid)

        if self._fast_tokenizer is not None:
            return str(self._fast_tokenizer.decode(trimmed, skip_special_tokens=True))

        u2b = _unicode_to_byte_map()
        raw_bytes = bytearray()
        for tid in trimmed:
            if tid in self._special_ids:
                continue
            tok = self._id_to_token.get(tid, "")
            for ch in tok:
                if ch in u2b:
                    raw_bytes.append(u2b[ch])
                else:
                    raw_bytes.extend(ch.encode("utf-8"))
        return raw_bytes.decode("utf-8", errors="replace")


_BEGIN_OR_END_TOKEN_RE = re.compile(r"\\(begin|end)\{([a-zA-Z*]+)\}")
_ALIGNMENT_WRAPPER_ENVS = {"aligned", "align", "align*", "gathered"}
_EMPTY_STYLE_MACRO_RE = re.compile(
    r"\\(?:boldsymbol|mathbf|mathrm|mathit|mathsf|mathcal|mathbb|mathfrak|mathscr|text|mbox)\*?\s*\{\s*\}"
)
_STARRED_FONT_CMD_RE = re.compile(
    r"\\(mathsf|mathrm|mathbf|mathit|mathcal|mathbb|mathfrak)\*\s*\{"
)
_SPACED_ROMAN_WORD_RE = re.compile(
    r"\\(mathrm|mathsf|operatorname\*?)\{([A-Za-z](?:[ \t]+[A-Za-z])+)\}"
)
_SPACED_DIGITS_RE = re.compile(
    r"(\\(?:d?t?c?frac|binom)[ \t]+\d+[ \t]+\d+)|(\d+(?:[ \t]+\d+)+)"
)
_DANGLING_PRESCRIPT_RE = re.compile(
    r"(^|\\begin\{(?:aligned|align\*?|gathered|cases|[bpvBV]?matrix|array)\}(?:\{[^{}]*\})?|\\\\|[&=+\-\(\[])(\s*)(?=[\^_])"
)


def _find_matching_env_end(text: str) -> Optional[Tuple[str, int, int]]:
    """
    If `text` starts with `\\begin{env}` and its matching `\\end{env}` closes at the
    very end of `text`, return `(env_name, body_start_idx, body_end_idx)`.
    """
    m_first = re.match(r"^\\begin\{([a-zA-Z*]+)\}", text)
    if not m_first:
        return None
    outer_env = m_first.group(1)
    depth = 0
    for m in _BEGIN_OR_END_TOKEN_RE.finditer(text):
        kind = m.group(1)
        if kind == "begin":
            depth += 1
        else:
            depth -= 1
            if depth == 0:
                if m.end() == len(text) and m.group(2) == outer_env:
                    return (outer_env, m_first.end(), m.start())
                return None
    return None


def _has_top_level_row_break(text: str) -> bool:
    """Return True if `\\\\` row break appears outside any nested `\\begin...\\end`."""
    depth = 0
    i = 0
    n = len(text)
    while i < n:
        if text[i] == "\\":
            m_env = _BEGIN_OR_END_TOKEN_RE.match(text, i)
            if m_env:
                depth += 1 if m_env.group(1) == "begin" else -1
                depth = max(0, depth)
                i = m_env.end()
                continue
            if i + 1 < n and text[i + 1] == "\\":
                if depth == 0:
                    return True
                i += 2
                continue
            i += 2
            continue
        i += 1
    return False


def _unwrap_single_row_aligned(text: str) -> str:
    """Unwrap redundant outer `\\begin{aligned}...\\end{aligned}` when it has only one row."""
    s = text.strip()
    while True:
        matched = _find_matching_env_end(s)
        if matched is None:
            return s
        outer_env, b_start, b_end = matched
        if outer_env not in _ALIGNMENT_WRAPPER_ENVS:
            return s
        inner = re.sub(r"(?:\\\\\s*)+$", "", s[b_start:b_end].strip()).strip()
        if _has_top_level_row_break(inner):
            return s
        s = inner


def _strip_top_level_ampersands(text: str) -> str:
    """Remove illegal unescaped `&` (and `& {}`) occurring outside any LaTeX environment."""
    out: List[str] = []
    depth = 0
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\":
            m_env = _BEGIN_OR_END_TOKEN_RE.match(text, i)
            if m_env:
                depth += 1 if m_env.group(1) == "begin" else -1
                depth = max(0, depth)
                out.append(m_env.group(0))
                i = m_env.end()
                continue
            if i + 1 < n:
                out.append(text[i : i + 2])
                i += 2
                continue
            out.append(ch)
            i += 1
            continue

        if ch == "&" and depth == 0:
            i += 1
            m_empty = re.match(r"\s*\{\s*\}\s*", text[i:])
            if m_empty:
                i += m_empty.end()
            out.append(" ")
            continue

        out.append(ch)
        i += 1
    return "".join(out)


def clean_mfr_latex(raw_latex: str) -> str:
    """Clean BPE token artifacts, balance environments/delimiters, and normalize LaTeX."""
    text = unicodedata.normalize("NFKC", raw_latex or "").strip()
    if not text:
        return ""

    # 1. Balance environments (\begin{...} / \end{...})
    for env in _ENV_TYPES:
        begin_count = len(_ENV_BEGIN_PATTERNS[env].findall(text))
        end_count = len(_ENV_END_PATTERNS[env].findall(text))
        if begin_count == end_count:
            continue
        if end_count > begin_count:
            fmt_match = _ENV_FORMAT_PATTERNS[env].search(text)
            default_fmt = "{c}" if env == "array" else ""
            fmt_str = f"{{{fmt_match.group(1)}}}" if fmt_match else default_fmt
            text = (f"\\begin{{{env}}}{fmt_str} " * (end_count - begin_count)) + text
        else:
            text = text + (f" \\end{{{env}}}" * (begin_count - end_count))

    # 2. Strip unmatched \left / \right pairs so KaTeX renders cleanly
    if len(_LEFT_CMD_RE.findall(text)) != len(_RIGHT_CMD_RE.findall(text)):
        text = re.sub(r"\\left\.?|\\right\.?", "", text)

    # 3. Normalize unsupported macros & starred font commands
    text = _UP_CMD_RE.sub(
        lambda m: m.group(0) if m.group(1) in ("arrow", "downarrow", "lus", "silon") else f"\\{m.group(1)}",
        text,
    )
    text = _UNSUPPORTED_CMD_RE.sub("", text)
    text = _STARRED_FONT_CMD_RE.sub(r"\\\1{", text)
    for pattern, repl in _REPLACEMENTS:
        text = pattern.sub(repl, text)

    # 4. Collapse BPE spaces inside braces/subscripts/commands & Roman words/digits
    text = re.sub(r"(\\[a-zA-Z]+)\s+\{", r"\1{", text)
    text = re.sub(r"\}\s+\{", "}{", text)
    text = re.sub(r"\{\s+", "{", text)
    text = re.sub(r"\s+\}", "}", text)
    text = _SPACED_ROMAN_WORD_RE.sub(
        lambda m: f"\\{m.group(1)}{{{re.sub(r'[ \\t]+', '', m.group(2))}}}",
        text,
    )
    text = _SPACED_DIGITS_RE.sub(
        lambda m: m.group(1) if m.group(1) else re.sub(r"[ \t]+", "", m.group(2)),
        text,
    )
    text = re.sub(r"(\d)[ \t]*\.[ \t]*(\d)", r"\1.\2", text)
    text = re.sub(r"\s*(?<!\\)([\^_])\s*", r"\1", text)

    # 5. Iteratively strip empty style macros & flatten double-nested redundant scripts
    while True:
        prev = text
        text = _EMPTY_STYLE_MACRO_RE.sub("", text)
        text = re.sub(r"(?<!\\)[\^_]\{\s*\}", "", text)
        text = re.sub(r"(?<!\\)_\{\s*(?<!\\)_\{([^{}]*)\}\s*\}", r"_{\1}", text)
        text = re.sub(r"(?<!\\)\^\{\s*(?<!\\)\^\{([^{}]*)\}\s*\}", r"^{\1}", text)
        text = re.sub(r"(?<!\\)_\{\s*(?<!\\)_([a-zA-Z0-9]|\\[a-zA-Z]+)\s*\}", r"_{\1}", text)
        text = re.sub(r"(?<!\\)\^\{\s*(?<!\\)\^([a-zA-Z0-9]|\\[a-zA-Z]+)\s*\}", r"^{\1}", text)
        if text == prev:
            break

    # 6. Strip trailing empty matrix/env row breaks and normalize bracketed matrices & cases
    text = re.sub(
        r"(?:\\\\\s*)+(\\end\{(?:[bpvBV]?matrix|array|cases|aligned|align\*?|gathered)\})",
        r"\1",
        text,
    )
    text = re.sub(
        r"\\left\[\s*\\begin\{matrix\}((?:(?!\\begin\{matrix\})[\s\S])*?)\\end\{matrix\}\s*\\right\]",
        r"\\begin{bmatrix}\1\\end{bmatrix}",
        text,
    )
    text = re.sub(
        r"\\left\(\s*\\begin\{matrix\}((?:(?!\\begin\{matrix\})[\s\S])*?)\\end\{matrix\}\s*\\right\)",
        r"\\begin{pmatrix}\1\\end{pmatrix}",
        text,
    )
    text = re.sub(
        r"\\left\|\s*\\begin\{matrix\}((?:(?!\\begin\{matrix\})[\s\S])*?)\\end\{matrix\}\s*\\right\|",
        r"\\begin{vmatrix}\1\\end{vmatrix}",
        text,
    )
    text = re.sub(
        r"\\left\\\{\s*\\begin\{matrix\}((?:(?!\\begin\{matrix\})[\s\S])*?)\\end\{matrix\}\s*\\right\\\}",
        r"\\begin{Bmatrix}\1\\end{Bmatrix}",
        text,
    )
    text = re.sub(
        r"\\left\\\{\s*\\begin\{cases\}((?:(?!\\begin\{cases\})[\s\S])*?)\\end\{cases\}\s*\\right\.",
        r"\\begin{cases}\1\\end{cases}",
        text,
    )

    # 7. Strip leading forced spaces, unwrap redundant single-row outer aligned & strip illegal top-level '&'
    text = re.sub(r"^(?:\\\s+)+", "", text).strip()
    text = _unwrap_single_row_aligned(text)
    text = _strip_top_level_ampersands(text)

    # 8. Unwrap over-braced infix operators (e.g. e(t){=}\theta{-}\theta -> e(t) = \theta - \theta)
    #    and prepend empty base '{}' to dangling left prescripts (^0_3\boldsymbol{T} -> {}^0_3\boldsymbol{T})
    text = re.sub(
        r"(?<=[a-zA-Z0-9\)\]\}]\s)\{\s*([=+\-])\s*\}(?=\s*[a-zA-Z0-9\\\(\[])|"
        r"(?<=[a-zA-Z0-9\)\]\}])\{\s*([=+\-])\s*\}(?=\s*[a-zA-Z0-9\\\(\[])",
        lambda m: f" {m.group(1) or m.group(2)} ",
        text,
    )
    text = re.sub(r"^(?:\\\s+)+", "", text).strip()
    text = _DANGLING_PRESCRIPT_RE.sub(
        lambda m: f"{m.group(1)}{' ' if (m.group(1) and not m.group(2)) else m.group(2)}{{}}",
        text,
    )
    text = re.sub(r"\s+", " ", text).strip()

    while text.endswith("\\"):
        text = text[:-1].rstrip()

    return sanitize_latex(text)


class FormulaMfrOnnxPredictor:
    """
    Single-file local Mathematical Formula Recognition (MFR) predictor
    backed by `models/pdf_extract_mfr.onnx` (PP-FormulaNet_plus-M, 384x384).
    """

    def __init__(
        self,
        model_path: Optional[Union[str, Path]] = None,
        providers: Optional[Sequence[str]] = None,
        input_size: Tuple[int, int] = (384, 384),
        intra_op_num_threads: int = 4,
    ) -> None:
        self.input_size = input_size
        self.model_path = self._resolve_model_path(model_path)
        self.providers = tuple(providers) if providers is not None else DEFAULT_MFR_PROVIDERS
        self.intra_op_num_threads = intra_op_num_threads
        self.session = self._init_session()
        self.input_name = self.session.get_inputs()[0].name
        self.output_name = self.session.get_outputs()[0].name
        self.decoder = self._init_decoder()

    def _resolve_model_path(self, model_path: Optional[Union[str, Path]]) -> Path:
        if model_path is not None:
            p = Path(model_path).resolve()
            if not p.is_file():
                raise FileNotFoundError(f"Specified MFR model not found: {p}")
            return p
        for candidate in DEFAULT_MFR_MODEL_CANDIDATES:
            resolved = candidate.resolve()
            if resolved.is_file():
                return resolved
        raise FileNotFoundError(
            "Local MFR model 'pdf_extract_mfr.onnx' not found. "
            f"Checked: {[str(c) for c in DEFAULT_MFR_MODEL_CANDIDATES]}"
        )

    def _init_session(self) -> ort.InferenceSession:
        try:
            avail_raw = (
                ort.get_available_providers()
                if callable(getattr(ort, "get_available_providers", None))
                else []
            )
            available = set(avail_raw) if avail_raw else set()
        except Exception:
            available = set()

        if available:
            effective_providers = tuple(p for p in self.providers if p in available) or (
                "CPUExecutionProvider",
            )
        else:
            effective_providers = tuple(self.providers)

        cache_key = (str(self.model_path), effective_providers)
        if cache_key in _MFR_SESSION_CACHE:
            return _MFR_SESSION_CACHE[cache_key]

        options = ort.SessionOptions()
        options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        options.intra_op_num_threads = self.intra_op_num_threads
        options.log_severity_level = 3

        if "DmlExecutionProvider" in effective_providers:
            options.enable_mem_pattern = False
            options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL

        try:
            session = ort.InferenceSession(
                str(self.model_path), sess_options=options, providers=list(effective_providers)
            )
            logger.info("FormulaMfrOnnxPredictor loaded on providers: %s", session.get_providers())
        except Exception as exc:
            logger.warning(
                "Failed to initialize MFR ORT session with providers %s (%s). Falling back to CPU.",
                effective_providers,
                exc,
            )
            cpu_key = (str(self.model_path), ("CPUExecutionProvider",))
            if cpu_key in _MFR_SESSION_CACHE:
                return _MFR_SESSION_CACHE[cpu_key]
            session = ort.InferenceSession(
                str(self.model_path), sess_options=options, providers=["CPUExecutionProvider"]
            )
            _MFR_SESSION_CACHE[cpu_key] = session
            return session

        _MFR_SESSION_CACHE[cache_key] = session
        return session

    def _init_decoder(self) -> _EmbeddedBpeDecoder:
        meta = self.session.get_modelmeta().custom_metadata_map
        raw_char = meta.get("character")
        if not raw_char:
            raise ValueError(f"MFR ONNX model {self.model_path} is missing 'character' metadata.")
        char_data = json.loads(raw_char)
        return _EmbeddedBpeDecoder(char_data)

    @property
    def active_provider(self) -> str:
        providers = self.session.get_providers()
        return providers[0] if providers else "CPUExecutionProvider"

    @staticmethod
    def _to_rgb_pil(image: Union[bytes, str, Path, Image.Image, np.ndarray]) -> Image.Image:
        if isinstance(image, bytes):
            pil_img = Image.open(io.BytesIO(image))
        elif isinstance(image, (str, Path)):
            p = Path(image)
            if not p.is_file():
                raise FileNotFoundError(f"Input image not found: {p}")
            pil_img = Image.open(str(p))
        elif isinstance(image, Image.Image):
            pil_img = image
        elif isinstance(image, np.ndarray):
            if image.ndim == 2:
                pil_img = Image.fromarray(image).convert("RGB")
            elif image.ndim == 3 and image.shape[2] == 4:
                pil_img = Image.fromarray(image, "RGBA")
            elif image.ndim == 3 and image.shape[2] == 3:
                pil_img = Image.fromarray(image, "RGB")
            else:
                raise ValueError(f"Unsupported ndarray shape: {image.shape}")
        else:
            raise TypeError(f"Unsupported image input type: {type(image)}")

        # Flatten alpha channel against white background to preserve dark ink contrast
        if pil_img.mode in ("RGBA", "LA") or (pil_img.mode == "P" and "transparency" in pil_img.info):
            rgba = pil_img.convert("RGBA")
            bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
            bg.paste(rgba, mask=rgba.split()[3])
            return bg.convert("RGB")
        return pil_img.convert("RGB") if pil_img.mode != "RGB" else pil_img

    @staticmethod
    def _crop_ink_margin(img: Image.Image) -> Image.Image:
        gray_arr = np.array(img.convert("L"), dtype=np.uint8)
        min_val = int(gray_arr.min())
        max_val = int(gray_arr.max())
        if max_val == min_val:
            return img
        norm = (gray_arr.astype(np.float32) - min_val) / float(max_val - min_val) * 255.0
        mask = (norm < 200.0).astype(np.uint8) * 255
        coords = cv2.findNonZero(mask)
        if coords is None:
            return img
        x, y, w, h = cv2.boundingRect(coords)
        if w <= 0 or h <= 0:
            return img
        return img.crop((x, y, x + w, y + h))

    def preprocess(self, image: Union[bytes, str, Path, Image.Image, np.ndarray]) -> np.ndarray:
        """
        Preprocess a single cropped formula image into float32 tensor `(1, 1, H, W)`
        matching PP-FormulaNet_plus-S ONNX expectations.
        """
        pil_img = self._to_rgb_pil(image)
        cropped = self._crop_ink_margin(pil_img)

        target_h, target_w = self.input_size
        orig_w, orig_h = cropped.size
        short = min(orig_w, orig_h)
        long = max(orig_w, orig_h)
        req_short = min(target_h, target_w)
        if short > 0:
            new_long = max(1, int(req_short * long / short))
            new_w, new_h = (req_short, new_long) if orig_w <= orig_h else (new_long, req_short)
            resized = cropped.resize((new_w, new_h), resample=Image.Resampling.BILINEAR)
        else:
            resized = cropped
        resized.thumbnail((target_w, target_h))

        delta_w = max(0, target_w - resized.width)
        delta_h = max(0, target_h - resized.height)
        pad_left = delta_w // 2
        pad_top = delta_h // 2
        padding = (pad_left, pad_top, delta_w - pad_left, delta_h - pad_top)
        padded = ImageOps.expand(resized, padding)

        arr = np.array(padded, dtype=np.float32) / 255.0
        arr = (arr - 0.7931) / 0.1738
        gray = cv2.cvtColor(arr, cv2.COLOR_BGR2GRAY)

        h, w = gray.shape[:2]
        div_h = math.ceil(h / 16) * 16
        div_w = math.ceil(w / 16) * 16
        if div_h != h or div_w != w:
            gray = np.pad(gray, ((0, div_h - h), (0, div_w - w)), constant_values=1.0)

        return np.ascontiguousarray(gray[np.newaxis, np.newaxis, :, :], dtype=np.float32)

    def predict(self, image: Union[bytes, str, Path, Image.Image, np.ndarray]) -> str:
        """Recognize a single cropped formula image directly into sanitized LaTeX."""
        pil_img = self._to_rgb_pil(image)
        if is_blank_or_degenerate(pil_img):
            return ""
        tensor = self.preprocess(pil_img)
        outputs = self.session.run([self.output_name], {self.input_name: tensor})
        token_matrix = np.asarray(outputs[0])
        if token_matrix.ndim == 1:
            token_seq = token_matrix.tolist()
        else:
            token_seq = token_matrix[0].reshape(-1).tolist()
        raw_latex = self.decoder.decode(token_seq)
        return clean_mfr_latex(raw_latex)
