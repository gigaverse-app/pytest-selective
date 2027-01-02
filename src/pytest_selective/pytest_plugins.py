"""Static pytest plugin declarations, without importing application code.

pytest accepts a comma-separated string or a sequence of names. Computed
declarations stay unknown: dropping them could silently exclude affected tests.
"""

import ast
import re
import warnings
from collections.abc import Iterator

from pytest_selective.ast_imports import parse_ast


def registers_plugins(source: bytes) -> bool:
    """Whether collecting this module may change the session's plugins."""
    if b"pytest_plugins" not in source:
        return False
    try:
        names = declared_plugins(parse_ast(source))
    except (SyntaxError, ValueError):
        return True
    return names is None or bool(names)


def _statements(tree: ast.AST) -> Iterator[ast.stmt]:
    pending = list(reversed(getattr(tree, "body", [])))
    while pending:
        node = pending.pop()
        if isinstance(node, ast.stmt):
            yield node
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        for field in ("finalbody", "orelse", "handlers", "cases", "body"):
            pending.extend(reversed(getattr(node, field, [])))


def _value(node: ast.expr) -> str | list[str] | None:
    if isinstance(node, ast.Constant):
        if isinstance(node.value, str):
            return node.value
        if node.value is None:
            return []
    if isinstance(node, (ast.List, ast.Tuple)):
        if all(isinstance(item, ast.Constant) and isinstance(item.value, str) for item in node.elts):
            return [item.value for item in node.elts]
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _value(node.left), _value(node.right)
        if isinstance(left, str) and isinstance(right, str):
            return left + right
        if isinstance(left, list) and isinstance(right, list):
            return left + right
    return None


def _name(node: ast.AST) -> bool:
    return isinstance(node, ast.Name) and node.id == "pytest_plugins"


def _mentions(node: ast.AST) -> bool:
    return any(_name(child) for child in ast.walk(node))


