"""Object-storage restore and runtime-state persistence for qwenpaw-worker."""

from __future__ import annotations

import asyncio
from contextlib import closing, contextmanager
import hashlib
import json
import logging
import os
from pathlib import Path
import shutil
import sqlite3
import stat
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

#: Per-root metadata manifest for POSIX modes and symlinks.  The manifest is
#: stored inside the worker's existing object prefix because worker credentials
#: are scoped to ``agents/<name>/*``; it lives in a reserved directory that is
#: excluded from content restore and every push path, so it never becomes
#: user-visible worker-home state.
SYNC_METADATA_VERSION = 1
SYNC_METADATA_DIR = ".agentteams-sync"

SQLITE_SIDECARS = ("-wal", "-shm", "-journal")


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


def _safe_relative_parts(value: object) -> Optional[tuple[str, ...]]:
    """Split a manifest path into safe relative components.

    Both the local tree walk and remote metadata are untrusted input for this
    function: refuse absolute paths, traversal, empty components and NULs.
    """
    if not isinstance(value, str) or not value or "\x00" in value:
        return None
    if value.startswith("/") or value.endswith("/"):
        return None
    parts = tuple(value.split("/"))
    if any(part in ("", ".", "..") for part in parts):
        return None
    return parts


def _is_sync_metadata_path(rel: Path) -> bool:
    """True for the reserved sync-manifest directory inside a synced root."""
    return bool(rel.parts) and rel.parts[0] == SYNC_METADATA_DIR


def _regular_file_mode(path: Path) -> Optional[int]:
    """Return the permission bits of a regular file, never following a symlink."""
    try:
        info = path.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    return stat.S_IMODE(info.st_mode) & 0o777


def _symlink_target_within_root(base: Path, link_path: Path, target: str) -> bool:
    """True when a symlink target stays inside the mirrored root.

    ``Path.resolve`` follows any symlinks in the target path, so a target that
    looks relative but traverses a link pointing outside is rejected.  A
    dangling target is allowed as long as its normalized location stays inside
    the root (push and restore can be racing).
    """
    if not target or "\x00" in target:
        return False
    target_path = Path(target)
    candidate = target_path if target_path.is_absolute() else link_path.parent / target_path
    try:
        if os.path.normpath(os.fspath(candidate)) == os.path.normpath(os.fspath(link_path)):
            return False
        resolved_base = base.resolve()
        resolved = candidate.resolve(strict=False)
    except (OSError, RuntimeError):
        return False
    return resolved == resolved_base or resolved_base in resolved.parents


def _has_symlink_ancestor(base: Path, parts: tuple[str, ...]) -> bool:
    """True when an existing parent component of ``parts`` is not a real dir."""
    current = base
    for part in parts[:-1]:
        current = current / part
        try:
            info = current.lstat()
        except FileNotFoundError:
            return False
        except OSError:
            return True
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            return True
    return False


def _canonical_metadata_bytes(manifest: dict) -> bytes:
    return (
        json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        + "\n"
    ).encode("utf-8")


def _normalize_metadata(raw: object) -> Optional[dict]:
    """Validate a metadata manifest and drop malformed entries."""
    if not isinstance(raw, dict) or raw.get("version") != SYNC_METADATA_VERSION:
        return None
    raw_files = raw.get("files")
    raw_symlinks = raw.get("symlinks")
    if not isinstance(raw_files, dict) or not isinstance(raw_symlinks, dict):
        return None
    files: dict[str, int] = {}
    for rel, mode in raw_files.items():
        if _safe_relative_parts(rel) is None:
            continue
        if not isinstance(mode, int) or isinstance(mode, bool):
            continue
        if mode < 0 or mode > 0o777:
            continue
        files[rel] = mode
    symlinks: dict[str, str] = {}
    for rel, target in raw_symlinks.items():
        if _safe_relative_parts(rel) is None:
            continue
        if not isinstance(target, str) or "\x00" in target:
            continue
        symlinks[rel] = target
    return {
        "version": SYNC_METADATA_VERSION,
        "files": dict(sorted(files.items())),
        "symlinks": dict(sorted(symlinks.items())),
    }


