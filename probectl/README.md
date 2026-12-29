# probectl

A tool that manages an inventory of a machine's debug probes and the boards
on them, with leases on probe ports. Every project and tool a user runs on the
machine (test suites, flash scripts, cargo runners) finds hardware and locks it
the same way.

Probectl is useful when working with multiple debug probes being used by multiple projects:

- **Inventory**: a SQLite database of probes, boards, which port each board is on, what kind of board each is (its
  **spec**) and the **tags** a user gives boards and probes
- **Leases**: exclusive `flock` locks on probe ports, recording who holds them. Every project that uses a board
  takes the same lock
- **Scan**: attach on each port, work out what chip is there and read its unique device ID, and bring the inventory
  up to date when boards move. For a new board, it offers the probe-rs chip names the chip could be, and the specs
  that fit that chip
- **`probectl run`**: lease a board, point `PROBE_RS_PROBE` at it, and run a command
- **`probectl serve`**: a web page over the bench: its probes, boards and leases, scans, adding boards and probes,
  and esp32-swd probes' status, polling and current (see "Web UI" below)

The CLI is built on click and rich. For what touches hardware, see "Hardware access" below.

## Install

Releases are tags of the GitHub repository; nothing is published to PyPI. The command, from a tag:

```
uv tool install "probectl @ git+https://github.com/DanSimon/embedded-tools@v0.2.0#subdirectory=probectl"
```

As a library dependency (uv):

