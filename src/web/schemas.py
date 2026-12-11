# -*- coding: utf-8 -*-
"""
Strict FastAPI Request & Response Schemas (P2/P3 Guardrail: Schema-Driven Development)
======================================================================================
Single Source of Truth for FastAPI OpenAPI generation and TypeScript contract codegen.
All models use `ConfigDict(extra="forbid")` to reject hallucinated keys at runtime.
"""

from __future__ import annotations
from typing import Annotated, Any, Dict, List, Literal, Optional, Union
from pydantic import BaseModel, ConfigDict, Field


class StrictApiSchema(BaseModel):
    """Base API schema forbidding undeclared fields."""
    model_config = ConfigDict(extra="forbid")


# ---------------------------------------------------------------------------
# P2 / P2-B: POD Studio Contracts
# ---------------------------------------------------------------------------

class PodSectionPreview(StrictApiSchema):
    id: str
    title: str
    paragraphs: int = Field(..., ge=0)


class PodExtractRawResponse(StrictApiSchema):
    status: Literal["success"] = "success"
    session_id: str
    raw_docx_name: str
    ast_json_name: str
    total_sections: int = Field(..., ge=0)
    sections_preview: List[PodSectionPreview]


class PodCompileBlueprintResponse(StrictApiSchema):
    status: Literal["success"] = "success"
    session_id: str
    blueprint: Dict[str, Any]
    inferred_rules_count: int = Field(..., ge=0)
    mandatory_badges: List[str]
    detected_styles: List[str]
    boundary_idx: int = Field(..., ge=0)
    boundary_source: str
    manual_boundary_anchor: str
    boundary_context_text: str
    total_paragraphs: int = Field(..., ge=0)
    has_source_pdf: bool = False
    detected_tables_count: int = Field(default=0, ge=0)


class PodAuditSummary(StrictApiSchema):
    total_sections: int = Field(..., ge=0)
    passed_sections: int = Field(..., ge=0)
    failed_sections: int = Field(..., ge=0)
    green_count: int = Field(..., ge=0)
    yellow_count: int = Field(..., ge=0)
    red_count: int = Field(..., ge=0)
    violations_count: int = Field(..., ge=0)


class PodSectionAuditItem(StrictApiSchema):
    section_id: str
    title: str
    traffic_light: Literal["green", "yellow", "red"]
    status: Literal["GREEN", "YELLOW", "RED"]
    char_count: int = Field(..., ge=0)
    raw_char_count: int = Field(..., ge=0)
    paragraph_count: int = Field(..., ge=0)
    violations: List[Dict[str, Any]] = Field(default_factory=list)
    message: str = ""


class PodPropagateResponse(StrictApiSchema):
    status: Literal["success", "blocked"] = "success"
    session_id: str
    engine_mode: Literal["rule_first", "hybrid_ai", "vlm_continuation"]
    is_valid: bool
    final_docx_name: Optional[str] = None
    audit_summary: PodAuditSummary
    audit_report: Dict[str, Any]


class PodVlmContinuationResponse(StrictApiSchema):
    status: Literal["success", "blocked"] = "success"
    session_id: str
    result: Dict[str, Any]
    download_docx_url: Optional[str] = None
    download_md_url: Optional[str] = None
    audit_report_url: str


class RuleFirstPropagationPayload(StrictApiSchema):
    """Discriminated union branch for Rule-First deterministic propagation."""
    engine_mode: Literal["rule_first"] = "rule_first"
    session_id: str
    blueprint_json: Optional[str] = None
    manual_boundary_anchor: Optional[str] = None
    manual_boundary_idx: Optional[int] = Field(default=None, ge=0)


class HybridAiPropagationPayload(StrictApiSchema):
    """Discriminated union branch for Hybrid-AI propagation (rule + LLM/VLM)."""
    engine_mode: Literal["hybrid_ai"] = "hybrid_ai"
    session_id: str
    model: str = "qwen3.5:4b"
    blueprint_json: Optional[str] = None
    manual_boundary_anchor: Optional[str] = None
    manual_boundary_idx: Optional[int] = Field(default=None, ge=0)


class VlmContinuationPropagationPayload(StrictApiSchema):
    """Discriminated union branch for VLM visual continuation."""
    engine_mode: Literal["vlm_continuation"] = "vlm_continuation"
    session_id: str
    model: str = "gemini-3.8-flash"
    max_continuation_sections: Optional[int] = Field(default=None, ge=1)
    blueprint_json: Optional[str] = None
    manual_boundary_anchor: Optional[str] = None
    manual_boundary_idx: Optional[int] = Field(default=None, ge=0)


PropagationPayload = Annotated[
    Union[
        RuleFirstPropagationPayload,
        HybridAiPropagationPayload,
        VlmContinuationPropagationPayload,
    ],
    Field(discriminator="engine_mode"),
]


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
    status: str
    progress: int = Field(..., ge=0, le=100)
    message: str
    engine: str = "auto"
    error: Optional[str] = None
    created_at: float
    updated_at: float


class QueueTasksResponse(StrictApiSchema):
    tasks: List[QueueTaskItem]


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
# P1 / P2 / P3 Upgrades: Handoff, SSE & Observability Contracts
# ---------------------------------------------------------------------------

class PodHandoffResponse(StrictApiSchema):
    status: Literal["success"] = "success"
    session_id: str
    docx_name: str
    pdf_name: str
    total_paragraphs: int = Field(default=0, ge=0)
    message: str = "已成功由 OCR 產出初稿建立 POD 整稿工作區"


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
