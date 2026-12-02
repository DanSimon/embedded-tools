# Board spec conformance fixtures

What every board spec reader (the Rust crate here, and the Python `boardspec` package in `boardspec-py/`) must
agree on. Both test suites run these files, so a case added here tests both readers at once.

- `specs/*.yaml`: valid specs. `flat.json` gives each one's facts, by spec name, as a map of path to text.
- `bad/*.yaml`: invalid specs. `bad.json` gives, by file name, the start of each reader's load error after `FILE: `.
- `cases.json`: specs given as text, for inputs that don't survive an editor or git (tabs, control characters, line
  endings, byte order marks). Each case is `{"name", "text", "facts"}` or `{"name", "text", "error"}`: the facts the
  text reads to, or the start of the load error after `FILE: `. Each suite writes the text to `NAME.yaml` and loads
  that file.
- `needs.json`: needs over the specs in `specs/`, each with the names of the specs that satisfy it (sorted), or a
  substring of the error the need itself raises.
- `composed/`: a specs directory whose specs build on others, with building blocks in subfolders. `composed.json`
  gives, by name or reference, each one's `facts`, `origins` (path to the reference its value came from) and `files`
  (relative to `composed/`, in order). Each suite loads every entry by name, and checks that listing the directory
  gives exactly the entries without a `/`.
- `composed_bad/*/`: one broken specs directory per case, each with a `board.yaml`. `composed_bad.json` gives, by
  directory, the whole of the load error of `board` after `FILE: `.

Git leaves every file here byte for byte as written (`.gitattributes`).

## The rules

### The text

Checked before any YAML is parsed, line by line:

- The file is UTF-8 text. A byte order mark at the very start is skipped.
- A line ends with LF or CRLF. The last line needs no line ending.
- These characters are rejected wherever they are, comments and quoted values included: a tab, any other control
  character (U+0000 to U+001F apart from the line endings, U+007F to U+009F), U+2028, U+2029, U+FEFF after the start
  of the file, U+FFFE, U+FFFF, and a CR that isn't followed by LF.
- A line can't start with `%` (a YAML directive).
- A line can't be `...`, alone or followed by a space (YAML's document end marker).

The character rule is about the file's text: a double-quoted escape still writes any character into a value (`"\t"`
is a tab).

### The document

- A spec is one `.yaml` file, composed with the specs it names (below). Its name is the file name without `.yaml`,
  made of letters, digits and `_.+-`.
- The file is one YAML document whose top level is a mapping. `---` before it is allowed.
- Nesting is block mappings only, at most 64 deep (the top level is the first).
- A fact is a leaf scalar. Its path is the keys down to it, joined by `.`. A key is letters, digits, `_` and `-`.
- A fact's value is the scalar's text as written, never a typed value: `0x46`, `2.0`, `on` and `1e3` stay as they
  are. Quoting changes nothing (`"0x46"` is `0x46`).
- A value is written on one line: plain, in single quotes or in double quotes.
- A comment's `#` needs a space before it.
- Rejected, naming the path: lists, flow mappings (`{a: b}`), block scalars (`|`, `>`), values that span lines,
  anchors and aliases (defined or not), merge keys (a `<<` key, quoted or not), tags (`!!int`, `!pin`), keys that
  aren't text, duplicate keys, empty or null values (empty text, `~`, `null`, `Null`, `NULL`, quoted or not), and
  mappings nested more than 64 deep. A second document is rejected too.
- Anything else that isn't well-formed YAML is rejected as `invalid YAML`, with the parser's own position and text.

### Errors

- An error reads `FILE: PATH: problem`, or `FILE: problem` for a problem at the top level or in the text.
- The text checks come first, over the whole file, and report the first problem in file order; in one line, its
  characters are checked before the line itself. Lines and columns count from 1, lines are separated by LF only,
  columns count characters, and the byte order mark isn't counted.
- Then the document, in file order. A node's anchor is checked before its tag, both before how it is written (block
  scalar, spans lines, flow mapping), and that before its kind or text.
- A problem with a value names the value's path, and so does a duplicate key. Any other problem with a key names the
  mapping it is in.

