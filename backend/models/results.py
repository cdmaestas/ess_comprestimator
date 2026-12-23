"""
Pydantic model for a parsed ess_comprestimator v2 result.

The Go binary (v2) writes results to stdout in this format:

    -- Comprestimator Results ---------------
    Estimated Compression Ratio 2.400x
    Pre-compression size: 128.00 MB
    Post-compression size: 53.33 MB

    Note: FCM4 drives are limited to 4x physical space...

from_stdout() parses that text and returns a CompressionResult with sizes in MB.
"""

from __future__ import annotations

import re
from typing import Optional

from pydantic import BaseModel

_UNITS_TO_MB = {
    "bytes": 1 / 1_048_576,
    "kb": 1 / 1_024,
    "mb": 1.0,
    "gb": 1_024.0,
    "tb": 1_048_576.0,
    "pb": 1_073_741_824.0,
}

_RE_RATIO = re.compile(r"Estimated Compression Ratio\s+([\d.]+)x", re.IGNORECASE)
_RE_PRE = re.compile(r"Pre-compression size:\s+([\d.]+)\s*(\w+)", re.IGNORECASE)
_RE_POST = re.compile(r"Post-compression size:\s+([\d.]+)\s*(\w+)", re.IGNORECASE)
_RE_SKIPPED = re.compile(
    r"Note:\s+([\d.]+)\s*(\w+)\s+of sampled data.*?could not be compressed",
    re.IGNORECASE,
)


_RE_UNREADABLE = re.compile(r"Unreadable files:\s+(\d+)\s+\(([\d.]+)\s*(\w+)\)")
_RE_SCAN_ERRORS = re.compile(r"Unreadable entries during scan:\s+(\d+)")
_RE_EXCLUDED = re.compile(r"Excluded entries:\s+(\d+)")


def _parse_size_mb(value: str, unit: str) -> float:
    key = unit.lower()
    if key not in _UNITS_TO_MB:
        raise ValueError(
            f"Unrecognised size unit {unit!r} from binary output — "
            f"expected one of {list(_UNITS_TO_MB)}"
        )
    return float(value) * _UNITS_TO_MB[key]


class CompressionResult(BaseModel):
    # Sizes in MB (matches the Go binary's prettyBytes output unit)
    initial_size: float
    compressed_size: float
    compression_ratio: float

    # Optional extended fields (not produced by v2 binary; kept for API stability)
    num_zero_blocks: Optional[int] = None
    num_non_zero_blocks: Optional[int] = None
    total_blocks_read: Optional[int] = None
    conf_comp: Optional[float] = None
    conf_zeros: Optional[float] = None
    tot_time: Optional[float] = None

    # Bytes that could not be compressed (already-compressed/encrypted files),
    # expressed in MB. None when all sampled data was compressible.
    skipped_bytes_mb: Optional[float] = None

    # Data the estimate does not cover
    unreadable_files: int = 0
    unreadable_mb: float = 0.0
    scan_errors: int = 0
    excluded_entries: int = 0

    interpretation: str = ""

    @classmethod
    def from_stdout(cls, stdout: str) -> "CompressionResult":
        """Parse the Go binary's stdout and return a CompressionResult."""
        ratio_m = _RE_RATIO.search(stdout)
        pre_m = _RE_PRE.search(stdout)
        post_m = _RE_POST.search(stdout)
        skipped_m = _RE_SKIPPED.search(stdout)

        unreadable_m = _RE_UNREADABLE.search(stdout)
        scan_m = _RE_SCAN_ERRORS.search(stdout)
        excluded_m = _RE_EXCLUDED.search(stdout)

        if not (
            ratio_m and pre_m and post_m and unreadable_m and scan_m and excluded_m
        ):
            raise ValueError(
                "Could not find compression results in binary output. "
                "Check the job log for errors."
            )

        ratio = float(ratio_m.group(1))
        initial_size = _parse_size_mb(pre_m.group(1), pre_m.group(2))
        compressed_size = _parse_size_mb(post_m.group(1), post_m.group(2))
        skipped_bytes_mb = (
            _parse_size_mb(skipped_m.group(1), skipped_m.group(2))
            if skipped_m
            else None
        )

        if ratio >= 4.0:
            interpretation = f"{ratio:.2f}x — Excellent compression candidate"
        elif ratio >= 2.0:
            interpretation = f"{ratio:.2f}x — Good compression candidate"
        elif ratio >= 1.3:
            interpretation = f"{ratio:.2f}x — Moderate compression benefit"
        else:
            interpretation = f"{ratio:.2f}x — Low compression benefit"

        return cls(
            initial_size=initial_size,
            compressed_size=compressed_size,
            compression_ratio=ratio,
            skipped_bytes_mb=skipped_bytes_mb,
            unreadable_files=int(unreadable_m.group(1)),
            unreadable_mb=_parse_size_mb(unreadable_m.group(2), unreadable_m.group(3)),
            scan_errors=int(scan_m.group(1)),
            excluded_entries=int(excluded_m.group(1)),
            interpretation=interpretation,
        )
