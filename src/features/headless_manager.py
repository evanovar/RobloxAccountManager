"""
features/headless_manager.py
Core logic for the Headless Manager: lists running Roblox processes and
lets you hide/show their windows on demand.
"""

from __future__ import annotations

import threading
from typing import Callable

import win32con
import win32gui

import features.presence as presence_mod
from classes.roblox_api import RobloxAPI
from features.window_operations import show_window_async

_ENFORCE_INTERVAL = 1.0
SCAN_INTERVAL_MIN = 3.0
SCAN_INTERVAL_MAX = 60.0
SCAN_INTERVAL_DEFAULT = 10.0
SCAN_INTERVAL_SETTING = "headless_scan_interval_seconds"
AUTO_HIDE_SETTING = "headless_auto_hide_accounts"


def get_scan_interval(settings: dict | None = None) -> float:
    settings = settings if isinstance(settings, dict) else {}
    try:
        value = float(settings.get(SCAN_INTERVAL_SETTING, SCAN_INTERVAL_DEFAULT))
    except (TypeError, ValueError):
        return SCAN_INTERVAL_DEFAULT
    if value != value:
        return SCAN_INTERVAL_DEFAULT
    return max(SCAN_INTERVAL_MIN, min(SCAN_INTERVAL_MAX, value))


def get_auto_hide(settings: dict | None = None) -> set[str]:
    settings = settings if isinstance(settings, dict) else {}
    value = settings.get(AUTO_HIDE_SETTING, [])
    if not isinstance(value, list):
        return set()
    return {str(name) for name in value if isinstance(name, str) and name}


def set_auto_hide_value(current: set[str], usernames, enabled: bool) -> list[str]:
    # returns the new saved list, sorted so the file stays stable
    updated = set(current)
    for name in usernames:
        if enabled:
            updated.add(str(name))
        else:
            updated.discard(str(name))
    return sorted(updated, key=str.lower)


def _get_roblox_processes() -> dict:
    return presence_mod.get_roblox_processes()


def _get_roblox_hwnds_for_pid(pid: int, expected_titles: set[str] | None = None) -> list[int]:
    titles = expected_titles or {"Roblox"}
    hwnds = []
    for hwnd in presence_mod.get_windows_by_pid({pid}).get(pid, []):
        try:
            if win32gui.GetWindowText(hwnd) in titles:
                hwnds.append(hwnd)
        except Exception:
            pass
    return hwnds


def _window_titles(username: str | None, extra: set[str] | None = None) -> set[str]:
    titles = {"Roblox"}
    if username:
        titles.add(username)
    titles.update(extra or set())
    return titles


def hide_roblox_window(pid: int, username: str | None = None, extra_titles: set[str] | None = None) -> bool:
    titles = _window_titles(username, extra_titles)
    hwnds = _get_roblox_hwnds_for_pid(pid, titles)
    for hwnd in hwnds:
        try:
            show_window_async(hwnd, win32con.SW_HIDE)
            win32gui.PostMessage(hwnd, win32con.WM_SYSCOMMAND, win32con.SC_MINIMIZE, 0)
        except Exception:
            pass
    return bool(hwnds)


def show_roblox_window(pid: int, username: str | None = None, extra_titles: set[str] | None = None) -> bool:
    titles = _window_titles(username, extra_titles)
    hwnds = _get_roblox_hwnds_for_pid(pid, titles)
    for hwnd in hwnds:
        try:
            win32gui.PostMessage(hwnd, win32con.WM_SYSCOMMAND, win32con.SC_RESTORE, 0)
            show_window_async(hwnd, win32con.SW_SHOW)
        except Exception:
            pass
    return bool(hwnds)


_active_manager: "HeadlessManager | None" = None


def get_active_manager() -> "HeadlessManager | None":
    return _active_manager


