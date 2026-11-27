"""Metadata-only daily-sharded JSONL audit logger and portable HERMES_HOME resolver (stdlib only)."""

from __future__ import annotations

import json
import os
import re
import socket
import sys
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

WINDOWS_DRIVE_RE = re.compile(r"^([A-Za-z]):[\\/](.*)$")

ALLOWED_AUDIT_KEYS = frozenset(
    {
        "ts_utc",
        "runtime",
        "hook_event",
        "correlation_id",
        "agent_role",
        "tool_name",
        "gate_id",
        "decision",
        "reason_code",
        "latency_ms",
        "core_contract_version",
    }
)


def _normalize_env_path(raw_path: str) -> Path | None:
    candidate = Path(raw_path)
    if candidate.exists():
        return candidate
    if os.name != "nt":
        match = WINDOWS_DRIVE_RE.match(raw_path.strip())
        if match:
            drive = match.group(1).lower()
            rest = match.group(2).replace("\\", "/")
            wsl_path = Path(f"/mnt/{drive}/{rest}")
            if wsl_path.exists():
                return wsl_path
    return None


def _candidate_node_slugs(
    *,
    env_map: Mapping[str, str],
    hostname: str | None = None,
) -> list[str]:
    if hostname is None:
        try:
            resolved_host = socket.gethostname()
        except OSError:
            resolved_host = ""
    else:
        resolved_host = hostname

    raw_sources = (
        env_map.get("HERMES_LOCAL_NODE"),
        resolved_host,
        env_map.get("COMPUTERNAME"),
    )
    slugs: list[str] = []
    seen: set[str] = set()
    for raw in raw_sources:
        if not raw or not raw.strip():
            continue
        short = raw.strip().split(".", 1)[0].lower()
        sanitized = re.sub(r"[^a-z0-9_-]+", "-", short).strip("-_")
        if not sanitized:
            continue
        for variant in (
            sanitized,
            sanitized.replace("_", "-"),
            sanitized.replace("-", "_"),
        ):
            if variant and variant not in seen:
                seen.add(variant)
                slugs.append(variant)
    return slugs


def _is_populated_hermes_home(cand: Path) -> bool:
    return cand.is_dir() and (
        (cand / "SOUL.md").is_file()
        or (cand / "profiles").is_dir()
        or (cand / "config.yaml").is_file()
        or (cand / "plugins").is_dir()
    )


def resolve_hermes_home(
    *,
    env: Mapping[str, str] | None = None,
    anchor: Path | None = None,
    hostname: str | None = None,
) -> Path:
    """Locate Hermes home via HERMES_HOME, node-aware _config/ walk, agent4070 fallback, or ~/.hermes.

    Aligned with `.agents/plugins/vaultwarden/scripts/vw_core.py:345-385`.
    """
    env_map = os.environ if env is None else env
    raw_env_home = (env_map.get("HERMES_HOME") or "").strip()
    if raw_env_home:
        normalized = _normalize_env_path(raw_env_home)
        if normalized is not None:
            return normalized
        return Path(raw_env_home)

    anchors: list[Path] = []
    if anchor is not None:
        try:
            anchors.append(Path(anchor).resolve())
        except OSError:
            pass
    try:
        anchors.append(Path(__file__).resolve())
    except OSError:
        pass
    plugin_root = (env_map.get("PLUGIN_ROOT") or "").strip()
    if plugin_root:
        norm_plugin = _normalize_env_path(plugin_root)
        if norm_plugin is not None:
            anchors.append(norm_plugin.resolve())
    try:
        anchors.append(Path.cwd().resolve())
    except OSError:
        pass

    search_roots: list[Path] = []
    seen_roots: set[Path] = set()
    for a in anchors:
        base = a if a.is_dir() else a.parent
        for cur in (base, *base.parents):
            if cur not in seen_roots:
                seen_roots.add(cur)
                search_roots.append(cur)

    slugs = _candidate_node_slugs(env_map=env_map, hostname=hostname)
    if slugs:
        for parent in search_roots:
            cfg_root = parent / "_config"
            if not cfg_root.is_dir():
                continue
            for slug in slugs:
                for cand in (
                    cfg_root / slug / "hermes",
                    cfg_root / slug / ".hermes",
                    cfg_root / slug / "ir-hermes" / ".hermes",
                ):
                    if _is_populated_hermes_home(cand):
                        return cand

    for parent in search_roots:
        cand = parent / "_config" / "agent4070" / "hermes"
        if _is_populated_hermes_home(cand):
            return cand

    return Path.home() / ".hermes"


def _audit_disabled() -> bool:
    return os.environ.get("HERMES_GOVERNANCE_AUDIT_DISABLE", "").strip().lower() in ("1", "true", "yes")


def _resolve_log_dir(hermes_home: Path | None) -> Path:
    if hermes_home is not None:
        return Path(hermes_home) / "logs"
    env_home = os.environ.get("HERMES_HOME", "").strip()
    if env_home:
        return Path(env_home) / "logs"
    resolved = resolve_hermes_home()
    if resolved.exists():
        return resolved / "logs"
    return Path.cwd() / ".agents" / "logs"


def emit_audit_event(
    event: Mapping[str, Any],
    *,
    hermes_home: Path | None = None,
    core_contract_version: str = "2.0.0",
) -> None:
    """Append a strictly allowlisted metadata JSONL record to daily-sharded `O_APPEND` audit logs.

    Raw tool arguments (`args`, `CommandLine`, `lastUserInput`, `Content`) are dropped by allowlist.
    All I/O errors are caught non-fatally with a stderr warning.
    """
    if _audit_disabled():
        return

    now_utc = datetime.now(timezone.utc)
    record: dict[str, Any] = {}
    for key in ALLOWED_AUDIT_KEYS:
        if key in event and event[key] is not None:
            record[key] = event[key]
    record.setdefault("ts_utc", now_utc.isoformat().replace("+00:00", "Z"))
    record.setdefault("core_contract_version", core_contract_version)

    line_bytes = (json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")

    try:
        log_dir = _resolve_log_dir(hermes_home)
        log_dir.mkdir(parents=True, exist_ok=True)
        day_stamp = now_utc.strftime("%Y-%m-%d")
        log_path = log_dir / f"governance-audit-{day_stamp}.jsonl"
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
        if hasattr(os, "O_BINARY"):
            flags |= os.O_BINARY
        fd = os.open(str(log_path), flags, 0o600)
        try:
            os.write(fd, line_bytes)
        finally:
            os.close(fd)
    except Exception as exc:
        try:
            sys.stderr.write(f"Warning: governance audit_log write failed: {type(exc).__name__}\n")
        except Exception:
            pass
