//! Reads a spec's YAML text into its facts: the text is checked line by line first, then read from the parser's event
//! stream rather than a loaded tree, so every value stays the text written in the file and every construct the format
//! forbids is seen before anything resolves it.

use std::collections::{BTreeMap, HashSet};

use saphyr_parser::{Event, Parser, ScalarStyle, ScanError, Span, StrInput};

/// The text of a value that counts as empty or null.
const NULL_TEXTS: [&str; 5] = ["", "~", "null", "Null", "NULL"];

/// Whether `key` is a valid key: letters, digits, `_` and `-`.
pub(crate) fn is_key(key: &str) -> bool {
    !key.is_empty() && key.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-')
}

/// Whether `path` is a valid path: keys joined by dots.
pub(crate) fn is_path(path: &str) -> bool {
    path.split('.').all(is_key)
}

/// Whether `name` is a valid spec name: letters, digits and `_.+-`.
pub(crate) fn is_spec_name(name: &str) -> bool {
    !name.is_empty() && name.bytes().all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'.' | b'+' | b'-'))
}

/// How deep mappings can nest; the top level is the first.
const MAX_DEPTH: usize = 64;

/// Whether the text can't have `c` anywhere, once the byte order mark at its start and the line endings are gone.
fn is_forbidden(c: char) -> bool {
    matches!(c, '\0'..='\x1f' | '\x7f'..='\u{9f}' | '\u{2028}' | '\u{2029}' | '\u{feff}' | '\u{fffe}' | '\u{ffff}')
}

/// `text` without its byte order mark, once every line passes the checks made before parsing: no forbidden
/// characters, no directives and no document end markers. The first problem, in file order, is the error.
fn checked_text(text: &str) -> Result<&str, String> {
    let text = text.strip_prefix('\u{feff}').unwrap_or(text);
    let lines: Vec<&str> = text.split('\n').collect();
    for (index, line) in lines.iter().enumerate() {
        let number = index + 1;
        let line = if number < lines.len() { line.strip_suffix('\r').unwrap_or(line) } else { line };
        if let Some((column, c)) = line.chars().enumerate().find(|&(_, c)| is_forbidden(c)) {
            let at = format!("line {number}, column {}", column + 1);
            if c == '\t' {
                return Err(format!("{at}: tabs aren't allowed"));
            }
            return Err(format!("{at}: character U+{:04X} isn't allowed", u32::from(c)));
        }
        if line.starts_with('%') {
            return Err(format!("line {number}: directives aren't allowed"));
        }
        if line == "..." || line.starts_with("... ") {
            return Err(format!("line {number}: document end markers aren't allowed"));
        }
    }
    Ok(text)
}

/// Reads `text` into its facts, by path, or fails with `"PATH: problem"` (just the problem at the top level).
pub(crate) fn flatten(text: &str) -> Result<BTreeMap<String, String>, String> {
    let mut reader = Reader { parser: Parser::new_from_str(checked_text(text)?), facts: BTreeMap::new() };
    reader.document()?;
    Ok(reader.facts)
}

/// The parser, and the facts read so far.
struct Reader<'a> {
    parser: Parser<'a, StrInput<'a>>,
    facts: BTreeMap<String, String>,
}

/// `message`, prefixed by `path` unless it is the top level.
fn at(path: &str, message: &str) -> String {
    if path.is_empty() { message.to_string() } else { format!("{path}: {message}") }
}

/// `parent.key`, or `key` at the top level.
fn join(parent: &str, key: &str) -> String {
    if parent.is_empty() { key.to_string() } else { format!("{parent}.{key}") }
}

