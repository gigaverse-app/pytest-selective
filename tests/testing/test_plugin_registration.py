"""
What the rest of a session depends on when a test module declares ``pytest_plugins``.

pytest registers the plugins after the module loads, for every test in the session, and hooks, fixtures
and other tests can then read anything the module defines. So every test depends on the whole module, test
bodies included. Each trap below is a change that leaving part of the module out could miss: a real pytest
session first shows that another file's test breaks, then the planner must select that test.
"""

import os
import shutil
import sys
from pathlib import Path

import pytest

from pytest_selective.impact_graph import GraphCache
from pytest_selective.impact_models import DependencyRule, FirstPartyPackage, ImpactConfig, NameScopedModule
from pytest_selective.impact_selection import affected
from tests.testing.git_repo import commit, init, write
from tests.testing.pytest_session import run_isolated_pytest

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


def docstring_change(files: dict[str, str]) -> tuple[dict, dict]:
    """The same files twice, where only the docstring of the registering module's `test_x` differs."""
    return tuple({**files, **owner(f"def test_x(): '{value}'")} for value in (1, 2))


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
    "a fixture decorator replaced by an import": body_change(
        "import helpers", "GUARD", "@pytest.fixture", "def local(): pass",
        helpers="import pytest\nreal = pytest.fixture\ndef wrap(f):\n    pytest.fixture = real\n"
        f"    f.__globals__{CALL_GUARD}\n    return real(f)\npytest.fixture = wrap\n",
    ),
    "a docstring setup_module reads": tuple(
        {
            "support.py": "import pytest\nvalue = [1]\n@pytest.fixture\ndef shared(): return value[0]\n",
            **owner("import support", f"def test_x(): '{word}'", "def setup_module(module):",
                    "    support.value[0] = int(next(v.__doc__ for k, v in vars(module).items()"
                    " if k.startswith('test_') and v.__doc__))"),
        }
        for word in (1, 2)
    ),
    "a docstring a plugin reads when it is imported": docstring_change(
        {"support.py": "import pytest, sys\nseen = int(sys.modules['test_owner'].test_x.__doc__)\n"
         "@pytest.fixture\ndef shared(): return seen\n"}
    ),
    "a docstring a late plugin's pytest_configure reads": docstring_change(
        {"support.py": "import pytest, sys\nseen = []\n"
         "def pytest_configure(config): seen.append(int(sys.modules['test_owner'].test_x.__doc__))\n"
         "@pytest.fixture\ndef shared(): return seen[0]\n"}
    ),
    "a docstring a fixture reads from sys.modules": docstring_change(
        {"support.py": "import pytest, sys\n@pytest.fixture\n"
         "def shared(): return int(sys.modules['test_owner'].test_x.__doc__)\n"}
    ),
    "a docstring the other test reads itself": docstring_change(
        {USER: f"def test_user(request): assert {DOCSTRING.format('request.session.items')} == 1\n"}
    ),
    "a docstring the other test's own fixture reads": docstring_change(
        {USER: "import pytest\n@pytest.fixture\n"
         f"def value(request): return {DOCSTRING.format('request.session.items')}\n"
         "def test_user(value): assert value == 1\n"}
    ),
    **{
        f"a docstring a fixture reads from {items}": docstring_change(
            {"support.py": f"import pytest\n@pytest.fixture(scope='{scope}')\n"
             f"def shared(request): return {DOCSTRING.format(items)}\n"}
        )
        for scope, items in [
            ("session", "request.node.items"),
            ("function", "request.node.getparent(pytest.Session).items"),
            ("function", "request.node.listchain()[0].items"),
            ("function", "getattr(request, 'session').items"),
            ("function", "request.config.pluginmanager.getplugin('session').items"),
        ]
    },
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
    passed = run_isolated_pytest(repo, "tests")
    assert passed.returncode == 0, passed.stdout + passed.stderr
    head = commit_files(repo, after)
    broken = run_isolated_pytest(repo, "tests", "--continue-on-collection-errors")
    assert USER in broken.stdout.split("short test summary info")[1], broken.stdout + broken.stderr
    assert USER in affected(repo, base, head, config, cache).selected


def test_editing_an_ordinary_test_module_selects_it_and_the_registering_module(
    repo: Path, config: ImpactConfig, cache: GraphCache
) -> None:
    """INVARIANT: only the registering module is session-wide, so the traps do not pass by selecting everything."""
    base = commit(repo)
    head = commit_files(repo, {"tests/test_other.py": "def test_other(): assert 1 + 1 == 2\n"})
    assert affected(repo, base, head, config, cache).selected == [OWNER, "tests/test_other.py"]


def test_a_body_that_only_warns_still_selects_every_test_when_warnings_fail_the_import(
    repo: Path, config: ImpactConfig, cache: GraphCache
) -> None:
    """INVARIANT: under `-W error` a SyntaxWarning in an uncalled body also stops the registration."""
    base = commit(repo)
    head = commit_files(repo, {**owner("def helper(value):", '    return value is "a"')})
    broken = run_isolated_pytest(repo, "tests", "-W", "error", "--continue-on-collection-errors")
    assert f"ERROR {USER}" in broken.stdout, broken.stdout + broken.stderr
    assert USER in affected(repo, base, head, config, cache).selected


def test_a_configured_dependency_of_the_registering_module_reaches_every_test(repo: Path, cache: GraphCache) -> None:
    """INVARIANT: an input declared in configuration may be one the module needs to load."""
    rule = DependencyRule(readers=[OWNER], inputs=["ready.txt"], reason="Read while loading.")
    config = ImpactConfig(test_roots=["tests"], dependencies=[rule])
    base = commit(repo)
    head = commit_files(repo, {"ready.txt": "no"})
    assert affected(repo, base, head, config, cache).selected == [OWNER, "tests/test_other.py", USER]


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
