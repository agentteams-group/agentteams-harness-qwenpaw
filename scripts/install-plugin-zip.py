#!/usr/bin/env python3
"""Offline/local QwenPaw plugin ZIP installer for the AgentTeams QwenPaw Harness.

This script owns the offline plugin install path that previously lived in
AgentTeams PR #1879 (`source: "local"` + AGENTTEAMS_PLUGIN_ARTIFACT_DIR):

* ZIP naming rules for module release artifacts;
* the module-key -> QwenPaw plugin-id mapping;
* single `plugin.json` id/version validation;
* installation through QwenPaw's own installer (`qwenpaw plugin install --force`)
  or its upload API (`POST /api/plugins/upload?force=true`);
* optional TeamHarness reload (`POST /api/teamharness/sync`).

The ZIP only has to be readable on the machine that runs this script. In API
mode the bytes are streamed to one selected Worker's QwenPaw API; in CLI mode
the script and ZIP run on the Worker host (or inside the Worker container).
No Controller-wide artifact directory or Controller request field is required.
Target selection, authorization and team-wide orchestration remain in
AgentTeams Core / the operator.

See docs/local-plugin-install.md for the operator guide.
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import Any, Mapping, Sequence


EXIT_ERROR = 1
EXIT_POST_INSTALL = 3

DEFAULT_MAX_ZIP_BYTES = 64 * 1024 * 1024
DEFAULT_MAX_UNCOMPRESSED_BYTES = 256 * 1024 * 1024
DEFAULT_MAX_ENTRIES = 10_000
DEFAULT_MAX_MANIFEST_BYTES = 1 * 1024 * 1024
DEFAULT_API_TIMEOUT = 120.0
DEFAULT_CLI_TIMEOUT = 300.0
DEFAULT_RELOAD_PATH = "/api/teamharness/sync"
DEFAULT_CONSOLE_PORT = 8088

TOKEN_RE = re.compile(r"^[A-Za-z0-9._-]+$")
VERSION_RE = re.compile(r"^[^\x00-\x20/\\]+$")
HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9!#$%&'*+.^_`|~-]+$")

TARBALL_SUFFIXES = (
    ".tar",
    ".tar.gz",
    ".tgz",
    ".tar.bz2",
    ".tbz2",
    ".tar.xz",
    ".txz",
)

# AgentTeams/Millforge module keys and the QwenPaw plugin id each one installs.
# Mirror of the `pluginId` field in the Millforge channel index (an omitted
# `pluginId` means module key == plugin id). Unknown modules fall back to
# module-key == plugin id, matching the Core contract; pass --plugin-id to
# override when a new adapter module is added before this table is updated.
MODULE_PLUGIN_IDS: dict[str, str] = {
    "teamharness": "teamharness",
    "agentteams-matrix": "agentteams-matrix-channel",
    "qwenpaw-qwencode-bridge": "qwen-code-bridge",
}

# Release artifacts come from two naming conventions. The first is the
# default local-source name from AgentTeams PR #1879; the others are the
# Millforge release names (`<module>-<version>.zip` for plugin modules and
# `<pluginId>-<version>.zip` for bundle modules). Explicit --artifact always
# wins.
MODULE_DEFAULT_ARTIFACT = "{module}-qwenpaw-{version}.zip"


class InstallError(Exception):
    """A user-facing failure with a documented exit code."""

    def __init__(self, message: str, exit_code: int = EXIT_ERROR) -> None:
        super().__init__(message)
        self.exit_code = exit_code


def log(message: str) -> None:
    print(f"[install-plugin-zip] {message}", file=sys.stderr, flush=True)


def _is_token(value: str) -> bool:
    return bool(TOKEN_RE.match(value)) and value not in (".", "..")


def _require_token(value: str, label: str) -> str:
    candidate = value.strip()
    if not candidate or not _is_token(candidate):
        raise InstallError(
            f"invalid {label} {value!r}: must match [A-Za-z0-9._-]+ and not be '.' or '..'"
        )
    return candidate


def _require_version(value: str, label: str = "version") -> str:
    candidate = value.strip()
    if not candidate or len(candidate) > 128 or not VERSION_RE.match(candidate):
        raise InstallError(
            f"invalid {label} {value!r}: must be 1-128 non-whitespace characters without path separators"
        )
    return candidate


def _normalize_sha256(value: str) -> str:
    candidate = value.strip().lower()
    if candidate.startswith("sha256:"):
        candidate = candidate[len("sha256:") :].strip()
    if len(candidate) != 64 or not re.fullmatch(r"[0-9a-f]{64}", candidate):
        raise InstallError(
            f"invalid --sha256 {value!r}: expected 64 hexadecimal characters (optionally prefixed by sha256:)"
        )
    return candidate


@dataclasses.dataclass(frozen=True)
class ArchiveInfo:
    zip_path: Path
    artifact_name: str
    data: bytes
    sha256: str
    plugin_id: str
    version: str
    name: str
    manifest: dict[str, Any]
    package_root: str
    entries: tuple[str, ...]


def _normalize_entry_name(name: str) -> str:
    """Validate one archive path and return its canonical relative POSIX form."""
    if not name or "\x00" in name:
        raise InstallError("unsafe plugin archive path: empty name or NUL byte")
    if "\\" in name:
        raise InstallError(
            f"unsafe plugin archive path {name!r}: backslash path separators are not accepted"
        )
    if name.startswith("/") or re.match(r"^[A-Za-z]:", name):
        raise InstallError(f"unsafe plugin archive path {name!r}: absolute paths are not accepted")
    while name.startswith("./"):
        name = name[2:]
    parts = [part for part in name.split("/") if part != ""]
    if any(part == ".." for part in parts):
        raise InstallError(f"unsafe plugin archive path {name!r}: path traversal is not accepted")
    if any(part == "." for part in parts):
        raise InstallError(f"unsafe plugin archive path {name!r}: '.' components are not accepted")
    return "/".join(parts)


def _looks_like_tarball(name: str, data: bytes) -> bool:
    lower = name.lower()
    if any(lower.endswith(suffix) for suffix in TARBALL_SUFFIXES):
        return True
    if data.startswith(b"\x1f\x8b") or data.startswith(b"BZh"):
        return True
    if data.startswith(b"\xfd7zXZ\x00"):
        return True
    if len(data) >= 262 and data[257:262] == b"ustar":
        return True
    return False


def _find_manifest_entry(
    archive: zipfile.ZipFile,
    entries: Sequence[tuple[str, zipfile.ZipInfo]],
) -> tuple[str, zipfile.ZipInfo, str]:
    """Locate the single plugin.json and the package root it defines."""
    files = [(name, info) for name, info in entries if not info.is_dir()]
    file_names = [name for name, _ in files]
    root = [name for name in file_names if name == "plugin.json"]
    wrapped = [
        name for name in file_names if name.count("/") == 1 and name.endswith("/plugin.json")
    ]
    candidates = root + wrapped
    if candidates:
        if len(candidates) != 1:
            raise InstallError(
                "plugin archive must contain exactly one plugin.json at the archive root or in "
                f"a single wrapping directory; found {len(candidates)}: {', '.join(sorted(candidates))}"
            )
        manifest_name = candidates[0]
        package_root = "" if manifest_name == "plugin.json" else manifest_name.rsplit("/", 1)[0]
    else:
        # Tolerate a deeply nested single root (for example a release zip
        # wrapped twice). Any plugin.json beside the root manifest was already
        # ignored above, so only an unambiguous archive takes this path.
        deep = [name for name in file_names if name.endswith("/plugin.json")]
        if len(deep) != 1:
            raise InstallError(
                "plugin archive must contain exactly one plugin.json (at the archive root or "
                "inside a wrapping directory); found "
                + (str(len(deep)) if deep else "none")
            )
        manifest_name = deep[0]
        package_root = manifest_name.rsplit("/", 1)[0]
    manifest_info = next(info for name, info in files if name == manifest_name)
    return manifest_name, manifest_info, package_root


def inspect_zip(
    zip_path: Path,
    *,
    artifact_name: str,
    expected_plugin_id: str | None,
    expected_version: str | None,
    expected_sha256: str | None,
    max_zip_bytes: int = DEFAULT_MAX_ZIP_BYTES,
    max_uncompressed_bytes: int = DEFAULT_MAX_UNCOMPRESSED_BYTES,
    max_entries: int = DEFAULT_MAX_ENTRIES,
    max_manifest_bytes: int = DEFAULT_MAX_MANIFEST_BYTES,
) -> ArchiveInfo:
    """Read, hash, and validate a plugin ZIP before any installer runs."""
    if not zip_path.exists():
        raise InstallError(f"plugin ZIP not found: {zip_path}")
    if not zip_path.is_file():
        raise InstallError(f"plugin ZIP is not a regular file: {zip_path}")

    lower_name = zip_path.name.lower()
    if any(lower_name.endswith(suffix) for suffix in TARBALL_SUFFIXES):
        raise InstallError(
            f"unsupported tarball {zip_path.name}: QwenPaw plugins must be packaged as .zip archives "
            "(tarballs are only for runtime-neutral module bundles)"
        )
    if not zip_path.name.endswith(".zip"):
        raise InstallError(f"plugin artifact must be a .zip file: {zip_path.name}")

    size = zip_path.stat().st_size
    if size == 0:
        raise InstallError(f"plugin ZIP is empty: {zip_path}")
    if size > max_zip_bytes:
        raise InstallError(
            f"plugin ZIP is too large: {size} bytes exceeds the {max_zip_bytes}-byte limit"
        )
    data = zip_path.read_bytes()
    if len(data) > max_zip_bytes:
        raise InstallError(
            f"plugin ZIP is too large: {len(data)} bytes exceeds the {max_zip_bytes}-byte limit"
        )
    if _looks_like_tarball(zip_path.name, data):
        raise InstallError(
            f"unsupported tarball or compressed archive: {zip_path.name}; pass a QwenPaw plugin .zip"
        )
    if not zipfile.is_zipfile(io.BytesIO(data)):
        raise InstallError(f"not a valid ZIP archive: {zip_path}")

    digest = hashlib.sha256(data).hexdigest()
    if expected_sha256 is not None and not hmac.compare_digest(digest, expected_sha256):
        raise InstallError(
            f"sha256 mismatch for {zip_path.name}: expected {expected_sha256}, computed {digest}"
        )

    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except (zipfile.BadZipFile, OSError) as exc:
        raise InstallError(f"not a valid ZIP archive: {zip_path} ({exc})") from None
    with archive:
        infos = archive.infolist()
        if not infos:
            raise InstallError(f"plugin ZIP contains no entries: {zip_path}")
        if len(infos) > max_entries:
            raise InstallError(
                f"plugin ZIP contains too many entries: {len(infos)} exceeds the {max_entries} limit"
            )
        entries: list[tuple[str, zipfile.ZipInfo]] = []
        seen: set[str] = set()
        total_uncompressed = 0
        for info in infos:
            normalized = _normalize_entry_name(info.filename)
            if info.flag_bits & 0x1:
                raise InstallError(f"unsupported encrypted plugin archive entry: {info.filename!r}")
            mode = info.external_attr >> 16
            if mode:
                file_type = stat.S_IFMT(mode)
                if stat.S_ISLNK(mode):
                    raise InstallError(
                        f"unsafe plugin archive entry {info.filename!r}: symbolic links are not accepted"
                    )
                if file_type not in (0, stat.S_IFREG, stat.S_IFDIR):
                    raise InstallError(
                        f"unsupported plugin archive entry type: {info.filename!r}"
                    )
            if not normalized:
                if not info.is_dir():
                    raise InstallError(f"unsafe plugin archive path: {info.filename!r}")
                continue
            if normalized in seen:
                raise InstallError(f"duplicate plugin archive entry: {info.filename!r}")
            seen.add(normalized)
            total_uncompressed += info.file_size
            if total_uncompressed > max_uncompressed_bytes:
                raise InstallError(
                    f"plugin ZIP expands beyond the {max_uncompressed_bytes}-byte safety limit"
                )
            if not info.is_dir():
                entries.append((normalized, info))

        manifest_name, manifest_info, package_root = _find_manifest_entry(archive, entries)
        if manifest_info.file_size > max_manifest_bytes:
            raise InstallError(
                f"plugin.json is too large: {manifest_info.file_size} bytes exceeds the "
                f"{max_manifest_bytes}-byte limit"
            )
        try:
            with archive.open(manifest_info, "r") as handle:
                manifest_bytes = handle.read(max_manifest_bytes + 1)
        except Exception as exc:
            raise InstallError(f"failed to read plugin.json from {zip_path}: {exc}") from None
        if len(manifest_bytes) > max_manifest_bytes:
            raise InstallError(
                f"plugin.json is too large: exceeds the {max_manifest_bytes}-byte limit"
            )
    try:
        manifest = json.loads(manifest_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise InstallError(f"plugin.json is not valid UTF-8 JSON: {exc}") from None
    if not isinstance(manifest, dict):
        raise InstallError("plugin.json must be a JSON object")

    plugin_id = manifest.get("id")
    if not isinstance(plugin_id, str) or not plugin_id:
        raise InstallError("plugin.json must contain a non-empty string 'id'")
    if not _is_token(plugin_id):
        raise InstallError(
            f"plugin.json 'id' {plugin_id!r} is unsafe: must match [A-Za-z0-9._-]+ and not be '.' or '..'"
        )
    version = manifest.get("version")
    if not isinstance(version, str) or not version:
        raise InstallError("plugin.json must contain a non-empty string 'version'")
    if len(version) > 128 or not VERSION_RE.match(version):
        raise InstallError(
            f"plugin.json 'version' {version!r} is invalid: must be 1-128 non-whitespace "
            "characters without path separators"
        )
    raw_name = manifest.get("name")
    name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else plugin_id

    if expected_plugin_id is not None and plugin_id != expected_plugin_id:
        raise InstallError(
            f"plugin identity mismatch: archive plugin.json id is {plugin_id!r}, expected "
            f"{expected_plugin_id!r} (check --module mapping or --plugin-id)"
        )
    if expected_version is not None and version != expected_version:
        raise InstallError(
            f"plugin version mismatch: archive plugin.json version is {version!r}, expected "
            f"{expected_version!r} (check --version and the artifact name)"
        )

    return ArchiveInfo(
        zip_path=zip_path,
        artifact_name=artifact_name,
        data=data,
        sha256=digest,
        plugin_id=plugin_id,
        version=version,
        name=name,
        manifest=manifest,
        package_root=package_root,
        entries=tuple(name for name, _ in entries),
    )


def extract_archive(archive_info: ArchiveInfo, target_dir: Path) -> Path:
    """Safely extract the validated ZIP and return the plugin package directory."""
    target_root = target_dir.resolve()
    target_root.mkdir(parents=True, exist_ok=True)
    written_total = 0
    file_names = set(archive_info.entries)
    with zipfile.ZipFile(io.BytesIO(archive_info.data)) as archive:
        for info in archive.infolist():
            normalized = _normalize_entry_name(info.filename)
            if not normalized:
                continue
            if info.is_dir():
                directory = (target_root / normalized).resolve()
                try:
                    directory.relative_to(target_root)
                except ValueError:
                    raise InstallError(f"unsafe plugin archive path: {info.filename!r}") from None
                directory.mkdir(parents=True, exist_ok=True)
                continue
            # Reject file-vs-directory prefix conflicts before touching disk.
            parts = normalized.split("/")
            for depth in range(1, len(parts)):
                prefix = "/".join(parts[:depth])
                if prefix in file_names:
                    raise InstallError(
                        f"conflicting plugin archive entries: {prefix!r} is both a file and a directory"
                    )
            destination = (target_root / normalized).resolve()
            try:
                destination.relative_to(target_root)
            except ValueError:
                raise InstallError(f"unsafe plugin archive path: {info.filename!r}") from None
            destination.parent.mkdir(parents=True, exist_ok=True)
            try:
                with archive.open(info, "r") as source, destination.open("wb") as output:
                    while True:
                        chunk = source.read(1024 * 1024)
                        if not chunk:
                            break
                        written_total += len(chunk)
                        if written_total > DEFAULT_MAX_UNCOMPRESSED_BYTES:
                            raise InstallError(
                                f"plugin ZIP expands beyond the {DEFAULT_MAX_UNCOMPRESSED_BYTES}-byte "
                                "safety limit"
                            )
                        output.write(chunk)
            except InstallError:
                raise
            except Exception as exc:
                raise InstallError(f"failed to extract {info.filename!r}: {exc}") from None
            mode = (info.external_attr >> 16) & 0o777
            if mode:
                try:
                    os.chmod(destination, mode | 0o600)
                except OSError:
                    pass
    package_dir = target_root if not archive_info.package_root else target_root / archive_info.package_root
    manifest_path = package_dir / "plugin.json"
    if not manifest_path.is_file():
        raise InstallError(f"extracted plugin package has no plugin.json at {package_dir}")
    return package_dir


def candidate_artifact_names(
    module: str, version: str, plugin_id: str
) -> tuple[str, ...]:
    """Return artifact names to try, in documented precedence order."""
    candidates = (
        MODULE_DEFAULT_ARTIFACT.format(module=module, version=version),
        f"{module}-{version}.zip",
        f"{plugin_id}-{version}.zip",
        f"{module}-qwenpaw.zip",
    )
    seen: set[str] = set()
    ordered: list[str] = []
    for candidate in candidates:
        if candidate not in seen:
            seen.add(candidate)
            ordered.append(candidate)
    return tuple(ordered)


@dataclasses.dataclass(frozen=True)
class ResolvedSource:
    zip_path: Path
    artifact_name: str
    module: str | None
    expected_plugin_id: str | None
    expected_version: str | None
    directory_candidates: tuple[str, ...] = ()


def resolve_source(args: argparse.Namespace) -> ResolvedSource:
    """Resolve either a direct --zip path or a module release artifact."""
    module: str | None = None
    if args.module:
        module = _require_token(args.module, "module")
    plugin_id_override: str | None = None
    if args.plugin_id:
        plugin_id_override = _require_token(args.plugin_id, "pluginId")
    expected_version: str | None = None
    if args.version:
        expected_version = _require_version(args.version, "version")

    if args.zip_path and args.artifact_dir:
        raise InstallError("--zip and --artifact-dir are mutually exclusive")
    if args.artifact and not args.artifact_dir:
        raise InstallError("--artifact can only be used with --artifact-dir")
    if args.zip_path:
        if args.artifact:
            raise InstallError("--artifact is only valid with --artifact-dir")
        raw_path = Path(args.zip_path).expanduser()
        try:
            zip_path = raw_path.resolve()
        except OSError as exc:
            raise InstallError(f"cannot resolve plugin ZIP {args.zip_path!r}: {exc}") from None
        artifact_name = zip_path.name
        if not artifact_name.endswith(".zip"):
            if any(artifact_name.lower().endswith(suffix) for suffix in TARBALL_SUFFIXES):
                raise InstallError(
                    f"unsupported tarball {artifact_name}: QwenPaw plugins must be packaged as .zip archives"
                )
            raise InstallError(f"plugin artifact must be a .zip file: {artifact_name}")
        if any(char in artifact_name for char in '"\r\n\x00'):
            raise InstallError(f"unsafe artifact filename: {artifact_name!r}")
        expected_plugin_id = plugin_id_override or (
            MODULE_PLUGIN_IDS.get(module, module) if module else None
        )
        return ResolvedSource(
            zip_path=zip_path,
            artifact_name=artifact_name,
            module=module,
            expected_plugin_id=expected_plugin_id,
            expected_version=expected_version,
        )

    if not args.artifact_dir:
        raise InstallError("either --zip PATH or --artifact-dir DIR is required")
    if not module:
        raise InstallError("--artifact-dir requires --module MODULE")
    if not expected_version:
        raise InstallError("--artifact-dir requires an explicit --version VERSION")
    # The path components under the artifact directory are module release
    # tokens, exactly as AgentTeams PR #1879 required.
    expected_version = _require_token(expected_version, "version")
    expected_plugin_id = plugin_id_override or MODULE_PLUGIN_IDS.get(module, module)
    if args.artifact:
        artifact = _require_token(args.artifact, "artifact")
        if not artifact.endswith(".zip"):
            raise InstallError(f"artifact must be a .zip file: {artifact!r}")
        candidates = (artifact,)
    else:
        candidates = candidate_artifact_names(module, expected_version, expected_plugin_id)
    root = Path(args.artifact_dir).expanduser()
    try:
        root = root.resolve()
    except OSError as exc:
        raise InstallError(f"cannot resolve artifact directory {args.artifact_dir!r}: {exc}") from None
    if not root.is_dir():
        raise InstallError(f"artifact directory not found: {root}")
    release_dir = root / module / expected_version
    existing = [name for name in candidates if (release_dir / name).exists()]
    if not existing:
        searched = ", ".join(candidates)
        raise InstallError(
            f"artifact not found under {release_dir}: tried {searched}; pass --artifact NAME"
        )
    artifact = existing[0]
    zip_path = release_dir / artifact
    if not zip_path.is_file():
        raise InstallError(f"artifact is not a regular file: {zip_path}")
    try:
        resolved_zip = zip_path.resolve()
    except OSError as exc:
        raise InstallError(f"cannot resolve artifact {zip_path}: {exc}") from None
    try:
        resolved_zip.relative_to(root)
    except ValueError:
        raise InstallError(
            f"artifact path escapes the artifact directory: {zip_path} -> {resolved_zip}"
        ) from None
    if len(existing) > 1:
        log(
            f"multiple artifacts match under {release_dir}; using {artifact} "
            f"(also present: {', '.join(existing[1:])}); pass --artifact to choose"
        )
    return ResolvedSource(
        zip_path=resolved_zip,
        artifact_name=artifact,
        module=module,
        expected_plugin_id=expected_plugin_id,
        expected_version=expected_version,
        directory_candidates=tuple(existing),
    )


def resolve_working_dir(args: argparse.Namespace) -> Path | None:
    if args.working_dir and args.worker_home:
        raise InstallError("--working-dir and --worker-home are mutually exclusive")
    if args.working_dir:
        return Path(args.working_dir).expanduser().resolve()
    if args.worker_home:
        return (Path(args.worker_home).expanduser().resolve() / ".qwenpaw")
    configured = os.environ.get("QWENPAW_WORKING_DIR", "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    return None


def default_qwenpaw_working_dir() -> Path:
    """Match QwenPaw 2.2's default working directory resolution."""
    legacy = Path("~/.copaw").expanduser()
    if legacy.exists():
        return legacy.resolve()
    return Path("~/.qwenpaw").expanduser().resolve()


