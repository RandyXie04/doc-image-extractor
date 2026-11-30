# Domain Glossary (GLOSSARY.md)

This document establishes the ubiquitous language and architectural terminology for `doc-image-extractor`.

---

## 1. Domain Concepts

### Vector Extraction Pipeline (高速向量通道)

The extraction pipeline using PyMuPDF (`src/scripts/book_layout_extractor.py`) to parse digital vector PDFs by directly extracting native geometric text streams, font roles, and layout blocks without image rasterization. Includes single-line side-by-side figure assembly (`![](){width=XX%}`), X-projection multi-column caption clustering, opt-in inline `<sup>`/`<sub>` and Latin `*italic*` extraction (`preserve_inline_formatting`, skipping categories mapped to `"ignore"`), conditional `標粗` style vs `**...**` for `【参考文献】`, opt-in front-matter filtering (`strip_front_matter`), `\x08{2,}` to `...` normalization before control-char stripping, and `Hanzi <-> Hanzi/alnum` whitespace cleanup.

### OCR Pipeline (深度辨識通道)

The visual recognition pipeline using Surya OCR (`src/scripts/process_ocr.py`) to segment layouts, determine reading order, and recognize Chinese text for scanned or flattened PDF documents.

### Hybrid Vector/OCR Fallback (雙軌混合解析架構)

The architectural strategy in OCR pipelines where native geometric PDF text streams are preferentially mapped via PyMuPDF clipping, falling back to neural OCR only for scanned/rasterized regions or flattened graphics.

### Horizontal Projection Line Slicing (水平投影多行切片)

The algorithmic technique (`_slice_box_into_lines` in `src/scripts/process_ocr.py`) that calculates horizontal grayscale projection histograms to split multi-line layout bounding boxes into discrete single-line slices before feeding them into OCR recognition, eliminating sequence model hallucination.

### 2D Reading Flow Clustering (2D 橫帶/卡片圖文聚類排序)

Spatial sorting algorithm (`sort_blocks_2d_reading_order` in `src/scripts/process_ocr.py`) that groups horizontally adjacent text and figures into cohesive 2D bands, preventing figure/caption separation and dynamically setting relative image widths based on page width ratios.

### Text-Wrapping Paragraph Stitching (圖文環繞平滑拼接)

The mechanism (`_merge_wrapping_paragraphs` in `src/scripts/process_ocr.py`) that detects intra-sentence line breaks, unclosed quotes, or book title marks around illustrations to smoothly concatenate wrapped paragraph fragments into continuous text blocks without merging headings.

### No-Footnote Mode (無腳注模式)

A parameterized mode (`enable_footnotes=False` / `--no_footnote`) that completely disables candidate footnote classification, anchor matching, and Pandoc footnote syntax generation, preserving all bottom-of-page numbered items as standard body paragraphs.

### Lossless Image Extraction (圖片無損提取通道)

The extraction pipeline (`src/scripts/extract_images.py`, `src/scripts/pdf_image_extractor.py`) that parses Word OpenXML (`word/document.xml` active media references) and PDF XObject streams to isolate raster and vector figures without lossy re-encoding, while neutralizing transparency artifacts (Alpha-channel flattening against white background).

### 3-Stage Formula Extraction & Recognition Pipeline (三階段數學公式偵測、裁切與識別管線)

Deep extraction pipeline (`src/extraction/formula_pipeline.py`, `src/extraction/formula_detector.py`, `src/extraction/formula_cropper.py`, `src/extraction/formula_recognizer.py`, `src/extraction/formula_exporter.py`) governed by strict Pydantic contracts (`src/extraction/contracts.py`):
1. **Stage 1 (`FormulaDetector`)**: YOLOv8l MFD ONNX inference (`models/pdf_extract_mfd.onnx` at `imgsz=1280`) with CUDA/DirectML acceleration and CPU fallback, detecting Class 0 (`inline`) and Class 1 (`isolated`) formulas while preserving short inline equations (e.g., `f(x)=ax+bx`) under dense prose.
2. **Stage 2 (`FormulaCropper`)**: Clamped 3–5px boundary safety padding (`[0, 0, W, H]`), aspect-ratio sorting, and mini-batch packaging (32–64 crops) with compound multi-page reading order restoration.
3. **Stage 3 (`RecognitionPredictor`) & Multi-Format Export**: Direct SuryaOCR crop batch recognition (`['_math', 'zh']`, bypassing document layout analysis) paired with multi-format emission of sanitized LaTeX, parseable MathML XML (`latex2mathml`), and `imgsz=1600` high-resolution PNG crops.

