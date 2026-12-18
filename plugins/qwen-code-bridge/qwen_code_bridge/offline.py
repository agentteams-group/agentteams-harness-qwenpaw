# -*- coding: utf-8 -*-
"""Offline coding-CLI bundles: validation and persistent import.

A bundle is a ``.zip`` produced on an internet-connected machine by
``scripts/build-offline-bundle.py``. It contains:

* ``manifest.json`` — CLI identity (id/package/bin/version), target
  platform, registry URL, and the SHA-256 + size of every other file;
* ``package-lock.json`` — the exact dependency closure resolved for the
  target platform;
* ``npm-cache/`` — a populated npm cache (packuments + tarballs) so the
  worker can run ``npm install -g --offline --cache <bundle>/npm-cache``.

Only the three registered CLIs (qwen-code, opencode, qoder) are accepted.
The manifest identity must match the bridge registry, the caller-supplied
SHA-256 must match the uploaded zip, and every zip entry must match the
manifest file list. Imported bundles are immutable and persisted under
``<state_dir>/offline/<cli>/<version>/<sha256>/``.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shutil
import stat
import tempfile
import uuid
import zipfile
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .registry import CliSpec
from .state import offline_dir

#: Bundle schema version written by scripts/build-offline-bundle.py.
SCHEMA = 1
KIND = "coding-cli-offline"

#: Limits that keep an upload from exhausting the worker's disk/memory.
MAX_BUNDLE_BYTES = 1 << 30  # 1 GiB compressed upload
MAX_MANIFEST_BYTES = 4 << 20
MAX_UNCOMPRESSED_BYTES = 3 << 30
MAX_FILES = 50_000

#: Exact versions only — a bundle is immutable, never a moving dist-tag.
VERSION_RE = re.compile(r"^\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_PACKAGE_NAME_RE = re.compile(
    r"^(?:@[a-z0-9][a-z0-9._-]*/)?[a-z0-9][a-z0-9._-]*$",
)


class BundleError(ValueError):
    """The uploaded bundle failed validation."""


class BundleConflictError(BundleError):
    """A different bundle is already stored for the same CLI version."""


def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def normalize_sha256(value: str) -> str:
    """Return a lowercase SHA-256 digest or raise :class:`BundleError`."""
    digest = str(value or "").strip().lower()
    if not _SHA256_RE.fullmatch(digest):
        raise BundleError("sha256 must be a 64-character hex digest")
    return digest


def detect_target() -> dict[str, str]:
    """Describe the worker's npm platform (darwin/linux/win32, x64/arm64...)."""
    system = platform.system().lower()
    os_name = {"windows": "win32"}.get(system, system)
    machine = platform.machine().lower()
    cpu = {
        "x86_64": "x64",
        "amd64": "x64",
        "aarch64": "arm64",
        "arm64": "arm64",
        "armv7l": "arm",
        "armv6l": "arm",
        "i386": "ia32",
        "i686": "ia32",
    }.get(machine, machine)
    libc = ""
    if os_name == "linux":
        lib, _ = platform.libc_ver()
        lib = (lib or "").lower()
        if "musl" in lib:
            libc = "musl"
        elif lib:
            libc = "glibc"
        elif any(Path("/etc").glob("ld-musl-*.path")):
            libc = "musl"
    return {"os": os_name, "cpu": cpu, "libc": libc}


def bundle_dir(cli_id: str, version: str, sha256: str) -> Path:
    """Persistent directory of one imported bundle."""
    return offline_dir() / cli_id / version / sha256


def new_upload_path() -> Path:
    """Create a temporary path for a streamed upload."""
    root = offline_dir() / ".uploads"
    root.mkdir(parents=True, exist_ok=True)
    return root / f"{uuid.uuid4().hex}.zip"


def _safe_path(name: Any) -> str:
    if not isinstance(name, str) or not name:
        raise BundleError("bundle contains an empty or non-string path")
    if name.startswith("/") or "\\" in name or "\x00" in name:
        raise BundleError(f"bundle contains an unsafe path: {name!r}")
    if any(part in ("", ".", "..") for part in name.split("/")):
        raise BundleError(f"bundle contains an unsafe path: {name!r}")
    return name


def _check_archive_member(info: zipfile.ZipInfo) -> None:
    if info.flag_bits & 0x1:
        raise BundleError("encrypted bundle entries are not supported")
    mode = info.external_attr >> 16
    if not mode:
        return
    kind = stat.S_IFMT(mode)
    if kind == stat.S_IFLNK:
        raise BundleError("bundle must not contain symlinks")
    # Some zip writers store only permission bits (no S_IFMT type); treat
    # those as regular files/directories.
    if kind not in (0, stat.S_IFREG, stat.S_IFDIR):
        raise BundleError("bundle must contain only regular files and directories")


def _validate_registry(value: Any) -> str:
    if (
        not isinstance(value, str)
        or not value
        or any(ch.isspace() for ch in value)
    ):
        raise BundleError("manifest registry must be a URL")
    parsed = urlsplit(value)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise BundleError("manifest registry must be an http(s) URL")
    if parsed.username or parsed.password:
        raise BundleError("manifest registry must not embed credentials")
    return value


