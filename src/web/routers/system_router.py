# -*- coding: utf-8 -*-
"""
System, Hardware & Founder Tools FastAPI Router (`src/web/routers/system_router.py`)
====================================================================================
Modularized from `src/web/app.py`.
Provides versioning, update inspection, hardware profiling, dev telemetry,
Founder system encoding repairs, issue reporting, and documentation catalogs.
"""

from __future__ import annotations

import os
import subprocess
import threading
import time
import urllib.parse
import uuid
from pathlib import Path
from typing import List, Literal, Optional

from fastapi import APIRouter, File, HTTPException, Query, Request, UploadFile

from src.web.dependencies import (
    CFG,
    PATHS,
    _GPU_SEMAPHORE,
    is_local_dev_request,
    save_upload_file_safely,
)
from src.web.schemas import (
    AppModeResponse,
    AppModeSetResponse,
    DocCatalogueItem,
    FounderRepairResponse,
    HardwareStatusResponse,
    HardwareTelemetryResponse,
    OcrColdStartMetricItem,
    OcrColdStartMetricsResponse,
    SystemBootstrapResponse,
    SystemConfigResponse,
    SystemVersionResponse,
    TaskPluginListResponse,
    TaskPluginSpecItem,
)
from src.plugins.registry import get_plugin_registry

router = APIRouter(tags=["system"])


def _cleanup_temp_files(*file_paths: str) -> None:
    """背景清理暫存檔，防止磁碟洩漏"""
    for p in file_paths:
        if p and os.path.exists(p):
            try:
                os.unlink(p)
            except Exception:
                pass


def _build_version_response() -> SystemVersionResponse:
    from config import VERSION

    return SystemVersionResponse(
        app_version=VERSION.app_version,
        model_version=VERSION.model_version,
    )


def _build_system_config_response() -> SystemConfigResponse:
    from src.utils.ollama_client import is_ollama_available

    return SystemConfigResponse(
        max_upload_size_mb=CFG.max_upload_size_mb,
        max_template_size_mb=CFG.max_template_size_mb,
        file_retention_hours=CFG.file_retention_hours,
        enable_disk_logging=CFG.enable_disk_logging,
        app_mode=CFG.app_mode,
        default_ai_model=os.getenv("DEFAULT_AI_MODEL", "qwen3.5:4b"),
        ollama_host=CFG.ollama_host,
        ollama_model=CFG.ollama_model,
        ollama_text_model=CFG.ollama_text_model,
        ollama_available=is_ollama_available(),
        offline_isolated=True,
    )


def _build_app_mode_response(request: Request) -> AppModeResponse:
    is_local = is_local_dev_request(request)
    client_host = (request.client.host if request.client else "").strip()
    effective_mode: Literal["editor", "dev"] = (
        "dev" if (is_local and CFG.app_mode == "dev") else "editor"
    )
    return AppModeResponse(
        mode=effective_mode,
        is_local_dev=is_local,
        client_ip=client_host,
    )


@router.get("/api/version", response_model=SystemVersionResponse)
async def get_version() -> SystemVersionResponse:
    return _build_version_response()


@router.post("/api/check_update")
async def check_update():
    from config import VERSION
    from src.scripts.updater_service import check_latest_release

    info = check_latest_release()
    if not info:
        return {"has_update": False, "status": "error", "msg": "無法連線至 GitHub 檢查更新。"}

    if info.get("status") == "no_releases":
        info["has_update"] = False
        info["msg"] = "目前線上尚未發布新版本，您使用的是最新本機版本。"
        return info

    if info.get("status") == "error":
        return info

    try:
        if info.get("latest_version"):
            remote_ver = [int(x) for x in info["latest_version"].split(".")]
            local_ver = [int(x) for x in VERSION.app_version.split(".")]
            has_update = remote_ver > local_ver
        else:
            has_update = False
    except Exception:
        has_update = False

    info["has_update"] = has_update
    return info


