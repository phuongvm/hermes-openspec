"""Unit tests for OpenSpec 2.4.2 create/archive instructions schema & tool handling (Task 2.2)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

import schemas
import tools


def test_openspec_instructions_schema_documents_create_and_archive():
    schema = schemas.OPENSPEC_INSTRUCTIONS
    top_desc = schema["description"]
    props = schema["parameters"]["properties"]
    artifact_desc = props["artifact"]["description"]
    change_desc = props["change"]["description"]
    required = schema["parameters"].get("required", [])

    assert "create" in top_desc
    assert "archive" in top_desc
    assert "create" in artifact_desc
    assert "archive" in artifact_desc
    assert "change" not in required
    assert "optional" in change_desc.lower() or "create" in change_desc.lower()


def test_openspec_instructions_create_succeeds_without_change_and_without_fallback(tmp_path: Path):
    exe = tools._openspec_bin()
    if not exe:
        pytest.skip("openspec CLI is not available")

    subprocess.run(
        [exe, "init", "--tools", "none", str(tmp_path)],
        check=True,
        capture_output=True,
        text=True,
    )
    (tmp_path / "openspec" / "config.yaml").write_text(
        "schema: spec-driven\n"
        "context: |\n"
        "  Dual-Runtime governance context.\n",
        encoding="utf-8",
    )

    result = json.loads(
        tools.openspec_instructions({"workdir": str(tmp_path), "artifact": "create"})
    )

    assert result["ok"] is True, result
    assert result["exit_code"] == 0
    stdout = result["stdout"]
    assert isinstance(stdout, dict)
    assert "fallback" not in stdout
    assert "root" in stdout


def test_openspec_instructions_archive_returns_242_guidance_and_context_without_fallback(
    tmp_path: Path,
):
    exe = tools._openspec_bin()
    if not exe:
        pytest.skip("openspec CLI is not available")

    subprocess.run(
        [exe, "init", "--tools", "none", str(tmp_path)],
        check=True,
        capture_output=True,
        text=True,
    )
    (tmp_path / "openspec" / "config.yaml").write_text(
        "schema: spec-driven\n"
        "context: |\n"
        "  Dual-Runtime archive context.\n"
        "operations:\n"
        "  archive:\n"
        "    guidance:\n"
        "      - Use openspec_change_archive after Commander approval.\n",
        encoding="utf-8",
    )
    change_dir = tmp_path / "openspec" / "changes" / "demo-archive"
    change_dir.mkdir(parents=True)
    (change_dir / ".openspec.yaml").write_text("schema: spec-driven\n", encoding="utf-8")
    (change_dir / "proposal.md").write_text("# Demo Archive\n", encoding="utf-8")

    result = json.loads(
        tools.openspec_instructions(
            {"workdir": str(tmp_path), "artifact": "archive", "change": "demo-archive"}
        )
    )

    assert result["ok"] is True, result
    assert result["exit_code"] == 0
    stdout = result["stdout"]
    assert isinstance(stdout, dict)
    assert "fallback" not in stdout
    assert stdout.get("changeName") == "demo-archive"
    rendered = json.dumps(stdout)
    assert "Dual-Runtime archive context." in rendered
    assert "openspec_change_archive" in rendered
