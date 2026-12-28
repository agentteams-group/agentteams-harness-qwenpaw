"""Behavior tests for scripts/install-plugin-zip.py.

The tests are offline and stdlib-only: a stub `qwenpaw` CLI mimics the
offline install layout (`$QWENPAW_WORKING_DIR/plugins/<plugin-id>`), and a
stub HTTP server implements QwenPaw's `POST /api/plugins/upload?force=true`,
`GET /api/plugins`, and the TeamHarness reload endpoint. The restart tests are
labelled simulated: they drop process state and re-inspect the persisted
working directory; they do not start a real QwenPaw server.
"""
from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import threading
import zipfile
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "install-plugin-zip.py"


def _load_installer():
    spec = importlib.util.spec_from_file_location("install_plugin_zip", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    # Register before exec: dataclass processing resolves string annotations
    # through sys.modules when the module uses `from __future__ import annotations`.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _manifest(plugin_id="qwen-code-bridge", version="0.4.0", name="Qwen Code Bridge", **extra):
    manifest = {
        "id": plugin_id,
        "name": name,
        "version": version,
        "type": "general",
        "entry": {"backend": "plugin.py"},
    }
    manifest.update(extra)
    return manifest


def _plugin_files(version="0.4.0", payload="v2", plugin_id="qwen-code-bridge", name="Qwen Code Bridge", extra=None):
    files = {
        "plugin.json": json.dumps(_manifest(plugin_id=plugin_id, version=version, name=name)),
        "plugin.py": f"# {payload}\nplugin = object()\n",
        "payload.txt": payload + "\n",
    }
    if extra:
        files.update(extra)
    return files


def _make_zip(path: Path, files: dict[str, str | bytes], *, root: str | None = None, extra_entries=None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        if root:
            archive.writestr(zipfile.ZipInfo(root + "/"), b"")
        for relative, content in files.items():
            name = f"{root}/{relative}" if root else relative
            archive.writestr(name, content.encode("utf-8") if isinstance(content, str) else content)
        for name, content in extra_entries or []:
            archive.writestr(name, content)
    return path


STUB_CLI = r"""
import json
import os
import shutil
import sys
from pathlib import Path

args = sys.argv[1:]
log = os.environ.get("STUB_QWENPAW_LOG")
if log:
    Path(log).parent.mkdir(parents=True, exist_ok=True)
    with open(log, "a", encoding="utf-8") as handle:
        handle.write(json.dumps({
            "args": args,
            "cwd": os.getcwd(),
            "working_dir": os.environ.get("QWENPAW_WORKING_DIR"),
        }) + "\n")
if len(args) < 4 or args[:2] != ["plugin", "install"] or "--force" not in args:
    print("unsupported arguments: " + " ".join(args), file=sys.stderr)
    raise SystemExit(2)
source = Path(args[2]).resolve()
manifest = json.loads((source / "plugin.json").read_text(encoding="utf-8"))
workdir = os.environ.get("QWENPAW_WORKING_DIR")
if not workdir:
    print("QWENPAW_WORKING_DIR is required", file=sys.stderr)
    raise SystemExit(2)
target = Path(workdir) / "plugins" / manifest["id"]
if target.exists():
    shutil.rmtree(target)
target.parent.mkdir(parents=True, exist_ok=True)
shutil.copytree(source, target)
print("installed " + manifest["id"] + " " + manifest["version"])
"""


def _write_stub_cli(tmp_path: Path) -> Path:
    stub_py = tmp_path / "stub_qwenpaw.py"
    stub_py.write_text(STUB_CLI.lstrip("\n"), encoding="utf-8")
    wrapper = tmp_path / "qwenpaw"
    wrapper.write_text(
        "#!/bin/sh\nexec " + shlex.quote(sys.executable) + " " + shlex.quote(str(stub_py)) + ' "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    return wrapper


def _run(*args: str, env: dict[str, str] | None = None, cwd: Path | None = None):
    merged = os.environ.copy()
    for name in (
        "QWENPAW_API_BASE",
        "COPAW_API_BASE",
        "QWENPAW_WORKING_DIR",
        "QWENPAW_RUNTIME_API_URL",
        "QWENPAW_RUNTIME_INTERNAL_TOKEN",
        "QWENPAW_RUNTIME_ID",
        "AGENTTEAMS_CONSOLE_PORT",
    ):
        merged.pop(name, None)
    if env:
        merged.update(env)
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        env=merged,
        cwd=str(cwd or REPO),
        timeout=60,
    )


def _parse_multipart(content_type: str, body: bytes) -> tuple[str, bytes]:
    match = re.search(r'boundary=(?:"([^"]+)"|([^;]+))', content_type)
    if not match:
        raise ValueError("missing multipart boundary")
    boundary = (match.group(1) or match.group(2)).strip()
    delimiter = b"--" + boundary.encode("ascii")
    part = body.split(delimiter)[1]
    head, rest = part.split(b"\r\n\r\n", 1)
    payload = rest.rsplit(b"\r\n" + delimiter, 1)[0]
    if payload.endswith(b"\r\n"):
        payload = payload[:-2]
    filename_match = re.search(rb'filename="([^"]*)"', head)
    filename = filename_match.group(1).decode("utf-8") if filename_match else ""
    return filename, payload


class _StubAPI:
    def __init__(self, root: Path):
        self.root = root
        self.working_dir = root / "working"
        self.working_dir.mkdir(parents=True, exist_ok=True)
        self.requests: list[dict] = []
        self.upload_count = 0
        self.reload_count = 0
        self.upload_status = 200
        self.upload_error = "upload rejected"
        self.upload_response: dict | None = None
        self.uploaded: dict | None = None
        self.reload_status = 200
        self.reload_body: dict = {"ok": True, "plugin": "teamharness"}
        self.plugins_status = 200
        self.plugins_body: object | None = None
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        self.base_url = f"http://127.0.0.1:{self._server.server_address[1]}"

    def _install_bytes(self, data: bytes) -> dict:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            names = archive.namelist()
            manifest_name = next(
                (name for name in names if name == "plugin.json" or (name.count("/") == 1 and name.endswith("/plugin.json"))),
                None,
            )
            if manifest_name is None:
                manifest_name = next((name for name in names if name.endswith("/plugin.json")), None)
            if manifest_name is None:
                raise ValueError("no plugin.json")
            root = "" if manifest_name == "plugin.json" else manifest_name.rsplit("/", 1)[0]
            manifest = json.loads(archive.read(manifest_name).decode("utf-8"))
            target = self.working_dir / "plugins" / manifest["id"]
            if target.exists():
                shutil.rmtree(target)
            target.mkdir(parents=True, exist_ok=True)
            prefix = root + "/" if root else ""
            for info in archive.infolist():
                name = info.filename
                if info.is_dir() or not name.startswith(prefix):
                    continue
                relative = name[len(prefix):]
                if not relative:
                    continue
                destination = target / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(archive.read(info))
        return manifest

    def _handler(self):
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, status: int, body) -> None:
                data = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                stub.requests.append({"method": "GET", "path": self.path, "headers": dict(self.headers)})
                path = self.path.split("?", 1)[0]
                if path == "/api/plugins":
                    if stub.plugins_status != 200:
                        self._send(stub.plugins_status, {"detail": "plugins unavailable"})
                        return
                    if stub.plugins_body is not None:
                        self._send(200, stub.plugins_body)
                        return
                    plugins = []
                    plugins_dir = stub.working_dir / "plugins"
                    if plugins_dir.is_dir():
                        for manifest_path in sorted(plugins_dir.glob("*/plugin.json")):
                            try:
                                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                            except Exception:
                                continue
                            plugins.append({
                                "id": manifest.get("id"),
                                "version": manifest.get("version"),
                                "loaded": True,
                            })
                    self._send(200, plugins)
                    return
                self._send(404, {"detail": "not found"})

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0") or 0)
                body = self.rfile.read(length)
                path = self.path.split("?", 1)[0]
                stub.requests.append({
                    "method": "POST",
                    "path": self.path,
                    "headers": dict(self.headers),
                    "body": body,
                })
                if path == "/api/plugins/upload":
                    stub.upload_count += 1
                    if stub.upload_status != 200:
                        self._send(stub.upload_status, {"detail": stub.upload_error})
                        return
                    try:
                        filename, data = _parse_multipart(self.headers.get("Content-Type", ""), body)
                    except Exception as exc:
                        self._send(400, {"detail": f"bad multipart: {exc}"})
                        return
                    stub.uploaded = {"filename": filename, "data": data}
                    try:
                        manifest = stub._install_bytes(data)
                    except Exception as exc:
                        self._send(400, {"detail": str(exc)})
                        return
                    if stub.upload_response is not None:
                        self._send(200, stub.upload_response)
                        return
                    self._send(200, {
                        "id": manifest["id"],
                        "name": manifest.get("name", manifest["id"]),
                        "version": manifest["version"],
                        "loaded": True,
                        "message": "Plugin installed successfully.",
                    })
                    return
                if path == "/api/teamharness/sync" or path.startswith("/api/custom/"):
                    stub.reload_count += 1
                    if stub.reload_status != 200:
                        self._send(stub.reload_status, {"detail": "reload failed"})
                        return
                    self._send(200, stub.reload_body)
                    return
                self._send(404, {"detail": "not found"})

        return Handler

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


@contextmanager
def _stub_api(root: Path):
    server = _StubAPI(root)
    try:
        yield server
    finally:
        server.close()


# ── Validation and dry-run ───────────────────────────────────────────────


def test_dry_run_validates_flat_zip_and_prints_plan(tmp_path: Path):
    zip_path = _make_zip(tmp_path / "qwen-code-bridge-0.4.0.zip", _plugin_files("0.4.0"))
    work = tmp_path / "work"
    proc = _run(
        "--zip", str(zip_path), "--dry-run", "--json",
        "--mode", "cli", "--qwenpaw-bin", "/nonexistent/qwenpaw", "--working-dir", str(work),
    )
    assert proc.returncode == 0, proc.stderr
    result = json.loads(proc.stdout)
    assert result["dry_run"] is True
    assert result["transport"] == "cli"
    assert result["plugin"] == {"id": "qwen-code-bridge", "version": "0.4.0", "name": "Qwen Code Bridge"}
    assert result["source"]["sha256"] == hashlib.sha256(zip_path.read_bytes()).hexdigest()
    assert result["target_dir"] == str(work / "plugins" / "qwen-code-bridge")
    assert result["cli"]["qwenpaw_bin"] == "/nonexistent/qwenpaw"
    assert not work.exists()


def test_dry_run_api_mode_makes_no_network_calls(tmp_path: Path):
    zip_path = _make_zip(tmp_path / "qwen-code-bridge-0.4.0.zip", _plugin_files())
    proc = _run("--zip", str(zip_path), "--dry-run", "--mode", "api", "--api-base", "http://127.0.0.1:9")
    assert proc.returncode == 0, proc.stderr
    assert "dry-run: would install qwen-code-bridge 0.4.0 via api" in proc.stdout


# ── CLI transport ─────────────────────────────────────────────────────────


def test_cli_installs_nested_root_zip_and_verifies_persistence(tmp_path: Path):
    zip_path = _make_zip(
        tmp_path / "qwen-code-bridge-0.4.0.zip", _plugin_files("0.4.0", "v2"), root="qwen-code-bridge"
    )
    stub = _write_stub_cli(tmp_path)
    log = tmp_path / "stub.log"
    work = tmp_path / "worker" / ".qwenpaw"
    work.mkdir(parents=True)
    sentinel = work / "operator-note.txt"
    sentinel.write_text("keep", encoding="utf-8")
    proc = _run(
        "--zip", str(zip_path), "--cli", "--qwenpaw-bin", str(stub),
        "--working-dir", str(work), env={"STUB_QWENPAW_LOG": str(log)},
    )
    assert proc.returncode == 0, proc.stderr
    record = json.loads(log.read_text(encoding="utf-8").splitlines()[0])
    assert record["args"][:2] == ["plugin", "install"]
    assert record["args"][-1] == "--force"
    assert record["working_dir"] == str(work)
    installed = work / "plugins" / "qwen-code-bridge"
    assert json.loads((installed / "plugin.json").read_text(encoding="utf-8"))["version"] == "0.4.0"
    assert (installed / "payload.txt").read_text(encoding="utf-8") == "v2\n"
    assert sentinel.read_text(encoding="utf-8") == "keep"
    assert "installed qwen-code-bridge 0.4.0 via cli" in proc.stdout


def test_cli_flat_root_zip_and_worker_home_mapping(tmp_path: Path):
    zip_path = _make_zip(tmp_path / "qwen-code-bridge-0.4.0.zip", _plugin_files())
    stub = _write_stub_cli(tmp_path)
    home = tmp_path / "worker-home"
    home.mkdir()
    proc = _run(
        "--zip", str(zip_path), "--cli", "--qwenpaw-bin", str(stub), "--worker-home", str(home)
    )
    assert proc.returncode == 0, proc.stderr
    installed = home / ".qwenpaw" / "plugins" / "qwen-code-bridge"
    assert json.loads((installed / "plugin.json").read_text(encoding="utf-8"))["id"] == "qwen-code-bridge"
    assert "verified persisted plugin at" in proc.stderr


def test_cli_reports_failure_and_does_not_verify(tmp_path: Path):
    zip_path = _make_zip(tmp_path / "qwen-code-bridge-0.4.0.zip", _plugin_files())
    stub = _write_stub_cli(tmp_path)
    log = tmp_path / "stub.log"
    work = tmp_path / "work"
    env = {"STUB_QWENPAW_LOG": str(log)}
    # A missing qwenpaw binary fails before install.
    missing = _run(
        "--zip", str(zip_path), "--cli", "--qwenpaw-bin", str(tmp_path / "missing-qwenpaw"),
        "--working-dir", str(work), env=env,
    )
    assert missing.returncode == 1
    assert "qwenpaw CLI not found" in missing.stderr or "No such file" in missing.stderr
    # A CLI that exits non-zero reports the failure.
    failing = tmp_path / "failing-qwenpaw"
    failing.write_text("#!/bin/sh\necho boom >&2\nexit 7\n", encoding="utf-8")
    failing.chmod(0o755)
    proc = _run(
        "--zip", str(zip_path), "--cli", "--qwenpaw-bin", str(failing), "--working-dir", str(work), env=env
    )
    assert proc.returncode == 1
    assert "exit code 7" in proc.stderr
    assert "boom" in proc.stderr


def test_cli_verification_fails_when_plugin_not_persisted(tmp_path: Path):
    zip_path = _make_zip(tmp_path / "qwen-code-bridge-0.4.0.zip", _plugin_files())
    noop = tmp_path / "noop-qwenpaw"
    noop.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    noop.chmod(0o755)
    work = tmp_path / "work"
    proc = _run("--zip", str(zip_path), "--cli", "--qwenpaw-bin", str(noop), "--working-dir", str(work))
    assert proc.returncode == 3
    assert "persisted plugin manifest is missing" in proc.stderr


# ── Module mapping, ZIP naming, artifact directory ───────────────────────


@pytest.mark.parametrize(
    ("module", "version", "plugin_id", "artifact"),
    [
        ("qwenpaw-qwencode-bridge", "0.4.0", "qwen-code-bridge", "qwenpaw-qwencode-bridge-0.4.0.zip"),
        ("teamharness", "0.4.0", "teamharness", "teamharness-qwenpaw-0.4.0.zip"),
        ("agentteams-matrix", "0.4.0", "agentteams-matrix-channel", "agentteams-matrix-channel-0.4.0.zip"),
    ],
)
def test_artifact_dir_resolves_module_mapping_and_naming_rules(
    tmp_path: Path, module: str, version: str, plugin_id: str, artifact: str
):
    release_root = tmp_path / "releases"
    files = _plugin_files(version, plugin_id=plugin_id, name=plugin_id)
    zip_path = _make_zip(release_root / module / version / artifact, files, root=plugin_id)
    proc = _run(
        "--artifact-dir", str(release_root), "--module", module, "--version", version,
        "--dry-run", "--json", "--cli", "--working-dir", str(tmp_path / "work"),
    )
    assert proc.returncode == 0, proc.stderr
    result = json.loads(proc.stdout)
    assert result["plugin"]["id"] == plugin_id
    assert result["module"] == module
    assert result["source"]["artifact"] == artifact
    assert result["source"]["zip"] == str(zip_path.resolve())


def test_artifact_dir_precedence_and_explicit_artifact(tmp_path: Path):
    release_root = tmp_path / "releases"
    release_dir = release_root / "teamharness" / "0.4.0"
    files = _plugin_files("0.4.0", plugin_id="teamharness", name="TeamHarness")
    default = _make_zip(release_dir / "teamharness-qwenpaw-0.4.0.zip", files, root="teamharness")
    alias = _make_zip(release_dir / "teamharness-qwenpaw.zip", files, root="teamharness")
    proc = _run(
        "--artifact-dir", str(release_root), "--module", "teamharness", "--version", "0.4.0",
        "--dry-run", "--json",
    )
    assert proc.returncode == 0, proc.stderr
    result = json.loads(proc.stdout)
    assert result["source"]["zip"] == str(default.resolve())
    assert "multiple artifacts match" in proc.stderr

    explicit = _run(
        "--artifact-dir", str(release_root), "--module", "teamharness", "--version", "0.4.0",
        "--artifact", alias.name, "--dry-run", "--json",
    )
    assert explicit.returncode == 0, explicit.stderr
    assert json.loads(explicit.stdout)["source"]["zip"] == str(alias.resolve())


def test_unknown_module_defaults_to_module_id_and_allows_override(tmp_path: Path):
    release_root = tmp_path / "releases"
    files = _plugin_files("1.0.0", plugin_id="custom-plugin", name="Custom")
    _make_zip(release_root / "custom-adapter" / "1.0.0" / "custom-adapter-1.0.0.zip", files, root="custom-plugin")
    base = [
        "--artifact-dir", str(release_root), "--module", "custom-adapter", "--version", "1.0.0",
        "--dry-run", "--json",
    ]
    default = _run(*base)
    assert default.returncode == 1
    assert "plugin identity mismatch" in default.stderr
    override = _run(*base, "--plugin-id", "custom-plugin")
    assert override.returncode == 0, override.stderr
    assert json.loads(override.stdout)["plugin"]["id"] == "custom-plugin"


@pytest.mark.parametrize(
    ("extra_args", "needle"),
    [
        (["--module", "../escape"], "invalid module"),
        (["--plugin-id", "bad/id"], "invalid pluginId"),
        (["--version", "../0.4.0"], "invalid version"),
        (["--zip", "x.zip", "--artifact", "a.zip"], "--artifact"),
        (["--artifact-dir", "missing", "--module", "teamharness"], "--version"),
    ],
)
def test_invalid_source_arguments_rejected(tmp_path: Path, extra_args, needle):
    proc = _run("--dry-run", *extra_args)
    assert proc.returncode == 1
    assert needle in proc.stderr


def test_artifact_token_traversal_and_missing_artifact_rejected(tmp_path: Path):
    release_root = tmp_path / "releases"
    proc = _run(
        "--artifact-dir", str(release_root), "--module", "teamharness", "--version", "0.4.0",
        "--artifact", "../escape.zip", "--dry-run",
    )
    assert proc.returncode == 1
    assert "invalid artifact" in proc.stderr
    release_root.mkdir()
    proc = _run(
        "--artifact-dir", str(release_root), "--module", "teamharness", "--version", "0.4.0", "--dry-run",
    )
    assert proc.returncode == 1
    assert "artifact not found" in proc.stderr


def test_artifact_symlink_escape_rejected(tmp_path: Path):
    release_root = tmp_path / "releases"
    outside = _make_zip(tmp_path / "outside.zip", _plugin_files(), root="qwen-code-bridge")
    release_dir = release_root / "qwenpaw-qwencode-bridge" / "0.4.0"
    release_dir.mkdir(parents=True)
    (release_dir / "qwenpaw-qwencode-bridge-0.4.0.zip").symlink_to(outside)
    proc = _run(
        "--artifact-dir", str(release_root), "--module", "qwenpaw-qwencode-bridge",
        "--version", "0.4.0", "--dry-run",
    )
    assert proc.returncode == 1
    assert "escapes the artifact directory" in proc.stderr


# ── Archive/manifest validation ──────────────────────────────────────────


def test_plugin_id_mismatch_rejected_before_installer_runs(tmp_path: Path):
    zip_path = _make_zip(tmp_path / "plugin.zip", _plugin_files("0.4.0", plugin_id="other-plugin"))
    stub = _write_stub_cli(tmp_path)
    log = tmp_path / "stub.log"
    proc = _run(
        "--zip", str(zip_path), "--plugin-id", "qwen-code-bridge", "--cli",
        "--qwenpaw-bin", str(stub), "--working-dir", str(tmp_path / "work"),
        env={"STUB_QWENPAW_LOG": str(log)},
    )
    assert proc.returncode == 1
    assert "plugin identity mismatch" in proc.stderr
    assert not log.exists()


def test_version_mismatch_rejected_before_installer_runs(tmp_path: Path):
    zip_path = _make_zip(tmp_path / "qwen-code-bridge-0.4.0.zip", _plugin_files("0.4.0"))
    stub = _write_stub_cli(tmp_path)
    log = tmp_path / "stub.log"
    proc = _run(
        "--zip", str(zip_path), "--version", "0.5.0", "--cli",
        "--qwenpaw-bin", str(stub), "--working-dir", str(tmp_path / "work"),
        env={"STUB_QWENPAW_LOG": str(log)},
    )
    assert proc.returncode == 1
    assert "plugin version mismatch" in proc.stderr
    assert not log.exists()


def test_sha256_success_and_mismatch(tmp_path: Path):
    zip_path = _make_zip(tmp_path / "qwen-code-bridge-0.4.0.zip", _plugin_files())
    digest = hashlib.sha256(zip_path.read_bytes()).hexdigest()
    stub = _write_stub_cli(tmp_path)
    work = tmp_path / "work"
    good = _run(
        "--zip", str(zip_path), "--sha256", f"sha256:{digest}", "--cli",
        "--qwenpaw-bin", str(stub), "--working-dir", str(work),
    )
    assert good.returncode == 0, good.stderr
    bad_work = tmp_path / "bad-work"
    bad = _run(
        "--zip", str(zip_path), "--sha256", "0" * 64, "--cli",
        "--qwenpaw-bin", str(stub), "--working-dir", str(bad_work),
    )
    assert bad.returncode == 1
    assert "sha256 mismatch" in bad.stderr
    assert not (bad_work / "plugins").exists()
    malformed = _run("--zip", str(zip_path), "--sha256", "xyz", "--dry-run")
    assert malformed.returncode == 1
    assert "invalid --sha256" in malformed.stderr


def test_tarballs_and_disguised_tarballs_rejected(tmp_path: Path):
    tarball = tmp_path / "plugin.tar.gz"
    with tarfile.open(tarball, "w:gz") as archive:
        payload = b'{"id":"qwen-code-bridge","version":"0.4.0"}'
        info = tarfile.TarInfo("qwen-code-bridge/plugin.json")
        info.size = len(payload)
        archive.addfile(info, io.BytesIO(payload))
    proc = _run("--zip", str(tarball), "--dry-run")
    assert proc.returncode == 1
    assert "tarball" in proc.stderr.lower()

    disguised = tmp_path / "plugin.zip"
    disguised.write_bytes(tarball.read_bytes())
    proc = _run("--zip", str(disguised), "--dry-run")
    assert proc.returncode == 1
    assert "tarball" in proc.stderr.lower()

    plain_tar = tmp_path / "plain.tar"
    with tarfile.open(plain_tar, "w") as archive:
        payload = b'{"id":"qwen-code-bridge","version":"0.4.0"}'
        info = tarfile.TarInfo("plugin.json")
        info.size = len(payload)
        archive.addfile(info, io.BytesIO(payload))
    disguised_tar = tmp_path / "plain.zip"
    disguised_tar.write_bytes(plain_tar.read_bytes())
    proc = _run("--zip", str(disguised_tar), "--dry-run")
    assert proc.returncode == 1
    assert "tarball" in proc.stderr.lower() or "not a valid ZIP" in proc.stderr

    not_zip = tmp_path / "not-a-zip.zip"
    not_zip.write_bytes(b"hello world")
    proc = _run("--zip", str(not_zip), "--dry-run")
    assert proc.returncode == 1
    assert "not a valid ZIP" in proc.stderr


@pytest.mark.parametrize(
    "bad_name",
    ["../escape.txt", "pkg/../../escape.txt", "/tmp/qwenpaw-escape.txt", "..\\escape.txt", "C:/escape.txt"],
)
def test_path_traversal_and_absolute_entries_rejected(tmp_path: Path, bad_name: str):
    zip_path = _make_zip(
        tmp_path / "plugin.zip",
        {"plugin.json": json.dumps(_manifest()), "plugin.py": "plugin = object()\n"},
        extra_entries=[(bad_name, b"bad")],
    )
    stub = _write_stub_cli(tmp_path)
    log = tmp_path / "stub.log"
    proc = _run(
        "--zip", str(zip_path), "--cli", "--qwenpaw-bin", str(stub),
        "--working-dir", str(tmp_path / "work"), env={"STUB_QWENPAW_LOG": str(log)},
    )
    assert proc.returncode == 1
    assert "unsafe plugin archive path" in proc.stderr
    assert not log.exists()
    assert not list(tmp_path.glob("escape.txt"))


def test_symlink_entry_rejected(tmp_path: Path):
    zip_path = tmp_path / "plugin.zip"
    with zipfile.ZipFile(zip_path, "w") as archive:
        archive.writestr("plugin.json", json.dumps(_manifest()))
        info = zipfile.ZipInfo("plugin.py")
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        archive.writestr(info, "/etc/passwd")
    proc = _run("--zip", str(zip_path), "--dry-run")
    assert proc.returncode == 1
    assert "symbolic links" in proc.stderr


@pytest.mark.parametrize(
    ("files", "needle"),
    [
        ({"plugin.py": "plugin = object()\n"}, "plugin.json"),
        ({"plugin.json": "not json", "plugin.py": "x"}, "valid UTF-8 JSON"),
        ({"plugin.json": "[]", "plugin.py": "x"}, "JSON object"),
        ({"plugin.json": json.dumps({"version": "1.0.0"}), "plugin.py": "x"}, "non-empty string 'id'"),
        ({"plugin.json": json.dumps({"id": "qwen-code-bridge"}), "plugin.py": "x"}, "non-empty string 'version'"),
        ({"plugin.json": json.dumps({"id": "../evil", "version": "1.0.0"}), "plugin.py": "x"}, "unsafe"),
    ],
)
def test_invalid_manifest_rejected(tmp_path: Path, files, needle: str):
    zip_path = _make_zip(tmp_path / "plugin.zip", files)
    proc = _run("--zip", str(zip_path), "--dry-run", "--mode", "cli", "--qwenpaw-bin", "/nonexistent")
    assert proc.returncode == 1
    assert needle in proc.stderr


def test_multiple_plugin_manifests_rejected(tmp_path: Path):
    zip_path = _make_zip(
        tmp_path / "plugin.zip",
        {"plugin.json": json.dumps(_manifest()), "plugin.py": "x"},
        extra_entries=[("wrapped/plugin.json", json.dumps(_manifest()).encode())],
    )
    proc = _run("--zip", str(zip_path), "--dry-run", "--mode", "cli", "--qwenpaw-bin", "/nonexistent")
    assert proc.returncode == 1
    assert "exactly one plugin.json" in proc.stderr

    two_wrappers = _make_zip(
        tmp_path / "two.zip",
        {"a/plugin.json": json.dumps(_manifest()), "b/plugin.json": json.dumps(_manifest())},
    )
    proc = _run("--zip", str(two_wrappers), "--dry-run", "--mode", "cli", "--qwenpaw-bin", "/nonexistent")
    assert proc.returncode == 1
    assert "exactly one plugin.json" in proc.stderr


def test_deep_single_wrapper_root_is_accepted(tmp_path: Path):
    zip_path = _make_zip(
        tmp_path / "qwen-code-bridge-0.4.0.zip",
        _plugin_files("0.4.0", "deep"),
        root="outer/inner/qwen-code-bridge",
    )
    stub = _write_stub_cli(tmp_path)
    work = tmp_path / "work"
    proc = _run(
        "--zip", str(zip_path), "--cli", "--qwenpaw-bin", str(stub), "--working-dir", str(work)
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads((work / "plugins/qwen-code-bridge/plugin.json").read_text())["version"] == "0.4.0"
    # The wrapper directory is stripped from the installed plugin.
    assert not (work / "plugins/qwen-code-bridge/outer").exists()


def test_internal_archive_limits_and_duplicate_entries(tmp_path: Path):
    installer = _load_installer()
    zip_path = _make_zip(tmp_path / "plugin.zip", _plugin_files("0.4.0"))
    with pytest.raises(installer.InstallError, match="too large"):
        installer.inspect_zip(
            zip_path, artifact_name="plugin.zip", expected_plugin_id=None,
            expected_version=None, expected_sha256=None, max_zip_bytes=16,
        )
    with pytest.raises(installer.InstallError, match="expands beyond"):
        installer.inspect_zip(
            zip_path, artifact_name="plugin.zip", expected_plugin_id=None,
            expected_version=None, expected_sha256=None, max_uncompressed_bytes=8,
        )
    with pytest.raises(installer.InstallError, match="plugin.json is too large"):
        installer.inspect_zip(
            zip_path, artifact_name="plugin.zip", expected_plugin_id=None,
            expected_version=None, expected_sha256=None, max_manifest_bytes=8,
        )
    duplicate = tmp_path / "duplicate.zip"
    with pytest.warns(UserWarning):
        with zipfile.ZipFile(duplicate, "w") as archive:
            archive.writestr("plugin.json", json.dumps(_manifest()))
            archive.writestr("plugin.py", "a")
            archive.writestr("plugin.py", "b")
    with pytest.raises(installer.InstallError, match="duplicate"):
        installer.inspect_zip(
            duplicate, artifact_name="duplicate.zip", expected_plugin_id=None,
            expected_version=None, expected_sha256=None,
        )


# ── Upload API transport ─────────────────────────────────────────────────


def test_api_upload_roundtrip_with_headers_and_verify_api(tmp_path: Path):
    zip_path = _make_zip(
        tmp_path / "qwenpaw-qwencode-bridge-0.4.0.zip",
        _plugin_files("0.4.0", "v2", plugin_id="qwen-code-bridge"),
        root="qwen-code-bridge",
    )
    with _stub_api(tmp_path / "api") as server:
        proc = _run(
            "--zip", str(zip_path), "--module", "qwenpaw-qwencode-bridge", "--version", "0.4.0",
            "--mode", "api", "--api-base", server.base_url,
            "--agent-id", "worker-a", "--token", "secret-token", "--header", "X-Extra: yes",
            "--working-dir", str(server.working_dir), "--verify-api", "--json",
        )
        assert proc.returncode == 0, proc.stderr
        result = json.loads(proc.stdout)
        assert result["transport"] == "api"
        assert result["upload"]["loaded"] is True
        assert result["upload"]["id"] == "qwen-code-bridge"
        assert result["verify"]["version"] == "0.4.0"
        assert result["verify_api"]["id"] == "qwen-code-bridge"
        uploads = [
            request for request in server.requests
            if request["method"] == "POST" and request["path"] == "/api/plugins/upload?force=true"
        ]
        assert len(uploads) == 1
        headers = {key.lower(): value for key, value in uploads[0]["headers"].items()}
        assert headers["x-agent-id"] == "worker-a"
        assert headers["authorization"] == "Bearer secret-token"
        assert headers["x-extra"] == "yes"
        assert headers["content-type"].startswith("multipart/form-data; boundary=")
        assert server.uploaded is not None
        assert server.uploaded["filename"] == "qwenpaw-qwencode-bridge-0.4.0.zip"
        assert server.uploaded["data"] == zip_path.read_bytes()
        assert any(request["method"] == "GET" and request["path"] == "/api/plugins" for request in server.requests)
        installed = server.working_dir / "plugins" / "qwen-code-bridge"
        assert json.loads((installed / "plugin.json").read_text(encoding="utf-8"))["version"] == "0.4.0"


def test_api_base_with_api_suffix_is_normalized(tmp_path: Path):
    zip_path = _make_zip(tmp_path / "qwen-code-bridge-0.4.0.zip", _plugin_files())
    with _stub_api(tmp_path / "api") as server:
        proc = _run(
            "--zip", str(zip_path), "--mode", "api", "--api-base", server.base_url + "/api",
        )
        assert proc.returncode == 0, proc.stderr
        assert server.upload_count == 1
        assert server.requests[0]["path"] == "/api/plugins/upload?force=true"


def test_env_api_base_selects_api_transport_in_auto_mode(tmp_path: Path):
    zip_path = _make_zip(tmp_path / "qwen-code-bridge-0.4.0.zip", _plugin_files())
    with _stub_api(tmp_path / "api") as server:
        proc = _run(
            "--zip", str(zip_path), "--working-dir", str(server.working_dir),
            env={"QWENPAW_API_BASE": server.base_url},
        )
        assert proc.returncode == 0, proc.stderr
        assert server.upload_count == 1
        assert "via api" in proc.stdout


def test_api_upload_failure_and_response_mismatch(tmp_path: Path):
    zip_path = _make_zip(tmp_path / "qwen-code-bridge-0.4.0.zip", _plugin_files())
    with _stub_api(tmp_path / "api1") as server:
        server.upload_status = 409
        server.upload_error = "plugin already loaded"
        proc = _run("--zip", str(zip_path), "--mode", "api", "--api-base", server.base_url)
        assert proc.returncode == 1
        assert "HTTP 409" in proc.stderr
        assert "plugin already loaded" in proc.stderr
        assert server.reload_count == 0
    with _stub_api(tmp_path / "api2") as server:
        server.upload_response = {"id": "qwen-code-bridge", "version": "9.9.9", "loaded": True}
        proc = _run("--zip", str(zip_path), "--mode", "api", "--api-base", server.base_url)
        assert proc.returncode == 1
        assert "different plugin or version" in proc.stderr
    with _stub_api(tmp_path / "api3") as server:
        server.upload_response = {"id": "qwen-code-bridge", "version": "0.4.0", "loaded": False}
        proc = _run("--zip", str(zip_path), "--mode", "api", "--api-base", server.base_url)
        assert proc.returncode == 1
        assert "loaded=false" in proc.stderr


def test_api_unreachable_reports_clear_error(tmp_path: Path):
    zip_path = _make_zip(tmp_path / "qwen-code-bridge-0.4.0.zip", _plugin_files())
    proc = _run(
        "--zip", str(zip_path), "--mode", "api", "--api-base", "http://127.0.0.1:9",
        "--timeout", "2",
    )
    assert proc.returncode == 1
    assert "QwenPaw plugin upload failed" in proc.stderr


def test_api_mode_disk_verification_detects_wrong_working_dir(tmp_path: Path):
    zip_path = _make_zip(tmp_path / "qwen-code-bridge-0.4.0.zip", _plugin_files())
    with _stub_api(tmp_path / "api") as server:
        wrong = tmp_path / "different-working-dir"
        proc = _run(
            "--zip", str(zip_path), "--mode", "api", "--api-base", server.base_url,
            "--working-dir", str(wrong),
        )
        assert proc.returncode == 3
        assert "persisted plugin manifest is missing" in proc.stderr
        assert server.upload_count == 1


# ── Optional reload ──────────────────────────────────────────────────────


def test_default_reload_path_is_refused_for_non_teamharness_plugin(tmp_path: Path):
    zip_path = _make_zip(tmp_path / "qwen-code-bridge-0.4.0.zip", _plugin_files())
    with _stub_api(tmp_path / "api") as server:
        proc = _run("--zip", str(zip_path), "--mode", "api", "--api-base", server.base_url, "--reload")
        assert proc.returncode == 1
        assert "teamharness" in proc.stderr
        assert server.upload_count == 0
        assert server.reload_count == 0


def test_teamharness_reload_runs_after_upload(tmp_path: Path):
    zip_path = _make_zip(
        tmp_path / "teamharness-qwenpaw-0.4.0.zip",
        _plugin_files("0.4.0", plugin_id="teamharness", name="TeamHarness"),
        root="teamharness",
    )
    with _stub_api(tmp_path / "api") as server:
        proc = _run(
            "--zip", str(zip_path), "--mode", "api", "--api-base", server.base_url, "--reload", "--json",
        )
        assert proc.returncode == 0, proc.stderr
        result = json.loads(proc.stdout)
        assert result["reload"]["url"] == server.base_url + "/api/teamharness/sync"
        assert result["reload"]["ok"] is True
        assert server.upload_count == 1
        assert server.reload_count == 1
        posts = [request["path"] for request in server.requests if request["method"] == "POST"]
        assert posts == ["/api/plugins/upload?force=true", "/api/teamharness/sync"]


def test_custom_reload_targets_and_reload_failure_exit_code(tmp_path: Path):
    zip_path = _make_zip(tmp_path / "qwen-code-bridge-0.4.0.zip", _plugin_files())
    with _stub_api(tmp_path / "api") as server:
        ok = _run(
            "--zip", str(zip_path), "--mode", "api", "--api-base", server.base_url,
            "--reload-url", server.base_url + "/api/custom/sync",
        )
        assert ok.returncode == 0, ok.stderr
        assert server.reload_count == 1
        assert [request["path"] for request in server.requests if request["method"] == "POST"] == [
            "/api/plugins/upload?force=true", "/api/custom/sync"
        ]

        failing = _run(
            "--zip", str(zip_path), "--mode", "api", "--api-base", server.base_url,
            "--reload-path", "/api/custom/sync",
        )
        assert failing.returncode == 0, failing.stderr
        assert server.reload_count == 2

        server.reload_status = 500
        broken = _run(
            "--zip", str(zip_path), "--mode", "api", "--api-base", server.base_url,
            "--reload-path", "/api/custom/sync",
        )
        assert broken.returncode == 3
        assert "plugin is installed, but reload" in broken.stderr
        assert server.reload_count == 3

        server.reload_status = 200
        server.reload_body = {"ok": False, "detail": "sync refused"}
        refused = _run(
            "--zip", str(zip_path), "--mode", "api", "--api-base", server.base_url,
            "--reload-path", "/api/custom/sync",
        )
        assert refused.returncode == 3
        assert "ok=false" in refused.stderr


def test_reload_url_is_not_called_in_dry_run(tmp_path: Path):
    zip_path = _make_zip(
        tmp_path / "teamharness-qwenpaw-0.4.0.zip",
        _plugin_files("0.4.0", plugin_id="teamharness", name="TeamHarness"),
        root="teamharness",
    )
    proc = _run(
        "--zip", str(zip_path), "--dry-run", "--mode", "api", "--api-base", "http://127.0.0.1:9",
        "--reload",
    )
    assert proc.returncode == 0, proc.stderr
    assert "reload: http://127.0.0.1:9/api/teamharness/sync ok" not in proc.stdout
    assert "planned; not called in dry-run" in proc.stdout


# ── Restart persistence (simulated) ──────────────────────────────────────


def test_upgrade_survives_simulated_restart(tmp_path: Path):
    """SIMULATED restart: install v1, upgrade v2, drop all process state and
    re-inspect the persistent working dir. No QwenPaw server is started; the
    stub CLI writes the same `<working-dir>/plugins/<id>` layout as QwenPaw's
    offline installer, so this pins our persisted-layout and upgrade contract,
    not QwenPaw's own runtime boot."""
    stub = _write_stub_cli(tmp_path)
    log = tmp_path / "stub.log"
    home = tmp_path / "worker-home"
    state_file = home / "operator-state.txt"
    home.mkdir()
    state_file.write_text("keep", encoding="utf-8")
    v1 = _make_zip(
        tmp_path / "releases" / "qwen-code-bridge-0.3.0.zip",
        _plugin_files("0.3.0", "v1", extra={"old.txt": "old\n"}),
        root="qwen-code-bridge",
    )
    v2 = _make_zip(
        tmp_path / "releases" / "qwen-code-bridge-0.4.0.zip",
        _plugin_files("0.4.0", "v2", extra={"new.txt": "new\n"}),
        root="qwen-code-bridge",
    )
    env = {"STUB_QWENPAW_LOG": str(log)}
    first = _run("--zip", str(v1), "--cli", "--qwenpaw-bin", str(stub), "--worker-home", str(home), env=env)
    assert first.returncode == 0, first.stderr
    installed = home / ".qwenpaw" / "plugins" / "qwen-code-bridge"
    assert json.loads((installed / "plugin.json").read_text(encoding="utf-8"))["version"] == "0.3.0"
    assert (installed / "old.txt").is_file()

    second = _run("--zip", str(v2), "--cli", "--qwenpaw-bin", str(stub), "--worker-home", str(home), env=env)
    assert second.returncode == 0, second.stderr
    assert json.loads((installed / "plugin.json").read_text(encoding="utf-8"))["version"] == "0.4.0"
    assert (installed / "new.txt").is_file()
    assert not (installed / "old.txt").exists()
    assert state_file.read_text(encoding="utf-8") == "keep"

    # Drop process state: a brand-new interpreter only reads the persistent
    # working directory, as a restarted worker would after object-storage sync.
    inspect_code = (
        "import json, pathlib, sys\n"
        "root = pathlib.Path(sys.argv[1])\n"
        "manifest = json.loads((root / 'plugin.json').read_text(encoding='utf-8'))\n"
        "print(json.dumps({'id': manifest['id'], 'version': manifest['version'], "
        "'files': sorted(path.name for path in root.iterdir())}))\n"
    )
    snapshot = subprocess.run(
        [sys.executable, "-c", inspect_code, str(installed)],
        capture_output=True, text=True, check=True,
    )
    reloaded = json.loads(snapshot.stdout)
    assert reloaded["id"] == "qwen-code-bridge"
    assert reloaded["version"] == "0.4.0"
    assert "new.txt" in reloaded["files"]
    assert "old.txt" not in reloaded["files"]
    assert "payload.txt" in reloaded["files"]
    assert len(log.read_text(encoding="utf-8").splitlines()) == 2


def test_worker_restart_baseline_preserves_zip_upgraded_plugin(tmp_path: Path, monkeypatch):
    """The worker's version-aware builtin sync treats the image plugin as a
    baseline: a newer ZIP-upgraded install in the working dir is preserved on
    worker restart, matching commit 0804d0d (#58)."""
    worker_module = pytest.importorskip("qwenpaw_worker.worker")
    from qwenpaw_worker.config import WorkerConfig

    monkeypatch.delenv("AGENTTEAMS_WORKER_HOME", raising=False)
    monkeypatch.delenv("AGENTTEAMS_AGENT_ROLE", raising=False)
    config = WorkerConfig(
        worker_name="worker-a",
        worker_cr_name="worker-a-cr",
        fs_endpoint="http://minio:9000",
        fs_access_key="key",
        fs_secret_key="secret",
        install_dir=tmp_path / "agents",
        runtime_config_poll_interval=0.01,
    )
    stub = _write_stub_cli(tmp_path)
    v2_zip = _make_zip(
        tmp_path / "qwen-code-bridge-0.4.0.zip",
        _plugin_files("0.4.0", "uploaded-v2"),
        root="qwen-code-bridge",
    )
    install = _run(
        "--zip", str(v2_zip), "--cli", "--qwenpaw-bin", str(stub),
        "--working-dir", str(config.qwenpaw_working_dir),
    )
    assert install.returncode == 0, install.stderr
    installed = config.qwenpaw_working_dir / "plugins" / "qwen-code-bridge"
    assert json.loads((installed / "plugin.json").read_text(encoding="utf-8"))["version"] == "0.4.0"

    # Image baseline: an older bundled copy with the builtin marker.
    image = tmp_path / "image" / "qwen-code-bridge"
    image.mkdir(parents=True)
    (image / "plugin.json").write_text(
        json.dumps(_manifest(version="0.3.0")) + "\n", encoding="utf-8"
    )
    (image / "plugin.py").write_text("# image baseline\nplugin = object()\n", encoding="utf-8")
    (image / worker_module.BUILTIN_QWENPAW_PLUGIN_MARKER).write_text("baseline-digest\n", encoding="utf-8")

    worker = worker_module.Worker(config)
    action, installed_version, bundled_version = worker._builtin_plugin_action(image, installed)
    assert action == "preserved"
    assert installed_version == "0.4.0"
    assert bundled_version == "0.3.0"
    worker._prepare_builtin_plugin("qwen-code-bridge", image)
    assert json.loads((installed / "plugin.json").read_text(encoding="utf-8"))["version"] == "0.4.0"
    assert (installed / "payload.txt").read_text(encoding="utf-8") == "uploaded-v2\n"