@router.post("/api/apply_update")
async def apply_update(request: Request):
    if not is_local_dev_request(request):
        raise HTTPException(status_code=403, detail="安全限制：系統更新僅允許伺服器本機操作")

    data = await request.json()
    download_url = data.get("download_url")
    if not download_url:
        return {"status": "error", "msg": "No download URL provided."}

    parsed = urllib.parse.urlparse(download_url)
    if parsed.scheme != "https" or parsed.netloc not in ("github.com", "objects.githubusercontent.com"):
        raise HTTPException(status_code=400, detail="不合法的更新下載來源網址")

    from src.scripts.updater_service import perform_update

    result = perform_update(download_url)
    if result.get("status") == "success":
        def delayed_exit():
            time.sleep(1)
            os._exit(0)

        threading.Thread(target=delayed_exit, daemon=True).start()
    return result


@router.get("/api/system_config", response_model=SystemConfigResponse)
async def get_system_config() -> SystemConfigResponse:
    """取得系統安全防護、無日誌架構與本機離線 AI 模型配置資訊"""
    return _build_system_config_response()


@router.get("/api/app_mode", response_model=AppModeResponse)
async def get_app_mode(request: Request) -> AppModeResponse:
    return _build_app_mode_response(request)


@router.post("/api/set_app_mode", response_model=AppModeSetResponse)
async def set_app_mode(request: Request) -> AppModeSetResponse:
    data = await request.json()
    new_mode = str(data.get("mode", "editor")).lower()
    if new_mode not in ("editor", "dev"):
        raise HTTPException(status_code=400, detail="模式必須為 'editor' 或 'dev'")

    is_local = is_local_dev_request(request)
    client_host = (request.client.host if request.client else "unknown").strip()
    if new_mode == "dev" and not is_local:
        raise HTTPException(
            status_code=403,
            detail=f"安全限制：工程師除錯模式僅允許於開發本機 IP 位址啟動（目前連線 IP: {client_host}）",
        )

    import config.settings

    object.__setattr__(config.settings.CFG, "app_mode", new_mode)
    mode_literal: Literal["editor", "dev"] = "dev" if new_mode == "dev" else "editor"
    return AppModeSetResponse(
        status="success",
        mode=mode_literal,
        is_local_dev=is_local,
        client_ip=client_host,
    )


@router.get("/api/system/bootstrap", response_model=SystemBootstrapResponse)
async def get_system_bootstrap(request: Request) -> SystemBootstrapResponse:
    """單一啟動契約介面：一次回傳版本、配額與 AI 配置、硬體規格、操作模式、外掛與文件目錄"""
    app_mode = _build_app_mode_response(request)
    specs = get_plugin_registry().list_specs(only_enabled=True)
    plugins = [TaskPluginSpecItem(**s.to_dict()) for s in specs]
    hardware = HardwareStatusResponse(**CFG.get_hardware_profile())
    return SystemBootstrapResponse(
        version=_build_version_response(),
        config=_build_system_config_response(),
        hardware=hardware,
        app_mode=app_mode,
        plugins=plugins,
        docs=_filter_docs_catalogue(app_mode.mode),
    )


@router.get("/api/system/plugins", response_model=TaskPluginListResponse)
async def list_system_plugins(
    category: Optional[str] = Query(None, description="依分類篩選：core_typesetting / core_proofreading / auxiliary_task"),
    include_disabled: bool = Query(False, description="是否包含停用之外掛"),
) -> TaskPluginListResponse:
    """取得系統已註冊之雙核心與專項工作任務外掛能力清單"""
    registry = get_plugin_registry()
    specs = registry.list_specs(category=category, only_enabled=not include_disabled)
    items = [TaskPluginSpecItem(**s.to_dict()) for s in specs]
    return TaskPluginListResponse(status="success", total=len(items), plugins=items)


@router.get("/api/hardware_status", response_model=HardwareStatusResponse)
async def get_hardware_status():
    """取得靜態硬體規格設定檔"""
    return CFG.get_hardware_profile()


