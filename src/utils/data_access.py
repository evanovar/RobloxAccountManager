import os
import subprocess

import pywintypes
import win32api
import win32con
import win32security

_OWNER_RIGHTS = "S-1-3-4"
_SKIPPED_FOLDERS = {"chromium", "logs", "crash_logs"}


def _user_sid() -> str:
    token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    return win32security.ConvertSidToStringSid(win32security.GetTokenInformation(token, win32security.TokenUser)[0])


def _is_locked(path: str, user: str) -> bool:
    try:
        dacl = win32security.GetNamedSecurityInfo(
            path, win32security.SE_FILE_OBJECT, win32security.DACL_SECURITY_INFORMATION,
        ).GetSecurityDescriptorDacl()
    except pywintypes.error as exc:
        return exc.winerror == 5
    if dacl is None:
        return False
    sids = {win32security.ConvertSidToStringSid(dacl.GetAce(index)[-1]) for index in range(dacl.GetAceCount())}
    return _OWNER_RIGHTS in sids and user not in sids


def find_locked(folder: str, user: str) -> list[str]:
    paths = [folder]
    for root, folders, files in os.walk(folder):
        folders[:] = [name for name in folders if name.lower() not in _SKIPPED_FOLDERS]
        paths.extend(os.path.join(root, name) for name in folders + files)
    return [path for path in paths if _is_locked(path, user)]


def _unlock(folder: str, user: str) -> None:
    icacls = os.path.join(win32api.GetSystemDirectory(), "icacls.exe")
    subprocess.run(
        [icacls, folder, "/grant", f"*{user}:(OI)(CI)F", "/T", "/C", "/Q"],
        capture_output=True, timeout=60, creationflags=subprocess.CREATE_NO_WINDOW,
    )


def unlock_data_dir(folder: str) -> bool:
    try:
        user = _user_sid()
        if not os.path.isdir(folder) or not find_locked(folder, user):
            return True
        _unlock(folder, user)
        locked = find_locked(folder, user)
    except (OSError, subprocess.SubprocessError, pywintypes.error) as exc:
        print(f"[WARNING] Could not unlock the saved files: {exc}")
        return False
    if locked:
        print(f"[WARNING] Some saved files are still locked: {', '.join(os.path.basename(path) for path in locked)}")
        return False
    print("[SUCCESS] Unlocked RAM's saved files.")
    return True
