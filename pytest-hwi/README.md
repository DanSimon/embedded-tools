# pytest-hwi

A pytest plugin for hardware integration tests: fully automated tests that run against real boards attached
to a developer's machine.

- **Rigs**: hardware setups as fixtures, detected and brought up before each test
- **Rig selection**: only the tests the machine's rigs can run are selected, from `--hwi-rigs` / `HWI_RIGS` or
  the machine's bench inventory
- **Bench rigs**: rigs that find their board or probe in the machine's [probectl](../probectl/README.md) inventory,
  by the tags a user gave it
- **Needs rigs**: rigs that lease any free board whose [board spec](../boardspec/README.md) has the facts they need
  (`needs="bmp.model=bmp581 chip.series=nrf52"`), and read the board's pins and addresses from that spec
- **Leases**: one session at a time on each rig and each probe port, across every repo, worktree and tool a user
  runs on the machine
- **Ordering**: tests are grouped by rig, so rigs get switched as rarely as possible
- **Progress output**: `step("flash blinky.elf")` names what a test is doing; a live line on the terminal shows the
  running test, its rig and its step, `-v` prints the steps under each test, and a failing test's captured log lists
  them
- **Parallel runs**: with pytest-xdist, `pytest hwtests -n 3` runs tests on separate hardware at the same time
- **Setup checks**: `--hwi-rigs '?'` lists the rigs a suite needs and who holds them; `--hwi-check` leases,
  detects and verifies them without running a test, and exits non-zero if one isn't ready
- **Publishing**: complete runs record their results in the commit's result file, where several runs' rigs
  accumulate, and `hwi publish` turns them into GitHub commit statuses (`hwi`, `hwi/<rig>`) that branch protection
  can require. Narrowed runs (`-k`, a single module) are recorded too, but never published

It's a plain pytest plugin: `pytest hwtests/`, `-k`, `-m` and IDEs work as usual.

## Install

Releases are tags on GitHub (`v0.2.0`, ...), and nothing is published to PyPI or crates.io: install from the git
repository at a tag. pytest-hwi brings probectl from the same tag. With uv:

```toml
[dependency-groups]
dev = ["pytest-hwi"]

[tool.uv.sources]
pytest-hwi = { git = "https://github.com/DanSimon/embedded-tools", tag = "v0.2.0", subdirectory = "pytest-hwi" }
```

or `uv add --dev "pytest-hwi @ git+https://github.com/DanSimon/embedded-tools@v0.2.0#subdirectory=pytest-hwi"`.
With pip:

```
pip install "pytest-hwi @ git+https://github.com/DanSimon/embedded-tools@v0.2.0#subdirectory=pytest-hwi"
```

Parallel runs also need `pytest-xdist` (or the `xdist` extra:
`"pytest-hwi[xdist] @ git+https://github.com/DanSimon/embedded-tools@v0.2.0#subdirectory=pytest-hwi"`).

The `probectl` command for the whole machine, and the `boardspec` command (Rust 1.88 or later):

```
uv tool install "probectl @ git+https://github.com/DanSimon/embedded-tools@v0.2.0#subdirectory=probectl"
cargo install --locked --git https://github.com/DanSimon/embedded-tools --tag v0.2.0 boardspec
```

