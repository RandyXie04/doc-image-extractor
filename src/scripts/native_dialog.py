from __future__ import annotations

import ctypes
from ctypes import wintypes
import io
import json
import os
import shutil
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog
from typing import Any

# Force UTF-8 encoding on stdout for cross-platform and non-ASCII file paths
if sys.stdout.encoding != 'utf-8':
    try:
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8')  # type: ignore[attr-defined]
    except Exception:
        pass

_GA_ROOT = 2
_HWND_TOPMOST = -1
_HWND_NOTOPMOST = -2
_SWP_NOSIZE = 0x0001
_SWP_NOMOVE = 0x0002
_SWP_NOACTIVATE = 0x0010
_SWP_SHOWWINDOW = 0x0040
_DIALOG_CLASS_NAME = "#32770"

_WINFUNCTYPE = getattr(ctypes, "WINFUNCTYPE", None)
_ENUM_WINDOWS_PROC = (
    _WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    if _WINFUNCTYPE is not None
    else None
)


def _get_win32_apis() -> tuple[Any, Any] | None:
    """Return configured Win32 (user32, kernel32) DLL handles on Windows."""
    if os.name != "nt":
        return None
    windll = getattr(ctypes, "windll", None)
    if windll is None or _ENUM_WINDOWS_PROC is None:
        return None

    user32 = windll.user32
    kernel32 = windll.kernel32

    user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetAncestor.restype = wintypes.HWND

    user32.EnumWindows.argtypes = [_ENUM_WINDOWS_PROC, wintypes.LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL

    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL

    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD

    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.restype = ctypes.c_int

    user32.SetWindowPos.argtypes = [
        wintypes.HWND,
        wintypes.HWND,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    ]
    user32.SetWindowPos.restype = wintypes.BOOL

    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wintypes.HWND

    user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
    user32.AttachThreadInput.restype = wintypes.BOOL

    user32.BringWindowToTop.argtypes = [wintypes.HWND]
    user32.BringWindowToTop.restype = wintypes.BOOL

    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL

    kernel32.GetCurrentThreadId.argtypes = []
    kernel32.GetCurrentThreadId.restype = wintypes.DWORD

    return user32, kernel32


def _get_root_top_hwnd(root: tk.Tk, user32: Any | None = None) -> int:
    """Resolve the top-level Win32 HWND for a Tk root window."""
    widget_hwnd = int(root.winfo_id())
    if os.name != "nt":
        return widget_hwnd
    try:
        api_user32 = user32
        if api_user32 is None:
            apis = _get_win32_apis()
            if apis is None:
                return widget_hwnd
            api_user32 = apis[0]
        top_hwnd = api_user32.GetAncestor(widget_hwnd, _GA_ROOT)
        return int(top_hwnd) if top_hwnd else widget_hwnd
    except Exception:
        return widget_hwnd


def _find_visible_dialog_hwnd(pid: int, user32: Any) -> int | None:
    """Locate a visible Win32 standard dialog (#32770) owned by `pid`."""
    if _ENUM_WINDOWS_PROC is None:
        return None

    matched_hwnd: list[int] = []
    buf = ctypes.create_unicode_buffer(64)

    @_ENUM_WINDOWS_PROC
    def _enum_proc(hwnd: int, _lparam: int) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True
        proc_id = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(proc_id))
        if proc_id.value != pid:
            return True
        length = user32.GetClassNameW(hwnd, buf, len(buf))
        if length > 0 and buf.value == _DIALOG_CLASS_NAME:
            matched_hwnd.append(int(hwnd))
            return False
        return True

    user32.EnumWindows(_enum_proc, 0)
    return matched_hwnd[0] if matched_hwnd else None


