# 回公司落地部署與接續開發 SOP (`RETURN_TO_OFFICE_DEPLOYMENT_SOP.md`)

> [!NOTE]
> **適用時機**：開發者暫離四個月返回公司現場，將已完成至 **Stage 4B（P1–P3 離線校對與字庫線上管理）** 之成果切換至公司內網 NAS 環境與正式運行主機，並驗證 AI 原生套件相容性後接續 **Stage 4C（P4）** 與 **P5**。

---

## 第一章：回公司 10 分鐘上線切換（NAS 字庫與備份管線）

目前程式在 `.env` 留空時，預設採**本機安全降級**（種子讀取 `data/dictionaries/seed_csv/`、備份寫入 `data/dictionaries/backups/`）。回到公司現場後，**無須修改任何 Python 或前端程式碼**，僅需調整主機 `.env` 與 Windows 網路磁碟憑證即可啟用公司 NAS 同步：

1. **同步程式碼與確認分支狀態**
   ```powershell
   git fetch --all
   git checkout main   # 或先檢查最新已合併分支 refactor/remove-pod-and-glossary-gate
   git pull
   ```
2. **預存公司 NAS 認證憑證（Windows 正式機）**
   若公司 NAS 需要帳號密碼且未來要配合背景排程執行，先於命令提示字元預存憑證（將路徑與帳號替換為公司實際 NAS 主機名）：
   ```cmd
   cmdkey /add:sonbooks /user:DOMAIN\username /pass:YOUR_PASSWORD
   dir "\\sonbooks\Workstation"
   ```
3. **修改正式機根目錄 `.env` 啟用雙向 NAS 路徑**
   打開正式機 `.env`（若無則由 `.env.example` 複製），填入實際 UNC 路徑：
   ```dotenv
   # 社內 NAS 初始/新增分類種子目錄（按「掃描新分類種子」時讀取）
   PROOFREADING_NAS_DICT_DIR=\\sonbooks\Workstation\ProofreadingSeeds

   # 社內 NAS 單向備份目錄（詞條新增/修改/刪除時背景匯出 UTF-8-BOM CSV）
   PROOFREADING_NAS_BACKUP_DIR=\\sonbooks\Workstation\ProofreadingBackups
   ```
4. **重啟服務並驗證切換結果**
   - 執行 `start_app.bat` 或 `python main.py` 啟動 FastAPI 伺服器。
   - 開啟瀏覽器進入 `/static/proofreading.html`，確認右側面板上方狀態列顯示 **`NAS 單向備份已連線設定`**（取代原本的 `本機安全降級備份中`）。
   - 或呼叫 `GET /api/proofreading/backup/status` 確認回傳 `"backup_mode": "nas"` 且 `"nas_configured": true`。

---

## 第二章：單向 NAS CSV 備份與 `data/app.db` 災難備份驗收

### 2.1 P3 單向 CSV 備份實機驗收清單
1. **常態寫入與 Excel 防亂碼驗收**：
   - 於校對工作台新增一筆測試詞條並儲存後，檢查 NAS 備份目錄是否產出對應 `{分類名稱}.csv`。
   - 直接以 Windows Microsoft Excel 雙擊開啟該 `.csv`（含 `UTF-8-BOM` 檔頭），確認欄位依序為 `待修正字詞,社內標準用字,備註,最後修改人,最後更新時間` 且繁簡中文、`▼` 標記皆無亂碼。
2. **`WinError 32` 鎖檔／斷線容錯驗收**：
   - 刻意在 NAS 端保持該 `.csv` 於 Excel 開啟鎖定狀態，再於網頁新增或修改一筆詞條：
     - 確認網頁操作仍於毫秒內回傳成功（`data/app.db` 立即寫入），狀態列溫和標示「待補備份」。
   - 關閉 Excel 釋放檔案鎖後，點擊工作台右上方的 **`立即補齊備份`**（或再次修改任一詞條），確認狀態恢復「已同步」且最新詞條已寫入 NAS `.csv`。

### 2.2 `data/app.db` 整檔 SQLite 熱備份與還原
由於本專案採 **WAL 模式單檔 SQLite（`data/app.db`）**，執行整庫備份時請勿在伺服器運行中直接單純複製 `data/app.db`（可能遺漏 `-wal` 交易頁），應使用 SQLite 原生 `.backup()` API 進行一致快照：

