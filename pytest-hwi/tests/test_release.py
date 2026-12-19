"""Release consistency: the packages share one version, and the references between them, install docs, changelog
and license copies all name it, and the install docs install pytest-hwi from its folder; probectl's swdprobe extra
names a release tag (see docs/releasing.md). The crates' MSRV is the same in CI and CONTRIBUTING.md, CONTRIBUTING.md
gives each CI check's command for the folder CI runs it in, and no package can be uploaded to a registry by
mistake."""

import re
import tomllib
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
REPO_URL = "https://github.com/DanSimon/embedded-tools"
CRATES = ["boardspec", "boardspec-macros"]
PYTHON_PACKAGES = ["pytest-hwi", "probectl", "boardspec-py", "edeploy"]
# User docs and the example's manifest, which install at the release tag.
INSTALL_DOCS = [
    "README.md",
    "pytest-hwi/README.md",
    "pytest-hwi/docs/guide.md",
    "probectl/README.md",
    "boardspec/README.md",
    "boardspec-macros/README.md",
    "boardspec-py/README.md",
    "edeploy/README.md",
    "examples/blinky/README.md",
    "examples/blinky/Cargo.toml",
]

pytestmark = pytest.mark.skipif(
    not (ROOT / "probectl" / "pyproject.toml").exists(), reason="needs a checkout of the whole repository"
)


def _toml(path: str) -> dict[str, object]:
    """Parse a TOML file of the repository."""
    with (ROOT / path).open("rb") as f:
        return tomllib.load(f)


def _version() -> str:
    """pytest-hwi's version, which the other packages must match."""
    project = _toml("pytest-hwi/pyproject.toml")["project"]
    assert isinstance(project, dict)
    return str(project["version"])


@pytest.mark.parametrize("path", ["probectl/pyproject.toml", "boardspec-py/pyproject.toml", "edeploy/pyproject.toml"])
def test_one_version_for_all_python_packages(path: str) -> None:
    project = _toml(path)["project"]
    assert isinstance(project, dict)
    assert project["version"] == _version()


@pytest.mark.parametrize("crate", CRATES)
def test_the_crates_have_the_version(crate: str) -> None:
    package = _toml(f"{crate}/Cargo.toml")["package"]
    assert isinstance(package, dict)
    assert package["version"] == _version()


@pytest.mark.parametrize(
    ("path", "crate"),
    [
        ("boardspec/Cargo.lock", "boardspec"),
        ("boardspec-macros/Cargo.lock", "boardspec-macros"),
        ("boardspec-macros/tests/fixture/Cargo.lock", "boardspec"),
        ("boardspec-macros/tests/fixture/Cargo.lock", "boardspec-macros"),
        ("examples/blinky/Cargo.lock", "boardspec"),
        ("examples/blinky/Cargo.lock", "boardspec-macros"),
    ],
)
def test_cargo_locks_have_the_version(path: str, crate: str) -> None:
    lock = _toml(path)["package"]
    assert isinstance(lock, list)
    assert [p["version"] for p in lock if p["name"] == crate] == [_version()]


@pytest.mark.parametrize(
    ("package", "name", "folder"),
    [
        ("pytest-hwi", "probectl", "probectl"),
        ("pytest-hwi", "boardspec", "boardspec-py"),
        ("edeploy", "probectl", "probectl"),
        ("edeploy", "boardspec", "boardspec-py"),
        ("probectl", "boardspec", "boardspec-py"),
    ],
)
def test_dependencies_are_direct_references_at_the_release_tag(package: str, name: str, folder: str) -> None:
    project = _toml(f"{package}/pyproject.toml")["project"]
    assert isinstance(project, dict)
    found = [d for d in project["dependencies"] if re.match(rf"{name}\b(?!-)", d)]
    assert found == [f"{name} @ git+{REPO_URL}@v{_version()}#subdirectory={folder}"]


def test_swdprobe_is_pinned_to_a_release_tag() -> None:
    """probectl's esp32-swd extra takes swdprobe from esp32-swd at a release tag, on the Pythons swdprobe supports."""
    project = _toml("probectl/pyproject.toml")["project"]
    assert isinstance(project, dict)
    extra = project["optional-dependencies"]["esp32-swd"]
    assert len(extra) == 1
    pattern = r"swdprobe @ git\+https://github\.com/DanSimon/esp32-swd@v\d+\.\d+\.\d+#subdirectory=tools ; python_version >= '3\.12'"
    assert re.fullmatch(pattern, extra[0]), extra[0]


def test_changelog_has_the_version() -> None:
    text = (ROOT / "CHANGELOG.md").read_text()
    released = re.findall(r"^## \[(\d+\.\d+\.\d+)\]", text, re.MULTILINE)
    # Before the first release, everything is under [Unreleased], which the release renames to the version.
    assert not released or released[0] == _version()


