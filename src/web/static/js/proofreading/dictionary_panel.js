// @ts-check
/**
 * Proofreading Dictionary CRUD, Real-Time Dedup & Backup Panel
 * (`src/web/static/js/proofreading/dictionary_panel.js`)
 * ============================================================
 * Provides 300ms-debounced cross-category duplicate checking, online term CRUD,
 * native `<dialog>` delete confirmation, one-click manuscript rescan handoff,
 * and non-blocking CSV backup status / retry controls.
 */

import {
    checkTermDuplicate,
    createTerm,
    deleteTerm,
    fetchBackupStatus,
    rescanDictionaries,
    searchTerms,
    syncBackups,
    updateTerm,
} from './api_client.js';

/** @type {Record<string, string>} */
const ACTION_BADGE = {
    replace: '替換',
    flag_review: '人工覆核',
    replace_and_flag: '替換並覆核',
};

/**
 * @typedef {Window & typeof globalThis & {
 *   toolbox?: { escape?: (v: unknown) => string, notify?: (msg: string, kind?: string) => void }
 * }} ProofreadingWindow
 */

/**
 * @param {unknown} value
 * @returns {string}
 */
function esc(value) {
    const win = /** @type {ProofreadingWindow} */ (window);
    if (win.toolbox && typeof win.toolbox.escape === 'function') {
        return win.toolbox.escape(value);
    }
    return String(value ?? '')
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;');
}

/**
 * @param {string} msg
 * @param {'info'|'success'|'warning'|'error'} [kind]
 */
function notify(msg, kind = 'info') {
    const win = /** @type {ProofreadingWindow} */ (window);
    if (win.toolbox && typeof win.toolbox.notify === 'function') {
        win.toolbox.notify(msg, kind);
    }
}

export class DictionaryPanelController {
    /**
     * @param {{
     *   onCategoriesChanged?: () => Promise<void>,
     *   onTermMutated?: (opts: { rescan: boolean }) => Promise<void>,
     * }} [options]
     */
    constructor(options = {}) {
        this.onCategoriesChanged = options.onCategoriesChanged || null;
        this.onTermMutated = options.onTermMutated || null;

        // Search & seed rescan
        this.searchForm = document.getElementById('prDictSearchForm');
        this.searchInput = /** @type {HTMLInputElement | null} */ (document.getElementById('prDictSearch'));
        this.categorySelect = /** @type {HTMLSelectElement | null} */ (document.getElementById('prDictCategoryFilter'));
        this.rescanBtn = /** @type {HTMLButtonElement | null} */ (document.getElementById('prRescanBtn'));
        this.countEl = document.getElementById('prDictCount');
        this.resultsEl = document.getElementById('prDictResults');
        this.conflictBoxEl = document.getElementById('prImportConflictBox');

        // Backup status
        this.backupStatusBar = document.getElementById('prBackupStatusBar');
        this.backupStatusText = document.getElementById('prBackupStatusText');
        this.backupSyncBtn = /** @type {HTMLButtonElement | null} */ (document.getElementById('prBackupSyncBtn'));

        // CRUD form & real-time dedup
        this.termForm = /** @type {HTMLFormElement | null} */ (document.getElementById('prTermForm'));
        this.termFormLegend = document.getElementById('prTermFormLegend');
        this.termCategorySelect = /** @type {HTMLSelectElement | null} */ (document.getElementById('prTermCategory'));
        this.termActionSelect = /** @type {HTMLSelectElement | null} */ (document.getElementById('prTermAction'));
        this.termSourceInput = /** @type {HTMLInputElement | null} */ (document.getElementById('prTermSource'));
        this.termTargetInput = /** @type {HTMLInputElement | null} */ (document.getElementById('prTermTarget'));
        this.termNoteInput = /** @type {HTMLInputElement | null} */ (document.getElementById('prTermNote'));
        this.dupHintBox = document.getElementById('prDupHintBox');
        this.crossWarnBox = document.getElementById('prCrossWarnBox');
        this.termSaveBtn = /** @type {HTMLButtonElement | null} */ (document.getElementById('prTermSaveBtn'));
        this.termSaveRescanBtn = /** @type {HTMLButtonElement | null} */ (document.getElementById('prTermSaveRescanBtn'));
        this.termCancelEditBtn = /** @type {HTMLButtonElement | null} */ (document.getElementById('prTermCancelEditBtn'));

        // Native delete confirmation <dialog>
        this.deleteDialog = /** @type {HTMLDialogElement | null} */ (document.getElementById('prDeleteDialog'));
        this.deleteDialogBody = document.getElementById('prDeleteDialogBody');
        this.deleteCancelBtn = /** @type {HTMLButtonElement | null} */ (document.getElementById('prDeleteCancelBtn'));
        this.deleteConfirmBtn = /** @type {HTMLButtonElement | null} */ (document.getElementById('prDeleteConfirmBtn'));

        /** @type {number | null} */
        this._debounceTimer = null;
        /** @type {number | null} */
        this._dupTimer = null;
        /** @type {number | null} */
        this._editingTermId = null;
        /** @type {any | null} */
        this._pendingDeleteTerm = null;
        /** @type {Array<any>} */
        this._latestItems = [];

        this._bindEvents();
    }

