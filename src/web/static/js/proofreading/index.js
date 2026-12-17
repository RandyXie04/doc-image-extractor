// @ts-check
/**
 * Proofreading Workbench Entrypoint (`src/web/static/js/proofreading/index.js`)
 * ============================================================================
 * Coordinates category loading, .docx upload / OCR handoff query parameter
 * (`?stem=...&from_ocr=1`), scan submission, review pane, and dictionary search.
 */

import { fetchCategories, scanDocument } from './api_client.js';
import { DictionaryPanelController } from './dictionary_panel.js';
import { ReviewPaneController } from './review_pane.js';

/**
 * @typedef {Window & typeof globalThis & {
 *   toolbox?: { notify?: (msg: string, kind?: string) => void },
 *   checkUploadFileSize?: (file: File) => boolean
 * }} ProofreadingIndexWindow
 */

document.addEventListener('DOMContentLoaded', async () => {
    const win = /** @type {ProofreadingIndexWindow} */ (window);
    const dropZone = document.getElementById('prDropZone');
    const fileInput = /** @type {HTMLInputElement | null} */ (document.getElementById('prFileInput'));
    const selectedFileChip = document.getElementById('prSelectedFileChip');
    const selectedFileName = document.getElementById('prSelectedFileName');
    const ocrSourceBanner = document.getElementById('prOcrSourceBanner');
    const ocrStemLabel = document.getElementById('prOcrStemLabel');
    const clearOcrSourceBtn = document.getElementById('prClearOcrSourceBtn');
    const openccToggle = /** @type {HTMLInputElement | null} */ (document.getElementById('prOpenccToggle'));
    const categoryListEl = document.getElementById('prCategoryList');
    const scanBtn = /** @type {HTMLButtonElement | null} */ (document.getElementById('prScanBtn'));
    const scanStatusEl = document.getElementById('prScanStatus');

    /** @type {File | null} */
    let selectedFile = null;
    /** @type {string | null} */
    let activeOcrStem = null;
    /** @type {Array<any>} */
    let loadedCategories = [];

    const reviewPane = new ReviewPaneController();
    const dictionaryPanel = new DictionaryPanelController({
        onCategoriesChanged: loadAndRenderCategories,
        onTermMutated: async ({ rescan }) => {
            await loadAndRenderCategories();
            await dictionaryPanel.refreshSearch();
            if (rescan && (selectedFile || activeOcrStem)) {
                await runScan({ preserveExclusions: true });
            }
        },
    });

    /**
     * @param {string} msg
     */
    function setStatus(msg) {
        if (scanStatusEl) scanStatusEl.textContent = msg;
    }

    /**
     * @param {File | null} file
     */
    function selectLocalFile(file) {
        if (!file) return;
        if (!file.name.toLowerCase().endsWith('.docx')) {
            if (win.toolbox && typeof win.toolbox.notify === 'function') {
                win.toolbox.notify('校對工作台僅支援 .docx Word 檔案。', 'warning');
            }
            return;
        }
        if (typeof win.checkUploadFileSize === 'function' && !win.checkUploadFileSize(file)) {
            return;
        }
        selectedFile = file;
        activeOcrStem = null;
        if (ocrSourceBanner) ocrSourceBanner.hidden = true;
        if (selectedFileChip && selectedFileName) {
            selectedFileName.textContent = file.name;
            selectedFileChip.hidden = false;
        }
        setStatus(`已就緒：${file.name}`);
    }

    async function loadAndRenderCategories() {
        if (!categoryListEl) return;
        try {
            const data = await fetchCategories();
            loadedCategories = data.categories || [];
            dictionaryPanel.setCategories(loadedCategories);

            if (loadedCategories.length === 0) {
                categoryListEl.innerHTML = '<span class="hint">尚無已匯入之字庫分類，請於右側點擊「掃描新分類種子」。</span>';
                return;
            }

            const checkedSet = new Set(getSelectedCategoryIds());
            const hasPrevRender = categoryListEl.querySelectorAll('input[type="checkbox"]').length > 0;

            categoryListEl.innerHTML = '';
            loadedCategories.forEach((cat, idx) => {
                const chipId = `pr-cat-chk-${idx}`;
                const label = document.createElement('label');
                label.className = 'pr-cat-chip';
                label.setAttribute('for', chipId);

                const chk = document.createElement('input');
                chk.type = 'checkbox';
                chk.id = chipId;
                chk.value = cat.id;
                chk.checked = hasPrevRender ? checkedSet.has(cat.id) : Boolean(cat.is_default_checked);

                const nameSpan = document.createElement('span');
                nameSpan.textContent = cat.name;

                const countSpan = document.createElement('span');
                countSpan.className = 'pr-cat-count';
                countSpan.textContent = `${Number(cat.term_count)} 條`;

                label.appendChild(chk);
                label.appendChild(nameSpan);
                label.appendChild(countSpan);
                categoryListEl.appendChild(label);
            });
        } catch (err) {
            const msg = err instanceof Error ? err.message : String(err);
            categoryListEl.innerHTML = `<span class="hint">字庫載入失敗：${msg}</span>`;
        }
    }

    /**
     * @returns {string[]}
     */
    function getSelectedCategoryIds() {
        if (!categoryListEl) return [];
        const inputs = categoryListEl.querySelectorAll('input[type="checkbox"]:checked');
        return Array.from(inputs).map((el) => /** @type {HTMLInputElement} */ (el).value);
    }

    /**
     * @param {{ preserveExclusions?: boolean }} [options]
     */
    async function runScan(options = {}) {
        if (!selectedFile && !activeOcrStem) {
            setStatus('請先上傳 .docx 檔案，或由「全自動整稿」一鍵帶入。');
            if (win.toolbox && typeof win.toolbox.notify === 'function') {
                win.toolbox.notify('請先選擇要校對的 Word 檔案 (.docx)。', 'warning');
            }
            return;
        }
        if (scanBtn) scanBtn.disabled = true;
        setStatus('正在執行 OpenCC 轉換與社內字庫比對…');

        const preserved = options.preserveExclusions && reviewPane.scanData
            ? reviewPane.getExcludedState()
            : null;

        try {
            const scanResult = await scanDocument({
                file: selectedFile,
                ocrStem: activeOcrStem,
                openccEnabled: Boolean(openccToggle && openccToggle.checked),
                categoryIds: getSelectedCategoryIds(),
            });
            reviewPane.setScanResult(scanResult, preserved);
            setStatus(`掃描完成：發現 ${scanResult.total_groups} 組詞條（共 ${scanResult.total_occurrences} 處）`);
        } catch (err) {
            const msg = err instanceof Error ? err.message : String(err);
            setStatus(`掃描失敗：${msg}`);
            if (win.toolbox && typeof win.toolbox.notify === 'function') {
                win.toolbox.notify(msg, 'error');
            }
        } finally {
            if (scanBtn) scanBtn.disabled = false;
        }
    }

    if (dropZone && fileInput) {
        dropZone.addEventListener('click', () => fileInput.click());
        dropZone.addEventListener('keydown', (e) => {
            if (e.key === 'Enter' || e.key === ' ') {
                e.preventDefault();
                fileInput.click();
            }
        });
        dropZone.addEventListener('dragover', (e) => {
            e.preventDefault();
            dropZone.classList.add('dragover');
        });
        dropZone.addEventListener('dragleave', () => {
            dropZone.classList.remove('dragover');
        });
        dropZone.addEventListener('drop', (e) => {
            e.preventDefault();
            dropZone.classList.remove('dragover');
            const files = e.dataTransfer && e.dataTransfer.files;
            const dropped = files && files.length > 0 ? (files[0] ?? null) : null;
            if (dropped) selectLocalFile(dropped);
        });
        fileInput.addEventListener('change', () => {
            const chosen = fileInput.files && fileInput.files.length > 0 ? (fileInput.files[0] ?? null) : null;
            if (chosen) {
                selectLocalFile(chosen);
            }
        });
    }

    if (clearOcrSourceBtn) {
        clearOcrSourceBtn.addEventListener('click', () => {
            activeOcrStem = null;
            if (ocrSourceBanner) ocrSourceBanner.hidden = true;
            setStatus('請選擇要上傳校對的 .docx 檔案。');
        });
    }

    if (scanBtn) {
        scanBtn.addEventListener('click', () => runScan());
    }

    await loadAndRenderCategories();
    await dictionaryPanel.refreshSearch();
    await dictionaryPanel.refreshBackupStatus();

    const params = new URLSearchParams(window.location.search);
    const stemParam = (params.get('stem') || '').trim();
    if (stemParam) {
        activeOcrStem = stemParam;
        selectedFile = null;
        if (ocrSourceBanner && ocrStemLabel) {
            ocrStemLabel.textContent = `${stemParam}.docx`;
            ocrSourceBanner.hidden = false;
        }
        if (params.get('from_ocr') === '1') {
            await runScan();
        }
    }
});