### Markdown Postprocessing

The stage following geometric layout reflow and OCR recognition that applies semantic domain rules, dictionary entry heading demotion, CMap character normalization, rare character analysis, and output length anomaly checks to finalized Markdown (`src/extraction/post_processor.py`). Static Hanzi typo dictionary substitutions are banned at the `.md` stage (`ocr_rare_char_corrector.apply_corrections` is a no-op), and dictionary citation heuristics (`src/scripts/dictionary_post_processor.py`) explicitly exclude leading `【缺字】` via `(?!【缺字】)`.

### Symbol Normalization & Mapper (特殊符號配置化映射)

The rule-based postprocessor (`src/extraction/symbol_mapper.py`) driven by `config/symbol_mapping.json` that restores circled numbers (`①`~`⑳`), repairs truncated Chinese parentheses (e.g., `一)` -> `（一）`), normalizes tildes `~` to `～` to prevent Pandoc subscript syntax misinterpretations, and strips invalid empty image placeholders. Hanzi substitutions are prohibited at the `.md` stage; global Taiwanese quote normalization (`「」`/`『』` per Q3) and adjacent-quote pause insertion (`》《` -> `》、《`, `〉〈` -> `〉、〈`, `」「` -> `」、「`, `』『` -> `』、『`) run post-`.docx` via `apply_punctuation_rules_to_docx` (`src/scripts/docx_punctuation_processor.py`) reading `config/punctuation_rules.json` (with `data/JSON/founder_correction_dict.json` purged of legacy Hanzi entries).

### Rare Character Review (生僻字覆核)

In the OCR pipeline (`src/scripts/process_ocr.py`, `src/scripts/ocr_rare_char_corrector.py`, `src/extraction/contracts.py`), per-character effective confidence (`effective_char_conf`, summing top-5 softmax probabilities across NFKC and simplified/traditional equivalents) is evaluated against `RARE_CHAR_CONF_THRESHOLD = 0.60`. Non-common ideographs (outside GB2312 Level-1 + clinical supplement for `zh_hans`, or Big5 Level-1 + TW/HK variants for `zh_hant`) scoring `< 0.60` are replaced in-place with `【缺字】` (`MISSING_GLYPH_TOKEN`) without guessing replacement characters, and recorded with page number, PDF `bbox`, confidence, and context in `{stem}_rare_char_review.txt/.json`. Native vector extraction segments are never masked.

### Font Metric & Role Analyzer (PDF 字型度量與角色分析器)

The tool (`src/scripts/pdf_font_analyzer.py`, `src/utils/docx_style_profiles.py`) inspecting embedded font frequency, point sizes, and line heights in PDFs to assign structural roles (`heading`, `body`, `caption`, `ignore`). `config/fonts.json` serves strictly as a read-only default fallback, while per-document user/AI mappings are isolated by `file_id` under `PATHS.scratch_dir/font_mappings/` (cleaned up on the 24-hour lifecycle). Extended to read 1-indexed `outline_level` (`1..9`) paragraph profiles, detect inline character formats (`inline_superscript`, `inline_subscript`, `inline_italic`), and map them exclusively to `w:type="character"` template styles (`read_docx_character_styles`), strictly isolated from paragraph style dropdowns.

### TOC Anchor & Heading Detector (目錄錨定與標題偵測器)

Multi-layer heading detection subsystem (`src/founder_tools/core/heading_detector.py`, `src/founder_tools/core/toc_parser.py`) fusing regular expressions, relative font-size differentials, and TOC dot-leader page anchoring, with consistent Simplified/Traditional `节`/`節` recognition and dynamic `has_part_level` hierarchy (`篇1/章2/节3/一、4` when `篇` is present, else `章1/节2/一、3`). Downstreams map H1–H4 cleanly to user-selected Word styles via `--style-mapping-file` in `src/scripts/md_to_docx.py`.

### DOCX Style Whitelist & Table Postprocessing (Word 樣式白名單與表格後處理)

