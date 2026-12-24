"""
Which paths may be analysed. The REST API and the MCP tool both go through
resolve_analysis_path, so neither can be used to get around the other.
"""

from __future__ import annotations

import os
import pathlib

SCAN_ROOTS_VAR = "COMPRESTIMATOR_SCAN_ROOTS"

# Never accepted as a scan root, nor is anything inside them or above them.
_SYSTEM_DIRS = (
    "/bin",
    "/boot",
    "/dev",
    "/etc",
    "/lib",
    "/lib64",
    "/proc",
    "/root",
    "/run",
    "/sbin",
    "/sys",
    "/usr",
    "/var",
)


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


def parse_scan_roots(value: str) -> list[pathlib.Path]:
    """
    Parse the extra roots an administrator has allowed, such as Storage Scale
    mounts (colon-separated). Raises ValueError on any bad entry: a silently
    dropped mount would only show up later as a puzzling refusal.
    """
    # resolved too, since /etc and /var are links into /private on macOS
    system = {pathlib.Path(d) for d in _SYSTEM_DIRS}
    system |= {d.resolve() for d in system}

    roots = []
    for entry in filter(None, (part.strip() for part in value.split(os.pathsep))):
        problem = None
        root = pathlib.Path(entry)
        if not root.is_absolute():
            problem = "is not an absolute path"
        elif not root.is_dir():
            problem = "is not an existing directory"
        else:
            root = root.resolve()
            if any(root.is_relative_to(d) or d.is_relative_to(root) for d in system):
                problem = "is, or contains, a system directory"
        if problem:
            raise ValueError(f"{SCAN_ROOTS_VAR}: {entry!r} {problem}")
        roots.append(root)
    return roots


def resolve_analysis_path(
    path: str, extra_roots: list[pathlib.Path] | None = None
) -> str:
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

    roots = default_roots() + (extra_roots or [])
    if not any(real.is_relative_to(root) for root in roots):
        raise PathNotAllowedError(
            "Path is outside the allowed analysis roots "
            "(home directory, /Volumes, /media, /mnt, /tmp, and any listed in "
            f"{SCAN_ROOTS_VAR})."
        )
    return str(real)
