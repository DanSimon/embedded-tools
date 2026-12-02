//! Schemas: a project's declaration of the facts it reads from specs, in a file shaped like a spec whose values are
//! rules (`required`, `optional`, `if`, `only if`, `values`), and the check of a spec against one.

use std::collections::BTreeMap;
use std::fmt;
use std::path::{Path, PathBuf};

use crate::compose::{self, EXTENDS, INCLUDE};
use crate::flatten::is_path;
use crate::needs::{quote, split};
use crate::{Error, Spec};

/// The facts a project reads from a spec, by path, each with its rule. Facts it doesn't declare are ignored.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Schema {
    path: PathBuf,
    rules: BTreeMap<String, Rule>,
}

/// One fact's rule: `required|optional [if|only if CONDITION...] [values VALUE...]`.
#[derive(Clone, Debug, PartialEq, Eq)]
struct Rule {
    required: bool,
    /// The fact must be absent when the conditions don't hold.
    only: bool,
    conditions: Vec<Condition>,
    values: Option<Vec<String>>,
}

/// What a rule's condition asks of a spec.
#[derive(Clone, Debug, PartialEq, Eq)]
enum Condition {
    /// The spec has the fact, or facts under it (`button`).
    Has(String),
    /// The spec has the fact with this text (`led.model=gpio`).
    Is(String, String),
}

/// One way a spec doesn't fit a schema: the spec, the fact's path, and what is wrong with it.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Problem {
    spec: String,
    path: String,
    message: String,
}

impl Schema {
    /// Loads the schema in `file`.
    pub fn load(file: impl AsRef<Path>) -> Result<Schema, Error> {
        let file = file.as_ref();
        let rules = compose::read(file).map_err(|message| Error::schema(file, message))?;
        Schema::from_rules(file, rules)
    }

    /// The schema in `file`, from the rules' text by path.
    fn from_rules(file: &Path, texts: BTreeMap<String, String>) -> Result<Schema, Error> {
        let error = |path: &str, message: String| Error::schema(file, format!("{path}: {message}"));
        for key in [EXTENDS, INCLUDE] {
            let prefix = format!("{key}.");
            if texts.keys().any(|path| path == key || path.starts_with(&prefix)) {
                return Err(error(key, "a schema can't extend or include others".into()));
            }
        }
        let mut rules = BTreeMap::new();
        for (path, text) in texts {
            let rule = Rule::parse(&text).map_err(|message| error(&path, message))?;
            rules.insert(path, rule);
        }
        for (path, rule) in &rules {
            for condition in &rule.conditions {
                let name = condition.path();
                let prefix = format!("{name}.");
                if !rules.keys().any(|p| p == name || p.starts_with(&prefix)) {
                    return Err(error(path, format!("{name} isn't declared in the schema")));
                }
            }
        }
        Ok(Schema { path: file.to_path_buf(), rules })
    }

    /// The schema's file.
    pub fn path(&self) -> &Path {
        &self.path
    }

    /// Every way `spec` doesn't fit the schema, by path: a fact required and missing, one present where its `only if`
    /// doesn't hold, or a value that isn't one of its `values`. Empty when it fits.
    pub fn check(&self, spec: &Spec) -> Vec<Problem> {
        let mut problems = Vec::new();
        for (path, rule) in &self.rules {
            let holds = rule.conditions.iter().all(|c| c.holds(spec));
            let message = match spec.try_get(path) {
                None if rule.required && holds => match rule.conditions.as_slice() {
                    [] => "missing".to_string(),
                    conditions => format!("missing (required if {})", words(conditions)),
                },
                None => continue,
                Some(_) if rule.only && !holds => {
                    let why: Vec<String> =
                        rule.conditions.iter().filter(|c| !c.holds(spec)).map(|c| c.why_not(spec)).collect();
                    format!("not allowed (only if {}; {})", words(&rule.conditions), why.join(", "))
                }
                Some(value) => match &rule.values {
                    Some(values) if !values.iter().any(|v| v == value) => {
                        format!("{value} isn't one of {}", values.join(", "))
                    }
                    _ => continue,
                },
            };
            problems.push(Problem { spec: spec.name().to_string(), path: path.clone(), message });
        }
        problems
    }

