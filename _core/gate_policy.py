"""Unified runtime-agnostic governance gate engine (Gates 1A, 2, 3, 4, 5) — stdlib only."""

from __future__ import annotations

from dataclasses import dataclass, field
import importlib
import importlib.util
import os
import posixpath
import re
import subprocess
import sys
import tempfile
import types
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from . import artifacts_index, audit_log, shell_guard

PROPOSAL_TARGET_RE = re.compile(
    r"^(?:(?P<root>.+?)/)?openspec/changes/(?P<slug>[A-Za-z0-9._-]+)/proposal\.md$",
    re.IGNORECASE,
)
PROJECT_SKILL_TARGET_RE = re.compile(
    r"^(?:(?P<root>.+?)/)?(?P<skills_base>\.(?:agents|hermes)/skills)/(?P<rel>.+)$",
    re.IGNORECASE,
)
HERMES_CONFIG_TARGET_RE = re.compile(
    r"^(?:(?P<prefix>.+?)/)?(?P<rel>_config/(?:.+?/)?hermes/(?:.+?/)?config\.yaml)$",
    re.IGNORECASE,
)
EXCLUDED_SKILL_PATH_PARTS = frozenset(
    {".git", "__pycache__", ".pytest_cache", "node_modules", ".venv", "venv"}
)
DATE_PREFIX_RE = re.compile(r"^\d{4}-\d{2}-\d{2}-(?P<bare>[A-Za-z0-9._-]+)$")
ARCHIVE_SPAN_RE = re.compile(
    r"(?:(?:[A-Za-z]:/|(?<![A-Za-z0-9._:-])/)(?:[^\s\"'`<>|()[\],;]+?/)?)?"
    r"(?:[A-Za-z0-9._-]+/)*openspec/changes/archive/[A-Za-z0-9._/-]+",
    re.IGNORECASE,
)
ROOTED_CHANGE_RE = re.compile(
    r"(?P<root>(?:[A-Za-z]:/|(?<![A-Za-z0-9._:-])/)(?:[^\s\"'`<>|()[\],;]+?/)?openspec)"
    r"/changes/(?P<slug>[A-Za-z0-9._-]+)(?:/[A-Za-z0-9._/-]+)?",
    re.IGNORECASE,
)
V4A_PATCH_FILE_RE = re.compile(
    r"^\*{3}\s+(?:Update File|Add File|Move to|Move File)\s*:\s*(?P<path>.+?)\s*$",
    re.MULTILINE,
)

# Gate 2 write-worker detection and anchored Track A / Track B contracts
WRITE_WORKER_NAME_RE = re.compile(r"^(?:coder|impl|dev)(?:$|[-_])", re.IGNORECASE)
WRITE_SUBAGENT_ROLE_RE = re.compile(r"\b(?:coder|implementer|impl|developer|dev)\b", re.IGNORECASE)
DELEGATE_CODER_HINT_RE = re.compile(
    r"(?:^|\s)(?:@coder\b|role\s*:\s*(?:coder|impl|dev)\b|profiles/coder/SOUL\.md)",
    re.IGNORECASE | re.MULTILINE,
)
TRACK_A_ANCHORED_RE = re.compile(r"^\s*-?\s*(?:TRACK:\s*)?Track\s+A\b", re.IGNORECASE | re.MULTILINE)
TRACK_B_ANCHORED_RE = re.compile(
    r"^\s*-?\s*(?:TRACK:\s*Track\s+B|Mode:\s*(?:crew-no-spec|hermes-swarm-fast))\b",
    re.IGNORECASE | re.MULTILINE,
)

# Stdlib fallback cushion for Gate 4 when HERMES_SKILLS_GUARD_PATH is unset and skills_guard is absent
_CUSHION_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "curl_pipe_shell",
        re.compile(r"\b(?:curl|wget)\b[^\n|]{0,200}\|\s*(?:sudo\s+)?(?:sh|bash|zsh)\b", re.IGNORECASE),
        "Remote download piped directly into shell",
    ),
    (
        "hardcoded_secret",
        re.compile(r"(?<![A-Za-z0-9_-])(?:sk-|ghp_|eyJhbGci|hch_|pdl_sdbx_)[A-Za-z0-9._-]{16,}"),
        "Potential hardcoded >=20-char credential/token literal",
    ),
    (
        "system_overwrite",
        re.compile(r">\s*/etc/|>>\s*~?/\.ssh/authorized_keys", re.IGNORECASE),
        "Direct write to /etc/ or SSH authorized_keys",
    ),
)

_CACHED_SKILL_GUARD_MODULE: Any = None
_CACHED_SKILL_GUARD_PATH: Path | None = None


def _allow(gate_id: str, reason_code: str = "allowed", reason: str = "") -> dict[str, Any]:
    return {
        "decision": "allow",
        "gate_id": gate_id,
        "reason_code": reason_code,
        "reason": reason,
        "denied_cmd": None,
    }


def _deny(
    gate_id: str,
    reason_code: str,
    reason: str,
    *,
    denied_cmd: str | None = None,
) -> dict[str, Any]:
    return {
        "decision": "deny",
        "gate_id": gate_id,
        "reason_code": reason_code,
        "reason": reason,
        "denied_cmd": denied_cmd,
    }


def _strip_date_prefix(name: str) -> str:
    m = DATE_PREFIX_RE.match(name.strip())
    return m.group("bare") if m else name.strip()


def _normalize_posix(raw_path: str) -> str:
    norm = raw_path.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def _extract_target_paths(tool_name: str, args: Mapping[str, Any]) -> list[str]:
    """Normalize target file paths across Antigravity write_file/edit_file and Hermes write_file/patch (including V4A)."""
    paths: list[str] = []
    for key in ("Path", "path", "TargetFile", "target_file"):
        val = str(args.get(key) or "").strip()
        if val:
            paths.append(val)
            break

    if tool_name == "patch" and (
        str(args.get("mode") or "").strip().lower() == "patch" or isinstance(args.get("patch"), str)
    ):
        patch_text = str(args.get("patch") or "")
        for match in V4A_PATCH_FILE_RE.finditer(patch_text):
            p = match.group("path").strip()
            if p and p not in paths:
                paths.append(p)
    return paths


# --------------------------------------------------------------------------- #
# Gate 1A: On-Disk Exploration Enforcement for `proposal.md`
# --------------------------------------------------------------------------- #


