"""A fake `probe-rs` CLI for tests: `list`, `info`, `read`, `chip list`, `download`, `run` and `attach`, answering from
a JSON world file with what probe-rs 0.32 prints.

The world (`$FAKE_PROBE_RS_WORLD`) is `{"probes": [...], "targets": {selector: target}}`. A probe is
`{"name", "vid", "pid", "serial", "interfaces": [0, 1, ...] or null, "kind"}` (kind `CMSIS-DAP` by default), with
`"inaccessible": true` for one this user has no permission to open, or `"busy": true` for one another program has
open. A target is
`{"chip": detected chip or null, "family": "nRF52" | "nRF54L" | ..., "device_id": [w0, w1] or null}`, where a
family probectl can't read (`"STM32"`, say) has no device ID to give; `"other"` is another vendor's chip whose RAM
holds `device_id` where Nordic's FICR is. `"designer"` is the vendor `info --verbose` names (Nordic by default),
`"info_error"` replaces what `info` prints (with exit status 1), and `"hang": true` makes every command on it hang.
`fake_dap.py` reads the same world for probectl's direct reads, with more target fields.
Every call is appended to `$FAKE_PROBE_RS_LOG`.

`download` and `run` flash a target: `"locked": true` refuses without `--allow-erase-all`, `"flash_error"` replaces
what a flash prints (with exit status 1), and `run` then prints the target's `"logs"` (lines). `"interrupt": true`
makes either send SIGINT to its parent before it exits, as Ctrl-C at a terminal would. `attach` flashes nothing: it
prints the target's `"logs"`, or its `"attach_error"` (with exit status 1), and honors `"interrupt"` too. With
`$FAKE_PROBE_RS_RUNS` set, each of the three appends a JSON line there: its arguments, the `PROBECTL_*` and
`PROBE_RS_*` variables it got, and the probectl locks held while it ran.
"""

from __future__ import annotations

import json
import os
import signal
import sys
import time

#: FICR device-ID address of each family, as probectl's table has them.
ADDRESSES = {"nRF52": 0x10000060, "nRF54L": 0x00FFC304, "nRF53": 0x00FF0204, "nRF91": 0x00FF0204, "nRF51": 0x10000060}
#: probe-rs's STM32 chip list, for `chip list`.
CHIP_LIST = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "chip_list.txt")
PREFIXES = {"nrf52": "nRF52", "nrf54l": "nRF54L", "nrf53": "nRF53", "nrf91": "nRF91", "nrf51": "nRF51"}


def family(chip: str) -> str | None:
    for prefix, name in PREFIXES.items():
        if chip.lower().startswith(prefix):
            return name
    return None


def option(args: list[str], name: str) -> str | None:
    return args[args.index(name) + 1] if name in args else None


#: What probe-rs 0.32 logs (to stderr) when it lists no probe, or one it can't open.
SETUP_HINTS = """\
 WARN probe_rs::util::setup_hints::linux: If your probe is plugged in but not listed, or shown as inaccessible, it \
is most likely a permissions problem.
 WARN probe_rs::util::setup_hints::linux: Your user needs read and write access to the probe's device node: a USB \
node under /dev/bus/usb, or a serial port such as /dev/ttyACM0."""
#: What probe-rs 0.32 prints when nothing answers on the port.
NO_TARGET = """\
Error: No target responded to the debug port. Check that the target is connected and powered, and that the \
SWD/JTAG wiring is correct.

Caused by:
    Target device did not respond to request."""
#: What `info` (not verbose) prints to stderr before its error.
ATTACH_FAILED = "Could not attach to target. Try running with --verbose for more information about the target."


def probe_of(world: dict, selector: str | None) -> dict | None:
    """The world probe a selector names (by VID, PID and serial)."""
    if not selector:
        return None
    parts = selector.split(":")
    vid, pid = parts[0], parts[1].split("-")[0]
    serial = parts[2] if len(parts) > 2 else None
    for probe in world["probes"]:
        if (probe["vid"], probe["pid"]) == (vid, pid) and serial in (None, probe["serial"]):
            return probe
    return None


def open_failure(probe: dict | None) -> str | None:
    """Why probe-rs can't open `probe`, as it says it, if it can't."""
    if probe is None:
        return "Error: Failed to open probe: The selected debug probe was not found.\nThis can be due to permissions."
    if probe.get("inaccessible"):
        return "Error: Failed to open probe: A USB error occurred.\n\nCaused by:\n    permission denied"
    if probe.get("busy"):
        return "Error: Failed to open probe: A USB error occurred.\n\nCaused by:\n    interface is busy"
    return None


