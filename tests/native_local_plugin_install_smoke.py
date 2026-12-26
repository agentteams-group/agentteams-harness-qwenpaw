"""Real QwenPaw lifecycle smoke for scripts/install-plugin-zip.py.

Runs inside the QwenPaw worker image (``make smoke``) or against any local
QwenPaw 2.2.x CLI: installs a v0.3.0 plugin ZIP, upgrades it to v0.4.0 through
the script and the real ``qwenpaw plugin install --force`` path, then drops
process state and inspects the persisted working directory. QwenPaw itself is
real; the "restart" is a fresh interpreter re-reading the persisted plugin
directory (no QwenPaw server is started).
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import zipfile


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
        archive.writestr("qwen-code-bridge/plugin.py", f"# {payload}\nplugin = object()\n")
        archive.writestr("qwen-code-bridge/payload.txt", payload + "\n")
    return path


def main() -> None:
    script = _script_path()
    qwenpaw = _qwenpaw_bin()
    with tempfile.TemporaryDirectory(prefix="native-local-plugin-") as temporary:
        root = Path(temporary)
        home = root / "worker-home"
        home.mkdir()
        working = home / ".qwenpaw"
        working.mkdir()
        state_file = home / "operator-state.txt"
        state_file.write_text("keep", encoding="utf-8")
        v1 = _make_zip(root / "zips" / "qwen-code-bridge-0.3.0.zip", "0.3.0", "real-v1")
        v2 = _make_zip(root / "zips" / "qwen-code-bridge-0.4.0.zip", "0.4.0", "real-v2")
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
        })
        for zip_path in (v1, v2):
            result = subprocess.run(
                [
                    sys.executable,
                    str(script),
                    "--zip", str(zip_path),
                    "--cli",
                    "--qwenpaw-bin", qwenpaw,
                    "--worker-home", str(home),
                ],
                capture_output=True, text=True, env=env, timeout=180,
            )
            if result.returncode != 0:
                raise SystemExit(
                    f"install failed for {zip_path.name} (rc {result.returncode}):\n"
                    f"{result.stdout}\n{result.stderr}"
                )
        plugin = working / "plugins" / "qwen-code-bridge"
        inspect = subprocess.run(
            [
                sys.executable,
                "-c",
                "import json, pathlib, sys; "
                "root = pathlib.Path(sys.argv[1]); "
                "manifest = json.loads((root / 'plugin.json').read_text(encoding='utf-8')); "
                "print(json.dumps({'version': manifest['version'], "
                "'files': sorted(path.name for path in root.iterdir())}))",
                str(plugin),
            ],
            capture_output=True, text=True, check=True,
        )
        snapshot = json.loads(inspect.stdout)
        assert snapshot["version"] == "0.4.0", snapshot
        assert "payload.txt" in snapshot["files"], snapshot
        assert (plugin / "payload.txt").read_text(encoding="utf-8") == "real-v2\n"
        assert state_file.read_text(encoding="utf-8") == "keep"
        print(
            "PASS: real QwenPaw CLI install/upgrade persisted qwen-code-bridge 0.4.0; "
            "fresh process saw policy state retained"
        )


if __name__ == "__main__":
    main()
