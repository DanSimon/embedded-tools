//! The `boardspec` command, run as a child process over the conformance specs and temporary directories.

use std::path::{Path, PathBuf};
use std::process::Command;

/// The conformance fixtures' specs.
fn specs() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/conformance/specs")
}

/// A fresh, empty directory for one test, under cargo's temporary directory for integration tests.
fn temp_dir(label: &str) -> PathBuf {
    let dir = Path::new(env!("CARGO_TARGET_TMPDIR")).join(format!("cli-{label}"));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).unwrap();
    dir
}

/// What a run printed, and whether it succeeded.
#[derive(Debug)]
struct Run {
    ok: bool,
    code: Option<i32>,
    stdout: String,
    stderr: String,
}

/// Runs `boardspec ARGS` with `BOARDSPEC_DIR` set to `dir`, or unset.
fn run_in(dir: Option<&Path>, args: &[&str]) -> Run {
    let mut command = Command::new(env!("CARGO_BIN_EXE_boardspec"));
    command.args(args).env_remove("BOARDSPEC_DIR");
    if let Some(dir) = dir {
        command.env("BOARDSPEC_DIR", dir);
    }
    let output = command.output().unwrap();
    Run {
        ok: output.status.success(),
        code: output.status.code(),
        stdout: String::from_utf8(output.stdout).unwrap(),
        stderr: String::from_utf8(output.stderr).unwrap(),
    }
}

/// Runs `boardspec ARGS` over the conformance specs.
fn run(args: &[&str]) -> Run {
    run_in(Some(&specs()), args)
}

/// Asserts the run failed with exit status 1 and `stderr`, printing nothing.
fn assert_fails(run: &Run, stderr: &str) {
    assert_eq!((run.code, run.stdout.as_str(), run.stderr.as_str()), (Some(1), "", stderr), "{run:?}");
}

#[test]
fn get_prints_values_in_key_order() {
    let got = run(&["get", "widget6", "chip.model"]);
    assert!(got.ok, "{got:?}");
    assert_eq!(got.stdout, "nrf54l15\n");
    assert_eq!(run(&["get", "widget6", "bmp.model", "chip.model"]).stdout, "bmp581 nrf54l15\n");
    assert_eq!(run(&["get", "--sep", ",", "widget5_1", "rust.features", "chip.series"]).stdout, "nrf52833,nrf52\n");
    assert_eq!(run(&["get", "awkward", "hex", "float", "on_word"]).stdout, "0x46 2.0 on\n");
}

#[test]
fn get_names_what_is_near_a_missing_fact() {
    assert_fails(
        &run(&["get", "widget6", "chip.model", "bmp.irq_pin"]),
        "boardspec: widget6 has no fact bmp.irq_pin (nearby: bmp.addr, bmp.instance, bmp.model, bmp.sda_pin)\n",
    );
    let got = run(&["get", "widget9", "chip.model"]);
    assert_eq!(got.code, Some(1));
    assert!(got.stderr.starts_with("boardspec: ") && got.stderr.ends_with("widget9.yaml: no such spec\n"), "{got:?}");
    assert_eq!(run(&["get", "widget6"]).code, Some(2), "a key is required");
}

#[test]
fn show_prints_every_fact_sorted() {
    let got = run(&["show", "dk54l15"]);
    assert!(got.ok, "{got:?}");
    assert_eq!(
        got.stdout,
        "board.product=dk54l15\nboard.profile=dk54l15\nchip.mfg=nordic\nchip.model=nrf54l15\nchip.series=nrf54\n"
    );
}

#[test]
fn show_composes_and_names_origins() {
    let composed = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/conformance/composed");
    let got = run_in(Some(&composed), &["show", "--origin", "baro1_b"]);
    assert!(got.ok, "{got:?}");
    let lines: Vec<&str> = got.stdout.lines().collect();
    for line in [
        "board.product=baro1  (baro1)",
        "board.profile=baro1_b  (baro1_b)",
        "chip.model=nrf54l15  (chips/nrf54l15)",
        "clock.lfclk=ExternalXtal  (modules/bc15m)",
        "i2c.speed=400k  (parts/i2c)",
        "power.vdd=5V  (parts/ws2812)",
    ] {
        assert!(lines.contains(&line), "no {line} in\n{}", got.stdout);
    }
    // A building block by its reference, and composed facts without --origin.
    let got = run_in(Some(&composed), &["show", "modules/bc15m"]);
    assert!(got.stdout.lines().any(|l| l == "chip.model=nrf54l15"), "{got:?}");
    assert_eq!(run_in(Some(&composed), &["get", "baro1", "module.model", "led.model"]).stdout, "bc15m ws2812\n");
    // Blocks aren't boards.
    assert_eq!(run_in(Some(&composed), &["match"]).stdout, "baro1\nbaro1_b\nmotion1\nplain\n");
}