@router.get("/api/dev/telemetry", response_model=HardwareTelemetryResponse)
async def get_dev_telemetry() -> HardwareTelemetryResponse:
    """工程師模式即時遙測：VRAM 佔用、GPU 鎖狀態、記憶體使用"""
    base_profile = CFG.get_hardware_profile()
    total_vram = float(base_profile.get("vram_gb", 0.0))
    allocated_mb = 0.0
    reserved_mb = 0.0
    percent = 0.0

    try:
        import torch

        if torch.cuda.is_available():
            allocated_mb = round(torch.cuda.memory_allocated() / (1024 * 1024), 2)
            reserved_mb = round(torch.cuda.memory_reserved() / (1024 * 1024), 2)
            if total_vram > 0:
                percent = round((reserved_mb / (total_vram * 1024)) * 100, 1)
    except Exception:
        pass

    return HardwareTelemetryResponse(
        gpu_name=base_profile.get("gpu_name", "Unknown"),
        target_accelerator=base_profile.get("target_accelerator", "CPU"),
        active_provider=base_profile.get("active_provider", "CPUExecutionProvider"),
        total_vram_gb=total_vram,
        allocated_vram_mb=allocated_mb,
        reserved_vram_mb=reserved_mb,
        vram_usage_percent=percent,
        is_accelerated=bool(base_profile.get("is_accelerated", False)),
        gpu_locked=_GPU_SEMAPHORE.locked(),
        app_mode=CFG.app_mode,
    )


@router.get("/api/dev/ocr_metrics", response_model=OcrColdStartMetricsResponse)
async def get_dev_ocr_metrics(request: Request) -> OcrColdStartMetricsResponse:
    """工程師模式冷啟動與階段耗時遙測（僅保留純數值於記憶體，無檔名或內容）"""
    if not is_local_dev_request(request):
        raise HTTPException(status_code=403, detail="安全限制：工程師遙測僅允許於開發本機存取")
    from src.web.routers.ocr_router import ocr_cold_start_metrics

    items = [OcrColdStartMetricItem(**item) for item in list(ocr_cold_start_metrics)]
    return OcrColdStartMetricsResponse(status="success", count=len(items), items=items)


@router.post("/api/founder/repair", response_model=FounderRepairResponse)
async def api_founder_repair(
    file: UploadFile = File(...),
) -> FounderRepairResponse:
    import asyncio
    from src.founder_tools.fix_founder_fonts import repair_docx_file, repair_pdf_file

    if not file.filename:
        raise HTTPException(status_code=400, detail="未提供有效檔案名稱")

    filename = file.filename
    ext = os.path.splitext(filename)[1].lower()
    if ext not in [".pdf", ".docx"]:
        raise HTTPException(status_code=400, detail="不支援的檔案格式，請上傳 PDF 或 DOCX")

    task_id = str(uuid.uuid4())
    temp_input = PATHS.root / "scratch" / f"founder_repair_{task_id}{ext}"
    await save_upload_file_safely(file, temp_input, max_mb=CFG.max_upload_size_mb)

    created_temps = [str(temp_input)]
    output_dir = PATHS.root / "data" / "03_output"
    output_dir.mkdir(parents=True, exist_ok=True)

    try:
        if ext == ".pdf":
            temp_out_txt = str(PATHS.root / "scratch" / f"founder_repair_{task_id}.txt")
            output_docx = output_dir / f"repaired_{Path(filename).stem}_{task_id[:8]}.docx"
            created_temps.append(temp_out_txt)

            await asyncio.to_thread(repair_pdf_file, str(temp_input), temp_out_txt, str(output_docx))
            _cleanup_temp_files(*created_temps)

            return FounderRepairResponse(
                success=True,
                source_path=f"data/03_output/{output_docx.name}",
                filename=output_docx.name,
                download_url=f"/api/founder/download/{output_docx.name}",
            )

        output_docx = output_dir / f"repaired_{Path(filename).stem}_{task_id[:8]}.docx"
        await asyncio.to_thread(repair_docx_file, str(temp_input), str(output_docx))
        _cleanup_temp_files(*created_temps)

        return FounderRepairResponse(
            success=True,
            source_path=f"data/03_output/{output_docx.name}",
            filename=output_docx.name,
            download_url=f"/api/founder/download/{output_docx.name}",
        )
    except Exception as e:
        _cleanup_temp_files(*created_temps)
        raise HTTPException(status_code=500, detail=f"修復過程發生異常: {str(e)}")