def evaluate_gate_1a_proposal_write(
    tool_name: str,
    args: Mapping[str, Any],
    *,
    gate_loader: Callable[[], Any] | None = None,
    base_workspace: Path,
) -> dict[str, Any]:
    """Deny creating/editing `*/openspec/changes/<slug>/proposal.md` without an on-disk exploration document."""
    raw_paths = _extract_target_paths(tool_name, args)
    if not raw_paths:
        return _allow("gate_1a", "no_target_path")

    for raw_path in raw_paths:
        normalized = _normalize_posix(raw_path)
        low_norm = normalized.lower()
        if "/openspec/changes/archive/" in low_norm or low_norm.startswith("openspec/changes/archive/"):
            continue

        match = PROPOSAL_TARGET_RE.match(normalized)
        if not match:
            continue

        slug = match.group("slug")
        if not slug or slug.lower() == "archive":
            continue

        root_part = match.group("root")
        if root_part:
            root_path = Path(root_part)
            if not root_path.is_absolute():
                root_path = base_workspace / root_path
            openspec_root = root_path / "openspec"
        else:
            openspec_root = base_workspace / "openspec"

        try:
            gate_mod = gate_loader() if gate_loader is not None else artifacts_index
            resolver = getattr(gate_mod, "resolve_external_exploration_path", artifacts_index.resolve_external_exploration_path)
            ext_exp = resolver(openspec_root, slug)
            gate_res = gate_mod.evaluate_change_gate(
                openspec_root,
                slug,
                "explore_ready",
                exploration_path=ext_exp,
            )
        except Exception as exc:
            return _deny(
                "gate_1a",
                "evaluator_unavailable",
                f"Governance gate evaluator unavailable (fail-closed): {exc}",
            )

        if not (bool(gate_res.get("allowed")) or (ext_exp is not None and Path(ext_exp).is_file())):
            return _deny(
                "gate_1a",
                "missing_exploration",
                (
                    f"Blocked write to `{openspec_root.as_posix()}/changes/{slug}/proposal.md`: "
                    f"Stage 1A requires an on-disk exploration document first. Create "
                    f"`{openspec_root.as_posix()}/changes/{slug}/explorations/<YYYY-MM-DD>-{slug}-exploration.md` "
                    f"(or link an existing exploration in `.openspec.yaml` `x-exploration` / "
                    f"`workspace/explorations/*{slug}*.md`) before authoring `proposal.md`."
                ),
            )

    return _allow("gate_1a")


# --------------------------------------------------------------------------- #
# Gate 2: Phase 2 Track A Write-Worker Spawn Gate
# --------------------------------------------------------------------------- #


def extract_active_change_targets(
    brief: str,
    *,
    gate_mod: Any,
    base_workspace: Path,
) -> list[tuple[Path, str]]:
    """Extract active `<openspec_root>, <slug>` targets from a worker brief, ignoring archived references."""
    norm_brief = brief.replace("\\", "/")
    active_brief = ARCHIVE_SPAN_RE.sub(" ", norm_brief)

    targets: list[tuple[Path, str]] = []
    seen: set[tuple[str, str]] = set()
    remainder_chars = list(active_brief)

    def _add_target(os_root: Path, raw_slug: str) -> None:
        slug = raw_slug.rstrip(".")
        if not slug or slug.lower() == "archive":
            return
        key = (os_root.as_posix().rstrip("/").lower(), slug)
        if key not in seen:
            seen.add(key)
            targets.append((os_root, slug))

    for match in ROOTED_CHANGE_RE.finditer(active_brief):
        root_str = match.group("root")
        slug = match.group("slug")
        _add_target(Path(root_str), slug)
        start, end = match.span()
        for idx in range(start, end):
            remainder_chars[idx] = " "

    remainder_brief = "".join(remainder_chars)
    extracted = gate_mod.extract_openspec_refs(remainder_brief)
    fallback_changes = {
        str(c).rstrip(".")
        for c in (extracted.get("changes") or set())
        if str(c).rstrip(".") and str(c).rstrip(".").lower() != "archive"
    }
    if fallback_changes:
        default_os_root = base_workspace / "openspec"
        dated_entries = {c for c in fallback_changes if DATE_PREFIX_RE.match(c)}
        synthetic_bares = {_strip_date_prefix(c) for c in dated_entries}
        for c in sorted(fallback_changes):
            if c in synthetic_bares and not (default_os_root / "changes" / c).is_dir():
                continue
            _add_target(default_os_root, c)

    return targets


def _extract_worker_spawn_items(tool_name: str, args: Mapping[str, Any]) -> list[tuple[str, str]]:
    """Return list of (worker_label, brief_text) pairs that require Gate 2 verification."""
    low = tool_name.strip().lower()

    if low == "swarm":
        action = str(args.get("action") or "").strip().lower()
        if action != "add":
            return []
        role_name = str(args.get("name") or "").strip()
        workspace = str(args.get("workspace") or "").strip().lower()
        if WRITE_WORKER_NAME_RE.match(role_name) or workspace == "branch":
            return [(role_name or "branch-worker", str(args.get("brief") or ""))]
        return []

    if low == "invoke_subagent":
        role = str(args.get("Role") or args.get("role") or "").strip()
        workspace = str(args.get("Workspace") or args.get("workspace") or "").strip().lower()
        if WRITE_SUBAGENT_ROLE_RE.search(role) or workspace == "branch":
            prompt = str(args.get("Prompt") or args.get("prompt") or "")
            return [(role or "subagent-branch", prompt)]
        return []

    if low == "crew_card_create":
        assignee = str(args.get("assignee") or args.get("role") or "").strip()
        body_parts = [
            str(args.get("title") or ""),
            str(args.get("goal") or ""),
            str(args.get("body") or ""),
            str(args.get("description") or ""),
        ]
        combined = "\n".join(p for p in body_parts if p.strip())
        if WRITE_WORKER_NAME_RE.match(assignee) or DELEGATE_CODER_HINT_RE.search(combined):
            return [(assignee or "crew-coder", combined)]
        return []

    if low == "delegate_task":
        items: list[tuple[str, str]] = []
        tasks = args.get("tasks")
        entries: list[Mapping[str, Any]] = []
        if isinstance(tasks, list):
            entries = [t for t in tasks if isinstance(t, Mapping)]
        else:
            entries = [args]
        for idx, entry in enumerate(entries):
            goal = str(entry.get("goal") or "")
            context = str(entry.get("context") or "")
            combined = "\n".join(p for p in (goal, context) if p.strip())
            role_field = str(entry.get("role") or entry.get("profile") or "").strip()
            if WRITE_WORKER_NAME_RE.match(role_field) or DELEGATE_CODER_HINT_RE.search(combined):
                items.append((role_field or f"delegate-task-{idx + 1}", combined))
        return items

    return []


