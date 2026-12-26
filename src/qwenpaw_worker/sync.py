"""Object-storage restore and runtime-state persistence for qwenpaw-worker."""

from __future__ import annotations

import asyncio
from contextlib import closing, contextmanager
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import threading
import tempfile
import time
from typing import Iterable, List, Optional

logger = logging.getLogger(__name__)

DEFAULT_MC_ALIAS = "agentteams"
COMPARE_CONTENT_MAX_BYTES = 20 * 1024 * 1024

# Keep at least this much free space after restoring protected files; below
# this boundary the pull fails closed before the destructive mirror starts.
PROTECTED_RESTORE_HEADROOM_BYTES = 1024 * 1024

#: Persisted push manifest (#1391): the authority for "what did we push
#: last", so a restart can tell unpushed local writes from pulled state
#: without trusting mtimes.
SYNC_STATE_VERSION = 1

SQLITE_SIDECARS = ("-wal", "-shm", "-journal")
# The image wrapper executes mc.bin, whose default config directory is .mc.bin.
_MC_CONFIG_DIRS = (".mc", ".mc.bin")

# Worker-home paths left out of object storage. These are runtime-only state
# that is regenerated on every start: the Matrix login/sync cursor, the mc
# storage alias, and the legacy top-level ``credentials/`` directory.
#
# QwenPaw's model configuration must survive container recreation, so it is
# persisted: ``.qwenpaw.secret/**`` carries the master key plus the
# (encrypted) provider records and active-model marker that define
# custom/builtin providers, and the per-workspace ``credentials.yaml``
# carries MCP credentials encrypted with the same key. Both are synced so a
# re-created container keeps its model/provider selection instead of losing
# it; only ciphertext reaches the access-controlled bucket.
_LOCAL_ONLY_PREFIXES = ("credentials", ".mc", ".mc.bin")
_LOCAL_ONLY_FILES = (
    ".qwenpaw/matrix_auth_state.json",
    ".qwenpaw/matrix_sync_token",
)
_LOCAL_ONLY_MIRROR_PATTERNS = (
    ".qwenpaw/matrix_auth_state.json",
    ".qwenpaw/matrix_sync_token",
)
# QwenPaw's native channel/agent config JSON embeds channel credentials. The
# non-secret settings are still worth keeping in storage, so these files stay
# in sync while every credential field is blanked before the bytes are
# uploaded. Only credential-bearing names are redacted: display/scaffolding
# fields such as ``card_template_key`` do not match.
_SECRET_JSON_FIELD_NAMES = frozenset({
    "token",
    "secret",
    "password",
    "passwd",
    "api_key",
    "apikey",
    "access_key",
    "secret_key",
    "private_key",
    "encrypt_key",
    "auth_key",
    "gateway_key",
    "authorization",
})
_SECRET_JSON_FIELD_SUFFIXES = (
    "_token",
    "_secret",
    "_password",
    "_passwd",
    "_api_key",
    "_apikey",
    "_access_key",
    "_secret_key",
    "_private_key",
    "_encrypt_key",
    "_auth_key",
    "_gateway_key",
)
# Model/provider configuration must survive a recreate, so credential-named
# fields inside these containers are never blanked, even when literal. The
# managed provider secrets themselves live in ``.qwenpaw.secret/providers``
# (synced raw/encrypted); these containers cover the model slots, routing and
# embedding/reranker keys that QwenPaw keeps in config.json / agent.json.
_MODEL_CONFIG_CONTAINERS = frozenset({
    "embedding_model_config",
    "reranker_config",
    "llm_routing",
    "model_providers",
    "active_model",
    "fallback_models",
    "subagent_model",
})
# Values that only *reference* an environment variable do not carry a
# credential themselves (for example ``Bearer ${ANYSEARCH_API_KEY}``); keep
# them so a restored MCP card still resolves its secret from the environment.
_SECRET_ENV_TEMPLATE_RE = re.compile(
    r"^\s*(?:(?:Bearer|Basic)\s+)?"
    r"\$\{[A-Za-z_][A-Za-z0-9_]*(?::-[^}]*)?\}\s*$"
)
_SECRET_ENV_REF_RE = re.compile(r"^\s*env:[A-Za-z_][A-Za-z0-9_]*\s*$")


def _is_local_only_path(rel: Path) -> bool:
    """Return True for runtime-only worker-home paths kept off S3."""
    rel_path = rel.as_posix()
    for prefix in _LOCAL_ONLY_PREFIXES:
        if rel_path == prefix or rel_path.startswith(f"{prefix}/"):
            return True
    return rel_path in _LOCAL_ONLY_FILES


def _is_secret_json_path(rel: Path) -> bool:
    """Return True for QwenPaw config JSON that can embed credentials."""
    if rel.as_posix() == ".qwenpaw/config.json":
        return True
    return (
        bool(rel.parts)
        and rel.parts[0] == ".qwenpaw"
        and rel.name == "agent.json"
    )


def _is_secret_json_field(key: str) -> bool:
    name = key.strip().lower()
    return name in _SECRET_JSON_FIELD_NAMES or name.endswith(
        _SECRET_JSON_FIELD_SUFFIXES
    )


def _is_secret_reference(value: str) -> bool:
    return bool(
        _SECRET_ENV_TEMPLATE_RE.match(value)
        or _SECRET_ENV_REF_RE.match(value)
    )


def _redact_secret_json_value(value: object, preserve: bool = False) -> None:
    if isinstance(value, dict):
        for key in list(value):
            child_preserve = preserve or str(key) in _MODEL_CONFIG_CONTAINERS
            if _is_secret_json_field(str(key)) and not child_preserve:
                if not (
                    isinstance(value[key], str)
                    and _is_secret_reference(value[key])
                ):
                    value[key] = ""
            else:
                _redact_secret_json_value(value[key], child_preserve)
    elif isinstance(value, list):
        for item in value:
            _redact_secret_json_value(item, preserve)


def _redact_secret_json_bytes(data: bytes) -> bytes:
    """Blank credential fields in a QwenPaw config/agent JSON document."""
    try:
        value = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError("secret-bearing JSON config is unreadable") from exc
    if not isinstance(value, (dict, list)):
        raise ValueError("secret-bearing JSON config must be an object")
    _redact_secret_json_value(value)
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _native_database(path: Path) -> bool:
    if ".qwenpaw" not in path.parts or "workspaces" not in path.parts or ".corrupt-" in path.name:
        return False
    if path.name == "history.db":
        return True
    try:
        with path.open("rb") as stream:
            return stream.read(16) == b"SQLite format 3\0"
    except OSError:
        return False


