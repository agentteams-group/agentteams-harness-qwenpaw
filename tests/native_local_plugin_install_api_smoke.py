"""Real QwenPaw upload-API + restart smoke for scripts/install-plugin-zip.py.

Opt-in (``make local-plugin-api-smoke``): starts a real QwenPaw 2.2.x app on
loopback in a temporary worker home, installs v0.3.0 and upgrades to v0.4.0
through the script's upload API path, restarts the QwenPaw process, and checks
that ``GET /api/plugins`` still reports qwen-code-bridge 0.4.0 loaded with the
new payload on disk. Requires the real QwenPaw runtime; it is not part of the
default unit suite.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile


PLUGIN_PY = """class DemoPlugin:
    def register(self, api):
        return None

plugin = DemoPlugin()
"""


def _script_path() -> Path:
    configured = os.environ.get("INSTALL_PLUGIN_ZIP_SCRIPT", "").strip()
    if configured:
        return Path(configured)
    return Path(__file__).resolve().parents[1] / "scripts" / "install-plugin-zip.py"


def _qwenpaw_bin() -> str:
    configured = os.environ.get("QWENPAW_BIN", "").strip()
    if configured:
        return configured
    found = shutil.which("qwenpaw")
    if found:
        return found
    sibling = Path(sys.executable).with_name("qwenpaw")
    if sibling.is_file():
        return str(sibling)
    raise SystemExit("qwenpaw CLI not found on PATH")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _make_zip(path: Path, version: str, payload: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "qwen-code-bridge/plugin.json",
            json.dumps({
                "id": "qwen-code-bridge",
                "name": "Qwen Code Bridge",
                "version": version,
                "type": "general",
                "entry": {"backend": "plugin.py"},
            }),
        )
        archive.writestr("qwen-code-bridge/plugin.py", f"# {payload}\n" + PLUGIN_PY)
        archive.writestr("qwen-code-bridge/payload.txt", payload + "\n")
    return path


def _get_plugins(port: int) -> list[dict]:
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/plugins",
        headers={"X-Agent-Id": "smoke-worker"},
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        return json.loads(response.read().decode("utf-8"))


def _wait_ready(port: int, log_path: Path, timeout: float = 90.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/version", timeout=2):
                return
        except Exception:
            time.sleep(0.5)
    tail = log_path.read_text(encoding="utf-8", errors="replace")[-4000:] if log_path.exists() else ""
    raise SystemExit(f"QwenPaw did not become ready on port {port}; log tail:\n{tail}")


def _start_server(qwenpaw: str, port: int, env: dict[str, str], log_path: Path) -> subprocess.Popen:
    handle = log_path.open("wb")
    process = subprocess.Popen(
        [qwenpaw, "app", "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"],
        env=env, stdout=handle, stderr=subprocess.STDOUT,
    )
    process._smoke_log_handle = handle  # type: ignore[attr-defined]
    _wait_ready(port, log_path)
    # /api/version can answer before the plugin loader is initialized; uploads
    # return 503 until it is. The built-in hub plugins appear once it is ready.
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        try:
            if _get_plugins(port):
                break
        except Exception:
            pass
        time.sleep(0.5)
    else:
        tail = log_path.read_text(encoding="utf-8", errors="replace")[-4000:] if log_path.exists() else ""
        raise SystemExit(f"QwenPaw plugin loader did not become ready on port {port}; log tail:\n{tail}")
    return process


def _stop_server(process: subprocess.Popen) -> None:
    process.terminate()
    try:
        process.wait(timeout=15)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=10)
    handle = getattr(process, "_smoke_log_handle", None)
    if handle is not None:
        handle.close()


def _wait_loaded(port: int, version: str, timeout: float = 60.0) -> dict:
    deadline = time.monotonic() + timeout
    last: list[dict] = []
    while time.monotonic() < deadline:
        try:
            plugins = _get_plugins(port)
        except Exception:
            plugins = []
        last = plugins
        match = next((entry for entry in plugins if entry.get("id") == "qwen-code-bridge"), None)
        if match is not None and match.get("version") == version and match.get("loaded"):
            return match
        time.sleep(0.5)
    raise SystemExit(f"qwen-code-bridge {version} did not load; last list: {last}")


def main() -> None:
    script = _script_path()
    qwenpaw = _qwenpaw_bin()
    with tempfile.TemporaryDirectory(prefix="native-local-plugin-api-") as temporary:
        root = Path(temporary)
        home = root / "worker-home"
        working = home / ".qwenpaw"
        working.mkdir(parents=True)
        logs = root / "logs"
        logs.mkdir()
        v1 = _make_zip(root / "zips" / "qwenpaw-qwencode-bridge-0.3.0.zip", "0.3.0", "api-v1")
        v2 = _make_zip(root / "zips" / "qwenpaw-qwencode-bridge-0.4.0.zip", "0.4.0", "api-v2")
        env = dict(os.environ)
        env.update({
            "HOME": str(home),
            "QWENPAW_WORKING_DIR": str(working),
            "QWENPAW_SECRET_DIR": str(home / ".qwenpaw.secret"),
            "QWENPAW_RUNTIME_ID": "",
            "QWENPAW_RUNTIME_API_URL": "",
            "QWENPAW_RUNTIME_INTERNAL_TOKEN": "",
            "QWENPAW_API_BASE": "",
            "COPAW_API_BASE": "",
            "AGENTTEAMS_CONSOLE_PORT": "",
        })
        port = _free_port()
        process = _start_server(qwenpaw, port, env, logs / "qwenpaw-first.log")
        try:
            for zip_path, version in ((v1, "0.3.0"), (v2, "0.4.0")):
                result = None
                for _attempt in range(60):
                    result = subprocess.run(
                        [
                            sys.executable,
                            str(script),
                            "--zip", str(zip_path),
                            "--module", "qwenpaw-qwencode-bridge",
                            "--version", version,
                            "--mode", "api",
                            "--api-base", f"http://127.0.0.1:{port}",
                            "--agent-id", "smoke-worker",
                            "--working-dir", str(working),
                            "--verify-api",
                        ],
                        capture_output=True, text=True, env=env, timeout=180,
                    )
                    if result.returncode == 0:
                        break
                    # The plugin loader initializes asynchronously after
                    # /api/version answers; QwenPaw returns 503 until then.
                    if "Plugin loader is not ready" in result.stderr:
                        time.sleep(1)
                        continue
                    break
                if result is None or result.returncode != 0:
                    raise SystemExit(
                        f"upload failed for {zip_path.name} (rc {result.returncode if result else '?'}):\n"
                        f"{result.stdout if result else ''}\n{result.stderr if result else ''}"
                    )
            match = _wait_loaded(port, "0.4.0")
            assert match["loaded"] is True, match
        finally:
            _stop_server(process)

        # Real restart: a new QwenPaw process reads the persisted working dir.
        process = _start_server(qwenpaw, port, env, logs / "qwenpaw-restart.log")
        try:
            match = _wait_loaded(port, "0.4.0")
            assert match["loaded"] is True, match
            payload = (working / "plugins" / "qwen-code-bridge" / "payload.txt").read_text(encoding="utf-8")
            assert payload == "api-v2\n", payload
            manifest = json.loads(
                (working / "plugins" / "qwen-code-bridge" / "plugin.json").read_text(encoding="utf-8")
            )
            assert manifest["version"] == "0.4.0", manifest
            print(
                "PASS: real QwenPaw upload API install/upgrade and process restart "
                "kept qwen-code-bridge 0.4.0 loaded"
            )
        finally:
            _stop_server(process)


if __name__ == "__main__":
    main()