/// Fails if a node at `path` has an anchor or a tag, is written in a way the format forbids (a block scalar, a
/// scalar that spans lines, a flow mapping), or is a mapping at `depth` deeper than the limit.
fn check_node(path: &str, event: &Event, span: Span, depth: usize) -> Result<(), String> {
    let (anchor, tag) = match event {
        Event::Scalar(_, _, anchor, tag) | Event::MappingStart(anchor, tag) | Event::SequenceStart(anchor, tag) => {
            (*anchor, tag)
        }
        _ => return Ok(()),
    };
    if anchor != 0 {
        return Err(at(path, "anchors and aliases aren't allowed"));
    }
    if tag.is_some() {
        return Err(at(path, "tags aren't allowed"));
    }
    match event {
        Event::Scalar(_, style, _, _) => {
            if matches!(style, ScalarStyle::Literal | ScalarStyle::Folded) {
                return Err(at(path, "block scalars aren't allowed"));
            }
            if span.start.line() != span.end.line() {
                return Err(at(path, "values that span lines aren't allowed"));
            }
        }
        Event::MappingStart(..) => {
            // A block mapping's start is an empty span; a flow mapping's is its `{`.
            if !span.is_empty() {
                return Err(at(path, "flow mappings aren't allowed"));
            }
            if depth > MAX_DEPTH {
                return Err(at(path, &format!("mappings nested more than {MAX_DEPTH} deep aren't allowed")));
            }
        }
        _ => {}
    }
    Ok(())
}

impl<'a> Reader<'a> {
    /// The next event and where it is, or the parser's error, with where it happened. An alias to an anchor that
    /// isn't defined is rejected as any alias is, naming `path`, the path of the node the event would be.
    fn next(&mut self, path: &str) -> Result<(Event<'a>, Span), String> {
        match self.parser.next_event() {
            Some(Ok(next)) => Ok(next),
            Some(Err(error)) if error.info() == "while parsing node, found unknown anchor" => {
                Err(at(path, "anchors and aliases aren't allowed"))
            }
            Some(Err(error)) => Err(scan_error(&error)),
            None => Ok((Event::StreamEnd, Span::default())),
        }
    }

    /// The whole stream: one document whose top level is a mapping.
    fn document(&mut self) -> Result<(), String> {
        let (mut event, _) = self.next("")?;
        if matches!(event, Event::StreamStart) {
            (event, _) = self.next("")?;
        }
        if !matches!(event, Event::DocumentStart(_)) {
            return Err("the top level must be a mapping".into());
        }
        let (event, span) = self.next("")?;
        if matches!(event, Event::Alias(_)) {
            return Err("anchors and aliases aren't allowed".into());
        }
        check_node("", &event, span, 1)?;
        if !matches!(event, Event::MappingStart(..)) {
            return Err("the top level must be a mapping".into());
        }
        self.mapping("", 1)?;
        loop {
            match self.next("")?.0 {
                Event::DocumentEnd => {}
                Event::StreamEnd => return Ok(()),
                Event::DocumentStart(_) => return Err("several documents aren't allowed".into()),
                _ => return Err("the top level must be a mapping".into()),
            }
        }
    }

    /// The entries of a mapping at `path`, `depth` deep, after its start, up to and including its end.
    fn mapping(&mut self, path: &str, depth: usize) -> Result<(), String> {
        let mut keys = HashSet::new();
        loop {
            let (event, span) = self.next(path)?;
            if matches!(event, Event::MappingEnd) {
                return Ok(());
            }
            if matches!(event, Event::Alias(_)) {
                return Err(at(path, "anchors and aliases aren't allowed"));
            }
            check_node(path, &event, span, depth + 1)?;
            let Event::Scalar(key, ..) = event else {
                return Err(at(path, "a key must be text"));
            };
            if key == "<<" {
                return Err(at(path, "merge keys aren't allowed"));
            }
            if !is_key(&key) {
                return Err(at(path, &format!("invalid key \"{key}\"")));
            }
            let full = join(path, &key);
            if !keys.insert(key) {
                return Err(at(&full, "duplicate key"));
            }
            self.value(&full, depth + 1)?;
        }
    }

    /// The value at `path`, `depth` deep if it is a mapping: a fact, or a mapping of more.
    fn value(&mut self, path: &str, depth: usize) -> Result<(), String> {
        let (event, span) = self.next(path)?;
        if matches!(event, Event::Alias(_)) {
            return Err(at(path, "anchors and aliases aren't allowed"));
        }
        check_node(path, &event, span, depth)?;
        match event {
            Event::Scalar(text, ..) => {
                if NULL_TEXTS.contains(&text.as_ref()) {
                    return Err(at(path, "empty or null value"));
                }
                self.facts.insert(path.to_string(), text.into_owned());
                Ok(())
            }
            Event::SequenceStart(..) => Err(at(path, "lists aren't allowed")),
            Event::MappingStart(..) => self.mapping(path, depth),
            _ => Err(at(path, "a value must be text or a mapping")),
        }
    }
}

