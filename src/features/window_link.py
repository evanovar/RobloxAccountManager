import ctypes
import struct
import time
from ctypes import wintypes

import psutil
import pywintypes
import win32gui
import win32process

from features import presence

_ACCESS = 0x0006  # read and write

_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_kernel32.OpenFileMappingW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
_kernel32.OpenFileMappingW.restype = wintypes.HANDLE
_kernel32.MapViewOfFile.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.c_size_t]
_kernel32.MapViewOfFile.restype = ctypes.c_void_p
_kernel32.UnmapViewOfFile.argtypes = [ctypes.c_void_p]
_kernel32.CloseHandle.argtypes = [wintypes.HANDLE]


def _belongs_to(hwnd: int, pid: int) -> bool:
    try:
        return bool(win32gui.IsWindow(hwnd)) and win32process.GetWindowThreadProcessId(hwnd)[1] == pid
    except (pywintypes.error, OverflowError):
        return False


def _find_window(pids: list[int]) -> tuple[int, int] | None:
    windows = presence.get_windows_by_pid(set(pids))
    for pid in pids:
        for hwnd in windows.get(pid, []):
            try:
                if win32gui.GetClassName(hwnd) == "WINDOWSCLIENT":
                    return hwnd, pid
            except pywintypes.error:
                pass
    return None


def _repair(name: str, pids: list[int]) -> bool:
    mapping = _kernel32.OpenFileMappingW(_ACCESS, False, name)
    if not mapping:
        return True
    view = None
    try:
        view = _kernel32.MapViewOfFile(mapping, _ACCESS, 0, 0, 12)
        if not view:
            return True
        hwnd, pid = struct.unpack("<QI", ctypes.string_at(view, 12))
        if not hwnd or not pid or hwnd >> 32 or pid % 4:  # still starting, or a layout we don't know
            return True
        if _belongs_to(hwnd, pid):
            return True
        window = _find_window(pids)
        if window is None:
            return False
        ctypes.memmove(view, struct.pack("<QI", *window), 12)
        print(f"[INFO] Roblox was still linked to a closed window, now linked to PID:{window[1]}.")
        return True
    finally:
        if view:
            _kernel32.UnmapViewOfFile(view)
        _kernel32.CloseHandle(mapping)


def repair_window_link() -> None:
    # new clients crash if the window roblox remembers was closed
    try:
        for _ in range(10):
            clients: dict[str, list[int]] = {}
            processes = presence.get_roblox_processes(force=True)
            for pid in sorted(processes, key=lambda pid: processes[pid][0], reverse=True):
                try:
                    clients.setdefault(processes[pid][1].exe(), []).append(pid)
                except (OSError, psutil.Error):
                    pass
            if all([_repair(path.replace("\\", "_") + ".shm", pids) for path, pids in clients.items()]):
                return
            time.sleep(0.5)  # the last window is still closing
        print("[WARNING] A closed Roblox window is still shutting down, so this launch may fail.")
    except Exception as exc:
        print(f"[WARNING] Could not check the open Roblox windows: {type(exc).__name__}: {exc}")
