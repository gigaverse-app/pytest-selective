"""One implementation per action; the root default forwards its complete contract."""

# gv:test-dependency: action.yml
# gv:test-dependency: actions/*/action.yml

from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SOURCES = sorted((ROOT / "actions").glob("*/action.yml"))


@pytest.mark.parametrize("source", SOURCES, ids=lambda p: p.parent.name)
def test_named_action_is_the_implementation_without_duplicate_aliases(source):
    action = yaml.safe_load(source.read_text())
    assert not (ROOT / source.parent.name / "action.yml").exists()
    assert not (ROOT / ".github/actions").exists()
    assert not any(step.get("uses", "").startswith("$/") for step in action["runs"]["steps"])


def test_root_action_forwards_the_complete_contract_at_the_same_revision():
    original = yaml.safe_load((ROOT / "actions" / "test-impact" / "action.yml").read_text())
    public = yaml.safe_load((ROOT / "action.yml").read_text())
    assert public.get("inputs", {}) == original.get("inputs", {})
    assert public["runs"]["using"] == "composite"
    (step,) = public["runs"]["steps"]
    assert step["uses"] == "$/actions/test-impact"
    assert step.get("with", {}) == {key: "${{ inputs." + key + " }}" for key in original.get("inputs", {})}
    assert public.get("outputs", {}) == {
        key: {"description": value["description"], "value": "${{ steps.action.outputs." + key + " }}"}
        for key, value in original.get("outputs", {}).items()
    }


@pytest.mark.parametrize("source", SOURCES, ids=lambda p: p.parent.name)
def test_metadata_text_has_no_expressions_the_runner_would_evaluate(source):
    # The runner evaluates `${{ }}` while loading action.yml, even in descriptions; `needs` is
    # undefined there, so the action fails to load (validation-gate's first CI run).
    action = yaml.safe_load(source.read_text())
    for kind in ("inputs", "outputs"):
        for name, spec in (action.get(kind) or {}).items():
            assert "${{" not in spec.get("description", ""), (kind, name)


def test_plan_lanes_uploads_its_plan_unless_the_artifact_name_is_empty():
    action = yaml.safe_load((ROOT / "actions" / "plan-lanes" / "action.yml").read_text())
    assert action["inputs"]["artifact-name"]["default"] == "test-lane-selection"
    (upload,) = [step for step in action["runs"]["steps"] if "upload-artifact" in step.get("uses", "")]
    assert upload["if"] == "${{ inputs.artifact-name != '' }}"
    assert upload["with"]["name"] == "${{ inputs.artifact-name }}"


def test_test_impact_reuses_caller_uv_and_gates_graph_cache_save():
    action = yaml.safe_load((ROOT / "actions" / "test-impact" / "action.yml").read_text())
    assert action["inputs"]["save-cache"]["default"] == "true"
    steps = action["runs"]["steps"]
    discover = next(step for step in steps if step.get("id") == "caller-uv")
    setup_uv = next(step for step in steps if str(step.get("uses", "")).startswith("astral-sh/setup-uv@"))
    assert steps.index(discover) < steps.index(setup_uv)
    assert setup_uv["if"] == "${{ steps.caller-uv.outputs.available != 'true' }}"
    save = next(step for step in steps if step.get("name") == "Save graph cache")
    assert "inputs.save-cache == 'default-branch'" in save["if"]
    assert "github.event.repository.default_branch" in save["if"]
