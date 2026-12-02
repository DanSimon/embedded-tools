//! For a `build.rs`: hands the board's spec to the crate's code as `spec_*` cfg flags (to choose code by) and `SPEC_*`
//! environment variables (which the `boardspec-macros` macros expand), checks the spec against the crate's schema and
//! its part features, and writes the linker's `memory.x`.
//!
//! ```no_run
//! // in build.rs's main
//! use boardspec::build;
//!
//! let spec = build::emit().unwrap_or_else(|e| build::fail(&e));
//! build::check(&spec, "blinky.schema.yaml").unwrap_or_else(|e| build::fail(&e));
//! build::check_parts(&spec, &["epd", "battery"]).unwrap_or_else(|e| build::fail(&e));
//! build::memory_x(&spec).unwrap_or_else(|e| build::fail(&e));
//! ```

use std::collections::{BTreeMap, BTreeSet};
use std::fmt;
use std::io::{self, Write};
use std::path::{Path, PathBuf};

use crate::{Error, Schema, Spec, env_var, load_dir};

/// A fact's name in code: its path, lowercased, with every character that isn't ASCII alphanumeric made `_`
/// (`led_data_pin` for `led.data_pin`). Its flag is `spec_` and this, its variable `SPEC_` and this in capitals.
pub fn mangle(path: &str) -> String {
    path.chars().map(|c| if c.is_ascii_alphanumeric() { c.to_ascii_lowercase() } else { '_' }).collect()
}

/// The environment variable that holds the fact at `path`: `SPEC_LED_DATA_PIN` for `led.data_pin`.
pub fn variable(path: &str) -> String {
    format!("SPEC_{}", mangle(path).to_uppercase())
}

/// Loads the spec named by `BOARDSPEC_BOARD` from `BOARDSPEC_DIR` and tells cargo, for each fact, to set its flag
/// bare (`spec_led_enable_pin`: the spec has it) and with its value (`spec_led_model = "ws2812"`), and its variable
/// (`SPEC_LED_MODEL=ws2812`), and for each group of facts its flag bare (`spec_led`: the board has an LED). Declares the flags of every spec in the folder, so a misspelt flag is a warning, and
/// reruns the build script when the folder or the variables change.
pub fn emit() -> Result<Spec, Error> {
    let spec = Spec::from_env()?;
    emit_into(&spec, &mut io::stdout())?;
    Ok(spec)
}

/// `emit`'s instructions for `spec`, written to `cargo`.
fn emit_into(spec: &Spec, cargo: &mut impl Write) -> Result<(), Error> {
    let mut names: BTreeMap<String, &str> = BTreeMap::new();
    let mut lines = Vec::new();
    for (path, value) in spec.facts() {
        let name = mangle(path);
        if let Some(other) = names.insert(name.clone(), path) {
            return Err(Error::build(format!(
                "{}: the facts {other} and {path} are both {name} in code: rename one",
                spec.name()
            )));
        }
        if value.contains(['\n', '\r']) {
            return Err(Error::build(format!(
                "{}: the fact {path} spans lines, which a cfg flag or variable can't hold",
                spec.name()
            )));
        }
        lines.push(format!("cargo::rustc-cfg=spec_{name}"));
        lines.push(format!("cargo::rustc-cfg=spec_{name}={}", quoted(value)));
        lines.push(format!("cargo::rustc-env=SPEC_{}={value}", name.to_uppercase()));
    }
    // A group's flag says the board has the part: `spec_epd` for any `epd.*` fact.
    let present: BTreeSet<String> = spec.facts().flat_map(|(path, _)| groups(path)).collect();
    for group in present.iter().filter(|g| !names.contains_key(*g)) {
        lines.push(format!("cargo::rustc-cfg=spec_{group}"));
    }
    let dir = spec.path().parent().expect("a spec is a file in a directory");
    lines.push(format!("cargo::rerun-if-changed={}", dir.display()));
    // The code names the flags of the other boards too, so every spec's are declared.
    let mut declared = BTreeSet::new();
    for other in load_dir(dir)?.specs {
        for (path, _) in other.facts() {
            declared.insert(mangle(path));
            declared.extend(groups(path));
        }
    }
    for name in declared {
        lines.push(format!("cargo::rustc-check-cfg=cfg(spec_{name})"));
        lines.push(format!("cargo::rustc-check-cfg=cfg(spec_{name}, values(any()))"));
    }
    for line in lines {
        writeln!(cargo, "{line}").map_err(|error| Error::io("<stdout>", error))?;
    }
    Ok(())
}

