from __future__ import annotations

import base64
import json
import os
import re
import stat
import threading
import time
from typing import Callable

import psutil
import pywintypes
import win32con
import win32crypt
import win32file
import win32gui

from classes.operation_result import OperationResult, unexpected_result
from classes.roblox_api import RobloxAPI
from features import account_actions as actions, launch_monitor, presence

_CLOSED_GRACE = 4
_SESSION_FILES = ("RobloxCookies.dat", "appStorage.json")
_BACKUP_SUFFIX = ".ram-backup"
_COOKIE_RE = re.compile(rb"\.ROBLOSECURITY[\s=]+(_\|WARNING:-DO-NOT-SHARE-THIS\.[^\s;]+)")


def _storage_path(filename: str) -> str:
    local_appdata = os.getenv("LOCALAPPDATA", "")
    if not local_appdata:
        raise OSError("LOCALAPPDATA could not be located")
    return os.path.join(local_appdata, "Roblox", "LocalStorage", filename)


def read_cookie() -> str | None:
    try:
        handle = win32file.CreateFile(
            _storage_path("RobloxCookies.dat"),
            win32con.GENERIC_READ,
            win32con.FILE_SHARE_READ | win32con.FILE_SHARE_WRITE | win32con.FILE_SHARE_DELETE,
            None, win32con.OPEN_EXISTING, win32con.FILE_ATTRIBUTE_NORMAL, None,
        )
        try:
            raw = bytes(win32file.ReadFile(handle, win32file.GetFileSize(handle))[1])
        finally:
            handle.Close()
        data = base64.b64decode(json.loads(raw)["CookiesData"])
        plain = win32crypt.CryptUnprotectData(data, None, None, None, 0)[1]
    except (OSError, pywintypes.error, ValueError, KeyError, TypeError):
        return None
    match = _COOKIE_RE.search(plain)
    return match.group(1).decode("ascii", "ignore") if match else None


def _make_writable(path: str) -> None:
    if os.path.exists(path):
        os.chmod(path, stat.S_IREAD | stat.S_IWRITE)


def _restore_files(pending: list[tuple[str, bool]]) -> bool:
    for path, had_original in list(pending):
        backup = path + _BACKUP_SUFFIX
        try:
            if os.path.exists(backup):
                _make_writable(path)
                os.replace(backup, path)
            elif not had_original and os.path.exists(path):
                _make_writable(path)
                os.remove(path)
        except OSError as exc:
            print(f"[WARNING] Could not restore {os.path.basename(path)}: {exc}")
            continue
        pending.remove((path, had_original))
    return not pending


def _restore_with_retry(pending: list[tuple[str, bool]]) -> bool:
    for _ in range(10):
        if _restore_files(pending):
            return True
        time.sleep(0.5)
    return False


def restore_leftovers(while_running: bool = False) -> bool:
    try:
        paths = [_storage_path(name) for name in _SESSION_FILES]
    except OSError:
        return True
    pending = [(path, True) for path in paths if os.path.exists(path + _BACKUP_SUFFIX)]
    if not pending:
        return True
    if not while_running and actions.is_roblox_running():
        print("[WARNING] The previous Roblox app session will be restored once Roblox is closed.")
        return False
    restored = _restore_files(pending)
    if restored:
        print("[INFO] Restored the previous Roblox app session.")
    return restored


def _set_session_aside() -> list[tuple[str, bool]]:
    moved: list[tuple[str, bool]] = []
    try:
        for name in _SESSION_FILES:
            path = _storage_path(name)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            had_original = os.path.exists(path)
            if had_original:
                _move_aside(path)
            moved.append((path, had_original))
    except OSError:
        _restore_with_retry(moved)
        raise
    return moved


def _move_aside(path: str) -> None:
    for _ in range(9):
        try:
            os.replace(path, path + _BACKUP_SUFFIX)
            return
        except OSError:
            time.sleep(0.5)
    os.replace(path, path + _BACKUP_SUFFIX)