@pytest.mark.parametrize("doc", INSTALL_DOCS)
def test_docs_install_at_the_release_tag(doc: str) -> None:
    tags = set(re.findall(r"\bv\d+\.\d+\.\d+\b", (ROOT / doc).read_text()))
    assert tags <= {f"v{_version()}"}


@pytest.mark.parametrize("doc", INSTALL_DOCS)
def test_docs_install_pytest_hwi_from_its_folder(doc: str) -> None:
    text = (ROOT / doc).read_text()
    pip = re.findall(r"pytest-hwi(?:\[\w+\])? @ git\+\S+", text)
    uv = re.findall(r"^\s*pytest-hwi = \{.*\}$", text, re.MULTILINE)
    assert all("#subdirectory=pytest-hwi" in r for r in pip), pip
    assert all('subdirectory = "pytest-hwi"' in s for s in uv), uv


@pytest.mark.parametrize(
    "package", ["pytest-hwi", "probectl", "boardspec", "boardspec-macros", "boardspec-py", "edeploy"]
)
@pytest.mark.parametrize("license_file", ["LICENSE-MIT", "LICENSE-APACHE"])
def test_license_copies_match(package: str, license_file: str) -> None:
    assert (ROOT / package / license_file).read_bytes() == (ROOT / license_file).read_bytes()


def _msrv() -> str:
    """boardspec's rust-version, which boardspec-macros must match."""
    package = _toml("boardspec/Cargo.toml")["package"]
    assert isinstance(package, dict)
    return str(package["rust-version"])


def test_the_crates_share_the_msrv() -> None:
    package = _toml("boardspec-macros/Cargo.toml")["package"]
    assert isinstance(package, dict)
    assert package["rust-version"] == _msrv()


@pytest.mark.parametrize("job", CRATES)
def test_ci_tests_the_msrv(job: str) -> None:
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
    include = workflow["jobs"][job]["strategy"]["matrix"]["include"]
    assert [e["toolchain"] for e in include if e["rust"] == "msrv"] == [_msrv()]


def test_contributing_names_the_msrv() -> None:
    assert re.findall(r"Rust (\d+\.\d+) or later", (ROOT / "CONTRIBUTING.md").read_text()) == [_msrv()]


def _ci_checks() -> dict[str, set[str]]:
    """The command lines of the CI and audit workflows' check steps (every step that runs something, but the ones
    named Install...), by the folder they run in ("." for the root)."""
    checks: dict[str, set[str]] = {}
    for workflow in ["ci.yml", "audit.yml"]:
        jobs = yaml.safe_load((ROOT / ".github/workflows" / workflow).read_text())["jobs"]
        for job in jobs.values():
            folder = job.get("defaults", {}).get("run", {}).get("working-directory", ".")
            for step in job["steps"]:
                if "run" not in step or step.get("name", "").startswith("Install"):
                    continue
                lines = {line.strip() for line in step["run"].splitlines() if line.strip()}
                checks.setdefault(step.get("working-directory", folder), set()).update(lines)
    return checks


def _contributing_checks() -> dict[str, set[str]]:
    """The command lines of the fenced blocks in CONTRIBUTING.md's Checks section, by the folder the paragraph before
    each block names: "In `boardspec/`..." or "From the repository root..." ("." for the root)."""
    text = (ROOT / "CONTRIBUTING.md").read_text()
    section = text.split("\n## Checks\n", 1)[1].split("\n## ", 1)[0]
    blocks = re.findall(r"^((?:[^\n`].*\n)+)\n```\w*\n([\s\S]*?)^```$", section, re.MULTILINE)
    assert len(blocks) == section.count("\n```") // 2, "a fenced block in Checks has no paragraph naming its folder"
    checks: dict[str, set[str]] = {}
    for intro, body in blocks:
        named = re.match(r"In `([^`]+?)/?`", intro)
        assert named or intro.startswith("From the repository root"), f"a block names no folder: {intro!r}"
        lines = {line.strip() for line in body.splitlines() if line.strip()}
        checks.setdefault(named.group(1) if named else ".", set()).update(lines)
    return checks


def test_contributing_lists_each_ci_check() -> None:
    contributing = _contributing_checks()
    assert contributing
    assert contributing == _ci_checks()


@pytest.mark.parametrize("package", PYTHON_PACKAGES)
def test_python_packages_cannot_be_uploaded(package: str) -> None:
    project = _toml(f"{package}/pyproject.toml")["project"]
    assert isinstance(project, dict)
    assert "Private :: Do Not Upload" in project["classifiers"]


@pytest.mark.parametrize("crate", CRATES)
def test_crates_cannot_be_published(crate: str) -> None:
    package = _toml(f"{crate}/Cargo.toml")["package"]
    assert isinstance(package, dict)
    assert package["publish"] is False