def evaluate_gate_2_worker_spawn(
    tool_name: str,
    args: Mapping[str, Any],
    *,
    gate_loader: Callable[[], Any] | None = None,
    base_workspace: Path,
) -> dict[str, Any]:
    """Enforce Track A Stage 1A + 1B + 1C readiness prior to spawning write-capable workers."""
    spawn_items = _extract_worker_spawn_items(tool_name, args)
    if not spawn_items:
        return _allow("gate_2", "non_write_worker")

    for role_label, brief in spawn_items:
        if TRACK_B_ANCHORED_RE.search(brief) and not TRACK_A_ANCHORED_RE.search(brief):
            continue

        try:
            gate_mod = gate_loader() if gate_loader is not None else artifacts_index
            targets = extract_active_change_targets(brief, gate_mod=gate_mod, base_workspace=base_workspace)
        except Exception as exc:
            return _deny(
                "gate_2",
                "evaluator_unavailable",
                f"Governance gate evaluator unavailable (fail-closed): {exc}",
            )

        if not targets:
            return _deny(
                "gate_2",
                "missing_change_reference",
                (
                    f"Blocked `{tool_name}` spawn for `{role_label}`: Track A write-worker spawn requires an explicit "
                    "`<project>/openspec/changes/<slug>/` reference in the brief (with Stage 1A exploration, "
                    "Stage 1B 4 artifacts, and Stage 1C `Verdict: APPROVED` proposal review), or an anchored "
                    "`TRACK: Track B` (`hermes-swarm-fast` / `crew-no-spec`) declaration for fast-track tasks."
                ),
            )

        failures: list[str] = []
        resolver = getattr(
            gate_mod,
            "resolve_external_exploration_path",
            artifacts_index.resolve_external_exploration_path,
        )
        for os_root, slug in targets:
            try:
                ext_exp = resolver(os_root, slug)
                res_1a = gate_mod.evaluate_change_gate(
                    os_root,
                    slug,
                    "explore_ready",
                    exploration_path=ext_exp,
                )
                res_1b1c = gate_mod.evaluate_change_gate(
                    os_root,
                    slug,
                    "propose_approved",
                    exploration_path=ext_exp,
                )
            except Exception as exc:
                return _deny(
                    "gate_2",
                    "evaluator_unavailable",
                    f"Governance gate evaluator unavailable (fail-closed): {exc}",
                )

            if not bool(res_1a.get("allowed")) or not bool(res_1b1c.get("allowed")):
                missing_union: list[str] = []
                for item in [*(res_1a.get("missing") or []), *(res_1b1c.get("missing") or [])]:
                    s_item = str(item)
                    if s_item not in missing_union:
                        missing_union.append(s_item)
                failures.append(f"{slug} (missing: {', '.join(missing_union)})")

        if failures:
            return _deny(
                "gate_2",
                "phase1_gates_unmet",
                (
                    f"Blocked Track A `{tool_name}` spawn for `{role_label}`: Phase 1 physical gates "
                    f"(`explore_ready` + `propose_approved`) failed for {'; '.join(failures)}. "
                    "Complete Stage 1A exploration, Stage 1B strict-validated 4 artifacts, and Stage 1C "
                    "independent Reviewer `findings-proposal-v<N>.md` (`Verdict: APPROVED`) first."
                ),
            )

    return _allow("gate_2")


# --------------------------------------------------------------------------- #
# Gate 3: Quote-Safe Raw CLI `openspec archive` Interception Fence
# --------------------------------------------------------------------------- #