```toml
[tool.uv.sources]
probectl = { git = "https://github.com/DanSimon/embedded-tools", tag = "v0.2.0", subdirectory = "probectl" }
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
- **Spec**: what kind of board it is, by the name of its board spec: a YAML file of facts about that kind of board
  (chip, parts, pins) that pytest-hwi, edeploy and the `boardspec` crate read (see
  [boardspec](../boardspec/README.md)). A board has at most one, and one name for every client on the machine, so
  every specs directory used with the bench names that kind of board the same. Several boards can share a spec; a
  lookup then takes any free one
- **Tag**: a name a user gives a board or probe, any number each (`eboot_test_board`, `esp32_swd_dut`): letters,
  digits and `_.+-`. Tags mark what a spec doesn't say, such as boards a suite may erase, or a probe that is itself
  the device under test. A lookup by tags takes only what has all of them
- **Manual probe**: one that's only used when named, never found by spec or tag (a probe for hand-flashing, say)

probectl reads a spec only to check that its `probe.chip` is the board's chip, and to offer the specs that fit a new
board's chip. Specs are found in `--spec-dir`, else the directory `$BOARDSPEC_DIR` names.

## Setting up a bench

```
probectl probe list                                 # shows the probes on USB that aren't in the inventory
probectl probe add swd4 --selector 1209:0001:F412FAE043A8 --ports 4
probectl probe add hand --selector 1366:0105:000123456 --manual
probectl scan -i                                    # name each board found, and give it its spec and tags
probectl board set nrf54l15-3 --tag erasable        # tag a board later
probectl probe list
```

After moving boards around, `probectl scan` puts each board it recognizes by device ID on its new port. A board
whose ID can't be read (a protected chip, or a family probectl can't read) is moved with `probectl place`.

## CLI

Every command except `run`, `shell` and `serve` takes `--json`, printing the same information as JSON on stdout
(errors still go to stderr, with the same exit status). `probectl COMMAND --help` lists each command's options.

Inventory (none of these touch a target):

- `probectl probe list [--all]`: probes, their ports and boards, whether each probe is present and who holds each
  port, and probes on USB that aren't in the inventory. `--all` adds unplaced boards (the JSON always has them). If
  probe-rs can't list probes (it isn't installed, say), each probe shows as `unknown` and a warning says why
- `probectl probe show NAME`: one probe's fields, whether it's on USB (and its USB interfaces), and its ports
- `probectl probe add NAME --selector VID:PID:SERIAL [--ports N] [--manual] [--description D] [--tag TAG]...`
- `probectl probe set NAME [...] [--tag TAG]... [--untag TAG]...`, `probectl probe rm NAME`
- `probectl board list`: every board, with its chip, port (or `-` when unplaced), spec, tags and description
- `probectl board show NAME`: one board's fields (with its device code's line, `0x466 (STM32G03x/G04x)`, when
  probectl knows it), its placement (when it was placed and last verified by scan), and who holds its port
- `probectl board add NAME --chip CHIP [--dpidr X] [--device-id X] [--device-code X] [--flash-kb N] [--at PORT] [--description D] [--spec SPEC] [--spec-dir DIR] [--tag TAG]...`
- `probectl board set NAME [...] [--tag TAG]... [--untag TAG]...`, `probectl board rm NAME`. An empty `--spec`,
  `--dpidr`, `--device-id`, `--device-code` or `--flash-kb` clears it
- `probectl board rename NAME NEW`: keeps the board's fields, spec, tags and placement

`board add` and `board set` refuse a spec whose `probe.chip` is another chip than the board's. A spec they can't
check (no specs directory, no such spec, or one that doesn't load) is stored with a warning.
- `probectl place BOARD PORT`, `probectl unplace BOARD`

Changing a placement, renaming a placed board, or removing one takes the leases of the ports involved, so it fails
(naming the holder, exit status 75) while someone is using them.

Scanning:

- `probectl scan [-i | --no-input] [--dry-run] [--clear-empty] [--json] [--spec-dir DIR] [PORT|PROBE]...`

For each free port of each present probe (held ports are skipped), scan attaches, works out what it can about the
chip (below), reads its device ID, and:

| Found                                    | Inventory says                    | Scan                                        |
|------------------------------------------|-----------------------------------|---------------------------------------------|
| A known board's device ID                | That board is here                | Marks it verified                           |
| A known board's device ID                | It's elsewhere, or in the drawer  | Moves it here (unplacing what was recorded) |
| An unknown device ID                     |                                   | Identify                                    |
| A target whose device ID can't be read   | A board it could be               | Keeps it, unverified                        |
| An unlocked target, device ID unreadable | Nothing, or a board it can't be   | Identify                                    |
| A target whose debug port is locked      | Nothing, or a board it can't be   | Reports it locked; never identifies it      |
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
read on other chips. A locked target is never identified, since nothing tells it apart from other boards of its
chip: its port is reported `locked`, and needs attention. Unlock it (erase-all) and scan again, or add it with
`probectl board add` and `probectl place`. Scan never erases anything.

Reading an RP2040 board's device ID reboots it (see [Chips scan identifies](#chips-scan-identifies)): its firmware
starts again from a clean boot. Scan only reads free ports, so no lease holder is using the board, and every scan
that reads one reboots it, `--dry-run` and the web page's scans included. The port's message ends "rebooted to read
its flash ID". A reboot that may not have happened is a warning: the RP2040 may be held in its bootrom, and a power
cycle, or the next scan, brings it back.

A target can't be the recorded board when its DPIDR or device code differs from the one recorded, when probe-rs
detects a chip of another family, or when its vendor rules the board's chip out (an STMicroelectronics chip where a
Nordic board is recorded, say). Two boards with the same chip and no readable ID look alike to probectl, so swapping
those needs `probectl place`.

Identify asks (with `-i`, the default on a terminal) whether the board is new or an existing board without a
device ID. For a new board it shows what was read, then asks for the chip (numbered candidates, or any probe-rs
chip name), a name (suggested from the chip: `stm32g030-2`), a description, its spec and its tags:

```
swd4.3: unknown board (STMicroelectronics STM32G03x/G04x, Cortex-M0+, 64 KB flash, 48 pins, device ID 003600704e32500620373830)
  [n]ew board, [e]xisting board, or [s]kip [n]: n
    1) STM32G030C8
    2) STM32G031C8
    3) STM32G041C8
  Chip (number or probe-rs name) [1]:
  Name [stm32g030-2]:
  Description:
    1) acme_sensor  Acme sensor board, rev B
  Spec (number, name, or - for none) [1]:
  Tags (space-separated, empty for none):
