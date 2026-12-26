# Offline / local QwenPaw plugin ZIP install

This Harness repository owns the offline plugin install entry for QwenPaw
Workers and Managers. It replaces the Controller-side local artifact source
added in AgentTeams PR #1879 (`source: "local"` + `AGENTTEAMS_PLUGIN_ARTIFACT_DIR`
+ request `pluginId`): the ZIP naming rules, module-key to plugin-id mapping,
`plugin.json` validation, installation and optional reload now live in
`scripts/install-plugin-zip.py`.

AgentTeams Core keeps authorization, target selection and team-wide
orchestration. No Controller setting, request field, or Controller-wide artifact
directory is added for QwenPaw; the script targets one QwenPaw API (or one
local working directory) per invocation.

## Quick start

### Running Worker / Manager (upload API)

The ZIP only needs to be readable on the operator host. The script streams it
to one selected QwenPaw API through the same endpoint Core uses:
`POST /api/plugins/upload?force=true`.

```bash
# From an operator host that can reach the selected Worker API (port-forward,
# SSH tunnel, or in-cluster address). The ZIP stays on the operator host.
scripts/install-plugin-zip.py \
  --zip /path/to/qwenpaw-qwencode-bridge-0.4.0.zip \
  --module qwenpaw-qwencode-bridge --version 0.4.0 \
  --api-base http://127.0.0.1:8088 \
  --agent-id "$AGENT"
```

For a module release layout on the operator host, point at the release root
instead of a single ZIP:

```bash
scripts/install-plugin-zip.py \
  --artifact-dir /path/to/releases \
  --module qwenpaw-qwencode-bridge --version 0.4.0 \
  --api-base http://127.0.0.1:8088 --agent-id "$AGENT"
```

### Offline / on the Worker host (QwenPaw CLI)

When the Worker is reachable only through the host filesystem or a shell
(for example `kubectl cp` + `kubectl exec`), run the script and ZIP on the
Worker host. It extracts to a temporary directory and invokes QwenPaw's own
installer: `qwenpaw plugin install <extracted-dir> --force`.

```bash
# Worker entrypoint sets QWENPAW_WORKING_DIR=$WORKER_HOME/.qwenpaw.
scripts/install-plugin-zip.py \
  --zip /tmp/qwenpaw-qwencode-bridge-0.4.0.zip \
  --module qwenpaw-qwencode-bridge --version 0.4.0 \
  --worker-home /root/manager-workspace --cli
```

If QwenPaw is running when the CLI executes, QwenPaw itself hot-installs the
extracted directory through its local API. If QwenPaw is stopped, the CLI
copies the plugin under `<working-dir>/plugins/<plugin-id>` and it loads on the
next start. In both cases `--working-dir` / `--worker-home` tells the script
where to verify the persisted plugin.

When run from a shell inside the Worker container, `QWENPAW_WORKING_DIR` is
usually already exported, so `--working-dir` may be omitted. For an explicit
path use `--working-dir DIR` (QwenPaw working dir) or `--worker-home DIR`
(implies `DIR/.qwenpaw`).

### Release artifact directory layout

`--artifact-dir DIR` reads only inside `DIR`, using the module release layout:

```text
releases/
└── qwenpaw-qwencode-bridge/
    └── 0.4.0/
        └── qwenpaw-qwencode-bridge-0.4.0.zip
```

`--module` and an explicit `--version` are required in this mode; `--artifact`
pins a filename. Module, version and artifact are restricted to
`[A-Za-z0-9._-]+` (not `.` or `..`), and the resolved ZIP must remain inside
`DIR` (symlinks escaping it are rejected).

### Dry-run and Make target

```bash
# Validate the archive, mapping and planned target; no install, no HTTP calls.
scripts/install-plugin-zip.py --zip qwenpaw-qwencode-bridge-0.4.0.zip \
  --module qwenpaw-qwencode-bridge --version 0.4.0 --dry-run --json

make install-local-plugin ARGS="--zip /path/plugin.zip --api-base http://127.0.0.1:8088"
```

## Where the ZIP must be accessible