def evaluate_gate_3_archive_fence(
    cmd_or_code: str = "",
    *,
    kind: str = "shell",
    tokens: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Detect raw `openspec archive` / `bulk-archive` invocations across shell, Python code, or CLI tokens."""
    denied: str | None = None
    if kind == "openspec_cli":
        tok_list = list(tokens or [])
        if not tok_list and cmd_or_code:
            segs = shell_guard.split_command_segments(cmd_or_code)
            tok_list = segs[0] if segs else []
        if tok_list and shell_guard.normalize_exe_name(tok_list[0]) == "openspec":
            tok_list = tok_list[1:]
        denied = shell_guard.inspect_openspec_subcommand(tok_list)
    elif kind == "python":
        denied = shell_guard.inspect_python_code_for_openspec_archive(cmd_or_code)
    else:
        denied = shell_guard.find_denied_openspec_archive(cmd_or_code)

    if denied:
        return _deny(
            "gate_3",
            "raw_openspec_archive",
            (
                f"Blocked raw OpenSpec CLI archive invocation (`{denied}`). Raw `openspec archive` "
                "bypasses phase gates and delta-spec synchronization. Instead: (1) synchronize delta specs "
                "via `openspec_sync_specs`, (2) pass verification review (`Verdict: APPROVED`), "
                "(3) obtain explicit Commander approval, and (4) invoke `openspec_change_archive`."
            ),
            denied_cmd=denied,
        )
    return _allow("gate_3")


# --------------------------------------------------------------------------- #
# Gate 4: Project Skill Quarantine Fence (Collision-Safe `skills_guard` + Cushion)
# --------------------------------------------------------------------------- #


def _load_skills_guard_collision_safe(skills_guard_path: Path) -> Any:
    """Import `oss/hermes-agent/tools/skills_guard.py` safely even when `sys.modules['tools']` is a non-package."""
    global _CACHED_SKILL_GUARD_MODULE, _CACHED_SKILL_GUARD_PATH
    resolved = skills_guard_path.resolve()
    if _CACHED_SKILL_GUARD_MODULE is not None and _CACHED_SKILL_GUARD_PATH == resolved:
        return _CACHED_SKILL_GUARD_MODULE

    hermes_repo = resolved.parent.parent
    existing_tools = sys.modules.get("tools")

    if existing_tools is None or hasattr(existing_tools, "__path__"):
        if str(hermes_repo) not in sys.path:
            sys.path.insert(0, str(hermes_repo))
        skills_guard = importlib.import_module("tools.skills_guard")

        _CACHED_SKILL_GUARD_MODULE = skills_guard
        _CACHED_SKILL_GUARD_PATH = resolved
        return skills_guard

    # Collision path: `sys.modules["tools"]` is bound to a non-package module (e.g., openspec/tests/conftest.py).
    saved_tools = existing_tools
    saved_submods = {
        k: v
        for k, v in sys.modules.items()
        if k in ("tools.skills_guard", "tools.skills_guard_credentials", "tools.threat_patterns")
    }
    pkg = types.ModuleType("tools")
    pkg.__path__ = [str(resolved.parent)]  # type: ignore[attr-defined]
    pkg.__file__ = str(resolved.parent / "__init__.py")
    sys.modules["tools"] = pkg
    inserted_repo = False
    if str(hermes_repo) not in sys.path:
        sys.path.insert(0, str(hermes_repo))
        inserted_repo = True
    try:
        spec = importlib.util.spec_from_file_location("tools.skills_guard", resolved)
        if spec is None or spec.loader is None:
            raise ImportError(f"Unable to build import spec for {resolved}")
        mod = importlib.util.module_from_spec(spec)
        sys.modules["tools.skills_guard"] = mod
        spec.loader.exec_module(mod)
        _CACHED_SKILL_GUARD_MODULE = mod
        _CACHED_SKILL_GUARD_PATH = resolved
        return mod
    finally:
        if inserted_repo and str(hermes_repo) in sys.path:
            sys.path.remove(str(hermes_repo))
        sys.modules["tools"] = saved_tools
        for key in ("tools.skills_guard", "tools.skills_guard_credentials", "tools.threat_patterns"):
            if key in saved_submods:
                sys.modules[key] = saved_submods[key]
            else:
                sys.modules.pop(key, None)


def default_skill_guard_loader(workspace_root: Path | None = None) -> Any | None:
    """Resolve `oss/hermes-agent/tools/skills_guard.py` via env override or ancestor walk."""
    override = os.environ.get("HERMES_SKILLS_GUARD_PATH", "").strip()
    if override:
        cand = Path(override)
        if not cand.is_file():
            raise FileNotFoundError(f"HERMES_SKILLS_GUARD_PATH does not exist: {override}")
        return _load_skills_guard_collision_safe(cand)

    anchors: list[Path] = [Path(__file__).resolve().parent]
    plugin_root = os.environ.get("PLUGIN_ROOT", "").strip()
    if plugin_root:
        norm_plugin = audit_log._normalize_env_path(plugin_root)
        if norm_plugin is not None:
            anchors.append(norm_plugin.resolve())
    if workspace_root is not None:
        try:
            anchors.append(Path(workspace_root).resolve())
        except OSError:
            pass
    try:
        anchors.append(Path.cwd().resolve())
    except OSError:
        pass

    seen: set[Path] = set()
    for anchor in anchors:
        for cur in (anchor, *anchor.parents):
            if cur in seen:
                continue
            seen.add(cur)
            cand = cur / "oss" / "hermes-agent" / "tools" / "skills_guard.py"
            if cand.is_file():
                return _load_skills_guard_collision_safe(cand)

    return None


def _extract_v4a_patch_projected_files(patch_text: str) -> list[tuple[str, str]]:
    """Extract (file_path, added_content) pairs from a Hermes V4A `mode='patch'` unified diff."""
    results: list[tuple[str, str]] = []
    cur_path: str | None = None
    added_lines: list[str] = []

    def _flush() -> None:
        if cur_path is not None and added_lines:
            results.append((cur_path, "\n".join(added_lines) + "\n"))

    for line in patch_text.splitlines():
        m = V4A_PATCH_FILE_RE.match(line)
        if m:
            _flush()
            cur_path = m.group("path").strip()
            added_lines = []
            continue
        if line.startswith("*** "):
            continue
        if cur_path is not None and line.startswith("+") and not line.startswith("+++"):
            added_lines.append(line[1:])

    _flush()
    return results


def _apply_v4a_patch_to_target(
    patch_text: str,
    target_raw_path: str,
    target_path: Path,
) -> str | None:
    """Reconstruct full post-patch file content for `target_raw_path` from a Hermes V4A unified patch."""
    norm_want = posixpath.normpath(_normalize_posix(target_raw_path))
    lines = patch_text.splitlines()
    i = 0
    n = len(lines)
    matched_any = False
    cur_text: str | None = None

    while i < n:
        line = lines[i]
        m = V4A_PATCH_FILE_RE.match(line)
        if not m:
            i += 1
            continue
        sec_path = m.group("path").strip()
        is_add = bool(re.match(r"^\*{3}\s+Add File\s*:", line))
        is_update = bool(re.match(r"^\*{3}\s+Update File\s*:", line))
        i += 1
        body: list[str] = []
        while i < n and not V4A_PATCH_FILE_RE.match(lines[i]):
            if lines[i].startswith("*** End Patch"):
                break
            if not lines[i].startswith("*** "):
                body.append(lines[i])
            i += 1

        if posixpath.normpath(_normalize_posix(sec_path)) != norm_want:
            continue

        matched_any = True
        if is_add:
            added = [ln[1:] for ln in body if ln.startswith("+") and not ln.startswith("+++")]
            cur_text = "\n".join(added) + ("\n" if added else "")
        elif is_update:
            if cur_text is None:
                if not target_path.is_file():
                    return None
                try:
                    cur_text = target_path.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
                except OSError:
                    return None
            hunks: list[list[str]] = []
            cur_hunk: list[str] = []
            for bline in body:
                if bline.startswith("@@"):
                    if cur_hunk:
                        hunks.append(cur_hunk)
                        cur_hunk = []
                    continue
                cur_hunk.append(bline)
            if cur_hunk:
                hunks.append(cur_hunk)
            if not hunks:
                return None
            for hunk in hunks:
                old_lines: list[str] = []
                new_lines: list[str] = []
                for hline in hunk:
                    if hline.startswith("\\"):
                        continue
                    if hline.startswith(" "):
                        old_lines.append(hline[1:])
                        new_lines.append(hline[1:])
                    elif hline.startswith("-"):
                        old_lines.append(hline[1:])
                    elif hline.startswith("+"):
                        new_lines.append(hline[1:])
                    else:
                        return None
                old_chunk = "\n".join(old_lines)
                new_chunk = "\n".join(new_lines)
                if not old_chunk or old_chunk not in cur_text:
                    return None
                cur_text = cur_text.replace(old_chunk, new_chunk, 1)
        else:
            return None

    return cur_text if matched_any else None


def _project_skill_write_content(
    tool_name: str,
    args: Mapping[str, Any],
    target_path: Path,
) -> str | None:
    """Reconstruct projected file text across Antigravity (single + Edits[] + legacy keys) and Hermes write_file/patch."""
    if tool_name == "write_file":
        content = None
        for key in ("Content", "content", "CodeContent"):
            if args.get(key) is not None:
                content = args.get(key)
                break
        if content is None:
            return None
        new_text = str(content)
        if bool(args.get("Append") or args.get("append")) and target_path.is_file():
            try:
                return target_path.read_text(encoding="utf-8", errors="replace") + new_text
            except OSError:
                return new_text
        return new_text

    if tool_name in ("edit_file", "patch"):
        raw_edits = args.get("Edits") if args.get("Edits") is not None else args.get("edits")
        if raw_edits is not None:
            if (
                not isinstance(raw_edits, Sequence)
                or isinstance(raw_edits, (str, bytes))
                or len(raw_edits) == 0
                or not target_path.is_file()
            ):
                return None
            try:
                existing = target_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                return None
            spans: list[tuple[int, int, str]] = []
            for item in raw_edits:
                if not isinstance(item, Mapping):
                    return None
                t_val = None
                for key in ("Target", "target", "TargetContent", "old_string"):
                    if item.get(key) is not None:
                        t_val = item.get(key)
                        break
                r_val = None
                for key in ("Replacement", "replacement", "ReplacementContent", "new_string"):
                    if item.get(key) is not None:
                        r_val = item.get(key)
                        break
                if t_val is None or r_val is None:
                    return None
                t_str = str(t_val)
                if not t_str:
                    return None
                start_pos = 0
                found_any = False
                while True:
                    idx = existing.find(t_str, start_pos)
                    if idx == -1:
                        break
                    found_any = True
                    spans.append((idx, idx + len(t_str), str(r_val)))
                    start_pos = idx + len(t_str)
                if not found_any:
                    return None
            spans.sort(key=lambda s: (s[0], s[1]))
            for idx_span in range(1, len(spans)):
                if spans[idx_span - 1][1] > spans[idx_span][0]:
                    return None
            rebuilt: list[str] = []
            cursor = 0
            for s_start, s_end, rep_str in spans:
                rebuilt.append(existing[cursor:s_start])
                rebuilt.append(rep_str)
                cursor = s_end
            rebuilt.append(existing[cursor:])
            return "".join(rebuilt)

        if tool_name == "patch" and (
            str(args.get("mode") or "").strip().lower() == "patch" or isinstance(args.get("patch"), str)
        ):
            patch_str = str(args.get("patch") or "")
            raw_p = ""
            for key in ("Path", "path", "TargetFile", "target_file"):
                val = str(args.get(key) or "").strip()
                if val:
                    raw_p = val
                    break
            if not raw_p:
                v4a_matches = list(V4A_PATCH_FILE_RE.finditer(patch_str))
                if len(v4a_matches) == 1:
                    raw_p = v4a_matches[0].group("path").strip()
            if raw_p:
                return _apply_v4a_patch_to_target(patch_str, raw_p, target_path)
            return None

        target = None
        for key in ("Target", "target", "TargetContent", "old_string"):
            if args.get(key) is not None:
                target = args.get(key)
                break
        replacement = None
        for key in ("Replacement", "replacement", "ReplacementContent", "new_string"):
            if args.get(key) is not None:
                replacement = args.get(key)
                break
        if target is None or replacement is None:
            return None
        if not target_path.is_file():
            return str(replacement)
        try:
            existing = target_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        target_str = str(target)
        if not target_str or target_str not in existing:
            return None
        if tool_name == "patch" and not bool(args.get("replace_all")):
            return existing.replace(target_str, str(replacement), 1)
        return existing.replace(target_str, str(replacement))

    return None


def _run_stdlib_cushion(projected: str, rel_posix: str) -> list[str]:
    hits: list[str] = []
    for lineno, line in enumerate(projected.splitlines(), start=1):
        for pat_id, regex, desc in _CUSHION_PATTERNS:
            if regex.search(line):
                hits.append(f"{rel_posix}:{lineno} [{pat_id}] {desc}")
    return hits


def evaluate_gate_4_skill_quarantine(
    tool_name: str,
    args: Mapping[str, Any],
    *,
    skill_guard_loader: Callable[[], Any | None] | None = None,
    base_workspace: Path,
) -> dict[str, Any]:
    """Inspect projected writes to `*/.(agents|hermes)/skills/**` via `skills_guard` (fail-closed on scanner crash)."""
    candidates: list[tuple[str, str | None]] = []

    if tool_name == "patch" and (
        str(args.get("mode") or "").strip().lower() == "patch" or isinstance(args.get("patch"), str)
    ):
        for p, added_text in _extract_v4a_patch_projected_files(str(args.get("patch") or "")):
            candidates.append((p, added_text))
    else:
        raw_path = ""
        for key in ("Path", "path", "TargetFile", "target_file"):
            val = str(args.get(key) or "").strip()
            if val:
                raw_path = val
                break
        if raw_path:
            candidates.append((raw_path, None))

    if not candidates:
        return _allow("gate_4", "no_target_path")

    loader = skill_guard_loader if skill_guard_loader is not None else (lambda: default_skill_guard_loader(base_workspace))
    override_set = bool(os.environ.get("HERMES_SKILLS_GUARD_PATH", "").strip())
    fail_open_used = False

    for raw_path, pre_projected in candidates:
        normalized = _normalize_posix(raw_path)
        match = PROJECT_SKILL_TARGET_RE.match(normalized)
        if not match:
            continue

        rel_posix = match.group("rel").strip("/")
        rel_parts = [p for p in rel_posix.split("/") if p and p != "."]
        if not rel_parts or any(part in EXCLUDED_SKILL_PATH_PARTS or part == ".." for part in rel_parts):
            continue

        target_path = Path(raw_path)
        if not target_path.is_absolute():
            target_path = base_workspace / target_path

        projected = pre_projected if pre_projected is not None else _project_skill_write_content(tool_name, args, target_path)
        if projected is None:
            continue

        sg_mod: Any | None = None
        try:
            sg_mod = loader()
        except (ImportError, FileNotFoundError) as exc:
            if override_set:
                return _deny(
                    "gate_4",
                    "skill_guard_unavailable",
                    f"Blocked `{tool_name}` into project skill `{rel_posix}`: configured `HERMES_SKILLS_GUARD_PATH` failed to load (fail-closed): {exc}",
                )
            sg_mod = None
        except Exception as exc:
            return _deny(
                "gate_4",
                "skill_guard_error",
                f"Blocked `{tool_name}` into project skill `{rel_posix}`: `skills_guard` loader raised unexpected error (fail-closed): {exc}",
            )

        if sg_mod is None:
            if override_set:
                return _deny(
                    "gate_4",
                    "skill_guard_unavailable",
                    f"Blocked `{tool_name}` into project skill `{rel_posix}`: configured `HERMES_SKILLS_GUARD_PATH` returned no scanner (fail-closed).",
                )
            fail_open_used = True
            cushion_hits = _run_stdlib_cushion(projected, rel_posix)
            if cushion_hits:
                return _deny(
                    "gate_4",
                    "stdlib_cushion_dangerous",
                    (
                        f"Blocked `{tool_name}` into project skill `{rel_posix}`: stdlib fallback cushion flagged "
                        f"critical pattern(s): {'; '.join(cushion_hits[:5])}."
                    ),
                )
            continue

        skill_name = rel_parts[0]
        inner_rel = Path(*rel_parts[1:]) if len(rel_parts) > 1 else Path(rel_parts[0])
        try:
            with tempfile.TemporaryDirectory(prefix="hermes_skill_guard_") as tmp_str:
                tmp_root = Path(tmp_str) / skill_name
                tmp_file = tmp_root / inner_rel
                tmp_file.parent.mkdir(parents=True, exist_ok=True)
                tmp_file.write_text(projected, encoding="utf-8")
                result = sg_mod.scan_skill(tmp_root, source="project-local", files=[tmp_file])
        except Exception as exc:
            return _deny(
                "gate_4",
                "skill_guard_scan_exception",
                (
                    f"Blocked `{tool_name}` into project skill `{rel_posix}`: loaded `skills_guard.scan_skill()` "
                    f"raised `{type(exc).__name__}` (fail-closed): {exc}"
                ),
            )

        if getattr(result, "verdict", "") == "dangerous":
            criticals = [
                f"{getattr(f, 'file', inner_rel.as_posix())}:{getattr(f, 'line', 0)} "
                f"[{getattr(f, 'pattern_id', 'unknown')}] {getattr(f, 'description', '')}"
                for f in getattr(result, "findings", [])
                if getattr(f, "severity", "") == "critical"
            ]
            detail = "; ".join(criticals[:5]) if criticals else str(getattr(result, "summary", "verdict=dangerous"))
            return _deny(
                "gate_4",
                "skill_guard_dangerous",
                (
                    f"Blocked `{tool_name}` into project skill `{rel_posix}`: Hermes `skills_guard` flagged "
                    f"critical finding(s) that would quarantine this skill (`verdict=dangerous`): {detail}. "
                    "Rephrase or refactor the flagged lines (e.g. avoid hardcoded >=20-char secret literals, "
                    "`curl|sh`, `> /etc/`, `authorized_keys`, or Ruby `ENV[...SECRET]` patterns) before writing."
                ),
            )

    if fail_open_used:
        return _allow("gate_4", "fail_open_warn")
    return _allow("gate_4")


# --------------------------------------------------------------------------- #
# Gate 5: Stdlib Hermes Config Integrity Guard (`_config/**/hermes/**/config.yaml`)
# --------------------------------------------------------------------------- #

_BLOCK_SCALAR_HEADER_RE = re.compile(r"^[|>](?:[+-]?\d+|\d+[+-]?|[+-])?(?:\s+#.*|\s*)$")
_EMPTY_FLOW_MAP_RE = re.compile(r"^\{\s*\}(?:\s+#.*|\s*)$")
_GATE5_VALID_MODES = frozenset({"off", "shadow", "enforce"})


class _ScannerUncertain(Exception):
    """Raised internally when YAML contains constructs outside deterministic stdlib scanning."""


@dataclass
class _YamlMapFrame:
    indent: int
    parts: tuple[str, ...]
    seen_keys: dict[str, int] = field(default_factory=dict)


def _consume_quoted_segment(text: str, start_idx: int, quote_char: str) -> tuple[str, int | None]:
    """Read from `start_idx` (just after opening quote) to closing quote; returns (decoded, close_idx_or_None)."""
    buf: list[str] = []
    i = start_idx
    n = len(text)
    if quote_char == "'":
        while i < n:
            ch = text[i]
            if ch == "'":
                if i + 1 < n and text[i + 1] == "'":
                    buf.append("'")
                    i += 2
                    continue
                return "".join(buf), i
            buf.append(ch)
            i += 1
        return "".join(buf), None

    escape_map = {
        '"': '"',
        "\\": "\\",
        "/": "/",
        "n": "\n",
        "r": "\r",
        "t": "\t",
        "0": "\0",
        "a": "\a",
        "b": "\b",
        "e": "\x1b",
        "f": "\f",
        "v": "\v",
        " ": " ",
    }
    while i < n:
        ch = text[i]
        if ch == "\\":
            if i + 1 >= n:
                return "".join(buf), None
            nxt = text[i + 1]
            if nxt in escape_map:
                buf.append(escape_map[nxt])
                i += 2
            elif nxt == "x" and i + 3 < n:
                buf.append(chr(int(text[i + 2 : i + 4], 16)))
                i += 4
            elif nxt == "u" and i + 5 < n:
                buf.append(chr(int(text[i + 2 : i + 6], 16)))
                i += 6
            elif nxt == "U" and i + 9 < n:
                buf.append(chr(int(text[i + 2 : i + 10], 16)))
                i += 10
            else:
                buf.append(nxt)
                i += 2
            continue
        if ch == '"':
            return "".join(buf), i
        buf.append(ch)
        i += 1
    return "".join(buf), None


def _scan_flow_line(text: str, start_idx: int, flow_depth: int, open_quote: str | None) -> tuple[int, str | None]:
    """Update `(flow_depth, open_quote)` across `text[start_idx:]` inside a flow collection."""
    i = start_idx
    n = len(text)
    if open_quote is not None:
        _, close_idx = _consume_quoted_segment(text, i, open_quote)
        if close_idx is None:
            return flow_depth, open_quote
        open_quote = None
        i = close_idx + 1

    while i < n:
        ch = text[i]
        if ch in ("'", '"'):
            _, close_idx = _consume_quoted_segment(text, i + 1, ch)
            if close_idx is None:
                return flow_depth, ch
            i = close_idx + 1
            continue
        if ch == "#" and (i == 0 or text[i - 1] in (" ", "\t")):
            break
        if ch in ("{", "["):
            flow_depth += 1
        elif ch in ("}", "]"):
            flow_depth -= 1
            if flow_depth < 0:
                raise _ScannerUncertain("Unbalanced closing flow bracket")
            if flow_depth == 0:
                rem = text[i + 1 :].strip()
                if rem and not rem.startswith("#"):
                    raise _ScannerUncertain("Unexpected trailing tokens after flow collection")
                return 0, None
        i += 1
    return flow_depth, None


def _try_parse_mapping_entry(stripped: str) -> tuple[str, str] | None:
    """Parse `key: value` from a stripped YAML block line; returns `(key, raw_value_after_colon)` or `None`."""
    if not stripped or stripped[0] in ("#", "{", "["):
        return None
    if stripped[0] in ("'", '"'):
        q = stripped[0]
        try:
            key, close_idx = _consume_quoted_segment(stripped, 1, q)
        except ValueError as exc:
            raise _ScannerUncertain(f"Malformed escape in quoted key: {exc}") from exc
        if close_idx is None:
            return None
        after = stripped[close_idx + 1 :].lstrip(" \t")
        if not after.startswith(":") or (len(after) > 1 and after[1] not in (" ", "\t")):
            return None
        return key, after[1:]

    n = len(stripped)
    for i, ch in enumerate(stripped):
        if ch == "#" and (i == 0 or stripped[i - 1] in (" ", "\t")):
            return None
        if ch == ":" and (i + 1 == n or stripped[i + 1] in (" ", "\t")):
            key = stripped[:i].rstrip(" \t")
            if not key:
                raise _ScannerUncertain("Empty YAML mapping key")
            if key[0] in ("&", "*", "!"):
                raise _ScannerUncertain("Anchored or tagged YAML mapping key")
            return key, stripped[i + 1 :]
    return None


def _scan_yaml_mapping_integrity(text: str) -> dict[str, Any]:
    """Single-pass stdlib YAML duplicate-key & `providers.*` (depth >= 2) key-set scanner."""
    if text.startswith("\ufeff"):
        text = text[1:]

    stack: list[_YamlMapFrame] = []
    duplicates: list[dict[str, Any]] = []
    providers_keys: set[str] = set()

    block_scalar_indent: int | None = None
    flow_depth = 0
    open_quote: str | None = None
    plain_scalar_parent_indent: int | None = None
    last_container_indent: int | None = None
    last_container_parts: tuple[str, ...] = ()
    seen_content = False

    def _classify_value_tail(val_raw: str, *, owner_indent: int, owner_parts: tuple[str, ...]) -> None:
        nonlocal block_scalar_indent, flow_depth, open_quote, plain_scalar_parent_indent
        nonlocal last_container_indent, last_container_parts

        in_providers = len(owner_parts) >= 1 and owner_parts[0] == "providers"
        v = val_raw.lstrip(" \t")
        if not v or v.startswith("#"):
            last_container_indent = owner_indent
            last_container_parts = owner_parts
            return

        if v.startswith(("&", "*", "!")):
            if in_providers:
                raise _ScannerUncertain("YAML anchor, alias, or tag inside providers block")
            tok, _, rest_v = v.partition(" ")
            if tok.startswith("*"):
                last_container_indent = None
                return
            v = rest_v.lstrip(" \t")
            if not v or v.startswith("#"):
                last_container_indent = owner_indent
                last_container_parts = owner_parts
                return

        if _BLOCK_SCALAR_HEADER_RE.match(v):
            block_scalar_indent = owner_indent
            last_container_indent = None
            return

        if v[0] in ("{", "["):
            if in_providers and v[0] == "{" and not _EMPTY_FLOW_MAP_RE.match(v):
                raise _ScannerUncertain("Non-empty flow mapping inside providers block")
            flow_depth, open_quote = _scan_flow_line(v, 0, 0, None)
            last_container_indent = None
            return

        if v[0] in ("'", '"'):
            q = v[0]
            try:
                _, close_idx = _consume_quoted_segment(v, 1, q)
            except ValueError as exc:
                raise _ScannerUncertain(f"Malformed escape in quoted value: {exc}") from exc
            if close_idx is None:
                open_quote = q
            else:
                rem = v[close_idx + 1 :].strip()
                if rem and not rem.startswith("#"):
                    raise _ScannerUncertain("Unexpected trailing tokens after quoted value")
            last_container_indent = None
            return

        plain_scalar_parent_indent = owner_indent
        last_container_indent = None

    def _record_mapping_entry(entry_indent: int, key: str, val_raw: str, lineno: int) -> None:
        if key == "<<":
            raise _ScannerUncertain("YAML merge key '<<' requires anchor resolution")

        frame = stack[-1]
        entry_parts = frame.parts + (key,)
        full_path = ".".join(entry_parts)
        if key in frame.seen_keys:
            duplicates.append(
                {
                    "path": full_path,
                    "key": key,
                    "first_line": frame.seen_keys[key],
                    "duplicate_line": lineno,
                }
            )
        else:
            frame.seen_keys[key] = lineno

        if (
            len(entry_parts) >= 3
            and entry_parts[0] == "providers"
            and not any(p.endswith("[]") for p in entry_parts)
        ):
            providers_keys.add(full_path)

        _classify_value_tail(val_raw, owner_indent=entry_indent, owner_parts=entry_parts)

    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        if open_quote is not None and flow_depth == 0:
            try:
                _, close_idx = _consume_quoted_segment(raw_line, 0, open_quote)
            except ValueError as exc:
                raise _ScannerUncertain(f"Malformed escape in multiline quoted scalar: {exc}") from exc
            if close_idx is not None:
                open_quote = None
                rem = raw_line[close_idx + 1 :].strip()
                if rem and not rem.startswith("#"):
                    raise _ScannerUncertain("Unexpected trailing tokens after multiline quoted scalar")
            continue

        if flow_depth > 0:
            flow_depth, open_quote = _scan_flow_line(raw_line, 0, flow_depth, open_quote)
            continue

        if block_scalar_indent is not None:
            if not raw_line.strip():
                continue
            lead_spaces = len(raw_line) - len(raw_line.lstrip(" "))
            if lead_spaces > block_scalar_indent:
                continue
            if raw_line[lead_spaces : lead_spaces + 1] == "\t":
                raise _ScannerUncertain("Tab indentation at block scalar boundary")
            block_scalar_indent = None

        if not raw_line.strip() or raw_line.lstrip(" \t").startswith("#"):
            continue

        lstripped_spaces = raw_line.lstrip(" ")
        lead_ws_len = len(raw_line) - len(raw_line.lstrip(" \t"))
        if lstripped_spaces.startswith("\t") or "\t" in raw_line[:lead_ws_len]:
            raise _ScannerUncertain(f"Tab indentation at line {lineno}")

        indent = len(raw_line) - len(lstripped_spaces)
        stripped = lstripped_spaces

        if plain_scalar_parent_indent is not None:
            if indent > plain_scalar_parent_indent:
                if _try_parse_mapping_entry(stripped) is not None:
                    raise _ScannerUncertain(f"Ambiguous mapping token in multiline plain scalar at line {lineno}")
                continue
            plain_scalar_parent_indent = None

        if indent == 0 and (
            stripped in ("---", "...")
            or stripped.startswith(("--- ", "---\t", "... ", "...\t"))
        ):
            if stripped.startswith("---") and seen_content:
                raise _ScannerUncertain("Multiple YAML documents in single stream")
            continue

        seen_content = True

        if stripped == "?" or stripped.startswith(("? ", "?\t")):
            raise _ScannerUncertain(f"Complex YAML mapping key at line {lineno}")

        if stripped == "-" or stripped.startswith(("- ", "-\t")):
            if stripped.startswith("-\t"):
                raise _ScannerUncertain(f"Tab after sequence indicator at line {lineno}")
            while stack and stack[-1].indent > indent:
                stack.pop()
            if last_container_indent is not None and indent >= last_container_indent:
                seq_base_parts = last_container_parts
            elif stack:
                seq_base_parts = stack[-1].parts
            else:
                seq_base_parts = ()
            seq_item_parts = (seq_base_parts[:-1] + (f"{seq_base_parts[-1]}[]",)) if seq_base_parts else ("[]",)

            if stripped == "-":
                last_container_indent = indent
                last_container_parts = seq_item_parts
                continue

            after_dash_raw = raw_line[indent + 1 :]
            after_dash_spaces = after_dash_raw.lstrip(" ")
            if after_dash_spaces.startswith("\t"):
                raise _ScannerUncertain(f"Tab indentation after '-' at line {lineno}")
            if not after_dash_spaces or after_dash_spaces.startswith("#"):
                last_container_indent = indent
                last_container_parts = seq_item_parts
                continue

            item_indent = len(raw_line) - len(after_dash_spaces)
            if after_dash_spaces == "-" or after_dash_spaces.startswith(("- ", "-\t")):
                raise _ScannerUncertain(f"Nested inline sequence at line {lineno}")

            parsed_item = _try_parse_mapping_entry(after_dash_spaces)
            if parsed_item is not None:
                stack.append(_YamlMapFrame(indent=item_indent, parts=seq_item_parts))
                _record_mapping_entry(item_indent, parsed_item[0], parsed_item[1], lineno)
            else:
                _classify_value_tail(after_dash_spaces, owner_indent=indent, owner_parts=seq_item_parts)
            continue

        parsed_kv = _try_parse_mapping_entry(stripped)
        if parsed_kv is None:
            if last_container_indent is not None and indent > last_container_indent:
                _classify_value_tail(
                    stripped,
                    owner_indent=last_container_indent,
                    owner_parts=last_container_parts,
                )
                continue
            raise _ScannerUncertain(f"Unrecognized YAML block construct at line {lineno}")

        while stack and stack[-1].indent > indent:
            stack.pop()

        if not stack:
            stack.append(_YamlMapFrame(indent=indent, parts=()))
        elif indent > stack[-1].indent:
            if last_container_indent is None or indent <= last_container_indent:
                raise _ScannerUncertain(f"Inconsistent YAML indentation at line {lineno}")
            stack.append(_YamlMapFrame(indent=indent, parts=last_container_parts))

        _record_mapping_entry(indent, parsed_kv[0], parsed_kv[1], lineno)

    if open_quote is not None:
        raise _ScannerUncertain("Unclosed quoted scalar at EOF")
    if flow_depth != 0:
        raise _ScannerUncertain("Unclosed flow collection at EOF")

    return {
        "duplicates": duplicates,
        "providers_keys": providers_keys,
    }


def _resolve_gate_5_mode(mode: str | None = None) -> str:
    """Resolve Gate 5 mode locally, defaulting unset HERMES_GOVERNANCE_V2 to 'shadow' (F-B1)."""
    raw = mode if mode is not None else (os.environ.get("HERMES_GOVERNANCE_V2") or "shadow")
    cleaned = str(raw).strip().lower()
    return cleaned if cleaned in _GATE5_VALID_MODES else "shadow"


def _default_git_head_reader(repo_root: Path, rel_posix: str) -> str | None:
    """Read `git show HEAD:<rel_posix>` with a bounded 2.0s timeout, returning `None` if unavailable."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "show", f"HEAD:{rel_posix}"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=2.0,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout


def _resolve_hermes_config_target(
    raw_path: str,
    base_workspace: Path,
) -> tuple[Path, Path, str] | None:
    """Match `_config/**/hermes/**/config.yaml` and resolve `(target_path, repo_root, rel_posix)`."""
    norm_raw = posixpath.normpath(_normalize_posix(raw_path))
    match = HERMES_CONFIG_TARGET_RE.match(norm_raw)
    target_path = Path(raw_path)
    if not target_path.is_absolute():
        target_path = base_workspace / target_path

    if match is None:
        try:
            rel_from_ws = target_path.resolve(strict=False).relative_to(base_workspace.resolve(strict=False)).as_posix()
        except ValueError:
            return None
        match = HERMES_CONFIG_TARGET_RE.match(posixpath.normpath(rel_from_ws))
        if match is None:
            return None

    rel_matched = match.group("rel")
    rel_parts = [p for p in rel_matched.split("/") if p and p != "."]
    if any(p == ".." or p in EXCLUDED_SKILL_PATH_PARTS for p in rel_parts):
        return None

    try:
        rel_ws = target_path.resolve(strict=False).relative_to(base_workspace.resolve(strict=False)).as_posix()
        if HERMES_CONFIG_TARGET_RE.match(posixpath.normpath(rel_ws)):
            return target_path, base_workspace, posixpath.normpath(rel_ws)
    except ValueError:
        pass

    prefix = match.group("prefix")
    repo_root = Path(prefix) if prefix and Path(prefix).is_absolute() else base_workspace
    return target_path, repo_root, "/".join(rel_parts)


def evaluate_gate_5_config_integrity(
    tool_name: str,
    args: Mapping[str, Any],
    *,
    base_workspace: Path,
    mode: str | None = None,
    head_reader: Callable[[Path, str], str | None] | None = None,
) -> dict[str, Any]:
    """Inspect projected writes targeting `_config/**/hermes/**/config.yaml` for duplicate keys and `providers.*` loss."""
    raw_targets = _extract_target_paths(tool_name, args)
    if not raw_targets:
        return _allow("gate_5", "no_target_path")

    matched_targets: list[tuple[str, Path, Path, str]] = []
    for raw_p in raw_targets:
        resolved = _resolve_hermes_config_target(raw_p, base_workspace)
        if resolved is not None:
            matched_targets.append((raw_p, resolved[0], resolved[1], resolved[2]))

    if not matched_targets:
        return _allow("gate_5", "not_hermes_config")

    eff_mode = _resolve_gate_5_mode(mode)
    if eff_mode == "off":
        return _allow("gate_5", "gate_5_disabled")

    reader = head_reader if head_reader is not None else _default_git_head_reader
    fail_open_reasons: list[str] = []

    for raw_p, target_path, repo_root, rel_posix in matched_targets:
        is_v4a = tool_name == "patch" and (
            str(args.get("mode") or "").strip().lower() == "patch" or isinstance(args.get("patch"), str)
        )
        if tool_name in ("edit_file", "patch") and not is_v4a and not target_path.is_file():
            fail_open_reasons.append(f"Cannot project `{tool_name}` onto missing file `{rel_posix}`")
            continue

        if is_v4a:
            projected = _apply_v4a_patch_to_target(str(args.get("patch") or ""), raw_p, target_path)
        else:
            projected = _project_skill_write_content(tool_name, args, target_path)

        if projected is None:
            fail_open_reasons.append(f"Unable to reconstruct projected content for `{rel_posix}`")
            continue

        try:
            proj_scan = _scan_yaml_mapping_integrity(projected)
        except _ScannerUncertain as exc:
            fail_open_reasons.append(f"Uncertain YAML in projected `{rel_posix}`: {exc}")
            continue

        dups = proj_scan["duplicates"]
        if dups:
            first_dup = dups[0]
            reason = (
                f"Blocked `{tool_name}` targeting `{rel_posix}`: projected YAML introduces duplicate mapping key "
                f"`{first_dup['key']}` (`{first_dup['path']}`) at lines {first_dup['first_line']} and "
                f"{first_dup['duplicate_line']} (rejected by Hermes strict `ruamel.yaml` loader)."
            )
            if eff_mode == "shadow":
                return _allow("gate_5", "shadow_config_integrity_warn", reason)
            return _deny("gate_5", "duplicate_yaml_key", reason)

        try:
            head_text = reader(repo_root, rel_posix)
        except Exception as exc:
            fail_open_reasons.append(f"HEAD baseline reader error for `{rel_posix}`: {exc}")
            continue

        if head_text is None:
            fail_open_reasons.append(f"Git HEAD baseline unavailable for `{rel_posix}`")
            continue

        try:
            head_scan = _scan_yaml_mapping_integrity(head_text)
        except _ScannerUncertain as exc:
            fail_open_reasons.append(f"Uncertain YAML in HEAD baseline `{rel_posix}`: {exc}")
            continue

        dropped_keys = sorted(head_scan["providers_keys"] - proj_scan["providers_keys"])
        if dropped_keys:
            preview = ", ".join(dropped_keys[:10])
            more = f" (+{len(dropped_keys) - 10} more)" if len(dropped_keys) > 10 else ""
            reason = (
                f"Blocked `{tool_name}` targeting `{rel_posix}`: projected YAML drops HEAD-committed "
                f"`providers.*` key(s): {preview}{more}."
            )
            if eff_mode == "shadow":
                return _allow("gate_5", "shadow_config_integrity_warn", reason)
            return _deny("gate_5", "providers_key_loss", reason)

    if fail_open_reasons:
        return _allow("gate_5", "fail_open_warn", "; ".join(fail_open_reasons))
    return _allow("gate_5")
