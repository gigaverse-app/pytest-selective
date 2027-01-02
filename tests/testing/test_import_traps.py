"""
Package initializers and deferred imports that look unused and are not.

An import graph over-selects when a package's ``__init__.py`` re-exports everything or a function imports
on demand, and dropping those edges is tempting. Each trap is a change that breaks a test which never
names the changed module, first shown with a real pytest session, so dropping its edge would skip a
failing test. `tests/test_unrelated.py` never loads the package and must stay out every time.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from pytest_selective.impact_graph import GraphCache
from pytest_selective.impact_models import ImpactConfig
from pytest_selective.impact_selection import affected
from tests.testing.git_repo import commit, init, write

TEST = "tests/test_lib.py"
#: Trap to (files, the changed file, its new content).
TRAPS: dict[str, tuple[dict[str, str], str, str]] = {
    "a barrel imports a sibling that no longer loads": (
        {
            "lib/__init__.py": "from .groq import Groq\nfrom .base import Base\n",
            "lib/base.py": "class Base: pass\n",
            "lib/groq.py": "class Groq: pass\n",
            TEST: "from lib import Base\ndef test_base(): assert Base()\n",
        },
        "lib/groq.py",
        "class Groq(Missing): pass\n",
    ),
    "a barrel re-exports under another name": (
        {
            "lib/__init__.py": "from ._impl import _run as run\n",
            "lib/_impl.py": "def _run(): return 1\n",
            TEST: "import lib\ndef test_run(): assert lib.run() == 1\n",
        },
        "lib/_impl.py",
        "def _run(): return 2\n",
    ),
    "a parent initializer run by importing a submodule": (
        {
            "lib/__init__.py": "import os\nos.environ['LIB_MODE'] = 'one'\n",
            "lib/tool.py": "",
            TEST: "import os\nimport lib.tool\ndef test_mode(): assert os.environ['LIB_MODE'] == 'one'\n",
        },
        "lib/__init__.py",
        "import os\nos.environ['LIB_MODE'] = 'two'\n",
    ),
    "a submodule imported only for its side effect": (
        {
            "lib/__init__.py": "LIMITS = {}\nimport lib.defaults\n",
            "lib/defaults.py": "import lib\nlib.LIMITS['n'] = 1\n",
            TEST: "from lib import LIMITS\ndef test_limits(): assert LIMITS['n'] == 1\n",
        },
        "lib/defaults.py",
        "import lib\nlib.LIMITS['n'] = 2\n",
    ),
    "an initializer that replaces itself in sys.modules": (
        {
            "lib/__init__.py": "import sys\nfrom . import _facade\nsys.modules[__name__] = _facade.Facade()\n",
            "lib/_facade.py": "class Facade:\n    value = 1\n",
            TEST: "import lib\ndef test_value(): assert lib.value == 1\n",
        },
        "lib/_facade.py",
        "class Facade:\n    value = 2\n",
    ),
    "subclasses that register themselves": (
        {
            "lib/__init__.py": "from .base import Base\nfrom . import groq\n",
            "lib/base.py": "class Base:\n    kinds = []\n"
            "    def __init_subclass__(cls): Base.kinds.append(cls.__name__)\n",
            "lib/groq.py": "from .base import Base\nclass Groq(Base): pass\n",
            TEST: "from lib import Base\ndef test_kinds(): assert Base.kinds == ['Groq']\n",
        },
        "lib/groq.py",
        "from .base import Base\nclass Groq2(Base): pass\n",
    ),
    "a star import": (
        {
            "lib/__init__.py": "from .tools import *\n",
            "lib/tools.py": "VALUE = 1\n",
            TEST: "from lib import *\ndef test_value(): assert VALUE == 1\n",
        },
        "lib/tools.py",
        "VALUE = 2\n",
    ),
    "a module __getattr__ read by a computed name": (
        {
            "lib/__init__.py": "def __getattr__(name):\n    if name != 'Groq': raise AttributeError(name)\n"
            "    from .groq import Groq\n    return Groq\n",
            "lib/groq.py": "Groq = 1\n",
            TEST: "import lib\ndef test_groq(): assert getattr(lib, 'Gr' + 'oq') == 1\n",
        },
        "lib/groq.py",
        "Groq = 2\n",
    ),
    "a function that imports by a computed kind": (
        {
            "lib/__init__.py": "from .infer import infer\n",
            "lib/infer.py": "def infer(kind):\n    if kind == 'groq':\n"
            "        from .groq import Groq\n        return Groq\n",
            "lib/groq.py": "Groq = 1\n",
            "tests/kind.txt": "groq",
            TEST: "import pathlib, lib\nKIND = pathlib.Path(__file__).with_name('kind.txt').read_text()\n"
            "def test_infer(): assert lib.infer(KIND) == 1\n",
        },
        "lib/groq.py",
        "Groq = 2\n",
    ),
    "a method that imports, called through its base class": (
        {
            "lib/__init__.py": "from .search import Search\n",
            "lib/base.py": "class Base:\n    def run(self): return self._resolve()\n",
            "lib/search.py": "from .base import Base\nclass Search(Base):\n    def _resolve(self):\n"
            "        from .duck import find\n        return find()\n",
            "lib/duck.py": "def find(): return 1\n",
            TEST: "from lib import Search\ndef test_search(): assert Search().run() == 1\n",
        },
        "lib/duck.py",
        "def find(): return 2\n",
    ),
    "a conftest fixture that imports on demand": (
        {
            "lib/__init__.py": "",
            "lib/groq.py": "Groq = 1\n",
            "tests/conftest.py": "import pytest\n@pytest.fixture\ndef model():\n"
            "    from lib.groq import Groq\n    return Groq\n",
            TEST: "def test_model(model): assert model == 1\n",
        },
        "lib/groq.py",
        "Groq = 2\n",
    ),
    "importlib with a name from a table": (
        {
            "lib/__init__.py": "import importlib\nLAZY = {'groq': 'lib.groq'}\n"
            "def load(kind): return importlib.import_module(LAZY[kind])\n",
            "lib/groq.py": "Groq = 1\n",
            TEST: "import lib\ndef test_load(): assert lib.load('gr' + 'oq').Groq == 1\n",
        },
        "lib/groq.py",
        "Groq = 2\n",
    ),
    "a TYPE_CHECKING import run to resolve annotations": (
        {
            "lib/__init__.py": "",
            "lib/service.py": "from __future__ import annotations\nimport typing\nif typing.TYPE_CHECKING:\n"
            "    from .amounts import Amount\ndef pay(amount: Amount): pass\n",
            "lib/amounts.py": "Amount = int\n",
            TEST: "import typing\ndef test_hints(monkeypatch):\n"
            "    monkeypatch.setattr(typing, 'TYPE_CHECKING', True)\n    from lib.service import pay\n"
            "    assert typing.get_type_hints(pay) == {'amount': int}\n",
        },
        "lib/amounts.py",
        "Amount = str\n",
    ),
    "a model whose postponed annotations are evaluated": (
        {
            "lib/__init__.py": "from .order import Order\n",
            "lib/order.py": "from __future__ import annotations\nfrom pydantic import BaseModel\n"
            "from .amounts import Amount\nclass Order(BaseModel):\n    amount: Amount\n",
            "lib/amounts.py": "Amount = int\n",
            TEST: "from lib import Order\ndef test_order(): assert Order(amount=1).amount == 1\n",
        },
        "lib/amounts.py",
        "Amount = str\n",
    ),
}  # fmt: skip


def session(repo: Path, *paths: str) -> subprocess.CompletedProcess[str]:
    env = {key: value for key, value in os.environ.items() if not key.startswith("PYTEST_")}
    env.update(PYTEST_DISABLE_PLUGIN_AUTOLOAD="1", PYTHONDONTWRITEBYTECODE="1", PYTHONPATH=str(repo))
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-c", os.devnull, "--rootdir", str(repo), *paths],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


@pytest.mark.parametrize("trap", TRAPS)
def test_a_change_behind_a_barrel_or_deferred_import_selects_the_test_it_breaks(tmp_path: Path, trap: str) -> None:
    """INVARIANT: a test that fails on a change is selected, however indirectly it loads the changed file."""
    files, changed, content = TRAPS[trap]
    repo = tmp_path / "repo"
    init(repo)
    for path, text in files.items():
        write(repo, path, text)
    write(repo, "tests/test_unrelated.py", "def test_unrelated(): assert True\n")
    base = commit(repo)
    passed = session(repo, "tests")
    assert passed.returncode == 0, passed.stdout + passed.stderr
    write(repo, changed, content)
    head = commit(repo)
    assert session(repo, TEST).returncode != 0
    assert session(repo, "tests/test_unrelated.py").returncode == 0
    cache = GraphCache(tmp_path / "cache.db")
    try:
        selected = affected(repo, base, head, ImpactConfig(test_roots=["tests"]), cache).selected
    finally:
        cache.close()
    # A conftest above both tests is the one case where the unrelated test shares the dependency.
    expected = [TEST, "tests/test_unrelated.py"] if "tests/conftest.py" in files else [TEST]
    assert selected == expected
