# QwenPaw Native Plugin Packaging

AgentTeams Core packages every plugin as a runtime-neutral bundle
(`plugin.yaml`, `prompts/`, `skills/`, `mcp/`). Native QwenPaw packaging is
owned by this Harness: Core calls one optional entry point in the selected
Harness checkout and collects the artifacts it declares, without knowing
adapter paths, ZIP layout or native CLI flags.

The same entry point serves Core's explicit native packaging, plugin releases
and the Harness image build.

## Package entry

```sh
make -C <harness> package-plugin PLUGIN_DIR=<bundle dir> OUT_DIR=<output dir>
```

- `PLUGIN_DIR` is a generic plugin bundle directory. It must contain
  `plugin.yaml` plus `prompts/`, `skills/` and `mcp/`; no adapter checkout or
  adapter path is required inside the bundle. A directory extracted from Core's
  runtime-neutral `<name>.tar.gz` can be passed directly; extra bundle entries
  such as `adapters/` or `scripts/` are ignored and never packaged.
- `OUT_DIR` receives the archives and the declaration. It is created if
  missing.
- The Harness resolves the adapter from `plugin.yaml` `metadata.name`
  (`adapters/<name>/`, or the unique adapter whose `adapter.json` declares
  `plugin: <name>`). Supported plugins are `teamharness`, `workerflow`, and
  `agentteams-matrix`; an unsupported plugin or incomplete adapter fails
  clearly.
- `make -n package-plugin` succeeds as a capability probe (Core uses it before
  invoking the entry).

Outputs in `OUT_DIR`:

| File | Meaning |
|:--|:--|
| `<name>-qwenpaw-<version>.zip` | Versioned QwenPaw-installable plugin archive |
| `<name>-qwenpaw.zip` | Stable-name copy of the same archive |
| `native-artifacts.json` | Machine-readable declaration of this invocation |

`native-artifacts.json` follows this contract:

```json
{
  "schemaVersion": 1,
  "harness": {
    "name": "qwenpaw",
    "revision": "<git -C <harness> rev-parse HEAD>"
  },
  "plugin": {
    "name": "<metadata.name>",
    "version": "<metadata.version>"
  },
  "artifacts": [
    {
      "name": "teamharness-qwenpaw-0.1.0.zip",
      "sha256": "<lowercase hex>"
    },
    {
      "name": "teamharness-qwenpaw.zip",
      "sha256": "<lowercase hex>"
    }
  ]
}
```

Artifact names are maintained for image/install compatibility:
`teamharness-qwenpaw-<version>.zip`, `teamharness-qwenpaw.zip`,
`workerflow-qwenpaw-<version>.zip` and `workerflow-qwenpaw.zip`.
For the Matrix channel bundle (`metadata.name: agentteams-matrix`), the
adapter at `adapters/matrix/adapter.json` declares `packageId:
agentteams-matrix-channel`, `artifactStem: agentteams-matrix-channel`,
`packageRoot: agentteams-matrix-channel`, and `stableArtifact: false`. Its
artifact is `agentteams-matrix-channel-<version>.zip` with the payload under
`agentteams-matrix-channel/`, matching the existing Millforge release layout.
The payload copies the bundle's `core/` directory plus the Harness `plugin.py`
/ `agentteams_matrix/` adapter files; the declared plugin name remains
`agentteams-matrix`.

Failure behaviour is fail-closed: a missing or invalid plugin manifest, unknown
adapter, missing adapter file/configuration, missing bundle entry, failed
validation or missing Harness revision exits non-zero and leaves no
`native-artifacts.json` (a stale declaration from an earlier run is removed
before packaging starts). A non-git source tree can supply the revision with
`HARNESS_REVISION=<rev>`.

### Adapter resolution

Each plugin id maps to `adapters/<name>/`:

- `adapter.json` — asset directory, adapter files copied into the plugin root
  (`copy`), optional public skill export (`publicSkills`), optional skill
  aliases (`skillAliases`), validator, and the QwenPaw `plugin.json` metadata
  (`manifest`).
  `packageId` overrides the QwenPaw manifest id and artifact stem when it
  differs from the bundle name (the Matrix channel maps `agentteams-matrix` to
  `agentteams-matrix-channel`). `assetDir: "."` places bundle entries at the
  package root; `bundleEntries` selects which bundle entries are copied
  (default `plugin.yaml`, `prompts`, `skills`, `mcp`; the Matrix channel uses
  `core`).