/// The parser's error, with where it happened.
fn scan_error(error: &ScanError) -> String {
    let mark = error.marker();
    format!("invalid YAML at line {}, column {}: {}", mark.line(), mark.col() + 1, error.info())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn keys_paths_and_names() {
        assert!(is_key("upper-Case_key"));
        assert!(!is_key("a.b"));
        assert!(!is_key(""));
        assert!(is_path("a.b-c.d_e"));
        assert!(!is_path("a..b"));
        assert!(!is_path(""));
        assert!(is_spec_name("widget6b+rev.2"));
        assert!(!is_spec_name("bad@name"));
    }

    #[test]
    fn errors() {
        assert_eq!(flatten("{}").unwrap_err(), "flow mappings aren't allowed");
        assert_eq!(flatten("a: \"null\"").unwrap_err(), "a: empty or null value");
        assert_eq!(flatten("a:\n  b: ''").unwrap_err(), "a.b: empty or null value");
        assert_eq!(flatten("a: {b: c}").unwrap_err(), "a: flow mappings aren't allowed");
        assert_eq!(flatten("? [x]\n: y").unwrap_err(), "a key must be text");
        assert_eq!(flatten("a:\n  !!str b: c").unwrap_err(), "a: tags aren't allowed");
        assert_eq!(flatten("a: *x").unwrap_err(), "a: anchors and aliases aren't allowed");
        assert_eq!(flatten("!!map\na: b").unwrap_err(), "tags aren't allowed");
        assert_eq!(flatten("a: b\n...\n").unwrap_err(), "line 2: document end markers aren't allowed");
        assert_eq!(flatten("a: |\n  b\n").unwrap_err(), "a: block scalars aren't allowed");
        assert_eq!(flatten("a: b\n  c\n").unwrap_err(), "a: values that span lines aren't allowed");
        assert!(flatten("a: \"b\nc\": d").unwrap_err().starts_with("invalid YAML at line "));
    }

    #[test]
    fn text_checks() {
        assert_eq!(flatten("\u{feff}a: b").unwrap()["a"], "b");
        assert_eq!(flatten("a: b\r\nc: d\r\n").unwrap()["c"], "d");
        assert_eq!(flatten("a: é\u{7}").unwrap_err(), "line 1, column 5: character U+0007 isn't allowed");
        assert_eq!(flatten("a: b\r").unwrap_err(), "line 1, column 5: character U+000D isn't allowed");
        assert_eq!(flatten("a: b\n\tc: d").unwrap_err(), "line 2, column 1: tabs aren't allowed");
        assert_eq!(flatten("%YAML 1.2\n---\na: b").unwrap_err(), "line 1: directives aren't allowed");
    }

    /// A spec whose mappings nest `levels` deep, the top level included, with one fact in the deepest.
    fn nested(levels: usize) -> String {
        let mut text: String = (0..levels - 1).map(|i| format!("{}k{}:\n", "  ".repeat(i), i + 1)).collect();
        text.push_str(&format!("{}x: y\n", "  ".repeat(levels - 1)));
        text
    }

    #[test]
    fn nesting_depth() {
        let path: Vec<String> = (1..64).map(|i| format!("k{i}")).collect();
        let facts = flatten(&nested(64)).unwrap();
        assert_eq!(facts.keys().collect::<Vec<_>>(), [&format!("{}.x", path.join("."))]);
        let held_by: Vec<String> = (1..65).map(|i| format!("k{i}")).collect();
        for levels in [65, 5000] {
            assert_eq!(
                flatten(&nested(levels)).unwrap_err(),
                format!("{}: mappings nested more than 64 deep aren't allowed", held_by.join("."))
            );
        }
    }
}
