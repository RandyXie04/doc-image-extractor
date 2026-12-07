from __future__ import annotations

import json
import sys
import threading
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from src.scripts import native_dialog


class _FakeUser32:
    """Minimal fake Win32 user32 library recording Z-order and foreground calls."""

    def __init__(self, fg_hwnd: int = 999, fg_tid: int = 200, dlg_tid: int = 300, raise_on_fg: bool = False) -> None:
        self.calls: list[tuple[str, tuple[object, ...]]] = []
        self._fg_hwnd = fg_hwnd
        self._fg_tid = fg_tid
        self._dlg_tid = dlg_tid
        self._raise_on_fg = raise_on_fg

    def SetWindowPos(self, hwnd: int, insert_after: int, x: int, y: int, cx: int, cy: int, flags: int) -> int:
        self.calls.append(("SetWindowPos", (hwnd, insert_after, flags)))
        return 1

    def GetForegroundWindow(self) -> int:
        self.calls.append(("GetForegroundWindow", ()))
        return self._fg_hwnd

    def GetWindowThreadProcessId(self, hwnd: int, pid_ptr: object) -> int:
        if hwnd == self._fg_hwnd:
            return self._fg_tid
        return self._dlg_tid

    def AttachThreadInput(self, id_attach: int, id_attach_to: int, attach: bool) -> int:
        self.calls.append(("AttachThreadInput", (id_attach, id_attach_to, attach)))
        return 1

    def BringWindowToTop(self, hwnd: int) -> int:
        self.calls.append(("BringWindowToTop", (hwnd,)))
        return 1

    def SetForegroundWindow(self, hwnd: int) -> int:
        self.calls.append(("SetForegroundWindow", (hwnd,)))
        if self._raise_on_fg:
            raise RuntimeError("SetForegroundWindow blocked")
        return 1


class _FakeKernel32:
    def __init__(self, cur_tid: int = 100) -> None:
        self._cur_tid = cur_tid

    def GetCurrentThreadId(self) -> int:
        return self._cur_tid


def test_promote_dialog_window_call_order_and_topmost_release() -> None:
    user32 = _FakeUser32(fg_hwnd=999, fg_tid=200, dlg_tid=300)
    kernel32 = _FakeKernel32(cur_tid=100)

    native_dialog._promote_dialog_window(dlg_hwnd=555, owner_hwnd=111, user32=user32, kernel32=kernel32)

    swp_calls = [c[1] for c in user32.calls if c[0] == "SetWindowPos"]
    assert swp_calls == [
        (111, native_dialog._HWND_NOTOPMOST, native_dialog._SWP_NOMOVE | native_dialog._SWP_NOSIZE | native_dialog._SWP_NOACTIVATE),
        (555, native_dialog._HWND_TOPMOST, native_dialog._SWP_NOMOVE | native_dialog._SWP_NOSIZE | native_dialog._SWP_SHOWWINDOW),
        (555, native_dialog._HWND_NOTOPMOST, native_dialog._SWP_NOMOVE | native_dialog._SWP_NOSIZE | native_dialog._SWP_SHOWWINDOW),
    ]

    call_names = [c[0] for c in user32.calls]
    assert call_names == [
        "SetWindowPos",
        "SetWindowPos",
        "SetWindowPos",
        "GetForegroundWindow",
        "AttachThreadInput",
        "AttachThreadInput",
        "BringWindowToTop",
        "SetForegroundWindow",
        "AttachThreadInput",
        "AttachThreadInput",
    ]
    attach_calls = [c[1] for c in user32.calls if c[0] == "AttachThreadInput"]
    assert attach_calls == [
        (100, 200, True),
        (300, 200, True),
        (300, 200, False),
        (100, 200, False),
    ]


def test_promote_dialog_window_detaches_threads_on_error() -> None:
    user32 = _FakeUser32(fg_hwnd=999, fg_tid=200, dlg_tid=100, raise_on_fg=True)
    kernel32 = _FakeKernel32(cur_tid=100)

    native_dialog._promote_dialog_window(dlg_hwnd=555, owner_hwnd=111, user32=user32, kernel32=kernel32)

    attach_calls = [c[1] for c in user32.calls if c[0] == "AttachThreadInput"]
    assert attach_calls == [(100, 200, True), (100, 200, False)]


