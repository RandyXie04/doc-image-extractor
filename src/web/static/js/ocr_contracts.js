// @ts-check
/**
 * Browser-Native Runtime Contract Validators for Automated Draft Workbench (`ocr_pipeline.html`)
 * Synchronized with `frontend/src/types/contracts.ts` & `src/web/schemas.py`.
 */

/**
 * @param {unknown} raw
 * @returns {{ task_id?: string | null, progress: number, message: string, status: string, error?: string | null }}
 */
export function assertOcrProgressContract(raw) {
  if (typeof raw !== "object" || raw === null || Array.isArray(raw)) {
    throw new Error("[ContractViolation] OcrProgressResponse must be an object.");
  }
  const obj = /** @type {Record<string, unknown>} */ (raw);
  if (typeof obj.progress !== "number" || typeof obj.message !== "string" || typeof obj.status !== "string") {
    throw new Error("[ContractViolation] OcrProgressResponse missing required fields (progress, message, status).");
  }
  return /** @type {{ task_id?: string | null, progress: number, message: string, status: string, error?: string | null }} */ (obj);
}

/**
 * @param {unknown} val
 * @returns {boolean}
 */
function isPlainObject(val) {
  return typeof val === "object" && val !== null && !Array.isArray(val);
}

/**
 * @param {unknown} raw
 * @returns {{
 *   fonts: Array<Record<string, unknown>>,
 *   docx_styles: string[],
 *   default_roles: string[],
 *   docx_character_styles?: Array<Record<string, unknown>>,
 *   inline_formats?: Array<Record<string, unknown>>,
 *   inline_style_mapping?: Record<string, unknown>,
 *   footnote_clusters?: Array<Record<string, unknown>>,
 *   recommended_footnote_mode?: string,
 *   saved_footnote_mode?: string | null
 * }}
 */
export function assertFontScanContract(raw) {
  if (!isPlainObject(raw)) {
    throw new Error("[ContractViolation] FontScanResponse must be an object.");
  }
  const obj = /** @type {Record<string, unknown>} */ (raw);
  if (!Array.isArray(obj.fonts) || !Array.isArray(obj.docx_styles)) {
    throw new Error("[ContractViolation] FontScanResponse missing fonts[] or docx_styles[].");
  }
  if (obj.docx_character_styles !== undefined) {
    if (!Array.isArray(obj.docx_character_styles) || !obj.docx_character_styles.every(isPlainObject)) {
      throw new Error("[ContractViolation] FontScanResponse.docx_character_styles must be an array of objects.");
    }
  }
  if (obj.inline_formats !== undefined) {
    if (!Array.isArray(obj.inline_formats) || !obj.inline_formats.every(isPlainObject)) {
      throw new Error("[ContractViolation] FontScanResponse.inline_formats must be an array of objects.");
    }
  }
  if (obj.inline_style_mapping !== undefined && !isPlainObject(obj.inline_style_mapping)) {
    throw new Error("[ContractViolation] FontScanResponse.inline_style_mapping must be an object.");
  }
  if (obj.footnote_clusters !== undefined) {
    if (!Array.isArray(obj.footnote_clusters) || !obj.footnote_clusters.every(isPlainObject)) {
      throw new Error("[ContractViolation] FontScanResponse.footnote_clusters must be an array of objects.");
    }
  }
  if (obj.recommended_footnote_mode !== undefined && typeof obj.recommended_footnote_mode !== "string") {
    throw new Error("[ContractViolation] FontScanResponse.recommended_footnote_mode must be a string.");
  }
  if (obj.saved_footnote_mode !== undefined && obj.saved_footnote_mode !== null && typeof obj.saved_footnote_mode !== "string") {
    throw new Error("[ContractViolation] FontScanResponse.saved_footnote_mode must be a string or null.");
  }
  const result = /** @type {{
    fonts: Array<Record<string, unknown>>,
    docx_styles: string[],
    default_roles: string[],
    docx_character_styles?: Array<Record<string, unknown>>,
    inline_formats?: Array<Record<string, unknown>>,
    inline_style_mapping?: Record<string, unknown>,
    footnote_clusters?: Array<Record<string, unknown>>,
    recommended_footnote_mode?: string,
    saved_footnote_mode?: string | null
  }} */ (obj);
  return result;
}

if (typeof window !== "undefined") {
  // @ts-ignore
  window.OcrContracts = {
    assertOcrProgressContract,
    assertFontScanContract,
  };
}
