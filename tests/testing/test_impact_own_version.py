"""
A project's own version bump selects the files that read it, not every test.

A release commit rewrites `[project].version` and the project's own `uv.lock` entry. Both files are
global inputs because they decide what is installed, and neither edit changes that. Each case builds
a real repository, commits a base and a head, and runs the production selector between them.
"""

from pathlib import Path

import pytest

from pytest_selective.impact_first_party import version_readers
from pytest_selective.impact_graph import GraphCache, inventory, policy_fingerprints
from pytest_selective.impact_models import FirstPartyPackage, ImpactConfig, ImpactReport
from pytest_selective.impact_selection import affected
from tests.testing.git_repo import commit, init, write

ALL_TESTS = ["tests/test_declared.py", "tests/test_local.py", "tests/test_metadata.py", "tests/test_undeclared.py"]
#: `test_declared` declares pyproject.toml; `test_undeclared` reaches a helper that only names it.
VERSION_READERS = ["tests/test_declared.py", "tests/test_undeclared.py"]
VIRTUAL = '{ virtual = "." }'
EDITABLE = '{ editable = "." }'
SHARED_URL = "https://example.invalid/shared.git"


def manifest(version: str = "1.0.0", *, dependency: str = "httpx", python: str = ">=3.12", tail: str = "") -> str:
    return (
        f'[project]\nname = "shop"\nversion = "{version}"\nrequires-python = "{python}"\n'
        f'dependencies = ["{dependency}"]\n{tail}'
    )


def lock(
    version: str = "1.0.0", *, source: str = VIRTUAL, httpx: str = "0.28.1", dependency: str = "httpx", tail: str = ""
) -> str:
    return (
        'version = 1\nrequires-python = ">=3.12"\n\n'
        f'[[package]]\nname = "shop"\nversion = "{version}"\nsource = {source}\n'
        f'dependencies = [{{ name = "{dependency}" }}]\n\n'
        f'[[package]]\nname = "httpx"\nversion = "{httpx}"\nsource = {{ registry = "https://pypi.org/simple" }}\n{tail}'
    )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    init(root)
    # Declares the installed environment for the whole run, and reads neither file.
    write(root, "conftest.py", "# gv:test-dependency: pyproject.toml\n# gv:test-dependency: uv.lock\n")
    write(root, "tests/test_local.py", "def test_local(): pass\n")
    write(root, "tests/test_declared.py", "# gv:test-dependency: pyproject.toml\ndef test_declared(): pass\n")
    write(
        root, "helper.py", 'from pathlib import Path\nTEXT = (Path(__file__).parent / "pyproject.toml").read_text()\n'
    )
    write(root, "tests/test_undeclared.py", "import helper\ndef test_undeclared(): pass\n")
    write(root, "tests/test_metadata.py", "from importlib.metadata import version\ndef test_metadata(): pass\n")
    write(root, "pyproject.toml", manifest())
    write(root, "uv.lock", lock())
    return root


def select(root: Path, tmp_path: Path, base: str, head: str, **settings: object) -> ImpactReport:
    config = ImpactConfig(
        module_roots=["."],
        test_roots=["tests"],
        pytest_policy=policy_fingerprints(root, inventory(root, head)),
        **settings,
    )
    cache = GraphCache(tmp_path / "cache.sqlite3")
    try:
        return affected(root, base, head, config, cache, dependency_cache=tmp_path / "deps")
    finally:
        cache.close()


def test_a_release_commit_selects_only_the_files_that_read_the_version(repo: Path, tmp_path: Path) -> None:
    """INVARIANT: an uninstalled project's version is visible only to code that reads these files."""
    write(repo, ".release-please-manifest.json", '{".": "1.0.0"}\n')
    write(repo, "CHANGELOG.md", "# Changelog\n")
    base = commit(repo)
    write(repo, "pyproject.toml", manifest("2.0.0"))
    write(repo, "uv.lock", lock("2.0.0"))
    write(repo, ".release-please-manifest.json", '{".": "2.0.0"}\n')
    write(repo, "CHANGELOG.md", "# Changelog\n\n## 2.0.0\n")
    report = select(repo, tmp_path, base, commit(repo))

    assert (report.mode, report.selected) == ("scoped", VERSION_READERS), report.reasons
    assert any("own version 1.0.0 -> 2.0.0" in reason for reason in report.reasons)


def test_a_release_commit_adds_only_version_readers_to_other_changes(repo: Path, tmp_path: Path) -> None:
    base = commit(repo)
    write(repo, "pyproject.toml", manifest("2.0.0"))
    write(repo, "uv.lock", lock("2.0.0"))
    commit(repo)
    write(repo, "tests/test_local.py", "def test_local(): assert True\n")
    report = select(repo, tmp_path, base, commit(repo))
    assert report.selected == sorted([*VERSION_READERS, "tests/test_local.py"])


