"""Safe descriptor-relative JSON config loading for the O3DE task runner."""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat
from typing import Any

MAX_CONFIG_BYTES = 64 * 1024

def load_config(root: Path, relative_path: str) -> dict[str, dict[str, Any]]:
    """Open each path component relative to pinned directory fds (POSIX only)."""
    if os.name != "posix" or not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY") or os.open not in os.supports_dir_fd:
        raise ValueError("safe descriptor-relative config access unavailable")
    if not isinstance(relative_path, str) or not relative_path or "\x00" in relative_path:
        raise ValueError("config path must be a safe relative path")
    parts = relative_path.split("/")
    if relative_path.startswith("/") or any(part in ("", ".", "..") for part in parts):
        raise ValueError("config path must be a safe relative path beneath --root")
    root = Path(root).resolve(strict=True)
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    current_fd = os.open(root, directory_flags)
    try:
        for part in parts[:-1]:
            next_fd = os.open(part, directory_flags, dir_fd=current_fd)
            os.close(current_fd)
            current_fd = next_fd
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW, dir_fd=current_fd)
    finally:
        os.close(current_fd)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_CONFIG_BYTES:
            raise ValueError("config must be a regular file no larger than 64 KiB")
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            data = stream.read(MAX_CONFIG_BYTES + 1)
        if len(data) > MAX_CONFIG_BYTES:
            raise ValueError("config exceeds 64 KiB")
        raw = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_pairs)
    finally:
        if fd >= 0:
            os.close(fd)
    if not isinstance(raw, dict) or set(raw) != {"tasks"} or not isinstance(raw["tasks"], dict):
        raise ValueError("config must contain only a tasks object")
    return raw["tasks"]


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate config key")
        result[key] = value
    return result


