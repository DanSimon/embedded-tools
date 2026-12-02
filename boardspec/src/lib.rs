//! Board specs: one YAML file of facts per kind of board, each fact a dotted path to the text written in the file,
//! which can build on other specs (`extends`, `include`). This crate loads them and matches them against needs, for
//! scripts and tools, checks them against a project's `Schema`, and (`build`) hands the board's facts to a crate's
//! code from its `build.rs`, as cfg flags and the variables `boardspec-macros` expands.

pub mod build;
mod compose;
mod flatten;
mod needs;
mod schema;

use std::collections::BTreeMap;
use std::fmt;
use std::io::{self, Write};
use std::path::{Path, PathBuf};

pub use needs::{Needs, NeedsError};
pub use schema::{Problem, Schema};

/// The variable naming the directory of specs.
pub const DIR_VAR: &str = "BOARDSPEC_DIR";

/// The variable naming the board a build is for, by its spec's name.
pub const BOARD_VAR: &str = "BOARDSPEC_BOARD";

/// The extension of a spec's file.
const EXTENSION: &str = "yaml";

/// One board spec: its name, its file, its facts, and where each came from.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Spec {
    name: String,
    path: PathBuf,
    facts: BTreeMap<String, String>,
    /// The reference of the file each fact's value came from, by path.
    origins: BTreeMap<String, String>,
    /// Every file read: its own first, then in merge order.
    files: Vec<PathBuf>,
}

/// Anything that goes wrong loading a spec, reading a need, or in a build script. `kind()` says which; the
/// message (`Display`) says what.
#[derive(Debug)]
pub struct Error {
    repr: Repr,
}

/// What an `Error` holds.
#[derive(Debug)]
enum Repr {
    /// A spec's file can't be read or breaks the format: `file: [path: ]problem`.
    Load {
        file: PathBuf,
        message: String,
    },
    MissingFact(MissingFact),
    Needs(NeedsError),
    /// A schema's file can't be read or is malformed: `file: [path: ]problem`.
    Schema {
        file: PathBuf,
        message: String,
    },
    /// A spec doesn't fit a schema.
    Check {
        spec: String,
        schema: PathBuf,
        problems: Vec<Problem>,
    },
    /// The spec doesn't suit the build: two facts with one name in code, a part feature on with no facts.
    Build(String),
    /// The message says how to set the variable.
    Env(String),
    Io {
        path: PathBuf,
        error: io::Error,
    },
}

/// The kinds of `Error`. More may be added.
#[non_exhaustive]
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub enum ErrorKind {
    /// A spec's file can't be read or breaks the format.
    Load,
    /// A spec lacks a fact that was asked for.
    MissingFact,
    /// A need's text is wrong.
    Needs,
    /// A schema's file can't be read or is malformed.
    Schema,
    /// A spec doesn't fit a schema; `Error::problems` lists how.
    Check,
    /// The spec doesn't suit the crate being built (`build`).
    Build,
    /// A variable isn't set, or its value can't be used.
    Env,
    /// A file other than a spec can't be read or written.
    Io,
}

/// A spec has no fact at `path`; `nearby` are the facts it has near there.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct MissingFact {
    spec: String,
    path: String,
    nearby: Vec<String>,
}

/// The specs a directory holds, by name, and the errors of the files that failed to load, by file.
#[non_exhaustive]
#[derive(Debug, Default)]
pub struct Loaded {
    pub specs: Vec<Spec>,
    pub errors: Vec<Error>,
}

impl MissingFact {
    /// The spec's name.
    pub fn spec(&self) -> &str {
        &self.spec
    }

    /// The path asked for.
    pub fn path(&self) -> &str {
        &self.path
    }

    /// The facts the spec has under `path`, or else beside it.
    pub fn nearby(&self) -> &[String] {
        &self.nearby
    }
}

impl fmt::Display for MissingFact {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{} has no fact {}", self.spec, self.path)?;
        if !self.nearby.is_empty() {
            write!(f, " (nearby: {})", self.nearby.join(", "))?;
        }
        Ok(())
    }
}

impl std::error::Error for MissingFact {}

impl Error {
    /// What kind of error this is.
    pub fn kind(&self) -> ErrorKind {
        match self.repr {
            Repr::Load { .. } => ErrorKind::Load,
            Repr::MissingFact(_) => ErrorKind::MissingFact,
            Repr::Needs(_) => ErrorKind::Needs,
            Repr::Schema { .. } => ErrorKind::Schema,
            Repr::Check { .. } => ErrorKind::Check,
            Repr::Build(_) => ErrorKind::Build,
            Repr::Env(_) => ErrorKind::Env,
            Repr::Io { .. } => ErrorKind::Io,
        }
    }