def _parse_api_base(value: str) -> str:
    candidate = value.strip()
    parsed = urllib.parse.urlsplit(candidate)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise InstallError(f"invalid API base URL: {value!r} (expected http(s)://host[:port][/prefix])")
    if parsed.username is not None or parsed.password is not None:
        raise InstallError("API base URL must not contain credentials; use --token or --header")
    if parsed.query or parsed.fragment:
        raise InstallError("API base URL must not contain a query string or fragment")
    path = parsed.path.rstrip("/")
    if path.endswith("/api"):
        path = path[: -len("/api")]
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))


def _same_origin(first: str, second: str) -> bool:
    try:
        a = urllib.parse.urlsplit(first)
        b = urllib.parse.urlsplit(second)
        a_port = a.port or (443 if a.scheme == "https" else 80)
        b_port = b.port or (443 if b.scheme == "https" else 80)
    except ValueError:
        return False
    return (
        a.scheme.lower() == b.scheme.lower()
        and (a.hostname or "").lower() == (b.hostname or "").lower()
        and a_port == b_port
    )


def _runtime_api_config() -> tuple[str, str] | None:
    url = os.environ.get("QWENPAW_RUNTIME_API_URL", "").strip()
    token = os.environ.get("QWENPAW_RUNTIME_INTERNAL_TOKEN", "").strip()
    if url and token:
        return url, token
    return None


