"""Opt-in pytest integration over the same planner used by the CLI and CI."""

import os
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

import pytest

from pytest_selective.file_parts import PART_OPTION, PART_PROPERTY, CollectedPart, FilePart, digest, partition


@dataclass
class Selection:
    known: set[Path] = field(default_factory=set)
    selected: set[Path] = field(default_factory=set)
    message: str = ""


@dataclass
class Parts:
    #: The part of each divided file this session runs, by its path relative to the rootdir.
    files: dict[str, FilePart]
    collected: list[CollectedPart] = field(default_factory=list)


_selection = pytest.StashKey[Selection]()
_parts = pytest.StashKey[Parts]()
#: Cases this plugin deselected, whether by selection or by part.
_deselected = pytest.StashKey[int]()


def collected_parts(config: pytest.Config) -> list[CollectedPart]:
    """What this session did with each part it was given, once collection has finished."""
    state = config.stash.get(_parts, None)
    return list(state.collected) if state is not None else []


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("selective", "Git-based affected test selection")
    group.addoption("--selective", action="store_true", default=None, help="Run tests affected by local Git changes.")
    group.addoption("--no-selective", action="store_true", help="Disable selection, including configuration defaults.")
    group.addoption("--selective-config", metavar="PATH", help="ImpactConfig JSON path, relative to pytest rootdir.")
    group.addoption(
        "--selective-base", metavar="REF", help="Compare the working tree against this Git ref (default HEAD)."
    )
    group.addoption(
        PART_OPTION,
        action="append",
        default=[],
        metavar="FILE=INDEX/COUNT",
        help="Run one part of this file's collected cases, e.g. tests/test_x.py=2/4. Repeat for more files.",
    )
    parser.addini("selective", "Enable affected test selection", type="bool", default=False)
    parser.addini("selective_config", "ImpactConfig JSON path, relative to pytest rootdir", default="")
    parser.addini("selective_base", "Git comparison ref", default="HEAD")


def pytest_configure(config: pytest.Config) -> None:
    if config.getoption("selective_part"):
        config.stash[_parts] = Parts(files=_files_in_parts(config))
    if config.getoption("no_selective") or not (config.getoption("selective") or config.getini("selective")):
        return
    if hasattr(config, "workerinput"):
        plan = config.workerinput["pytest_selective"]
        config.stash[_selection] = Selection(
            known={Path(p) for p in plan["known"]},
            selected={Path(p) for p in plan["selected"]},
            message=plan["message"],
        )
        return
    config.stash[_selection] = _plan(config)


def _rootdir_path(config: pytest.Config, path: Path) -> str:
    return os.path.relpath(path.resolve(), config.rootpath.resolve())


def _files_in_parts(config: pytest.Config) -> dict[str, FilePart]:
    if hasattr(config, "workerinput"):
        return {path: FilePart(**part) for path, part in config.workerinput["pytest_selective_parts"].items()}
    # These choose cases from this machine's own history, so each part would divide different cases.
    if config.getoption("lf", default=False):
        raise pytest.UsageError(f"{PART_OPTION} cannot be combined with --lf")
    if config.getoption("stepwise", default=False) or config.getoption("stepwise_skip", default=False):
        raise pytest.UsageError(f"{PART_OPTION} cannot be combined with --stepwise")
    here = config.invocation_params.dir
    roots = [(here / str(argument).split("::")[0]).resolve() for argument in config.args]
    files: dict[str, FilePart] = {}
    for value in config.getoption("selective_part"):
        try:
            part = FilePart.parse(value)
        except ValueError as error:
            raise pytest.UsageError(f"{PART_OPTION}: {error}") from error
        file = (here / part.path).resolve()
        if not file.is_file():
            raise pytest.UsageError(f"{PART_OPTION}: {part.path} does not exist")
        if not config.getoption("pyargs", default=False) and not any(file.is_relative_to(root) for root in roots):
            raise pytest.UsageError(f"{PART_OPTION}: this session does not collect {part.path}; name it as a path too")
        path = _rootdir_path(config, file)
        if path in files:
            raise pytest.UsageError(f"{PART_OPTION}: one session cannot run more than one part of {part.path}")
        files[path] = part
    return files