    _bindEvents() {
        if (this.searchForm) {
            this.searchForm.addEventListener('submit', (e) => {
                e.preventDefault();
                this.refreshSearch();
            });
        }
        if (this.searchInput) {
            this.searchInput.addEventListener('input', () => {
                if (this._debounceTimer !== null) {
                    window.clearTimeout(this._debounceTimer);
                }
                this._debounceTimer = window.setTimeout(() => this.refreshSearch(), 300);
            });
        }
        if (this.categorySelect) {
            this.categorySelect.addEventListener('change', () => this.refreshSearch());
        }
        if (this.rescanBtn) {
            this.rescanBtn.addEventListener('click', () => this._handleRescan());
        }
        if (this.backupSyncBtn) {
            this.backupSyncBtn.addEventListener('click', () => this._handleSyncBackups());
        }
        if (this.termSourceInput) {
            this.termSourceInput.addEventListener('input', () => {
                if (this._dupTimer !== null) {
                    window.clearTimeout(this._dupTimer);
                }
                this._dupTimer = window.setTimeout(() => this._runDuplicateCheck(), 300);
            });
        }
        if (this.termCategorySelect) {
            this.termCategorySelect.addEventListener('change', () => this._runDuplicateCheck());
        }
        if (this.termForm) {
            this.termForm.addEventListener('submit', (e) => {
                e.preventDefault();
                this._handleSaveTerm(false);
            });
        }
        if (this.termSaveRescanBtn) {
            this.termSaveRescanBtn.addEventListener('click', () => this._handleSaveTerm(true));
        }
        if (this.termCancelEditBtn) {
            this.termCancelEditBtn.addEventListener('click', () => this.resetForm());
        }
        if (this.deleteCancelBtn && this.deleteDialog) {
            this.deleteCancelBtn.addEventListener('click', () => {
                this._pendingDeleteTerm = null;
                this.deleteDialog?.close();
            });
        }
        if (this.deleteConfirmBtn) {
            this.deleteConfirmBtn.addEventListener('click', () => this._confirmDelete());
        }
    }

    /**
     * @param {Array<any>} categories
     */
    setCategories(categories) {
        const list = categories || [];
        if (this.categorySelect) {
            const currentVal = this.categorySelect.value;
            this.categorySelect.innerHTML = '<option value="">全部分類</option>';
            for (const cat of list) {
                const opt = document.createElement('option');
                opt.value = cat.id;
                opt.textContent = `${cat.name} (${cat.term_count})`;
                this.categorySelect.appendChild(opt);
            }
            if (currentVal && list.some((c) => c.id === currentVal)) {
                this.categorySelect.value = currentVal;
            }
        }
        if (this.termCategorySelect) {
            const prevCat = this.termCategorySelect.value;
            this.termCategorySelect.innerHTML = '';
            if (list.length === 0) {
                const opt = document.createElement('option');
                opt.value = '';
                opt.textContent = '尚無可用分類';
                this.termCategorySelect.appendChild(opt);
            } else {
                for (const cat of list) {
                    const opt = document.createElement('option');
                    opt.value = cat.id;
                    opt.textContent = cat.name;
                    this.termCategorySelect.appendChild(opt);
                }
                if (prevCat && list.some((c) => c.id === prevCat)) {
                    this.termCategorySelect.value = prevCat;
                }
            }
        }
    }