A firmware build's `build.rs` uses the boardspec library with `tag = "v0.2.0"` (see
[boardspec's README](../boardspec/README.md#install)).

### Machine setup

Plain rigs need nothing more. Bench and needs rigs, and the `probectl` command, use the debug probes:

- [probe-rs](https://probe.rs/docs/getting-started/installation/) 0.32 on `PATH` (or named by
  `PROBECTL_PROBE_RS`)
- libusb, for probectl's direct reads from CMSIS-DAP probes: `sudo apt install libusb-1.0-0` on Debian and Ubuntu,
  `brew install libusb` on macOS
- On Linux, read-write access to the probes' USB devices for the user running the tests. probe-rs's udev rules
  grant it for the probes they list:

  ```
  curl -fsSL https://probe.rs/files/69-probe-rs.rules | sudo tee /etc/udev/rules.d/69-probe-rs.rules
  sudo udevadm control --reload && sudo udevadm trigger
  ```

  A probe whose USB ID isn't in that file (a CMSIS-DAP probe with its own VID:PID) needs a line of its own in the
  same form. Then replug the probes. A probe without access shows as `inaccessible` in `probe-rs list`, and
  `probectl scan` reports its ports as errors

Then set up the machine's inventory: [probectl's README](../probectl/README.md#setting-up-a-bench).

## Supported

What pytest-hwi and probectl are tested on:

- **Hosts**: Linux. macOS is expected to work but untested. Windows isn't supported, since leases need POSIX file
  locks: there, the plugin turns itself off with a single warning (other pytest runs in the environment work as
  usual), and `probectl` and `hwi` exit with an error
- **Python** 3.11 or later (CI runs 3.11 to 3.13); **Rust** 1.88 or later for boardspec
- **probe-rs** 0.32: probectl runs its CLI to list probes, detect chips and offer chip names, and parses what that
  version prints
- **Probes**: CMSIS-DAP v2 probes are read directly over USB. Other probes probe-rs supports (ST-Link, J-Link, ...)
  are read through probe-rs
- **Chips `probectl scan` identifies**: Nordic nRF51, nRF52, nRF53, nRF54L and nRF91, STM32G0 and RP2040 (STM32G0
  and RP2040 only on CMSIS-DAP v2 probes, and the RP2040 by its QSPI flash's ID, which scan reboots the board to
  read, so `verify()` doesn't check it; the [table](../probectl/README.md#chips-scan-identifies) says how, and how
  to add a family). A board with any other
  chip can be added by hand with its probe-rs chip name and used by rigs, but scan can't recognize it by device ID
- **Not supported**: multidrop and dormant SWD targets other than the RP2040 (the RP2350, say), and multidrop on
  probes other than CMSIS-DAP v2

## Quickstart

```python
# hwtests/conftest.py
from pytest_hwi import Rig, rig_fixture

from acme_testkit import Target  # your own driver for the board

class Nrf52833(Rig[Target]):
    def __init__(self):
        super().__init__("nrf52833", description="nRF52833 board on an SWD probe")

    def detect(self) -> bool:
        return Target.detect()

    def open(self) -> Target:
        return Target()

board = rig_fixture(Nrf52833())
```

`Target` is your own code: whatever tests use to talk to the board (flash it, reset it, read its console).
pytest-hwi doesn't provide one; a rig only says how to find the board (`detect`) and hands tests a `Target` (`open`).

```python
# hwtests/test_boot.py
def test_boots(board):
    board.flash()
    assert board.booted()
```

Run the suite on a clean, pushed commit with the board attached, then publish:

```
pytest hwtests --hwi-rigs nrf52833 --hwi-check   # optional: are the rigs ready, and would it be a complete run?
pytest hwtests --hwi-rigs nrf52833
hwi publish          # sets the hwi and hwi/nrf52833 commit statuses on HEAD
```

Then require those statuses in the repo's branch protection.

With a bench inventory, a rig can find its board by its tags instead, and the session leases the board's port, so
every suite and tool the user runs on the machine shares one lock for it:

```python
from pytest_hwi import BenchRig

class Board(BenchRig[Target]):
    def detect(self) -> bool:
        return Target.detect(self.selector)

    def open(self) -> Target:
        return Target(self.selector)

board = rig_fixture(Board("nrf52833", tags=["acme_nrf52833"]))   # a board tagged acme_nrf52833
```

`pytest hwtests` then runs only the bench rigs the machine has.

A rig can instead say what its board must have, and take any free board whose spec fits:

```python
bmp581 = Board("bmp581", needs="bmp.model=bmp581 chip.series=nrf52")

# in open(): self.spec["bmp.addr"], self.spec.name
```

See [docs/guide.md](docs/guide.md) for writing rigs, bench rigs, needs rigs, rig selection, leases, running in
parallel, progress output, what counts as a complete run, and publishing.

## API and compatibility

The API is what a suite uses:

- the names importable from `pytest_hwi` (`Rig`, `BenchRig`, `rig_fixture`, `step`, the spec types, the
  exceptions, `session_bench`), and the `Rig` and `BenchRig` members the guide describes
- the `pytest_hwi.steps` logger and the step records on it
- the `--hwi-*` options, the `hwi_*` ini options and the `HWI_*` variables
- the `hwi publish` command, and the result file's location and keys

Submodules (`pytest_hwi.plugin`, `pytest_hwi.bench`, …) are internal, and can change in any release. pytest-hwi uses
only pytest's and pytest-xdist's public API, so it sets no upper bound on either, with one exception: the
[progress output](docs/guide.md#progress-output) reads the terminal writer's `fullwidth` and `width_of_current_line`
and sets `TerminalReporter.currentfspath`, which pytest doesn't document. A pytest release that changes them can
break that display, but not a run. The tests run on pytest 8.0 and the latest release.

While the version is 0.x, a breaking change to the API comes only in a minor release (0.2.0), with a note in the
release and in the [changelog](../CHANGELOG.md). Patch releases don't break it. probectl and boardspec make the same
promise.

## Contributing

[CONTRIBUTING.md](../CONTRIBUTING.md) has the development setup, the project's own tests (`uv run pytest`,
`cargo test`; no hardware needed) and the rules for commits and pull requests.

## License

Licensed under either of

- Apache License, Version 2.0 ([LICENSE-APACHE](LICENSE-APACHE) or <http://www.apache.org/licenses/LICENSE-2.0>)
- MIT license ([LICENSE-MIT](LICENSE-MIT) or <http://opensource.org/licenses/MIT>)

at your option. This covers all the repository's packages: pytest-hwi, probectl, boardspec (Rust and Python)
and edeploy.

### Contribution

Unless you explicitly state otherwise, any contribution intentionally submitted for inclusion in the work by you,
as defined in the Apache-2.0 license, shall be dual licensed as above, without any additional terms or conditions.