```

The spec question offers the specs whose `probe.chip` is the chosen chip, from `--spec-dir` or `$BOARDSPEC_DIR`,
with each spec's `board.description`; the only one is the default. A spec named that isn't offered is checked as
`board add` checks it. Without a specs directory, the question isn't asked, and a warning says so. Scan's messages
name a board with its spec: `nrf54l15-3 (acme_sensor), device ID …`.

The existing-board list leaves out boards whose recorded DPIDR or device code differs, and puts the recorded board, then
boards of the family read, first. Without a terminal, scan lists what needs identifying (with "could be A, B, C" when it
has candidates) and exits 1. Scan also offers to add probes on USB that aren't in the inventory, and grows a probe's
port count to the interfaces probe-rs shows for it (it never shrinks one). `--dry-run` changes nothing in the inventory
(it still reboots the RP2040 boards it reads), and exits 1 if anything would change. If probe-rs can't list probes, scan
says why and exits 1 without scanning. Warnings (a port read through probe-rs because it couldn't be opened directly, a
failed `probe-rs chip list`, an RP2040 that may be held in its bootrom) are printed, and are in the JSON's `warnings`.

`--json` never asks: it reports the ports to identify, and the locked ones, in `needs_attention`, and the ports it
couldn't read in `errors`, and the probes whose port count grew in `resized` (`name`, `ports`, `was`). Every port result
has `port`, `outcome`, `message`, `board`, `changes` (whether the inventory changed, or would), `spec` (the board's spec
after the scan, or `null`), `locked` (why the target's debug port looks locked, as the message says it, or `null`) and
`rebooted` (whether scan rebooted the board to read its device ID). One for a target scan read (identify, skipped, or
locked) also has:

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

| Family                                   | Recognized by                                   | Device ID                            | Also read                       |
|------------------------------------------|-------------------------------------------------|--------------------------------------|---------------------------------|
| nRF52833, nRF52840, nRF54L15             | Nordic device code 0x00D, 0x008, 0x01C          | FICR `DEVICEID`                      |                                 |
| Other nRF51, nRF52, nRF53, nRF54L, nRF91 | probe-rs's detected chip, or Nordic's ROM table | FICR `DEVICEID`                      |                                 |
| STM32G0                                  | ST device code 0x466, 0x456, 0x460, 0x467       | 96-bit UID at `0x1FFF7590`           | flash size, package (pin count) |
| RP2040                                   | TARGETID 0x01002927 (part number 0x1002)        | QSPI flash unique ID (board reboots) |                                 |

A Nordic chip whose device code isn't in the table has its ID read as each Nordic family in turn. A chip whose
vendor scan can't tell (no vendor ROM table, and probe-rs doesn't detect it) has no ID read at all: another
vendor's chip can have RAM where a Nordic chip has its device ID.

A chip with only Arm's ROM table, such as the RP2040's Cortex-M0+, is known by its debug port's TARGETID instead: the
designer as the vendor, the part number as the device code. The RP2040 has no unique ID of its own, so a board's is
its QSPI flash chip's 64-bit unique ID (the flash's `0x4B` command; what pico-sdk's `pico_unique_board_id` returns),
read only on CMSIS-DAP probes. The flash can't take the command while the chip runs from it, so scan resets the chip
through its Rescue DP, which parks it in its bootrom, calls the bootrom's `connect_internal_flash` and
`flash_exit_xip` through the debugger, reads the ID twice (it counts only if both reads agree), and reboots the chip
through its watchdog. A flash without the command reads as "device ID unreadable". A board recorded without a device
ID goes to identify on the first scan that reads one, which offers it first.

Device IDs are stored as lowercase hex words in address order. Any other chip is reported by vendor, with its
device code when it has one ("unknown STMicroelectronics chip, device code 0x413"), so it's clear what to add.
Candidates come from `probe-rs chip list`: names that start with one of the device code's lines and, for ST, whose
flash-size code and pin-count letter match what was read. On an STM32G030C8 that leaves `STM32G030C8`,
`STM32G031C8` and `STM32G041C8`: the chip can't tell G030, G031 and G041 apart.

To add a family, add a `Family` to `FAMILIES` in `probectl/src/probectl/chips.py`: its vendor, probe-rs chip-name
prefixes, device codes and the chip-name prefixes each covers (`lines`), the unique ID's address and length (`None` for
a chip without one, or whose ID a routine reads: `uid_read`), and, if the chip has them, the flash-size and package
words and a package-code-to-pin-letter map. A vendor whose chip names encode flash and pins needs a name decoder
(`name_parts`; ST's is there). A multidrop chip also needs a `Multidrop` entry in `MULTIDROP`. Measure the addresses on
a real board: they move between series.

### Hardware access

probectl reads the chip itself on CMSIS-DAP v2 probes: it opens the port's USB interface (the number in its probe-rs
selector) and speaks CMSIS-DAP over SWD, in one attach per port. It reads the DPIDR, walks the ROM tables from AP 0 for
the vendor and device code, reads CPUID for the core, and reads the family's unique ID, flash size and package words,
then powers the debug domain back down and disconnects, as probe-rs does. It writes to a target only on an RP2040, and
only to read its flash ID: memory writes, halting and running core 0, its core registers, and the Rescue DP's reset.
Before any memory read it checks that AP 0 is a MEM-AP with access to the system; if it isn't, the chip is taken as
locked, and only Nordic's CTRL-AP (AP 2 on an nRF54L: its APPROTECT status and part number) is read. Only ADIv5 targets
on AP 0 are read this way. A port that can't be opened, or a probe that fails before the target is asked, falls back to
probe-rs with a warning.

Multidrop chips share one SWD bus between several debug ports, and a host selects one with a TARGETSEL write. Without
one, an attach reaches whichever debug port the last host left the bus on, or none. probectl knows the chips in
`MULTIDROP` in `probectl/src/probectl/chips.py` (the RP2040): when the debug port that answers reads one of their
TARGETIDs, or nothing answers at all, it wakes the bus from dormant, selects the chip's debug port (core 0's, on an
RP2040) and checks its TARGETID and DLPIDR before powering it up. The one that answered isn't powered up first: on an
RP2040 it can be the Rescue DP, where a power-up request resets the chip, which only the flash ID read does on purpose.
Other multidrop or dormant targets (the RP2350, say) aren't supported yet, and neither is multidrop through probe-rs,
for probes probectl doesn't read directly.

The `probe-rs` CLI is used for:

- `probe-rs list`: which probes are on USB, their selectors and kind
- `probe-rs info`: whether a target answers and which chip it is, for vendors probe-rs detects (Nordic)
- `probe-rs chip list`: the chip names offered at identify
- Other probes (ST-Link, J-Link), or a CMSIS-DAP port that can't be opened directly: `probe-rs info --verbose` for
  the vendors and `probe-rs read` for device IDs, only as the chip probe-rs detected or as a family of the vendor
  the ROM table names. STM32 chips aren't identified on these

Leases:

- `probectl status`: every held lease and its holder (pid, host, purpose, repo, worktree, start time)
- `probectl run TARGET [--wait] -- COMMAND...`: lease the target, run the command, release when it exits, and exit
  with its status
- `probectl shell TARGET [--wait]`: the same with `$SHELL`, for hand work
- `probectl which TARGET`: print the selector without a lease. Racy; for lookups only

`TARGET` is one of:

- `--spec SPEC` and `--tag TAG`... (either or both): the first free board with that spec and every tag given, on a
  present, non-manual probe
- `--board NAME`: that board, wherever it's placed
- `--probe NAME[.PORT]`: one port, or the whole probe

The lease records the git repo and worktree of the working directory, so `probectl status` and "held by" messages
name the repo. A held target fails at once, naming the holder, with exit status 75; `--wait` waits instead. The
command gets:

| Variable         | Value                                                 |
|------------------|-------------------------------------------------------|
| `PROBE_RS_PROBE` | The leased port's selector (not for a whole probe)    |
| `PROBECTL_PORT`  | `swd4.2` (not for a whole probe)                      |
| `PROBECTL_BOARD` | The board's name, when there is one                   |
| `PROBECTL_CHIP`  | The board's chip                                      |
| `PROBECTL_PROBE` | The probe's name                                      |

```sh
# Flash a free widget5_1 board, wherever it is
probectl run --spec widget5_1 -- probe-rs download --chip nRF54L15 widget.elf

