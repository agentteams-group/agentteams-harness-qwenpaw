# AgentTeams QwenPaw Worker Runtime

This repository contains the AgentTeams managed worker runtime for QwenPaw.

QwenPaw is integrated as a worker runtime through two pieces.

The worker daemon owns the managed-runtime lifecycle. The plugin adapter owns
the QwenPaw-specific mapping of TeamHarness assets and runtime wrappers. Keeping these two
pieces separate is the main boundary of this integration.

## 1. Worker Daemon

The worker daemon is the process started by the QwenPaw worker container. Its
job is to reconcile the controller-projected desired state through the public
QwenPaw localhost HTTP API.

### 1.1 Lifecycle

- Start from AgentTeams environment variables and worker arguments.
- Prepare the QwenPaw working directory and default workspace.
- Prepare image-bundled TeamHarness, WorkerFlow, and AgentTeams Matrix plugins.
- Treat image-bundled plugins as a versioned baseline: startup and
  runtime-config reapply preserve an installed plugin whose manifest version is
  newer than the image bundle. The image copy is applied when the installed
  plugin is older, missing, incomplete, or has a different payload at the same
  version (same-version image refresh); the bundled content keeps its marker.
- Start the QwenPaw app process.
- Wait for `/api/version` to report at least `2.2.2.post1`.
- Apply Agent, Model, MCP, Channel, and ACL desired state through public APIs
  and GET-read it back before starting the update loop.
- Stop background tasks and the QwenPaw process on shutdown.

### 1.2 Storage Sync

Private cleanup does not require approval: a standalone `rm` with explicit
targets beneath the agent workspace or its runtime-created `$TMPDIR` is
allowed. Targets are resolved against the shell `cwd` and through symlinks.
Workspace roots, shared-directory symlinks, other tasks, global `/tmp`, globbing
and compound commands retain native approval. Other security findings,
including sensitive-file and catastrophic-command checks, remain enforced.
This policy does not disable the ToolGuard or grant all shell commands.

- Restore worker and shared files from object storage on startup.
- When applying an assigned Skill, fetch its complete package from
  `agents/{memberName}/skills/{skillName}/` and compare its paths and content
  with the native workspace copy. Identical packages keep their existing files.
  A changed package replaces that Skill directory before QwenPaw enables it.
  If the download fails, the previous copy remains available.
  Background sync and shutdown flush treat the top-level `skills/` mirror as
  read-only. Edits in the native workspace still sync to its own storage path.
- Persist eligible local runtime changes back to object storage.
- The worker home includes `.qwenpaw/plugins`, so a plugin installed or
  upgraded through QwenPaw (for example `qwen-code-bridge`) is persisted in
  object storage and survives container restart/recreate. Version-aware
  baseline sync is what keeps that newer installed copy from being overwritten
  by the image's bundled plugin.
- Exclude credentials, shared projections, logs, tool results,
  media, file store, and other runtime cache paths from background push.

### 1.3 Desired-State Apply

- Pull and read `agents/{memberName}/runtime/runtime.yaml` from object
  storage.
- Run the desired-state apply loop every 5 seconds.
- Apply model, MCP, channel, TeamHarness prompt asset, and AgentSpec package changes from
  `runtime.yaml`.
- Apply `desired.model` to the active QwenPaw agent model.
- Apply `desired.mcpServers` as QwenPaw MCP clients through `/api/mcp`.
- Apply `desired.channelPolicy` to the `agentteams_matrix` ACL namespace through
  `/api/access-control/agentteams_matrix`.
- Map `desired.channels.matrix` to the custom QwenPaw channel key
  `agentteams_matrix`; the built-in `matrix` channel remains unchanged.
- Apply `desired.channels.dingtalk` to the active QwenPaw DingTalk channel.
  When `streaming_enabled` is true, the worker requires a pre-created
  DingTalk streaming card template id and switches the current DingTalk runtime
  config to card streaming mode.
- Apply AgentSpec package changes inside the same desired-state loop, without
  restarting the pod.
- Apply AgentSpec package `config/` files to the active QwenPaw workspace root,
  copy package `skills/` to workspace skills, and refresh/enable them through
  the public Skill API.

  A Task-room planning turn has its own native session. It retains the native
  read-only `Skill` viewer and loads applicable domain instructions before
  planning; reading a Skill in the intake DM does not carry its body into this
  session. The coordination tool restriction still excludes Shell, file writes,
  legacy flows and resource management. Task state changes use the native Task
  tool. Skills already loaded in the current session need no duplicate read.

`desired.mcpServers` and package `mcp.json` are intentionally separate:

- `desired.mcpServers` is controller-projected runtime config and configures
  QwenPaw-native MCP clients through the public API.
