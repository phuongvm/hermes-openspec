"""OpenSpec dashboard plugin — backend API routes.

Mounted at /api/plugins/openspec/ by the dashboard plugin system
(``hermes_cli.web_server._mount_plugin_api_routes`` imports this file and
``app.include_router``\\ s it). Every handler is a thin wrapper around the
plugin-local registry (``plugins.openspec.registry``) plus filesystem/git
scanners that live in this module — no core ``web_server`` helpers are used,
so the plugin is self-contained.

Routes
------
- GET    /sources                              — list registered sources (with live board scan)
- POST   /sources                              — register a source by path
- DELETE /sources/{source_id}                  — unregister a source
- PUT    /sources/{source_id}                  — update a source's path/name
- POST   /sources/{source_id}/discover         — find child OpenSpec repos (preview or register)
- GET    /sources/{source_id}/changes/{change} — change detail (proposal/tasks/design/specs)
- GET    /sources/{source_id}/ideas/{idea}     — idea detail (markdown content)
- GET    /sources/{source_id}/explorations/{n}?scope= — exploration detail (workspace | change:<name>)
- GET    /sources/{source_id}/specs?path=      — spec detail (current worktree content)
- GET    /sources/{source_id}/spec-browser     — current/dirty/ref-diff spec browser

Auth
----
HTTP routes go through the dashboard's session-token auth middleware
(``web_server.auth_middleware``) just like core API routes — every
``/api/plugins/...`` request must present the session bearer token (or the
session cookie set when you load the dashboard HTML).
"""

from __future__ import annotations

import atexit
import concurrent.futures
import contextlib
import difflib
import hashlib
import importlib.util
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, Optional

from fastapi import APIRouter, Header, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

# ---------------------------------------------------------------------------
# Registry import — path-based, because the dashboard plugin loader imports
# this file standalone via importlib (no package context for relative imports).
# ---------------------------------------------------------------------------
_REGISTRY_PATH = Path(__file__).resolve().parent.parent / "registry.py"
_CLI_RESOLVER_PATH = Path(__file__).resolve().parent.parent / "cli_resolver.py"
_ARTIFACTS_INDEX_PATH = Path(__file__).resolve().parent.parent / "artifacts_index.py"


def _load_registry():
    if not _REGISTRY_PATH.is_file():
        return None
    spec = importlib.util.spec_from_file_location("openspec_registry", _REGISTRY_PATH)
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_registry = _load_registry()

router = APIRouter(on_startup=[lambda: _maybe_warm_sources_on_mount()])


# ---------------------------------------------------------------------------
# Path guards — local equivalents of web_server._fs_path / _fs_find_git_root.
# Kept here so the plugin has zero core-dependency for filesystem traversal.
# ---------------------------------------------------------------------------

def _load_cli_resolver():
    spec = importlib.util.spec_from_file_location("openspec_cli_resolver", _CLI_RESOLVER_PATH)
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_cli_resolver = _load_cli_resolver()


def _load_artifacts_index():
    spec = importlib.util.spec_from_file_location("openspec_artifacts_index", _ARTIFACTS_INDEX_PATH)
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_artifacts = _load_artifacts_index()


def _find_openspec_bin() -> Optional[str]:
    """Locate the ``openspec`` CLI binary (shared ladder in ``cli_resolver.py``)."""
    return _cli_resolver.resolve_openspec_bin()


def _resolve_path(raw_path: str) -> Path:
    """Resolve a user-supplied path string to an absolute Path, rejecting
    null bytes and unparseable values. Mirrors web_server._fs_path semantics."""
    raw = str(raw_path or "").strip()
    if not raw:
        raise HTTPException(status_code=400, detail="Path is required")
    if "\0" in raw:
        raise HTTPException(status_code=400, detail="Invalid path")
    try:
        candidate = Path(raw).expanduser()
        if not candidate.is_absolute():
            candidate = Path.cwd() / candidate
        return candidate.resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid path")


def _find_git_root(start: Path) -> Optional[Path]:
    directory = start
    for _ in range(50):
        try:
            if (directory / ".git").exists():
                return directory
        except OSError:
            return None
        parent = directory.parent
        if parent == directory:
            return None
        directory = parent
    return None


def _repo_root(raw_path: str) -> tuple[Path | None, str | None]:
    """Resolve a raw path to the root that owns (or would own) ``openspec/``.

    Unlike ``_source_root``, this does NOT require ``openspec/`` to exist —
    it's used for add/update so sources can be registered before init.

    A directory that owns ``openspec/`` (or is a subdirectory of an enclosing
    git repository) resolves to itself and never climbs to the ancestor
    ``.git`` root, so monorepo subprojects keep their own artifacts.
    """
    try:
        target = _resolve_path(raw_path)
    except HTTPException as exc:
        return None, str(exc.detail)
    if not target.exists():
        return None, "Path does not exist"
    directory = target if target.is_dir() else target.parent
    if directory.name == "openspec" and directory.is_dir():
        return directory.parent, None
    if (directory / "openspec").is_dir():
        return directory, None
    for ancestor in directory.parents:
        if ancestor.name == "openspec" and ancestor.is_dir():
            return ancestor.parent, None
    git_root = _find_git_root(directory)
    if git_root is not None:
        if git_root == directory:
            return directory, None
        if (git_root / "openspec").is_dir():
            # Subdirectory inside a monorepo that already has its own root openspec/:
            # keep the subdirectory distinct so it never aliases to the parent monorepo.
            return directory, None
        if not target.is_dir():
            return git_root, None
    return directory, None


def _nearest_openspec_root(raw_path: str) -> Optional[Path]:
    """Nearest ancestor (or self) directory that owns an ``openspec/`` directory.

    Used to resolve a chat session's cwd to its OpenSpec project: a nested
    subproject with its own ``openspec/`` wins over any parent monorepo. Returns
    ``None`` for empty/invalid input or when no ancestor owns ``openspec/``.
    """
    if not str(raw_path or "").strip():
        return None
    try:
        target = _resolve_path(raw_path)
    except HTTPException:
        return None
    try:
        directory = target if target.is_dir() else target.parent
        for curr in [directory, *directory.parents]:
            if curr.name == "openspec" and curr.is_dir():
                return curr.parent
            if (curr / "openspec").is_dir():
                return curr
    except OSError:
        return None
    return None


def _source_root(raw_path: str) -> tuple[Path | None, str | None]:
    """Resolve a raw path to a repo root containing ``openspec/``.

    Accepts either a repo root, the ``openspec/`` dir itself, or any path
    inside a repo whose root has ``openspec/``.
    """
    root, error = _repo_root(raw_path)
    if root is None:
        return None, error
    if (root / "openspec").is_dir():
        return root, None
    return None, "No openspec/ directory found"


# ---------------------------------------------------------------------------
# Markdown / task parsing helpers
# ---------------------------------------------------------------------------

_OPENSPEC_DOC_MAX_BYTES = 512 * 1024
_TASK_DONE_RE = re.compile(r"^- \[[xX]\]", re.MULTILINE)
_TASK_TODO_RE = re.compile(r"^- \[ \]", re.MULTILINE)
_STATUSES = ("ideas", "draft", "todo", "in_progress", "done", "archived")


def _task_stats(tasks_path: Path) -> Optional[dict[str, int]]:
    try:
        content = tasks_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    done = len(_TASK_DONE_RE.findall(content))
    todo = len(_TASK_TODO_RE.findall(content))
    return {"total": done + todo, "done": done}


_CREW_ACTIVE_STATUSES = ("running", "review", "done")


def _promote_for_crew_activity(change: dict[str, Any]) -> None:
    """Promote a static ``todo``/``draft`` change to ``in_progress`` on live Crew activity.

    Implementation often runs in an isolated Crew worktree, so ``tasks.md`` on the base
    branch stays unchecked. When any linked Crew card is running/review/done the change is
    effectively in progress; the checklist-derived status is preserved as ``checklistStatus``.
    """
    base = str(change.get("status") or "draft")
    if base not in ("todo", "draft") or change.get("archived"):
        return
    cards = change.get("crewCards") or []
    if any(str(card.get("status") or "") in _CREW_ACTIVE_STATUSES for card in cards):
        change["checklistStatus"] = base
        change["status"] = "in_progress"


def _status(has_tasks: bool, stats: Optional[dict[str, int]], *, archived: bool) -> str:
    if archived:
        return "archived"
    if not has_tasks or stats is None:
        return "draft"
    if stats["done"] == 0:
        return "todo"
    if stats["total"] > 0 and stats["done"] == stats["total"]:
        return "done"
    return "in_progress"


def _title_from_markdown(path: Path, fallback: str) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
        lines = text.splitlines()
        content_start = 0
        if lines and lines[0].strip() == "---":
            closing_index = next(
                (i for i, line in enumerate(lines[1:], start=1) if line.strip() == "---"),
                None,
            )
            if closing_index is not None:
                frontmatter_title: str | None = None
                for line in lines[1:closing_index]:
                    stripped = line.strip()
                    if stripped.startswith("title:"):
                        val = stripped[6:].strip().strip('"').strip("'")
                        if val:
                            frontmatter_title = val
                if frontmatter_title:
                    return frontmatter_title
                content_start = closing_index + 1

        for line in lines[content_start:]:
            stripped = line.strip()
            if stripped.startswith("# "):
                return stripped[2:].strip() or fallback
    except OSError:
        pass
    return fallback


