<!-- How to contribute to Embedded Tools: setup, the checks CI runs, what a change updates, hardware, and the commit,
pull request and license rules. -->

# Contributing

Issues and pull requests are welcome. To report a security issue, don't open an issue: see [SECURITY.md](SECURITY.md).

## Setup

You need:

- [uv](https://docs.astral.sh/uv/) and Python 3.11 or later: `uv sync` installs the four Python packages, editable,
  with the development tools
- Rust 1.88 or later (boardspec's `rust-version`), for `boardspec/` and `boardspec-macros/`
- [rustup](https://rustup.rs/), for `examples/blinky/`: its `rust-toolchain.toml` pins the toolchain and the two
  cross targets, which `rustup toolchain install` in that folder installs

Then, from the repository root:

```bash
uv sync
```

## Checks

Run `uv run pre-commit install` once, after `uv sync`: each commit then runs the fast checks (ruff, ruff's formatter,
mypy, and `cargo fmt` where Rust files changed), and the formatters rewrite what they need to, for you to stage again.
`uv run pre-commit run --all-files` runs them on demand.

CI runs these on every pull request and push to master; run them before you open a pull request. The commands use
`--locked`, as CI does, so a stale lock file fails.

From the repository root (ruff, mypy and the pytest suite of the four Python packages):

```bash
uv run --locked ruff check
uv run --locked ruff format --check
uv run --locked mypy
uv run --locked pytest
```

In `boardspec/`:

```bash
cargo fmt --check
cargo clippy --locked --all-targets -- -D warnings
cargo clippy --locked --all-targets --no-default-features -- -D warnings
cargo test --locked
cargo test --locked --no-default-features
```

In `boardspec-macros/` (its tests build `tests/fixture`, a crate that runs boardspec's build helper and uses each
macro):

```bash
cargo fmt --check
cargo fmt --check --manifest-path tests/fixture/Cargo.toml
cargo clippy --locked --all-targets -- -D warnings
cargo test --locked
```

In `examples/blinky/` (a build through edeploy for each spec, and clippy for the default board):

```bash
cargo fmt --check
s=0; for spec in nrf52833 nrf52840 nrf54l15; do uv run --locked edeploy build --spec "$spec" || s=1; done; [ "$s" = 0 ]
cargo clippy --locked -- -D warnings
```

From the repository root, the dependency audits: [cargo-audit](https://crates.io/crates/cargo-audit) on each of the
four `Cargo.lock` files, and [pip-audit](https://pypi.org/project/pip-audit/), through `uvx`, on the packages locked
in `uv.lock`. They need `cargo install --locked cargo-audit` and network access.

```bash
s=0; for lock in boardspec/Cargo.lock boardspec-macros/Cargo.lock boardspec-macros/tests/fixture/Cargo.lock examples/blinky/Cargo.lock; do cargo audit --file "$lock" || s=1; done; [ "$s" = 0 ]
req=$(mktemp)
uv export --quiet --frozen --all-groups --no-emit-workspace --no-emit-package swdprobe --output-file "$req"
uvx pip-audit==2.10.1 --strict --require-hashes --disable-pip -r "$req"
```

CI runs on Linux only: the Python checks on Python 3.11 to 3.13, the crates at their MSRV and on stable, the blinky
on its pinned toolchain, and the audits weekly as well. To check the crates at the MSRV, install it
(`rustup toolchain install <version> --component rustfmt,clippy`, `<version>` being the crates' `rust-version`) and
run their commands with `RUSTUP_TOOLCHAIN=<version>` set, in `boardspec/` and `boardspec-macros/` only: in
`examples/blinky/` it would override the pinned toolchain.

## What a change updates

- A user-visible change adds a line under `## [Unreleased]` in [CHANGELOG.md](CHANGELOG.md), marked **Breaking**
  when it breaks the API as each README's "API and compatibility" section defines it
- The docs the change affects, in the same pull request: `README.md`, `pytest-hwi/README.md`,
  `pytest-hwi/docs/guide.md`, `probectl/README.md`, `boardspec/README.md`, `boardspec-macros/README.md`,
  `boardspec-py/README.md`, `edeploy/README.md` and `examples/blinky/README.md` are the user docs
- A change to the board spec format changes both readers (the `boardspec` crate and the Python `boardspec` in
  `boardspec-py/`) and the [conformance fixtures](boardspec/tests/conformance/README.md) they both pass

## Hardware

None of the tests need hardware, and CI runs on none: they use fake rigs, a fake `probe-rs`
(`probectl/tests/fake_probe_rs.py`), a fake CMSIS-DAP link (`probectl/tests/fake_dap.py`), a fake `cargo`
(`edeploy/tests/fake_cargo.py`), temporary inventories and lock directories, temporary git repos and a fake GitHub
server. They check what the tools send and record, not what a probe or a board does with it.

To try a working copy's `probectl` on real probes, give it its own inventory and lock directory:

```bash
D=$(mktemp -d)
export PROBECTL_DB=$D/bench.db PROBECTL_STATE_DIR=$D/state
```

A newer probectl may upgrade the inventory it opens (see [Upgrades](probectl/README.md#upgrades)), and the real one
is shared by every probectl copy on the machine. A working copy's `edeploy deploy` opens the inventory too: to flash
real boards with it, point `PROBECTL_DB` at a copy of the real inventory and leave `PROBECTL_STATE_DIR` alone, so its
leases are the real ones.

A new chip family for `probectl scan` needs its addresses measured on a real board (see
[Chips scan identifies](probectl/README.md#chips-scan-identifies)).

A pull request that changes behavior on hardware (`probectl scan`, flashing, leases on real probes, the blinky
firmware) says what it ran on (probe, board, target), or that it is untested on hardware.

## Commits and pull requests

Commit messages and pull requests describe the change in the project's own terms. Don't reference private trackers
or documents. Keep each pull request to one change, with a message that says what it does and why.

## License

Licensed under either of [Apache License, Version 2.0](LICENSE-APACHE) or [MIT license](LICENSE-MIT) at your option.

Unless you explicitly state otherwise, any contribution intentionally submitted for inclusion in the work by you,
as defined in the Apache-2.0 license, shall be dual licensed as above, without any additional terms or conditions.
