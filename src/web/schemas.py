# -*- coding: utf-8 -*-
"""
Strict FastAPI Request & Response Schemas (P2/P3 Guardrail: Schema-Driven Development)
======================================================================================
Single Source of Truth for FastAPI OpenAPI generation and TypeScript contract codegen.
All models use `ConfigDict(extra="forbid")` to reject hallucinated keys at runtime.
"""

from __future__ import annotations
from typing import Any, Dict, List, Literal, Optional
from pydantic import BaseModel, ConfigDict, Field


class StrictApiSchema(BaseModel):
    """Base API schema forbidding undeclared fields."""
    model_config = ConfigDict(extra="forbid")


# ---------------------------------------------------------------------------
# P2-A: Automated Draft & Font Mapping Workbench (`ocr_pipeline.html`)
# ---------------------------------------------------------------------------

class OcrFileUploadResponse(StrictApiSchema):
    file_id: str
    filename_orig: str
    filename_stem: str
    total_pages: int = Field(default=1, ge=1)
    orig_name: Optional[str] = None


class OcrRunStartResponse(StrictApiSchema):
    message: str
    filename_stem: str
    task_id: str


class OcrProgressResponse(StrictApiSchema):
    task_id: Optional[str] = None
    progress: int = Field(..., ge=0, le=100)
    message: str
    status: Literal["processing", "completed", "failed", "queued", "running", "cancelled"]
    error: Optional[str] = None
    created_at: Optional[float] = None


class FontInfoItem(StrictApiSchema):
    name: str
    full_name: str
    size_pt: float
    occurrence_count: int = Field(default=0, ge=0)
    page_count: int = Field(default=0, ge=0)
    position_summary: Dict[str, Any] = Field(default_factory=dict)
    sample_texts: List[str] = Field(default_factory=list)
    current_role: Optional[str] = "auto"
    current_docx_style: Optional[str] = None
    suggested_role: Optional[str] = None
    gemma_status: Optional[str] = "not_run"
    mapped_by: Optional[str] = None
    ai_layout_retained: Optional[bool] = None
    ai_layout_confidence: Optional[float] = None
    ai_layout_reason: Optional[str] = None


class DocxCharacterStyleItem(StrictApiSchema):
    style_id: str
    name: str
    is_italic: bool = False
    vert_align: Optional[str] = None


class InlineFormatItem(StrictApiSchema):
    category: Literal["inline_superscript", "inline_subscript", "inline_italic"]
    label: str
    occurrence_count: int = Field(default=0, ge=0)
    page_count: int = Field(default=0, ge=0)
    sample_texts: List[str] = Field(default_factory=list)
    font_names: List[str] = Field(default_factory=list)
    suggested_style_id: Optional[str] = None
    suggested_style_name: Optional[str] = None
    current_target: str = "direct"


class FootnoteClusterItem(StrictApiSchema):
    family: str
    family_label: str
    font_name: str
    size_pt: float
    body_count: int = Field(default=0, ge=0)
    bottom_count: int = Field(default=0, ge=0)
    paired_count: int = Field(default=0, ge=0)
    sample_texts: List[str] = Field(default_factory=list)
    recommended: bool = False


class FontScanResponse(StrictApiSchema):
    fonts: List[FontInfoItem]
    docx_styles: List[str] = Field(default_factory=list)
    docx_style_profiles: List[Dict[str, Any]] = Field(default_factory=list)
    default_roles: List[str] = Field(default_factory=list)
    docx_character_styles: List[DocxCharacterStyleItem] = Field(default_factory=list)
    inline_formats: List[InlineFormatItem] = Field(default_factory=list)
    inline_style_mapping: Dict[str, str] = Field(default_factory=dict)
    footnote_clusters: List[FootnoteClusterItem] = Field(default_factory=list)
    recommended_footnote_mode: str = "none"
    saved_footnote_mode: Optional[str] = None


class FontMappingEntry(StrictApiSchema):
    role: Optional[str] = None
    docx_style: Optional[str] = None
    mapped_by: Optional[str] = "user"


class FontMappingSaveRequest(StrictApiSchema):
    file_id: Optional[str] = None
    mapping: Dict[str, FontMappingEntry] = Field(default_factory=dict)
    remove_keys: List[str] = Field(default_factory=list)
    inline_style_mapping: Optional[Dict[str, Any]] = None
    footnote_mode: Optional[str] = None


class FontMappingSaveResponse(StrictApiSchema):
    status: Literal["success"] = "success"
    saved: int = Field(..., ge=0)
    removed: int = Field(default=0, ge=0)
    message: str


