# -*- coding: utf-8 -*-
"""
Unattended Startup Preflight & Ephemeral Storage Maintenance (`src/scripts/startup_maintenance.py`)
==================================================================================================
Pure Python standard-library utility invoked by `start_app.bat` prior to and between server runs:
- `preflight`: Verifies core runtime imports (`fastapi`, `uvicorn`, `surya`, `torch`, `fitz`,
  `onnxruntime`, `docx`, `transformers`) and enforces `transformers < 4.50`.
- `disable-quickedit`: Disables Windows Console QuickEdit mode (`0x0040`) so accidental mouse
  selection inside a minimized/restored CMD window cannot freeze stdout writes.
- `cleanup`: Purges `%TEMP%/doc-image-extractor-temp` (`boot` full wipe vs `restart` >2h stale),
  cleans expired files in `data/` and `scratch/` while honoring `PROTECTED_DATA_NAMES`,
  and rotates `logs/` files older than 7 days.
- `timestamp`: Emits current UNIX epoch integer seconds without PowerShell dependency.
"""

from __future__ import annotations

import argparse
import importlib
import os
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import FrozenSet, Iterable, Optional, Tuple

PROTECTED_DATA_NAMES: FrozenSet[str] = frozenset({
    ".gitkeep",
    "README.md",
    "user_template.docx",
    "template.docx",
    "crash_history.txt",
    "server_last_crash.txt",
    "app.db",
    "app.db-wal",
    "app.db-shm",
    "glossary.db",
})

PROTECTED_LOG_NAMES: FrozenSet[str] = frozenset({
    ".gitkeep",
    "README.md",
})

REQUIRED_PREFLIGHT_MODULES: Tuple[str, ...] = (
    "fastapi",
    "uvicorn",
    "surya",
    "torch",
    "fitz",
    "onnxruntime",
    "docx",
    "transformers",
)

MAX_CRASH_DETAIL_BYTES: int = 64 * 1024  # 64 KB cap for server_last_crash.txt


def _parse_major_minor(version_str: str) -> Tuple[int, int]:
    """Extract numeric (major, minor) from PEP 440 version strings including pre/post releases."""
    match = re.match(r"^\s*(\d+)(?:\.(\d+))?", version_str)
    if not match:
        return (0, 0)
    major = int(match.group(1))
    minor = int(match.group(2)) if match.group(2) is not None else 0
    return (major, minor)


def run_preflight(modules: Iterable[str] = REQUIRED_PREFLIGHT_MODULES) -> int:
    """Verify required runtime modules and `transformers < 4.50` compatibility."""
    loaded_transformers = None
    for mod_name in modules:
        try:
            mod = importlib.import_module(mod_name)
            if mod_name == "transformers":
                loaded_transformers = mod
        except Exception as exc:
            print(f"[Preflight] Missing or broken required package '{mod_name}': {exc}", file=sys.stderr)
            return 1

    if loaded_transformers is None:
        try:
            loaded_transformers = importlib.import_module("transformers")
        except Exception as exc:
            print(f"[Preflight] Missing required package 'transformers': {exc}", file=sys.stderr)
            return 1

    tf_ver = str(getattr(loaded_transformers, "__version__", "0.0.0"))
    major, minor = _parse_major_minor(tf_ver)
    if (major, minor) >= (4, 50):
        print(
            f"[Preflight] Incompatible transformers=={tf_ver} (requires < 4.50 to avoid Surya KeyError: 'encoder').",
            file=sys.stderr,
        )
        return 2

    print(f"[Preflight] OK (Python {sys.version.split()[0]}, transformers=={tf_ver})")
    return 0


def disable_windows_quickedit() -> bool:
    """Disable Windows Console QuickEdit Mode to prevent mouse-selection stdout freezes."""
    if os.name != "nt":
        return False
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        std_input_handle = -10
        enable_quick_edit_mode = 0x0040
        enable_extended_flags = 0x0080

        handle = kernel32.GetStdHandle(std_input_handle)
        if handle in (0, -1):
            return False

        mode = ctypes.c_uint32()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False

        new_mode = (mode.value & ~enable_quick_edit_mode) | enable_extended_flags
        if new_mode == mode.value:
            return True
        return bool(kernel32.SetConsoleMode(handle, new_mode))
    except Exception:
        return False


def _resolve_retention_hours(default_hours: float = 24.0) -> float:
    raw = os.environ.get("FILE_RETENTION_HOURS", "").strip()
    if not raw:
        return default_hours
    try:
        parsed = float(raw)
        return parsed if parsed > 0 else default_hours
    except ValueError:
        return default_hours