def main() -> int:
    args = sys.argv[1:]
    with open(os.environ["FAKE_PROBE_RS_LOG"], "a") as log:
        log.write(" ".join(args) + "\n")
    with open(os.environ["FAKE_PROBE_RS_WORLD"]) as f:
        world = json.load(f)
    if args[0] == "list":
        lines = []
        for probe in world["probes"]:
            base = f"{probe['vid']}:{probe['pid']}"
            marker = " (inaccessible)" if probe.get("inaccessible") else ""
            for iface in probe["interfaces"] or [None]:
                sel = base + (f"-{iface}" if iface is not None else "") + f":{probe['serial']}"
                lines.append(f"[{len(lines)}]: {probe['name']} -- {sel} ({probe.get('kind', 'CMSIS-DAP')}){marker}")
        if lines:
            print("The following debug probes were found:")
            print("\n".join(lines))
        else:
            print("No debug probes were found.")
        if not lines or any(p.get("inaccessible") for p in world["probes"]):
            print(SETUP_HINTS, file=sys.stderr)
        return 0
    if args[:2] == ["chip", "list"]:
        with open(CHIP_LIST) as f:
            print(f.read(), end="")
        return 0
    selector = option(args, "--probe")
    failure = open_failure(probe_of(world, selector))
    if failure:
        if args[0] == "info" and "--verbose" not in args:
            print(ATTACH_FAILED, file=sys.stderr)
        print(failure, file=sys.stderr)
        return 1
    target = world["targets"].get(selector or "")
    if target is not None and target.get("hang"):
        time.sleep(30)
    if args[0] == "info":
        if target is not None and target.get("info_error"):
            print(target["info_error"], file=sys.stderr)
            return 1
        if "--verbose" in args:
            for protocol in ("JTAG", "SWD"):
                title = f"Probing target via {protocol}"
                print(f"{title}\n{'-' * len(title)}\n")
                if target is None or protocol == "JTAG":
                    print(f"Error while probing target: {NO_TARGET.removeprefix('Error: ').splitlines()[0]}")
                    continue
                designer = target.get("designer", "Nordic VLSI ASA")
                print("ARM Chip with debug port Default:\nDebug Port: DPv1, Designer: ARM Ltd, Part: 0xba01")
                print(f"└── 0 MemoryAP\n    └── 0xe00ff000 ROM Table (Class 1), Designer: {designer}")
            if target is None:
                print("\nNote: `info` only tries to identify the debug port and its components.")
            return 0
        if target is None:
            print(ATTACH_FAILED, file=sys.stderr)
            print(NO_TARGET, file=sys.stderr)
            return 1
        if target.get("chip"):
            print(f"Detected chip: {target['chip']}")
            print("For more detailed information about the target, run with the --verbose flag.")
            return 0
        print(ATTACH_FAILED, file=sys.stderr)
        print("Error: The connected chip could not automatically be determined.", file=sys.stderr)
        return 1
    if args[0] == "read":
        chip = option(args, "--chip") or ""
        address = int(args[-2], 0)
        if target is None:
            print(NO_TARGET, file=sys.stderr)
            return 1
        if target.get("device_id") is None:
            print("Error: The memory access port is locked (APPROTECT)", file=sys.stderr)
            return 1
        words = target["device_id"]
        if target["family"] == "other":  # its RAM, read as whatever chip it's told
            words = words if address == ADDRESSES.get(family(chip) or "") else [0, 0]
        elif family(chip) != target["family"] or ADDRESSES.get(target["family"]) != address:
            words = [0, 0]
        # 0.32's default format (hex-table): the address of each line's first word, then up to 8 words.
        for i in range(0, len(words), 8):
            print(f"{address + 4 * i:08x}: " + " ".join(f"{w:08x}" for w in words[i : i + 8]))
        return 0
    if args[0] in ("download", "run"):
        return flash(args, target)
    if args[0] == "attach":
        return attach(args, target)
    print(f"fake probe-rs: unsupported command {args}", file=sys.stderr)
    return 2


#: What probe-rs 0.32 says when flashing a read-protected chip without `--allow-erase-all`.
LOCKED = """\
Error: The connected chip is locked: the operation requires the `erase_all` permission.

Caused by:
    Pass `--allow-erase-all` to allow erasing the whole chip."""


def record_run(args: list[str]) -> None:
    path = os.environ.get("FAKE_PROBE_RS_RUNS")
    if not path:
        return
    from probectl.locks import Locks
    from probectl.paths import lock_dir

    env = {k: v for k, v in os.environ.items() if k.startswith(("PROBECTL_", "PROBE_RS_")) and k != "PROBECTL_PROBE_RS"}
    held = [name for name, _ in Locks(lock_dir()).status()]
    with open(path, "a") as f:
        f.write(json.dumps({"argv": args, "env": env, "held": held}) + "\n")


def flash(args: list[str], target: dict | None) -> int:
    """`download` or `run`: flash the target, then for `run` show its logs."""
    record_run(args)
    if target is None:
        print(NO_TARGET, file=sys.stderr)
        return 1
    if target.get("locked") and "--allow-erase-all" not in args:
        print(LOCKED, file=sys.stderr)
        return 1
    if target.get("flash_error"):
        print(target["flash_error"], file=sys.stderr)
        return 1
    print("      Erasing ✔ 100% [####################]  12.00 KiB @  40.00 KiB/s", file=sys.stderr)
    print("  Programming ✔ 100% [####################]  12.00 KiB @  20.00 KiB/s", file=sys.stderr)
    print("     Finished in 0.9s", file=sys.stderr)
    if args[0] == "run":
        for line in target.get("logs", []):
            print(line, flush=True)
    if target.get("interrupt"):
        interrupt()
    return 0


def attach(args: list[str], target: dict | None) -> int:
    """`attach`: show the target's logs without flashing or resetting it."""
    record_run(args)
    if target is None:
        print(NO_TARGET, file=sys.stderr)
        return 1
    if target.get("attach_error"):
        print(target["attach_error"], file=sys.stderr)
        return 1
    for line in target.get("logs", []):
        print(line, flush=True)
    if target.get("interrupt"):
        interrupt()
    return 0


def interrupt() -> None:
    """Ctrl-C at a terminal: SIGINT to the parent, then a moment for it to arrive."""
    os.kill(os.getppid(), signal.SIGINT)
    time.sleep(0.5)


if __name__ == "__main__":
    sys.exit(main())