def _plan(config: pytest.Config) -> Selection:
    # Loading the plugin must not load the graph machinery or invoke Git unless enabled.
    from pydantic import ValidationError

    from pytest_selective.impact_graph import (
        DependencyDeclarationError,
        GraphCache,
        git,
        inventory,
        policy_fingerprints,
    )
    from pytest_selective.impact_models import ImpactConfig
    from pytest_selective.impact_selection import affected
    from pytest_selective.working_tree import snapshot_working_tree

    path = config.getoption("selective_config") or config.getini("selective_config")
    config_path = (config.rootpath / path).resolve() if path else None
    policy = None
    if config_path:
        try:
            policy = ImpactConfig.model_validate_json(config_path.read_text(encoding="utf-8"))
        except (OSError, ValidationError) as error:
            raise pytest.UsageError(f"Invalid selective configuration: {error}") from error
    cache = None
    try:
        repo = Path(git(config.rootpath, "rev-parse", "--show-toplevel").decode().strip()).resolve()
        head = snapshot_working_tree(repo)
        tree = inventory(repo, head)
        fingerprints = policy_fingerprints(repo, tree)
        extra_config: list[str] = []
        if config.inipath is not None:
            ini = config.inipath.resolve()
            if not ini.is_relative_to(repo):
                raise ValueError("pytest configuration is outside the Git repository")
            ini_path = ini.relative_to(repo).as_posix()
            if ini_path not in fingerprints:
                extra_config = [ini_path]
        if policy is None:
            policy = ImpactConfig(
                module_roots=(["src"] if (repo / "src").is_dir() else []) + ["."],
                test_roots=["."],
                test_patterns=config.getini("python_files"),
                # Native pytest has already established collection policy. The
                # base must have the same fingerprint or the planner runs full.
                pytest_config_files=extra_config,
                pytest_policy=policy_fingerprints(repo, tree, tuple(extra_config)),
            )
        elif extra_config:
            # An explicit JSON policy must review nonstandard -c files too.
            policy.pytest_config_files = sorted(set(policy.pytest_config_files + extra_config))
        cache_path = git(repo, "rev-parse", "--git-path", "pytest-selective/cache.sqlite3").decode().strip()
        cache = GraphCache(repo / cache_path)
        report = affected(
            repo,
            config.getoption("selective_base") or config.getini("selective_base"),
            head,
            policy,
            cache,
            config_path=config_path.relative_to(repo).as_posix()
            if config_path is not None and config_path.is_relative_to(repo)
            else None,
            dependency_token=os.environ.get("IMPACT_DEPENDENCY_TOKEN") or None,
        )
        # Only a plan with no changed file has no reason to give.
        reasons = "; ".join(report.reasons) or "no changed files"
        message = f"{report.mode}: {len(report.selected)}/{report.total_files} test files; {reasons}"
        if report.mode == "full":
            return Selection(message=message)
        return Selection(
            known={(repo / p).resolve() for p in cache.snapshot(repo, head, policy).tests},
            selected={(repo / p).resolve() for p in report.selected},
            message=message,
        )
    except DependencyDeclarationError as error:
        raise pytest.UsageError(f"Invalid test dependency: {error}") from error
    except Exception as error:
        # A warning filter must never turn a safe full run into an error.
        return Selection(message=f"full-suite fallback: {error}")
    finally:
        if cache is not None:
            cache.close()


@pytest.hookimpl(optionalhook=True)
def pytest_configure_node(node) -> None:
    state = node.config.stash.get(_selection, None)
    if state is not None:
        node.workerinput["pytest_selective"] = {
            "known": sorted(map(str, state.known)),
            "selected": sorted(map(str, state.selected)),
            "message": state.message,
        }
    parts = node.config.stash.get(_parts, None)
    if parts is not None:
        node.workerinput["pytest_selective_parts"] = {path: asdict(part) for path, part in parts.files.items()}


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    # Last, so that -k, -m and every other filter have already chosen the cases the parts divide.
    _keep_selected(config, items)
    _keep_parts(config, items)


