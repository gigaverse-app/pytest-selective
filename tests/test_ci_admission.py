"""Every runtime test command must be admitted by dependency selection."""
# gv:test-dependency: .github/workflows/ci.yml
# gv:test-dependency: .github/workflows/public-actions.yml
# gv:test-dependency: .github/ci-lanes.json

import fnmatch
import json
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = (
    "pytest ",
    "-m unittest",
    "node --test",
    "run_ci_tests.py",
    "pytest-selective execute-plan",
    "smoke_distribution.py",
    "check_wheel.py",
    "check_core_is_framework_free.py",
    "scripts/tutorial.py",
    "ci-esta-pytest",
)


def test_runtime_commands_have_selection_and_failure_fallback():
    for path in (ROOT / ".github/workflows").glob("*.y*ml"):
        # Release/full checkpoints deliberately execute everything.
        if path.name not in {"ci.yml", "public-actions.yml"}:
            continue
        jobs = yaml.safe_load(path.read_text())["jobs"]
        for name, job in jobs.items():
            for step in job.get("steps", []):
                command = step.get("run", "")
                if not any(marker in command for marker in RUNTIME):
                    continue
                admission = job.get("if", "") + " " + step.get("if", "")
                assert "needs." in admission and "result != 'success'" in admission, (path.name, name, command)
                assert "lanes" in admission, (path.name, name, command)


def test_public_smoke_is_selected_and_requires_successful_planning():
    path = ROOT / ".github/workflows/public-actions.yml"
    if not path.exists():
        return
    workflow = yaml.safe_load(path.read_text())
    concurrency = workflow["concurrency"]
    assert concurrency["group"] == "public-actions-${{ github.event.pull_request.number || github.ref }}"
    assert concurrency["cancel-in-progress"] == "${{ github.event_name == 'pull_request' }}"
    jobs = workflow["jobs"]
    smoke = jobs["public-actions"]
    assert smoke["needs"] == "select-tests"
    assert "!cancelled()" in smoke["if"]
    assert "needs.select-tests.result != 'success'" in smoke["if"]
    assert "lanes" in smoke["if"]
    assert any(
        "exit 1" in step.get("run", "") and "needs.select-tests.result" in step.get("if", "") for step in smoke["steps"]
    )
    gate = jobs["gate"]
    assert gate["if"] == "${{ !cancelled() }}"
    (gate_step,) = [step for step in gate["steps"] if step.get("uses") == "./actions/validation-gate"]
    assert gate_step["with"]["lanes"] == "${{ needs.select-tests.outputs.lanes || '{}' }}"


def _triggers_pull_request(events: object) -> bool:
    if isinstance(events, str):
        return events == "pull_request"
    if isinstance(events, list):
        return "pull_request" in events
    return isinstance(events, dict) and "pull_request" in events


def test_pull_request_workflows_cancel_superseded_runs():
    checked = []
    for path in sorted((ROOT / ".github/workflows").glob("*.y*ml")):
        workflow = yaml.safe_load(path.read_text())
        events = workflow.get("on", workflow.get(True))
        if not _triggers_pull_request(events):
            continue
        checked.append(path.name)
        concurrency = workflow.get("concurrency")
        assert isinstance(concurrency, dict) and concurrency.get("group"), path.name
        cancel = concurrency.get("cancel-in-progress")
        assert cancel is True or any(
            token in str(cancel)
            for token in ("github.event_name == 'pull_request'", 'github.event_name == "pull_request"')
        ), path.name
    assert checked


def test_ordinary_pushes_do_not_force_full_tests():
    for path in (ROOT / ".github/workflows").glob("*.y*ml"):
        jobs = yaml.safe_load(path.read_text()).get("jobs", {})
        for job in jobs.values():
            # A selected smoke job deliberately exercises the full-plan action API.
            if job.get("needs") == "select-tests":
                continue
            for step in job.get("steps", []):
                uses = step.get("uses", "")
                if "plan-lanes" in uses or "plan-work" in uses or step.get("id") == "files":
                    full = step.get("with", {}).get("full", "auto")
                    assert "github.event_name != 'pull_request'" not in str(full), path
                    assert full == "auto" or "workflow_dispatch" in str(full), path


