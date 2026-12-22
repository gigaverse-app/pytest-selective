"""Plan path-based pytest shards from historical per-test durations."""

import heapq
import json
import math
from collections import defaultdict
from collections.abc import Iterable, Mapping
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, RootModel

from pytest_selective.file_parts import FilePart, partition
from pytest_selective.impact_graph import matches
from pytest_selective.pytest_plugins import registers_plugins
from pytest_selective.test_inventory import (
    DEFAULT_TEST_FILE_PATTERNS as DEFAULT_TEST_FILE_PATTERNS,
)
from pytest_selective.test_inventory import discover_test_files as discover_inventory

DEFAULT_UNKNOWN_TEST_FILE_DURATION = 1.0
DEFAULT_MAX_UNIT_TESTS = 250
DEFAULT_MAX_UNIT_FILES = 10
#: Shards run as concurrent processes inside one job, so an added shard costs a
#: pytest startup rather than a runner. The bound that matters is the runner's
#: width, which the caller passes as `max_shards`.
DEFAULT_FILES_PER_SHARD = 30
DEFAULT_SHARD_SECONDS = 120.0


class DurationManifest(RootModel[dict[str, float]]):
    """Validated pytest node-id to duration mapping."""


class SplitUnit(BaseModel):
    """A collection-safe path and its historical execution weight."""

    model_config = ConfigDict(frozen=True)

    duration: float
    count: int
    file_count: int


class ShardPlan(BaseModel):
    """Paths assigned to one independent pytest runner."""

    paths: list[str]
    duration: float = 0.0
    count: int = 0
    #: The paths above this shard runs only in part. Another shard lists the same path.
    parts: list[FilePart] = Field(default_factory=list)


def file_path_for_nodeid(nodeid: str) -> str:
    """Return the filesystem path portion of a pytest node ID."""
    return nodeid.split("::", 1)[0]


def load_durations(path: Path) -> dict[str, float]:
    """Read and validate a pytest-split duration manifest."""
    return DurationManifest.model_validate_json(path.read_text()).root


def discover_test_files(
    test_roots: list[Path],
    test_file_patterns: tuple[str, ...] = DEFAULT_TEST_FILE_PATTERNS,
) -> set[Path]:
    """
    Discover conventionally named pytest modules below configured roots.

    A root may also be a single test module: file-level CI selection plans
    shards from individual changed files, and `Path.rglob` on a file would
    silently yield nothing.
    """
    return discover_inventory(test_roots, test_file_patterns)


def add_missing_test_files(
    durations: dict[str, float],
    test_roots: list[Path],
    unknown_test_file_duration: float = DEFAULT_UNKNOWN_TEST_FILE_DURATION,
    test_file_patterns: tuple[str, ...] = DEFAULT_TEST_FILE_PATTERNS,
) -> dict[str, float]:
    """
    Give new or intentionally unmeasured test files a small nonzero
    weight."""
    files = {test_file.as_posix() for test_file in discover_test_files(test_roots, test_file_patterns)}
    return _with_unmeasured(durations, files, unknown_test_file_duration)


def _unmeasured(file_path: str) -> str:
    """The key standing in for a file with no recorded duration."""
    return f"{file_path}::__unknown_duration__"


def _with_unmeasured(durations: dict[str, float], files: set[str], weight: float) -> dict[str, float]:
    known = {file_path_for_nodeid(nodeid) for nodeid in durations}
    return durations | {_unmeasured(path): weight for path in sorted(files - known)}


def _live_weights(durations: dict[str, float], files: set[str], unknown: float) -> dict[str, float]:
    # INVARIANT: historical durations may weight only the selected files.
    live = {nodeid: duration for nodeid, duration in durations.items() if file_path_for_nodeid(nodeid) in files}
    return _with_unmeasured(live, files, unknown)


def _stats_for_tests(tests: dict[str, float]) -> SplitUnit:
    return SplitUnit(
        duration=sum(tests.values()),
        count=len(tests),
        file_count=len({file_path_for_nodeid(nodeid) for nodeid in tests}),
    )


def _should_split(unit: SplitUnit, threshold: float, max_unit_tests: int, max_unit_files: int) -> bool:
    return unit.duration > threshold or unit.count > max_unit_tests or unit.file_count > max_unit_files