def _promote_dialog_window(dlg_hwnd: int, owner_hwnd: int, user32: Any, kernel32: Any) -> None:
    """Bring the native dialog to the foreground without locking Always-on-Top."""
    try:
        # Clear owner's WS_EX_TOPMOST first so Windows does not re-apply topmost to owned dialog.
        if owner_hwnd:
            user32.SetWindowPos(
                owner_hwnd,
                _HWND_NOTOPMOST,
                0,
                0,
                0,
                0,
                _SWP_NOMOVE | _SWP_NOSIZE | _SWP_NOACTIVATE,
            )

        user32.SetWindowPos(
            dlg_hwnd,
            _HWND_TOPMOST,
            0,
            0,
            0,
            0,
            _SWP_NOMOVE | _SWP_NOSIZE | _SWP_SHOWWINDOW,
        )
        user32.SetWindowPos(
            dlg_hwnd,
            _HWND_NOTOPMOST,
            0,
            0,
            0,
            0,
            _SWP_NOMOVE | _SWP_NOSIZE | _SWP_SHOWWINDOW,
        )

        fg_hwnd = user32.GetForegroundWindow()
        fg_tid = int(user32.GetWindowThreadProcessId(fg_hwnd, None)) if fg_hwnd else 0
        dlg_tid = int(user32.GetWindowThreadProcessId(dlg_hwnd, None))
        cur_tid = int(kernel32.GetCurrentThreadId())

        attached_pairs: list[tuple[int, int]] = []
        try:
            if fg_tid and fg_tid != cur_tid:
                if user32.AttachThreadInput(cur_tid, fg_tid, True):
                    attached_pairs.append((cur_tid, fg_tid))
            if fg_tid and dlg_tid and dlg_tid != cur_tid and dlg_tid != fg_tid:
                if user32.AttachThreadInput(dlg_tid, fg_tid, True):
                    attached_pairs.append((dlg_tid, fg_tid))

            user32.BringWindowToTop(dlg_hwnd)
            user32.SetForegroundWindow(dlg_hwnd)
        finally:
            for src_tid, dst_tid in reversed(attached_pairs):
                try:
                    user32.AttachThreadInput(src_tid, dst_tid, False)
                except Exception:
                    pass
    except Exception:
        pass


def _start_dialog_foreground_watcher(
    owner_hwnd: int,
    stop_event: threading.Event,
    timeout_s: float = 3.0,
    poll_interval_s: float = 0.025,
) -> threading.Thread | None:
    """Spawn a daemon watcher that promotes the native Save-As dialog once visible."""
    apis = _get_win32_apis()
    if apis is None:
        return None
    user32, kernel32 = apis
    pid = os.getpid()

    def _watch() -> None:
        deadline = time.monotonic() + timeout_s
        while not stop_event.is_set() and time.monotonic() < deadline:
            try:
                dlg_hwnd = _find_visible_dialog_hwnd(pid, user32)
                if dlg_hwnd:
                    _promote_dialog_window(dlg_hwnd, owner_hwnd, user32, kernel32)
                    return
            except Exception:
                return
            stop_event.wait(poll_interval_s)

    thread = threading.Thread(target=_watch, name="native-dialog-zorder-watcher", daemon=True)
    thread.start()
    return thread


def main():
    if len(sys.argv) < 3:
        print(json.dumps({"status": "error", "message": "參數不足，需提供來源路徑與建議檔名"}, ensure_ascii=False))
        return

    source_path = sys.argv[1]
    suggested_filename = sys.argv[2]

    if not os.path.exists(source_path):
        print(json.dumps({"status": "error", "message": f"來源檔案不存在: {source_path}"}, ensure_ascii=False))
        return

    root = None
    stop_event = threading.Event()
    watcher_thread: threading.Thread | None = None
    try:
        root = tk.Tk()
        root.withdraw()
        # Keep owner temporarily topmost until the Win32 #32770 dialog spawns,
        # then the watcher promotes the dialog to foreground and releases topmost
        # on both owner and dialog (BUG-002 / BUG-019).
        root.attributes('-topmost', True)
        root.update_idletasks()

        owner_hwnd = _get_root_top_hwnd(root)
        watcher_thread = _start_dialog_foreground_watcher(owner_hwnd, stop_event)

        ext = suggested_filename.split(".")[-1] if "." in suggested_filename else "*"
        type_label = f"{ext.upper()} 文件" if ext != "*" else "所有檔案"

        file_path = filedialog.asksaveasfilename(
            parent=root,
            title="請選擇儲存位置與檔名",
            initialfile=suggested_filename,
            defaultextension=f".{ext}" if ext != "*" else None,
            filetypes=[(type_label, f"*.{ext}"), ("所有檔案", "*.*")]
        )

        if file_path:
            # Copy source file to selected destination
            shutil.copy2(source_path, file_path)
            print(json.dumps({"status": "success", "saved_path": file_path}, ensure_ascii=False))
        else:
            print(json.dumps({"status": "cancelled", "message": "使用者取消另存新檔"}, ensure_ascii=False))

    except Exception as e:
        print(json.dumps({"status": "error", "message": str(e)}, ensure_ascii=False))
    finally:
        stop_event.set()
        if watcher_thread is not None:
            try:
                watcher_thread.join(timeout=0.2)
            except Exception:
                pass
        if root:
            try:
                root.destroy()
            except Exception:
                pass

if __name__ == "__main__":
    main()
