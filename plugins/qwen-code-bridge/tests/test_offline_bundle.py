# -*- coding: utf-8 -*-
"""Tests for per-CLI offline bundles (import + offline npm install)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import stat
import uuid
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from qwen_code_bridge import offline
from qwen_code_bridge.registry import CLIS, get_cli
from qwen_code_bridge.router import router as coding_cli_router
from qwen_code_bridge.service import CodingCliService

API = "/api/qwen-code-bridge"


def _make_bundle(
    tmp_path: Path,
    *,
    cli: str = "qwen-code",
    version: str = "0.30.0",
    manifest_cli: str | None = None,
    target: dict | None = None,
    registry: str = "https://registry.npmjs.org/",
    lock_version: int = 3,
    lock_package_version: str | None = None,
    payload: bytes = b"fake npm cache entry",
    bad_entry_digest: bool = False,
    install_scripts: list[str] | None = None,
    extra_zip_entry: str | None = None,
    symlink_entry: str | None = None,
) -> tuple[Path, str, dict]:
    spec = CLIS[cli]
    lock_package_version = lock_package_version or version
    lock_doc = {
        "name": "agentteams-cli-offline-lock",
        "lockfileVersion": lock_version,
        "requires": True,
        "packages": {
            "": {
                "name": "agentteams-cli-offline-lock",
                "dependencies": {spec.npm_package: version},
            },
            f"node_modules/{spec.npm_package}": {
                "version": lock_package_version,
            },
        },
    }
    lock_bytes = json.dumps(lock_doc).encode("utf-8")
    cache_name = "npm-cache/_cacache/index-v5/aa/bb"
    file_bytes = {
        "package-lock.json": lock_bytes,
        cache_name: payload,
    }
    files = []
    for path, data in sorted(file_bytes.items()):
        digest = hashlib.sha256(data).hexdigest()
        if bad_entry_digest and path == cache_name:
            digest = "0" * 64
        files.append({
            "path": path,
            "sha256": digest,
            "size": len(data),
        })
    manifest = {
        "schema": 1,
        "kind": "coding-cli-offline",
        "cli": manifest_cli or cli,
        "package": spec.npm_package,
        "version": version,
        "bin": spec.bin_name,
        "target": target or offline.detect_target(),
        "registry": registry,
        "lockfile": "package-lock.json",
        "install_scripts": install_scripts if install_scripts is not None else [],
        "files": files,
    }
    zip_path = tmp_path / f"bundle-{uuid.uuid4().hex}.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", json.dumps(manifest))
        for path, data in file_bytes.items():
            zf.writestr(path, data)
        if extra_zip_entry:
            zf.writestr(extra_zip_entry, b"extra")
        if symlink_entry:
            info = zipfile.ZipInfo(symlink_entry)
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            zf.writestr(info, "target")
    sha = hashlib.sha256(zip_path.read_bytes()).hexdigest()
    return zip_path, sha, manifest


def test_import_bundle_persists_bundle(tmp_path) -> None:
    zip_path, sha, _ = _make_bundle(tmp_path)
    manifest = offline.import_bundle(get_cli("qwen-code"), zip_path, sha)
    assert manifest["version"] == "0.30.0"
    root = offline.bundle_dir("qwen-code", "0.30.0", sha)
    assert (root / "manifest.json").is_file()
    assert (root / "package-lock.json").is_file()
    assert (root / "npm-cache/_cacache/index-v5/aa/bb").read_bytes() == (
        b"fake npm cache entry"
    )
    # Same content is idempotent.
    assert offline.import_bundle(get_cli("qwen-code"), zip_path, sha)["version"] == "0.30.0"


def test_import_bundle_rejects_checksum_mismatch(tmp_path) -> None:
    zip_path, _, _ = _make_bundle(tmp_path)
    with pytest.raises(offline.BundleError, match="checksum"):
        offline.import_bundle(get_cli("qwen-code"), zip_path, "0" * 64)


def test_import_bundle_rejects_wrong_manifest_identity(tmp_path) -> None:
    zip_path, sha, _ = _make_bundle(tmp_path, manifest_cli="opencode")
    with pytest.raises(offline.BundleError, match="bundle is for"):
        offline.import_bundle(get_cli("qwen-code"), zip_path, sha)


def test_import_bundle_rejects_wrong_target(tmp_path) -> None:
    zip_path, sha, _ = _make_bundle(
        tmp_path,
        target={"os": "plan9", "cpu": "mips", "libc": ""},
    )
    with pytest.raises(offline.BundleError, match="target"):
        offline.import_bundle(get_cli("qwen-code"), zip_path, sha)


def test_import_bundle_rejects_locked_version_mismatch(tmp_path) -> None:
    zip_path, sha, _ = _make_bundle(
        tmp_path,
        lock_package_version="0.29.0",
    )
    with pytest.raises(offline.BundleError, match="package-lock"):
        offline.import_bundle(get_cli("qwen-code"), zip_path, sha)


def test_import_bundle_rejects_bad_entry_digest(tmp_path) -> None:
    zip_path, sha, _ = _make_bundle(tmp_path, bad_entry_digest=True)
    with pytest.raises(offline.BundleError, match="checksum"):
        offline.import_bundle(get_cli("qwen-code"), zip_path, sha)


def test_import_bundle_rejects_invalid_install_scripts(tmp_path) -> None:
    zip_path, sha, _ = _make_bundle(
        tmp_path,
        install_scripts=["--offline; rm -rf /"],
    )
    with pytest.raises(offline.BundleError, match="install_scripts"):
        offline.import_bundle(get_cli("qwen-code"), zip_path, sha)


def test_import_bundle_rejects_extra_zip_entry(tmp_path) -> None:
    zip_path, sha, _ = _make_bundle(tmp_path, extra_zip_entry="unlisted.txt")
    with pytest.raises(offline.BundleError, match="do not match"):
        offline.import_bundle(get_cli("qwen-code"), zip_path, sha)


def test_import_bundle_rejects_symlink_entry(tmp_path) -> None:
    zip_path, sha, _ = _make_bundle(tmp_path, symlink_entry="npm-cache/link")
    with pytest.raises(offline.BundleError, match="symlink"):
        offline.import_bundle(get_cli("qwen-code"), zip_path, sha)


def test_import_bundle_rejects_conflicting_version(tmp_path) -> None:
    zip_one, sha_one, _ = _make_bundle(tmp_path, payload=b"first")
    zip_two, sha_two, _ = _make_bundle(tmp_path, payload=b"second")
    spec = get_cli("qwen-code")
    offline.import_bundle(spec, zip_one, sha_one)
    with pytest.raises(offline.BundleConflictError):
        offline.import_bundle(spec, zip_two, sha_two)


def _fake_run_factory(calls: list):
    def fake_run(cmd, timeout=30.0):
        calls.append(tuple(cmd))
        return SimpleNamespace(
            returncode=0,
            stdout="qwen 0.30.0",
            stderr="",
        )

    return fake_run


def test_offline_install_uses_npm_offline_cache(tmp_path, monkeypatch) -> None:
    prefix = tmp_path / "prefix"
    installed = prefix / "lib/node_modules/@qwen-code/qwen-code/package.json"
    installed.parent.mkdir(parents=True)
    installed.write_text(json.dumps({"version": "0.30.0"}), encoding="utf-8")
    monkeypatch.setenv("QWEN_CODE_BRIDGE_CLI_PREFIX", str(prefix))
    zip_path, sha, _ = _make_bundle(
        tmp_path,
        install_scripts=["@qwen-code/qwen-code"],
    )
    spec = get_cli("qwen-code")
    service = CodingCliService()
    calls: list = []

    async def drive() -> dict:
        task_id, _ = await service.start_offline_install(spec, zip_path, sha)
        for _ in range(100):
            task = service.install_status(task_id)
            if task and task["state"] != "running":
                return task
            await asyncio.sleep(0.02)
        return service.install_status(task_id)

    with (
        patch.object(
            CodingCliService,
            "_run",
            staticmethod(_fake_run_factory(calls)),
        ),
        patch.object(CodingCliService, "_installable", return_value=True),
    ):
        task = asyncio.run(drive())

    assert task["state"] == "success"
    assert task["mode"] == "offline"
    assert task["version"] == "0.30.0"
    npm_calls = [cmd for cmd in calls if cmd[:3] == ("npm", "install", "-g")]
    assert len(npm_calls) == 1
    cmd = npm_calls[0]
    assert "--offline" in cmd
    assert "--cache" in cmd
    assert "--prefix" in cmd
    assert "--registry" in cmd
    assert "@qwen-code/qwen-code@0.30.0" == cmd[-1]
    assert str(offline.bundle_dir("qwen-code", "0.30.0", sha) / "npm-cache") in cmd
    assert any(arg.startswith("--os=") for arg in cmd)
    assert "--allow-scripts=@qwen-code/qwen-code" in cmd


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("QWEN_CODE_BRIDGE_STATE_DIR", str(tmp_path / "state"))
    prefix = tmp_path / "prefix"
    installed = prefix / "lib/node_modules/@qwen-code/qwen-code/package.json"
    installed.parent.mkdir(parents=True)
    installed.write_text(json.dumps({"version": "0.30.0"}), encoding="utf-8")
    monkeypatch.setenv("QWEN_CODE_BRIDGE_CLI_PREFIX", str(prefix))
    app = FastAPI()
    app.include_router(coding_cli_router, prefix=API)
    with TestClient(app) as test_client:
        yield test_client


def _post_bundle(client, cli: str, zip_path: Path, sha: str):
    return client.post(
        f"{API}/{cli}/offline/install",
        files={"file": ("bundle.zip", zip_path.read_bytes(), "application/zip")},
        data={"sha256": sha},
    )


def test_offline_install_endpoint_202(client, tmp_path) -> None:
    zip_path, sha, _ = _make_bundle(tmp_path)
    with (
        patch.object(
            CodingCliService,
            "_run",
            staticmethod(_fake_run_factory([])),
        ),
        patch.object(CodingCliService, "_installable", return_value=True),
    ):
        res = _post_bundle(client, "qwen-code", zip_path, sha)
    assert res.status_code == 202, res.text
    body = res.json()
    assert body["cli"] == "qwen-code"
    assert body["mode"] == "offline"
    assert body["version"] == "0.30.0"
    assert body["bundle_sha256"] == sha
    assert body["task_id"]
    assert offline.bundle_dir("qwen-code", "0.30.0", sha).is_dir()


def test_offline_install_endpoint_rejects_bad_sha(client, tmp_path) -> None:
    zip_path, _, _ = _make_bundle(tmp_path)
    res = _post_bundle(client, "qwen-code", zip_path, "0" * 64)
    assert res.status_code == 400
    assert "checksum" in res.json()["detail"]


def test_offline_install_endpoint_rejects_other_cli(client, tmp_path) -> None:
    zip_path, sha, _ = _make_bundle(tmp_path, cli="qwen-code")
    res = _post_bundle(client, "opencode", zip_path, sha)
    assert res.status_code == 400
    assert "qwen-code" in res.json()["detail"]


def test_cli_prefix_uses_agentteams_working_dir(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("QWEN_CODE_BRIDGE_CLI_PREFIX", "")
    work = tmp_path / "worker-home"
    monkeypatch.setenv("QWENPAW_WORKING_DIR", str(work))
    assert CodingCliService._cli_prefix() == str(work / ".coding-cli")
