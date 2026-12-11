# Architectural Decision Records (DECISIONS.md)

本文件依據 `decision-log` 規範維護專案關鍵架構與設計決策紀錄（ADR）。

## 歷史決策索引（Historical ADRs referenced in `docs/BUG_LOG.md`）

- **ADR-003 — 字體審閱預設自動規則與雙通道章節標題擴充**：前端字體 Modal 預設改為 `auto`，擴充章節正則與 TOC 前導點過濾，並支援 Surya `surya_text`。
- **ADR-004 — 管線原子性與 Surya 0.6 模型對齊守則**：子程序失敗或目標檔案未實體生成時嚴禁回報 `progress: 100`，強制使用 Surya 0.6 官方模型架構。
- **ADR-005 — 特殊符號映射與 2D 卡片閱讀流守則**：建立 `symbol_mapping.json` 還原帶圈數字與括號，實作 2D 橫帶聚類排序，並在 Pandoc 停用 `subscript`（`-subscript`）。
- **ADR-006 — OCR 雙軌混合解析與圖文環繞段落合併架構**：優先映射原生向量文字層，對高度 `>35px` 區塊執行水平投影單行切片（`_slice_box_into_lines`），並支援圖文環繞斷行合併。

---

## ADR-007 — 雙通道 2D 座標三線表重建、視覺裁切取代頁眉啟發式刪除、管線預設無腳注與強型別算子契約

### Status

Accepted

### Context

在處理醫學與學術出版書籍（如《強直性脊柱炎》）時，既有架構暴露出五項系統性缺陷：

1. **三線表失明與首字框誤判**：PyMuPDF `page.find_tables()` 僅能偵測四邊封閉格線表，對無垂直線之標準學術三線表檢出率為 0%，卻將 35 個章節首字下沉裝飾框誤判為 `1x2` 表格；失去表格邊界後，跨列垂直置中的儲存格（如 `刺络埋线组 43`）因 `y0` 居中而穿插至錯誤資料列。
2. **雙重頁眉過濾誤殺表頭**：使用者已於前端透過紅藍綠四向裁切滑桿（`set_cropbox`）人工裁除頁眉頁尾，但後端 `book_layout_extractor.py` 仍執行硬編碼 `is_page_header()`（頂部 11% 且含 `/` 即刪除），導致位於頁面頂端的表格表頭（含 `ESR（mm / h）`）被整行抹除。
3. **特殊標記腳注誤傷內文編號**：出版社來稿無特殊標記注腳參照，預設開啟腳注偵測會導致頁底條列或表注被誤抽離。
4. **POD 通道缺乏原始 PDF 幾何上下文**：POD 階段一僅上傳預修 `.docx`，階段二無法得知後半部被壓平的純文字段落（如表 4）在原 PDF 中實為三線表。
5. **Python 裸 `dict` 引發跨模組欄位幻覺**：表格與版面區塊以無結構 `dict` 傳遞，容易在跨通道優化時產生鍵名不一致。

### Decision

1. **建立強型別純函數表格重建算子（`src/extraction/table_reconstructor.py`）**：
   - 採用 `@dataclass(frozen=True)` 定義 `TextSpan2D`、`TableRegion`、`ReconstructedTable`，禁止裸 `dict` 跨函式傳遞。
   - 實作 `is_valid_pymupdf_table()` 濾除窄小首字下沉假表格（寬度 `< 0.25 * page_w` 且字數 `<= 6`）。
   - 實作 `detect_three_line_table_regions()` 與 `reconstruct_table_from_2d_spans()`：利用水平線段群組與分段點（Column X-Hints）切分欄位，並將跨列垂直置中的左側群組儲存格自動上移歸位至該群組首列。
2. **頁眉頁尾 100% 交由前端視覺裁切控制**：
   - `_parse_pdf_layout_flow()` 預設設定 `strip_headers_heuristic: bool = False`，停用後端 `is_page_header()` / `is_page_footer()` 文字正則刪除。
3. **業務管線入口預設無腳注模式（兼顧底層測試相容）**：
   - 在 `ocr_pipeline.html`、`app.py`、`pdf_engine_dispatcher.py` 與 `pod_service.py` 全面預設 `no_footnote=True`（即 `enable_footnotes=False`）；同時保留底層函式 `process_book_vector_pdf` 與 `process_page_footnotes` 的簽章預設值 `True` 以維持既有單元測試（`test_p1_refactoring.py`）100% 相容。
4. **整數空白節標題識別與行尾黏連切段**：
   - 支援 `^\d+[\s\u3000]+[\u4e00-\u9fff]{2,15}$` 節標題識別，並在句末黏連時（如 `...。 4 讨论`）自動切分為獨立標題段落。
5. **POD 階段一新增原 PDF 上傳格與階段二原位造表**：
   - `pod_studio.html` 階段一雙欄並排接收「人工預修範本 (`.docx`)」與「原始 PDF (`.pdf`)」，於 `/api/pod/2_compile_blueprint` 建立含三線表結構之 `Book_raw_ast.json`。
   - `pod_service.py` 在階段二 `propagate_and_validate_session()` 自動定位 `last_modified_idx` 之後的表題段落，將下方壓平的純文字數據段原位替換為真實 Word `Table Grid` (`w:tbl`) 表格。

### Alternatives

- **替代方案 A**：調高 PyMuPDF `find_tables(strategy="text")` 敏感度。實測該策略對《強直性脊柱炎》P.156~160 仍回傳 0 個表格，且會在普通正文產生大量假表格。
- **替代方案 B**：直接修改底層函式簽章 `enable_footnotes: bool = False`。這會破壞既有 `tests/test_p1_refactoring.py` 的簽章反射測試；在業務調用層（UI/API/Dispatcher/POD）預設關閉更為穩健。

### Consequences

- 向量通道與純 OCR 通道共用同一套 2D 表格重建算子，三線表及頂部含 `/` 單位之表頭可 100% 完整保留並轉為 Word `Table Grid`。
- POD 通道可在不重新執行全書初稿轉檔的情況下，直接透過階段一綁定之原 PDF 將未精修區段的殘缺文字表升級為真實 Word 表格。
- 嚴格遵守 `test_vector_ast.py` 的 Zero-Disk-IO、檔案控制代碼釋放與 Golden SHA-256 基準。

### Related Bug

BUG-007

---

## ADR-008 — P2 雙向強型別契約鐵籠與 Schema-Driven TypeScript 自動生成架構

### Status

Accepted

### Context

前端 HTML/JS 與後端 Python 之間若缺乏編譯期與執行期雙向型別契約，且內部以鬆散 `dict[str, Any]` 傳遞版面結構（如 `layout_records`），Agent 在跨端優化演算法時極易產生欄位名稱幻覺（Key Hallucination）或靜默漏欄。此外，Windows 離線執行環境未必安裝 Node.js，型別生成工具不可強依賴外部 `npm` 才能產出契約。

### Decision