    /**
     * @param {any} term
     */
    loadTermForEdit(term) {
        this._editingTermId = Number(term.id);
        if (this.termFormLegend) {
            this.termFormLegend.textContent = `編輯詞條 #${this._editingTermId}`;
        }
        if (this.termCategorySelect) this.termCategorySelect.value = String(term.category_id);
        if (this.termActionSelect) this.termActionSelect.value = String(term.action_type);
        if (this.termSourceInput) this.termSourceInput.value = String(term.source_term);
        if (this.termTargetInput) this.termTargetInput.value = String(term.target_term);
        if (this.termNoteInput) this.termNoteInput.value = String(term.note || '');
        if (this.termSaveBtn) this.termSaveBtn.textContent = '更新詞條';
        if (this.termCancelEditBtn) this.termCancelEditBtn.hidden = false;
        this._runDuplicateCheck();
        this.termTargetInput?.focus();
    }

    resetForm() {
        this._editingTermId = null;
        if (this.termFormLegend) this.termFormLegend.textContent = '新增社內字庫詞條';
        if (this.termActionSelect) this.termActionSelect.value = 'replace';
        if (this.termSourceInput) this.termSourceInput.value = '';
        if (this.termTargetInput) this.termTargetInput.value = '';
        if (this.termNoteInput) this.termNoteInput.value = '';
        if (this.termSaveBtn) this.termSaveBtn.textContent = '儲存詞條';
        if (this.termCancelEditBtn) this.termCancelEditBtn.hidden = true;
        if (this.dupHintBox) {
            this.dupHintBox.hidden = true;
            this.dupHintBox.innerHTML = '';
        }
    }

    async _runDuplicateCheck() {
        if (!this.dupHintBox || !this.termSourceInput) return;
        const q = this.termSourceInput.value.trim();
        if (!q) {
            this.dupHintBox.hidden = true;
            this.dupHintBox.innerHTML = '';
            return;
        }
        try {
            const res = await checkTermDuplicate({ q, excludeTermId: this._editingTermId });
            const matches = res.matches || [];
            if (matches.length === 0) {
                this.dupHintBox.hidden = true;
                this.dupHintBox.innerHTML = '';
                return;
            }
            const selectedCatId = this.termCategorySelect ? this.termCategorySelect.value : '';
            this.dupHintBox.innerHTML = `<strong>偵測到相似／重複詞條（正規化比對鍵：<code>${esc(res.normalized_key)}</code>）：</strong>`;
            const list = document.createElement('ul');
            list.className = 'pr-dup-list';
            for (const m of matches) {
                const li = document.createElement('li');
                li.className = 'pr-dup-row';
                const sameCat = selectedCatId && String(m.category_id) === String(selectedCatId);
                const statusTag = sameCat ? '同分類重複（儲存將阻擋）' : '跨分類提醒（儲存將警示並保留覆蓋）';
                const info = document.createElement('span');
                info.innerHTML = `<code>${esc(m.source_term)}</code> → <strong>${esc(m.target_term)}</strong>（${esc(m.category_name)}・${esc(statusTag)}）`;
                const loadBtn = document.createElement('button');
                loadBtn.type = 'button';
                loadBtn.className = 'btn btn-secondary btn-sm';
                loadBtn.textContent = '載入既有詞條編輯';
                loadBtn.addEventListener('click', () => this.loadTermForEdit(m));
                li.appendChild(info);
                li.appendChild(loadBtn);
                list.appendChild(li);
            }
            this.dupHintBox.appendChild(list);
            this.dupHintBox.hidden = false;
        } catch {
            // Keep UI non-intrusive on transient lookup errors
        }
    }

