import asyncio
import hashlib
import json
import os
import subprocess
import threading
import time
import types
from pathlib import Path

import pytest

from qwenpaw_worker.sync import (
    FileSync,
    _is_local_only_path,
    _is_secret_json_path,
    _redact_secret_json_bytes,
    push_local,
    push_loop,
)


def _sync(tmp_path: Path) -> FileSync:
    return FileSync(
        endpoint="http://minio:9000",
        access_key="minio",
        secret_key="password",
        bucket="agentteams-storage",
        worker_name="worker-a",
        local_dir=tmp_path / "agents" / "worker-a",
        shared_dir=tmp_path / "shared",
        remote_prefix="agents/worker-a",
        shared_prefix="shared",
    )


def test_mirror_all_restores_worker_and_shared_storage(tmp_path: Path, monkeypatch) -> None:
    sync = _sync(tmp_path)
    commands = []

    monkeypatch.setattr(sync, "ensure_alias", lambda: None)

    def fake_mc(*args, **_kwargs):
        commands.append(args)
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(sync, "_mc", fake_mc)

    sync.mirror_all()

    assert commands == [
        ("cat", "agentteams/agentteams-storage/agents/worker-a/runtime/runtime.yaml"),
        (
            "mirror",
            "agentteams/agentteams-storage/agents/worker-a/",
            f"{sync.local_dir}/",
            "--overwrite",
            "--exclude",
            "credentials/**",
            "--exclude", ".mc/**",
            "--exclude", "**/.mc/**",
            "--exclude", ".mc.bin/**",
            "--exclude", "**/.mc.bin/**",
            "--exclude", ".qwenpaw/workspaces/**/*-wal",
            "--exclude", ".qwenpaw/workspaces/**/*-shm",
            "--exclude", ".qwenpaw/workspaces/**/*-journal",
            "--exclude", ".qwenpaw/matrix_auth_state.json",
            "--exclude", ".qwenpaw/matrix_sync_token",
        ),
        (
            "mirror",
            "agentteams/agentteams-storage/shared/",
            f"{sync.shared_dir}/",
            "--overwrite",
            "--exclude",
            "credentials/**",
            "--exclude", ".mc/**",
            "--exclude", "**/.mc/**",
            "--exclude", ".mc.bin/**",
            "--exclude", "**/.mc.bin/**",
            "--exclude", ".qwenpaw/workspaces/**/*-wal",
            "--exclude", ".qwenpaw/workspaces/**/*-shm",
            "--exclude", ".qwenpaw/workspaces/**/*-journal",
        ),
    ]


@pytest.mark.parametrize("failures", [1, 2, 3])
def test_mirror_retries_short_reads_with_a_limit(tmp_path: Path, monkeypatch, failures: int) -> None:
    sync = _sync(tmp_path)
    monkeypatch.setattr(sync, "ensure_alias", lambda: None)
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)
    calls = []

    def fake_mc(*args, **_kwargs):
        if args[0] == "cat":
            return subprocess.CompletedProcess(args, 0, stdout="{}", stderr="")
        calls.append(args)
        if len(calls) <= failures:
            raise subprocess.CalledProcessError(1, args, stderr="Input reader closed pre-maturely. Expected `224` bytes, but only received `176` bytes.")
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(sync, "_mc", fake_mc)
    if failures < 3:
        sync._mirror_prefix(sync.remote_prefix, sync.local_dir)
        assert len(calls) == failures + 1
    else:
        with pytest.raises(RuntimeError, match="mirror storage failed"):
            sync._mirror_prefix(sync.remote_prefix, sync.local_dir)
        assert len(calls) == 3
    assert all(command == calls[0] for command in calls)


def test_mirror_does_not_retry_permission_errors(tmp_path: Path, monkeypatch) -> None:
    sync = _sync(tmp_path)
    calls = []

    def fake_mc(*args, **_kwargs):
        calls.append(args)
        raise subprocess.CalledProcessError(1, args, stderr="Access Denied")

    monkeypatch.setattr(sync, "_mc", fake_mc)
    with pytest.raises(RuntimeError, match="Access Denied"):
        sync._mirror_prefix(sync.remote_prefix, sync.local_dir)
    assert len(calls) == 1


def test_pull_runtime_config_downloads_controller_projection(tmp_path: Path, monkeypatch) -> None:
    sync = _sync(tmp_path)
    commands = []
    target = sync.local_dir / "runtime" / "runtime.yaml"

    monkeypatch.setattr(sync, "ensure_alias", lambda: None)

    def fake_mc(*args, **kwargs):
        commands.append((args, kwargs))
        Path(args[2]).write_text("member:\n  runtime: qwenpaw\n", encoding="utf-8")
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(sync, "_mc", fake_mc)

    assert sync.pull_runtime_config(target) is True

    assert target.read_text(encoding="utf-8").startswith("member:")
    assert len(commands) == 1
    args, options = commands[0]
    assert args[:2] == ("cp", "agentteams/agentteams-storage/agents/worker-a/runtime/runtime.yaml")
    assert Path(args[2]).parent == target.parent
    assert Path(args[2]) != target
    assert options == {"check": False}


@pytest.mark.parametrize("storage_provider", ["minio", None])
def test_ensure_alias_sets_static_alias_for_minio_in_k8s_mode(
    tmp_path: Path, monkeypatch, storage_provider: str | None
) -> None:
    sync = FileSync(
        endpoint="minio:9000",
        access_key="access-key",
        secret_key="secret-key",
        bucket="agentteams-storage",
        worker_name="worker-a",
        local_dir=tmp_path / "agents" / "worker-a",
        shared_dir=tmp_path / "shared",
    )
    commands = []
    monkeypatch.setenv("AGENTTEAMS_RUNTIME", "k8s")
    if storage_provider is None:
        monkeypatch.delenv("AGENTTEAMS_STORAGE_PROVIDER", raising=False)
    else:
        monkeypatch.setenv("AGENTTEAMS_STORAGE_PROVIDER", storage_provider)
    monkeypatch.delenv(f"MC_HOST_{sync.mc_alias}", raising=False)

    def fake_mc(*args, **_kwargs):
        commands.append(args)
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(sync, "_mc", fake_mc)

    sync.ensure_alias()

    assert sync._alias_set is True
    assert commands == [
        (
            "alias",
            "set",
            "agentteams",
            "http://minio:9000",
            "access-key",
            "secret-key",
        )
    ]


def test_ensure_alias_requires_mc_host_for_oss_in_k8s_mode(tmp_path: Path, monkeypatch) -> None:
    sync = FileSync(
        endpoint="oss.example.test",
        access_key="access-key",
        secret_key="secret-key",
        bucket="agentteams-storage",
        worker_name="worker-a",
        local_dir=tmp_path / "agents" / "worker-a",
        shared_dir=tmp_path / "shared",
    )
    monkeypatch.setenv("AGENTTEAMS_RUNTIME", "k8s")
    monkeypatch.setenv("AGENTTEAMS_STORAGE_PROVIDER", "oss")
    monkeypatch.delenv(f"MC_HOST_{sync.mc_alias}", raising=False)

    with pytest.raises(RuntimeError, match=f"MC_HOST_{sync.mc_alias}"):
        sync.ensure_alias()


def test_ensure_alias_uses_existing_mc_host_in_k8s_mode(tmp_path: Path, monkeypatch) -> None:
    sync = FileSync(
        endpoint="oss.example.test",
        access_key="access-key",
        secret_key="secret-key",
        bucket="agentteams-storage",
        worker_name="worker-a",
        local_dir=tmp_path / "agents" / "worker-a",
        shared_dir=tmp_path / "shared",
    )
    commands = []
    monkeypatch.setenv("AGENTTEAMS_RUNTIME", "k8s")
    monkeypatch.setenv("AGENTTEAMS_STORAGE_PROVIDER", "oss")
    monkeypatch.setenv(f"MC_HOST_{sync.mc_alias}", "https://ak:sk@oss.example.test")
    monkeypatch.setattr(
        sync,
        "_mc",
        lambda *args, **_kwargs: commands.append(args),
    )

    sync.ensure_alias()

    assert sync._alias_set is True
    assert commands == []