    /// `Ok` when `spec` fits the schema, else an error listing every problem.
    pub fn fit(&self, spec: &Spec) -> Result<(), Error> {
        let problems = self.check(spec);
        if problems.is_empty() { Ok(()) } else { Err(Error::check(spec.name(), &self.path, problems)) }
    }
}

impl Rule {
    /// Parses a rule's text, split like a need.
    fn parse(text: &str) -> Result<Rule, String> {
        let words = split(text).map_err(|error| error.to_string())?;
        let mut words = words.iter().map(String::as_str);
        let required = match words.next() {
            Some("required") => true,
            Some("optional") => false,
            other => {
                return Err(format!("a rule starts with required or optional, not \"{}\"", other.unwrap_or_default()));
            }
        };
        let mut rule = Rule { required, only: false, conditions: Vec::new(), values: None };
        let mut next = words.next();
        if next == Some("only") {
            if words.next() != Some("if") {
                return Err("\"only\" must be followed by \"if\"".into());
            }
            rule.only = true;
            next = Some("if");
        }
        if next == Some("if") {
            if !rule.required && !rule.only {
                return Err("\"optional if\" says nothing: write \"required if\" or \"optional only if\"".into());
            }
            loop {
                next = words.next();
                match next {
                    None | Some("values") => break,
                    Some(word) => rule.conditions.push(Condition::parse(word)?),
                }
            }
            if rule.conditions.is_empty() {
                return Err("\"if\" names no condition".into());
            }
        }
        if next == Some("values") {
            let values: Vec<String> = words.by_ref().map(String::from).collect();
            if values.is_empty() {
                return Err("\"values\" names no value".into());
            }
            if values.iter().any(String::is_empty) {
                return Err("\"values\" has an empty value".into());
            }
            rule.values = Some(values);
            next = None;
        }
        match next {
            Some(word) => Err(format!("unexpected \"{word}\"")),
            None => Ok(rule),
        }
    }
}

impl Condition {
    /// Parses `PATH=VALUE` or `PATH`.
    fn parse(word: &str) -> Result<Condition, String> {
        let condition = match word.split_once('=') {
            Some((path, value)) if !value.is_empty() => Condition::Is(path.to_string(), value.to_string()),
            Some(_) => return Err(format!("condition \"{word}\" has an empty value")),
            None => Condition::Has(word.to_string()),
        };
        if !is_path(condition.path()) {
            return Err(format!("invalid condition \"{word}\""));
        }
        Ok(condition)
    }

    /// The path the condition looks at.
    fn path(&self) -> &str {
        match self {
            Condition::Has(path) | Condition::Is(path, _) => path,
        }
    }

    /// Whether `spec` meets the condition.
    fn holds(&self, spec: &Spec) -> bool {
        match self {
            Condition::Has(path) => {
                let prefix = format!("{path}.");
                spec.facts().any(|(p, _)| p == path || p.starts_with(&prefix))
            }
            Condition::Is(path, value) => spec.try_get(path) == Some(value),
        }
    }

    /// Why `spec` doesn't meet the condition: `led.model is ws2812`, or `no led.model`.
    fn why_not(&self, spec: &Spec) -> String {
        match (self, spec.try_get(self.path())) {
            (Condition::Is(path, _), Some(value)) => format!("{path} is {value}"),
            _ => format!("no {}", self.path()),
        }
    }
}

impl fmt::Display for Condition {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Condition::Has(path) => f.write_str(path),
            Condition::Is(path, value) => write!(f, "{path}={}", quote(value)),
        }
    }
}

/// The conditions as written in a rule, separated by spaces.
fn words(conditions: &[Condition]) -> String {
    conditions.iter().map(Condition::to_string).collect::<Vec<_>>().join(" ")
}

impl Problem {
    /// The spec's name.
    pub fn spec(&self) -> &str {
        &self.spec
    }

    /// The fact's path.
    pub fn path(&self) -> &str {
        &self.path
    }

    /// What is wrong with the fact: `missing (required if led.model=gpio)`, `ws2813 isn't one of ws2812, gpio`.
    pub fn message(&self) -> &str {
        &self.message
    }
}