def _clients() -> dict[tuple[int, float], psutil.Process]:
    return {
        (pid, created): process
        for pid, (created, process) in presence.get_roblox_processes(force=True).items()
    }


def _hold_files() -> list[dict]:
    held: list[dict] = []
    try:
        for name in _SESSION_FILES:
            held.append(actions._lock_roblox_storage_file(name))
    except OSError:
        _release_files(held)
        raise
    return held


def _release_files(held: list[dict]) -> None:
    while held:
        actions._unlock_storage_file(held.pop())


def _has_window(clients: set[tuple[int, float]]) -> bool:
    windows = presence.get_windows_by_pid({pid for pid, _ in clients})
    for hwnd in (hwnd for hwnds in windows.values() for hwnd in hwnds):
        try:
            if win32gui.GetWindowText(hwnd) not in ("", "Default IME", "MSCTFIME UI"):
                return True
        except pywintypes.error:
            pass
    return False


def _watch_cookie(found: list[str], seen: set[str]) -> None:
    for _ in range(5):
        cookie = read_cookie()
        if cookie and cookie not in seen:
            seen.add(cookie)
            found.append(cookie)
        time.sleep(0.1)


def _is_game(process: psutil.Process) -> bool:
    try:
        command_line = " ".join(process.cmdline()).lower()
    except (OSError, psutil.Error):
        return False
    return "gameinfo:" in command_line or "placeid" in command_line


def _track_launcher(launchers: set[psutil.Process], launched_at: float) -> bool:
    for process in psutil.process_iter(["create_time"]):
        if (process.info["create_time"] or 0) < launched_at - 1 or process in launchers:
            continue
        try:
            command_line = " ".join(process.cmdline()).lower()
        except (OSError, psutil.Error):
            continue
        if "launchmode:app" in command_line:
            launchers.add(process)
    for process in list(launchers):
        try:
            launchers.update(process.children(recursive=True))
        except psutil.Error:
            pass
    return any(process.is_running() for process in launchers)


class _OpenAccounts:
    def __init__(self, manager, clients):
        self._manager = manager
        self.clients = set(clients)
        self.user_ids: set[str] = set()
        self.unknown = False
        used_logs: set[str] = set()
        for pid, _ in sorted(clients, key=lambda identity: identity[1]):
            user_id = presence._get_user_id_from_pid(pid, used_logs)
            if user_id:
                self.user_ids.add(str(user_id))
            else:
                self.unknown = True

    def owns(self, username, user_id) -> bool:
        if str(user_id) in self.user_ids:
            return True
        saved = username in self._manager.accounts or str(user_id) in presence._build_uid_map(self._manager)
        return self.unknown and saved


def _close_roblox(login_clients: set[tuple[int, float]]) -> None:
    processes = []
    for identity, process in _clients().items():
        if identity not in login_clients:
            continue
        try:
            process.kill()
            processes.append(process)
        except psutil.Error as exc:
            print(f"[WARNING] Could not close Roblox (PID {identity[0]}): {exc}")
    psutil.wait_procs(processes, timeout=5)
    if processes:
        print("[INFO] Closed the Roblox login window.")