    /// Every way a spec doesn't fit a schema, for an error of kind `Check`; empty for any other kind.
    pub fn problems(&self) -> &[Problem] {
        match &self.repr {
            Repr::Check { problems, .. } => problems,
            _ => &[],
        }
    }

    /// A schema's file that can't be read or is malformed.
    fn schema(file: impl Into<PathBuf>, message: impl Into<String>) -> Error {
        Error { repr: Repr::Schema { file: file.into(), message: message.into() } }
    }

    /// A spec that doesn't fit the schema in `schema`, in these ways.
    fn check(spec: &str, schema: impl Into<PathBuf>, problems: Vec<Problem>) -> Error {
        Error { repr: Repr::Check { spec: spec.to_string(), schema: schema.into(), problems } }
    }

    /// A spec's file that can't be read or breaks the format.
    fn load(file: impl Into<PathBuf>, message: impl Into<String>) -> Error {
        Error { repr: Repr::Load { file: file.into(), message: message.into() } }
    }

    /// A spec that doesn't suit the build.
    fn build(message: impl Into<String>) -> Error {
        Error { repr: Repr::Build(message.into()) }
    }

    /// A variable that isn't set; `message` says how to set it.
    fn env(message: impl Into<String>) -> Error {
        Error { repr: Repr::Env(message.into()) }
    }

    /// A file other than a spec that can't be read or written.
    fn io(path: impl Into<PathBuf>, error: io::Error) -> Error {
        Error { repr: Repr::Io { path: path.into(), error } }
    }
}

impl fmt::Display for Error {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match &self.repr {
            Repr::Load { file, message } | Repr::Schema { file, message } => {
                write!(f, "{}: {message}", file.display())
            }
            Repr::Check { spec, schema, problems } => {
                for problem in problems {
                    writeln!(f, "{problem}")?;
                }
                write!(f, "{spec} doesn't fit {}", schema.display())
            }
            Repr::MissingFact(missing) => missing.fmt(f),
            Repr::Needs(error) => error.fmt(f),
            Repr::Build(message) | Repr::Env(message) => f.write_str(message),
            Repr::Io { path, error } => write!(f, "{}: {error}", path.display()),
        }
    }
}

impl std::error::Error for Error {
    fn source(&self) -> Option<&(dyn std::error::Error + 'static)> {
        match &self.repr {
            Repr::Io { error, .. } => Some(error),
            _ => None,
        }
    }
}

impl From<MissingFact> for Error {
    fn from(missing: MissingFact) -> Error {
        Error { repr: Repr::MissingFact(missing) }
    }
}

impl From<NeedsError> for Error {
    fn from(error: NeedsError) -> Error {
        Error { repr: Repr::Needs(error) }
    }
}

/// The value of `var` in the process's environment, unless it is unset or empty.
fn env_var(var: &str) -> Option<String> {
    std::env::var(var).ok().filter(|v| !v.is_empty())
}

/// The directory named by `BOARDSPEC_DIR`, which must be absolute, or an error saying how to set it.
pub fn dir_from_env() -> Result<PathBuf, Error> {
    dir_from(env_var(DIR_VAR))
}

/// `dir_from_env`, given the variable's value (`None` when it is unset or empty).
fn dir_from(value: Option<String>) -> Result<PathBuf, Error> {
    let Some(value) = value else {
        return Err(Error::env(format!("{DIR_VAR} isn't set: point it at the directory of board specs")));
    };
    let dir = PathBuf::from(&value);
    if !dir.is_absolute() {
        return Err(Error::env(format!("{DIR_VAR} must be an absolute path, not \"{value}\"")));
    }
    Ok(dir)
}

/// Loads every `*.yaml` file directly in `dir`; a file that fails to load is an error in the result, not a failure.
pub fn load_dir(dir: impl AsRef<Path>) -> Result<Loaded, Error> {
    let dir = dir.as_ref();
    let io_error = |error| Error::io(dir, error);
    let mut files = Vec::new();
    for entry in std::fs::read_dir(dir).map_err(io_error)? {
        let path = entry.map_err(io_error)?.path();
        if path.extension().is_some_and(|e| e == EXTENSION) && path.is_file() {
            files.push(path);
        }
    }
    files.sort();
    let mut loaded = Loaded::default();
    for file in files {
        match Spec::load_file(&file) {
            Ok(spec) => loaded.specs.push(spec),
            Err(error) => loaded.errors.push(error),
        }
    }
    loaded.specs.sort_by(|a, b| a.name.cmp(&b.name));
    Ok(loaded)
}

