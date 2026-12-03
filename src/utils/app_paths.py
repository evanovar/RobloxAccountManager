"""
Shared filesystem paths for source runs and PyInstaller builds.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

from utils.atomic_io import write_json_atomic


def get_project_root() -> str:
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    source_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if os.path.basename(source_root).casefold() == "src":
        return os.path.dirname(source_root)
    return source_root


def get_app_dir() -> str:
    return get_project_root()


def get_bundle_root() -> str:
    if getattr(sys, "frozen", False):
        return getattr(sys, "_MEIPASS", get_project_root())
    return get_project_root()


def get_resource_path(*parts: str) -> str:
    return os.path.join(get_bundle_root(), *parts)


DATA_DIR_ENV = "RAM_DATA_DIR"
DATA_DIR_OPTION = "--data-dir"
_active_data_dir: str | None = None


def _profile_config_dir() -> str:
    local = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~/AppData/Local")
    return os.path.join(local, "Evanovar", "RobloxAccountManager")


def get_default_data_dir() -> str:
    return os.path.join(_profile_config_dir(), "AccountManagerData")


def _profile_config_path() -> str:
    return os.path.join(_profile_config_dir(), "profile.json")


def get_preferred_data_dir() -> str:
    try:
        with open(_profile_config_path(), encoding="utf-8") as handle:
            config = json.load(handle)
        path = config.get("data_dir") if isinstance(config, dict) else None
        if isinstance(path, str) and os.path.isabs(path):
            return path
    except (OSError, ValueError):
        pass
    return get_default_data_dir()


def set_preferred_data_dir(path: str | None) -> None:
    if path is not None:
        path = os.path.abspath(path)
        config_dir = Path(_profile_config_dir()).resolve()
        selected = Path(path).resolve()
        if selected == config_dir or selected in config_dir.parents:
            raise ValueError("Choose a dedicated profile folder.")
        with tempfile.TemporaryFile(dir=path):
            pass
    write_json_atomic(_profile_config_path(), {"data_dir": path}, fsync=True)


def get_data_dir_override() -> str | None:
    override = os.environ.get(DATA_DIR_ENV, "").strip()
    if override:
        return os.path.abspath(os.path.expandvars(os.path.expanduser(override)))
    return None


def resolve_data_dir() -> str:
    return get_data_dir_override() or get_preferred_data_dir()


def get_data_dir() -> str:
    return _active_data_dir or resolve_data_dir()


def initialize_data_dir() -> str | None:
    global _active_data_dir
    _active_data_dir = resolve_data_dir()
    default = get_default_data_dir()
    if get_data_dir_override() or _active_data_dir != default:
        return None

    legacy = os.path.join(get_project_root(), "AccountManagerData")
    marker = os.path.join(_profile_config_dir(), "default-profile-initialized")
    if os.path.exists(marker):
        return None

    try:
        os.makedirs(os.path.dirname(default), exist_ok=True)
        if not os.path.exists(default) and os.path.isdir(legacy):
            with tempfile.TemporaryDirectory(prefix=".profile-import-", dir=os.path.dirname(default)) as stage:
                copied = os.path.join(stage, "profile")
                shutil.copytree(legacy, copied)
                try:
                    os.rename(copied, default)
                except OSError:
                    if not os.path.isdir(default):
                        raise
        with open(marker, "ab"):
            pass
    except OSError as exc:
        if not os.path.isdir(default) and os.path.isdir(legacy):
            _active_data_dir = legacy
        return f"Could not initialize the default data folder: {exc}. Active folder: {_active_data_dir}"
    return None


def apply_data_dir_argument(argv: list[str]) -> list[str]:
    remaining = []
    index = 1
    remaining.extend(argv[:1])
    while index < len(argv):
        argument = argv[index]
        if argument == DATA_DIR_OPTION:
            value = argv[index + 1].strip() if index + 1 < len(argv) else ""
            index += 2
        elif argument.startswith(DATA_DIR_OPTION + "="):
            value = argument[len(DATA_DIR_OPTION) + 1:].strip()
            index += 1
        else:
            remaining.append(argument)
            index += 1
            continue
        if value:
            os.environ[DATA_DIR_ENV] = value
        else:
            print(f"[WARNING] {DATA_DIR_OPTION} needs a folder path and was ignored.", file=sys.stderr)
    return remaining