def _wait_for_cookie(login_clients, open_accounts, held: list[dict], launched_at: float, timeout: float,) -> tuple[str | None, OperationResult | None]:
    started = time.monotonic()
    closed_at = None
    games: set[tuple[int, float]] = set()
    found: list[str] = []
    seen: set[str] = set()
    opened_at = None
    lookup_at = 0.0
    hinted = False
    launchers: set[psutil.Process] = set()
    launcher_closed_at = None

    while True:
        launcher_running = not login_clients and _track_launcher(launchers, launched_at)
        clients = _clients()
        for identity in set(clients) - open_accounts.clients - games - login_clients:
            if _is_game(clients[identity]):
                games.add(identity)
                continue
            if not login_clients:
                print(f"[INFO] Roblox opened after {time.monotonic() - started:.1f}s. Waiting for you to log in...")
            login_clients.add(identity)
        running = bool(login_clients & set(clients))

        now = time.monotonic()

        if held and login_clients:
            opened_at = opened_at or now
            if now - opened_at >= 20 or _has_window(login_clients):
                _release_files(held)
                print("[INFO] Login ready")

        if not login_clients and not hinted and now - started >= 10:
            hinted = True
            print("[INFO] Still waiting for Roblox. Your launcher may be updating or asking you to confirm the launch.")

        _watch_cookie(found, seen)

        if found and login_clients and not open_accounts.clients and not games:
            print("[SUCCESS] Roblox login detected.")
            return found[-1], None
        
        for cookie in list(found) if login_clients and now >= lookup_at else []:
            try:
                username, user_id = RobloxAPI.get_user_info_from_api(cookie)
            except Exception as exc:
                print(f"[WARNING] Could not check the login yet: {type(exc).__name__}")
                username, user_id = None, 0
            if not username or not user_id:
                lookup_at = time.monotonic() + 3
                continue
            found.remove(cookie)
            if not open_accounts.owns(username, user_id):
                print("[SUCCESS] Roblox login detected.")
                return cookie, None
            print(f"[INFO] Ignored a login for {username}, that account may already be open.")

        if running:
            closed_at = None
        elif login_clients:
            closed_at = closed_at or now
            if now - closed_at >= _CLOSED_GRACE:
                print("[INFO] Roblox was closed before a new login. No account was added.")
                return None, OperationResult.failure(
                    "APP_LOGIN_CLOSED", "Roblox Was Closed", "Roblox was closed before a login. No account was added.",
                )
        elif launchers and not launcher_running and now - (launcher_closed_at or now) >= _CLOSED_GRACE:
            print("[INFO] The launcher was closed before Roblox opened. No account was added.")
            return None, OperationResult.failure(
                "APP_LOGIN_CLOSED", "Launcher Was Closed", "The launcher was closed before Roblox opened. No account was added.",
            )
        elif now - started >= 180:
            print("[ERROR] Roblox did not open in time.")
            return None, OperationResult.failure(
                "APP_LOGIN_OPEN_TIMEOUT",
                "Roblox Did Not Open",
                "Roblox did not open in time. Check your Roblox Launcher setting, then try again.",
                retryable=True,
            )
        
        if launcher_running or not launchers:
            launcher_closed_at = None
        else:
            launcher_closed_at = launcher_closed_at or now

        if now - started >= timeout:
            print("[ERROR] The Roblox app login timed out.")
            return None, OperationResult.failure(
                "APP_LOGIN_TIMEOUT",
                "Login Timed Out",
                "No login was detected in time. No account was added.",
                retryable=True,
            )