class QueueTaskItem(StrictApiSchema):
    task_id: str
    stem: str
    task_type: str = "ocr"
    status: str
    progress: int = Field(..., ge=0, le=100)
    message: str
    engine: str = "auto"
    error: Optional[str] = None
    created_at: float
    updated_at: float


class QueueTasksResponse(StrictApiSchema):
    tasks: List[QueueTaskItem]


class TaskArtifactItem(StrictApiSchema):
    id: str
    task_id: str
    artifact_role: str
    filename: str
    rel_path: str
    mime_type: str
    size_bytes: int = Field(default=0, ge=0)
    is_purged: bool = False
    created_at: float


class TaskDetailResponse(StrictApiSchema):
    task: QueueTaskItem
    artifacts: List[TaskArtifactItem] = Field(default_factory=list)


class MarkdownRebuildRequest(StrictApiSchema):
    content: str
    repeat_table_header: bool = False
    file_id: Optional[str] = None
    style_mapping: Optional[Dict[str, Any]] = None


class MarkdownRebuildResponse(StrictApiSchema):
    status: Literal["success"] = "success"
    message: str


# ---------------------------------------------------------------------------
# P2-C: AI Formula & Dual-Mode Workbench (`formula.html`)
# ---------------------------------------------------------------------------

class FormulaTaskSubmitResponse(StrictApiSchema):
    task_id: str


class FormulaTaskStatusResponse(StrictApiSchema):
    status: Literal["queued", "running", "processing", "completed", "failed", "cancelled", "not_found"]
    progress: float = Field(default=0.0, ge=0.0, le=100.0)
    message: Optional[str] = ""
    log: Optional[str] = ""
    result_file: Optional[str] = None
    word_file: Optional[str] = None
    zip_file: Optional[str] = None
    orig_name: Optional[str] = None
    created_at: Optional[float] = None
    mode: Optional[str] = None
    total_pages: int = Field(default=0, ge=0)
    current_page: int = Field(default=0, ge=0)
    results: List[Dict[str, Any]] = Field(default_factory=list)
    final_files: Dict[str, str] = Field(default_factory=dict)


class LatexStudioRecognizeResponse(StrictApiSchema):
    status: Literal["success"] = "success"
    latex: str
    mathml: str
    engine: str = "pdf_extract_mfr.onnx"
    active_provider: str = "CPUExecutionProvider"
    elapsed_ms: float = Field(..., ge=0.0)


# ---------------------------------------------------------------------------
# P2-D: Utility Subpages & Global Sidebar (`extract_images`, `founder_repair`, `sidebar`)
# ---------------------------------------------------------------------------

class ExtractImagesResponse(StrictApiSchema):
    success: bool
    count: int = Field(..., ge=0)
    message: str = ""
    download_url: str = ""
    filename: str = ""
    source_path: str = ""


class FounderRepairResponse(StrictApiSchema):
    success: bool = True
    source_path: str
    filename: str
    download_url: str = ""


class HardwareStatusResponse(StrictApiSchema):
    gpu_name: str = "Unknown"
    target_accelerator: str = "CPU"
    active_provider: str = "CPUExecutionProvider"
    vram_gb: float = 0.0
    is_accelerated: bool = False
    formula_accelerator: Optional[Dict[str, Any]] = None
    ocr_accelerator: Optional[Dict[str, Any]] = None
    last_probed: Optional[str] = None


class UpdateCheckResponse(StrictApiSchema):
    current_version: str
    latest_version: str
    has_update: bool
    download_url: str = ""
    release_notes: str = ""
    published_at: str = ""
    error: Optional[str] = None


# ---------------------------------------------------------------------------
# P1 / P2 / P3 Upgrades: SSE & Observability Contracts
# ---------------------------------------------------------------------------


class HardwareTelemetryResponse(StrictApiSchema):
    gpu_name: str = "Unknown"
    target_accelerator: str = "CPU"
    active_provider: str = "CPUExecutionProvider"
    total_vram_gb: float = 0.0
    allocated_vram_mb: float = 0.0
    reserved_vram_mb: float = 0.0
    vram_usage_percent: float = 0.0
    is_accelerated: bool = False
    gpu_locked: bool = False
    app_mode: str = "editor"


class OcrColdStartMetricItem(StrictApiSchema):
    recorded_at: float
    engine: str = "auto"
    device: str = "cpu"
    pages: int = Field(default=0, ge=0)
    t_spawn_s: float = 0.0
    t_import_s: float = 0.0
    t_cuda_s: float = 0.0
    t_load_layout_s: float = 0.0
    t_load_det_s: float = 0.0
    t_load_rec_s: float = 0.0
    t_warm_layout_s: float = 0.0
    t_warm_det_s: float = 0.0
    t_warm_rec_s: float = 0.0
    t_infer_layout_s: float = 0.0
    t_infer_det_s: float = 0.0
    t_infer_rec_s: float = 0.0
    t_post_s: float = 0.0
    t_docx_s: float = 0.0
    t_fixed_s: float = 0.0
    t_total_s: float = 0.0
    r_fixed_ratio: float = 0.0
    peak_reserved_vram_mb: float = 0.0


