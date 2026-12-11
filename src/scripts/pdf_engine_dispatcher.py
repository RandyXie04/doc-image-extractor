import sys
import argparse
import os
import json
import time
from pathlib import Path
from typing import Optional
import fitz

# Anchor project root to sys.path
try:
    from src.utils.path_helper import is_frozen, strip_known_doc_extension
except ImportError:
    _fallback_root = Path(__file__).parent.parent.parent.resolve()
    if str(_fallback_root) not in sys.path:
        sys.path.insert(0, str(_fallback_root))
    from src.utils.path_helper import is_frozen, strip_known_doc_extension

if not is_frozen():
    root_dir = Path(__file__).parent.parent.parent.resolve()
    if str(root_dir) not in sys.path:
        sys.path.insert(0, str(root_dir))

def is_vector_pdf(pdf_path, text_threshold=100):
    """
    Check if a PDF is primarily vector/text-based by sampling the first few pages.
    """
    try:
        with fitz.open(pdf_path) as doc:
            total_text_length = 0
            pages_to_check = min(5, len(doc))
            if pages_to_check == 0:
                return False
                
            for i in range(pages_to_check):
                page = doc[i]
                text = getattr(page, "get_text")("text")
                total_text_length += len(text.strip())
                
            return (total_text_length / pages_to_check) > text_threshold
    except Exception as e:
        print(f"Error checking PDF type: {e}")
        return False

def _load_template_style_names(template_path: Optional[str] = None) -> Optional[set[str]]:
    """Resolve active template paragraph style names whitelist when available."""
    try:
        from src.utils.path_helper import resolve_active_template_path
        from src.scripts.pdf_font_analyzer import read_docx_styles

        resolved = resolve_active_template_path(template_path)
        if resolved is None:
            return None
        names = read_docx_styles(str(resolved))
        return set(names) if names else None
    except Exception:
        return None


def _validate_safe_stem(raw_stem: Optional[str], output_dir: str) -> Optional[str]:
    """Validate optional output_stem against path traversal and ensure target paths stay inside output_dir."""
    if raw_stem is None:
        return None
    candidate = str(raw_stem).strip()
    if (
        not candidate
        or candidate in (".", "..")
        or any(sep in candidate for sep in ("/", "\\", "..", ":"))
        or Path(candidate).name != candidate
    ):
        raise ValueError(f"不合法的輸出檔名 (output_stem): {raw_stem!r}")

    candidate = strip_known_doc_extension(candidate)
    if not candidate or candidate in (".", ".."):
        raise ValueError(f"不合法的輸出檔名 (output_stem): {raw_stem!r}")

    resolved_out = Path(output_dir).resolve()
    md_target = (resolved_out / f"{candidate}.md").resolve()
    audit_target = (resolved_out / f"{candidate}_audit.json").resolve()
    images_target = (resolved_out / "images" / candidate).resolve()
    if (
        not md_target.is_relative_to(resolved_out)
        or not audit_target.is_relative_to(resolved_out)
        or not images_target.is_relative_to(resolved_out)
    ):
        raise ValueError(f"輸出路徑超出允許目錄範圍: {raw_stem!r}")
    return candidate


def extract_with_pymupdf(
    pdf_path,
    output_dir,
    style_mapping,
    output_stem=None,
    no_footnote=True,
    ai_kaiti=False,
    ai_kaiti_threshold=0.65,
    fonts_json_path=None,
    preserve_inline_formatting: bool = False,
    strip_front_matter: bool = False,
    inline_style_mapping=None,
    template_style_names=None,
    footnote_mode: Optional[str] = None,
):
    """
    High-precision extraction using book_layout_extractor:
    - Header & footer removal
    - Footnotes extraction and dual-way anchor matching
    - Heading style detection (H1, H2, H3, H4)
    - Paragraph line-wrap reflow
    """
    output_stem = _validate_safe_stem(output_stem, output_dir)
    from src.extraction.citation_and_footnote_utils import normalize_footnote_mode
    from src.scripts.book_layout_extractor import process_book_vector_pdf

    eff_mode = normalize_footnote_mode(footnote_mode, no_footnote=bool(no_footnote))

    def on_progress(percent, msg):
        print(json.dumps({"progress": percent, "message": msg}))
        sys.stdout.flush()

    out_md_path, audit_data = process_book_vector_pdf(
        pdf_path=pdf_path,
        output_dir=output_dir,
        output_stem=output_stem,
        style_mapping=style_mapping,
        progress_callback=on_progress,
        enable_footnotes=(eff_mode != "none"),
        no_footnote=(eff_mode == "none"),
        footnote_mode=eff_mode,
        ai_kaiti=ai_kaiti,
        ai_kaiti_threshold=ai_kaiti_threshold,
        fonts_json_path=fonts_json_path,
        preserve_inline_formatting=preserve_inline_formatting,
        inline_style_mapping=inline_style_mapping,
        template_style_names=template_style_names,
        strip_front_matter=strip_front_matter,
    )

    # Save structured audit tracking file
    audit_txt_path = os.path.join(output_dir, f"{output_stem or 'conversion'}_audit.json")
    with open(audit_txt_path, "w", encoding="utf-8") as f:
        json.dump(audit_data, f, ensure_ascii=False, indent=2)

    print(json.dumps({"progress": 90, "message": f"[INFO] 版面分析與文字結構化完成，已消除頁眉頁碼並匹配 {audit_data['footnotes_matched'] + audit_data['footnotes_fallback']} 條腳注。"}))
    sys.stdout.flush()
    return out_md_path, audit_data

