"""
Characterize a first-party dependency pin move by the modules it actually changes.

Consumers declare their lock file and manifest as inputs of the root conftest: the whole pytest
invocation runs on that installed dependency set, so any change to it can affect any test. That is
right for third-party upgrades and far too broad for a package whose source this organization owns.
A backend-common pin moves on every push to a backend-common pull request and once more when it
merges, and each move re-ran every consumer test, including a post-merge repin between two commits
with byte-identical package contents.

For a declared first-party package this module proves the lock and manifest differ only in that
package's pin, fetches both pinned commits from the declared repository, and returns the dotted
names of the package modules that changed or import something that changed. Anything it cannot
prove raises ``ValueError``, and the caller keeps the lock and manifest as global inputs.

The project's own version is the other lock and manifest edit whose effect is knowable: a release
commit rewrites it and installs nothing different. ``own_version_moves`` finds those bumps, alone or
beside a pin move.
"""

import ast
import base64
import copy
import hashlib
import os
import posixpath
import re
import shutil
import stat
import subprocess
import sys
import tomllib
from pathlib import Path, PurePosixPath
from typing import Any

from pytest_selective.ast_imports import module_name, module_prefixes, parse_ast, within_modules
from pytest_selective.impact_graph import (
    GraphCache,
    inventory,
    pytest_policies,
    reachable,
    resolve_graph,
    reverse_edges,
    union_edges,
    within,
)
from pytest_selective.impact_models import FirstPartyPackage, ImpactConfig, ImpactModel

COMMIT_LENGTH = 40
#: Commits the cached clone may hold before it is rebuilt from the two a pin move needs.
MAX_CACHED_COMMITS = 16
#: Pin keys a uv source may use; a move between any of them is still only a pin move.
PIN_KEYS = ("rev", "tag", "branch")
MANIFEST_NAME = "pyproject.toml"
LOCK_NAME = "uv.lock"
#: Tables that hold a manifest's own version: PEP 621 and Poetry.
VERSION_TABLES = (("project",), ("tool", "poetry"))
#: Ways a Python file can read an installed project's version: the metadata APIs, and click's option.
METADATA_READ = re.compile(
    rb"importlib\s*\.\s*metadata|importlib\s+import\b[^\n]*\bmetadata|importlib_metadata|pkg_resources|version_option"
)


class PinMove(ImpactModel):
    """The two commits a first-party pin moved between."""

    old: str
    new: str


class PackageChange(ImpactModel):
    """What a pin move changes inside the installed package."""

    #: Installed files that differ between the pinned commits. Empty means the installed
    #: environment is byte-identical, which is what lets lock-triggered lanes skip.
    installed_files: list[str]
    #: Dotted names of package modules that changed or import something that changed.
    modules: list[str]


class OwnVersionMoves(ImpactModel):
    """Manifests and locks in which a tracked project's own version moved."""

    #: The base document as it would read with the head's own versions, by path.
    rebased: dict[str, dict[str, Any]] = {}
    #: Files that differ in nothing but own versions.
    version_only: set[str] = set()
    #: One of the bumped projects is installed, so its metadata changes too.
    installed: bool = False
    reasons: list[str] = []