# .cargo/config.toml
runner = "probectl run --spec widget5_1 -- probe-rs run --chip nRF54L15"
```

## Web UI

`probectl serve [--host ADDR] [--port P] [--allowed-host NAME]... [--spec-dir DIR] [--open]` serves a page and a
JSON API over the bench, on `http://127.0.0.1:7878/` by default, until Ctrl-C or SIGTERM. `--open` opens the page in
the default browser.

The page has three tabs, each label giving its count:

- **Probes**: every probe with its ports, boards, presence and leases, then the probes on USB that aren't in the
  inventory
- **Leases**: the held leases with their holders (purpose, repo, worktree, pid, host and how long)
- **Unplaced boards**

The URL's fragment (`#probes`, `#leases`, `#unplaced`) selects the tab, so a reload or a link keeps it. The page
refreshes every 2 s while it's open, and touches no target to do so.

From the page you can:

- **Scan** every port, one probe or one port. The scan runs in the server, as `probectl scan --no-input` does
  (held ports are skipped, nothing is erased), and the page shows each port's result as it comes in. One scan runs
  at a time. The results panel, and the identify forms in it, are hidden once the scan finished more than an hour
  ago; each port's last outcome still shows in its probe's table.
- **Identify** each port the scan left to identify, with a form like `probectl scan -i`'s questions: a new board (chip,
  name, description, spec, tags) or one of the existing boards the target could be. Recording it scans that port again,
  and refuses if the target there isn't the one the scan read (its device ID, or for a chip without one, its DPIDR and
  device code): scan again then. An RP2040 is rebooted again by that scan. Identifying is refused while a scan runs.
