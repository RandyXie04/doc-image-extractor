// @ts-check
/**
 * Proofreading Read-Only Dictionary Panel (`src/web/static/js/proofreading/dictionary_panel.js`)
 * ============================================================================================
 * Provides 300ms-debounced cross-category term search and seed directory rescan triggers.
 */

import { rescanDictionaries, searchTerms } from './api_client.js';

const ACTION_BADGE = {
    replace: '替換',
    flag_review: '人工覆核',
    replace_and_flag: '替換並覆核',
};

/**
 * @param {unknown} value
 * @returns {string}
 */
function esc(value) {
    if (window.toolbox && typeof window.toolbox.escape === 'function') {
        return window.toolbox.escape(value);
    }
    return String(value ?? '')
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;');
}

export class DictionaryPanelController {
    /**
     * @param {{ onCategoriesChanged?: () => Promise<void> }} [options]
     */
    constructor(options = {}) {
        this.onCategoriesChanged = options.onCategoriesChanged || null;
        this.searchForm = document.getElementById('prDictSearchForm');
        this.searchInput = /** @type {HTMLInputElement | null} */ (document.getElementById('prDictSearch'));
        this.categorySelect = /** @type {HTMLSelectElement | null} */ (document.getElementById('prDictCategoryFilter'));
        this.rescanBtn = /** @type {HTMLButtonElement | null} */ (document.getElementById('prRescanBtn'));
        this.countEl = document.getElementById('prDictCount');
        this.resultsEl = document.getElementById('prDictResults');

        /** @type {number | null} */
        this._debounceTimer = null;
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
    }

    /**
     * @param {Array<any>} categories
     */
    setCategories(categories) {
        if (!this.categorySelect) return;
        const currentVal = this.categorySelect.value;
        this.categorySelect.innerHTML = '<option value="">全部分類</option>';
        for (const cat of categories || []) {
            const opt = document.createElement('option');
            opt.value = cat.id;
            opt.textContent = `${cat.name} (${cat.term_count})`;
            this.categorySelect.appendChild(opt);
        }
        if (currentVal && categories.some((c) => c.id === currentVal)) {
            this.categorySelect.value = currentVal;
        }
    }

    async refreshSearch() {
        if (!this.resultsEl || !this.countEl) return;
        const q = (this.searchInput ? this.searchInput.value : '').trim();
        const categoryId = this.categorySelect ? this.categorySelect.value : '';

        try {
            const data = await searchTerms({ q, categoryId, limit: 50, offset: 0 });
            const items = data.items || [];
            this.countEl.textContent = q
                ? `符合「${q}」共 ${data.total} 筆（顯示前 ${items.length} 筆）`
                : `共 ${data.total} 筆詞條（顯示前 ${items.length} 筆）`;

            if (items.length === 0) {
                this.resultsEl.innerHTML = '<li class="hint">找不到符合條件的詞條。</li>';
                return;
            }

            this.resultsEl.innerHTML = items.map((item) => {
                const pairHtml = item.action_type === 'flag_review'
                    ? `${esc(item.source_term)} (覆核提醒)`
                    : `${esc(item.source_term)} → ${esc(item.target_term)}`;
                const noteHtml = item.note ? `<div class="pr-dict-note">${esc(item.note)}</div>` : '';
                return `
                    <li class="pr-dict-item">
                        <div class="pr-dict-item-top">
                            <span class="pr-dict-pair">${pairHtml}</span>
                            <span class="pr-badge">${esc(item.category_name)}</span>
                        </div>
                        <div class="pr-badges" style="margin-bottom: 0.2rem;">
                            <span class="pr-badge">${esc(ACTION_BADGE[item.action_type] || item.action_type)}</span>
                            <span class="pr-badge">比對鍵：${esc(item.normalized_key)}</span>
                        </div>
                        ${noteHtml}
                    </li>
                `;
            }).join('');
        } catch (err) {
            const msg = err instanceof Error ? err.message : String(err);
            this.countEl.textContent = `檢索失敗：${msg}`;
        }
    }

    async _handleRescan() {
        if (!this.rescanBtn) return;
        const original = this.rescanBtn.textContent || '掃描新分類種子';
        this.rescanBtn.disabled = true;
        this.rescanBtn.textContent = '掃描中…';
        try {
            const report = await rescanDictionaries();
            if (this.onCategoriesChanged) {
                await this.onCategoriesChanged();
            }
            await this.refreshSearch();
            const msg = report.imported_categories && report.imported_categories.length > 0
                ? `已匯入新分類：${report.imported_categories.join('、')}（共 ${report.imported_terms} 筆）`
                : '無新增字庫分類，既有分類保持不變。';
            if (window.toolbox && typeof window.toolbox.notify === 'function') {
                window.toolbox.notify(msg, 'success');
            }
        } catch (err) {
            const msg = err instanceof Error ? err.message : String(err);
            if (window.toolbox && typeof window.toolbox.notify === 'function') {
                window.toolbox.notify('掃描字庫種子失敗：' + msg, 'error');
            }
        } finally {
            this.rescanBtn.disabled = false;
            this.rescanBtn.textContent = original;
        }
    }
}