class OcrColdStartMetricsResponse(StrictApiSchema):
    status: Literal["success"] = "success"
    count: int = Field(default=0, ge=0)
    items: List[OcrColdStartMetricItem] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Pluggable Specialized Task Engine Contracts
# ---------------------------------------------------------------------------

class TaskPluginSpecItem(StrictApiSchema):
    id: str
    name: str
    category: Literal["core_typesetting", "core_proofreading", "auxiliary_task"]
    description: str
    icon: str
    entry_url: str
    api_prefix: str
    allowed_input_exts: List[str]
    output_types: List[str]
    requires_gpu: bool = False
    is_enabled: bool = True
    order: int = 100


class TaskPluginListResponse(StrictApiSchema):
    status: Literal["success"] = "success"
    total: int = Field(..., ge=0)
    plugins: List[TaskPluginSpecItem]


# ---------------------------------------------------------------------------
# System Bootstrap & App Mode Contracts
# ---------------------------------------------------------------------------

class AppModeResponse(StrictApiSchema):
    mode: Literal["editor", "dev"]
    is_local_dev: bool
    client_ip: str = ""


class AppModeSetResponse(StrictApiSchema):
    status: Literal["success"] = "success"
    mode: Literal["editor", "dev"]
    is_local_dev: bool
    client_ip: str = ""


class SystemVersionResponse(StrictApiSchema):
    app_version: str
    model_version: str


class SystemConfigResponse(StrictApiSchema):
    max_upload_size_mb: int
    max_template_size_mb: int
    file_retention_hours: int
    enable_disk_logging: bool
    app_mode: str
    default_ai_model: str
    ollama_host: str
    ollama_model: str
    ollama_text_model: str
    ollama_available: bool
    offline_isolated: bool = True


class DocCatalogueItem(StrictApiSchema):
    id: str
    title: str
    category: str
    audience: str = "all"
    icon: str = "fileText"
    description: str = ""


class SystemBootstrapResponse(StrictApiSchema):
    version: SystemVersionResponse
    config: SystemConfigResponse
    hardware: HardwareStatusResponse
    app_mode: AppModeResponse
    plugins: List[TaskPluginSpecItem]
    docs: List[DocCatalogueItem]


# ---------------------------------------------------------------------------
# Stage 2 / P1: Offline Proofreading Workbench (`proofreading.html`)
# ---------------------------------------------------------------------------

class ProofreadingCategoryItem(StrictApiSchema):
    id: str
    name: str
    priority: int = 10
    is_default_checked: bool = False
    term_count: int = Field(default=0, ge=0)
    nas_sync_status: Literal["synced", "pending", "failed"] = "synced"
    last_exported_at: Optional[str] = None


class ProofreadingCategoriesResponse(StrictApiSchema):
    status: Literal["success"] = "success"
    source_mode: Literal["nas", "local_seed"] = "local_seed"
    categories: List[ProofreadingCategoryItem] = Field(default_factory=list)


class ProofreadingImportConflictItem(StrictApiSchema):
    normalized_key: str
    source_term: str
    incoming_category: str
    incoming_target: str
    existing_category: str
    existing_target: str


class ProofreadingRescanResponse(StrictApiSchema):
    status: Literal["success"] = "success"
    source_mode: Literal["nas", "local_seed"] = "local_seed"
    imported_categories: List[str] = Field(default_factory=list)
    skipped_categories: List[str] = Field(default_factory=list)
    imported_terms: int = Field(default=0, ge=0)
    skipped_rows: int = Field(default=0, ge=0)
    conflict_count: int = Field(default=0, ge=0)
    conflicts: List[ProofreadingImportConflictItem] = Field(default_factory=list)


class ProofreadingTermItem(StrictApiSchema):
    id: int
    category_id: str
    category_name: str
    source_term: str
    normalized_key: str
    target_term: str
    action_type: Literal["replace", "flag_review", "replace_and_flag"]
    note: str = ""
    updated_by_label: str = "線上編輯"
    updated_at: str = ""


class ProofreadingTermSearchResponse(StrictApiSchema):
    status: Literal["success"] = "success"
    total: int = Field(default=0, ge=0)
    limit: int = Field(default=50, ge=1)
    offset: int = Field(default=0, ge=0)
    items: List[ProofreadingTermItem] = Field(default_factory=list)