def discover_split_units(
    durations: dict[str, float],
    threshold: float = 50.0,
    max_unit_tests: int = DEFAULT_MAX_UNIT_TESTS,
    max_unit_files: int = DEFAULT_MAX_UNIT_FILES,
) -> dict[str, SplitUnit]:
    """Group node IDs into collection-efficient directory or file paths."""
    top_dirs: dict[str, dict[str, float]] = defaultdict(dict)
    for nodeid, duration in durations.items():
        file_path = file_path_for_nodeid(nodeid)
        parts = file_path.split("/")
        top_dir = f"{parts[0]}/{parts[1]}" if len(parts) >= 3 else "__root__"
        top_dirs[top_dir][nodeid] = duration

    units: dict[str, SplitUnit] = {}
    for top_dir, tests in top_dirs.items():
        top_stats = _stats_for_tests(tests)
        if top_dir == "__root__":
            for nodeid, duration in tests.items():
                file_path = file_path_for_nodeid(nodeid)
                previous = units.get(file_path)
                units[file_path] = SplitUnit(
                    duration=duration + (previous.duration if previous else 0.0),
                    count=1 + (previous.count if previous else 0),
                    file_count=1,
                )
            continue

        if not _should_split(top_stats, threshold, max_unit_tests, max_unit_files):
            units[top_dir] = top_stats
            continue

        sub_groups: dict[str, dict[str, float]] = defaultdict(dict)
        for nodeid, duration in tests.items():
            file_path = file_path_for_nodeid(nodeid)
            parts = file_path.split("/")
            sub_key = f"{top_dir}/{parts[2]}" if len(parts) >= 4 else file_path
            sub_groups[sub_key][nodeid] = duration

        for sub_key, sub_tests in sub_groups.items():
            sub_stats = _stats_for_tests(sub_tests)
            if not _should_split(sub_stats, threshold, max_unit_tests, max_unit_files):
                units[sub_key] = sub_stats
                continue

            file_groups: dict[str, dict[str, float]] = defaultdict(dict)
            for nodeid, duration in sub_tests.items():
                file_groups[file_path_for_nodeid(nodeid)][nodeid] = duration
            units.update({file_path: _stats_for_tests(file_tests) for file_path, file_tests in file_groups.items()})

    return units


def _tests_by_file(durations: dict[str, float]) -> dict[str, dict[str, float]]:
    file_groups: dict[str, dict[str, float]] = defaultdict(dict)
    for nodeid, duration in durations.items():
        file_groups[file_path_for_nodeid(nodeid)][nodeid] = duration
    return file_groups


def discover_file_units(durations: dict[str, float]) -> dict[str, SplitUnit]:
    """Group node durations into exact test-file units."""
    return {file_path: _stats_for_tests(tests) for file_path, tests in _tests_by_file(durations).items()}


def greedy_bin_pack(
    units: dict[str, SplitUnit], shard_count: int, file_parts: Mapping[str, list[SplitUnit]] | None = None
) -> list[ShardPlan]:
    """
    Assign longest units first to the currently lightest shard.

    A file in `file_parts` is assigned part by part, each to a different shard.
    """
    if shard_count < 1:
        raise ValueError("shard_count must be at least 1")

    file_parts = file_parts or {}
    work: list[tuple[SplitUnit, str, FilePart | None]] = [
        (unit, path, None) for path, unit in units.items() if path not in file_parts
    ]
    for path, pieces in file_parts.items():
        work += [(piece, path, FilePart(path, index, len(pieces))) for index, piece in enumerate(pieces, start=1)]
    shards = [ShardPlan(paths=[]) for _ in range(shard_count)]
    lightest = [(0.0, index) for index in range(shard_count)]
    for unit, path, part in sorted(
        work, key=lambda item: (-item[0].duration, item[1], item[2].index if item[2] else 0)
    ):
        # The lightest shard, the first of equals. A shard already holding a part of this file is passed over.
        passed_over = []
        while part is not None and any(other.path == path for other in shards[lightest[0][1]].parts):
            passed_over.append(heapq.heappop(lightest))
        _, index = heapq.heappop(lightest)
        shard = shards[index]
        shard.paths.append(path)
        shard.duration += unit.duration
        shard.count += unit.count
        if part is not None:
            shard.parts.append(part)
        for entry in [(shard.duration, index), *passed_over]:
            heapq.heappush(lightest, entry)
    for shard in shards:
        shard.paths.sort()
        shard.parts.sort(key=lambda part: part.path)
    return shards


def split_limits(files: Iterable[str], split_files: Mapping[str, int]) -> dict[str, int]:
    """
    The most parts each splittable file may have.

    An exact path wins over any glob, so one file can opt out with 1 or go higher; among matching
    globs the smallest number wins.
    """
    if any(limit < 1 for limit in split_files.values()):
        raise ValueError("split_files must allow at least 1 part per file")
    limits = {
        path: split_files[path]
        if path in split_files
        else min((limit for pattern, limit in split_files.items() if matches(path, [pattern])), default=1)
        for path in files
    }
    return {path: limit for path, limit in limits.items() if limit > 1}


