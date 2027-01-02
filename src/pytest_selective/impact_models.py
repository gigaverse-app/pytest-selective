"""Validated contracts for cached, conservative test impact analysis."""

import hashlib
import json
from pathlib import PurePosixPath
from typing import Annotated, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from selective_deps import (
    CONTENTS_PREFIX as CONTENTS_PREFIX,
)
from selective_deps import (
    DependencyInputs as DependencyInputs,
)
from selective_deps import (
    DependencyManifest as DependencyManifest,
)
from selective_deps import (
    ManifestDependencyRule as ManifestDependencyRule,
)
from selective_deps import (
    contents_node as contents_node,
)
from selective_deps import (
    file_of as _dependency_file,
)

from pytest_selective.input_policy import DEFAULT_GLOBAL_INPUTS
from pytest_selective.test_inventory import TEST_FILE_PATTERNS

#: pytest reads these only when they hold a pytest section; without one they configure nothing.
SECTION_ONLY_PYTEST_CONFIG = frozenset({"tox.ini", "setup.cfg"})
#: The fingerprint releases up to 1.1.1 recorded for such a file without a pytest section.
EMPTY_SECTIONS_FINGERPRINT = hashlib.sha256(json.dumps({}).encode()).hexdigest()


#: The node for what a test module runs while it loads, when it declares ``pytest_plugins``.
REGISTRATION_PREFIX = "@registration:"


def registration_node(path: str) -> str:
    """
    A test module as the owner of a session's plugins, rather than as a test.

    Every test depends on this node, and through it on whatever importing the module runs: a plugin it
    registers is missing when that fails. The module's test bodies are behind its own path instead. Only
    a module whose loading provably runs none of them has this node.
    """
    return REGISTRATION_PREFIX + path


def file_of(node: str) -> str:
    """The repository-relative path a graph node stands for."""
    return _dependency_file(node.removeprefix(REGISTRATION_PREFIX))


PathValues = TypeVar("PathValues", list[str], dict[str, int])


class ImpactModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class DependencyRule(DependencyInputs):
    """Legacy central rule, retaining its content-only default."""

    readers: list[str]
    kind: Literal["content", "import"] = "content"
    reviewed_readers: dict[str, str] = Field(default_factory=dict)


class DjangoURLConfPolicy(ImpactModel):
    """Opt-in consumers of a deferred Django ROOT_URLCONF registration."""

    settings_file: str
    http_tests: list[str] = Field(min_length=1)
    startup_tests: list[str] = Field(min_length=1)


class DeferredStringsRule(ImpactModel):
    """
    Module names one file only stores, and the files that actually load them.

    A module every test loads, such as Django settings, can name modules a framework imports only
    in some processes: Celery imports ``CELERY_IMPORTS`` only when a worker starts. Inside each of
    the ``assignments`` (each one top-level assignment in ``file``), those names stop being edges of
    ``file`` and become edges of every ``consumers`` file instead. Several settings the same
    processes load (Celery's imports, routes and Beat schedule) share one rule and one consumer
    list. The framework knowledge lives in the consumer's configuration; this rule only moves edges.
    """

    file: str
    #: Written ``"assignment": "X"`` for one, or ``"assignments": ["X", "Y"]`` for several.
    assignments: list[str] = Field(min_length=1)
    consumers: list[str] = Field(min_length=1)
    #: Text that marks a file as loading the deferred modules (e.g. ``start_worker(``). Planning
    #: fails when a file containing one is not a consumer, so a new loader can't silently lose them.
    consumer_markers: list[str] = Field(default_factory=list)
    reason: str = Field(min_length=1)

    @model_validator(mode="before")
    @classmethod
    def _one_assignment_spelling(cls, data: object) -> object:
        if isinstance(data, dict) and "assignment" in data:
            if "assignments" in data:
                raise ValueError("give either assignment or assignments, not both")
            data = {**data, "assignments": [data["assignment"]]}
            del data["assignment"]
        return data

    @field_validator("assignments")
    @classmethod
    def _distinct_assignments(cls, assignments: list[str]) -> list[str]:
        if len(set(assignments)) != len(assignments):
            raise ValueError(f"assignments repeats a name: {assignments}")
        return assignments