| Transport | ZIP location | Target selection / auth |
|:--|:--|:--|
| Upload API (`--api-base`, or `--mode api`) | **Operator host** running the script. Bytes are streamed in the multipart upload; the Worker needs no shared filesystem. | Operator (or Core) chooses the Worker API base and supplies credentials (`--agent-id`, `--token`, `--runtime-token`, `--header`). |
| QwenPaw CLI (`--cli`, or `--mode auto` without an API base) | **Worker host / container** (or any host where the `qwenpaw` CLI and `QWENPAW_WORKING_DIR` are local). `--artifact-dir` is read on that host. | Operator chooses the host and working dir; OS permissions of the Worker user apply. |
| `--artifact-dir DIR` | `DIR` on the **same host** that runs the script (`<DIR>/<module>/<version>/<artifact>`). | Per-invocation `--module`/`--version`/`--artifact` and target. |

There is **no Controller-wide artifact directory** and no `AGENTTEAMS_PLUGIN_ARTIFACT_DIR`
environment variable. The old single-directory constraint was: one path had to be
readable by the Controller process and was global to all install requests. Now the
equivalent constraint is per invocation: one ZIP must be readable on the machine
that runs the script, or reachable from the operator host to the selected Worker API.

If operators cannot reach individual Workers, they must provide a delivery path per
Worker: for example a read-only artifact directory mounted on each Worker host (the
same path can be reused on every host, but it is an operator/volume concern, not a
Controller setting), or network/port-forward access to each Worker's QwenPaw API.
This script does **not** fan out to a team or provide a cluster-wide artifact store.
Team-wide install remains Core orchestration (the existing module-install endpoints,
when available), or the operator runs this script once per target Worker.

## Module mapping and ZIP naming rules

Known AgentTeams/Millforge module keys map to the installed QwenPaw plugin id:

| Module key | QwenPaw plugin id |
|:--|:--|
| `teamharness` | `teamharness` |
| `agentteams-matrix` | `agentteams-matrix-channel` |
| `qwenpaw-qwencode-bridge` | `qwen-code-bridge` |

Unknown modules default to module key == plugin id (the Core contract); pass
`--plugin-id ID` to override the mapping. When `--module` is supplied, the
archive's `plugin.json` `id` must match the resolved plugin id. When `--version`
is supplied, the manifest `version` must match it.

With `--artifact-dir` and no explicit `--artifact`, names are tried in this order:

1. `<module>-qwenpaw-<version>.zip` — the local-source default from AgentTeams PR #1879
2. `<module>-<version>.zip` — Millforge artifact name (for example the bridge)
3. `<pluginId>-<version>.zip` — Millforge bundle artifact name (for example `agentteams-matrix-channel-0.4.0.zip`)
4. `<module>-qwenpaw.zip` — stable-name alias; the manifest must still match `--version`

The first existing candidate is used. If more than one exists the script logs the
others and still picks the first; pass `--artifact NAME` to choose explicitly. A
direct `--zip PATH` may use any basename, but it must end in `.zip`.

## Validation

Before any installer or API call, the script reads the ZIP once and validates:

- `.zip` only: tarballs (`.tar*`, `.tgz`, gzip/bzip2/xz, `ustar`) are rejected by
  name and magic bytes, including a tarball renamed to `.zip`.
- Single `plugin.json` at the archive root or inside one wrapping directory; a
  deeper single wrapping root is tolerated. Multiple manifests, encrypted entries,
  symlinks, and non-regular entries are rejected.
- `plugin.json` must be a bounded (1 MiB) UTF-8 JSON object with non-empty `id`
  and `version`; `id` is a safe plugin token, and both must match `--plugin-id` /
  `--version` when supplied.
- Optional `--sha256 HEX` (or `sha256:<hex>`) must match the exact bytes uploaded.
- Path traversal, absolute paths, Windows drive paths, backslashes, `.`/`..`
  components and duplicate entries are rejected; extraction also rejects file/
  directory prefix conflicts and corrupt deflate data.
- Safety limits: 64 MiB ZIP (the Core module-artifact cap), 256 MiB uncompressed
  content, 10,000 entries, 1 MiB manifest.

`--dry-run` still performs full validation and a temporary extraction, but writes
nothing to the target working dir and makes no network calls.

## Transports and authorization

