# Domain Glossary & Script Index (`GLOSSARY.md`)

Single source of truth for `doc-image-extractor` ubiquitous domain language, active module index, and architectural design vocabulary (100% offline LAN publishing toolchain; POD Studio permanently retired per `docs/adr/ADR-001-remove-pod-and-unify-sqlite.md`).

---

## 0. 問題領域 → 核心模組與腳本速查索引

| 問題領域 / 任務 | 核心模組與腳本位置 | 備註 / 關鍵契約 |
| :--- | :--- | :--- |
| **系統入口與啟動設定** | `main.py`, `config/settings.py`, `src/web/app.py`, `src/web/dependencies.py`, `src/scripts/startup_maintenance.py` | FastAPI + Uvicorn LAN server, GPU semaphore (`get_gpu_semaphore`), 24h janitor (`run_full_cleanup`) |
| **全自動整稿路由與任務調度** | `src/web/routers/ocr_router.py`, `src/scripts/pdf_engine_dispatcher.py`, `src/web/static/ocr_pipeline.html` | 自動判別向量 / 掃描 PDF 並分派通道 |
| **高速向量 PDF 解析** | `src/scripts/book_layout_extractor.py`, `src/extraction/book_ast.py`, `src/extraction/table_reconstructor.py` | 原生幾何文字流、三線表重建、inline `<sup>`/`<sub>`、`BookAST` dataclasses |
| **深度 OCR 辨識通道** | `src/scripts/process_ocr.py`, `src/scripts/layout_classifier.py`, `src/scripts/paragraph_reconstruction.py`, `src/scripts/ocr_rare_char_corrector.py` | Surya OCR、水平投影切片、2D 橫帶排序、低信心生僻字 `【缺字】` 覆核 |
| **字型分析與 Word 樣式序列化** | `src/scripts/pdf_font_analyzer.py`, `src/utils/docx_style_profiles.py`, `src/scripts/md_to_docx.py`, `src/scripts/docx_punctuation_processor.py`, `config/fonts.json`, `config/punctuation_rules.json` | 範本樣式白名單、行內字元樣式映射、`\uFFFC` 硬屏障跨 `<w:r>` 標點正規化 |
| **Markdown 後處理與目錄錨定** | `src/extraction/post_processor.py`, `src/extraction/symbol_mapper.py`, `src/extraction/citation_and_footnote_utils.py`, `src/scripts/dictionary_post_processor.py`, `src/founder_tools/core/heading_detector.py`, `src/founder_tools/core/toc_parser.py` | 禁止於 `.md` 階段靜態字典猜字；`config/symbol_mapping.json` |
| **數學公式萃取與 LaTeX 公式工坊** | `src/web/routers/formula_router.py`, `src/extraction/formula_pipeline.py`, `src/extraction/formula_detector.py`, `src/extraction/formula_cropper.py`, `src/extraction/formula_recognizer.py`, `src/extraction/formula_mfr_onnx.py`, `src/extraction/formula_exporter.py`, `src/web/static/formula.html`, `src/web/static/latex_studio.html` | YOLOv8 ONNX (`pdf_extract_mfd.onnx`) + MFR ONNX + MathML 雙向轉換 |
| **圖片無損提取與桌面交付** | `src/web/routers/tools_router.py`, `src/scripts/extract_images.py`, `src/scripts/pdf_image_extractor.py`, `src/scripts/native_dialog.py`, `src/web/static/extract_images.html` | OpenXML / PDF XObject 無損取圖、Alpha 白底化、本機另存與區網下載雙模 |
| **方正字型修復** | `src/founder_tools/fix_founder_fonts.py`, `src/founder_tools/core/ai_kaiti_classifier.py`, `src/founder_tools/core/run_slicer.py`, `src/founder_tools/core/footnote_matcher.py`, `src/web/static/founder_repair.html` | 修復方正 BDC 編碼與亂碼、雙向腳注匹配 |
| **離線校對工作台（P1–P3 已啟用；P4 規劃中）** | `src/proofreading/dictionary_store.py`, `src/proofreading/docx_proofreader.py`, `src/utils/openxml_text.py`, `src/web/routers/proofreading_router.py`, `src/plugins/registry.py` (`id="proofreading"`), `src/web/static/proofreading.html` | OpenCC `s2twp` + 雙分類字表 + P2 追蹤修訂 + P3 線上防重 CRUD 與非阻塞 CSV 備份 (`PROOFREADING_NAS_BACKUP_DIR`) |
| **任務佇列與統一 SQLite 底座** | `src/utils/app_db.py`, `src/utils/task_queue.py` (`data/app.db`: `tasks` + `task_artifacts`), `src/utils/file_guard.py` | WAL 模式、`busy_timeout=5000`、SSE 事件廣播 (`TaskEventBroadcaster`)、`/api/tasks/{task_id}` 持久查詢與下載 |
| **外掛註冊、系統遙測與型別契約** | `src/plugins/base.py`, `src/plugins/registry.py`, `src/web/routers/system_router.py`, `src/web/schemas.py`, `src/extraction/contracts.py`, `src/scripts/generate_ts_contracts.py`, `frontend/src/types/contracts.ts`, `docs/RETURN_TO_OFFICE_DEPLOYMENT_SOP.md` | `StrictApiSchema` / `StrictContractModel` (`extra="forbid"`)、Pydantic → TS 自動生成、回公司落地與硬體升級 SOP |

