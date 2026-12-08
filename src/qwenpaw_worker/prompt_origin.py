"""Bind a managed Matrix input to the native shell without accepting caller metadata."""

from collections import OrderedDict
import asyncio
from contextlib import asynccontextmanager, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from itertools import count
import os
from pathlib import Path
from secrets import token_urlsafe
import shlex
import stat
from tempfile import TemporaryDirectory
from threading import Event, Lock


SIGNER_ENV = "AGENTTEAMS_QWENPAW_PROMPT_ORIGIN_SIGNER"
_active = ContextVar("qwenpaw_prompt_origin", default=None)
_lock = Lock()
_shell_lock = asyncio.Lock()
_pending = OrderedDict()
_running = {}
_uids = count(20000)


@dataclass
class MatrixTurn:
    event: str
    room: str
    sender: str
    revoked: Event


def offer(room, event, sender):
    permit = token_urlsafe(24)
    with _lock:
        _pending[permit] = MatrixTurn(event, room, sender, Event())
        if len(_pending) > 512:
            _pending.popitem(last=False)
    return permit


def activate(meta):
    key = meta.get("_prompt_origin_permit")
    if not isinstance(key, str):
        return None
    with _lock:
        permit = _pending.pop(key, None)
        if not permit or permit.revoked.is_set() or len(meta.get("matrix_input_sources") or ()) > 1:
            return None
        if (meta.get("event_id"), meta.get("room_id"), meta.get("sender_id")) != (permit.event, permit.room, permit.sender):
            return None
        _running[permit.event] = permit
    return _active.set(permit)


def finish(token):
    permit = _active.get()
    permit.revoked.set()
    with _lock:
        _running.pop(permit.event, None)
    _active.reset(token)


def revoke(room):
    with _lock:
        for permit in (*_pending.values(), *_running.values()):
            if permit.room == room:
                permit.revoked.set()


@contextmanager
def _native_command(command, signer, shell):
    from agentteams_prompt_origin import prompt_origin_relay

    info = Path(signer).stat()
    workspace = Path(os.environ["AGENT_WORKSPACE"]).resolve()
    home = Path(os.environ["AGENTTEAMS_WORKER_HOME"]).resolve()
    if (os.geteuid() != 0 or not stat.S_ISSOCK(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077
            or not workspace.is_relative_to(home) or home.is_relative_to("/root")):
        raise RuntimeError("Protected QwenPaw shell needs a dedicated workspace and a root-only signer")
    uid = next(_uids)
    if uid >= 60000:
        raise RuntimeError("Protected QwenPaw exhausted its per-shell principals")
    for directory in workspace.parents:
        if not directory.is_relative_to(home):
            break
        directory.chmod(0o755)
    paths = [workspace]
    if scratch := os.getenv("AGENTTEAMS_PRIVATE_TMPDIR"):
        paths.append(Path(scratch))
    for path in paths:
        for _, directories, files, fd in os.fwalk(path, follow_symlinks=False):
            os.fchown(fd, uid, 1000)
            for name in (*directories, *files):
                os.chown(name, uid, 1000, dir_fd=fd, follow_symlinks=False)
    permit = _active.get()
    agent = os.getenv("AGENTTEAMS_WORKER_CR_NAME") or os.environ["AGENTTEAMS_WORKER_NAME"]
    relay = (prompt_origin_relay(signer, agent, permit.event, uid, active=lambda: not permit.revoked.is_set())
             if permit and not permit.revoked.is_set() else nullcontext())
    with TemporaryDirectory(prefix="at-qwenpaw-shell-", dir="/tmp") as private, relay as socket:
        directory = Path(private)
        directory.chmod(0o711)
        token = directory / "token"
        token.write_bytes(Path(os.getenv("AGENTTEAMS_AUTH_TOKEN_FILE") or "/var/run/secrets/agentteams/token").read_bytes())
        os.chown(token, uid, 1000)
        token.chmod(0o400)
        launcher = directory / "shell"
        executable = ["/usr/bin/env", f"{SIGNER_ENV}=", f"AGENTTEAMS_PROMPT_ORIGIN_SOCKET={socket or ''}",
                      f"AGENTTEAMS_AUTH_TOKEN_FILE={token}", "/usr/bin/setpriv", "--reuid", str(uid),
                      "--regid", "1000", "--clear-groups", "--no-new-privs", shell or "/bin/sh", "-c"]
        launcher.write_text("#!/bin/sh\nexec " + shlex.join(executable) + ' "$1"\n')
        launcher.chmod(0o700)
        yield shlex.join([str(launcher), command])


@asynccontextmanager
async def protected_command(command, shell):
    signer = os.getenv(SIGNER_ENV)
    if not signer:
        yield command
        return
    async with _shell_lock:
        with _native_command(command, signer, shell) as native:
            yield native
