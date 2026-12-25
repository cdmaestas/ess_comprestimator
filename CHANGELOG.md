# Changelog

All notable changes to this project are documented here.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project uses [Semantic Versioning](https://semver.org/).

## [Unreleased]

## [2.2.0] - 2026-12-25

> **Rerun earlier estimates on mixed data: they may be too high.** This affects
> only this fork's versions 2.0.1, 2.0.1.1 and 2.1.0, which left incompressible
> samples out of the ratio. IBM's 2.0.0 counts them and is not affected. On 20 MB
> of logs next to 80 MB of random data, this fork's affected versions report 5x
> or more, where the data as a whole shrinks about 1.2x. Storage sized from such
> a figure is too small. A result is affected if its output says sampled data
> "could not be compressed and was excluded". The 2.0.1 and 2.0.1.1 command line
> prints `v2.0.0` as its version, so go by that note, not the banner.

### Changed

- **The estimated ratio now covers the whole sample**, with incompressible data
  counted at 1:1. The 4x FCM4 cap and provisioning advice follow it. The old
  figure is shown as the compressible-only ratio.
- **Breaking:** the binary's result lines changed. In the API and CSV,
  `compression_ratio`, `initial_size` and `compressed_size` now cover the whole
  sample, and the CSV has new columns.
- The API and MCP tool take `sampling_percentage` as a whole number from 1 to 100.
- The MCP tool is confined to the same paths as the REST API.

### Added

- `COMPRESTIMATOR_SCAN_ROOTS` to allow Storage Scale mounts such as `/gpfs/fs1`.
- Counts of unreadable files, unreadable scan entries and excluded entries.

### Fixed

- Entirely incompressible data reports 1.0x instead of failing.
- Small directories no longer round down to zero samples and fail.
- `--exhaustive-sample` reads every block once; it used to sample at random and
  miss files.
- Symlinks inside the tree are no longer followed out of it.
- Excluded files are no longer reported as unreadable.
- MCP: a timed-out job keeps running, and `list_jobs` shows full job IDs.
- Release packages are built only for Apple Silicon Macs and x86-64 Linux. The
  Intel `.dmg` and the Linux `arm64` AppImage and `.deb` are gone: they carried
  binaries built for the other architecture.

## [2.1.0] - 2026-08-19

### Fixed

- **Compression sampling could produce no result on non-amd64 builds, such as
  Apple Silicon.** `compressSample` called `minlz.TryEncode` with
  `LevelSuperFast`. That level's pure-Go fallback path — used on arm64 and on
  any `amd64` build compiled with `-tags=noasm`/`purego` — returns "not
  compressible" for some clearly compressible input, such as one line repeated.
  When that happened to every sample the tool reported
  `Error: No data was compressed successfully`. An earlier version of this entry
  said every input failed; ordinary text and logs did not. Fixed by switching to
  `minlz.LevelBalanced`, which uses a working encoder on every architecture.
  Not an arm64-specific defect in this codebase: it reproduces on amd64 too
  once the assembly path is disabled, and traces to the underlying
  `minlz` library, not to anything IBM's upstream `ess_comprestimator` does
  (upstream already used `LevelBalanced`).
- **Reported sizes were truncated, not rounded.** `prettyBytes` divided
  integers before converting to `float64`, so e.g. 1.9 GB displayed (and was
  parsed downstream by the web backend) as `1.00 GB`. Every size shown by the
  CLI and the web UI was affected. Fixed with float-accurate division.
- A handful of other silent failures were converted to explicit errors —
  see the [v2.1.0 pull request](https://github.com/cdmaestas/ess_comprestimator/pull/1)
  for the full list.

### Changed

- CI now runs the Go test suite on `macos-latest` (arm64) in addition to
  `ubuntu-latest` (amd64), and the packaging job no longer runs unless both
  platforms' checks pass. This is the check that would have caught the
  compression defect above before it shipped.
- RPM signing in the release workflow now degrades to an unsigned release
  (with a build warning) when `GPG_PRIVATE_KEY` isn't configured, instead of
  failing the release outright.

### Known issue carried into this release

- The estimated compression ratio still excludes incompressible sample bytes
  from both sides of the ratio, which can overstate the achievable ratio by
  a large factor on data that mixes compressible and incompressible content.
  A corrected dual-ratio (compressible-only vs. whole-sample "effective"
  ratio) is planned for the next release.

## [2.0.1.1] - 2026-06-22

> **⚠️ Do not size storage from this release.** Its ratio leaves incompressible
> data out. See 2.2.0. Marked pre-release on GitHub.

Packaging fix only (author metadata for Linux `.deb`/`.rpm`).

## [2.0.1] - 2026-06-19

> **⚠️ Do not size storage from this release.** Its ratio leaves incompressible
> data out. See 2.2.0. Marked pre-release on GitHub.

Introduced the `minlz.TryEncode` + `LevelSuperFast` combination, which skips
incompressible samples and leaves them out of the ratio.

[Unreleased]: https://github.com/cdmaestas/ess_comprestimator/compare/v2.2.0...HEAD
[2.2.0]: https://github.com/cdmaestas/ess_comprestimator/compare/v2.1.0...v2.2.0
[2.1.0]: https://github.com/cdmaestas/ess_comprestimator/compare/v2.0.1.1...v2.1.0
[2.0.1.1]: https://github.com/cdmaestas/ess_comprestimator/compare/v2.0.1...v2.0.1.1
[2.0.1]: https://github.com/cdmaestas/ess_comprestimator/releases/tag/v2.0.1
