//! Hands the board's spec (`BOARDSPEC_BOARD` in `BOARDSPEC_DIR`) to the code as `spec_*` cfg flags and `SPEC_*`
//! variables (for `boardspec-macros`), checks it against `blinky.schema.yaml`, writes the linker's memory map from it,
//! and passes the linker the scripts of cortex-m-rt and defmt.

use boardspec::build;

fn main() {
    let spec = build::emit().unwrap_or_else(|e| build::fail(&e));
    build::check(&spec, "blinky.schema.yaml").unwrap_or_else(|e| build::fail(&e));
    build::memory_x(&spec).unwrap_or_else(|e| build::fail(&e));
    println!("cargo::rustc-link-arg-bins=--nmagic");
    println!("cargo::rustc-link-arg-bins=-Tlink.x");
    println!("cargo::rustc-link-arg-bins=-Tdefmt.x");
}
