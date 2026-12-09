# blinky

A firmware that turns a board's LED on and off every half second and logs each change, built from the board's
[spec](../../boardspec/README.md). It is [edeploy](../../edeploy/README.md)'s example.

Its `build.rs` hands the spec to the code with `boardspec::build`, each fact twice:

- as a cfg flag, to choose code by: `#[cfg(spec_led_model = "ws2812")]`, or `#[cfg(spec_led_enable_pin)]` for a fact
  the spec may leave out
- as a `SPEC_*` environment variable, which the macros of [boardspec-macros](../../boardspec-macros/README.md) expand
  to the value as code:
  `spec_field!(p, led.data_pin)` is `p.P0_09`, and `spec!("Reg0Voltage::_", power.reg0_voltage)` is
  `Reg0Voltage::_3V3`

`src/board.rs` uses both to build the LED (a WS2812 or a plain GPIO LED). A fact's name in code is its path with `_`
for every `.` and `-`; a group has a flag too (`spec_power`: the spec has `power.*` facts). `build.rs` also writes
the linker's memory map from the spec (`build::memory_x`).

Before any of that reaches the compiler, `build.rs` checks the spec against
[`blinky.schema.yaml`](blinky.schema.yaml) (`build::check`), the facts blinky reads: which it needs, under what
condition (`led.pin` only for a `gpio` LED), and which values it takes. A spec that doesn't fit stops the build with
one error per fact.

The specs in [`specs/`](specs/README.md) are an nRF52833 and an nRF54L15 board with a WS2812, and an nRF52840 board
with a plain LED. They describe one bench's boards under their chips' names: copy one for a board of yours, and change
the pins.

## Running it

From this folder, in a checkout of this repository, with the board on a probe in [probectl](../../probectl/README.md)'s
inventory. First give the board its spec, which says its wiring is the spec's:

```
uv run probectl board set nrf52833-3 --spec nrf52833 --spec-dir specs
uv run edeploy deploy --spec nrf52833
```

edeploy builds for the spec, leases the board, flashes it and shows its logs until Ctrl-C: `blinky started`, then
`on` and `off` every half second.

A board has one spec, shared by every project on the machine, so give it this example's spec only if it has none. A
board that already has a spec keeps it: make this example a spec with that name, as [Another board](#another-board)
says, and deploy with `--spec <its spec's name>`.

`uv run edeploy build --spec nrf54l15` only builds. A bare `cargo build` builds for `nrf52833`, the default in
`.cargo/config.toml`.

A WS2812 shows a dim blue when on.

## Another board

1. Copy the spec of the same chip to `specs/<name>.yaml`, and change its pins, PWM instance and description (the facts
   are in [`blinky.schema.yaml`](blinky.schema.yaml))
2. Give the board the spec: `uv run probectl board set <board> --spec <name> --spec-dir specs`
3. `uv run edeploy deploy --spec <name>`

Another chip of these families also needs a feature in `Cargo.toml` turning on embassy-nrf's chip (and its name in
the schema's `rust.features` values), and a toolchain target in `rust-toolchain.toml` if it is new.

## In another project

The example uses the boardspec crates from this repository's working copy. A project elsewhere depends on the release:

```toml
[dependencies]
boardspec-macros = { git = "https://github.com/DanSimon/embedded-tools", tag = "v0.1.0" }

[build-dependencies]
boardspec = { git = "https://github.com/DanSimon/embedded-tools", tag = "v0.1.0", default-features = false }
```