class NameScopedModule(ImpactModel):
    """
    A module whose readers depend only on the top-level names they read, not on the whole file.

    A settings module, a constants module or a feature-flag table is read name by name, but every
    importer depends on the whole file, so changing one value selects every test that loads it: every
    test, when the module is global. Declared here, a change that only rebinds names selects the files
    that read those names. A changed import or other code, a call ``pure_calls`` does not name, a name
    code outside the repository reads, or an added or removed file keeps the module's ordinary edges.
    What the module's framework reads is the consumer's knowledge, so it lives here.
    """

    #: The module, repository-relative.
    file: str
    #: Tests that import the module. A narrowed change always runs them, so an edit that breaks
    #: loading the module fails even when no test reads what it changed.
    load_checks: list[str] = Field(min_length=1)
    #: Objects that expose the module's names as attributes, as dotted import paths
    #: (``django.conf.settings`` for Django settings). Reading one with a computed name
    #: (``getattr(settings, name)``) makes a file a reader of every name.
    accessors: list[str] = Field(default_factory=list)
    #: Names code outside the repository reads (a framework, an installed package). Changing one
    #: keeps the module's ordinary edges. `impact_name_scope.externally_read_names` computes them from
    #: an installed environment.
    external_names: list[str] = Field(default_factory=list)
    #: Prefixes of names read outside the repository under a namespace (Celery reads ``CELERY_*``).
    external_prefixes: list[str] = Field(default_factory=list)
    #: Callables computing a name may call without side effects, as written in the file, with ``*``
    #: for any run of characters (``config.*``, ``*.strip``). Any other call in a changed binding keeps
    #: the module's ordinary edges, because the call runs when the module loads.
    pure_calls: list[str] = Field(default_factory=list)
    reason: str = Field(min_length=1)


class DeferredRoute(ImpactModel):
    """A `DeferredStringsRule` resolved against one tree."""

    file: str
    #: Module names found only inside the rule's assignment.
    strings: list[str]
    consumers: list[str]


class FirstPartyPackage(ImpactModel):
    """
    A locked dependency whose source repository this organization owns.

    A consumer's lock and manifest are global test inputs, so a pin move runs every test. For a
    package declared here the move is characterized instead: its old and new commits are fetched
    from ``repository`` and only consumer files reaching a changed module are selected. Fetching is
    only ever from ``repository``, never from a URL found in the lock under test.
    """

    #: Distribution name as it appears in the lock, e.g. ``gigaverse-backend-common``.
    name: str
    #: Clone URL, exactly as the lock and manifest spell it before any ``?rev=``.
    repository: str
    #: Top-level import package, e.g. ``backend_common``.
    import_prefix: str
    #: Directory holding the importable package inside ``repository``; only its files install.
    source_root: str = "src"
    lock: str = "uv.lock"
    manifest: str = "pyproject.toml"


class AuditExemption(ImpactModel):
    """
    Reads the read audit accepts without a graph edge, because another lane already covers them.

    Patterns use the declaration glob language, repository-root-relative, and each must match a
    tracked file: an exemption left behind by a rename is an error, not a silent hole.
    """

    readers: list[str] = Field(min_length=1)
    inputs: list[str] = Field(min_length=1)
    #: Names the lane that runs these readers when an input changes.
    reason: str = Field(min_length=1)