def test_storage_alias_derives_from_agentteams_storage_prefix(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AGENTTEAMS_STORAGE_PREFIX", "agentteams/agentteams-storage")

    sync = _sync(tmp_path)

    assert sync.mc_alias == "agentteams"
    assert sync._object_path("agents/worker-a/file.txt") == "agentteams/agentteams-storage/agents/worker-a/file.txt"


@pytest.mark.parametrize("workspace_prompt", [False, True])
def test_push_local_uploads_worker_files_but_skips_controller_owned_state(tmp_path: Path, monkeypatch, workspace_prompt) -> None:
    sync = _sync(tmp_path)
    uploads = []

    files = {
        "SOUL.md": "worker soul",
        ".qwenpaw/workspaces/default/AGENTS.md": "runtime prompt",
        ".qwenpaw/workspaces/default/TEAMS.md": "team prompt",
        ".qwenpaw/workspaces/default/config/mcporter.json": '{"mcpServers":{}}',
        ".qwenpaw/plugins/teamharness/plugin.py": "installed plugin",
        ".qwenpaw/skill_pool/teamharness-communication/SKILL.md": "skill",
        ".qwenpaw/workspaces/default/skills/custom/SKILL.md": "workspace skill",
        ".qwenpaw/agent-packages/current/AGENTS.md": "agent package",
        ".qwenpaw/qwenpaw.log": "log",
        ".qwenpaw/logs/qwenpaw-worker.log": "worker log",
        ".qwenpaw/workspaces/default/tool_result/result.json": "{}",
        ".qwenpaw/workspaces/default/file_store/a.bin": "file",
        "runtime/runtime.yaml": "desired: {promptSource: workspace-v1}" if workspace_prompt else "desired: {state: Running}",
        "credentials/token": "secret",
        ".mc/config.json": "old alias configuration",
        ".mc.bin/config.json": "current alias configuration",
        "shared/tasks/t-1/result.md": "team shared",
        "global-shared/reference.md": "global shared",
    }
    for rel, content in files.items():
        path = sync.local_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    monkeypatch.setattr(sync, "ensure_alias", lambda: None)
    monkeypatch.setattr(sync, "_cat_bytes", lambda _key: None)

    def fake_mc(*args, **_kwargs):
        if args[0] == "cp":
            uploads.append(args[2])
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(sync, "_mc", fake_mc)

    pushed = push_local(sync, since=0)

    expected = {
        "SOUL.md",
        ".qwenpaw/workspaces/default/AGENTS.md",
        ".qwenpaw/workspaces/default/TEAMS.md",
        ".qwenpaw/workspaces/default/config/mcporter.json",
        ".qwenpaw/plugins/teamharness/plugin.py",
        ".qwenpaw/skill_pool/teamharness-communication/SKILL.md",
        ".qwenpaw/workspaces/default/skills/custom/SKILL.md",
        ".qwenpaw/agent-packages/current/AGENTS.md",
    }
    if workspace_prompt:
        expected.difference_update({"SOUL.md", ".qwenpaw/workspaces/default/AGENTS.md"})
    assert set(pushed) == expected
    assert "runtime/runtime.yaml" not in pushed
    assert not any("credentials" in item for item in pushed)
    assert not any("logs/" in item for item in pushed)
    assert not any("shared/" in item for item in pushed)
    assert set(uploads) == {f"agentteams/agentteams-storage/agents/worker-a/{path}" for path in expected}


def test_push_paths_persists_selected_migration_files_in_order(tmp_path: Path, monkeypatch) -> None:
    sync = _sync(tmp_path)
    session = sync.local_dir / ".qwenpaw" / "workspaces" / "default" / "chats.json"
    marker = sync.local_dir / ".qwenpaw" / ".copaw-migrated"
    session.parent.mkdir(parents=True)
    session.write_text("legacy-session", encoding="utf-8")
    marker.write_text("copaw-to-qwenpaw\n", encoding="utf-8")
    mc_config = sync.local_dir / ".mc.bin" / "config.json"
    mc_config.parent.mkdir()
    mc_config.write_text("local alias", encoding="utf-8")
    uploads = []

    monkeypatch.setattr(sync, "ensure_alias", lambda: None)
    monkeypatch.setattr(sync, "_cat_bytes", lambda _key: None)

    def fake_mc(*args, **_kwargs):
        uploads.append(args)
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(sync, "_mc", fake_mc)

    assert sync.push_paths([session, mc_config, marker]) == [
        ".qwenpaw/workspaces/default/chats.json",
        ".qwenpaw/.copaw-migrated",
    ]
    assert [args[2] for args in uploads] == [
        "agentteams/agentteams-storage/agents/worker-a/.qwenpaw/workspaces/default/chats.json",
        "agentteams/agentteams-storage/agents/worker-a/.qwenpaw/.copaw-migrated",
    ]


def test_push_directories_mirrors_migration_roots(tmp_path: Path, monkeypatch) -> None:
    sync = _sync(tmp_path)
    working_dir = sync.local_dir / ".qwenpaw"
    secret_dir = sync.local_dir / ".qwenpaw.secret"
    working_dir.mkdir(parents=True)
    secret_dir.mkdir()
    nested_mc_dir = working_dir / ".mc.bin"
    nested_mc_dir.mkdir()
    (nested_mc_dir / "config.json").write_text("local alias", encoding="utf-8")
    commands = []

    monkeypatch.setattr(sync, "ensure_alias", lambda: None)

    def fake_mc(*args, **_kwargs):
        commands.append(args)
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(sync, "_mc", fake_mc)

    assert sync.push_directories([working_dir, secret_dir, nested_mc_dir]) == [
        ".qwenpaw",
        ".qwenpaw.secret",
    ]
    assert commands == [
        (
            "mirror",
            f"{working_dir}/",
            "agentteams/agentteams-storage/agents/worker-a/.qwenpaw/",
            "--overwrite",
            "--exclude", ".mc.bin/config.json",
        ),
        (
            "mirror",
            f"{secret_dir}/",
            "agentteams/agentteams-storage/agents/worker-a/.qwenpaw.secret/",
            "--overwrite",
        ),
    ]


def test_push_local_does_not_remove_remote_files_missing_from_local_state(tmp_path: Path, monkeypatch) -> None:
    sync = _sync(tmp_path)
    commands = []

    current = sync.local_dir / ".qwenpaw" / "workspaces" / "default" / "AGENTS.md"
    current.parent.mkdir(parents=True, exist_ok=True)
    current.write_text("runtime prompt", encoding="utf-8")

    monkeypatch.setattr(sync, "ensure_alias", lambda: None)
    monkeypatch.setattr(sync, "_cat_bytes", lambda key: b"runtime prompt" if key.endswith("/AGENTS.md") else None)

    def fake_mc(*args, **_kwargs):
        commands.append(args)
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(sync, "_mc", fake_mc)

    assert push_local(sync, since=0) == []
    assert not any(args[0] == "rm" for args in commands)
    assert not any(args[0] == "find" for args in commands)


def test_push_local_skips_older_and_unchanged_files(tmp_path: Path, monkeypatch) -> None:
    sync = _sync(tmp_path)
    uploads = []

    old_file = sync.local_dir / "old.txt"
    old_file.parent.mkdir(parents=True, exist_ok=True)
    old_file.write_text("old", encoding="utf-8")
    os.utime(old_file, (1, 1))

    same_file = sync.local_dir / "same.txt"
    same_file.write_text("same", encoding="utf-8")

    changed_file = sync.local_dir / "changed.txt"
    changed_file.write_text("changed", encoding="utf-8")

    monkeypatch.setattr(sync, "ensure_alias", lambda: None)
    monkeypatch.setattr(sync, "_cat_bytes", lambda key: b"same" if key.endswith("/same.txt") else None)

    def fake_mc(*args, **_kwargs):
        if args[0] == "cp":
            uploads.append(args[2])
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(sync, "_mc", fake_mc)

    assert push_local(sync, since=100) == ["changed.txt"]
    assert uploads == ["agentteams/agentteams-storage/agents/worker-a/changed.txt"]


def test_push_local_compares_small_binary_files_as_bytes(tmp_path: Path, monkeypatch) -> None:
    sync = _sync(tmp_path)
    uploads = []

    same_file = sync.local_dir / "same.bin"
    same_file.parent.mkdir(parents=True, exist_ok=True)
    same_file.write_bytes(b"\xff\x00same")

    changed_file = sync.local_dir / "changed.bin"
    changed_file.write_bytes(b"\xff\x00changed")

    monkeypatch.setattr(sync, "ensure_alias", lambda: None)

    def fake_cat_bytes(key):
        if key.endswith("/same.bin"):
            return b"\xff\x00same"
        if key.endswith("/changed.bin"):
            return b"\xff\x00old"
        return None

    monkeypatch.setattr(sync, "_cat_bytes", fake_cat_bytes)

    def fake_mc(*args, **_kwargs):
        if args[0] == "cp":
            uploads.append(args[2])
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(sync, "_mc", fake_mc)

    assert push_local(sync, since=0) == ["changed.bin"]
    assert uploads == ["agentteams/agentteams-storage/agents/worker-a/changed.bin"]


def test_push_local_uploads_large_files_without_remote_content_compare(tmp_path: Path, monkeypatch) -> None:
    sync = _sync(tmp_path)
    uploads = []

    large_file = sync.local_dir / "large.zip"
    large_file.parent.mkdir(parents=True, exist_ok=True)
    large_file.write_bytes(b"0" * (21 * 1024 * 1024))

    monkeypatch.setattr(sync, "ensure_alias", lambda: None)

    def fail_cat_bytes(_key):
        raise AssertionError("large files should not download remote content for comparison")

    monkeypatch.setattr(sync, "_cat_bytes", fail_cat_bytes)

    def fake_mc(*args, **_kwargs):
        if args[0] == "cp":
            uploads.append(args[2])
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(sync, "_mc", fake_mc)

    assert push_local(sync, since=0) == ["large.zip"]
    assert uploads == ["agentteams/agentteams-storage/agents/worker-a/large.zip"]


@pytest.mark.anyio
async def test_push_loop_starts_from_current_time_instead_of_full_scan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sync = _sync(tmp_path)
    since_values: list[float] = []
    sleeps = 0

    async def fake_sleep(_seconds: float) -> None:
        nonlocal sleeps
        sleeps += 1
        if sleeps > 1:
            raise asyncio.CancelledError

    async def fake_to_thread(_function, _sync, since):
        since_values.append(since)
        return []

    monkeypatch.setattr("qwenpaw_worker.sync.time.time", lambda: 123.0)
    monkeypatch.setattr("qwenpaw_worker.sync.asyncio.sleep", fake_sleep)
    monkeypatch.setattr("qwenpaw_worker.sync.asyncio.to_thread", fake_to_thread)

    await push_loop(sync, check_interval=0)

    assert since_values == [123.0]


# ---------------------------------------------------------------------------
# #1391: push manifest durability (pull protection / push conflict / status)
# ---------------------------------------------------------------------------


def _write_manifest(sync, worker_files: dict) -> None:
    sync.sync_state_path.write_text(
        json.dumps({"version": 1, "roots": {"worker": worker_files}}),
        encoding="utf-8",
    )


def test_mirror_all_preserves_unpushed_local_write(tmp_path: Path, monkeypatch) -> None:
    """Write -> restart: the startup mirror must not clobber local work."""
    sync = _sync(tmp_path)
    sync.local_dir.mkdir(parents=True)
    state = sync.local_dir / "state.txt"
    state.write_text("local-new", encoding="utf-8")
    _write_manifest(
        sync,
        {"state.txt": {"sha256": hashlib.sha256(b"old-pushed").hexdigest(),
                       "pushed_at": 1.0}},
    )
    monkeypatch.setattr(sync, "ensure_alias", lambda: None)

    def fake_mc(*args, **_kwargs):
        if args and args[0] == "mirror" and "agents/worker-a/" in args[1]:
            (Path(args[2]) / "state.txt").write_text("remote-old", encoding="utf-8")
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(sync, "_mc", fake_mc)

    sync.mirror_all()

    assert state.read_text(encoding="utf-8") == "local-new"


def test_first_run_mirror_still_pulls(tmp_path: Path, monkeypatch) -> None:
    """With no prior push manifest nothing is protected (fresh install)."""
    sync = _sync(tmp_path)
    sync.local_dir.mkdir(parents=True)
    state = sync.local_dir / "state.txt"
    state.write_text("local-placeholder", encoding="utf-8")
    monkeypatch.setattr(sync, "ensure_alias", lambda: None)

    def fake_mc(*args, **_kwargs):
        if args and args[0] == "mirror" and "agents/worker-a/" in args[1]:
            (Path(args[2]) / "state.txt").write_text("remote-old", encoding="utf-8")
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(sync, "_mc", fake_mc)

    sync.mirror_all()

    assert state.read_text(encoding="utf-8") == "remote-old"


def test_push_directories_excludes_conflicting_files(tmp_path: Path, monkeypatch) -> None:
    """A newer remote copy is not overwritten by an older local change."""
    sync = _sync(tmp_path)
    work = sync.local_dir / ".qwenpaw"
    work.mkdir(parents=True)
    conflict = work / "conflict.txt"
    conflict.write_text("local-change", encoding="utf-8")
    _write_manifest(
        sync,
        {".qwenpaw/conflict.txt": {
            "sha256": hashlib.sha256(b"base").hexdigest(), "pushed_at": 1.0}},
    )
    monkeypatch.setattr(sync, "ensure_alias", lambda: None)
    monkeypatch.setattr(sync, "_cat_bytes", lambda key: b"remote-change")
    commands = []

    def fake_mc(*args, **_kwargs):
        commands.append(args)
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(sync, "_mc", fake_mc)

    assert sync.push_directories([work]) == [".qwenpaw"]
    assert "--exclude" in commands[0]
    assert "conflict.txt" in commands[0]


def test_push_paths_records_manifest(tmp_path: Path, monkeypatch) -> None:
    sync = _sync(tmp_path)
    sync.local_dir.mkdir(parents=True)
    path = sync.local_dir / "state.txt"
    path.write_text("v1", encoding="utf-8")
    monkeypatch.setattr(sync, "ensure_alias", lambda: None)
    monkeypatch.setattr(
        sync, "_mc",
        lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout="", stderr=""),
    )
    monkeypatch.setattr(sync, "_cat_bytes", lambda key: None)

    assert sync.push_paths([path]) == ["state.txt"]

    state = json.loads(sync.sync_state_path.read_text(encoding="utf-8"))
    assert state["roots"]["worker"]["state.txt"]["sha256"] == (
        hashlib.sha256(b"v1").hexdigest()
    )


