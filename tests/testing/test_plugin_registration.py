"""
What the rest of a session depends on when a test module declares ``pytest_plugins``.

pytest registers the plugins after the module loads, for every test in the session. So every test depends
on the whole module, unless each statement in it is on a short list that is known to run none of its
functions. Each trap below first shows with a real pytest session that another file's test breaks, then
requires that test to be selected.
"""

import ast
import os
import shutil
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
from pytest_selective.pytest_plugins import observes_tests, registration_code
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

#: Calls the module's `test_guard` without spelling its name, through any object that refers to it.
FIND_GUARD = (
    '[d["test_gu" + "ard"]() for d in gc.get_referrers(pytest.importorskip) '
    'if isinstance(d, dict) and "test_gu" + "ard" in d and "pytest_" + "plugins" in d]'
)


#: What a helper does with a function or class it is handed, to call its module's `test_guard`.
CALL_GUARD = '["test_gu" + "ard"]()'
MODULE_OF = "vars(sys.modules[{}.__module__])" + CALL_GUARD
#: Skips unless the text of `test_x` says ready; `{}` reads the module's source.
IF_NOT_READY = 'if "return \'re" + "ady\'" not in {}: ' + SKIP
#: Hands `shared` to every test, holding a value read from the docstring of the collected `test_x`.
DOCSTRING = "int(next(i.obj.__doc__ for i in {} if i.name == 'test_x'))"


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


def body_change(*lines: str, helpers: str = "") -> tuple[dict, dict]:
    """The same module twice, where only the body of `test_guard` starts to skip the module."""
    extra = {"helpers.py": helpers} if helpers else {}
    return tuple(
        {**extra, **owner(*(line.replace("GUARD", f"def test_guard(): {body}") for line in lines))}
        for body in ("pass", SKIP)
    )


def text_change(read: str, *imports: str, helpers: str = "") -> tuple[dict, dict]:
    """The same module twice, where only a string in a test body differs, and loading reads the source."""
    extra = {"helpers.py": helpers} if helpers else {}
    return tuple(
        {**extra, **owner(*imports, f"def test_x(): return_ = None; return '{word}'", IF_NOT_READY.format(read))}
        for word in ("ready", "later")
    )


