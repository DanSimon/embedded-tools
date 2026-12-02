//! Runs the shared conformance fixtures in `tests/conformance/`, which pytest-hwi's reader runs too.

use std::collections::BTreeMap;
use std::path::{Path, PathBuf};

use boardspec::{Needs, Spec};
use serde_json::Value;

/// A file in the fixtures directory.
fn fixture(name: &str) -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/conformance").join(name)
}

/// A JSON fixture.
fn json(name: &str) -> Value {
    serde_json::from_str(&std::fs::read_to_string(fixture(name)).unwrap()).unwrap()
}

#[test]
fn specs_flatten_to_their_text() {
    let flat = json("flat.json");
    let loaded = boardspec::load_dir(fixture("specs")).unwrap();
    assert!(loaded.errors.is_empty(), "{:?}", loaded.errors);
    let names: Vec<&str> = loaded.specs.iter().map(Spec::name).collect();
    let mut want: Vec<&str> = flat.as_object().unwrap().keys().map(String::as_str).collect();
    want.sort();
    assert_eq!(names, want);
    for spec in &loaded.specs {
        let got: BTreeMap<&str, &str> = spec.facts().collect();
        let want: BTreeMap<&str, &str> =
            flat[spec.name()].as_object().unwrap().iter().map(|(k, v)| (k.as_str(), v.as_str().unwrap())).collect();
        assert_eq!(got, want, "{}", spec.name());
        let paths: Vec<&str> = spec.facts().map(|(p, _)| p).collect();
        assert!(paths.is_sorted(), "{}: facts aren't sorted", spec.name());
    }
}

#[test]
fn bad_specs_fail_with_the_expected_error() {
    let bad = json("bad.json");
    let bad = bad.as_object().unwrap();
    let mut files: Vec<String> =
        std::fs::read_dir(fixture("bad")).unwrap().map(|e| e.unwrap().file_name().into_string().unwrap()).collect();
    files.sort();
    let mut want: Vec<&String> = bad.keys().collect();
    want.sort();
    assert_eq!(files.iter().collect::<Vec<_>>(), want, "bad/ and bad.json disagree");
    for (file, expected) in bad {
        let path = fixture("bad").join(file);
        let error = Spec::load_file(&path).expect_err(file).to_string();
        let expected = format!("{}: {}", path.display(), expected.as_str().unwrap());
        assert!(error.starts_with(&expected), "{file}: got {error:?}, want it to start with {expected:?}");
    }
    let loaded = boardspec::load_dir(fixture("bad")).unwrap();
    assert!(loaded.specs.is_empty());
    assert_eq!(loaded.errors.len(), bad.len());
}

#[test]
fn cases_read_to_their_facts_or_fail_with_the_expected_error() {
    let dir = Path::new(env!("CARGO_TARGET_TMPDIR")).join("conformance-cases");
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).unwrap();
    for case in json("cases.json").as_array().unwrap() {
        let name = case["name"].as_str().unwrap();
        let path = dir.join(format!("{name}.yaml"));
        std::fs::write(&path, case["text"].as_str().unwrap()).unwrap();
        let loaded = Spec::load_file(&path);
        match (&case.get("facts"), loaded) {
            (Some(facts), Ok(spec)) => {
                let got: BTreeMap<&str, &str> = spec.facts().collect();
                let want: BTreeMap<&str, &str> =
                    facts.as_object().unwrap().iter().map(|(k, v)| (k.as_str(), v.as_str().unwrap())).collect();
                assert_eq!(got, want, "{name}");
            }
            (Some(_), Err(error)) => panic!("{name}: unexpected error {error}"),
            (None, Ok(spec)) => {
                panic!("{name}: read to {:?}, but should fail with {}", spec.facts().collect::<Vec<_>>(), case["error"])
            }
            (None, Err(error)) => {
                let error = error.to_string();
                let expected = format!("{}: {}", path.display(), case["error"].as_str().unwrap());
                assert!(error.starts_with(&expected), "{name}: got {error:?}, want it to start with {expected:?}");
            }
        }
    }
}