class ImpactConfig(ImpactModel):
    #: Environment changes can affect every test without any Python import edge.
    global_inputs: list[str] = Field(default_factory=lambda: list(DEFAULT_GLOBAL_INPUTS))
    #: Read by the audit only, so excluded from the graph's cache signature.
    audit_exemptions: list[AuditExemption] = Field(default_factory=list)
    #: The startup floor may not grow past this many files: `floor-budget` fails CI when a PR
    #: does. Unset, nothing is checked. Read by that check only, so excluded from the graph's
    #: cache signature like `audit_exemptions`.
    floor_budget: int | None = Field(default=None, ge=0)
    django_urlconf: DjangoURLConfPolicy | None = None
    deferred_strings: list[DeferredStringsRule] = Field(default_factory=list)
    #: Read at selection only, so excluded from the graph's cache signature.
    name_scoped_modules: list[NameScopedModule] = Field(default_factory=list)
    first_party_packages: list[FirstPartyPackage] = Field(default_factory=list)
    #: Reviewed claim that no installed package reports this project's own installed version to a
    #: test, so a bump selects only the files that read it. A project `uv.lock` records as `virtual`
    #: is not installed and needs no claim. Read at selection only, so excluded from the graph's
    #: cache signature.
    narrow_installed_version: bool = False
    #: Slow test files the shard planner may divide, by path or glob, with the most parts each may
    #: have. A part repeats the file's module and session fixtures, and cases that depend on the order
    #: within the file must not be listed. Read by shard planning only, so excluded from the graph's
    #: cache signature.
    split_files: dict[str, Annotated[int, Field(ge=1)]] = Field(default_factory=dict)
    pytest_policy: dict[str, str] = Field(default_factory=dict)
    #: Repository-relative files passed through pytest -c; fingerprint their complete contents.
    pytest_config_files: list[str] = Field(default_factory=list)

    @field_validator("pytest_policy")
    @classmethod
    def _ignore_sectionless_fingerprints(cls, policy: dict[str, str]) -> dict[str, str]:
        # Older fingerprints also recorded a tox.ini or setup.cfg without a pytest section. pytest
        # ignores such a file, so its entry is dropped instead of forcing every adopter to refresh.
        return {
            path: fingerprint
            for path, fingerprint in policy.items()
            if not (
                PurePosixPath(path).name in SECTION_ONLY_PYTEST_CONFIG and fingerprint == EMPTY_SECTIONS_FINGERPRINT
            )
        }

    @field_validator("pytest_config_files")
    @classmethod
    def _pytest_config_paths(cls, paths: list[str]) -> list[str]:
        for path in paths:
            if (
                not path
                or path.startswith("/")
                or any(c in path for c in "\\:*?[]")
                or any(part in {"", ".", ".."} for part in path.split("/"))
            ):
                raise ValueError("pytest_config_files must contain literal repository-relative POSIX paths")
        return paths

    module_roots: list[str] = Field(default_factory=lambda: ["."])
    test_roots: list[str]
    test_patterns: list[str] = Field(default_factory=lambda: list(TEST_FILE_PATTERNS))
    scoped_hooks: dict[str, str] = Field(default_factory=dict)
    global_modules: list[str] = Field(default_factory=list)
    always_run: list[str] = Field(default_factory=list)
    ignored_changes: list[str] = Field(default_factory=list)
    dependencies: list[DependencyRule] = Field(default_factory=list)

    @field_validator("name_scoped_modules")
    @classmethod
    def one_declaration_per_module(cls, modules: list[NameScopedModule]) -> list[NameScopedModule]:
        files = [module.file for module in modules]
        if len(files) != len(set(files)):
            raise ValueError("name_scoped_modules declares a file more than once")
        return modules

    @field_validator("module_roots", "test_roots", "always_run", "ignored_changes", "global_inputs", "split_files")
    @classmethod
    def relative_paths(cls, values: PathValues) -> PathValues:
        if any(
            value.startswith(("/", "\\")) or "\\" in value or ":" in value or ".." in value.split("/")
            for value in values
        ):
            raise ValueError("paths must be repository-relative POSIX paths")
        return values


class ImportSpec(ImpactModel):
    module: str
    names: list[str] = Field(default_factory=list)
    level: int = 0


class DependencyComment(ImpactModel):
    line: int
    text: str


class ParsedSource(ImpactModel):
    registered_plugins: list[str] | None = Field(default_factory=list)
    django_urlconf: str | None = None
    imports: list[ImportSpec]
    strings: list[str]
    opaque: list[str]
    pytest_plugin: bool
    dependencies: list[DependencyComment] = Field(default_factory=list)
    #: Names in a module-level literal ``__all__``. For a package initializer, ``from pkg import *``
    #: imports each submodule named here.
    exports: list[str] = Field(default_factory=list)
    #: String literals inside a file-reading call (``open``, ``read_text``, ``read_bytes``), receiver included.
    read_paths: list[str] = Field(default_factory=list)
    #: Set when the module declares ``pytest_plugins`` and its test bodies provably cannot affect them.
    registration: "RegistrationSource | None" = None
    #: A hook or fixture here could read the test functions pytest collected (`observes_tests`).
    observes_tests: bool = False


class RegistrationSource(ImpactModel):
    """A plugin-declaring module without the test bodies that cannot affect its plugins (`registration_code`)."""

    #: Identifies that code: two versions with equal digests register alike, given equal dependencies.
    digest: str
    source: ParsedSource


class DeferredAssignments(ImpactModel):
    """Blob-local facts; consumers and repository paths are never cached here."""

    values: dict[str, list[str] | None]


