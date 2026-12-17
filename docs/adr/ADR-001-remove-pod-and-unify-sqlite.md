# ADR-001: Retire POD Studio, Converge on Single SQLite (`data/app.db`), and Enforce Glossary Pre-Read Gate

- **Status**: Accepted
- **Date**: 2026-12-16
- **Scope**: `doc-image-extractor` backend, web UI, persistence architecture, and agent workflow rules

---

## 1. Context

1. **POD Studio Mismatch with Offline-LAN Mandate**: `src/pod_studio/` (blueprint learning, propagation engine, VLM continuation) was designed around cloud LLM/VLM fallback or heavy multimodal models to reformat entire Word manuscripts. Under the project's strict 100% offline-LAN constraint (internet allowed only once during initial deployment to fetch HuggingFace / GitHub Release weights), local small models cannot reliably handle arbitrary Word layout rewriting. Meanwhile, all core pipelines (`ocr_router`, `book_layout_extractor.py`, `md_to_docx.py`, `formula_router`, `tools_router`) and the planned `core_proofreading` workbench (`P1`–`P4`) had zero runtime dependency on `src/pod_studio/`, except `book_layout_extractor.py` importing 4 pure AST dataclasses (`ParagraphUnit`, `SectionUnit`, `BookAST`, `SectionAdapter`).
2. **Fragmented Persistence**: Runtime task states and artifact paths were split across `data/task_queue.db` and three volatile in-memory dictionaries (`ocr_progress_dict`, `formula_tasks`, `extracted_image_tasks`), while `P1` and `P4` implementation plans proposed creating two additional standalone `.db` files (`glossary.db`, `auth.db`), preventing cross-table foreign keys and atomic backups.
3. **Agent Context Alignment**: Contributors and AI agents lacked a mandatory always-on rule directing them to `GLOSSARY.md` before modifying scripts.

---

## 2. Decisions

1. **Permanently Remove POD Studio**:
   - Relocate pure vector AST dataclasses (`ParagraphUnit`, `SectionUnit`, `BookAST`, `SectionAdapter`) from `src/pod_studio/section_ast.py` into `src/extraction/book_ast.py`.
   - Delete `src/pod_studio/`, `src/web/routers/pod_router.py`, POD static UI/clients (`pod_studio.html`, `pod_contracts.js`, `podClient.ts`), POD schemas/TS unions, and POD-only tests.
   - Reserve the second core workflow slot for the deterministic offline `core_proofreading` workbench (`src/plugins/registry.py` `id="proofreading"`).
2. **Single-File Unified SQLite (`data/app.db`)**:
   - Standardize persistence for the <= 10-user LAN server on one WAL-mode SQLite file (`data/app.db`, `PRAGMA journal_mode=WAL`, `busy_timeout=5000`, `foreign_keys=ON`, `synchronous=NORMAL`) containing 10 domain-partitioned tables (auth, tasks/artifacts, templates/font profiles, proofreading glossaries, and telemetry logs).
   - Import the legacy 7,607-row `word_pairs.txt` via a 4-track `action_type` split (`replace`, deduplicated single-char variants, `flag_review`, `replace_and_flag`) after OpenCC `s2twp`.
3. **Plain-Text `GLOSSARY.md` + Always-On Rule Gate**:
   - Keep `GLOSSARY.md` as plain-text Markdown at repository root (for `git diff`, `< 15 KB` direct reads, and script-to-domain indexing).
   - Enforce pre-reading via a compact always-on `.agents/rules/project-glossary-gate.md` (`< 2 KB`, well within the 24 KB rule limit).
4. **Defer Directory Package Move (`src/doc_image_extractor/`)**:
   - Postpone the multi-phase directory relocation in `.agents/doc_image_extractor.html` until after `P1`–`P4` stabilize.

---

## 3. Consequences

- Eliminates 16 obsolete POD modules/pages, 9 POD-only test suites, and dead VLM/LLM dependencies from the active codebase.
- Core vector extraction tests remain intact via `src/extraction/book_ast.py`.
- Subsequent stages (`Stage 2` SQLite + `P1` proofreading, `Stage 3` task consolidation, `Stage 4` `P2`–`P4`) build cleanly on a single unified database and consistent domain vocabulary.