- `plugin.py` and any other adapter runtime files.
- `scripts/validate-qwenpaw-plugin.rb` — validates the generated package
  (layout, version match, Python syntax) before it is zipped.

The shared builder lives in `scripts/qwenpaw_plugin_builder.rb` and is used by
`scripts/package-plugin.rb`. In-bundle `adapters/` directories are ignored:
adapter files always come from this Harness. The generated archive contains no
Harness source paths, and only the QwenPaw package payload.

`adapters/teamharness/scripts/build-qwenpaw-plugin.rb` and
`adapters/workerflow/scripts/build-qwenpaw-plugin.rb` remain as thin
compatibility wrappers for existing direct Ruby callers; they delegate to the
same builder and print the versioned ZIP path. New callers should use
`make package-plugin`.

## Install entry

```sh
make -C <harness> install-plugin PLUGIN_ARCHIVE=<zip> [SHA256=<hex>] [DRY_RUN=1]
```

`scripts/install-plugin.sh` implements the entry. It:

1. Resolves the archive to an absolute path and verifies its SHA-256 against
   `SHA256`, or a manifest/sums file, or a sibling `native-artifacts.json` /
   `sha256sums.txt`. Verification is fail-closed: with no checksum source the
   install is refused. `MANIFEST=<file>` and `SHA256SUMS=<file>` are also
   accepted by the script (make variables or environment).
2. Rejects local tarballs (`*.tar.gz`, `*.tgz`, `*.tar`) with a clear error
   because the QwenPaw CLI installs plugin directories, not tarballs.
3. With `DRY_RUN=1`, prints the verified checksum and the planned
   `qwenpaw plugin install --force` command, then exits without invoking
   `qwenpaw` and without extracting the archive.
4. Extracts the ZIP into a temporary directory with path-traversal protection
   and accepts either a root `plugin.json` or exactly one top-level package
   directory containing `plugin.json`.
5. Runs `qwenpaw plugin install --force <plugin-dir>`, which hot-loads when
   QwenPaw is running. `QWENPAW_BIN` overrides the CLI path (default
   `qwenpaw`).

The temporary extraction directory is removed on exit, including failures.

## Image build

`make prepare` (and therefore `make build`, `make push`) runs
`scripts/prepare-deps.sh`, which resolves the pinned AgentTeams checkout
(`.deps/AgentTeams` at `versions.env` `AT_REF`, or an existing
`AT_SOURCE` checkout) and calls the same `package-plugin` target for both
plugins:

```sh
make -C <harness> package-plugin PLUGIN_DIR=$AT_SOURCE/plugins/teamharness OUT_DIR=$AT_SOURCE/dist/adapters/qwenpaw
make -C <harness> package-plugin PLUGIN_DIR=$AT_SOURCE/plugins/workerflow  OUT_DIR=$AT_SOURCE/dist/adapters/qwenpaw
```

The Dockerfile keeps copying `dist/adapters/qwenpaw/teamharness-qwenpaw.zip`
and `dist/adapters/qwenpaw/workerflow-qwenpaw.zip` from the `agentteams` build
context. Only one `native-artifacts.json` remains per output directory when
both plugins are packaged there; each Core/release invocation uses its own
`OUT_DIR` declaration.

When AgentTeams Core builds the QwenPaw image it performs its own
`package-plugin` calls into its `dist/adapters/qwenpaw` before the Docker
build, using the same contract.

## Tests

```sh
make prepare
python3 -m pytest tests/test_package_plugin.py tests/test_workerflow_package.py tests/test_workerflow_adapter.py -q
python3 -m pytest tests/test_install_plugin.py -q
```

Packaging tests require Ruby and `make` (they skip without Ruby). They use the
real Core plugin bundles when `.deps/AgentTeams` (or `AT_SOURCE`) is present
and otherwise fall back to `tests/fixtures/plugins/`. Install tests require
Python 3 only and use a stub `qwenpaw` CLI.