/// The names in code of the groups that hold the fact at `path`: `bmp` and `bmp_pins` for `bmp.pins.sda`.
fn groups(path: &str) -> Vec<String> {
    path.match_indices('.').map(|(i, _)| mangle(&path[..i])).collect()
}

/// `value` as a Rust string literal, as a cfg's value is written.
fn quoted(value: &str) -> String {
    let mut out = String::from("\"");
    for c in value.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\t' => out.push_str("\\t"),
            c if c.is_control() => out.push_str(&c.escape_unicode().to_string()),
            c => out.push(c),
        }
    }
    out.push('"');
    out
}

/// Checks `spec` against the schema in `schema`, a path relative to the crate's folder (`CARGO_MANIFEST_DIR`), and
/// reruns the build script when the schema changes. The error lists every way the spec doesn't fit.
pub fn check(spec: &Spec, schema: impl AsRef<Path>) -> Result<(), Error> {
    let dir = std::env::var_os("CARGO_MANIFEST_DIR")
        .ok_or_else(|| Error::env("CARGO_MANIFEST_DIR isn't set: check is for a build.rs"))?;
    check_into(spec, &Path::new(&dir).join(schema), &mut io::stdout())
}

/// `check`, against the schema in `file`, with cargo's instructions written to `cargo`.
fn check_into(spec: &Spec, file: &Path, cargo: &mut impl Write) -> Result<(), Error> {
    writeln!(cargo, "cargo::rerun-if-changed={}", file.display()).map_err(|error| Error::io("<stdout>", error))?;
    Schema::load(file)?.fit(spec)
}

/// Checks that each part in `parts` whose cargo feature is on (`epd` → `CARGO_FEATURE_EPD`) has facts in `spec`
/// (under `epd.`). The feature says the code uses the part, the spec's facts that the board has it; a part the board
/// has and the code leaves off is fine.
pub fn check_parts(spec: &Spec, parts: &[&str]) -> Result<(), Error> {
    check_parts_with(spec, parts, |part| env_var(&feature_variable(part)).is_some())
}

/// `check_parts`, with `on` saying whether a part's feature is on.
fn check_parts_with(spec: &Spec, parts: &[&str], on: impl Fn(&str) -> bool) -> Result<(), Error> {
    let missing: Vec<&str> = parts
        .iter()
        .copied()
        .filter(|part| on(part))
        .filter(|part| {
            let prefix = format!("{part}.");
            !spec.facts().any(|(path, _)| path.starts_with(&prefix))
        })
        .collect();
    match missing.as_slice() {
        [] => Ok(()),
        _ => Err(Error::build(
            missing
                .iter()
                .map(|part| {
                    format!(
                        "the feature {part} is on, but {} has no {part}.* facts: add them to {}, or leave the feature off",
                        spec.name(),
                        spec.path().display()
                    )
                })
                .collect::<Vec<_>>()
                .join("\n"),
        )),
    }
}

/// The variable cargo sets for a build script when `feature` is on.
fn feature_variable(feature: &str) -> String {
    format!("CARGO_FEATURE_{}", feature.to_uppercase().replace('-', "_"))
}

/// Writes the linker's memory map, `$OUT_DIR/memory.x`, from the spec's `memory.flash_origin`, `flash_length`,
/// `ram_origin` and `ram_length`, adds `$OUT_DIR` to the linker's search path, and returns the file.
pub fn memory_x(spec: &Spec) -> Result<PathBuf, Error> {
    let out_dir =
        std::env::var_os("OUT_DIR").ok_or_else(|| Error::env("OUT_DIR isn't set: memory_x is for a build.rs"))?;
    memory_x_into(spec, Path::new(&out_dir), &mut io::stdout())
}