def _deselect(config: pytest.Config, items: list[pytest.Item], kept: list[pytest.Item], removed: list[pytest.Item]):
    if removed:
        config.stash[_deselected] = config.stash.get(_deselected, 0) + len(removed)
        config.hook.pytest_deselected(items=removed)
        items[:] = kept


def _case_id(item: pytest.Item) -> str:
    # Older pytest-xdist appends the xdist_group to `nodeid`, and only when workers run.
    return f"{item.parent.nodeid}::{item.name}" if item.parent is not None else item.nodeid


def _keep_parts(config: pytest.Config, items: list[pytest.Item]) -> None:
    state = config.stash.get(_parts, None)
    if state is None:
        return
    cases: dict[str, list[pytest.Item]] = {path: [] for path in state.files}
    # The collecting file, not the defining one, so an inherited test follows its subclass.
    paths = {path: _rootdir_path(config, path) for path in {item.path for item in items}}
    for item in items:
        path = paths[item.path]
        if path in cases:
            cases[path].append(item)
    removed: set[pytest.Item] = set()
    for path, part in state.files.items():
        assigned = partition(map(_case_id, cases[path]), part.count)
        others = [item for item in cases[path] if assigned[_case_id(item)] != part.index]
        removed.update(others)
        state.collected.append(
            CollectedPart(
                part=part, kept=len(cases[path]) - len(others), total=len(cases[path]), digest=digest(assigned)
            )
        )
    kept = [item for item in items if item not in removed]
    _deselect(config, items, kept, [item for item in items if item in removed])


def _keep_selected(config: pytest.Config, items: list[pytest.Item]) -> None:
    state = config.stash.get(_selection, None)
    if state is None or not state.known:
        return
    kept, removed = [], []
    for item in items:
        # Unknown collectors, doctests, and files outside the graph remain runnable.
        # Collection path matters for inherited tests and generated BDD functions.
        path = item.path.resolve()
        definition = (config.rootpath / item.location[0]).resolve()
        if (
            not isinstance(item, pytest.Function)
            or path not in state.known
            or path in state.selected
            or definition in state.selected
        ):
            kept.append(item)
        else:
            removed.append(item)
    _deselect(config, items, kept, removed)


@pytest.hookimpl(tryfirst=True)
def pytest_sessionstart(session: pytest.Session) -> None:
    from _pytest.junitxml import xml_key

    state = session.config.stash.get(_parts, None)
    report = session.config.stash.get(xml_key, None)
    if state is not None and report is not None:
        # Whoever learns a file's duration from this report must not take the part for the whole.
        # Named from the rootdir, as pytest names the report's cases.
        for path, part in state.files.items():
            report.add_global_property(PART_PROPERTY, str(replace(part, path=Path(path).as_posix())))


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    if hasattr(session.config, "workeroutput"):
        session.config.workeroutput["selective_deselected"] = session.config.stash.get(_deselected, 0)
        session.config.workeroutput["selective_parts"] = [asdict(part) for part in collected_parts(session.config)]
    # Only selection-caused emptiness is successful. Preserve -k/-m emptiness,
    # missing node IDs, collection errors, interrupts, failures, and empty suites.
    if exitstatus == pytest.ExitCode.NO_TESTS_COLLECTED and session.config.stash.get(_deselected, 0):
        session.exitstatus = pytest.ExitCode.OK


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node, error) -> None:
    # A worker that crashed has no output.
    output = getattr(node, "workeroutput", {})
    stash = node.config.stash
    stash[_deselected] = stash.get(_deselected, 0) + output.get("selective_deselected", 0)
    parts = stash.get(_parts, None)
    if parts is not None and "selective_parts" in output:
        # pytest-xdist already requires every worker to collect the same cases.
        parts.collected = [
            CollectedPart(**{**collected, "part": FilePart(**collected["part"])})
            for collected in output["selective_parts"]
        ]


def pytest_terminal_summary(terminalreporter, config: pytest.Config) -> None:
    state = config.stash.get(_selection, None)
    if state is not None:
        terminalreporter.write_line(f"pytest-selective: {state.message}")
    for collected in collected_parts(config):
        part = collected.part
        terminalreporter.write_line(
            f"pytest-selective: {part.path} part {part.index}/{part.count}: {collected.kept} of {collected.total} cases"
        )
