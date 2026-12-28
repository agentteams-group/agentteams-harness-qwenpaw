"""The Harness WorkerFlow adapter packages the generic WorkerFlow bundle for QwenPaw."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
BUILD_SCRIPT = ROOT / "adapters" / "workerflow" / "scripts" / "build-qwenpaw-plugin.rb"
FIXTURE = ROOT / "tests" / "fixtures" / "plugins" / "workerflow"


def _bundle() -> Path:
    for key in ("AT_SOURCE", "AGENTTEAMS_CORE_SOURCE"):
        value = os.environ.get(key)
        if value:
            candidate = Path(value) / "plugins" / "workerflow"
            if (candidate / "plugin.yaml").is_file():
                return candidate
    candidate = ROOT / ".deps" / "AgentTeams" / "plugins" / "workerflow"
    if (candidate / "plugin.yaml").is_file():
        return candidate
    return FIXTURE


def _manifest_version(bundle: Path) -> str:
    match = re.search(
        r"^  version:\s*(\S+)\s*$",
        (bundle / "plugin.yaml").read_text(encoding="utf-8"),
        re.MULTILINE,
    )
    assert match is not None
    return match.group(1)


def test_build_qwenpaw_native_workerflow_plugin_package(tmp_path: Path) -> None:
    if shutil.which("ruby") is None:
        pytest.skip("Ruby is required for the QwenPaw plugin packager")

    bundle = _bundle()
    result = subprocess.run(
        ["ruby", str(BUILD_SCRIPT), str(bundle / "plugin.yaml")],
        cwd=ROOT,
        env={**os.environ, "OUT_DIR": str(tmp_path)},
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=180,
    )
    assert result.returncode == 0, result.stdout + result.stderr

    zip_path = Path(result.stdout.strip().splitlines()[-1])
    assert zip_path.is_file()
    assert (tmp_path / "workerflow-qwenpaw.zip").is_file()

    version = _manifest_version(bundle)
    root = f"workerflow-qwenpaw-{version}"
    with zipfile.ZipFile(zip_path) as archive:
        names = set(archive.namelist())
        assert f"{root}/plugin.json" in names
        assert f"{root}/plugin.py" in names
        assert f"{root}/workerflow/plugin.yaml" in names
        assert f"{root}/workerflow/prompts/team/WORKERFLOW.md" in names
        assert f"{root}/workerflow/prompts/agent/worker.md" in names
        assert f"{root}/workerflow/skills/agent/worker-internal-workflow/SKILL.md" in names
        assert f"{root}/workerflow/mcp/server.py" in names
        assert not any("/adapters/" in name for name in names)
        assert archive.read(f"{root}/plugin.py") == (ROOT / "adapters/workerflow/plugin.py").read_bytes()

        skill = archive.read(
            f"{root}/workerflow/skills/agent/worker-internal-workflow/SKILL.md"
        ).decode("utf-8")
        manifest = json.loads(archive.read(f"{root}/plugin.json"))

    assert skill.startswith("---\n")
    assert "name: workerflow-internal-workflow" in skill
    assert manifest["id"] == "workerflow"
    assert manifest["version"] == version
    assert manifest["entry"]["backend"] == "plugin.py"
    assert manifest["qwenpaw_version"] == {
        "min": "2.2.0",
        "max": "2.3.0",
    }
    assert "workerflow-mcp" in manifest["meta"]["features"]