- Package `mcp.json` also configures QwenPaw-native MCP clients. Its canonical shape
  matches mcporter config: `{"mcpServers": {"name": {...}}}`. Legacy package
  shapes (`{"clients": {...}}`, `{"mcp": {"clients": {...}}}`, and top-level
  server maps) are still read for compatibility.
  See [the package authoring guide](https://github.com/agentscope-ai/AgentTeams/blob/67c8e807c4d210537b753f8121710181825bdfac/docs/zh-cn/qwenpaw-mcp-json.md) for the user-facing package authoring
  guide.

### 1.4 Heartbeat

- Maintain local `heartbeat.json` for QwenPaw process/API reachability.
- Use QwenPaw's native `/api/version` endpoint as the process health probe.
- Report readiness once to `POST /api/v1/workers/{name}/ready` after QwenPaw
  becomes reachable.
- Report periodic heartbeat to `POST /api/v1/workers/{name}/heartbeat`.
- Use QwenPaw's `GET /api/agents/default/agent-status` runtime status API for
  `lastActiveAt`. Report the latest `last_finish_at` or `last_run_at` across
  sessions. Omit it if both are unknown. Heartbeats do not count as activity.
  Report status and the running task count separately to protect active turns.
- Discover controller reporting config from `AGENTTEAMS_CONTROLLER_URL`,
  `AGENTTEAMS_AUTH_TOKEN` or `AGENTTEAMS_AUTH_TOKEN_FILE`.
- Keep controller reporting as a bypass path: report failures are logged but do
  not block storage sync, desired-state apply, or QwenPaw runtime loops.

### 1.5 AgentTeams Matrix Channel

- The `agentteams-matrix-channel` plugin registers the independent
  `agentteams_matrix` key through `BaseChannel` and `register_channel()`.
- It preserves AgentTeams room, DM, mention, thread, attachment, long-message,
  typing, streaming, tool/thinking, TaskRoom, `NO_REPLY`, stop, and readiness
  behavior.
- The image does not copy files over QwenPaw's built-in Matrix implementation.
- Matrix channel configuration and ACL come only from `runtime.yaml` and are
  applied by the desired-state update loop through public APIs.

The daemon does not implement TeamHarness collaboration semantics. It triggers
runtime apply and storage persistence, then delegates TeamHarness-specific
QwenPaw integration to the adapter.

### 1.6 DingTalk Streaming Card Mode

The worker consumes `desired.channels.dingtalk` from `runtime.yaml`. When
`streaming_enabled: true`, the worker requires `client_id`, `client_secret`,
`robot_code`, and `card_template_id`. The card template must be created and
published in DingTalk Open Platform before the runtime config is applied.

Enabling DingTalk streaming changes the current runtime card configuration to
the configured streaming template id. Existing DingTalk card templates are not
deleted from DingTalk, but the runtime stops using the previous custom template
while streaming remains enabled. If streaming is later disabled and a custom
card is needed again, configure that card template explicitly.

`filter_thinking` and `filter_tool_messages` remain independent of the
streaming switch: streaming controls the card transport, while those filters
control whether reasoning and tool progress are shown by the underlying
QwenPaw DingTalk channel.

## 2. Plugin Adapter

The QwenPaw-native plugin adapters for TeamHarness and WorkerFlow live in this
Harness under `adapters/teamharness/` and `adapters/workerflow/`. The Matrix
channel adapter lives under `adapters/matrix/` and combines the shared Core
assets from AgentTeams. Native adapters are installed into an image-local
QwenPaw working directory during Docker build, then prepared in the runtime
QwenPaw working directory on startup and `runtime.yaml` reapply.

AgentTeams Core packages each plugin's runtime-neutral bundle (`plugin.yaml`,
`prompts/`, `skills/`, `mcp/`). Native packaging and ZIP
extraction/installation are owned by this Harness so Core does not need to know
adapter paths, ZIP layout or QwenPaw CLI flags. See
[the packaging guide](packaging.md) for the full contract.

### 2.1 Plugin Package

- Build TeamHarness and WorkerFlow bundles from the generic plugin directory
  with `make package-plugin PLUGIN_DIR=<bundle> OUT_DIR=<dir>`. The Harness
  resolves `adapters/<metadata.name>`, validates the generated package and
  writes `<name>-qwenpaw-<version>.zip`, `<name>-qwenpaw.zip` and
  `native-artifacts.json`.
- The image build (`make prepare`) and Core's explicit native packaging call
  the same entry into `dist/adapters/qwenpaw`.
- Install a verified archive with
  `make install-plugin PLUGIN_ARCHIVE=<zip> SHA256=<hex>` (add `DRY_RUN=1` to
  print the plan only). The script rejects checksum mismatches and local
  tarballs, safely unpacks nested or root `plugin.json` ZIPs, and runs
  `qwenpaw plugin install --force <dir>` during Docker image build or local
  install.
- Keep the QwenPaw plugin ids as `teamharness`, `workerflow`, and
  `agentteams-matrix-channel`.
- Require QwenPaw `>=2.2.0,<2.3.0` for all three plugins.

### 2.2 TeamHarness Assets

- Merge TeamHarness role prompts into workspace `TEAMS.md`.
- Register TeamHarness prompt sections, skills, middleware, runtime hooks, and
  HTTP routes through the public plugin API.
- Configure TeamHarness and WorkerFlow MCP servers and allow policies through
  the public MCP and MCP Policy APIs.

### 2.3 Public Plugin Hooks

