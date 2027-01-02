"""Reader-owned declarations: one path language and one YAML rule boundary."""

import bisect
import functools
import re
import sys
from collections.abc import Collection
from collections.abc import Set as AbstractSet
from pathlib import PurePosixPath

import yaml

from .models import DependencyManifest, contents_node

SIDECAR_SUFFIX = ".gv-dependency.yaml"
DIRECTORY_MANIFEST = ".gv-dependencies.yaml"
STEM = "{stem}"
_DIRECTORY_MANIFEST_SUFFIX = f"/{DIRECTORY_MANIFEST}"


class DependencyDeclarationError(ValueError):
    """An authoring error which must never become a successful full fallback."""


def _is_directory_manifest(path: str) -> bool:
    if path == DIRECTORY_MANIFEST or path.endswith(_DIRECTORY_MANIFEST_SUFFIX):
        return True
    if path.endswith(("/", "/.")):
        return PurePosixPath(path).name == DIRECTORY_MANIFEST
    return False


def is_declaration(path: str) -> bool:
    return path.endswith(SIDECAR_SUFFIX) or _is_directory_manifest(path)


def _prefix_upper_bound(prefix: str) -> str | None:
    """Smallest string strictly greater than every string starting with ``prefix``, or None if unbounded."""
    for index in range(len(prefix) - 1, -1, -1):
        codepoint = ord(prefix[index])
        if codepoint < sys.maxunicode:
            return prefix[:index] + chr(codepoint + 1)
    return None


class _FileInventory:
    """Tracked file set with a lazily sorted list for prefix-narrowed glob queries."""

    __slots__ = ("files", "_ordered")

    def __init__(self, files: AbstractSet[str]) -> None:
        self.files = files
        self._ordered: list[str] | None = None

    def __contains__(self, path: object) -> bool:
        return path in self.files

    def ordered(self) -> list[str]:
        if self._ordered is None:
            self._ordered = sorted(self.files)
        return self._ordered

    def with_prefix(self, prefix: str) -> list[str]:
        ordered = self.ordered()
        if not prefix:
            return ordered
        start = bisect.bisect_left(ordered, prefix)
        upper = _prefix_upper_bound(prefix)
        end = len(ordered) if upper is None else bisect.bisect_left(ordered, upper, start)
        return ordered[start:end]


@functools.lru_cache(maxsize=4096)
def _path_pattern(pattern: str) -> re.Pattern[str]:
    """Compile our validated *, ?, ** language on every supported Python.

    A slash is never matched by an ordinary wildcard; a whole ** segment can
    consume zero or more directories. Hidden files are ordinary tracked inputs.
    """
    segments = pattern.split("/")
    expression = ""
    for index, segment in enumerate(segments):
        last = index == len(segments) - 1
        if segment == "**":
            expression += ".*" if last else "(?:[^/]+/)*"
        else:
            expression += "".join("[^/]*" if c == "*" else "[^/]" if c == "?" else re.escape(c) for c in segment)
            if not last:
                expression += "/"
    return re.compile(expression, re.DOTALL)


def _first_wildcard(path: str) -> int:
    star = path.find("*")
    question = path.find("?")
    if star < 0:
        return question
    if question < 0:
        return star
    return star if star < question else question


def _candidates_with_prefix(files: AbstractSet[str] | _FileInventory, prefix: str) -> Collection[str]:
    if isinstance(files, _FileInventory):
        return files.with_prefix(prefix)
    if not prefix:
        return files
    return [path for path in files if path.startswith(prefix)]


def _match_inputs(
    pattern: str, files: AbstractSet[str] | _FileInventory, location: str, directory: str = "."
) -> set[str]:
    parts = pattern.split("/")
    if (
        any(part in {"", ".", ".."} for part in parts)
        or any(char in pattern for char in "\\:[]{}")
        or any("**" in part and part != "**" for part in parts)
    ):
        raise DependencyDeclarationError(f"{location}: invalid repository-relative dependency pattern {pattern!r}")
    rooted = pattern if directory == "." else f"{directory}/{pattern}"
    cut = _first_wildcard(rooted)
    if cut < 0:
        targets = {rooted} if rooted in files else set()
    else:
        candidates = _candidates_with_prefix(files, rooted[:cut])
        if rooted[cut:] == "**" and (cut == 0 or rooted[cut - 1] == "/"):
            targets = set(candidates)
        else:
            fullmatch = _path_pattern(rooted).fullmatch
            targets = {path for path in candidates if fullmatch(path)}
    if not targets:
        raise DependencyDeclarationError(f"{location}: test dependency {pattern!r} matches no tracked files")
    return targets


def match_inputs(pattern: str, files: set[str], location: str, directory: str = ".") -> set[str]:
    return _match_inputs(pattern, files, location, directory)


