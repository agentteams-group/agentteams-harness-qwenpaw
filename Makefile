include versions.env

IMAGE ?= ghcr.io/agentteams-group/agentteams-harness-qwenpaw
VERSION ?= v0.1.0
PLATFORMS ?= linux/amd64,linux/arm64
AT_SOURCE ?= .deps/AgentTeams
BUILD_ARGS = --build-context shared=$(AT_SOURCE)/shared/lib --build-context agentteams=$(AT_SOURCE)
export AGENTTEAMS_CORE_SOURCE := $(abspath $(AT_SOURCE))
export PYTHONPATH := $(CURDIR)/src:$(CURDIR)/adapters/matrix:$(PYTHONPATH)

.PHONY: prepare package-plugin install-plugin build push test smoke install-local-plugin local-plugin-api-smoke
prepare:
	bash scripts/prepare-deps.sh

# Package one runtime-neutral plugin bundle (plugin.yaml + prompts/skills/mcp)
# as QwenPaw-native archives. Core's optional native packaging and the image
# build share this entry; callers never pass adapter paths or ZIP layout.
#   make -C <harness> package-plugin PLUGIN_DIR=<bundle dir> OUT_DIR=<out dir>
# Writes <name>-qwenpaw-<version>.zip, <name>-qwenpaw.zip and
# OUT_DIR/native-artifacts.json (see docs/packaging.md).
package-plugin:
	@if [ -z "$(PLUGIN_DIR)" ]; then echo "ERROR: PLUGIN_DIR is required (e.g. PLUGIN_DIR=plugins/teamharness)" >&2; exit 2; fi
	@if [ -z "$(OUT_DIR)" ]; then echo "ERROR: OUT_DIR is required (e.g. OUT_DIR=dist/adapters/qwenpaw)" >&2; exit 2; fi
	@PLUGIN_DIR="$(PLUGIN_DIR)" OUT_DIR="$(OUT_DIR)" ruby scripts/package-plugin.rb

# Verify and install a packaged QwenPaw plugin archive into the local QwenPaw
# runtime. DRY_RUN=1 prints the plan without invoking qwenpaw.
#   make -C <harness> install-plugin PLUGIN_ARCHIVE=<zip> [SHA256=<hex>] [DRY_RUN=1]
install-plugin:
	@if [ -z "$(PLUGIN_ARCHIVE)" ]; then echo "ERROR: PLUGIN_ARCHIVE is required (e.g. PLUGIN_ARCHIVE=dist/adapters/qwenpaw/teamharness-qwenpaw.zip)" >&2; exit 2; fi
	@PLUGIN_ARCHIVE="$(PLUGIN_ARCHIVE)" SHA256="$(SHA256)" MANIFEST="$(MANIFEST)" SHA256SUMS="$(SHA256SUMS)" DRY_RUN="$(DRY_RUN)" QWENPAW_BIN="$(QWENPAW_BIN)" bash scripts/install-plugin.sh

build: prepare
	docker build $(BUILD_ARGS) $(DOCKER_BUILD_ARGS) -t $(IMAGE):$(VERSION) .
push: prepare
	docker buildx build --platform $(PLATFORMS) $(BUILD_ARGS) $(DOCKER_BUILD_ARGS) -t $(IMAGE):$(VERSION) --push .
test:
	python3 -m pytest tests -q
	python3 -m pytest plugins/qwen-code-bridge/tests -q