---

## 1. Domain Concepts

### Vector Extraction Pipeline (高速向量通道)

The extraction pipeline using PyMuPDF (`src/scripts/book_layout_extractor.py`) to parse digital vector PDFs by directly extracting native geometric text streams, font roles, and layout blocks without image rasterization. Includes single-line side-by-side figure assembly (`![](){width=XX%}`), X-projection multi-column caption clustering, opt-in inline `<sup>`/`<sub>` and Latin `*italic*` extraction (`preserve_inline_formatting`, skipping `"ignore"` categories), conditional `標粗` vs `**...**` for `【参考文献】`, opt-in front-matter filtering (`strip_front_matter`), `\x08{2,}` to `...` normalization, and `Hanzi <-> Hanzi/alnum` whitespace cleanup.

### Vector BookAST (`src/extraction/book_ast.py`)

Pure structural AST dataclasses (`ParagraphUnit`, `SectionUnit`, `BookAST`, `SectionAdapter`) emitted by `extract_book_vector_ast` and `build_book_ast` in `src/scripts/book_layout_extractor.py` for geometric layout verification, table reconstruction checks, and downstream structured consumers.

### OCR Pipeline & Hybrid Fallback (深度辨識與雙軌混合通道)

The visual recognition pipeline using Surya OCR (`src/scripts/process_ocr.py`) for scanned/flattened PDFs, paired with `Hybrid Vector/OCR Fallback` where native geometric PDF text streams are mapped via PyMuPDF clipping when reliable. Includes:
- **Horizontal Projection Line Slicing**: `_slice_box_into_lines` splits multi-line boxes via grayscale projection histograms before OCR recognition.
- **2D Reading Flow Clustering**: `sort_blocks_2d_reading_order` groups horizontally adjacent text and figures into 2D bands.
- **Text-Wrapping Paragraph Stitching**: `_merge_wrapping_paragraphs` stitches wrapped fragments around illustrations without merging headings.
- **No-Footnote Mode**: `enable_footnotes=False` / `--no_footnote` disables footnote classification and anchor matching.

### Lossless Image Extraction (圖片無損提取通道)

The extraction pipeline (`src/scripts/extract_images.py`, `src/scripts/pdf_image_extractor.py`) isolating raster and vector figures from Word OpenXML (`word/document.xml`) and PDF XObject streams without lossy re-encoding while flattening alpha transparency against white.

