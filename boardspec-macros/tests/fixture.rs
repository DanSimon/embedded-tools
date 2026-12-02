//! Builds and runs `tests/fixture`, a crate whose build.rs runs `boardspec::build` on a conformance spec and whose
//! code uses each macro, and checks a fact the spec lacks and a part feature without facts fail its build.

use std::path::{Path, PathBuf};
use std::process::{Command, Output};

/// `cargo <args>` in the fixture, for the conformance spec widget5_1.
fn cargo(args: &[&str]) -> Output {
    let root = Path::new(env!("CARGO_MANIFEST_DIR"));
    let specs = root.join("../boardspec/tests/conformance/specs").canonicalize().unwrap();
    let target = PathBuf::from(env!("CARGO_TARGET_TMPDIR")).join("fixture");
    Command::new(env!("CARGO"))
        .args(args)
        .args(["--quiet", "--manifest-path"])
        .arg(root.join("tests/fixture/Cargo.toml"))
        .env("CARGO_TARGET_DIR", target)
        .env("BOARDSPEC_DIR", specs)
        .env("BOARDSPEC_BOARD", "widget5_1")
        .env_remove("RUSTFLAGS")
        .output()
        .unwrap()
}

fn text(bytes: &[u8]) -> String {
    String::from_utf8_lossy(bytes).into_owned()
}

#[test]
fn macros_expand_the_spec() {
    let out = cargo(&["run"]);
    assert!(out.status.success(), "{}", text(&out.stderr));
    // stringify! spaces tokens as it likes.
    assert_eq!(
        text(&out.stdout).replace(' ', ""),
        "addr=0x46\nmodel=bmp581\nbus=TWISPI1\nirq=TWISPI1=>Handler<peripherals::TWISPI1>\nnested=0x46\ncfg=bmp581\ncfg=bmp\n\
         cfg=noepd\n"
    );
}

#[test]
fn a_fact_the_spec_lacks_is_a_compile_error() {
    let out = cargo(&["build", "--features", "unknown-fact"]);
    assert!(!out.status.success());
    let stderr = text(&out.stderr);
    assert!(stderr.contains("the board's spec has no fact `bmp.nope`"), "{stderr}");
}

#[test]
fn a_part_feature_without_facts_fails_the_build() {
    let out = cargo(&["build", "--features", "epd"]);
    assert!(!out.status.success());
    let stderr = text(&out.stderr);
    assert!(stderr.contains("the feature epd is on, but widget5_1 has no epd.* facts"), "{stderr}");
}