impl Spec {
    /// Loads the spec `name` from `dir/name.yaml`, composed with the specs it names. `name` can be a building block's
    /// reference (`modules/bc15m`), which is then its name.
    pub fn load(dir: impl AsRef<Path>, name: &str) -> Result<Spec, Error> {
        let dir = dir.as_ref();
        let file = compose::file_of(dir, name);
        if !compose::is_reference(name) {
            return Err(Error::load(file, format!("invalid spec name \"{name}\"")));
        }
        if !file.exists() {
            return Err(Error::load(file, "no such spec"));
        }
        Spec::compose(dir, name, file)
    }

    /// Loads the spec in `file`, named after the file, resolving the specs it names from the file's folder. A building
    /// block in a subfolder resolves its references from its own folder this way: load it with `Spec::load` instead.
    pub fn load_file(file: impl AsRef<Path>) -> Result<Spec, Error> {
        let file = file.as_ref();
        let name = file.file_stem().and_then(|s| s.to_str()).unwrap_or_default();
        if !flatten::is_spec_name(name) {
            let stem = file.file_stem().unwrap_or_default().display();
            return Err(Error::load(file, format!("invalid spec name \"{stem}\"")));
        }
        Spec::compose(file.parent().unwrap_or(Path::new("")), name, file.to_path_buf())
    }

    /// The spec `name`, read from `file` and composed with what it names from `dir`.
    fn compose(dir: &Path, name: &str, file: PathBuf) -> Result<Spec, Error> {
        let composed = compose::compose(dir, name, &file).map_err(|message| Error::load(&file, message))?;
        Ok(Spec {
            name: name.to_string(),
            path: file,
            facts: composed.facts,
            origins: composed.origins,
            files: composed.files,
        })
    }

    /// For a `build.rs`: loads the spec named by `BOARDSPEC_BOARD` from the directory named by `BOARDSPEC_DIR`, and
    /// tells cargo to rerun when the variables or any of the spec's files change. Elsewhere, use
    /// `Spec::load(dir_from_env()?, name)`, which prints nothing.
    pub fn from_env() -> Result<Spec, Error> {
        Spec::from_env_into(&mut io::stdout(), env_var)
    }

    /// `from_env`, reading the variables with `var` and writing cargo's instructions to `cargo`.
    fn from_env_into(cargo: &mut impl Write, var: impl Fn(&str) -> Option<String>) -> Result<Spec, Error> {
        let stdout_error = |error| Error::io("<stdout>", error);
        for name in [BOARD_VAR, DIR_VAR] {
            writeln!(cargo, "cargo:rerun-if-env-changed={name}").map_err(stdout_error)?;
        }
        let Some(name) = var(BOARD_VAR) else {
            return Err(Error::env(format!(
                "{BOARD_VAR} isn't set: name the board's spec, as in `{BOARD_VAR}=acme_board cargo build`"
            )));
        };
        let spec = Spec::load(dir_from(var(DIR_VAR))?, &name)?;
        for file in &spec.files {
            writeln!(cargo, "cargo:rerun-if-changed={}", file.display()).map_err(stdout_error)?;
        }
        Ok(spec)
    }

    /// The spec's name: its file's name without `.yaml`, or a building block's reference (`modules/bc15m`).
    pub fn name(&self) -> &str {
        &self.name
    }

    /// The spec's own file.
    pub fn path(&self) -> &Path {
        &self.path
    }

    /// Every file the spec was read from: its own first, then its parent's files, then each include's, each once. A
    /// build that reads the spec should rerun when any of them changes.
    pub fn files(&self) -> &[PathBuf] {
        &self.files
    }

    /// The reference of the file whose value the spec has at `path`: its own name for its own facts, else the first
    /// include that gives it, else the parent's origin. `None` for a path the spec doesn't have.
    pub fn origin(&self, path: &str) -> Option<&str> {
        self.origins.get(path).map(String::as_str)
    }

    /// Every fact, as (path, text), sorted by path.
    pub fn facts(&self) -> impl Iterator<Item = (&str, &str)> {
        self.facts.iter().map(|(p, v)| (p.as_str(), v.as_str()))
    }

