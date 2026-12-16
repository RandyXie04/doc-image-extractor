# Project Glossary & Architecture Gate

Before investigating bugs, editing scripts, or designing new modules in this repository:

1. **Read `GLOSSARY.md` first** (root directory) to map the problem domain to the exact owning module/script and respect project invariants.
2. **Enforce Offline-First LAN Invariant**: Never add mandatory cloud AI dependencies or internet-required runtime paths. All core pipelines and planned proofreading features run 100% offline on a <= 10-user LAN workstation.
3. **Respect POD Studio Retirement**: `src/pod_studio/` and `pod_router.py` are permanently retired (`docs/adr/ADR-001-remove-pod-and-unify-sqlite.md`). Do NOT recreate or reference POD Studio seams; pure vector AST dataclasses live in `src/extraction/book_ast.py`.
4. **Converge Persistence on Single SQLite (`data/app.db`)**: New persistent features (tasks, artifacts, proofreading glossaries, templates, auth) belong as tables inside the single WAL SQLite database (`PRAGMA journal_mode=WAL`, `busy_timeout=5000`, `foreign_keys=ON`), never as new separate `.db` files or volatile in-memory dictionaries.
5. **Preserve 24h Ephemeral Boundaries**: `data/` databases (including `data/app.db` / `data/task_queue.db`) must remain isolated from `run_full_cleanup()` in `src/web/app.py`.
