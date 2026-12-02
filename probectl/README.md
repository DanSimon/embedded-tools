# probectl

A tool that manages an inventory of a machine's debug probes and the boards
on them, with leases on probe ports. Every project and tool a user runs on the
machine (test suites, flash scripts, cargo runners) finds hardware and locks it
the same way.

Probectl is useful when working with multiple debug probes being used by multiple projects:

- **Inventory**: a SQLite database of probes, boards, which port each board is on, and what each board is to each
  project (its **profile** labels)
- **Leases**: exclusive `flock` locks on probe ports, recording who holds them. Every project that uses a board
  takes the same lock
- **Scan**: attach on each port, work out what chip is there and read its unique device ID, and bring the inventory
  up to date when boards move. For a new board, it offers the probe-rs chip names the chip could be
- **`probectl run`**: lease a board, point `PROBE_RS_PROBE` at it, and run a command

The CLI is built on click and rich. For what touches hardware, see "Hardware access" below.

## Install

Releases are tags of the GitHub repository; nothing is published to PyPI. The command, from a tag:

```
uv tool install "probectl @ git+https://github.com/DanSimon/embedded-tools@v0.1.0#subdirectory=probectl"
```

As a library dependency (uv):

```toml
[tool.uv.sources]
probectl = { git = "https://github.com/DanSimon/embedded-tools", tag = "v0.1.0", subdirectory = "probectl" }
```

probectl needs [probe-rs](https://probe.rs/docs/getting-started/installation/) 0.32 on `PATH`. Direct reads from
CMSIS-DAP probes use pyusb, which needs `libusb-1.0` on the machine (`libusb-1.0-0` on Debian/Ubuntu) and USB access
to the probes for the user running probectl (on Linux, a udev rule: see
[Machine setup](../pytest-hwi/README.md#machine-setup)).

Linux is supported, and macOS is expected to work but untested. Windows isn't supported (leases are `flock`ed
files): there, `probectl` exits with an error, and the library raises `BenchError` when it takes a lock. The probes,
chips and probe-rs version probectl supports are listed under [Supported](../pytest-hwi/README.md#supported).

## Concepts

- **Probe**: a debug probe, found by its `VID:PID:SERIAL` selector. It has one or more **ports** (numbered from 0),
  one per target it can reach. A probe with one USB interface per port is reached as `VID:PID-N:SERIAL` on port N
- **Port**: `swd4.0`, the unit of locking
- **Board**: a physical target, with its probe-rs chip name and, optionally, its DPIDR, device ID, device code and
  flash size (scan fills these in from what it reads). A board exists whether or not it's on a probe
- **Placement**: which port a board is on now. A port holds at most one board. Unplaced boards are in the drawer
- **Project**: the name a client gives itself (`acme`, `esp32-swd`). It isn't checked: this is an honor system
- **Profile**: a project's own name for a kind of hardware. One board can be `nrf54l15` to acme and `widget5_1` to
  widget, and nothing at all to esp32-swd. Several boards can share a label; a lookup then takes any free one
- **Manual probe**: one that's only used when named, never found by profile (a probe for hand-flashing, say)

A project only finds boards that carry one of its labels, so the labels are also what a project may use.

By convention, the label `boardspec=<name>` names the board's spec: a YAML file of facts about that kind of board
(chip, parts, pins) that pytest-hwi and the `boardspec` crate read. probectl never reads specs; to it this is a
label like any other, so `probectl run --project boardspec --profile acme_board` leases a board with the `acme_board` spec.

## Setting up a bench

```
probectl probe list                                 # shows the probes on USB that aren't in the inventory
probectl probe add swd4 --selector 1209:0001:F412FAE043A8 --ports 4 --profile esp32-swd=dut
probectl probe add hand --selector 1366:0105:000123456 --manual
probectl scan -i                                    # name each board found, and give it its labels
probectl probe list
```

After moving boards around, `probectl scan` puts each board it recognizes by device ID on its new port. A board
whose ID can't be read (a protected chip, or a family probectl can't read) is moved with `probectl place`.

## CLI

Every command except `run` and `shell` takes `--json`, printing the same information as JSON on stdout (errors
still go to stderr, with the same exit status). `probectl COMMAND --help` lists each command's options.

Inventory (none of these touch a target):

- `probectl probe list [--all]`: probes, their ports and boards, whether each probe is present and who holds each
  port, and probes on USB that aren't in the inventory. `--all` adds unplaced boards (the JSON always has them). If
  probe-rs can't list probes (it isn't installed, say), each probe shows as `unknown` and a warning says why
- `probectl probe show NAME`: one probe's fields, whether it's on USB (and its USB interfaces), and its ports
- `probectl probe add NAME --selector VID:PID:SERIAL [--ports N] [--manual] [--description D] [--profile PROJECT=LABEL]...`
- `probectl probe set NAME [...]`, `probectl probe rm NAME`
- `probectl board list`: every board, with its chip, port (or `-` when unplaced), labels and description
- `probectl board show NAME`: one board's fields (with its device code's line, `0x466 (STM32G03x/G04x)`, when
  probectl knows it), its placement (when it was placed and last verified by scan), and who holds its port