def test_sync_status_reports_unpushed(tmp_path: Path) -> None:
    sync = _sync(tmp_path)
    sync.local_dir.mkdir(parents=True)
    (sync.local_dir / "state.txt").write_text("v2", encoding="utf-8")
    _write_manifest(
        sync,
        {"state.txt": {"sha256": hashlib.sha256(b"v1").hexdigest(),
                       "pushed_at": 1.0}},
    )
    status = sync.sync_status()
    assert status["unpushed"] == [
        {"root": "worker", "path": "state.txt", "status": "modified"}
    ]
    assert status["tracked"]["worker"] == 1


def test_mirror_all_restores_after_network_error(tmp_path: Path, monkeypatch) -> None:
    """A partial mirror failure must not leave the older remote copy behind."""
    sync = _sync(tmp_path)
    sync.local_dir.mkdir(parents=True)
    state = sync.local_dir / "state.txt"
    state.write_text("local-new", encoding="utf-8")
    _write_manifest(
        sync,
        {"state.txt": {"sha256": hashlib.sha256(b"old-pushed").hexdigest(),
                       "pushed_at": 1.0}},
    )
    monkeypatch.setattr(sync, "ensure_alias", lambda: None)

    def fake_mc(*args, **_kwargs):
        if args and args[0] == "mirror" and "agents/worker-a/" in args[1]:
            (Path(args[2]) / "state.txt").write_text("remote-old", encoding="utf-8")
            raise subprocess.CalledProcessError(
                1, args, stderr="net error: connection refused"
            )
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(sync, "_mc", fake_mc)

    with pytest.raises(RuntimeError, match="mirror storage failed"):
        sync.mirror_all()

    assert state.read_text(encoding="utf-8") == "local-new"


def test_mirror_all_restores_after_missing_object_error(tmp_path: Path, monkeypatch) -> None:
    """The empty-prefix branch returns normally and must restore too."""
    sync = _sync(tmp_path)
    sync.local_dir.mkdir(parents=True)
    state = sync.local_dir / "state.txt"
    state.write_text("local-new", encoding="utf-8")
    _write_manifest(
        sync,
        {"state.txt": {"sha256": hashlib.sha256(b"old-pushed").hexdigest(),
                       "pushed_at": 1.0}},
    )
    monkeypatch.setattr(sync, "ensure_alias", lambda: None)

    def fake_mc(*args, **_kwargs):
        if args and args[0] == "mirror" and "agents/worker-a/" in args[1]:
            (Path(args[2]) / "state.txt").write_text("remote-old", encoding="utf-8")
            raise subprocess.CalledProcessError(
                1, args, stderr="Object does not exist"
            )
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(sync, "_mc", fake_mc)

    sync.mirror_all()  # must return normally, not raise

    assert state.read_text(encoding="utf-8") == "local-new"


def test_push_manifest_survives_restart(tmp_path: Path, monkeypatch) -> None:
    """A new FileSync instance (process restart) still sees pushed state."""
    sync = _sync(tmp_path)
    sync.local_dir.mkdir(parents=True)
    state = sync.local_dir / "state.txt"
    state.write_text("v1", encoding="utf-8")
    monkeypatch.setattr(sync, "ensure_alias", lambda: None)
    monkeypatch.setattr(
        sync, "_mc",
        lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout="", stderr=""),
    )
    monkeypatch.setattr(sync, "_cat_bytes", lambda key: None)

    assert sync.push_paths([state]) == ["state.txt"]

    # Simulate a process restart: a brand-new instance over the same dirs.
    restarted = _sync(tmp_path)
    status = restarted.sync_status()
    assert status["tracked"]["worker"] == 1
    assert status["unpushed"] == []

    # The restarted mirror must not lose the pushed file.
    monkeypatch.setattr(restarted, "ensure_alias", lambda: None)

    def fake_mc(*args, **_kwargs):
        if args and args[0] == "mirror" and "agents/worker-a/" in args[1]:
            (Path(args[2]) / "state.txt").write_text("v1", encoding="utf-8")
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(restarted, "_mc", fake_mc)

    restarted.mirror_all()

    assert state.read_text(encoding="utf-8") == "v1"


