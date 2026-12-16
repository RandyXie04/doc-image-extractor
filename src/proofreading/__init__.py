# -*- coding: utf-8 -*-
"""
Offline Proofreading Subsystem (`src/proofreading/`)
==================================================
Deterministic OpenCC s2twp conversion, unified publisher glossary storage,
and OpenXML lossless `.docx` proofreading engine.
"""

from __future__ import annotations

from src.proofreading.dictionary_store import (
    DEFAULT_UNIFIED_CATEGORY,
    FLAG_REVIEW_CATEGORY,
    VARIANT_CHAR_CATEGORY,
    ActiveRule,
    CategorySummary,
    ConflictCandidate,
    DictionaryStore,
    GlossaryTermRecord,
    SeedImportReport,
    get_dictionary_store,
    get_opencc_s2twp,
    normalize_term_key,
    reset_dictionary_store_for_tests,
)

__all__ = [
    "DEFAULT_UNIFIED_CATEGORY",
    "FLAG_REVIEW_CATEGORY",
    "VARIANT_CHAR_CATEGORY",
    "ActiveRule",
    "CategorySummary",
    "ConflictCandidate",
    "DictionaryStore",
    "GlossaryTermRecord",
    "SeedImportReport",
    "get_dictionary_store",
    "get_opencc_s2twp",
    "normalize_term_key",
    "reset_dictionary_store_for_tests",
]