def main(argv: Optional[list[str]] = None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--file", type=str, required=True, help="Specific PDF file to process")
    parser.add_argument("--output_dir", type=str, default="data/03_output", help="Output directory")
    parser.add_argument("--output_stem", type=str, default=None, help="Stem name for output files")
    parser.add_argument("--style_mapping", type=str, default="{}", help="JSON string for heading style mapping")
    parser.add_argument("--style_mapping_file", "--style-mapping-file", dest="style_mapping_file", type=str, default=None, help="Path to JSON file for heading style mapping")
    parser.add_argument("--fonts_json", "--fonts-json", dest="fonts_json", type=str, default=None, help="Path to session fonts.json mapping file")
    parser.add_argument("--template_path", "--template", dest="template_path", type=str, default=None, help="Optional Word template .docx path for style whitelist")
    parser.add_argument("--engine", type=str, default="auto", choices=["auto", "pymupdf", "suryaocr", "rapiddoc"], help="Forced engine choice")
    parser.add_argument("--header_ratio", type=float, default=0.1)
    parser.add_argument("--footer_ratio", type=float, default=0.1)
    parser.add_argument("--left_ratio", type=float, default=0.0)
    parser.add_argument("--right_ratio", type=float, default=0.0)
    parser.add_argument("--no_footnote", action="store_true", help="Disable footnote extraction and matching")
    parser.add_argument("--footnote_mode", "--footnote-mode", dest="footnote_mode", type=str, default=None, help="Footnote mode: none, auto, circled, bracket, hex_bracket, superscript")
    parser.add_argument("--ai_kaiti", action="store_true", help="Enable Gemini Vision AI Kaiti detection")
    parser.add_argument("--ai_kaiti_threshold", type=float, default=0.65, help="Confidence threshold for AI Kaiti detection")
    parser.add_argument("--preserve-inline-formatting", "--preserve_inline_formatting", dest="preserve_inline_formatting", action="store_true", help="Emit inline sup/sub/italic/bold formatting in body text")
    parser.add_argument("--strip-front-matter", "--strip_front_matter", dest="strip_front_matter", action="store_true", help="Strip detected TOC and copyright front-matter pages")
    args = parser.parse_args(argv)
    args.output_stem = _validate_safe_stem(args.output_stem, args.output_dir)

    from src.extraction.citation_and_footnote_utils import normalize_footnote_mode
    eff_fn_mode = normalize_footnote_mode(args.footnote_mode, no_footnote=bool(args.no_footnote))
    eff_no_footnote = eff_fn_mode == "none"

    if args.style_mapping_file and os.path.exists(args.style_mapping_file):
        try:
            with open(args.style_mapping_file, "r", encoding="utf-8") as smf:
                args.style_mapping = smf.read()
        except Exception as sm_err:
            print(f"[WARN] Failed to read style_mapping_file {args.style_mapping_file}: {sm_err}")

    parsed_inline_mapping = None
    try:
        sm_obj = json.loads(args.style_mapping) if isinstance(args.style_mapping, str) else args.style_mapping
        if isinstance(sm_obj, dict) and isinstance(sm_obj.get("inline_style_mapping"), dict):
            parsed_inline_mapping = sm_obj.get("inline_style_mapping")
    except Exception:
        parsed_inline_mapping = None

    engine_choice = "suryaocr" if args.engine == "rapiddoc" else args.engine

    print(json.dumps({"progress": 5, "message": "[INFO] 正在分析文件類型與文字密度..."}))
    sys.stdout.flush()

    if engine_choice == "auto":
        if is_vector_pdf(args.file):
            print(json.dumps({"progress": 10, "message": "[INFO] 自動辨識為原生向量 PDF，切換至 PyMuPDF 高速引擎。"}))
            engine_choice = "pymupdf"
        else:
            print(json.dumps({"progress": 10, "message": "[INFO] 自動辨識為掃描檔/圖片型 PDF，切換至 Surya OCR 深度 OCR 引擎。"}))
            engine_choice = "suryaocr"
    sys.stdout.flush()

    print(json.dumps({"metric": {"stage": "dispatcher", "engine": engine_choice}}))
    sys.stdout.flush()
    t_dispatch_start = time.perf_counter()

    if engine_choice == "pymupdf":
        template_style_names = (
            _load_template_style_names(args.template_path)
            if args.preserve_inline_formatting
            else None
        )
        extract_with_pymupdf(
            args.file,
            args.output_dir,
            args.style_mapping,
            output_stem=args.output_stem,
            no_footnote=eff_no_footnote,
            footnote_mode=eff_fn_mode,
            ai_kaiti=args.ai_kaiti,
            ai_kaiti_threshold=args.ai_kaiti_threshold,
            fonts_json_path=args.fonts_json,
            preserve_inline_formatting=args.preserve_inline_formatting,
            strip_front_matter=args.strip_front_matter,
            inline_style_mapping=parsed_inline_mapping,
            template_style_names=template_style_names,
        )
    else:
        # v2.1 修正：避免使用 subprocess 啟動不存在於 _MEIPASS 的 process_ocr.py
        try:
            from src.scripts import process_ocr as _process_ocr; process_ocr = _process_ocr
            # 優先嘗試透過 module import 執行
            ocr_args = argparse.Namespace(
                file=args.file,
                output_dir=args.output_dir,
                output_stem=args.output_stem,
                style_mapping=args.style_mapping,
                style_mapping_file=args.style_mapping_file,
                no_footnote=eff_no_footnote,
                footnote_mode=eff_fn_mode,
                image_dir=None
            )
            if hasattr(process_ocr, "main"):
                process_ocr.main(ocr_args)
            else:
                pass
        except ImportError as e:
            # 開發環境下，若仍需 subprocess，則作為 Fallback
            from src.utils.path_helper import is_frozen, get_project_dir
            if not is_frozen():
                process_ocr_path = str(get_project_dir() / "src" / "scripts" / "process_ocr.py")
                cmd = [
                    sys.executable, process_ocr_path, 
                    "--file", args.file, 
                    "--output_dir", args.output_dir, 
                    "--style_mapping", args.style_mapping,
                    "--footnote_mode", eff_fn_mode,
                ]
                if args.style_mapping_file:
                    cmd.extend(["--style_mapping_file", args.style_mapping_file])
                if args.output_stem:
                    cmd.extend(["--output_stem", args.output_stem])
                if eff_no_footnote:
                    cmd.append("--no_footnote")
                import subprocess
                proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")
                for line in (proc.stdout or []):
                    line = line.strip()
                    if line:
                        if line.startswith("{") and ("progress" in line or "metric" in line):
                            print(line)
                        else:
                            progress_val = 50
                            print(json.dumps({"progress": progress_val, "message": line}))
                        sys.stdout.flush()
                proc.wait()
                if proc.returncode != 0:
                    raise RuntimeError(f"process_ocr.py subprocess failed with exit code {proc.returncode}")
            else:
                raise RuntimeError("Frozen environment 中無法獨立啟動 process_ocr.py 子程序，請確認模組能被 import") from e
        
        # If output_stem is specified and Surya OCR produced a file based on args.file basename, rename if needed
        raw_base = strip_known_doc_extension(os.path.basename(args.file))
        raw_out = os.path.join(args.output_dir, f"{raw_base}.md")
        target_out = os.path.join(args.output_dir, f"{args.output_stem}.md") if args.output_stem else raw_out
        resolved_out_dir = Path(args.output_dir).resolve()
        if not Path(target_out).resolve().is_relative_to(resolved_out_dir):
            raise ValueError(f"輸出路徑超出允許目錄範圍: {target_out!r}")

        if args.output_stem and os.path.exists(raw_out) and raw_out != target_out:
            import shutil
            shutil.move(raw_out, target_out)

        proc = locals().get("proc"); process_ocr = locals().get("process_ocr")
        if proc is not None and proc.returncode != 0:
            raise RuntimeError(f"Surya OCR execution failed with code {proc.returncode}")
        elif 'proc' not in locals() and not hasattr(process_ocr, "main"):
            raise RuntimeError("process_ocr.py is missing or empty, cannot execute Surya OCR.")

        if not os.path.exists(target_out):
            raise RuntimeError(f"Surya OCR 執行未生成預期之輸出檔案: {target_out}")

    print(json.dumps({"metric": {"stage": "dispatcher_done", "engine": engine_choice, "t_dispatch_s": round(time.perf_counter() - t_dispatch_start, 4)}}))
    sys.stdout.flush()

if __name__ == "__main__":
    main()