def _database_sidecar(path: Path) -> bool:
    return any(path.name.endswith(suffix) and _native_database(path.with_name(path.name[:-len(suffix)]))
               for suffix in SQLITE_SIDECARS)


@contextmanager
def _file_snapshot(path: Path, timeout: float | None = None):
    if not _native_database(path):
        yield path
        return
    deadline = time.monotonic() + (timeout if timeout is not None else 10)

    def progress(*_args):
        if time.monotonic() >= deadline:
            raise TimeoutError("native history snapshot timed out")

    with tempfile.TemporaryDirectory(prefix="qwenpaw-history-") as directory:
        target = Path(directory) / path.name
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.1)) as source:
            with closing(sqlite3.connect(target)) as snapshot:
                source.backup(snapshot, pages=256, progress=progress, sleep=0.05)
                snapshot.execute("PRAGMA journal_mode=DELETE")
                snapshot.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
                if snapshot.execute("PRAGMA quick_check").fetchone() != ("ok",):
                    raise sqlite3.DatabaseError("native history snapshot failed quick_check")
        yield target


def _file_bytes(path: Path, timeout: float | None = None) -> bytes:
    with _file_snapshot(path, timeout) as snapshot:
        return snapshot.read_bytes()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with _file_snapshot(path) as snapshot:
        with snapshot.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
    return digest.hexdigest()


def _to_text(value: object) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value or "")


def _looks_like_missing_object_error(stderr: Optional[str] | bytes) -> bool:
    text = _to_text(stderr)
    return "Object does not exist" in text or "The specified key does not exist" in text


def _mc_error_message(exc: subprocess.CalledProcessError) -> str:
    text = _to_text(exc.stderr or exc.stdout).strip()
    return text or f"mc exited with status {exc.returncode}"


def _redact_url_userinfo(value: str) -> str:
    if "://" not in value or "@" not in value:
        return value
    scheme, rest = value.split("://", 1)
    return f"{scheme}://<redacted>@{rest.split('@', 1)[1]}"


def _preview_list(values: List[str], limit: int = 20) -> List[str]:
    if len(values) <= limit:
        return values
    return [*values[:limit], f"...({len(values) - limit} more)"]


def _storage_alias() -> str:
    value = os.getenv("AGENTTEAMS_STORAGE_ALIAS", "").strip().strip("/")
    if value:
        return value
    prefix = os.getenv("AGENTTEAMS_STORAGE_PREFIX", "").strip().strip("/")
    if "/" in prefix:
        return prefix.split("/", 1)[0]
    return DEFAULT_MC_ALIAS


