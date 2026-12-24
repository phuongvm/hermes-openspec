"""Unit tests for OpenSpec 2.4.2 openspec_sync_specs parity (Task 2.3).

Covers:
- ## RENAMED Requirements (FROM:/TO:) in deterministic RENAMED -> REMOVED -> MODIFIED -> ADDED order
- 6-condition retire_capabilities: true retirement guard (strict YAML boolean, bounded dir pruning,
  symlink refusal, well-formed Purpose, non-empty pre-sync spec, zero extra non-standard sections,
  never writing empty ## Requirements)
- Fail-closed guard on MODIFIED / RENAMED / unmarked REMOVED-only deltas targeting non-existent specs
- _check_delta_specs_synced parity for retired capabilities and RENAMED requirements
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

import tools


def _init_change(tmp_path: Path, change: str, metadata_yaml: str = "schema: spec-driven\n") -> Path:
    ch = tmp_path / "openspec" / "changes" / change
    ch.mkdir(parents=True, exist_ok=True)
    (ch / ".openspec.yaml").write_text(metadata_yaml, encoding="utf-8")
    (ch / "proposal.md").write_text(f"# {change}\n", encoding="utf-8")
    return ch


def _write_canonical_spec(tmp_path: Path, rel_dir: str, content: str) -> Path:
    spec_file = tmp_path / "openspec" / "specs" / rel_dir / "spec.md"
    spec_file.parent.mkdir(parents=True, exist_ok=True)
    spec_file.write_text(content, encoding="utf-8")
    return spec_file


def _write_delta_spec(change_dir: Path, rel_dir: str, content: str) -> Path:
    delta_file = change_dir / "specs" / rel_dir / "spec.md"
    delta_file.parent.mkdir(parents=True, exist_ok=True)
    delta_file.write_text(content, encoding="utf-8")
    return delta_file


def test_renamed_requirements_preserve_order_scenarios_and_merge_before_modified(tmp_path: Path):
    ch = _init_change(tmp_path, "rename-order")
    canon = _write_canonical_spec(
        tmp_path,
        "core-cap",
        "# Core Cap Specification\n\n"
        "## Purpose\n"
        "Core capability purpose statement exceeding fifty characters cleanly.\n\n"
        "## Requirements\n\n"
        "### Requirement: First Legacy\n"
        "The system SHALL handle first legacy.\n\n"
        "#### Scenario: First legacy case\n"
        "- **WHEN** legacy runs\n"
        "- **THEN** legacy passes\n\n"
        "### Requirement: Middle Pure Rename\n"
        "The system SHALL keep middle behavior intact.\n\n"
        "#### Scenario: Middle preserved scenario\n"
        "- **WHEN** middle runs\n"
        "- **THEN** middle stays intact\n\n"
        "### Requirement: Third Rename And Modify\n"
        "The system SHALL run third old text.\n\n"
        "#### Scenario: Third case\n"
        "- **WHEN** third runs\n"
        "- **THEN** old outcome\n\n"
        "### Requirement: Tail Anchor\n"
        "The system SHALL keep tail anchor at end of existing items.\n\n"
        "#### Scenario: Tail case\n"
        "- **WHEN** tail runs\n"
        "- **THEN** tail passes\n",
    )

    _write_delta_spec(
        ch,
        "core-cap",
        "# Spec Delta: Core Cap\n\n"
        "## RENAMED Requirements\n\n"
        "- FROM: `### Requirement: Middle Pure Rename`\n"
        "- TO: `### Requirement: Middle Clean Name`\n"
        "- FROM: ### Requirement: Third Rename And Modify\n"
        "- TO: ### Requirement: Third Upgraded Name\n\n"
        "## REMOVED Requirements\n\n"
        "- `### Requirement: First Legacy`\n\n"
        "## MODIFIED Requirements\n\n"
        "### Requirement: Third Upgraded Name\n"
        "The system SHALL run third upgraded text.\n\n"
        "#### Scenario: Third case\n"
        "- **WHEN** third runs\n"
        "- **THEN** upgraded outcome\n\n"
        "## ADDED Requirements\n\n"
        "### Requirement: Appended Last\n"
        "The system SHALL append added requirements after existing slots.\n\n"
        "#### Scenario: Appended case\n"
        "- **WHEN** appended runs\n"
        "- **THEN** appended passes\n",
    )

    # Before sync, _check_delta_specs_synced detects unsynced RENAMED/MODIFIED/ADDED/REMOVED
    unsynced_before = tools._check_delta_specs_synced(tmp_path, ch)
    assert len(unsynced_before) == 1

    res = json.loads(tools.openspec_sync_specs({"workdir": str(tmp_path), "change": "rename-order"}))
    assert res["ok"] is True, res
    counts = res["synced_specs"][0]["counts"]
    assert counts["renamed"] == 2
    assert counts["removed"] == 1
    assert counts["modified"] == 1
    assert counts["added"] == 1

    merged = canon.read_text(encoding="utf-8")
    assert "First Legacy" not in merged
    assert "Middle Pure Rename" not in merged
    assert "Third Rename And Modify" not in merged
    assert "Middle preserved scenario" in merged
    assert "upgraded outcome" in merged

    # Verify in-place ordering: Middle Clean Name -> Third Upgraded Name -> Tail Anchor -> Appended Last
    headers = [
        line.strip()
        for line in merged.splitlines()
        if line.strip().startswith("### Requirement:")
    ]
    assert headers == [
        "### Requirement: Middle Clean Name",
        "### Requirement: Third Upgraded Name",
        "### Requirement: Tail Anchor",
        "### Requirement: Appended Last",
    ]

    assert tools._check_delta_specs_synced(tmp_path, ch) == []

    # Idempotent re-run succeeds without error
    res2 = json.loads(tools.openspec_sync_specs({"workdir": str(tmp_path), "change": "rename-order"}))
    assert res2["ok"] is True, res2
    assert canon.read_text(encoding="utf-8") == merged


@pytest.mark.parametrize(
    "delta_body,err_fragment",
    [
        (
            "## RENAMED Requirements\n\n- FROM: `### Requirement: Alpha`\n",
            "RENAMED",
        ),
        (
            "## RENAMED Requirements\n\n- TO: `### Requirement: Beta`\n",
            "RENAMED",
        ),
        (
            "## RENAMED Requirements\n\n"
            "- FROM: `### Requirement: NonExistent`\n"
            "- TO: `### Requirement: Beta`\n",
            "not found",
        ),
        (
            "## RENAMED Requirements\n\n"
            "- FROM: `### Requirement: Alpha`\n"
            "- TO: `### Requirement: ExistingOther`\n",
            "already exists",
        ),
        (
            "## RENAMED Requirements\n\n"
            "- FROM: `### Requirement: Alpha`\n"
            "- TO: `### Requirement: Alpha2`\n\n"
            "## MODIFIED Requirements\n\n"
            "### Requirement: Alpha\n"
            "The system SHALL fail when modifying old name.\n\n"
            "#### Scenario: S\n"
            "- **WHEN** w\n"
            "- **THEN** t\n",
            "NEW header",
        ),
    ],
)
def test_renamed_malformed_or_conflicting_deltas_fail_closed(
    tmp_path: Path, delta_body: str, err_fragment: str
):
    ch = _init_change(tmp_path, "bad-rename")
    original = (
        "# Sample Specification\n\n"
        "## Purpose\n"
        "Sample purpose statement with more than fifty characters for strict mode.\n\n"
        "## Requirements\n\n"
        "### Requirement: Alpha\n"
        "The system SHALL do alpha.\n\n"
        "#### Scenario: A\n"
        "- **WHEN** a\n"
        "- **THEN** b\n\n"
        "### Requirement: ExistingOther\n"
        "The system SHALL do other.\n\n"
        "#### Scenario: O\n"
        "- **WHEN** o\n"
        "- **THEN** p\n"
    )
    canon = _write_canonical_spec(tmp_path, "sample", original)
    _write_delta_spec(ch, "sample", f"# Spec Delta\n\n{delta_body}")

    res = json.loads(tools.openspec_sync_specs({"workdir": str(tmp_path), "change": "bad-rename"}))
    assert res["ok"] is False, res
    assert err_fragment.lower() in res["error"].lower()
    assert canon.read_text(encoding="utf-8") == original


def test_retire_capabilities_unlinks_spec_prunes_bounded_dirs_and_counts_as_synced(tmp_path: Path):
    ch = _init_change(
        tmp_path,
        "retire-nested",
        metadata_yaml="schema: spec-driven\nretire_capabilities: true\n",
    )
    canon = _write_canonical_spec(
        tmp_path,
        "auth/legacy/tokens",
        "# Legacy Tokens Specification\n\n"
        "## Purpose\n"
        "Legacy token capability scheduled for full retirement.\n\n"
        "## Requirements\n\n"
        "### Requirement: Legacy Token Validation\n"
        "The system SHALL validate legacy tokens.\n\n"
        "#### Scenario: Valid token\n"
        "- **WHEN** token is checked\n"
        "- **THEN** it validates\n",
    )
    _write_delta_spec(
        ch,
        "auth/legacy/tokens",
        "# Spec Delta\n\n"
        "## REMOVED Requirements\n\n"
        "### Requirement: Legacy Token Validation\n",
    )

    assert tools._check_delta_specs_synced(tmp_path, ch) != []

    # dry_run previews retirement without unlinking
    dry = json.loads(
        tools.openspec_sync_specs(
            {"workdir": str(tmp_path), "change": "retire-nested", "dry_run": True}
        )
    )
    assert dry["ok"] is True, dry
    assert dry["synced_specs"][0]["retired"] is True
    assert canon.is_file()

    # Live run unlinks spec.md and prunes empty parents strictly below openspec/specs/
    res = json.loads(
        tools.openspec_sync_specs({"workdir": str(tmp_path), "change": "retire-nested"})
    )
    assert res["ok"] is True, res
    assert res["synced_specs"][0]["retired"] is True
    assert not canon.exists()
    assert not (tmp_path / "openspec" / "specs" / "auth").exists()
    assert (tmp_path / "openspec" / "specs").is_dir()

    # _check_delta_specs_synced treats retired capability as synced
    assert tools._check_delta_specs_synced(tmp_path, ch) == []

    # Re-running sync on already-retired capability is an idempotent no-op
    res2 = json.loads(
        tools.openspec_sync_specs({"workdir": str(tmp_path), "change": "retire-nested"})
    )
    assert res2["ok"] is True, res2
    assert not canon.exists()


@pytest.mark.parametrize(
    "metadata_yaml",
    [
        "schema: spec-driven\n",
        "schema: spec-driven\nretire_capabilities: false\n",
        'schema: spec-driven\nretire_capabilities: "false"\n',
        'schema: spec-driven\nretire_capabilities: "true"\n',
        "schema: spec-driven\nretire_capabilities: 'true'\n",
        "schema: spec-driven\nretire_capabilities: 1\n",
        "schema: spec-driven\nretire_capabilities: yes\n",
        "schema: [unclosed\nretire_capabilities: true\n",
    ],
)
def test_retire_capabilities_rejects_missing_or_non_boolean_yaml_markers(
    tmp_path: Path, metadata_yaml: str
):
    ch = _init_change(tmp_path, "retire-blocked", metadata_yaml=metadata_yaml)
    original = (
        "# Single Req Specification\n\n"
        "## Purpose\n"
        "Single requirement specification used to verify strict boolean retirement.\n\n"
        "## Requirements\n\n"
        "### Requirement: Only Requirement\n"
        "The system SHALL have one requirement.\n\n"
        "#### Scenario: Only\n"
        "- **WHEN** run\n"
        "- **THEN** ok\n"
    )
    canon = _write_canonical_spec(tmp_path, "single-req", original)
    _write_delta_spec(
        ch,
        "single-req",
        "# Spec Delta\n\n## REMOVED Requirements\n\n### Requirement: Only Requirement\n",
    )

    res = json.loads(
        tools.openspec_sync_specs({"workdir": str(tmp_path), "change": "retire-blocked"})
    )
    assert res["ok"] is False, f"Expected failure for metadata={metadata_yaml!r}, got {res}"
    assert "retire_capabilities" in res["error"]
    # Never writes empty ## Requirements; original file stays intact
    assert canon.is_file()
    assert canon.read_text(encoding="utf-8") == original


@pytest.mark.parametrize(
    "bad_canonical",
    [
        # Condition 2: Missing ## Purpose
        "# No Purpose Specification\n\n"
        "## Requirements\n\n"
        "### Requirement: Sole Req\n"
        "The system SHALL work.\n\n"
        "#### Scenario: S\n"
        "- **WHEN** w\n"
        "- **THEN** t\n",
        # Condition 3: Main spec was already empty before sync
        "# Empty Specification\n\n"
        "## Purpose\n"
        "Already had zero requirements prior to sync.\n\n"
        "## Requirements\n",
        # Condition 4: Extra non-standard top-level ## section that deletion would destroy
        "# Extra Section Specification\n\n"
        "## Purpose\n"
        "Valid purpose text.\n\n"
        "## Requirements\n\n"
        "### Requirement: Sole Req\n"
        "The system SHALL work.\n\n"
        "#### Scenario: S\n"
        "- **WHEN** w\n"
        "- **THEN** t\n\n"
        "## Operational Notes\n\n"
        "Important manual notes that must not be silently deleted.\n",
    ],
)
def test_retire_capabilities_rejects_structural_violations(tmp_path: Path, bad_canonical: str):
    ch = _init_change(
        tmp_path,
        "retire-struct",
        metadata_yaml="schema: spec-driven\nretire_capabilities: true\n",
    )
    canon = _write_canonical_spec(tmp_path, "struct-cap", bad_canonical)
    _write_delta_spec(
        ch,
        "struct-cap",
        "# Spec Delta\n\n## REMOVED Requirements\n\n### Requirement: Sole Req\n",
    )

    res = json.loads(
        tools.openspec_sync_specs({"workdir": str(tmp_path), "change": "retire-struct"})
    )
    assert res["ok"] is False, res
    assert canon.is_file()
    assert canon.read_text(encoding="utf-8") == bad_canonical


def test_retire_capabilities_refuses_symlinked_canonical_target(tmp_path: Path, monkeypatch):
    ch = _init_change(
        tmp_path,
        "retire-symlink",
        metadata_yaml="schema: spec-driven\nretire_capabilities: true\n",
    )
    external_file = tmp_path / "external_secret_spec.md"
    content = (
        "# External Specification\n\n"
        "## Purpose\n"
        "External file that must never be unlinked through a symlink.\n\n"
        "## Requirements\n\n"
        "### Requirement: External Req\n"
        "The system SHALL protect external targets.\n\n"
        "#### Scenario: Protected\n"
        "- **WHEN** retiring\n"
        "- **THEN** symlink is refused\n"
    )
    external_file.write_text(content, encoding="utf-8")
    _write_delta_spec(
        ch,
        "sym-cap",
        "# Spec Delta\n\n## REMOVED Requirements\n\n### Requirement: External Req\n",
    )

    canon_dir = tmp_path / "openspec" / "specs" / "sym-cap"
    canon_dir.mkdir(parents=True, exist_ok=True)
    canon_path = canon_dir / "spec.md"

    created_real_symlink = False
    try:
        os.symlink(external_file, canon_path)
        created_real_symlink = True
    except OSError:
        canon_path.write_text(content, encoding="utf-8")
        orig_is_symlink = Path.is_symlink

        def _fake_is_symlink(self: Path) -> bool:
            if os.path.normcase(str(self)) == os.path.normcase(str(canon_path)):
                return True
            return orig_is_symlink(self)

        monkeypatch.setattr(Path, "is_symlink", _fake_is_symlink)

    res = json.loads(
        tools.openspec_sync_specs({"workdir": str(tmp_path), "change": "retire-symlink"})
    )
    assert res["ok"] is False, res
    assert "symlink" in res["error"].lower()
    assert external_file.is_file()
    if created_real_symlink:
        assert canon_path.is_symlink()
    else:
        assert canon_path.is_file()


@pytest.mark.parametrize(
    "delta_body",
    [
        "## MODIFIED Requirements\n\n"
        "### Requirement: Missing Base\n"
        "The system SHALL fail.\n\n"
        "#### Scenario: S\n"
        "- **WHEN** w\n"
        "- **THEN** t\n",
        "## ADDED Requirements\n\n"
        "### Requirement: Added One\n"
        "The system SHALL add.\n\n"
        "#### Scenario: S\n"
        "- **WHEN** w\n"
        "- **THEN** t\n\n"
        "## MODIFIED Requirements\n\n"
        "### Requirement: Missing Base\n"
        "The system SHALL fail.\n\n"
        "#### Scenario: S2\n"
        "- **WHEN** w\n"
        "- **THEN** t\n",
        "## RENAMED Requirements\n\n"
        "- FROM: `### Requirement: Old`\n"
        "- TO: `### Requirement: New`\n",
        "## REMOVED Requirements\n\n"
        "### Requirement: Already Gone Without Marker\n",
    ],
)
def test_non_existent_canonical_spec_fails_closed_on_modified_renamed_or_unmarked_removed(
    tmp_path: Path, delta_body: str
):
    ch = _init_change(tmp_path, "new-spec-guard")
    _write_delta_spec(ch, "non-existent-cap", f"# Spec Delta\n\n{delta_body}")

    res = json.loads(
        tools.openspec_sync_specs({"workdir": str(tmp_path), "change": "new-spec-guard"})
    )
    assert res["ok"] is False, res
    assert not (tmp_path / "openspec" / "specs" / "non-existent-cap").exists()