class ProofreadingConflictCandidate(StrictApiSchema):
    category_id: str
    category_name: str
    priority: int
    source_term: str
    target_term: str
    action_type: Literal["replace", "flag_review", "replace_and_flag"]
    note: str = ""


class ProofreadingOccurrenceItem(StrictApiSchema):
    coord_id: str
    part: str
    para_idx: int = Field(default=0, ge=0)
    start: int = Field(default=0, ge=0)
    end: int = Field(default=0, ge=0)
    matched_text: str
    context_before: str = ""
    context_after: str = ""


class ProofreadingTermGroupItem(StrictApiSchema):
    group_key: str
    source_display: str
    target_term: str
    action_type: Literal["replace", "flag_review", "replace_and_flag"]
    category_id: str
    category_name: str
    count: int = Field(default=0, ge=0)
    has_conflict: bool = False
    candidates: List[ProofreadingConflictCandidate] = Field(default_factory=list)


class ProofreadingScanResponse(StrictApiSchema):
    status: Literal["success"] = "success"
    session_id: str
    filename: str
    opencc_enabled: bool = True
    opencc_changes: int = Field(default=0, ge=0)
    total_groups: int = Field(default=0, ge=0)
    total_occurrences: int = Field(default=0, ge=0)
    groups: List[ProofreadingTermGroupItem] = Field(default_factory=list)


class ProofreadingOccurrencesPageResponse(StrictApiSchema):
    status: Literal["success"] = "success"
    session_id: str
    group_key: str
    total: int = Field(default=0, ge=0)
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=50, ge=1)
    has_more: bool = False
    items: List[ProofreadingOccurrenceItem] = Field(default_factory=list)


class ProofreadingExportRequest(StrictApiSchema):
    session_id: str
    excluded_group_keys: List[str] = Field(default_factory=list)
    excluded_occurrence_ids: List[str] = Field(default_factory=list)
    conflict_resolutions: Dict[str, str] = Field(default_factory=dict)
    write_flag_marker: bool = True
    enable_track_changes: bool = False


class ProofreadingExportResponse(StrictApiSchema):
    status: Literal["success"] = "success"
    session_id: str
    filename: str
    source_path: str
    download_url: str
    applied_count: int = Field(default=0, ge=0)
    flagged_count: int = Field(default=0, ge=0)
    track_changes_enabled: bool = False


# ---------------------------------------------------------------------------
# Stage 4B / P3: Dictionary Online CRUD & Fault-Tolerant Backup Contracts
# ---------------------------------------------------------------------------

class ProofreadingTermCreateRequest(StrictApiSchema):
    category_id: str = Field(..., min_length=1)
    source_term: str = Field(..., min_length=1)
    target_term: str = Field(..., min_length=1)
    action_type: Literal["replace", "flag_review", "replace_and_flag"] = "replace"
    note: str = ""
    updated_by_label: str = "線上編輯"


class ProofreadingTermUpdateRequest(StrictApiSchema):
    category_id: str = Field(..., min_length=1)
    source_term: str = Field(..., min_length=1)
    target_term: str = Field(..., min_length=1)
    action_type: Literal["replace", "flag_review", "replace_and_flag"] = "replace"
    note: str = ""
    updated_by_label: str = "線上編輯"


class ProofreadingCrossCategoryWarning(StrictApiSchema):
    term_id: int
    category_id: str
    category_name: str
    source_term: str
    target_term: str
    action_type: Literal["replace", "flag_review", "replace_and_flag"]


class ProofreadingTermMutationResponse(StrictApiSchema):
    status: Literal["success"] = "success"
    term: ProofreadingTermItem
    cross_category_warnings: List[ProofreadingCrossCategoryWarning] = Field(default_factory=list)
    backup_mode: Literal["nas", "local_backup"] = "local_backup"
    nas_sync_status: str = "pending"


class ProofreadingTermDeleteResponse(StrictApiSchema):
    status: Literal["success"] = "success"
    deleted_term_id: int
    category_id: str
    backup_mode: Literal["nas", "local_backup"] = "local_backup"
    nas_sync_status: str = "pending"


class ProofreadingDuplicateCheckResponse(StrictApiSchema):
    status: Literal["success"] = "success"
    query: str
    normalized_key: str
    matches: List[ProofreadingTermItem] = Field(default_factory=list)


class ProofreadingBackupStatusResponse(StrictApiSchema):
    status: Literal["success"] = "success"
    backup_mode: Literal["nas", "local_backup"] = "local_backup"
    nas_configured: bool = False
    pending_categories: List[str] = Field(default_factory=list)
    synced_categories: List[str] = Field(default_factory=list)
    last_exported_at: Optional[str] = None
    last_error: Optional[str] = None