def declared_plugins(tree: ast.Module) -> list[str] | None:
    """Union module-scope declarations across branches; None means unproven.

    Reassignments retain old candidates conservatively. Function/class locals
    are not module declarations. Plugins may recursively register other plugins.
    """
    result: set[str] = set()
    for statement in _statements(tree):
        value: ast.expr | None = None
        append = False
        if isinstance(statement, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            targets = statement.targets if isinstance(statement, ast.Assign) else [statement.target]
            if any(not _name(target) and _mentions(target) for target in targets):
                return None
            if any(_name(target) for target in targets):
                if len(targets) != 1:
                    return None  # Another binding can mutate the same list.
                value = statement.value
                if isinstance(statement, ast.AugAssign) and not isinstance(statement.op, ast.Add):
                    return None
            elif statement.value is not None and _mentions(statement.value):
                return None  # Escaped through an alias or arbitrary callback.
        elif isinstance(statement, ast.Expr) and isinstance(call := statement.value, ast.Call):
            if isinstance(call.func, ast.Attribute) and _name(call.func.value):
                if call.func.attr not in {"append", "extend"} or len(call.args) != 1 or call.keywords:
                    return None
                value = call.args[0]
                append = call.func.attr == "append"
            elif _mentions(call):
                return None
        elif isinstance(statement, ast.Expr) and _mentions(statement.value):
            return None
        elif isinstance(statement, (ast.For, ast.AsyncFor)) and _mentions(statement.target):
            return None
        elif isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if statement.name == "pytest_plugins":
                return None
        elif isinstance(statement, (ast.Import, ast.ImportFrom)):
            if any((alias.asname or alias.name) == "pytest_plugins" for alias in statement.names):
                return None
        if value is None:
            continue
        names = _value(value)
        if names is None or (append and not isinstance(names, str)):
            return None
        result.update([names] if append else names.split(",") if isinstance(names, str) else names)
    return sorted(result)


#: Ways code that runs while a module loads can reach one of its functions without naming it.
_NAMESPACE_ACCESS = frozenset(
    """
    __builtins__ __dict__ __import__ __loader__ __name__ __spec__ _current_frames _getframe currentframe dir eval
    exec exec_module f_globals f_locals get_objects get_referrers getmembers getmodule globals import_module
    load_module locals modules reload resolve_name run_module run_path stack vars walk_stack
    """.split()
)
#: Ways it can read the module's own source, where every function body shows.
_SOURCE_ACCESS = frozenset(
    """
    __file__ findsource getfile getline getlines getsource getsourcefile getsourcelines glob iglob iterdir listdir
    rglob scandir walk
    """.split()
)


def _inert_decorator(decorator: ast.expr) -> bool:
    """``pytest.fixture`` and ``pytest.mark.*`` record the function they decorate and never call it."""
    target = decorator.func if isinstance(decorator, ast.Call) else decorator
    parts: list[str] = []
    while isinstance(target, ast.Attribute):
        parts.insert(0, target.attr)
        target = target.value
    return isinstance(target, ast.Name) and target.id == "pytest" and (parts == ["fixture"] or parts[:1] == ["mark"])


def _binds_only_pytest(tree: ast.Module) -> bool:
    """Whether the name ``pytest`` can only be the package here, so `_inert_decorator` may trust it."""
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                if alias.name == "*" or (
                    (alias.asname or alias.name) == "pytest"
                    and not (isinstance(node, ast.Import) and alias.name == "pytest")
                ):
                    return False
        elif isinstance(node, (ast.Name, ast.Attribute)) and not isinstance(node.ctx, ast.Load):
            # Replacing `pytest.fixture` changes what decorating does as much as rebinding `pytest`.
            while isinstance(node, ast.Attribute):
                node = node.value
            if isinstance(node, ast.Name) and node.id == "pytest":
                return False
        elif not isinstance(node, ast.alias) and "pytest" in (getattr(node, "name", None), getattr(node, "rest", None)):
            # A definition, an exception handler or a match pattern binds the name without an ast.Name.
            return False
    return True


def _compiles_silently(source: bytes) -> bool:
    """
    Whether importing ``source`` gets past the compiler, warnings included.

    ``ast.parse`` accepts a misplaced ``nonlocal``, and a body alone can raise a ``SyntaxWarning`` that
    ``filterwarnings = error`` turns into a failed import. Either one stops the module registering anything.
    """
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            compile(source, "<registration>", "exec", dont_inherit=True)
    except (SyntaxError, ValueError, RecursionError, Warning):
        return False
    return True


def _text(value: str | bytes) -> str:
    return value if isinstance(value, str) else value.decode("latin-1")


def _reaches_bodies(names: set[str]) -> bool:
    """Whether code spelling ``names`` can find a function, or its source, without naming the function."""
    return bool(names & (_NAMESPACE_ACCESS | _SOURCE_ACCESS))


def _mentioned(tree: ast.Module) -> tuple[set[str], set[str]]:
    """
    Names the code could look up, and every word in it.

    An identifier or a string can name an attribute, so ``"sys.modules"`` counts as both of its names. A
    string with spaces is prose or source text, which needs ``exec`` to run; its words only count as words.
    """
    names: set[str] = set()
    words: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
        elif isinstance(node, ast.alias):
            names.update(node.name.split("."))
        elif isinstance(node, ast.Constant) and isinstance(node.value, (str, bytes)):
            text = _text(node.value)
            found = re.findall(r"\w+", text)
            words.update(found)
            if not re.search(r"\s", text):
                names.update(found)
    return names, names | words


def registration_code(tree: ast.Module, source: bytes) -> ast.Module:
    """
    The part of a module that decides whether importing it registers its ``pytest_plugins``.

    pytest registers them once the module has loaded, so a test that uses such a plugin depends on
    everything that runs while it loads: a failure there, or a module-level skip, leaves the plugin out.
    It does not depend on the body of a function nothing calls during that time. Only such bodies are
    removed here, from top-level functions that loading the module neither names nor can look up, and
    whose decorators only record them. Everything else, class bodies included, stays.

    Returns ``tree`` itself when that cannot be proven.
    """
    if not _compiles_silently(source):
        return tree
    trusted = _binds_only_pytest(tree)
    bodies = {
        index: node
        for index, node in enumerate(tree.body)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and not node.name.startswith(("__", "pytest_"))
        and (not node.decorator_list or (trusted and all(map(_inert_decorator, node.decorator_list))))
    }
    lazy_annotations = any(
        isinstance(node, ast.ImportFrom)
        and node.module == "__future__"
        and any(alias.name == "annotations" for alias in node.names)
        for node in tree.body
    )
    while True:
        statements: list[ast.stmt] = []
        for index, node in enumerate(tree.body):
            if index not in bodies:
                statements.append(node)
            elif header := _header(bodies[index], lazy_annotations):
                statements.append(header)
        view = ast.Module(body=statements, type_ignores=[])
        names, words = _mentioned(view)
        if _reaches_bodies(names):
            return tree
        called = {index for index, node in bodies.items() if node.name in words}
        if not called:
            return view
        # A function that runs while the module loads can call others, so look again with its body in.
        for index in called:
            del bodies[index]


def python_file_names(code: ast.Module) -> list[str]:
    """
    Every caseless ``.py`` name the code's strings spell, as an ending of ``/<path>``.

    ``/a.py`` is a whole name, because a separator comes before it in the string. ``a.py`` may be the end
    of a longer one that the code builds, as in ``"test_" + "a.py"``. A module that could be building its
    own name may read its own source, and its bodies with it.
    """
    return sorted(
        {
            ("/" if separator else "") + name
            for node in ast.walk(code)
            if isinstance(node, ast.Constant) and isinstance(node.value, (str, bytes))
            for separator, name in re.findall(r"([/\\]?)([\w.-]*py)\b", _text(node.value).casefold())
        }
    )


def _header(node: ast.FunctionDef | ast.AsyncFunctionDef, lazy_annotations: bool) -> ast.stmt | None:
    """
    What executing the ``def`` itself evaluates, or None when that is only binding its name.

    Decorators and defaults run when the module loads, and so do annotations without the
    ``annotations`` future import.
    """
    arguments = node.args
    annotated = bool(node.returns) or any(
        argument is not None and argument.annotation is not None
        for argument in (
            *arguments.posonlyargs,
            *arguments.args,
            *arguments.kwonlyargs,
            arguments.vararg,
            arguments.kwarg,
        )
    )
    if (
        not node.decorator_list
        and not arguments.defaults
        and not any(arguments.kw_defaults)
        and not getattr(node, "type_params", None)
        and (lazy_annotations or not annotated)
    ):
        return None
    fields = {name: value for name, value in ast.iter_fields(node) if name != "body"}
    header = type(node)(**fields, body=[ast.Pass()])
    return ast.copy_location(header, node)
