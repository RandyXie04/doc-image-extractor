# -*- coding: utf-8 -*-
from __future__ import annotations

import os
import re
import socket
import subprocess
import time
import types
from dataclasses import replace
from pathlib import Path
from typing import Dict

import pytest

import main as app_entrypoint
import src.scripts.startup_maintenance as sm
import src.web.app as web_app
from config import PATHS
from src.utils.file_guard import DEFAULT_PROTECTED_NAMES


def test_parse_major_minor_variants() -> None:
    assert sm._parse_major_minor("4.48.3") == (4, 48)
    assert sm._parse_major_minor("4.50.0") == (4, 50)
    assert sm._parse_major_minor("4.50rc1") == (4, 50)
    assert sm._parse_major_minor("5.0.0a1") == (5, 0)
    assert sm._parse_major_minor("invalid") == (0, 0)


def test_preflight_passes_when_all_modules_and_transformers_compatible(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert "surya" in sm.REQUIRED_PREFLIGHT_MODULES
    assert "torch" in sm.REQUIRED_PREFLIGHT_MODULES
    assert "transformers" in sm.REQUIRED_PREFLIGHT_MODULES

    fake_modules: Dict[str, types.ModuleType] = {}
    for name in sm.REQUIRED_PREFLIGHT_MODULES:
        mod = types.ModuleType(name)
        if name == "transformers":
            setattr(mod, "__version__", "4.48.3")
        fake_modules[name] = mod

    def fake_import(name: str) -> types.ModuleType:
        if name not in fake_modules:
            raise ImportError(f"No module named '{name}'")
        return fake_modules[name]

    monkeypatch.setattr(sm.importlib, "import_module", fake_import)
    assert sm.run_preflight() == 0


def test_preflight_fails_when_surya_missing(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def fake_import(name: str) -> types.ModuleType:
        if name == "surya":
            raise ImportError("No module named 'surya'")
        mod = types.ModuleType(name)
        if name == "transformers":
            setattr(mod, "__version__", "4.48.3")
        return mod

    monkeypatch.setattr(sm.importlib, "import_module", fake_import)
    rc = sm.run_preflight()
    captured = capsys.readouterr()
    assert rc == 1
    assert "surya" in captured.err


@pytest.mark.parametrize("bad_ver", ["4.50.0", "4.50rc1", "4.57.6", "5.1.0"])
def test_preflight_fails_on_incompatible_transformers_versions(
    bad_ver: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def fake_import(name: str) -> types.ModuleType:
        mod = types.ModuleType(name)
        if name == "transformers":
            setattr(mod, "__version__", bad_ver)
        return mod

    monkeypatch.setattr(sm.importlib, "import_module", fake_import)
    rc = sm.run_preflight()
    captured = capsys.readouterr()
    assert rc == 2
    assert "KeyError: 'encoder'" in captured.err


def test_cleanup_boot_vs_restart_and_protected_whitelist(tmp_path: Path) -> None:
    project_root = tmp_path / "proj"
    temp_dir = tmp_path / "temp_isolated"
    now = time.time()
    age_1h = now - 3600
    age_3h = now - (3 * 3600)
    age_30h = now - (30 * 3600)
    age_3d = now - (3 * 86400)
    age_8d = now - (8 * 86400)

    # 1. Restart mode: keep fresh (<2h) temp zip, purge stale (>2h) temp file
    temp_dir.mkdir(parents=True, exist_ok=True)
    fresh_temp = temp_dir / "recent_bundle.zip"
    stale_temp = temp_dir / "orphan_crop.png"
    fresh_temp.write_text("recent", encoding="utf-8")
    stale_temp.write_text("stale", encoding="utf-8")
    os.utime(fresh_temp, (age_1h, age_1h))
    os.utime(stale_temp, (age_3h, age_3h))

    # Populate data/, database_text/, scratch/, and logs/
    for rel in ("data/01_input", "data/03_output", "data/database_text", "scratch"):
        d = project_root / rel
        d.mkdir(parents=True, exist_ok=True)
        expired_doc = d / "expired_job.pdf"
        expired_doc.write_text("old", encoding="utf-8")
        os.utime(expired_doc, (age_30h, age_30h))

        keep_readme = d / "README.md"
        keep_readme.write_text("protected", encoding="utf-8")
        os.utime(keep_readme, (age_30h, age_30h))

    custom_tpl = project_root / "data/database_text/custom_templates/user_template.docx"
    custom_tpl.parent.mkdir(parents=True, exist_ok=True)
    custom_tpl.write_text("tpl", encoding="utf-8")
    os.utime(custom_tpl, (age_30h, age_30h))

    logs_dir = project_root / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    recent_crash = logs_dir / "crash_history.txt"
    recent_crash.write_text("3d crash", encoding="utf-8")
    os.utime(recent_crash, (age_3d, age_3d))

    expired_crash = logs_dir / "old_crash_archive.txt"
    expired_crash.write_text("8d crash", encoding="utf-8")
    os.utime(expired_crash, (age_8d, age_8d))

    logs_gitkeep = logs_dir / ".gitkeep"
    logs_gitkeep.write_text("", encoding="utf-8")
    os.utime(logs_gitkeep, (age_8d, age_8d))

    assert sm.run_cleanup(mode="restart", project_root=project_root, temp_dir_override=temp_dir) == 0
    assert fresh_temp.exists()
    assert not stale_temp.exists()
    assert custom_tpl.exists()
    assert recent_crash.exists()
    assert not expired_crash.exists()
    assert logs_gitkeep.exists()

    for rel in ("data/01_input", "data/03_output", "data/database_text", "scratch"):
        assert not (project_root / rel / "expired_job.pdf").exists()
        assert (project_root / rel / "README.md").exists()

    # 2. Boot mode: wipe entire temp_dir even if files are <2h old
    assert sm.run_cleanup(mode="boot", project_root=project_root, temp_dir_override=temp_dir) == 0
    assert not temp_dir.exists()


def test_zero_log_janitor_preserves_crash_txt_while_purging_dot_log(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert "crash_history.txt" in DEFAULT_PROTECTED_NAMES
    assert "server_last_crash.txt" in DEFAULT_PROTECTED_NAMES

    fake_root = tmp_path / "isolated_app"
    fake_paths = replace(
        PATHS,
        root=fake_root,
        data_dir=fake_root / "data",
        input_dir=fake_root / "data" / "01_input",
        output_dir=fake_root / "data" / "03_output",
        scratch_dir=fake_root / "scratch",
        temp_base=fake_root / "temp",
        logs_dir=fake_root / "logs",
    )
    fake_paths.logs_dir.mkdir(parents=True, exist_ok=True)

    age_3d = time.time() - (3 * 86400)
    dot_log = fake_paths.logs_dir / "debug_trace.log"
    crash_hist = fake_paths.logs_dir / "crash_history.txt"
    last_crash = fake_paths.logs_dir / "server_last_crash.txt"

    dot_log.write_text("ephemeral log", encoding="utf-8")
    crash_hist.write_text("crash entry", encoding="utf-8")
    last_crash.write_text("traceback entry", encoding="utf-8")
    os.utime(crash_hist, (age_3d, age_3d))
    os.utime(last_crash, (age_3d, age_3d))

    monkeypatch.setattr(web_app, "PATHS", fake_paths)
    web_app.run_full_cleanup()

    assert not dot_log.exists(), "Zero-Log janitor must delete *.log files when disk logging is off"
    assert crash_hist.exists(), "crash_history.txt must survive Zero-Log janitor"
    assert last_crash.exists(), "server_last_crash.txt must survive Zero-Log janitor"


def test_main_strict_port_aborts_on_occupied_port_and_records_crash(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(app_entrypoint, "root_dir", tmp_path)

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        occupied_port = int(sock.getsockname()[1])

        with pytest.raises(SystemExit) as exc_info:
            app_entrypoint.main([
                "--host",
                "127.0.0.1",
                "--port",
                str(occupied_port),
                "--strict-port",
                "--no-browser",
            ])

        assert exc_info.value.code == 1

    crash_file = tmp_path / "logs" / "server_last_crash.txt"
    assert crash_file.exists()
    assert str(occupied_port) in crash_file.read_text(encoding="utf-8")


def test_start_app_bat_crlf_ascii_labels_and_pythonpath_safety() -> None:
    bat_path = Path(__file__).resolve().parents[1] / "start_app.bat"
    raw = bat_path.read_bytes()

    crlf_count = raw.count(b"\r\n")
    lf_count = raw.count(b"\n")
    cr_count = raw.count(b"\r")
    assert crlf_count > 0
    assert crlf_count == lf_count == cr_count, "start_app.bat must strictly use Windows CRLF (\\r\\n)"
    assert all(b < 128 for b in raw), "start_app.bat must be pure ASCII to avoid codepage corruption"

    text = raw.decode("ascii")
    defined_labels = {
        m.group(1).upper()
        for m in re.finditer(r"(?m)^\s*:([A-Za-z0-9_]+)\s*$", text)
    }
    referenced_labels = {
        m.group(1).upper()
        for m in re.finditer(r"(?im)\b(?:goto|call)\s+:([A-Za-z0-9_]+)\b", text)
    }
    missing_labels = referenced_labels - defined_labels
    assert not missing_labels, f"Undefined batch labels referenced: {missing_labels}"
    assert "if defined PYTHONPATH (" not in text, "PYTHONPATH must avoid parenthesized block expansion"
    assert "--strict-port" in text
    assert "crash_history.txt" in text
    assert "crash_history.log" not in text

    if os.name == "nt" and sm.run_preflight() == 0:
        env = os.environ.copy()
        env["PYTHONPATH"] = r"C:\Program Files (x86)\VendorPkg"
        proc = subprocess.run(
            ["cmd.exe", "/c", str(bat_path), "--help"],
            cwd=str(bat_path.parent),
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert proc.returncode == 0, f"start_app.bat --help failed: {proc.stderr}\n{proc.stdout}"
        assert "--strict-port" in proc.stdout