def _resolve_api_base(args: argparse.Namespace, *, allow_default: bool) -> str | None:
    if args.api_base:
        return _parse_api_base(args.api_base)
    for env_name in ("QWENPAW_API_BASE", "COPAW_API_BASE"):
        configured = os.environ.get(env_name, "").strip()
        if configured:
            return _parse_api_base(configured)
    runtime = _runtime_api_config()
    if runtime is not None:
        return _parse_api_base(runtime[0])
    if allow_default:
        port = os.environ.get("AGENTTEAMS_CONSOLE_PORT", "").strip() or str(DEFAULT_CONSOLE_PORT)
        if not port.isdigit():
            raise InstallError(f"invalid AGENTTEAMS_CONSOLE_PORT: {port!r}")
        return f"http://127.0.0.1:{port}"
    return None


def _parse_header(raw: str) -> tuple[str, str]:
    if ":" not in raw:
        raise InstallError(f"invalid --header {raw!r}: expected 'Name: Value'")
    name, value = raw.split(":", 1)
    name = name.strip()
    value = value.strip()
    if not HEADER_NAME_RE.match(name):
        raise InstallError(f"invalid header name: {name!r}")
    if "\r" in value or "\n" in value or "\x00" in value:
        raise InstallError(f"invalid value for header {name!r}: control characters are not allowed")
    if name.lower() in ("content-type", "content-length", "host"):
        raise InstallError(f"--header must not set {name!r}; the installer controls upload headers")
    return name, value


