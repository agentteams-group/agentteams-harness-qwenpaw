#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Build a self-contained offline bundle for one supported coding CLI.

Run this on an internet-connected machine (or against an internal npm
mirror) with Node.js/npm installed. The output is a ``.zip`` that the
qwen-code-bridge plugin imports and installs on an air-gapped worker:

    python scripts/build-offline-bundle.py \
        --cli qwen-code --version 0.30.0 --out dist/offline

The bundle contains:

  manifest.json       identity, target platform, registry, and SHA-256/size
                      for every other file
  package-lock.json   exact dependency closure for the target platform
  npm-cache/          populated npm cache (packuments + tarballs), built
                      with ``npm install --ignore-scripts`` for the target
                      platform

The target defaults to this machine's platform. Use ``--os/--cpu/--libc``
to build for another platform (the cache is populated with that target's
optional packages; install scripts run later on the matching worker).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path
from urllib.parse import urlsplit

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from qwen_code_bridge.offline import KIND, SCHEMA, VERSION_RE, detect_target  # noqa: E402
from qwen_code_bridge.registry import CLIS  # noqa: E402

_TARGET_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
_LIBC_VALUES = {"", "glibc", "musl"}


def _die(message: str) -> None:
    raise SystemExit(f"build-offline-bundle: {message}")


