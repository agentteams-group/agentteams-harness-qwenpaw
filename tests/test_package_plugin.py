"""The Harness package-plugin entry packages QwenPaw-native plugins from generic bundles.

Callers (Core, the image build, release automation) provide only a runtime-neutral
bundle directory containing plugin.yaml/prompts/skills/mcp. The Harness resolves
its own adapter from plugins metadata.name and declares the artifacts in
OUT_DIR/native-artifacts.json.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests/fixtures/plugins"


def _require_packaging_tools() -> None:
    if shutil.which("make") is None:
        pytest.skip("make is required for the package-plugin entry")
    if shutil.which("ruby") is None:
        pytest.skip("Ruby is required for the QwenPaw plugin packager")


def _core_source() -> Path | None:
    for key in ("AT_SOURCE", "AGENTTEAMS_CORE_SOURCE"):
        value = os.environ.get(key)
        if value:
            candidate = Path(value)
            if (candidate / "plugins").is_dir():
                return candidate
    candidate = ROOT / ".deps/AgentTeams"
    if (candidate / "plugins").is_dir():
        return candidate
    return None


def plugin_bundle(name: str, *, prefer_fixture: bool = False) -> Path:
    """Prefer the real Core plugin bundle when available (CI: make prepare)."""
    if not prefer_fixture:
        source = _core_source()
        if source is not None:
            candidate = source / "plugins" / name
            if (candidate / "plugin.yaml").is_file():
                return candidate
    return FIXTURES / name


def _manifest_metadata(bundle: Path) -> tuple[str, str]:
    name = ""
    version = ""
    in_metadata = False
    for line in (bundle / "plugin.yaml").read_text(encoding="utf-8").splitlines():
        if line.startswith("metadata:"):
            in_metadata = True
            continue
        if not in_metadata:
            continue
        if line and not line.startswith(" "):
            break
        stripped = line.strip()
        if stripped.startswith("name:"):
            name = stripped.split(":", 1)[1].strip()
        elif stripped.startswith("version:"):
            version = stripped.split(":", 1)[1].strip()
    assert name and version, bundle / "plugin.yaml"
    return name, version


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _expected_revision() -> str:
    configured = os.environ.get("HARNESS_REVISION", "").strip()
    if configured:
        return configured
    if shutil.which("git"):
        result = subprocess.run(
            ["git", "-C", str(ROOT), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
        )
        if result.returncode == 0 and result.stdout.strip():
            return result.stdout.strip()
    pytest.skip("Harness revision unavailable (not a git checkout); set HARNESS_REVISION")


def _run_package(plugin_dir: Path, out_dir: Path, *, env_extra: dict[str, str] | None = None, harness: Path = ROOT):
    env = dict(os.environ)
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [
            "make",
            "-C",
            str(harness),
            "package-plugin",
            f"PLUGIN_DIR={plugin_dir}",
            f"OUT_DIR={out_dir}",
        ],
        cwd=harness,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )


def test_make_probe_supports_core_dry_run() -> None:
    """Core probes the optional entry with make -n before invoking it."""
    if shutil.which("make") is None:
        pytest.skip("make is required for the package-plugin entry")
    result = subprocess.run(
        ["make", "-C", str(ROOT), "-n", "package-plugin"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("plugin", ["teamharness", "workerflow"])
def test_package_plugin_builds_generic_bundle(tmp_path: Path, plugin: str) -> None:
    _require_packaging_tools()
    bundle = plugin_bundle(plugin)
    name, version = _manifest_metadata(bundle)
    assert name == plugin

    out = tmp_path / "out"
    result = _run_package(bundle, out)
    assert result.returncode == 0, result.stdout + result.stderr

    declaration = json.loads((out / "native-artifacts.json").read_text(encoding="utf-8"))
    assert list(declaration.keys()) == ["schemaVersion", "harness", "plugin", "artifacts"]
    assert declaration["schemaVersion"] == 1
    assert list(declaration["harness"].keys()) == ["name", "revision"]
    assert declaration["harness"] == {"name": "qwenpaw", "revision": _expected_revision()}
    assert declaration["plugin"] == {"name": name, "version": version}

    expected_artifacts = sorted([f"{name}-qwenpaw-{version}.zip", f"{name}-qwenpaw.zip"])
    assert sorted(artifact["name"] for artifact in declaration["artifacts"]) == expected_artifacts
    for artifact in declaration["artifacts"]:
        assert set(artifact) == {"name", "sha256"}
        path = out / artifact["name"]
        assert path.is_file()
        assert _sha256(path) == artifact["sha256"]
    assert _sha256(out / f"{name}-qwenpaw.zip") == _sha256(out / f"{name}-qwenpaw-{version}.zip")

    root = f"{name}-qwenpaw-{version}"
    with zipfile.ZipFile(out / f"{name}-qwenpaw-{version}.zip") as archive:
        names = set(archive.namelist())
        assert f"{root}/plugin.json" in names
        assert f"{root}/plugin.py" in names
        plugin_manifest = json.loads(archive.read(f"{root}/plugin.json"))
        assert plugin_manifest["id"] == name
        assert plugin_manifest["version"] == version
        assert plugin_manifest["name"] == {"teamharness": "TeamHarness", "workerflow": "WorkerFlow"}[name]
        assert plugin_manifest["type"] == "general"
        assert plugin_manifest["entry"] == {"backend": "plugin.py"}
        assert plugin_manifest["min_version"] == "2.2.0"
        assert plugin_manifest["qwenpaw_version"] == {"min": "2.2.0", "max": "2.3.0"}
        assert "periodic-sync" not in plugin_manifest["meta"]["features"]

        # Adapter files come from the Harness adapter, never from the bundle.
        assert archive.read(f"{root}/plugin.py") == (ROOT / "adapters" / name / "plugin.py").read_bytes()
        assert f"{root}/{name}/plugin.yaml" in names
        assert archive.read(f"{root}/{name}/plugin.yaml") == (bundle / "plugin.yaml").read_bytes()
        if name == "teamharness":
            assert archive.read(f"{root}/task_trace.py") == (ROOT / "adapters/teamharness/task_trace.py").read_bytes()
            assert f"{root}/teamharness/qwenpaw-skills/communication/SKILL.md" in names
            assert f"{root}/teamharness/qwenpaw-skills/task-diagnosis/SKILL.md" in names
            assert f"{root}/teamharness/skills/manager/task-diagnosis/SKILL.md" in names
            assert (
                archive.read(f"{root}/teamharness/qwenpaw-skills/communication/SKILL.md")
                == (bundle / "skills/team/communication/SKILL.md").read_bytes()
            )
        else:
            assert f"{root}/workerflow/skills/agent/worker-internal-workflow/SKILL.md" in names

        # No adapter source path or harness checkout path leaks into the ZIP.
        for entry in names:
            assert "/adapters/" not in entry, entry
            assert not entry.startswith("/"), entry
            assert str(ROOT) not in entry, entry
        for entry in names:
            if entry.endswith("/"):
                continue
            assert str(ROOT).encode("utf-8") not in archive.read(entry), entry

    assert "adapters" not in declaration["plugin"]
    assert str(ROOT) not in json.dumps(declaration)


@pytest.mark.parametrize("plugin", ["teamharness", "workerflow"])
def test_bundle_local_adapter_is_ignored(tmp_path: Path, plugin: str) -> None:
    _require_packaging_tools()
    bundle = FIXTURES / plugin
    decoy = bundle / "adapters/qwenpaw/plugin.py"
    assert decoy.is_file()
    assert "bundle adapter must not be packaged" in decoy.read_text(encoding="utf-8")

    out = tmp_path / "out"
    result = _run_package(bundle, out)
    assert result.returncode == 0, result.stdout + result.stderr

    name, version = _manifest_metadata(bundle)
    root = f"{name}-qwenpaw-{version}"
    with zipfile.ZipFile(out / f"{name}-qwenpaw-{version}.zip") as archive:
        names = archive.namelist()
        assert not any("/adapters/" in entry for entry in names)
        assert archive.read(f"{root}/plugin.py") == (ROOT / "adapters" / name / "plugin.py").read_bytes()
        for entry in names:
            if entry.endswith("/"):
                continue
            assert b"bundle adapter must not be packaged" not in archive.read(entry), entry


@pytest.mark.parametrize("plugin", ["teamharness", "workerflow"])
def test_adapter_builder_script_compatibility(tmp_path: Path, plugin: str) -> None:
    """Direct adapter builder calls used by existing Core tests keep working."""
    _require_packaging_tools()
    bundle = plugin_bundle(plugin)
    script = ROOT / "adapters" / plugin / "scripts/build-qwenpaw-plugin.rb"
    out = tmp_path / "out"
    result = subprocess.run(
        ["ruby", str(script), str(bundle / "plugin.yaml")],
        cwd=ROOT,
        env={**os.environ, "OUT_DIR": str(out)},
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    name, version = _manifest_metadata(bundle)
    assert (out / f"{name}-qwenpaw-{version}.zip").is_file()
    assert (out / f"{name}-qwenpaw.zip").is_file()
    output_lines = [line for line in result.stdout.strip().splitlines() if line.strip()]
    assert Path(output_lines[-1]).name == f"{name}-qwenpaw-{version}.zip"


def test_package_plugin_requires_variables_for_make_target(tmp_path: Path) -> None:
    if shutil.which("make") is None:
        pytest.skip("make is required for the package-plugin entry")
    out = tmp_path / "out"
    result = subprocess.run(
        ["make", "-C", str(ROOT), "package-plugin", f"OUT_DIR={out}"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode != 0
    assert "PLUGIN_DIR" in result.stdout + result.stderr
    assert not (out / "native-artifacts.json").exists()


def test_missing_manifest_fails_and_removes_stale_declaration(tmp_path: Path) -> None:
    _require_packaging_tools()
    out = tmp_path / "out"
    out.mkdir()
    stale = out / "native-artifacts.json"
    stale.write_text('{"stale": true}\n', encoding="utf-8")
    empty = tmp_path / "empty-bundle"
    empty.mkdir()

    result = _run_package(empty, out)
    assert result.returncode != 0
    combined = result.stdout + result.stderr
    assert "missing plugin manifest" in combined
    assert not stale.exists()


def test_unknown_plugin_fails_when_adapter_is_missing(tmp_path: Path) -> None:
    _require_packaging_tools()
    bundle = tmp_path / "unknown-plugin"
    shutil.copytree(FIXTURES / "teamharness", bundle)
    manifest = bundle / "plugin.yaml"
    manifest.write_text(
        manifest.read_text(encoding="utf-8").replace("name: teamharness", "name: unknown-plugin"),
        encoding="utf-8",
    )
    out = tmp_path / "out"

    result = _run_package(bundle, out)
    assert result.returncode != 0
    combined = result.stdout + result.stderr
    assert "no QwenPaw adapter for plugin 'unknown-plugin'" in combined
    assert not (out / "native-artifacts.json").exists()


@pytest.mark.parametrize(
    ("removed", "expected"),
    [
        ("plugin.py", "missing QwenPaw adapter file"),
        ("adapter.json", "missing QwenPaw adapter configuration"),
    ],
)
def test_incomplete_adapter_fails_closed(tmp_path: Path, removed: str, expected: str) -> None:
    _require_packaging_tools()
    harness = tmp_path / "harness"
    (harness / "scripts").mkdir(parents=True)
    for script in ("qwenpaw_plugin_builder.rb", "package-plugin.rb"):
        shutil.copy2(ROOT / "scripts" / script, harness / "scripts" / script)
    shutil.copytree(ROOT / "adapters/teamharness", harness / "adapters/teamharness")
    (harness / "adapters/teamharness" / removed).unlink()
    out = tmp_path / "out"

    result = subprocess.run(
        [
            "ruby",
            str(harness / "scripts/package-plugin.rb"),
            "--plugin-dir",
            str(FIXTURES / "teamharness"),
            "--out-dir",
            str(out),
        ],
        env={**os.environ, "HARNESS_REVISION": "test-revision"},
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode != 0
    assert expected in result.stdout + result.stderr
    assert not (out / "native-artifacts.json").exists()


def test_missing_bundle_entry_fails_closed(tmp_path: Path) -> None:
    _require_packaging_tools()
    bundle = tmp_path / "teamharness"
    shutil.copytree(FIXTURES / "teamharness", bundle)
    shutil.rmtree(bundle / "mcp")
    out = tmp_path / "out"

    result = _run_package(bundle, out)
    assert result.returncode != 0
    assert "missing plugin bundle entry" in result.stdout + result.stderr
    assert not (out / "native-artifacts.json").exists()


def test_missing_harness_revision_fails_closed(tmp_path: Path) -> None:
    _require_packaging_tools()
    harness = tmp_path / "harness"
    (harness / "scripts").mkdir(parents=True)
    for script in ("qwenpaw_plugin_builder.rb", "package-plugin.rb"):
        shutil.copy2(ROOT / "scripts" / script, harness / "scripts" / script)
    shutil.copytree(ROOT / "adapters/teamharness", harness / "adapters/teamharness")
    out = tmp_path / "out"

    env = {key: value for key, value in os.environ.items() if key != "HARNESS_REVISION"}
    result = subprocess.run(
        [
            "ruby",
            str(harness / "scripts/package-plugin.rb"),
            "--plugin-dir",
            str(FIXTURES / "teamharness"),
            "--out-dir",
            str(out),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode != 0
    assert "revision" in (result.stdout + result.stderr).lower()
    assert not (out / "native-artifacts.json").exists()


def test_package_plugin_builds_matrix_native_archive(tmp_path: Path) -> None:
    _require_packaging_tools()
    bundle = plugin_bundle("agentteams-matrix")
    name, version = _manifest_metadata(bundle)
    assert name == "agentteams-matrix"

    out = tmp_path / "out"
    result = _run_package(bundle, out)
    assert result.returncode == 0, result.stdout + result.stderr

    declaration = json.loads((out / "native-artifacts.json").read_text(encoding="utf-8"))
    assert declaration["plugin"] == {"name": name, "version": version}
    assert declaration["harness"] == {"name": "qwenpaw", "revision": _expected_revision()}
    expected_artifacts = [f"agentteams-matrix-channel-{version}.zip"]
    assert sorted(artifact["name"] for artifact in declaration["artifacts"]) == expected_artifacts
    for artifact in declaration["artifacts"]:
        path = out / artifact["name"]
        assert path.is_file()
        assert _sha256(path) == artifact["sha256"]
    assert not (out / "agentteams-matrix-channel.zip").exists()

    root = "agentteams-matrix-channel"
    with zipfile.ZipFile(out / f"agentteams-matrix-channel-{version}.zip") as archive:
        names = set(archive.namelist())
        assert f"{root}/plugin.json" in names
        assert f"{root}/plugin.py" in names
        assert f"{root}/agentteams_matrix/channel.py" in names
        assert f"{root}/core/core.py" in names
        assert f"{root}/core/interfaces.py" in names
        assert f"{root}/plugin.yaml" not in names
        plugin_manifest = json.loads(archive.read(f"{root}/plugin.json"))
        assert plugin_manifest["id"] == "agentteams-matrix-channel"
        assert plugin_manifest["version"] == version
        assert plugin_manifest["name"] == "AgentTeams Matrix Channel"
        assert plugin_manifest["type"] == "channel"
        assert plugin_manifest["entry"] == {"backend": "plugin.py"}
        assert archive.read(f"{root}/plugin.py") == (ROOT / "adapters/matrix/plugin.py").read_bytes()
        assert archive.read(f"{root}/core/core.py") == (bundle / "core/core.py").read_bytes()
        for entry in names:
            assert "/adapters/" not in entry, entry
            assert not entry.startswith("/"), entry
            assert str(ROOT) not in entry, entry
        for entry in names:
            if entry.endswith("/"):
                continue
            assert str(ROOT).encode("utf-8") not in archive.read(entry), entry
    assert str(ROOT) not in json.dumps(declaration)
