// @ts-check
/**
 * Proofreading Workbench API Client (`src/web/static/js/proofreading/api_client.js`)
 * =================================================================================
 * Thin fetch wrapper around `/api/proofreading/*` strict JSON & multipart endpoints.
 */

/**
 * @param {Response} res
 * @returns {Promise<any>}
 */
async function parseJsonResponse(res) {
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
        const msg = (data && typeof data.detail === 'string' && data.detail)
            ? data.detail
            : `伺服器錯誤 (${res.status})`;
        throw new Error(msg);
    }
    return data;
}

/**
 * @returns {Promise<{ source_mode: string, categories: Array<any> }>}
 */
export async function fetchCategories() {
    const res = await fetch('/api/proofreading/categories');
    return parseJsonResponse(res);
}

/**
 * @returns {Promise<{
 *   source_mode: string,
 *   imported_categories: string[],
 *   skipped_categories: string[],
 *   imported_terms: number,
 *   skipped_rows: number,
 *   conflict_count: number,
 *   conflicts: Array<any>
 * }>}
 */
export async function rescanDictionaries() {
    const res = await fetch('/api/proofreading/dictionaries/rescan', { method: 'POST' });
    return parseJsonResponse(res);
}

/**
 * @param {{ q?: string, categoryId?: string, limit?: number, offset?: number }} [params]
 * @returns {Promise<{ total: number, limit: number, offset: number, items: Array<any> }>}
 */
export async function searchTerms({ q = '', categoryId = '', limit = 50, offset = 0 } = {}) {
    const qs = new URLSearchParams();
    if (q) qs.set('q', q);
    if (categoryId) qs.set('category_id', categoryId);
    qs.set('limit', String(limit));
    qs.set('offset', String(offset));
    const res = await fetch(`/api/proofreading/terms?${qs.toString()}`);
    return parseJsonResponse(res);
}

/**
 * @param {{ file?: File | null, ocrStem?: string | null, openccEnabled: boolean, categoryIds: string[] }} options
 * @returns {Promise<any>}
 */
export async function scanDocument({ file = null, ocrStem = null, openccEnabled, categoryIds }) {
    const formData = new FormData();
    if (file) {
        formData.append('file', file);
    } else if (ocrStem) {
        formData.append('ocr_stem', ocrStem);
    }
    formData.append('opencc_enabled', openccEnabled ? 'true' : 'false');
    formData.append('category_ids', JSON.stringify(categoryIds || []));

    const res = await fetch('/api/proofreading/scan', {
        method: 'POST',
        body: formData,
    });
    return parseJsonResponse(res);
}

/**
 * @param {{ sessionId: string, groupKey: string, offset?: number, limit?: number }} options
 * @returns {Promise<{ total: number, offset: number, limit: number, has_more: boolean, items: Array<any> }>}
 */
export async function fetchOccurrences({ sessionId, groupKey, offset = 0, limit = 50 }) {
    const qs = new URLSearchParams({
        group_key: groupKey,
        offset: String(offset),
        limit: String(limit),
    });
    const res = await fetch(`/api/proofreading/sessions/${encodeURIComponent(sessionId)}/occurrences?${qs.toString()}`);
    return parseJsonResponse(res);
}

/**
 * @param {{
 *   session_id: string,
 *   excluded_group_keys: string[],
 *   excluded_occurrence_ids: string[],
 *   conflict_resolutions: Record<string, string>,
 *   write_flag_marker: boolean,
 *   enable_track_changes?: boolean
 * }} payload
 * @returns {Promise<{ session_id: string, filename: string, source_path: string, download_url: string, applied_count: number, flagged_count: number, track_changes_enabled?: boolean }>}
 */
export async function exportDocument(payload) {
    const res = await fetch('/api/proofreading/export', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
    });
    return parseJsonResponse(res);
}

/**
 * @param {{ q: string, excludeTermId?: number | null }} options
 * @returns {Promise<{ query: string, normalized_key: string, matches: Array<any> }>}
 */
export async function checkTermDuplicate({ q, excludeTermId = null }) {
    const qs = new URLSearchParams({ q });
    if (excludeTermId !== null && excludeTermId !== undefined) {
        qs.set('exclude_term_id', String(excludeTermId));
    }
    const res = await fetch(`/api/proofreading/terms/check-duplicate?${qs.toString()}`);
    return parseJsonResponse(res);
}

/**
 * @param {{ category_id: string, source_term: string, target_term: string, action_type: string, note: string }} payload
 * @returns {Promise<any>}
 */
export async function createTerm(payload) {
    const res = await fetch('/api/proofreading/terms', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
    });
    return parseJsonResponse(res);
}

/**
 * @param {number} termId
 * @param {{ category_id: string, source_term: string, target_term: string, action_type: string, note: string }} payload
 * @returns {Promise<any>}
 */
export async function updateTerm(termId, payload) {
    const res = await fetch(`/api/proofreading/terms/${encodeURIComponent(String(termId))}`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
    });
    return parseJsonResponse(res);
}

/**
 * @param {number} termId
 * @returns {Promise<{ deleted_term_id: number, category_id: string, backup_mode: string, nas_sync_status: string }>}
 */
export async function deleteTerm(termId) {
    const res = await fetch(`/api/proofreading/terms/${encodeURIComponent(String(termId))}`, {
        method: 'DELETE',
    });
    return parseJsonResponse(res);
}

/**
 * @returns {Promise<{ backup_mode: string, nas_configured: boolean, pending_categories: string[], synced_categories: string[], last_exported_at?: string | null, last_error?: string | null }>}
 */
export async function fetchBackupStatus() {
    const res = await fetch('/api/proofreading/backup/status');
    return parseJsonResponse(res);
}

/**
 * @param {boolean} [forceAll]
 * @returns {Promise<{ backup_mode: string, nas_configured: boolean, pending_categories: string[], synced_categories: string[], last_exported_at?: string | null, last_error?: string | null }>}
 */
export async function syncBackups(forceAll = false) {
    const qs = forceAll ? '?force_all=true' : '';
    const res = await fetch(`/api/proofreading/backup/sync${qs}`, { method: 'POST' });
    return parseJsonResponse(res);
}