class _FakeRemote:
    """In-memory object store behind `mc`, enough for push/pull lifecycles."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def mc(self, *args, **_kwargs):
        if args and args[0] == "cp":
            self.objects[args[2]] = Path(args[1]).read_bytes()
        elif args and args[0] == "mirror":
            prefix, local = args[1], Path(args[2])
            for key, data in list(self.objects.items()):
                if not key.startswith(prefix):
                    continue
                target = local / key[len(prefix):]
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    def cat(self, key: str):
        return self.objects.get(key)


def test_background_push_records_manifest_and_protects_later_edit(
    tmp_path: Path, monkeypatch
) -> None:
    """push_local -> restart -> mirror, with no manifest seeded up front."""
    sync = _sync(tmp_path)
    sync.local_dir.mkdir(parents=True)
    state = sync.local_dir / "state.txt"
    state.write_text("pushed-old", encoding="utf-8")
    remote = _FakeRemote()

    monkeypatch.setattr(sync, "ensure_alias", lambda: None)
    monkeypatch.setattr(sync, "_mc", remote.mc)
    monkeypatch.setattr(sync, "_cat_bytes", remote.cat)

    assert push_local(sync, since=0) == ["state.txt"]
    manifest = json.loads(sync.sync_state_path.read_text(encoding="utf-8"))
    assert manifest["roots"]["worker"]["state.txt"]["sha256"] == (
        hashlib.sha256(b"pushed-old").hexdigest()
    )

    # The agent edits after the background push, then the worker restarts.
    state.write_text("unpushed-new-content", encoding="utf-8")
    restarted = _sync(tmp_path)
    monkeypatch.setattr(restarted, "ensure_alias", lambda: None)
    monkeypatch.setattr(restarted, "_mc", remote.mc)
    monkeypatch.setattr(restarted, "_cat_bytes", remote.cat)

    restarted.mirror_all()

    assert state.read_text(encoding="utf-8") == "unpushed-new-content"


def test_background_push_noop_records_baseline_for_later_edit(
    tmp_path: Path, monkeypatch
) -> None:
    """Remote bytes already match: no upload, but the baseline must be recorded."""
    sync = _sync(tmp_path)
    sync.local_dir.mkdir(parents=True)
    state = sync.local_dir / "state.txt"
    state.write_text("same", encoding="utf-8")
    remote = _FakeRemote()
    remote.objects["agents/worker-a/state.txt"] = b"same"

    monkeypatch.setattr(sync, "ensure_alias", lambda: None)
    monkeypatch.setattr(sync, "_mc", remote.mc)
    monkeypatch.setattr(sync, "_cat_bytes", remote.cat)

    assert push_local(sync, since=0) == []
    manifest = json.loads(sync.sync_state_path.read_text(encoding="utf-8"))
    assert manifest["roots"]["worker"]["state.txt"]["sha256"] == (
        hashlib.sha256(b"same").hexdigest()
    )

    state.write_text("unpushed-edit", encoding="utf-8")
    restarted = _sync(tmp_path)
    monkeypatch.setattr(restarted, "ensure_alias", lambda: None)
    monkeypatch.setattr(restarted, "_mc", remote.mc)
    monkeypatch.setattr(restarted, "_cat_bytes", remote.cat)

    restarted.mirror_all()

    assert state.read_text(encoding="utf-8") == "unpushed-edit"


def test_push_paths_noop_records_baseline_for_later_edit(
    tmp_path: Path, monkeypatch
) -> None:
    """An explicit helper whose remote copy already matches still records."""
    sync = _sync(tmp_path)
    sync.local_dir.mkdir(parents=True)
    state = sync.local_dir / "state.txt"
    state.write_text("same", encoding="utf-8")
    remote = _FakeRemote()
    remote.objects["agents/worker-a/state.txt"] = b"same"

    monkeypatch.setattr(sync, "ensure_alias", lambda: None)
    monkeypatch.setattr(sync, "_mc", remote.mc)
    monkeypatch.setattr(sync, "_cat_bytes", remote.cat)

    assert sync.push_paths([state]) == []
    manifest = json.loads(sync.sync_state_path.read_text(encoding="utf-8"))
    assert manifest["roots"]["worker"]["state.txt"]["sha256"] == (
        hashlib.sha256(b"same").hexdigest()
    )

    state.write_text("unpushed-edit", encoding="utf-8")
    restarted = _sync(tmp_path)
    monkeypatch.setattr(restarted, "ensure_alias", lambda: None)
    monkeypatch.setattr(restarted, "_mc", remote.mc)
    monkeypatch.setattr(restarted, "_cat_bytes", remote.cat)

    restarted.mirror_all()

    assert state.read_text(encoding="utf-8") == "unpushed-edit"


def test_upload_then_local_write_keeps_new_edit_dirty(tmp_path: Path, monkeypatch) -> None:
    """A local write landing while `mc cp` runs must stay dirty.

    The manifest baseline has to be the content that actually reached the
    remote; a re-read at record time would record the unuploaded edit as
    pushed and the next mirror would replace it with the remote copy.
    """
    sync = _sync(tmp_path)
    sync.local_dir.mkdir(parents=True)
    state = sync.local_dir / "state.txt"
    state.write_text("uploaded-snapshot", encoding="utf-8")
    remote = _FakeRemote()

    monkeypatch.setattr(sync, "ensure_alias", lambda: None)
    monkeypatch.setattr(sync, "_cat_bytes", remote.cat)

    def fake_mc(*args, **_kwargs):
        if args and args[0] == "cp":
            remote.objects[args[2]] = Path(args[1]).read_bytes()
            # A concurrent writer lands after the bytes left for the upload
            # but before the manifest entry is recorded.
            Path(args[1]).write_text(
                "new-local-edit-after-upload", encoding="utf-8"
            )
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(sync, "_mc", fake_mc)

    assert sync.push_paths([state]) == ["state.txt"]
    manifest = json.loads(sync.sync_state_path.read_text(encoding="utf-8"))
    assert manifest["roots"]["worker"]["state.txt"]["sha256"] == (
        hashlib.sha256(b"uploaded-snapshot").hexdigest()
    )
    assert sync.sync_status()["unpushed"] == [
        {"root": "worker", "path": "state.txt", "status": "modified"}
    ]

    # Process restart: the remote still only holds the uploaded content.
    restarted = _sync(tmp_path)
    monkeypatch.setattr(restarted, "ensure_alias", lambda: None)
    monkeypatch.setattr(restarted, "_mc", remote.mc)
    monkeypatch.setattr(restarted, "_cat_bytes", remote.cat)

    restarted.mirror_all()

    assert state.read_text(encoding="utf-8") == "new-local-edit-after-upload"


def test_remote_equal_then_local_write_keeps_new_edit_dirty(tmp_path: Path, monkeypatch) -> None:
    """The remote-equal no-op must record the compared bytes, not a re-read.

    A write landing between the remote comparison and the manifest record
    must stay dirty, or the next mirror overwrites it with the (identical)
    remote copy.
    """
    sync = _sync(tmp_path)
    sync.local_dir.mkdir(parents=True)
    state = sync.local_dir / "state.txt"
    state.write_text("uploaded-snapshot", encoding="utf-8")
    remote = _FakeRemote()
    remote.objects["agents/worker-a/state.txt"] = b"uploaded-snapshot"

    monkeypatch.setattr(sync, "ensure_alias", lambda: None)
    monkeypatch.setattr(sync, "_mc", remote.mc)

    def fake_cat_bytes(key):
        data = remote.cat(key)
        if data is not None:
            # A concurrent writer lands after the remote comparison but
            # before the manifest entry is recorded.
            state.write_text("new-local-edit-after-upload", encoding="utf-8")
        return data

    monkeypatch.setattr(sync, "_cat_bytes", fake_cat_bytes)

    assert sync.push_paths([state]) == []
    manifest = json.loads(sync.sync_state_path.read_text(encoding="utf-8"))
    assert manifest["roots"]["worker"]["state.txt"]["sha256"] == (
        hashlib.sha256(b"uploaded-snapshot").hexdigest()
    )
    assert sync.sync_status()["unpushed"] == [
        {"root": "worker", "path": "state.txt", "status": "modified"}
    ]

    restarted = _sync(tmp_path)
    monkeypatch.setattr(restarted, "ensure_alias", lambda: None)
    monkeypatch.setattr(restarted, "_mc", remote.mc)
    monkeypatch.setattr(restarted, "_cat_bytes", remote.cat)

    restarted.mirror_all()

    assert state.read_text(encoding="utf-8") == "new-local-edit-after-upload"


def test_push_directories_records_pre_mirror_snapshot(tmp_path: Path, monkeypatch) -> None:
    """A write landing during `mc mirror` must stay dirty.

    Directory pushes record per-file hashes captured before the mirror
    runs; recording after the mirror would hash the unuploaded edit.
    """
    sync = _sync(tmp_path)
    sync.local_dir.mkdir(parents=True)
    work = sync.local_dir / "data"
    note = work / "notes.txt"
    note.parent.mkdir(parents=True)
    note.write_text("before-mirror", encoding="utf-8")
    remote = _FakeRemote()

    monkeypatch.setattr(sync, "ensure_alias", lambda: None)
    monkeypatch.setattr(sync, "_cat_bytes", remote.cat)

    def fake_mc(*args, **_kwargs):
        if args and args[0] == "mirror":
            # A concurrent writer lands while the mirror runs.
            note.write_text("after-mirror", encoding="utf-8")
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(sync, "_mc", fake_mc)

    assert sync.push_directories([work]) == ["data"]
    manifest = json.loads(sync.sync_state_path.read_text(encoding="utf-8"))
    assert manifest["roots"]["worker"]["data/notes.txt"]["sha256"] == (
        hashlib.sha256(b"before-mirror").hexdigest()
    )
    assert sync.sync_status()["unpushed"] == [
        {"root": "worker", "path": "data/notes.txt", "status": "modified"}
    ]


def test_mirror_all_excludes_unpushed_file_from_mirror(
    tmp_path: Path, monkeypatch
) -> None:
    sync = _sync(tmp_path)
    sync.local_dir.mkdir(parents=True)
    state = sync.local_dir / "state.txt"
    state.write_text("local-new", encoding="utf-8")
    _write_manifest(
        sync,
        {"state.txt": {"sha256": hashlib.sha256(b"old-pushed").hexdigest(),
                       "pushed_at": 1.0}},
    )
    monkeypatch.setattr(sync, "ensure_alias", lambda: None)
    commands = []

    def fake_mc(*args, **_kwargs):
        commands.append(args)
        if args and args[0] == "mirror" and "agents/worker-a/" in args[1]:
            # mc honours --exclude; the fake reproduces that behaviour so a
            # missing exclude would expose the overwrite path.
            if "state.txt" not in args:
                state.write_text("remote-old", encoding="utf-8")
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(sync, "_mc", fake_mc)

    sync.mirror_all()

    assert state.read_text(encoding="utf-8") == "local-new"
    excluded_pairs = {
        (command[index], command[index + 1])
        for command in commands
        for index in range(len(command) - 1)
    }
    assert ("--exclude", "state.txt") in excluded_pairs


def test_mirror_all_aborts_before_destructive_mirror_without_restore_space(
    tmp_path: Path, monkeypatch
) -> None:
    sync = _sync(tmp_path)
    sync.local_dir.mkdir(parents=True)
    state = sync.local_dir / "state.txt"
    original = b"x" * (12 * 1024 * 1024)
    state.write_bytes(original)
    _write_manifest(
        sync,
        {"state.txt": {"sha256": hashlib.sha256(b"old-pushed").hexdigest(),
                       "pushed_at": 1.0}},
    )
    monkeypatch.setattr(sync, "ensure_alias", lambda: None)
    monkeypatch.setattr(
        "qwenpaw_worker.sync.shutil.disk_usage",
        lambda _path: types.SimpleNamespace(free=1024),
    )
    commands = []

    def fake_mc(*args, **_kwargs):
        commands.append(args)
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(sync, "_mc", fake_mc)

    with pytest.raises(RuntimeError, match="refusing destructive mirror"):
        sync.mirror_all()

    assert state.read_bytes() == original
    assert commands == []


def test_partial_mirror_failure_keeps_unpushed_file(
    tmp_path: Path, monkeypatch
) -> None:
    sync = _sync(tmp_path)
    sync.local_dir.mkdir(parents=True)
    state = sync.local_dir / "state.txt"
    state.write_text("local-new", encoding="utf-8")
    _write_manifest(
        sync,
        {"state.txt": {"sha256": hashlib.sha256(b"old-pushed").hexdigest(),
                       "pushed_at": 1.0}},
    )
    monkeypatch.setattr(sync, "ensure_alias", lambda: None)

    def fake_mc(*args, **_kwargs):
        if args and args[0] == "mirror" and "agents/worker-a/" in args[1]:
            assert "state.txt" in args
            raise subprocess.CalledProcessError(
                1, args, output="", stderr="No space left on device"
            )
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(sync, "_mc", fake_mc)

    with pytest.raises(RuntimeError, match="mirror storage failed"):
        sync.mirror_all()

    assert state.read_text(encoding="utf-8") == "local-new"


# ---------------------------------------------------------------------------
# #1391: blocking flush barrier with per-file receipts
# ---------------------------------------------------------------------------


class _FlushFakeRemote:
    """In-memory object store with consistent alias/bucket keying.

    Unlike _FakeRemote (whose cat() is keyed by bare remote prefix), this
    one keys cat() through the same full object path that mc cp/mirror
    use, so a startup mirror after a flush really pulls what the flush
    uploaded.
    """

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    @staticmethod
    def full(key: str) -> str:
        return f"agentteams/agentteams-storage/{key}"

    def mc(self, *args, **_kwargs):
        if args and args[0] == "cp":
            self.objects[args[2]] = Path(args[1]).read_bytes()
        elif args and args[0] == "mirror":
            prefix, local = args[1], Path(args[2])
            for key, data in list(self.objects.items()):
                if key.startswith(prefix):
                    target = local / key[len(prefix):]
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(data)
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    def cat(self, key: str, timeout: float | None = None):
        # #1500: stands in for _cat_bytes, which now forwards a per-call
        # timeout — the signature must accept it.
        return self.objects.get(self.full(key))


@pytest.mark.parametrize("shutdown", [False, True], ids=["background", "shutdown"])
def test_worker_sync_preserves_published_skill_package(tmp_path: Path, monkeypatch, shutdown: bool) -> None:
    sync = _sync(tmp_path)
    remote = _FlushFakeRemote()
    monkeypatch.setattr(sync, "ensure_alias", lambda: None)
    monkeypatch.setattr(sync, "_mc", remote.mc)
    monkeypatch.setattr(sync, "_cat_bytes", remote.cat)

    source = "skills/release/"
    native = ".qwenpaw/workspaces/default/skills/release/notes.md"
    for rel in (source + "guide.md", source + "old.md", native):
        path = sync.local_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"local")
    prefix = remote.full(sync.remote_prefix + "/")
    remote.objects[prefix + source + "guide.md"] = b"newer"
    remote.objects[prefix + source + "new.md"] = b"added"

    if shutdown:
        assert sync.flush()["ok"]
    else:
        push_local(sync)

    assert remote.objects == {
        prefix + source + "guide.md": b"newer",
        prefix + source + "new.md": b"added",
        prefix + native: b"local",
    }


def test_flush_returns_per_file_receipts(tmp_path: Path, monkeypatch) -> None:
    sync = _sync(tmp_path)
    sync.local_dir.mkdir(parents=True)
    (sync.local_dir / "b.md").write_text("bee", encoding="utf-8")
    (sync.local_dir / "a.md").write_text("ay", encoding="utf-8")
    remote = _FlushFakeRemote()

    monkeypatch.setattr(sync, "ensure_alias", lambda: None)
    monkeypatch.setattr(sync, "_mc", remote.mc)
    monkeypatch.setattr(sync, "_cat_bytes", remote.cat)

    result = sync.flush()

    assert result["ok"] is True
    assert result["uploaded"] == ["a.md", "b.md"]
    assert result["skipped"] == []
    assert result["errors"] == []
    assert result["pending"] == 0
    assert result["lastPushAt"].endswith("Z")
    assert result["durationMs"] >= 0
    assert remote.objects[_FlushFakeRemote.full("agents/worker-a/a.md")] == b"ay"
    assert remote.objects[_FlushFakeRemote.full("agents/worker-a/b.md")] == b"bee"
    manifest = json.loads(sync.sync_state_path.read_text(encoding="utf-8"))
    assert manifest["roots"]["worker"]["a.md"]["sha256"] == (
        hashlib.sha256(b"ay").hexdigest()
    )


def test_flush_write_restart_readback_survives_startup_pull(
    tmp_path: Path, monkeypatch
) -> None:
    """Write -> flush -> restart: the startup mirror must not clobber work."""
    sync = _sync(tmp_path)
    sync.local_dir.mkdir(parents=True)
    state = sync.local_dir / "state.txt"
    state.write_text("stale-remote", encoding="utf-8")
    remote = _FlushFakeRemote()
    remote.objects[_FlushFakeRemote.full("agents/worker-a/state.txt")] = (
        b"stale-remote"
    )

    monkeypatch.setattr(sync, "ensure_alias", lambda: None)
    monkeypatch.setattr(sync, "_mc", remote.mc)
    monkeypatch.setattr(sync, "_cat_bytes", remote.cat)

    state.write_text("fresh-local", encoding="utf-8")
    result = sync.flush()
    assert result["ok"] is True
    assert result["uploaded"] == ["state.txt"]

    # Simulate a restart: a brand-new instance over the same dirs pulls
    # from the remote at startup.
    restarted = _sync(tmp_path)
    monkeypatch.setattr(restarted, "ensure_alias", lambda: None)
    monkeypatch.setattr(restarted, "_mc", remote.mc)
    monkeypatch.setattr(restarted, "_cat_bytes", remote.cat)

    restarted.mirror_all()

    assert state.read_text(encoding="utf-8") == "fresh-local"


def test_flush_without_pending_changes_is_empty(tmp_path: Path, monkeypatch) -> None:
    sync = _sync(tmp_path)
    sync.local_dir.mkdir(parents=True)
    remote = _FlushFakeRemote()

    monkeypatch.setattr(sync, "ensure_alias", lambda: None)
    monkeypatch.setattr(sync, "_mc", remote.mc)
    monkeypatch.setattr(sync, "_cat_bytes", remote.cat)

    result = sync.flush()

    assert result["ok"] is True
    assert result["uploaded"] == []
    assert result["skipped"] == []
    assert result["errors"] == []
    assert result["pending"] == 0
    assert result["lastPushAt"].endswith("Z")


def test_flush_single_file_failure_keeps_other_uploads(
    tmp_path: Path, monkeypatch
) -> None:
    sync = _sync(tmp_path)
    sync.local_dir.mkdir(parents=True)
    (sync.local_dir / "good.md").write_text("good", encoding="utf-8")
    (sync.local_dir / "bad.md").write_text("bad", encoding="utf-8")
    remote = _FlushFakeRemote()

    monkeypatch.setattr(sync, "ensure_alias", lambda: None)
    monkeypatch.setattr(sync, "_cat_bytes", remote.cat)

    def fake_mc(*args, **_kwargs):
        if args and args[0] == "cp" and args[2].endswith("/bad.md"):
            raise subprocess.CalledProcessError(1, args, stderr="boom: upload failed")
        return remote.mc(*args)

    monkeypatch.setattr(sync, "_mc", fake_mc)

    result = sync.flush()

    assert result["ok"] is False
    assert result["uploaded"] == ["good.md"]
    assert result["errors"] == [{"path": "bad.md", "error": "boom: upload failed"}]
    assert result["pending"] == 1
    assert remote.objects[_FlushFakeRemote.full("agents/worker-a/good.md")] == b"good"
    assert _FlushFakeRemote.full("agents/worker-a/bad.md") not in remote.objects


def test_flush_is_idempotent(tmp_path: Path, monkeypatch) -> None:
    sync = _sync(tmp_path)
    sync.local_dir.mkdir(parents=True)
    (sync.local_dir / "a.md").write_text("one", encoding="utf-8")
    remote = _FlushFakeRemote()

    monkeypatch.setattr(sync, "ensure_alias", lambda: None)
    monkeypatch.setattr(sync, "_mc", remote.mc)
    monkeypatch.setattr(sync, "_cat_bytes", remote.cat)

    first = sync.flush()
    second = sync.flush()

    assert first["uploaded"] == ["a.md"]
    assert second["ok"] is True
    assert second["uploaded"] == []
    assert second["skipped"] == ["unchanged:a.md"]
    assert second["pending"] == 0


# ---------------------------------------------------------------------------
# #1500: flush failure semantics + bounded shutdown upload
# ---------------------------------------------------------------------------


def test_flush_conflict_reports_failure(tmp_path: Path, monkeypatch) -> None:
    """#1500: a conflict (both sides changed) must not report ok:true."""
    sync = _sync(tmp_path)
    sync.local_dir.mkdir(parents=True)
    state = sync.local_dir / "state.txt"
    state.write_text("v1", encoding="utf-8")
    remote = _FlushFakeRemote()

    monkeypatch.setattr(sync, "ensure_alias", lambda: None)
    monkeypatch.setattr(sync, "_mc", remote.mc)
    monkeypatch.setattr(sync, "_cat_bytes", remote.cat)

    # Baseline: v1 is pushed once and recorded in the manifest.
    baseline = sync.flush()
    assert baseline["ok"] is True
    assert baseline["uploaded"] == ["state.txt"]

    # Local and remote both change since the baseline.
    state.write_text("v2-local", encoding="utf-8")
    remote.objects[_FlushFakeRemote.full("agents/worker-a/state.txt")] = (
        b"v2-remote"
    )
    cp_commands: list = []

    def recording_mc(*args, **_kwargs):
        if args and args[0] == "cp":
            cp_commands.append(args)
        return remote.mc(*args)

    monkeypatch.setattr(sync, "_mc", recording_mc)

    result = sync.flush()

    assert result["ok"] is False
    assert "conflict:state.txt" in result["skipped"]
    assert result["pending"] == 1
    assert result["conflicts"] == 1
    assert result["complete"] is False
    assert result["uploaded"] == []
    # The conflict was detected, not uploaded: the remote copy is kept.
    assert cp_commands == []
    assert remote.objects[_FlushFakeRemote.full("agents/worker-a/state.txt")] == (
        b"v2-remote"
    )


