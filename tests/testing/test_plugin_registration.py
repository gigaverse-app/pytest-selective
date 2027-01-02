"""
What the rest of a session depends on when a test module declares ``pytest_plugins``.

pytest registers the plugins after the module loads, for every test in the session. So every test depends
on whatever loading the module runs, and none depends on its test bodies. Each trap below first shows
with a real pytest session that another file's test breaks, then requires that test to be selected.
"""

import ast
import os
import subprocess
import sys
from pathlib import Path

import pytest

from pytest_selective.impact_audit import audit
from pytest_selective.impact_explanation import explain
from pytest_selective.impact_graph import GraphCache, explanation, parse_source, reachable
from pytest_selective.impact_models import (
    AuditRecord,
    DependencyRule,
    FirstPartyPackage,
    ImpactConfig,
    NameScopedModule,
    registration_node,
)
from pytest_selective.impact_selection import affected
from pytest_selective.pytest_plugins import registration_code
from tests.testing.git_repo import commit, init, write

OWNER = "tests/owner/test_owner.py"
USER = "tests/test_user.py"
#: `tests/test_user.py` takes `shared` from the plugin and never says where it comes from.
FILES = {
    "support.py": "import pytest\n@pytest.fixture\ndef shared(): return 1\n",
    "helpers.py": "READY = True\n",
    "ready.txt": "yes",
    OWNER: 'import pytest\npytest_plugins = ["support"]\ndef test_owner(): assert True\n',
    USER: "def test_user(shared): assert shared == 1\n",
    "tests/test_other.py": "def test_other(): assert True\n",
}
HEAD = 'import pytest\npytest_plugins = ["support"]\n'
SKIP = 'pytest.skip("not here", allow_module_level=True)'

#: Calls the module's `guard` without spelling its name, through any object that refers to it.
FIND_GUARD = (
    '[d["gu" + "ard"]() for d in gc.get_referrers(pytest.importorskip) '
    'if isinstance(d, dict) and "gu" + "ard" in d and "pytest_" + "plugins" in d]'
)


def owner(*lines: str) -> dict[str, str]:
    return {OWNER: HEAD + "\n".join(lines) + "\ndef test_owner(): assert True\n"}


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    init(root)
    for path, content in FILES.items():
        write(root, path, content)
    return root


@pytest.fixture
def config() -> ImpactConfig:
    return ImpactConfig(test_roots=["tests"])


@pytest.fixture
def cache(tmp_path: Path):
    cache = GraphCache(tmp_path / "cache.db")
    yield cache
    cache.close()


