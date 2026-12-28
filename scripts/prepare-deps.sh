#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
source versions.env

# Resolve the pinned AgentTeams Core checkout that supplies the runtime-neutral
# TeamHarness/WorkerFlow plugin bundles and the image build context. An
# externally provided AT_SOURCE is used as-is; the default checkout under
# .deps/AgentTeams is fetched/checked out at versions.env's AT_REF.
if [ -n "${AT_SOURCE:-}" ]; then
    AT_ROOT="$(cd "$AT_SOURCE" && pwd)"
    [ -d "$AT_ROOT/plugins" ] || { echo "ERROR: AT_SOURCE is not an AgentTeams checkout: $AT_ROOT" >&2; exit 1; }
else
    AT_ROOT="$ROOT/.deps/AgentTeams"
    if [ ! -d "$AT_ROOT/.git" ]; then
        git clone --no-checkout --depth 1 https://github.com/agentscope-ai/AgentTeams.git "$AT_ROOT"
    fi
    git -C "$AT_ROOT" fetch --depth 1 origin "$AT_REF"
    git -C "$AT_ROOT" checkout --detach "$AT_REF"
fi

# Build the native QwenPaw plugin archives through the same package-plugin
# entry that Core's explicit native packaging uses. Core provides the generic
# plugin bundle; the Harness owns the QwenPaw adapter and archive layout.
PLUGIN_OUT="$AT_ROOT/dist/adapters/qwenpaw"
for plugin in teamharness workerflow; do
    PLUGIN_DIR="$AT_ROOT/plugins/$plugin"
    [ -f "$PLUGIN_DIR/plugin.yaml" ] || { echo "ERROR: missing AgentTeams plugin bundle: $PLUGIN_DIR" >&2; exit 1; }
    make -C "$ROOT" package-plugin PLUGIN_DIR="$PLUGIN_DIR" OUT_DIR="$PLUGIN_OUT"
done