def build_headers(args: argparse.Namespace, api_base: str) -> dict[str, str]:
    headers: dict[str, str] = {}
    for raw in args.header or []:
        name, value = _parse_header(raw)
        headers[name] = value
    if args.agent_id:
        headers["X-Agent-Id"] = args.agent_id.strip()
    if args.token:
        headers["Authorization"] = f"Bearer {args.token}"
    runtime_token = args.runtime_token
    if runtime_token is None:
        runtime = _runtime_api_config()
        if runtime is not None and _same_origin(api_base, runtime[0]):
            runtime_token = runtime[1]
    if runtime_token:
        headers["X-QwenPaw-Runtime-Token"] = runtime_token
    return headers


def _loopback_host(url: str) -> bool:
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    return host in ("127.0.0.1", "localhost", "::1")


def _open_url(request: urllib.request.Request, timeout: float):
    # Mirror QwenPaw: do not route loopback API traffic through env proxies.
    handlers = [urllib.request.ProxyHandler({})] if _loopback_host(request.full_url) else []
    opener = urllib.request.build_opener(*handlers)
    return opener.open(request, timeout=timeout)


def _http_error_detail(exc: urllib.error.HTTPError) -> str:
    try:
        body = exc.read(64 * 1024)
        try:
            parsed = json.loads(body.decode("utf-8"))
            if isinstance(parsed, dict) and "detail" in parsed:
                return str(parsed["detail"])
        except (UnicodeDecodeError, json.JSONDecodeError):
            pass
        text = body.decode("utf-8", "replace").strip()
        return text[:500] or exc.reason or "request failed"
    except Exception:
        return str(exc.reason or exc)


