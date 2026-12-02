//! Composes a spec from its own file and the specs it names: `extends` (one parent, lowest in precedence) and
//! `include` (others beside it, which must agree), merged fact by fact, the file's own facts winning. References are
//! paths from the specs directory without `.yaml` (`modules/bc15m`).

use std::collections::BTreeMap;
use std::path::{Path, PathBuf};

use crate::flatten;

/// The top-level key naming the spec a file builds on.
pub(crate) const EXTENDS: &str = "extends";

/// The top-level key naming the specs a file merges in, separated by spaces.
pub(crate) const INCLUDE: &str = "include";

/// A spec's composed facts, the reference of the file each fact's value came from, and every file read.
#[derive(Debug)]
pub(crate) struct Composed {
    pub(crate) facts: BTreeMap<String, String>,
    pub(crate) origins: BTreeMap<String, String>,
    pub(crate) files: Vec<PathBuf>,
}

/// Whether `reference` is a valid reference: spec names joined by `/`, none of them `.` or `..`.
pub(crate) fn is_reference(reference: &str) -> bool {
    reference.split('/').all(|part| flatten::is_spec_name(part) && part != "." && part != "..")
}

/// The file of the spec `reference` in `dir`.
pub(crate) fn file_of(dir: &Path, reference: &str) -> PathBuf {
    dir.join(format!("{reference}.{}", crate::EXTENSION))
}

/// Reads one file's own facts, the reserved keys included.
pub(crate) fn read(file: &Path) -> Result<BTreeMap<String, String>, String> {
    let bytes = std::fs::read(file).map_err(|e| format!("can't read it: {e}"))?;
    let text = String::from_utf8(bytes).map_err(|_| "isn't UTF-8 text".to_string())?;
    flatten::flatten(&text)
}

/// Composes the spec `reference`, whose file is `file`, resolving what it names from `dir`. The error is the message
/// for `file`, wrapped with each reference that reached a problem in another file (`extends modules/bc15m: ...`).
pub(crate) fn compose(dir: &Path, reference: &str, file: &Path) -> Result<Composed, String> {
    compose_in(dir, reference, file, &mut vec![reference.to_string()])
}

/// `compose`, with `stack` the references being composed, outermost first, to find cycles.
fn compose_in(dir: &Path, reference: &str, file: &Path, stack: &mut Vec<String>) -> Result<Composed, String> {
    let mut own = read(file)?;
    let extends = take(&mut own, EXTENDS)?;
    let include = take(&mut own, INCLUDE)?;
    if let Some(parent) = &extends
        && !is_reference(parent)
    {
        return Err(format!("{EXTENDS}: invalid reference \"{parent}\""));
    }
    let mut includes: Vec<&str> = Vec::new();
    if let Some(include) = &include {
        for name in include.split(' ').filter(|name| !name.is_empty()) {
            if !is_reference(name) {
                return Err(format!("{INCLUDE}: invalid reference \"{name}\""));
            }
            if extends.as_deref() == Some(name) || includes.contains(&name) {
                return Err(format!("{INCLUDE}: {name} is named twice"));
            }
            includes.push(name);
        }
        if includes.is_empty() {
            return Err(format!("{INCLUDE}: names no spec"));
        }
    }

    let mut composed = Composed { facts: BTreeMap::new(), origins: BTreeMap::new(), files: vec![file.to_path_buf()] };
    if let Some(parent) = &extends {
        let parent = reach(dir, EXTENDS, parent, stack)?;
        composed.facts = parent.facts;
        composed.origins = parent.origins;
        composed.files.extend(parent.files);
    }
    // path → (text, origin, the include that gave it first)
    let mut included: BTreeMap<String, (String, String, &str)> = BTreeMap::new();
    for &name in &includes {
        let part = reach(dir, INCLUDE, name, stack)?;
        for (path, value) in part.facts {
            match included.get(&path) {
                Some((first, _, by)) if *first != value && !own.contains_key(&path) => {
                    return Err(format!("{INCLUDE}: {path} is {first} in {by} but {value} in {name}"));
                }
                Some(_) => {}
                None => {
                    let origin = part.origins[&path].clone();
                    included.insert(path, (value, origin, name));
                }
            }
        }
        composed.files.extend(part.files);
    }
    for (path, (value, origin, _)) in included {
        composed.origins.insert(path.clone(), origin);
        composed.facts.insert(path, value);
    }
    for (path, value) in own {
        composed.origins.insert(path.clone(), reference.to_string());
        composed.facts.insert(path, value);
    }
    check_clashes(&composed)?;
    let mut seen = Vec::with_capacity(composed.files.len());
    composed.files.retain(|file| {
        let new = !seen.contains(file);
        if new {
            seen.push(file.clone());
        }
        new
    });
    Ok(composed)
}

/// Removes the reserved key `key` from a file's facts, returning its text; a mapping under it is an error.
fn take(own: &mut BTreeMap<String, String>, key: &str) -> Result<Option<String>, String> {
    let prefix = format!("{key}.");
    if own.keys().any(|path| path.starts_with(&prefix)) {
        return Err(format!("{key}: must be a reference, not a mapping"));
    }
    Ok(own.remove(key))
}

/// Composes the spec `reference` that a file names under `keyword`, wrapping its error with both.
fn reach(dir: &Path, keyword: &str, reference: &str, stack: &mut Vec<String>) -> Result<Composed, String> {
    if stack.iter().any(|r| r == reference) {
        return Err(format!("{keyword} {reference}: cycle: {} -> {reference}", stack.join(" -> ")));
    }
    let file = file_of(dir, reference);
    if !file.exists() {
        return Err(format!("{keyword} {reference}: no such spec"));
    }
    stack.push(reference.to_string());
    let composed = compose_in(dir, reference, &file, stack);
    stack.pop();
    composed.map_err(|message| format!("{keyword} {reference}: {message}"))
}

/// Fails if a path is a fact in one file and a group in another (`led` and `led.model`), naming the first such fact.
fn check_clashes(composed: &Composed) -> Result<(), String> {
    for path in composed.facts.keys() {
        let prefix = format!("{path}.");
        if let Some((under, _)) = composed.facts.range(prefix.clone()..).next()
            && under.starts_with(&prefix)
        {
            return Err(format!(
                "{path} is a fact in {} and a group in {}",
                composed.origins[path], composed.origins[under]
            ));
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn references() {
        for good in ["baro1", "chips/nrf54l15", "a/b/c+d.e", "..."] {
            assert!(is_reference(good), "{good}");
        }
        for bad in ["", "/abs", "a/", "a//b", "../x", "a/./b", ".", "a b", "a\\b"] {
            assert!(!is_reference(bad), "{bad}");
        }
    }
}