smoke:
	docker run --rm --network none --entrypoint /opt/venv/qwenpaw/bin/python $(IMAGE):$(VERSION) -c 'from importlib.metadata import distribution; source = distribution("qwenpaw").locate_file("qwenpaw/app/channels/manager.py").read_text(); assert "_pending_enqueues" in source and "replaying %d deferred payload(s)" in source'
	docker run --rm --network none -e AGENTTEAMS_CORE_SOURCE=/at -e PYTHONPATH=/candidate/adapters/matrix:/opt/agentteams/scripts/lib -v "$(CURDIR):/candidate:ro" -v "$(abspath $(AT_SOURCE)):/at:ro" --entrypoint /opt/venv/qwenpaw/bin/python $(IMAGE):$(VERSION) /candidate/tests/native_hitl_smoke.py
	docker run --rm --network none -v "$(CURDIR)/scripts/smoke_plugin_loader.py:/tmp/smoke_plugin_loader.py:ro" --entrypoint /opt/venv/qwenpaw/bin/python $(IMAGE):$(VERSION) /tmp/smoke_plugin_loader.py --plugin-dir /opt/agentteams/plugins/agentteams-matrix-channel
	docker run --rm --entrypoint /opt/venv/qwenpaw/bin/python $(IMAGE):$(VERSION) -c 'import qwenpaw_worker; from qwenpaw.plugins.loader import PluginLoader'
	docker run --rm --network none -v "$(CURDIR)/tests/native_managed_model_smoke.py:/tmp/native_managed_model_smoke.py:ro" --entrypoint /opt/venv/qwenpaw/bin/python $(IMAGE):$(VERSION) /tmp/native_managed_model_smoke.py
	docker run --rm --network none -e PYTHONPATH=/opt/agentteams/scripts/lib -v "$(CURDIR)/tests/native_mcp_session_smoke.py:/tmp/native_mcp_session_smoke.py:ro" --entrypoint /opt/venv/qwenpaw/bin/python $(IMAGE):$(VERSION) /tmp/native_mcp_session_smoke.py
	docker run --rm --entrypoint sh $(IMAGE):$(VERSION) -ec 'for helper in safe-extract-worker-skill.py push-worker-skills.sh; do test -r "/opt/agentteams/agent/skills/worker-management/scripts/$$helper"; done'
	docker run --rm --network none -e INSTALL_PLUGIN_ZIP_SCRIPT=/tmp/install-plugin-zip.py -v "$(CURDIR)/scripts/install-plugin-zip.py:/tmp/install-plugin-zip.py:ro" -v "$(CURDIR)/tests/native_local_plugin_install_smoke.py:/tmp/native_local_plugin_install_smoke.py:ro" --entrypoint /opt/venv/qwenpaw/bin/python $(IMAGE):$(VERSION) /tmp/native_local_plugin_install_smoke.py

# Offline/local plugin ZIP install. Pass CLI arguments through ARGS, for example:
#   make install-local-plugin ARGS="--zip /path/plugin.zip --api-base http://127.0.0.1:8088"
#   make install-local-plugin ARGS="--artifact-dir /releases --module qwenpaw-qwencode-bridge --version 0.4.0 --cli --worker-home /root/manager-workspace"
install-local-plugin:
	python3 scripts/install-plugin-zip.py $(ARGS)

# Opt-in real QwenPaw upload-API + process-restart smoke (starts QwenPaw on
# loopback inside the image; slower than the default smoke target).
local-plugin-api-smoke:
	docker run --rm --network none -e INSTALL_PLUGIN_ZIP_SCRIPT=/tmp/install-plugin-zip.py -v "$(CURDIR)/scripts/install-plugin-zip.py:/tmp/install-plugin-zip.py:ro" -v "$(CURDIR)/tests/native_local_plugin_install_api_smoke.py:/tmp/native_local_plugin_install_api_smoke.py:ro" --entrypoint /opt/venv/qwenpaw/bin/python $(IMAGE):$(VERSION) /tmp/native_local_plugin_install_api_smoke.py

assistant-protocol-smoke:
	docker run --rm --network none -e AT_SOURCE=/at -v "$(abspath $(AT_SOURCE)):/at:ro" -v "$(CURDIR):/harness:ro" --entrypoint /opt/venv/qwenpaw/bin/python $(IMAGE):$(VERSION) /harness/tests/native_assistant_smoke.py
