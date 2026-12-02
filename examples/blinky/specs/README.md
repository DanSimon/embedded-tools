# blinky's specs

One [board spec](../../../boardspec/README.md) per board blinky is built for. These three describe the boards of one
bench, under their chips' names: they are examples to copy. A board wired otherwise (a dev kit, say) needs a spec of
its own, named for it.

The facts blinky reads, which it needs and the values it takes are in its schema,
[`blinky.schema.yaml`](../blinky.schema.yaml), with each fact's meaning as a comment. Every build checks its spec against
it and names each fact that doesn't fit. To check them all at once, from the repository's `boardspec/`:

```
cargo run -- check --schema ../examples/blinky/blinky.schema.yaml --dir ../examples/blinky/specs
```

Pin and peripheral names are embassy-nrf's (`P0_09`, `PWM21`).
