"""One slow file as several parts: real pytest sessions, and plans built from the same partition."""

# gv:test-dependency: src/pytest_selective/plugin.py

import itertools
import json
import re
from pathlib import Path

import pytest

from pytest_selective.file_parts import PART_PROPERTY, FilePart, digest, partition
from pytest_selective.impact_cli import main
from pytest_selective.impact_models import ImpactConfig
from pytest_selective.pytest_sharding import plan_shard_count, plan_shards, write_shard_files
from tests.testing.pytest_session import run_pytest

SLOW = "tests/test_slow.py"
OTHER = "tests/test_other.py"
CASES = (
    "import pytest\n"
    "@pytest.mark.parametrize('case', [{cases}])\n"
    "def test_case(case): pass\n"
    "class TestGroup:\n"
    "    def test_first(self): pass\n"
    "    def test_second(self): pass\n"
)
GROUP = {f"{SLOW}::TestGroup::test_first", f"{SLOW}::TestGroup::test_second"}


def slow_file(repo: Path, *cases: str) -> set[str]:
    (repo / SLOW).write_text(CASES.format(cases=", ".join(map(repr, cases))), encoding="utf-8")
    return {f"{SLOW}::test_case[{case}]" for case in cases} | GROUP


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (tmp_path / "tests").mkdir()
    slow_file(tmp_path, *"abcdef")
    (tmp_path / OTHER).write_text("def test_other(): pass\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def run_ids(repo: Path, *args: str, code: int = 0) -> list[str]:
    result = run_pytest(repo, "-rA", *args)
    assert result.returncode == code, result.stdout + result.stderr
    return re.findall(r"^PASSED (\S+)", result.stdout, re.MULTILINE)


def run_parts(repo: Path, count: int, *args: str, path: str = SLOW) -> list[list[str]]:
    return [run_ids(repo, path, f"--selective-part={path}={index}/{count}", *args) for index in range(1, count + 1)]


@pytest.mark.parametrize("workers", [[], ["-n", "2"]])
@pytest.mark.parametrize("count", [2, 3])
def test_the_parts_run_every_case_of_the_file_exactly_once(repo: Path, count: int, workers: list[str]) -> None:
    parts = run_parts(repo, count, *workers)

    ran = list(itertools.chain.from_iterable(parts))
    assert sorted(ran) == sorted(slow_file(repo, *"abcdef"))
    assert all(parts)


def test_only_the_named_file_is_divided(repo: Path) -> None:
    ran = [run_ids(repo, "tests", f"--selective-part={SLOW}={index}/2") for index in (1, 2)]

    assert all("tests/test_other.py::test_other" in ids for ids in ran)
    assert not {i for i in ran[0] if i.startswith(SLOW)} & {i for i in ran[1] if i.startswith(SLOW)}


def test_a_part_with_no_case_succeeds_but_an_empty_filter_still_fails(repo: Path) -> None:
    parts = run_parts(repo, 11)
    assert sorted(itertools.chain.from_iterable(parts)) == sorted(slow_file(repo, *"abcdef"))
    assert parts[-1] == []

    # A mistyped filter must not turn green on every shard.
    assert run_ids(repo, SLOW, f"--selective-part={SLOW}=1/2", "-k", "does_not_exist", code=5) == []


def test_filters_choose_the_cases_the_parts_divide(repo: Path) -> None:
    slow_file(repo, "alpha", "beta", "gamma")
    parts = run_parts(repo, 2, "-k", "test_first or alpha or beta")

    assert sorted(map(len, parts)) == [1, 2]
    assert set(itertools.chain.from_iterable(parts)) == {
        f"{SLOW}::test_case[alpha]",
        f"{SLOW}::test_case[beta]",
        f"{SLOW}::TestGroup::test_first",
    }


def test_shards_collecting_in_different_orders_still_agree(repo: Path) -> None:
    """Position in the collected list would lose cases here; position among sorted ids cannot."""
    (repo / "conftest.py").write_text(
        "import os\ndef pytest_collection_modifyitems(items):\n    if os.environ.get('BACKWARDS'): items.reverse()\n",
        encoding="utf-8",
    )
    first = run_ids(repo, SLOW, f"--selective-part={SLOW}=1/2")
    with pytest.MonkeyPatch.context() as environment:
        environment.setenv("BACKWARDS", "1")
        second = run_ids(repo, SLOW, f"--selective-part={SLOW}=2/2")

    assert sorted(first + second) == sorted(slow_file(repo, *"abcdef"))


def test_module_fixtures_run_once_per_part(repo: Path) -> None:
    (repo / SLOW).write_text(
        "import pytest\n"
        "@pytest.fixture(scope='module')\n"
        "def server():\n"
        "    with open('setups', 'a') as log: log.write('x')\n"
        "@pytest.mark.parametrize('case', range(4))\n"
        "def test_case(server, case): pass\n",
        encoding="utf-8",
    )
    run_parts(repo, 2)

    assert (repo / "setups").read_text() == "xx"


@pytest.mark.parametrize(
    ("args", "message"),
    [
        ([SLOW, f"--selective-part={SLOW}=3/2"], "between 1/2 and 2/2"),
        ([SLOW, f"--selective-part={SLOW}"], "FILE=INDEX/COUNT"),
        ([SLOW, "--selective-part=tests/test_gone.py=1/2"], "does not exist"),
        ([OTHER, f"--selective-part={SLOW}=1/2"], "does not collect"),
        ([SLOW, f"--selective-part={SLOW}=1/2", f"--selective-part={SLOW}=2/2"], "more than one part"),
        ([SLOW, f"--selective-part={SLOW}=1/2", "--lf"], "--lf"),
        ([SLOW, f"--selective-part={SLOW}=1/2", "--sw"], "--stepwise"),
    ],
)
def test_a_part_that_could_lose_cases_is_refused(repo: Path, args: list[str], message: str) -> None:
    result = run_pytest(repo, *args)

    assert result.returncode == 4, result.stdout + result.stderr
    assert message in result.stdout + result.stderr


def plan(repo: Path, durations: dict[str, float], shards: int, split_files: dict[str, int]):
    planned = plan_shards(durations, [Path("tests")], shards, exact_files=True, split_files=split_files)
    write_shard_files(planned, repo / "splits")
    return planned


def execute(repo: Path, shards: int) -> list[str]:
    """Run each written shard as a consumer does: its paths, plus its pytest arguments when it has any."""
    ran: list[str] = []
    for index in range(1, shards + 1):
        paths = (repo / f"splits/group-{index}.txt").read_text().splitlines()
        arguments = repo / f"splits/group-{index}.args"
        if paths:
            ran += run_ids(repo, *paths, *(arguments.read_text().splitlines() if arguments.exists() else []))
    return ran


def test_a_new_case_runs_once_although_the_plan_never_measured_it(repo: Path) -> None:
    measured = {nodeid: 10.0 for nodeid in slow_file(repo, *"abcdef")}
    current = slow_file(repo, "a", "b", "c", "renamed", "new")

    shards = plan(repo, measured, 3, {SLOW: 3})

    assert sum(bool(shard.parts) for shard in shards) > 1
    assert sorted(execute(repo, 3)) == sorted([*current, "tests/test_other.py::test_other"])

    # CONTROL: handing out the recorded node ids, as a duration splitter naturally would, loses them.
    naive = {nodeid for nodeid in measured if nodeid in current}
    assert current - naive == {f"{SLOW}::test_case[renamed]", f"{SLOW}::test_case[new]"}


def test_a_split_lowers_the_slowest_shard(repo: Path) -> None:
    durations = {nodeid: 10.0 for nodeid in slow_file(repo, *"abcdef")} | {f"{OTHER}::test_other": 5.0}

    whole = plan(repo, durations, 3, {})
    split = plan(repo, durations, 3, {SLOW: 3})

    assert max(shard.duration for shard in whole) == 80.0
    assert max(shard.duration for shard in split) == 30.0
    assert [part for shard in split for part in shard.parts if part.path == SLOW]
    assert sum(shard.duration for shard in split) == 85.0


def test_two_equally_slow_files_are_both_split(repo: Path) -> None:
    """Splitting either one alone does not help, so a search one file at a time would split neither."""
    planned = plan(repo, {SLOW: 100.0, OTHER: 100.0}, 4, {"tests/*.py": 2})

    assert [shard.duration for shard in planned] == [50.0] * 4


@pytest.mark.parametrize(
    ("durations", "shards"),
    [
        ({SLOW: 10.0, OTHER: 100.0}, 2),  # another file already sets the slowest shard
        ({f"{SLOW}::test_case[a]": 50.0, f"{SLOW}::test_case[b]": 0.0, OTHER: 1.0}, 3),  # one case is all the time
        ({SLOW: 100.0}, 1),
    ],
)
def test_a_split_that_would_not_help_is_not_made(repo: Path, durations: dict[str, float], shards: int) -> None:
    assert not any(shard.parts for shard in plan(repo, durations, shards, {SLOW: 4}))
    assert not list((repo / "splits").glob("*.args"))


def test_without_split_files_the_shard_files_are_unchanged(repo: Path) -> None:
    durations = {SLOW: 100.0, OTHER: 1.0}
    plan(repo, durations, 2, {SLOW: 2})
    assert list((repo / "splits").glob("group-*.args"))

    # The same directory again: a part left over from the previous plan would drop cases.
    plan(repo, durations, 2, {})

    assert {path.name: path.read_bytes().split() for path in (repo / "splits").iterdir()} == {
        "group-1.txt": [SLOW.encode()],
        "group-2.txt": [OTHER.encode()],
    }


def test_a_module_that_registers_plugins_keeps_the_whole_session_together(repo: Path) -> None:
    (repo / "tests/test_registers.py").write_text("pytest_plugins = ['json']\ndef test_it(): pass\n", encoding="utf-8")

    shards = plan(repo, {SLOW: 100.0}, 3, {SLOW: 3})

    assert [len(shard.paths) for shard in shards] == [3, 0, 0]
    assert not any(shard.parts for shard in shards)


def test_an_exact_path_overrides_a_glob_and_the_tightest_glob_wins(repo: Path) -> None:
    durations = {SLOW: 150.0, OTHER: 100.0}

    def counts(split_files: dict[str, int]) -> dict[str, int]:
        return {part.path: part.count for shard in plan(repo, durations, 8, split_files) for part in shard.parts}

    assert counts({"tests/*.py": 2, SLOW: 3}) == {SLOW: 3, OTHER: 2}
    assert counts({"tests/*.py": 3, SLOW: 1}) == {}  # the unsplit file already sets the slowest shard
    assert counts({"tests/**": 4, "tests/test_*.py": 2}) == {SLOW: 2, OTHER: 2}


def test_splitting_needs_exact_file_shards(repo: Path) -> None:
    with pytest.raises(ValueError, match="exact_files"):
        plan_shards({}, [Path("tests")], 2, split_files={SLOW: 2})
    with pytest.raises(ValueError, match="at least 1"):
        plan(repo, {}, 2, {SLOW: 0})


def test_the_shard_count_grows_only_for_shards_the_parts_will_fill() -> None:
    def count(durations: dict[str, float], split_files: dict[str, int] | None = None) -> int:
        return plan_shard_count([SLOW, OTHER], durations, max_shards=8, shard_seconds=100.0, split_files=split_files)

    slow = {SLOW: 900.0, OTHER: 1.0}
    assert count(slow) == 2
    assert count(slow, {SLOW: 4}) == 5
    # The unsplittable file sets the slowest shard, so its neighbour stays whole and no shard is empty.
    assert count({SLOW: 10.0, OTHER: 900.0}, {SLOW: 4}) == 2


def test_the_partition_covers_every_id_once_and_ignores_order() -> None:
    ids = [f"x::test[{index}]" for index in range(10)]

    assigned = partition(ids, 4)

    assert assigned == partition(reversed(ids), 4)
    assert set(assigned) == set(ids) and set(assigned.values()) == {1, 2, 3, 4}


def test_a_part_survives_the_command_line_and_odd_paths() -> None:
    part = FilePart(path="tests/a=b/test_x.py", index=2, count=4)

    assert FilePart.parse(str(part)) == part
    assert part.argument == "--selective-part=tests/a=b/test_x.py=2/4"


@pytest.mark.parametrize("workers", [[], ["-n", "2"]])
def test_the_junit_report_names_its_part(repo: Path, workers: list[str]) -> None:
    run_ids(repo, "tests", f"--selective-part={SLOW}=1/2", "--junitxml=part.xml", *workers)
    run_ids(repo, "tests", "--junitxml=whole.xml", *workers)

    assert f'<property name="{PART_PROPERTY}" value="{SLOW}=1/2"' in (repo / "part.xml").read_text(encoding="utf-8")
    assert PART_PROPERTY not in (repo / "whole.xml").read_text(encoding="utf-8")


def test_the_junit_report_names_its_part_as_it_names_the_cases(repo: Path) -> None:
    # Pytest names cases from its root directory, which can be above the directory it runs in.
    result = run_pytest(
        repo / "tests",
        "test_slow.py",
        "--selective-part=test_slow.py=1/2",
        "--junitxml=part.xml",
        "-ojunit_family=xunit1",
    )

    assert result.returncode == 0, result.stdout + result.stderr
    report = (repo / "tests/part.xml").read_text(encoding="utf-8")
    assert f'<property name="{PART_PROPERTY}" value="{SLOW}=1/2"' in report
    assert {file.replace("\\", "/") for file in re.findall(r'file="([^"]+)"', report)} == {SLOW}


@pytest.mark.parametrize("split_files", [{}, {SLOW: 2}])
def test_a_derived_config_names_split_files_only_when_used(tmp_path: Path, split_files: dict[str, int]) -> None:
    # A released action rejects a field it does not know, so an unused one must not reach it.
    graph = {"test_roots": ["tests"], **({"split_files": split_files} if split_files else {})}
    lanes, output = tmp_path / "lanes.json", tmp_path / "impact.json"
    lanes.write_text(
        json.dumps({"graph": graph, "global_inputs": [], "lanes": {"unit": {"roots": ["tests"]}}}), encoding="utf-8"
    )

    assert main(["file-config", "--lanes", str(lanes), "--output", str(output)]) == 0

    derived = json.loads(output.read_text(encoding="utf-8"))
    assert derived.pop("split_files", {}) == split_files
    assert ("split_files" in json.loads(output.read_text(encoding="utf-8"))) == bool(split_files)
    assert derived.keys() == ImpactConfig.model_fields.keys() - {"split_files"}


@pytest.mark.parametrize("workers", [[], ["-n", "2"]])
def test_a_plugin_can_read_what_the_session_collected(repo: Path, workers: list[str]) -> None:
    """CI-esta proves the parts add up to the file from these records, on the xdist controller too."""
    (repo / "conftest.py").write_text(
        "import pytest\n"
        "from pytest_selective.plugin import collected_parts\n"
        "@pytest.hookimpl(trylast=True)\n"
        "def pytest_sessionfinish(session):\n"
        "    if not hasattr(session.config, 'workerinput'):\n"
        "        with open('parts', 'a') as log:\n"
        "            for each in collected_parts(session.config):\n"
        "                print(each.part, each.kept, each.total, each.digest, file=log)\n",
        encoding="utf-8",
    )
    run_parts(repo, 3, *workers)

    records = [line.split() for line in (repo / "parts").read_text().splitlines()]
    assert [record[0] for record in records] == [f"{SLOW}={index}/3" for index in (1, 2, 3)]
    assert sum(int(record[1]) for record in records) == 8
    assert {tuple(record[2:]) for record in records} == {("8", digest(slow_file(repo, *"abcdef")))}


def test_the_config_validates_split_files() -> None:
    assert ImpactConfig(test_roots=["tests"], split_files={SLOW: 4}).split_files == {SLOW: 4}
    for invalid in ({SLOW: 0}, {"/tests/test_slow.py": 2}, {"../test_slow.py": 2}):
        with pytest.raises(ValueError):
            ImpactConfig(test_roots=["tests"], split_files=invalid)