- Install TeamHarness and WorkerFlow skills through public skill providers.
- Redact sensitive tool output through registered middleware.
- Record TeamHarness dispatch traces through public runtime hooks.
- Keep the sanitizer adapter-private. TeamHarness base plugin does not define
  runtime-neutral top-level hooks.

## Offline / Local Plugin Install

The offline plugin install path lives in this Harness repository, not in
AgentTeams Core. `scripts/install-plugin-zip.py` accepts a local QwenPaw plugin
ZIP (or a module release directory) and owns the rules that previously lived in
AgentTeams PR #1879:

- module-key to QwenPaw plugin-id mapping (for example
  `qwenpaw-qwencode-bridge` -> `qwen-code-bridge`,
  `agentteams-matrix` -> `agentteams-matrix-channel`, `teamharness` ->
  `teamharness`), with `--plugin-id` override;
- ZIP naming rules (`<module>-qwenpaw-<version>.zip` default, Millforge
  `<module>-<version>.zip` / `<pluginId>-<version>.zip`, explicit
  `--artifact`);
- single `plugin.json` id/version validation, optional sha256, 64 MiB/entry
  limits, and rejection of tarballs, path traversal, absolute paths, symlinks,
  encrypted entries and duplicate entries;
- installation through `qwenpaw plugin install <extracted-dir> --force`
  (offline or on the Worker host) or `POST /api/plugins/upload?force=true`
  (running Worker), with optional `--verify-api` and TeamHarness reload
  (`/api/teamharness/sync`).

The ZIP only needs to be readable on the machine running the script: the upload
API streams it from the operator host to one selected Worker, while the CLI
transport runs on the Worker host/container and reads a path or
`--artifact-dir` there. There is no Controller-wide artifact directory and no
Controller setting or request field for QwenPaw; if operators cannot reach
individual Workers, each Worker host needs its own delivery path (a shared
read-only mount or reachable API), and team-wide orchestration stays in Core.
The script installs one target per invocation and does not fan out.

A CLI or API install writes the plugin to the worker home's
`.qwenpaw/plugins/<plugin-id>`, which is restored from object storage before
QwenPaw starts. Version-aware baseline sync preserves a newer installed version
over the image copy on restart/runtime-config reapply; bump the plugin version
for durable upgrades and note that same-version content changes may be
refreshed from the image. The install itself is verified against the persisted
`plugin.json` (CLI always; API when a local working dir is supplied), and an
optional reload failure exits `3` after a successful install.

See [the local plugin install guide](local-plugin-install.md) for operator
commands, exit codes, the ZIP-accessibility matrix and limitations.
This entry replaces AgentTeams PR #1879's Controller `source: "local"` +
`AGENTTEAMS_PLUGIN_ARTIFACT_DIR` path.

## Image Integration Tests

The image integration tests live under `tests/integration/`. They use a
real QwenPaw worker image and a real MinIO container, but they do not call a
paid model API unless the real-model test is explicitly selected.

Enable the image tests with:

```bash
AGENTTEAMS_QWENPAW_IMAGE_E2E=1 tests/integration/test-worker-daemon.sh
AGENTTEAMS_QWENPAW_IMAGE_E2E=1 tests/integration/test-sync-minio.sh
AGENTTEAMS_QWENPAW_IMAGE_E2E=1 tests/integration/test-update-runtime-config.sh
```

Set `AGENTTEAMS_QWENPAW_IMAGE=agentteams/qwenpaw-worker:<tag>` to reuse an existing
local image. Without that override, the scripts build a fresh image.

- `test-worker-daemon.sh` verifies image startup, entrypoint wiring, QwenPaw API
  readiness, TeamHarness adapter health, and local heartbeat readiness.
- `test-sync-minio.sh` verifies startup mirror and background push boundaries
  against MinIO.
- `test-update-runtime-config.sh` verifies API-first `runtime.yaml` hot apply
  for model, MCP, `agentteams_matrix` channel policy, and AgentSpec package
  changes without restarting the worker container.

### Real Image And Model Test

`tests/integration/test-real-image-model-api.sh` is the narrow
end-to-end tracer bullet for this runtime. It builds the QwenPaw worker image,
starts a real MinIO-backed worker container, writes controller-style
`runtime.yaml`, applies the model provider through the worker update loop, and
calls a real model through QwenPaw.

It is opt-in because it builds Docker images and calls a paid model API:

```bash
AGENTTEAMS_QWENPAW_REAL_MODEL_E2E=1 tests/integration/test-real-image-model-api.sh
```

By default the test reads `AGENTTEAMS_LLM_API_KEY`, `AGENTTEAMS_OPENAI_BASE_URL`, and
`AGENTTEAMS_DEFAULT_MODEL` from `${AGENTTEAMS_ENV_FILE:-$HOME/agentteams-manager.env}`.
`AGENTTEAMS_QWENPAW_REAL_MODEL_API_KEY`,
`AGENTTEAMS_QWENPAW_REAL_MODEL_BASE_URL`, and `AGENTTEAMS_QWENPAW_REAL_MODEL` can be
set only when a test run needs an explicit override.