def _read_doc(path: Path) -> Optional[str]:
    try:
        if not path.is_file():
            return None
        if path.stat().st_size > _OPENSPEC_DOC_MAX_BYTES:
            return path.read_text(encoding="utf-8", errors="replace")[:_OPENSPEC_DOC_MAX_BYTES]
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _change_token(name: str) -> str:
    if _registry is not None:
        return _registry.change_token(name)
    return ""


# ---------------------------------------------------------------------------
# Read-only Crew Kanban linkage
# ---------------------------------------------------------------------------

def _hermes_home() -> Path:
    """The Hermes home that owns ``openspec.db`` (and the Crew ``kanban.db`` files)."""
    if _registry is not None:
        try:
            return Path(_registry.db_path()).parent
        except Exception:
            pass
    from hermes_constants import get_hermes_home

    return Path(get_hermes_home())


def _kanban_db_files(hermes_home: Path) -> list[tuple[str, Path]]:
    found: list[tuple[str, Path]] = []
    root_db = hermes_home / "kanban.db"
    if root_db.is_file():
        found.append(("default", root_db))
    boards = hermes_home / "kanban" / "boards"
    try:
        for board in sorted(boards.iterdir()) if boards.is_dir() else []:
            db = board / "kanban.db"
            if board.is_dir() and db.is_file():
                found.append((board.name, db))
    except OSError:
        pass
    return found


def _scan_crew_cards(hermes_home: Optional[Path] = None) -> list[dict[str, Any]]:
    """Every non-archived Crew card from ``kanban.db`` files, opened strictly read-only.

    Returns ``[]`` for missing, unreadable or schema-less databases; never writes.
    """
    home = Path(hermes_home) if hermes_home is not None else _hermes_home()
    cards: list[dict[str, Any]] = []
    for board, db_path in _kanban_db_files(home):
        uri = db_path.resolve().as_uri() + "?mode=ro"
        try:
            with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=1.0)) as conn:
                rows = conn.execute(
                    "SELECT id, title, status, assignee, body FROM tasks WHERE status != 'archived'"
                ).fetchall()
        except (sqlite3.Error, OSError):
            continue
        for row_id, title, status, assignee, body in rows:
            cards.append({
                "id": str(row_id), "title": title or "", "status": status or "",
                "assignee": assignee or "", "board": board, "body": body or "",
            })
    return cards


class _CrewLinker:
    """Matches Crew cards to OpenSpec artifacts by ``openspec/`` path or token only."""

    def __init__(self, cards: Optional[list[dict[str, Any]]] = None):
        self._entries = []
        for card in cards or []:
            refs = _artifacts.extract_openspec_refs(f"{card['title']}\n{card['body']}")
            public = {
                "id": card["id"], "title": card["title"], "status": card["status"],
                "assignee": card["assignee"], "board": card["board"],
                "url": f"/crew?card={card['id']}",
            }
            self._entries.append((public, refs))

    def _collect(self, predicate) -> list[dict[str, Any]]:
        seen: set[tuple[str, str]] = set()
        out = []
        for public, refs in self._entries:
            key = (public["board"], public["id"])
            if key not in seen and predicate(refs):
                seen.add(key)
                out.append(dict(public))
        return out

    def for_change(self, name: str, token: str) -> list[dict[str, Any]]:
        bare = (
            _artifacts.strip_date_prefix(name)
            if (_artifacts is not None and hasattr(_artifacts, "strip_date_prefix"))
            else name
        )
        bare_token = _change_token(bare) if bare != name else token
        return self._collect(
            lambda refs: name in refs["changes"]
            or bare in refs["changes"]
            or token in refs["tokens"]
            or bare_token in refs["tokens"]
        )

    def for_exploration(self, scope: str, filename: str, token: str) -> list[dict[str, Any]]:
        return self._collect(
            lambda refs: (scope, filename) in refs["explorations"] or token in refs["tokens"]
        )


def _crew_linker() -> _CrewLinker:
    try:
        return _CrewLinker(_scan_crew_cards(_hermes_home()))
    except Exception:
        return _CrewLinker()


# ---------------------------------------------------------------------------
# Board scan
# ---------------------------------------------------------------------------

def _change_summary(path: Path, source_id: str, *, archived: bool = False) -> Optional[dict[str, Any]]:
    if not path.is_dir():
        return None
    proposal_path = path / "proposal.md"
    tasks_path = path / "tasks.md"
    design_path = path / "design.md"
    specs_path = path / "specs"
    if not proposal_path.is_file():
        return None
    has_tasks = tasks_path.is_file()
    stats = _task_stats(tasks_path) if has_tasks else None
    name = path.name
    reviews = _artifacts.scan_reviews(path, name, _change_token)
    return {
        "id": f"{source_id}/{name}",
        "token": _change_token(name),
        "name": name,
        "title": _title_from_markdown(proposal_path, name),
        "status": _status(has_tasks, stats, archived=archived),
        "hasProposal": True,
        "hasTasks": has_tasks,
        "hasDesign": design_path.is_file(),
        "hasSpecs": specs_path.is_dir(),
        "hasExplorations": bool(_artifacts.scan_change_explorations(path, _change_token)),
        "hasReviews": bool(reviews),
        "reviewCount": len(reviews),
        "latestVerdict": reviews[-1]["verdict"] if reviews else None,
        "taskStats": stats,
    }


def _idea_summary(path: Path, source_id: str) -> Optional[dict[str, Any]]:
    if not path.is_file() or path.suffix.lower() != ".md":
        return None
    return {
        "id": f"{source_id}/{path.stem}",
        "token": _change_token(path.stem),
        "name": path.stem,
        "title": _title_from_markdown(path, path.stem),
        "status": "ideas",
    }


_ARCHIVE_CACHE_LOCK = threading.Lock()
_ARCHIVE_SUMMARY_CACHE: dict[str, tuple[tuple[int, ...], Optional[dict[str, Any]], list[dict[str, Any]]]] = {}
_ARCHIVE_CACHE_MAX = 4096


def _norm_path_key(path: Path) -> str:
    return os.path.normcase(str(path.resolve(strict=False)))


def _archive_dir_sig(path: Path) -> tuple[int, ...]:
    return (
        *_stat_file_sig(path),
        *_stat_file_sig(path / "proposal.md"),
        *_stat_file_sig(path / "tasks.md"),
        *_stat_file_sig(path / "design.md"),
        *_stat_file_sig(path / "specs"),
        *_stat_file_sig(path / "explorations"),
        *_stat_file_sig(path / "reviews"),
    )


def _archived_change_bundle(
    path: Path,
    source_id: str,
) -> tuple[Optional[dict[str, Any]], list[dict[str, Any]]]:
    if not path.is_dir():
        return None, []
    cache_key = f"{_norm_path_key(path)}::{source_id}"
    sig = _archive_dir_sig(path)
    with _ARCHIVE_CACHE_LOCK:
        cached = _ARCHIVE_SUMMARY_CACHE.get(cache_key)
        if cached is not None and cached[0] == sig:
            tmpl, exps = cached[1], cached[2]
            if tmpl is None:
                return None, []
            summary_copy = dict(tmpl)
            if summary_copy.get("taskStats") is not None:
                summary_copy["taskStats"] = dict(summary_copy["taskStats"])
            return summary_copy, [dict(e) for e in exps]

    summary = _change_summary(path, source_id, archived=True)
    if summary is None:
        exps: list[dict[str, Any]] = []
        stored_summary: Optional[dict[str, Any]] = None
    else:
        exps = _artifacts.scan_change_explorations(path, _change_token)
        stored_summary = dict(summary)
        if stored_summary.get("taskStats") is not None:
            stored_summary["taskStats"] = dict(stored_summary["taskStats"])

    with _ARCHIVE_CACHE_LOCK:
        if len(_ARCHIVE_SUMMARY_CACHE) >= _ARCHIVE_CACHE_MAX:
            _ARCHIVE_SUMMARY_CACHE.pop(next(iter(_ARCHIVE_SUMMARY_CACHE)), None)
        _ARCHIVE_SUMMARY_CACHE[cache_key] = (sig, stored_summary, [dict(e) for e in exps])

    if summary is None:
        return None, []
    return summary, [dict(e) for e in exps]