    /**
     * @param {Array<any>} warnings
     */
    _renderCrossWarnings(warnings) {
        if (!this.crossWarnBox) return;
        if (!warnings || warnings.length === 0) {
            this.crossWarnBox.hidden = true;
            this.crossWarnBox.innerHTML = '';
            return;
        }
        const itemsHtml = warnings.map((w) => (
            `<li>「${esc(w.category_name)}」已有 <code>${esc(w.source_term)}</code> → ${esc(w.target_term)}（若同時勾選，高優先專項分類將覆蓋統一用字表）</li>`
        )).join('');
        this.crossWarnBox.innerHTML = `<strong>跨字庫提醒（已儲存）：</strong><ul>${itemsHtml}</ul>`;
        this.crossWarnBox.hidden = false;
    }

    /**
     * @param {boolean} rescan
     */
    async _handleSaveTerm(rescan) {
        const categoryId = this.termCategorySelect ? this.termCategorySelect.value.trim() : '';
        const actionType = this.termActionSelect ? this.termActionSelect.value : 'replace';
        const sourceTerm = this.termSourceInput ? this.termSourceInput.value.trim() : '';
        const targetTerm = this.termTargetInput ? this.termTargetInput.value.trim() : '';
        const note = this.termNoteInput ? this.termNoteInput.value.trim() : '';

        if (!categoryId) {
            notify('請先選擇所屬字庫分類。', 'warning');
            return;
        }
        if (!sourceTerm || !targetTerm) {
            notify('待修正字詞與社內標準用字不可為空白。', 'warning');
            return;
        }

        if (this.termSaveBtn) this.termSaveBtn.disabled = true;
        if (this.termSaveRescanBtn) this.termSaveRescanBtn.disabled = true;

        try {
            const payload = {
                category_id: categoryId,
                source_term: sourceTerm,
                target_term: targetTerm,
                action_type: actionType,
                note,
            };
            const wasEdit = this._editingTermId !== null;
            const result = wasEdit
                ? await updateTerm(Number(this._editingTermId), payload)
                : await createTerm(payload);

            this._renderCrossWarnings(result.cross_category_warnings || []);
            this.resetForm();

            if (this.onTermMutated) {
                await this.onTermMutated({ rescan });
            } else {
                if (this.onCategoriesChanged) await this.onCategoriesChanged();
                await this.refreshSearch();
            }
            await this.refreshBackupStatus();

            const verb = wasEdit ? '已更新詞條' : '已新增詞條';
            const warnCount = (result.cross_category_warnings || []).length;
            const warnSuffix = warnCount > 0 ? `（含 ${warnCount} 筆跨分類提醒）` : '';
            notify(`${verb}：${result.term.source_term} → ${result.term.target_term}${warnSuffix}`, warnCount > 0 ? 'warning' : 'success');
        } catch (err) {
            const msg = err instanceof Error ? err.message : String(err);
            notify(msg, 'error');
        } finally {
            if (this.termSaveBtn) this.termSaveBtn.disabled = false;
            if (this.termSaveRescanBtn) this.termSaveRescanBtn.disabled = false;
        }
    }

    /**
     * @param {any} term
     */
    _openDeleteDialog(term) {
        this._pendingDeleteTerm = term;
        if (this.deleteDialogBody) {
            this.deleteDialogBody.textContent = `確定要從「${term.category_name}」刪除詞條「${term.source_term} → ${term.target_term}」嗎？此動作無法復原。`;
        }
        if (this.deleteDialog && typeof this.deleteDialog.showModal === 'function') {
            this.deleteDialog.showModal();
        } else {
            this._confirmDelete();
        }
    }