```powershell
# 一致性熱備份（不影響線上編輯查詢）
python -c "import sqlite3, datetime; dst = f'data/backups/app_{datetime.date.today():%Y%m%d}.db'; import pathlib; pathlib.Path('data/backups').mkdir(parents=True, exist_ok=True); src = sqlite3.connect('data/app.db'); out = sqlite3.connect(dst); src.backup(out); out.close(); src.close(); print('Backup OK:', dst)"
```

- **災難還原程序**：先停止 FastAPI 伺服器，確認無 `app.db-wal` / `app.db-shm` 殘留鎖定後，以備份 `.db` 覆蓋 `data/app.db` 再重新啟動。

---

## 第三章：當下運行主機硬體動態探測 ＋ AI 原生套件更新對照表

四個月後返回公司，**切勿盲目執行 `pip install --upgrade`**（易導致 CUDA / PyTorch / Transformers / ONNX Runtime ABI 衝突）。請先在「實際要運行本系統的正式主機」執行以下動態探測腳本，依實際輸出決定是否升級。

### 3.1 實機硬體與現況版本一鍵探測指令

```powershell
# 1. 查詢作業系統硬體、NVIDIA 驅動與 CUDA 版本
Get-CimInstance Win32_VideoController | Select-Object Name, DriverVersion, AdapterRAM
nvidia-smi

# 2. 探測專案實際偵測到的加速器與 AI 套件現況版本
python src/scripts/hardware_probe.py
python -c "
import importlib.metadata as md
pkgs = ['torch', 'torchvision', 'onnxruntime', 'onnxruntime-gpu', 'onnxruntime-directml', 'surya-ocr', 'transformers', 'ultralytics', 'PyMuPDF', 'numpy', 'opencc-python-reimplemented', 'latex2mathml', 'python-docx']
for p in pkgs:
    try:
        print(f'{p:<30} {md.version(p)}')
    except md.PackageNotFoundError:
        print(f'{p:<30} [NOT INSTALLED]')
try:
    import torch
    print('torch.cuda.is_available():', torch.cuda.is_available(), '| CUDA:', torch.version.cuda)
    if torch.cuda.is_available():
        props = torch.cuda.get_device_properties(0)
        print('GPU:', props.name, '| VRAM(GB):', round(props.total_memory / 1024**3, 2))
except Exception as e:
    print('torch probe error:', e)
try:
    import onnxruntime as ort
    print('ORT providers:', ort.get_available_providers())
except Exception as e:
    print('ort probe error:', e)
"
```

### 3.2 AI 原生套件版本檢查與更新評估矩陣（對照 `requirements.txt`）

| 套件名稱 | 目前鎖定／基準區間 | 更新需求判準與相依風險 | 現場處置原則 |
| :--- | :--- | :--- | :--- |
| **`torch` / `torchvision`** | `>=2.6.0,<2.8.0` | 必須與本機 `nvidia-smi` 支援之 CUDA 執行期相容；過新主版本可能影響 `surya-ocr` 張量行為。 | 若 `torch.cuda.is_available()` 為 `True` 且推論正常，**維持現版**；若換新顯卡架構（如 Blackwell/CUDA 12.8+）需升級，須重跑 `pytest` 全套 OCR 單元測試。 |
| **`onnxruntime` / `onnxruntime-gpu` / `onnxruntime-directml`** | `>=1.17.0,<2.0.0` | **三者嚴禁並存於同一 `.venv`**，同時安裝會覆寫共用 `onnxruntime` 目錄導致 DLL 載入失敗。若跑 NVIDIA CUDA 需確認 `ORT providers` 含 `CUDAExecutionProvider`。 | 先執行 `pip uninstall -y onnxruntime onnxruntime-gpu onnxruntime-directml`，再依現場探測結果單選安裝其中之一（RTX 40 系列建議對齊對應 CUDA 的 `onnxruntime-gpu`）。 |
| **`surya-ocr` ＋ `transformers`** | `surya-ocr==0.7.0`<br>`transformers==4.48.3` | **高耦合強綁定組合**：`surya-ocr 0.7.0` 依賴 `transformers 4.48.x` 的模型載入與快取 API，單獨升級 `transformers`（例如升至 4.50+）常直接造成 `ImportError` 或推論崩潰。 | **除非同步驗證並升級 `surya-ocr` 本體，否則嚴禁單獨升級 `transformers`。** |
| **`ultralytics`** | `>=8.0.0,<9.0.0` | 若出現安全公告可於 `8.x` 小版升級；升級前先確認不跨至 `9.x` 破壞性 API。 | 僅在確認不強拉升 `torch` 超出支援範圍時升級，升版後測試公式偵測。 |
| **`PyMuPDF`** | `==1.26.4` | 向量 PDF 解析主引擎（`book_layout_extractor.py`、`pdf_image_extractor.py`），不同小版對字型 span 與裁剪容差極度敏感。 | 維持精確鎖版 `1.26.4`；僅於修復特定 PDF 解析 Bug 時在隔離分支驗收後升版。 |
| **`numpy`** | `==2.3.5` | 與 `opencv-python`、`torch`、`onnxruntime` C-ABI 共用。 | 禁止擅自降級至 `1.x` 或升至未經所有 C 擴充驗證之主版本。 |
| **`opencc-python-reimplemented` / `latex2mathml`** | `>=0.1.7` / `>=3.81.0` | 純演算法／字典套件，無 GPU 驅動依賴。 | 若字典轉繁正確與數學公式轉換無誤，維持現版即可。 |
| **本地權重雜湊同步** | `config/models_manifest.json` & `version.json` | 檢查 `models/pdf_extract_mfd.onnx` 與 `models/pdf_extract_mfr.onnx` SHA-256；若先前本機出現 `test_version_json_hash_matches_local_pdf_extract_mfd_onnx` 差異，代表測試機磁碟權重檔與 `version.json` 記錄不一致。 | 部署正式機時比對 `models_manifest.json` 雜湊；若權重故意更新，須同步更新 `version.json` 與 `models_manifest.json`。 |

