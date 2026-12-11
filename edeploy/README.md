# edeploy

A CLI tool that ties together [board spec](../boardspec/README.md),
[probectl](../probectl/README.md), cargo, and probe-rs to provide a unified
experience for building and deploying embedded Rust firmware.


```
edeploy deploy  --spec nrf52833    build, choose a board, flash it, reset it and show its logs
edeploy monitor --spec nrf52833    build, choose a board and show its logs, without flashing or resetting it
edeploy build   --spec nrf52833    build, and print the ELF's path
edeploy deploy  wrist              the same for the project's build named wrist
```

[examples/blinky](../examples/blinky/README.md) is a firmware set up for it, with specs for three nRF chips.

## Install

Releases are tags on GitHub; nothing is published to PyPI. With uv:

```toml
[tool.uv.sources]
edeploy = { git = "https://github.com/DanSimon/embedded-tools", tag = "v0.2.0", subdirectory = "edeploy" }
```

or with pip: `pip install "edeploy @ git+https://github.com/DanSimon/embedded-tools@v0.2.0#subdirectory=edeploy"`.

## Building

```
edeploy build --spec nrf52833
```

builds the project in the working directory for the spec `nrf52833` and prints the ELF's path. edeploy reads these
facts from the spec; the spec format itself gives no key a meaning:

| Fact            | Required     | Used for                                            |
|-----------------|--------------|-----------------------------------------------------|
| `rust.target`   | yes          | cargo's `--target`                                  |
| `rust.features` | no           | Cargo features, comma-separated                     |
| `probe.chip`    | for `deploy` | probe-rs's `--chip`, and checking the board's chip  |

The build is:

```
BOARDSPEC_BOARD=nrf52833 BOARDSPEC_DIR=/abs/specs \
cargo build --target thumbv7em-none-eabihf --no-default-features --features nrf52833 \
  --profile release --message-format=json-render-diagnostics
```

- The features are exactly the spec's `rust.features`, then any `--features`: the manifest's default features are
  always off, since a default usually names one board's chip
- The profile is `release` unless `--profile` says otherwise
- `BOARDSPEC_BOARD` and `BOARDSPEC_DIR` are set, so a `build.rs` using the boardspec crate's `Spec::from_env()` reads
  the same spec. The rest of the environment is inherited
- The ELF's path is the bin artifact cargo reports. A build that makes several bins needs `--bin`
- Each command is echoed on standard error as a `+ …` line first, so it can be run by hand

## Build profiles

A spec describes a board; what a firmware turns on for that board (its parts, its panel, a boot config) can be named
as a build in the project settings, one table per build under `builds`, and built by name:

```toml
[tool.edeploy]
specs = "boards/specs"

[tool.edeploy.builds.wrist]
spec = "board5"
package = "app"
bin = "app"
features = ["epd", "epd213"]
env = { BOOT_CONFIG = "single", SIGNING_PUBKEY = "~/.keys/dev.pub" }
```

```
edeploy build wrist
edeploy deploy wrist --features trace
```

| Key             | Type           | Meaning                                                                          |
|-----------------|----------------|----------------------------------------------------------------------------------|
| `spec`          | text, required | The board spec                                                                   |
| `features`      | list of text   | Cargo features after the spec's `rust.features` (an item may be comma-separated) |
| `tags`          | list of text   | probectl tags a board must have to be deployed to, as well as `--tag`'s          |
| `package`       | text           | cargo's `--package`                                                              |
| `bin`           | text           | cargo's `--bin`; a package with several bins needs it                            |
| `cargo-profile` | text           | cargo's `--profile` [default: `release`]                                         |
| `env`           | table of text  | Variables set for cargo and the post-build command                               |

With a build named, the options apply on top of it:

| Fact                        | Chosen from                                                                               |
|-----------------------------|-------------------------------------------------------------------------------------------|
| spec                        | the build's `spec`; a `--spec` naming another is an error (`$BOARDSPEC_BOARD` is ignored) |
| features                    | the spec's `rust.features`, the build's `features`, then `--features`, without repeats    |
| package, bin, cargo profile | `--package`, `--bin`, `--profile`, else the build's value                                 |
| tags                        | the build's `tags`, then `--tag`                                                          |
| environment                 | inherited, then the build's `env`, then `BOARDSPEC_BOARD` and `BOARDSPEC_DIR`             |

- A value in `env` that starts with `~` has it replaced by the home directory; nothing else is expanded.
  `BOARDSPEC_BOARD` and `BOARDSPEC_DIR` can't be set there: edeploy sets them from the spec
- Every build is checked when the settings are read, so a typo in one is reported whichever is built. An unknown
  key, a missing `spec` or a value of the wrong type is an error; so is an unknown build name, which lists the
  project's builds
- The board for `edeploy deploy NAME` is still one with the build's spec, and its lease names the build
- A Cargo workspace whose root `Cargo.toml` has no `[package]` can keep its builds in a root `pyproject.toml`'s
  `[tool.edeploy]`

## After the build

A project can name a command to run on every ELF edeploy builds, before its path is printed or it is flashed (to
patch the ELF or sign an image, say):

```toml
[tool.edeploy]
post-build = ["uv", "run", "tools/post_build.py"]
```

- It runs in the project root, with the ELF's absolute path appended as its last argument, and no shell. It is the
  project's own code, run with the same trust as a `build.rs`