def _part_units(tests: dict[str, float], count: int) -> list[SplitUnit]:
    """
    Predict each part's cost by dividing the recorded cases as pytest will divide the real ones.

    A cost recorded for the file as a whole is spread evenly. This weighs parts and nothing else: the
    session assigns the cases it collects, whatever was recorded.
    """
    cases = [nodeid for nodeid in tests if "::" in nodeid and nodeid != _unmeasured(file_path_for_nodeid(nodeid))]
    assigned = partition(cases, count)
    shared = sum(duration for nodeid, duration in tests.items() if nodeid not in assigned) / count
    durations = [shared] * count
    counts = [0] * count
    for nodeid, index in assigned.items():
        durations[index - 1] += tests[nodeid]
        counts[index - 1] += 1
    return [
        SplitUnit(duration=duration, count=case_count or 1, file_count=1)
        for duration, case_count in zip(durations, counts, strict=True)
    ]


def _pack_files(durations: dict[str, float], limits: dict[str, int], shard_count: int) -> list[ShardPlan]:
    """
    Pack whole files, or files in parts when that lowers the slowest shard.

    Every candidate caps a splittable file's share at one duration and splits each file only as far as
    that cap needs. Files are considered together: with two equally slow files, splitting either one
    alone gains nothing. Of equally good plans the one with the fewest parts wins, because each part
    repeats the file's collection and its module and session fixtures.
    """
    tests = _tests_by_file(durations)
    units = {path: _stats_for_tests(file_tests) for path, file_tests in tests.items()}
    best = greedy_bin_pack(units, shard_count)
    most = {path: min(limit, shard_count) for path, limit in limits.items() if path in units and units[path].duration}
    caps = {units[path].duration / count for path, limit in most.items() for count in range(2, limit + 1)}
    tried: set[tuple[tuple[str, int], ...]] = set()
    for cap in sorted(caps, reverse=True):
        # The tolerance keeps `duration / (duration / count)` from rounding up to another part.
        counts = {path: min(limit, math.ceil(units[path].duration / cap - 1e-9)) for path, limit in most.items()}
        split = tuple((path, count) for path, count in counts.items() if count > 1)
        if split in tried:
            continue
        tried.add(split)
        candidate = greedy_bin_pack(
            units, shard_count, {path: _part_units(tests[path], count) for path, count in split}
        )
        if _slowest(candidate) < _slowest(best) * (1 - 1e-9):
            best = candidate
    return best


def _slowest(shards: list[ShardPlan]) -> float:
    return max(shard.duration for shard in shards)


def _require_exact_partition(shards: list[ShardPlan], selected_files: set[str]) -> None:
    """
    Enforce the exact-manifest invariant at the production boundary: every current test module is
    assigned once, whole or as all of its parts, and nothing else is assigned."""
    whole: list[str] = []
    parts: dict[str, list[FilePart]] = defaultdict(list)
    for shard in shards:
        partial = {part.path: part for part in shard.parts}
        for path in shard.paths:
            if path in partial:
                parts[path].append(partial[path])
            else:
                whole.append(path)
    complete = all(
        sorted(part.index for part in found) == list(range(1, len(found) + 1))
        and {part.count for part in found} == {len(found)}
        for found in parts.values()
    )
    assigned = [*whole, *parts]
    if not complete or len(assigned) != len(set(assigned)) or set(assigned) != selected_files:
        raise ValueError("exact shard manifests must partition the complete test-file inventory")


def plan_shard_count(
    selected: list[str],
    durations: dict[str, float],
    *,
    max_shards: int,
    files_per_shard: int = DEFAULT_FILES_PER_SHARD,
    shard_seconds: float = DEFAULT_SHARD_SECONDS,
    split_files: Mapping[str, int] | None = None,
) -> int:
    """
    Size the shard pool from the selected work, not from the file count alone.

    Counting files reads every file as costing the same. A selection of thirty
    slow modules then plans one shard and runs for as long as a near-complete
    suite, while thirty trivial ones plan the same. Measured durations are
    already on disk for the planner, so the pool follows the work.

    The duration rule may only add shards: an unmeasured or stale manifest reads
    as no work, and sizing down on that would make every fresh selection serial.
    Shards never outnumber the files they would hold, because a file is the
    smallest schedulable unit and an emptier plan still starts a pytest process.
    With `split_files`, a file counts for as many units as its parts will fill.
    """
    if not selected:
        return 0
    by_files = math.ceil(len(selected) / files_per_shard)
    chosen = set(selected)
    measured = sum(duration for nodeid, duration in durations.items() if file_path_for_nodeid(nodeid) in chosen)
    by_duration = math.ceil(measured / shard_seconds) if measured > 0 else 1
    limits = split_limits(sorted(chosen), split_files or {})
    units = len(selected) + sum(limit - 1 for limit in limits.values())
    count = max(1, min(max_shards, units, max(by_files, by_duration)))
    weights = _live_weights(durations, chosen, DEFAULT_UNKNOWN_TEST_FILE_DURATION)
    while limits and count > len(selected):
        # Whether a file is split depends on the shards there are, so ask the packer and drop the empty ones.
        used = sum(bool(shard.paths) for shard in _pack_files(weights, limits, count))
        if used == count:
            break
        count = used
    return count