def _scan(root: Path, source_id: str, crew: Optional[_CrewLinker] = None) -> Optional[dict[str, Any]]:
    crew = crew or _CrewLinker()
    openspec_root = root / "openspec"
    if not openspec_root.is_dir():
        return None
    changes: list[dict[str, Any]] = []
    ideas: list[dict[str, Any]] = []
    specs: list[dict[str, Any]] = []
    active_change_dirs: list[Path] = []
    archived_exp_by_name: list[tuple[str, list[dict[str, Any]]]] = []

    changes_root = openspec_root / "changes"
    if changes_root.is_dir():
        try:
            for child in sorted(changes_root.iterdir(), key=lambda item: item.name.lower()):
                if child.name == "archive":
                    continue
                change = _change_summary(child, source_id)
                if change is not None:
                    changes.append(change)
                    active_change_dirs.append(child)
        except OSError:
            pass
        archive_root = changes_root / "archive"
        if archive_root.is_dir():
            try:
                for child in sorted(archive_root.iterdir(), key=lambda item: item.name.lower()):
                    change, arch_exps = _archived_change_bundle(child, source_id)
                    if change is not None:
                        changes.append(change)
                        if arch_exps:
                            archived_exp_by_name.append((child.name, arch_exps))
            except OSError:
                pass

    ideas_root = openspec_root / "ideas"
    if ideas_root.is_dir():
        try:
            for child in sorted(ideas_root.iterdir(), key=lambda item: item.name.lower()):
                idea = _idea_summary(child, source_id)
                if idea is not None:
                    ideas.append(idea)
        except OSError:
            pass

    specs_root = openspec_root / "specs"
    if specs_root.is_dir():
        try:
            for child in sorted(specs_root.rglob("*.md")):
                rel = child.relative_to(specs_root).as_posix()
                specs.append({
                    "id": f"{source_id}/spec/{rel}",
                    "token": _change_token(f"spec:{rel}"),
                    "name": rel,
                    "path": rel,
                    "title": _title_from_markdown(child, rel),
                })
        except OSError:
            pass

    active_change_dirs.sort()
    explorations = _artifacts.scan_explorations(root, active_change_dirs, _change_token)
    for _arch_name, arch_exps in sorted(archived_exp_by_name, key=lambda pair: pair[0]):
        explorations.extend(arch_exps)

    for change in changes:
        change["crewCards"] = crew.for_change(str(change["name"]), str(change["token"]))
        _promote_for_crew_activity(change)
    for exploration in explorations:
        exploration["crewCards"] = crew.for_exploration(
            exploration["scope"], exploration["filename"], exploration["token"]
        )

    is_adhoc_cwd = str(source_id).startswith("cwd:")
    if _registry is not None and not is_adhoc_cwd and hasattr(_registry, "ensure_change_sequence"):
        try:
            sequence = _registry.ensure_change_sequence(source_id, [str(ch.get("name") or "") for ch in changes])
            for change in changes:
                meta = sequence.get(str(change.get("name") or ""))
                if meta:
                    change["sequence"] = meta
        except Exception:
            pass

    by_status = {s: 0 for s in _STATUSES}
    by_status["ideas"] = len(ideas)
    for change in changes:
        status = str(change.get("status") or "draft")
        by_status[status] = by_status.get(status, 0) + 1

    return {
        "path": str(openspec_root),
        "changes": changes,
        "ideas": ideas,
        "specs": specs,
        "explorations": explorations,
        "counts": {
            "changes": len(changes),
            "ideas": len(ideas),
            "specs": len(specs),
            "explorations": len(explorations),
            "byStatus": by_status,
        },
    }


def _source_payload(source: dict[str, Any], crew: Optional[_CrewLinker] = None) -> dict[str, Any]:
    root, error = _repo_root(source["path"])
    name = source.get("name") or (root.name if root else Path(source["path"]).expanduser().name)
    base = {
        "token": source.get("token") or source.get("id"),
        "id": source.get("id") or source.get("token"),
        "name": name,
        "path": str(Path(source["path"]).expanduser()),
    }
    if root is None:
        return {**base, "valid": False, "repoRoot": None, "openspec": None, "error": error}
    # Repo exists — check if openspec/ is initialized.
    if not (root / "openspec").is_dir():
        return {**base, "valid": False, "repoRoot": str(root), "openspec": None, "error": "No openspec/ directory found"}
    return {
        **base,
        "valid": True,
        "repoRoot": str(root),
        "openspec": _scan(root, str(base["id"]), crew),
        "error": None,
    }


def _ensure_openspec_layout(root: Path) -> None:
    """Create every OpenSpec directory root used by this plugin."""
    openspec_root = root / "openspec"
    (openspec_root / "changes" / "archive").mkdir(parents=True, exist_ok=True)
    (openspec_root / "specs").mkdir(parents=True, exist_ok=True)
    (openspec_root / "ideas").mkdir(parents=True, exist_ok=True)


# ---------------------------------------------------------------------------
# Detail helpers
# ---------------------------------------------------------------------------

def _find_change_dir(root: Path, change_name: str) -> tuple[Path | None, bool]:
    changes_root = root / "openspec" / "changes"
    candidate = changes_root / change_name
    if candidate.is_dir():
        return candidate, False
    archive_root = changes_root / "archive"
    if archive_root.is_dir():
        archived = archive_root / change_name
        if archived.is_dir():
            return archived, True
        try:
            for child in archive_root.iterdir():
                if child.is_dir() and (child.name == change_name or child.name.endswith(change_name)):
                    return child, True
        except OSError:
            pass
    return None, False


def _change_detail(root: Path, change_name: str, crew: Optional[_CrewLinker] = None) -> Optional[dict[str, Any]]:
    crew = crew or _CrewLinker()
    change_dir, archived = _find_change_dir(root, change_name)
    if change_dir is None:
        return None
    proposal_path = change_dir / "proposal.md"
    tasks_path = change_dir / "tasks.md"
    design_path = change_dir / "design.md"
    specs_root = change_dir / "specs"
    has_tasks = tasks_path.is_file()
    stats = _task_stats(tasks_path) if has_tasks else None
    specs: list[dict[str, Any]] = []
    if specs_root.is_dir():
        try:
            for child in sorted(specs_root.rglob("*.md")):
                rel = child.relative_to(specs_root).as_posix()
                after = _read_doc(child) or ""
                before = _read_worktree_spec(root, rel)
                status = _spec_status(before, after)
                semantic = _compute_semantic_diff(before, after)
                specs.append({
                    "path": rel,
                    "content": after,
                    "before": before,
                    "status": status,
                    "diff": _spec_diff(before, after, rel) if status not in ("unchanged", "missing") else "",
                    "semantic_diff": semantic,
                })
        except OSError:
            pass
    explorations = _artifacts.scan_change_explorations(change_dir, _change_token)
    reviews = []
    for review in _artifacts.scan_reviews(change_dir, change_dir.name, _change_token):
        reviews.append({**review, "content": _read_doc(Path(review["path"])) or ""})
    detail = {
        "name": change_dir.name,
        "title": _title_from_markdown(proposal_path, change_dir.name),
        "status": _status(has_tasks, stats, archived=archived),
        "archived": archived,
        "taskStats": stats,
        "proposal": _read_doc(proposal_path),
        "design": _read_doc(design_path),
        "tasks": _read_doc(tasks_path),
        "specs": specs,
        "explorations": explorations,
        "hasExplorations": bool(explorations),
        "reviews": reviews,
        "crewCards": crew.for_change(change_dir.name, _change_token(change_dir.name)),
    }
    _promote_for_crew_activity(detail)
    return detail


def _idea_detail(root: Path, idea_name: str) -> Optional[dict[str, Any]]:
    ideas_root = root / "openspec" / "ideas"
    candidate = ideas_root / f"{idea_name}.md"
    if not candidate.is_file():
        return None
    return {
        "name": idea_name,
        "title": _title_from_markdown(candidate, idea_name),
        "status": "ideas",
        "content": _read_doc(candidate) or "",
    }


def _spec_detail(root: Path, spec_path: str) -> Optional[dict[str, Any]]:
    specs_root = (root / "openspec" / "specs").resolve()
    candidate = (specs_root / spec_path).resolve()
    if specs_root not in candidate.parents and candidate != specs_root:
        return None
    if not candidate.is_file():
        return None
    content = _read_doc(candidate) or ""
    meta = _spec_meta(content, spec_path)
    meta["title"] = meta["title"] if meta["title"] != spec_path else _title_from_markdown(candidate, spec_path)
    return {"path": spec_path, "content": content, **meta}


# ---------------------------------------------------------------------------
# Spec browser (current / dirty / ref-diff)
# ---------------------------------------------------------------------------

def _git_run(root: Path, args: list[str], *, timeout: int = 8) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _git_output(root: Path, args: list[str], *, timeout: int = 8) -> Optional[str]:
    try:
        proc = _git_run(root, args, timeout=timeout)
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout


def _current_branch(root: Path) -> str:
    return (_git_output(root, ["branch", "--show-current"], timeout=3) or "").strip()


def _list_worktree_specs(root: Path) -> list[str]:
    specs_root = root / "openspec" / "specs"
    if not specs_root.is_dir():
        return []
    out: list[str] = []
    try:
        for child in sorted(specs_root.rglob("*.md")):
            out.append(child.relative_to(specs_root).as_posix())
    except OSError:
        return []
    return out


def _git_context(root: Path) -> tuple[Path, str]:
    """Return ``(git_root, rel_prefix)`` for git pathspecs of a source ``root``.

    ``rel_prefix`` is ``""`` when ``root`` is itself the git root (or no enclosing
    repository exists), otherwise the posix path of ``root`` inside its enclosing
    git repository with a trailing ``/``.
    """
    try:
        resolved = root.resolve()
        git_root = _find_git_root(resolved)
        if git_root is None or git_root == resolved:
            return root, ""
        rel = resolved.relative_to(git_root.resolve()).as_posix().strip("/")
    except (OSError, ValueError):
        return root, ""
    return git_root, (rel + "/") if rel and rel != "." else ""


