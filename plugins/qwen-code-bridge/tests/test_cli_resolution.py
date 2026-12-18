# -*- coding: utf-8 -*-
"""Persisted coding-CLI prefix resolution for probes, /version and dispatch."""

from __future__ import annotations

from qwen_code_bridge import version
from qwen_code_bridge.service import CodingCliService


def _persisted_qwen(tmp_path, monkeypatch):
    prefix = tmp_path / "prefix"
    binary = prefix / "bin" / "qwen"
    binary.parent.mkdir(parents=True)
    binary.write_text("#!/bin/sh\n", encoding="utf-8")
    binary.chmod(0o755)
    monkeypatch.setenv("QWEN_CODE_BRIDGE_CLI_PREFIX", str(prefix))
    return binary


def test_resolve_binary_prefers_persisted_prefix(tmp_path, monkeypatch) -> None:
    binary = _persisted_qwen(tmp_path, monkeypatch)

    assert CodingCliService.resolve_binary("qwen-code") == str(binary)


def test_resolve_binary_falls_back_to_path(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("QWEN_CODE_BRIDGE_CLI_PREFIX", raising=False)
    path_dir = tmp_path / "path-bin"
    path_dir.mkdir()
    binary = path_dir / "qwen"
    binary.write_text("#!/bin/sh\n", encoding="utf-8")
    binary.chmod(0o755)
    monkeypatch.setenv("PATH", str(path_dir))

    assert CodingCliService.resolve_binary("qwen-code") == str(binary)
    assert CodingCliService.resolve_binary("not-a-cli") == ""


def test_version_reports_persisted_binary(tmp_path, monkeypatch) -> None:
    binary = _persisted_qwen(tmp_path, monkeypatch)
    monkeypatch.delenv("QWEN_CODE_BRIDGE_CLI", raising=False)

    info = version.version_info()

    assert info["qwen_cli"] == str(binary)


def test_version_keeps_configured_binary_first(tmp_path, monkeypatch) -> None:
    _persisted_qwen(tmp_path, monkeypatch)
    configured = tmp_path / "configured-qwen"
    configured.write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.setenv("QWEN_CODE_BRIDGE_CLI", str(configured))

    info = version.version_info()

    assert info["qwen_cli"] == str(configured)


def test_version_reports_empty_when_no_cli(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("QWEN_CODE_BRIDGE_CLI_PREFIX", raising=False)
    monkeypatch.delenv("QWEN_CODE_BRIDGE_CLI", raising=False)
    monkeypatch.delenv("QWENPAW_WORKING_DIR", raising=False)
    monkeypatch.setenv("PATH", str(tmp_path / "empty-path"))

    info = version.version_info()

    assert info["qwen_cli"] == ""