def api_upload(
    archive_info: ArchiveInfo,
    api_base: str,
    headers: Mapping[str, str],
    timeout: float,
) -> dict[str, Any]:
    boundary = "----QwenPawPluginUpload" + secrets.token_hex(12)
    head = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{archive_info.artifact_name}"\r\n'
        "Content-Type: application/zip\r\n\r\n"
    ).encode("utf-8")
    body = head + archive_info.data + f"\r\n--{boundary}--\r\n".encode("ascii")
    upload_url = f"{api_base}/api/plugins/upload?force=true"
    request_headers = {**headers, "Content-Type": f"multipart/form-data; boundary={boundary}"}
    request = urllib.request.Request(
        upload_url, data=body, method="POST", headers=request_headers
    )
    log(f"uploading {archive_info.artifact_name} to {upload_url}")
    try:
        with _open_url(request, timeout) as response:
            status = response.status
            raw = response.read(1024 * 1024)
    except urllib.error.HTTPError as exc:
        raise InstallError(
            f"QwenPaw plugin upload failed (HTTP {exc.code}): {_http_error_detail(exc)}"
        ) from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise InstallError(f"QwenPaw plugin upload failed: {reason}") from None
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise InstallError(
            f"QwenPaw plugin upload returned a non-JSON response (HTTP {status})"
        ) from None
    if not isinstance(payload, dict):
        raise InstallError("QwenPaw plugin upload returned an unexpected response shape")
    if payload.get("loaded") is not True:
        raise InstallError(
            "QwenPaw installed the plugin but reported loaded=false; the Worker will not use it "
            "until it is loaded"
        )
    if payload.get("id") != archive_info.plugin_id or payload.get("version") != archive_info.version:
        raise InstallError(
            "QwenPaw loaded a different plugin or version than the validated archive: "
            f"reported id={payload.get('id')!r} version={payload.get('version')!r}, expected "
            f"id={archive_info.plugin_id!r} version={archive_info.version!r}"
        )
    return {
        "status": status,
        "id": payload.get("id"),
        "version": payload.get("version"),
        "loaded": True,
        "message": payload.get("message"),
    }


def resolve_qwenpaw_bin(args: argparse.Namespace) -> str | None:
    if args.qwenpaw_bin:
        return args.qwenpaw_bin
    found = shutil.which("qwenpaw")
    if found:
        return found
    sibling = Path(sys.executable).with_name("qwenpaw")
    if sibling.is_file():
        return str(sibling)
    return None