def session(repo: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    env = {key: value for key, value in os.environ.items() if not key.startswith("PYTEST_")}
    env.update(PYTEST_DISABLE_PLUGIN_AUTOLOAD="1", PYTHONDONTWRITEBYTECODE="1", PYTHONPATH=str(repo))
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-rfE", "-c", "", *arguments],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def commit_files(repo: Path, files: dict[str, str | None]) -> str:
    for path, content in files.items():
        if content is None:
            (repo / path).unlink()
        else:
            write(repo, path, content)
    return commit(repo)


TRAPS: dict[str, tuple[dict[str, str | None], dict[str, str | None]]] = {
    "the module starts skipping itself": ({}, {**owner(SKIP)}),
    "the module stops declaring the plugin": ({}, {OWNER: "def test_owner(): assert True\n"}),
    "the module is deleted": ({}, {OWNER: None}),
    "a function the module calls while loading": (
        {**owner("def guard(): pass", "guard()")},
        {**owner(f"def guard(): {SKIP}", "guard()")},
    ),
    "a function called through another function": (
        {**owner("def guard(): pass", "def outer(): guard()", "outer()")},
        {**owner(f"def guard(): {SKIP}", "def outer(): guard()", "outer()")},
    ),
    "a function its decorator calls": (
        {**owner("def now(f): return f()", "@now", "def guard(): pass")},
        {**owner("def now(f): return f()", "@now", f"def guard(): {SKIP}")},
    ),
    "a decorator under the name pytest": (
        {OWNER: 'class pytest:\n    fixture = staticmethod(lambda f: f())\npytest_plugins = ["support"]\n'
                "@pytest.fixture\ndef guard(): pass\n"},
        {OWNER: 'class pytest:\n    fixture = staticmethod(lambda f: f())\npytest_plugins = ["support"]\n'
                '@pytest.fixture\ndef guard(): raise __import__("unittest").SkipTest("no")\n'},
    ),
    "a function looked up by a computed name": (
        {**owner("def guard(): pass", 'globals()["gu" + "ard"]()')},
        {**owner(f"def guard(): {SKIP}", 'globals()["gu" + "ard"]()')},
    ),
    "a function looked up on the imported module itself": (
        {**owner("def guard(): pass", "import test_owner as me", 'getattr(me, "gu" + "ard")()')},
        {**owner(f"def guard(): {SKIP}", "import test_owner as me", 'getattr(me, "gu" + "ard")()')},
    ),
    "a function called by a replaced pytest.fixture": (
        {**owner("real = pytest.fixture", "pytest.fixture = lambda f: f()", "@pytest.fixture", "def guard(): pass", "pytest.fixture = real")},
        {**owner("real = pytest.fixture", "pytest.fixture = lambda f: f()", "@pytest.fixture", f"def guard(): {SKIP}", "pytest.fixture = real")},
    ),
    "a function found among live objects": (
        {**owner("skip = pytest.importorskip", "def guard(): pass", "import gc", FIND_GUARD)},
        {**owner("skip = pytest.importorskip", f"def guard(): {SKIP}", "import gc", FIND_GUARD)},
    ),
    "its own source, read through __file__": (
        {**owner("def helper(): return 'ready'", f'if "ready" not in open(__file__).read().split("if ")[0]: {SKIP}')},
        {**owner("def helper(): return 'late'", f'if "ready" not in open(__file__).read().split("if ")[0]: {SKIP}')},
    ),
    "its own source, read by its path": (
        {**owner("def helper(): return 'ready'", f'if "ready" not in open("{OWNER}").read().split("if ")[0]: {SKIP}')},
        {**owner("def helper(): return 'late'", f'if "ready" not in open("{OWNER}").read().split("if ")[0]: {SKIP}')},
    ),
    "its own source, read by a name it builds": (
        {**owner("def helper(): return 'ready'", "NAME = 'tests/owner/test_' + 'owner.py'",
                 f'if "ready" not in open(NAME).read().split("NAME")[0]: {SKIP}')},
        {**owner("def helper(): return 'late'", "NAME = 'tests/owner/test_' + 'owner.py'",
                 f'if "ready" not in open(NAME).read().split("NAME")[0]: {SKIP}')},
    ),
    "a class body": (
        {**owner("class TestMore:", "    ready = True")},
        {**owner("class TestMore:", f"    ready = {SKIP}")},
    ),
    "a default argument": (
        {**owner("def helper(value=None): return value")},
        {**owner(f"def helper(value={SKIP}): return value")},
    ),
    "an annotation": (
        {**owner("def helper(value: int): return value")},
        {**owner(f"def helper(value: {SKIP}): return value")},
    ),
    "a module it imports": ({**owner("import helpers")}, {"helpers.py": f"import pytest\n{SKIP}\n"}),
    "a module a function it calls imports": (
        {**owner("def load(): import helpers", "load()")},
        {"helpers.py": f"import pytest\n{SKIP}\n"},
    ),
    "a file it reads": (
        {**owner(f'if open("ready.txt").read() != "yes": {SKIP}')},
        {"ready.txt": "no"},
    ),
    "a file it declares": (
        {**owner("# gv:test-dependency: ready.txt", "import pathlib", "NAME = 'ready' + '.txt'",
                 f'if pathlib.Path(NAME).read_text() != "yes": {SKIP}')},
        {"ready.txt": "no"},
    ),
    "a file its sidecar declares": (
        {
            OWNER + ".gv-dependency.yaml": "dependencies:\n  - {inputs: [//ready.txt], kind: content, reason: Read while loading.}\n",
            **owner("import pathlib", "NAME = 'ready' + '.txt'",
                    f'if pathlib.Path(NAME).read_text() != "yes": {SKIP}'),
        },
        {"ready.txt": "no"},
    ),
    "a conftest that stops collecting it": (
        {"tests/owner/conftest.py": "collect_ignore = []\n"},
        {"tests/owner/conftest.py": 'collect_ignore = ["test_owner.py"]\n'},
    ),
    "the plugin it registers": ({}, {"support.py": "import pytest\n@pytest.fixture\ndef shared(): return 2\n"}),
    "a body the compiler rejects": ({}, {**owner("def helper():", "    nonlocal missing")}),
}  # fmt: skip


@pytest.mark.parametrize("trap", TRAPS)
def test_a_change_that_breaks_another_files_plugin_fixture_selects_that_file(
    repo: Path, config: ImpactConfig, cache: GraphCache, trap: str
) -> None:
    """INVARIANT: a test that fails because a plugin is no longer registered is always selected."""
    if trap == "an annotation" and sys.version_info >= (3, 14):
        pytest.skip("Python 3.14 evaluates annotations only when asked")
    before, after = TRAPS[trap]
    base = commit_files(repo, before)
    passed = session(repo, "tests")
    assert passed.returncode == 0, passed.stdout + passed.stderr
    head = commit_files(repo, after)
    broken = session(repo, "tests", "--continue-on-collection-errors")
    assert USER in broken.stdout.split("short test summary info")[1], broken.stdout + broken.stderr
    assert USER in affected(repo, base, head, config, cache).selected


def test_a_body_that_only_warns_still_selects_every_test_when_warnings_fail_the_import(
    repo: Path, config: ImpactConfig, cache: GraphCache
) -> None:
    """INVARIANT: under `-W error` a SyntaxWarning in an uncalled body also stops the registration."""
    base = commit(repo)
    head = commit_files(repo, {**owner("def helper(value):", '    return value is "a"')})
    broken = session(repo, "tests", "-W", "error", "--continue-on-collection-errors")
    assert f"ERROR {USER}" in broken.stdout, broken.stdout + broken.stderr
    assert USER in affected(repo, base, head, config, cache).selected


LOCAL_CHANGES: dict[str, tuple[dict[str, str | None], dict[str, str | None]]] = {
    "a test body": ({}, {OWNER: HEAD + "def test_owner(): assert 1 + 1 == 2\n"}),
    "a test body below prose that says modules and eval": (
        {OWNER: '"""Checks how modules eval."""\n' + FILES[OWNER]},
        {OWNER: '"""Checks how modules eval."""\n' + HEAD + "def test_owner(): assert 1 + 1 == 2\n"},
    ),
    "a test body in a module that names another test file": (
        {**owner("NAMES = ['test_other.py']", "def test_more(): assert NAMES")},
        {**owner("NAMES = ['test_other.py']", "def test_more(): assert NAMES != []")},
    ),
    "a test body in a module whose docstring names the file it tests": (
        {OWNER: '"""Tests of `tests/owner.py`."""\n' + FILES[OWNER]},
        {OWNER: '"""Tests of `tests/owner.py`."""\n' + HEAD + "def test_owner(): assert 1 + 1 == 2\n"},
    ),
    "a marked test body": (
        {**owner("@pytest.mark.parametrize('n', [1])", "def test_more(n): assert n")},
        {**owner("@pytest.mark.parametrize('n', [1])", "def test_more(n): assert n == 1")},
    ),
    "a fixture body": (
        {**owner("@pytest.fixture", "def local(): return 1")},
        {**owner("@pytest.fixture", "def local(): return 2")},
    ),
    "an async helper body": (
        {**owner("async def helper(): return 1")},
        {**owner("async def helper(): return 2")},
    ),
    "a new test": ({}, {**owner("def test_more(shared): assert shared")}),
    "a new annotated test": (
        {OWNER: "from __future__ import annotations\n" + FILES[OWNER]},
        {OWNER: "from __future__ import annotations\n" + FILES[OWNER] + "def test_more(shared: int) -> None: pass\n"},
    ),
    "a module only a test body imports": (
        {**owner("def test_more():", "    import helpers", "    assert helpers")},
        {"helpers.py": "READY = False\n"},
    ),
}


@pytest.mark.parametrize("change", LOCAL_CHANGES)
def test_a_change_only_the_registering_modules_own_tests_run_selects_only_it(
    repo: Path, config: ImpactConfig, cache: GraphCache, change: str
) -> None:
    """INVARIANT: no other test depends on a body that loading the module does not run."""
    before, after = LOCAL_CHANGES[change]
    base = commit_files(repo, before)
    head = commit_files(repo, after)
    assert session(repo, "tests").returncode == 0
    report = affected(repo, base, head, config, cache)
    assert (report.mode, report.selected) == ("scoped", [OWNER])


def test_every_registering_module_runs_beside_an_edited_one(
    repo: Path, config: ImpactConfig, cache: GraphCache
) -> None:
    """INVARIANT: a partial selection registers the same plugins as the whole suite."""
    second = "tests/test_second.py"
    base = commit_files(repo, {second: 'pytest_plugins = "support"\ndef test_second(shared): assert shared\n'})
    head = commit_files(repo, {OWNER: HEAD + "def test_owner(shared): assert shared == 1\n"})
    assert affected(repo, base, head, config, cache).selected == [OWNER, second]


@pytest.mark.parametrize("registered_by", ["conftest", "global module", "another test module"])
def test_a_registering_module_that_is_itself_a_plugin_keeps_its_whole_file_global(
    repo: Path, config: ImpactConfig, cache: GraphCache, registered_by: str
) -> None:
    """INVARIANT: a hook or fixture body of a module loaded as a plugin can affect every test."""
    write(repo, "tests/plugins/test_plugin.py", 'import pytest\npytest_plugins = ["support"]\n'
          "@pytest.fixture(autouse=True)\ndef each(): assert True\n")  # fmt: skip
    if registered_by == "conftest":
        write(repo, "conftest.py", 'pytest_plugins = ["tests.plugins.test_plugin"]\n')
    elif registered_by == "global module":
        config = config.model_copy(update={"global_modules": ["tests.plugins.test_plugin"]})
    else:
        write(repo, OWNER, 'pytest_plugins = ["tests.plugins.test_plugin"]\ndef test_owner(): pass\n')
    base = commit(repo)
    write(repo, "tests/plugins/test_plugin.py", 'import pytest\npytest_plugins = ["support"]\n'
          "@pytest.fixture(autouse=True)\ndef each(): assert False\n")  # fmt: skip
    head = commit(repo)
    assert affected(repo, base, head, config, cache).selected == cache.snapshot(repo, head, config).tests


def test_a_configured_dependency_of_the_registering_module_reaches_every_test(repo: Path, cache: GraphCache) -> None:
    """INVARIANT: an input declared in configuration may be one the module needs to load."""
    rule = DependencyRule(readers=[OWNER], inputs=["ready.txt"], reason="Read while loading.")
    config = ImpactConfig(test_roots=["tests"], dependencies=[rule])
    base = commit(repo)
    head = commit_files(repo, {"ready.txt": "no"})
    assert affected(repo, base, head, config, cache).selected == [OWNER, "tests/test_other.py", USER]


def test_a_file_reported_as_changed_outside_the_diff_counts_as_a_changed_registration(
    repo: Path, config: ImpactConfig, cache: GraphCache
) -> None:
    """INVARIANT: without two versions to compare, a registering module may register differently."""
    revision = commit(repo)
    assert USER in affected(repo, revision, revision, config, cache, [OWNER]).selected


def test_a_narrowed_settings_change_the_registering_module_reads_reaches_every_test(
    repo: Path, cache: GraphCache
) -> None:
    """INVARIANT: a registering module reached through a narrowed input may register differently."""
    scoped = NameScopedModule(file="flags.py", load_checks=["tests/test_other.py"], reason="Read name by name.")
    config = ImpactConfig(test_roots=["tests"], name_scoped_modules=[scoped])
    base = commit_files(repo, {"flags.py": "READY = True\n", **owner("import flags", f"if not flags.READY: {SKIP}")})
    head = commit_files(repo, {"flags.py": "READY = False\n"})
    report = affected(repo, base, head, config, cache)
    assert any("narrowed: it changes READY" in reason for reason in report.reasons)
    assert USER in report.selected


def test_a_bumped_own_version_the_registering_module_reads_reaches_every_test(repo: Path, cache: GraphCache) -> None:
    """INVARIANT: a manifest the module reads while loading still decides what it registers."""
    package = FirstPartyPackage(name="dep", repository="https://example.invalid/dep", import_prefix="dep")
    config = ImpactConfig(test_roots=["tests"], first_party_packages=[package])
    manifest = '[project]\nname = "app"\nversion = "{}"\n'
    read = f'if "1.0" not in open("pyproject.toml").read(): {SKIP}'
    lock = 'version = 1\n[[package]]\nname = "app"\nversion = "{}"\nsource = {{ virtual = "." }}\n'
    config = config.model_copy(update={"pytest_policy": {"pyproject.toml": _empty_policy()}})
    base = commit_files(repo, {"pyproject.toml": manifest.format("1.0"), "uv.lock": lock.format("1.0"), **owner(read)})
    head = commit_files(repo, {"pyproject.toml": manifest.format("2.0"), "uv.lock": lock.format("2.0")})
    report = affected(repo, base, head, config, cache)
    assert not any(reason.startswith("global input") for reason in report.reasons)
    assert USER in report.selected


def _empty_policy() -> str:
    return "44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a"


def test_explanations_attribute_every_test_to_a_changed_registration(
    repo: Path, config: ImpactConfig, cache: GraphCache
) -> None:
    """INVARIANT: the explanation names the registering module for exactly the tests it selects."""
    base = commit(repo)
    registration = commit_files(repo, {**owner("READY = True")})
    body = commit_files(repo, {OWNER: HEAD + "READY = True\ndef test_owner(): assert READY\n"})
    for before, after, tests in ((base, registration, 3), (registration, body, 1)):
        report = affected(repo, before, after, config, cache)
        explained = explain(
            repo, cache.snapshot(repo, before, config), cache.snapshot(repo, after, config), report, config
        )
        assert [(change.path, change.tests) for change in explained.changes] == [(OWNER, tests)]
        assert sum(route.tests for route in explained.routes if route.parent is None) == tests
        assert not any(route.kind == "unreached" for route in explained.routes)


def test_paths_through_a_registration_name_files(repo: Path, config: ImpactConfig, cache: GraphCache) -> None:
    """INVARIANT: a dependency path shows each file once, never a graph node's internal name."""
    snapshot = cache.snapshot(repo, commit_files(repo, {**owner("import helpers")}), config)
    assert explanation(snapshot, USER, "helpers.py") == [USER, OWNER, "helpers.py"]
    assert explanation(snapshot, USER, OWNER) == [USER, OWNER]
    assert registration_node(OWNER) in reachable(snapshot.edges, {USER})


def test_the_read_audit_reports_a_read_of_a_registering_module(
    repo: Path, config: ImpactConfig, cache: GraphCache
) -> None:
    """INVARIANT: depending on a registration does not declare a read of the module's file."""
    snapshot = cache.snapshot(repo, commit(repo), config)
    report = audit(snapshot, [AuditRecord(inputs={USER: [OWNER, "support.py"]})], config)
    assert [(read.test, read.input) for read in report.undeclared] == [(USER, OWNER)]


@pytest.mark.parametrize(
    "source",
    [
        "from tools import pytest\n@pytest.fixture\ndef f(): return 1\n",
        "from tools import *\n@pytest.fixture\ndef f(): return 1\n",
        "import tools as pytest\n@pytest.fixture\ndef f(): return 1\n",
        "pytest = tools\n@pytest.fixture\ndef f(): return 1\n",
        "def pytest(): pass\n@pytest.fixture\ndef f(): return 1\n",
        "try: pass\nexcept ValueError as pytest: pass\n@pytest.fixture\ndef f(): return 1\n",
        "match {}:\n    case {**pytest}: pass\n@pytest.fixture\ndef f(): return 1\n",
        "import pytest\npytest.mark.now = run\n@pytest.mark.now\ndef f(): return 1\n",
        "def f(): return 1\nSOURCES = list(HERE.glob('*'))\n",
        "import pytest\n@pytest.importorskip('x')\ndef f(): return 1\n",
        "@fixture\ndef f(): return 1\n",
        "def __getattr__(name): return 1\n",
        "def pytest_configure(): return 1\n",
        "def f(): return 1\nCALL = b'f'\n",
        "def f(): return 1\nREST = dir()\n",
        "import sys\ndef f(): return 1\nMODULES = getattr(sys, 'modules')\n",
        "def f(): return 1\nCALL = 'please f now'\n",
        "if True:\n    def f(): return 1\n",
    ],
)
def test_a_body_loading_the_module_might_run_is_kept(source: str) -> None:
    """INVARIANT: only a body proven not to run while the module loads is left out."""
    assert "return 1" in ast.unparse(registration_code(ast.parse(source), source.encode()))


@pytest.mark.parametrize(
    "header",
    ["def f(a: int): ", "def f(a=1): ", "def f(*, a=1): ", "def f() -> int: ", "def f(*a: int): ", "def f(**k: int): "],
)
def test_what_a_def_statement_evaluates_is_kept_without_its_body(header: str) -> None:
    """INVARIANT: defaults and eager annotations run while the module loads; the body does not."""
    source = header + "return 1"
    assert ast.unparse(registration_code(ast.parse(source), source.encode())).split() == [*header.split(), "pass"]


@pytest.mark.parametrize(
    "spelling, may_be_itself",
    [
        ("'tests/owner/test_owner.py'", True),
        ("'test_owner.py'", True),
        ("'test_' + 'owner.py'", True),
        ("'test_owner' + '.' + 'py'", True),
        ("b'TEST_OWNER.PY'", True),
        ("'tests\\\\owner\\\\test_owner.py'", True),
        ("'my owner.py'", True),
        ("'tests/owner.py'", False),
        ("'test_other.py'", False),
        ("'numpy'", False),
    ],
)
def test_a_module_that_may_be_naming_itself_keeps_its_whole_file(
    repo: Path, config: ImpactConfig, cache: GraphCache, spelling: str, may_be_itself: bool
) -> None:
    """INVARIANT: loading a module that can read its own source depends on all of it."""
    snapshot = cache.snapshot(repo, commit_files(repo, {**owner(f"NAME = {spelling}")}), config)
    assert (OWNER in snapshot.edges[registration_node(OWNER)]) is may_be_itself


def test_only_modules_that_register_plugins_record_a_registration() -> None:
    """INVARIANT: the registration digest follows the code that runs while loading, and nothing else."""
    first, second, third = (
        parse_source((HEAD + text).encode()).registration
        for text in ("def test_a(): pass\n", "def test_a(): assert 1\n\n# note\n", "X = 1\ndef test_a(): pass\n")
    )
    assert first and second and third
    assert first.digest == second.digest != third.digest
    assert parse_source(b"def test_a(): pass\n").registration is None
