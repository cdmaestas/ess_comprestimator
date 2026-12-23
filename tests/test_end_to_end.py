"""
End-to-end: the real Go binary, run by the job runner, parsed by the backend.

Every other backend test uses MOCK_BINARY, so only this file notices when the
binary's output and backend/models/results.py drift apart.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
from pathlib import Path

import pytest

from backend.core import config
from backend.core.job_registry import registry
from backend.core.runner import run_job
from backend.models.job import JobRequest, JobState, JobStatus

_REPO = Path(__file__).resolve().parent.parent
_MB = 1_048_576
_TEXT = b"compressible line of text\n"


@pytest.fixture(scope="session")
def binary(tmp_path_factory):
    path = tmp_path_factory.mktemp("bin") / "ess_comprestimator"
    subprocess.run(["go", "build", "-o", str(path), "."], cwd=_REPO, check=True)
    return str(path)


@pytest.fixture
def analyse(binary, monkeypatch, tmp_path):
    monkeypatch.setattr(config, "MOCK_BINARY", False)
    monkeypatch.setattr(config, "COMPRESTIMATOR_PATH", binary)
    monkeypatch.chdir(tmp_path)  # the binary writes its error log to the cwd

    def run(path: Path, **options) -> JobState:
        state = JobState(request=JobRequest(path=str(path), **options))

        async def go():
            await registry.create(state)
            await run_job(state.job_id)

        asyncio.run(go())
        return state

    return run


def _text(size: int) -> bytes:
    return (_TEXT * (size // len(_TEXT) + 1))[:size]


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read any file")
def test_unreadable_files_are_counted(analyse, tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    (data / "ok").write_bytes(_text(_MB))
    locked = data / "locked"
    locked.write_bytes(_text(20 * _MB))  # spans several jobs, counts once
    locked.chmod(0)

    state = analyse(data, exhaustive_sampling=True)

    assert state.status == JobStatus.COMPLETE, state.error
    assert state.result.unreadable_files == 1
    assert state.result.unreadable_mb == pytest.approx(20)
    assert state.result.initial_size == pytest.approx(1)
    assert any("could not be read" in w for w in state.warnings)


def test_excluded_entries_are_counted(analyse, tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    (data / "keep").write_bytes(_text(_MB))
    (data / "skip.log").write_bytes(_text(_MB))

    state = analyse(data, exclude=["*.log"])

    assert state.status == JobStatus.COMPLETE, state.error
    assert state.result.excluded_entries == 1
    assert state.result.unreadable_files == 0
    assert state.result.scan_errors == 0


def test_headline_ratio_covers_the_whole_sample(analyse, tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    (data / "app.log").write_bytes(_text(_MB))
    (data / "blob.bin").write_bytes(os.urandom(4 * _MB))

    state = analyse(data, exhaustive_sampling=True)

    assert state.status == JobStatus.COMPLETE, state.error
    r = state.result
    assert r.compression_ratio == pytest.approx(1.25, rel=0.02)
    assert r.compressible_ratio > 4
    assert r.initial_size == pytest.approx(5)
    assert r.compressed_size == pytest.approx(4, rel=0.02)
    assert r.skipped_bytes_mb == pytest.approx(4)
    assert r.sample_count == 320
    assert not any("4x" in w for w in state.warnings), "cap advice on 1.25x data"


def test_compressible_data_gets_the_cap_advice(analyse, tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    (data / "app.log").write_bytes(_text(_MB))

    state = analyse(data, exhaustive_sampling=True)

    r = state.result
    assert r.compression_ratio > 4
    assert r.compression_ratio == r.compressible_ratio
    assert r.skipped_bytes_mb is None
    assert any("4x" in w for w in state.warnings)


def test_entirely_incompressible_data_reports_1x(analyse, tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    (data / "blob.bin").write_bytes(os.urandom(2 * _MB))

    state = analyse(data)

    assert state.status == JobStatus.COMPLETE, state.error
    assert state.result.compression_ratio == 1.0
    assert state.result.compressible_ratio is None
    assert state.result.skipped_bytes_mb == state.result.initial_size


@pytest.mark.parametrize("contents", [{}, {"empty": b""}], ids=["no files", "0 bytes"])
def test_nothing_to_sample_fails_with_a_clear_error(analyse, tmp_path, contents):
    data = tmp_path / "data"
    data.mkdir()
    for name, body in contents.items():
        (data / name).write_bytes(body)

    state = analyse(data)

    assert state.status == JobStatus.FAILED
    assert "nothing to sample" in state.error


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read any file")
def test_fails_when_no_file_can_be_read(analyse, tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    (data / "locked").write_bytes(_text(_MB))
    (data / "locked").chmod(0)

    state = analyse(data)

    assert state.status == JobStatus.FAILED
    assert "1 files could not be read" in state.error


# The binary takes a whole percentage; 0.5 used to be accepted and cut to 0.
@pytest.mark.parametrize("percentage", [0.1, 0.5, 10.5])
def test_fractional_sampling_percentage_is_rejected(percentage):
    with pytest.raises(ValueError, match="sampling_percentage"):
        JobRequest(path="/tmp", sampling_percentage=percentage)


def test_one_percent_sampling_runs(analyse, tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    (data / "app.log").write_bytes(_text(_MB))

    state = analyse(data, sampling_percentage=1)

    assert state.status == JobStatus.COMPLETE, state.error
