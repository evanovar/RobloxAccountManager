"""
Atomic JSON file writes.
"""

from __future__ import annotations

import json
import os
import tempfile


def write_json_atomic(path: str, data, prefix: str = ".atomic.", fsync: bool = False) -> None:
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    descriptor, temp_path = tempfile.mkstemp(prefix=prefix, suffix=".tmp", dir=directory)
    try:
        try:
            handle = os.fdopen(descriptor, "w", encoding="utf-8")
        except BaseException:
            os.close(descriptor)
            raise
        with handle:
            json.dump(data, handle, indent=2)
            if fsync:
                handle.flush()
                os.fsync(handle.fileno())
        _keep_locked_file(path)
        os.replace(temp_path, path)
    except BaseException:
        try:
            os.remove(temp_path)
        except OSError:
            pass
        raise


def _keep_locked_file(path: str) -> None:
    if not os.path.isfile(path):
        return
    try:
        with open(path, "rb"):
            return
    except PermissionError:
        pass
    except OSError:
        return
    target, number = path + ".locked", 1
    while os.path.exists(target):
        number += 1
        target = f"{path}.locked{number}"
    os.replace(path, target)
    
    print(f"[WARNING] {os.path.basename(path)} is locked by Windows. It was kept as {os.path.basename(target)}.")


def quarantine_corrupt(path: str) -> None:
    target = path + ".corrupt"
    try:
        os.replace(path, target)
    except OSError:
        return
    print(
        f"[WARNING] {os.path.basename(path)} could not be read. "
        f"It was moved to {os.path.basename(target)}."
    )
