# boardspec (Python)

The Python reader of board specs: one YAML file of facts per kind of board (its chip, its parts, its pins). The
format, and the Rust crate and command that read it too, are in [boardspec's README](../boardspec/README.md). The
[conformance fixtures](../boardspec/tests/conformance/README.md) hold both readers to the same rules.

pytest-hwi uses it for needs rigs, and edeploy for builds. It depends only on PyYAML. It doesn't read
[schemas](../boardspec/README.md#schemas) yet: those are the Rust crate's and the `boardspec` command's.

## Install

Releases are tags on GitHub; nothing is published to PyPI. With uv:

```toml
[tool.uv.sources]
boardspec = { git = "https://github.com/DanSimon/embedded-tools", tag = "v0.1.0", subdirectory = "boardspec-py" }
```

or with pip:
`pip install "boardspec @ git+https://github.com/DanSimon/embedded-tools@v0.1.0#subdirectory=boardspec-py"`.

## Example

```python
from boardspec import Needs, Spec, load_specs, spec_dir

spec = Spec.load(spec_dir(), "acme_board")     # $BOARDSPEC_DIR/acme_board.yaml
spec["chip.model"]                             # "nrf54l15"; a missing fact raises MissingFact, naming nearby ones
spec.get("battery.scale")                      # "2.0", or None
spec.origin("chip.model")                      # "chips/nrf54l15": the file the value came from
spec.files                                     # the spec's own file, then those it builds on

Spec.load(spec_dir(), "modules/bc15m")         # a building block, by its reference

specs, errors = load_specs(spec_dir())         # every spec in the directory, and the files that failed to load
Needs.parse("chip.series=nrf54 bmp.model=bmp581").fitting(specs)
```

- `Spec`: a spec's name, file and facts, composed with the specs it builds on (`extends`, `include`; the rules are in
  [boardspec's README](../boardspec/README.md#composition)), and where they came from: `files` (every file read, its
  own first; watch all of them, not only `path`) and `origin(path)` (the reference of the file a value came from). A
  value is the text as written (`0x46` stays `0x46`). `Spec.load` takes a board's name or a building block's
  reference; `Spec.load_file` resolves references from the file's folder, so it suits a board
- `load_specs`, `LoadedSpecs`: the specs of a directory (its top folder: building blocks in subfolders aren't
  listed), and the errors of its bad files
- `Needs`: facts a spec must have, from `PATH=VALUE` text or a mapping; `satisfied_by`, `fitting`
- `unmet_text`: why no spec of a directory satisfies a need, for messages
- `SpecError` (a file that doesn't load), `MissingFact` (a `KeyError`), `NeedsError` (bad need text)
- `spec_dir()`: the directory in `BOARDSPEC_DIR`; `DIR_VAR`, `BOARD_VAR` (`BOARDSPEC_BOARD`) and `LABEL`
  (`boardspec`, the inventory label naming a board's spec)

## API and compatibility

The API is the names importable from `boardspec`; submodules are internal. While the version is 0.x, a breaking
change comes only in a minor release (0.2.0), with a note in the release and in the [changelog](../CHANGELOG.md).

## License

MIT OR Apache-2.0, as the rest of the repository: see [the top-level README](../README.md#license).