def _run_login(manager, clients, timeout: float, notes: list[str]) -> tuple[str | None, OperationResult | None]:
    try:
        if not restore_leftovers(while_running=bool(clients)):
            raise OSError("A previous session backup could not be restored")
        pending = _set_session_aside()
    except OSError as exc:
        print(f"[ERROR] Could not back up the Roblox app session: {exc}")
        return None, OperationResult.failure(
            "APP_LOGIN_BACKUP_FAILED",
            "Roblox Session Could Not Be Backed Up",
            "Another program may be using the Roblox login files. No account was added.",
            detail=str(exc),
            retryable=True,
        )
    print("[INFO] Backed up the current Roblox app session.")

    login_clients: set[tuple[int, float]] = set()
    held: list[dict] = []
    try:
        if clients:
            try:
                held = _hold_files()
            except OSError as exc:
                print(f"[ERROR] Could not lock the login files: {exc}")
                return None, OperationResult.failure(
                    "APP_LOGIN_LOCK_FAILED",
                    "Login Files Could Not Be Locked",
                    "An open Roblox window is using the login files. Try again in a moment.",
                    detail=str(exc),
                    retryable=True,
                )
        open_accounts = _OpenAccounts(manager, clients)
        if clients:
            print(f"[INFO] Keeping {len(clients)} open Roblox window(s) running.")
            print("[INFO] If your launcher asks, choose to launch a new instance, not to close Roblox.")
        settings = actions.load_ui_settings()
        launcher = settings.get("roblox_launcher", "default")
        print(f"[INFO] Opening the Roblox app login (launcher: {launcher})...")
        launched_at = time.time()
        launched = RobloxAPI._execute_launch(
            "roblox-player:1+launchmode:app+robloxLocale:en_us+gameLocale:en_us",
            launcher, settings.get("custom_roblox_launcher_path", ""),
        )
        if not launched:
            print(f"[ERROR] Roblox could not be opened: {launched.code}")
            return None, launched
        return _wait_for_cookie(login_clients, open_accounts, held, launched_at, timeout)
    finally:
        try:
            _close_roblox(login_clients)
        finally:
            _release_files(held)
            if _restore_with_retry(pending):
                print("[INFO] Restored the previous Roblox app session.")
            else:
                print("[ERROR] The previous Roblox app session could not be restored yet.")
                notes.append(
                    "The previous Roblox app session could not be restored yet. "
                    "RAM will try again the next time it starts."
                )


def _capture_cookie(manager, timeout: float, notes: list[str]) -> tuple[str | None, OperationResult | None]:
    session = actions._mr_handle if actions.is_multi_roblox_running() else None
    if session is None and _clients():
        print("[WARNING] Roblox is open and Multi Roblox is off, so a login window cannot open.")
        return None, OperationResult.failure(
            "APP_LOGIN_ROBLOX_OPEN",
            "Multi Roblox Is Off",
            "Roblox is open and Multi Roblox is off, so a second window cannot open for the login.\n\n"
            "Close Roblox and try again. To log in while games are open, turn Multi Roblox on "
            "before starting them. Only Handle64 mode can be turned on while Roblox is open.",
        )
    if session is None:
        return _run_login(manager, {}, timeout, notes)

    ready = launch_monitor.wait_for_launch_slot(session)
    if not ready:
        print(f"[ERROR] Multi Roblox is not ready: {ready.code}")
        return None, ready
    paused = actions.pause_storage_locks()
    try:
        return _run_login(manager, _clients(), timeout, notes)
    finally:
        if paused is not None and not actions.resume_storage_locks(paused):
            notes.append("Multi Roblox could not protect the login files again. Turn it off and on before launching.")


def login(manager, timeout: float = 300) -> OperationResult:
    if not launch_monitor.LAUNCH_LOCK.acquire(blocking=False):
        print("[WARNING] Another Roblox launch or login is still in progress.")
        return OperationResult.failure(
            "ROBLOX_LAUNCH_IN_PROGRESS",
            "Roblox Launch In Progress",
            "Wait for the current Roblox launch or login to finish, then try again.",
            retryable=True,
        )
    notes: list[str] = []
    try:
        cookie, failure = _capture_cookie(manager, timeout, notes)
    finally:
        launch_monitor.LAUNCH_LOCK.release()

    if cookie:
        print("[INFO] Checking the login and saving the account...")
        result = manager.import_cookie_account_result(cookie)
    else:
        result = failure
    if not notes:
        return result

    message = "\n\n".join([result.message, *notes])
    if result:
        return OperationResult.success(message, data=result.data)
    return OperationResult.failure("APP_LOGIN_CLEANUP_FAILED", result.title, message, detail=result.detail)


def add_account_app(manager, on_done: Callable[[bool, OperationResult], None] = lambda *_: None) -> None:
    def _worker():
        try:
            result = login(manager)
        except Exception as exc:
            print(f"[ERROR] add_account_app: {type(exc).__name__}: {exc}")
            result = unexpected_result("Adding account through the Roblox app", exc)
        on_done(bool(result), result)

    threading.Thread(target=_worker, daemon=True, name="add-account-app").start()