def _toml(document: bytes, label: str) -> dict[str, Any]:
    try:
        return tomllib.loads(document.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise ValueError(f"cannot parse {label}: {error}") from error


def _base_url(source: str) -> str:
    return source.split("#", 1)[0].split("?", 1)[0]


def _normalize(value: Any, repository: str) -> Any:
    """Replace every reference to the first-party repository with the bare repository URL."""
    if isinstance(value, dict):
        return {key: _normalize(item, repository) for key, item in value.items()}
    if isinstance(value, list):
        return [_normalize(item, repository) for item in value]
    if isinstance(value, str) and _base_url(value) == repository:
        return repository
    return value


def _locked_commit(document: dict[str, Any], spec: FirstPartyPackage, label: str) -> str:
    entries = [entry for entry in document.get("package", []) if entry.get("name") == spec.name]
    if len(entries) != 1:
        raise ValueError(f"{label} locks {len(entries)} entries named {spec.name}")
    source = entries[0].get("source", {}).get("git")
    if not isinstance(source, str):
        raise ValueError(f"{label} does not lock {spec.name} from git")
    if _base_url(source) != spec.repository:
        raise ValueError(f"{label} source {_base_url(source)} does not match the declared repository {spec.repository}")
    commit = source.partition("#")[2]
    if len(commit) != COMMIT_LENGTH or any(char not in "0123456789abcdef" for char in commit):
        raise ValueError(f"{label} records no commit for {spec.name}")
    return commit


def _without_package(document: dict[str, Any], spec: FirstPartyPackage) -> dict[str, Any]:
    """
    Drop the package's own lock entry, which describes the package rather than the environment.

    Its version, dependency list and metadata follow its source; any consequence for the installed
    environment appears as a change to some other entry, which still counts.
    """
    stripped = dict(document)
    stripped["package"] = [entry for entry in document.get("package", []) if entry.get("name") != spec.name]
    return stripped


def _changed_entries(before: dict[str, Any], after: dict[str, Any]) -> list[str]:
    def by_name(document: dict[str, Any]) -> dict[str, Any]:
        return {entry.get("name", "?"): entry for entry in document.get("package", [])}

    old, new = by_name(before), by_name(after)
    changed = sorted(name for name in old.keys() | new.keys() if old.get(name) != new.get(name))
    top = sorted(key for key in before.keys() | after.keys() if key != "package" and before.get(key) != after.get(key))
    return changed + top


def _unpinned_manifest(document: dict[str, Any], spec: FirstPartyPackage) -> dict[str, Any]:
    normalized = _normalize(document, spec.repository)
    source = normalized.get("tool", {}).get("uv", {}).get("sources", {}).get(spec.name)
    if isinstance(source, dict):
        for key in PIN_KEYS:
            source.pop(key, None)
    return normalized


def _version_table(document: dict[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    for key in keys:
        document = document.get(key, {})
    return document


def _manifest_version(document: dict[str, Any]) -> str | None:
    versions = (_version_table(document, keys).get("version") for keys in VERSION_TABLES)
    return next((version for version in versions if isinstance(version, str)), None)


def _local_projects(lock: str, document: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """The lock's root and workspace entries, by the manifest each one was locked from."""
    projects: dict[str, dict[str, Any]] = {}
    for entry in document.get("package", []):
        source = entry.get("source", {})
        directory = source.get("virtual", source.get("editable"))
        if len(source) == 1 and isinstance(directory, str) and isinstance(entry.get("version"), str):
            projects[posixpath.normpath(posixpath.join(posixpath.dirname(lock), directory, MANIFEST_NAME))] = entry
    return projects


def own_version_moves(
    before: dict[str, bytes], after: dict[str, bytes], changed: set[str], *, installed_reviewed: bool
) -> OwnVersionMoves:
    """
    Find changed manifests and locks in which a tracked project's own version moved.

    ``before`` and ``after`` hold every ``pyproject.toml`` and ``uv.lock`` of each tree. A lock
    records a project as ``virtual`` when it is not installed, so its version is visible only to code
    that reads these files. An installed project's version is also in its package metadata, which any
    installed package can report, so it moves only under the consumer's reviewed claim. A lock that
    disagrees with the head's manifest is stale and proves nothing.
    """

    def parsed(documents: dict[str, bytes]) -> dict[str, dict[str, Any]]:
        result: dict[str, dict[str, Any]] = {}
        for path, content in documents.items():
            try:
                result[path] = _toml(content, path)
            except ValueError:
                continue  # An unreadable file proves nothing and stays a global input.
        return result

    moves = OwnVersionMoves()
    changed = {path for path in changed if path in before and path in after}
    if not changed:
        return moves
    old, new = parsed(before), parsed(after)
    locks = {
        path: (_local_projects(path, old[path]), _local_projects(path, new[path]))
        for path in old.keys() & new.keys()
        if PurePosixPath(path).name == LOCK_NAME
    }

    def refusal(project: str) -> str | None:
        entries = [side[project] for sides in locks.values() for side in sides if project in side]
        current = [heads[project]["version"] for _, heads in locks.values() if project in heads]
        version = _manifest_version(new.get(project, {}))
        if any(locked != version for locked in current):
            return f"{LOCK_NAME} and {project} disagree about it"
        if entries and all("virtual" in entry["source"] for entry in entries):
            return None
        if not installed_reviewed:
            return "the project may be installed, where any package can read its version (narrow_installed_version)"
        moves.installed = True
        return None

    def moved(path: str, project: str, base: str, head: str) -> bool:
        if error := refusal(project):
            moves.reasons.append(f"own version {base} -> {head} in {path} not narrowed: {error}")
            return False
        moves.reasons.append(f"own version {base} -> {head} in {path}")
        return True

    for path in sorted(changed & old.keys() & new.keys()):
        rebased = copy.deepcopy(old[path])
        if path in locks:
            base_entries, head_entries = _local_projects(path, rebased), locks[path][1]
            targets = [(project, entry, head_entries.get(project, {})) for project, entry in base_entries.items()]
        else:
            targets = [
                (path, _version_table(rebased, keys), _version_table(new[path], keys)) for keys in VERSION_TABLES
            ]
        for project, base_table, head_table in targets:
            base, head = base_table.get("version"), head_table.get("version")
            if isinstance(base, str) and isinstance(head, str) and base != head and moved(path, project, base, head):
                base_table["version"] = head
                moves.rebased[path] = rebased
        if moves.rebased.get(path) == new[path]:
            moves.version_only.add(path)
    return moves


def version_readers(sources: dict[str, bytes], names: set[str], *, installed: bool) -> set[str]:
    """
    Python files whose code names one of the files ``names``, or reads installed metadata.

    A global input needs no declaration, so a reader of one may have none; narrowing the input must
    find it. A comment or a docstring reads nothing.
    """

    def reads(source: bytes) -> bool:
        if installed and METADATA_READ.search(source):
            return True
        if not any(name.encode() in source for name in names):
            return False
        nodes = list(ast.walk(parse_ast(source)))
        prose = {id(node.value) for node in nodes if isinstance(node, ast.Expr)}
        literals = [node.value for node in nodes if isinstance(node, ast.Constant) and id(node) not in prose]
        return any(
            (isinstance(literal, str) and name in literal) or (isinstance(literal, bytes) and name.encode() in literal)
            for literal in literals
            for name in names
        )

    return {path for path, source in sources.items() if reads(source)}


def first_party_pin_move(
    spec: FirstPartyPackage,
    *,
    before_lock: bytes,
    after_lock: bytes,
    before_manifest: bytes | None,
    after_manifest: bytes | None,
    rebased: dict[str, dict[str, Any]] | None = None,
) -> PinMove:
    """
    Prove the lock and manifest differ only in ``spec``'s pin, and name both commits.

    ``rebased`` replaces a base document with one already carrying the head's own project versions.

    Raises ``ValueError`` describing whatever else changed, or why the pin cannot be read.
    """
    rebased = rebased or {}
    before = rebased.get(spec.lock) or _toml(before_lock, spec.lock)
    after = _toml(after_lock, spec.lock)
    move = PinMove(
        old=_locked_commit(before, spec, f"base {spec.lock}"),
        new=_locked_commit(after, spec, f"head {spec.lock}"),
    )
    old_environment = _normalize(_without_package(before, spec), spec.repository)
    new_environment = _normalize(_without_package(after, spec), spec.repository)
    if old_environment != new_environment:
        raise ValueError(f"{spec.lock} also changes {', '.join(_changed_entries(old_environment, new_environment))}")
    if (before_manifest is None) != (after_manifest is None):
        raise ValueError(f"{spec.manifest} was added or removed")
    if before_manifest is not None and after_manifest is not None:
        old_document = rebased.get(spec.manifest) or _toml(before_manifest, spec.manifest)
        old_manifest = _unpinned_manifest(old_document, spec)
        new_manifest = _unpinned_manifest(_toml(after_manifest, spec.manifest), spec)
        if old_manifest != new_manifest:
            raise ValueError(f"{spec.manifest} changes more than the {spec.name} pin")
    return move


def refuse_pytest_plugin(
    spec: FirstPartyPackage, repo: Path, files: dict[str, str], extra_files: tuple[str, ...] = ()
) -> None:
    """
    Refuse to narrow a package that the consumer's pytest configuration names.

    `-p backend_common.x` loads a module into every test without any Python file importing it, so
    import analysis cannot see its changes. Any mention is refused, not only `-p`: a false refusal
    costs one complete suite, a missed plugin silently skips tests.
    """
    for path, policy in pytest_policies(repo, files, extra_files).items():
        if spec.import_prefix in policy:
            raise ValueError(
                f"the pytest configuration in {path} names {spec.import_prefix}, so its changes reach every test"
            )


def _git_environment(spec: FirstPartyPackage, token: str | None) -> dict[str, str]:
    environment = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    if token and spec.repository.startswith("https://"):
        host = spec.repository.split("/", 3)[2]
        credential = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        # Scoped to this child process and this host. Never written to any git config.
        environment |= {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": f"http.https://{host}/.extraheader",
            "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {credential}",
        }
    return environment


def _remove_tree(path: Path) -> None:
    """Delete a clone; git marks object files read-only, which Windows refuses to delete."""

    def writable(function, target, _error):  # noqa: ANN001 - shutil's callback contract
        os.chmod(target, stat.S_IWRITE)
        function(target)

    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=writable)
    else:
        shutil.rmtree(path, onerror=writable)


def _available_commits(repo: Path, commits: set[str]) -> set[str]:
    """Prove all requested objects are commits with one Git process."""
    if not commits:
        return set()
    ordered = sorted(commits)
    probe = subprocess.run(
        ["git", "-C", str(repo), "cat-file", "--batch-check=%(objecttype)"],
        input="".join(f"{commit}^{{commit}}\n" for commit in ordered).encode(),
        capture_output=True,
        check=True,
    )
    return {commit for commit, kind in zip(ordered, probe.stdout.splitlines(), strict=True) if kind == b"commit"}


def fetch_commits(spec: FirstPartyPackage, move: PinMove, cache_dir: Path, token: str | None) -> Path:
    """Fetch both pinned commits into a cached bare repository, from the declared URL only."""
    repo = cache_dir / hashlib.sha256(spec.repository.encode()).hexdigest()[:16]
    environment = _git_environment(spec, token)
    try:
        # The clone rides inside the `.test-impact` actions cache, which is deliberately bounded.
        # Every fetch is shallow, so its size is the commits in `shallow`; past the bound, start over.
        shallow = repo / "shallow"
        if shallow.exists() and len(shallow.read_text().split()) + 2 > MAX_CACHED_COMMITS:
            _remove_tree(repo)
        if not (repo / "HEAD").exists():
            repo.mkdir(parents=True, exist_ok=True)
            subprocess.run(["git", "init", "-q", "--bare", str(repo)], capture_output=True, check=True)
        wanted = {move.old, move.new}
        available = _available_commits(repo, wanted)
        missing = sorted(wanted - available)
        if missing:
            # This shallow cache is bounded and rebuilt above; automatic maintenance
            # needlessly starts another process after every tiny fetch on Windows.
            # The older alias also supports our documented Git 2.24 minimum.
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(repo),
                    "fetch",
                    "-q",
                    "--no-auto-gc",
                    "--no-tags",
                    "--depth=1",
                    spec.repository,
                    *missing,
                ],
                capture_output=True,
                check=True,
                env=environment,
                timeout=120,
            )
            # Existing objects were already proved; only fetched objects need another probe.
            available |= _available_commits(repo, set(missing))
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as error:
        detail = getattr(error, "stderr", b"") or b""
        message = detail.decode(errors="replace").strip().splitlines()[-1:] if detail else [type(error).__name__]
        raise ValueError(
            f"could not compare {spec.name} {move.old[:12]}..{move.new[:12]}: fetch failed ({message[0] if message else ''})"
        ) from error
    for commit in (move.old, move.new):
        if commit not in available:
            raise ValueError(f"could not compare {spec.name}: {commit[:12]} is not in {spec.repository}")
    return repo


def _owning_subsystem(path: str, spec: FirstPartyPackage) -> str:
    """
    Directory treated as reading a changed non-Python file: the package's first-level subpackage.

    Nothing imports a markdown fragment or a shell script, so there is no edge to follow. The
    subsystem that ships it is the conservative owner; a file directly in the package root owns all.
    """
    parts = PurePosixPath(path).relative_to(spec.source_root).parts
    depth = 2 if len(parts) > 2 else 1
    return "/".join([spec.source_root, *parts[:depth]])


def package_change(
    spec: FirstPartyPackage,
    move: PinMove,
    *,
    cache: GraphCache,
    cache_dir: Path,
    token: str | None,
) -> PackageChange:
    """
    Installed files that differ between the pins, and the modules they reach inside the package.

    An identical pair of commits, or commits whose installed source is byte-identical, returns no
    change without resolving any graph.
    """
    if move.old == move.new:
        return PackageChange(installed_files=[], modules=[])
    repo = fetch_commits(spec, move, cache_dir, token)
    trees = [inventory(repo, commit) for commit in (move.old, move.new)]
    installed = [{path: oid for path, oid in tree.files.items() if within(path, spec.source_root)} for tree in trees]
    before, after = installed
    changed = {path for path in before.keys() | after.keys() if before.get(path) != after.get(path)}
    if not changed:
        return PackageChange(installed_files=[], modules=[])
    python = {path for tree in installed for path in tree if path.endswith(".py")}
    seeds = {path for path in changed if path.endswith(".py")}
    for path in changed - seeds:
        owned = {candidate for candidate in python if within(candidate, _owning_subsystem(path, spec))}
        # A data-only subpackage has no module to follow, and any module may read it through
        # `importlib.resources` by name; with no provable owner, the whole package owns it.
        seeds |= owned or python
    # Resolved inside the installed source only: the package's own tests and tools never reach a
    # consumer. Old and new edges are unioned, so deleted or renamed modules keep their importers.
    config = ImpactConfig(module_roots=[spec.source_root], test_roots=[spec.source_root], test_patterns=[])
    try:
        snapshots = [
            resolve_graph(
                tree.tree,
                files,
                cache.parse_python(repo, files),
                config,
                [link for link in tree.links if within(link, spec.source_root)],
            )
            for tree, files in zip(trees, installed, strict=True)
        ]
    except ValueError as error:
        raise ValueError(f"could not compare {spec.name}: {error}") from error
    reverse = reverse_edges(union_edges(*snapshots))
    affected = reachable(reverse, seeds) & python
    return PackageChange(
        installed_files=sorted(changed),
        modules=sorted({module_name(PurePosixPath(path).relative_to(spec.source_root)) for path in affected}),
    )


def importers(candidates_by_file: dict[str, list[str]], prefix: str, modules: set[str]) -> set[str]:
    """
    Consumer files naming any changed module, or a module whose ancestor package changed.

    Importing ``a.b.c`` executes ``a`` and ``a.b`` first, so a change to either reaches it.
    """
    selected: set[str] = set()
    for path, candidates in candidates_by_file.items():
        for candidate in candidates:
            if not within_modules(candidate, (prefix,)):
                continue
            if any(name in modules for name in module_prefixes(candidate)):
                selected.add(path)
                break
    return selected