Post-Pandoc OpenXML enforcement (`src/scripts/md_to_docx.py`) supporting `--style-mapping-file`, `--output`, and `--repeat-table-header` (default `False` per Q5). Builds a pre-Pandoc `(styleId, name)` whitelist from `template.docx`, maps pure `<w:drawing>` paragraphs to template `圖片` (else `Normal`), swaps `Heading 1..4` to mapped styles, assigns character `styleId`s via `<w:rStyle>` for `<sup>`/`<sub>` and non-CJK italic runs (`英文斜體`/`上標 字元`/`下標 字元`, falling back to direct `vertAlign`/`w:i`), resets non-whitelist styles (`BodyText`, `FirstParagraph`, Pandoc phantom styles) and purges phantom `<w:style>` nodes, bolds table header rows prior to header cleanup, coalesces continuation tables (`5000 pct` width and `<w:cantSplit/>` preserved), and strips `<w:tblHeader/>` across all tables unless `--repeat-table-header` is explicitly enabled. Atomic rebuilds write to temporary `.rebuilding_{uuid}.docx` files before `os.replace`.

### POD Diffusion Workflow (POD 範本學習與批量擴散工作流)

The four-layer hybrid workflow (5% Golden Seed + 85% rule engine propagation + 10% Agent/VLM local fallback repair) designed to format raw book drafts into publisher-grade Print-On-Demand (POD) Word documents without manual styling overhead.

### Golden Seed (人工精修範本 / Exemplar)

A pre-processed golden sample of 1~2 chapters handcrafted by human editors, used by `src/pod_studio/exemplar_learner.py` to extract document XML style properties, semantic triggers, and Few-Shot contrast pairs.

### Layout Blueprint (排版藍圖 / BookBlueprint)

The declarative JSON configuration (`src/pod_studio/blueprint_schema.py`) encapsulating book archetype, heading hierarchies, required section badges, regex style triggers, and quality gate tolerances.

### Section AST (單元切片抽象語法樹 / 切片工作區)

The discrete unit-level Markdown slicing mechanism (`src/pod_studio/section_ast.py`) that divides full-book drafts into standalone files (`sec_001.md` ~ `sec_XXX.md`) along major heading boundaries to eliminate line-offset drift and token context overflow.

### Deterministic Completion Gatekeeper (確定性驗收閘門 / PodValidator)

The non-probabilistic validator (`src/pod_studio/pod_validator.py`) enforcing pre-delivery verification on both Section ASTs and the final `.docx` DOM (interleaving `<w:p>` and `<w:tbl>` in document order) with zero-tolerance CJK/alphanumeric skeleton conservation (`delete`/`replace` -> ERROR, `autojunk=False`), required semantic badges, circled number sequence continuity, missing-glyph (`【缺字】` -> `\uE000`) warnings, and `word/styles.xml` whitelist legality.

### Visual Fallback Repair (VLM 視覺多模態局部修復)

The repair strategy (`src/pod_studio/visual_fallback_repair.py`) targeting anomalous section slices by taking 150 DPI page snapshots and prompting Vision Language Models (VLM) strictly for structural badge recovery (`prepend_badge`) and paragraph style tagging (`IndexTagging`), prohibiting any rewriting of body text characters.

### Propagation Engine (狀態機擴散引擎)

The local propagation engine (`src/pod_studio/propagation_engine.py`) supporting deterministic offline `rule_first` execution (zero-model state machine where unmatched paragraphs retain their original/Normal style) and explicit `hybrid_ai` mode that invokes a configured LLM only for unclassified paragraphs or missing badges.

### Founder Bookmaker Repair (方正書版亂碼修復)

Subsystem (`src/founder_tools/`) resolving proprietary Founder Bookmaker (BDC) font encoding anomalies, non-standard CID mappings, and Yi syllabary (彝文區) code substitutions.

### Virtual Run Slicer (無損樣式分塊切分)

OpenXML run-slicing techniques preserving original character properties across split runs: (1) `RunSlicer` (`src/founder_tools/core/run_slicer.py`) splits Word runs to inject footnote reference markers while preserving bold, italic, font face, and font size; (2) `apply_punctuation_rules_to_docx` (`src/scripts/docx_punctuation_processor.py`) uses `lxml.etree` across `word/document.xml` (`doc.part._element`) and `word/footnotes.xml`/`word/endnotes.xml` (`Part._blob`) to normalize quotes to `「」`/`『』` while protecting English prose, then splices global punctuation rules right-to-left across `<w:r>/<w:t>` runs using `\uFFFC` hard barriers on `<m:oMath>`, drawings, `footnoteReference`, tabs, breaks, and `fldChar`, enforcing clean `rPr` boundaries (`b`/`i` only when shared on both sides; `vertAlign`/`u`/`highlight`/`rStyle` stripped) and hyperlink-closing safety.

