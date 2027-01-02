"""Static pytest plugin declarations, without importing application code.

pytest accepts a comma-separated string or a sequence of names. Computed
declarations stay unknown: dropping them could silently exclude affected tests.
"""

import ast
import re
import warnings
from collections.abc import Iterable, Iterator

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


#: Names pytest gives a meaning to. Only the declaration itself may bind one in a module that is narrowed.
_SPECIAL = ("__", "pytest_")
#: Hooks that run before collection or after the last test, so no test function can change what they do.
_BLIND_HOOKS = frozenset({"pytest_addoption", "pytest_configure", "pytest_plugins", "pytest_unconfigure"})


def _pytest_name(node: ast.expr) -> str:
    """``mark.skip`` for ``pytest.mark.skip``, and nothing for an expression that is not such a name."""
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.insert(0, node.attr)
        node = node.value
    return ".".join(parts) if isinstance(node, ast.Name) and node.id == "pytest" else ""


def _inert(node: ast.expr) -> bool:
    """Whether evaluating ``node`` runs nothing but pytest's own recording of marks, parameters and fixtures."""
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return all(map(_inert, node.elts))
    if isinstance(node, ast.Dict):
        return all(key is not None and _inert(key) for key in node.keys) and all(map(_inert, node.values))
    if isinstance(node, ast.UnaryOp):
        return isinstance(node.op, ast.USub) and isinstance(node.operand, ast.Constant)
    if isinstance(node, ast.Call):
        return _records(node.func) and all(map(_inert, [*node.args, *(keyword.value for keyword in node.keywords)]))
    return isinstance(node, ast.Constant) or _records(node)


def _records(node: ast.expr) -> bool:
    name = _pytest_name(node)
    return name in {"fixture", "param"} or bool(re.fullmatch(r"mark\.\w+", name))


def _inert_annotation(node: ast.expr | None) -> bool:
    """A bare name, a constant or a pytest type. Subscripts and ``|`` call methods of whatever they apply to."""
    return node is None or isinstance(node, (ast.Name, ast.Constant)) or bool(_pytest_name(node))


def _plain(name: str) -> bool:
    return name != "pytest" and not name.startswith(_SPECIAL)


def _inert_statement(node: ast.stmt, lazy_annotations: bool, after_definition: bool) -> bool:
    """
    Whether executing ``node`` while the module loads is known to run none of the module's own functions.

    This is an allow-list. A call, a base class, a decorator, an attribute or any syntax not named here may
    run code that finds a function through its globals, `sys.modules` or the source file.
    """
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        # An imported module can look at its importer, so nothing may be defined there yet.
        return not after_definition and all(
            (isinstance(node, ast.Import) and not alias.asname and alias.name.split(".")[0] == "pytest")
            or (alias.name != "*" and _plain(alias.asname or alias.name))
            for alias in node.names
        )
    if isinstance(node, (ast.Assign, ast.AnnAssign)):
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        return (
            all(isinstance(name, ast.Name) and (_plain(name.id) or name.id == "pytest_plugins") for name in targets)
            and (node.value is None or _inert(node.value))
            and (isinstance(node, ast.Assign) or lazy_annotations or _inert_annotation(node.annotation))
        )
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return (
            _plain(node.name)
            and not getattr(node, "type_params", None)
            and all(map(_inert, node.decorator_list))
            and all(map(_inert, [*node.args.defaults, *filter(None, node.args.kw_defaults)]))
            and (lazy_annotations or all(map(_inert_annotation, _annotations(node))))
        )
    if isinstance(node, ast.ClassDef):
        return (
            _plain(node.name)
            and not (node.bases or node.keywords or getattr(node, "type_params", None))
            and all(map(_inert, node.decorator_list))
            and all(_inert_statement(child, lazy_annotations, True) for child in node.body)
        )
    return isinstance(node, ast.Pass) or (isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant))