def test_main_success_and_watcher_lifecycle(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    src = tmp_path / "source.docx"
    src.write_bytes(b"docx-bytes")
    dest = tmp_path / "saved.docx"

    events: list[tuple[object, ...]] = []
    captured_stop_events: list[threading.Event] = []

    fake_root = MagicMock()
    fake_root.winfo_id.return_value = 1234
    fake_root.withdraw.side_effect = lambda: events.append(("withdraw",))
    fake_root.attributes.side_effect = lambda *args: events.append(("attributes", *args))
    fake_root.update_idletasks.side_effect = lambda: events.append(("update_idletasks",))
    fake_root.focus_force.side_effect = lambda: events.append(("focus_force",))
    fake_root.destroy.side_effect = lambda: events.append(("destroy",))

    def fake_asksaveasfilename(**kwargs: object) -> str:
        events.append(("asksaveasfilename", kwargs.get("parent") is fake_root))
        return str(dest)

    def fake_watcher(owner_hwnd: int, stop_event: threading.Event, **kwargs: object) -> None:
        events.append(("watcher_started", owner_hwnd, stop_event.is_set()))
        captured_stop_events.append(stop_event)
        return None

    monkeypatch.setattr(native_dialog.tk, "Tk", lambda: fake_root)
    monkeypatch.setattr(native_dialog.filedialog, "asksaveasfilename", fake_asksaveasfilename)
    monkeypatch.setattr(native_dialog, "_get_root_top_hwnd", lambda _r: 4321)
    monkeypatch.setattr(native_dialog, "_start_dialog_foreground_watcher", fake_watcher)
    monkeypatch.setattr(sys, "argv", ["native_dialog.py", str(src), "output.docx"])

    native_dialog.main()

    out = json.loads(capsys.readouterr().out.strip())
    assert out == {"status": "success", "saved_path": str(dest)}
    assert dest.read_bytes() == b"docx-bytes"

    dialog_idx = next(i for i, e in enumerate(events) if e[0] == "asksaveasfilename")
    pre_dialog_events = events[:dialog_idx]
    assert ("attributes", "-topmost", True) in pre_dialog_events
    assert ("attributes", "-topmost", False) not in pre_dialog_events
    assert ("focus_force",) not in pre_dialog_events
    assert ("watcher_started", 4321, False) in pre_dialog_events
    assert len(captured_stop_events) == 1
    assert captured_stop_events[0].is_set() is True


def test_main_cancelled_sets_stop_event(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    src = tmp_path / "source.md"
    src.write_text("# hello", encoding="utf-8")

    captured_stop_events: list[threading.Event] = []
    fake_root = MagicMock()
    fake_root.winfo_id.return_value = 1234

    def fake_watcher(owner_hwnd: int, stop_event: threading.Event, **kwargs: object) -> None:
        captured_stop_events.append(stop_event)
        return None

    monkeypatch.setattr(native_dialog.tk, "Tk", lambda: fake_root)
    monkeypatch.setattr(native_dialog.filedialog, "asksaveasfilename", lambda **_kw: "")
    monkeypatch.setattr(native_dialog, "_get_root_top_hwnd", lambda _r: 1234)
    monkeypatch.setattr(native_dialog, "_start_dialog_foreground_watcher", fake_watcher)
    monkeypatch.setattr(sys, "argv", ["native_dialog.py", str(src), "output.md"])

    native_dialog.main()

    out = json.loads(capsys.readouterr().out.strip())
    assert out["status"] == "cancelled"
    assert len(captured_stop_events) == 1
    assert captured_stop_events[0].is_set() is True


def test_main_cli_validation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["native_dialog.py"])
    native_dialog.main()
    out1 = json.loads(capsys.readouterr().out.strip())
    assert out1["status"] == "error"

    missing = tmp_path / "missing.zip"
    monkeypatch.setattr(sys, "argv", ["native_dialog.py", str(missing), "missing.zip"])
    native_dialog.main()
    out2 = json.loads(capsys.readouterr().out.strip())
    assert out2["status"] == "error"