- `probectl board add NAME --chip CHIP [--dpidr X] [--device-id X] [--device-code X] [--flash-kb N] [--at PORT] [--description D] [--profile PROJECT=LABEL]...`
- `probectl board set NAME [...]`, `probectl board rm NAME`. `--profile PROJECT=` removes a label, and an empty
  `--dpidr`, `--device-id`, `--device-code` or `--flash-kb` clears it
- `probectl board rename NAME NEW`: keeps the board's fields, labels and placement
- `probectl place BOARD PORT`, `probectl unplace BOARD`

Changing a placement, renaming a placed board, or removing one takes the leases of the ports involved, so it fails
(naming the holder, exit status 75) while someone is using them.

Scanning:

- `probectl scan [-i | --no-input] [--dry-run] [--clear-empty] [--json] [PORT|PROBE]...`

For each free port of each present probe (held ports are skipped), scan attaches, works out what it can about the
chip (below), reads its device ID, and:

| Found                                    | Inventory says                    | Scan                                        |
|------------------------------------------|-----------------------------------|---------------------------------------------|
| A known board's device ID                | That board is here                | Marks it verified                           |
| A known board's device ID                | It's elsewhere, or in the drawer  | Moves it here (unplacing what was recorded) |
| An unknown device ID                     |                                   | Identify                                    |
| A target whose device ID can't be read   | A board it could be               | Keeps it, unverified                        |
| A target whose device ID can't be read   | Nothing, or a board it can't be   | Identify                                    |
| Nothing answers                          | A board                           | Reports it; `--clear-empty` unplaces it     |
| The port can't be read (below)           | Anything                          | Reports an error; the board stays           |

A port can't be read when this user has no permission to open the probe (probe-rs lists it as `inaccessible`, or
the USB device can't be opened: on Linux, the probe needs a udev rule), another program has the probe open,
probe-rs times out, or probe-rs prints something probectl doesn't recognize. Those are errors, never an empty
port, so `--clear-empty` leaves the board alone; the scan goes on to the next port and exits 1.

A target whose debug port is locked (AP 0 has no access to the system, as with Nordic's APPROTECT) gives up only
its DPIDR, so its port's message says it's locked rather than "device ID unreadable": "debug port locked
(APPROTECT); erase-all to unlock" on an nRF54L, whose CTRL-AP still answers with its part number (a locked nRF54L15
is still known as one, and matched against the boards recorded), and "debug port most likely locked:" with what AP 0
read on other chips. Scan never erases anything.

A target can't be the recorded board when its DPIDR or device code differs from the one recorded, when probe-rs
detects a chip of another family, or when its vendor rules the board's chip out (an STMicroelectronics chip where a
Nordic board is recorded, say). Two boards with the same chip and no readable ID look alike to probectl, so swapping
those needs `probectl place`.

Identify asks (with `-i`, the default on a terminal) whether the board is new or an existing board without a
device ID. For a new board it shows what was read, then asks for the chip (numbered candidates, or any probe-rs
chip name), a name (suggested from the chip: `stm32g030-2`), a description and labels:

```
swd4.3: unknown board (STMicroelectronics STM32G03x/G04x, Cortex-M0+, 64 KB flash, 48 pins, device ID 003600704e32500620373830)
  [n]ew board, [e]xisting board, or [s]kip [n]: n
    1) STM32G030C8
    2) STM32G031C8
    3) STM32G041C8
  Chip (number or probe-rs name) [1]:
  Name [stm32g030-2]:
```