def _compiles_silently(source: bytes) -> bool:
    """
    Whether this Python gets ``source`` past the compiler, warnings included.

    ``ast.parse`` accepts a misplaced ``nonlocal``, and a body alone can raise a ``SyntaxWarning`` that
    ``filterwarnings = error`` turns into a failed import. Either one stops the module registering anything.
    Syntax that only the Python running the tests rejects is not seen here.
    """
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            compile(source, "<registration>", "exec", dont_inherit=True)
    except (SyntaxError, ValueError, RecursionError, Warning):
        return False
    return True


def _words(nodes: Iterable[ast.AST]) -> set[str]:
    """Every identifier in ``nodes``, and every word of their strings."""
    return {
        word
        for node in nodes
        for _, value in ast.iter_fields(node)
        if isinstance(value, (str, bytes))
        for word in re.findall(r"\w+", value if isinstance(value, str) else value.decode("latin-1"))
    }


def registration_code(tree: ast.Module, source: bytes) -> ast.Module | None:
    """
    A plugin-declaring test module without the test bodies that cannot affect what it registers.

    pytest registers ``pytest_plugins`` once the module has loaded, so every other test depends on all that
    runs while it loads. When each statement is one `_inert_statement` allows, that is known to run no
    function of the module, and the bodies of its top-level ``test_*`` functions are left out. Fixtures,
    setup functions, helpers and classes stay whole: pytest runs or reads some of them for the session.

    Returns None when any statement is outside that list, or when the kept code names a test.
    """
    if not _compiles_silently(source):
        return None
    lazy_annotations = any(
        isinstance(node, ast.ImportFrom)
        and node.module == "__future__"
        and any(alias.name == "annotations" for alias in node.names)
        for node in tree.body
    )
    after_definition = False
    statements: list[ast.stmt] = []
    tests: set[str] = set()
    kept: list[ast.AST] = []
    for node in tree.body:
        if not _inert_statement(node, lazy_annotations, after_definition):
            return None
        after_definition |= isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name.startswith("test_")
            and not any("fixture" in _words(ast.walk(decorator)) for decorator in node.decorator_list)
        ):
            tests.add(node.name)
            if header := _header(node, lazy_annotations):
                statements.append(header)
                kept.extend(child for child in ast.walk(header) if child is not header)
        else:
            statements.append(node)
            kept.extend(ast.walk(node))
    return None if tests & _words(kept) else ast.Module(body=statements, type_ignores=[])


def observes_tests(tree: ast.Module, plugins: list[str]) -> bool:
    """
    Whether a session-wide file holding this code may look at the session's test functions.

    A hook that runs during or after collection can read any collected function: its docstring, its marks,
    its code. So can a fixture, through ``request.session``. Any name that could be such a hook counts,
    wherever it is defined, imported, passed or spelled as a string, other than a name in ``plugins``.
    """
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            if node.attr == "session":
                return True
            if isinstance(node.ctx, ast.Store):
                names.add(node.attr)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            names.add(node.name)
        elif isinstance(node, ast.ImportFrom):
            names.update(alias.asname or alias.name for alias in node.names)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            names.add(node.id)
        elif isinstance(node, ast.keyword) and node.arg:
            names.add(node.arg)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value not in plugins:
            names.update([] if re.search(r"\s", node.value) else [node.value])
    return any(name.startswith("pytest_") for name in names - _BLIND_HOOKS)


def _annotations(node: ast.FunctionDef | ast.AsyncFunctionDef) -> list[ast.expr | None]:
    arguments = node.args
    every = [*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs, arguments.vararg, arguments.kwarg]
    return [node.returns, *(argument.annotation for argument in every if argument is not None)]


def _header(node: ast.FunctionDef | ast.AsyncFunctionDef, lazy_annotations: bool) -> ast.stmt | None:
    """
    What executing the ``def`` itself evaluates, or None when that is only binding its name.

    Decorators and defaults run when the module loads, and so do annotations without the
    ``annotations`` future import.
    """
    arguments = node.args
    annotated = any(_annotations(node))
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
