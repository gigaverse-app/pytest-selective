"""Every runtime test command must be admitted by dependency selection."""
# gv:test-dependency: .github/workflows/ci.yml
# gv:test-dependency: .github/workflows/public-actions.yml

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