def cli_install(
    archive_info: ArchiveInfo,
    qwenpaw_bin: str,
    working_dir: Path | None,
    timeout: float,
) -> dict[str, Any]:
    env = dict(os.environ)
    if working_dir is not None:
        env["QWENPAW_WORKING_DIR"] = str(working_dir)
    with tempfile.TemporaryDirectory(prefix="qwenpaw-local-plugin-") as tmp:
        package_dir = extract_archive(archive_info, Path(tmp))
        command = [qwenpaw_bin, "plugin", "install", str(package_dir), "--force"]
        log("running " + " ".join(command))
        try:
            completed = subprocess.run(
                command,
                env=env,
                text=True,
                capture_output=True,
                timeout=timeout,
                check=False,
            )
        except FileNotFoundError:
            raise InstallError(f"qwenpaw CLI not found: {qwenpaw_bin}") from None
        except PermissionError:
            raise InstallError(f"qwenpaw CLI is not executable: {qwenpaw_bin}") from None
        except subprocess.TimeoutExpired:
            raise InstallError(f"qwenpaw plugin install timed out after {timeout:g}s") from None
    if completed.stdout.strip():
        log("qwenpaw: " + completed.stdout.strip().replace("\n", " | "))
    if completed.stderr.strip():
        log("qwenpaw stderr: " + completed.stderr.strip().replace("\n", " | "))
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip()
        raise InstallError(
            f"qwenpaw plugin install failed with exit code {completed.returncode}"
            + (f": {detail[-1000:]}" if detail else ""),
        )
    return {
        "qwenpaw_bin": qwenpaw_bin,
        "command": ["qwenpaw", "plugin", "install", "<extracted-plugin-dir>", "--force"],
        "returncode": completed.returncode,
    }


def verify_persisted_install(working_dir: Path, archive_info: ArchiveInfo) -> dict[str, Any]:
    target_dir = working_dir / "plugins" / archive_info.plugin_id
    manifest_path = target_dir / "plugin.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise InstallError(
            f"install reported success but persisted plugin manifest is missing: {manifest_path}",
            EXIT_POST_INSTALL,
        ) from None
    except (OSError, ValueError) as exc:
        raise InstallError(
            f"install reported success but persisted plugin manifest is unreadable ({manifest_path}): {exc}",
            EXIT_POST_INSTALL,
        ) from None
    installed_id = manifest.get("id") if isinstance(manifest, dict) else None
    installed_version = manifest.get("version") if isinstance(manifest, dict) else None
    if installed_id != archive_info.plugin_id or installed_version != archive_info.version:
        raise InstallError(
            "install reported success but the persisted plugin does not match the archive: "
            f"{manifest_path} has id={installed_id!r} version={installed_version!r}, expected "
            f"id={archive_info.plugin_id!r} version={archive_info.version!r}",
            EXIT_POST_INSTALL,
        )
    return {"target_dir": str(target_dir), "version": installed_version}


def api_verify(
    api_base: str,
    headers: Mapping[str, str],
    archive_info: ArchiveInfo,
    timeout: float,
) -> dict[str, Any]:
    url = f"{api_base}/api/plugins"
    request = urllib.request.Request(url, method="GET", headers=dict(headers))
    try:
        with _open_url(request, timeout) as response:
            raw = response.read(1024 * 1024)
    except urllib.error.HTTPError as exc:
        raise InstallError(
            f"plugin is installed, but GET {url} failed (HTTP {exc.code}): {_http_error_detail(exc)}",
            EXIT_POST_INSTALL,
        ) from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise InstallError(
            f"plugin is installed, but GET {url} failed: {reason}", EXIT_POST_INSTALL
        ) from None
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise InstallError(
            f"plugin is installed, but GET {url} returned non-JSON", EXIT_POST_INSTALL
        ) from None
    entries = payload.get("plugins") if isinstance(payload, dict) else payload
    if not isinstance(entries, list):
        raise InstallError(
            f"plugin is installed, but GET {url} returned an unexpected response shape",
            EXIT_POST_INSTALL,
        )
    match = next(
        (
            entry
            for entry in entries
            if isinstance(entry, dict) and entry.get("id") == archive_info.plugin_id
        ),
        None,
    )
    if match is None:
        raise InstallError(
            f"plugin is installed, but GET {url} does not list {archive_info.plugin_id!r}",
            EXIT_POST_INSTALL,
        )
    if match.get("version") != archive_info.version:
        raise InstallError(
            f"plugin is installed, but GET {url} reports version {match.get('version')!r}, "
            f"expected {archive_info.version!r}",
            EXIT_POST_INSTALL,
        )
    if match.get("loaded") is False:
        raise InstallError(
            f"plugin is installed, but GET {url} reports loaded=false for {archive_info.plugin_id!r}",
            EXIT_POST_INSTALL,
        )
    return {"url": url, "id": match.get("id"), "version": match.get("version"), "loaded": match.get("loaded")}


def resolve_reload(
    args: argparse.Namespace,
    archive_info: ArchiveInfo,
    api_base: str | None,
) -> str | None:
    if not args.reload and not args.reload_path and not args.reload_url:
        return None
    if args.reload_url and args.reload_path:
        raise InstallError("--reload-url and --reload-path are mutually exclusive")
    if args.reload_url:
        parsed = urllib.parse.urlsplit(args.reload_url)
        if parsed.scheme in ("http", "https") and parsed.netloc:
            if parsed.username is not None or parsed.password is not None:
                raise InstallError("--reload-url must not contain credentials; use --token or --header")
            return args.reload_url
        if args.reload_url.startswith("/"):
            path = args.reload_url
        else:
            raise InstallError("--reload-url must be an http(s) URL or an absolute path starting with '/'")
    elif args.reload_path:
        path = args.reload_path
    else:
        if archive_info.plugin_id != "teamharness":
            raise InstallError(
                "--reload defaults to /api/teamharness/sync, which is only registered by the "
                f"teamharness plugin; {archive_info.plugin_id!r} is hot-loaded by QwenPaw and needs "
                "no reload, or pass --reload-url/--reload-path for another endpoint"
            )
        path = DEFAULT_RELOAD_PATH
    if not path.startswith("/") or ".." in path.split("/") or "?" in path or "#" in path:
        raise InstallError(f"invalid reload path: {path!r}")
    if api_base is None:
        raise InstallError("reload requires --api-base or a configured QwenPaw API base")
    return f"{api_base}{path}"