def _run(cmd: list[str], cwd: Path, env: dict[str, str]) -> None:
    print("+ " + " ".join(cmd), file=sys.stderr)
    proc = subprocess.run(
        cmd,
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    if proc.returncode != 0:
        sys.stderr.write(proc.stdout)
        _die(f"command failed ({proc.returncode}): {' '.join(cmd)}")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _validate_target(target: dict[str, str]) -> None:
    if not _TARGET_RE.fullmatch(target["os"]):
        _die(f"invalid target os: {target['os']!r}")
    if not _TARGET_RE.fullmatch(target["cpu"]):
        _die(f"invalid target cpu: {target['cpu']!r}")
    if target["libc"] not in _LIBC_VALUES:
        _die("invalid target libc (use glibc, musl, or empty)")


def _validate_registry(registry: str) -> None:
    parsed = urlsplit(registry)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        _die("--registry must be an http(s) URL")
    if parsed.username or parsed.password:
        _die("--registry must not embed credentials; use an npmrc")
    if any(ch.isspace() for ch in registry):
        _die("--registry must not contain whitespace")


def _target_flags(target: dict[str, str]) -> list[str]:
    flags = [f"--os={target['os']}", f"--cpu={target['cpu']}"]
    if target["libc"]:
        flags.append(f"--libc={target['libc']}")
    return flags


def _npm_env() -> dict[str, str]:
    env = os.environ.copy()
    env.setdefault("npm_config_update_notifier", "false")
    return env


def _collect_install_scripts(staging: Path) -> list[str]:
    """Package names in the staged closure with npm lifecycle scripts."""
    root = staging / "lib" / "node_modules"
    names: set[str] = set()
    for dirpath, _dirs, files in os.walk(root):
        if "package.json" not in files:
            continue
        try:
            data = json.loads(
                (Path(dirpath) / "package.json").read_text(encoding="utf-8"),
            )
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        scripts = data.get("scripts")
        if not isinstance(scripts, dict):
            continue
        if any(
            key in scripts for key in ("preinstall", "install", "postinstall")
        ):
            name = data.get("name")
            if isinstance(name, str) and name:
                names.add(name)
    return sorted(names)


def build(cli: str, version: str, target: dict[str, str], registry: str,
          out_dir: Path, npm: str, work_dir: Path | None,
          keep_work: bool) -> dict:
    spec = CLIS[cli]
    if not VERSION_RE.fullmatch(version):
        _die("--version must be an exact semver (e.g. 0.30.0)")
    _validate_target(target)
    _validate_registry(registry)

    env = _npm_env()
    work = Path(tempfile.mkdtemp(
        prefix=f"cli-offline-{cli}-{version}-",
        dir=str(work_dir) if work_dir else None,
    ))
    try:
        cache = work / "cache"
        staging = work / "staging"
        lockproj = work / "lockproj"
        staging.mkdir()
        lockproj.mkdir()
        (lockproj / "package.json").write_text(
            json.dumps({
                "name": "agentteams-cli-offline-lock",
                "private": True,
            }, indent=2) + "\n",
            encoding="utf-8",
        )
        package_ref = f"{spec.npm_package}@{version}"

        # Populate the cache with the target platform's dependency closure.
        # --ignore-scripts keeps cross-target builds safe; the worker runs
        # the package lifecycle scripts at install time.
        _run(
            [
                npm, "install", "-g", "--ignore-scripts", "--no-audit",
                "--no-fund", "--prefix", str(staging),
                "--cache", str(cache), "--registry", registry,
                *_target_flags(target), package_ref,
            ],
            work,
            env,
        )
        installed = staging / "lib" / "node_modules" / Path(
            *spec.npm_package.split("/"),
        ) / "package.json"
        try:
            installed_version = json.loads(
                installed.read_text(encoding="utf-8"),
            ).get("version")
        except (OSError, json.JSONDecodeError):
            installed_version = None
        if installed_version != version:
            _die(
                f"npm resolved {spec.npm_package}@{installed_version}, "
                f"expected {version}",
            )
        install_scripts = _collect_install_scripts(staging)

        # Record the exact closure (all optional platform packages too) for
        # auditing. The bridge verifies this lockfile's top-level identity.
        _run(
            [
                npm, "install", "--package-lock-only", "--ignore-scripts",
                "--save-exact", "--no-audit", "--no-fund",
                "--cache", str(cache), "--registry", registry,
                *_target_flags(target), package_ref,
            ],
            lockproj,
            env,
        )
        lockfile = lockproj / "package-lock.json"
        if not lockfile.is_file():
            _die("npm did not produce package-lock.json")

        for junk in (
            cache / "_logs",
            cache / "_cacache" / "tmp",
            cache / "_update-notifier-last-checked",
        ):
            if junk.is_dir():
                shutil.rmtree(junk, ignore_errors=True)
            elif junk.exists():
                junk.unlink()

        members: list[tuple[str, Path]] = [
            ("package-lock.json", lockfile),
        ]
        for root, dirs, files in os.walk(cache):
            dirs.sort()
            files.sort()
            for name in files:
                path = Path(root) / name
                if path.is_symlink():
                    _die(f"refusing symlink in npm cache: {path}")
                arc = "npm-cache/" + path.relative_to(cache).as_posix()
                members.append((arc, path))

        files = []
        for arc, path in sorted(members, key=lambda item: item[0]):
            files.append({
                "path": arc,
                "sha256": _sha256(path),
                "size": path.stat().st_size,
            })
        manifest = {
            "schema": SCHEMA,
            "kind": KIND,
            "cli": spec.id,
            "package": spec.npm_package,
            "version": version,
            "bin": spec.bin_name,
            "target": target,
            "registry": registry,
            "lockfile": "package-lock.json",
            "install_scripts": install_scripts,
            "files": files,
        }

        out_dir.mkdir(parents=True, exist_ok=True)
        suffix = f"-{target['libc']}" if target["libc"] else ""
        zip_name = (
            f"{cli}-{version}-{target['os']}-{target['cpu']}{suffix}.zip"
        )
        zip_path = out_dir / zip_name
        with zipfile.ZipFile(
            zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=6,
        ) as zf:
            zf.writestr(
                "manifest.json",
                json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            )
            for arc, path in sorted(members, key=lambda item: item[0]):
                zf.write(path, arc)
        digest = _sha256(zip_path)
        checksum_path = zip_path.with_suffix(zip_path.suffix + ".sha256")
        checksum_path.write_text(f"{digest}  {zip_name}\n", encoding="utf-8")
        return {
            "cli": cli,
            "version": version,
            "target": target,
            "path": str(zip_path),
            "sha256": digest,
            "size": zip_path.stat().st_size,
            "sha256_file": str(checksum_path),
        }
    finally:
        if keep_work:
            print(f"keeping work dir: {work}", file=sys.stderr)
        else:
            shutil.rmtree(work, ignore_errors=True)


def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Build a per-CLI offline bundle (.zip with npm cache + "
            "manifest) for the qwen-code-bridge offline installer."
        ),
    )
    parser.add_argument("--cli", required=True, choices=sorted(CLIS))
    parser.add_argument("--version", required=True, help="exact package version")
    parser.add_argument("--os", help="target npm os (default: this machine)")
    parser.add_argument("--cpu", help="target npm cpu (default: this machine)")
    parser.add_argument(
        "--libc",
        help="target npm libc: glibc, musl, or empty (default: this machine)",
    )
    parser.add_argument(
        "--registry",
        default="https://registry.npmjs.org/",
        help="registry to resolve from and record in the manifest",
    )
    parser.add_argument(
        "--out",
        default="dist/offline",
        help="output directory (default: ./dist/offline)",
    )
    parser.add_argument("--npm", default="npm", help="npm executable")
    parser.add_argument(
        "--work-dir",
        help="temporary work directory parent (default: system temp)",
    )
    parser.add_argument(
        "--keep-work",
        action="store_true",
        help="do not delete the temporary npm cache/staging directory",
    )
    args = parser.parse_args()

    detected = detect_target()
    target = {
        "os": args.os or detected["os"],
        "cpu": args.cpu or detected["cpu"],
        "libc": args.libc if args.libc is not None else detected["libc"],
    }
    result = build(
        cli=args.cli,
        version=args.version,
        target=target,
        registry=args.registry,
        out_dir=Path(args.out) if args.out else Path.cwd() / "dist" / "offline",
        npm=args.npm,
        work_dir=Path(args.work_dir) if args.work_dir else None,
        keep_work=args.keep_work,
    )
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
