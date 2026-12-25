"""
ESS Comprestimator MCP Server
==============================

Exposes the compression estimator as MCP tools, resources, and a prompt so
that an AI agent (Bob, Claude, Codex …) can:

  1. Submit a compression analysis job and wait for the result.
  2. List past jobs and recall their results.
  3. Read a completed job's result as a structured resource.
  4. Use a domain-aware prompt that teaches the agent FCM4 vocabulary.

Transport: stdio (launched by the MCP host as a subprocess).

Run directly:
    .venv/bin/python -m backend.mcp_server

Or via make:
    make mcp
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from typing import Any

from mcp.server.mcpserver import MCPServer

from backend.core import config
from backend.core.job_registry import registry
from backend.core.paths import resolve_analysis_path
from backend.core.runner import run_job
from backend.models.job import JobRequest, JobState, JobStatus, JobSummary
from backend.models.results import CompressionResult

# ── Constants ──────────────────────────────────────────────────────────────────

_SERVER_NAME = "comprestimator"
_SERVER_VERSION = "1.0.0"

# Maximum time (seconds) to wait for a job before returning a "still running"
# message.  Most sampled analyses finish well under 60 s.
_ANALYSE_TIMEOUT_SECS = int(os.environ.get("MCP_ANALYSE_TIMEOUT", "300"))

# Strong references to job tasks that outlive the tool call that started them
# (asyncio only keeps weak references, so an unreferenced task can be GC'd).
_background_jobs: set[asyncio.Task[None]] = set()

# ── Startup check ──────────────────────────────────────────────────────────────

if not config.MOCK_BINARY and not os.path.isfile(config.COMPRESTIMATOR_PATH):
    print(
        f"[{_SERVER_NAME}-mcp] ERROR: Go binary not found at "
        f"{config.COMPRESTIMATOR_PATH}. "
        "Run `make` in the repo root to build it, or set MOCK_BINARY=true.",
        file=sys.stderr,
    )
    sys.exit(1)

# ── Server ─────────────────────────────────────────────────────────────────────

server = MCPServer(name=_SERVER_NAME, version=_SERVER_VERSION)

# ── Helpers ────────────────────────────────────────────────────────────────────


def _result_to_dict(result: CompressionResult) -> dict[str, Any]:
    return {
        "compression_ratio": result.compression_ratio,
        "compressible_ratio": result.compressible_ratio,
        "sample_count": result.sample_count,
        "interpretation": result.interpretation,
        "initial_size_mb": round(result.initial_size, 3),
        "compressed_size_mb": round(result.compressed_size, 3),
        "size_reduction_pct": round(
            100.0 * (1.0 - result.compressed_size / result.initial_size), 1
        )
        if result.initial_size > 0
        else 0.0,
        "skipped_incompressible_mb": (
            round(result.skipped_bytes_mb, 3)
            if result.skipped_bytes_mb is not None
            else None
        ),
        "unreadable_files": result.unreadable_files,
        "unreadable_mb": round(result.unreadable_mb, 3),
        "scan_errors": result.scan_errors,
        "excluded_entries": result.excluded_entries,
        "fcm4_capped": result.compression_ratio > 4.0,
        "provisioning_note": (
            "FCM4 drives are physically limited to 4x compression. "
            "Use 4x when sizing vdisksets."
            if result.compression_ratio > 4.0
            else None
        ),
    }


def _format_result_md(path: str, result: CompressionResult, job_id: str) -> str:
    d = _result_to_dict(result)
    lines = [
        f"## Compression Analysis: {path}",
        f"**Job ID:** `{job_id}`",
        "",
        f"**Result:** {d['interpretation']}",
        f"**Ratio (full sample):** {d['compression_ratio']:.3f}x",
        "**Ratio (compressible data only):** "
        + (
            f"{d['compressible_ratio']:.3f}x"
            if d["compressible_ratio"] is not None
            else "n/a"
        ),
        f"**Size reduction:** {d['size_reduction_pct']}%",
        f"**Sampled data:** {d['initial_size_mb']} MB → {d['compressed_size_mb']} MB"
        f" ({d['sample_count']} samples)",
    ]
    if d["skipped_incompressible_mb"] is not None:
        lines.append(
            f"**Incompressible:** {d['skipped_incompressible_mb']} MB "
            "(already-compressed or encrypted data, counted 1:1 in the full-sample "
            "ratio)"
        )
    if d["unreadable_files"] or d["scan_errors"]:
        lines.append(
            f"**Not in the estimate:** {d['unreadable_files']} files "
            f"({d['unreadable_mb']} MB) could not be read, plus "
            f"{d['scan_errors']} entries the scan could not list"
        )
    if d["provisioning_note"]:
        lines.append(f"\n⚠️  {d['provisioning_note']}")
    return "\n".join(lines)


# ── Tool: analyse_path ─────────────────────────────────────────────────────────


@server.tool(
    description=(
        "Submit a compression analysis job for a file or directory and wait for "
        "the result. Returns a structured report: ratio, size reduction, and FCM4 "
        "provisioning guidance. Blocks until complete (up to ~5 minutes for large "
        "exhaustive scans)."
    )
)
async def analyse_path(
    path: str,
    exhaustive_sampling: bool = False,
    sampling_percentage: int | None = None,
    exclude: list[str] | None = None,
    skip_hidden: bool = False,
) -> str:
    """
    path: Absolute path to the file or directory to analyse.
    exhaustive_sampling: Scan every file (most accurate, slowest). Default false.
    sampling_percentage: Whole percentage of data to sample (1–100). Omit for the default 10%.
    exclude: Glob patterns or filenames to skip (e.g. '*.log', 'node_modules').
    skip_hidden: Skip hidden files and directories (names starting with '.'). Default false.
    """
    # Same confinement as the REST API; raises, so the client sees a tool error.
    req = JobRequest(
        path=resolve_analysis_path(path, config.SCAN_ROOTS),
        exhaustive_sampling=exhaustive_sampling,
        sampling_percentage=sampling_percentage,
        exclude=exclude or [],
        skip_hidden=skip_hidden,
    )

    state = JobState(request=req)
    await registry.create(state)
    job_id = state.job_id

    task = asyncio.create_task(run_job(job_id))
    _background_jobs.add(task)
    task.add_done_callback(_background_jobs.discard)

    try:
        # shield() so that hitting the timeout leaves the job running in the
        # background instead of cancelling it mid-flight.
        await asyncio.wait_for(asyncio.shield(task), timeout=_ANALYSE_TIMEOUT_SECS)
    except asyncio.TimeoutError:
        pass  # fall through and report "still running"
    except asyncio.CancelledError:
        # The MCP client abandoned the call: stop the job the same way the
        # REST API does (SIGTERM if spawned, flag if still queued).
        state.cancelled = True
        await registry.cancel_job(job_id)
        raise

    final = await registry.get(job_id)
    if final is None:
        return f"Job {job_id} disappeared from registry."

    if final.status == JobStatus.COMPLETE and final.result:
        return _format_result_md(path, final.result, job_id)

    if final.status == JobStatus.FAILED:
        return (
            f"Analysis failed for `{path}`.\n\n"
            f"**Error:** {final.error or 'unknown error'}\n\n"
            f"Job ID: `{job_id}`"
        )

    return (
        f"Analysis is still running after {_ANALYSE_TIMEOUT_SECS}s. "
        f"Job ID: `{job_id}`\n\nUse `list_jobs` to check its status later."
    )


# ── Tool: list_jobs ────────────────────────────────────────────────────────────


@server.tool(
    description=(
        "List recent compression analysis jobs with their status and ratio. "
        "Use this to recall past results without re-running the analysis."
    )
)
async def list_jobs(limit: int = 10) -> str:
    """
    limit: Maximum number of jobs to return (newest first). Default 10.
    """
    all_states = await registry.list_all()
    sorted_states = sorted(all_states, key=lambda s: s.created_at, reverse=True)
    jobs = [JobSummary.from_state(s) for s in sorted_states[:limit]]

    if not jobs:
        return "No jobs found."

    rows = ["| Job ID | Path | Status | Ratio |", "|--------|------|--------|-------|"]
    for j in jobs:
        ratio = f"{j.compression_ratio:.2f}x" if j.compression_ratio else "—"
        # Full ID so it can be passed straight to comprestimator://jobs/{job_id}.
        rows.append(f"| `{j.job_id}` | {j.path} | {j.status.value} | {ratio} |")

    return "\n".join(rows)


# ── Resource: completed job result ─────────────────────────────────────────────


@server.resource(
    uri="comprestimator://jobs/{job_id}",
    name="Compression job result",
    description="Full structured result for a completed compression analysis job.",
    mime_type="application/json",
)
async def job_result_resource(job_id: str) -> str:
    state = await registry.get(job_id)
    if state is None or state.result is None:
        raise ValueError(f"No completed result for job {job_id}")
    payload = {
        "job_id": job_id,
        "path": state.request.path,
        "status": state.status.value,
        "result": _result_to_dict(state.result),
    }
    return json.dumps(payload, indent=2)


# ── Prompt: compression_advisor ────────────────────────────────────────────────

_ADVISOR_PROMPT = """\
You are an expert in IBM ESS (Elastic Storage Server) storage planning and FCM4 compression.

