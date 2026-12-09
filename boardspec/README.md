# boardspec

Boardspec is a lightweight system to decouple embedded Rust applications from
specific instances of hardware they run on.  For example, two revisions of a
project may have different models of a component or different wiring between
components, or a project may optionally support a hardware peripheral that is
on one version of a device but not another.  Boardspec allows you to separate
what an application needs and supports from what different boards actually
have.

- Board specifications are YAML files consisting of **facts** about the board.
- The application uses macros to setup placeholders for pin assignments or other constants, as well as config flags and cargo features to handle conditional code.
- at compile time, an ENV var chooses a particular board to build for, and boardspec turns the facts into values and cfg flags.
- the `boardspec` CLI has basic search and display capabilities
- used by `pytest-hwi` to match test rigs to tests that can run on them

A spec can build on others (a chip, a module, a part, the board a revision changes), so each is written once. A
project that reads specs can declare the facts it needs in a schema, which its `build.rs` checks.

This crate is the Rust library and the `boardspec` command. The [Python `boardspec` package](../boardspec-py/README.md)
reads the same format, for pytest-hwi and edeploy; the [conformance fixtures](tests/conformance/README.md) keep the
two in agreement.

## Install

Needs Rust 1.88 or later (the crate's `rust-version`). Releases are tags of the GitHub repository; nothing is
published to crates.io. The `boardspec` command, from a tag:

```
cargo install --locked --git https://github.com/DanSimon/embedded-tools --tag v0.1.0 boardspec
cargo install --locked --path boardspec        # or from a checkout of this repo
```

A `build.rs` depends on the library without the command (and its argument parser):

```toml
[build-dependencies]
boardspec = { git = "https://github.com/DanSimon/embedded-tools", tag = "v0.1.0", default-features = false }
```

## The format

A spec is one `.yaml` file in the specs directory. Its name is the file name without `.yaml`, made of letters,
digits and `_.+-`. It is also the name probectl records as a board's spec, so a spec keeps one name across the
specs directories used with one bench.

```yaml
# acme_board.yaml
board:
  product: acme_board
  profile: acme_board
  description: Wrist unit on an nRF54L15 module
chip:
  mfg: nordic
  series: nrf54
  model: nrf54l15
rust:
  target: thumbv8m.main-none-eabihf
  features: nrf54l15
bmp:
  model: bmp581
  interface: I2C
  instance: SERIAL22
  irq: SERIAL22
  sda_pin: P1_13
  scl_pin: P1_03
  addr: 0x46
battery:
  sense_pin: P1_06
  scale: 2.0
```

- The file is UTF-8 and one YAML document (`---` before it is allowed). The top level is a mapping, and nesting is
  block mappings only (indented `key: value` lines), at most 64 deep. A **fact** is a leaf, addressed by the keys down
  to it joined by dots: `bmp.sda_pin`, `chip.model`
- A key is letters, digits, `_` and `-`, and is case-sensitive. It can't contain a dot, so a path is unambiguous
- **A value is the text as written**, with no YAML typing: `0x46` stays `0x46`, `2.0` stays `2.0`, and `on`, `no`
  and `1e3` stay as typed. Quoting changes nothing (`"0x46"` is `0x46`)
- A value is written on one line: plain, in single quotes or in double quotes. A double-quoted escape can write any
  character (`"\t"` is a tab)
- A comment's `#` needs a space before it
- Rejected when the file is loaded, naming the file and the path: lists, flow mappings (`pins: {sda: P0_05}`), block
  scalars (`|`, `>`), values that span lines, anchors and aliases, merge keys, tags, several documents, duplicate
  keys, empty or null values (`~`, `null`), and mappings nested more than 64 deep
- Rejected anywhere in the file, comments and quoted values included, naming the line and column: tabs, other control
  characters, U+2028, U+2029, a byte order mark after the start of the file, U+FFFE and U+FFFF. Lines end with LF or
  CRLF. A line that starts with `%` (a YAML directive) or is `...` (a document end marker) is rejected too
- There are no built-in facts. `chip.model`, `bmp.model` and `board.profile` are conventions among a directory's
  authors; write them down in a README next to the specs, or in a [schema](#schemas), since a misspelt fact never
  matches. The top-level keys `extends` and `include` are reserved for [composition](#composition) and aren't facts
- Repeat facts so queries and code stay simple: `chip.series` and `chip.model` both exist so a need can ask for
  either, and `bmp.instance` and `bmp.irq` can both be `SERIAL22` because a `bind_interrupts!` wants both

The specs directory is named by `BOARDSPEC_DIR`, which must be an absolute path: it is read by programs started in
different directories (pytest, cargo, and a `build.rs`, which cargo runs in its crate's directory). Its top folder
holds the boards, read non-recursively, so their names form one namespace. Subfolders hold
[building blocks](#composition).

## Composition

A spec can **extend** one spec and **include** others. Its facts are theirs, merged, with its own on top:

```
specs/
  chips/nrf54l15.yaml       chip, rust, probe and memory facts
  modules/bc15m.yaml        extends: chips/nrf54l15; the module's crystal
  parts/bmp581.yaml         bmp.model, bmp.interface, bmp.addr
  parts/ws2812.yaml         led.model
  acme_board.yaml           extends: modules/bc15m; include: parts/bmp581 parts/ws2812; the board's pins
  acme_board_b.yaml         extends: acme_board; what the revision changed
```

```yaml
# acme_board.yaml
extends: modules/bc15m
include: parts/bmp581 parts/ws2812
board:
  product: acme_board
bmp:
  instance: SERIAL22
  sda_pin: P1_13
  scl_pin: P1_03
led:
  data_pin: P1_09
```

- `extends` names one spec, `include` one or more, separated by spaces. Both are top-level keys only (`board.extends`
  is an ordinary fact), and neither is a fact
- A reference is a path from the specs directory without `.yaml`: `acme_board`, `chips/nrf54l15`. References resolve
  from the specs directory, whichever file holds them, so `modules/bc15m.yaml` writes `extends: chips/nrf54l15`
- Facts merge per path, lowest first: the parent's (itself composed first), then the includes', then the file's own,
  each overriding the one before. A child that sets `memory.flash_length` keeps the parent's other `memory.*` facts
- Two includes that give one path different values are an error, unless the file itself sets that path: includes
  add parts beside each other, and shouldn't silently override each other
- Also errors, naming the file and the reference that led to the problem: a missing or invalid reference, a cycle, a
  reference named twice, a path that is a fact in one file and a group in another, and any error inside a referenced
  file (`acme_board.yaml: include parts/ws2812: led.model: empty or null value`)
- A child can override an inherited fact but not remove it, so keep parts out of chips and modules: a board that
  swaps an inherited `led.model` keeps the parent's other `led.*` facts
- A file in a subfolder is a **building block**: never listed as a board (by `match`, `load_dir`, needs rigs, or
  `build::emit`'s cfg declarations), and named by its reference. It can still be loaded by that reference
  (`boardspec show modules/bc15m`). The folder names are the authors' own; boardspec gives them no meaning
- A revision of a board extends it (`acme_board_b.yaml` above) and holds only what changed. Keeping `board.product`
  the same in both lets a need ask for either revision
- Every reader sees the composed facts, and `boardspec show --origin` says which file each came from

## Command line

```
boardspec get [--sep SEP] BOARD KEY...      values of the keys, in order, on one line
boardspec show [--origin] BOARD             every fact, as path=value, sorted
boardspec match FACT...                     the specs that have all the facts, one per line
boardspec check --schema FILE [BOARD...]    the ways the specs don't fit a schema
```

Every command takes `--dir DIR` (default `$BOARDSPEC_DIR`; a relative `--dir` is relative to the working directory).
Errors start with `boardspec:` and exit 1. A command line that doesn't parse prints the argument parser's usage
message and exits 2. A `BOARD` is a spec's name or a building block's reference (`modules/bc15m`).

```
$ boardspec get acme_board chip.model
nrf54l15
$ boardspec get acme_board chip.model bmp.model
nrf54l15 bmp581
$ boardspec get --sep , acme_board rust.features chip.series
nrf54l15,nrf54
$ cargo build --features "$(boardspec get --sep , acme_board chip.model)"
$ boardspec get acme_board rust
boardspec: acme_board has no fact rust (nearby: rust.features, rust.target)
```

- `get` fails at the first missing key, naming the facts nearby: those under the key, else those beside it
- If a fact's text isn't what a consumer needs (a cargo feature `hw_acme` that isn't the board's name), give the spec
  one more fact for it (`rust.features`) rather than mapping values in the consumer

```
$ boardspec match bmp.model=bmp581 chip.series=nrf52
acme_sensor
$ boardspec match bmp.model=bmp581 chip.series=nrf54
acme_board
acme_board_b
$ boardspec match bmp.model=bmp280 || echo "no spec"
boardspec: no spec in /opt/boards/specs has all of bmp.model=bmp280
no spec
$ boardspec show acme_sensor | head -4
bmp.addr=0x46
bmp.instance=TWISPI1
bmp.interface=I2C
bmp.irq=TWISPI1
```

- Each `match` argument is one `PATH=VALUE` fact, matched exactly on the text. A spec with extra facts still matches
- `match` with no facts lists every spec. It exits 1 when nothing matches, so a repo's CI can check that its tests'
  needs are met by some known spec
- A spec file that fails to load is reported on stderr, and `match` carries on with the rest

```
$ boardspec show --origin acme_board | head -3
bmp.addr=0x46  (parts/bmp581)
bmp.instance=SERIAL22  (acme_board)
bmp.interface=I2C  (parts/bmp581)
```

- `show --origin` follows each fact with the spec its value came from: the board itself, an include, or the parent's
  line
- `check` is [below](#schemas)

## Schemas

A schema declares the facts a project reads: which it requires, when, and what values they may have. It is a
`NAME.schema.yaml` file in the project that reads the specs, not in the specs directory, since a specs directory is
shared by projects that each bring their own. It is shaped like a spec, with a rule where a spec has a value:

```yaml
# firmware.schema.yaml
rust:
  target: required
  features: required values nrf52840 nrf54l15
bmp:
  model: optional values bmp581 bmp390
  sda_pin: required if bmp.model
  scl_pin: required if bmp.model
led:
  model: required values ws2812 gpio
  data_pin: required only if led.model=ws2812
  pin: required only if led.model=gpio
  active: required only if led.model=gpio values high low
```

A rule is split like a need (shell-style, so a value with a space can be quoted), and reads:

```
required|optional  [if|only if CONDITION...]  [values VALUE...]
```

- `required`: the spec must have the fact. `optional`: it may
- A condition is `PATH=VALUE` (the spec has that fact with that text) or `PATH` (the spec has that fact, or a fact
  under it: `if bmp` for "the board has a BMP"). Several conditions must all hold
- `if C`: the rule applies when `C` holds; otherwise the fact is unconstrained. `required if` never forbids a fact
- `only if C`: as `if`, and the fact must be absent when `C` doesn't hold. Use it only for specs the project owns:
  it rejects a fact another project's code may read. `optional if` says nothing, so it is an error
- `values V...`: the fact's text, when the spec has it, is exactly one of these
- A path in a condition must be declared in the schema (a fact, or a group with facts), so a misspelt condition is an
  error in the schema rather than a rule that never applies. An unknown word, and `extends` or `include`, are errors
  too
- Facts the schema doesn't declare are ignored, since other projects may read them. A misspelt optional fact
  (`led.enable-pin` for `led.enable_pin`) is therefore not caught

A spec is checked after composition, and every problem is reported:

```
$ boardspec check --schema firmware.schema.yaml
acme_sensor: led.active: missing (required if led.model=gpio)
odd_board: led.pin: not allowed (only if led.model=gpio; led.model is ws2812)
odd_board: led.model: ws2813 isn't one of ws2812, gpio
2 of 4 specs don't fit firmware.schema.yaml
```

- `check --schema FILE` checks the named specs (boards or building blocks), or every spec in the directory. A spec
  that fails to load counts as one that doesn't fit
- One line per problem, `spec: path: problem`, then a summary line, all on stdout. It exits 1 if any spec doesn't
  fit; a schema that fails to load is a `boardspec:` error

## In a build.rs

`boardspec::build` hands the board's spec to a crate's code, from its `build.rs`. Every fact becomes a cfg flag, to
choose code by, and an environment variable, which the macros of [boardspec-macros](../boardspec-macros/README.md)
expand to the value as Rust tokens:

```rust
// build.rs
use boardspec::build;

fn main() {
    let spec = build::emit().unwrap_or_else(|e| build::fail(&e));
    build::check(&spec, "firmware.schema.yaml").unwrap_or_else(|e| build::fail(&e));
    build::check_parts(&spec, &["bmp", "battery"]).unwrap_or_else(|e| build::fail(&e));
    build::memory_x(&spec).unwrap_or_else(|e| build::fail(&e));
}
```

```rust
// src/board.rs
use boardspec_macros::{spec, spec_field, spec_tokens};
use embassy_nrf::{bind_interrupts, peripherals, twim::{self, Twim}};

spec_tokens! {
    bind_interrupts!(struct Irqs {
        #(bmp.irq) => twim::InterruptHandler<peripherals::#(bmp.instance)>;
    });
}

pub const BMP_ADDRESS: u8 = spec!(bmp.addr);
#[cfg(spec_bmp_model = "bmp581")]
pub const BMP_CHIP_ID: u8 = 0x50;
#[cfg(spec_bmp_model = "bmp390")]
pub const BMP_CHIP_ID: u8 = 0x60;

/// The sensor's I2C bus, on the pins the board's spec gives.
pub fn baro_bus<'d>(p: &'d mut embassy_nrf::Peripherals, buf: &'d mut [u8]) -> Twim<'d> {
    let bus = &mut spec_field!(p, bmp.instance);
    Twim::new(bus, Irqs, &mut spec_field!(p, bmp.sda_pin), &mut spec_field!(p, bmp.scl_pin), Default::default(), buf)
}

/// The battery's divider, on the boards that have one.
#[cfg(spec_battery)]
pub type BatterySense = spec!("peripherals::", battery.sense_pin);
```

```
BOARDSPEC_BOARD=acme_sensor cargo build --target thumbv7em-none-eabihf
```

- `build::emit()` loads the spec named by `BOARDSPEC_BOARD` from `BOARDSPEC_DIR` (as `Spec::from_env()` does) and
  tells cargo, for each fact:
  - its flag bare, `spec_bmp_sda_pin` (the spec has the fact), and with its value, `spec_bmp_model = "bmp581"`
  - its variable, `SPEC_BMP_SDA_PIN=P0_05`, which the macros read
  - for each group above it, the group's flag bare: `spec_bmp` (the spec has `bmp.*` facts)
- A fact's name in code (`build::mangle`) is its path, lowercased, with every character that isn't an ASCII letter
  or digit made `_`: `bmp.sda_pin` and `bmp.sda-pin` are both `bmp_sda_pin`. Two facts of one spec with the same name
  fail the build, naming both
- It declares (`rustc-check-cfg`) the flags of every spec in the folder, so a misspelt flag, or a value no spec has
  for a fact, is an `unexpected_cfgs` warning, while code for the other boards' facts compiles without one
- It reruns the build script when `BOARDSPEC_BOARD`, `BOARDSPEC_DIR` or the folder of specs (subfolders included)
  change. A new variable value recompiles the crate, so the macros' expansions follow the spec
- `build::check(&spec, "firmware.schema.yaml")` checks the spec against the [schema](#schemas) at that path, relative
  to the crate's folder, and reruns the build script when the schema changes. Its error lists every problem, one cargo
  error line each, so the build stops before rustc meets a missing `SPEC_*` variable or a cfg that matches no branch
- `build::check_parts(&spec, parts)` fails the build for each part whose cargo feature is on (`bmp` →
  `CARGO_FEATURE_BMP`) while the spec has no facts under it (`bmp.*`). The feature says the code uses the part, the
  spec that the board has it; a board with a part the build leaves off is fine
- `build::memory_x(&spec)` writes `$OUT_DIR/memory.x`, the linker's memory map, from `memory.flash_origin`,
  `memory.flash_length`, `memory.ram_origin` and `memory.ram_length`, and adds `OUT_DIR` to the linker's search path
  (cortex-m-rt's `link.x` includes it)
- `build::fail(&error)` ends the build script with the error as cargo's error lines, and no panic or backtrace
- The variables only reach the crate whose `build.rs` ran `emit`. Keep the spec's use in one board crate, which
  hands the app its parts as types and values; the app's features turn on the parts it uses
- The flags and variables are for Rust code. For anything else (a C header, a config file), a build script reads the
  facts with `spec.get(...)`

The rest of the library:

- `Spec::from_env()`: the spec named by `BOARDSPEC_BOARD` in `BOARDSPEC_DIR`, for a build script that only reads
  facts. With either unset, or a relative `BOARDSPEC_DIR`, the error says which and how to set it. There is no
  default board, so a driver repo never names one. It tells cargo to rerun the build script when the variables or
  any of the spec's files change. A program that isn't a build script uses `Spec::load(dir_from_env()?, name)`,
  which prints nothing
- `Spec::load(dir, name)` (a name or a building block's reference), `Spec::load_file(path)` (which resolves
  references from the file's folder, so it suits a board, not a building block); `name()`, `path()` (the spec's own
  file), `files()`, `origin(path)`, `facts()` (sorted by path), `get(path)` (an error naming nearby facts),
  `try_get(path)`
- `files()` is every file the spec was read from: its own, then its parent's, then its includes', each once. A
  program that watches a spec for changes watches all of them, not only `path()`
- `origin(path)` is the reference of the file a fact's value came from (as `show --origin` prints)
- `Schema::load(file)`, `schema.check(&spec)` (a `Problem` per problem: `spec()`, `path()`, `message()`) and
  `schema.fit(&spec)` (an error listing them)
- `Needs::parse("bmp.model=bmp581 chip.series=nrf52")`, `Needs::from_items`, `Needs::from_pairs`, and
  `spec.satisfies(&needs)`. Needs text is split like a shell command line, so a value with a space can be quoted
- `load_dir(dir)`: every spec in a directory, and the errors of the files that failed to load
- `dir_from_env()` (an error for a relative value), and the variable names `DIR_VAR` and `BOARD_VAR`
- Errors: `Error`, whose `kind()` (an `ErrorKind`: `Load`, `MissingFact`, `Needs`, `Schema`, `Check`, `Build`,
  `Env`, `Io`) says what failed and whose message (`Display`) says how. `MissingFact` has `spec()`, `path()` and
  `nearby()`; a `NeedsError` is its message; a `Check` error's `problems()` are the ways the spec doesn't fit.
  `ErrorKind` may gain kinds, so a `match` on it needs a `_` arm

## API and compatibility

The API is the crate's `pub` items, the `boardspec` command (its commands, options and exit statuses), and the spec
and schema formats. While the version is 0.x, a breaking change to any of them comes only in a minor release
(0.2.0), with a note in the release. Patch releases don't break them.

## Tests

`cargo test` (no hardware) runs the unit tests, the command's tests, and the
[conformance fixtures](tests/conformance/README.md) that pytest-hwi's reader runs too.

## License

MIT OR Apache-2.0, as the rest of the repository: see [the top-level README](../README.md#license).