    async _confirmDelete() {
        const term = this._pendingDeleteTerm;
        if (!term) return;
        if (this.deleteConfirmBtn) this.deleteConfirmBtn.disabled = true;
        try {
            await deleteTerm(Number(term.id));
            if (this._editingTermId === Number(term.id)) {
                this.resetForm();
            }
            this.deleteDialog?.close();
            this._pendingDeleteTerm = null;

            if (this.onTermMutated) {
                await this.onTermMutated({ rescan: false });
            } else {
                if (this.onCategoriesChanged) await this.onCategoriesChanged();
                await this.refreshSearch();
            }
            await this.refreshBackupStatus();
            notify(`已刪除詞條：${term.source_term}`, 'success');
        } catch (err) {
            const msg = err instanceof Error ? err.message : String(err);
            notify('刪除詞條失敗：' + msg, 'error');
        } finally {
            if (this.deleteConfirmBtn) this.deleteConfirmBtn.disabled = false;
        }
    }

    async refreshBackupStatus() {
        if (!this.backupStatusText || !this.backupStatusBar) return;
        try {
            const st = await fetchBackupStatus();
            const modeLabel = st.nas_configured ? 'NAS 單向備份已連線設定' : '本機安全降級備份中（NAS 尚未設定）';
            const pendingCount = (st.pending_categories || []).length;
            this.backupStatusBar.classList.toggle('is-pending', pendingCount > 0);
            if (pendingCount > 0) {
                this.backupStatusText.textContent = `${modeLabel}・待補備份 ${pendingCount} 個分類`;
            } else {
                this.backupStatusText.textContent = `${modeLabel}・已同步`;
            }
        } catch {
            this.backupStatusText.textContent = '無法取得備份狀態';
        }
    }

    async _handleSyncBackups() {
        if (!this.backupSyncBtn) return;
        const original = this.backupSyncBtn.textContent || '立即補齊備份';
        this.backupSyncBtn.disabled = true;
        this.backupSyncBtn.textContent = '備份同步中…';
        try {
            const st = await syncBackups(true);
            await this.refreshBackupStatus();
            const pendingCount = (st.pending_categories || []).length;
            if (pendingCount > 0) {
                notify(`尚有 ${pendingCount} 個分類待補備份（請確認 NAS 路徑或關閉開啟中的 CSV 檔案）。`, 'warning');
            } else {
                notify('已完成全部字庫分類 UTF-8-BOM CSV 備份同步。', 'success');
            }
        } catch (err) {
            const msg = err instanceof Error ? err.message : String(err);
            notify('備份同步失敗：' + msg, 'error');
        } finally {
            this.backupSyncBtn.disabled = false;
            this.backupSyncBtn.textContent = original;
        }
    }

