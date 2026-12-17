from pathlib import Path
import tomllib


ROOT = Path(__file__).resolve().parents[1]
AT_ROOT = ROOT.parent if (ROOT.parent / "plugins").is_dir() else ROOT / ".deps" / "AgentTeams"


def test_qwenpaw_acp_api_is_compatible() -> None:
    from acp import SetSessionModelResponse

    assert SetSessionModelResponse is not None


def test_controller_can_invoke_the_skill_scanner_without_the_entrypoint() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    path = dockerfile.index("ENV PATH=/opt/venv/qwenpaw/bin:${PATH}")
    assert dockerfile.index("RUN python3 -c 'from qwenpaw.security.skill_scanner.scanner import SkillScanner; SkillScanner()'") > path


def test_worker_and_image_target_qwenpaw_2_2_0() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")

    assert project["project"]["requires-python"] == ">=3.11,<3.14"
    assert "qwenpaw==2.2.2.post1" in project["project"]["dependencies"]
    assert "agent-client-protocol>=0.9.0,<0.11.0" in project["project"]["dependencies"]
    assert "ARG QWENPAW_PIP_SPEC=qwenpaw==2.2.2.post1" in dockerfile


def test_image_resolves_the_pinned_mcp_dependencies_with_qwenpaw() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    dependencies = set(project["project"]["dependencies"])
    assert {"fastmcp==3.4.11", "mcp==1.30.0", "pydantic==2.14.4"} <= dependencies

    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8").replace("\\\n", " ")
    install = next(line for line in dockerfile.splitlines() if '"${QWENPAW_PIP_SPEC}"' in line)
    assert install.count("pip install") == 1
    assert "/tmp/qwenpaw-worker/" in install


def test_runtime_uses_public_qwenpaw_extension_points_only() -> None:
    sources = "\n".join(
        path.read_text(encoding="utf-8")
        for path in (
            ROOT / "src" / "qwenpaw_worker" / "worker.py",
            ROOT / "src" / "qwenpaw_worker" / "update.py",
            ROOT / "adapters" / "teamharness" / "plugin.py",
            AT_ROOT / "plugins" / "workerflow" / "adapters" / "qwenpaw" / "plugin.py",
        )
    )
    for forbidden in (
        "QwenPawAgent._acting",
        "legacy_mcp_client_to_driver",
        "SkillPoolService",
        "save_agent_config",
        "ProviderManager",
        "get_access_control_store",
    ):
        assert forbidden not in sources

def test_image_includes_native_browser_runtime():
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "chromium" in dockerfile.split("&& rm -rf /var/lib/apt/lists/")[0]
    assert "libatomic1" in dockerfile.split("&& rm -rf /var/lib/apt/lists/")[0]