def _list_ref_specs(root: Path, ref: str) -> list[str]:
    ref = (ref or "").strip()
    if not ref:
        return []
    # `git ls-tree` returns paths relative to repo root. No shell involved, so
    # arbitrary refs like origin/main, HEAD~3, or full SHAs are safe arguments.
    git_root, rel = _git_context(root)
    text = _git_output(git_root, ["ls-tree", "-r", "--name-only", ref, "--", f"{rel}openspec/specs"], timeout=8)
    if text is None:
        return []
    prefix = f"{rel}openspec/specs/"
    return sorted(
        line[len(prefix):]
        for line in text.splitlines()
        if line.startswith(prefix) and line.endswith(".md")
    )


def _read_worktree_spec(root: Path, spec_path: str) -> Optional[str]:
    specs_root = (root / "openspec" / "specs").resolve()
    candidate = (specs_root / spec_path).resolve()
    if specs_root not in candidate.parents and candidate != specs_root:
        return None
    if not candidate.is_file():
        return None
    return _read_doc(candidate) or ""


def _worktree_spec_mtime(root: Path, spec_path: str) -> Optional[str]:
    """Return ISO-8601 mtime for a worktree spec file, or None if unavailable."""
    specs_root = (root / "openspec" / "specs").resolve()
    candidate = (specs_root / spec_path).resolve()
    if specs_root not in candidate.parents and candidate != specs_root:
        return None
    try:
        return datetime.fromtimestamp(candidate.stat().st_mtime, tz=timezone.utc).isoformat()
    except OSError:
        return None


def _spec_git_dates(root: Path) -> dict[str, dict[str, str]]:
    """Return ``{rel_path: {"mtime": iso, "ctime": iso}}`` for each spec.

    Uses a single ``git log`` call (newest-first). The first time a file
    appears is its most recent commit (mtime); the last time is the oldest
    commit (ctime / creation date). Falls back to an empty dict if git is
    unavailable.
    """
    git_root, rel_prefix = _git_context(root)
    text = _git_output(
        git_root,
        ["log", "--no-merges", "--format=%cI", "--name-only", "--", f"{rel_prefix}openspec/specs/"],
        timeout=10,
    )
    if not text:
        return {}
    prefix = f"{rel_prefix}openspec/specs/"
    dates: dict[str, dict[str, str]] = {}
    current_date: Optional[str] = None
    for line in text.splitlines():
        if not line:
            continue
        if line.startswith(prefix):
            rel = line[len(prefix):]
            if not rel.endswith(".md") or not current_date:
                continue
            if rel not in dates:
                dates[rel] = {"mtime": current_date, "ctime": current_date}
            else:
                dates[rel]["ctime"] = current_date
        else:
            current_date = line.strip()
    return dates


def _read_ref_spec(root: Path, ref: str, spec_path: str) -> Optional[str]:
    ref = (ref or "").strip()
    if not ref:
        return None
    if spec_path.startswith("/") or ".." in Path(spec_path).parts:
        return None
    git_root, rel = _git_context(root)
    return _git_output(git_root, ["show", f"{ref}:{rel}openspec/specs/{spec_path}"], timeout=8)


def _spec_title_from_content(content: Optional[str], fallback: str) -> str:
    for line in (content or "").splitlines():
        stripped = line.strip()
        if stripped.startswith("# "):
            return stripped[2:].strip() or fallback
    return fallback


def _spec_meta(content: Optional[str], rel: str) -> dict[str, Any]:
    """Structured metadata for a spec entry, derived via the shared ``spec_parser``."""
    domain = rel.split("/", 1)[0] if "/" in rel else Path(rel).stem
    fallback = _spec_title_from_content(content, rel)
    parsed = {"title": "", "purpose": "", "requirements": []}
    mod = _load_spec_parser()
    if mod is not None and content:
        try:
            parsed = mod.parse_spec(content)
        except Exception:
            pass
    reqs = parsed.get("requirements") or []
    return {
        "domain": domain,
        "title": parsed.get("title") or fallback,
        "purpose": parsed.get("purpose") or "",
        "requirementCount": len(reqs),
        "scenarioCount": sum(len(r.get("scenarios") or []) for r in reqs),
    }


def _spec_diff(before: Optional[str], after: Optional[str], path: str) -> str:
    return "\n".join(
        difflib.unified_diff(
            (before or "").splitlines(),
            (after or "").splitlines(),
            fromfile=f"before/{path}",
            tofile=f"after/{path}",
            lineterm="",
        )
    )


def _compute_semantic_diff(before: Optional[str], after: Optional[str]) -> dict[str, Any]:
    """Compute a semantic requirement-level delta using the shared spec parser."""
    try:
        spec_parser_mod = _load_spec_parser()
        if spec_parser_mod is None:
            return {}
        return spec_parser_mod.semantic_spec_diff(before, after)
    except Exception:
        return {}


def _compute_semantic_summary(before: Optional[str], after: Optional[str]) -> Optional[dict[str, int]]:
    """Compute compact requirement-level counts for spec list display."""
    try:
        spec_parser_mod = _load_spec_parser()
        if spec_parser_mod is None:
            return None
        diff = spec_parser_mod.semantic_spec_diff(before, after)
        return spec_parser_mod.semantic_summary(diff)
    except Exception:
        return None


_SPEC_PARSER_MOD = None


def _load_spec_parser():
    """Import the shared spec_parser module from the plugin root (cached)."""
    global _SPEC_PARSER_MOD
    if _SPEC_PARSER_MOD is not None:
        return _SPEC_PARSER_MOD
    import importlib.util
    candidate = Path(__file__).resolve().parent.parent / "spec_parser.py"
    if not candidate.is_file():
        return None
    spec = importlib.util.spec_from_file_location("openspec_spec_parser", candidate)
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    _SPEC_PARSER_MOD = mod
    return mod


def _spec_status(before: Optional[str], after: Optional[str]) -> str:
    if before is None and after is None:
        return "missing"
    if before is None:
        return "added"
    if after is None:
        return "deleted"
    if before != after:
        return "modified"
    return "unchanged"


def _spec_browser(root: Path, before: str = "", after: str = "", dirty: bool = False) -> dict[str, Any]:
    before_ref = (before or "").strip()
    after_ref = (after or "").strip()
    dirty_mode = bool(dirty)

    if dirty_mode:
        before_ref = before_ref or "HEAD"
        after_label = "working tree"
        before_paths = _list_ref_specs(root, before_ref)
        after_paths = _list_worktree_specs(root)
        mode = "dirty"
    elif before_ref or after_ref:
        if not before_ref or not after_ref:
            raise HTTPException(status_code=400, detail="both before and after are required for ref diff")
        after_label = after_ref
        before_paths = _list_ref_specs(root, before_ref)
        after_paths = _list_ref_specs(root, after_ref)
        mode = "refs"
    else:
        after_label = "working tree"
        before_paths = []
        after_paths = _list_worktree_specs(root)
        mode = "current"

    files: list[dict[str, Any]] = []
    # Pre-fetch git commit dates for all specs in one call (current/dirty modes).
    git_dates = _spec_git_dates(root) if mode in ("current", "dirty") else {}
    for rel in sorted(set(before_paths) | set(after_paths)):
        if mode == "current":
            # No comparison — just showing the current worktree state.
            after_content = _read_worktree_spec(root, rel)
            gd = git_dates.get(rel, {})
            files.append({
                "path": rel,
                "token": _change_token(f"spec:{rel}"),
                **_spec_meta(after_content, rel),
                "status": "current" if after_content is not None else "missing",
                "changed": False,
                "mtime": gd.get("mtime") or _worktree_spec_mtime(root, rel),
                "ctime": gd.get("ctime"),
                "before": None,
                "after": after_content,
                "diff": "",
            })
            continue
        before_content = _read_ref_spec(root, before_ref, rel) if before_ref else None
        if dirty_mode:
            after_content = _read_worktree_spec(root, rel)
            gd = git_dates.get(rel, {})
            mtime = gd.get("mtime") or _worktree_spec_mtime(root, rel)
            ctime = gd.get("ctime")
        else:
            after_content = _read_ref_spec(root, after_ref, rel)
            mtime = None
            ctime = None
        status = _spec_status(before_content, after_content)
        # In dirty mode, skip unchanged specs — only show what's actually
        # different between HEAD and the worktree.
        if dirty_mode and status in ("unchanged", "missing"):
            continue
        files.append({
            "path": rel,
            "token": _change_token(f"spec:{rel}"),
            **_spec_meta(after_content if after_content is not None else before_content, rel),
            "status": status,
            "changed": status not in {"unchanged", "missing"},
            "mtime": mtime,
            "ctime": ctime,
            "before": before_content,
            "after": after_content,
            "diff": _spec_diff(before_content, after_content, rel) if status not in {"unchanged", "missing"} else "",
            "semantic_summary": _compute_semantic_summary(before_content, after_content) if status not in {"unchanged", "missing"} else None,
            "semantic_diff": _compute_semantic_diff(before_content, after_content) if status not in {"unchanged", "missing"} else None,
        })

    return {
        "mode": mode,
        "branch": _current_branch(root),
        "before": before_ref or None,
        "after": after_label,
        "files": files,
        "changedCount": sum(1 for item in files if item["changed"]),
    }