`--mode auto` (default) selects the upload API when `--api-base`,
`QWENPAW_API_BASE`, `COPAW_API_BASE`, or a managed-runtime endpoint is
configured; otherwise it uses the QwenPaw CLI. `--cli` forces the CLI;
`--mode api` forces the API (defaulting to `http://127.0.0.1:${AGENTTEAMS_CONSOLE_PORT:-8088}`
when no base is configured).

- **API transport** sends `POST <base>/api/plugins/upload?force=true` with a
  multipart `file` part, then checks the JSON response: `loaded` must be `true`
  and `id`/`version` must equal the validated manifest. `--api-base` accepts either
  `http://host:port` or `http://host:port/api`; loopback targets bypass environment
  proxies. Optional `--verify-api` additionally calls `GET <base>/api/plugins` and
  checks the installed plugin is listed with the expected version.
- **CLI transport** runs `qwenpaw plugin install <extracted-dir> --force` with
  `QWENPAW_WORKING_DIR` set from `--working-dir` / `--worker-home`. The CLI uses
  QwenPaw's own running-server discovery; `--api-base` is not passed to the CLI and
  is only used for `--verify-api` / `--reload`. Use `--mode api` to target an
  explicit API URL. After the CLI exits 0, the script verifies
  `<working-dir>/plugins/<plugin-id>/plugin.json` matches the archive.
- **Persistence verification**: CLI installs always verify the persisted plugin;
  API installs verify it when `--working-dir` / `--worker-home` /
  `QWENPAW_WORKING_DIR` is present (for example when run on the target Worker host).
  A missing/mismatched persisted manifest exits `3` even though the installer ran.

Authorization headers (for API upload, verify and reload):

- `--agent-id ID` → `X-Agent-Id: ID`
- `--token TOKEN` → `Authorization: Bearer TOKEN`
- `--runtime-token TOKEN` → `X-QwenPaw-Runtime-Token: TOKEN`; when omitted,
  `QWENPAW_RUNTIME_INTERNAL_TOKEN` is sent only when the API base has the same
  origin as `QWENPAW_RUNTIME_API_URL`
- `--header "Name: Value"` for anything else (repeatable; `Content-Type`,
  `Content-Length` and `Host` are reserved)

Target selection and credentials stay with the operator (or Core). The script
also accepts `QWENPAW_API_BASE` / `COPAW_API_BASE` for an already-configured API
base. It never logs header values or tokens.

## Reload behavior

Reload is opt-in and runs only after a successful install and verification:

- `--reload` posts to `/api/teamharness/sync` (the existing
  `qwenpaw-teamharness-plugin-reload.sh` endpoint). It is refused before install
  unless the installed plugin id is `teamharness`, because that route is
  registered by the TeamHarness plugin.
- `--reload-path PATH` or `--reload-url URL` selects another endpoint (and implies
  reload). Paths must start with `/`; `--reload-url` may be an absolute HTTP(S)
  URL.
- A non-2xx response, transport failure, or JSON `{ "ok": false }` exits `3` and
  reports that the plugin is installed but the reload failed. There are no retries.
- Reload does not restart QwenPaw, rebuild the container, or alter the Worker's
  desired-state loop. QwenPaw's upload API already hot-loads plugins such as
  `qwen-code-bridge`, so they need no reload; the Worker continues to re-apply
  runtime configuration on its own.
- For a stopped QwenPaw (offline CLI install), omit `--reload`: there is no API to
  call; the plugin loads on the next start.

## Restart persistence

QwenPaw installs plugins under the QwenPaw working directory:

```text
<worker-home>/.qwenpaw/plugins/<plugin-id>/plugin.json
```

The Worker entrypoint exports `QWENPAW_WORKING_DIR=$WORKER_HOME/.qwenpaw`, and
the Worker home is part of the object-storage sync. A plugin installed or
upgraded through this script therefore survives QwenPaw process restarts and
container recreation (the restored working dir is on disk before QwenPaw starts).
Plugin state outside the plugin directory (for example
`<worker-home>/.qwenpaw/qwen-code-bridge/`) is not replaced by `--force`.

