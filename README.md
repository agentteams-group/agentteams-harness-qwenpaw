# agentteams-harness-qwenpaw

QwenPaw Worker and Team Leader runtime integration for [AgentTeams](https://github.com/agentscope-ai/AgentTeams).
Migrated from `qwenpaw/` at AgentTeams commit `67c8e807c4d210537b753f8121710181825bdfac` (Apache-2.0).
The runtime remains pinned to **QwenPaw 2.2.2.post1**.

The pinned AgentTeams Matrix channel publishes request-bound Dashboard approval
cards and native approval/rejection/expiry receipts. Updating the channel build
input is required to include the shared ApprovalService bridge; a Dashboard-only
update cannot resume or reject a native QwenPaw approval waiter.

The managed QwenPaw Task adapter, WorkerFlow adapter and Matrix channel live in
`adapters/`; native QwenPaw plugin packaging and installation live in
`scripts/` (see [the packaging guide](docs/packaging.md)). The image combines
these runtime adapters with the shared Task and Matrix assets from the
AgentTeams commit in `versions.env`. Native adapter tests exercise that same
shared Core checkout.

## Scope

`src/qwenpaw_worker/` owns configuration, workspace sync, lifecycle and runtime
upgrades. `scripts/` contains the entrypoint, compatibility patches, plugin
loader smoke, native plugin packaging/install entries and upgrade orchestrator.
`tests/` preserves the runtime tests.

Manager startup, Controller/CRDs, Helm, installers, role templates and shared
plugins remain in AgentTeams. The QwenPaw Manager image is still built there.
`versions.env` pins the AgentTeams source supplying shared libraries, Matrix
and upgrade plugins, Qwen Code Bridge, TeamHarness and WorkerFlow bundles.
Dependencies are prepared under the ignored `.deps/AgentTeams` directory.

See [the runtime guide](docs/runtime.md) for lifecycle, configuration, plugin
boundaries and opt-in image integration tests.

Assigned skill sync, malformed frontmatter, and enable failures are non-blocking:
healthy skills continue loading and the Agent stays ready. Affected skills are
named in warning logs and `heartbeat.json` (`details.skillWarnings`), and Worker
heartbeats report `skillWarnings` to supporting Controllers for Dashboard display.
Failed assignments retry on the runtime-config polling interval and clear their
warnings after recovery. Skills with invalid local content are disabled; a
transient storage sync failure retains the previously loaded runtime copy.

## Build and test

WorkerFlow is disabled by default for Workers and Team Leaders. AT TeamHarness
collaboration remains available. To enable Worker-local sub-agent workflows,
set `AGENTTEAMS_QWENPAW_WORKERFLOW_ENABLED=true` and restart the Worker. Enabling
it starts additional MCP processes and increases memory pressure. Managers do
not enable WorkerFlow.

The image loads console, AgentTeams Matrix and DingTalk channels by default.
`QWENPAW_ENABLED_CHANNELS` selects native channels before their SDKs are imported.
If you use other native channels, include them in this comma-separated list;
explicitly set an empty string to restore discovery of all native channels.
External channel plugins, memory, model/tool execution and tracing are retained.

Use Python 3.11–3.13, Ruby, Git, and Docker with BuildKit:

```sh
make prepare
python3 -m pip install -e . 'matrix-nio>=0.25,<0.27' 'pytest>=8.3,<10' 'pytest-asyncio>=0.23,<2'
make test
make build
make smoke
```

`make prepare` packages the native QwenPaw TeamHarness and WorkerFlow archives
through the shared `package-plugin` entry into
`$AT_SOURCE/dist/adapters/qwenpaw`. The same entry packages a generic plugin
bundle for Core's explicit native release builds, and `install-plugin` verifies
and installs a packaged archive:

```sh
make package-plugin PLUGIN_DIR=<bundle dir> OUT_DIR=<output dir>
make install-plugin PLUGIN_ARCHIVE=<zip> SHA256=<hex> [DRY_RUN=1]
```

See [the packaging guide](docs/packaging.md) for inputs,
`native-artifacts.json` and failure semantics.

Unit tests include compatibility checks against the pinned AgentTeams source.
Shell tests under `tests/integration/` require Docker and MinIO; model tests
also require model credentials and are separate from unit tests.

CI runs tests and builds the image. Version tags (`v*`) publish amd64/arm64
images to `ghcr.io/agentteams-group/agentteams-harness-qwenpaw`.
A normal main-branch push does not publish an image.

AgentTeams consumes this repository as a pinned `qwenpaw/` submodule, passing
its root as the `agentteams` build context and `shared/lib` as `shared`.
Core calls this repository's optional `package-plugin` entry when native
QwenPaw packaging is requested and collects the artifacts declared in
`native-artifacts.json`. The existing environment variables and persisted
`.qwenpaw` workspace contract are unchanged.
# Runtime-owned plugins

The [Qwen Code bridge](plugins/qwen-code-bridge/README.md) is maintained and
packaged in this Harness repository. Its plugin ID, installation directory,
configuration keys and persisted state paths are unchanged. Existing installs
can use the same plugin upgrade API with a ZIP built here; moving the source
does not require moving credential files or resetting CLI sessions. The managed
image continues to install it under `/opt/agentteams/plugins/qwen-code-bridge`.

Image-bundled plugins are a versioned baseline, not a fixed owner. At worker
startup and on runtime-config reapply, a plugin whose installed manifest
version is newer than the bundled copy is preserved, so a ZIP install or module
update survives restarts and runtime apply. Older or incomplete installs are
repaired from the image, and a same-version plugin whose content differs from
the image is refreshed from the image while keeping the image marker. The
installed plugin lives under the worker home's `.qwenpaw/plugins/`, which is
part of the object-storage sync and therefore survives container recreation.

For offline or local upgrades, this repository owns the plugin ZIP install
entry: `scripts/install-plugin-zip.py` validates a local ZIP (single
`plugin.json` id/version, optional sha256, traversal/tarball rejection),
applies the module-to-plugin ID mapping and ZIP naming rules, and installs
through QwenPaw's own CLI (`qwenpaw plugin install --force`) or upload API
(`POST /api/plugins/upload?force=true`), with an optional TeamHarness reload.
It replaces the Controller-side `source: "local"` +
`AGENTTEAMS_PLUGIN_ARTIFACT_DIR` flow from AgentTeams PR #1879: no Controller
artifact directory or request field is required, and Core keeps authorization,
target selection and team-wide orchestration. See
[the local plugin install guide](docs/local-plugin-install.md); the Make target
is `make install-local-plugin ARGS="--zip ... --api-base ..."`.

Matrix key maintenance retains its failure counter for the lifetime of each
client. Five consecutive failures make channel health unhealthy; a successful
pass restores healthy status without stopping recovery.

## Managed model protocol

`desired.model.chatModel` selects the native QwenPaw provider driver. When that
field is absent, `QWENPAW_CHAT_MODEL` can select it through the member's environment
parameters, for example `OpenAIResponseModel` for an OpenAI Responses endpoint.
A saved native provider choice is retained when neither is specified; a new
provider uses QwenPaw's existing `OpenAIChatModel` default. This does not change
the selected model, credentials, tool permissions or reasoning level. Choose an
endpoint that supports the requested tools and reasoning together.

Assigned Tasks preserve the native SDK's typed iteration-budget stop through envelope metadata. After native cleanup, the common recovery API can release an attempt only when every admitted operation has a confirmed outcome. Iteration-limit continuation is bounded once per execution node in the process; extra reads do not reset it. Unknown effects and Human cancellation are not automatic-retry permission.