### 3-Stage Formula Extraction & LaTeX Studio (數學公式管線與公式工坊)

Deep extraction pipeline (`src/extraction/formula_pipeline.py`, `formula_detector.py`, `formula_cropper.py`, `formula_recognizer.py`, `formula_exporter.py`) plus zero-token local ONNX crop recognition (`src/extraction/formula_mfr_onnx.py` via `/api/latex_studio/recognize`), emitting sanitized LaTeX, MathML XML (`latex2mathml`), and high-resolution PNG crops.

### Symbol Normalization & Postprocessing (後處理與標點符號規範)

Post-reflow Markdown normalization (`src/extraction/post_processor.py`, `src/extraction/symbol_mapper.py`, `config/symbol_mapping.json`) restoring circled numbers and Chinese parentheses, while prohibiting static Hanzi typo substitution at `.md` stage. Global Taiwanese quote normalization and adjacent-quote pause insertion run post-`.docx` via `apply_punctuation_rules_to_docx` (`src/scripts/docx_punctuation_processor.py`, `config/punctuation_rules.json`) using `\uFFFC` hard barriers across `<m:oMath>`, drawings, `footnoteReference`, tabs, breaks, and `fldChar`.

### Rare Character Review (生僻字覆核)

In `src/scripts/process_ocr.py` and `src/scripts/ocr_rare_char_corrector.py`, non-common ideographs scoring `effective_char_conf < 0.60` (`RARE_CHAR_CONF_THRESHOLD`) are replaced in-place with `【缺字】` (`MISSING_GLYPH_TOKEN`) without guessing characters, and logged with page number, PDF `bbox`, confidence, and context in `{stem}_rare_char_review.txt/.json`.

### Font Metric & Role Analyzer & DOCX Style Whitelist (字型分析與 Word 樣式白名單)

`src/scripts/pdf_font_analyzer.py` and `src/utils/docx_style_profiles.py` inspect PDF font metrics and `.docx` paragraph/character profiles; `config/fonts.json` acts as read-only default fallback while per-file mappings live under `PATHS.scratch_dir/font_mappings/`. Post-Pandoc OpenXML enforcement (`src/scripts/md_to_docx.py`) enforces the template `(styleId, name)` whitelist, assigns character `styleId`s via `<w:rStyle>`, coalesces continuation tables, and strips `<w:tblHeader/>` unless `--repeat-table-header` is enabled.

### Offline Proofreading Workbench & Unified Dictionary (`core_proofreading` — P1–P3 Active; P4 Planned)

100% offline deterministic proofreading subsystem (`src/proofreading/`, `src/utils/openxml_text.py`, `src/web/routers/proofreading_router.py`, `id="proofreading"` in `src/plugins/registry.py`):
- **Two-Stage OpenXML Proofreader (`src/proofreading/docx_proofreader.py`)**: Decoupled via `src/utils/openxml_text.py`; Stage 1 optionally runs OpenCC `s2twp` across `<w:r>/<w:t>` runs protected by `\uFFFC` hard barriers; Stage 2 scans longest-match-first against社內字庫 (`glossary_terms`) with 3 status filter tabs (`需人工覆核 ▼` / `一般自動替換` / `全部`) and 50-item lazy pagination; Stage 3 supports strict right-to-left clean `.docx` export (`enable_track_changes=False`) or P2 Word native `<w:del>/<w:delText>` + `<w:ins>/<w:t>` Track Changes (`enable_track_changes=True`) with global max `w:id` allocation (`_RevisionIdAllocator`), `<w:rPr>` inheritance, container-safe hyperlink handling, and bidirectional Accept-All / Reject-All conservation (`author_name` reserved for P4).
- **2-Category Legacy Word-Pair Import & Conflict Gate (`src/proofreading/dictionary_store.py`)**: Imports `word_pairs.txt` into 2 default-checked categories (`統一用字表` including Hanzi single-char variants, and `人工覆核提醒` for all `▼`-flagged review/domain-dependent terms, retaining `▼` in exported `.docx` by default via `write_flag_marker=True`), dropping quotes (`‘’“”`) & fullwidth digits (`０..９`) already handled at extraction time and blocking cross-category duplicates (`ImportConflict`) on CSV import.
- **P3 Online Dedup CRUD & Non-Blocking One-Way CSV Backup (`src/proofreading/dictionary_store.py`)**: SQLite (`data/app.db`) acts as single write source with real-time 300ms-debounced cross-category duplicate lookup, same-category 409 blocking, cross-category warning + priority override, `<dialog>` delete confirmation, and coalescing background `UTF-8-BOM` `.csv` backup (`PROOFREADING_NAS_BACKUP_DIR`, safely falling back to `data/dictionaries/backups/` when empty and tolerating offline NAS / `WinError 32` locks as `pending`).

