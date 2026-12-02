//! Macros that put a board spec's facts into Rust code as tokens. They read the `SPEC_*` variables that
//! `boardspec::build::emit` sets in the `build.rs` of the crate that calls them, one per fact, so they work only in
//! that crate.
//!
//! - `spec!(led.data_pin)` → `P0_09`; pieces are joined first: `spec!("Reg0Voltage::_", power.reg0_voltage)`.
//! - `spec_field!(p, led.data_pin)` → `p.P0_09`, a field no macro call can name.
//! - `spec_tokens! { … #(path) … }` → the tokens, each `#(…)` replaced as `spec!` would expand it: for positions no
//!   macro call can take, such as the interrupt names of a `bind_interrupts!`.

use proc_macro::{Delimiter, Group, Punct, Spacing, TokenStream, TokenTree};

/// Expands to a fact's value as tokens: `spec!(led.data_pin)` is `P0_09`. Several comma-separated pieces, each a
/// fact's path or a string literal, are joined before they become tokens: `spec!("Volts::_", power.reg0_voltage)` is
/// `Volts::_3V3`, since a macro can't stand in a path (`Volts::spec!(..)`).
#[proc_macro]
pub fn spec(input: TokenStream) -> TokenStream {
    expand(input).unwrap_or_else(|message| compile_error(&message))
}

/// Expands to a field of an expression, named by a fact's value: `spec_field!(p, led.data_pin)` is `p.P0_09`, a place
/// expression, so it can be moved out of or borrowed. A macro can't stand where a field's name does
/// (`p.spec!(led.data_pin)`).
#[proc_macro]
pub fn spec_field(input: TokenStream) -> TokenStream {
    let mut pieces = split_commas(input);
    if pieces.len() != 2 {
        return compile_error("spec_field! takes an expression and a fact's path: spec_field!(p, led.data_pin)");
    }
    let path = pieces.pop().expect("two pieces");
    // The expression's own tokens, so its names still resolve where they were written.
    let mut tokens = pieces.pop().expect("two pieces");
    match expand(path) {
        Ok(field) => {
            tokens.extend([TokenTree::Punct(Punct::new('.', Spacing::Alone))]);
            tokens.extend(field);
            tokens
        }
        Err(message) => compile_error(&message),
    }
}

/// Expands to its input with each `#(…)` replaced by what `spec!(…)` would expand to, at any depth:
///
/// ```ignore
/// spec_tokens! {
///     bind_interrupts!(struct Irqs {
///         #(epd.irq) => spim::InterruptHandler<peripherals::#(epd.instance)>;
///     });
/// }
/// ```
#[proc_macro]
pub fn spec_tokens(input: TokenStream) -> TokenStream {
    substitute(input).unwrap_or_else(|message| compile_error(&message))
}

/// `input` with its `#(…)` replaced.
fn substitute(input: TokenStream) -> Result<TokenStream, String> {
    let mut out = Vec::new();
    let mut tokens = input.into_iter().peekable();
    while let Some(token) = tokens.next() {
        match token {
            TokenTree::Punct(ref p) if p.as_char() == '#' => match tokens.peek() {
                Some(TokenTree::Group(g)) if g.delimiter() == Delimiter::Parenthesis => {
                    let stream = g.stream();
                    tokens.next();
                    out.extend(expand(stream)?);
                }
                _ => out.push(token),
            },
            TokenTree::Group(g) => {
                let mut group = Group::new(g.delimiter(), substitute(g.stream())?);
                group.set_span(g.span());
                out.push(TokenTree::Group(group));
            }
            other => out.push(other),
        }
    }
    Ok(out.into_iter().collect())
}

/// The tokens of the pieces of `input`, joined, or the error to report.
fn expand(input: TokenStream) -> Result<TokenStream, String> {
    let pieces = split_commas(input).into_iter().map(piece).collect::<Result<Vec<_>, _>>()?;
    let text = join(&pieces, |name| std::env::var(name).ok())?;
    text.parse().map_err(|_| format!("the spec's \"{text}\" isn't something Rust code can hold"))
}

/// One piece of a `spec!`: text as written, or a fact's path.
#[derive(Debug, PartialEq)]
enum Piece {
    Text(String),
    Fact(String),
}

/// The piece `tokens` stand for: a string literal's content, or the path of a fact.
fn piece(tokens: TokenStream) -> Result<Piece, String> {
    let tokens: Vec<TokenTree> = tokens.into_iter().collect();
    if let [TokenTree::Literal(literal)] = tokens.as_slice() {
        let text = literal.to_string();
        if let Some(content) = text.strip_prefix('"').and_then(|t| t.strip_suffix('"')) {
            return unescape(content).map(Piece::Text);
        }
    }
    let mut path = String::new();
    for token in tokens {
        match token {
            TokenTree::Ident(_) | TokenTree::Literal(_) => path.push_str(&token.to_string()),
            TokenTree::Punct(p) if matches!(p.as_char(), '.' | '-') => path.push(p.as_char()),
            other => return Err(format!("`{other}` can't be part of a fact's path")),
        }
    }
    Ok(Piece::Fact(path))
}

