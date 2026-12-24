"""
Which paths may be analysed. The REST API and the MCP tool both go through
resolve_analysis_path, so neither can be used to get around the other.
"""

from __future__ import annotations

import pathlib


class PathError(ValueError):
    """The path cannot be analysed."""


class PathNotAllowedError(PathError):
    """The path exists but is outside the allowed roots."""


def default_roots() -> list[pathlib.Path]:
    """Places that hold user data: the home directory, mounts and temp space."""
    roots = []
    home = pathlib.Path.home().resolve()
    if home != home.parent:  # some service accounts have "/" as their home
        roots.append(home)
    for extra in ("/Volumes", "/media", "/mnt", "/tmp", "/private/tmp"):
        path = pathlib.Path(extra)
        if path.exists():
            roots.append(path.resolve())
    return roots


def resolve_analysis_path(path: str) -> str:
    """
    Return the canonical form of *path*, or raise PathError.

    Symlinks are followed before the comparison, and the caller must hand the
    returned path (not the original) to the binary.
    """
    try:
        real = pathlib.Path(path).resolve(strict=True)
    except (OSError, ValueError, RuntimeError):
        raise PathError(f"Path does not exist or cannot be resolved: {path}") from None

    if not real.is_file() and not real.is_dir():
        raise PathError("Path must point to a regular file or directory")

    if not any(real.is_relative_to(root) for root in default_roots()):
        raise PathNotAllowedError(
            "Path is outside the allowed analysis roots "
            "(home directory, /Volumes, /media, /mnt, /tmp). "
            "Only user-owned locations may be analysed."
        )
    return str(real)
