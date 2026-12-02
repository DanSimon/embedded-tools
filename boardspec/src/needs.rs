//! Needs: the `PATH=VALUE` facts a spec must have, written as one shell-like line.

use std::fmt;

use crate::flatten::is_path;

/// Facts a spec must all have, each an exact path and text, in the order given.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Needs {
    facts: Vec<(String, String)>,
}

/// What is wrong with a need's text; `Display` says what.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct NeedsError(String);

impl fmt::Display for NeedsError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.0)
    }
}

impl std::error::Error for NeedsError {}

impl Needs {
    /// Parses `PATH=VALUE` items split like a shell command line (`'...'`, `"..."` and `\` quote; `#` is plain).
    pub fn parse(text: &str) -> Result<Needs, NeedsError> {
        Needs::from_items(split(text)?)
    }

    /// Builds a need from `PATH=VALUE` items, one per string. The first bad item, in order, is the error.
    pub fn from_items<I: IntoIterator<Item = S>, S: AsRef<str>>(items: I) -> Result<Needs, NeedsError> {
        Needs::build(items.into_iter().map(|item| {
            let item = item.as_ref();
            item.split_once('=')
                .map(|(path, value)| (path.to_string(), value.to_string()))
                .ok_or_else(|| NeedsError(format!("\"{item}\" isn't PATH=VALUE")))
        }))
    }

    /// Builds a need from paths and values. The first bad pair, in order, is the error.
    pub fn from_pairs<I, P, V>(pairs: I) -> Result<Needs, NeedsError>
    where
        I: IntoIterator<Item = (P, V)>,
        P: AsRef<str>,
        V: AsRef<str>,
    {
        Needs::build(pairs.into_iter().map(|(path, value)| Ok((path.as_ref().to_string(), value.as_ref().to_string()))))
    }

    /// Builds a need from facts, checking each as it comes: the first error, in order, is the result.
    fn build(facts: impl Iterator<Item = Result<(String, String), NeedsError>>) -> Result<Needs, NeedsError> {
        let mut checked: Vec<(String, String)> = Vec::new();
        for fact in facts {
            let (path, value) = fact?;
            if !is_path(&path) {
                return Err(NeedsError(format!("invalid path \"{path}\"")));
            }
            if value.is_empty() {
                return Err(NeedsError(format!("{path} has an empty value")));
            }
            if checked.iter().any(|(p, _)| *p == path) {
                return Err(NeedsError(format!("{path} is given twice")));
            }
            checked.push((path, value));
        }
        if checked.is_empty() {
            return Err(NeedsError("a need names no facts".into()));
        }
        Ok(Needs { facts: checked })
    }

    /// The facts, as (path, text), in the order given.
    pub fn facts(&self) -> impl Iterator<Item = (&str, &str)> {
        self.facts.iter().map(|(p, v)| (p.as_str(), v.as_str()))
    }
}

impl fmt::Display for Needs {
    /// The need as one line that parses back to it.
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        for (i, (path, value)) in self.facts.iter().enumerate() {
            if i > 0 {
                f.write_str(" ")?;
            }
            write!(f, "{path}={}", quote(value))?;
        }
        Ok(())
    }
}

/// `value`, single-quoted if it has anything a split would change.
pub(crate) fn quote(value: &str) -> String {
    let plain = value.bytes().all(|b| b.is_ascii_alphanumeric() || b"_.,:/+-=@%^".contains(&b));
    if plain { value.to_string() } else { format!("'{}'", value.replace('\'', r#"'"'"'"#)) }
}

/// Splits `text` into items as Python's `shlex.split` does: space, tab, CR and LF separate; `'...'` is literal;
/// `"..."` takes `\"` and `\\` as escapes; outside quotes `\x` is `x`.
pub(crate) fn split(text: &str) -> Result<Vec<String>, NeedsError> {
    let unbalanced = || NeedsError(format!("unbalanced quotes in \"{text}\""));
    let mut items = Vec::new();
    let mut word: Option<String> = None;
    let mut chars = text.chars();
    while let Some(c) = chars.next() {
        match c {
            ' ' | '\t' | '\r' | '\n' => items.extend(word.take()),
            '\'' => {
                let w = word.get_or_insert_with(String::new);
                loop {
                    match chars.next() {
                        Some('\'') => break,
                        Some(c) => w.push(c),
                        None => return Err(unbalanced()),
                    }
                }
            }
            '"' => {
                let w = word.get_or_insert_with(String::new);
                loop {
                    match chars.next() {
                        Some('"') => break,
                        Some('\\') => match chars.next() {
                            Some(c @ ('"' | '\\')) => w.push(c),
                            Some(c) => {
                                w.push('\\');
                                w.push(c);
                            }
                            None => return Err(unbalanced()),
                        },
                        Some(c) => w.push(c),
                        None => return Err(unbalanced()),
                    }
                }
            }
            '\\' => match chars.next() {
                Some(c) => word.get_or_insert_with(String::new).push(c),
                None => return Err(unbalanced()),
            },
            c => word.get_or_insert_with(String::new).push(c),
        }
    }
    items.extend(word);
    Ok(items)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn splits_like_shlex() {
        assert_eq!(
            split(r#" a=1  'b=x y' "c=\"q\" \n" d=\ e #f "" "#).unwrap(),
            ["a=1", "b=x y", "c=\"q\" \\n", "d= e", "#f", ""]
        );
        assert_eq!(split("a=x'y'\"z\"").unwrap(), ["a=xyz"]);
        assert!(split("a='x").is_err());
        assert!(split("a=\"x").is_err());
        assert!(split("a=x\\").is_err());
    }

    #[test]
    fn displays_so_it_parses_back() {
        let needs = Needs::from_pairs([("a", "x y"), ("b", "it's"), ("c", "0x46")]).unwrap();
        assert_eq!(needs.to_string(), r#"a='x y' b='it'"'"'s' c=0x46"#);
        assert_eq!(Needs::parse(&needs.to_string()).unwrap(), needs);
    }

    #[test]
    fn pairs_are_checked() {
        assert_eq!(Needs::from_pairs([("a", "")]).unwrap_err().to_string(), "a has an empty value");
        assert_eq!(Needs::from_pairs(Vec::<(&str, &str)>::new()).unwrap_err().to_string(), "a need names no facts");
        assert_eq!(Needs::from_pairs([("a b", "1")]).unwrap_err().to_string(), "invalid path \"a b\"");
    }
}