/// A string literal's content without its escapes: `\"`, `\\`, `\n`, `\t`, `\'` and `\0`.
fn unescape(content: &str) -> Result<String, String> {
    let mut out = String::new();
    let mut chars = content.chars();
    while let Some(c) = chars.next() {
        if c != '\\' {
            out.push(c);
            continue;
        }
        out.push(match chars.next() {
            Some('"') => '"',
            Some('\\') => '\\',
            Some('\'') => '\'',
            Some('n') => '\n',
            Some('t') => '\t',
            Some('0') => '\0',
            other => return Err(format!("the escape `\\{}` isn't supported here", other.unwrap_or(' '))),
        });
    }
    Ok(out)
}

/// The pieces' text joined, each fact's value read with `var` from its variable.
fn join(pieces: &[Piece], var: impl Fn(&str) -> Option<String>) -> Result<String, String> {
    if pieces.is_empty() {
        return Err("name a fact of the spec: spec!(led.data_pin)".into());
    }
    let mut text = String::new();
    for piece in pieces {
        match piece {
            Piece::Text(t) => text.push_str(t),
            Piece::Fact(path) => {
                let value = var(&variable(path)).ok_or_else(|| {
                    format!("the board's spec has no fact `{path}` (or this crate's build.rs doesn't run boardspec::build::emit)")
                })?;
                text.push_str(&value);
            }
        }
    }
    Ok(text)
}

/// The variable that holds the fact at `path`, as `boardspec::build::variable` names it: `SPEC_LED_DATA_PIN`.
fn variable(path: &str) -> String {
    let name: String =
        path.chars().map(|c| if c.is_ascii_alphanumeric() { c.to_ascii_uppercase() } else { '_' }).collect();
    format!("SPEC_{name}")
}

/// `input` split at its top-level commas, without empty pieces.
fn split_commas(input: TokenStream) -> Vec<TokenStream> {
    let mut pieces = vec![Vec::new()];
    for token in input {
        match token {
            TokenTree::Punct(ref p) if p.as_char() == ',' => pieces.push(Vec::new()),
            // A `$p` that a macro_rules! macro passes on arrives wrapped in an invisible group.
            TokenTree::Group(ref g) if g.delimiter() == Delimiter::None => {
                pieces.last_mut().expect("one piece").extend(g.stream());
            }
            other => pieces.last_mut().expect("one piece").push(other),
        }
    }
    pieces.into_iter().filter(|p| !p.is_empty()).map(|p| p.into_iter().collect()).collect()
}

/// A `compile_error!` saying `message`, at the macro's call.
fn compile_error(message: &str) -> TokenStream {
    format!("compile_error!({message:?})").parse().expect("a macro call")
}

#[cfg(test)]
mod tests {
    use super::*;

    fn facts(name: &str) -> Option<String> {
        match name {
            "SPEC_LED_DATA_PIN" => Some("P0_09".into()),
            "SPEC_POWER_REG0_VOLTAGE" => Some("3V3".into()),
            "SPEC_BMP_SDA_PIN" => Some("P0_05".into()),
            _ => None,
        }
    }

    #[test]
    fn variables_match_boardspec() {
        assert_eq!(variable("led.data_pin"), "SPEC_LED_DATA_PIN");
        assert_eq!(variable("bmp.sda-pin"), "SPEC_BMP_SDA_PIN");
        assert_eq!(variable("Power.reg0_voltage"), "SPEC_POWER_REG0_VOLTAGE");
    }

    #[test]
    fn join_reads_facts_and_keeps_text() {
        let fact = |p: &str| Piece::Fact(p.into());
        assert_eq!(join(&[fact("led.data_pin")], facts).unwrap(), "P0_09");
        let pieces = [Piece::Text("Reg0Voltage::_".into()), fact("power.reg0_voltage")];
        assert_eq!(join(&pieces, facts).unwrap(), "Reg0Voltage::_3V3");
        assert_eq!(join(&[fact("bmp.sda-pin")], facts).unwrap(), "P0_05");
    }

    #[test]
    fn unescapes_text() {
        assert_eq!(unescape(r#"\"a\\b\n"#).unwrap(), "\"a\\b\n");
        assert!(unescape(r"\x41").is_err());
    }

    #[test]
    fn join_errors() {
        assert_eq!(join(&[], facts).unwrap_err(), "name a fact of the spec: spec!(led.data_pin)");
        let error = join(&[Piece::Fact("led.nope".into())], facts).unwrap_err();
        assert!(error.starts_with("the board's spec has no fact `led.nope`"), "{error}");
    }
}