def _validate_manifest(raw: bytes, spec: CliSpec) -> dict[str, Any]:
    if len(raw) > MAX_MANIFEST_BYTES:
        raise BundleError("manifest is too large")
    try:
        manifest = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BundleError(f"manifest is not valid JSON: {exc}") from exc
    if not isinstance(manifest, dict):
        raise BundleError("manifest must be a JSON object")

    def require_str(key: str) -> str:
        value = manifest.get(key)
        if not isinstance(value, str) or not value:
            raise BundleError(f"manifest {key} must be a non-empty string")
        return value

    if manifest.get("schema") != SCHEMA or isinstance(manifest.get("schema"), bool):
        raise BundleError(f"unsupported bundle schema (want {SCHEMA})")
    if manifest.get("kind") != KIND:
        raise BundleError(f"unsupported bundle kind (want {KIND})")
    cli = require_str("cli")
    if cli != spec.id:
        raise BundleError(
            f"bundle is for {cli!r}, not {spec.id!r}",
        )
    package = require_str("package")
    if package != spec.npm_package:
        raise BundleError(
            f"bundle package {package!r} does not match {spec.npm_package!r}",
        )
    binary = require_str("bin")
    if binary != spec.bin_name:
        raise BundleError(
            f"bundle binary {binary!r} does not match {spec.bin_name!r}",
        )
    version = require_str("version")
    if not VERSION_RE.fullmatch(version):
        raise BundleError("manifest version must be an exact semver")

    target = manifest.get("target")
    if not isinstance(target, dict):
        raise BundleError("manifest target must be an object")
    want_os = target.get("os")
    want_cpu = target.get("cpu")
    want_libc = target.get("libc", "")
    if not isinstance(want_os, str) or not want_os:
        raise BundleError("manifest target.os must be a string")
    if not isinstance(want_cpu, str) or not want_cpu:
        raise BundleError("manifest target.cpu must be a string")
    if not isinstance(want_libc, str):
        raise BundleError("manifest target.libc must be a string")
    if want_libc not in ("", "glibc", "musl"):
        raise BundleError("manifest target.libc must be glibc or musl")
    have = detect_target()
    if want_os != have["os"] or want_cpu != have["cpu"]:
        raise BundleError(
            "bundle target "
            f"{want_os}/{want_cpu} does not match this worker "
            f"({have['os']}/{have['cpu']})",
        )
    if want_libc and have["libc"] and want_libc != have["libc"]:
        raise BundleError(
            f"bundle libc {want_libc!r} does not match this worker "
            f"({have['libc']!r})",
        )

    _validate_registry(manifest.get("registry"))
    lockfile = require_str("lockfile")
    _safe_path(lockfile)
    install_scripts = manifest.get("install_scripts", [])
    if not isinstance(install_scripts, list) or len(install_scripts) > 500:
        raise BundleError("manifest install_scripts must be a bounded list")
    for package_name in install_scripts:
        if (
            not isinstance(package_name, str)
            or not _PACKAGE_NAME_RE.fullmatch(package_name)
        ):
            raise BundleError(
                "manifest install_scripts contains an invalid package name",
            )

    files = manifest.get("files")
    if not isinstance(files, list) or not files:
        raise BundleError("manifest files must be a non-empty list")
    if len(files) > MAX_FILES:
        raise BundleError("manifest lists too many files")
    seen: set[str] = set()
    total = 0
    for entry in files:
        if not isinstance(entry, dict):
            raise BundleError("manifest files entries must be objects")
        path = _safe_path(entry.get("path"))
        digest = entry.get("sha256")
        if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
            raise BundleError(f"manifest sha256 for {path!r} is invalid")
        size = entry.get("size")
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            raise BundleError(f"manifest size for {path!r} is invalid")
        if path in seen:
            raise BundleError(f"manifest lists {path!r} twice")
        if path == "manifest.json":
            raise BundleError("manifest must not hash itself")
        seen.add(path)
        total += size
        if total > MAX_UNCOMPRESSED_BYTES:
            raise BundleError("bundle expands beyond the configured size limit")
    if lockfile not in seen:
        raise BundleError("manifest lockfile is missing from files")
    return manifest


def _validate_lockfile(
    raw: bytes,
    spec: CliSpec,
    version: str,
) -> None:
    try:
        lock = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BundleError(f"package-lock.json is not valid JSON: {exc}") from exc
    if not isinstance(lock, dict):
        raise BundleError("package-lock.json must be a JSON object")
    lock_version = lock.get("lockfileVersion")
    if (
        not isinstance(lock_version, int)
        or isinstance(lock_version, bool)
        or lock_version < 2
    ):
        raise BundleError("package-lock.json must be lockfileVersion >= 2")
    packages = lock.get("packages")
    if not isinstance(packages, dict):
        raise BundleError("package-lock.json has no packages map")
    entry = packages.get("node_modules/" + spec.npm_package)
    if not isinstance(entry, dict) or entry.get("version") != version:
        raise BundleError(
            "package-lock.json does not lock "
            f"{spec.npm_package}@{version}",
        )
    root = packages.get("")
    if isinstance(root, dict):
        deps = root.get("dependencies")
        if isinstance(deps, dict):
            declared = deps.get(spec.npm_package)
            if declared is not None and declared != version:
                raise BundleError(
                    "package-lock.json root dependency does not match "
                    f"{spec.npm_package}@{version}",
                )


