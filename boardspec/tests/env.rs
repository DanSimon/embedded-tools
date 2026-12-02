//! `Spec::from_env`, in its own test binary since it sets process-wide variables.

use std::path::Path;

use boardspec::Spec;

#[test]
fn from_env_reads_the_board_and_the_dir() {
    let dir = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/conformance/specs");
    // SAFETY: this binary's only test, so no other thread reads the environment.
    let set = |var: &str, value: &str| unsafe { std::env::set_var(var, value) };

    set("BOARDSPEC_BOARD", "");
    set("BOARDSPEC_DIR", dir.to_str().unwrap());
    let error = Spec::from_env().unwrap_err().to_string();
    assert_eq!(
        error,
        "BOARDSPEC_BOARD isn't set: name the board's spec, as in `BOARDSPEC_BOARD=acme_board cargo build`"
    );

    set("BOARDSPEC_BOARD", "widget6");
    set("BOARDSPEC_DIR", "");
    let error = Spec::from_env().unwrap_err().to_string();
    assert_eq!(error, "BOARDSPEC_DIR isn't set: point it at the directory of board specs");

    set("BOARDSPEC_DIR", "tests/conformance/specs");
    let error = Spec::from_env().unwrap_err().to_string();
    assert_eq!(error, "BOARDSPEC_DIR must be an absolute path, not \"tests/conformance/specs\"");

    set("BOARDSPEC_DIR", dir.to_str().unwrap());
    let spec = Spec::from_env().unwrap();
    assert_eq!(spec.name(), "widget6");
    assert_eq!(spec.get("bmp.sda_pin").unwrap(), "P1_13");

    set("BOARDSPEC_BOARD", "widget9");
    let error = Spec::from_env().unwrap_err().to_string();
    assert!(error.ends_with("widget9.yaml: no such spec"), "{error}");
}