    /// The text of the fact at `path`, or what the spec has near there.
    pub fn get(&self, path: &str) -> Result<&str, MissingFact> {
        self.facts.get(path).map(String::as_str).ok_or_else(|| self.missing(path))
    }

    /// The text of the fact at `path`, if the spec has it.
    pub fn try_get(&self, path: &str) -> Option<&str> {
        self.facts.get(path).map(String::as_str)
    }

    /// Whether the spec has every fact of `needs`, with exactly that text.
    pub fn satisfies(&self, needs: &Needs) -> bool {
        needs.facts().all(|(path, value)| self.try_get(path) == Some(value))
    }

    /// The error for a missing `path`: nearby are the facts under it, or else those beside it.
    fn missing(&self, path: &str) -> MissingFact {
        let under = |prefix: &str| -> Vec<String> {
            let prefix = format!("{prefix}.");
            self.facts.keys().filter(|p| p.starts_with(&prefix)).cloned().collect()
        };
        let mut nearby = under(path);
        if nearby.is_empty()
            && let Some((parent, _)) = path.rsplit_once('.')
        {
            nearby = under(parent);
        }
        MissingFact { spec: self.name.clone(), path: path.to_string(), nearby }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// A temporary directory, removed when dropped.
    struct TempDir(PathBuf);

    impl TempDir {
        fn new(label: &str) -> TempDir {
            let dir = std::env::temp_dir().join(format!("boardspec-{label}-{}", std::process::id()));
            let _ = std::fs::remove_dir_all(&dir);
            std::fs::create_dir_all(&dir).unwrap();
            TempDir(dir)
        }
    }

    impl Drop for TempDir {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.0);
        }
    }

    fn widget5_1() -> Spec {
        Spec::load(concat!(env!("CARGO_MANIFEST_DIR"), "/tests/conformance/specs"), "widget5_1").unwrap()
    }

    #[test]
    fn missing_facts_name_what_is_nearby() {
        let spec = widget5_1();
        assert_eq!(spec.get("bmp.addr").unwrap(), "0x46");
        assert_eq!(
            spec.get("chip.family").unwrap_err().to_string(),
            "widget5_1 has no fact chip.family (nearby: chip.mfg, chip.model, chip.series)"
        );
        assert_eq!(
            spec.get("rust").unwrap_err().to_string(),
            "widget5_1 has no fact rust (nearby: rust.features, rust.target)"
        );
        assert_eq!(spec.get("epd.cs_pin").unwrap_err().to_string(), "widget5_1 has no fact epd.cs_pin");
    }

    #[test]
    fn missing_fact_accessors() {
        let missing = widget5_1().get("chip.family").unwrap_err();
        assert_eq!((missing.spec(), missing.path()), ("widget5_1", "chip.family"));
        assert_eq!(missing.nearby(), ["chip.mfg", "chip.model", "chip.series"]);
    }

    #[test]
    fn error_kinds() {
        let spec = widget5_1();
        let dir = concat!(env!("CARGO_MANIFEST_DIR"), "/tests/conformance/specs");
        let missing: Error = spec.get("nope").unwrap_err().into();
        let needs: Error = Needs::parse("nope").unwrap_err().into();
        let io = load_dir("/nonexistent/specs").unwrap_err();
        assert_eq!(Spec::load(dir, "widget9").unwrap_err().kind(), ErrorKind::Load);
        assert_eq!(missing.kind(), ErrorKind::MissingFact);
        assert_eq!(needs.kind(), ErrorKind::Needs);
        assert_eq!(Error::build("clash").kind(), ErrorKind::Build);
        assert_eq!(io.kind(), ErrorKind::Io);
        assert!(std::error::Error::source(&io).is_some());
        assert_eq!(Error::env("unset").kind(), ErrorKind::Env);
    }

    #[test]
    fn load_errors() {
        let dir = concat!(env!("CARGO_MANIFEST_DIR"), "/tests/conformance/specs");
        let error = Spec::load(dir, "widget9").unwrap_err().to_string();
        assert!(error.ends_with("specs/widget9.yaml: no such spec"), "{error}");
        let error = Spec::load(dir, "../specs/widget5_1").unwrap_err().to_string();
        assert!(error.ends_with("invalid spec name \"../specs/widget5_1\""), "{error}");
    }

    #[test]
    fn from_env_for_build_rs() {
        let dir = concat!(env!("CARGO_MANIFEST_DIR"), "/tests/conformance/specs");
        let vars = |board: &'static str, dir: &'static str| {
            move |var: &str| {
                Some(if var == BOARD_VAR { board } else { dir }).filter(|v| !v.is_empty()).map(String::from)
            }
        };
        let env_lines = "cargo:rerun-if-env-changed=BOARDSPEC_BOARD\ncargo:rerun-if-env-changed=BOARDSPEC_DIR\n";

        let mut cargo = Vec::new();
        let spec = Spec::from_env_into(&mut cargo, vars("widget6", dir)).unwrap();
        assert_eq!(spec.name(), "widget6");
        assert_eq!(
            String::from_utf8(cargo).unwrap(),
            format!("{env_lines}cargo:rerun-if-changed={}\n", spec.path().display())
        );

        for (board, dir, message) in [
            ("", dir, "BOARDSPEC_BOARD isn't set: name the board's spec"),
            ("widget6", "", "BOARDSPEC_DIR isn't set: point it at the directory of board specs"),
            ("widget6", "specs", "BOARDSPEC_DIR must be an absolute path, not \"specs\""),
            ("widget9", dir, "no such spec"),
        ] {
            let mut cargo = Vec::new();
            let error = Spec::from_env_into(&mut cargo, vars(board, dir)).unwrap_err();
            assert!(error.to_string().contains(message), "{error}");
            assert_eq!(String::from_utf8(cargo).unwrap(), env_lines, "the variables are watched even on an error");
        }
    }

    #[test]
    fn from_env_watches_every_file_of_a_composed_spec() {
        let dir = concat!(env!("CARGO_MANIFEST_DIR"), "/tests/conformance/composed");
        let var = |var: &str| Some(if var == BOARD_VAR { "motion1" } else { dir }.to_string());
        let mut cargo = Vec::new();
        let spec = Spec::from_env_into(&mut cargo, var).unwrap();
        assert_eq!(spec.files().len(), 6);
        let watched: Vec<String> = String::from_utf8(cargo)
            .unwrap()
            .lines()
            .filter_map(|line| line.strip_prefix("cargo:rerun-if-changed=").map(String::from))
            .collect();
        let files: Vec<String> = spec.files().iter().map(|f| f.display().to_string()).collect();
        assert_eq!(watched, files);
    }

    #[test]
    fn origins_and_files() {
        let dir = concat!(env!("CARGO_MANIFEST_DIR"), "/tests/conformance/composed");
        let spec = Spec::load(dir, "modules/bc15m").unwrap();
        assert_eq!(spec.name(), "modules/bc15m");
        assert_eq!(spec.origin("module.model"), Some("modules/bc15m"));
        assert_eq!(spec.origin("chip.model"), Some("chips/nrf54l15"));
        assert_eq!(spec.origin("chip"), None);
        assert_eq!(spec.files()[0], spec.path());
        // A plain spec is its own origin and its only file.
        let plain = widget5_1();
        assert_eq!(plain.files(), [plain.path()]);
        assert!(plain.facts().all(|(path, _)| plain.origin(path) == Some("widget5_1")));
    }

    #[test]
    fn dir_must_be_absolute() {
        assert_eq!(dir_from(Some("/path/to/specs".into())).unwrap(), Path::new("/path/to/specs"));
        for value in ["specs", "./specs", "~/specs"] {
            let error = dir_from(Some(value.into())).unwrap_err();
            assert_eq!(error.kind(), ErrorKind::Env);
            assert_eq!(error.to_string(), format!("BOARDSPEC_DIR must be an absolute path, not \"{value}\""));
        }
        let error = dir_from(None).unwrap_err();
        assert_eq!(error.to_string(), "BOARDSPEC_DIR isn't set: point it at the directory of board specs");
    }

    #[test]
    fn load_dir_keeps_going_past_bad_files() {
        let tmp = TempDir::new("dir");
        std::fs::write(tmp.0.join("b.yaml"), "chip:\n  model: x\n").unwrap();
        std::fs::write(tmp.0.join("a.yaml"), "chip:\n  model: [x]\n").unwrap();
        std::fs::write(tmp.0.join("notes.md"), "not a spec").unwrap();
        std::fs::create_dir(tmp.0.join("sub.yaml")).unwrap();
        let loaded = load_dir(&tmp.0).unwrap();
        assert_eq!(loaded.specs.iter().map(Spec::name).collect::<Vec<_>>(), ["b"]);
        assert_eq!(loaded.errors.len(), 1);
        assert!(loaded.errors[0].to_string().ends_with("a.yaml: chip.model: lists aren't allowed"));
        assert!(load_dir(tmp.0.join("nope")).is_err());
    }
}
