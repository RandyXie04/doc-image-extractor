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
 * @returns {Promise<{ source_mode: string, imported_categories: string[], imported_terms: number }>}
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
