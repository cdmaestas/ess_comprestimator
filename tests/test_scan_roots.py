"""Which paths the REST API and the MCP tool are willing to analyse."""

from __future__ import annotations

import asyncio
import os
import pathlib
import subprocess
import sys
import tempfile

os.environ.setdefault("MOCK_BINARY", "true")

import pytest
from fastapi.testclient import TestClient

from backend import mcp_server
from backend.core import config, paths
from backend.core.job_registry import registry
from backend.main import app

_REPO = pathlib.Path(__file__).resolve().parent.parent


def _mcp(path: str) -> str:
    return asyncio.run(mcp_server.analyse_path(path=path))


def test_mcp_refuses_paths_outside_the_allowed_roots():
    before = len(asyncio.run(registry.list_all()))
    with pytest.raises(ValueError, match="outside the allowed analysis roots"):
        _mcp("/etc/hosts")
    assert len(asyncio.run(registry.list_all())) == before, "a job was created"


def test_mcp_refuses_a_missing_path():
    with pytest.raises(ValueError, match="does not exist"):
        _mcp("/no/such/path")


# ── COMPRESTIMATOR_SCAN_ROOTS ─────────────────────────────────────────────────


@pytest.fixture
def mount(monkeypatch):
    """A fake filesystem mount, with the default roots switched off.

    Lives in /tmp because pytest's tmp_path is under /private/var on macOS,
    which is refused as a system directory.
    """
    monkeypatch.setattr(paths, "default_roots", list)
    with tempfile.TemporaryDirectory(dir="/tmp") as name:
        base = pathlib.Path(name).resolve()
        for sub in ("fs1", "fs10", "outside"):
            (base / sub).mkdir()
        (base / "fs1" / "data").write_text("x" * 100)
        (base / "outside" / "secret").write_text("x" * 100)
        yield base


def _configure(monkeypatch, value):
    monkeypatch.setattr(config, "SCAN_ROOTS", paths.parse_scan_roots(value))


def test_configured_root_is_allowed_by_rest_and_mcp(monkeypatch, mount):
    target = str(mount / "fs1")
    assert TestClient(app).post("/api/jobs", json={"path": target}).status_code == 403

    _configure(monkeypatch, target)

    assert TestClient(app).post("/api/jobs", json={"path": target}).status_code == 202
    assert "Compression Analysis" in _mcp(target)


@pytest.mark.parametrize("outside", ["fs10", "outside"])
def test_only_the_configured_tree_is_allowed(monkeypatch, mount, outside):
    _configure(monkeypatch, str(mount / "fs1"))
    with pytest.raises(paths.PathNotAllowedError):
        paths.resolve_analysis_path(str(mount / outside), config.SCAN_ROOTS)


def test_link_out_of_a_configured_root_is_refused(monkeypatch, mount):
    (mount / "fs1" / "link").symlink_to(mount / "outside")
    _configure(monkeypatch, str(mount / "fs1"))
    response = TestClient(app).post(
        "/api/jobs", json={"path": str(mount / "fs1" / "link" / "secret")}
    )
    assert response.status_code == 403


def test_root_that_is_itself_a_link(monkeypatch, mount):
    # Storage Scale often exposes /ibm/fs1 as a link to /gpfs/fs1
    (mount / "ibm").symlink_to(mount / "fs1")
    _configure(monkeypatch, str(mount / "ibm"))
    for spelling in ("ibm", "fs1"):
        assert paths.resolve_analysis_path(
            str(mount / spelling / "data"), config.SCAN_ROOTS
        ) == str(mount / "fs1" / "data")


def test_several_roots_and_empty_entries(mount):
    value = f"{mount / 'fs1'}{os.pathsep}{os.pathsep}{mount / 'fs10'}{os.pathsep}"
    assert paths.parse_scan_roots(value) == [mount / "fs1", mount / "fs10"]
    assert paths.parse_scan_roots("") == []


@pytest.mark.parametrize(
    "entry",
    [
        "relative/dir",
        "/no/such/mount",
        "/etc/hosts",
        "/",
        "/etc",
        "/etc/ssh",
        "/usr",
        "/private",
    ],
)
def test_bad_entries_are_rejected(entry):
    if not os.path.exists(entry) and entry in ("/private", "/etc/ssh"):
        pytest.skip(f"{entry} does not exist on this platform")
    with pytest.raises(ValueError, match="COMPRESTIMATOR_SCAN_ROOTS"):
        paths.parse_scan_roots(entry)


def test_link_to_a_system_directory_is_rejected(mount):
    (mount / "sneaky").symlink_to("/etc")
    with pytest.raises(ValueError, match="system directory"):
        paths.parse_scan_roots(str(mount / "sneaky"))


@pytest.mark.parametrize("module", ["backend.main", "backend.mcp_server"])
def test_bad_entry_stops_startup(module):
    run = subprocess.run(
        [sys.executable, "-c", f"import {module}"],
        cwd=_REPO,
        env={**os.environ, "COMPRESTIMATOR_SCAN_ROOTS": "/etc"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert run.returncode != 0
    assert "COMPRESTIMATOR_SCAN_ROOTS" in run.stderr