impl fmt::Display for Problem {
    /// `spec: path: message`.
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{}: {}: {}", self.spec, self.path, self.message)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ErrorKind;
    use crate::flatten::flatten;

    /// The schema in `text`, as if read from `test.schema.yaml`.
    fn schema(text: &str) -> Result<Schema, Error> {
        Schema::from_rules(Path::new("test.schema.yaml"), flatten(text).unwrap())
    }

    /// A spec named `board` with the facts in `text`.
    fn spec(text: &str) -> Spec {
        let facts = flatten(text).unwrap();
        let origins = facts.keys().map(|p| (p.clone(), "board".to_string())).collect();
        Spec { name: "board".into(), path: "board.yaml".into(), facts, origins, files: vec!["board.yaml".into()] }
    }

    /// The problems of the spec in `facts` against the schema in `rules`, as lines.
    fn problems(rules: &str, facts: &str) -> Vec<String> {
        schema(rules).unwrap().check(&spec(facts)).iter().map(Problem::to_string).collect()
    }

    /// The load error of the schema in `text`, without the file.
    fn load_error(text: &str) -> String {
        let error = schema(text).unwrap_err();
        assert_eq!(error.kind(), ErrorKind::Schema);
        error.to_string().strip_prefix("test.schema.yaml: ").unwrap().to_string()
    }

    const BLINKY: &str = "\
rust:
  features: required values nrf52833 nrf52840
led:
  model: required values ws2812 gpio
  data_pin: required only if led.model=ws2812
  enable_pin: optional only if led.model=ws2812
  pin: required only if led.model=gpio
  active: required only if led.model=gpio values high low
board:
  description: optional
";

    #[test]
    fn parses_every_form() {
        let rules = schema(
            "a:\n  b: required\n  c: optional\n  d: required if a.b=x 'a.c=y z'\n  e: optional only if a values p 'q r'\n  f: required only if a.b=x values s\n",
        )
        .unwrap()
        .rules;
        let is = |p: &str, v: &str| Condition::Is(p.into(), v.into());
        let rule = |required, only, conditions, values: Option<&[&str]>| Rule {
            required,
            only,
            conditions,
            values: values.map(|v| v.iter().map(|s| s.to_string()).collect()),
        };
        assert_eq!(rules["a.b"], rule(true, false, vec![], None));
        assert_eq!(rules["a.c"], rule(false, false, vec![], None));
        assert_eq!(rules["a.d"], rule(true, false, vec![is("a.b", "x"), is("a.c", "y z")], None));
        assert_eq!(rules["a.e"], rule(false, true, vec![Condition::Has("a".into())], Some(&["p", "q r"])));
        assert_eq!(rules["a.f"], rule(true, true, vec![is("a.b", "x")], Some(&["s"])));
    }

    #[test]
    fn refuses_bad_rules() {
        for (text, message) in [
            ("a: maybe", "a: a rule starts with required or optional, not \"maybe\""),
            ("a: \"''\"", "a: a rule starts with required or optional, not \"\""),
            ("a: optional if a", "a: \"optional if\" says nothing: write \"required if\" or \"optional only if\""),
            ("a: required only a", "a: \"only\" must be followed by \"if\""),
            ("a: required if", "a: \"if\" names no condition"),
            ("a: required if values x", "a: \"if\" names no condition"),
            ("a: required values", "a: \"values\" names no value"),
            ("a: required values x ''", "a: \"values\" has an empty value"),
            ("a: required sometimes", "a: unexpected \"sometimes\""),
            (
                "a: required values x\nb: optional if a values y",
                "b: \"optional if\" says nothing: write \"required if\" or \"optional only if\"",
            ),
            ("a: required if 'b c'", "a: invalid condition \"b c\""),
            ("a: required if b=", "a: condition \"b=\" has an empty value"),
            ("a: required if 'a=x", "a: unbalanced quotes in \"required if 'a=x\""),
            ("a: required if led.model=x", "a: led.model isn't declared in the schema"),
            ("a: required if le\nled:\n  model: optional", "a: le isn't declared in the schema"),
            ("extends: required", "extends: a schema can't extend or include others"),
            ("include:\n  x: required", "include: a schema can't extend or include others"),
        ] {
            assert_eq!(load_error(text), message, "{text}");
        }
        // A condition may name a group of declared facts, and `board.extends` is an ordinary fact.
        assert!(schema("a: required if led\nled:\n  model: optional\nboard:\n  extends: optional").is_ok());
    }