    async refreshSearch() {
        if (!this.resultsEl || !this.countEl) return;
        const q = (this.searchInput ? this.searchInput.value : '').trim();
        const categoryId = this.categorySelect ? this.categorySelect.value : '';

        try {
            const data = await searchTerms({ q, categoryId, limit: 50, offset: 0 });
            const items = data.items || [];
            this._latestItems = items;
            this.countEl.textContent = q
                ? `符合「${q}」共 ${data.total} 筆（顯示前 ${items.length} 筆）`
                : `共 ${data.total} 筆詞條（顯示前 ${items.length} 筆）`;

            if (items.length === 0) {
                this.resultsEl.innerHTML = '<li class="hint">找不到符合條件的詞條。</li>';
                return;
            }

            this.resultsEl.innerHTML = '';
            for (const item of items) {
                const li = document.createElement('li');
                li.className = 'pr-dict-item';
                const pairText = item.action_type === 'flag_review'
                    ? `${esc(item.source_term)} (覆核提醒)`
                    : `${esc(item.source_term)} → ${esc(item.target_term)}`;
                const noteHtml = item.note ? `<div class="pr-dict-note">${esc(item.note)}</div>` : '';
                /** @type {string} */
                const actionKey = String(item.action_type || '');
                const actionLabel = ACTION_BADGE[actionKey] || actionKey;
                li.innerHTML = `
                    <div class="pr-dict-item-top">
                        <span class="pr-dict-pair">${pairText}</span>
                        <span class="pr-badge">${esc(item.category_name)}</span>
                    </div>
                    <div class="pr-badges" style="margin-bottom: 0.2rem;">
                        <span class="pr-badge">${esc(actionLabel)}</span>
                        <span class="pr-badge">比對鍵：${esc(item.normalized_key)}</span>
                    </div>
                    ${noteHtml}
                `;
                const actions = document.createElement('div');
                actions.className = 'pr-dict-item-actions';

                const editBtn = document.createElement('button');
                editBtn.type = 'button';
                editBtn.className = 'btn btn-secondary btn-sm';
                editBtn.textContent = '編輯';
                editBtn.setAttribute('aria-label', `編輯詞條 ${item.source_term}`);
                editBtn.addEventListener('click', () => this.loadTermForEdit(item));

                const delBtn = document.createElement('button');
                delBtn.type = 'button';
                delBtn.className = 'btn btn-secondary btn-sm';
                delBtn.textContent = '刪除';
                delBtn.setAttribute('aria-label', `刪除詞條 ${item.source_term}`);
                delBtn.addEventListener('click', () => this._openDeleteDialog(item));

                actions.appendChild(editBtn);
                actions.appendChild(delBtn);
                li.appendChild(actions);
                this.resultsEl.appendChild(li);
            }
        } catch (err) {
            const msg = err instanceof Error ? err.message : String(err);
            this.countEl.textContent = `檢索失敗：${msg}`;
        }
    }

    /**
     * @param {number} conflictCount
     * @param {Array<any>} conflicts
     */
    _renderImportConflicts(conflictCount, conflicts) {
        if (!this.conflictBoxEl) return;
        if (!conflictCount || !Array.isArray(conflicts) || conflicts.length === 0) {
            this.conflictBoxEl.hidden = true;
            this.conflictBoxEl.innerHTML = '';
            return;
        }
        const preview = conflicts.slice(0, 10).map((c) => (
            `<li><code>${esc(c.source_term)}</code>（欲匯入「${esc(c.incoming_category)}」→ ${esc(c.incoming_target)}）與既有「${esc(c.existing_category)} → ${esc(c.existing_target)}」衝突，已略過匯入</li>`
        )).join('');
        const extra = conflictCount > 10 ? `<div class="pr-dict-note">僅顯示前 10 筆，共略過 ${conflictCount} 筆衝突詞條。</div>` : '';
        this.conflictBoxEl.innerHTML = `<strong>偵測到 ${conflictCount} 筆跨字庫衝突（已自動攔截）：</strong><ul>${preview}</ul>${extra}`;
        this.conflictBoxEl.hidden = false;
    }

    async _handleRescan() {
        if (!this.rescanBtn) return;
        const original = this.rescanBtn.textContent || '掃描新分類種子';
        this.rescanBtn.disabled = true;
        this.rescanBtn.textContent = '掃描中…';
        try {
            const report = await rescanDictionaries();
            this._renderImportConflicts(Number(report.conflict_count || 0), report.conflicts || []);
            if (this.onCategoriesChanged) {
                await this.onCategoriesChanged();
            }
            await this.refreshSearch();
            await this.refreshBackupStatus();
            const baseMsg = report.imported_categories && report.imported_categories.length > 0
                ? `已匯入新分類：${report.imported_categories.join('、')}（共 ${report.imported_terms} 筆）`
                : '無新增字庫分類，既有分類保持不變。';
            const msg = report.conflict_count > 0
                ? `${baseMsg}（另攔截 ${report.conflict_count} 筆跨字庫衝突）`
                : baseMsg;
            notify(msg, report.conflict_count > 0 ? 'warning' : 'success');
        } catch (err) {
            const msg = err instanceof Error ? err.message : String(err);
            notify('掃描字庫種子失敗：' + msg, 'error');
        } finally {
            this.rescanBtn.disabled = false;
            this.rescanBtn.textContent = original;
        }
    }
}