def _extract_entry(
    zf: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    dest: Path,
    expected_sha: str,
    expected_size: int,
) -> None:
    if info.file_size != expected_size:
        raise BundleError(f"zip entry {info.filename!r} size does not match manifest")
    digest = hashlib.sha256()
    written = 0
    dest.parent.mkdir(parents=True, exist_ok=True)
    with zf.open(info) as src, open(dest, "wb") as out:
        while True:
            chunk = src.read(1 << 20)
            if not chunk:
                break
            written += len(chunk)
            if written > expected_size or written > MAX_UNCOMPRESSED_BYTES:
                raise BundleError(f"zip entry {info.filename!r} exceeds its manifest size")
            digest.update(chunk)
            out.write(chunk)
    if written != expected_size:
        raise BundleError(f"zip entry {info.filename!r} size does not match manifest")
    if digest.hexdigest() != expected_sha:
        raise BundleError(f"zip entry {info.filename!r} checksum does not match manifest")


def import_bundle(
    spec: CliSpec,
    zip_path: str | Path,
    expected_sha256: str,
) -> dict[str, Any]:
    """Validate *zip_path* and persist it as an immutable bundle.

    Returns the parsed manifest. Raises :class:`BundleConflictError` when a
    different bundle is already stored for the same CLI version.
    """
    source = Path(zip_path)
    expected = normalize_sha256(expected_sha256)
    actual = sha256_file(source)
    if actual != expected:
        raise BundleError("bundle checksum mismatch")

    try:
        zf = zipfile.ZipFile(source)
    except (OSError, zipfile.BadZipFile) as exc:
        raise BundleError(f"bundle is not a valid zip: {exc}") from exc

    with zf:
        entries: dict[str, zipfile.ZipInfo] = {}
        for info in zf.infolist():
            _check_archive_member(info)
            if info.is_dir():
                if info.filename not in ("/", ""):
                    _safe_path(info.filename.rstrip("/"))
                continue
            name = _safe_path(info.filename)
            if name in entries:
                raise BundleError(f"bundle contains duplicate entry {name!r}")
            entries[name] = info

        manifest_info = entries.get("manifest.json")
        if manifest_info is None:
            raise BundleError("bundle is missing manifest.json")
        if manifest_info.file_size > MAX_MANIFEST_BYTES:
            raise BundleError("manifest is too large")
        with zf.open(manifest_info) as fh:
            raw_manifest = fh.read(MAX_MANIFEST_BYTES + 1)
        if len(raw_manifest) > MAX_MANIFEST_BYTES:
            raise BundleError("manifest is too large")
        manifest = _validate_manifest(raw_manifest, spec)
        declared = {item["path"]: item for item in manifest["files"]}
        file_entries = set(entries) - {"manifest.json"}
        if file_entries != set(declared):
            raise BundleError("bundle contents do not match the manifest file list")

        version = manifest["version"]
        version_dir = offline_dir() / spec.id / version
        if version_dir.is_dir():
            for child in version_dir.iterdir():
                if child.name != actual:
                    raise BundleConflictError(
                        f"{spec.id}@{version} is already imported with a different "
                        "bundle checksum",
                    )
        final = version_dir / actual
        if final.is_dir():
            return manifest

        offline_dir().mkdir(parents=True, exist_ok=True)
        temp = Path(tempfile.mkdtemp(prefix=".import-", dir=offline_dir()))
        try:
            for path, meta in declared.items():
                _extract_entry(
                    zf,
                    entries[path],
                    temp / path,
                    meta["sha256"],
                    meta["size"],
                )
            (temp / "manifest.json").write_bytes(raw_manifest)
            lock_path = temp / manifest["lockfile"]
            _validate_lockfile(lock_path.read_bytes(), spec, version)
            version_dir.mkdir(parents=True, exist_ok=True)
            try:
                os.rename(temp, final)
            except OSError:
                if final.is_dir():
                    shutil.rmtree(temp, ignore_errors=True)
                    return manifest
                raise
            temp = None  # type: ignore[assignment]
        finally:
            if temp is not None:
                shutil.rmtree(temp, ignore_errors=True)
    return manifest


__all__ = [
    "BundleConflictError",
    "BundleError",
    "KIND",
    "MAX_BUNDLE_BYTES",
    "SCHEMA",
    "VERSION_RE",
    "bundle_dir",
    "detect_target",
    "import_bundle",
    "new_upload_path",
    "normalize_sha256",
    "sha256_file",
]