class GitTree(ImpactModel):
    tree: str
    files: dict[str, str]
    links: list[str]
    #: The Git mode of each file that is not a plain one: executables (100755) and symlinks (120000).
    modes: dict[str, str] = Field(default_factory=dict)


class Snapshot(ImpactModel):
    plugin_tests: list[str] = Field(default_factory=list)
    tree: str
    files: dict[str, str]
    #: As `GitTree.modes`: a mode can change with no change of blob.
    modes: dict[str, str] = Field(default_factory=dict)
    edges: dict[str, list[str]]
    #: Test modules that declare ``pytest_plugins`` and are safe to narrow, with the digest of what registers
    #: them. Every other test depends on `registration_node` of each, not on the module; `union_edges`
    #: compares the digests. Every test depends on the whole file of any other module that declares plugins.
    registrations: dict[str, str] = Field(default_factory=dict)
    tests: list[str]
    opaque: dict[str, list[str]]
    unresolved: dict[str, list[str]]


class GraphAnalysisReport(ImpactModel):
    """Graph build statistics shared by cache warming and selection reports."""

    head: str
    total_files: int
    elapsed_seconds: float = 0
    parsed_blobs: int = 0
    snapshot_hits: int = 0


class AuditRecord(ImpactModel):
    """The tracked files each test file read or executed in one pytest process."""

    #: Test file to the repository files it opened or passed to a subprocess, both repository-relative.
    inputs: dict[str, list[str]] = Field(default_factory=dict)
    #: Audit hook failures; the hook swallows them so it can never change a test's outcome.
    errors: list[str] = Field(default_factory=list)


class UndeclaredRead(ImpactModel):
    test: str
    input: str


class AuditReport(ImpactModel):
    head: str
    records: int
    audited_tests: int
    recorded_reads: int
    #: Reads accepted without an edge: an `audit_exemptions` match, or a test in `always_run`.
    exempted_reads: int
    undeclared: list[UndeclaredRead]
    recorder_errors: list[str]


class ImpactReport(GraphAnalysisReport):
    mode: Literal["full", "scoped", "none"]
    #: True when every declared first-party lock and manifest is unchanged, or differs only by pins
    #: whose installed source is byte-identical or by the version of a project that is not installed.
    #: False whenever that is not proven, including when nothing is declared. Lanes that treat a lock change as "everything changed" may skip on it.
    dependencies_unchanged: bool = False
    base: str
    changed: list[str]
    #: The paths traversal started from: `changed`, with a narrowed first-party pin replaced by the
    #: files its moved modules reach, and an own-version bump by the files that read the version.
    #: Explanations attribute selection to these, not to `changed`.
    seeds: list[str] = Field(default_factory=list)
    selected: list[str]
    reasons: list[str]


EdgeKind = Literal["import", "string", "package", "conftest", "startup", "declared"]


class PathStep(ImpactModel):
    """One file on an import path, and how it depends on the next step."""

    path: str
    #: How this file depends on the next step; None on the last step.
    kind: EdgeKind | None = None
    #: The line that creates the dependency, when one line does (an import, a dotted string).
    line: int | None = None


class SelectionRoute(ImpactModel):
    """A group of selected tests that reach the change the same way."""

    #: `floor`: through a changed startup-floor file. `changed`: test files the change edits.
    #: `funnel`: only through `via`. `other`: reached some other way. `unreached`: selected
    #: without reaching the change (always-run tests, an explicit full suite, fixed-shard padding).
    kind: Literal["floor", "changed", "funnel", "other", "unreached"]
    tests: int
    via: str | None = None
    #: The enclosing funnel, for a funnel nested inside another.
    parent: str | None = None


#: How most tests load a floor entry, which decides what shrinks what it pulls in.
#: `conftest`: an ancestor conftest. `hooks`: a conftest whose pytest hooks make it global.
#: `startup`: a configured startup module. `package`: a package initializer, run by every import
#: of the package's modules. `import`: a module most tests import. `declared`: a declared input.
FloorEntryKind = Literal["conftest", "hooks", "startup", "package", "import", "declared"]


class FloorEntry(ImpactModel):
    """A file most test files depend on directly: the floor is whatever the entries load."""

    path: str
    kind: FloorEntryKind
    #: Floor files this entry reaches, itself included.
    floor_files: int


class FloorCycle(ImpactModel):
    """
    The floor's largest import cycle: every member reaches every other.

    While the cycle holds, a startup file that loads one member loads all of them, so trimming
    what startup loads leaves the whole cycle in the floor as long as any route into it remains.
    """

    size: int
    #: The member the most other members depend on directly, where the cycle is easiest to see.
    hub: str
    hub_readers: int


