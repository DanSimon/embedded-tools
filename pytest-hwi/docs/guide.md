<!-- The pytest-hwi user guide: writing rigs and hardware tests, selecting and running them on a bench, and publishing
the results as GitHub commit statuses. -->

# pytest-hwi guide

pytest-hwi runs fully automated hardware tests (flash, SWD, USB) on a machine with the boards attached, and
publishes the outcome as GitHub commit statuses that branch protection can require. CI can't reach the hardware,
so a developer (or an agent) runs the suite locally and publishes.

It's a plain pytest plugin, installed with the package. `pytest hwtests`, `-k`, `-m`, `--lf` and IDEs work as usual.

## Configuration

Everything is optional. A machine without all the suite's rigs either describes its hardware in the
[probectl](../../probectl/README.md) inventory, for [bench rigs](#bench-rigs) and [needs rigs](#needs-rigs), or sets
`HWI_RIGS` (see
[Rig selection](#rig-selection)). Ini options go wherever pytest's config lives (`[tool.pytest.ini_options]` in `pyproject.toml`, `pytest.ini`,
...):

| Option        | Default                          | Meaning                                                   |
|---------------|----------------------------------|-----------------------------------------------------------|
| `hwi_paths`   | `hwtests`                        | The paths a complete run covers (see [Results](#results)) |
| `hwi_results` | `.git/pytest-hwi/{commit}.json`  | Result file. `{commit}` becomes the full commit hash      |
| `hwi_context` | `hwi`                            | Commit status context. Rig statuses are `{context}/{rig}` |

Command line options:

- `--hwi-rigs RIGS`: the rigs this machine has (see [Rig selection](#rig-selection))
- `--hwi-wait`: wait for rigs and bench hardware another session holds, instead of stopping
- `--hwi-check`: check the rigs the run would use instead of running tests (see
  [Checking the setup](#checking-the-setup))
- `--hwi-keep-order`: don't reorder tests by rig

Environment:

- `HWI_RIGS`: default for `--hwi-rigs`, for setting a machine's rigs once in its shell profile. Without it, rigs
  that say they aren't on the machine (bench rigs the inventory lacks) are left out, and every other rig is
  selected, so a machine lacking a rig that can't tell should set it
- probectl's variables: `PROBECTL_STATE_DIR` for where locks live (default `$XDG_STATE_HOME/probectl`, i.e.
  `~/.local/state/probectl`), `PROBECTL_DB` for the inventory, and `PROBECTL_PROBE_RS` for the `probe-rs` binary.
  See [probectl's README](../../probectl/README.md)
- `BOARDSPEC_DIR`: the directory of board specs, as an absolute path, for [needs rigs](#needs-rigs). Unset or
  relative, needs rigs aren't on the machine
- `GH_TOKEN` / `GITHUB_TOKEN`: github.com token for `hwi publish` (default: `gh auth token`). Sent only to
  `api.github.com`
- `GH_ENTERPRISE_TOKEN` / `GITHUB_ENTERPRISE_TOKEN`: token for `hwi publish` when `HWI_GITHUB_API` names any other
  host (default: `gh auth token --hostname <host>`)
- `HWI_GITHUB_API`: GitHub API base URL for `hwi publish` (default: `https://api.github.com` for a github.com
  origin). Required for any other origin host: `https://<host>/api/v3` for GitHub Enterprise, or
  `https://api.github.com` when origin uses an SSH host alias for github.com (see [Publishing](#publishing))

## Writing rigs

A rig is one piece of hardware tests use: a board on a probe, or the probe itself. Subclass `Rig[T]`, where `T`
is what tests receive: the project's own driver for the hardware (`Target` and `Nrf52833Target` below stand for
it), which pytest-hwi doesn't provide:

```python
# hwtests/rigs.py
from pytest_hwi import Rig

class Nrf52833(Rig[Target]):
    """An nRF52833 board on a probe-rs SWD probe."""

    def __init__(self, reset_pin: int):
        super().__init__("nrf52833", description="nRF52833 board on an SWD probe")
        self.reset_pin = reset_pin

    def detect(self) -> bool:
        return Nrf52833Target.detect()

    def open(self) -> Target:
        return Nrf52833Target(self.reset_pin)

nrf52833 = Nrf52833(reset_pin=18)
nrf54l15 = Nrf54l15()
esp32_swd = Esp32Swd()
```

- `__init__(name, *, description="", settle_s=5.0)`. Names use letters, digits and `_.+-`, and don't start with
  `.`. A name is the parametrize ID, the lock name, the `--hwi-rigs` name and the status suffix. `none` and `?` are
  reserved. Two different rigs with one name in a session are an error when the second is passed to `rig_fixture`;
  passing one rig object to several `rig_fixture` calls is fine
- `detect() -> bool` (required): is the rig connected and ready right now? It runs before every test that uses the
  rig, so keep it quick. Make it tell this rig apart from others that could take its place. An exception counts as
  "not detected", and its message goes into the test's error
- `setup()`: called when `detect` fails, for bring-up software can do: select a probe port, switch a USB relay,
  power-cycle. The default does nothing
- `open() -> T` (required): returns the value the test receives
- `close(value)`: called after the test, pass or fail. The default does nothing
- `settle_s`: how long the hardware takes to come up after `setup` (enumeration, boot)
- The constructor runs on import, including under `--collect-only` and in CI, so it must not touch hardware

Optional hooks for rigs on shared bench hardware. `BenchRig` (below) implements them for the common case:

- `resources() -> list`: what to lease for the session along with the rig's lock: probectl targets
  (`MatchTarget`, `ProbeTagTarget`, `AnyBoardTarget`, `BoardTarget`, `ProbeTarget`) or lock names
  (`port/swd4.2`). Default `[]`.
  Rigs that share hardware the plugin can't see (two boards behind one relay-switched probe) should return the same
  lock name (`["relay/bench1"]`), so they never run at the same time, in parallel runs too
- `available() -> bool | None`: whether this machine has the rig, without touching any target. `False` leaves the
  rig out of default selection. Default `None` (can't tell)
- `unavailable_reason() -> str | None`: why `available()` is `False`, for the error of a test that names the rig
  explicitly anyway (`RigUnavailable`). Default `None`, which gives a generic message
- `leased(lease)`: receives the session's probectl `Lease` once it's taken (`lease.picks` says what each target
  got), and `None` once it's released
- `verify()`: checks, once per session, that the rig is the hardware the run expects. It runs after the first
  successful `detect`, before the first `open`. If it raises, that test errors, and so does every later test on the
  rig, without checking again
- `where() -> str | None`: where the machine has the rig, shown by `--hwi-rigs '?'`

Turn rigs into fixtures with `rig_fixture`:

```python
# hwtests/conftest.py
from pytest_hwi import rig_fixture
from .rigs import nrf52833, nrf54l15, esp32_swd

board = rig_fixture(nrf52833, nrf54l15)  # parametrized: test_x[nrf52833], test_x[nrf54l15]
probe = rig_fixture(esp32_swd)           # plain fixture
```

- The fixture is function-scoped and named after the variable it's assigned to
- One rig gives a plain fixture. Several give a fixture parametrized over them, with the rig names as IDs. It
  combines with `parametrize` and other parametrized fixtures as usual
- Before each test, the fixture runs `detect`. If that fails, it runs `setup` and polls `detect` for up to
  `settle_s`. Then it runs `open`, hands the value to the test, and calls `close` afterwards
- A rig still missing after `settle_s` **errors** the test (`RigNotDetected`), rather than skipping it: the run
  selected the rig, so the machine claimed to have it
- Once a rig has timed out, later tests on it still run `detect`, but don't wait again. A missing board costs one
  `settle_s`, not one per test
- Detecting before every test lets rigs that software switches between (two boards behind one relay-switched probe)
  take turns within a run. Swapping boards by hand during a run isn't supported
- Request rig fixtures as test arguments or fixture dependencies. A rig reached only through
  `request.getfixturevalue` isn't seen at collection, so it isn't locked, and the test errors

## Bench rigs

A bench rig gets its hardware from the machine's [probectl](../../probectl/README.md) inventory, by the tags a user
gave it, instead of hard-coding a probe selector:

```python
from pytest_hwi import BenchRig

class Board(BenchRig[Target]):
    def detect(self) -> bool:
        return Target.detect(self.selector, self.board.chip)

    def open(self) -> Target:
        return Target(self.selector)

nrf54l15 = Board("nrf54l15", tags=["acme_nrf54l15"])  # any free board tagged acme_nrf54l15
```

- `BenchRig(name, *, needs=None, tags=(), probe_tags=(), description="", settle_s=5.0)`. A board rig gives `tags`
  (a board with every tag), `needs` (a board whose spec has the given facts: see [Needs rigs](#needs-rigs)) or both.
  A probe rig gives `probe_tags` alone (a probe with every tag, with all its ports). Anything else raises
  `ValueError`
- Tags are set with `probectl board set BOARD --tag TAG` (`probectl probe set PROBE --tag TAG` for a probe), or when
  `probectl scan` asks for a new board's tags
- The session leases the hardware with the rig locks. Several boards can share tags; the session takes the first
  free one. Two rigs in one suite with the same tags share one board. Rigs with different tags (or a tags rig and a
  needs rig) get boards of their own, even where one board fits both; a probe rig and a board rig can share a probe
- While its tests run, the rig has `board` (the leased board, or `None` for a probe rig), `boards` (by port: every
  board placed on the probe, for a probe rig), `probe`, `port` (`swd4.2`) and `selector` (the port's probe-rs
  selector, or the probe's). Outside a session they raise
- `available()` is true when a board with the tags is placed on a probe `probe-rs list` shows (or the probe with the
  tags is there). That's
  one `probe-rs list` per session, and no target is touched. Without an inventory or `probe-rs` (CI), it's false
- `verify()` reads the board's device ID, if the inventory has one recorded (the chips probectl reads IDs from are
  listed in the [probectl README](../../probectl/README.md#chips-scan-identifies)). A different board fails the rig
  (`WrongBoard`: `swd4.2 has dk54l15-c, not dk54l15-b; run probectl scan`). An ID that can't be read (APPROTECT,
  say) is a `BenchWarning`, and the test goes ahead. Probe rigs aren't checked, and neither are RP2040 boards, without
  a warning: reading their ID reboots the board, so only `probectl scan` checks them
- `rig.spec` is the leased board's spec, for any board rig whose board has one (see [Needs rigs](#needs-rigs))
- The session's lease records the repo and worktree and a purpose naming the rigs, which `probectl status` shows
- Subclasses still implement `detect` and `open`, and can override `setup` and `close`. An override of
  `available()` may return `None` when it can't tell, as a plain rig's may
- `session_bench()` is the session's probectl `Bench`: its inventory and one `probe-rs list`, for a rig's own
  lookups (which probes are on USB, who holds a port). It's the same object the bench rigs use, so don't close it

## Needs rigs

A needs rig says what facts its board must have, instead of naming tags, and leases any free board whose
[board spec](../../boardspec/README.md) has them:

```python
# hwtests/rigs.py
from pytest_hwi import BenchRig

class Baro(BenchRig[Target]):
    def detect(self) -> bool:
        return Target.detect(self.selector, self.board.chip)

    def open(self) -> Target:
        elf = build_firmware(self.spec)
        return Target(self.selector, elf, i2c_addr=int(self.spec["bmp.addr"], 0))

bmp581 = Baro("bmp581", needs="bmp.model=bmp581 chip.series=nrf52")
bmp390 = Baro("bmp390", needs={"bmp.model": "bmp390"}, tags=["erasable"])  # only boards tagged erasable
```

A board spec is a YAML file of facts about one kind of board (`chip.model: nrf52833`, `bmp.sda_pin: P0_05`); the
[boardspec README](../../boardspec/README.md) describes the format. To set a machine up for needs rigs:

- Point `BOARDSPEC_DIR` at the directory of specs, as an absolute path, in the shell profile. A relative one is
  refused, by pytest-hwi and by `boardspec`, since the tests and the firmware builds they start run in different
  directories
- Give each board its spec: `probectl board set nrf52833-3 --spec acme_sensor` (or pick it when `probectl scan`
  asks for a new board's spec). A board has at most one spec, by the same name for every suite on the machine, so a
  repo with its own specs directory names that kind of board as the bench does

Then:

- `needs` is a string of `PATH=VALUE` facts split like a shell command line (quote a value with a space), or a dict.
  A board fits when its spec has every fact with exactly that text. A spec with more facts still fits, and a fact the
  spec lacks is a non-match, not an error. A path given twice, an item without `=` or an empty value is an error when
  the rig is constructed (`NeedsError`)
- The session reads the specs once, keeps those with every fact, and takes the boards with one of those specs, and
  every tag in `tags`, that are placed on a non-manual probe. It leases the first free one, preferring specs with the
  fewest facts (a bare dev board before a richer one), then by spec name and board name
- Without `tags`, any board whose spec fits can be leased. A suite that erases or rewires its boards gives tags, so
  it only takes the boards a user tagged for it
- `rig.spec` is the leased board's spec, loaded from `BOARDSPEC_DIR`: `spec.name` (`acme_sensor`),
  `spec["bmp.addr"]` (the text `0x46`; a missing fact raises `MissingFact`, a `KeyError` naming the facts nearby),
  `spec.get("bmp.irq")` (or `None`), `"bmp.irq" in spec`, and `spec.facts` (path to text, sorted, read-only). Values are always
  text, as written in the file. Under xdist each worker reads the spec of the board the main process leased. Outside
  a session, for a probe rig, and for a board with no spec, it raises
- Everything else is a bench rig's: `board`, `probe`, `port`, `selector`, `verify()` checking the device ID, and
  `available()` (true when a fitting board is placed on a probe `probe-rs list` shows)
- Two rigs with the same needs and tags (in any order) share one board, as two rigs with the same tags do. Rigs with
  different needs or tags each get a board of their own, even when the same boards fit both: the session looks for a free board per
  rig, in the rigs' name order and each rig's preference order, moving an earlier rig to its next board when a later
  rig needs its first. With fewer fitting boards than rigs, the run stops before any test, naming the needs left
  without a board (`no chip.series=nrf52 board of its own: ...`); with `--hwi-wait` too, since waiting can't help.
  Across sessions, a loose need (`chip.series=nrf52`) holding a board can leave a stricter one waiting or busy

`--hwi-rigs '?'` shows each fitting board with its spec and holder, or why nothing fits:

```
  bmp280      BMP280 on an nRF52       1 test   not on this machine
              no spec has bmp.model=bmp280 (bmp.model is bmp390 or bmp581 in the 5 specs in /opt/boards/specs)
  bmp390      BMP390 on an nRF52840   2 tests   selected
              bmp.model=bmp390: nrf52840-1 on swd4.2 (nice_nano_bmp390), held by pid 4242 (bmp-drivers, pytest-hwi rigs bmp390) since 14:02
  bmp581      BMP581 on an nRF52      4 tests   selected
              bmp.model=bmp581 chip.series=nrf52: nrf52833-3 on swd4.0 (acme_sensor), free
  bmp581_54   BMP581 on an nRF54L15   2 tests   not on this machine
              acme_board, acme_board_b fit, but no acme_board or acme_board_b board can be leased: nrf54l15-3 (swd4.3, probe not on USB), nrf54l15-2 (hand.0, manual probe)
  odd         BMP390 on an nRF54       1 test   not on this machine
              no spec has all of bmp.model=bmp390 chip.series=nrf54 (bmp.model=bmp390: nice_nano_bmp390; chip.series=nrf54: acme_board, acme_board_b, dk54l15)
```

- A fitting spec no board has reads `dk54l15 fits, but no board has spec dk54l15 (probectl board set BOARD --spec
  dk54l15)`, one whose boards lack the rig's tags `dk54l15 fits, but no dk54l15 board is tagged erasable (...)`, and
  an unplaced board `nrf52833-1 (not placed)`
- With `BOARDSPEC_DIR` unset, every needs rig is unavailable, saying `BOARDSPEC_DIR isn't set: ...`, so CI stays
  quiet. A relative one makes them unavailable the same way, saying `BOARDSPEC_DIR must be an absolute path, not
  "specs"`
- A spec file that fails to load is left out of matching, and the text ends with it (`...; skipped broken.yaml:
  bmp.pins: lists aren't allowed`), since it may be the one that was meant to fit
- A needs rig named explicitly that the machine lacks errors its tests with the same text (`RigUnavailable`)
- `--hwi-check` names the spec too: `ready (nrf52833-3 on swd4.0 (acme_sensor), device ID checked)`

A test builds firmware for the leased board by passing its spec's name to cargo, whose `build.rs` hands the same spec
to the code (see the [boardspec README](../../boardspec/README.md#in-a-buildrs)):

```python
def build_firmware(spec: Spec) -> Path:
    subprocess.run(
        ["cargo", "build", "--release", "--target", spec["rust.target"], "--features", spec["rust.features"]],
        env={**os.environ, "BOARDSPEC_BOARD": spec.name},
        check=True,
    )
    return Path("target") / spec["rust.target"] / "release" / "baro-test"
```

`Spec`, `Needs`, `MissingFact`, `SpecError`, `NeedsError`, `load_specs` and its result `LoadedSpecs` are exported
from `pytest_hwi`, for reading specs outside a rig: `Needs.parse("chip.series=nrf52").fitting(load_specs(directory).specs)`
gives the specs a need fits, in the order a needs rig prefers them.

- Specs are equal when their names, files and facts are, and can be set members and dict keys
- `Needs(...)` built directly is checked as `Needs.parse` checks it. With several bad items, the first is the error

## Rig selection

A machine names the rigs it has, and the run selects only the tests it can run with them:

```
pytest hwtests --hwi-rigs nrf52833,esp32_swd
HWI_RIGS=nrf52833 pytest hwtests
pytest hwtests --hwi-rigs none        # only the tests that need no rig
pytest hwtests --hwi-rigs '?'         # list the suite's rigs
```

- A test's **rig set** is the rigs it uses, through its fixtures and their parameters. A test is selected when its
  rig set is a subset of the machine's rigs. A test that needs no rig is always selected
- For a parametrized rig fixture this is per parameter: with `--hwi-rigs nrf52833`, `test_boots[nrf52833]` runs
  and `test_boots[nrf54l15]` doesn't
- Tests that can't run are deselected (they show as `N deselected`), not skipped
- `--hwi-rigs` wins over `HWI_RIGS`. With neither, every rig whose `available()` isn't `False` is selected, and a
  line after the collection count names the ones left out (`pytest-hwi: not on this machine, so deselected: ...`).
  If the inventory has probes but probe-rs can't list them (it isn't on `PATH`, say), that line says
  `can't find the bench hardware` and gives the reason instead
  A rig that can't tell (`available()` is `None`) and is missing errors its tests, with a hint to name the
  machine's rigs, and is recorded as failed. So set `HWI_RIGS` on a machine that lacks such a rig
- With `--hwi-wait` and default selection, the rigs kept only because they can't tell are brought up once the
  session holds its lease, before the first test: `detect`, else `setup` and polling `detect` for `settle_s`
  (no `verify`). A rig whose hardware another session holds can't ask it what's connected, so this is how a run
  that waited learns which of those rigs are really there. One that isn't detected (or whose `setup` fails) is deselected with a line naming it and
  why (`pytest-hwi: not detected once leased, so deselected: ...`), its tests count as deselected by rig selection
  (so the run can still be complete), and the locks only it used are released. Rigs whose `available()` is `True`,
  and rigs named explicitly, aren't brought up early: a missing one errors its tests
- A bench rig named explicitly (`--hwi-rigs` or `HWI_RIGS`) that the machine lacks errors its tests
  (`RigUnavailable`), and the session leases the rest
- `--hwi-rigs '?'` (or any list containing `?`) lists the suite's rigs instead of running tests (see
  [Checking the setup](#checking-the-setup)). In `HWI_RIGS`, `?` is just an unknown name
- An unknown name in `--hwi-rigs` is a usage error that lists the suite's rigs. Unknown names in `HWI_RIGS` are
  ignored, since a machine's profile lists every rig it has, across all its projects

## Checking the setup

`--hwi-rigs '?'` shows what the suite needs and what this machine has, without touching any rig or taking any
lock:

```
$ pytest hwtests --hwi-rigs '?'

Rigs this suite knows (neither --hwi-rigs nor HWI_RIGS is set: every rig this machine has is selected):

  nrf52833    nRF52833 board on an SWD probe   12 tests   selected
              board tagged acme_nrf52833: nrf52833-1 on swd4.0, free
  nrf54l15    nRF54L15 board on an SWD probe   12 tests   selected
              board tagged acme_nrf54l15: nrf54l15-1 on swd4.1, held by pid 4242 (acme, pytest-hwi rigs nrf54l15) since 14:02
  esp32_swd   ESP32 SWD probe                   7 tests   not on this machine
              not on this machine (no probe tagged esp32_swd_dut that isn't manual)
  hand        hand-wired board                  3 tests   selected
              can't tell from here: --hwi-check runs its detect

  2 tests need no rig.
  This would be a complete run, recording hwi, hwi/hand, hwi/nrf52833, hwi/nrf54l15
```

- One row per rig the suite knows: its description, how many collected tests use it (`-k` and `-m` narrow the
  count; `-v` lists the tests), and whether this command would select it, or why not (`not in --hwi-rigs`,
  `not in HWI_RIGS`, `not on this machine`, `can't find the bench hardware (...)`). With `--hwi-wait` and default
  selection, a rig that can't tell is `selected if detected` (see [Rig selection](#rig-selection))
- The selection previewed is the run's: the other names in the list (`--hwi-rigs 'nrf52833,?'` previews
  `--hwi-rigs nrf52833`), else `HWI_RIGS`, else default selection
- Under each rig, its `where()`: for a bench rig, each tagged board (or probe) with its port and its holder
  (`free`, or who holds it), and for a needs rig, each fitting board with its spec, or why none fits. A rig that can't tell whether it's here says so. A held rig lock (`rig/<name>`) is
  shown with its holder
- The last lines preview the recording: whether running this command now would be a
  [complete run](#results) (paths, narrowing, a clean tree on a commit), and which statuses it would record, or
  that it would record a narrowed result, which `hwi publish` doesn't post. A selected rig whose tests also need an
  unselected rig isn't recorded, and the preview names one such test
- It exits 0, or non-zero if collection had errors, since the list may then be missing rigs

`--hwi-check` goes as far as a real run does before its first test, and runs no test. Its other options are the
run's, so `--hwi-rigs`, `HWI_RIGS`, `-k`, `-m` and the paths select the same tests and rigs:

```
$ HWI_RIGS=hand,nrf52833,nrf54l15 pytest hwtests --hwi-check
pytest-hwi: checked the rigs this run uses (31 tests selected, 7 deselected):
  hand        not detected after setup and 5s settle time
  nrf52833    ready (nrf52833-1 on swd4.0, device ID checked)
  nrf54l15    busy: port swd4.1 held by pid 4242 (acme, pytest-hwi rigs nrf54l15) since 14:02
  esp32_swd   not selected: not in HWI_RIGS
pytest-hwi: this would be a complete run, recording hwi, hwi/hand, hwi/nrf52833, hwi/nrf54l15
pytest-hwi: 2 of 3 rigs this run uses aren't ready
```

- First it looks up who holds each rig the selected tests use (its rig lock and its `resources()`), without
  taking a lock, and reports the held ones as `busy`. It never waits, whatever `--hwi-wait` says
- It leases the other rigs in one pass, as a run does, with the purpose `pytest-hwi check, rigs ...` (shown by
  `probectl status`). If a rig is taken in between, nothing is checked and the check fails
- Each leased rig, in name order, is brought up as its first test would be: `detect`, else `setup` and polling
  `detect` for `settle_s`, then `verify`. `open` and `close` aren't called, and no other fixture runs
- Each rig the run uses is `ready` (for a bench rig, with the board or probe it got and whether its device ID was
  checked), `busy`, `not detected`, `setup failed` (`setup` raised or called `pytest.fail`),
  `failed its check` (`verify` raised, such as a `WrongBoard`, or called `pytest.fail`), `setup skipped the test`
  or `its check skipped the test` (`pytest.skip`), `unavailable` (named explicitly, but not on this machine), or
  `not checked: no rig of that name is registered`. With default selection (neither `--hwi-rigs` nor `HWI_RIGS`
  set), a `not detected` row adds a hint to name only the rigs this machine has
- Rigs the run doesn't use are listed as `not selected` (and why), or `not checked` when no selected test uses them
- With `--hwi-wait` and default selection, a leased rig that can't tell (`available()` is `None`) and isn't detected
  is listed as `not selected: not detected once leased (...)`, isn't counted as not ready, and its tests leave the
  selection and the recording preview, as the run would do (see [Rig selection](#rig-selection)). A busy one stays
  `busy`
- It ends with the recording preview, as the listing does, and releases the lease. It writes no result file
- It exits 0 when every rig the run uses is ready, else 1. Usage and collection errors exit as usual
- `--hwi-check` is a usage error with `-n` (pytest-xdist), ignored with `--collect-only`, and `--hwi-rigs '?'`
  wins over it

So `pytest hwtests --hwi-check && pytest hwtests` runs the suite only when its rigs are ready.

## Locks

Locks are probectl leases: `flock` locks in the user's state directory, shared by every repo, worktree and tool
that user runs on the machine. Another account on the same machine has its own locks and isn't excluded, and
sharing one `PROBECTL_STATE_DIR` between accounts isn't supported (see
[probectl's README](../../probectl/README.md#files-and-environment)).

- Every rig is exclusive. Before the first test, the session locks every rig its selected tests use (`rig/<name>`),
  together with the rigs' `resources()` (a bench rig's board port, or every port of its probe), in one sorted pass,
  and holds them until it ends. The kernel drops them if the process dies
- A bench rig's lock is on the physical port, so any suite or tool using the same board (`probectl run`, another
  suite's bench rig, a whole-probe lease) excludes it, whatever the rigs are called. Other rigs only exclude rigs
  with the same name, so two repos with a plain rig for the same board should give it the same name
- Hardware held by another session stops the run at once, naming the holder (pid, purpose, repo,
  worktree, start time). With `--hwi-wait`, the run waits instead; for "any free board" it retries until one is free.
  Once it has the lease, rigs that can't tell are brought up, and the locks only undetected ones use are released
  (see [Rig selection](#rig-selection))
- `probectl status` shows every lease the user holds on the machine
- `--collect-only`, and sessions that select no rig tests, take no locks
- Under `pytest-xdist` (`-n`), the main process takes the lease and workers use the hardware under it (see Running
  in parallel)

## Running in parallel

With [pytest-xdist](https://pytest-xdist.readthedocs.io) installed (`pytest-hwi[xdist]`), `-n` runs rig tests that
use different hardware at the same time:

```
pytest hwtests -n 3
pytest hwtests -n auto --hwi-rigs nrf52833,nrf54l15
```

- The main process collects the suite, selects rigs, orders the tests and leases every rig, as a serial run does,
  before any test starts. A busy rig stops the run (or waits, with `--hwi-wait`) before any test runs
- It then splits the selected tests into **partitions**: rigs a test uses together are in one partition, and so are
  rigs that share hardware. Bench rigs share hardware when their leases share a probe port: two rigs with the same
  tags (one board), or a probe rig and a board rig on the same probe. Other rigs share hardware only through the

  lock names their `resources()` return
- Each partition runs on one worker, whole and in order, largest first. A worker takes the next partition once it
  has finished its own, and tests that need no rig once every partition has been taken. `-x` and `--maxfail` stop
  every worker within a test or two. The session header says how the run splits:

  ```
  pytest-hwi: 2 partitions run in parallel: nrf52833+esp32_swd, nrf54l15
  ```

- Workers take no locks: they use the hardware under the main process's lease, so `probectl status` shows the main
  process as the holder
- Rig `verify` runs once per worker that uses the rig. Other session-scoped fixtures (a firmware build, say) run
  once per worker, as usual under xdist
- Module- and class-scoped fixtures are torn down at the end of each partition, and set up again if the worker's
  next partition uses them, so they set up at least once per partition that uses them. In a serial run they stay up
  across a rig switch. An expensive one (a flash per module, say) is better session-scoped
- pytest-hwi schedules the tests itself, in place of any `--dist` mode; `--dist each` is a usage error. A crashed
  worker's test fails, and the rest of its partition runs on the worker replacing it
- Workers must be local (`-n`), since they read the main process's lease from a temporary file
- xdist's `N workers [M items]` line counts each worker's collection: the tests rig selection left out, and one
  no-op that pytest-hwi adds for its scheduling (it never shows up as a test). The progress and summary count only the
  selected tests
- Only runs whose paths overlap `hwi_paths` are scheduled this way. In other runs under `-n` (`pytest tests -n 8`,
  say), the plugin stays out of the way, and a rig test fails at setup, before its rig is touched

## Ordering

Tests are grouped by rig set, so rigs get switched as rarely as possible:

- Tests with the same rig set form a group and keep their collected order within it
- The first group is the one collected first. Each next group is the one sharing the most rigs with the current
  one, ties going to the one collected first
- Ordering runs after pytest's own selection and reordering, so `-k`, `-m` and `--ff` apply as usual
- `--hwi-keep-order` turns it off
- Module- and class-scoped fixtures can set up more than once when a module's tests land in different groups

```
collected:  a[nrf52833]  a[nrf54l15]  b[nrf52833]  b[nrf54l15]
run:        a[nrf52833]  b[nrf52833]  a[nrf54l15]  b[nrf54l15]
```

A session that selects no rig tests isn't reordered, so the plugin is harmless in a repo whose other tests are
ordinary unit tests.

## Progress output

A test, fixture or rig names what it's doing with `step`, called plainly or as a context manager:

```python
from pytest_hwi import step

def test_blinks(board):
    step("flash blinky.elf")
    board.flash("blinky.elf")
    with step("wait for 3 blinks"):
        board.wait_for_blinks(3, timeout_s=10)
```

- A plain step lasts until the next one, or the end of the test phase (setup, call, teardown). A step used as a
  context manager ends with its block, and the step before it is current again, so helpers can name their own steps
  inside a test's
- `step` needs no fixture, so rigs and helper libraries can call it. Outside a test (at import, say) it only logs.
  It never raises because of the display
- pytest-hwi names a rig's phases the same way: `set up <rig>, waiting up to <settle_s>s for it` when `detect`
  fails and it calls `setup`, `verify <rig>` on the rig's first use if it defines `verify`, and `open <rig>` and
  `close <rig>`

### In the captured log

Each step is an INFO record on the `pytest_hwi.steps` logger, at the location of the code that named it, so a failing
test's "Captured log setup/call/teardown" sections list its steps, and live logging (`log_cli`) shows them as it runs.
pytest-hwi sets that logger to INFO when its level isn't set, since pytest otherwise drops INFO records; a level set in
your own logging config wins.

The records reach `caplog` like any other. A test that asserts on every record it logged sees them too: filter
`caplog.records` by logger name, or set `pytest_hwi.steps` to WARNING.

### On a terminal

On a terminal, the end of pytest's progress line shows the running test, its rig, its current step and how long it
has run, and it's cleared before pytest writes the test's outcome, so the output left behind is what pytest prints
without it:

```
hwtests/test_blinky.py ..  ▸ test_blinks · nrf52833 · flash blinky.elf · 3s
```

The rig is left out when the test's id already names it (`test_uart[stm32]`). Besides the steps above, it shows
`bring up <rig>` while `detect` runs and `run` in the test body until the test names a step; those two aren't logged.
When the line is short of room, the rig is left out first, then the test's name is shortened, and the step is cut
last.

It's on in a run with rig tests, with fd capture (the default), and off with `-q`, `-s` or any other `--capture`,
live logging, `--hwi-rigs '?'`, `--hwi-check` and pytest-xdist, or when the output isn't a terminal.

### With -v

At `-v`, the steps print under the test's id as they start, on a terminal or not, and pytest writes the id again
before the outcome:

```
hwtests/test_blinky.py::test_blinks
    set up nrf52833, waiting up to 5s for it
    flash blinky.elf
    wait for 3 blinks
hwtests/test_blinky.py::test_blinks PASSED                       [ 50%]
```

`open`, `close`, `bring up` and `run` aren't printed. No step lines print with live logging, which shows the steps
as records, or under pytest-xdist, whose workers run the tests.

## Results

Each commit has one result file. A **complete run** of the commit records its status groups there, which
`hwi publish` turns into commit statuses. A **narrowed run** is recorded there too, but never published. At the end
of the session the plugin writes the file and says what it recorded, or prints why it recorded nothing.

A run is complete when all of these hold:

- The session's paths are exactly `hwi_paths`. `pytest hwtests` qualifies, and so does plain `pytest` when
  `testpaths` matches. `pytest hwtests/test_stage0.py` and `pytest hwtests/test_stage0.py::test_boots` don't
- Nothing was narrowed except by rig selection: no other deselected tests (`-k`, `-m`, `--deselect`), and no
  `--lf`, `--sw`, `--ignore` or `--ignore-glob`. A parallel run (`-n`) counts like a serial one
- There were no collection errors, no module was skipped at collection (a module-level `pytest.skip` or
  `pytest.importorskip`, whose tests pytest-hwi never sees), and every selected test ran to the end, so a run cut
  short by `-x`, `--maxfail` or Ctrl-C doesn't count. Skip single tests instead: a skipped test is recorded as
  skipped
- The commit is the same at the start and end of the session, and the working tree was clean at both
  (`git status --porcelain --untracked-files=normal` printed nothing, so untracked files that aren't ignored count
  as dirty, whatever `status.showUntrackedFiles` says). Make sure
  anything tests write, including `__pycache__`, is ignored

A run that fails only the first three conditions through what it selected (its paths, `::`, `-k`, `-m`,
`--deselect`, `--lf`, `--sw`, `--ignore`, or a module skipped at collection) is **narrowed**, and is recorded as
such. One that also fails any other (a collection error, a test that didn't finish, a dirty tree, HEAD moving)
records nothing: its results don't describe the commit.

Runs that don't touch `hwi_paths` and use no rigs (a `pytest tests` unit-test run, say) say nothing about results,
and neither does `--collect-only`.

A complete run records one entry per **status group**:

- **No rig**: the tests that need no rig. Every complete run records it, even when the suite has no such tests,
  so its `hwi` status also means a complete run of the commit happened and is always safe to require
- **Each selected rig**: the tests whose rig set includes the rig. Recorded only if every test using the rig was
  selected. A test that needs `nrf52833` and `esp32_swd` together keeps `nrf52833` from being recorded on a machine
  that only has `nrf52833`, since that run didn't test everything on it

A failing complete run is still recorded, as failed. Complete runs of one commit **merge**: a run replaces the
no-rig group and the rig groups it records, and keeps the other rigs' groups from earlier complete runs, so one
machine can cover its rigs over several runs (a probe with several firmware builds, say) and publish once. The
summary names the groups it kept, with when and where each was recorded. A rig the latest run selected but couldn't
record keeps its earlier group, if it has one.

```json
{
  "format": 2,
  "commit": "1a2b3c4d...",
  "finished": "2026-10-31T14:02:11Z",
  "host": "bench",
  "selected_rigs": ["nrf52833"],
  "no_rig": {"outcome": "passed", "passed": 2, "failed": 0, "skipped": 0, "failures": [],
             "finished": "2026-10-31T14:02:11Z", "host": "bench"},
  "rigs": {
    "esp32_swd": {"outcome": "passed", "passed": 7, "failed": 0, "skipped": 0, "failures": [],
                  "finished": "2026-10-31T13:40:22Z", "host": "bench"},
    "nrf52833": {"outcome": "failed", "passed": 6, "failed": 1, "skipped": 1,
                 "failures": ["hwtests/test_stage0.py::test_boots[nrf52833]"],
                 "finished": "2026-10-31T14:02:11Z", "host": "bench"}
  },
  "narrowed": [
    {"finished": "2026-10-31T11:15:40Z", "host": "bench", "selected_rigs": ["nrf52833"],
     "reasons": ["the run's paths (hwtests/test_stage0.py) aren't exactly hwi_paths (hwtests)"],
     "no_rig": {"outcome": "passed", "passed": 0, "failed": 0, "skipped": 0, "failures": []},
     "rigs": {"nrf52833": {"outcome": "passed", "passed": 4, "failed": 0, "skipped": 0, "failures": []}}}
  ]
}
```

- `outcome` is `passed` when nothing in the group failed or errored, else `failed`. Skips and xfails count as
  skipped
- Each group's `finished` (UTC) and `host` say which complete run recorded it. The top-level `finished`, `host` and
  `selected_rigs` describe the latest complete run only
- `narrowed` lists the latest 10 narrowed runs, oldest first: when and where, the rigs selected, why the run wasn't
  complete (`reasons`), and a group for the no-rig tests and for each rig a selected test used, counting the tests
  that ran. Narrowed runs never change the complete groups or the top-level keys, and a file that holds only
  narrowed runs has just `format`, `commit` and `narrowed`
- `format` is 2. A file without it (format 1, from an earlier pytest-hwi) is merged into, its `finished` and `host`
  going on each of its groups. A file with a higher `format` was written by a newer pytest-hwi: it's left alone, and
  the session fails (exit status 3)
- An earlier file that isn't for this commit, isn't valid, or that others could have written is replaced, and the
  summary says why
- Writers of one commit's file take turns, through a probectl lock (`hwi-results/<commit>`, in the user's own lock
  directory), so two sessions finishing at once (in two worktrees, say) keep each other's groups
- The file is written through a rename, so a reader never sees a partial one, and only its owner can read or write
  it
- By default it goes in the repository's git directory (`.git/pytest-hwi/`, shared by its linked worktrees), so it
  doesn't dirty the tree and other users on the machine can't plant or replace it. Pick a custom location
  somewhere only you can write, too: `hwi publish` refuses a file that isn't yours or that others can write
- `{commit}` in the path keeps worktrees and repos on one machine out of each other's way. A relative
  `hwi_results` is relative to the repository's top level (the worktree's, in a linked worktree), both when pytest
  writes it and when `hwi publish` reads it. Put it in an ignored directory, or the run's own file dirties the tree
- A run whose result file can't be written fails the session (exit status 3), with the reason in red

## Publishing

```
hwi publish [--commit REF] [--results PATH] [--context NAME]
```

- Reads the result file for the commit (default `HEAD`) and sets one GitHub commit status on it per complete group:
  `hwi` for the no-rig group and `hwi/<rig>` for each rig, including rigs kept from earlier complete runs of the
  commit. `passed` becomes `success`, `failed` becomes `failure`. Narrowed runs are never posted
- Each line it prints names the group's earlier run (`from an earlier run at <finished>`) when the group wasn't
  recorded by the latest complete run
- Other statuses are left alone, so a second machine's publish adds its rigs to the first's. For two publishes of
  the same rig, the later one wins
- Descriptions look like `12 passed, 1 skipped` or `6 passed, 1 failed: test_boots[nrf52833]`, cut to GitHub's 140
  characters. An empty no-rig group (every test uses a rig) posts `hwi` as a success, described as
  `complete run; no tests without a rig`
- No result file, one for another commit, one that isn't yours or that others can write, one that holds only
  narrowed runs (it names the latest and why it wasn't complete), or one a newer pytest-hwi wrote (a higher
  `format`): it says why, exits non-zero and posts nothing
- Owner and repo come from the `origin` remote, and the commit must already be pushed
- API and token: a github.com origin uses `https://api.github.com`, with `GH_TOKEN` or `GITHUB_TOKEN`, else
  `gh auth token`. Any other origin host needs `HWI_GITHUB_API` set to its API, and then the token comes from
  `GH_ENTERPRISE_TOKEN` (or `GITHUB_ENTERPRISE_TOKEN`), else `gh auth token --hostname <host>`, as with `gh`. A
  github.com token is only ever sent to `api.github.com`, and any other host never gets one. The token needs
  permission to write commit statuses
- An SSH host alias (`git@gh-work:acme/widget.git`, with `Host gh-work` in `~/.ssh/config`) hides the real host,
  so set `HWI_GITHUB_API=https://api.github.com` for an alias of github.com (or the Enterprise API URL for one of
  an Enterprise host). Without it, `hwi publish` says what to set, naming github.com when `ssh -G` resolves the
  alias to it
- Redirects aren't followed, since they'd carry the token elsewhere: a redirect fails the publish, naming where it
  pointed, so `HWI_GITHUB_API` can be set to the real API URL
- `hwi publish` runs outside pytest, so it reads `hwi_results` and `hwi_context` from `[tool.pytest.ini_options]`
  (or `[tool.pytest]`) in the `pyproject.toml` at the repo root. A repo that configures pytest elsewhere passes
  `--results` and `--context`. A relative `--results` is relative to the current directory, like any path argument

A typical loop on a machine with boards attached:

```
git push
pytest hwtests          # bench rigs from the probectl inventory, or HWI_RIGS set in the machine's profile
hwi publish
```

## Coverage across machines and branch protection

- A suite can cover more hardware than any one machine has. Each machine runs the subset its rigs allow; tests
  that need no rig always run
- Each rig gets its own commit status, so machines with different rigs each publish theirs, and together they cover
  the commit
- The project decides which rigs are required, by listing their statuses in branch protection: `hwi`, plus
  `hwi/<rig>` for each required rig. That's the whole CI integration. Until a required status is posted, GitHub
  shows it as expected and the PR can't merge
- A rig the maintainers don't have can stay supported in the suite without being required
- The tradeoff: nothing notices a supported rig that never gets tested. A rig that isn't required can go untested
  on every commit, and its tests can rot. That's the project's call, made through its required statuses
- Every PR head needs a complete run and a publish for each required rig, even for a README change
- A status is as trustworthy as whoever can post one: anyone with write access to the repo. Put `hwtests/`, CI
  config and dependencies under review (`CODEOWNERS`), and in branch protection require the `hwi` statuses, dismiss
  stale approvals on push, and require approval after the last push
