import json
from pathlib import Path
import runpy

import yaml


ROOT = (Path(__file__).resolve().parents[2] if (Path(__file__).resolve().parents[2] / "plugins").is_dir() else Path(__file__).resolve().parents[1] / ".deps" / "AgentTeams")
WORKFLOW = ROOT / ".github" / "workflows" / "test-integration.yml"


def test_integration_workflow_keeps_qwenpaw_in_the_default_harness_plan() -> None:
    workflow = yaml.load(
        WORKFLOW.read_text(encoding="utf-8"),
        Loader=yaml.BaseLoader,
    )

    assert "labeled" in workflow["on"]["pull_request"]["types"]
    assert "unlabeled" in workflow["on"]["pull_request"]["types"]
    assert "qwenpaw/**" in workflow["on"]["push"]["paths"]
    select_harnesses = runpy.run_path(str(ROOT / "hack" / "ci-integration-plan.py"))["select_harnesses"]
    assert select_harnesses("pull_request", [])["harnesses"] == ["qwenpaw"]
    assert select_harnesses("pull_request", ["CI:HARNESS-CODEX"])["harnesses"] == ["qwenpaw", "codex"]
    assert "copaw" not in select_harnesses("pull_request", ["ci:all"])["harnesses"]

    independent_build = workflow["jobs"]["build-images-independent"]
    build_targets = json.loads(independent_build["with"]["targets"])
    assert "qwenpaw-worker" in build_targets
    assert independent_build["needs"] == ["detect-changes", "build-base"]
    assert independent_build["with"]["controller"] == "true"

    matrix_step = next(
        step
        for step in workflow["jobs"]["detect-changes"]["steps"]
        if step.get("id") == "test-matrix"
    )
    matrix_script = matrix_step["run"]
    assert matrix_script.count('"worker_runtime":"qwenpaw"') == 3
    assert '"filter_env":"SHARD_B_TESTS"' not in matrix_script
    assert "SHARD_B_TESTS" not in workflow["env"]
    assert "14" not in workflow["env"]["NON_GITHUB_TESTS"].split()
    assert (
        '"shard":"qwenpaw-teamharness","filter_env":"SHARD_QWENPAW_TESTS",'
        '"manager_runtime":"qwenpaw","worker_runtime":"qwenpaw",'
        '"requires_secret":true'
    ) in matrix_script
    # CoPaw was retired from the integration matrix (#1282) and only remains as a
    # migration package build target, so no shard may schedule a CoPaw runtime.
    assert '"manager_runtime":"copaw"' not in matrix_script
    assert '"worker_runtime":"copaw"' not in matrix_script
    assert workflow["jobs"]["integration-tests"]["strategy"]["matrix"] == (
        "${{ fromJSON(needs.detect-changes.outputs.test_matrix) }}"
    )