# ---------------------------------------------------------------------------
# Source resolution
# ---------------------------------------------------------------------------

class _SourceCreate(BaseModel):
    path: str
    name: Optional[str] = None


def _resolve_source(source_id: str) -> tuple[dict[str, Any], Path]:
    if _registry is None:
        raise HTTPException(status_code=503, detail="OpenSpec registry not available")
    source = _registry.get_source(source_id)
    if source is None:
        raise HTTPException(status_code=404, detail="Source not found")
    root, error = _source_root(source["path"])
    if root is None:
        raise HTTPException(status_code=400, detail=error or "Source is invalid")
    return source, root


# ---------------------------------------------------------------------------
# Legacy config migration (one-time, idempotent)
# ---------------------------------------------------------------------------

_migration_done = False


def _registered_sources() -> list[dict[str, Any]]:
    global _migration_done
    if _registry is None:
        return []
    if not _migration_done:
        _migration_done = True
        try:
            from hermes_cli.config import load_config
            dashboard = (load_config() or {}).get("dashboard") or {}
            legacy = dashboard.get("openspec_sources")
            if isinstance(legacy, list) and legacy:
                _registry.migrate_from_config_sources(legacy)
        except Exception:
            pass
    return _registry.list_sources()


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

def _session_source(cwd: str, registered: list[dict[str, Any]], crew: _CrewLinker) -> Optional[dict[str, Any]]:
    """Resolve a session cwd to its OpenSpec source payload (registered or ad-hoc)."""
    nearest = _nearest_openspec_root(cwd)
    if nearest is None:
        return None
    for source in registered:
        root, _error = _repo_root(source["path"])
        if root is not None and root == nearest:
            return _source_payload(source, crew)
    ad_hoc = {
        "id": f"cwd:{nearest.as_posix()}",
        "token": _change_token(str(nearest)),
        "name": nearest.name,
        "path": str(nearest),
    }
    return {**_source_payload(ad_hoc, crew), "unregistered": True}


_SOURCES_CACHE_LOCK = threading.Lock()
_SOURCES_CACHE_ENTRIES: dict[str, _SourcesCacheEntry] = {}
_SOURCES_CACHE_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
    max_workers=2,
    thread_name_prefix="openspec-sources-cache",
)


def _get_sources_cache_executor() -> concurrent.futures.ThreadPoolExecutor:
    global _SOURCES_CACHE_EXECUTOR
    with _SOURCES_CACHE_LOCK:
        if _SOURCES_CACHE_EXECUTOR is None or getattr(_SOURCES_CACHE_EXECUTOR, "_shutdown", False):
            _SOURCES_CACHE_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
                max_workers=2,
                thread_name_prefix="openspec-sources-cache",
            )
        return _SOURCES_CACHE_EXECUTOR

_SOURCES_FRESH_TTL_S = 30.0
_SOURCES_SIG_CHECK_INTERVAL_S = 5.0
_SOURCES_COLD_TIMEOUT_S = 10.0
_SOURCES_COLD_SOFT_BUDGET_S = 0.15
_SOURCES_SWR_SOFT_DEADLINE_S = 0.05
_SOURCES_MAX_STALE_S = 120.0
_UNREGISTERED_CWD_MAX = 32
_UNREGISTERED_CWD_LOCK = threading.Lock()
_UNREGISTERED_CWD_CACHE: dict[tuple[str, str], tuple[float, tuple[Any, ...], dict[str, Any]]] = {}