## Key concepts

- **FCM4 drives** achieve compression in hardware. The physical limit is **4x** — data that
  compresses beyond 4x still fits, but you must provision vdisksets as if the ratio is 4x.
- **Compression ratio** is expressed as original_size / compressed_size. A ratio of 2.4x means
  the data compresses to ~42% of its original footprint.
- **Sampled analysis**: by default the tool samples 10% of the data. For directories under 1 GB
  consider exhaustive sampling for higher accuracy.
- **Two ratios**: the **full-sample** ratio counts incompressible data (.zip, .jpg, .mp4,
  encrypted) at 1:1. Size storage from this one. The **compressible-only** ratio leaves that data
  out and overstates the savings for the whole dataset; never provision from it.
- **Provisioning formula**: if you have D TB of raw data and a compression ratio of R (capped
  at 4x), you need at minimum D / R TB of FCM4 physical capacity.

## How to respond

1. State the compression ratio and its plain-English interpretation (Excellent / Good / Moderate / Low).
2. If incompressible data is significant (>20% of sampled volume), say so.
3. If the full-sample ratio > 4x, remind the user to use 4x for vdiskset provisioning.
4. Provide a concrete provisioning recommendation if the user mentioned a dataset size.
5. If files or entries could not be read, say the estimate does not cover them
   and suggest re-running with read access.
6. Suggest exhaustive sampling or a larger percentage if accuracy is important.
"""


@server.prompt(
    description=(
        "Inject FCM4/ESS domain knowledge so the agent interprets compression "
        "results accurately and gives provisioning guidance."
    )
)
def compression_advisor() -> str:
    return _ADVISOR_PROMPT


# ── Entry point ────────────────────────────────────────────────────────────────


def main() -> None:
    print(f"[{_SERVER_NAME}-mcp] starting on stdio", file=sys.stderr)
    asyncio.run(server.run_stdio_async())


if __name__ == "__main__":
    main()