@router.get("/api/founder/download/{filename}")
async def download_founder_repaired_file(filename: str):
    """Download repaired Founder Word (.docx) output file."""
    from fastapi.responses import FileResponse

    safe_name = Path(filename).name
    output_dir = (PATHS.root / "data" / "03_output").resolve()
    target_path = (output_dir / safe_name).resolve()
    if not target_path.is_relative_to(output_dir) or not target_path.exists():
        raise HTTPException(status_code=404, detail="修復成果檔案不存在或已過期")
    return FileResponse(
        path=str(target_path),
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        filename=safe_name,
    )


DOCS_CATALOGUE = [
    {
        "id": "workflow",
        "title": "全流程操作指南",
        "category": "操作手冊",
        "audience": "all",
        "icon": "book",
        "description": "全自動整稿、POD 人工預修擴散與輔助工具標準作業流程",
        "file": "docs/WORKFLOW_GUIDE.md",
    },
    {
        "id": "about",
        "title": "系統授權與內網部署",
        "category": "操作手冊",
        "audience": "all",
        "icon": "shield",
        "description": "開源授權、Surya OCR 非商用規範、Pandoc GPL 與 LAN 私有部署",
        "file": "docs/ABOUT_LICENSE.md",
    },
    {
        "id": "modules",
        "title": "核心模組技術說明",
        "category": "技術規格",
        "audience": "dev",
        "icon": "cpu",
        "description": "雙引擎自適應 OCR、YOLOv8 DirectML 公式提取、無損圖片流與方正字型修復",
        "file": "docs/TECH_MODULES.md",
    },
]


def _filter_docs_catalogue(mode: Optional[str] = None) -> List[DocCatalogueItem]:
    items = DOCS_CATALOGUE
    if mode == "editor":
        items = [d for d in items if d.get("audience") in ("editor", "all")]
    elif mode == "dev":
        items = [d for d in items if d.get("audience") in ("dev", "all")]

    return [
        DocCatalogueItem(
            id=d["id"],
            title=d["title"],
            category=d["category"],
            audience=d.get("audience", "all"),
            icon=d.get("icon", "fileText"),
            description=d["description"],
        )
        for d in items
    ]


@router.get("/api/docs", response_model=List[DocCatalogueItem])
async def list_docs(mode: Optional[str] = Query(None)) -> List[DocCatalogueItem]:
    """取得技術與操作文件清單，支援 mode=editor|dev 依受眾過濾"""
    return _filter_docs_catalogue(mode)


@router.get("/api/docs/{doc_id}")
async def get_doc_content(doc_id: str):
    """取得特定技術或操作文件之內容 (支援語意 HTML 與 Markdown 雙輸出)"""
    item = next((d for d in DOCS_CATALOGUE if d["id"] == doc_id), None)
    if not item:
        raise HTTPException(status_code=404, detail=f"文件不存在: {doc_id}")

    from src.utils.path_helper import get_bundled_pandoc, get_project_dir

    project_root = get_project_dir()
    file_path = project_root / item["file"]
    if not file_path.exists():
        raise HTTPException(status_code=404, detail=f"文件檔案未找到: {item['file']}")

    markdown_text = file_path.read_text(encoding="utf-8")
    html_content = ""

    pandoc_exe = get_bundled_pandoc()
    if pandoc_exe and pandoc_exe.exists():
        try:
            res = subprocess.run(
                [str(pandoc_exe), "-f", "markdown", "-t", "html"],
                input=markdown_text.encode("utf-8"),
                capture_output=True,
                check=True,
                timeout=5,
            )
            html_content = res.stdout.decode("utf-8", errors="replace")
        except Exception:
            html_content = ""

    if not html_content:
        import html

        escaped_text = html.escape(markdown_text)
        html_content = f"<pre style='white-space: pre-wrap; font-family: inherit;'>{escaped_text}</pre>"

    return {
        "id": item["id"],
        "title": item["title"],
        "category": item["category"],
        "description": item["description"],
        "html": html_content,
        "markdown": markdown_text,
    }
