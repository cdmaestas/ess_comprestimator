"""Which paths the REST API and the MCP tool are willing to analyse."""

from __future__ import annotations

import asyncio
import os

os.environ.setdefault("MOCK_BINARY", "true")

import pytest

from backend import mcp_server
from backend.core.job_registry import registry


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
