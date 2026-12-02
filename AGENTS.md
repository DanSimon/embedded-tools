- Follow the repo's `CONTRIBUTING.md`.
- See `README.md` for an overview.
- Use `docs/` to understand concepts, but only rely on the code itself.

## Layout

- `boardspec/`: the boardspec Rust crate (spec library, `build.rs` helper, CLI) and the conformance fixtures both readers pass
- `boardspec-macros/`: the boardspec-macros proc-macro crate and the host crate its tests build
- `boardspec-py/`: the Python boardspec package, the second reader of the spec format
- `docs/`: the release procedure
- `edeploy/`: edeploy, which builds, flashes and monitors firmware for a board spec
- `examples/`: `blinky/`, a firmware built from board specs, with its own cargo workspace and pinned toolchain
- `probectl/`: probectl, the machine-wide probe and board inventory with leases
- `pytest-hwi/`: the pytest plugin, with its user guide in `docs/`

## Notes

- `edeploy/tests/` has no `conftest.py`, because it would shadow probectl's: its fixtures are in `edeploy_fixtures.py`, which its test modules import.