### Unified Local SQLite Architecture (`data/app.db` — Stage 2–3 Active)

Single-file embedded SQLite (`src/utils/app_db.py`: `PRAGMA journal_mode=WAL`, `busy_timeout=5000`, `foreign_keys=ON`, `synchronous=NORMAL`) serving <= 10 offline-LAN users. Pre-creates all 10 schema tables (`glossary_categories`/`glossary_terms` active in Stage 2; `tasks`/`task_artifacts` converged via `src/utils/task_queue.py` across `ocr_router`, `formula_router`, `tools_router`, and `/api/tasks/{task_id}` in Stage 3; auth/templates/logs planned for Stage 4), while protecting `data/app.db` and `data/dictionaries/` from 24-hour ephemeral cleanup (`run_full_cleanup()` in `src/web/app.py`, `PROTECTED_DATA_NAMES` in `src/scripts/startup_maintenance.py`).

### Concurrency, Security & Contracts

- **GPU Concurrency Semaphore**: `get_gpu_semaphore()` (`src/web/dependencies.py`) serializes heavy GPU/ONNX/Surya workloads across `ocr_router` and `formula_router`.
- **Two-Tier Upload Guard**: `MaxBodySizeMiddleware` + 64KB streaming `save_upload_file_safely` (`src/utils/file_guard.py`).
- **Zero Silent Fallback Policy**: Strict Pydantic v2 `extra="forbid"` (`StrictContractModel`, `StrictApiSchema`) and explicit `RuntimeError` propagation on missing styles/models.
- **Sub-Router & Plugin Discovery**: `ocr_router`, `formula_router`, `tools_router`, `system_router` mounted in `src/web/app.py`; `TaskPluginRegistry` (`src/plugins/registry.py`) drives dynamic sidebar navigation (`/api/system/plugins`).
- **Dual-Mode File Delivery**: `window.toolbox.nativeSave` (`src/web/static/js/output.js`) + `/api/native_save_file` (`tools_router.py`) using native Save-As locally and HTTP downloads on LAN clients.
- **Strict TypeScript Contract Layer**: `src/scripts/generate_ts_contracts.py` emits `frontend/src/types/contracts.ts` verified in CI via `--check`.

---

## 2. Architectural Design Vocabulary

- **Module**: A coherent code entity with a well-defined `interface` and internal `implementation`.
- **Interface**: The surface exposed by a `module` to call sites.
- **Implementation**: The hidden code and state encapsulated behind an `interface`.
- **Depth**: Ratio of internal complexity absorbed to `interface` surface area (`deep` vs `shallow`).
- **Seam**: The line where two `module`s meet and interact.
- **Adapter**: Code bridging a `seam` to an external dependency or alternative `implementation`.
- **Leverage**: A single `interface` serving many call sites or hiding extensive internal work.
- **Locality**: Co-locating related logic and state within one `module` so defects concentrate rather than scatter.