def _parse_metadata(data: Optional[bytes]) -> Optional[dict]:
    if not data:
        return None
    try:
        raw = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    return _normalize_metadata(raw)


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
        # Serializes metadata manifest publication and caches the digest the
        # remote object is known to hold (None: not checked yet).
        self._metadata_lock = threading.RLock()
        self._metadata_digest: Optional[str] = None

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

    def _upload_file(self, path: Path, destination: str, data: bytes | None, **kwargs) -> None:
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

    # ---- POSIX mode + symlink metadata ---------------------------------

    def _metadata_key(self, remote_prefix: Optional[str] = None) -> str:
        prefix = (self.remote_prefix if remote_prefix is None else remote_prefix).strip("/")
        return f"{prefix}/{SYNC_METADATA_DIR}/metadata.json"

    def _metadata_scope_excluded(
        self,
        path: Path,
        workspace_prompt: bool = False,
    ) -> bool:
        """Metadata follows the same scope as durable background push.

        Paths excluded from content push (credentials, runtime projections,
        caches, logs, ...) must not receive restored modes or symlinks either:
        the manifest is not a way to reach local-only state.
        """
        return _skip_background_push(path, workspace_prompt)

    def _collect_metadata(self) -> dict:
        base = self.local_dir
        files: dict[str, int] = {}
        symlinks: dict[str, str] = {}
        if not base.is_dir():
            return {"version": SYNC_METADATA_VERSION, "files": files, "symlinks": symlinks}
        workspace_prompt = self._workspace_prompt_enabled()
        for dirpath, dirnames, filenames in os.walk(base, topdown=True, followlinks=False):
            directory = Path(dirpath)
            rel_dir = directory.relative_to(base)
            kept_dirs: List[str] = []
            for name in dirnames:
                rel = rel_dir / name
                if self._metadata_scope_excluded(rel, workspace_prompt):
                    continue
                path = directory / name
                try:
                    info = path.lstat()
                except OSError:
                    continue
                if stat.S_ISLNK(info.st_mode):
                    self._remember_symlink(rel, path, symlinks)
                elif stat.S_ISDIR(info.st_mode):
                    kept_dirs.append(name)
            dirnames[:] = kept_dirs
            for name in filenames:
                rel = rel_dir / name
                if self._metadata_scope_excluded(rel, workspace_prompt):
                    continue
                path = directory / name
                try:
                    info = path.lstat()
                except OSError:
                    continue
                if stat.S_ISLNK(info.st_mode):
                    self._remember_symlink(rel, path, symlinks)
                elif stat.S_ISREG(info.st_mode) and not _database_sidecar(path):
                    files[rel.as_posix()] = stat.S_IMODE(info.st_mode) & 0o777
        return {
            "version": SYNC_METADATA_VERSION,
            "files": dict(sorted(files.items())),
            "symlinks": dict(sorted(symlinks.items())),
        }

    def _remember_symlink(self, rel: Path, path: Path, symlinks: dict) -> None:
        try:
            target = os.readlink(path)
        except OSError:
            return
        if not _symlink_target_within_root(self.local_dir, path, target):
            logger.debug(
                "symlink outside worker storage root not synced component=sync "
                "worker=%s path=%s",
                self.worker_name,
                rel.as_posix(),
            )
            return
        symlinks[rel.as_posix()] = target

    def _publish_metadata(self, timeout: float | None = None) -> Optional[str]:
        """Publish the current mode/symlink manifest; returns an error string.

        The manifest is a full, deterministic snapshot of the metadata-bearing
        parts of the worker root, so a symlink removed locally also disappears
        from the durable record on the next publish (content's own deletion
        behaviour is unchanged).
        """
        with self._metadata_lock:
            try:
                manifest = self._collect_metadata()
            except OSError as exc:
                return f"metadata scan failed: {exc}"
            canonical = _canonical_metadata_bytes(manifest)
            digest = hashlib.sha256(canonical).hexdigest()
            if self._metadata_digest == digest:
                return None
            key = self._metadata_key()
            remote_bytes = (
                self._cat_bytes(key) if timeout is None
                else self._cat_bytes(key, timeout=timeout)
            )
            remote = _parse_metadata(remote_bytes)
            remote_digest = (
                hashlib.sha256(_canonical_metadata_bytes(remote)).hexdigest()
                if remote is not None
                else None
            )
            if remote_digest == digest:
                self._metadata_digest = digest
                return None
            if not remote_bytes and not manifest["files"] and not manifest["symlinks"]:
                # Nothing to persist and no legacy manifest: keep the bucket
                # exactly as older workers left it.
                self._metadata_digest = digest
                return None
            try:
                with tempfile.TemporaryDirectory(prefix="qwenpaw-sync-meta-") as directory:
                    snapshot = Path(directory) / "metadata.json"
                    snapshot.write_bytes(canonical)
                    self._mc(
                        "cp",
                        str(snapshot),
                        self._object_path(key),
                        timeout=timeout,
                    )
            except subprocess.CalledProcessError as exc:
                return f"metadata upload failed: {_mc_error_message(exc)}"
            except Exception as exc:
                return f"metadata upload failed: {exc}"
            self._metadata_digest = digest
            logger.debug(
                "sync metadata published component=sync worker=%s files=%s symlinks=%s",
                self.worker_name,
                len(manifest["files"]),
                len(manifest["symlinks"]),
            )
            return None

    def _read_metadata(self, remote_prefix: Optional[str] = None) -> Optional[dict]:
        return _parse_metadata(
            self._cat_bytes(self._metadata_key(remote_prefix))
        )

    def _restore_metadata(self, base: Path, protected: Iterable[str] = ()) -> None:
        """Apply durable modes/symlinks after content restore.

        A missing or malformed manifest is the pre-metadata state: leave the
        restored files exactly as the previous code did.  Individual unsafe or
        malformed entries are skipped, never followed.
        """
        try:
            manifest = self._read_metadata()
        except Exception as exc:
            logger.warning(
                "sync metadata not restored component=sync worker=%s error_type=%s",
                self.worker_name,
                type(exc).__name__,
            )
            return
        if not manifest:
            return
        workspace_prompt = self._workspace_prompt_enabled()
        protected_paths = set(protected)
        applied_modes = 0
        applied_links = 0
        skipped = 0
        symlink_files = set(manifest["symlinks"])
        for rel in sorted(manifest["files"]):
            if rel in symlink_files:
                continue
            parts = _safe_relative_parts(rel)
            if parts is None or rel in protected_paths:
                skipped += 1
                continue
            if self._metadata_scope_excluded(Path(rel), workspace_prompt):
                skipped += 1
                continue
            if _has_symlink_ancestor(base, parts):
                skipped += 1
                continue
            path = base.joinpath(*parts)
            try:
                info = path.lstat()
            except OSError:
                skipped += 1
                continue
            if not stat.S_ISREG(info.st_mode):
                skipped += 1
                continue
            mode = manifest["files"][rel] & 0o777
            if stat.S_IMODE(info.st_mode) == mode:
                continue
            try:
                os.chmod(path, mode)
                applied_modes += 1
            except OSError:
                skipped += 1
        for rel in sorted(manifest["symlinks"]):
            parts = _safe_relative_parts(rel)
            if parts is None or rel in protected_paths:
                skipped += 1
                continue
            if self._metadata_scope_excluded(Path(rel), workspace_prompt):
                skipped += 1
                continue
            target = manifest["symlinks"][rel]
            if _has_symlink_ancestor(base, parts):
                skipped += 1
                continue
            path = base.joinpath(*parts)
            if not _symlink_target_within_root(base, path, target):
                logger.warning(
                    "unsafe synced symlink target rejected component=sync "
                    "worker=%s path=%s",
                    self.worker_name,
                    rel,
                )
                skipped += 1
                continue
            try:
                info = path.lstat()
            except FileNotFoundError:
                info = None
            except OSError:
                skipped += 1
                continue
            try:
                if info is not None and stat.S_ISLNK(info.st_mode):
                    if os.readlink(path) == target:
                        continue
                    path.unlink()
                elif info is not None and stat.S_ISDIR(info.st_mode):
                    # Never destroy a non-empty directory to satisfy a
                    # manifest; an empty stale directory is safe to replace.
                    if any(path.iterdir()):
                        skipped += 1
                        continue
                    path.rmdir()
                elif info is not None and stat.S_ISREG(info.st_mode):
                    # Recover state written by older workers that followed the
                    # symlink and uploaded its target as a regular file.
                    path.unlink()
                elif info is not None:
                    skipped += 1
                    continue
                path.parent.mkdir(parents=True, exist_ok=True)
                os.symlink(target, path)
                applied_links += 1
            except OSError:
                skipped += 1
        if applied_modes or applied_links or skipped:
            logger.info(
                "sync metadata restored component=sync worker=%s modes=%s symlinks=%s skipped=%s",
                self.worker_name,
                applied_modes,
                applied_links,
                skipped,
            )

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
            if _is_sync_metadata_path(Path(rel)):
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

    def _restore_protected(
        self,
        base: Path,
        protected: dict,
        protected_modes: Optional[dict] = None,
    ) -> None:
        modes = protected_modes or {}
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
                mode = modes.get(rel)
                if mode is not None:
                    os.chmod(tmp_path, mode & 0o777)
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
            if _is_sync_metadata_path(Path(rel)):
                continue
            entry = files.get(rel)
            if not isinstance(entry, dict) or not entry.get("sha256"):
                continue  # never pushed: no base to conflict against
            if path.stat().st_size > COMPARE_CONTENT_MAX_BYTES:
                continue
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
                if _is_sync_metadata_path(Path(rel)):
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
        is_worker_root = Path(local_dir).resolve() == self.local_dir.resolve()
        # #1391: an overwrite mirror must not replace unpushed local work
        # with the older remote copy. Files whose content differs from the
        # last pushed manifest are captured here and restored afterwards.
        root_key = self._root_key(local_dir)
        protected = self._protected_files(root_key, local_dir)
        protected_modes: dict[str, int] = {}
        for rel in protected:
            mode = _regular_file_mode(local_dir / rel)
            if mode is not None:
                protected_modes[rel] = mode
        # Startup restore runs before the SDK opens history. Preserve every
        # retained WAL's committed state as a standalone DB before mirroring.
        for path in local_dir.rglob("*"):
            if is_worker_root and _is_sync_metadata_path(path.relative_to(local_dir)):
                continue
            if path.is_file() and _native_database(path) and any(Path(str(path) + suffix).exists() for suffix in SQLITE_SIDECARS):
                rel = path.relative_to(local_dir).as_posix()
                protected[rel] = _file_bytes(path)
                mode = _regular_file_mode(path)
                if mode is not None:
                    protected_modes[rel] = mode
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
        if remote_prefix == self.remote_prefix:
            import yaml
            from agentteams_workspace_prompt import workspace_prompt_enabled

            record = self._cat(f"{remote_prefix}/runtime/runtime.yaml")
            if self._workspace_prompt_enabled() or workspace_prompt_enabled(yaml.safe_load(record or "{}") or {}):
                for rel in sorted(_WORKSPACE_PROMPT_FILES):
                    exclude_args.extend(("--exclude", rel))
        for suffix in SQLITE_SIDECARS:
            exclude_args.extend(("--exclude", ".qwenpaw/workspaces/**/*" + suffix))
        if is_worker_root:
            exclude_args.extend(("--exclude", f"{SYNC_METADATA_DIR}/**"))
        for rel in sorted(protected):
            exclude_args.extend(("--exclude", rel))
        empty_prefix = False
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
                empty_prefix = True
            else:
                raise RuntimeError(f"mirror storage failed: {_mc_error_message(exc)}") from None
        finally:
            # #1391: restore on every outcome — a partial mirror failure or
            # the empty-prefix branch must not leave the older remote copy
            # over an unpushed local write.
            self._restore_protected(local_dir, protected, protected_modes)
        if is_worker_root:
            # POSIX mode and symlinks travel in a sidecar manifest because
            # S3 objects do not carry them and ``mc mirror`` neither restores
            # modes nor creates symlinks.  Apply them only after the content
            # mirror, and never over an unpushed protected local file.
            self._restore_metadata(local_dir, protected)
        if not empty_prefix:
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
            if workspace_prompt and rel.as_posix() in _WORKSPACE_PROMPT_FILES:
                continue
            if _is_sync_metadata_path(rel):
                continue
            key = f"{self.remote_prefix}/{rel.as_posix()}"
            data: Optional[bytes] = None
            if path.stat().st_size <= COMPARE_CONTENT_MAX_BYTES:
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
        error = self._publish_metadata()
        if error:
            raise RuntimeError(f"persist file metadata failed: {error}")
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
            database_excludes: List[str] = []
            metadata_excludes: List[str] = []
            symlink_excludes: List[str] = []
            for path in sorted(directory.rglob("*")):
                if path.is_symlink():
                    # ``mc mirror`` follows symlink-to-file and would upload
                    # the target's bytes as a regular object.  Symlinks are
                    # represented in the metadata manifest instead.
                    symlink_excludes.append(path.relative_to(directory).as_posix())
                    continue
                if not path.is_file():
                    continue
                rel_to_dir = path.relative_to(directory).as_posix()
                if workspace_prompt and (rel / rel_to_dir).as_posix() in _WORKSPACE_PROMPT_FILES:
                    database_excludes.append(rel_to_dir)
                    continue
                if _is_sync_metadata_path(rel / rel_to_dir):
                    metadata_excludes.append(rel_to_dir)
                    continue
                if _native_database(path):
                    databases.append(path)
                    database_excludes.append(rel_to_dir)
                    continue
                if _database_sidecar(path):
                    database_excludes.append(rel_to_dir)
                    continue
                snapshots.append((rel_to_dir, _sha256_file(path)))
            extra_args: List[str] = []
            for conflict in [*conflicts, *database_excludes, *metadata_excludes, *symlink_excludes]:
                extra_args.extend(["--exclude", conflict])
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
            self.push_paths(path for path in databases if path.relative_to(directory).as_posix() not in conflict_set)
            mirrored.append(rel.as_posix())
        error = self._publish_metadata()
        if error:
            raise RuntimeError(f"persist file metadata failed: {error}")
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
                    if path.stat().st_size <= COMPARE_CONTENT_MAX_BYTES:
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
                    self._upload_file(path, self._object_path(key), data, timeout=call_timeout)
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

        conflicts = sum(1 for item in skipped if item.startswith("conflict:"))
        if local_dir.is_dir() and not timed_out and not errors and conflicts == 0:
            # The mode/symlink manifest is part of the flush barrier: a
            # content upload without its manifest would lose executable bits
            # after a restore, so a failed publication must fail the flush.
            call_timeout = storage_timeout("file metadata")
            if deadline is None or call_timeout is not None:
                try:
                    metadata_error = self._publish_metadata(timeout=call_timeout)
                except subprocess.TimeoutExpired:
                    errors.append({
                        "path": "file metadata",
                        "error": f"storage call timed out after {call_timeout:g}s",
                    })
                    timed_out = True
                else:
                    if metadata_error:
                        errors.append({"path": "file metadata", "error": metadata_error})

        # #1500: ok means nothing is left behind — a conflict or a
        # deadline-aborted scan is a failure even with zero errors.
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


def _skip_background_push(rel: Path, workspace_prompt: bool = False) -> bool:
    rel_path = rel.as_posix()
    if workspace_prompt and rel_path in _WORKSPACE_PROMPT_FILES:
        return True
    if _is_sync_metadata_path(rel):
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
    excluded_dirs = {".cache", ".local", ".mc", "__pycache__", "logs"}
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
        if path.is_symlink() or not path.is_file() or _database_sidecar(path):
            continue
        try:
            file_stat = path.stat()
            modified = file_stat.st_mtime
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
            if file_stat.st_size <= COMPARE_CONTENT_MAX_BYTES:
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
    try:
        metadata_error = sync._publish_metadata()
    except Exception as exc:
        logger.warning(
            "sync metadata publish failed component=sync worker=%s error_type=%s",
            sync.worker_name,
            type(exc).__name__,
        )
    else:
        if metadata_error:
            logger.warning(
                "sync metadata not persisted component=sync worker=%s error=%s",
                sync.worker_name,
                metadata_error,
            )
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