TRAPS: dict[str, tuple[dict[str, str | None], dict[str, str | None]]] = {
    "the module starts skipping itself": ({}, {**owner(SKIP)}),
    "the module stops declaring the plugin": ({}, {OWNER: "def test_owner(): assert True\n"}),
    "the module is deleted": ({}, {OWNER: None}),
    "a function the module calls while loading": (
        {**owner("def test_guard(): pass", "test_guard()")},
        {**owner(f"def test_guard(): {SKIP}", "test_guard()")},
    ),
    "a function called through another function": (
        {**owner("def test_guard(): pass", "def outer(): test_guard()", "outer()")},
        {**owner(f"def test_guard(): {SKIP}", "def outer(): test_guard()", "outer()")},
    ),
    "a function its decorator calls": (
        {**owner("def now(f): return f()", "@now", "def test_guard(): pass")},
        {**owner("def now(f): return f()", "@now", f"def test_guard(): {SKIP}")},
    ),
    "a decorator under the name pytest": (
        {OWNER: 'class pytest:\n    fixture = staticmethod(lambda f: f())\npytest_plugins = ["support"]\n'
                "@pytest.fixture\ndef test_guard(): pass\n"},
        {OWNER: 'class pytest:\n    fixture = staticmethod(lambda f: f())\npytest_plugins = ["support"]\n'
                '@pytest.fixture\ndef test_guard(): raise __import__("unittest").SkipTest("no")\n'},
    ),
    "a function looked up by a computed name": (
        {**owner("def test_guard(): pass", 'globals()["test_gu" + "ard"]()')},
        {**owner(f"def test_guard(): {SKIP}", 'globals()["test_gu" + "ard"]()')},
    ),
    "a function looked up on the imported module itself": (
        {**owner("def test_guard(): pass", "import test_owner as me", 'getattr(me, "test_gu" + "ard")()')},
        {**owner(f"def test_guard(): {SKIP}", "import test_owner as me", 'getattr(me, "test_gu" + "ard")()')},
    ),
    "a function called by a replaced pytest.fixture": (
        {**owner("real = pytest.fixture", "pytest.fixture = lambda f: f()", "@pytest.fixture", "def test_guard(): pass", "pytest.fixture = real")},
        {**owner("real = pytest.fixture", "pytest.fixture = lambda f: f()", "@pytest.fixture", f"def test_guard(): {SKIP}", "pytest.fixture = real")},
    ),
    "a function found among live objects": (
        {**owner("skip = pytest.importorskip", "def test_guard(): pass", "import gc", FIND_GUARD)},
        {**owner("skip = pytest.importorskip", f"def test_guard(): {SKIP}", "import gc", FIND_GUARD)},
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
    "a test body the compiler rejects": ({}, {**owner("def test_x():", "    nonlocal missing")}),
    "a function reached through another's __globals__": body_change(
        "def outer(): pass", "GUARD", f"outer.__globals__{CALL_GUARD}"
    ),
    "a function reached through a method's __globals__": body_change(
        "class Outer:", "    def method(self): pass", "GUARD", f"Outer.method.__globals__{CALL_GUARD}"
    ),
    "a test that clears the declaration, called through a lambda": (
        {**owner("def test_x(): pass", '(lambda: 0).__globals__["test_" + "x"]()')},
        {**owner("def test_x(): pytest_plugins.clear()", '(lambda: 0).__globals__["test_" + "x"]()')},
    ),
    "its own source, read through __code__.co_filename": text_change("open((lambda: 0).__code__.co_filename).read()"),
    "its own source, found by os.fwalk": text_change(
        "''.join(open(f'{top}/{name}').read() for top, _, names, _ in os.fwalk('tests/owner') for name in names)",
        "import os",
    ),
    "its own source, searched by grep": text_change(
        "subprocess.run(['grep', '-rh', 'return_', 'tests/owner'], capture_output=True, text=True).stdout",
        "import subprocess",
    ),
    "its own source, searched by git grep": text_change(
        "subprocess.run(['git', 'grep', '-h', 'return_', 'tests/owner'], capture_output=True, text=True).stdout",
        "import subprocess",
    ),
    "its own source, scanned by a helper": text_change(
        "helpers.all_tests()",
        "import helpers",
        helpers="from pathlib import Path\n"
        "def all_tests(): return ''.join(p.read_text() for p in Path('tests').rglob('test_*.py'))\n",
    ),
    "its own source, scanned by an import that declares it": tuple(
        {"helpers.py": f"# gv:test-dependency: {OWNER}\nimport pytest\nfrom pathlib import Path\n"
         "TEXT = ''.join(p.read_text() for p in Path('tests').rglob('test_ow*.py'))\n"
         f"if 'ready' not in TEXT: {SKIP}\n",
         **owner("import helpers", f"def test_x(): return_ = '{word}'")}
        for word in ("ready", "later")
    ),
    "a base class whose __init_subclass__ reads sys.modules": body_change(
        "import helpers", "GUARD", "class Late(helpers.Base): pass",
        helpers=f"import sys\nclass Base:\n    def __init_subclass__(cls): {MODULE_OF.format('cls')}\n",
    ),
    "a class decorator that reads sys.modules": body_change(
        "import helpers", "GUARD", "@helpers.wrap", "class Late: pass",
        helpers=f"import sys\ndef wrap(cls):\n    {MODULE_OF.format('cls')}\n    return cls\n",
    ),
    "a function decorator that reads __globals__": body_change(
        "import helpers", "GUARD", "@helpers.wrap", "def late(): pass",
        helpers=f"def wrap(f):\n    f.__globals__{CALL_GUARD}\n    return f\n",
    ),
    "an imported module that walks the stack": body_change(
        "GUARD", "import helpers",
        helpers="import sys\nframe = sys._getframe()\nwhile frame:\n"
        "    if 'test_guard' in frame.f_globals: frame.f_globals['test_guard']()\n    frame = frame.f_back\n",
    ),
    "a fixture decorator replaced through an alias": body_change(
        "import pytest as pt", "real = pt.fixture", "pt.fixture = lambda f: f()", "@pytest.fixture", "GUARD",
        "pt.fixture = real",
    ),
    "a fixture decorator replaced by setattr": body_change(
        "real = pytest.fixture", 'setattr(pytest, "fixture", lambda f: f())', "@pytest.fixture", "GUARD",
        'setattr(pytest, "fixture", real)',
    ),
    "a docstring a collection hook reads": (
        {
            "support.py": "import pytest\nseen = []\n"
            f"def pytest_collection_modifyitems(items): seen.append({DOCSTRING.format('items')})\n"
            "@pytest.fixture\ndef shared(): return seen[0]\n",
            **owner("def test_x(): '1'"),
        },
        {**owner("def test_x(): '2'")},
    ),
    "a docstring a conftest's imported collection hook reads": (
        {
            "helpers.py": "seen = []\n"
            f"def pytest_collection_modifyitems(items): seen.append({DOCSTRING.format('items')})\n",
            "conftest.py": "from helpers import *\n",
            "support.py": "import pytest, helpers\n@pytest.fixture\ndef shared(): return helpers.seen[0]\n",
            **owner("def test_x(): '1'"),
        },
        {**owner("def test_x(): '2'")},
    ),
    "a docstring a fixture reads from the session": (
        {
            "support.py": "import pytest\n@pytest.fixture\n"
            f"def shared(request): return {DOCSTRING.format('request.session.items')}\n",
            **owner("def test_x(): '1'"),
        },
        {**owner("def test_x(): '2'")},
    ),
    **{
        f"{name} that updates a plugin's value": (
            {"support.py": "import pytest\nvalue = [1]\n@pytest.fixture\ndef shared(): return value[0]\n",
             "helpers.py": "import pytest\ndef wrapped(f): return pytest.fixture(autouse=True)(f)\n",
             **owner("import support", *lines, "    support.value[0] = 1")},
            {**owner("import support", *lines, "    support.value[0] = 2")},
        )
        for name, lines in {
            "an autouse fixture": ["@pytest.fixture(autouse=True)", "def each():"],
            "an autouse fixture named like a test": ["@pytest.fixture(autouse=True)", "def test_each():"],
            "an aliased fixture": ["from pytest import fixture as fx", "@fx(autouse=True)", "def each():"],
            "a helper-wrapped fixture": ["from helpers import wrapped", "@wrapped", "def test_each():"],
            "setup_module": ["def setup_module():"],
            "teardown_module": ["def teardown_module():"],
            "setup_function": ["def setup_function():"],
            "a class's setup_method": ["class TestMore:", "  def test_more(self): pass", "  def setup_method(self):"],
            "pytest_generate_tests": ["def pytest_generate_tests(metafunc):"],
            "a helper a fixture calls": ["@pytest.fixture(autouse=True)", "def each(): change()", "def change():"],
        }.items()
    },
}  # fmt: skip


@pytest.mark.parametrize("trap", TRAPS)
def test_a_change_that_breaks_another_files_plugin_fixture_selects_that_file(
    repo: Path, config: ImpactConfig, cache: GraphCache, trap: str
) -> None:
    """INVARIANT: a test that fails because a plugin is no longer registered is always selected."""
    if trap == "an annotation" and sys.version_info >= (3, 14):
        pytest.skip("Python 3.14 evaluates annotations only when asked")
    if trap.endswith("os.fwalk") and not hasattr(os, "fwalk"):
        pytest.skip("this system has no os.fwalk")
    if trap.endswith("by grep") and not shutil.which("grep"):
        pytest.skip("this system has no grep")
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
    "a test body beside pytest.param and a marked module": (
        {
            **owner(
                "pytestmark = pytest.mark.filterwarnings('ignore')",
                "@pytest.mark.parametrize('n', [pytest.param(1, id='one')])",
                "def test_more(n): assert n",
            )
        },
        {
            **owner(
                "pytestmark = pytest.mark.filterwarnings('ignore')",
                "@pytest.mark.parametrize('n', [pytest.param(1, id='one')])",
                "def test_more(n): assert n == 1",
            )
        },
    ),
    "a test body beside a fixture, a setup function and a class": (
        {
            **owner(
                "LIMITS = {'low': -1}",
                "@pytest.fixture",
                "def local(): return LIMITS",
                "def setup_module(): pass",
                "class TestMore:",
                "    def test_it(self): pass",
                "async def helper(): pass",
                "def test_more(local): pass",
            )
        },
        {
            **owner(
                "LIMITS = {'low': -1}",
                "@pytest.fixture",
                "def local(): return LIMITS",
                "def setup_module(): pass",
                "class TestMore:",
                "    def test_it(self): pass",
                "async def helper(): pass",
                "def test_more(local): assert local",
            )
        },
    ),
    "a test body below a conftest whose hooks run before collection": (
        {"conftest.py": "def pytest_addoption(parser): pass\ndef pytest_configure(config): pass\n"},
        {OWNER: HEAD + "def test_owner(): assert 1 + 1 == 2\n"},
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
    """INVARIANT: no other test depends on a test body when nothing session-wide can run or read it."""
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


@pytest.mark.parametrize(
    "declaration",
    [
        {**owner("# gv:test-dependency: ready.txt")},
        {OWNER + ".gv-dependency.yaml": "dependencies:\n  - {inputs: [//ready.txt], kind: content, reason: Read.}\n"},
        {**owner('def helper(): return open("ready.txt").read()')},
    ],
    ids=["comment", "sidecar", "literal read"],
)
def test_an_input_of_a_narrowed_registering_module_reaches_every_test(
    repo: Path, config: ImpactConfig, cache: GraphCache, declaration: dict[str, str]
) -> None:
    """INVARIANT: narrowing a module keeps the inputs it declares, or that its kept code reads, session-wide."""
    base = commit_files(repo, declaration)
    assert OWNER in cache.snapshot(repo, base, config).registrations
    head = commit_files(repo, {"ready.txt": "no"})
    assert USER in affected(repo, base, head, config, cache).selected


def test_a_collection_hook_that_appears_makes_the_registering_module_global_again(
    repo: Path, config: ImpactConfig, cache: GraphCache
) -> None:
    """INVARIANT: a tree with a hook that can read test functions narrows none of its registering modules."""
    narrowed = cache.snapshot(repo, commit(repo), config)
    hooked = cache.snapshot(repo, commit_files(repo, {"conftest.py": "def pytest_itemcollected(item): pass\n"}), config)
    assert (list(narrowed.registrations), list(hooked.registrations)) == ([OWNER], [])
    assert narrowed.plugin_tests == hooked.plugin_tests == [OWNER]
    assert OWNER not in narrowed.edges[USER]
    assert OWNER in hooked.edges[USER]


def test_a_file_reported_as_changed_outside_the_diff_counts_as_a_changed_registration(
    repo: Path, config: ImpactConfig, cache: GraphCache
) -> None:
    """INVARIANT: without two versions to compare, a registering module may register differently."""
    revision = commit(repo)
    assert USER in affected(repo, revision, revision, config, cache, [OWNER]).selected


@pytest.mark.parametrize("read", ["from flags import READY", f"import flags\nif not flags.READY: {SKIP}"])
def test_a_narrowed_settings_change_the_registering_module_reads_reaches_every_test(
    repo: Path, cache: GraphCache, read: str
) -> None:
    """INVARIANT: a registering module reached through a narrowed input may register differently."""
    scoped = NameScopedModule(file="flags.py", load_checks=["tests/test_other.py"], reason="Read name by name.")
    config = ImpactConfig(test_roots=["tests"], name_scoped_modules=[scoped])
    base = commit_files(repo, {"flags.py": "READY = True\n", **owner(read)})
    head = commit_files(repo, {"flags.py": "READY = False\n"})
    report = affected(repo, base, head, config, cache)
    assert any("narrowed: it changes READY" in reason for reason in report.reasons)
    assert USER in report.selected


@pytest.mark.parametrize(
    "read",
    [
        'def helper(): return open("pyproject.toml").read()',
        f'if "1.0" not in open("pyproject.toml").read(): {SKIP}',
    ],
)
def test_a_bumped_own_version_the_registering_module_reads_reaches_every_test(
    repo: Path, cache: GraphCache, read: str
) -> None:
    """INVARIANT: a manifest the module reads while loading still decides what it registers."""
    package = FirstPartyPackage(name="dep", repository="https://example.invalid/dep", import_prefix="dep")
    config = ImpactConfig(test_roots=["tests"], first_party_packages=[package])
    manifest = '[project]\nname = "app"\nversion = "{}"\n'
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
    "statement",
    [
        "run()",
        "VALUE = run()",
        "VALUE = helpers.value",
        "VALUE = helpers['value']",
        "VALUE = [helpers.value]",
        "VALUE = {**helpers}",
        "VALUE = {'a': run()}",
        "VALUE = not helpers",
        "VALUE = -helpers",
        "VALUE = f'{helpers}'",
        "VALUE = lambda: 0",
        "VALUE = pytest.importorskip('x')",
        "VALUE = pytest.mark.skipif(run(), reason='x')",
        "VALUE = pytest.mark.skipif(*helpers)",
        "VALUE = pytest.mark.parametrize('n', [1], ids=run)",
        "VALUE = pytest.mark.a.b",
        "VALUE: helpers.Kind = 1",
        "VALUE += 1",
        "helpers.value = 1",
        "pytest.mark.now = 1",
        "pytest = 1",
        "__test__ = False",
        "pytest_collection_modifyitems = 1",
        "from helpers import *",
        "from helpers import pytest",
        "from helpers import pytest_runtest_setup",
        "from helpers import __getattr__",
        "import helpers as pytest",
        "def test_first(): pass\nimport helpers",
        "class First: pass\nimport helpers",
        "if True: pass",
        "try: pass\nexcept ValueError: pass",
        "with helpers: pass",
        "for _ in (): pass",
        "del helpers",
        "def __getattr__(name): pass",
        "def pytest_runtest_setup(): pass",
        "def pytest(): pass",
        "def helper(value=run()): pass",
        "def helper(*, value=run()): pass",
        "def helper(value: list[int]): pass",
        "def helper() -> helpers.Kind: pass",
        "@helpers.wrap\ndef helper(): pass",
        "@fixture\ndef helper(): pass",
        "@pytest.hookimpl\ndef helper(): pass",
        "class TestMore(Base): pass",
        "class TestMore(metaclass=Meta): pass",
        "@dataclass\nclass TestMore: pass",
        "class TestMore:\n    value = run()",
        "class TestMore:\n    import helpers",
        "def helper(): test_body()",
        "def helper(): return getattr(helpers, 'test_body')",
        "def helper():\n    return b'test_body'",
        "@pytest.mark.usefixtures('test_body')\ndef test_more(): pass",
        "def helper(value): return value is 'a'",
    ],
)
def test_a_module_with_a_statement_outside_the_allow_list_is_not_narrowed(statement: str) -> None:
    """INVARIANT: one statement not known to be harmless keeps the whole module a dependency of every test."""
    source = f"{HEAD}{statement}\ndef test_body(): pass\n"
    assert registration_code(ast.parse(source), source.encode()) is None


@pytest.mark.skipif(sys.version_info < (3, 12), reason="older Pythons have no type parameters")
@pytest.mark.parametrize("statement", ["def helper[T](): pass", "class TestMore[T]: pass", "type Value = int"])
def test_a_module_with_type_parameters_is_not_narrowed(statement: str) -> None:
    """INVARIANT: newer syntax is outside the allow-list until it is added."""
    source = f"{HEAD}{statement}\ndef test_body(): pass\n"
    assert registration_code(ast.parse(source), source.encode()) is None


@pytest.mark.parametrize(
    "header",
    [
        "def test_f(a: int): ",
        "def test_f(a=1): ",
        "def test_f(*, a=1): ",
        "def test_f() -> None: ",
        "def test_f(*a: int): ",
        "def test_f(**k: pytest.Config): ",
        "@pytest.mark.slow\ndef test_f(): ",
        "@pytest.mark.parametrize('n', [pytest.param(1, marks=pytest.mark.slow)])\nasync def test_f(n): ",
    ],
)
def test_what_a_def_statement_evaluates_is_kept_without_its_body(header: str) -> None:
    """INVARIANT: decorators, defaults and eager annotations run while the module loads; the body does not."""
    source = header + "return 1"
    code = registration_code(ast.parse(source), source.encode())
    assert code and ast.unparse(code) == ast.unparse(ast.parse(header + "pass"))


@pytest.mark.parametrize(
    "code, observes",
    [
        ("def pytest_collection_modifyitems(items): pass", True),
        ("class Plugin:\n    def pytest_itemcollected(self, item): pass", True),
        ("from hooks import pytest_runtest_setup", True),
        ("from hooks import run as pytest_runtest_setup", True),
        ("pytest_runtest_setup = run", True),
        ("module.pytest_runtest_setup = run", True),
        ("Plugin = SimpleNamespace(pytest_runtest_setup=run)", True),
        ("Plugin = type('P', (), {'pytest_runtest_setup': run})", True),
        ("@pytest.hookimpl(specname='pytest_runtest_setup')\ndef each(item): pass", True),
        ("def shared(request): return request.session.items", True),
        ("def pytest_addoption(parser): pass\ndef pytest_configure(config): pass", False),
        ("import pytest_mock\nfrom pytest_mock import MockerFixture\nX = pytest_mock.plugin", False),
        ("pytest_plugins = ['pytest_mock']", False),
        ("'Explains pytest_runtest_setup.'\nrun(**options)", False),
        ("@pytest.fixture(scope='session')\ndef shared(): pass", False),
    ],
)
def test_session_wide_code_that_can_read_test_functions_is_recognized(code: str, observes: bool) -> None:
    """INVARIANT: every way to define a hook that receives tests counts, and hooks that never see one do not."""
    assert observes_tests(ast.parse(code), ["pytest_mock"]) is observes


def test_only_modules_that_register_plugins_record_a_registration() -> None:
    """INVARIANT: the registration digest follows the code that runs while loading, and nothing else."""
    first, second, third = (
        parse_source((HEAD + text).encode()).registration
        for text in ("def test_a(): pass\n", "def test_a(): assert 1\n\n# note\n", "X = 1\ndef test_a(): pass\n")
    )
    assert first and second and third
    assert first.digest == second.digest != third.digest
    assert parse_source(b"def test_a(): pass\n").registration is None