- It sees cargo's environment (with the build's `env` and `BOARDSPEC_*`) and:

  | Variable           | Value                                                      |
  |--------------------|------------------------------------------------------------|
  | `EDEPLOY_BUILD`    | The build's name; unset when none was named                |
  | `EDEPLOY_PACKAGE`  | The package the bin is from                                |
  | `EDEPLOY_BIN`      | The bin's name                                             |
  | `EDEPLOY_FEATURES` | The features turned on, comma-separated, as cargo got them |

- It runs after every successful build, also when cargo had nothing to rebuild, so it must be safe to run again on
  an ELF it has already processed. It may change the ELF in place; the path flashed is still the one cargo built
- Its standard output goes to standard error, so `edeploy build` prints only the ELF's path
- A non-zero exit fails the build (`post-build step failed (exit status N): …`): nothing is flashed, and edeploy
  takes no lease of its own
- Without the setting nothing runs

## Deploying

```
edeploy deploy --spec nrf52833
```

builds as `edeploy build` does, then flashes a bench board, resets it and shows the firmware's logs (RTT, with defmt
decoded) until Ctrl-C.

**Only boards with the build's spec are flashed.** Firmware built for a spec drives that spec's pins, and two boards
with one chip can be wired differently, so a person says which spec a board is with probectl:

```
probectl board set nrf52833-3 --spec nrf52833
```

A board's spec has one name on the machine, whichever specs directory a build reads, so a project with its own
specs directory names that kind of board as the bench does. A build's `tags` and `--tag` narrow the boards further,
to those with every tag (`--tag erasable` for a firmware that erases the chip, say):

```
probectl board set nrf52833-3 --tag erasable
```

The board is, in order:

1. `--board NAME`: that board. It must have the spec and the tags
2. Under a lease the caller holds (`PROBECTL_PORT` is set, as by `probectl run --board NAME -- edeploy deploy …`):
   the leased board, which must have the spec and the tags. edeploy takes no lease of its own
3. The boards with the spec and the tags on a present probe: one is used; with several, edeploy asks on a terminal,
   showing each board's spec and tags, and elsewhere fails, listing them

Every board used must also have the spec's `probe.chip` as its recorded chip. The board is chosen before the build,
so a missing one fails at once, and leased after it, so a build holds no port. Its lease records the build (or spec)
and the git repo and worktree, which `probectl status` shows. A board in use by someone else is an error, with exit
status 75 and who holds it, unless `--wait`.


Flashing is one probe-rs command, run under the lease:

| Option         | Command                                                                                     |
|----------------|---------------------------------------------------------------------------------------------|
| (default)      | `probe-rs run --chip <probe.chip> --probe <selector> --non-interactive <elf>`               |
| `--no-monitor` | `probe-rs download --chip <probe.chip> --probe <selector> --non-interactive --reset <elf>`  |

- `--allow-erase-all` passes probe-rs's flag of that name, which unlocks a read-protected chip by erasing all of it.
  Without it, only the sectors the image covers are erased
- probe-rs is the one probectl uses: `$PROBECTL_PROBE_RS`, else `probe-rs` on `PATH`
- Ctrl-C ends the logs: edeploy waits for probe-rs to exit, releases the lease and exits 0. Any other failure exits 1

## Monitoring

```
edeploy monitor --spec nrf52833
edeploy monitor wrist
```

builds as `edeploy deploy` does (a named build, or for a spec), chooses and leases the board [as for deploy](#deploying) (`--board`, a caller's
lease, `--wait`), and shows the logs of the firmware already running on it until Ctrl-C:

```
probe-rs attach --chip <probe.chip> --probe <selector> --non-interactive <elf>
```

The board is neither flashed nor reset. probe-rs finds the RTT block and decodes defmt with the ELF, so it must be
the one on the board: give `monitor` the build name and options the deploy had (with them, the build is a cargo no-op).

To flash, run a step of a project's own over SWD, then monitor, under one lease so nobody takes the board between
the steps:

```
probectl run --board nrf52833-3 -- sh -c \
  'edeploy deploy --spec nrf52833 --no-monitor && ./set-clock.sh && edeploy monitor --spec nrf52833'
```

## Project settings

edeploy looks from the working directory upwards for the first `pyproject.toml` with a `[tool.edeploy]` table or
`Cargo.toml` with a `[package.metadata.edeploy]` table. That file's directory is the project root, where cargo runs
(with no such table, the working directory is). Its settings:

- `specs`: the project's own specs directory, relative to the root
- `builds`: the project's named builds (see [Build profiles](#build-profiles))
- `post-build`: a command run on every built ELF (see [After the build](#after-the-build))

```toml
[package.metadata.edeploy]
specs = "specs"
```

The specs directory is, in order: `--spec-dir`, the `specs` setting, `$BOARDSPEC_DIR`.

## API and compatibility

Each step is a function a deploy tool of a project's own can call, with its own steps in between: `Project.find`,
`Project.plan` (a named build, a `Build`, merged with the caller's options, as the command does) or
`BuildPlan.from_spec`, `build` (which also runs the post-build command of a plan from `Project.plan`), `candidates` /
`named` / `borrowed` and `choose` (with a prompt of its own as `ask`), `leased`, `flash`, `run` and `attach`. Every
failure they report is an `EdeployError`.

The names importable from `edeploy` and the `edeploy` command are the API; submodules are internal. While the
version is 0.x, a minor release may change the API.

## License

MIT OR Apache-2.0, as the rest of the repository: see [the top-level README](../README.md#license).
