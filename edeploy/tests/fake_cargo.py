"""A fake `cargo` for tests: `cargo build` appends its arguments, working directory and `BOARDSPEC_*` variables to
`$FAKE_CARGO_LOG`, then answers as `$FAKE_CARGO` (a JSON file) says.

The file is `{"bins": [name, ...], "libs": [name, ...], "stdout": text, "stderr": text, "exit": status}`. Each bin
(all of them, or the one `--bin` names) gets a `compiler-artifact` message whose executable is
`<cwd>/target/<--target>/<profile>/<name>` and whose `manifest_path` is `<cwd>/<"manifest">` (default
`Cargo.toml`); each lib gets one with no executable. `stdout` is printed before the
messages, `stderr` to standard error. A `--bin` that names no bin fails as cargo does.
"""

from __future__ import annotations

import json
import os
import sys


def option(argv: list[str], name: str) -> str | None:
    return argv[argv.index(name) + 1] if name in argv else None


def main() -> int:
    argv = sys.argv[1:]
    with open(os.environ["FAKE_CARGO_LOG"], "a") as log:
        env = {k: v for k, v in os.environ.items() if k.startswith("BOARDSPEC_")}
        log.write(json.dumps({"argv": argv, "cwd": os.getcwd(), "env": env}) + "\n")
    with open(os.environ["FAKE_CARGO"]) as f:
        world = json.load(f)
    if argv[:1] != ["build"]:
        print(f"fake cargo: no command {argv[:1]}", file=sys.stderr)
        return 101
    sys.stdout.write(world.get("stdout", ""))
    sys.stderr.write(world.get("stderr", ""))
    bins = world.get("bins", [])
    wanted = option(argv, "--bin")
    if wanted is not None:
        if wanted not in bins:
            print(f"error: no bin target named `{wanted}`", file=sys.stderr)
            return 101
        bins = [wanted]
    directory = os.path.join(os.getcwd(), "target", option(argv, "--target") or "", option(argv, "--profile") or "dev")
    for name in world.get("libs", []):
        target = {"kind": ["lib"], "name": name}
        print(json.dumps({"reason": "compiler-artifact", "target": target, "executable": None}))
    manifest = os.path.join(os.getcwd(), world.get("manifest", "Cargo.toml"))
    for name in bins:
        target = {"kind": ["bin"], "name": name}
        executable = os.path.join(directory, name)
        message = {"reason": "compiler-artifact", "target": target, "executable": executable, "manifest_path": manifest}
        print(json.dumps(message))
    print(json.dumps({"reason": "build-finished", "success": world.get("exit", 0) == 0}))
    return int(world.get("exit", 0))


if __name__ == "__main__":
    sys.exit(main())