def test_flush_stalled_storage_call_is_bounded(tmp_path: Path, monkeypatch) -> None:
    """#1500: a stalled storage call must not outrun the flush deadline."""
    sync = _sync(tmp_path)
    sync.local_dir.mkdir(parents=True)
    (sync.local_dir / "a.md").write_text("ay", encoding="utf-8")

    monkeypatch.setattr(sync, "ensure_alias", lambda **_kwargs: None)

    def stalled_mc(*args, **kwargs):
        timeout = kwargs.get("timeout")
        if timeout is not None:
            time.sleep(timeout)
            raise subprocess.TimeoutExpired(cmd=list(args), timeout=timeout)
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(sync, "_mc", stalled_mc)

    start = time.monotonic()
    result = sync.flush(1.0)
    elapsed = time.monotonic() - start

    assert elapsed < 2.0
    assert result["ok"] is False
    assert result["timedOut"] is True
    assert result["complete"] is False
    assert any("timed out" in item["error"] for item in result["errors"])


def test_flush_lock_timeout_reports_failure(tmp_path: Path, monkeypatch) -> None:
    """#1500: losing the lock race is a failure with a bounded estimate, not success."""
    sync = _sync(tmp_path)
    sync.local_dir.mkdir(parents=True)
    (sync.local_dir / "a.md").write_text("ay", encoding="utf-8")
    monkeypatch.setattr(sync, "ensure_alias", lambda **_kwargs: None)

    sync._push_lock.acquire()
    try:
        start = time.monotonic()
        result = sync.flush(0.1)
        elapsed = time.monotonic() - start
    finally:
        sync._push_lock.release()

    assert elapsed < 1.0
    assert result["ok"] is False
    assert result["timedOut"] is True
    assert result["complete"] is False
    assert result["conflicts"] == 0
    assert any("waiting for the background push lock" in e["error"] for e in result["errors"])