def _stat_file_sig(path: Path) -> tuple[int, int]:
    try:
        st = path.stat()
        return (int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        return (-1, -1)


def _kanban_tree_sig(hermes_home: Path) -> list[Any]:
    sig: list[Any] = [*_stat_file_sig(hermes_home / "kanban.db")]
    boards_dir = hermes_home / "kanban" / "boards"
    sig.extend(_stat_file_sig(boards_dir))
    if boards_dir.is_dir():
        try:
            for board in sorted(boards_dir.iterdir(), key=lambda b: b.name.lower()):
                if board.is_dir():
                    sig.extend([board.name, *_stat_file_sig(board / "kanban.db")])
        except OSError:
            pass
    return sig


def _single_openspec_root_sig(root: Path) -> list[Any]:
    os_root = root / "openspec"
    sig: list[Any] = [
        str(os_root),
        *_stat_file_sig(os_root),
        *_stat_file_sig(os_root / "changes"),
        *_stat_file_sig(os_root / "specs"),
        *_stat_file_sig(os_root / "ideas"),
    ]
    changes_dir = os_root / "changes"
    if changes_dir.is_dir():
        try:
            for child in sorted(changes_dir.iterdir(), key=lambda c: c.name.lower()):
                if child.is_dir() and not child.name.startswith("."):
                    sig.extend([
                        str(child),
                        *_stat_file_sig(child),
                        *_stat_file_sig(child / "tasks.md"),
                        *_stat_file_sig(child / "proposal.md"),
                    ])
        except OSError as exc:
            import logging
            logging.getLogger("openspec.dashboard").debug("change dir walk stat error: %s", exc)
    return sig


def _sources_tree_signature(hermes_home: Path, registered: Optional[list[dict[str, Any]]] = None) -> tuple:
    db_path = hermes_home / "openspec.db"
    sig: list[Any] = [str(db_path), *_stat_file_sig(db_path), *_kanban_tree_sig(hermes_home)]
    if registered is None:
        registered = _registered_sources()
    for s in registered:
        raw_p = s.get("path")
        if raw_p:
            root = Path(raw_p).expanduser()
            sig.extend(_single_openspec_root_sig(root))
    return tuple(sig)


def _serialize_json_bytes(payload: dict[str, Any]) -> tuple[bytes, str]:
    body_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    etag = f'"{hashlib.sha256(body_bytes).hexdigest()[:32]}"'
    return body_bytes, etag


def _etag_matches(if_none_match: Optional[str], etag: str) -> bool:
    if not if_none_match or not etag:
        return False
    raw = if_none_match.strip()
    if not raw:
        return False
    if raw == "*":
        return True
    target = etag[2:] if etag.startswith("W/") else etag
    target_bare = target.strip('"')
    for token in raw.split(","):
        cand = token.strip()
        if not cand:
            continue
        if cand.startswith("W/"):
            cand = cand[2:].strip()
        if cand == target or cand.strip('"') == target_bare:
            return True
    return False


class _SourcesSnapshot:
    __slots__ = (
        "payload",
        "body_bytes",
        "etag",
        "registered",
        "db_sig",
        "sources_by_norm_root",
        "cwd_cache",
        "cwd_lock",
    )

    def __init__(
        self,
        payload: dict[str, Any],
        *,
        registered: Optional[list[dict[str, Any]]] = None,
        db_sig: tuple[int, int] = (-1, -1),
        sources_by_norm_root: Optional[dict[str, dict[str, Any]]] = None,
    ) -> None:
        self.payload = payload
        self.body_bytes, self.etag = _serialize_json_bytes(payload)
        self.registered = list(registered) if registered is not None else []
        self.db_sig = db_sig
        if sources_by_norm_root is None:
            by_root: dict[str, dict[str, Any]] = {}
            for item in payload.get("sources") or []:
                repo_root = item.get("repoRoot") or item.get("path")
                if repo_root:
                    by_root.setdefault(_norm_path_key(Path(str(repo_root))), item)
            self.sources_by_norm_root = by_root
        else:
            self.sources_by_norm_root = sources_by_norm_root
        self.cwd_cache: dict[Any, tuple[bytes, str]] = {}
        self.cwd_lock = threading.Lock()


class _SourcesCacheEntry:
    def __init__(self, key: str):
        self.key = key
        self.lock = threading.Lock()
        self.cond = threading.Condition(self.lock)
        self.state: Literal["EMPTY", "COMPUTING_COLD", "FRESH", "STALE_REFRESHING"] = "EMPTY"
        self.gen: int = 0
        self.ts: float = 0.0
        self.sig: tuple = ()
        self.value: Optional[dict[str, Any]] = None
        self.snapshot: Optional[_SourcesSnapshot] = None
        self.in_flight: Optional[concurrent.futures.Future] = None
        self.cancel_event: threading.Event = threading.Event()
        self.last_error: Optional[Exception] = None
        self.refresh_started_mono: float = 0.0
        self.cold_started_mono: float = 0.0
        self.last_sig_check_mono: float = 0.0


def _get_sources_cache_entry(key: str) -> _SourcesCacheEntry:
    with _SOURCES_CACHE_LOCK:
        entry = _SOURCES_CACHE_ENTRIES.get(key)
        if entry is None:
            entry = _SourcesCacheEntry(key)
            _SOURCES_CACHE_ENTRIES[key] = entry
        return entry


def invalidate_sources_cache(hermes_home: Optional[Path] = None) -> None:
    with _SOURCES_CACHE_LOCK:
        if hermes_home is None:
            entries = list(_SOURCES_CACHE_ENTRIES.values())
        else:
            target = Path(hermes_home)
            entries = [e for k, e in _SOURCES_CACHE_ENTRIES.items() if Path(k) == target]

    with _UNREGISTERED_CWD_LOCK:
        if hermes_home is None:
            _UNREGISTERED_CWD_CACHE.clear()
        else:
            home_key = _norm_path_key(Path(hermes_home))
            for k in [ck for ck in _UNREGISTERED_CWD_CACHE if ck[0] == home_key]:
                _UNREGISTERED_CWD_CACHE.pop(k, None)

    for entry in entries:
        with entry.lock:
            entry.gen += 1
            entry.state = "EMPTY"
            entry.value = None
            entry.snapshot = None
            entry.ts = 0.0
            entry.sig = ()
            entry.refresh_started_mono = 0.0
            entry.cold_started_mono = 0.0
            entry.last_sig_check_mono = 0.0
            entry.cancel_event.set()
            if entry.in_flight is not None:
                if entry.in_flight.cancel():
                    entry.in_flight = None
                else:
                    # Running worker: keep entry.in_flight slot occupied until worker exits
                    pass
            entry.cond.notify_all()


def shutdown_sources_cache(wait: bool = True, timeout_s: float = 5.0) -> None:
    global _SOURCES_CACHE_EXECUTOR
    with _SOURCES_CACHE_LOCK:
        entries = list(_SOURCES_CACHE_ENTRIES.values())
        _SOURCES_CACHE_ENTRIES.clear()
        ex = _SOURCES_CACHE_EXECUTOR

    with _UNREGISTERED_CWD_LOCK:
        _UNREGISTERED_CWD_CACHE.clear()
    with _ARCHIVE_CACHE_LOCK:
        _ARCHIVE_SUMMARY_CACHE.clear()

    running_futures: list[concurrent.futures.Future] = []
    for entry in entries:
        with entry.lock:
            entry.gen += 1
            entry.state = "EMPTY"
            entry.value = None
            entry.snapshot = None
            entry.refresh_started_mono = 0.0
            entry.cold_started_mono = 0.0
            entry.last_sig_check_mono = 0.0
            entry.cancel_event.set()
            if entry.in_flight is not None:
                if not entry.in_flight.cancel():
                    running_futures.append(entry.in_flight)
                entry.in_flight = None
            entry.cond.notify_all()

    if ex is not None:
        ex.shutdown(wait=False, cancel_futures=True)

    if wait and running_futures:
        concurrent.futures.wait(running_futures, timeout=timeout_s)


atexit.register(lambda: shutdown_sources_cache(wait=False))


def _run_sources_collector(
    entry: _SourcesCacheEntry,
    gen: int,
    cancel_event: threading.Event,
    home: Path,
) -> None:
    try:
        if cancel_event.is_set():
            return
        crew = _crew_linker()
        registered = _registered_sources()
        sources_list = []
        by_norm_root: dict[str, dict[str, Any]] = {}
        for s in registered:
            if cancel_event.is_set():
                return
            payload = _source_payload(s, crew)
            sources_list.append(payload)
            repo_root = payload.get("repoRoot")
            if repo_root:
                by_norm_root.setdefault(_norm_path_key(Path(str(repo_root))), payload)
        if cancel_event.is_set():
            return
        val = {"sources": sources_list}
        db_sig = _stat_file_sig(home / "openspec.db")
        sig = _sources_tree_signature(home, registered)
        snap = _SourcesSnapshot(
            val,
            registered=registered,
            db_sig=db_sig,
            sources_by_norm_root=by_norm_root,
        )
        if cancel_event.is_set():
            return
        with entry.lock:
            if entry.gen == gen and not cancel_event.is_set():
                entry.value = val
                entry.snapshot = snap
                entry.sig = sig
                entry.ts = time.time()
                entry.last_sig_check_mono = time.monotonic()
                entry.state = "FRESH"
                entry.last_error = None
    except Exception as exc:
        with entry.lock:
            if entry.gen == gen:
                entry.last_error = exc
                if entry.state == "STALE_REFRESHING" and entry.value is not None:
                    entry.state = "FRESH"
                else:
                    entry.state = "EMPTY"
    finally:
        with entry.lock:
            entry.in_flight = None
            entry.cond.notify_all()


def _ensure_entry_snapshot_locked(entry: _SourcesCacheEntry) -> Optional[_SourcesSnapshot]:
    if entry.value is None:
        entry.snapshot = None
        return None
    if entry.snapshot is None or entry.snapshot.payload is not entry.value:
        entry.snapshot = _SourcesSnapshot(entry.value)
    return entry.snapshot


def warm_sources_cache(hermes_home: Optional[Path] = None) -> bool:
    """Start non-blocking background warmup when cache entry is cold and idle."""
    try:
        home = Path(hermes_home) if hermes_home is not None else _hermes_home()
    except Exception:
        return False
    if not home.is_dir():
        return False
    entry = _get_sources_cache_entry(str(home))
    with entry.lock:
        if entry.snapshot is not None or entry.value is not None or entry.in_flight is not None:
            return False
        entry.state = "COMPUTING_COLD"
        entry.gen += 1
        gen = entry.gen
        entry.cancel_event = threading.Event()
        cancel_event = entry.cancel_event
        entry.last_error = None
        entry.cold_started_mono = time.monotonic()
        entry.in_flight = _get_sources_cache_executor().submit(
            _run_sources_collector,
            entry,
            gen,
            cancel_event,
            home,
        )
        return True


def _maybe_warm_sources_on_mount() -> bool:
    try:
        home = _hermes_home()
    except Exception:
        return False
    if not (home / "openspec.db").is_file():
        return False
    return warm_sources_cache(home)


def _resolve_cached_sources_snapshot(
    hermes_home: Path,
    *,
    cold_soft_budget_s: Optional[float] = None,
) -> tuple[Optional[_SourcesSnapshot], Literal["fresh", "stale", "warming"]]:
    key = str(hermes_home)
    entry = _get_sources_cache_entry(key)
    hard_deadline_mono = time.monotonic() + _SOURCES_COLD_TIMEOUT_S
    soft_deadline_mono = (
        time.monotonic() + cold_soft_budget_s
        if cold_soft_budget_s is not None
        else None
    )

    while True:
        spawn = False
        gen = 0
        cancel_event = entry.cancel_event
        stale_snap: Optional[_SourcesSnapshot] = None

        curr_db_sig = _stat_file_sig(hermes_home / "openspec.db")
        with entry.lock:
            now_fast = time.time()
            now_mono_fast = time.monotonic()
            existing_snap = _ensure_entry_snapshot_locked(entry)
            age_fast = (now_fast - entry.ts) if existing_snap is not None else float("inf")
            if (
                entry.state == "FRESH"
                and existing_snap is not None
                and age_fast <= _SOURCES_FRESH_TTL_S
                and existing_snap.db_sig == curr_db_sig
                and (now_mono_fast - entry.last_sig_check_mono) < _SOURCES_SIG_CHECK_INTERVAL_S
            ):
                return existing_snap, "fresh"
            cached_reg = (
                existing_snap.registered
                if (existing_snap is not None and existing_snap.db_sig == curr_db_sig)
                else None
            )
        curr_sig = _sources_tree_signature(hermes_home, cached_reg)
        sig_checked_mono = time.monotonic()

        with entry.lock:
            now = time.time()
            now_mono = time.monotonic()
            snap = _ensure_entry_snapshot_locked(entry)
            age = (now - entry.ts) if snap is not None else float("inf")

            if snap is not None and entry.sig != curr_sig:
                age = max(age, _SOURCES_FRESH_TTL_S + 0.1)

            if entry.state == "FRESH" and age <= _SOURCES_FRESH_TTL_S and snap is not None:
                entry.last_sig_check_mono = sig_checked_mono
                return snap, "fresh"

            # Never wipe an existing snapshot (even when age > _SOURCES_MAX_STALE_S):
            # trigger background refresh and serve existing snapshot if refresh exceeds soft deadline.
            if snap is not None:
                stale_snap = snap
                if entry.in_flight is None:
                    entry.state = "STALE_REFRESHING"
                    entry.gen += 1
                    gen = entry.gen
                    entry.cancel_event = threading.Event()
                    cancel_event = entry.cancel_event
                    entry.last_error = None
                    entry.refresh_started_mono = now_mono
                    spawn = True
            else:
                if entry.in_flight is None:
                    entry.state = "COMPUTING_COLD"
                    entry.value = None
                    entry.snapshot = None
                    entry.gen += 1
                    gen = entry.gen
                    entry.cancel_event = threading.Event()
                    cancel_event = entry.cancel_event
                    entry.last_error = None
                    entry.cold_started_mono = now_mono
                    spawn = True
                elif entry.cold_started_mono > 0.0 and (now_mono - entry.cold_started_mono) >= _SOURCES_COLD_TIMEOUT_S:
                    entry.gen += 1
                    entry.state = "EMPTY"
                    entry.cold_started_mono = 0.0
                    entry.cancel_event.set()
                    if entry.in_flight.cancel():
                        entry.in_flight = None
                    entry.cond.notify_all()
                    if cold_soft_budget_s is not None:
                        return None, "warming"
                    raise HTTPException(status_code=504, detail="OpenSpec sources scan timed out")

            if spawn:
                fut = _get_sources_cache_executor().submit(
                    _run_sources_collector,
                    entry,
                    gen,
                    cancel_event,
                    hermes_home,
                )
                entry.in_flight = fut

            curr_state = entry.state

        if stale_snap is None and curr_state in ("EMPTY", "COMPUTING_COLD"):
            with entry.lock:
                while (
                    (entry.state == "COMPUTING_COLD" or entry.in_flight is not None)
                    and entry.value is None
                    and entry.last_error is None
                ):
                    now_mono = time.monotonic()
                    hard_remaining = hard_deadline_mono - now_mono
                    if hard_remaining <= 0:
                        entry.gen += 1
                        entry.state = "EMPTY"
                        entry.cold_started_mono = 0.0
                        entry.cancel_event.set()
                        if entry.in_flight is not None:
                            if entry.in_flight.cancel():
                                entry.in_flight = None
                        entry.cond.notify_all()
                        if cold_soft_budget_s is not None:
                            return None, "warming"
                        raise HTTPException(status_code=504, detail="OpenSpec sources scan timed out")
                    if soft_deadline_mono is not None:
                        soft_remaining = soft_deadline_mono - now_mono
                        if soft_remaining <= 0:
                            return None, "warming"
                        wait_s = min(hard_remaining, soft_remaining)
                    else:
                        wait_s = hard_remaining
                    entry.cond.wait(timeout=wait_s)

                if entry.last_error is not None:
                    err = entry.last_error
                    entry.last_error = None
                    raise err
                snap = _ensure_entry_snapshot_locked(entry)
                if snap is not None:
                    return snap, "fresh"
                # Invalidation cleared value while worker was in flight; loop to run replacement
                continue
        else:
            with entry.lock:
                if entry.state == "STALE_REFRESHING" and entry.in_flight is not None:
                    elapsed_refresh = max(0.0, time.monotonic() - entry.refresh_started_mono)
                    remaining_soft = _SOURCES_SWR_SOFT_DEADLINE_S - elapsed_refresh
                    if remaining_soft > 0.0:
                        entry.cond.wait(timeout=remaining_soft)
                snap = _ensure_entry_snapshot_locked(entry)
                if entry.state == "FRESH" and entry.in_flight is None and snap is not None and entry.last_error is None:
                    return snap, "fresh"
                if stale_snap is not None:
                    return stale_snap, "stale"
                if snap is not None:
                    return snap, "stale"
                raise HTTPException(status_code=503, detail="OpenSpec sources scan unavailable")


def _get_cached_sources_snapshot(hermes_home: Path) -> _SourcesSnapshot:
    snap, _status = _resolve_cached_sources_snapshot(hermes_home, cold_soft_budget_s=None)
    assert snap is not None
    return snap


def _get_cached_sources_payload(hermes_home: Path) -> dict[str, Any]:
    snap, cache_status = _resolve_cached_sources_snapshot(hermes_home, cold_soft_budget_s=None)
    assert snap is not None
    payload = json.loads(snap.body_bytes)
    if cache_status == "stale":
        payload["stale"] = True
    return payload


def _get_cached_unregistered_session_source(home: Path, nearest: Path) -> tuple[dict[str, Any], tuple[Any, ...]]:
    home_key = _norm_path_key(home)
    root_key = _norm_path_key(nearest)
    cache_key = (home_key, root_key)
    sig = tuple([*_kanban_tree_sig(home), *_single_openspec_root_sig(nearest)])
    now = time.time()
    with _UNREGISTERED_CWD_LOCK:
        hit = _UNREGISTERED_CWD_CACHE.get(cache_key)
        if hit is not None and (now - hit[0]) <= _SOURCES_FRESH_TTL_S and hit[1] == sig:
            return hit[2], sig

    ad_hoc = {
        "id": f"cwd:{nearest.as_posix()}",
        "token": _change_token(str(nearest)),
        "name": nearest.name,
        "path": str(nearest),
    }
    computed = {**_source_payload(ad_hoc, _crew_linker()), "unregistered": True}
    with _UNREGISTERED_CWD_LOCK:
        if len(_UNREGISTERED_CWD_CACHE) >= _UNREGISTERED_CWD_MAX:
            _UNREGISTERED_CWD_CACHE.pop(next(iter(_UNREGISTERED_CWD_CACHE)), None)
        _UNREGISTERED_CWD_CACHE[cache_key] = (now, sig, computed)
    return computed, sig


def _project_sources_response(
    home: Path,
    snap: _SourcesSnapshot,
    cwd: Optional[str],
    *,
    stale: bool = False,
) -> tuple[bytes, str]:
    raw_cwd = str(cwd).strip() if cwd is not None else ""
    if not raw_cwd:
        if stale:
            return _serialize_json_bytes({"sources": snap.payload.get("sources", []), "stale": True})
        return snap.body_bytes, snap.etag

    raw_proj_key = ("raw_cwd", raw_cwd)

    def _memo_raw(val: tuple[bytes, str]) -> tuple[bytes, str]:
        with snap.cwd_lock:
            if len(snap.cwd_cache) < 64 or raw_proj_key in snap.cwd_cache:
                snap.cwd_cache[raw_proj_key] = val
        return val

    nearest = _nearest_openspec_root(raw_cwd)
    if nearest is None:
        if stale:
            return _serialize_json_bytes(
                {"sources": snap.payload.get("sources", []), "sessionSource": None, "stale": True}
            )
        proj_key: Any = "__none__"
        with snap.cwd_lock:
            hit = snap.cwd_cache.get(proj_key)
        if hit is not None:
            return _memo_raw(hit)
        built = _serialize_json_bytes({"sources": snap.payload.get("sources", []), "sessionSource": None})
        with snap.cwd_lock:
            if len(snap.cwd_cache) < 64:
                snap.cwd_cache[proj_key] = built
        return _memo_raw(built)

    norm_nearest = _norm_path_key(nearest)
    matched = snap.sources_by_norm_root.get(norm_nearest)
    if matched is not None:
        if stale:
            return _serialize_json_bytes(
                {"sources": snap.payload.get("sources", []), "sessionSource": matched, "stale": True}
            )
        proj_key = ("reg", norm_nearest)
        with snap.cwd_lock:
            hit = snap.cwd_cache.get(proj_key)
        if hit is not None:
            return _memo_raw(hit)
        built = _serialize_json_bytes({"sources": snap.payload.get("sources", []), "sessionSource": matched})
        with snap.cwd_lock:
            if len(snap.cwd_cache) < 64:
                snap.cwd_cache[proj_key] = built
        return _memo_raw(built)

    unreg_source, unreg_sig = _get_cached_unregistered_session_source(home, nearest)
    if stale:
        return _serialize_json_bytes(
            {"sources": snap.payload.get("sources", []), "sessionSource": unreg_source, "stale": True}
        )
    proj_key = ("unreg", norm_nearest, unreg_sig)
    with snap.cwd_lock:
        hit = snap.cwd_cache.get(proj_key)
    if hit is not None:
        return _memo_raw(hit)
    built = _serialize_json_bytes({"sources": snap.payload.get("sources", []), "sessionSource": unreg_source})
    with snap.cwd_lock:
        if len(snap.cwd_cache) < 64:
            snap.cwd_cache[proj_key] = built
    return _memo_raw(built)


def _build_sources_http_response(
    body_bytes: bytes,
    etag: str,
    if_none_match: Optional[str],
    *,
    is_stale: bool = False,
) -> Response:
    resp_headers: dict[str, str] = {
        "ETag": etag,
        "X-Cache": "stale-revalidating" if is_stale else "hit",
    }
    if is_stale:
        resp_headers["Cache-Control"] = "no-store"
    inm = if_none_match if isinstance(if_none_match, str) else None
    if _etag_matches(inm, etag):
        return Response(status_code=304, headers=resp_headers)
    return Response(
        content=body_bytes,
        status_code=200,
        media_type="application/json",
        headers=resp_headers,
    )


def _try_warm_sources_response(
    home: Path,
    cwd: Optional[str],
    if_none_match: Optional[str],
) -> Optional[Response]:
    curr_db_sig = _stat_file_sig(home / "openspec.db")
    entry = _get_sources_cache_entry(str(home))
    with entry.lock:
        now = time.time()
        now_mono = time.monotonic()
        snap = _ensure_entry_snapshot_locked(entry)
        if (
            entry.state != "FRESH"
            or snap is None
            or (now - entry.ts) > _SOURCES_FRESH_TTL_S
            or snap.db_sig != curr_db_sig
            or (now_mono - entry.last_sig_check_mono) >= _SOURCES_SIG_CHECK_INTERVAL_S
        ):
            return None
    raw_cwd = str(cwd).strip() if cwd is not None else ""
    if not raw_cwd:
        body_bytes, etag = snap.body_bytes, snap.etag
    else:
        with snap.cwd_lock:
            hit = snap.cwd_cache.get(("raw_cwd", raw_cwd))
        if hit is None:
            return None
        body_bytes, etag = hit
    return _build_sources_http_response(body_bytes, etag, if_none_match, is_stale=False)


def _list_sources_sync(
    home: Path,
    cwd: Optional[str],
    if_none_match: Optional[str],
) -> Response:
    snap, cache_status = _resolve_cached_sources_snapshot(
        home,
        cold_soft_budget_s=_SOURCES_COLD_SOFT_BUDGET_S,
    )
    if cache_status == "warming" or snap is None:
        warming_bytes, _ = _serialize_json_bytes({"sources": [], "warming": True})
        return Response(
            content=warming_bytes,
            status_code=200,
            media_type="application/json",
            headers={
                "Cache-Control": "no-store",
                "X-Cache": "warming",
            },
        )
    is_stale = cache_status == "stale"
    body_bytes, etag = _project_sources_response(home, snap, cwd, stale=is_stale)
    return _build_sources_http_response(body_bytes, etag, if_none_match, is_stale=is_stale)


@router.get("/sources")
async def list_sources(
    cwd: Optional[str] = None,
    if_none_match: Optional[str] = Header(default=None, alias="If-None-Match"),
):
    home = _hermes_home()
    warm_resp = _try_warm_sources_response(home, cwd, if_none_match)
    if warm_resp is not None:
        return warm_resp
    return await run_in_threadpool(_list_sources_sync, home, cwd, if_none_match)


@router.post("/sources")
def add_source(body: _SourceCreate):
    if _registry is None:
        raise HTTPException(status_code=503, detail="OpenSpec registry not available")
    raw_path = str(body.path or "").strip()
    if not raw_path:
        raise HTTPException(status_code=400, detail="path is required")
    root, error = _repo_root(raw_path)
    if root is None:
        raise HTTPException(status_code=400, detail=error or "Invalid path")
    try:
        source = _registry.add_source(raw_path, str(body.name or "").strip())
        invalidate_sources_cache(_hermes_home())
    except ValueError:
        raise HTTPException(status_code=409, detail="Source already registered")
    return {"ok": True, "source": _source_payload(source)}


@router.delete("/sources/{source_id}")
def remove_source(source_id: str):
    if _registry is None:
        raise HTTPException(status_code=503, detail="OpenSpec registry not available")
    if not _registry.remove_source(source_id):
        raise HTTPException(status_code=404, detail="Source not found")
    invalidate_sources_cache(_hermes_home())
    return {"ok": True}


@router.put("/sources/{source_id}")
def update_source(source_id: str, body: _SourceCreate):
    if _registry is None:
        raise HTTPException(status_code=503, detail="OpenSpec registry not available")
    raw_path = str(body.path or "").strip()
    if not raw_path:
        raise HTTPException(status_code=400, detail="path is required")
    root, error = _repo_root(raw_path)
    if root is None:
        raise HTTPException(status_code=400, detail=error or "Invalid path")
    try:
        source = _registry.update_source(source_id, path=raw_path, name=str(body.name or "").strip())
        invalidate_sources_cache(_hermes_home())
    except ValueError:
        raise HTTPException(status_code=409, detail="Source already registered")
    if source is None:
        raise HTTPException(status_code=404, detail="Source not found")
    return {"ok": True, "source": _source_payload(source)}


@router.post("/sources/{source_id}/init")
def init_source(source_id: str):
    if _registry is None:
        raise HTTPException(status_code=503, detail="OpenSpec registry not available")
    source = _registry.get_source(source_id)
    if source is None:
        raise HTTPException(status_code=404, detail="Source not found")
    root, error = _repo_root(source["path"])
    if root is None:
        raise HTTPException(status_code=400, detail=error or "Invalid path")
    if (root / "openspec").is_dir():
        return {"ok": True, "message": "Already initialized", "source": _source_payload(source)}
    # Try `openspec init <path> --tools none` first.
    exe = _find_openspec_bin()
    if exe:
        try:
            proc = subprocess.run(
                _cli_resolver.build_openspec_argv(exe, ["init", str(root), "--tools", "none"]),
                capture_output=True, text=True, timeout=30, check=False,
            )
            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout or "").strip()
                raise HTTPException(status_code=500, detail=f"openspec init failed: {detail}")
        except subprocess.TimeoutExpired:
            raise HTTPException(status_code=504, detail="openspec init timed out")
    try:
        _ensure_openspec_layout(root)
        invalidate_sources_cache(_hermes_home())
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Failed to create openspec/ structure: {exc}")
    return {"ok": True, "message": "OpenSpec initialized", "source": _source_payload(source)}