1. **鐵律一（Zero Raw-Dict Policy）**：
   - 新增 [`src/extraction/contracts.py`](file:///c:/Users/sonbo/Desktop/%E6%9B%B8%E7%B1%8D%E8%BD%89%E6%AA%94%E5%85%AC%E5%BC%8F%E6%8F%90%E5%8F%96%EF%BC%8Fword%E8%A3%81%E5%88%87%E9%82%8A%E7%95%8C%E5%8C%85/git_doc-image-extractor/doc-image-extractor/src/extraction/contracts.py) 與 [`src/web/schemas.py`](file:///c:/Users/sonbo/Desktop/%E6%9B%B8%E7%B1%8D%E8%BD%89%E6%AA%94%E5%85%AC%E5%BC%8F%E6%8F%90%E5%8F%96%EF%BC%8Fword%E8%A3%81%E5%88%87%E9%82%8A%E7%95%8C%E5%8C%85/git_doc-image-extractor/doc-image-extractor/src/web/schemas.py)，統一開啟 `ConfigDict(extra="forbid")`，任何未定義欄位立即觸發 `ValidationError`。
2. **鐵律二（Schema-Driven Pure-Python OpenAPI -> TypeScript Codegen）**：
   - 新增 [`src/scripts/generate_ts_contracts.py`](file:///c:/Users/sonbo/Desktop/%E6%9B%B8%E7%B1%8D%E8%BD%89%E6%AA%94%E5%85%AC%E5%BC%8F%E6%8F%90%E5%8F%96%EF%BC%8Fword%E8%A3%81%E5%88%87%E9%82%8A%E7%95%8C%E5%8C%85/git_doc-image-extractor/doc-image-extractor/src/scripts/generate_ts_contracts.py)，直接反射 Pydantic v2 JSON Schema 自動生成 [`frontend/src/types/contracts.ts`](file:///c:/Users/sonbo/Desktop/%E6%9B%B8%E7%B1%8D%E8%BD%89%E6%AA%94%E5%85%AC%E5%BC%8F%E6%8F%90%E5%8F%96%EF%BC%8Fword%E8%A3%81%E5%88%87%E9%82%8A%E7%95%8C%E5%8C%85/git_doc-image-extractor/doc-image-extractor/frontend/src/types/contracts.ts)（含可辨識聯合型別 `PropagationPayload`、`LayoutRecordContract`、`PodSessionPhase`），並支援 `--check` 防漂移校驗。
3. **鐵律三（TypeScript 前端狀態機與雙重靜態校驗閘門）**：
   - 建立 [`frontend/src/api/podClient.ts`](file:///c:/Users/sonbo/Desktop/%E6%9B%B8%E7%B1%8D%E8%BD%89%E6%AA%94%E5%85%AC%E5%BC%8F%E6%8F%90%E5%8F%96%EF%BC%8Fword%E8%A3%81%E5%88%87%E9%82%8A%E7%95%8C%E5%8C%85/git_doc-image-extractor/doc-image-extractor/frontend/src/api/podClient.ts) 與瀏覽器原生 ES 模組 [`src/web/static/js/pod_contracts.js`](file:///c:/Users/sonbo/Desktop/%E6%9B%B8%E7%B1%8D%E8%BD%89%E6%AA%94%E5%85%AC%E5%BC%8F%E6%8F%90%E5%8F%96%EF%BC%8Fword%E8%A3%81%E5%88%87%E9%82%8A%E7%95%8C%E5%8C%85/git_doc-image-extractor/doc-image-extractor/src/web/static/js/pod_contracts.js)，透過 `pyright` + `pytest tests/test_p2_strict_contracts.py` 執行零誤差契約檢驗。

### Consequences

- 演算法算子輸出之 `layout_records`（如 `TableLayoutContract` 新增 `caption_text`）若未同步宣告於契約中，單元測試將立即攔截。
- 即使在無 Node.js 的純 Python 部署環境，仍可 100% 自動生成與校驗 TypeScript 契約定義。

---

## ADR-009 — P3 全棧強型別契約擴展（P2-A~P2-D）、每本書圖片命名空間隔離、子行程 JSON 檔案傳遞與 FastAPI `APIRouter` 模組化

### Status

Accepted

### Context

完成 P2 基礎建設後，審計發現專案仍存在四個未納管之前端工作台（`ocr_pipeline`、`pod_studio` VLM、`formula`、`extract_images`/`founder_repair`）與五項潛在架構風險：

1. `process_ocr.py`（22 項）與 `core_agent.py`（6 項）存在 `pyright` 靜態型別錯誤，且純 OCR 區塊尚未強制執行 `LayoutRecordContract` 驗證。
2. `book_layout_extractor.py` 與 `process_ocr.py` 共用扁平 `data/03_output/images/` 目錄，不同書籍之同頁圖片（如 `image_p1_0.png`）會互相覆寫。
3. `app.py` 以 CLI 原始字串傳遞 `--style_mapping` 並在讀取 `stdout` 時未過濾第三方套件警告（`UserWarning`/`FutureWarning`），易污染前端進度文字。
4. `src/web/app.py` 單檔超過 1,700 行，路由職責高度耦合，不利於長期維護與 Agent 精準閱讀。

### Decision

1. **全量核心腳本零靜態錯誤（Zero Pyright Errors）與純 OCR 契約對齊**：
   - 修正 `process_ocr.py` 與 `core_agent.py` 所有未綁定變數與型別不匹配問題，並於 `process_ocr.py` 實作 `build_ocr_layout_contracts()`，確保純 OCR 通道輸出之段落、標題、表格、圖片、腳注均通過 `validate_layout_records()` 嚴格校驗。
2. **每本書圖片目錄命名空間隔離（Per-Book Image Namespace Isolation）**：
   - 當指定 `output_stem`（或 `isolate_images_by_stem=True`）時，將圖片提取目錄隔離至 `data/03_output/images/{stem}/`，Markdown 相對路徑輸出為 `![](images/{stem}/image_p{page}_{idx}.png)`；同時保留未傳入 `output_stem` 時之預設 `images/` 行為以 100% 相容既有單元測試。
3. **檔案型子行程 IPC 與結構化進度過濾**：
   - 在 `pdf_engine_dispatcher.py` 與 `process_ocr.py` 新增 `--style_mapping_file` 參數，由 `app.py` 將 `style_mapping` 寫入任務專屬暫存 JSON 檔傳遞並於 `finally` 自動清理。
   - 新增 `is_meaningful_progress_line()` 過濾子行程非 JSON 輸出，攔截 `Traceback`、`UserWarning`、`site-packages` 等第三方雜訊。
4. **P2-A ~ P2-D 契約擴展與 FastAPI `APIRouter` 領域拆分**：
   - 擴充 `src/web/schemas.py` 與 `generate_ts_contracts.py`，自動生成涵蓋自動整稿、字體審閱、POD VLM 接續、公式擷取、方正修復與硬體狀態之 `frontend/src/types/contracts.ts`，以及 `ocrClient.ts`、`formulaClient.ts` 與 `ocr_contracts.js`。
   - 將 POD 智慧整稿路由與系統/硬體/方正修復路由分別抽離至 `src/web/routers/pod_router.py` 與 `src/web/routers/system_router.py`，並在 `src/web/app.py` 透過 `app.include_router()` 掛載且保留原函式符號匯出。

### Consequences

- 消除多書並行或連續轉檔時的圖片覆寫風險，且 Pandoc `--resource-path` 無需修改即可自動解析 `images/{stem}/` 下的圖片。
- `src/web/app.py` 大幅瘦身約 400 行，同時 100% 保持對既有測試中 `monkeypatch.setattr(web_app.PATHS, ...)` 與直接匯入函式的向下相容性。

### Related Bug

BUG-008

---

## ADR-011 — 零靜默降級政策（Zero Silent Fallback）與啟動批次 Ollama 自動伺服守護架構

### Status

Accepted

### Context

在 POD 數位整稿通道中，當使用者選取本機離線模型（如 `qwen3.5:4b`）進行樣式分類時，若本機 Ollama 服務尚未啟動或尚未下載該模型，舊版程式碼會靜默降級嘗試調用雲端 Gemini API，並錯誤地將本機模型名稱傳遞至 Gemini 端點，引發 `404 NOT_FOUND: models/qwen3.5:4b is not found for API version v1beta`。
此外，使用者在啟動 `start_app.bat` 或 `start_app_dev.bat` 時缺乏自動檢測與啟動 Ollama 服務機制，且本機未下載指定模型時缺乏明確前端錯誤通知。

### Decision

1. **零靜默降級政策（Zero Silent Fallback）**：
   - 嚴格禁止跨廠商或跨服務靜默 Fallback。選定本機離線模型時，若 Ollama 未連線或未安裝該模型，立即中斷並拋出明確的 `RuntimeError`，提示使用者服務未啟動或模型未安裝，禁止私自降級調用雲端 API；同理，選取 Gemini 雲端模型時若無金鑰亦立即拒絕。
2. **啟動批次自動伺服守護（Batch-Level Ollama Auto-Serve）**：
   - 在 `start_app.bat` 與 `start_app_dev.bat` 掛載時，自動探測 `127.0.0.1:11434`，若未啟動則自動尋找本機 `ollama.exe` 並於背景執行 `ollama serve`。符合 Windows batch 規範（CRLF、`chcp 65001`）。
3. **前端即時錯誤通知與 HTTP 400 契約收斂**：
   - 在 `src/web/routers/pod_router.py` 將推論引擎之 `RuntimeError` 捕捉並包裝為 FastAPI `HTTPException(status_code=400, detail=str(e))`，使前端 `pod_studio.html` 之 `toolbox.errorPanel()` 與 Toast 能立即彈出清晰紅框提示，不再靜默無感。
4. **模型下載與管理解耦**：
   - 模型下載回歸標準 CLI / 工具手動管理流程，保持後端核心代碼與推論管線純粹，避免在 Python 代碼內嵌入隱式背景線程下載。

### Consequences

- 徹底消除因模型未安裝或服務離線而產生的 Gemini 404 報錯與非預期雲端扣款。
- 前端使用者能獲得直接、明確的模型狀態指導，本機環境在無介入下即可自動喚醒 Ollama 服務並啟動下載。

### Related Bug

BUG-011

---

## ADR-012 — PDF 行重組純運算層隔離、三層分工架構與版面語意解耦

### Status

Accepted

### Context

在自動整稿與出版排版管線中，既有 PDF 抽取邏輯面臨雙重痛點：

1. **短標題併入內文**：少字數標題缺乏版面與語意區隔，被錯誤併入內文，導致 Word 樣式套用失敗且難以使用尋找替換批次修正。
2. **正文段落破碎截斷**：內文行受限於 PDF 物理排版被當成獨立行，字型微調（如局部粗體、拉丁學名）直接觸發斷段，全形標點換行誤插入空格。
3. **過度耦合**：既有模組將「物理換行判斷」、「段落邊界判斷」與「標題層級判斷」混為一談，任何啟發式規則調整皆引發連鎖誤判。

### Decision

1. **三層分離架構（Three-Tier Decoupling）**：
   - **Tier 1 (Paragraph Reconstruction)**：純運算模組，負責將 PDF 物理行重組為語意段落（`ParagraphRecord`），保留 Span 脈絡、計算字符加權字體特徵、追蹤成對符號堆疊、輸出可追溯邊界證據（`BoundaryEvidence`）與跨頁延續旗標。**嚴禁在此層輸出標題分類語意**（`semantic_role="uncertain"`, `heading_level=None`）。
   - **Tier 2 (P1 Layout + P2 Semantic Classifier)**：基於 `ParagraphRecord` 的綜合版面幾何（字體差異、行距、縮排、置中）與上下文語意（章節正則、TOC 校驗、LLM 語意複核）進行角色分類。
   - **Tier 3 (DOCX Style Mapping)**：依據 Semantic Role 映射至 Word 樣式範本。
2. **單欄閱讀順序確定性契約（Single-Column Contract）**：
   - Phase 1 明確限定單欄排版輸入，依 `(line.bbox[1], line.bbox[0])` 進行確定性排序，不臆測多欄閱讀流。
3. **跨頁符號優先級（Delimiter Precedence）**：
   - 頁尾判斷中，未閉合成對符號（如未收合之引號、書名號、括號）具最高優先級，覆蓋內部之句末標點符號。

### Consequences

- 段落重組模組具備純運算性質（無磁碟 I/O、無外部依賴），可完全獨立進行單元測試與離線驗證。
- 為後續 Phase 2 標題版面分類器提供了強型別、字符加權、幾何邊界明確的 `ParagraphRecord` 輸入基礎。

### Related Bug

BUG-012

---

## ADR-013 — 字型級 AI 版面預判快取、結果持久化回寫 `fonts.json` 與人工審核確認直通架構

### Status

Accepted

### Context

在處理長篇多文字與腳注書籍（如 450 頁之《忽必烈》）時，既有 `book_layout_extractor.py` 架構暴露出四項效能與排版缺陷：

1. **先執行逐頁 LLM 推論、事後才因已綁定字型而丟棄**：迴圈在檢查 `font_role_map`（`config/fonts.json` 已確認字型樣式）與目錄/章節 Regex 之前，無條件將每頁短句送入 Ollama `review_uncertain_layout`，等耗時數秒推論返回後，才因 `_has_font_mapping == True` 將 AI 結果拋棄，且未將未知字型之 AI 判定結果持久化回寫至 `config/fonts.json` 供人工審核。
2. **正常段落首行縮排誤觸發逐頁 LLM 邊界審查與斷句幻覺**：將 `abs(current_bbox[0] - previous_bbox[0]) >= 10.0` 列為不確定邊界，導致中文書籍每個標準段落首行縮排（約 20pt）回退至第二行左邊界時均觸發 Ollama `review_uncertain_boundaries`，不僅使 450 頁書籍耗時長達數十分鐘，更因模型幻覺將跨行詞語（如「準備進 / 攻南宋」、「才讓怯 / 薛長」）腰斬為獨立段落。
3. **混合 Span 區塊字型角色被前導數字遮蔽**：章節標題（如 `1　風雲突變`）前導阿拉伯數字使用西文字型（`E-BZ`），標題正文使用中文字型（`FZS3K`），原查找邏輯直接取第一個 Span 導致誤套用西文字型的 `Normal` 樣式。
4. **頁底腳注區塊未依 2D 行序重排**：PDF 內部流順序將所有圓圈注標（`①`~`⑤`，位於 `x=132`）排在所有注釋內容（位於 `x=147`）之前，未經 2D 同行聚類排序直接遍歷導致 `①`~`④` 內容為空、全部注釋文字被合併塞入最後一筆 `⑤`。

### Decision

1. **人工確認字型直通車與 CJK 主導 Span 優先查找（Human-Confirmed Font Fast-Path）**：
   - 實作 `_extract_primary_font_key()` 與 `_lookup_block_font_mapping()`，優先依 CJK 漢字字數權重選取區塊主導字型，防止前導編號西文字型遮蔽標題樣式。
   - 在進入 `review_uncertain_layout` 前先行檢查 `font_role_map`（`mapped_by == "user"`）、目錄索引與標準章節 Regex；已確認字型直接套用其綁定之 `.docx` 樣式，完全跳過 Ollama 推論。
2. **字型級 AI 預判快取與持久化回寫閉環（Font-Level AI Deduplication & Persistence for Human Review）**：
   - 對尚未經人工確認之未知字型短句，以 `font_name (size_pt)` 為單位進行全書去重快取（`ai_font_decision_cache`），同一字型群組全書僅呼叫 `review_uncertain_layout` 一次。
   - 推論結果彙整於 `audit_data["ai_layout"]["retained_font_suggestions"]`，並於 `process_book_vector_pdf` 完成時透過 `save_ai_layout_suggestions_to_fonts_json()` 以 `"mapped_by": "ai_layout"` 非破壞性寫回 `config/fonts.json`（絕不覆蓋 `"mapped_by": "user"` 紀錄，且維持 `_parse_pdf_layout_flow` / `extract_book_vector_ast` 的 Zero-Disk-IO 純函數契約）。
   - 前端「字體審查」（`analyze_pdf_for_ui`）自動載入 `ai_layout` 預判角色與 `.docx` 樣式供人工審核，確認儲存後轉為 `"mapped_by": "user"` 永久保留。
3. **移除向量通道逐頁縮排 LLM 邊界覆寫並強化物理樣式切段**：
   - 在 `book_layout_extractor.py` 移除逐頁 `review_uncertain_boundaries` 呼叫，段落分合完全交由確定性樣式邊界（`docx_style`、字體角色、主導 CJK 字型/字級變換）、未閉合標點堆疊與幾何縮排/行尾滿行度決定。
4. **頁底腳注 2D 水平行聚類排序（`_sort_blocks_by_row_and_x`）**：
   - 在解析頁底腳注前，對 `footnote_blocks` 依垂直中心點容差（`y_tol=5.0pt`）聚類為水平行並按 `x0` 由左至右排序，確保注標與同行注釋文字精準配對。

### Alternatives

- **替代方案 A**：保留每頁對同一字型重複呼叫 `review_uncertain_layout`。450 頁將產生 450+ 次冗餘推論，耗時數十分鐘且毫無額外資訊增益。
- **替代方案 B**：直接在 `_parse_pdf_layout_flow` 內部寫入 `config/fonts.json`。這會違反 `extract_book_vector_ast` 的 Zero-Disk-IO 契約（`test_vector_ast.py`），故將檔案持久化收斂於外層 `process_book_vector_pdf`。

### Consequences

- 已完成字體審核之書籍（如《忽必烈》）Ollama 呼叫次數降為 0，450 頁整稿時間由 15~50 分鐘縮短至數秒。
- 新書籍首次整稿時，未知字型經 `review_uncertain_layout` 處理完的結果完整保留於 `config/fonts.json` 供人工審核確認後永久綁定 `.docx` 樣式。
- 徹底根除跨行句子被腰斬與頁底多筆腳注錯位合併之排版缺陷。

### Related Bug

BUG-013

---

## ADR-014 — 純 OCR 管線邏輯修復、CropBox 原點補償、全頁底圖隔離與顯式 VRAM 卸載架構

### Status

Accepted

### Context

在自動整稿流程之純 OCR 通道（`process_ocr.py`、`pdf_image_extractor.py`、`extract_images.py`）中，經全面工程審計發現 6 項邏輯陷阱與 4 項記憶體/顯存峰值問題：

1. **偽腳注退回正文覆蓋整頁標題與樣式**：`process_page_footnotes` 先行對正文偵測標題並套用 Word 樣式後，若頁底有未匹配正文之條列區塊觸發 `blocks_to_restore`，會再次呼叫 `render_blocks` 重新從原始文字生成清單，將已套用之標題與 Word 樣式全數抹除歸零。
2. **CropBox 原點偏移遺失**：視覺裁切設定 `set_cropbox` 後未加上 `page.rect.x0 / y0` 座標偏移，導致文字映射與插圖裁切錯位。
3. **頁面置中標題以硬編碼 300px 判定**：真實頁寬 1000~1200px 下，置中標題無法識別，反將左對齊短句誤判為置中標題。
4. **掃描版全頁底圖誤判為局部插圖**：掃描版 PDF 頁面底圖 Xref 與插圖區域判定重疊時，直接拷貝全頁掃描圖插入文件。
5. **Surya 模型常駐 VRAM 且 Chunk 記憶體未即時回收**：Surya Layout 與 Rec 模型常駐顯存（~4GB），在 Chunk 迴圈中與 Ollama 邊界判定同時搶占 VRAM 達 8GB+，且 PIL 影像與 Tensor 未即時清理。

### Decision

1. **單次確定性正文渲染與後置標題樣式套用**：在 `process_page_footnotes` 中先執行腳注與退回區塊判定，將所有確認正文區塊按原始順序僅執行一次 `render_blocks` 並替換腳注錨點，隨後在此最終正文流上執行真實頁寬 `page_w` 之 `HeadingDetector` 與樣式包裹，徹底杜絕樣式被抹除。
2. **全流程 CropBox 座標原點補償**：在文字映射矩形與圖片裁切時統一加上 `page.rect.x0` 與 `page.rect.y0`。
3. **多行 OCR 切片 CJK 無縫拼接**：新增 `_join_ocr_line_slices`，在 CJK 漢字間平滑無縫接續，消除框內殘留 `\n`。
4. **掃描底圖 Xref 隔離與目標頁面定向提取**：`extract_from_pdf` 支援 `target_pages` 僅提取含插圖之目標頁面；當檢測到全頁底圖時跳過原圖拷貝，改採 300 DPI 精準局部向量裁切。
5. **純確定性段落接續與 Surya 模型即時顯存釋放**：移除 Chunk 內逐頁呼叫 Ollama，段落合併由標點與行距決定；Chunk 內顯式關閉 PIL 影像並釋放 GPU 快取；Chunk 迴圈完成後立即顯式卸載 Surya 模型與處理器，釋放全部顯存供後續管線使用。

### Consequences

- 徹底消除偽腳注區塊退回時抹除章節標題與 Word 樣式的嚴重回退缺陷。
- 圖片提取從「全書無差別解碼」優化為「目標頁面定向提取」，大幅降低記憶體峰值與暫存磁碟 I/O。
- Surya OCR 完成後即刻釋放 ~4GB VRAM，根本消除 GPU 顯存不足（OOM）與並行模型衝突風險。

### Related Bug

BUG-014

---

## ADR-015 — 已裁切頁面之 SuryaOCR 雙解析度（150 DPI det+layout / 200 DPI rec）與零拋棄跨頁續接架構

### Status

Accepted

### Context

在純 OCR 管線（`src/scripts/process_ocr.py`）處理「文字轉曲（outlined/curved）」PDF 時，因頁面缺乏原生向量文字層（`p_page.get_text("text", clip=r)` 為空），所有內文完全依賴 Surya OCR 辨識。經實測與架構檢視發現，既有管線存在五項結構性缺陷，導致頁底段落截斷與漏行：

1. **僅依賴 `layout_model`（150 DPI + `ImageSlicer`）而缺乏 `det` 文字行偵測**：Surya `layout_model` 預設會因 `ImageSlicer` 進行垂直切片，且缺少 `batch_text_detection`（`det_model`）的細粒度文字行邊界對齊，造成頁面底部的文字行常被版面模型截斷、漏框或未能涵蓋末尾短行。
2. **投影行切片對頁底短尾行與淡筆畫過於嚴苛**：`_slice_box_into_lines` 原設定 `min_line_h=10`、二值化門檻 `arr < 185`、行像素門檻 `max(5, int(box_img.width * 0.01))` 及僅 `±2px` 裁切邊距，當頁底出現 1–3 字短尾行或筆畫較淡時極易被整行捨棄。
3. **前端 `CropBox` 裁切後的雙重過濾與誤標 `Picture` 丟字**：前端路由（`src/web/routers/ocr_router.py`）已依 `header_ratio` 與 `footer_ratio` 透過 `page.set_cropbox(...)` 物理裁除頁眉頁尾，但後端仍受 Surya `PageFooter` / `PageHeader` 分類與 `sort_blocks_2d_reading_order` 中 `bbox[1] > page_h * 0.90`（`^\d{1,4}$`）規則誤殺頁底文字；同時，無重疊實體圖片的短文字或標題區塊若被版面模型誤標為 `Picture`，原僅於向量文字存在且滿足短橫幅條件時搶救，在轉曲 PDF 下整塊遭到丟棄。
4. **單解析度 150 DPI 辨識率受限與多模型顯存競爭**：以 150 DPI 影像直接送入 `batch_recognition` 對密集小字與繁簡漢字辨識精度不足，而若將 `layout_model`、`det_model`、`rec_model` 同時常駐 VRAM 又會顯著推升 OOM 風險。
5. **跨頁未完結段落缺乏接續**：頁底尚未結束的句子（或含未閉合書名號/引號如 `《`）在跨頁後未與次頁頂端無縮排正文無縫合併。

### Decision

1. **雙階段巨集批次（Two-Phase Macro-Batch）與雙解析度執行（150 DPI `layout+det` / 200 DPI `rec`）**：
   - 於 `main()` 以巨集批次（`macro_batch_size = 24 if _device == "cuda" else 9`，內層 `chunk_size = 6 if _device == "cuda" else 3`）依序執行兩階段推理並嚴格隔離顯存生命週期：
     - **Phase A（150 DPI `layout` + `det`）**（`_run_phase_a_layout_det_macro_batch`）：透過 `_ensure_surya_loaded()` 延遲載入 `batch_text_detection`、`load_det_model`、`load_det_processor`（並由 `_configure_local_surya_checkpoints()` 在 `models/surya_pt/det` 存在時設定 `DETECTOR_MODEL_CHECKPOINT`）。透過 `_sync_surya_settings()` 將 `settings.LAYOUT_SLICE_MIN` 設為 `{"height": 4000, "width": 4000}`、`settings.LAYOUT_SLICE_SIZE` 設為 `{"height": 3000, "width": 3000}` 以停用 150 DPI 垂直切片，同步執行 `batch_layout_detection` 與 `batch_text_detection` 並交由 `_reconcile_layout_and_det_lines()` 對帳，隨後立即 `del` 模型與處理器並呼叫 `_release_vram_cache()`（`gc.collect()` + `torch.cuda.empty_cache()`）釋放顯存。
     - **Phase B（200 DPI `rec` 行級辨識）**（`_run_phase_b_rec_macro_batch`）：僅針對含 `_block_needs_ocr()` 區塊的頁面渲染 200 DPI 影像，透過 `_scale_bbox()` 將 150 DPI `line_bboxes_150` 座標縮放至 200 DPI 並加上上下 `±2px` 垂直邊距裁切後送入 `batch_recognition`；若區塊無 `line_bboxes_150` 且縮放高度 `>= 45px`，則回退至強化後的 `_slice_box_into_lines(box_img, min_line_h=8)`（`arr < 195`、`thresh = max(2, int(box_img.width * 0.004))`、`±3px` 垂直填充）。批次結束後立即卸載 `rec_model` / `rec_processor` 並呼叫 `_release_vram_cache()`。
2. **前端 `CropBox` 內「零拋棄信任（Zero-Drop Trust）」原則**：
   - 既然頁面已於前端經由 `CropBox` 完成頁眉頁尾裁切，裁切框內所有偵測內容預設皆為有效正文：
     - `_normalize_layout_label()` 將 `PageFooter` / `PageHeader`（含 `page-footer` / `page-header`）降級為 `"text"`，並將 `listitem` / `list-item` / `textinlinemath` 歸一化為 `"text"`、`sectionheader` 歸一化為 `"section-header"`。
     - **孤兒 `det` 文字行回收（Orphan `det` Line Recovery）**：在 `_reconcile_layout_and_det_lines()` 中，所有未分配給既有版面區塊、表格（`table_zones_150` 重疊 `<= 50%`）或光柵圖片（`image_rects_150` 重疊 `<= 50%`）的 `det` 文字行一律保留；依全頁行高中位數 `median_lh`（預設回退 `22.0`）檢查垂直距離（`-0.5 * median_lh <= y_gap <= 1.85 * median_lh`）、欄寬 X 重疊（`>= 0.25 * min(pw, lw)`）與非新段縮排（`lx0 - pb[0] < 1.5 * median_lh`），併入上方鄰近正文區塊並擴張 `bbox` 聯集，否則新建 `"text"` 區塊。
     - **無實體光柵底圖之 `Picture` 文字搶救**：當 `picture` / `figure` / `image` 區塊無重疊 `image_rects_150`（交集 `<= 0.25 * min(r_area, img_area)`）且含 `vec_text` 或 `matched_det_lines` 時，將其 `original_label` 搶救為 `"text"` 並保留 `line_bboxes_150` 送交識別。
     - 移除 `sort_blocks_2d_reading_order()` 中 `bbox[1] > page_h * 0.90` 之純數字頁碼過濾規則，僅保留極右側邊緣豎排章名切口標過濾（`bbox[0] > page_w * 0.88 and w < 25`）。
3. **頁內幾何行歸組與跨頁段落續接**：
   - 更新 `_merge_wrapping_paragraphs()` 接受 `_PROSE_MERGE_LABELS`，允許區塊間微幅重疊（`-15.0 <= y_gap <= line_height_thresh`），並透過 `_has_unclosed_paired_delimiter()` 追蹤 `《〈（(“‘【[「『` 等未閉合成對符號，合併時同步串接 `line_bboxes_150`。
   - 新增 `_merge_cross_page_paragraphs(pages_data)`，於 `process_page_footnotes()` 之後、`build_ocr_layout_contracts(pages_data)` 之前執行：若前頁最後一個非空散文項未以終止標點（`_CROSS_PAGE_TERMINAL_RE`）結尾或含未閉合成對符號，且次頁首個非空散文項非 `#` / 標題、非表格/插圖/引言/腳注、非清單或腳注前綴（`_CROSS_PAGE_LIST_PREFIX_RE`）且無首行縮排（`_has_cross_page_first_line_indent()` 判定相對頁基準左界 `< 28.0px`），即以 `_join_cjk_pair()` 無縫續接並保留外層 `::: {custom-style="..."}` 容器。
4. **維持前端 `footer_ratio=0.10` 預設值不變**：
   - 保持 `src/web/static/ocr_pipeline.html`（`value="0.10"`）、`src/web/routers/ocr_router.py`（`Form(0.1)`）與 `src/scripts/pdf_engine_dispatcher.py`（`default=0.1`）之預設地腳裁切比例不變，確保 PyMuPDF 向量引擎（`src/scripts/book_layout_extractor.py`）與既有前端及 API 契約測試完全不受影響。

### Alternatives

- **替代方案 A：全管線統一以 200 DPI 或 300 DPI 執行 `layout_model` 與 `rec_model`**。高解析度整頁進入 `layout_model` 會大幅增加推論耗時與 VRAM 峰值，且仍可能觸發 `ImageSlicer` 切片造成區塊分裂；以 150 DPI 取得整頁全域版面與文字行框、再於 200 DPI 僅針對行框裁切進行文字辨識，兼具全域視角與高解析辨識率。
- **替代方案 B：同時常駐 `layout_model`、`det_model` 與 `rec_model` 於記憶體中**。三模型同時駐留將顯著提高 GPU 顯存需求並引發低顯存裝置 OOM；巨集批次雙階段載入與卸載可將顯存占用收斂至單階段上限。
- **替代方案 C：調降前端預設 `footer_ratio`（例如改為 `0.0`）**。會直接牽動 `book_layout_extractor.py` 向量通道的預設裁切行為並破壞既有前端預設值驗證，故維持前端 `footer_ratio=0.10` 不變，將修復聚焦於純 OCR 後端管線。

### Consequences

- 徹底解決文字轉曲 PDF 於 SuryaOCR 管線發生之頁底段落截斷、短尾行遺漏、`PageFooter` / `Picture` 誤棄與跨頁斷段問題。
- 透過雙階段巨集批次與 `_release_vram_cache()`，在導入 `det_model` 與 200 DPI 行級識別後仍嚴格控制 VRAM 峰值；若執行環境缺少 `det_model`，管線仍可平滑退回 `det_bboxes=[]` 並使用強化版 `_slice_box_into_lines` 完成識別。
- `build_ocr_layout_contracts(pages_data)` 強型別契約、前端預設 `footer_ratio=0.10` 與 PyMuPDF 向量通道皆維持 100% 向下相容。

### Related Bug

BUG-015

---

## ADR-016 — 物理行縫合採核心基線垂直包絡、兩階段聚類、水平重疊防護與首行頂部錨點排序

### Status

Accepted

### Context

先前於 `f4ae776` 導入的 `stitch_physical_lines()` 與 `_sort_blocks_by_row_and_x()` 假設「單遍依原始 `line.bbox` 垂直中心點聚類」與「依整塊區塊垂直中心點排序」足以處理上標切分區塊。實務整稿中於緊湊行距或多行區塊上暴露出以下結構性假設失效：

1. **上標拉高 `line.bbox[1]` 導致單遍貪婪聚類誤將行尾片段吸納進上一物理行**：含上標開頭的片段（如 `9/L，少数可高达（60 ～ 80） ×109/L，`、`6 U肌内注射。`）因小字級上標向上突出，其合併外框的 `y_center` 小於同行左側正文，導致於左側正文尚未建行前即先被處理，並與緊鄰上一物理行底部重疊超過 `0.45 * min_h` 而被歸入上一行。
2. **水平縫合缺乏重疊下界保護**：`gap <= gap_limit` 未拒絕大負值水平重疊（如 `-240pt`），導致被誤吸入上一行的下行片段直接無空格黏接於上一行句尾（如 `...加用干扰6 U肌内注射。`），或在上一行為短行時因 `gap > gap_limit` 未合併卻排於本行左側正文之前（如 `9/L，...` 移至句首）。
3. **純上標孤立片段與行內亂序 Span**：僅含小字級上標且上移幅度較大的獨立片段可能低於 `0.45 * min_h` 門檻而另立新行於正文之上；PDF 內容流逆序繪製之同一 LTR 水平行 Span 未按 `x0` 正規化。
4. **整塊垂直中點排序反轉多行區塊與同行單行區塊順序**：`_sort_blocks_by_row_and_x()` 採 `(y0 + y1) / 2.0`，使自同一首行開始的多行區塊中點遠大於同行右側單行區塊，導致後者被排至前者之前；`_stitch_body_lines_into_blocks()` 亦以原始 `bbox` 判定 `_lines_share_physical_row()`，使跨行上標誤拆段落區塊。

### Decision

1. **核心基線垂直包絡（`_line_core_y_bounds`）與基線間距判定**：
   - 於 `src/scripts/paragraph_reconstruction.py` 計算每行主字級 Span（`size >= max_size * 0.90`）的字數加權中位基線垂直區間 `(core_y0, core_y1)`（等權平手時偏向較低正常基線，避免同字級上標勝出），濾除較小上下標及同字級垂直偏移離群 Span。
   - `compute_standard_pitch()` 與 `calculate_boundary_evidence()` 一併改用核心基線 `(core_y0, core_y1)` 計算行距與垂直間隙，避免上標拉高 `bbox[1]` 放大 `gap_ratio` 導致段落於上標行後誤斷段。
2. **兩階段物理行聚類、緊湊上下標門檻與水平非重疊不變量（`stitch_physical_lines`）**：
   - **Phase 1**：先聚類所有主字級行與長小字正文行（如 8pt 腳注、圖說、表注等寬幅/多字小字行，不納入 Phase 2 以防被鄰行上下標包絡誤吸），並強制 `_row_has_x_overlap()` 拒絕水平重疊大於 `max(3.5pt, 0.5 * body_size)`、近完全包覆（`>= 85%` 較窄寬度）或超出斜體/側距微重疊容忍（`> max(2.5pt, 0.25 * body_size)` 且 `> 50%` 較窄寬度）的候選行；同時允許垂直分離的同 X 堆疊上下標（如 `SO₄²⁻`）共存並內聯縫合。
   - **Phase 2（2a 基線齊平子階段 + 2b 偏移上下標子階段）**：僅針對緊湊小字上下標（`size < 0.85 * body_size` 且字數/寬度受限）、緊湊同字級符號上標（`len <= 3`、`width <= 1.6 * body_size` 非漢字符號）與極薄字形，先掛載基線齊平短詞元（如單字單位 `U`），再依「左右雙側夾抱 > 緊鄰水平間距 > 左側宿主基元鄰接 > 垂直重疊 > 垂直中心距離」優先序掛載偏移上下標至宿主行，防止前一行短句或次行縮排奪取獨立上下標。
   - **合併防護**：同列相鄰片段僅於 `not _has_significant_x_overlap()`（或為垂直分離堆疊上下標）且 `gap <= gap_limit` 時合併。
3. **行內 LTR Span 正規化、核心重打包、基線段距與首行頂部錨點排序（`src/scripts/book_layout_extractor.py`）**：
   - `_stitch_body_lines_into_blocks()` 對水平 LTR 行偵測到明顯逆序 Span（`x0[i] < x0[i-1] - 1.0pt`）時依 `x0` 穩定重排，並以 `_line_record_core_bbox()` 搭配水平重疊拒絕判定 `_lines_share_physical_row()`。
   - `_sort_blocks_by_row_and_x()` 與 `_should_flush_before_block()` 改採 `_block_first_line_core_y0()` / `_block_last_line_core_y1()`（主基線頂底錨點），確保多行區塊、上標區塊、上下標邊界段距與腳注條目均維持正確閱讀順序與段落完整性。

### Alternatives

- **替代方案 A：僅調高 `y_overlap_ratio`（例如由 0.45 提高至 0.70）**。無法阻止大負值水平重疊合併，且會使合法高上標片段與宿主行斷裂而被單獨排至句首。
- **替代方案 B：改用 `page.get_text("dict", sort=True)` 依賴 PyMuPDF 內建排序**。實測證實當 PDF 內容流先繪製同行右側上標片段再繪製左側正文時，`sort=True` 仍會將右側上標行置於左側正文之前。

### Consequences

- 根除緊湊行距與上標切分段落發生「上標後文字移至句首」或「黏接至上一行句尾並導致原行斷段」之排版錯位。
- 完整保留多欄/目錄寬間距分離、Latin 詞距與既有跨頁續接契約，且不影響 Golden SHA-256 基準與既有腳注/表格交錯排序。

### Related Bug

BUG-017

---

## ADR-017 — 雙通道腳注雙向注標配對收斂、四向裁切感知與同體系切分鎖定架構

### Status

Accepted

### Context

在全自動整稿管線開啟腳注轉換（`no_footnote=False`）處理實務排版書籍（如方正書版雙向獨立圓圈注標、含純補充說明文字腳注與四向視覺裁切邊界之 PDF）時，既有架構暴露出五項系統性缺陷：

1. **未區分已裁切邊界的二次百分比側邊過濾誤刪頁底注標與短尾行**：前端視覺裁切已重設 `page.cropbox` 並移除外側直排書眉，但 `book_layout_extractor.py` 仍對裁切後頁寬硬套 `bbox[2] < page_w * 0.12`（且寬 `< 25pt`）過濾，將原本位於正文左緣與首行縮排處的獨立圓圈注標（`①`～`⑥`）與換行短尾行（如 `88 页。`）整塊刪除，導致剩餘注釋內容全部併入單筆 `id=1`、正文中 `②`～`⑥` 全數失效。
2. **上下裁切偏移與 `0.65 * page_h` 硬上限腰斬長腳注**：當腳注較長（首行位於頁高 `63.8%` 處）或頁面經上／下裁切使版心貼近頂底 13% 時，硬編碼垂直比例會截斷長腳注首行並將裁切後首末行正文誤判為書眉頁尾。
3. **字級取整零容差與無注標文獻正則猜測雙向失準**：`build_document_profile` 將 `10.29pt` 正文取整為 `10.5pt` 後，`_is_vector_footnote_candidate` 的 `avg_size >= body_size` 零容差門檻被繞過；加上依賴 `is_strong_citation_text()` 猜測無注標腳注，不僅將含年份／書名的下 35% 正文與書末參考文獻誤轉為腳注，亦會漏判不含出版社或版本訊息的純補充說明文字腳注。
4. **行內未鎖定注標體系與外文姓名縮寫防護缺口**：頁底腳注內的條列 `(1)`～`(11)` 與外文人名縮寫 `B. 格林` 被誤切為獨立假腳注。
5. **段末降級錨點外溢至 Pandoc `:::` 圍欄外**：`page_paragraphs[-1] + fn_tag` 產生 `:::[^pX_Y]`，破壞圍欄解析並在 `.docx` 洩漏字面 `:::`。

### Decision

1. **四向獨立裁切感知（`_get_page_crop_info`）與版心保護（`_estimate_body_column_x_bounds`）**：
   - 依 `page.cropbox` 與 `page.mediabox` 獨立計算 `(crop_top, crop_bottom, crop_left, crop_right)` 與原始頁高映射：已裁切邊界自動停用對應二次百分比過濾（左/右 12%、上 13%、下 10%～13%）；且位於版心水平包絡 `[col_x0 - 5, col_x1 + 5]` 內的窄區塊永不視為側邊書眉刪除。
2. **未取整基準字級 `raw_body_size` 與向量分隔線優先邊界**：
   - `build_document_profile` 保留 `0.5pt` 取整之 `body_size`（維持既有標題門檻與 Golden SHA-256 相容性），另輸出 `0.01pt` 精度 `raw_body_size`；腳注候選須滿足 `avg_size <= raw_body_size - 0.95pt` 且未被人工對應為標題或圖說。
   - `_detect_footnote_separator_y()` 優先偵測版心左對齊之頁底向量腳注分隔橫線（放寬至 `0.18 * page_h` 以上，免受長腳注與上下裁切偏移截斷）。
3. **雙通道腳注判定收斂於「內文注標 ↔ 頁底同編號注標」雙向配對**：
   - 廢除以 `is_strong_citation_text()` 憑空將無注標區塊或無內文配對區塊抽離為腳注之機制；頁底小字候選區（含文獻出處與無版本訊息之純補充文字）須與當頁內文注標雙向配對成立（或位於分隔線下且具明確注標／跨頁無注標續段），否則全數依閱讀順序退回正文（`body_blocks`）。
4. **同體系行內切分鎖定與外文人名縮寫防護（`citation_and_footnote_utils.py`）**：
   - `filter_footnote_split_matches()` 鎖定當頁腳注注標體系（`STRONG_MARKER_FAMILIES`），排除行內異體系子條列（如 `①` 內的 `(1)`～`(11)`）及外文姓名縮寫（如 `B. 格林`、`J. D.`），並於 Vector PDF 與 OCR 雙通道同步套用。
5. **Pandoc 圍欄安全錨點插入（`append_footnote_tag_inside_markdown_block`）**：
   - 降級錨點一律插入 `\n:::` 圍欄之前，杜絕 `:::[^pX_Y]` 破壞區塊結構。

### Alternatives

- **替代方案 A：僅微調 `is_strong_citation_text` 正則並保留無注標文獻猜測**。無法涵蓋無書目版本訊息的純補充文字腳注，且仍易誤傷含出版資訊之正文與書末參考文獻。
- **替代方案 B：全域停用行中腳注切分**。會使同一行並排多筆短腳注（`①… ②…`）無法拆分為獨立腳注。

### Consequences

- 四向裁切下獨立圓圈注標、換行短尾行、超長腳注首行、純補充說明腳注與跨頁續段均能精準轉換；無注標正文與書末參考文獻誤判歸零。
- 雙通道共用 `citation_and_footnote_utils.py` 規則，行為一致且維持既有 `test_08_legacy_golden_baselines_unaffected` SHA-256 基準不變。

### Related Bug

BUG-021

---

## ADR-018 — 人工／自動單一腳注體系鎖定、候選注標叢集預檢與圖表／文繞圖隔離架構

### Status

Accepted

### Context

商業排版 PDF（如《中國古代軍事技術史》`FTX1.pdf`，`StructTreeRoot=False`）無任何內建 PDF 腳注結構標籤，且全書同時混用多組上標／注標符號與複雜版面結構：

1. **多體系上標並存與跨體系錯殺**：當頁頁底腳注為圓圈數字（`①②③`），但正文同時存在末頁參考文獻六角括號上標（`〔1〕〔2〕`）、化學／測年上標（`14C`）、表格儲存格注標（`相邦建君铍①`）及同字級平排地層符號（`T221⑦∶21`，`10.3pt flags=4`）。舊版 `try_replace_variant_marker` 與 `try_replace_alpha_fallback` 在 `①` 未即刻命中時會盲目替換 `[1]`、`〔1〕` 甚至圖說 `C 型`（誤轉為 `[^p178_3]`），且重複寫入相同 ID 或把未匹配腳注降級標籤嵌套寫入前一條 `[^p3_4]` 定義尾端。
2. **多行腳注 X 排序反轉與生僻字字級膨脹**：頁底折返行左移（p.3 `x0=92.3 < ① x0=107.9`）反轉段落順序；分隔線下腳注遇生僻字局部放大為 `10.3pt`（p.30 `①八十偩...`）被 `avg_size > raw_body_size - 0.95` 刷回正文。
3. **表格／表注與旁側文繞圖圖說誤融合**：PyMuPDF `t.extract()` 漏抓表框緊鄰下方的表注段落（p.160–161），而旁側文繞圖下方窄幅圖說（`图1-1`、`图3-20`、`C 型。`）在 `_stitch_body_lines_into_blocks()` 與 `_sort_blocks_by_row_and_x()` 階段橫向縫入左側正文句中。
4. **缺乏人工裁決介面與預設保護**：舊版僅提供單一反向勾選框「`☑ 無腳注純內文`」，無法在多種上標叢集間由人工精準指定或預檢。

### Decision

1. **單一腳注體系選擇器與 `no_footnote` 向後相容契約（`citation_and_footnote_utils.py`、`schemas.py`、`ocr_router.py`、`pdf_engine_dispatcher.py`）**：
   - 主畫面「處理頁碼與腳注」升級為單一 `<select id="footnoteModeSelect">`（預設 `無腳注純內文 (none)`；選項涵蓋 `auto`、`circled`、`bracket`、`hex_bracket`、`superscript`），同步保留 `no_footnote` 表單與 CLI 參數向後相容，並統一經由 `normalize_footnote_mode()` 生效於 Vector PDF 與 Surya OCR 雙通道。
   - `get_footnote_marker_family()` 正式拆分 `bracket`（`[1]`、`［1］`）與 `hex_bracket`（`〔1〕`、`【1】`）並納入 `STRONG_MARKER_FAMILIES`；當體系已鎖定或採強注標體系時，改用 `try_replace_same_family_marker()` 嚴格同體系配對，停用跨體系變體與英文字母盲猜替換；非選定體系上標（如 `〔2〕`、`14C`）保留為 `<sup>...</sup>`。
2. **候選上標／注標叢集預檢與雙向同步 Modal（`pdf_font_analyzer.py`、`ocr_pipeline.html`）**：
   - 新增 `scan_pdf_footnote_marker_clusters()` 依 `(family, font_name, size_pt)` 統計 `body_count ↔ bottom_count / paired_count` 與上下文範例，排除表格與正文同字級平排符號後輸出 `footnote_clusters` 與 `recommended_footnote_mode`，並於「字體與 Word 樣式對應」Modal 與主畫面下拉選單雙向即時同步及持久化至工作階段 `fonts.json`（`_footnote_mode`）。
3. **表格／表注原位保護、頁底孤立腳注與重複 ID 防護（`book_layout_extractor.py`、`process_ocr.py`）**：
   - 移除表格儲存格與離線表注（含 `_find_trailing_table_note_block_ids()` 偵測之緊鄰表下表注）對 `_replace_fn_markers_in_text()` 的呼叫與腳注配對資格；以字元長度加權字級與遞減傳播間距防範正文行誤判。
   - 新增 `_mask_non_superscript_inline_circled()` 保護同字級平排代碼符號（如 `T221⑦∶21`）；新增 `_replace_numeric_superscript_spans_in_line()` 與 `_body_blocks_have_numeric_superscript_callout()` 支援純數字上標體系。
   - 僅雙向配對成功且 ID 唯一者轉為 `[^pX_Y]`；頁底分隔線下無正文上標對應之孤立腳注保留原注標與文字於該頁末內文一般段落並寫入審計報告（`ORPHAN_BOTTOM_KEPT_IN_BODY`），嚴禁重複 ID 覆寫或巢狀標籤寫入其他定義。
4. **多行腳注首行 X 排序、生僻字容忍與文繞圖圖說隔離（`book_layout_extractor.py`）**：
   - `_sort_blocks_by_row_and_x()` 改採 `_block_first_line_x0()` 排序同列區塊，修正折返左移導致的順序反轉。
   - `_is_footnote_sized_block()` 於向量分隔線下且含小字注標片段時容忍局部生僻字字級膨脹。
   - 新增 `_collect_protected_wrap_caption_block_ids()` 與 `_isolate_wraparound_figures_and_captions()`：文繞圖圖說跳過跨欄水平縫合並與所屬插圖成組隔離於連續繞排正文段落之外（同時續拉未完結跨段尾句）。

### Alternatives

- **替代方案 A：依賴 VLM 逐頁判別哪些上標是腳注**。延遲極高、成本不可控，且無法在轉檔前給予出版編審確定性的單一體系鎖定與即時預檢。
- **替代方案 B：僅在 `md_to_docx.py` 階段事後修補重複或洩漏 `[^pX_Y]`**。無法修復上游表格表注抽離、正文 `〔N〕` 誤轉與文繞圖句中縫字，屬於治標不治本。

### Consequences

- 人工與自動通道皆具備確定性單一腳注體系邊界；未選中上標、表格與表注、文繞圖圖說、平排地層符號與頁底孤立腳注各安其位。
- 前後端契約經 `src/web/schemas.py`、`frontend/src/types/contracts.ts` 與 `src/web/static/js/ocr_contracts.js` 同步驗證，`no_footnote` 既有呼叫端無痛相容。

### Related Bug

BUG-022