class FileSync:
    def __init__(
        self,
        *,
        endpoint: str,
        access_key: str,
        secret_key: str,
        bucket: str,
        worker_name: str,
        local_dir: Path,
        shared_dir: Path,
        remote_prefix: Optional[str] = None,
        shared_prefix: Optional[str] = None,
    ) -> None:
        self.endpoint = endpoint
        self.access_key = access_key
        self.secret_key = secret_key
        self.bucket = bucket
        self.worker_name = worker_name
        self.local_dir = local_dir
        self.shared_dir = shared_dir
        self.remote_prefix = (remote_prefix or f"agents/{worker_name}").strip("/")
        self.shared_prefix = (shared_prefix or "shared").strip("/")
        self.mc_alias = _storage_alias()
        self._alias_set = False
        # The manifest lives OUTSIDE the synced roots: a file inside
        # local_dir would be mirrored to the remote as worker state.
        self.sync_state_path = Path(local_dir).parent / (
            f".{worker_name}-sync-state.json"
        )
        # #1391: every local->remote push path (the blocking flush, the
        # background push_local, and the on-demand push_directories) takes
        # this lock, so the same object is never uploaded concurrently
        # from two threads.
        self._push_lock = threading.Lock()
        self._failed_pushes: set[Path] = set()

    def _secret_json_payload(self, rel: Path, path: Path) -> bytes | None:
        """Return redacted upload bytes for a credential-bearing JSON config.

        ``None`` means the file is not a secret config or needs no transform.
        Raises when a secret config cannot be parsed: uploading the raw file
        would leak its credentials, so the push fails closed instead.
        """
        if not _is_secret_json_path(rel):
            return None
        return _redact_secret_json_bytes(_file_bytes(path))

    def _mc(
        self,
        *args: str,
        check: bool = True,
        text: bool = True,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess:
        mc_bin = shutil.which("mc")
        if not mc_bin:
            raise RuntimeError("mc binary not found")
        return subprocess.run(
            [mc_bin, *args],
            check=check,
            capture_output=True,
            text=text,
            timeout=timeout,
        )

    def _upload_file(
        self,
        path: Path,
        destination: str,
        data: bytes | None,
        *,
        content: bytes | None = None,
        **kwargs,
    ) -> None:
        if content is not None:
            # Redacted config bytes must be uploaded instead of the local file;
            # keep the original filename so the object key stays unchanged.
            with tempfile.TemporaryDirectory(prefix="qwenpaw-redacted-upload-") as directory:
                snapshot = Path(directory) / path.name
                snapshot.write_bytes(content)
                self._mc("cp", str(snapshot), destination, check=True, **kwargs)
            return
        if not _native_database(path):
            self._mc("cp", str(path), destination, check=True, **kwargs)
        elif data is not None:
            with tempfile.TemporaryDirectory(prefix="qwenpaw-history-upload-") as directory:
                snapshot = Path(directory) / path.name
                snapshot.write_bytes(data)
                self._mc("cp", str(snapshot), destination, check=True, **kwargs)
        else:
            with _file_snapshot(path, kwargs.get("timeout")) as snapshot:
                self._mc("cp", str(snapshot), destination, check=True, **kwargs)

    def ensure_alias(self, timeout: float | None = None) -> None:
        if self._alias_set:
            return
        if os.getenv(f"MC_HOST_{self.mc_alias}"):
            self._alias_set = True
            logger.info("storage alias ready component=sync worker=%s mode=env", self.worker_name)
            return
        if (
            os.getenv("AGENTTEAMS_RUNTIME") == "k8s"
            and os.getenv("AGENTTEAMS_STORAGE_PROVIDER", "").strip().lower() == "oss"
        ):
            raise RuntimeError(
                f"OSS storage requires controller-issued MC_HOST_{self.mc_alias} credentials"
            )
        missing = [
            name
            for name, value in (
                ("endpoint", self.endpoint),
                ("access_key", self.access_key),
                ("secret_key", self.secret_key),
            )
            if not value
        ]
        if missing:
            raise RuntimeError(f"missing storage config: {', '.join(missing)}")

        endpoint = self.endpoint.rstrip("/")
        if not endpoint.startswith(("http://", "https://")):
            endpoint = f"http://{endpoint}"
        logger.info(
            "configuring storage alias component=sync worker=%s endpoint=%s bucket=%s",
            self.worker_name,
            _redact_url_userinfo(endpoint),
            self.bucket,
        )
        try:
            self._mc(
                "alias",
                "set",
                self.mc_alias,
                endpoint,
                self.access_key,
                self.secret_key,
                timeout=timeout,
            )
        except subprocess.CalledProcessError as exc:
            raise RuntimeError(f"configure storage alias failed: {_mc_error_message(exc)}") from None
        self._alias_set = True
        logger.info("storage alias ready component=sync worker=%s mode=static", self.worker_name)

    def _object_path(self, key: str) -> str:
        return f"{self.mc_alias}/{self.bucket}/{key.strip('/')}"

    def _cat(self, key: str) -> Optional[str]:
        self.ensure_alias()
        result = self._mc("cat", self._object_path(key), check=False)
        if result.returncode == 0:
            return result.stdout
        if _looks_like_missing_object_error(result.stderr):
            return None
        logger.debug("mc cat failed component=sync key=%s returncode=%s", key, result.returncode)
        return None

    def _snapshot_matches(self, key: str, data: bytes) -> bool | None:
        """Use size and a matching single-part content digest, otherwise read back."""
        try:
            result = self._mc("stat", "--json", self._object_path(key), check=False)
            if result.returncode:
                return None
            info = json.loads(result.stdout)
            if not isinstance(info, dict) or info.get("status") != "success" or info.get("type") != "file":
                return None
            size = info.get("size")
            if type(size) is not int or size < 0:
                return None
            if size != len(data):
                return False
            # A multipart or opaque ETag is not a content hash. Never store
            # the ETag as the manifest baseline, even on a match.
            if info.get("etag") == hashlib.md5(data, usedforsecurity=False).hexdigest():
                return True
        except (OSError, subprocess.SubprocessError, ValueError, TypeError):
            pass
        return None

    def _cat_bytes(self, key: str, timeout: float | None = None) -> Optional[bytes]:
        self.ensure_alias()
        try:
            result = self._mc("cat", self._object_path(key), check=False, text=False, timeout=timeout)
        except subprocess.TimeoutExpired:
            # #1500: a stalled read is a flush failure, not a missing
            # object — swallowing it as None would spend the rest of the
            # deadline on the upload that follows.
            raise
        except Exception as exc:
            logger.debug("mc cat failed component=sync key=%s error_type=%s", key, type(exc).__name__)
            return None
        if result.returncode == 0:
            stdout = result.stdout
            if isinstance(stdout, bytes):
                return stdout
            return _to_text(stdout).encode("utf-8")
        if _looks_like_missing_object_error(result.stderr):
            return None
        logger.debug("mc cat failed component=sync key=%s returncode=%s", key, result.returncode)
        return None

    # ---- push manifest / durability (#1391) ---------------------------

    def _root_key(self, local_dir: Path) -> str:
        base = Path(local_dir).resolve()
        if base == self.local_dir.resolve():
            return "worker"
        if base == self.shared_dir.resolve():
            return "shared"
        return f"custom:{base}"

    def _load_sync_state(self) -> dict:
        try:
            data = json.loads(self.sync_state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"version": SYNC_STATE_VERSION, "roots": {}}
        if not isinstance(data, dict):
            return {"version": SYNC_STATE_VERSION, "roots": {}}
        if not isinstance(data.get("roots"), dict):
            data["roots"] = {}
        return data

    def _save_sync_state(self, state: dict) -> None:
        try:
            self.sync_state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.sync_state_path.with_suffix(
                self.sync_state_path.suffix + ".tmp"
            )
            tmp.write_text(
                json.dumps(state, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            os.replace(tmp, self.sync_state_path)
        except OSError as exc:
            logger.warning(
                "sync manifest not written component=sync worker=%s error=%s",
                self.worker_name,
                exc,
            )

    def _record_pushed(self, root: str, rel: str, sha256: str) -> None:
        # #1391: the baseline must be the content that was actually pushed
        # (uploaded bytes, or the remote copy verified as equal), never a
        # re-read of the local file at record time — a write landing in
        # that window would be recorded as pushed and silently overwritten
        # by the next pull.
        state = self._load_sync_state()
        files = state.setdefault("roots", {}).setdefault(root, {})
        files[rel] = {
            "sha256": sha256,
            "pushed_at": time.time(),
        }
        state["updated_at"] = time.time()
        self._save_sync_state(state)

    def _protected_files(self, root: str, base: Path) -> dict:
        """Local files that changed since their last push.

        A pull must not overwrite them with the older remote copy. Only
        files the manifest already knows are considered, so a first run
        (empty manifest) still pulls normally.
        """
        state = self._load_sync_state()
        files = (state.get("roots") or {}).get(root) or {}
        if not files:
            return {}
        protected: dict = {}
        for rel, entry in files.items():
            if not isinstance(entry, dict):
                continue
            if root == "worker" and _is_local_only_path(Path(rel)):
                continue
            path = base / rel
            if not path.is_file() or path.is_symlink() or _database_sidecar(path):
                continue
            try:
                if _sha256_file(path) != entry.get("sha256"):
                    protected[rel] = _file_bytes(path)
            except OSError:
                continue
        return protected

    def _restore_protected(self, base: Path, protected: dict) -> None:
        for rel, content in protected.items():
            path = base / rel
            try:
                # With the --exclude above this is the normal case: mc never
                # touched the dirty file, so writing it again would at best
                # waste space and at worst truncate it on a full disk.
                if path.is_file() and not _native_database(path) and path.read_bytes() == content:
                    continue
            except OSError:
                pass
            tmp_path = path.with_name(
                f".{path.name}.sync-restore-{os.getpid()}"
            )
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp_path.write_bytes(content)
                os.replace(tmp_path, path)
                if _native_database(path):
                    for suffix in SQLITE_SIDECARS:
                        Path(str(path) + suffix).unlink(missing_ok=True)
            except OSError as exc:
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
                logger.warning(
                    "unpushed local write not restored component=sync "
                    "worker=%s path=%s error=%s",
                    self.worker_name,
                    rel,
                    exc,
                )
        if protected:
            logger.warning(
                "pull skipped %s unpushed local write(s) component=sync "
                "worker=%s paths=%s",
                len(protected),
                self.worker_name,
                ",".join(sorted(protected)[:10]),
            )

    def _directory_conflicts(self, directory: Path) -> List[str]:
        """Files whose local AND remote copies changed since the last push."""
        state = self._load_sync_state()
        files = (state.get("roots") or {}).get("worker") or {}
        local_root = self.local_dir.resolve()
        conflicts: List[str] = []
        for path in sorted(directory.rglob("*")):
            if not path.is_file() or path.is_symlink() or _database_sidecar(path):
                continue
            try:
                rel = path.resolve().relative_to(local_root).as_posix()
            except ValueError:
                continue
            if _is_local_only_path(Path(rel)):
                continue
            entry = files.get(rel)
            if not isinstance(entry, dict) or not entry.get("sha256"):
                continue  # never pushed: no base to conflict against
            if path.stat().st_size > COMPARE_CONTENT_MAX_BYTES:
                continue
            if _is_secret_json_path(Path(rel)):
                # The baseline is the redacted upload, not the local file
                # (which still carries the runtime token).
                local_sha = hashlib.sha256(
                    _redact_secret_json_bytes(_file_bytes(path))
                ).hexdigest()
            else:
                local_sha = _sha256_file(path)
            if local_sha == entry.get("sha256"):
                continue  # unchanged locally
            remote = self._cat_bytes(f"{self.remote_prefix}/{rel}")
            if remote is None:
                continue
            remote_sha = hashlib.sha256(remote).hexdigest()
            if (
                remote_sha != entry.get("sha256")
                and remote_sha != local_sha
            ):
                conflicts.append(path.relative_to(directory).as_posix())
        return conflicts

    def sync_status(self) -> dict:
        """Push-state snapshot: what is tracked and what is not pushed yet."""
        state = self._load_sync_state()
        roots = state.get("roots") or {}
        unpushed: List[dict] = []
        for root, base in (("worker", self.local_dir), ("shared", self.shared_dir)):
            for rel, entry in (roots.get(root) or {}).items():
                if not isinstance(entry, dict):
                    continue
                if root == "worker" and _is_local_only_path(Path(rel)):
                    continue
                path = base / rel
                if _database_sidecar(path):
                    continue
                if not path.is_file():
                    unpushed.append(
                        {"root": root, "path": rel, "status": "deleted"}
                    )
                else:
                    try:
                        changed = _sha256_file(path) != entry.get("sha256")
                    except OSError:
                        changed = True
                    if changed:
                        unpushed.append(
                            {"root": root, "path": rel, "status": "modified"}
                        )
        return {
            "version": SYNC_STATE_VERSION,
            "tracked": {root: len(files) for root, files in roots.items()},
            "unpushed": unpushed,
            "last_error": state.get("last_error"),
            "updated_at": state.get("updated_at"),
        }

    def _mirror_prefix(self, remote_prefix: str, local_dir: Path) -> None:
        local_dir.mkdir(parents=True, exist_ok=True)
        remote = f"{self.mc_alias}/{self.bucket}/{remote_prefix.strip('/')}/"
        # #1391: an overwrite mirror must not replace unpushed local work
        # with the older remote copy. Files whose content differs from the
        # last pushed manifest are captured here and restored afterwards.
        root_key = self._root_key(local_dir)
        protected = self._protected_files(root_key, local_dir)
        # Startup restore runs before the SDK opens history. Preserve every
        # retained WAL's committed state as a standalone DB before mirroring.
        for path in local_dir.rglob("*"):
            if remote_prefix == self.remote_prefix and _is_local_only_path(
                path.relative_to(local_dir),
            ):
                continue
            if path.is_file() and _native_database(path) and any(Path(str(path) + suffix).exists() for suffix in SQLITE_SIDECARS):
                protected[path.relative_to(local_dir).as_posix()] = _file_bytes(path)
        if protected:
            # The old implementation captured dirty files in memory, started
            # the destructive mirror, and only restored in ``finally``.  If
            # the mirror filled the disk, the restore write hit ENOSPC and
            # truncated the only copy.  Refuse to start in that case.
            protected_bytes = sum(len(content) for content in protected.values())
            try:
                free_bytes = shutil.disk_usage(local_dir).free
            except OSError:
                free_bytes = None
            if (
                free_bytes is not None
                and free_bytes < protected_bytes + PROTECTED_RESTORE_HEADROOM_BYTES
            ):
                raise RuntimeError(
                    "refusing destructive mirror: insufficient free space for "
                    f"{len(protected)} unpushed file(s) "
                    f"({protected_bytes} bytes required, {free_bytes} free)"
                )
        logger.info(
            "mirroring storage prefix component=sync worker=%s remote=%s local=%s"
            " protected=%s",
            self.worker_name,
            remote,
            local_dir,
            len(protected),
        )
        # Exclude dirty paths from mc itself.  Restoring from memory is only a
        # fallback for an mc implementation that ignores excludes; it must not
        # be the only thing standing between a disk-full pull and data loss.
        exclude_args: List[str] = ["--exclude", "credentials/**"]
        for name in _MC_CONFIG_DIRS:
            exclude_args.extend(("--exclude", f"{name}/**", "--exclude", f"**/{name}/**"))
        if remote_prefix == self.remote_prefix:
            import yaml
            from agentteams_workspace_prompt import workspace_prompt_enabled

            record = self._cat(f"{remote_prefix}/runtime/runtime.yaml")
            if self._workspace_prompt_enabled() or workspace_prompt_enabled(yaml.safe_load(record or "{}") or {}):
                for rel in sorted(_WORKSPACE_PROMPT_FILES):
                    exclude_args.extend(("--exclude", rel))
        for suffix in SQLITE_SIDECARS:
            exclude_args.extend(("--exclude", ".qwenpaw/workspaces/**/*" + suffix))
        if remote_prefix == self.remote_prefix:
            for pattern in _LOCAL_ONLY_MIRROR_PATTERNS:
                exclude_args.extend(("--exclude", pattern))
        for rel in sorted(protected):
            exclude_args.extend(("--exclude", rel))
        try:
            for attempt in range(3):
                try:
                    self._mc(
                        "mirror",
                        remote,
                        str(local_dir) + "/",
                        "--overwrite",
                        *exclude_args,
                    )
                    break
                except subprocess.CalledProcessError as exc:
                    if (
                        "Input reader closed pre-maturely" not in _to_text(exc.stderr)
                        or attempt == 2
                    ):
                        raise
                    logger.warning(
                        "storage mirror short read; retrying component=sync worker=%s attempt=%s",
                        self.worker_name, attempt + 2,
                    )
                    time.sleep(1)
        except subprocess.CalledProcessError as exc:
            if _looks_like_missing_object_error(exc.stderr):
                logger.info("storage prefix is empty component=sync remote=%s", remote)
                return
            raise RuntimeError(f"mirror storage failed: {_mc_error_message(exc)}") from None
        finally:
            # #1391: restore on every outcome — a partial mirror failure or
            # the empty-prefix branch must not leave the older remote copy
            # over an unpushed local write.
            self._restore_protected(local_dir, protected)
        logger.info(
            "mirrored storage prefix component=sync worker=%s remote=%s local=%s",
            self.worker_name,
            remote,
            local_dir,
        )

    def mirror_all(self) -> None:
        self.ensure_alias()
        self._mirror_prefix(self.remote_prefix, self.local_dir)
        self._mirror_prefix(self.shared_prefix, self.shared_dir)

    def mirror_prefix(self, remote_prefix: str, local_dir: Path) -> None:
        self.ensure_alias()
        self._mirror_prefix(remote_prefix, local_dir)

    def skill_versions(self) -> dict[str, str]:
        """Fingerprint each assigned package with one metadata listing per Worker."""
        self.ensure_alias()
        prefix = self._object_path(f"{self.remote_prefix}/skills/")
        listing = self._mc("ls", "--recursive", "--json", prefix, timeout=10)
        files = {}
        for line in listing.stdout.splitlines():
            entry = json.loads(line)
            if entry.get("status") != "success":
                raise RuntimeError("skill listing failed")
            if entry.get("type") != "file":
                continue
            name, _, rel = entry["key"].partition("/")
            if rel:
                files.setdefault(name, []).append((
                    rel, entry.get("etag"), entry.get("lastModified"), entry.get("size"),
                ))
        return {name: hashlib.sha256(json.dumps(sorted(items)).encode()).hexdigest()
                for name, items in files.items()}

    def pull_runtime_config(self, local_path: Path, remote_key: Optional[str] = None) -> bool:
        from worker_runtime_config import refresh_snapshot
        from qwenpaw_worker.update import MemberRuntimeConfig

        self.ensure_alias()
        key = remote_key or f"{self.remote_prefix}/runtime/runtime.yaml"

        def fetch(candidate: Path) -> None:
            result = self._mc("cp", self._object_path(key), str(candidate), check=False)
            if result.returncode == 0:
                return
            if _looks_like_missing_object_error(result.stderr):
                raise FileNotFoundError(key)
            raise RuntimeError(f"pull runtime config failed: {_mc_error_message(result)}")

        try:
            return refresh_snapshot(local_path, fetch, MemberRuntimeConfig.load) is not None
        except FileNotFoundError:
            logger.info("runtime config not found in storage component=sync key=%s", key)
            return False

    def push_paths(self, paths: Iterable[Path]) -> List[str]:
        """Persist selected worker files, raising on the first upload failure."""

        self.ensure_alias()
        pushed = []
        local_root = self.local_dir.resolve()
        workspace_prompt = self._workspace_prompt_enabled()
        for path in paths:
            if path.is_symlink() or not path.is_file() or _database_sidecar(path):
                continue
            try:
                rel = path.resolve().relative_to(local_root)
            except ValueError:
                raise ValueError(f"path is outside worker storage root: {path}") from None
            if (
                any(part in _MC_CONFIG_DIRS for part in rel.parts)
                or _is_local_only_path(rel)
                or (
                    workspace_prompt
                    and rel.as_posix() in _WORKSPACE_PROMPT_FILES
                )
            ):
                continue
            key = f"{self.remote_prefix}/{rel.as_posix()}"
            data: Optional[bytes] = None
            payload = self._secret_json_payload(rel, path)
            if payload is not None:
                data = payload
                local_sha = hashlib.sha256(data).hexdigest()
                if self._cat_bytes(key) == data:
                    self._record_pushed("worker", rel.as_posix(), local_sha)
                    continue
            elif path.stat().st_size <= COMPARE_CONTENT_MAX_BYTES:
                # #1391: snapshot the bytes before any compare or upload;
                # the baseline is derived from this content, never from a
                # re-read at record time.
                data = _file_bytes(path)
                local_sha = hashlib.sha256(data).hexdigest()
                remote = self._cat_bytes(key)
                if remote == data:
                    # #1391: the remote already holds this exact content, so
                    # the upload is a no-op — but the manifest still needs the
                    # baseline, otherwise the next local edit looks untracked
                    # and a pull may overwrite it.
                    self._record_pushed("worker", rel.as_posix(), local_sha)
                    continue
            else:
                # Large file: no content compare or post-upload read-back —
                # downloading a big object just to hash it is what the size
                # threshold exists to avoid. The pre-upload snapshot is the
                # best available baseline; a write landing during the upload
                # can still mix into the uploaded object, a known window this
                # change does not close.
                local_sha = _sha256_file(path)
            try:
                if payload is not None:
                    self._upload_file(
                        path, self._object_path(key), data, content=payload,
                    )
                else:
                    self._upload_file(path, self._object_path(key), data)
            except subprocess.CalledProcessError as exc:
                raise RuntimeError(f"persist migrated state failed: {_mc_error_message(exc)}") from None
            if data is not None:
                # #1391: bind the baseline to what the remote actually holds
                # after the upload. A local write that landed while `mc cp`
                # ran is not in the remote and must stay dirty; a failed or
                # empty read-back falls back to the pre-upload snapshot.
                remote_after = self._cat_bytes(key)
                if remote_after is not None and remote_after != data:
                    local_sha = hashlib.sha256(remote_after).hexdigest()
            pushed.append(rel.as_posix())
            self._record_pushed("worker", rel.as_posix(), local_sha)
        return pushed

    def push_directories(self, directories: Iterable[Path]) -> List[str]:
        """Persist selected worker directories with one mirror per directory."""
        # #1391: a directory push is a local->remote push path too; take
        # the same lock as flush and the background push_local so the
        # three never upload the same object concurrently.
        with self._push_lock:
            return self._push_directories_locked(directories)

    def _push_directories_locked(self, directories: Iterable[Path]) -> List[str]:
        self.ensure_alias()
        mirrored = []
        local_root = self.local_dir.resolve()
        workspace_prompt = self._workspace_prompt_enabled()
        for directory in directories:
            if not directory.is_dir() or directory.is_symlink():
                continue
            try:
                rel = directory.resolve().relative_to(local_root)
            except ValueError:
                raise ValueError(f"directory is outside worker storage root: {directory}") from None
            if (
                any(part in _MC_CONFIG_DIRS for part in rel.parts)
                or _is_local_only_path(rel)
            ):
                continue
            remote = self._object_path(f"{self.remote_prefix}/{rel.as_posix()}")
            # #1391: a directory push must not overwrite a newer remote
            # object. Files changed on both sides since the last push are
            # excluded from the mirror and reported as conflicts; the rest
            # of the directory still pushes.
            conflicts = self._directory_conflicts(directory)
            # #1391: capture each file's hash before the mirror runs so the
            # baseline is the content that gets uploaded, not a re-read
            # after the mirror (a write landing in the mirror window would
            # otherwise be recorded as pushed).
            snapshots: List[tuple[str, str]] = []
            databases: List[Path] = []
            secret_json: List[Path] = []
            excludes: List[str] = []
            for path in sorted(directory.rglob("*")):
                if not path.is_file() or path.is_symlink():
                    continue
                relative_path = path.relative_to(directory)
                rel_to_dir = relative_path.as_posix()
                if any(part in _MC_CONFIG_DIRS for part in relative_path.parts):
                    excludes.append(rel_to_dir)
                    continue
                if _is_local_only_path(rel / relative_path):
                    excludes.append(rel_to_dir)
                    continue
                if workspace_prompt and (rel / rel_to_dir).as_posix() in _WORKSPACE_PROMPT_FILES:
                    excludes.append(rel_to_dir)
                    continue
                if _is_secret_json_path(rel / relative_path):
                    # Never mirror the raw config (it carries channel tokens);
                    # push a redacted copy through push_paths after the mirror.
                    secret_json.append(path)
                    excludes.append(rel_to_dir)
                    continue
                if _native_database(path):
                    databases.append(path)
                    excludes.append(rel_to_dir)
                    continue
                if _database_sidecar(path):
                    excludes.append(rel_to_dir)
                    continue
                snapshots.append((rel_to_dir, _sha256_file(path)))
            extra_args: List[str] = []
            for pattern in [*conflicts, *excludes]:
                extra_args.extend(["--exclude", pattern])
            try:
                self._mc(
                    "mirror",
                    f"{directory}/",
                    f"{remote}/",
                    "--overwrite",
                    *extra_args,
                )
            except subprocess.CalledProcessError as exc:
                state = self._load_sync_state()
                state["last_error"] = _mc_error_message(exc)
                self._save_sync_state(state)
                raise RuntimeError(f"persist migrated state failed: {_mc_error_message(exc)}") from None
            if conflicts:
                logger.warning(
                    "push conflicts excluded component=sync worker=%s dir=%s "
                    "paths=%s",
                    self.worker_name,
                    rel.as_posix(),
                    ",".join(conflicts[:10]),
                )
            conflict_set = set(conflicts)
            for rel_to_dir, sha256 in snapshots:
                if rel_to_dir in conflict_set:
                    continue
                self._record_pushed(
                    "worker",
                    f"{rel.as_posix()}/{rel_to_dir}",
                    sha256,
                )
            self.push_paths(
                path
                for path in [*databases, *secret_json]
                if path.relative_to(directory).as_posix() not in conflict_set
            )
            mirrored.append(rel.as_posix())
        return mirrored

    # ---- blocking flush barrier (#1391) --------------------------------

    def flush(self, timeout: float | None = None) -> dict:
        """Blocking push of every pending local change; returns per-file receipts.

        Covers the same ground as ``push_local(sync, since=0)`` but runs as
        a class method under the push lock, so a flush and the background
        push loop never upload the same object concurrently.  A per-file
        failure is recorded as a receipt and does not abort the rest of
        the scan; with nothing pending the call is an idempotent no-op.

        #1500: ``timeout`` bounds the whole call — the lock wait and every
        storage command share one deadline — and ``ok`` is only true when
        nothing is left behind: a conflict or an exhausted deadline is
        reported as ``ok: false`` with ``conflicts`` / ``timedOut`` set,
        never as a bare success.
        """
        started_at = time.monotonic()
        deadline = started_at + timeout if timeout is not None else None
        if deadline is None:
            acquired = self._push_lock.acquire()
        else:
            acquired = self._push_lock.acquire(timeout=timeout)
        if not acquired:
            # The background push still holds the lock.  Report a failure
            # receipt instead of racing it on the same objects.
            return {
                "ok": False,
                "uploaded": [],
                "skipped": [],
                "errors": [
                    {
                        "path": "",
                        "error": (
                            f"flush timed out after {timeout:g}s waiting "
                            "for the background push lock"
                        ),
                    }
                ],
                "conflicts": 0,
                "timedOut": True,
                "complete": False,
                # Bounded estimate: the window is spent, so hash at most
                # a short slice instead of stalling the exit on the tree.
                "pending": self._count_dirty_files(budget=0.25),
                "lastPushAt": self._last_push_at(),
                "durationMs": max(0, int((time.monotonic() - started_at) * 1000)),
            }
        try:
            return self._flush_locked(deadline)
        finally:
            self._push_lock.release()

    def _flush_locked(self, deadline: float | None = None) -> dict:
        started_at = time.monotonic()
        uploaded: List[str] = []
        skipped: List[str] = []
        errors: List[dict] = []
        timed_out = False
        # #1500: the deadline is set in flush() before the lock wait, so
        # it covers the whole call.  The budget is shared by every
        # blocking storage command below, so each one re-reads the clock
        # right before it runs: a command that finishes inside its own
        # timeout can still push the flush total past the deadline,
        # which a timeout computed once up front would never catch.
        def storage_timeout(path_label: str) -> float | None:
            """Remaining flush budget for the next blocking storage call.

            Returns None either when there is no deadline (the call runs
            unbounded) or when the budget is exhausted; in the second
            case the incomplete outcome is recorded here and the caller
            must stop the flush instead of starting the call.
            """
            nonlocal timed_out
            if deadline is None:
                return None
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                errors.append({
                    "path": path_label,
                    "error": f"flush deadline exhausted before {path_label}",
                })
                timed_out = True
                return None
            return remaining

        call_timeout: float | None = None
        if deadline is not None:
            call_timeout = storage_timeout("storage setup")
            if call_timeout is not None:
                try:
                    self.ensure_alias(timeout=call_timeout)
                except subprocess.TimeoutExpired:
                    errors.append({
                        "path": "",
                        "error": f"storage call timed out after {call_timeout:g}s",
                    })
                    timed_out = True
        else:
            self.ensure_alias()

        local_dir = self.local_dir
        workspace_prompt = self._workspace_prompt_enabled()
        if local_dir.is_dir() and not timed_out:
            state = self._load_sync_state()
            tracked = (state.get("roots") or {}).get("worker") or {}
            for path in sorted(local_dir.rglob("*")):
                if not path.is_file() or path.is_symlink() or _database_sidecar(path):
                    continue
                try:
                    rel_path = path.relative_to(local_dir)
                except ValueError:
                    continue
                rel = rel_path.as_posix()
                if _skip_background_push(rel_path, workspace_prompt):
                    continue
                call_timeout = storage_timeout(rel)
                if deadline is not None and call_timeout is None:
                    # #1500: the shutdown window takes priority over
                    # the tail of the scan — stop before starting a
                    # file the deadline cannot cover.
                    break
                key = f"{self.remote_prefix}/{rel}"
                try:
                    data: Optional[bytes] = None
                    payload = self._secret_json_payload(rel_path, path)
                    if payload is not None:
                        data = payload
                        local_sha = hashlib.sha256(data).hexdigest()
                    elif path.stat().st_size <= COMPARE_CONTENT_MAX_BYTES:
                        # Snapshot the bytes before any compare or upload;
                        # the baseline is derived from this content, never
                        # from a re-read at record time.
                        data = _file_bytes(path, timeout=call_timeout)
                        local_sha = hashlib.sha256(data).hexdigest()
                    else:
                        # Large file: no remote download for the compare,
                        # the same rule push_local and _directory_conflicts
                        # apply via the size threshold.
                        local_sha = _sha256_file(path)
                    if data is not None:
                        call_timeout = storage_timeout(rel)
                        if deadline is not None and call_timeout is None:
                            break
                        remote = self._cat_bytes(key, timeout=call_timeout)
                        if remote == data:
                            # The remote already holds this exact content:
                            # no upload, but the manifest still needs the
                            # baseline.
                            self._record_pushed("worker", rel, local_sha)
                            skipped.append(f"unchanged:{rel}")
                            continue
                        baseline_entry = tracked.get(rel)
                        baseline = (
                            baseline_entry.get("sha256")
                            if isinstance(baseline_entry, dict)
                            else None
                        )
                        if (
                            baseline
                            and local_sha != baseline
                            and remote is not None
                            and hashlib.sha256(remote).hexdigest() != baseline
                        ):
                            # Changed on both sides since the last push:
                            # keep the newer remote object, the same rule
                            # push_directories applies via conflicts.
                            skipped.append(f"conflict:{rel}")
                            continue
                    call_timeout = storage_timeout(rel)
                    if deadline is not None and call_timeout is None:
                        break
                    if payload is not None:
                        self._upload_file(
                            path,
                            self._object_path(key),
                            data,
                            content=payload,
                            timeout=call_timeout,
                        )
                    else:
                        self._upload_file(
                            path,
                            self._object_path(key),
                            data,
                            timeout=call_timeout,
                        )
                    if data is not None:
                        call_timeout = storage_timeout(rel)
                        if deadline is not None and call_timeout is None:
                            break
                        # Bind the baseline to what the remote actually
                        # holds after the upload; a failed or empty
                        # read-back falls back to the pre-upload snapshot.
                        remote_after = self._cat_bytes(key, timeout=call_timeout)
                        if remote_after is not None and remote_after != data:
                            local_sha = hashlib.sha256(remote_after).hexdigest()
                    uploaded.append(rel)
                    self._record_pushed("worker", rel, local_sha)
                except subprocess.TimeoutExpired:
                    # #1500: one stalled storage call ends the flush —
                    # retrying the next file would only spend the
                    # remaining shutdown window on more stalls.
                    errors.append({
                        "path": rel,
                        "error": f"storage call timed out after {call_timeout:g}s",
                    })
                    timed_out = True
                    break
                except Exception as exc:
                    if isinstance(exc, subprocess.CalledProcessError):
                        message = _mc_error_message(exc)
                    else:
                        message = str(exc) or type(exc).__name__
                    errors.append({"path": rel, "error": message})

        # #1500: ok means nothing is left behind — a conflict or a
        # deadline-aborted scan is a failure even with zero errors.
        conflicts = sum(1 for item in skipped if item.startswith("conflict:"))
        pending = len(errors) + conflicts
        ok = not errors and conflicts == 0 and not timed_out
        return {
            "ok": ok,
            "uploaded": sorted(set(uploaded)),
            "skipped": sorted(skipped),
            "errors": errors,
            "conflicts": conflicts,
            "timedOut": timed_out,
            "complete": ok,
            "pending": pending,
            "lastPushAt": self._last_push_at(),
            "durationMs": max(0, int((time.monotonic() - started_at) * 1000)),
        }

    def _count_dirty_files(self, budget: float | None = None) -> int:
        """Read-only estimate of local files ahead of the push manifest.

        ``budget`` (seconds) bounds the scan. The lock-timeout path reports
        this number after the flush window is already spent, so it must not
        hash a large tree unbounded — it stops at the budget and reports
        what it has seen so far (the value is advisory, for logs).
        """
        deadline = time.monotonic() + budget if budget else None
        state = self._load_sync_state()
        files = (state.get("roots") or {}).get("worker") or {}
        local_dir = self.local_dir
        workspace_prompt = self._workspace_prompt_enabled()
        if not local_dir.is_dir():
            return 0
        count = 0
        for path in local_dir.rglob("*"):
            if deadline is not None and time.monotonic() >= deadline:
                break
            if not path.is_file() or path.is_symlink() or _database_sidecar(path):
                continue
            try:
                rel_path = path.relative_to(local_dir)
            except ValueError:
                continue
            if _skip_background_push(rel_path, workspace_prompt):
                continue
            try:
                sha = _sha256_file(path)
            except OSError:
                continue
            entry = files.get(rel_path.as_posix())
            baseline = entry.get("sha256") if isinstance(entry, dict) else None
            if baseline != sha:
                count += 1
        return count

    def _last_push_at(self) -> str:
        state = self._load_sync_state()
        timestamp = state.get("updated_at")
        if not isinstance(timestamp, (int, float)) or timestamp <= 0:
            timestamp = time.time()
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(timestamp))

    def _workspace_prompt_enabled(self) -> bool:
        from agentteams_workspace_prompt import workspace_prompt_enabled, workspace_prompt_record

        return workspace_prompt_enabled(workspace_prompt_record(self.local_dir / "runtime/runtime.yaml"))


_WORKSPACE_PROMPT_FILES = {"AGENTS.md", "SOUL.md", "IDENTITY.md"}
_WORKSPACE_PROMPT_FILES |= {f".qwenpaw/workspaces/default/{name}" for name in _WORKSPACE_PROMPT_FILES}


def _skip_background_push(
    rel: Path,
    workspace_prompt: bool = False,
) -> bool:
    rel_path = rel.as_posix()
    if _is_local_only_path(rel):
        return True
    if workspace_prompt and rel_path in _WORKSPACE_PROMPT_FILES:
        return True
    excluded_prefixes = (
        "credentials",
        "runtime",
        "skills",  # Controller-distributed packages mirrored into the native workspace.
        "shared",
        "global-shared",
        ".qwenpaw/workspaces/default/shared",
        ".qwenpaw/workspaces/default/global-shared",
        ".qwenpaw/workspaces/default/tool_result",
        ".qwenpaw/workspaces/default/file_store",
        ".qwenpaw/workspaces/default/media",
        ".qwenpaw/workspaces/default/embedding_cache",
    )
    if any(rel_path == prefix or rel_path.startswith(f"{prefix}/") for prefix in excluded_prefixes):
        return True
    excluded_dirs = {".cache", ".local", "__pycache__", "logs", *_MC_CONFIG_DIRS}
    if any(part in excluded_dirs for part in rel.parts):
        return True
    excluded_files = {".DS_Store", "qwenpaw.log", "heartbeat.json", "token_usage.json"}
    if rel.name in excluded_files:
        return True
    return rel.suffix in {".lock", ".pyc"}


def push_local(sync: FileSync, since: float = 0) -> List[str]:
    # #1391: the background push and FileSync.flush share this lock, so the
    # two never upload the same object concurrently.
    with sync._push_lock:
        return _push_local_locked(sync, since)


def _push_local_locked(sync: FileSync, since: float = 0) -> List[str]:
    pushed = []
    failed = set()
    local_dir = sync.local_dir
    if not local_dir.exists():
        return pushed

    workspace_prompt = sync._workspace_prompt_enabled()
    sync.ensure_alias()
    for path in local_dir.rglob("*"):
        if not path.is_file() or _database_sidecar(path):
            continue
        try:
            stat = path.stat()
            modified = stat.st_mtime
            if _native_database(path):
                # The shared-memory index changes on reads, without a new commit.
                for suffix in ("-wal", "-journal"):
                    try:
                        modified = max(modified, Path(str(path) + suffix).stat().st_mtime)
                    except FileNotFoundError:
                        pass
            if modified <= since and path not in sync._failed_pushes:
                continue
        except OSError:
            failed.add(path)
            continue

        rel = path.relative_to(local_dir)
        if _skip_background_push(rel, workspace_prompt):
            continue

        key = f"{sync.remote_prefix}/{rel.as_posix()}"
        try:
            data: Optional[bytes] = None
            payload = sync._secret_json_payload(rel, path)
            check_metadata = False
            if payload is not None:
                data = payload
                local_sha = hashlib.sha256(data).hexdigest()
                if sync._cat_bytes(key) == data:
                    sync._record_pushed("worker", rel.as_posix(), local_sha)
                    continue
            elif stat.st_size <= COMPARE_CONTENT_MAX_BYTES:
                # #1391: snapshot the bytes before any compare or upload;
                # the baseline is derived from this content, never from a
                # re-read at record time.
                data = _file_bytes(path)
                local_sha = hashlib.sha256(data).hexdigest()
                check_metadata = _native_database(path) or rel.as_posix() in {
                    ".qwenpaw/governance/audit.db", ".qwenpaw/governance/audit.db-wal",
                }
                matches = sync._snapshot_matches(key, data) if check_metadata else None
                if matches or (matches is None and sync._cat_bytes(key) == data):
                    # #1391: no upload needed, but the background push is the
                    # only writer that knows this content is now the remote
                    # baseline; record it so a later local edit survives the
                    # next mirror.
                    sync._record_pushed("worker", rel.as_posix(), local_sha)
                    continue
            else:
                # Large file: no content compare or post-upload read-back;
                # the pre-upload snapshot is the best available baseline
                # (a write landing during the upload is a known window
                # this change does not close).
                local_sha = _sha256_file(path)
            if payload is not None:
                sync._upload_file(
                    path, sync._object_path(key), data, content=payload,
                )
            else:
                sync._upload_file(path, sync._object_path(key), data)
            if data is not None:
                # #1391: bind the baseline to what the remote actually holds
                # after the upload; a failed or empty read-back falls back
                # to the pre-upload snapshot.
                if not check_metadata or not sync._snapshot_matches(key, data):
                    remote_after = sync._cat_bytes(key)
                    if remote_after is not None and remote_after != data:
                        local_sha = hashlib.sha256(remote_after).hexdigest()
            pushed.append(rel.as_posix())
            # #1391: background uploads are pushes too — without the manifest
            # entry the next startup mirror cannot tell a later unpushed edit
            # from stale pulled state.
            sync._record_pushed("worker", rel.as_posix(), local_sha)
        except Exception as exc:
            failed.add(path)
            logger.debug("push_local failed component=sync file=%s error_type=%s", rel, type(exc).__name__)

    # The loop advances its timestamp even on partial success. Retry only
    # surviving failed paths, still subject to the normal exclusion rules.
    sync._failed_pushes = failed
    return pushed


async def push_loop(sync: FileSync, check_interval: float = 5) -> None:
    # Startup state has just been mirrored from object storage. Only watch
    # changes made after the loop starts; a since=0 scan can spend minutes
    # comparing a QwenPaw 2 workdir and starve newly-created files.
    last_push_time = time.time()
    logger.info(
        "qwenpaw FileSync push loop started component=sync worker=%s interval_seconds=%s",
        sync.worker_name,
        check_interval,
    )
    while True:
        try:
            await asyncio.sleep(check_interval)
            now = time.time()
            pushed = await asyncio.to_thread(push_local, sync, last_push_time)
            last_push_time = now
            if pushed:
                logger.info(
                    "qwenpaw FileSync push uploaded component=sync worker=%s count=%d files=%s",
                    sync.worker_name,
                    len(pushed),
                    _preview_list(pushed),
                )
        except asyncio.CancelledError:
            logger.info("qwenpaw FileSync push loop stopped component=sync worker=%s", sync.worker_name)
            break
        except Exception as exc:
            logger.warning(
                "qwenpaw FileSync push failed component=sync worker=%s error_type=%s",
                sync.worker_name,
                type(exc).__name__,
            )