def test_every_non_reusable_workflow_job_declares_timeout_minutes():
    checked = []
    for path in sorted((ROOT / ".github/workflows").glob("*.y*ml")):
        jobs = yaml.safe_load(path.read_text()).get("jobs", {})
        for name, job in jobs.items():
            # Reusable workflow caller jobs cannot declare timeout-minutes.
            if "uses" in job:
                assert "timeout-minutes" not in job, (path.name, name)
                continue
            checked.append((path.name, name))
            timeout = job.get("timeout-minutes")
            assert isinstance(timeout, int) and not isinstance(timeout, bool) and timeout > 0, (path.name, name)
    assert checked


def _glob_forms(pattern: str) -> set[str]:
    forms = {pattern}
    pending = [pattern]
    while pending:
        current = pending.pop()
        candidates = [current[3:]] if current.startswith("**/") else []
        start = current.find("/**/")
        while start != -1:
            candidates.append(current[:start] + current[start + 3 :])
            start = current.find("/**/", start + 1)
        for candidate in candidates:
            if candidate not in forms:
                forms.add(candidate)
                pending.append(candidate)
    return forms


def _lane_pattern_matches(path: str, pattern: str) -> bool:
    if not any(ch in "*?[" for ch in pattern):
        return path == pattern or path.startswith(f"{pattern}/")
    return any(fnmatch.fnmatchcase(path, form) for form in _glob_forms(pattern))


def _lane_matches(config: dict, lane_key: str, path: str) -> bool:
    patterns = [*config.get("global_inputs", []), *config["lanes"][lane_key]["inputs"]]
    return any(_lane_pattern_matches(path, pattern) for pattern in patterns)


def test_ci_resolve_lane_evidence_uses_explicit_per_lane_config():
    ci = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    lanes_config = json.loads((ROOT / ".github/ci-lanes.json").read_text(encoding="utf-8"))
    assert lanes_config.get("global_inputs")
    assert "rules" not in lanes_config and "extends" not in lanes_config
    planner = ci["jobs"]["select-tests"]
    env = planner.get("env", {})

    evidence_steps = [step for step in planner["steps"] if "/resolve-lane-evidence" in str(step.get("uses", ""))]
    assert len(evidence_steps) == 2

    declared_lane_keys: set[str] = set()
    for step in evidence_steps:
        inputs = step["with"]
        assert inputs.get("lanes-config") == ".github/ci-lanes.json", step.get("id")
        assert "input-paths" not in inputs, step.get("id")
        raw_lanes = str(inputs["lanes"]).strip()
        if raw_lanes.startswith("${{") and "env." in raw_lanes:
            env_name = raw_lanes.split("env.", 1)[1].split("}}", 1)[0].strip()
            lanes_map = json.loads(env[env_name])
        else:
            lanes_map = json.loads(raw_lanes)
        for lane_key in lanes_map:
            assert lane_key in lanes_config["lanes"], (step.get("id"), lane_key)
            entry = lanes_config["lanes"][lane_key]
            assert entry.get("inputs"), lane_key
            assert "roots" not in entry and "unaffected_by" not in entry, lane_key
            declared_lane_keys.add(lane_key)

    assert set(lanes_config["lanes"]) == declared_lane_keys


