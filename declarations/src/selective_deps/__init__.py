"""Parse dependency declarations without pytest, Git, caches or language analysis.

Callers provide tracked paths and manifest bytes, then combine the returned edges
with their language's import graph. Content nodes are leaves, not executable imports.
"""

import posixpath
import threading
from collections import OrderedDict
from collections.abc import Collection, Mapping

from .models import (
    CONTENTS_PREFIX,
    DependencyInputs,
    DependencyManifest,
    ManifestDependencyRule,
    contents_node,
    file_of,
)
from .parser import (
    DIRECTORY_MANIFEST,
    SIDECAR_SUFFIX,
    DependencyDeclarationError,
    _FileInventory,
    _is_directory_manifest,
    _manifest_edges,
    is_declaration,
    manifest_edges,
    match_inputs,
    parse_manifest,
)

__all__ = [
    "CONTENTS_PREFIX",
    "DIRECTORY_MANIFEST",
    "SIDECAR_SUFFIX",
    "DependencyDeclarationError",
    "DependencyInputs",
    "DependencyManifest",
    "ManifestDependencyRule",
    "contents_node",
    "crowded_sidecars",
    "dependency_edges",
    "file_of",
    "is_declaration",
    "manifest_edges",
    "match_inputs",
    "parse_manifest",
]

_EDGE_CACHE_MAXSIZE = 4
_edge_cache: OrderedDict[
    tuple[frozenset[str], tuple[tuple[str, bytes], ...]],
    dict[str, frozenset[str]],
] = OrderedDict()
_edge_cache_lock = threading.Lock()


def dependency_edges(
    manifests: Mapping[str, bytes], files: Collection[str], *, revision: str = "inputs"
) -> dict[str, set[str]]:
    """Validated reader-to-input edges from one consistent repository snapshot.

    ``files`` includes every tracked file, including declarations. ``manifests``
    supplies the bytes of every declaration in that inventory. Missing bytes,
    invalid patterns and patterns matching no files are authoring errors.
    No files are opened, Git commands run, or Python modules analyzed here.
    """
    files_key = files if isinstance(files, frozenset) else frozenset(files)
    manifests_key = tuple(sorted(manifests.items()))
    cache_key: tuple[frozenset[str], tuple[tuple[str, bytes], ...]] | None = (files_key, manifests_key)
    cached: dict[str, frozenset[str]] | None = None
    try:
        with _edge_cache_lock:
            cached = _edge_cache.get(cache_key)
            if cached is not None:
                _edge_cache.move_to_end(cache_key)
    except TypeError:
        cache_key = None
    if cached is not None:
        return {reader: set(inputs) for reader, inputs in cached.items()}

    expected = {path for path in files_key if is_declaration(path)}
    manifest_paths = set(manifests)
    if manifest_paths != expected:
        raise DependencyDeclarationError(
            f"{revision}: declaration inventory mismatch; missing {sorted(expected - manifest_paths)}, "
            f"unexpected {sorted(manifest_paths - expected)}"
        )
    edges: dict[str, set[str]] = {}
    if manifests_key:
        inventory = _FileInventory(files_key)
        reader_inventory = (
            _FileInventory(files_key - expected)
            if any(_is_directory_manifest(path) for path, _ in manifests_key)
            else None
        )
        for path, source in manifests_key:
            for reader, inputs in _manifest_edges(path, source, revision, inventory, reader_inventory).items():
                existing = edges.get(reader)
                if existing is None:
                    edges[reader] = inputs
                else:
                    existing.update(inputs)
    if cache_key is not None:
        frozen = {reader: frozenset(inputs) for reader, inputs in edges.items()}
        with _edge_cache_lock:
            _edge_cache[cache_key] = frozen
            _edge_cache.move_to_end(cache_key)
            while len(_edge_cache) > _EDGE_CACHE_MAXSIZE:
                _edge_cache.popitem(last=False)
    return edges


def crowded_sidecars(files: Collection[str]) -> dict[str, list[str]]:
    """Directories holding more than one file sidecar, each a candidate for one directory manifest.

    Tools report these so authors write one `.gv-dependencies.yaml` per directory instead of
    a sidecar per reader. Paths are sorted; a repository-root directory is ``"."``.
    """
    by_directory: dict[str, list[str]] = {}
    for path in sorted(files):
        if path.endswith(SIDECAR_SUFFIX):
            by_directory.setdefault(posixpath.dirname(path) or ".", []).append(path)
    return {directory: paths for directory, paths in by_directory.items() if len(paths) > 1}
