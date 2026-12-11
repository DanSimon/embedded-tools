# boardspec-macros

Macros that put a [board spec](../boardspec/README.md)'s facts into Rust code as tokens: a pin, a peripheral, a
value. They read the `SPEC_*` variables that [`boardspec::build::emit`](../boardspec/README.md#in-a-buildrs) sets in
the `build.rs` of the crate that calls them, so they work only in that crate. A project keeps them, and the spec, in
one board crate.

```toml
[dependencies]
boardspec-macros = { git = "https://github.com/DanSimon/embedded-tools", tag = "v0.2.0" }

[build-dependencies]
boardspec = { git = "https://github.com/DanSimon/embedded-tools", tag = "v0.2.0", default-features = false }
```

It has no dependencies and builds on the host, so a `no_std` firmware can use it. Needs Rust 1.88 or later.

## The macros

For a spec with `led.data_pin: P0_09`, `led.instance: PWM1`, `power.reg0_voltage: 3V3` and `epd.irq: SPIM3`:

| Call                                                     | Expands to                     |
|----------------------------------------------------------|--------------------------------|
| `spec!(led.data_pin)`                                    | `P0_09`                        |
| `spec!("Reg0Voltage::_", power.reg0_voltage)`            | `Reg0Voltage::_3V3`            |
| `spec_field!(p, led.data_pin)`                           | `p.P0_09`                      |
| `spec_tokens!(bind_interrupts!(struct Irqs { #(epd.irq) => H; });)` | `bind_interrupts!(struct Irqs { SPIM3 => H; });` |

- **`spec!(piece, …)`**: the pieces joined, then read as Rust tokens. A piece is a fact's path or a string literal
  (whose escapes `\"`, `\\`, `\n`, `\t`, `\'`, `\0` are read). A macro can't stand inside a path
  (`Reg0Voltage::spec!(…)`), so the path's start goes in as a literal
- **`spec_field!(expr, path)`**: `expr.<value>`, a place expression, so a field can be moved out of `Peripherals` or
  borrowed (`&mut spec_field!(p, led.data_pin)`). A macro can't stand where a field's name does
- **`spec_tokens! { … }`**: its tokens, with each `#(piece, …)` replaced as `spec!(piece, …)` would expand, at any
  depth. For positions no macro call can take: the names in a `bind_interrupts!`, the arguments of another macro.
  It replaces every `#(…)` before `cfg` runs, so a fact the spec lacks is an error even inside a `#[cfg(…)]` item
  or entry: give each optional part its own `spec_tokens!` (one `bind_interrupts!` struct per part), with the `cfg`
  on the whole call
- A fact the spec lacks is a `compile_error!` at the call, naming the path. A crate whose `build.rs` doesn't run
  `boardspec::build::emit` gets the same error for every fact
- A fact's variable is `SPEC_` and its path in capitals, with every character that isn't a letter or digit made `_`
  (`SPEC_LED_DATA_PIN`), as `boardspec::build::variable` names it

## API and compatibility

The API is the three macros and what they accept. While the version is 0.x, a breaking change comes only in a minor
release (0.2.0), with a note in the release.

## Tests

`cargo test` runs the unit tests and builds `tests/fixture`, a host crate whose `build.rs` runs the build helper on a
conformance spec and whose code uses each macro.

## License

MIT OR Apache-2.0, as the rest of the repository: see [the top-level README](../README.md#license).
