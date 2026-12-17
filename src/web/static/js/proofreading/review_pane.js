// @ts-check
/**
 * Proofreading Review Pane (`src/web/static/js/proofreading/review_pane.js`)
 * =========================================================================
 * Renders matched glossary term stats, 3 status filter tabs (`需人工覆核 ▼` /
 * `一般自動替換` / `全部`), 50-item paginated `<details>` inspection, and
 * clean Word delivery.
 */

import { exportDocument, fetchOccurrences } from './api_client.js';

/** @type {Record<string, string>} */
const ACTION_LABEL = {
    replace: '自動替換',
    flag_review: '人工覆核提醒',
    replace_and_flag: '領域建議替換',
};

/** @type {Record<string, string>} */
const PART_LABEL = {
    body: '內文',
    footnote: '註腳',
    endnote: '尾註',
};

/**
 * @typedef {Window & typeof globalThis & {
 *   toolbox?: {
 *     escape?: (v: unknown) => string,
 *     notify?: (msg: string, kind?: string) => void,
 *     nativeSave?: (opts: any) => Promise<void>
 *   }
 * }} ProofreadingReviewWindow
 */

/**
 * @param {unknown} value
 * @returns {string}
 */
function esc(value) {
    const win = /** @type {ProofreadingReviewWindow} */ (window);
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
 * @param {string} message
 * @param {'info'|'success'|'warning'|'error'} [kind]
 */
function notify(message, kind = 'info') {
    const win = /** @type {ProofreadingReviewWindow} */ (window);
    if (win.toolbox && typeof win.toolbox.notify === 'function') {
        win.toolbox.notify(message, kind);
    }
}

export class ReviewPaneController {
    constructor() {
        this.reviewSection = /** @type {HTMLElement | null} */ (document.getElementById('prReviewSection'));
        this.sessionFileBadge = document.getElementById('prSessionFileBadge');
        this.statsBar = document.getElementById('prStatsBar');
        this.tabsEl = document.getElementById('prReviewTabs');
        this.filterInput = /** @type {HTMLInputElement | null} */ (document.getElementById('prReviewFilterInput'));
        this.selectAllBtn = document.getElementById('prSelectAllBtn');
        this.deselectAllBtn = document.getElementById('prDeselectAllBtn');
        this.writeFlagToggle = /** @type {HTMLInputElement | null} */ (document.getElementById('prWriteFlagToggle'));
        this.trackChangesToggle = /** @type {HTMLInputElement | null} */ (document.getElementById('prTrackChangesToggle'));
        this.emptyStateEl = document.getElementById('prReviewEmptyState');
        this.groupListEl = document.getElementById('prGroupList');
        this.deliverySummaryEl = document.getElementById('prDeliverySummary');
        this.exportBtn = /** @type {HTMLButtonElement | null} */ (document.getElementById('prExportBtn'));
        this.saveMountEl = document.getElementById('prSaveMount');

        /** @type {any | null} */
        this.scanData = null;
        /** @type {'review' | 'replace' | 'all'} */
        this.activeTab = 'review';
        /** @type {Set<string>} */
        this.excludedGroups = new Set();
        /** @type {Set<string>} */
        this.excludedOccurrences = new Set();
        /** @type {Map<string, { items: Array<any>, total: number, hasMore: boolean, loading: boolean }>} */
        this.occurrencePages = new Map();

        this._bindEvents();
    }

    _bindEvents() {
        if (this.filterInput) {
            this.filterInput.addEventListener('input', () => this.renderGroups());
        }
        if (this.selectAllBtn) {
            this.selectAllBtn.addEventListener('click', () => {
                this.excludedGroups.clear();
                this.excludedOccurrences.clear();
                this.renderGroups();
                this._updateDeliverySummary();
            });
        }
        if (this.deselectAllBtn) {
            this.deselectAllBtn.addEventListener('click', () => {
                if (!this.scanData) return;
                for (const g of this.scanData.groups || []) {
                    this.excludedGroups.add(g.group_key);
                }
                this.renderGroups();
                this._updateDeliverySummary();
            });
        }
        if (this.writeFlagToggle) {
            this.writeFlagToggle.addEventListener('change', () => this._updateDeliverySummary());
        }
        if (this.trackChangesToggle) {
            this.trackChangesToggle.addEventListener('change', () => this._updateDeliverySummary());
        }
        if (this.exportBtn) {
            this.exportBtn.addEventListener('click', () => this.handleExport());
        }
    }

    /**
     * @returns {{ excludedGroups: string[], excludedOccurrences: string[] }}
     */
    getExcludedState() {
        return {
            excludedGroups: Array.from(this.excludedGroups),
            excludedOccurrences: Array.from(this.excludedOccurrences),
        };
    }

    /**
     * @param {any} scanData
     * @param {{ excludedGroups?: string[], excludedOccurrences?: string[] } | null} [preservedExclusions]
     */
    setScanResult(scanData, preservedExclusions = null) {
        this.scanData = scanData;
        this.excludedGroups.clear();
        this.excludedOccurrences.clear();
        this.occurrencePages.clear();

        if (this.filterInput) this.filterInput.value = '';
        if (this.saveMountEl) this.saveMountEl.innerHTML = '';

        const groups = scanData.groups || [];
        const prevGroupSet = new Set(preservedExclusions?.excludedGroups || []);
        const prevOccSet = new Set(preservedExclusions?.excludedOccurrences || []);
        let reviewCount = 0;
        for (const g of groups) {
            if (g.action_type !== 'replace') {
                reviewCount += 1;
            }
            if (preservedExclusions) {
                if (prevGroupSet.has(g.group_key)) {
                    this.excludedGroups.add(g.group_key);
                }
            } else if (g.action_type === 'replace_and_flag') {
                // Opt-in per book domain so technical/domain terms are not force-rewritten
                this.excludedGroups.add(g.group_key);
            }
        }
        for (const coordId of prevOccSet) {
            this.excludedOccurrences.add(coordId);
        }
        this.activeTab = reviewCount > 0 ? 'review' : 'replace';

        if (this.reviewSection) this.reviewSection.hidden = false;
        if (this.sessionFileBadge) this.sessionFileBadge.textContent = scanData.filename || 'document.docx';

        this._renderStats();
        this._renderTabs();
        this.renderGroups();
        this._updateDeliverySummary();
    }

    _renderStats() {
        if (!this.statsBar || !this.scanData) return;
        const groups = /** @type {Array<any>} */ (this.scanData.groups || []);
        const reviewCount = groups.filter((/** @type {any} */ g) => g.action_type !== 'replace').length;
        const replaceCount = groups.length - reviewCount;

        this.statsBar.innerHTML = `
            <span class="pr-stat-pill">命中詞條：<strong>${Number(this.scanData.total_groups || 0)}</strong> 組（共 ${Number(this.scanData.total_occurrences || 0)} 處）</span>
            <span class="pr-stat-pill">一般自動替換：<strong>${replaceCount}</strong> 組</span>
            <span class="pr-stat-pill">需人工覆核 ▼：<strong>${reviewCount}</strong> 組</span>
        `;
    }

    _renderTabs() {
        const tabsEl = this.tabsEl;
        if (!tabsEl || !this.scanData) return;
        const groups = /** @type {Array<any>} */ (this.scanData.groups || []);
        const reviewCount = groups.filter((/** @type {any} */ g) => g.action_type !== 'replace').length;
        const replaceCount = groups.length - reviewCount;

        /** @type {Array<{ id: 'review' | 'replace' | 'all', label: string }>} */
        const defs = [
            { id: 'review', label: `需人工覆核 ▼ (${reviewCount})` },
            { id: 'replace', label: `一般自動替換 (${replaceCount})` },
            { id: 'all', label: `全部 (${groups.length})` },
        ];

        tabsEl.innerHTML = '';
        defs.forEach((def) => {
            const btn = document.createElement('button');
            btn.type = 'button';
            btn.className = 'pr-tab';
            btn.setAttribute('role', 'tab');
            btn.setAttribute('aria-selected', this.activeTab === def.id ? 'true' : 'false');
            btn.textContent = def.label;
            btn.addEventListener('click', () => {
                this.activeTab = def.id;
                this._renderTabs();
                this.renderGroups();
            });
            tabsEl.appendChild(btn);
        });
    }

    _updateDeliverySummary() {
        if (!this.deliverySummaryEl || !this.scanData) return;
        const groups = this.scanData.groups || [];
        const writeFlag = Boolean(this.writeFlagToggle && this.writeFlagToggle.checked);
        const trackChanges = Boolean(this.trackChangesToggle && this.trackChangesToggle.checked);
        let activeGroups = 0;
        for (const g of groups) {
            if (this.excludedGroups.has(g.group_key)) continue;
            if (g.action_type === 'flag_review' && !writeFlag) continue;
            activeGroups += 1;
        }
        const modeNote = trackChanges ? '已啟用 Word 追蹤修訂' : '含原版面格式';
        this.deliverySummaryEl.textContent = `將套用 ${activeGroups} 組詞條規則產出校對後 Word（${modeNote}）`;
    }

    renderGroups() {
        const groupListEl = this.groupListEl;
        if (!groupListEl || !this.scanData) return;
        const allGroups = /** @type {Array<any>} */ (this.scanData.groups || []);
        const filterText = (this.filterInput ? this.filterInput.value : '').trim().toLowerCase();

        const byTab = allGroups.filter((/** @type {any} */ g) => {
            if (this.activeTab === 'review') return g.action_type !== 'replace';
            if (this.activeTab === 'replace') return g.action_type === 'replace';
            return true;
        });

        const filtered = filterText
            ? byTab.filter((/** @type {any} */ g) =>
                String(g.group_key).toLowerCase().includes(filterText)
                || String(g.target_term).toLowerCase().includes(filterText)
                || String(g.category_name).toLowerCase().includes(filterText)
            )
            : byTab;

        if (this.emptyStateEl) {
            this.emptyStateEl.hidden = allGroups.length > 0;
        }

        if (filtered.length === 0) {
            groupListEl.innerHTML = allGroups.length > 0
                ? '<div class="hint">此分類頁籤或篩選關鍵字目前無符合的命中詞條。</div>'
                : '';
            return;
        }

        groupListEl.innerHTML = '';
        filtered.forEach((/** @type {any} */ group, /** @type {number} */ idx) => {
            const card = document.createElement('article');
            const isExcluded = this.excludedGroups.has(group.group_key);
            card.className = 'pr-group-card' + (isExcluded ? ' is-excluded' : '');

            const actionKey = String(group.action_type || '');
            const actionLabel = ACTION_LABEL[actionKey] || actionKey;
            const head = document.createElement('div');
            head.className = 'pr-group-head';

            const checkboxId = `pr-group-chk-${idx}`;
            const labelEl = document.createElement('label');
            labelEl.className = 'pr-group-label';
            labelEl.setAttribute('for', checkboxId);

            const chk = document.createElement('input');
            chk.type = 'checkbox';
            chk.id = checkboxId;
            chk.checked = !isExcluded;
            chk.addEventListener('change', () => {
                if (chk.checked) {
                    this.excludedGroups.delete(group.group_key);
                    card.classList.remove('is-excluded');
                } else {
                    this.excludedGroups.add(group.group_key);
                    card.classList.add('is-excluded');
                }
                this._updateDeliverySummary();
            });

            const textSpan = document.createElement('span');
            if (group.action_type === 'flag_review') {
                textSpan.innerHTML = `${esc(group.source_display)} <span class="pr-term-arrow">(複核原詞)</span>`;
            } else {
                textSpan.innerHTML = `${esc(group.source_display)} <span class="pr-term-arrow">→</span> <span class="pr-term-target">${esc(group.target_term)}</span>`;
            }

            labelEl.appendChild(chk);
            labelEl.appendChild(textSpan);

            const badges = document.createElement('div');
            badges.className = 'pr-badges';
            badges.innerHTML = `
                <span class="pr-badge">${esc(group.category_name)}</span>
                <span class="pr-badge ${group.action_type !== 'replace' ? 'pr-badge-flag' : ''}">${esc(actionLabel)}</span>
                <span class="pr-badge pr-badge-count">${Number(group.count)} 處</span>
            `;

            head.appendChild(labelEl);
            head.appendChild(badges);
            card.appendChild(head);

            const details = document.createElement('details');
            details.className = 'pr-details';
            const summary = document.createElement('summary');
            summary.textContent = `檢視 ${Number(group.count)} 處出現前後文與單處排除`;
            const bodyContainer = document.createElement('div');

            details.appendChild(summary);
            details.appendChild(bodyContainer);
            details.addEventListener('toggle', () => {
                if (details.open) {
                    this._ensureOccurrencesLoaded(group.group_key, bodyContainer);
                }
            });

            card.appendChild(details);
            groupListEl.appendChild(card);
        });
    }

    /**
     * @param {string} groupKey
     * @param {HTMLElement} container
     */
    async _ensureOccurrencesLoaded(groupKey, container) {
        if (!this.scanData) return;
        const existing = this.occurrencePages.get(groupKey);
        if (existing) {
            this._renderOccurrencesContainer(groupKey, existing, container);
            return;
        }
        await this._loadNextOccurrencePage(groupKey, container);
    }

    /**
     * @param {string} groupKey
     * @param {HTMLElement} container
     */
    async _loadNextOccurrencePage(groupKey, container) {
        if (!this.scanData) return;
        const prev = this.occurrencePages.get(groupKey) || { items: [], total: 0, hasMore: true, loading: false };
        if (prev.loading) return;
        prev.loading = true;
        this.occurrencePages.set(groupKey, prev);

        if (prev.items.length === 0) {
            container.innerHTML = '<div class="hint" style="padding: 0.4rem 0;">載入前後文中…</div>';
        }

        try {
            const page = await fetchOccurrences({
                sessionId: this.scanData.session_id,
                groupKey,
                offset: prev.items.length,
                limit: 50,
            });
            const nextState = {
                items: prev.items.concat(page.items || []),
                total: Number(page.total || 0),
                hasMore: Boolean(page.has_more),
                loading: false,
            };
            this.occurrencePages.set(groupKey, nextState);
            this._renderOccurrencesContainer(groupKey, nextState, container);
        } catch (err) {
            prev.loading = false;
            const msg = err instanceof Error ? err.message : String(err);
            container.innerHTML = `<div class="hint">${esc(msg)}</div>`;
        }
    }

    /**
     * @param {string} groupKey
     * @param {{ items: Array<any>, total: number, hasMore: boolean }} pageState
     * @param {HTMLElement} container
     */
    _renderOccurrencesContainer(groupKey, pageState, container) {
        container.innerHTML = '';
        const list = document.createElement('ul');
        list.className = 'pr-occ-list';

        pageState.items.forEach((occ) => {
            const li = document.createElement('li');
            li.className = 'pr-occ-item';

            const label = document.createElement('label');
            const chk = document.createElement('input');
            chk.type = 'checkbox';
            chk.checked = !this.excludedOccurrences.has(occ.coord_id);
            chk.addEventListener('change', () => {
                if (chk.checked) {
                    this.excludedOccurrences.delete(occ.coord_id);
                } else {
                    this.excludedOccurrences.add(occ.coord_id);
                }
            });

            const partKey = String(occ.part || '');
            const partText = PART_LABEL[partKey] || partKey;
            const span = document.createElement('span');
            span.innerHTML = `
                <span class="pr-occ-meta">${esc(partText)} #${Number(occ.para_idx) + 1}</span>
                <span>${esc(occ.context_before)}<mark class="pr-occ-match">${esc(occ.matched_text)}</mark>${esc(occ.context_after)}</span>
            `;

            label.appendChild(chk);
            label.appendChild(span);
            li.appendChild(label);
            list.appendChild(li);
        });

        container.appendChild(list);

        if (pageState.hasMore) {
            const wrap = document.createElement('div');
            wrap.className = 'pr-load-more-wrap';
            const btn = document.createElement('button');
            btn.type = 'button';
            btn.className = 'btn btn-secondary btn-sm';
            btn.textContent = `載入更多（已顯示 ${pageState.items.length} / ${pageState.total} 處）`;
            btn.addEventListener('click', () => this._loadNextOccurrencePage(groupKey, container));
            wrap.appendChild(btn);
            container.appendChild(wrap);
        }
    }

    async handleExport() {
        if (!this.scanData || !this.exportBtn) return;
        const originalText = this.exportBtn.textContent || '下載校對後 Word';
        const enableTrackChanges = Boolean(this.trackChangesToggle && this.trackChangesToggle.checked);
        this.exportBtn.disabled = true;
        this.exportBtn.textContent = enableTrackChanges ? '產生追蹤修訂 Word 中…' : '產生乾淨版 Word 中…';

        try {
            const result = await exportDocument({
                session_id: this.scanData.session_id,
                excluded_group_keys: Array.from(this.excludedGroups),
                excluded_occurrence_ids: Array.from(this.excludedOccurrences),
                conflict_resolutions: {},
                write_flag_marker: Boolean(this.writeFlagToggle && this.writeFlagToggle.checked),
                enable_track_changes: enableTrackChanges,
            });

            this.exportBtn.textContent = originalText;
            this.exportBtn.disabled = false;

            const win = /** @type {ProofreadingReviewWindow} */ (window);
            if (win.toolbox && typeof win.toolbox.nativeSave === 'function') {
                await win.toolbox.nativeSave({
                    sourcePath: result.source_path,
                    filename: result.filename,
                    button: this.exportBtn,
                    fallbackUrl: result.download_url,
                    mountEl: this.saveMountEl,
                    label: '校對後 Word (.docx)',
                });
            } else {
                window.location.href = result.download_url;
            }
            const trackNote = result.track_changes_enabled ? '（已寫入 Word 追蹤修訂）' : '';
            notify(`校對完成：共套用 ${result.applied_count} 處變更${trackNote}。`, 'success');
        } catch (err) {
            this.exportBtn.textContent = originalText;
            this.exportBtn.disabled = false;
            const msg = err instanceof Error ? err.message : String(err);
            notify(msg, 'error');
        }
    }
}
