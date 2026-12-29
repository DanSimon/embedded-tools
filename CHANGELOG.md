# Changelog

Changes to Embedded Tools: pytest-hwi, probectl, boardspec (the Rust crate and the Python package), boardspec-macros
and edeploy, which release together under one version and one tag (`v<version>`). The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow [Semantic Versioning](https://semver.org/)
(what may change in a 0.x release is in each README's "API and compatibility" section).

## [Unreleased]

### Added

- pytest-hwi: `step(text)` names what a test, fixture or rig is doing, plainly or as a context manager, and rig
  phases (set up, verify, open, close) are steps too. Steps are INFO records on the `pytest_hwi.steps` logger, so a
  failing test's captured log lists them; they also reach `caplog`.
- pytest-hwi: on a terminal, a run with rig tests shows the running test, its rig, its step and the elapsed time at
  the end of pytest's progress line, cleared when the test ends. With `-v`, the steps print under each test.
- probectl: `probectl serve` serves a web page and JSON API over the bench: probes, ports, boards and presence,
  held leases with their holders, unplaced boards, and probes on USB that aren't in the inventory. From the page you
  can scan (each port's result shows as it comes in), identify the boards a scan couldn't, and add boards and probes.
  Probes, leases and unplaced boards are on separate tabs, and a scan's results panel is hidden once the scan
  finished more than an hour ago. It listens on loopback by default; `--host` and `--allowed-host` put it behind a
  reverse proxy.
- probectl: the `esp32-swd` extra (Python 3.12 or later) adds an esp32-swd panel to `probectl serve`'s page: the
  probe's firmware and features, each port's interface, target and polling, the current monitor's reading, and a
  polling switch per port. It doesn't read a probe while one of its ports is leased.
- probectl: `scan()` takes `progress=`, a callback that gets each port's result as soon as the port is done.
- probectl: on CMSIS-DAP v2 probes, scan reads an RP2040 board's device ID from its QSPI flash (the flash chip's
  64-bit unique ID), so RP2040 boards are verified, found again after a move and told apart. Reading it reboots the
  board, on every scan that reads it (`--dry-run` and the web page's included): the port's message says so, and
  `scan --json` has a new `rebooted` field for each port. A board recorded without a device ID goes to identify on
  the next scan.

### Changed

- pytest-hwi: `verify()` doesn't check RP2040 boards, and doesn't warn about them: reading their ID would reboot
  them as the session starts.
- probectl: scan no longer asks about a chip whose debug port is locked (it can't read its device ID). It reports the
  port as `locked`, which needs attention (exit status 1).

### Fixed

- probectl: scan grows a probe's port count to the interfaces probe-rs shows for it, so ports a probe gains after it
  was added are scanned and can be leased. It never lowers a count. `scan --json` has a new `resized` field.

## [0.2.0] - 2026-12-11

### Added

- probectl: a board has a spec, the name of its board spec (at most one, the same for every client), and boards and
  probes have tags (`board add/set --spec`, `--tag`, `--untag`; `probe add/set --tag`, `--untag`). Listings,
  `board show`, scan's messages and the JSON show them.
- probectl: `scan -i` offers a new board the specs whose `probe.chip` is its chip, from `--spec-dir` or
  `$BOARDSPEC_DIR`, then asks for its tags. `board add` and `board set` refuse a spec for another chip.
- probectl: `MatchTarget` (a board by spec, tags or both), `ProbeTagTarget` (a whole probe by tags),
  `Bench.lease_match`, `repo_and_worktree` and `holder_name`.
- pytest-hwi: `BenchRig(tags=…)` for a board with every tag, alone or with `needs`, and `probe_tags=…` for a whole
  probe. `rig.spec` is set for any board rig whose board has a spec.
- edeploy: a build's `tags` and `--tag` limit deploys to boards with those tags.
- probectl: scan recognizes an RP2040 by its TARGETID, on CMSIS-DAP v2 probes. An RP2040 has no device ID, so a
  board recorded on its port is kept unverified.

### Changed

- probectl: opening the inventory upgrades it to revision 3, which adds boards' specs and tags. Each board's spec is
  taken from its `boardspec=` label; other labels don't become tags. probectl 0.1.0 keeps working on the upgraded
  inventory: the labels it reads are kept, and a spec set by this version is also written as the board's
  `boardspec=` label. A `boardspec=` label that 0.1.0 sets after the upgrade doesn't become a spec: set specs with
  this version.
- probectl: probectl depends on the Python boardspec package.
- probectl: on a multidrop chip probectl knows (the RP2040), a direct attach selects the chip's debug port with
  TARGETSEL. It used to attach to whichever of the RP2040's debug ports the bus was left on. When that was the Rescue
  DP, scan took the chip for a locked one it didn't know, and requested debug power-up there, which resets the
  RP2040 and holds it in its bootrom.
- probectl, pytest-hwi, edeploy: lease holders record the repo and worktree in place of a project, and "held by"
  texts name the repo.
- **Breaking**: pytest-hwi needs rigs and edeploy take boards by their spec in the inventory, with no project label.
  Without tags, any board whose spec fits can be leased.

### Removed

- **Breaking**: probectl's project labels and project name: `--profile` and `--project` on every command,
  `$PROBECTL_PROJECT`, `[tool.probectl] project` and `[package.metadata.probectl] project`, and in the API
  `ProfileTarget`, `ProbeProfileTarget`, `Bench.lease_profile`, `find_project`, `holder_info(project=…)`, and the
  `profiles` of `Board`, `Probe` and the inventory edits. `Bench.find_boards`, `find_probes` and `available` take a
  spec, tags or a target in place of a project and label.
- **Breaking**: pytest-hwi's `BenchRig(project=…, profile=…, probe_profile=…)`; use `tags`, `needs` or
  `probe_tags`.
- **Breaking**: edeploy's use of the probectl project name: boards labelled `<project>=<spec>` aren't found unless
  their spec is set. `edeploy.label` and `Project.name` are gone.
- **Breaking**: boardspec (Python): `LABEL`.

## [0.1.0] - 2026-12-01

First public release.

[Unreleased]: https://github.com/DanSimon/embedded-tools/compare/v0.2.0...HEAD
[0.2.0]: https://github.com/DanSimon/embedded-tools/releases/tag/v0.2.0
[0.1.0]: https://github.com/DanSimon/embedded-tools/releases/tag/v0.1.0