    #[test]
    fn a_spec_that_fits_has_no_problems() {
        let gpio = "rust:\n  features: nrf52840\nled:\n  model: gpio\n  pin: P0_15\n  active: low\nother:\n  fact: x\n";
        assert_eq!(problems(BLINKY, gpio), Vec::<String>::new());
        let ws2812 = "rust:\n  features: nrf52833\nled:\n  model: ws2812\n  data_pin: P0_09\n";
        assert_eq!(problems(BLINKY, ws2812), Vec::<String>::new());
    }

    #[test]
    fn every_problem_is_reported() {
        let odd = "led:\n  model: ws2813\n  pin: P0_15\n  active: dim\n";
        assert_eq!(
            problems(BLINKY, odd),
            [
                "board: led.active: not allowed (only if led.model=gpio; led.model is ws2813)",
                "board: led.model: ws2813 isn't one of ws2812, gpio",
                "board: led.pin: not allowed (only if led.model=gpio; led.model is ws2813)",
                "board: rust.features: missing",
            ]
        );
        let gpio = "rust:\n  features: nrf52840\nled:\n  model: gpio\n  data_pin: P0_09\n  active: dim\n";
        assert_eq!(
            problems(BLINKY, gpio),
            [
                "board: led.active: dim isn't one of high, low",
                "board: led.data_pin: not allowed (only if led.model=ws2812; led.model is gpio)",
                "board: led.pin: missing (required if led.model=gpio)",
            ]
        );
    }

    #[test]
    fn plain_if_scopes_a_requirement_and_never_forbids() {
        let rules = "button:\n  pin: required if button\n  pull: required if button values Up Down\nled:\n  model: optional\n  kind: optional\n  pin: required if led.model=gpio 'led.kind=a b'\n";
        assert_eq!(problems(rules, "led:\n  pin: P0_01\n"), Vec::<String>::new());
        assert_eq!(
            problems(rules, "button:\n  active: low\nled:\n  model: gpio\n  kind: a b\n"),
            [
                "board: button.pin: missing (required if button)",
                "board: button.pull: missing (required if button)",
                "board: led.pin: missing (required if led.model=gpio led.kind='a b')",
            ]
        );
        let only = "led:\n  model: optional\n  pin: optional only if led led.model=gpio\n";
        assert_eq!(problems(only, "other:\n  x: y\n"), Vec::<String>::new(), "absent and not required is fine");
        assert_eq!(
            problems(only, "led:\n  pin: P0_01\n"),
            ["board: led.pin: not allowed (only if led led.model=gpio; no led.model)"]
        );
    }

    #[test]
    fn problem_accessors_and_fit() {
        let schema = schema(BLINKY).unwrap();
        let spec = spec("rust:\n  features: nrf52840\nled:\n  model: gpio\n  pin: P0_15\n");
        let problems = schema.check(&spec);
        assert_eq!((problems[0].spec(), problems[0].path()), ("board", "led.active"));
        assert_eq!(problems[0].message(), "missing (required if led.model=gpio)");
        let error = schema.fit(&spec).unwrap_err();
        assert_eq!(error.kind(), ErrorKind::Check);
        assert_eq!(error.problems(), problems);
        assert_eq!(
            error.to_string(),
            "board: led.active: missing (required if led.model=gpio)\nboard doesn't fit test.schema.yaml"
        );
        assert_eq!(schema.path(), Path::new("test.schema.yaml"));
    }

    #[test]
    fn load_reads_the_file() {
        let error = Schema::load("/nonexistent/x.schema.yaml").unwrap_err();
        assert_eq!(error.kind(), ErrorKind::Schema);
        assert!(error.to_string().starts_with("/nonexistent/x.schema.yaml: can't read it: "), "{error}");
    }
}