def plan_shards(
    durations: dict[str, float],
    test_roots: list[Path],
    shard_count: int,
    threshold: float = 50.0,
    max_unit_tests: int = DEFAULT_MAX_UNIT_TESTS,
    max_unit_files: int = DEFAULT_MAX_UNIT_FILES,
    unknown_test_file_duration: float = DEFAULT_UNKNOWN_TEST_FILE_DURATION,
    exact_files: bool = False,
    test_file_patterns: tuple[str, ...] = DEFAULT_TEST_FILE_PATTERNS,
    split_files: Mapping[str, int] | None = None,
) -> list[ShardPlan]:
    """
    Build shard plans after dropping stale paths and adding current
    files.

    `split_files` maps a path or glob to the most parts that file may be divided into. A file is
    divided only when that lowers the predicted slowest shard; its parts are in `ShardPlan.parts`.
    """
    if split_files and not exact_files:
        raise ValueError("split_files needs exact_files: a shard that names a directory cannot hold part of a file")
    selected_files = {path.as_posix() for path in discover_test_files(test_roots, test_file_patterns)}
    complete_durations = _live_weights(durations, selected_files, unknown_test_file_duration)
    if exact_files:
        shards = _pack_files(complete_durations, split_limits(sorted(selected_files), split_files or {}), shard_count)
    else:
        units = discover_split_units(complete_durations, threshold, max_unit_tests, max_unit_files)
        shards = greedy_bin_pack({path: unit for path, unit in units.items() if Path(path).exists()}, shard_count)
    if shard_count > 1 and any(registers_plugins(Path(path).read_bytes()) for path in sorted(selected_files)):
        # A test module can register fixtures/hooks for every other collected
        # module. Independent sessions would lose that registration. Keep one
        # complete session, with empty manifests for unused runner slots.
        # Root-conftest registrations remain parallel: pytest loads them in
        # every process automatically. No test is duplicated to load a plugin.
        combined = _stats_for_tests(complete_durations)
        shards = [ShardPlan(paths=sorted(selected_files), duration=combined.duration, count=combined.count)]
        shards.extend(ShardPlan(paths=[]) for _ in range(shard_count - 1))
    if exact_files:
        _require_exact_partition(shards, selected_files)
    return shards


def write_shard_files(shards: list[ShardPlan], output_dir: Path) -> None:
    """
    Write one newline-delimited pytest path file per shard.

    A shard that runs part of a file also gets `group-N.args`: the pytest arguments, one per line, to
    pass beside the paths. Without them that shard runs the whole file, which repeats work but loses none.
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    for stale in output_dir.glob("group-*.args"):
        # Left by an earlier plan in this directory, these would drop cases from the new one.
        stale.unlink()
    for index, shard in enumerate(shards, start=1):
        content = "\n".join(shard.paths)
        (output_dir / f"group-{index}.txt").write_text(f"{content}\n" if content else "")
        if shard.parts:
            arguments = "".join(f"{part.argument}\n" for part in shard.parts)
            (output_dir / f"group-{index}.args").write_text(arguments, encoding="utf-8")


def merge_duration_files(input_files: list[Path], output_file: Path) -> dict[str, float]:
    """
    Merge disjoint shard manifests, retaining the maximum duplicate
    duration."""
    merged: dict[str, float] = {}
    for input_file in input_files:
        if not input_file.is_file() or input_file.stat().st_size == 0:
            continue
        for nodeid, duration in load_durations(input_file).items():
            merged[nodeid] = max(duration, merged.get(nodeid, duration))
    ordered = dict(sorted(merged.items()))
    output_file.write_text(json.dumps(ordered, indent=4) + "\n")
    return ordered