#[test]
fn needs_match_the_expected_specs() {
    let specs = boardspec::load_dir(fixture("specs")).unwrap().specs;
    for row in json("needs.json").as_array().unwrap() {
        let text = row["needs"].as_str().unwrap();
        match Needs::parse(text) {
            Ok(needs) => {
                assert!(row.get("error").is_none(), "{text:?}: parsed, but should fail with {}", row["error"]);
                let got: Vec<&str> = specs.iter().filter(|s| s.satisfies(&needs)).map(Spec::name).collect();
                let want: Vec<&str> = row["matches"].as_array().unwrap().iter().map(|v| v.as_str().unwrap()).collect();
                assert_eq!(got, want, "{text:?}");
            }
            Err(error) => {
                let want = row["error"].as_str().unwrap_or_else(|| panic!("{text:?}: unexpected error {error}"));
                assert!(error.to_string().contains(want), "{text:?}: got {error:?}, want {want:?}");
            }
        }
    }
}

/// A map of text to text from a JSON fixture's object.
fn texts(value: &Value) -> BTreeMap<&str, &str> {
    value.as_object().unwrap().iter().map(|(k, v)| (k.as_str(), v.as_str().unwrap())).collect()
}

#[test]
fn composed_specs_have_their_merged_facts_origins_and_files() {
    let dir = fixture("composed");
    let composed = json("composed.json");
    let composed = composed.as_object().unwrap();
    for (name, want) in composed {
        let spec = Spec::load(&dir, name).unwrap_or_else(|e| panic!("{name}: {e}"));
        assert_eq!(spec.name(), name);
        assert_eq!(spec.path(), dir.join(format!("{name}.yaml")), "{name}");
        assert_eq!(spec.facts().collect::<BTreeMap<_, _>>(), texts(&want["facts"]), "{name}: facts");
        let origins: BTreeMap<&str, &str> = spec.facts().map(|(path, _)| (path, spec.origin(path).unwrap())).collect();
        assert_eq!(origins, texts(&want["origins"]), "{name}: origins");
        let files: Vec<PathBuf> =
            want["files"].as_array().unwrap().iter().map(|f| dir.join(f.as_str().unwrap())).collect();
        assert_eq!(spec.files(), files, "{name}: files");
        assert_eq!(spec.origin("no.such.fact"), None);
    }
    // Only the top folder's specs are boards; the blocks in subfolders are loaded by reference alone.
    let loaded = boardspec::load_dir(&dir).unwrap();
    assert!(loaded.errors.is_empty(), "{:?}", loaded.errors);
    let boards: Vec<&str> = composed.keys().map(String::as_str).filter(|name| !name.contains('/')).collect();
    assert_eq!(loaded.specs.iter().map(Spec::name).collect::<Vec<_>>(), boards);
    for spec in &loaded.specs {
        assert_eq!(spec, &Spec::load(&dir, spec.name()).unwrap(), "two loads of one spec are equal");
    }
}

#[test]
fn broken_compositions_fail_with_the_expected_error() {
    let bad = json("composed_bad.json");
    let bad = bad.as_object().unwrap();
    let mut dirs: Vec<String> = std::fs::read_dir(fixture("composed_bad"))
        .unwrap()
        .map(|e| e.unwrap().file_name().into_string().unwrap())
        .collect();
    dirs.sort();
    let mut want: Vec<&String> = bad.keys().collect();
    want.sort();
    assert_eq!(dirs.iter().collect::<Vec<_>>(), want, "composed_bad/ and composed_bad.json disagree");
    for (case, expected) in bad {
        let dir = fixture("composed_bad").join(case);
        let file = dir.join("board.yaml");
        let expected = format!("{}: {}", file.display(), expected.as_str().unwrap());
        let error = Spec::load(&dir, "board").expect_err(case).to_string();
        assert_eq!(error, expected, "{case}");
        let error = Spec::load_file(&file).expect_err(case).to_string();
        assert_eq!(error, expected, "{case}: load_file");
        let loaded = boardspec::load_dir(&dir).unwrap();
        assert!(loaded.specs.is_empty(), "{case}");
        assert_eq!(loaded.errors.iter().map(ToString::to_string).collect::<Vec<_>>(), [expected], "{case}");
    }
}