The existing-board list leaves out boards whose recorded DPIDR or device code differs, and puts the recorded board,
then boards of the family read, first. Without a terminal, scan lists what needs identifying (with "could be A, B,
C" when it has candidates) and exits 1. Scan also offers to add probes on USB that aren't in the inventory.
`--dry-run` changes nothing, and exits 1 if anything would change. If probe-rs can't list probes, scan says why and
exits 1 without scanning. Warnings (a port read through probe-rs because it couldn't be opened directly, a failed
`probe-rs chip list`) are printed, and are in the JSON's `warnings`.

`--json` never asks: it reports the ports to identify in `needs_attention`, and the ports it couldn't read in
`errors`. Every port result has `port`, `outcome`, `message`, `board`, `changes` (whether the inventory changed, or
would) and `locked` (why the target's debug port looks locked, as the message says it, or `null`). One for a target
scan read (identify, or skipped) also has:

- `read`: `dpidr`, `vendor`, `device_code`, `family`, `line`, `lines`, `flash_kb`, `package`, `pins`, `core`,
  `chip` (the chip probe-rs detected) and `device_id`. Anything not read is `null`
- `chip`: the chip the prompt would default to: the detected one, else the recorded board's when the target could be
  that board, else the only candidate. The text and the prompt describe what was read, not a chip that only comes
  from the inventory
- `candidates`: the probe-rs chip names it could be
- `suggested_name`: the name the prompt would suggest

When scan adds or identifies a board, it records the DPIDR, device code and flash size it read, and fills in any
that are missing when it verifies one.

### Chips scan identifies

| Family                                   | Recognized by                                   | Device ID                  | Also read                       |
|------------------------------------------|-------------------------------------------------|----------------------------|---------------------------------|
| nRF52833, nRF52840, nRF54L15             | Nordic device code 0x00D, 0x008, 0x01C          | FICR `DEVICEID`            |                                 |
| Other nRF51, nRF52, nRF53, nRF54L, nRF91 | probe-rs's detected chip, or Nordic's ROM table | FICR `DEVICEID`            |                                 |
| STM32G0                                  | ST device code 0x466, 0x456, 0x460, 0x467       | 96-bit UID at `0x1FFF7590` | flash size, package (pin count) |

A Nordic chip whose device code isn't in the table has its ID read as each Nordic family in turn. A chip whose
vendor scan can't tell (no vendor ROM table, and probe-rs doesn't detect it) has no ID read at all: another
vendor's chip can have RAM where a Nordic chip has its device ID.

Device IDs are stored as lowercase hex words in address order. Any other chip is reported by vendor, with its
device code when it has one ("unknown STMicroelectronics chip, device code 0x413"), so it's clear what to add.
Candidates come from `probe-rs chip list`: names that start with one of the device code's lines and, for ST, whose
flash-size code and pin-count letter match what was read. On an STM32G030C8 that leaves `STM32G030C8`,
`STM32G031C8` and `STM32G041C8`: the chip can't tell G030, G031 and G041 apart.

To add a family, add a `Family` to `FAMILIES` in `probectl/src/probectl/chips.py`: its vendor, probe-rs chip-name
prefixes, device codes and the chip-name prefixes each covers (`lines`), the unique ID's address and length, and,
if the chip has them, the flash-size and package words and a package-code-to-pin-letter map. A vendor whose chip
names encode flash and pins needs a name decoder (`name_parts`; ST's is there). Measure the addresses on a real
board: they move between series.

### Hardware access

probectl reads the chip itself on CMSIS-DAP v2 probes: it opens the port's USB interface (the number in its probe-rs
selector) and speaks CMSIS-DAP over SWD, in one attach per port. It reads the DPIDR, walks the ROM tables from AP 0
for the vendor and device code, reads CPUID for the core, and reads the family's unique ID, flash size and package
words, then powers the debug domain back down and disconnects, as probe-rs does. Before any memory read it checks
that AP 0 is a MEM-AP with access to the system; if it isn't, the chip is taken as locked, and only Nordic's CTRL-AP
(AP 2 on an nRF54L: its APPROTECT status and part number) is read. Only ADIv5 targets on AP 0 are read this way. A
port that can't be opened, or a probe that fails before the target is asked, falls back to probe-rs with a warning.

Not supported yet: SWD targets that start dormant or share a multidrop bus, such as an RP2040 or RP2350 behind a
Raspberry Pi Debug Probe. probectl sends only the JTAG-to-SWD switch, with no dormant wake-up and no TARGETSEL, so
nothing answers and scan reports such a port as empty. Don't run `scan --clear-empty` on a bench with those boards:
it would unplace them.

The `probe-rs` CLI is used for:

- `probe-rs list`: which probes are on USB, their selectors and kind
- `probe-rs info`: whether a target answers and which chip it is, for vendors probe-rs detects (Nordic)
- `probe-rs chip list`: the chip names offered at identify
- Other probes (ST-Link, J-Link), or a CMSIS-DAP port that can't be opened directly: `probe-rs info --verbose` for
  the vendors and `probe-rs read` for device IDs, only as the chip probe-rs detected or as a family of the vendor
  the ROM table names. STM32 chips aren't identified on these

Leases:

- `probectl status`: every held lease and its holder (pid, host, project, purpose, start time)
- `probectl run TARGET [--wait] -- COMMAND...`: lease the target, run the command, release when it exits, and exit
  with its status
- `probectl shell TARGET [--wait]`: the same with `$SHELL`, for hand work
- `probectl which TARGET`: print the selector without a lease. Racy; for lookups only

`TARGET` is one of:

- `--profile LABEL [--project NAME]`: the first free board with that label, on a present, non-manual probe
- `--board NAME`: that board, wherever it's placed
- `--probe NAME[.PORT]`: one port, or the whole probe

The project comes from `--project`, else `$PROBECTL_PROJECT`, else the nearest `pyproject.toml` with
`[tool.probectl] project = "..."` or `Cargo.toml` with `[package.metadata.probectl] project = "..."`.

A held target fails at once, naming the holder, with exit status 75; `--wait` waits instead. The command gets:

| Variable         | Value                                                 |
|------------------|-------------------------------------------------------|
| `PROBE_RS_PROBE` | The leased port's selector (not for a whole probe)    |
| `PROBECTL_PORT`  | `swd4.2` (not for a whole probe)                      |
| `PROBECTL_BOARD` | The board's name, when there is one                   |
| `PROBECTL_CHIP`  | The board's chip                                      |
| `PROBECTL_PROBE` | The probe's name                                      |

```sh
# Flash a free widget5_1 board, wherever it is
probectl run --project widget --profile widget5_1 -- probe-rs download --chip nRF54L15 widget.elf

# .cargo/config.toml
runner = "probectl run --profile widget5_1 -- probe-rs run --chip nRF54L15"
```

## Python API

```python
from probectl import Bench, ProfileTarget, holder_info

bench = Bench.open()
bench.find_boards("acme", "nrf54l15")         # placed boards with that label; no hardware touched
bench.available("acme", profile="nrf54l15")   # ... and on a probe that's on USB

holder = holder_info(project="acme", purpose="flash stage0")
with bench.lease_profile("acme", "nrf54l15", holder) as lease:
    lease.board.name, lease.selector            # the selector is resolved from `probe-rs list`

# Several targets and plain lock names in one pass
with bench.lease(["rig/nrf54l15", ProfileTarget("acme", "nrf54l15")], holder) as lease:
    lease.pick(ProfileTarget("acme", "nrf54l15")).board
```

- `Bench`: lookups (`probes`, `boards`, `find_boards`, `find_probes`, `available`), leases (`lease`,
  `lease_profile`, `lease_board`, `lease_probe`), placement edits that take leases (`place`, `unplace`,
  `add_board`, `rename_board`, `remove_board`, `remove_probe`), and `inventory` for the other edits
- Targets: `ProfileTarget`, `ProbeProfileTarget` (a whole probe by label), `AnyBoardTarget` (any free board from a
  list, in order), `BoardTarget`, `ProbeTarget`, or a plain `namespace/name` lock name
- `AnyBoardTarget(boards, what="")`: a pool over the named boards (placed, on a non-manual probe that's on USB),
  tried in the given order, for a client that chose the candidates itself (pytest-hwi, from board specs). `what`
  says why these boards, in messages, and is part of its identity: two targets over the same boards with different
  `what`s are two pools
- In one lease, equal targets get one pick. Board pools (`ProfileTarget`, `AnyBoardTarget`) get boards of their own,
  and probe pools (`ProbeProfileTarget`) probes of their own, trying other picks when one pool's first choice is
  another's only one. A probe pool and a board pool may share a port. Too few candidates between them raises
  `Overlap`, without waiting
- `Locks`: the lock files themselves. Fixed sets are taken in one sorted pass, so clients can't deadlock. "Any one
  of these" pools are tried without blocking once the fixed set is held, and a waiting client releases everything
  between tries. Pools with the same `group` get options that share no lock
- `scan(bench, ..., identify=callback)`: the scan, with identification as a callback. The callback gets a `Found`
  with what was read (`identity`), the device ID, `candidates` and `suggested_name`
- `bench.read_device_id(selector, chip)`: read a placed chip's device ID (as `BenchRig.verify` does), `None` when
  it can't be read
- `pick.to_dict()` / `bench.pick_from(data)`: carry a lease's pick to another process, which uses the hardware
  under the first one's lease (`Lease(Locks(), picks)` holds no lock). `pick.locks` names the port locks it covers
- `bench.inventory.set_board(name, ...)` and `set_probe(name, ...)`: change only the fields given. A field's default
  is `UNSET` (leave it as it is), so `device_id=None` clears it
- `parse_port("swd4.0")`: the probe name and port number (`("swd4", 0)`; `("swd4", None)` for a bare probe name)
- Errors: `BenchError`, with `Busy` (names the holder), `NotFound`, `NotPresent`, `Overlap` and `ProbeRsError` (a
  probe-rs command failed, or probe-rs isn't installed)
- `bench.probe_rs_error`: why the last `probe-rs list` failed (probe-rs not installed, say), else `None`. Probes
  then read as absent, and `NotPresent` gives this reason rather than "not on USB"

## API and compatibility

The API is:

- the names importable from `probectl`, and the members this README describes. Other public members (such as
  `Bench.open_dap`) are internal
- the `probectl` command: its commands, options, exit statuses and `--json` keys
- the variables and file locations below, and the inventory and lock files, as [Upgrades](#upgrades) promises

Submodules (`probectl.scan`, `probectl.inventory`, …) are internal, and can change in any release. While the version
is 0.x, a breaking change to the API comes only in a minor release (0.2.0), with a note in the release. Patch
releases don't break it.

## Files and environment

| What           | Default                                  | Override               |
|----------------|------------------------------------------|------------------------|
| Inventory      | `$XDG_DATA_HOME/probectl/bench.db`       | `$PROBECTL_DB`         |
| Lock files     | `$XDG_STATE_HOME/probectl/locks/`        | `$PROBECTL_STATE_DIR`  |
| probe-rs       | `probe-rs` on `PATH`                     | `$PROBECTL_PROBE_RS`   |

Locks are per machine and per user: the lock directory is under the user's home, so two accounts on one machine
don't exclude each other. Pointing several accounts' `PROBECTL_STATE_DIR` at one directory isn't supported: with the
usual umask, each lock file is writable only by the account that created it, and the others get an error when they
take that lock. The kernel drops a lock when its holder dies, so leases never go stale. Nothing stops a plain
`probe-rs` command from using a leased probe: leases only work between clients that take them.

### Upgrades

One machine often has several probectl copies sharing the inventory and the locks: the installed tool, plus one in
each project's environment. They keep working together across releases:

- **Upgrades on open only add.** A newer probectl may add tables, indexes, and columns that are nullable or have a
  default, when it opens the inventory. Every probectl from the first release on keeps working on the upgraded
  database, and ignores what it doesn't know
- **Anything else is explicit.** A change older versions can't work with is never applied on open: the newer
  probectl refuses the database and names the command to run (`probectl migrate`), so you choose when, and upgrade
  every copy first. A probectl that finds a database newer than it can work with refuses it and says to upgrade
- **Lock names and the lock directory's layout don't change**, since two versions that locked differently wouldn't
  exclude each other

The inventory's SQLite `user_version` holds both numbers, as `format * 1000 + revision`: a database at 2 is format 0,
revision 2. Opening a database at the current version writes nothing.

## License

MIT OR Apache-2.0, as the rest of the repository: see [the top-level README](../README.md#license).