class ChangedFileReach(ImpactModel):
    """
    One changed file's share of the selection: who loads it, and through what.

    `own` separates what the startup floor adds: the selected tests that would still load this
    file if the floor's entries (root conftest, startup modules, package initializers every test
    loads) imported nothing. Outside the floor, the hub is the file most of the remaining indirect
    loaders depend on directly on their way to the change, such as a directory conftest or a URL
    configuration a policy attaches to every HTTP test. Tests that import the change directly are
    its real users.
    """

    path: str
    #: Selected test files that depend on this file.
    tests: int
    #: Of those, test files that import it themselves.
    direct: int
    #: Of those, test files that still depend on it without the startup floor.
    own: int
    hub: str | None = None
    #: Selected test files that depend on `hub` directly and reach this file through it.
    hub_tests: int = 0
    hub_kind: FloorEntryKind | None = None


class FloorChange(ImpactModel):
    """The startup floor: non-test Python files that at least `share` of test files depend on."""

    share: float = Field(gt=0, le=1)
    before: int
    after: int
    added: list[str] = Field(default_factory=list)
    removed: list[str] = Field(default_factory=list)
    #: How the first added file enters the floor, from a file every test loads.
    path: list[PathStep] = Field(default_factory=list)
    #: The floor on this PR, sorted.
    files: list[str] = Field(default_factory=list)
    #: Files most tests depend on directly, largest share of the floor first: the floor is
    #: whatever these load, so they are where it shrinks.
    entries: list[FloorEntry] = Field(default_factory=list)
    cycle: FloorCycle | None = None


class BlastRadiusChange(ImpactModel):
    """A file whose change now selects many more test files than before this PR."""

    path: str
    before: int
    after: int
    #: A dependency this PR added that makes `path` reachable from more tests, then on to `path`.
    cause: list[PathStep] = Field(default_factory=list)


class ExplanationUnavailable(ImpactModel):
    """
    Written in place of an explanation when planning fell back to the complete suite.

    It replaces any explanation an earlier attempt of the same run uploaded, which would otherwise
    describe a plan this attempt did not run.
    """

    unavailable: str = Field(min_length=1)


class SelectionExplanation(ImpactModel):
    """Why a selection is as large as it is, and whether the change widened the graph."""

    base: str
    head: str
    selected: int
    total: int
    #: The complete suite ran because it was requested (a schedule, a dispatch, coverage, a label),
    #: not because the change reaches every test. Such a run times something other than a PR run.
    forced_full: bool = False
    #: Planner decisions, including the exact full override, fallback or padding reason.
    #: Older artifacts omit this field; readers must not guess the missing trigger.
    selection_reasons: list[str] = Field(default_factory=list)
    #: The tree floor and widening deltas compare against: the PR's merge base, else `base`.
    graph_base: str
    #: Traversal seeds that are startup-floor files: each alone selects nearly every test.
    floor_seeds: list[str] = Field(default_factory=list)
    routes: list[SelectionRoute] = Field(default_factory=list)
    #: From the file the largest route passes through (or a startup root) to a changed file.
    path: list[PathStep] = Field(default_factory=list)
    floor: FloorChange
    #: The changed files carrying the most selected tests, largest first.
    changes: list[ChangedFileReach] = Field(default_factory=list)
    widened: list[BlastRadiusChange] = Field(default_factory=list)

    @property
    def natural_full_suite(self) -> bool:
        """The change itself reached every test: a run comparable with ordinary PR runs."""
        return self.full_suite and not self.forced_full

    @property
    def full_suite(self) -> bool:
        return self.total > 0 and self.selected == self.total

    @property
    def graph_widened(self) -> bool:
        """
        The floor grew, or a file now reaches many more tests.

        Net growth, not any added file: splitting a module swaps a small new file in for the
        larger ones that leave, which is what the floor advice asks for.
        """
        return self.floor.after > self.floor.before or bool(self.widened)

    @property
    def graph_narrowed(self) -> bool:
        return self.floor.after < self.floor.before and not self.widened

    @property
    def top_funnel(self) -> SelectionRoute | None:
        """The outermost funnel carrying the most selected tests; routes are ordered largest first."""
        return next((route for route in self.routes if route.kind == "funnel" and route.parent is None), None)