#[test]
fn match_lists_the_specs_with_all_the_facts() {
    let got = run(&["match", "bmp.model=bmp581"]);
    assert!(got.ok, "{got:?}");
    assert_eq!(got.stdout, "widget5_1\nwidget6\n");
    assert_eq!(run(&["match", "bmp.model=bmp581", "chip.series=nrf52"]).stdout, "widget5_1\n");
    assert_eq!(run(&["match", "board.description=Wrist unit, Fanstel BC15M module"]).stdout, "widget6\n");
    assert_eq!(run(&["match"]).stdout, "awkward\ndk54l15\nnice_nano_bmp390\nwidget5_1\nwidget6\n");
}

#[test]
fn match_fails_when_nothing_matches() {
    assert_fails(
        &run(&["match", "bmp.model=bmp390", "chip.series=nrf54"]),
        &format!("boardspec: no spec in {} has all of bmp.model=bmp390 chip.series=nrf54\n", specs().display()),
    );
    assert_fails(&run(&["match", "chip.model"]), "boardspec: \"chip.model\" isn't PATH=VALUE\n");
    assert_fails(&run(&["match", "a=1", "a=2"]), "boardspec: a is given twice\n");
}

#[test]
fn match_reports_specs_that_fail_to_load_and_goes_on() {
    let tmp = temp_dir("match-bad");
    std::fs::write(tmp.join("good.yaml"), "chip:\n  model: nrf52833\n").unwrap();
    std::fs::write(tmp.join("bad.yaml"), "chip:\n  model: [nrf52833]\n").unwrap();
    let got = run_in(Some(&tmp), &["match", "chip.model=nrf52833"]);
    assert!(got.ok, "{got:?}");
    assert_eq!(got.stdout, "good\n");
    assert_eq!(
        got.stderr,
        format!("boardspec: {}: chip.model: lists aren't allowed\n", tmp.join("bad.yaml").display())
    );

    let empty = temp_dir("match-empty");
    assert_fails(&run_in(Some(&empty), &["match"]), &format!("boardspec: no specs in {}\n", empty.display()));
}

/// A directory of specs, and a schema beside it, for `check`.
fn check_dir(label: &str) -> (PathBuf, PathBuf) {
    let tmp = temp_dir(label);
    let specs = tmp.join("specs");
    std::fs::create_dir_all(specs.join("parts")).unwrap();
    std::fs::write(specs.join("parts/gpio.yaml"), "led:\n  model: gpio\n").unwrap();
    std::fs::write(specs.join("good.yaml"), "include: parts/gpio\nled:\n  pin: P0_15\n  active: low\n").unwrap();
    std::fs::write(specs.join("odd.yaml"), "led:\n  model: ws2813\n  pin: P0_15\n").unwrap();
    std::fs::write(specs.join("short.yaml"), "include: parts/gpio\nled:\n  pin: P0_15\n").unwrap();
    let schema = tmp.join("test.schema.yaml");
    std::fs::write(
        &schema,
        "led:\n  model: required values ws2812 gpio\n  pin: required only if led.model=gpio\n  active: required if led.model=gpio values high low\n",
    )
    .unwrap();
    (specs, schema)
}

