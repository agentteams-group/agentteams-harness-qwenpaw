# WorkerFlow QwenPaw Adapter

This adapter packages WorkerFlow as a QwenPaw plugin from the runtime-neutral
WorkerFlow bundle (`plugin.yaml`, `prompts/`, `skills/`, `mcp/`). It lives in
the QwenPaw Harness, which owns adapter resolution and the native archive
layout.

- `plugin.py` registers the WorkerFlow skill provider and HTTP routes through
  the public QwenPaw plugin API.
- `adapter.json` declares the adapter files, validator and generated
  `plugin.json` metadata.
- `scripts/validate-qwenpaw-plugin.rb` validates the generated package.
- `scripts/build-qwenpaw-plugin.rb` is a compatibility wrapper for direct Ruby
  callers; new callers use `make package-plugin`.

Build and install through the Harness entries (see
[`docs/packaging.md`](../../docs/packaging.md)):

```sh
make package-plugin PLUGIN_DIR=<workerflow bundle> OUT_DIR=<output dir>
make install-plugin PLUGIN_ARCHIVE=<output dir>/workerflow-qwenpaw.zip SHA256=<hex> [DRY_RUN=1]
```

WorkerFlow is Worker-local. It does not install TeamHarness project, task, room,
or requester routing behavior.