class _SourceDiscover(BaseModel):
    # Wire name is ``register``; the attribute is renamed because ``BaseModel.register`` is taken.
    model_config = ConfigDict(populate_by_name=True)
    do_register: bool = Field(default=False, alias="register")


_GITMODULES_PATH_RE = re.compile(r"^\s*path\s*=\s*(.+?)\s*$", re.MULTILINE)


def _is_container(path: Path) -> bool:
    """A depth-1 grouping directory: neither a git repository nor an OpenSpec repository."""
    return (
        path.is_dir()
        and not path.name.startswith(".")
        and path.name != "openspec"
        and not (path / ".git").exists()
        and not (path / "openspec").is_dir()
    )


def _child_dirs(path: Path) -> list[Path]:
    try:
        return sorted(
            (c for c in path.iterdir() if c.is_dir() and not c.name.startswith(".")),
            key=lambda c: c.name.lower(),
        )
    except OSError:
        return []


def _discover_candidates(root: Path) -> list[Path]:
    """Bounded candidate set: ``.gitmodules`` paths, depth-1 children, depth-2 children of containers."""
    root_resolved = root.resolve()
    raw: list[Path] = []
    try:
        modules = (root / ".gitmodules").read_text(encoding="utf-8", errors="replace")
        raw.extend(root / m.group(1).strip().strip('"') for m in _GITMODULES_PATH_RE.finditer(modules))
    except OSError:
        pass
    for child in _child_dirs(root):
        raw.append(child)
        if _is_container(child):
            raw.extend(_child_dirs(child))

    found: dict[Path, Path] = {}
    for cand in raw:
        try:
            resolved = cand.resolve()
            if resolved == root_resolved or root_resolved not in resolved.parents:
                continue
            if (cand / "openspec").is_dir():
                found.setdefault(resolved, cand)
        except (OSError, RuntimeError, ValueError):
            continue
    return [found[key] for key in sorted(found, key=lambda p: str(p).lower())]