---

## 第四章：四個月後接續開發交接起手式

### 4.1 目前系統架構完成快照
截至本文件建立時，專案已依 `docs/adr/ADR-001-remove-pod-and-unify-sqlite.md` 完成以下四個階段並具備 CI 與瀏覽器驗證：
- **Stage 1（已驗收）**：徹底移除廢棄之 POD Studio，確立根目錄 `GLOSSARY.md` 與 `.agents/rules/project-glossary-gate.md` 術語強制閘門。
- **Stage 2（已驗收）**：建立單檔 WAL 模式 SQLite `data/app.db`（`src/utils/app_db.py`），上線 **P1 離線校對工作台**（OpenCC `s2twp` + `\uFFFC` 無損讀寫 + `統一用字表`／`人工覆核提醒` 雙分類防衝突匯入）。
- **Stage 3（已驗收）**：將全站任務佇列與產出物追蹤（`ocr_router`、`formula_router`、`tools_router`）全面收斂至 `data/app.db`（`tasks` + `task_artifacts`），重啟後可憑 `task_id` 續查與下載。
- **Stage 4A & 4B（已驗收）**：上線 **P2 Word 原生追蹤修訂**（僅標記字庫修改處，支援 Accept/Reject 雙向守恆）與 **P3 字庫線上防重增刪改＋預留 NAS 單向備份（本機安全降級）**。

### 4.2 重新接手必讀文件順序
1. `GLOSSARY.md` — 快速喚回領域術語與腳本位置索引。
2. `docs/adr/ADR-001-remove-pod-and-unify-sqlite.md` — 確認單檔 SQLite 與全離線邊界。
3. `.agents/P1~P5計畫書/plan_p4_auth_and_roles.md` — 下一步 Stage 4C 實作規格。
4. `.agents/P1~P5計畫書/plan_p5_deploy_and_sync.md` — 最後一步 RTX 40 免登入常駐與標籤同步規格。

### 4.3 接續下一階段建議指令
- 檢查現況健康度：
  ```powershell
  git status -s
  python -m pytest tests/test_proofreading_p1.py tests/test_proofreading_p2_track_changes.py tests/test_proofreading_p3_dictionary_crud.py
  ```
- **繼續開發認證與多使用者隔離（Stage 4C / P4）**：請直接輸入 `開始 Stage 4C (P4)`，實作員工申請／主管單次雜湊金鑰（`data/app.db` 之 `users`、`auth_sessions`、`auth_invite_keys`）、CSRF 防護與依帳號隔離之 `data/03_output/{user_id}/`；請注意所有認證與角色管理沿用 `data/app.db`（依 `ADR-001` 統一單庫，不再另建 `data/auth/auth.db`）。
- **完成 P4 並於公司正式機驗證穩定後**：再執行 `開始 P5`，串接 Windows 工作排程器開機免登入背景常駐、Git 正式標籤（`v*`）回滾保護與 NAS 模型倉庫 `.part` 原子同步。