def post_reload(url: str, headers: Mapping[str, str], timeout: float) -> dict[str, Any]:
    request = urllib.request.Request(url, data=b"", method="POST", headers=dict(headers))
    log(f"triggering reload POST {url}")
    try:
        with _open_url(request, timeout) as response:
            status = response.status
            raw = response.read(1024 * 1024)
    except urllib.error.HTTPError as exc:
        raise InstallError(
            f"plugin is installed, but reload POST {url} failed (HTTP {exc.code}): "
            f"{_http_error_detail(exc)}",
            EXIT_POST_INSTALL,
        ) from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise InstallError(
            f"plugin is installed, but reload POST {url} failed: {reason}",
            EXIT_POST_INSTALL,
        ) from None
    if raw.strip():
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            payload = None
        if isinstance(payload, dict) and payload.get("ok") is False:
            raise InstallError(
                f"plugin is installed, but reload POST {url} reported ok=false: {payload}",
                EXIT_POST_INSTALL,
            )
    else:
        payload = None
    return {"url": url, "status": status, "ok": True, "response": payload}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="install-plugin-zip.py",
        description=("Offline/local QwenPaw plugin ZIP installer. Validates the archive and "
                     "installs it through QwenPaw's own installer or upload API, then optionally "
                     "triggers a TeamHarness reload."),
        epilog=(
            "Examples:\n"
            "  # running worker via QwenPaw upload API (ZIP only on the operator host)\n"
            "  install-plugin-zip.py --zip qwenpaw-qwencode-bridge-0.4.0.zip \\\n"
            "      --module qwenpaw-qwencode-bridge --version 0.4.0 \\\n"
            "      --api-base http://127.0.0.1:8088 --agent-id worker-a\n"
            "  # offline on the worker host / pod (QwenPaw stopped or running)\n"
            "  install-plugin-zip.py --artifact-dir /releases \\\n"
            "      --module qwenpaw-qwencode-bridge --version 0.4.0 \\\n"
            "      --worker-home /root/manager-workspace --cli\n"
            "  # validate only\n"
            "  install-plugin-zip.py --zip qwen-code-bridge-0.4.0.zip --dry-run --json\n"
            "\nExit codes: 0 success; 1 validation/install error; 2 usage error; "
            "3 installed but verification/reload failed."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    source = parser.add_argument_group("plugin source")
    source.add_argument("--zip", dest="zip_path", metavar="PATH", help="local QwenPaw plugin ZIP")
    source.add_argument(
        "--artifact-dir",
        metavar="DIR",
        help="release root containing <module>/<version>/<artifact> (for example a copy of Millforge releases/)",
    )
    source.add_argument("--module", metavar="MODULE", help="AgentTeams/Millforge module key (enables pluginId mapping and artifact naming)")
    source.add_argument("--version", metavar="VERSION", help="expected plugin version (required with --artifact-dir)")
    source.add_argument("--plugin-id", metavar="ID", help="expected QwenPaw plugin id (defaults to module mapping / manifest id)")
    source.add_argument("--artifact", metavar="NAME", help="explicit artifact filename under --artifact-dir")
    source.add_argument("--sha256", metavar="HEX", help="expected SHA-256 of the ZIP (optional; also accepts sha256:<hex>)")

    transport = parser.add_argument_group("installation target")
    transport.add_argument("--mode", choices=("auto", "cli", "api"), help="installation transport (default: auto)")
    transport.add_argument("--cli", action="store_true", help="force QwenPaw CLI transport (qwenpaw plugin install --force)")
    transport.add_argument("--api-base", metavar="URL", help="QwenPaw API base for upload/verify/reload (e.g. http://127.0.0.1:8088)")
    transport.add_argument("--working-dir", metavar="DIR", help="QwenPaw working dir (QWENPAW_WORKING_DIR); plugins land in DIR/plugins")
    transport.add_argument("--worker-home", metavar="DIR", help="worker home; implies QWENPAW_WORKING_DIR=DIR/.qwenpaw")
    transport.add_argument("--qwenpaw-bin", metavar="PATH", help="qwenpaw executable for --cli (default: PATH or sys.executable sibling)")
    transport.add_argument("--timeout", type=float, default=DEFAULT_API_TIMEOUT, metavar="SECONDS", help=f"HTTP timeout (default {DEFAULT_API_TIMEOUT:g})")
    transport.add_argument("--cli-timeout", type=float, default=DEFAULT_CLI_TIMEOUT, metavar="SECONDS", help=f"CLI timeout (default {DEFAULT_CLI_TIMEOUT:g})")

    auth = parser.add_argument_group("authorization for API calls")
    auth.add_argument("--agent-id", metavar="ID", help="send X-Agent-Id (agent-scoped QwenPaw API)")
    auth.add_argument("--token", metavar="TOKEN", help="send Authorization: Bearer TOKEN (QwenPaw console auth)")
    auth.add_argument("--runtime-token", metavar="TOKEN", help="send X-QwenPaw-Runtime-Token (managed runtime); defaults to QWENPAW_RUNTIME_INTERNAL_TOKEN only for the same origin as QWENPAW_RUNTIME_API_URL")
    auth.add_argument("--header", action="append", metavar="'Name: Value'", help="extra HTTP header (repeatable)")

    post = parser.add_argument_group("post-install checks")
    post.add_argument("--verify-api", action="store_true", help="after install, GET /api/plugins and verify id/version/loaded")
    post.add_argument("--reload", action="store_true", help="after install, POST the TeamHarness reload endpoint (/api/teamharness/sync by default)")
    post.add_argument("--reload-path", metavar="PATH", help="reload endpoint path joined to the API base (implies --reload)")
    post.add_argument("--reload-url", metavar="URL", help="absolute reload URL or path (implies --reload)")

    output = parser.add_argument_group("output")
    output.add_argument("--dry-run", action="store_true", help="validate and print the plan without installing or calling the API")
    output.add_argument("--json", action="store_true", help="print a machine-readable JSON result to stdout (logs stay on stderr)")
    return parser


def _format_plan(result: dict[str, Any]) -> str:
    plugin = result["plugin"]
    lines = []
    if result["dry_run"]:
        lines.append(f"dry-run: would install {plugin['id']} {plugin['version']} via {result['transport']}")
    else:
        lines.append(f"installed {plugin['id']} {plugin['version']} via {result['transport']}")
    lines.append(f"artifact: {result['source']['zip']} ({result['source']['size']} bytes, sha256 {result['source']['sha256']})")
    if result.get("api"):
        lines.append(f"api base: {result['api']['base']}")
    if result.get("cli"):
        cli_bin = result["cli"].get("qwenpaw_bin") or "(not found; required for a real install)"
        lines.append(f"qwenpaw cli: {cli_bin}")
    if result.get("target_dir"):
        lines.append(f"persisted plugin: {result['target_dir']}")
    if result.get("verify"):
        lines.append("verify: ok")
    if result.get("reload"):
        if result["dry_run"]:
            lines.append(f"reload: {result['reload']['url']} (planned; not called in dry-run)")
        else:
            lines.append(f"reload: {result['reload']['url']} ok")
    return "\n".join(lines)


def run(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    if args.cli and args.mode and args.mode != "cli":
        raise InstallError("--cli conflicts with --mode " + args.mode)
    mode = "cli" if args.cli else (args.mode or "auto")
    if args.working_dir and args.worker_home:
        raise InstallError("--working-dir and --worker-home are mutually exclusive")
    if args.timeout <= 0 or args.cli_timeout <= 0:
        raise InstallError("--timeout and --cli-timeout must be positive")

    source = resolve_source(args)
    expected_sha256 = _normalize_sha256(args.sha256) if args.sha256 else None
    archive_info = inspect_zip(
        source.zip_path,
        artifact_name=source.artifact_name,
        expected_plugin_id=source.expected_plugin_id,
        expected_version=source.expected_version,
        expected_sha256=expected_sha256,
    )
    working_dir = resolve_working_dir(args)
    explicit_api_base = bool(args.api_base) or any(
        os.environ.get(name, "").strip() for name in ("QWENPAW_API_BASE", "COPAW_API_BASE")
    )
    runtime = _runtime_api_config()
    if mode == "auto":
        transport = "api" if (explicit_api_base or runtime is not None) else "cli"
    else:
        transport = mode
    api_base = _resolve_api_base(args, allow_default=(transport == "api" or args.reload or args.reload_path or args.reload_url or args.verify_api))
    if transport == "api" and api_base is None:
        raise InstallError("API transport requires --api-base or QWENPAW_API_BASE")
    headers = build_headers(args, api_base or "")
    reload_url = resolve_reload(args, archive_info, api_base)
    qwenpaw_bin = resolve_qwenpaw_bin(args) if transport == "cli" else None
    if transport == "cli" and qwenpaw_bin is None and not args.dry_run:
        raise InstallError(
            "qwenpaw CLI not found (pass --qwenpaw-bin, add it to PATH, or use --api-base/--mode api)"
        )
    target_dir = None
    if working_dir is not None:
        target_dir = str(working_dir / "plugins" / archive_info.plugin_id)
    elif transport == "cli":
        target_dir = str(default_qwenpaw_working_dir() / "plugins" / archive_info.plugin_id)

    result: dict[str, Any] = {
        "ok": True,
        "dry_run": bool(args.dry_run),
        "transport": transport,
        "source": {
            "zip": str(source.zip_path),
            "artifact": archive_info.artifact_name,
            "sha256": archive_info.sha256,
            "size": len(archive_info.data),
        },
        "module": source.module,
        "plugin": {
            "id": archive_info.plugin_id,
            "version": archive_info.version,
            "name": archive_info.name,
        },
        "expected": {
            "plugin_id": source.expected_plugin_id,
            "version": source.expected_version,
        },
        "api": {"base": api_base, "upload_url": f"{api_base}/api/plugins/upload?force=true"} if api_base else None,
        "cli": {"qwenpaw_bin": qwenpaw_bin} if transport == "cli" else None,
        "working_dir": str(working_dir) if working_dir else None,
        "target_dir": target_dir,
        "reload": {"url": reload_url} if reload_url else None,
    }

    # Validate extraction safety and payload integrity even for --dry-run.
    with tempfile.TemporaryDirectory(prefix="qwenpaw-local-plugin-check-") as check_tmp:
        extract_archive(archive_info, Path(check_tmp))

    if args.dry_run:
        return 0, result

    if transport == "api":
        assert api_base is not None
        upload_result = api_upload(archive_info, api_base, headers, args.timeout)
        result["upload"] = upload_result
        log(f"uploaded {archive_info.plugin_id} {archive_info.version} loaded=true")
    else:
        assert qwenpaw_bin is not None
        result["cli"]["command"] = [
            qwenpaw_bin, "plugin", "install", "<extracted-plugin-dir>", "--force",
        ]
        cli_result = cli_install(archive_info, qwenpaw_bin, working_dir, args.cli_timeout)
        result["cli"].update(cli_result)
        log(f"installed {archive_info.plugin_id} {archive_info.version} through qwenpaw CLI")

    # Persisted-directory verification: always for CLI mode; for API mode only
    # when the operator explicitly identified a local working dir (for example
    # running this script on the target worker host).
    if working_dir is not None:
        verify_result = verify_persisted_install(working_dir, archive_info)
        result["verify"] = verify_result
        target_dir = verify_result["target_dir"]
        result["target_dir"] = target_dir
        log(f"verified persisted plugin at {target_dir}")
    elif transport == "cli":
        derive_dir = default_qwenpaw_working_dir()
        verify_result = verify_persisted_install(derive_dir, archive_info)
        result["verify"] = verify_result
        result["target_dir"] = verify_result["target_dir"]
        log(f"verified persisted plugin at {verify_result['target_dir']}")

    if args.verify_api:
        if api_base is None:
            raise InstallError("plugin is installed, but --verify-api requires an API base", EXIT_POST_INSTALL)
        api_verify_result = api_verify(api_base, headers, archive_info, args.timeout)
        result["verify_api"] = api_verify_result
        log(f"verified API state for {archive_info.plugin_id} {archive_info.version}")

    if reload_url:
        result["reload"] = post_reload(reload_url, headers, args.timeout)
        log(f"reload OK: {reload_url}")

    return 0, result


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        code, result = run(args)
    except InstallError as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc), "exit_code": exc.exit_code}, ensure_ascii=False))
        print(f"error: {exc}", file=sys.stderr)
        return exc.exit_code
    except KeyboardInterrupt:
        print("error: interrupted", file=sys.stderr)
        return 130
    if args.json:
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    else:
        print(_format_plan(result))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