- **Add a board** by hand, as `probectl board add`, placing it on a port or not, and **add a probe** found on USB,
  as `probectl probe add`.

A new board's spec is checked against its chip as `probectl board add` does it, and the specs offered for a chip
are those in `--spec-dir`, else `$BOARDSPEC_DIR`. Edits that need a held port fail, naming the holder.

The API is under `/api/`, and answers with the CLI's `--json` shapes:

| Route | Does |
|-------|------|
| `GET /api/bench` | the keys of `probectl probe list --all --json`, plus `boards` (every board), `leases` (as `probectl status --json`) and `warnings` |
| `POST /api/scans` | start a scan: `{"only": ["swd4", "swd2.1"], "clear_empty": false}`, every port when `only` is empty |
| `GET /api/scans/current` | the running or last scan: `state` (`none`, `running`, `done`, `failed`), `ports` so far, and `report` (as `probectl scan --json`) once done. A port to identify also has `described` and `boards`, the existing boards it could be |
| `POST /api/identify` | `{"port", "device_id", "dpidr", "device_code"}` from the scan's `read`, plus `"kind": "new"` with `name`, `chip`, `description`, `spec` and `tags`, or `"kind": "existing"` with `name` |
| `POST /api/boards` | add a board: `name`, `chip`, `port`, `description`, `spec`, `tags`, `device_id`, `dpidr`, `device_code`, `flash_kb` |
| `POST /api/probes` | add a probe: `name`, `selector`, `ports`, `manual`, `description`, `tags` |
| `GET /api/specs?chip=C` | the specs whose `probe.chip` is C (every spec without `chip`), with their descriptions |
| `GET /api/chips?prefix=P` | probe-rs's chip names starting with P |
| `GET /api/probes/NAME/esp32-swd` | the esp32-swd panel: `available` (swdprobe is installed), `found`, `status` (firmware, features, port and interface counts, `routes`), `ports` (each port's interface, target, DPIDR and polling), `polling`, `current`, `warning`, `errors`, `note`, and `paused` (the leased port and its holder) |
| `POST /api/probes/NAME/esp32-swd/polling` | `{"port": 2, "on": false}`, or without `port` for every port; 409 while a port of the probe is leased |

Errors are `{"error": ..., "holder": ...}`, with status 400 (bad input), 403 (a refused request), 404 (no
such board or probe), 409 (a held port, or a busy server) or 502 (probe-rs failed).

### esp32-swd probes

A probe whose selector is `1209:0001:SERIAL` gets an esp32-swd button, which opens a panel read through `swdprobe`,
the esp32-swd firmware's host library. `1209:0001` is the pid.codes test ID, which devices other than esp32-swd
probes use too, so the panel reads a probe only once swdprobe finds an esp32-swd with its serial (by the USB
manufacturer string). swdprobe is an optional dependency, for Python 3.12 or later:

```
uv tool install "probectl[esp32-swd] @ git+https://github.com/DanSimon/embedded-tools@v0.2.0#subdirectory=probectl"
```

Without it, the panel says what to install. The panel shows:

- the probe's firmware version and features, and its port and interface counts;
- each port's USB interface, its target (`present` with its DPIDR, `absent` or `unknown`) and whether the probe polls
  it. A port no interface is routed to shows `not routed`, and one whose interface another client holds `in use`;
- the current monitor's reading (current, bus voltage and power), with a line of the readings since the panel
  opened, up to 5 minutes.

A switch per port, and one for every port, turns the probe's background polling on or off. The setting lasts until
the probe reboots.

The server reads a probe only while a page shows its panel, open on the Probes tab: the current about once a
second, the rest at most every 5 s. A read claims a USB interface for a few milliseconds, and probe-rs fails if it
opens the probe at that moment. So while probectl shows any of the probe's ports leased, the server doesn't read the
probe or switch its polling: the panel shows its last reading, paused, naming the holder. A probe-rs run without a
probectl lease isn't seen, and can collide with a read while a panel is open.

probectl leases port N of a probe through USB interface N. When the probe has an interface routed to another port,
the panel warns which port each such lease reaches. The page doesn't move interfaces: `swdprobe select` does.

### Security

The server has no authentication: it acts as the user who runs it, on their inventory and leases. Anything that can
reach its address can use it, to scan, add boards and switch polling as well as to look. By default that's the
machine itself. To serve it further, bind it with `--host` to an address a reverse proxy reaches, and name the
hostname the proxy forwards with `--allowed-host`: everything that can reach the proxy can then use the page, unless
the proxy authenticates. For any other address but loopback, the server prints a warning.

A web page on another site, open in the same browser, can still send requests to the server. Even a read can touch
hardware, so every `/api/` request must pass three checks, or gets 403:

- its `Host` names `127.0.0.1`, `localhost`, `::1`, the `--host` address or an `--allowed-host`, which stops a DNS
  rebinding page;
- it carries the header `X-Probectl: 1`, which a cross-site page can't send without a CORS preflight, and the server
  doesn't answer preflights;
- a write is a `POST` with a JSON body (`Content-Type: application/json`), which a cross-site form can't send.

The page's own files are served without these checks, and forbid being framed by another site.

## Python API

```python
from probectl import Bench, MatchTarget, holder_info, repo_and_worktree

bench = Bench.open()
bench.find_boards("nrf54l15_dk", tags={"erasable"})      # placed boards with that spec and tag; no hardware touched
bench.available(MatchTarget("nrf54l15_dk"))             # ... and on a probe that's on USB

repo, worktree = repo_and_worktree()
holder = holder_info(purpose="flash stage0", repo=repo, worktree=worktree)
with bench.lease_match(holder, spec="nrf54l15_dk") as lease:
    lease.board.name, lease.selector                      # the selector is resolved from `probe-rs list`

# Several targets and plain lock names in one pass
with bench.lease(["rig/nrf54l15", MatchTarget("nrf54l15_dk")], holder) as lease:
    lease.pick(MatchTarget("nrf54l15_dk")).board
```

- `Bench`: lookups (`probes`, `boards`, `find_boards`, `find_probes`, `available`), leases (`lease`,
  `lease_match`, `lease_board`, `lease_probe`), placement edits that take leases (`place`, `unplace`,
  `add_board`, `rename_board`, `remove_board`, `remove_probe`), and `inventory` for the other edits
- Targets: `MatchTarget(spec=None, tags=())` (a board by spec, tags or both), `ProbeTagTarget(tags)` (a whole probe
  by tags), `AnyBoardTarget` (any free board from a list, in order), `BoardTarget`, `ProbeTarget`, or a plain
  `namespace/name` lock name
- `AnyBoardTarget(boards, what="")`: a pool over the named boards (placed, on a non-manual probe that's on USB),
  tried in the given order, for a client that chose the candidates itself (pytest-hwi, from board specs). `what`
  says why these boards, in messages, and is part of its identity: two targets over the same boards with different
  `what`s are two pools
- In one lease, equal targets get one pick. Board pools (`MatchTarget`, `AnyBoardTarget`) get boards of their own,
  and probe pools (`ProbeTagTarget`) probes of their own, trying other picks when one pool's first choice is
  another's only one. A probe pool and a board pool may share a port. Too few candidates between them raises
  `Overlap`, without waiting
- `Locks`: the lock files themselves. Fixed sets are taken in one sorted pass, so clients can't deadlock. "Any one
  of these" pools are tried without blocking once the fixed set is held, and a waiting client releases everything
  between tries. Pools with the same `group` get options that share no lock
- `holder_info(purpose=, repo=, worktree=)`: what a client records in the locks it holds. `repo_and_worktree()`
  gives the repo and worktree of the working directory, as the CLI records them, and `holder_name(holder)` names a
  holder in a few words (its repo's folder name), as "held by" messages do
- `scan(bench, ..., identify=callback)`: the scan, with identification as a callback. The callback gets a `Found`
  with what was read (`identity`), the device ID, `candidates` and `suggested_name`, and returns a `NewBoard`
  (with its `spec` and `tags`), an `ExistingBoard` or `None`. `progress=callback` gets each port's `PortResult` as
  soon as the port is done, held ports included
- `bench.read_device_id(selector, chip)`: read a placed chip's device ID (as `BenchRig.verify` does), `None` when
  it can't be read. Only IDs read at an address, which leave the chip undisturbed: an RP2040's gives `None`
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

Revision 3 adds boards' specs and the tags of boards and probes. The upgrade takes each board's spec from the
`boardspec=` label that probectl 0.1.0 gave it, and gives nothing tags. probectl 0.1.0 still reads labels, which
later versions keep for it: a spec set by a later version is also written as the board's `boardspec=` label, a
renamed board keeps its labels, and a removed board or probe loses them. A `boardspec=` label that probectl 0.1.0
sets after the upgrade doesn't become a spec, so set specs with a later version.



## License

MIT OR Apache-2.0, as the rest of the repository: see [the top-level README](../README.md#license).
