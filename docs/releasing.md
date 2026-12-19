<!-- How the six packages release together under one tag: how they reference each other, the steps from the version
bump to the GitHub release, and a dry run of the installs from a local clone. -->

# Releasing

pytest-hwi, probectl, boardspec (the Rust crate and the Python package), boardspec-macros and edeploy release
together: one version for all six, one git tag `v<version>`, and a GitHub release. Nothing is published to PyPI or crates.io; users
install from the git repository at the tag. Releases are made by hand, so no token is stored in the repository.

## How the packages find each other

Each package has its own folder (`pytest-hwi/`, `probectl/`, `boardspec/`, `boardspec-macros/`, `boardspec-py/`,
`edeploy/`), so a pip or uv install from git names the folder with `subdirectory`; cargo finds the two crates by
name. The Python
boardspec package is named `boardspec` and lives in `boardspec-py/`, since `boardspec/` is the crate.

pytest-hwi and edeploy each depend on probectl and on the Python boardspec, and probectl on the Python boardspec, by
direct reference to this repository at the release tag:

```toml
dependencies = [
    "probectl @ git+https://github.com/DanSimon/embedded-tools@v<version>#subdirectory=probectl",
    "boardspec @ git+https://github.com/DanSimon/embedded-tools@v<version>#subdirectory=boardspec-py",
    ...
]
```

A bare `probectl` or `boardspec` would make a git install look the name up on PyPI, where it isn't ours. In this
repository, the root's `[tool.uv.sources]` overrides the references with the workspace's own packages, so development
never uses the tag.

What an install of pytest-hwi, edeploy or probectl gets for its dependencies in this repository:

- **At a tag**: the dependencies from the same tag, with pip and with uv
- **At an untagged commit**: uv reads the workspace sources and takes them from the same commit. pip follows the
  direct references, so it gets them from the last release tag; asking pip for several packages at that commit fails
  as a conflict

probectl's optional `esp32-swd` extra depends on `swdprobe`, the host library of the separate esp32-swd repository,
at one of that repository's release tags. The tag is esp32-swd's own and doesn't move with this repository's
releases; the extra's marker (`python_version >= '3.12'`) is swdprobe's minimum Python. To move it to a newer
swdprobe, change the tag in `probectl/pyproject.toml` and run `uv lock`. Name a tag, never a branch or a commit, so
an install of a probectl release always gets the same swdprobe.

`examples/blinky` uses both crates by path, but its `Cargo.lock` records their version, and its README
and `Cargo.toml` show the git dependency at the tag for projects elsewhere.