def test_a_lock_that_catches_up_with_the_manifest_is_a_version_bump(repo: Path, tmp_path: Path) -> None:
    write(repo, "pyproject.toml", manifest("2.0.0"))
    base = commit(repo)
    write(repo, "uv.lock", lock("2.0.0"))
    report = select(repo, tmp_path, base, commit(repo))
    # Nothing reads the lock; the conftest only declares the environment.
    assert (report.mode, report.selected) == ("none", []), report.reasons


@pytest.mark.parametrize(
    ("pyproject", "uv_lock"),
    [
        pytest.param(manifest("2.0.0", dependency="flask"), lock("2.0.0", dependency="flask"), id="dependency"),
        pytest.param(manifest("2.0.0", python=">=3.13"), lock("2.0.0"), id="requires-python"),
        pytest.param(manifest("2.0.0", tail="[tool.shop]\nstrict = true\n"), lock("2.0.0"), id="tool-config"),
        pytest.param(
            manifest("2.0.0").replace('version = "2.0.0"', 'dynamic = ["version"]'), lock("2.0.0"), id="dynamic-version"
        ),
        pytest.param(manifest("2.0.0"), lock("2.0.0", httpx="0.29.0"), id="another-package-version"),
        pytest.param(
            manifest("2.0.0"), lock("2.0.0", tail='\n[[package]]\nname = "new"\nversion = "1"\n'), id="package-added"
        ),
        pytest.param(manifest("2.0.0"), lock("2.0.0", source=EDITABLE), id="source-type"),
        pytest.param(manifest("2.0.0"), lock("2.0.0").replace(">=3.12", ">=3.13"), id="lock-requires-python"),
        pytest.param(manifest("2.0.0"), lock("1.0.0"), id="stale-lock"),
        pytest.param(manifest("2.0.0"), "not = [toml", id="unparseable-lock"),
        pytest.param(manifest("2.0.0"), None, id="lock-deleted"),
        pytest.param(manifest("1.0.0"), lock("1.0.0", httpx="0.29.0"), id="no-version-change"),
        pytest.param("# comment\n" + manifest("1.0.0"), lock("1.0.0"), id="comment-only"),
    ],
)
def test_any_other_difference_keeps_the_complete_suite(
    repo: Path, tmp_path: Path, pyproject: str, uv_lock: str | None
) -> None:
    if uv_lock is None:
        # A declaration naming a deleted file is an error of its own.
        write(repo, "conftest.py", "")
    base = commit(repo)
    write(repo, "pyproject.toml", pyproject)
    if uv_lock is None:
        (repo / "uv.lock").unlink()
    else:
        write(repo, "uv.lock", uv_lock)
    report = select(repo, tmp_path, base, commit(repo))
    assert (report.mode, report.selected) == ("full", ALL_TESTS), report.reasons


def test_an_added_lock_keeps_the_complete_suite(repo: Path, tmp_path: Path) -> None:
    (repo / "uv.lock").unlink()
    write(repo, "conftest.py", "")
    base = commit(repo)
    write(repo, "pyproject.toml", manifest("2.0.0"))
    write(repo, "uv.lock", lock("2.0.0"))
    assert select(repo, tmp_path, base, commit(repo)).mode == "full"


def test_a_conftest_that_reads_the_version_reaches_every_test(repo: Path, tmp_path: Path) -> None:
    """A conftest's declaration means the environment, unless its code also names the file."""
    write(
        repo,
        "conftest.py",
        '# gv:test-dependency: pyproject.toml\nfrom pathlib import Path\nTEXT = Path("pyproject.toml").read_text()\n',
    )
    base = commit(repo)
    write(repo, "pyproject.toml", manifest("2.0.0"))
    write(repo, "uv.lock", lock("2.0.0"))
    assert select(repo, tmp_path, base, commit(repo)).selected == ALL_TESTS


@pytest.mark.parametrize(
    ("reviewed", "mode", "selected"),
    [(False, "full", ALL_TESTS), (True, "scoped", sorted([*VERSION_READERS, "tests/test_metadata.py"]))],
)
def test_an_installed_project_narrows_only_when_reviewed(
    repo: Path, tmp_path: Path, reviewed: bool, mode: str, selected: list[str]
) -> None:
    """Installed metadata is readable without naming a file, by installed packages too."""
    write(repo, "uv.lock", lock(source=EDITABLE))
    base = commit(repo)
    write(repo, "pyproject.toml", manifest("2.0.0"))
    write(repo, "uv.lock", lock("2.0.0", source=EDITABLE))
    report = select(repo, tmp_path, base, commit(repo), narrow_installed_version=reviewed)
    assert (report.mode, report.selected) == (mode, selected), report.reasons


