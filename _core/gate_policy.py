"""Unified runtime-agnostic governance gate engine (Gates 1A, 2, 3, 4) — stdlib only."""

from __future__ import annotations

import importlib.util
import os
import re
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
        from tools import skills_guard  # type: ignore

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


def _project_skill_write_content(
    tool_name: str,
    args: Mapping[str, Any],
    target_path: Path,
) -> str | None:
    """Reconstruct projected file text across Antigravity (canonical + legacy keys) and Hermes write_file/patch."""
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