### Dual-Anchor Footnote Matcher (雙向標記匹配器)

Mechanism (`src/founder_tools/core/footnote_matcher.py`) reconciling in-text footnote anchors (`①`, `[1]`, `1.`) with bottom-of-page annotations across text boundaries while protecting decimal numbers (e.g., `31.5%`) and software versions (e.g., `v1.2`).

### Persistent SQLite Task Queue (輕量持久化任務佇列)

Zero-config embedded SQLite task queue (`src/utils/task_queue.py`) providing atomic status tracking, concurrency control (`_OCR_SEMAPHORE`), and crash recovery across application restarts.

### Ephemeral 24-Hour File Lifecycle (24小時無日誌留存生命週期)

Privacy-first zero-permanent-log storage policy enforcing automatic unlinking and directory pruning for any intermediate or output artifacts older than 24 hours (`purge_expired_files` in `src/utils/file_guard.py`), while shielding active jobs and template whitelists.

### Two-Tier Upload Body Guard (雙層上傳防禦機制)

Dual defense architecture comprising `MaxBodySizeMiddleware` (ASGI early Content-Length header filtering) and `save_upload_file_safely` (streaming 64KB chunk byte accumulator with immediate abort and partial file unlinking upon threshold breach in `src/utils/file_guard.py`).

### Hardware Prober & Graceful Degradation (硬體探測與優雅降級)

Dynamic accelerator resolver (`src/scripts/hardware_probe.py`) prioritizing DirectML (cross-vendor DirectX 12 GPUs on Windows) or PyTorch CUDA with seamless fallback to multi-threaded CPU execution.

### Native OS Dialog Bridge (原生系統對話框橋接)

Decoupled Tkinter-based Windows native File Open / Save As dialog bridge (`src/scripts/native_dialog.py`) managing Z-order window focus and releasing `WS_EX_TOPMOST` locks.

### Dual User Profiles (雙角色作業視角)

UI paradigm separating Publisher Editor Mode (focus on drag-and-drop, interactive crop sliders, Word template styling, native file dialogs) from Developer Debug Mode (GPU metrics, raw logs, AST outlines, font table inspection).

### Dual-Engine POD Pipeline (POD 三模擴散策略)

The third-stage execution architecture in POD Studio providing a parameter-driven choice across three explicit modes: `rule_first` (100% offline zero-model deterministic state machine), `hybrid_ai` (deterministic rules plus explicit LLM classification for unmatched paragraphs), and `vlm_continuation` (single/dual-page visual IndexTagging without text regeneration), all converging on a unified AST representation, `DocxSerializer`, and `PodValidator` defensive gatekeeper.

### DocxSerializer (OpenXML 高精度序列化深模組)

A high-depth encapsulation module (`src/pod_studio/docx_writer.py`) providing `render_sections_to_docx` and `merge_styles_from_template` (safe `w:name`-based style merging with `styleId` conflict remapping, recursive `basedOn`/`link` closure, and cross-doc `numPr` stripping) alongside multi-image inline rendering (`{width=XX%}`), inline `<sup>`/`<sub>` runs, deterministic built-in style alias resolution, strict error reporting, and post-save `apply_punctuation_rules_to_docx` normalization (Q3).

### Strict TypeScript Contract Layer (前端嚴格型別契約層)

Code-generated TypeScript interfaces (`frontend/src/types/contracts.ts`) derived by `src/scripts/generate_ts_contracts.py` from Pydantic schemas (`src/web/schemas.py`, `src/extraction/contracts.py`), enforcing compile-time type safety across API clients (`podClient.ts`, `ocrClient.ts`, `formulaClient.ts`).

### Discriminated Union AST Contracts (判別聯合排版抽象語法樹)

TypeScript tagged unions (`type: "paragraph" | "heading" | "table" | "figure" | "footnote"`) ensuring exhaustive type checking and preventing illegal UI state transitions across vanilla JS and TS frontend modules.

