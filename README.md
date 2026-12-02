# Embedded Tools

[![CI](https://github.com/DanSimon/embedded-tools/actions/workflows/ci.yml/badge.svg)](https://github.com/DanSimon/embedded-tools/actions/workflows/ci.yml)

A suite of tools for building, testing and deploying Rust firmware on embedded devices, filling the gaps for
projects that target multiple hardware versions. This repository holds six packages:

- [pytest-hwi](pytest-hwi/README.md) (`pytest-hwi/`): a pytest plugin for hardware integration tests on real boards:
  matches boards to the tests that need them, runs tests in parallel, and reports to CI
- [probectl](probectl/README.md) (`probectl/`): an inventory of a host machine's debug probes and boards, with leases
  on probe ports and its own `probectl` command
- [boardspec](boardspec/README.md) (`boardspec/`, a Rust crate): board specs, YAML files of facts about kinds of
  boards, with a `build.rs` helper that turns a board's facts into cfg flags, and a `boardspec` command
- [boardspec-macros](boardspec-macros/README.md) (`boardspec-macros/`, a Rust crate): macros that put a board's
  facts (pins, peripherals, values) into firmware code
- [boardspec for Python](boardspec-py/README.md) (`boardspec-py/`): the Python reader of the same board specs
- [edeploy](edeploy/README.md) (`edeploy/`): builds a Rust firmware for a board spec with cargo, picks a bench
  board labelled for that spec in probectl's inventory, leases it, and flashes it and shows its logs with probe-rs

[examples/blinky](examples/blinky/README.md) is a firmware built from board specs for three nRF chips, deployed with
edeploy.

## Status

This repository is unstable and subject to frequent breaking changes. The Python packages and Rust crates are not
published.

## Why

Most embedded tooling assumes one project targets one device through one debug probe. That breaks down when:

- the project targets several chip models, with different memory layouts and peripherals
- the project targets several device variants, with different capabilities, peripherals or wiring
- you want automated tests on real hardware in CI. Testing against 5 different MCUs takes 5 debug probes, a record of
  which board is on which probe, and a way to stop test runs (from different projects) from using the same probe at
  once

## How they fit together

- pytest-hwi depends on probectl and boardspec:
    - it asks probectl for probes with specific hardware attached, and probectl leases them for the test run
    - it matches boards to tests using boardspec
- firmware builds use boardspec to target a particular device: its `build.rs` helper gives the code a cfg flag per
  fact and the correct memory layout for the linker, and boardspec-macros puts the device's pins and peripherals into
  the code
- edeploy depends on boardspec and probectl: it builds with boardspec, leases a probe from probectl, and flashes the
  firmware to the target device

## Install

The six packages share one version and release together under one git tag (`v0.1.0`, ...). Nothing is published
to PyPI or crates.io: each installs from this repository at the tag, from its own folder. See each package's
Install section: [pytest-hwi](pytest-hwi/README.md#install), [probectl](probectl/README.md#install),
[boardspec](boardspec/README.md#install), [boardspec-macros](boardspec-macros/README.md), [boardspec for Python](boardspec-py/README.md#install),
[edeploy](edeploy/README.md#install). Notable changes are in the [changelog](CHANGELOG.md).

## Contributing

[CONTRIBUTING.md](CONTRIBUTING.md) has the development setup, the checks (no hardware needed) and the rules for
commits and pull requests. [docs/releasing.md](docs/releasing.md) is the release procedure. To report a security
issue, see [SECURITY.md](SECURITY.md).

## License

Licensed under either of

- Apache License, Version 2.0 ([LICENSE-APACHE](LICENSE-APACHE) or <http://www.apache.org/licenses/LICENSE-2.0>)
- MIT license ([LICENSE-MIT](LICENSE-MIT) or <http://opensource.org/licenses/MIT>)

at your option. This covers all six packages: pytest-hwi, probectl, boardspec, boardspec-macros, boardspec for
Python and edeploy, and the example.

### Contribution

Unless you explicitly state otherwise, any contribution intentionally submitted for inclusion in the work by you,
as defined in the Apache-2.0 license, shall be dual licensed as above, without any additional terms or conditions.