def _check_yaml_keys(node: yaml.Node, seen: set[int]) -> None:
    # Reject aliases and duplicate keys: neither may silently hide a rule.
    if id(node) in seen:
        raise DependencyDeclarationError("YAML aliases are not supported")
    seen.add(id(node))
    if isinstance(node, yaml.MappingNode):
        keys: set[str] = set()
        for key, value in node.value:
            if not isinstance(key, yaml.ScalarNode) or key.tag != "tag:yaml.org,2002:str" or key.value in keys:
                raise DependencyDeclarationError(f"line {key.start_mark.line + 1}: duplicate or non-string YAML key")
            keys.add(key.value)
            _check_yaml_keys(value, seen)
    elif isinstance(node, yaml.SequenceNode):
        for child in node.value:
            _check_yaml_keys(child, seen)


def parse_manifest(source: bytes, location: str) -> DependencyManifest:
    try:
        # Use SafeLoader unconditionally so acceptance and caret diagnostics stay
        # identical across environments regardless of whether libyaml is present.
        loader = yaml.SafeLoader(source.decode("utf-8-sig"))
        try:
            node = loader.get_single_node()
            if node is not None:
                _check_yaml_keys(node, set())
            data = loader.construct_document(node) if node is not None else None
        finally:
            loader.dispose()
        return DependencyManifest.model_validate(data)
    except (ValueError, yaml.YAMLError) as error:
        raise DependencyDeclarationError(f"{location}: {error}") from error


def _manifest_edges(
    path: str,
    source: bytes,
    tree: str,
    inventory: _FileInventory,
    reader_inventory: _FileInventory | None = None,
) -> dict[str, set[str]]:
    location = f"{tree}:{path}"
    is_directory = _is_directory_manifest(path)
    owner = path.removesuffix(SIDECAR_SUFFIX)
    if not is_directory and (owner not in inventory.files or is_declaration(owner)):
        raise DependencyDeclarationError(f"{location}: sidecar must belong to an existing non-sidecar tracked file")
    manifest = parse_manifest(source, location)
    directory = str(PurePosixPath(path).parent)
    # A file sidecar already names its sole reader. Only directory manifests
    # need to discover readers across the repository inventory.
    if is_directory and reader_inventory is None:
        reader_inventory = _FileInventory({file for file in inventory.files if not is_declaration(file)})
    edges: dict[str, set[str]] = {} if is_directory else {owner: {path}}
    for index, rule in enumerate(manifest.dependencies, 1):
        rule_location = f"{location}:rule {index}"
        if is_directory and not rule.readers:
            raise DependencyDeclarationError(f"{rule_location}: directory rule requires readers")
        if not is_directory and "readers" in rule.model_fields_set:
            raise DependencyDeclarationError(f"{rule_location}: file sidecar must not specify readers")
        readers = {owner}
        if is_directory:
            assert rule.readers is not None
            assert reader_inventory is not None
            readers = _expand(rule.readers, reader_inventory, directory, rule_location)
        by_input: dict[tuple[str, str], set[str]] = {}
        per_reader = any(STEM in pattern for pattern in rule.inputs)
        for reader in sorted(readers):
            # Resolve each reader's inputs separately: a sibling's matching files
            # must neither widen this reader nor conceal its missing inputs.
            input_directory = str(PurePosixPath(reader).parent) if rule.relative_to == "reader" else directory
            stem = _stem(reader, f"{rule_location}:reader {reader}") if per_reader else ""
            if (input_directory, stem) not in by_input:
                inputs = _expand(
                    [pattern.replace(STEM, stem) for pattern in rule.inputs],
                    inventory,
                    input_directory,
                    f"{rule_location}:reader {reader}",
                )
                by_input[input_directory, stem] = (
                    inputs if rule.kind == "import" else {contents_node(target) for target in inputs}
                ) | {path}
            dependencies = by_input[input_directory, stem]
            reader_edges = edges.get(reader)
            if reader_edges is None:
                reader_edges = set(dependencies)
                reader_edges.discard(reader)
                edges[reader] = reader_edges
            else:
                reader_edges.update(dependencies)
                reader_edges.discard(reader)
    return edges


def manifest_edges(path: str, source: bytes, tree: str, files: set[str]) -> dict[str, set[str]]:
    return _manifest_edges(path, source, tree, _FileInventory(files))


def _stem(reader: str, location: str) -> str:
    """The reader's file name before its first dot: `run.test.mjs` names `run`."""
    stem = PurePosixPath(reader).name.split(".", 1)[0]
    if not stem:
        raise DependencyDeclarationError(f"{location}: {STEM} needs a reader name that does not start with a dot")
    return stem


def _expand(patterns: list[str], files: AbstractSet[str] | _FileInventory, directory: str, location: str) -> set[str]:
    targets: set[str] = set()
    for pattern in patterns:
        targets.update(
            _match_inputs(
                pattern[2:] if pattern.startswith("//") else pattern,
                files,
                location,
                "." if pattern.startswith("//") else directory,
            )
        )
    return targets