/// `memory_x`, into `out_dir`, with cargo's instructions written to `cargo`.
fn memory_x_into(spec: &Spec, out_dir: &Path, cargo: &mut impl Write) -> Result<PathBuf, Error> {
    let text = format!(
        "MEMORY\n{{\n    FLASH : ORIGIN = {}, LENGTH = {}\n    RAM   : ORIGIN = {}, LENGTH = {}\n}}\n",
        spec.get("memory.flash_origin")?,
        spec.get("memory.flash_length")?,
        spec.get("memory.ram_origin")?,
        spec.get("memory.ram_length")?,
    );
    let out = out_dir.join("memory.x");
    std::fs::write(&out, text).map_err(|error| Error::io(&out, error))?;
    writeln!(cargo, "cargo::rustc-link-search={}", out_dir.display()).map_err(|error| Error::io("<stdout>", error))?;
    Ok(out)
}

/// Fails the build with `error` as cargo's error, line by line, and no panic or backtrace.
pub fn fail(error: &dyn fmt::Display) -> ! {
    for line in error.to_string().lines() {
        println!("cargo::error={line}");
    }
    std::process::exit(1);
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ErrorKind;

    /// A temporary folder of specs, removed when dropped.
    struct Specs(PathBuf);

    impl Specs {
        fn new(label: &str, specs: &[(&str, &str)]) -> Specs {
            let dir = std::env::temp_dir().join(format!("boardspec-build-{label}-{}", std::process::id()));
            let _ = std::fs::remove_dir_all(&dir);
            std::fs::create_dir_all(&dir).unwrap();
            for (name, text) in specs {
                std::fs::write(dir.join(format!("{name}.yaml")), text).unwrap();
            }
            Specs(dir)
        }

        fn load(&self, name: &str) -> Spec {
            Spec::load(&self.0, name).unwrap()
        }
    }

    impl Drop for Specs {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.0);
        }
    }

    const ONE: &str = "led:\n  model: ws2812\n  data_pin: P0_09\nmemory:\n  flash_origin: 0x0\n  flash_length: 512K\n  ram_origin: 0x20000000\n  ram_length: 128K\n";
    const TWO: &str = "led:\n  model: gpio\n  pin: P0_15\npower:\n  reg0_voltage: 3V3\n";

    #[test]
    fn names() {
        assert_eq!(mangle("led.data_pin"), "led_data_pin");
        assert_eq!(mangle("Bmp.sda-pin"), "bmp_sda_pin");
        assert_eq!(variable("power.reg0_voltage"), "SPEC_POWER_REG0_VOLTAGE");
        assert_eq!(feature_variable("status-led"), "CARGO_FEATURE_STATUS_LED");
        assert_eq!(quoted("a\"b\\c"), r#""a\"b\\c""#);
        assert_eq!(groups("bmp.pins.sda"), ["bmp", "bmp_pins"]);
        assert!(groups("top").is_empty());
    }

    #[test]
    fn emit_sets_flags_and_variables_and_declares_every_spec() {
        let specs = Specs::new("emit", &[("one", ONE), ("two", TWO)]);
        let mut cargo = Vec::new();
        emit_into(&specs.load("one"), &mut cargo).unwrap();
        let cargo = String::from_utf8(cargo).unwrap();
        let lines: Vec<&str> = cargo.lines().collect();
        for line in [
            "cargo::rustc-cfg=spec_led_model",
            "cargo::rustc-cfg=spec_led_model=\"ws2812\"",
            "cargo::rustc-env=SPEC_LED_MODEL=ws2812",
            "cargo::rustc-env=SPEC_LED_DATA_PIN=P0_09",
            "cargo::rustc-env=SPEC_MEMORY_FLASH_LENGTH=512K",
            // The other spec's facts are declared but not set.
            "cargo::rustc-check-cfg=cfg(spec_power_reg0_voltage)",
            "cargo::rustc-check-cfg=cfg(spec_power_reg0_voltage, values(any()))",
            "cargo::rustc-check-cfg=cfg(spec_led_data_pin, values(any()))",
        ] {
            assert!(lines.contains(&line), "no {line} in\n{cargo}");
        }
        assert!(lines.contains(&"cargo::rustc-cfg=spec_led"), "{cargo}");
        assert!(lines.contains(&"cargo::rustc-check-cfg=cfg(spec_power)"), "{cargo}");
        assert!(!cargo.contains("rustc-cfg=spec_power"), "{cargo}");
        assert!(lines.contains(&format!("cargo::rerun-if-changed={}", specs.0.display()).as_str()), "{cargo}");
    }

    #[test]
    fn emit_refuses_names_that_collide() {
        let specs = Specs::new("collide", &[("bad", "bmp:\n  sda-pin: P0_05\n  sda_pin: P0_06\n")]);
        let error = emit_into(&specs.load("bad"), &mut Vec::new()).unwrap_err();
        assert_eq!(error.kind(), ErrorKind::Build);
        assert_eq!(
            error.to_string(),
            "bad: the facts bmp.sda-pin and bmp.sda_pin are both bmp_sda_pin in code: rename one"
        );
    }

    #[test]
    fn check_names_every_problem_and_watches_the_schema() {
        let specs = Specs::new("check", &[("one", ONE), ("two", TWO)]);
        let schema = specs.0.join("test.schema.yaml");
        std::fs::write(
            &schema,
            "led:\n  model: required values ws2812 gpio\n  pin: required only if led.model=gpio\n  active: required if led.model=gpio\nmemory:\n  flash_origin: required\n",
        )
        .unwrap();
        let watch = format!("cargo::rerun-if-changed={}\n", schema.display());
        let mut cargo = Vec::new();
        check_into(&specs.load("one"), &schema, &mut cargo).unwrap();
        assert_eq!(String::from_utf8(cargo).unwrap(), watch);

        let mut cargo = Vec::new();
        let error = check_into(&specs.load("two"), &schema, &mut cargo).unwrap_err();
        assert_eq!(String::from_utf8(cargo).unwrap(), watch, "the schema is watched even when the spec fails");
        assert_eq!(error.kind(), ErrorKind::Check);
        assert_eq!(
            error.to_string(),
            format!(
                "two: led.active: missing (required if led.model=gpio)\ntwo: memory.flash_origin: missing\ntwo doesn't fit {}",
                schema.display()
            )
        );

        let missing = specs.0.join("nope.schema.yaml");
        let error = check_into(&specs.load("one"), &missing, &mut Vec::new()).unwrap_err();
        assert_eq!(error.kind(), ErrorKind::Schema);
    }

    #[test]
    fn check_parts_wants_facts_for_parts_that_are_on() {
        let specs = Specs::new("parts", &[("one", ONE)]);
        let spec = specs.load("one");
        assert!(check_parts_with(&spec, &["led", "epd"], |p| p == "led").is_ok());
        // Off, so the board's lack of an EPD doesn't matter, nor its LED's presence.
        assert!(check_parts_with(&spec, &["led", "epd"], |_| false).is_ok());
        let error = check_parts_with(&spec, &["led", "epd", "battery"], |_| true).unwrap_err();
        assert_eq!(error.kind(), ErrorKind::Build);
        let message = error.to_string();
        let lines: Vec<&str> = message.lines().collect();
        assert_eq!(lines.len(), 2, "{message}");
        assert!(lines[0].starts_with("the feature epd is on, but one has no epd.* facts: add them to "), "{message}");
        assert!(lines[1].starts_with("the feature battery is on"), "{message}");
    }

    #[test]
    fn memory_x_writes_the_map() {
        let specs = Specs::new("memory", &[("one", ONE), ("two", TWO)]);
        let mut cargo = Vec::new();
        let out = memory_x_into(&specs.load("one"), &specs.0, &mut cargo).unwrap();
        assert_eq!(
            std::fs::read_to_string(out).unwrap(),
            "MEMORY\n{\n    FLASH : ORIGIN = 0x0, LENGTH = 512K\n    RAM   : ORIGIN = 0x20000000, LENGTH = 128K\n}\n"
        );
        assert_eq!(String::from_utf8(cargo).unwrap(), format!("cargo::rustc-link-search={}\n", specs.0.display()));
        let error = memory_x_into(&specs.load("two"), &specs.0, &mut Vec::new()).unwrap_err();
        assert_eq!(error.kind(), ErrorKind::MissingFact);
    }
}