| Problem                                   | Text                                                      |
|-------------------------------------------|-----------------------------------------------------------|
| A tab                                     | `line N, column M: tabs aren't allowed`                   |
| Another character from the rejected list  | `line N, column M: character U+XXXX isn't allowed`        |
| A line that starts with `%`               | `line N: directives aren't allowed`                       |
| A `...` line                              | `line N: document end markers aren't allowed`             |
| A block scalar                            | `PATH: block scalars aren't allowed`                      |
| A key or value that spans lines           | `PATH: values that span lines aren't allowed`             |
| A flow mapping                            | `PATH: flow mappings aren't allowed`                      |
| A mapping at level 65                     | `PATH: mappings nested more than 64 deep aren't allowed`  |
| An anchor or an alias                     | `PATH: anchors and aliases aren't allowed`                |
| A list                                    | `PATH: lists aren't allowed`                              |
| A tag                                     | `PATH: tags aren't allowed`                               |
| A merge key                               | `PATH: merge keys aren't allowed`                         |
| A key that isn't a scalar                 | `PATH: a key must be text`                                |
| A key with other characters               | `PATH: invalid key "KEY"`                                 |
| A duplicate key                           | `PATH: duplicate key`                                     |
| An empty or null value                    | `PATH: empty or null value`                               |
| A top level that isn't a mapping          | `the top level must be a mapping`                         |
| A second document                         | `several documents aren't allowed`                        |
| Not UTF-8                                 | `isn't UTF-8 text`                                        |
| Anything else that isn't well-formed YAML | `invalid YAML at line L, column C: ...`                   |

The text after `invalid YAML` is the parser's own, so it differs between the readers, and so may the position: a
fixture for it gives only `invalid YAML`.

### Composition

- A spec's top-level `extends` names one spec it builds on; its top-level `include` names one or more, separated by
  spaces. Both are reserved at the top level only (`board.extends` is a fact), and neither is a fact.
- A reference is a path from the specs directory without `.yaml`: spec names joined by `/`, none of them `.` or `..`
  (`baro1`, `chips/nrf54l15`). References resolve from the specs directory, whichever file holds them. Loading a file
  directly takes its folder as the specs directory.
- Listing a directory reads only the files directly in it: a spec in a subfolder is a building block, loaded by its
  reference, whose name is that reference.
- The facts are, lowest first: the parent's (composed first), then the includes' (each composed first), then the
  file's own, each overriding by path. Two includes that give a path different texts are an error unless the file
  itself sets that path.
- A fact's origin is the reference of the file whose value the spec has: the spec's own name for its own facts, else
  the origin in the first include (in `include` order) that gives the path, else the parent's origin.
- `files` is the spec's own file, then the parent's files, then each include's, in order, each once.
- The checks run in this order, each on one file before anything it names is read: the file reads to facts; `extends`
  and then `include` aren't mappings; `extends` is a valid reference; each of `include`'s references in order is
  valid and not named before (by `extends` or `include`), and `include` names at least one; then the parent is
  composed, then each include in order; then the includes are compared, include by include and path by path in
  sorted order; then, over the merged facts in sorted order, a path that is a fact can't also hold facts.
- A problem in a file reached through a reference is that reference's error, wrapped: `extends REF: ` or
  `include REF: ` before the inner file's problem, once per level.
- A reference already being composed (the spec itself included) is a cycle, named from the outermost spec.

| Problem                                    | Text                                                    |
|--------------------------------------------|---------------------------------------------------------|
| `extends` or `include` holds a mapping     | `KEY: must be a reference, not a mapping`               |
| An invalid reference                       | `KEY: invalid reference "REF"`                          |
| A reference named twice                    | `include: REF is named twice`                           |
| An `include` of only spaces                | `include: names no spec`                                |
| A reference to a missing file              | `KEY REF: no such spec`                                 |
| A cycle                                    | `KEY REF: cycle: SPEC -> REF1 -> ... -> REF`            |
| Two includes that disagree                 | `include: PATH is TEXT1 in REF1 but TEXT2 in REF2`      |
| A fact in one file, a group in another     | `PATH is a fact in ORIGIN1 and a group in ORIGIN2`      |
| A problem in a referenced file             | `KEY REF: ` and that file's problem                     |

`ORIGIN2` is the origin of the first fact under `PATH`, in sorted order.

### Needs

- A need is `PATH=VALUE` facts, all of which must hold. A spec satisfies it when it has every path with exactly that
  text. A path given twice, an item without `=` (split at the first `=`), an empty value, an invalid path and a need
  with no facts are errors. With several bad items, the first in order is reported.
- A need's text is split as Python's `shlex.split` does: space, tab, CR and LF separate items; `'...'` is literal;
  inside `"..."` only `\"` and `\\` are escapes; outside quotes `\x` is `x`; `#` is an ordinary character. An open
  quote or a trailing `\` is an error ("unbalanced quotes").

### Environment

Not file fixtures: each suite tests these itself.

- `BOARDSPEC_DIR` unset or empty: `BOARDSPEC_DIR isn't set: point it at the directory of board specs`.
- `BOARDSPEC_DIR` relative (`specs`, or `~/specs`, since neither reader expands `~`):
  `BOARDSPEC_DIR must be an absolute path, not "specs"`.