### Responsive Viewport Architecture (自適應視口與排版系統)

Responsive shell, layout tokens, and device category classification (`mobile` | `tablet` | `desktop` | `ultrawide`) implemented in `frontend/src/layout/` and bridged to vanilla web runtime via `src/web/static/js/viewport_manager.js`.

### Single-Core + Pluggable Task Foundation (單核心 + 可插拔專項工作任務底座)

The modular publishing system architecture separating the core book typesetting engine (`core_typesetting`: `ocr_pipeline`, `pod_studio`) from pluggable specialized publishing sub-tools (`auxiliary_task`: `founder_repair`, `extract_images`, `formula_extraction`, etc.). Enforces zero-intrusion extensibility where new sub-tools are implemented as isolated `BaseTaskPlugin` units (`src/plugins/base.py`) rather than hardcoded into core pipelines.

### TaskPluginRegistry & Dynamic Plugin Discovery (專項任務註冊中心與動態外掛發現)

The singleton lifecycle manager (`src/plugins/registry.py`) and discovery endpoint (`GET /api/system/plugins` in `src/web/routers/system_router.py`) that manage `TaskPluginSpec` metadata (including `formula_extraction` with `api_prefix="/api/process"`), file extension whitelists, and FastAPI router mounting, allowing `src/web/static/sidebar.js` and `src/web/static/index.html` to dynamically render enabled sub-tools without static array edits.

### StandardTaskClient (前端標準任務通訊客戶端)

Universal frontend task orchestration client (`src/web/static/js/task_client.js`) providing a unified interface for `FormData` submission, Server-Sent Events (SSE) real-time progress streaming (`/api/tasks/{task_id}/events`) with automatic HTTP polling fallback (`/api/status/{task_id}`), and live task cancellation (`/api/queue/cancel/{task_id}`).

### GPU Concurrency Semaphore (GPU 推論資源互斥鎖 / `get_gpu_semaphore`)

Global asynchronous concurrency lock (`get_gpu_semaphore()` in `src/web/dependencies.py`) serializing heavy GPU workloads (RTX 3060 12GB), including YOLOv8 ONNX formula extraction, Surya layout OCR, and local Ollama VLM multimodal inference across core pipelines (`ocr_pipeline`, `pod_router`) and pluggable sub-tools (`formula_extraction`), preventing VRAM Out-Of-Memory (OOM) crashes.

### Dual-Mode File Delivery Loop (檔案交付雙模閉環)

Artifact delivery mechanism (`window.toolbox.nativeSave` in `src/web/static/js/output.js` and `/api/native_save_file` in `src/web/routers/tools_router.py`) that invokes native Windows Save-As dialogs for local sessions while falling back to HTTP downloads (`fallbackUrl`) for remote LAN browsers. When the backend returns HTTP 409/422 for a gatekeeper-blocked final deliverable, `nativeSave` surfaces the block reason in place without triggering `fallbackUrl` navigation; audit reports and raw/seed drafts remain unblocked.

### Zero Silent Fallback Policy (零靜默降級政策)

Strict execution and schema invariant across core pipelines and web APIs, mandating explicit failure exceptions instead of unannounced downgrades, silent truncation, or placeholder strings: (1) schema validation rejects undeclared fields via Pydantic v2 `extra="forbid"` in extraction contracts (`StrictContractModel` in `src/extraction/contracts.py`) and web API models (`StrictApiSchema` in `src/web/schemas.py`); (2) model availability failures raise immediate exceptions in `src/utils/ollama_client.py` and `hybrid_ai` / `vlm_continuation` POD modes (`rule_first` remains 100% offline deterministic); (3) missing custom styles or broken/missing images in `DocxSerializer`, table styling failures in `md_to_docx.py`, and VLM multimodal failures in `src/pod_studio/visual_fallback_repair.py` and `src/pod_studio/vlm_continuation_engine.py` immediately raise `RuntimeError` or propagate failure exit codes rather than silently ignoring errors or emitting placeholder comments. Explicitly distinguishes prohibited silent-swallow placeholders from the specification-defined `【缺字】` (`MISSING_GLYPH_TOKEN`) marker in OCR low-confidence rare-character review (`effective_char_conf < 0.60`), which is strictly audited in `{stem}_rare_char_review.txt/.json` and surfaced as a `WARNING` yellow light (`\uE000`) in `PodValidator`.