#[test]
fn check_names_every_problem_of_every_spec() {
    let (specs, schema) = check_dir("check-all");
    let schema = schema.to_str().unwrap();
    let got = run_in(Some(&specs), &["check", "--schema", schema]);
    assert_eq!(got.code, Some(1), "{got:?}");
    assert_eq!(
        got.stdout,
        format!(
            "odd: led.model: ws2813 isn't one of ws2812, gpio\n\
             odd: led.pin: not allowed (only if led.model=gpio; led.model is ws2813)\n\
             short: led.active: missing (required if led.model=gpio)\n\
             2 of 3 specs don't fit {schema}\n"
        )
    );
    assert_eq!(got.stderr, "");

    // Named specs, a building block among them; a spec that doesn't load is a problem too.
    let got = run_in(Some(&specs), &["check", "--schema", schema, "good"]);
    assert_eq!((got.code, got.stdout.clone()), (Some(0), format!("1 spec fits {schema}\n")), "{got:?}");
    let got = run_in(Some(&specs), &["check", "--schema", schema, "good", "parts/gpio", "nope"]);
    assert_eq!(got.code, Some(1), "{got:?}");
    let lines: Vec<&str> = got.stdout.lines().collect();
    assert_eq!(lines[0], "parts/gpio: led.active: missing (required if led.model=gpio)");
    assert_eq!(lines[1], "parts/gpio: led.pin: missing (required if led.model=gpio)");
    assert!(lines[2].ends_with("nope.yaml: no such spec"), "{got:?}");
    assert_eq!(lines[3], format!("2 of 3 specs don't fit {schema}"));
    let got = run_in(Some(&specs), &["check", "--schema", schema, "short"]);
    assert_eq!(got.stdout.lines().last(), Some(format!("1 of 1 spec doesn't fit {schema}").as_str()));

    std::fs::remove_file(specs.join("odd.yaml")).unwrap();
    std::fs::remove_file(specs.join("short.yaml")).unwrap();
    std::fs::write(specs.join("bad.yaml"), "led:\n  model: [gpio]\n").unwrap();
    std::fs::write(specs.join("ws.yaml"), "led:\n  model: ws2812\n").unwrap();
    let got = run_in(Some(&specs), &["check", "--schema", schema]);
    assert_eq!(got.code, Some(1), "{got:?}");
    assert_eq!(
        got.stdout,
        format!(
            "{}: led.model: lists aren't allowed\n1 of 3 specs doesn't fit {schema}\n",
            specs.join("bad.yaml").display()
        )
    );
    std::fs::remove_file(specs.join("bad.yaml")).unwrap();
    let got = run_in(Some(&specs), &["check", "--schema", schema]);
    assert_eq!((got.code, got.stdout.clone()), (Some(0), format!("2 specs fit {schema}\n")), "{got:?}");
}

#[test]
fn check_fails_on_a_bad_schema_or_no_specs() {
    let (specs, schema) = check_dir("check-bad");
    std::fs::write(&schema, "led:\n  model: optional if led\n").unwrap();
    assert_fails(
        &run_in(Some(&specs), &["check", "--schema", schema.to_str().unwrap()]),
        &format!(
            "boardspec: {}: led.model: \"optional if\" says nothing: write \"required if\" or \"optional only if\"\n",
            schema.display()
        ),
    );
    let missing = specs.join("nope.schema.yaml");
    let got = run_in(Some(&specs), &["check", "--schema", missing.to_str().unwrap()]);
    assert_eq!((got.code, got.stdout.as_str()), (Some(1), ""), "{got:?}");
    assert!(got.stderr.contains("nope.schema.yaml: can't read it: "), "{got:?}");

    std::fs::write(&schema, "led:\n  model: optional\n").unwrap();
    let empty = temp_dir("check-empty");
    assert_fails(
        &run_in(Some(&empty), &["check", "--schema", schema.to_str().unwrap()]),
        &format!("boardspec: no specs in {}\n", empty.display()),
    );
    assert_eq!(run(&["check"]).code, Some(2), "--schema is required");
}

#[test]
fn dir_flag_overrides_the_variable() {
    let specs = specs();
    let got =
        run_in(Some(Path::new("/nonexistent")), &["--dir", specs.to_str().unwrap(), "get", "widget6", "chip.model"]);
    assert_eq!(got.stdout, "nrf54l15\n", "{got:?}");
    let got = run_in(None, &["get", "widget6", "chip.model", "--dir", specs.to_str().unwrap()]);
    assert_eq!(got.stdout, "nrf54l15\n", "{got:?}");
    assert_fails(
        &run_in(None, &["show", "widget6"]),
        "boardspec: BOARDSPEC_DIR isn't set: point it at the directory of board specs\n",
    );
    assert_fails(
        &run_in(Some(Path::new("")), &["match"]),
        "boardspec: BOARDSPEC_DIR isn't set: point it at the directory of board specs\n",
    );
    assert_fails(
        &run_in(Some(Path::new("specs")), &["match"]),
        "boardspec: BOARDSPEC_DIR must be an absolute path, not \"specs\"\n",
    );
}

#[test]
fn usage_errors_exit_2() {
    for args in [&["--nope"][..], &["get"], &["frobnicate"]] {
        let got = run(args);
        assert_eq!((got.code, got.stdout.as_str()), (Some(2), ""), "{got:?}");
        assert!(got.stderr.starts_with("error:"), "{got:?}");
    }
}