`pytest-hwi/tests/test_release.py` checks that the six versions match (and the crates' in their cargo lock files),
that the five references name `v<version>` and the swdprobe reference names a release tag, that the install docs
name only that tag and install pytest-hwi from `subdirectory=pytest-hwi`, that the changelog's latest release
section is the version's (once there is one), and that the license copies in `pytest-hwi/`, `probectl/`,
`boardspec/`, `boardspec-macros/`, `boardspec-py/` and `edeploy/` match the ones at the root.

## Procedure

`X.Y.Z` is the new version and `A.B.C` the previous one.

1. **Bump**, on a branch:
   - `version` in `pytest-hwi/pyproject.toml`, `probectl/pyproject.toml`, `boardspec-py/pyproject.toml`,
     `edeploy/pyproject.toml`, `boardspec/Cargo.toml` and `boardspec-macros/Cargo.toml`
   - the tag in the dependencies on probectl and boardspec, in `pytest-hwi/pyproject.toml`,
     `edeploy/pyproject.toml` and `probectl/pyproject.toml` (`@vA.B.C` → `@vX.Y.Z`)
   - the tag in the install docs and the example's manifest:

     ```
     sed -i 's/vA\.B\.C/vX.Y.Z/g' README.md pytest-hwi/README.md pytest-hwi/docs/guide.md probectl/README.md \
       boardspec/README.md boardspec-macros/README.md boardspec-py/README.md edeploy/README.md \
       examples/blinky/README.md \
       examples/blinky/Cargo.toml
     ```

   - the lock files: `uv lock`, `cargo update --workspace --offline` in `boardspec/` and `boardspec-macros/`, and
     `cargo update -p boardspec -p boardspec-macros --offline` in `boardspec-macros/tests/fixture/` and
     `examples/blinky/`
2. **Changelog**: in `CHANGELOG.md`, rename `[Unreleased]` to `[X.Y.Z] - YYYY-MM-DD` and add a new empty
   `[Unreleased]` above it. In the links at the bottom, point `[Unreleased]` at `compare/vX.Y.Z...HEAD` and add
   `[X.Y.Z]` for `releases/tag/vX.Y.Z`. A breaking change to the API (each README's "API and compatibility") says so.
3. **Check**: `uv run pytest`, then the dry run below. Open a pull request and merge it once CI passes.
4. **Tag** the merge commit on `master` right after the merge (until the tag exists, pip can't install `master`: its
   probectl reference names the missing tag), then push the tag:

   ```
   git switch master && git pull --ff-only
   git tag -a vX.Y.Z -m vX.Y.Z
   git push origin vX.Y.Z
   ```

5. **GitHub release** from the tag, with the changelog's section as its notes:

   ```
   gh release create vX.Y.Z --title vX.Y.Z --notes-file notes.md
   ```

6. **Check the published tag**: in a clean environment, install as the READMEs say (`pip install
   "pytest-hwi @ git+https://github.com/DanSimon/embedded-tools@vX.Y.Z#subdirectory=pytest-hwi"`, the same for
   edeploy, and `cargo install --git … --tag vX.Y.Z boardspec`).

## Dry run

Before tagging, build the packages and install them from a local clone that carries the tag. git's `insteadOf` sends
the GitHub URL to the clone, so the direct reference is tested as written. The tag only exists in the throwaway
clone.

```sh
set -e
D=$(mktemp -d)
U=https://github.com/DanSimon/embedded-tools

# The packages build, and contain what they should.
for p in pytest-hwi probectl boardspec-py edeploy; do uv build --out-dir "$D/dist" $p; done
for p in pytest_hwi probectl boardspec edeploy; do
  tar tzf "$D/dist/$p-X.Y.Z.tar.gz"; unzip -l "$D/dist/$p-X.Y.Z-py3-none-any.whl"
done

# A clone with the tag, standing in for GitHub.
git clone -q . "$D/repo" && git -C "$D/repo" tag vX.Y.Z
printf '[url "file://%s/repo"]\n\tinsteadOf = %s\n' "$D" "$U" > "$D/gitconfig"
export GIT_CONFIG_GLOBAL="$D/gitconfig" UV_CACHE_DIR="$D/uv-cache" PIP_NO_CACHE_DIR=1
export UV_TOOL_DIR="$D/tools" UV_TOOL_BIN_DIR="$D/bin"
export PROBECTL_DB="$D/bench.db" PROBECTL_STATE_DIR="$D/probectl"

# pip, in a clean venv: probectl and boardspec come from the same tag.
uv venv -q --seed "$D/venv"
"$D/venv/bin/pip" install "pytest-hwi @ git+$U@vX.Y.Z#subdirectory=pytest-hwi"
cat "$D"/venv/lib/python3*/site-packages/{probectl,boardspec}-*.dist-info/direct_url.json
"$D/venv/bin/pytest" --help | grep -- --hwi-rigs

# pip, edeploy alone: its dependencies from the same tag, and no pytest.
uv venv -q --seed "$D/venv-edeploy"
"$D/venv-edeploy/bin/pip" install "edeploy @ git+$U@vX.Y.Z#subdirectory=edeploy"
cat "$D"/venv-edeploy/lib/python3*/site-packages/{probectl,boardspec}-*.dist-info/direct_url.json
"$D/venv-edeploy/bin/edeploy" --help
if "$D/venv-edeploy/bin/pip" show -q pytest; then echo "edeploy pulled in pytest"; exit 1; fi

# uv add, in a new project.
uv init -q --bare "$D/project" && cd "$D/project"
uv add --dev "pytest-hwi @ git+$U@vX.Y.Z#subdirectory=pytest-hwi"
uv run pytest --help | grep -- --hwi-rigs
cd -

# uv tool install, for the commands.
uv tool install "pytest-hwi @ git+$U@vX.Y.Z#subdirectory=pytest-hwi" && "$D/bin/hwi" --help
uv tool install "probectl @ git+$U@vX.Y.Z#subdirectory=probectl" && "$D/bin/probectl" --help
uv tool install "edeploy @ git+$U@vX.Y.Z#subdirectory=edeploy" && "$D/bin/edeploy" --help

# cargo install, from the clone.
cargo install --locked --git "file://$D/repo" --tag vX.Y.Z boardspec --root "$D/cargo"
"$D/cargo/bin/boardspec" --version
```

`PROBECTL_DB` and `PROBECTL_STATE_DIR` keep the commands away from the machine's real inventory (see
[CONTRIBUTING.md](../CONTRIBUTING.md#hardware)).