### In-Memory Task Event Broadcaster (記憶體任務事件廣播器 / `TaskEventBroadcaster`)

An asynchronous Pub/Sub broadcast coordinator in `src/utils/task_queue.py` providing non-blocking event distribution (`publish`, `subscribe`, `unsubscribe`) to active HTTP Server-Sent Events (SSE) connections, eliminating high-frequency SQLite polling loops during live task tracking.

### Server-Sent Events Streaming Channel (SSE 即時串流通道)

Unidirectional HTTP streaming endpoints (`/api/tasks/{task_id}/events`, `/api/ocr_events/{stem}`) that push instant execution progress percentages, status transitions, and log messages from background worker threads directly to frontend UI components (`EventSource`), featuring automatic graceful fallback to periodic polling upon connection disruption.

### Pipeline State Handoff (主流程跨階無縫串接)

The automated transition mechanism (`/api/pod/handoff_from_ocr` in `src/web/routers/pod_router.py`) bridging Step 1 (Full-auto OCR/Vector manuscript reconstruction) directly to Step 2 (POD Studio custom styling), cloning `Book_raw.docx`, `Book_seed.docx`, `Book_raw.md` (when present), and `source_book.pdf` into dedicated `pod_workspaces/{session_id}` directories, and routing vector PDFs vs scanned OCR drafts via `is_vector_pdf()`.

### Interactive Audit Inspector (互動式審計檢視器 / `AuditReportVisualizer`)

Client-side diagnostic interface in `src/web/static/pod_studio.html` visualizing `audit_report.json` quality gates governed by the `PodSectionAuditItem` (`StrictApiSchema`) contract: provides real-time lowercase `traffic_light` filtering (`red` / `yellow` / `green` tabs), `title`, `char_count`, `paragraph_count`, and per-section `violations` inspection with boundary resilience against malformed or empty reports.

### Sub-Router Modular Architecture (子路由模組化架構)

FastAPI routing reorganization decomposing the monolithic `src/web/app.py` into dedicated high-cohesion sub-routers (`ocr_router`, `formula_router`, `pod_router`, `tools_router`, `system_router`) mounted under centralized lifespan management, establishing clear module boundaries and strict Pydantic v2 `response_model` contract adherence.

### Web Dependency Injection Hub (Web 依賴注入中樞 / `dependencies.py`)

Decoupled dependency container (`src/web/dependencies.py`) hosting shared singleton state (`_GPU_SEMAPHORE`, `_OCR_SEMAPHORE`, `PATHS`, `CFG`, `save_upload_file_safely`, `track_background_task`), completely eradicating brittle legacy `_get_web_deps()` delayed imports and circular dependency hazards.

### Hardware Telemetry HUD (硬體遙測抬頭顯示 / `/api/dev/telemetry`)

Real-time observability dashboard integrated into the developer mode sidebar (`src/web/static/sidebar.js`), monitoring live GPU hardware device names, dedicated VRAM usage vs budget, active concurrency queue counts, and semaphore lock states.

### Zero-Log POD Workspace Sweeper (零日誌 POD 工作區排程清理器)

Lifecycle sanitation extension within `run_full_cleanup()` (`src/web/app.py`) ensuring all ephemeral user sessions under `03_output/pod_workspaces/` and `backup_originals` strictly expire and burn after 24 hours in accordance with local privacy mandates.

---

## 2. Architectural Design Vocabulary

- **Module**: A coherent unit of code with a well-defined interface and internal implementation.
- **Interface**: The surface exposed to callers (classes, functions, parameters, return types).
- **Implementation**: The hidden code and algorithms executing behind the interface.
- **Depth**: The ratio of internal complexity to interface surface area. Deep modules have small, intuitive interfaces that hide substantial work; shallow modules have interfaces nearly as wide as their implementation.
- **Seam**: The line across which two modules interact, enabling independent testing, substitution, and refactoring.
- **Adapter**: Code that bridges a seam to an external dependency or alternative implementation.
- **Leverage**: A high-leverage interface provides wide capability across multiple call sites with minimal caller complexity.
- **Locality**: Co-locating related behavior and change logic within a single module so defects concentrate rather than scattering across multiple files.