@router.post("/sources/{source_id}/discover")
def discover_sources(source_id: str, body: Optional[_SourceDiscover] = None):
    _source, root = _resolve_source(source_id)
    register = bool(body.do_register) if body is not None else False

    def norm(raw: str) -> Path:
        return Path(raw).expanduser().resolve()

    known = {norm(s["path"]) for s in _registry.list_sources()}
    candidates = []
    registered = []
    for cand in _discover_candidates(root):
        already = cand.resolve() in known
        candidates.append({"path": str(cand), "name": cand.name, "alreadyRegistered": already})
        if register and not already:
            try:
                added = _registry.add_source(path=str(cand), name=cand.name)
            except ValueError:
                continue  # raced with another registration: treat as already registered
            known.add(cand.resolve())
            registered.append({
                "id": added["id"], "token": added["token"], "name": added["name"] or cand.name,
                "path": added["path"],
            })
    if register and registered:
        invalidate_sources_cache(_hermes_home())
    return {"ok": True, "candidates": candidates, "registered": registered}


@router.get("/sources/{source_id}/changes/{change_name}")
def change_detail(source_id: str, change_name: str):
    _source, root = _resolve_source(source_id)
    detail = _change_detail(root, change_name, _crew_linker())
    if detail is None:
        raise HTTPException(status_code=404, detail="Change not found")
    return detail


@router.get("/sources/{source_id}/ideas/{idea_name}")
def idea_detail(source_id: str, idea_name: str):
    _source, root = _resolve_source(source_id)
    detail = _idea_detail(root, idea_name)
    if detail is None:
        raise HTTPException(status_code=404, detail="Idea not found")
    return detail


@router.get("/sources/{source_id}/explorations/{exploration_name}")
def exploration_detail(source_id: str, exploration_name: str, scope: str = "workspace"):
    _source, root = _resolve_source(source_id)
    try:
        detail = _artifacts.load_exploration(root, exploration_name, scope, _change_token)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid exploration name or scope")
    if detail is None:
        raise HTTPException(status_code=404, detail="Exploration not found")
    detail["crewCards"] = _crew_linker().for_exploration(detail["scope"], detail["filename"], detail["token"])
    return detail


@router.get("/sources/{source_id}/spec-browser")
def spec_browser(
    source_id: str,
    before: str = "",
    after: str = "",
    dirty: bool = False,
):
    _source, root = _resolve_source(source_id)
    return _spec_browser(root, before=before, after=after, dirty=dirty)


@router.get("/sources/{source_id}/specs")
def spec_detail(source_id: str, path: str = Query(...)):
    _source, root = _resolve_source(source_id)
    detail = _spec_detail(root, path)
    if detail is None:
        raise HTTPException(status_code=404, detail="Spec not found")
    return detail


def create_router(*, prewarm: bool = True) -> APIRouter:
    r = APIRouter(on_startup=[_maybe_warm_sources_on_mount])
    r.include_router(router)
    if prewarm:
        _maybe_warm_sources_on_mount()
    return r


if "pytest" not in sys.modules and "PYTEST_CURRENT_TEST" not in os.environ:
    _maybe_warm_sources_on_mount()
