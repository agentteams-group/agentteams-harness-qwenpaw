"""make install-plugin verifies, safely unpacks and installs QwenPaw plugin ZIPs."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tarfile
import zipfile
from pathlib import Path
from typing import Iterable

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "install-plugin.sh"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _stub_qwenpaw(tmp_path: Path) -> tuple[Path, Path]:
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    log = tmp_path / "qwenpaw.log"
    stub = bindir / "qwenpaw"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        "printf '%s\\n' \"$@\" > \"$QWENPAW_LOG\"\n"
        "last=\"\"\n"
        "for arg in \"$@\"; do last=\"$arg\"; done\n"
        "if [ \"$1\" = \"plugin\" ] && [ \"$2\" = \"install\" ] && [ -f \"$last/plugin.json\" ]; then\n"
        "  printf 'PLUGIN_JSON_OK\\n' >> \"$QWENPAW_LOG\"\n"
        "fi\n",
        encoding="utf-8",
    )
    stub.chmod(0o755)
    return bindir, log


def _stub_env(tmp_path: Path, extra: dict[str, str] | None = None) -> tuple[dict[str, str], Path]:
    bindir, log = _stub_qwenpaw(tmp_path)
    env = dict(os.environ)
    env["PATH"] = str(bindir) + os.pathsep + env.get("PATH", "")
    env["QWENPAW_LOG"] = str(log)
    if extra:
        env.update(extra)
    return env, log


def _write_nested_zip(tmp_path: Path, root: str = "teamharness-qwenpaw-9.9.9") -> tuple[Path, str]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    package = tmp_path / "pkg"
    package.mkdir(exist_ok=True)
    (package / "plugin.json").write_text(json.dumps({"id": "teamharness", "version": "9.9.9"}), encoding="utf-8")
    archive = tmp_path / "teamharness.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.write(package / "plugin.json", f"{root}/plugin.json")
    return archive, _sha256(archive)


def _write_root_zip(tmp_path: Path) -> tuple[Path, str]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    package = tmp_path / "rootpkg"
    package.mkdir(exist_ok=True)
    (package / "plugin.json").write_text(json.dumps({"id": "teamharness", "version": "9.9.9"}), encoding="utf-8")
    archive = tmp_path / "teamharness-root.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.write(package / "plugin.json", "plugin.json")
    return archive, _sha256(archive)


_INHERITED_KEYS = (
    "PLUGIN_ARCHIVE",
    "SHA256",
    "MANIFEST",
    "SHA256SUMS",
    "DRY_RUN",
    "QWENPAW_BIN",
    "QWENPAW_LOG",
)


def _clean_env(env_extra: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    for key in _INHERITED_KEYS:
        env.pop(key, None)
    if env_extra:
        env.update(env_extra)
    return env


def _run_make(
    archive: Path,
    *make_args: str,
    tmp_path: Path,
    stub: bool = True,
    env_extra: dict[str, str] | None = None,
) -> tuple[subprocess.CompletedProcess[str], Path]:
    if stub:
        bindir, log = _stub_qwenpaw(tmp_path)
        env = _clean_env(env_extra)
        env["PATH"] = str(bindir) + os.pathsep + env.get("PATH", "")
        env["QWENPAW_LOG"] = str(log)
    else:
        env = _clean_env(env_extra)
        log = tmp_path / "qwenpaw.log"
    result = subprocess.run(
        [
            "make",
            "-C",
            str(ROOT),
            "install-plugin",
            f"PLUGIN_ARCHIVE={archive}",
            *make_args,
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    return result, log


def _run_script(
    args: Iterable[str],
    *,
    tmp_path: Path | None = None,
    stub: bool = True,
    env_extra: dict[str, str] | None = None,
) -> tuple[subprocess.CompletedProcess[str], Path]:
    if stub and tmp_path is not None:
        env, log = _stub_env(tmp_path, env_extra)
    else:
        env = dict(os.environ)
        for key in ("PLUGIN_ARCHIVE", "SHA256", "MANIFEST", "SHA256SUMS", "DRY_RUN", "QWENPAW_LOG"):
            env.pop(key, None)
        if env_extra:
            env.update(env_extra)
        log = (tmp_path or Path("/nonexistent")) / "qwenpaw.log"
    result = subprocess.run(
        ["bash", str(SCRIPT), *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    return result, log


def _installed_args(log: Path) -> list[str]:
    lines = log.read_text(encoding="utf-8").splitlines()
    assert lines[:3] == ["plugin", "install", "--force"], lines
    return lines


def test_make_target_extracts_nested_zip_before_install(tmp_path: Path) -> None:
    archive, sha = _write_nested_zip(tmp_path)
    result, log = _run_make(archive, f"SHA256={sha.upper()}", tmp_path=tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    args = _installed_args(log)
    assert args[3].endswith("/teamharness-qwenpaw-9.9.9"), args[3]
    assert not args[3].endswith(".zip")
    assert "PLUGIN_JSON_OK" in args
    assert "ok: installed" in result.stdout


def test_make_target_accepts_root_plugin_json_zip(tmp_path: Path) -> None:
    archive, sha = _write_root_zip(tmp_path)
    result, log = _run_make(archive, f"SHA256={sha}", tmp_path=tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    args = _installed_args(log)
    assert not args[3].endswith(".zip")
    assert "PLUGIN_JSON_OK" in args


def test_make_target_rejects_checksum_mismatch(tmp_path: Path) -> None:
    archive, _sha = _write_nested_zip(tmp_path)
    result, log = _run_make(archive, f"SHA256={'0' * 64}", tmp_path=tmp_path)
    assert result.returncode != 0
    assert "sha256 mismatch" in (result.stdout + result.stderr).lower()
    assert not log.exists()


def test_make_target_fails_closed_without_checksum_source(tmp_path: Path) -> None:
    archive, _sha = _write_nested_zip(tmp_path)
    result, log = _run_make(archive, tmp_path=tmp_path)
    assert result.returncode != 0
    combined = result.stdout + result.stderr
    assert "no checksum source" in combined
    assert "SHA256" in combined
    assert not log.exists()


def test_make_target_reads_sibling_native_artifacts_manifest(tmp_path: Path) -> None:
    archive, sha = _write_nested_zip(tmp_path)
    (tmp_path / "native-artifacts.json").write_text(
        json.dumps(
            {
                "schemaVersion": 1,
                "harness": {"name": "qwenpaw", "revision": "abc"},
                "plugin": {"name": "teamharness", "version": "9.9.9"},
                "artifacts": [{"name": archive.name, "sha256": sha}],
            }
        ),
        encoding="utf-8",
    )
    result, log = _run_make(archive, tmp_path=tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "PLUGIN_JSON_OK" in _installed_args(log)


def test_make_target_reads_sibling_sha256sums(tmp_path: Path) -> None:
    archive, sha = _write_nested_zip(tmp_path)
    (tmp_path / "sha256sums.txt").write_text(f"{sha}  {archive.name}\n", encoding="utf-8")
    result, log = _run_make(archive, tmp_path=tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "PLUGIN_JSON_OK" in _installed_args(log)


def test_make_target_rejects_local_tarball(tmp_path: Path) -> None:
    tar_path = tmp_path / "teamharness.tar.gz"
    with tarfile.open(tar_path, "w:gz") as tf:
        tf.addfile(tarfile.TarInfo("plugin.yaml"))
    sha = _sha256(tar_path)
    result, log = _run_make(tar_path, f"SHA256={sha}", tmp_path=tmp_path)
    assert result.returncode != 0
    assert "not supported" in (result.stdout + result.stderr).lower()
    assert not log.exists()


def test_make_target_dry_run_does_not_invoke_qwenpaw(tmp_path: Path) -> None:
    archive, sha = _write_nested_zip(tmp_path)
    result, log = _run_make(
        archive,
        f"SHA256={sha}",
        "DRY_RUN=1",
        tmp_path=tmp_path,
        stub=False,
        env_extra={"QWENPAW_BIN": "/nonexistent-qwenpaw"},
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "dry-run: qwenpaw plugin install --force" in result.stdout
    assert "verify sha256 ok" in result.stdout
    assert not log.exists()


def test_make_target_rejects_zip_path_traversal(tmp_path: Path) -> None:
    archive = tmp_path / "teamharness-evil.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("../target-evil/plugin.json", "{}\n")
    sha = _sha256(archive)
    result, log = _run_make(archive, f"SHA256={sha}", tmp_path=tmp_path)
    assert result.returncode != 0
    assert "unsafe qwenpaw plugin package path" in (result.stdout + result.stderr)
    assert not log.exists()


def test_make_target_rejects_zip_without_plugin_json(tmp_path: Path) -> None:
    archive = tmp_path / "teamharness-empty.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("not-a-plugin/readme.txt", "hello\n")
    sha = _sha256(archive)
    result, log = _run_make(archive, f"SHA256={sha}", tmp_path=tmp_path)
    assert result.returncode != 0
    assert "plugin.json" in (result.stdout + result.stderr)
    assert not log.exists()


def test_make_target_requires_plugin_archive(tmp_path: Path) -> None:
    result = subprocess.run(
        ["make", "-C", str(ROOT), "install-plugin"],
        env=_clean_env(),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode != 0
    assert "PLUGIN_ARCHIVE" in result.stdout + result.stderr


def test_make_target_fails_clearly_when_qwenpaw_is_missing(tmp_path: Path) -> None:
    archive, sha = _write_nested_zip(tmp_path)
    result, log = _run_make(
        archive,
        f"SHA256={sha}",
        tmp_path=tmp_path,
        env_extra={"QWENPAW_BIN": "/nonexistent-qwenpaw"},
    )
    assert result.returncode != 0
    assert "qwenpaw command not found" in result.stdout + result.stderr
    assert not log.exists()


def test_script_accepts_manifest_and_env_interface(tmp_path: Path) -> None:
    archive, sha = _write_nested_zip(tmp_path)
    manifest = tmp_path / "release-manifest.json"
    manifest.write_text(
        json.dumps({"artifacts": [{"name": archive.name, "sha256": sha}]}),
        encoding="utf-8",
    )
    result, log = _run_script(
        ["--archive", str(archive), "--manifest", str(manifest)],
        tmp_path=tmp_path,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "PLUGIN_JSON_OK" in _installed_args(log)

    archive2, sha2 = _write_nested_zip(tmp_path / "second")
    result2, log2 = _run_script(
        [],
        tmp_path=tmp_path,
        env_extra={"PLUGIN_ARCHIVE": str(archive2), "SHA256": sha2},
    )
    assert result2.returncode == 0, result2.stdout + result2.stderr
    assert "PLUGIN_JSON_OK" in _installed_args(log2)


def test_script_rejects_manifest_without_artifact(tmp_path: Path) -> None:
    archive, _sha = _write_nested_zip(tmp_path)
    manifest = tmp_path / "release-manifest.json"
    manifest.write_text(
        json.dumps({"artifacts": [{"name": "other.zip", "sha256": "0" * 64}]}),
        encoding="utf-8",
    )
    result, log = _run_script(
        ["--archive", str(archive), "--manifest", str(manifest)],
        tmp_path=tmp_path,
    )
    assert result.returncode != 0
    assert "artifact not listed in manifest" in (result.stdout + result.stderr)
    assert not log.exists()


def test_script_help_and_unknown_argument(tmp_path: Path) -> None:
    help_result, _ = _run_script(["--help"], tmp_path=tmp_path, stub=False)
    assert help_result.returncode == 0
    assert "install-plugin.sh" in help_result.stdout

    bad_result, _ = _run_script(["--not-a-flag"], tmp_path=tmp_path, stub=False)
    assert bad_result.returncode == 2
    assert "unknown argument" in bad_result.stderr