def _cap_file_tail(file_path: Path, max_bytes: int = MAX_CRASH_DETAIL_BYTES) -> None:
    """Truncate a diagnostic text file to its trailing `max_bytes` if oversized."""
    if not file_path.exists() or not file_path.is_file():
        return
    try:
        size = file_path.stat().st_size
        if size <= max_bytes:
            return
        data = file_path.read_bytes()[-max_bytes:]
        file_path.write_bytes(data)
    except OSError:
        pass


def _purge_expired(
    target_dir: Path,
    max_age_hours: float,
    protected_names: FrozenSet[str] = PROTECTED_DATA_NAMES,
) -> Tuple[int, int]:
    """Delete files and empty directories older than `max_age_hours` (bottom-up)."""
    if not target_dir.exists():
        return (0, 0)

    cutoff = time.time() - (max_age_hours * 3600.0)
    removed_files = 0
    removed_dirs = 0

    for root, dirs, files in os.walk(target_dir, topdown=False):
        root_path = Path(root)
        for fname in files:
            if fname in protected_names:
                continue
            fpath = root_path / fname
            try:
                if fpath.stat().st_mtime < cutoff:
                    fpath.unlink(missing_ok=True)
                    removed_files += 1
            except OSError:
                continue

        for dname in dirs:
            dpath = root_path / dname
            try:
                if not any(dpath.iterdir()) and dpath.stat().st_mtime < cutoff:
                    dpath.rmdir()
                    removed_dirs += 1
            except OSError:
                continue

    return (removed_files, removed_dirs)


def run_cleanup(
    mode: str,
    project_root: Path,
    temp_dir_override: Optional[Path] = None,
) -> int:
    """
    Execute startup storage cleanup:
    - `boot`: full wipe of `%TEMP%/doc-image-extractor-temp`, >24h cleanup of data/scratch, >7d logs.
    - `restart`: >2h stale cleanup of `%TEMP%/doc-image-extractor-temp`, >24h data/scratch, >7d logs.
    """
    temp_dir = (
        temp_dir_override
        if temp_dir_override is not None
        else (Path(tempfile.gettempdir()) / "doc-image-extractor-temp")
    )
    retention_hours = _resolve_retention_hours(default_hours=24.0)

    if mode == "boot":
        if temp_dir.exists():
            shutil.rmtree(temp_dir, ignore_errors=True)
            print(f"[Cleanup:boot] Removed temp directory: {temp_dir}")
    else:
        f_cnt, d_cnt = _purge_expired(temp_dir, max_age_hours=2.0, protected_names=frozenset())
        print(f"[Cleanup:restart] Purged temp (>2h): {f_cnt} files, {d_cnt} empty dirs")

    for rel in ("data/01_input", "data/03_output", "data/database_text", "scratch"):
        f_cnt, d_cnt = _purge_expired(
            project_root / rel,
            max_age_hours=retention_hours,
            protected_names=PROTECTED_DATA_NAMES,
        )
        print(f"[Cleanup:{mode}] Purged {rel} (>{retention_hours:g}h): {f_cnt} files, {d_cnt} empty dirs")

    logs_dir = project_root / "logs"
    f_cnt, _ = _purge_expired(
        logs_dir,
        max_age_hours=24.0 * 7.0,
        protected_names=PROTECTED_LOG_NAMES,
    )
    if f_cnt > 0:
        print(f"[Cleanup:{mode}] Purged logs (>7d): {f_cnt} files")

    _cap_file_tail(logs_dir / "server_last_crash.txt")
    _cap_file_tail(logs_dir / "crash_history.txt")
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Startup preflight and storage maintenance.")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("preflight", help="Check Python dependencies and transformers compatibility")
    sub.add_parser("disable-quickedit", help="Disable Windows Console QuickEdit freeze hazard")

    p_clean = sub.add_parser("cleanup", help="Clean temp, data, scratch, and old logs")
    p_clean.add_argument("--mode", choices=["boot", "restart"], required=True)
    p_clean.add_argument("--root", type=Path, default=Path.cwd())

    sub.add_parser("timestamp", help="Print current UNIX epoch integer")

    args = parser.parse_args(argv)
    if args.command == "preflight":
        return run_preflight()
    if args.command == "disable-quickedit":
        disable_windows_quickedit()
        return 0
    if args.command == "cleanup":
        return run_cleanup(mode=args.mode, project_root=args.root.resolve())
    if args.command == "timestamp":
        print(int(time.time()))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