def test_ci_lane_jobs_reference_their_matching_per_lane_receipts():
    ci = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    jobs = ci["jobs"]
    planner = jobs["select-tests"]
    assert planner["outputs"]["receipts"] == "${{ steps.evidence.outputs.receipts || '{}' }}"
    assert planner["outputs"]["contract-receipts"] == "${{ steps.contract-evidence.outputs.receipts || '{}' }}"

    test_lanes = json.loads(planner["env"]["TEST_LANE_JOBS"])
    matrix = jobs["tests"]["strategy"]["matrix"]
    for python_version in matrix["python"]:
        for runner_os in matrix["os"]:
            lane_key = f"py{python_version}-{runner_os}"
            assert test_lanes.get(lane_key) == f"tests ({python_version}, {runner_os})"

    tests_receipt = jobs["tests"]["steps"][-1]
    expected_matrix_lookup = (
        "fromJSON(needs.select-tests.outputs.receipts || '{}')[format('py{0}-{1}', matrix.python, matrix.os)]"
    )
    assert expected_matrix_lookup in tests_receipt["name"]
    assert expected_matrix_lookup in tests_receipt["if"]

    minimum_receipt = jobs["pytest-minimum"]["steps"][-1]
    expected_minimum_lookup = "fromJSON(needs.select-tests.outputs.receipts || '{}').minimum"
    assert expected_minimum_lookup in minimum_receipt["name"]
    assert expected_minimum_lookup in minimum_receipt["if"]

    contract_receipt = jobs["selection-contract"]["steps"][-1]
    expected_contract_lookup = "fromJSON(needs.select-tests.outputs.contract-receipts || '{}').selection"
    assert expected_contract_lookup in contract_receipt["name"]
    assert expected_contract_lookup in contract_receipt["if"]


def test_docs_and_readme_edits_do_not_invalidate_os_test_matrix_or_contract_lanes():
    lanes_config = json.loads((ROOT / ".github/ci-lanes.json").read_text(encoding="utf-8"))
    test_lanes = [key for key in lanes_config["lanes"] if key != "selection"]
    assert len(test_lanes) == 7

    non_invalidating_docs = (
        "README.md",
        "declarations/README.md",
        "docs/case-studies.md",
        "docs/ci.md",
        "docs/benchmarks/data.json",
        "documentation/index.md",
        "documentation/llms.txt",
        "documentation/requirements.txt",
        "mkdocs.yml",
        "contracts/selection/README.md",
        "actions/README.md",
        ".github/PULL_REQUEST_TEMPLATE.md",
        ".github/dependabot.yml",
    )
    for path in non_invalidating_docs:
        for lane_key in lanes_config["lanes"]:
            assert not _lane_matches(lanes_config, lane_key, path), (lane_key, path)

    # Soundness: tests/test_python_api.py reads docs/python-api.md and tests/test_repository_ci.py reads
    # release-please-config.json, so both must invalidate the test matrix without invalidating the Quint contract.
    for test_only_path in (
        "docs/python-api.md",
        "release-please-config.json",
        "tests/test_hygiene.py",
        "scripts/tutorial.py",
        "actions/test-impact/action.yml",
    ):
        for lane_key in test_lanes:
            assert _lane_matches(lanes_config, lane_key, test_only_path), (lane_key, test_only_path)
        assert not _lane_matches(lanes_config, "selection", test_only_path), test_only_path

    # Contract-only inputs invalidate only the Quint contract lane, not the 7-job test matrix.
    for contract_only_path in (
        "contracts/selection/selection.qnt",
        "contracts/selection/verified-report.md",
        "contracts/selection/conftest.py",
    ):
        assert _lane_matches(lanes_config, "selection", contract_only_path), contract_only_path
        for lane_key in test_lanes:
            assert not _lane_matches(lanes_config, lane_key, contract_only_path), (lane_key, contract_only_path)

    # Shared runtime/package inputs must invalidate every lane.
    for shared_path in (
        "src/pytest_selective/impact_graph.py",
        "declarations/src/selective_deps/__init__.py",
        "declarations/pyproject.toml",
        "pyproject.toml",
        "uv.lock",
        ".github/workflows/ci.yml",
        ".github/ci-lanes.json",
    ):
        for lane_key in lanes_config["lanes"]:
            assert _lane_matches(lanes_config, lane_key, shared_path), (lane_key, shared_path)