def test_flush_success_reports_complete(tmp_path: Path, monkeypatch) -> None:
    """#1500: a clean flush reports complete alongside ok."""
    sync = _sync(tmp_path)
    sync.local_dir.mkdir(parents=True)
    (sync.local_dir / "a.md").write_text("ay", encoding="utf-8")
    remote = _FlushFakeRemote()

    monkeypatch.setattr(sync, "ensure_alias", lambda: None)
    monkeypatch.setattr(sync, "_mc", remote.mc)
    monkeypatch.setattr(sync, "_cat_bytes", remote.cat)

    result = sync.flush()

    assert result["ok"] is True
    assert result["timedOut"] is False
    assert result["conflicts"] == 0
    assert result["complete"] is True
    assert result["uploaded"] == ["a.md"]


class _FakeMonotonic:
    """Deterministic stand-in for time.monotonic.

    The flush deadline arithmetic is driven by the test advancing the
    clock explicitly, so the regression does not depend on real sleeps
    or CI scheduling jitter.
    """

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def monotonic(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _latency_mc(objects: dict, clock: _FakeMonotonic, per_command: float):
    """Fake mc that spends ``per_command`` seconds of flush budget on
    every call, so cumulative latency is injectable and deterministic.

    Stands in for the external mc executable: cp stores the object,
    cat only finds objects that were already stored.
    """

    def latency_mc(*args, **_kwargs):
        clock.advance(per_command)
        if args and args[0] == "cp":
            objects[args[2]] = Path(args[1]).read_bytes()
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
        if args and args[0] == "cat":
            data = objects.get(args[1])
            if data is None:
                return subprocess.CompletedProcess(args, 1, stdout=b"", stderr="")
            return subprocess.CompletedProcess(args, 0, stdout=data, stderr=b"")
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    return latency_mc


def _patch_sync_clock(monkeypatch, clock: _FakeMonotonic) -> None:
    """Point qwenpaw_worker.sync's time module at the fake clock.

    Only sync's own ``time`` binding is replaced (every other attribute
    still forwards to the real time module), so the rest of the process
    keeps the real monotonic clock.
    """
    fake = types.SimpleNamespace(
        monotonic=clock.monotonic,
        time=time.time,
        strftime=time.strftime,
        gmtime=time.gmtime,
    )
    monkeypatch.setattr("qwenpaw_worker.sync.time", fake)


def test_flush_cumulative_latency_reports_incomplete(
    tmp_path: Path, monkeypatch
) -> None:
    """#1500: several commands, each finishing inside its own (stale)
    timeout, can still push the flush total past the deadline.

    Budget 1.2s, three storage commands of 0.8s each: the read-back cat
    starts after the budget is exhausted, so the flush must report
    incomplete — not ok:true / complete:true / timedOut:false.
    """
    sync = _sync(tmp_path)
    sync.local_dir.mkdir(parents=True)
    (sync.local_dir / "a.md").write_text("ay", encoding="utf-8")

    clock = _FakeMonotonic()
    _patch_sync_clock(monkeypatch, clock)
    monkeypatch.setattr(sync, "ensure_alias", lambda **_kwargs: None)
    objects: dict = {}
    monkeypatch.setattr(sync, "_mc", _latency_mc(objects, clock, 0.8))

    result = sync.flush(1.2)

    assert result["ok"] is False
    assert result["complete"] is False
    assert result["timedOut"] is True
    # The cp really did land past the deadline — the receipts must still
    # say nothing was completed, with the file left pending.
    assert result["durationMs"] >= 1200
    assert result["uploaded"] == []
    assert result["pending"] == 1
    assert any(
        item["path"] == "a.md" and "deadline exhausted" in item["error"]
        for item in result["errors"]
    )


def test_flush_per_command_budget_completes_within_deadline(
    tmp_path: Path, monkeypatch
) -> None:
    """#1500: commands that fit the shared budget per call complete as
    before — the per-command re-read must not break a clean flush."""
    sync = _sync(tmp_path)
    sync.local_dir.mkdir(parents=True)
    (sync.local_dir / "a.md").write_text("ay", encoding="utf-8")

    clock = _FakeMonotonic()
    _patch_sync_clock(monkeypatch, clock)
    monkeypatch.setattr(sync, "ensure_alias", lambda **_kwargs: None)
    objects: dict = {}
    monkeypatch.setattr(sync, "_mc", _latency_mc(objects, clock, 0.3))

    result = sync.flush(1.2)

    assert result["ok"] is True
    assert result["complete"] is True
    assert result["timedOut"] is False
    assert result["errors"] == []
    assert result["pending"] == 0
    assert result["uploaded"] == ["a.md"]
    # The read-back verified the upload; the manifest holds the hash.
    manifest = json.loads(sync.sync_state_path.read_text(encoding="utf-8"))
    assert manifest["roots"]["worker"]["a.md"]["sha256"] == (
        hashlib.sha256(b"ay").hexdigest()
    )


# ---------------------------------------------------------------------------
# #1391: push_directories shares the push lock
# ---------------------------------------------------------------------------


def test_push_directories_waits_for_the_push_lock(tmp_path: Path, monkeypatch) -> None:
    """push_directories must block on _push_lock, like flush and push_local."""
    sync = _sync(tmp_path)
    sync.local_dir.mkdir(parents=True)
    work = sync.local_dir / "data"
    note = work / "notes.txt"
    note.parent.mkdir(parents=True)
    note.write_text("before-mirror", encoding="utf-8")

    started = threading.Event()  # the locked method was actually entered
    done = threading.Event()  # the locked method returned normally
    real_locked = sync._push_directories_locked

    def observe_locked(directories):
        started.set()
        try:
            return real_locked(directories)
        finally:
            done.set()

    monkeypatch.setattr(sync, "ensure_alias", lambda: None)
    monkeypatch.setattr(
        sync, "_mc",
        lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout="", stderr=""),
    )
    monkeypatch.setattr(sync, "_push_directories_locked", observe_locked)

    worker_errors = []

    def worker() -> None:
        try:
            assert sync.push_directories([work]) == ["data"]
        except BaseException as exc:
            worker_errors.append(exc)

    sync._push_lock.acquire()
    try:
        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        assert started.wait(0.2) is False, (
            "push_directories entered the locked method while the main "
            "thread still held the push lock: it is not waiting on "
            "_push_lock"
        )
        sync._push_lock.release()
        assert started.wait(2.0), (
            "push_directories never entered the locked method after the "
            "push lock was released: deadlock or lost lock handoff"
        )
        assert done.wait(2.0), (
            "push_directories entered the locked method but never "
            "returned: deadlock inside the push"
        )
    finally:
        if sync._push_lock.locked():
            sync._push_lock.release()
    thread.join(2.0)
    assert not thread.is_alive(), "push_directories worker thread did not exit"
    assert worker_errors == [], (
        f"push_directories raised in the worker thread: {worker_errors!r}"
    )


def test_background_retries_only_failed_paths_without_new_edits(tmp_path, monkeypatch):
    sync = _sync(tmp_path)
    sync.local_dir.mkdir(parents=True)
    for name in ('ok.txt', 'retry.txt'):
        (sync.local_dir / name).write_text(name)
    attempts = []
    monkeypatch.setattr(sync, 'ensure_alias', lambda: None)
    monkeypatch.setattr(sync, '_workspace_prompt_enabled', lambda: False)
    monkeypatch.setattr(sync, '_cat_bytes', lambda key: None)

    def upload(path, *args):
        attempts.append(path.name)
        if path.name == 'retry.txt' and attempts.count(path.name) < 3:
            raise OSError('temporary storage failure')

    monkeypatch.setattr(sync, '_upload_file', upload)
    cutoff = time.time() + 10
    assert push_local(sync) == ['ok.txt']
    assert push_local(sync, cutoff) == []
    assert push_local(sync, cutoff) == ['retry.txt']
    assert push_local(sync, cutoff) == []
    assert attempts.count('ok.txt') == 1
    assert attempts.count('retry.txt') == 3


@pytest.mark.parametrize("conflict", [False, True])
def test_audit_wal_upload_verifies_remote_before_recording(tmp_path, monkeypatch, conflict):
    sync = _sync(tmp_path)
    rel = ".qwenpaw/governance/audit.db-wal"
    wal = sync.local_dir / rel
    wal.parent.mkdir(parents=True)
    wal.write_bytes(b"committed")
    remote = b"old"
    reads = []
    monkeypatch.setattr(sync, "ensure_alias", lambda: None)
    monkeypatch.setattr(sync, "_workspace_prompt_enabled", lambda: False)

    def mc(op, *args, **kwargs):
        nonlocal remote
        if op == "stat":
            info = {"status": "success", "type": "file", "size": len(remote),
                    "etag": hashlib.md5(remote, usedforsecurity=False).hexdigest()}
            return subprocess.CompletedProcess(args, 0, stdout=json.dumps(info))
        if op == "cat":
            reads.append(len(remote))
            return subprocess.CompletedProcess(args, 0, stdout=remote)
        assert op == "cp"
        remote = b"concurrent" if conflict else Path(args[0]).read_bytes()
        wal.write_bytes(b"newer local write")

    monkeypatch.setattr(sync, "_mc", mc)
    assert push_local(sync) == [rel]
    assert reads == ([len(remote)] if conflict else [])
    manifest = sync._load_sync_state()["roots"]["worker"][rel]
    assert manifest["sha256"] == hashlib.sha256(remote).hexdigest()