class HeadlessManager:
    def __init__(
        self,
        on_update: Callable[[list[dict]], None],
        scan_interval: float = SCAN_INTERVAL_DEFAULT,
        manager=None,
        auto_hide: set[str] | None = None,
    ):
        self._on_update = on_update
        self._manager = manager
        # lowercase names, matched against the resolved username
        self._auto_hide: set[str] = {name.lower() for name in (auto_hide or set())}
        # pids the user showed by hand, auto hide leaves them alone
        self._shown_overrides: set[int] = set()
        self._scan_interval = max(SCAN_INTERVAL_MIN, scan_interval)
        self._stop_evt = threading.Event()
        self._scan_thread: threading.Thread | None = None
        self._enforce_thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._hidden_pids: set[int] = set()
        self._uid_cache: dict[int, str] = {}   # pid -> user_id
        self._name_cache: dict[str, str] = {}  # user_id -> username
        self._pid_username: dict[int, str] = {}  # pid -> username, for window title matching
        self._pid_titles: dict[int, set[str]] = {}  # pid -> extra titles, like the renamer note
        self._last_results: list[dict] = []

    def start(self) -> None:
        global _active_manager
        if self._scan_thread and self._scan_thread.is_alive():
            return
        self._stop_evt.clear()
        self._scan_thread = threading.Thread(target=self._scan_loop, daemon=True, name="HeadlessScan")
        self._scan_thread.start()
        self._enforce_thread = threading.Thread(target=self._enforce_loop, daemon=True, name="HeadlessEnforce")
        self._enforce_thread.start()
        _active_manager = self

    def stop(self, restore: bool = True) -> None:
        global _active_manager
        self._stop_evt.set()
        if self._scan_thread:
            self._scan_thread.join(timeout=2.0)
            self._scan_thread = None
        if self._enforce_thread:
            self._enforce_thread.join(timeout=2.0)
            self._enforce_thread = None
        if restore:
            self.restore_all()
        if _active_manager is self:
            _active_manager = None

    def set_scan_interval(self, seconds: float) -> None:
        self._scan_interval = max(SCAN_INTERVAL_MIN, min(SCAN_INTERVAL_MAX, float(seconds)))

    def set_auto_hide(self, usernames) -> None:
        with self._lock:
            self._auto_hide = {str(name).lower() for name in usernames}

    def is_auto_hide(self, username: str | None) -> bool:
        with self._lock:
            return bool(username) and username.lower() in self._auto_hide

    def hide_accounts_now(self, usernames) -> list[int]:
        names = {str(name).lower() for name in usernames if name}
        with self._lock:
            pids = sorted(pid for pid, user in self._pid_username.items() if user.lower() in names)
        for pid in pids:
            self.set_hidden(pid, True)
        return pids

    def rescan_now(self) -> None:
        threading.Thread(target=self._do_scan, daemon=True, name="HeadlessRescan").start()

    def set_hidden(self, pid: int, hidden: bool) -> None:
        with self._lock:
            if hidden:
                self._hidden_pids.add(pid)
                self._shown_overrides.discard(pid)
            else:
                self._hidden_pids.discard(pid)
                self._shown_overrides.add(pid)
            username = self._pid_username.get(pid)
            extra = set(self._pid_titles.get(pid, set()))
        if hidden:
            hide_roblox_window(pid, username, extra)
        else:
            show_roblox_window(pid, username, extra)

    def is_hidden(self, pid: int) -> bool:
        with self._lock:
            return pid in self._hidden_pids

    def get_hidden_pids(self) -> set[int]:
        with self._lock:
            return set(self._hidden_pids)

    def get_pid_username(self, pid: int) -> str | None:
        with self._lock:
            return self._pid_username.get(pid)

    def pause_hidden(self, pid: int) -> bool:
        with self._lock:
            if pid in self._hidden_pids:
                self._hidden_pids.discard(pid)
                return True
            return False

    def resume_hidden(self, pid: int) -> None:
        with self._lock:
            self._hidden_pids.add(pid)
            username = self._pid_username.get(pid)
            extra = set(self._pid_titles.get(pid, set()))
        hide_roblox_window(pid, username, extra)

    def restore_all(self) -> None:
        with self._lock:
            pids = list(self._hidden_pids)
            usernames = dict(self._pid_username)
            extras = {pid: set(titles) for pid, titles in self._pid_titles.items()}
            self._hidden_pids.clear()
        for pid in pids:
            show_roblox_window(pid, usernames.get(pid), extras.get(pid))

    def _enforce_loop(self) -> None:
        while not self._stop_evt.is_set():
            with self._lock:
                pids = list(self._hidden_pids)
                usernames = dict(self._pid_username)
                extras = {pid: set(titles) for pid, titles in self._pid_titles.items()}
            windows = presence_mod.get_windows_by_pid(set(pids))
            for pid in pids:
                titles = _window_titles(usernames.get(pid), extras.get(pid))
                for hwnd in windows.get(pid, []):
                    try:
                        if win32gui.GetWindowText(hwnd) not in titles:
                            continue
                        if win32gui.IsWindowVisible(hwnd):
                            show_window_async(hwnd, win32con.SW_HIDE)
                            win32gui.PostMessage(
                                hwnd,
                                win32con.WM_SYSCOMMAND,
                                win32con.SC_MINIMIZE,
                                0,
                            )
                    except Exception:
                        pass
            if self._stop_evt.wait(_ENFORCE_INTERVAL):
                break

    def _scan_loop(self) -> None:
        while not self._stop_evt.is_set():
            self._do_scan()
            if self._stop_evt.wait(self._scan_interval):
                break

    def _launch_records(self) -> dict:
        get_records = getattr(self._manager, "get_launch_records", None)
        if get_records is None:
            return {}
        try:
            return get_records()
        except Exception:
            return {}

    def _saved_account(self, user_id: str) -> tuple[str | None, str]:
        accounts = getattr(self._manager, "accounts", None)
        if not isinstance(accounts, dict):
            return None, ""
        for name, data in list(accounts.items()):
            if isinstance(data, dict) and str(data.get("user_id", "")) == user_id:
                return name, str(data.get("note", "") or "").strip()
        return None, ""

    def _resolve_user_id(self, pid: int, process, records: dict, used_logs: set[str]) -> str | None:
        # our own launches first, then the roblox logs
        tracker = presence_mod.get_process_tracker(process) if process is not None else ""
        record = records.get(tracker) if tracker else None
        if record:
            return str(record[0])
        return presence_mod._get_user_id_from_pid(pid, used_logs)

    def _do_scan(self) -> None:
        try:
            processes = _get_roblox_processes()
            pids = set(processes)
            with self._lock:
                self._hidden_pids &= pids
                self._shown_overrides &= pids
            self._uid_cache = {p: u for p, u in self._uid_cache.items() if p in pids}

            records = self._launch_records()
            used_logs: set[str] = set()
            results: list[dict] = []
            for pid in sorted(pids):
                user_id = self._uid_cache.get(pid)
                if user_id is None:
                    user_id = self._resolve_user_id(pid, processes[pid][1], records, used_logs)
                    if user_id:
                        self._uid_cache[pid] = str(user_id)
                if not user_id:
                    continue
                user_id = str(user_id)

                saved_name, note = self._saved_account(user_id)
                username = self._name_cache.get(user_id) or saved_name
                if not username:
                    username = RobloxAPI.get_username_from_user_id(user_id)
                if username:
                    self._name_cache[user_id] = username
                else:
                    continue

                with self._lock:
                    self._pid_username[pid] = username
                    # renamer may title the window with the note instead
                    self._pid_titles[pid] = {note} if note else set()
                    auto = (
                        username.lower() in self._auto_hide
                        and pid not in self._hidden_pids
                        and pid not in self._shown_overrides
                    )
                    if auto:
                        self._hidden_pids.add(pid)
                if auto:
                    print(f"[INFO] Headless Manager auto-hid {username} (PID {pid}).")
                    hide_roblox_window(pid, username, {note} if note else None)

                results.append({
                    "pid": pid,
                    "user_id": user_id,
                    "username": username,
                    "hidden": self.is_hidden(pid),
                    "auto_hide": self.is_auto_hide(username),
                })

            with self._lock:
                self._pid_username = {p: u for p, u in self._pid_username.items() if p in pids}
                self._pid_titles = {p: t for p, t in self._pid_titles.items() if p in pids}

            if results != self._last_results:
                self._last_results = [dict(row) for row in results]
                self._on_update(results)
        except Exception:
            pass