Image-bundled plugins are a versioned baseline, not a fixed owner (commit
`0804d0d`, #58): at worker startup and runtime-config reapply, a plugin whose
installed `plugin.json` version is newer than the image copy is preserved; older
or incomplete installs are repaired from the image; a same-version install whose
content differs from the image is refreshed from the image (keeping the image
marker). Two consequences for offline upgrades:

- **Bump the plugin version** for a durable upgrade over an image-bundled plugin.
  Re-uploading different content under the same version can be reverted to the
  image copy on the next restart/reapply.
- A version below the image baseline is not a durable downgrade; the image
  baseline wins on restart.

After a restart, verify from the operator side with QwenPaw `GET /api/plugins`
(or the Controller's `GET /api/v1/workers/{name}/plugins`), or inspect
`<worker-home>/.qwenpaw/plugins/<plugin-id>/plugin.json` on the Worker host.

## Exit codes and output

| Code | Meaning |
|:--|:--|
| `0` | Installed and verified (or `--dry-run` validation succeeded). |
| `1` | Validation, transport or install error; install not confirmed. |
| `2` | Usage error (argparse). |
| `3` | Installer/upload succeeded, but persisted/API verification or reload failed. |

`--json` prints one JSON object to stdout (`ok`, `dry_run`, `transport`,
`source`, `module`, `plugin`, `expected`, `api`, `cli`, `working_dir`,
`target_dir`, `upload`, `verify`, `reload`); logs remain on stderr. On failure it
prints `{"ok": false, "error": ..., "exit_code": ...}`.

## Limitations / non-goals

- One target per invocation; no team fan-out, rollout order, or Controller auth.
- No uninstall/rollback command: install the desired ZIP again. Remember the
  baseline constraints above.
- No signature verification beyond optional `sha256`; supply `--sha256` from the
  release `sha256sums.txt` when provenance matters.
- TLS verification and proxy configuration use Python's standard `urllib`
  behavior (loopback bypasses environment proxies); auth headers are supplied by
  the caller.
- The CLI transport requires a `qwenpaw` executable on the host (or `--qwenpaw-bin`).
- This entry replaces AgentTeams PR #1879's `source: "local"` +
  `AGENTTEAMS_PLUGIN_ARTIFACT_DIR` path; #1879 is closed and points here. No
  Controller code, setting, or request field is needed for QwenPaw offline installs.

## Tests

- `tests/test_install_plugin_zip.py` — 49 offline unit/behavior tests: validation,
  nested roots, traversal/tarball/symlink rejection, module mapping and ZIP naming,
  dry-run, sha256, CLI and upload-API paths against stubs, reload safety, and a
  **simulated restart** (install v0.3.0, upgrade v0.4.0, drop process state,
  re-inspect the persisted working dir and the worker baseline check).
- `tests/native_local_plugin_install_smoke.py` — **real** QwenPaw 2.2.x CLI
  lifecycle smoke run by `make smoke` in the worker image: install v0.3.0, upgrade
  v0.4.0 through `qwenpaw plugin install --force`, then inspect the persisted dir
  from a fresh interpreter. (It does not start a QwenPaw HTTP server.)
- `tests/native_local_plugin_install_api_smoke.py` — **real** upload-API and
  process-restart smoke run by `make local-plugin-api-smoke`: starts a QwenPaw
  app on loopback in a temporary worker home, installs v0.3.0 and upgrades to
  v0.4.0 through `--mode api` / `POST /api/plugins/upload?force=true`, restarts
  the QwenPaw process, and waits for `GET /api/plugins` to report
  `qwen-code-bridge` 0.4.0 loaded with the new payload on disk. The smoke retries
  only while QwenPaw reports that its plugin loader is not ready yet (503).

```bash
python3 -m pytest tests/test_install_plugin_zip.py -q
# In the worker image or any environment with QwenPaw 2.2.x installed:
python3 tests/native_local_plugin_install_smoke.py
python3 tests/native_local_plugin_install_api_smoke.py
```

Verified against the pinned QwenPaw `2.2.2.post1` runtime: the 49 offline unit
tests plus both real smokes above pass. The upload-API/restart smoke is the only
committed test that starts a real QwenPaw HTTP server; the restart test in the
unit suite is explicitly simulated (stub CLI + fresh-interpreter inspection).