def test_a_manifest_without_a_lock_counts_as_installed(repo: Path, tmp_path: Path) -> None:
    (repo / "uv.lock").unlink()
    write(repo, "conftest.py", "")
    base = commit(repo)
    write(repo, "pyproject.toml", manifest("2.0.0"))
    head = commit(repo)
    assert select(repo, tmp_path, base, head).mode == "full"
    assert select(repo, tmp_path, base, head, narrow_installed_version=True).mode == "scoped"


def test_a_workspace_member_uses_the_workspace_lock(repo: Path, tmp_path: Path) -> None:
    def member(version: str) -> str:
        return f'\n[[package]]\nname = "part"\nversion = "{version}"\nsource = {{ virtual = "parts/part" }}\n'

    write(repo, "parts/part/pyproject.toml", '[project]\nname = "part"\nversion = "1.0.0"\n')
    write(repo, "uv.lock", lock(tail=member("1.0.0")))
    base = commit(repo)
    write(repo, "parts/part/pyproject.toml", '[project]\nname = "part"\nversion = "2.0.0"\n')
    write(repo, "uv.lock", lock(tail=member("2.0.0")))
    report = select(repo, tmp_path, base, commit(repo))
    assert (report.mode, report.selected) == ("scoped", ["tests/test_undeclared.py"]), report.reasons


@pytest.mark.parametrize(("httpx", "mode"), [("0.28.1", "scoped"), ("0.29.0", "full")])
def test_a_release_commit_does_not_block_a_first_party_pin_move(
    repo: Path, tmp_path: Path, httpx: str, mode: str
) -> None:
    """A range holding a release and a pin move is narrowed by both proofs, and by nothing more."""
    shared = tmp_path / "shared"
    init(shared)
    write(shared, "src/shared/__init__.py")
    write(shared, "src/shared/api.py", "X = 1\n")
    old = commit(shared)
    write(shared, "src/shared/api.py", "X = 2\n")
    new = commit(shared)
    url = shared.as_uri()

    def pinned(sha: str) -> str:
        return f'\n[[package]]\nname = "shared"\nversion = "1"\nsource = {{ git = "{url}#{sha}" }}\n'

    write(repo, "tests/test_local.py", "import shared.api\ndef test_local(): pass\n")
    write(repo, "uv.lock", lock(tail=pinned(old)))
    base = commit(repo)
    write(repo, "pyproject.toml", manifest("2.0.0"))
    write(repo, "uv.lock", lock("2.0.0", httpx=httpx, tail=pinned(new)))
    package = FirstPartyPackage(name="shared", repository=url, import_prefix="shared")
    report = select(repo, tmp_path, base, commit(repo), first_party_packages=[package])
    assert report.mode == mode, report.reasons
    if mode == "scoped":
        assert report.selected == sorted([*VERSION_READERS, "tests/test_local.py"])


@pytest.mark.parametrize(("source", "unchanged"), [(VIRTUAL, True), (EDITABLE, False)])
def test_only_an_uninstalled_projects_bump_leaves_dependencies_unchanged(
    repo: Path, tmp_path: Path, source: str, unchanged: bool
) -> None:
    write(repo, "uv.lock", lock(source=source))
    base = commit(repo)
    write(repo, "pyproject.toml", manifest("2.0.0"))
    write(repo, "uv.lock", lock("2.0.0", source=source))
    package = FirstPartyPackage(name="shared", repository=SHARED_URL, import_prefix="shared")
    report = select(repo, tmp_path, base, commit(repo), first_party_packages=[package], narrow_installed_version=True)
    assert report.dependencies_unchanged is unchanged, report.reasons


@pytest.mark.parametrize(
    ("source", "installed", "reads"),
    [
        ('open("pyproject.toml")', False, True),
        ('open(b"../uv.lock")', False, True),
        ('open(f"{root}/uv.lock")', False, True),
        ("# pyproject.toml", False, False),
        ('"""Checks pyproject.toml."""', False, False),
        ('open("poetry.lock")', False, False),
        ("import importlib.metadata", False, False),
        ("import importlib.metadata", True, True),
        ("from importlib import metadata", True, True),
        ("import importlib_metadata", True, True),
        ("import pkg_resources", True, True),
        ("@click.version_option()\ndef cli(): pass", True, True),
        ("import importlib", True, False),
    ],
)
def test_version_readers_are_found_by_what_their_code_names(source: str, installed: bool, reads: bool) -> None:
    found = version_readers({"a.py": source.encode()}, {"pyproject.toml", "uv.lock"}, installed=installed)
    assert found == ({"a.py"} if reads else set())
