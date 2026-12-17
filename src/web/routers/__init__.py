# -*- coding: utf-8 -*-
"""
Modular FastAPI Routers Package (P3-4 Architecture Remediation)
"""

from src.web.routers.proofreading_router import router as proofreading_router
from src.web.routers.system_router import router as system_router

__all__ = ["proofreading_router", "system_router"]