@pytest.mark.parametrize("etag", ["opaque", "a" * 32 + "-2"])
def test_multipart_or_opaque_metadata_falls_back_to_exact_bytes(tmp_path, monkeypatch, etag):
    sync = _sync(tmp_path)
    wal = sync.local_dir / ".qwenpaw/governance/audit.db-wal"
    wal.parent.mkdir(parents=True)
    wal.write_bytes(b"unchanged")
    calls = []
    monkeypatch.setattr(sync, "ensure_alias", lambda: None)
    monkeypatch.setattr(sync, "_workspace_prompt_enabled", lambda: False)

    def mc(op, *args, **kwargs):
        calls.append(op)
        info = {"status": "success", "type": "file", "size": 9, "etag": etag}
        return subprocess.CompletedProcess(args, 0, stdout=json.dumps(info) if op == "stat" else b"unchanged")

    monkeypatch.setattr(sync, "_mc", mc)
    assert push_local(sync) == []
    assert calls == ["stat", "cat"]


def test_skill_versions_include_nested_files_and_same_length_edits(tmp_path, monkeypatch):
    sync = _sync(tmp_path)
    monkeypatch.setattr(sync, 'ensure_alias', lambda: None)
    keys = {"demo/SKILL.md": "head", "demo/scripts/a.py": "v1", "other/SKILL.md": "other"}

    def listing(*args, **kwargs):
        assert args[0] == 'ls' and '--recursive' in args and '--json' in args
        return subprocess.CompletedProcess(args, 0, stdout='\n'.join(
            json.dumps(dict(key=k, type='file', status='success', etag=v, size=2, lastModified='t'))
            for k, v in keys.items()))

    monkeypatch.setattr(sync, '_mc', listing)
    before = sync.skill_versions()
    keys["demo/scripts/a.py"] = "v2"
    after = sync.skill_versions()
    assert before["demo"] != after["demo"]
    assert before["other"] == after["other"]
    del keys["demo/scripts/a.py"]
    assert sync.skill_versions()["demo"] != after["demo"]


def test_redact_secret_json_blanks_runtime_tokens_and_keeps_model_config() -> None:
    raw = json.dumps({
        "channels": {
            "agentteams_matrix": {
                "access_token": "matrix-secret",
                "password": "matrix-password",
                "user_id": "@worker:test",
            },
            "dingtalk": {
                "card_template_key": "template-key",
                "client_secret": "ding-secret",
                "client_id": "client-id",
            },
            "telegram": {"bot_token": "telegram-secret"},
        },
        "running": {
            "reme_light_memory_config": {
                "embedding_model_config": {"api_key": "embedding-secret"},
                "reranker_config": {"api_key": "reranker-secret"},
            },
        },
        "agents": {
            "llm_routing": {
                "enabled": True,
                "local": {"provider_id": "agentteams-gateway", "model": "qwen3.6-27b-fp8"},
                "cloud": {"provider_id": "openrouter", "model": "some/model"},
            },
        },
        "mcp": {
            "clients": {
                "anysearch": {
                    "headers": {
                        "Authorization": "Bearer ${ANYSEARCH_API_KEY}",
                    },
                },
            },
        },
    }).encode("utf-8")

    redacted = json.loads(_redact_secret_json_bytes(raw))

    matrix = redacted["channels"]["agentteams_matrix"]
    assert matrix["access_token"] == ""
    assert matrix["password"] == ""
    assert matrix["user_id"] == "@worker:test"
    assert redacted["channels"]["dingtalk"]["card_template_key"] == "template-key"
    assert redacted["channels"]["dingtalk"]["client_secret"] == ""
    assert redacted["channels"]["telegram"]["bot_token"] == ""
    # Model/provider configuration survives a recreate: credential-shaped
    # fields under model config containers are not blanked.
    assert (
        redacted["running"]["reme_light_memory_config"]["embedding_model_config"]["api_key"]
        == "embedding-secret"
    )
    assert (
        redacted["running"]["reme_light_memory_config"]["reranker_config"]["api_key"]
        == "reranker-secret"
    )
    assert redacted["agents"]["llm_routing"]["local"] == {
        "provider_id": "agentteams-gateway",
        "model": "qwen3.6-27b-fp8",
    }
    assert (
        redacted["mcp"]["clients"]["anysearch"]["headers"]["Authorization"]
        == "Bearer ${ANYSEARCH_API_KEY}"
    )
    with pytest.raises(ValueError):
        _redact_secret_json_bytes(b"{not json")


def test_secret_json_path_detection() -> None:
    assert _is_secret_json_path(Path(".qwenpaw/config.json"))
    assert _is_secret_json_path(Path(".qwenpaw/workspaces/default/agent.json"))
    assert _is_secret_json_path(Path(".qwenpaw/workspaces/QwenPaw_QA_Agent_0.2/agent.json"))
    assert not _is_secret_json_path(Path(".qwenpaw/workspaces/default/chats.json"))
    assert not _is_secret_json_path(Path("SOUL.md"))


def test_model_config_secret_paths_sync_but_runtime_state_stays_local() -> None:
    # Model/provider config + MCP credentials must survive a recreate.
    for rel in (
        ".qwenpaw.secret/.master_key",
        ".qwenpaw.secret/providers/active_model.json",
        ".qwenpaw.secret/providers/custom/agentteams-gateway.json",
        ".qwenpaw/workspaces/default/credentials.yaml",
        ".qwenpaw/workspaces/other/credentials.yaml",
        ".qwenpaw/config.json",
        ".qwenpaw/workspaces/default/agent.json",
    ):
        assert not _is_local_only_path(Path(rel)), rel
    # Runtime-regenerated auth/alias state never goes to object storage.
    for rel in (
        ".qwenpaw/matrix_auth_state.json",
        ".qwenpaw/matrix_sync_token",
        ".mc/config.json",
        ".mc.bin/config.json",
        "credentials/token",
    ):
        assert _is_local_only_path(Path(rel)), rel


def test_push_local_syncs_model_secrets_and_skips_runtime_only_paths(
    tmp_path: Path, monkeypatch,
) -> None:
    secret_dir = tmp_path / "agents" / "worker-a" / ".qwenpaw.secret"
    monkeypatch.setenv("QWENPAW_SECRET_DIR", str(secret_dir))
    sync = _sync(tmp_path)
    agent = {
        "channels": {
            "agentteams_matrix": {"access_token": "matrix-secret", "user_id": "@worker:test"},
            "dingtalk": {"card_template_key": "template-key", "client_secret": "ding-secret"},
            "telegram": {"bot_token": "telegram-secret"},
        },
        "running": {
            "reme_light_memory_config": {
                "embedding_model_config": {"api_key": "embedding-secret"},
            },
        },
    }
    config = {
        "channels": {
            "dingtalk": {"card_template_key": "template-key", "client_secret": "ding-secret"},
            "telegram": {"bot_token": "telegram-secret"},
        },
    }
    files = {
        "SOUL.md": "soul",
        ".qwenpaw/workspaces/default/agent.json": json.dumps(agent),
        ".qwenpaw/config.json": json.dumps(config),
        ".qwenpaw/workspaces/default/chats.json": '{"chat": 1}',
        ".qwenpaw/workspaces/default/credentials.yaml": "encrypted-secrets",
        ".qwenpaw/matrix_auth_state.json": '{"access_token": "auth"}',
        ".qwenpaw/matrix_sync_token": "42",
        ".qwenpaw.secret/.master_key": "k" * 64,
        ".qwenpaw.secret/providers/custom/agentteams-gateway.json": "{}",
        ".mc.bin/config.json": '{"aliases": {"agentteams": {"secretKey": "s3-secret"}}}',
        ".mc/config.json": '{"aliases": {"agentteams": {"secretKey": "old"}}}',
    }
    for rel, content in files.items():
        path = sync.local_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    uploads: dict[str, bytes] = {}
    monkeypatch.setattr(sync, "ensure_alias", lambda: None)
    monkeypatch.setattr(sync, "_workspace_prompt_enabled", lambda: False)
    monkeypatch.setattr(sync, "_cat_bytes", lambda _key, **_kwargs: None)

    def fake_mc(*args, **_kwargs):
        if args[0] == "cp":
            uploads[args[2]] = Path(args[1]).read_bytes()
        return subprocess.CompletedProcess(args, 0, stdout=b"", stderr=b"")

    monkeypatch.setattr(sync, "_mc", fake_mc)

    pushed = push_local(sync, since=0)

    expected = {
        "SOUL.md",
        ".qwenpaw/workspaces/default/agent.json",
        ".qwenpaw/config.json",
        ".qwenpaw/workspaces/default/chats.json",
        ".qwenpaw/workspaces/default/credentials.yaml",
        ".qwenpaw.secret/.master_key",
        ".qwenpaw.secret/providers/custom/agentteams-gateway.json",
    }
    assert set(pushed) == expected
    prefix = "agentteams/agentteams-storage/agents/worker-a/"
    assert set(uploads) == {prefix + path for path in expected}
    for key in uploads:
        assert "matrix_auth_state" not in key
        assert "matrix_sync_token" not in key
        assert ".mc.bin" not in key
        assert ".mc/" not in key
    uploaded_agent = json.loads(uploads[prefix + ".qwenpaw/workspaces/default/agent.json"])
    assert uploaded_agent["channels"]["agentteams_matrix"]["access_token"] == ""
    assert uploaded_agent["channels"]["agentteams_matrix"]["user_id"] == "@worker:test"
    assert uploaded_agent["channels"]["dingtalk"]["card_template_key"] == "template-key"
    assert uploaded_agent["channels"]["dingtalk"]["client_secret"] == ""
    assert uploaded_agent["channels"]["telegram"]["bot_token"] == ""
    assert uploaded_agent["running"]["reme_light_memory_config"]["embedding_model_config"]["api_key"] == "embedding-secret"
    uploaded_config = json.loads(uploads[prefix + ".qwenpaw/config.json"])
    assert uploaded_config["channels"]["dingtalk"]["card_template_key"] == "template-key"
    assert uploaded_config["channels"]["dingtalk"]["client_secret"] == ""
    assert uploaded_config["channels"]["telegram"]["bot_token"] == ""
    # Secrets needed for model config are uploaded byte-for-byte (the provider
    # record holds an ENC:-encrypted key; the master key travels with it).
    assert uploads[prefix + ".qwenpaw.secret/.master_key"] == ("k" * 64).encode()
    assert uploads[prefix + ".qwenpaw.secret/providers/custom/agentteams-gateway.json"] == b"{}"
    assert uploads[prefix + ".qwenpaw/workspaces/default/credentials.yaml"] == b"encrypted-secrets"


