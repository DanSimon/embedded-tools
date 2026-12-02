//! The `boardspec` command: prints a spec's facts, lists the specs that have given facts, and checks specs against a
//! schema, reading the specs in `--dir` or `$BOARDSPEC_DIR`.

use std::io::{self, Write};
use std::path::PathBuf;
use std::process::ExitCode;

use boardspec::{MissingFact, Needs, NeedsError, Schema, Spec};
use clap::{Parser, Subcommand};

/// What stops a command: a spec or need error, or failing to write to stdout.
#[derive(Debug)]
enum Error {
    Spec(boardspec::Error),
    Io { path: PathBuf, error: io::Error },
}

impl std::fmt::Display for Error {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Error::Spec(error) => error.fmt(f),
            Error::Io { path, error } => write!(f, "{}: {error}", path.display()),
        }
    }
}

impl From<boardspec::Error> for Error {
    fn from(error: boardspec::Error) -> Error {
        Error::Spec(error)
    }
}

impl From<MissingFact> for Error {
    fn from(missing: MissingFact) -> Error {
        Error::Spec(missing.into())
    }
}

impl From<NeedsError> for Error {
    fn from(error: NeedsError) -> Error {
        Error::Spec(error.into())
    }
}

/// Reads board specs: YAML files of facts about kinds of boards.
#[derive(Parser)]
#[command(name = "boardspec", version)]
struct Cli {
    /// The directory of specs [default: $BOARDSPEC_DIR].
    #[arg(long, global = true, value_name = "DIR")]
    dir: Option<PathBuf>,

    #[command(subcommand)]
    command: Command,
}

/// The subcommands.
#[derive(Subcommand)]
enum Command {
    /// Print the values of the keys, in order, on one line.
    Get {
        /// What to put between the values.
        #[arg(long, default_value = " ", value_name = "SEP")]
        sep: String,
        /// The spec's name, or a building block's reference (`modules/bc15m`).
        board: String,
        /// Dotted paths of facts.
        #[arg(required = true, value_name = "KEY")]
        keys: Vec<String>,
    },
    /// Print every fact, as path=value, sorted.
    Show {
        /// After each fact, the spec it came from, as `path=value  (spec)`.
        #[arg(long)]
        origin: bool,
        /// The spec's name, or a building block's reference (`modules/bc15m`).
        board: String,
    },
    /// List the specs that have all the facts, one per line; exits 1 when none does.
    Match {
        /// PATH=VALUE facts; none lists every spec.
        #[arg(value_name = "FACT")]
        facts: Vec<String>,
    },
    /// Check specs against a schema: one line per problem, then a summary; exits 1 on any problem.
    Check {
        /// The schema file.
        #[arg(long, required = true, value_name = "FILE")]
        schema: PathBuf,
        /// Specs' names or building blocks' references; none checks every spec in the directory.
        #[arg(value_name = "BOARD")]
        boards: Vec<String>,
    },
}

/// Runs the command; `Ok(false)` means it ran but found nothing (a `match` with no match).
fn run(cli: Cli) -> Result<bool, Error> {
    let dir = match cli.dir {
        Some(dir) => dir,
        None => boardspec::dir_from_env()?,
    };
    match cli.command {
        Command::Get { sep, board, keys } => {
            let spec = Spec::load(&dir, &board)?;
            let values = keys.iter().map(|key| spec.get(key)).collect::<Result<Vec<_>, _>>()?;
            print(&format!("{}\n", values.join(&sep)))?;
        }
        Command::Show { origin, board } => {
            let spec = Spec::load(&dir, &board)?;
            let text: String = spec
                .facts()
                .map(|(path, value)| match spec.origin(path).filter(|_| origin) {
                    Some(from) => format!("{path}={value}  ({from})\n"),
                    None => format!("{path}={value}\n"),
                })
                .collect();
            print(&text)?;
        }
        Command::Match { facts } => {
            let needs = if facts.is_empty() { None } else { Some(Needs::from_items(&facts)?) };
            let loaded = boardspec::load_dir(&dir)?;
            for error in &loaded.errors {
                eprintln!("boardspec: {error}");
            }
            let names: String = loaded
                .specs
                .iter()
                .filter(|spec| needs.as_ref().is_none_or(|needs| spec.satisfies(needs)))
                .map(|spec| format!("{}\n", spec.name()))
                .collect();
            if names.is_empty() {
                match needs {
                    Some(needs) => eprintln!("boardspec: no spec in {} has all of {needs}", dir.display()),
                    None => eprintln!("boardspec: no specs in {}", dir.display()),
                }
                return Ok(false);
            }
            print(&names)?;
        }
        Command::Check { schema: file, boards } => {
            let schema = Schema::load(&file)?;
            let loads: Vec<Result<Spec, boardspec::Error>> = if boards.is_empty() {
                let loaded = boardspec::load_dir(&dir)?;
                loaded.errors.into_iter().map(Err).chain(loaded.specs.into_iter().map(Ok)).collect()
            } else {
                boards.iter().map(|board| Spec::load(&dir, board)).collect()
            };
            if loads.is_empty() {
                eprintln!("boardspec: no specs in {}", dir.display());
                return Ok(false);
            }
            let mut text = String::new();
            let mut failed = 0;
            for load in &loads {
                let lines: Vec<String> = match load {
                    Ok(spec) => schema.check(spec).iter().map(ToString::to_string).collect(),
                    Err(error) => vec![error.to_string()],
                };
                if !lines.is_empty() {
                    failed += 1;
                }
                for line in lines {
                    text.push_str(&line);
                    text.push('\n');
                }
            }
            text.push_str(&summary(failed, loads.len(), &file));
            print(&text)?;
            return Ok(failed == 0);
        }
    }
    Ok(true)
}

/// The last line of a check: how many of the specs don't fit the schema in `file`.
fn summary(failed: usize, total: usize, file: &std::path::Path) -> String {
    let file = file.display();
    let specs = if total == 1 { "spec" } else { "specs" };
    match failed {
        0 if total == 1 => format!("1 spec fits {file}\n"),
        0 => format!("{total} specs fit {file}\n"),
        1 => format!("1 of {total} {specs} doesn't fit {file}\n"),
        _ => format!("{failed} of {total} {specs} don't fit {file}\n"),
    }
}

/// Writes `text` to stdout; a reader that stopped early (`| head`) isn't an error.
fn print(text: &str) -> Result<(), Error> {
    let mut stdout = io::stdout().lock();
    match stdout.write_all(text.as_bytes()).and_then(|()| stdout.flush()) {
        Err(error) if error.kind() != io::ErrorKind::BrokenPipe => Err(Error::Io { path: "<stdout>".into(), error }),
        _ => Ok(()),
    }
}

fn main() -> ExitCode {
    match run(Cli::parse()) {
        Ok(true) => ExitCode::SUCCESS,
        Ok(false) => ExitCode::FAILURE,
        Err(error) => {
            eprintln!("boardspec: {error}");
            ExitCode::FAILURE
        }
    }
}