def test_push_paths_syncs_model_secrets_and_redacts_secret_json(
    tmp_path: Path, monkeypatch,
) -> None:
    sync = _sync(tmp_path)
    workspace = sync.local_dir / ".qwenpaw" / "workspaces" / "default"
    workspace.mkdir(parents=True)
    agent = workspace / "agent.json"
    agent.write_text(json.dumps({
        "channels": {
            "agentteams_matrix": {"access_token": "matrix-secret"},
            "dingtalk": {"card_template_key": "template-key"},
        },
    }), encoding="utf-8")
    soul = sync.local_dir / "SOUL.md"
    soul.write_text("soul", encoding="utf-8")
    secret = sync.local_dir / ".qwenpaw.secret" / ".master_key"
    secret.parent.mkdir(parents=True)
    secret.write_text("k" * 64, encoding="utf-8")
    credentials = workspace / "credentials.yaml"
    credentials.write_text("encrypted", encoding="utf-8")
    uploads: dict[str, bytes] = {}
    commands = []
    monkeypatch.setattr(sync, "ensure_alias", lambda: None)
    monkeypatch.setattr(sync, "_workspace_prompt_enabled", lambda: False)
    monkeypatch.setattr(sync, "_cat_bytes", lambda _key, **_kwargs: None)

    def fake_mc(*args, **_kwargs):
        commands.append(args)
        if args[0] == "cp":
            uploads[args[2]] = Path(args[1]).read_bytes()
        return subprocess.CompletedProcess(args, 0, stdout=b"", stderr=b"")

    monkeypatch.setattr(sync, "_mc", fake_mc)

    assert sync.push_paths([soul, agent, secret, credentials]) == [
        "SOUL.md",
        ".qwenpaw/workspaces/default/agent.json",
        ".qwenpaw.secret/.master_key",
        ".qwenpaw/workspaces/default/credentials.yaml",
    ]
    prefix = "agentteams/agentteams-storage/agents/worker-a/"
    assert set(uploads) == {
        prefix + "SOUL.md",
        prefix + ".qwenpaw/workspaces/default/agent.json",
        prefix + ".qwenpaw.secret/.master_key",
        prefix + ".qwenpaw/workspaces/default/credentials.yaml",
    }
    uploaded = json.loads(uploads[prefix + ".qwenpaw/workspaces/default/agent.json"])
    assert uploaded["channels"]["agentteams_matrix"]["access_token"] == ""
    assert uploaded["channels"]["dingtalk"]["card_template_key"] == "template-key"


def test_push_paths_refuses_unparseable_secret_json(tmp_path: Path, monkeypatch) -> None:
    sync = _sync(tmp_path)
    agent = sync.local_dir / ".qwenpaw" / "workspaces" / "default" / "agent.json"
    agent.parent.mkdir(parents=True)
    agent.write_text("{broken", encoding="utf-8")
    uploads = []
    monkeypatch.setattr(sync, "ensure_alias", lambda: None)
    monkeypatch.setattr(sync, "_workspace_prompt_enabled", lambda: False)

    def fake_mc(*args, **_kwargs):
        uploads.append(args)
        return subprocess.CompletedProcess(args, 0, stdout=b"", stderr=b"")

    monkeypatch.setattr(sync, "_mc", fake_mc)

    with pytest.raises(ValueError):
        sync.push_paths([agent])
    assert uploads == []


def test_push_directories_mirrors_model_secrets_and_redacts_secret_json(
    tmp_path: Path, monkeypatch,
) -> None:
    sync = _sync(tmp_path)
    work = sync.local_dir / ".qwenpaw"
    workspace = work / "workspaces" / "default"
    workspace.mkdir(parents=True)
    (workspace / "agent.json").write_text(json.dumps({
        "channels": {"agentteams_matrix": {"access_token": "matrix-secret"}},
    }), encoding="utf-8")
    (workspace / "credentials.yaml").write_text("encrypted", encoding="utf-8")
    (work / "matrix_auth_state.json").write_text('{"access_token": "auth"}', encoding="utf-8")
    (workspace / "chats.json").write_text('{"chat": 1}', encoding="utf-8")
    commands = []
    uploads: dict[str, bytes] = {}
    monkeypatch.setattr(sync, "ensure_alias", lambda: None)
    monkeypatch.setattr(sync, "_workspace_prompt_enabled", lambda: False)
    monkeypatch.setattr(sync, "_cat_bytes", lambda _key, **_kwargs: None)

    def fake_mc(*args, **_kwargs):
        commands.append(args)
        if args[0] == "cp":
            uploads[args[2]] = Path(args[1]).read_bytes()
        return subprocess.CompletedProcess(args, 0, stdout=b"", stderr=b"")

    monkeypatch.setattr(sync, "_mc", fake_mc)

    assert sync.push_directories([work]) == [".qwenpaw"]
    mirror = next(command for command in commands if command[0] == "mirror")
    excludes = [
        mirror[index + 1]
        for index, arg in enumerate(mirror)
        if arg == "--exclude"
    ]
    assert "workspaces/default/agent.json" in excludes
    # credentials.yaml is now model/MCP state that must survive a recreate.
    assert "workspaces/default/credentials.yaml" not in excludes
    assert "matrix_auth_state.json" in excludes
    assert "workspaces/default/chats.json" not in excludes
    prefix = "agentteams/agentteams-storage/agents/worker-a/"
    assert set(uploads) == {prefix + ".qwenpaw/workspaces/default/agent.json"}
    uploaded = json.loads(uploads[prefix + ".qwenpaw/workspaces/default/agent.json"])
    assert uploaded["channels"]["agentteams_matrix"]["access_token"] == ""


def test_flush_syncs_model_secrets_and_redacts_secret_json(
    tmp_path: Path, monkeypatch,
) -> None:
    sync = _sync(tmp_path)
    workspace = sync.local_dir / ".qwenpaw" / "workspaces" / "default"
    workspace.mkdir(parents=True)
    (workspace / "agent.json").write_text(json.dumps({
        "channels": {"agentteams_matrix": {"access_token": "matrix-secret"}},
    }), encoding="utf-8")
    secret = sync.local_dir / ".qwenpaw.secret" / ".master_key"
    secret.parent.mkdir(parents=True)
    secret.write_text("k" * 64, encoding="utf-8")
    uploads: dict[str, bytes] = {}
    monkeypatch.setattr(sync, "ensure_alias", lambda: None)
    monkeypatch.setattr(sync, "_workspace_prompt_enabled", lambda: False)
    monkeypatch.setattr(sync, "_cat_bytes", lambda _key, **_kwargs: None)

    def fake_mc(*args, **_kwargs):
        if args[0] == "cp":
            uploads[args[2]] = Path(args[1]).read_bytes()
        return subprocess.CompletedProcess(args, 0, stdout=b"", stderr=b"")

    monkeypatch.setattr(sync, "_mc", fake_mc)

    result = sync.flush()

    assert result["ok"] is True
    assert result["uploaded"] == [
        ".qwenpaw.secret/.master_key",
        ".qwenpaw/workspaces/default/agent.json",
    ]
    prefix = "agentteams/agentteams-storage/agents/worker-a/"
    assert set(uploads) == {
        prefix + ".qwenpaw/workspaces/default/agent.json",
        prefix + ".qwenpaw.secret/.master_key",
    }
    uploaded = json.loads(uploads[prefix + ".qwenpaw/workspaces/default/agent.json"])
    assert uploaded["channels"]["agentteams_matrix"]["access_token"] == ""
    assert uploads[prefix + ".qwenpaw.secret/.master_key"] == ("k" * 64).encode()


def test_configured_secret_dir_is_synced(tmp_path: Path, monkeypatch) -> None:
    secret_dir = tmp_path / "agents" / "worker-a" / "qwenpaw-secret"
    monkeypatch.setenv("QWENPAW_SECRET_DIR", str(secret_dir))
    sync = _sync(tmp_path)
    (secret_dir / "providers.json").parent.mkdir(parents=True, exist_ok=True)
    (secret_dir / "providers.json").write_text("provider-secret", encoding="utf-8")
    normal = sync.local_dir / "SOUL.md"
    normal.write_text("worker soul", encoding="utf-8")
    pushed = []
    commands = []
    monkeypatch.setattr(sync, "ensure_alias", lambda: None)
    monkeypatch.setattr(sync, "_workspace_prompt_enabled", lambda: False)
    monkeypatch.setattr(sync, "_cat_bytes", lambda _key, **_kwargs: None)

    def fake_mc(*args, **_kwargs):
        commands.append(args)
        if args[0] == "cp":
            pushed.append(args[2])
        return subprocess.CompletedProcess(args, 0, stdout=b"", stderr=b"")

    monkeypatch.setattr(sync, "_mc", fake_mc)

    assert push_local(sync, since=0) == ["SOUL.md", "qwenpaw-secret/providers.json"]
    assert pushed == [
        "agentteams/agentteams-storage/agents/worker-a/SOUL.md",
        "agentteams/agentteams-storage/agents/worker-a/qwenpaw-secret/providers.json",
    ]
    commands.clear()
    sync.mirror_all()
    worker_mirror = next(
        command
        for command in commands
        if command[0] == "mirror" and "agents/worker-a/" in command[1]
    )
    pairs = {
        (worker_mirror[index], worker_mirror[index + 1])
        for index in range(len(worker_mirror) - 1)
    }
    assert ("--exclude", "qwenpaw-secret/**") not in pairs
    assert not _is_local_only_path(Path("qwenpaw-secret/providers.json"))
