"""Contract and TDD tests for Task 1.1: OpenSpec SWR bytes+ETag cache, ?cwd= projection,
immutable archive memoization, and zero-commit SQLite read path.
"""

from __future__ import annotations

import ast
import ctypes
import ctypes.wintypes
import os
import sqlite3
import threading
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import registry
from dashboard import plugin_api


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_ulonglong),
        ("WriteOperationCount", ctypes.c_ulonglong),
        ("OtherOperationCount", ctypes.c_ulonglong),
        ("ReadTransferCount", ctypes.c_ulonglong),
        ("WriteTransferCount", ctypes.c_ulonglong),
        ("OtherTransferCount", ctypes.c_ulonglong),
    ]


_WIN_KERNEL32 = None


def _get_win_kernel32():
    global _WIN_KERNEL32
    if _WIN_KERNEL32 is None:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.GetCurrentProcess.argtypes = []
        k32.GetCurrentProcess.restype = ctypes.wintypes.HANDLE
        k32.GetProcessIoCounters.argtypes = [ctypes.wintypes.HANDLE, ctypes.POINTER(_IO_COUNTERS)]
        k32.GetProcessIoCounters.restype = ctypes.wintypes.BOOL
        _WIN_KERNEL32 = k32
    return _WIN_KERNEL32


def _read_io_counters() -> tuple[int, int]:
    """Return typed Win64-safe (read_ops, read_bytes) for current process on Windows, else (0, 0)."""
    if os.name != "nt":
        return (0, 0)
    k32 = _get_win_kernel32()
    counters = _IO_COUNTERS()
    handle = k32.GetCurrentProcess()
    ok = k32.GetProcessIoCounters(handle, ctypes.byref(counters))
    if not ok:
        raise OSError(ctypes.get_last_error(), "GetProcessIoCounters failed")
    return (int(counters.ReadOperationCount), int(counters.ReadTransferCount))


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture(autouse=True)
def _clean_sources_cache():
    plugin_api.shutdown_sources_cache(wait=True, timeout_s=2.0)
    plugin_api.invalidate_sources_cache()
    yield
    plugin_api.shutdown_sources_cache(wait=True, timeout_s=2.0)
    plugin_api.invalidate_sources_cache()


@pytest.fixture()
def openspec_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    home = tmp_path / "hermes_home"
    home.mkdir(parents=True, exist_ok=True)
    db_file = home / "openspec.db"
    monkeypatch.setattr(registry, "db_path", lambda: db_file)
    monkeypatch.setattr(plugin_api, "_registry", registry)
    monkeypatch.setattr(plugin_api, "_hermes_home", lambda: home)
    monkeypatch.setattr(plugin_api, "_migration_done", True)

    repo = tmp_path / "workspace_root"
    _write(repo / "openspec" / "changes" / "active-one" / "proposal.md", "# Active One\n")
    _write(repo / "openspec" / "changes" / "active-one" / "tasks.md", "- [x] Done\n- [ ] Todo\n")
    _write(
        repo / "openspec" / "changes" / "archive" / "2026-11-01-arch-a" / "proposal.md",
        "# Archived Alpha\n",
    )
    _write(
        repo / "openspec" / "changes" / "archive" / "2026-11-01-arch-a" / "tasks.md",
        "- [x] Step 1\n- [x] Step 2\n",
    )
    _write(
        repo / "openspec" / "changes" / "archive" / "2026-11-01-arch-a" / "explorations" / "exp-a.md",
        "# Exploration Alpha\n",
    )
    _write(
        repo / "openspec" / "changes" / "archive" / "2026-11-02-arch-b" / "proposal.md",
        "# Archived Beta\n",
    )
    _write(
        repo / "openspec" / "changes" / "archive" / "2026-11-02-arch-b" / "tasks.md",
        "- [x] Complete\n",
    )
    _write(repo / "openspec" / "specs" / "core" / "spec.md", "# Core Spec\n")
    _write(repo / "openspec" / "ideas" / "fast-chip.md", "# Fast Chip\n")
    (repo / "subdir" / "nested").mkdir(parents=True, exist_ok=True)

    unreg = repo / "subproject_unreg"
    _write(unreg / "openspec" / "changes" / "sub-change" / "proposal.md", "# Sub Change\n")
    _write(unreg / "openspec" / "changes" / "sub-change" / "tasks.md", "- [ ] Sub task\n")

    plain = tmp_path / "plain_outside"
    plain.mkdir(parents=True, exist_ok=True)

    source = registry.add_source(str(repo), "workspace")
    app = FastAPI()
    app.include_router(plugin_api.router)
    return {
        "home": home,
        "db_file": db_file,
        "repo": repo,
        "unreg": unreg,
        "plain": plain,
        "source": source,
        "client": TestClient(app),
    }


def test_ttl_constants_and_ast_no_deepcopy():
    assert plugin_api._SOURCES_FRESH_TTL_S == 30.0
    assert plugin_api._SOURCES_MAX_STALE_S == 120.0
    assert plugin_api._SOURCES_SWR_SOFT_DEADLINE_S == 0.05

    src = Path(plugin_api.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    deepcopy_calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and (
            (isinstance(node.func, ast.Attribute) and node.func.attr == "deepcopy")
            or (isinstance(node.func, ast.Name) and node.func.id == "deepcopy")
        )
    ]
    assert deepcopy_calls == [], f"copy.deepcopy is banned in plugin_api.py, found: {deepcopy_calls}"


def test_warm_sources_cwd_projects_from_cache_with_zero_rescans_and_etag_304(
    openspec_env, monkeypatch: pytest.MonkeyPatch
):
    client: TestClient = openspec_env["client"]
    repo: Path = openspec_env["repo"]

    # 1. Legacy GET /sources and /sources?cwd= omit sessionSource and emit ETag
    r_base = client.get("/sources")
    assert r_base.status_code == 200
    base_json = r_base.json()
    assert "sources" in base_json and len(base_json["sources"]) == 1
    assert "sessionSource" not in base_json
    base_etag = r_base.headers.get("etag")
    assert base_etag

    r_304 = client.get("/sources", headers={"If-None-Match": base_etag})
    assert r_304.status_code == 304
    assert r_304.content == b""
    assert r_304.headers.get("etag") == base_etag

    r_blank = client.get("/sources?cwd=%20%20")
    assert r_blank.status_code == 200
    assert "sessionSource" not in r_blank.json()

    # 2. First warm ?cwd= projection on registered root (via nested subdirectory)
    nested_cwd = str(repo / "subdir" / "nested")
    scan_calls = []
    crew_calls = []
    sqlite_calls = []

    orig_scan = plugin_api._scan
    orig_crew = plugin_api._crew_linker
    orig_connect = sqlite3.connect

    monkeypatch.setattr(plugin_api, "_scan", lambda *a, **kw: scan_calls.append(1) or orig_scan(*a, **kw))
    monkeypatch.setattr(plugin_api, "_crew_linker", lambda *a, **kw: crew_calls.append(1) or orig_crew(*a, **kw))
    monkeypatch.setattr(
        sqlite3, "connect", lambda *a, **kw: sqlite_calls.append(a[0] if a else "") or orig_connect(*a, **kw)
    )

    r_cwd_1 = client.get("/sources", params={"cwd": nested_cwd})
    assert r_cwd_1.status_code == 200
    cwd_body = r_cwd_1.json()
    assert cwd_body["sessionSource"]["id"] == openspec_env["source"]["id"]
    assert cwd_body["sessionSource"]["valid"] is True
    cwd_etag = r_cwd_1.headers.get("etag")
    assert cwd_etag and cwd_etag != base_etag
    assert scan_calls == []
    assert crew_calls == []
    assert sqlite_calls == []

    # 3. Second warm ?cwd= request: measure GetProcessIoCounters and wall time
    ops_before, bytes_before = _read_io_counters()
    t0 = time.perf_counter()
    r_cwd_2 = client.get("/sources", params={"cwd": nested_cwd})
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    ops_after, bytes_after = _read_io_counters()

    assert r_cwd_2.status_code == 200
    assert r_cwd_2.content == r_cwd_1.content
    assert elapsed_ms < 25.0, f"Warm GET /sources?cwd= took {elapsed_ms:.2f}ms (budget < 25ms)"
    assert (ops_after - ops_before) < 50, f"ReadOps delta {ops_after - ops_before} >= 50"
    assert (bytes_after - bytes_before) < 1024 * 1024, f"ReadBytes delta {bytes_after - bytes_before} >= 1MB"
    assert scan_calls == []
    assert crew_calls == []
    assert sqlite_calls == []

    # 4. ETag / If-None-Match -> 304 Not Modified (exact and W/ weak form)
    r_cwd_304 = client.get("/sources", params={"cwd": nested_cwd}, headers={"If-None-Match": cwd_etag})
    assert r_cwd_304.status_code == 304
    assert r_cwd_304.content == b""
    assert r_cwd_304.headers.get("etag") == cwd_etag

    r_cwd_weak = client.get("/sources", params={"cwd": nested_cwd}, headers={"If-None-Match": f"W/{cwd_etag}"})
    assert r_cwd_weak.status_code == 304

    # 5. Plain non-openspec cwd returns sessionSource: None from cache without scanning
    r_plain = client.get("/sources", params={"cwd": str(openspec_env["plain"])})
    assert r_plain.status_code == 200
    assert r_plain.json()["sessionSource"] is None
    assert scan_calls == []


def test_unregistered_cwd_is_memoized_across_warm_polls(openspec_env, monkeypatch: pytest.MonkeyPatch):
    client: TestClient = openspec_env["client"]
    unreg: Path = openspec_env["unreg"]

    # Prime main sources cache first
    assert client.get("/sources").status_code == 200

    scan_calls = []
    orig_scan = plugin_api._scan
    monkeypatch.setattr(plugin_api, "_scan", lambda *a, **kw: scan_calls.append(a[0]) or orig_scan(*a, **kw))

    r1 = client.get("/sources", params={"cwd": str(unreg)})
    assert r1.status_code == 200
    ss1 = r1.json()["sessionSource"]
    assert ss1["unregistered"] is True
    assert ss1["id"] == f"cwd:{unreg.resolve().as_posix()}"
    assert len(scan_calls) == 1

    # Warm second poll must reuse memoized unregistered payload without rescanning
    r2 = client.get("/sources", params={"cwd": str(unreg)})
    assert r2.status_code == 200
    assert r2.content == r1.content
    assert len(scan_calls) == 1


def test_immutable_archives_are_memoized_across_cache_refreshes(openspec_env, monkeypatch: pytest.MonkeyPatch):
    home: Path = openspec_env["home"]
    repo: Path = openspec_env["repo"]
    arch_a = repo / "openspec" / "changes" / "archive" / "2026-11-01-arch-a"

    # Cold collection populates _ARCHIVE_SUMMARY_CACHE
    first = plugin_api._get_cached_sources_payload(home)
    changes_1 = {c["name"]: c for c in first["sources"][0]["openspec"]["changes"]}
    assert changes_1["2026-11-01-arch-a"]["title"] == "Archived Alpha"
    assert changes_1["2026-11-01-arch-a"]["taskStats"] == {"total": 2, "done": 2}

    # Expire the sources cache entry so the next request performs a full collector refresh
    entry = plugin_api._get_sources_cache_entry(str(home))
    with entry.lock:
        entry.ts -= (plugin_api._SOURCES_MAX_STALE_S + 5.0)

    archived_reads: list[Path] = []
    orig_read_text = Path.read_text

    def spy_read_text(self: Path, *args, **kwargs):
        if "archive" in self.parts:
            archived_reads.append(self)
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", spy_read_text)

    second = plugin_api._get_cached_sources_payload(home)
    changes_2 = {c["name"]: c for c in second["sources"][0]["openspec"]["changes"]}
    assert changes_2["2026-11-01-arch-a"]["title"] == "Archived Alpha"
    assert archived_reads == [], f"Expected 0 reads on unchanged archive files, got: {archived_reads}"

    # Mutating an archived proposal.md changes its (mtime_ns, size) signature and refreshes that archive
    time.sleep(0.01)
    _write(arch_a / "proposal.md", "# Archived Alpha Updated Title\n")
    with entry.lock:
        entry.ts -= (plugin_api._SOURCES_MAX_STALE_S + 5.0)

    third = plugin_api._get_cached_sources_payload(home)
    changes_3 = {c["name"]: c for c in third["sources"][0]["openspec"]["changes"]}
    assert changes_3["2026-11-01-arch-a"]["title"] == "Archived Alpha Updated Title"
    assert any(p.name == "proposal.md" and "2026-11-01-arch-a" in p.parts for p in archived_reads)


def test_ensure_change_sequence_executes_zero_inserts_or_commits_when_unchanged(
    openspec_env, monkeypatch: pytest.MonkeyPatch
):
    sid = openspec_env["source"]["id"]
    first = registry.ensure_change_sequence(sid, ["alpha", "beta"])
    assert first["alpha"]["position"] == 1
    assert first["beta"]["position"] == 2

    real_connect = sqlite3.connect
    executed_sql: list[str] = []
    commits: list[int] = []

    class _ConnProxy:
        def __init__(self, inner: sqlite3.Connection):
            object.__setattr__(self, "_inner", inner)

        def execute(self, sql: str, *args, **kwargs):
            executed_sql.append(sql.strip())
            return self._inner.execute(sql, *args, **kwargs)

        def commit(self):
            commits.append(1)
            return self._inner.commit()

        def close(self):
            return self._inner.close()

        def __enter__(self):
            self._inner.__enter__()
            return self

        def __exit__(self, exc_type, exc, tb):
            return self._inner.__exit__(exc_type, exc, tb)

        def __getattr__(self, name: str):
            return getattr(self._inner, name)

        def __setattr__(self, name: str, value):
            setattr(self._inner, name, value)

    monkeypatch.setattr(registry.sqlite3, "connect", lambda *a, **kw: _ConnProxy(real_connect(*a, **kw)))

    second = registry.ensure_change_sequence(sid, ["alpha", "beta"])
    assert second == first
    assert commits == [], f"Expected 0 commits on unchanged sequence lookup, got {len(commits)}"
    assert not any(sql.upper().startswith("INSERT") for sql in executed_sql), executed_sql
    assert not any(sql.upper().startswith("CREATE") for sql in executed_sql), executed_sql


def test_get_cached_sources_payload_caller_mutation_does_not_corrupt_snapshot(openspec_env):
    home: Path = openspec_env["home"]
    p1 = plugin_api._get_cached_sources_payload(home)
    p1["sources"].clear()

    p2 = plugin_api._get_cached_sources_payload(home)
    assert len(p2["sources"]) == 1


def test_stale_refresh_exception_retains_stale_without_resetting_timestamp(
    openspec_env, monkeypatch: pytest.MonkeyPatch
):
    home: Path = openspec_env["home"]
    first = plugin_api._get_cached_sources_payload(home)
    assert len(first["sources"]) == 1

    entry = plugin_api._get_sources_cache_entry(str(home))
    with entry.lock:
        entry.ts -= (plugin_api._SOURCES_FRESH_TTL_S + 2.0)
        ts_before = entry.ts

    def _boom(*_a, **_kw):
        raise RuntimeError("transient scan failure")

    monkeypatch.setattr(plugin_api, "_source_payload", _boom)
    served = plugin_api._get_cached_sources_payload(home)
    assert len(served["sources"]) == 1

    # Wait briefly for worker finally block to settle
    deadline = time.time() + 2.0
    while time.time() < deadline:
        with entry.lock:
            if entry.in_flight is None:
                break
        time.sleep(0.01)

    with entry.lock:
        assert entry.state == "FRESH"
        assert entry.ts == ts_before


def test_swr_soft_deadline_returns_stale_under_200ms_on_slow_refresh_and_sync_on_fast_refresh(
    openspec_env, monkeypatch: pytest.MonkeyPatch
):
    client: TestClient = openspec_env["client"]
    home: Path = openspec_env["home"]
    repo: Path = openspec_env["repo"]
    proposal = repo / "openspec" / "changes" / "active-one" / "proposal.md"

    # 1. Prime cache
    r0 = client.get("/sources")
    assert r0.status_code == 200
    changes_0 = {c["name"]: c for c in r0.json()["sources"][0]["openspec"]["changes"]}
    assert changes_0["active-one"]["title"] == "Active One"

    # 2. Fast (< 50ms) SWR refresh completes synchronously on expiry
    time.sleep(0.01)
    _write(proposal, "# Active One Fast Sync\n")
    entry = plugin_api._get_sources_cache_entry(str(home))
    with entry.lock:
        entry.ts -= (plugin_api._SOURCES_FRESH_TTL_S + 1.0)

    r_fast = client.get("/sources")
    assert r_fast.status_code == 200
    changes_fast = {c["name"]: c for c in r_fast.json()["sources"][0]["openspec"]["changes"]}
    assert changes_fast["active-one"]["title"] == "Active One Fast Sync"

    # 3. Slow (> 50ms, e.g. 400ms) SWR refresh returns stale_snap in < 200ms (well under 250ms budget)
    time.sleep(0.01)
    _write(proposal, "# Active One Slow Background\n")
    with entry.lock:
        entry.ts -= (plugin_api._SOURCES_FRESH_TTL_S + 1.0)

    orig_source_payload = plugin_api._source_payload

    def _slow_source_payload(*args, **kwargs):
        time.sleep(0.40)
        return orig_source_payload(*args, **kwargs)

    monkeypatch.setattr(plugin_api, "_source_payload", _slow_source_payload)

    t0 = time.perf_counter()
    r_stale = client.get("/sources")
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert r_stale.status_code == 200
    assert elapsed_ms < 200.0, f"SWR soft-deadline waited {elapsed_ms:.2f}ms (must be < 200ms to stay within 250ms budget)"
    changes_stale = {c["name"]: c for c in r_stale.json()["sources"][0]["openspec"]["changes"]}
    assert changes_stale["active-one"]["title"] == "Active One Fast Sync"

    # Once background collector finishes, subsequent GET /sources serves the refreshed snapshot
    deadline = time.time() + 3.0
    while time.time() < deadline:
        with entry.lock:
            if entry.in_flight is None:
                break
        time.sleep(0.01)

    r_fresh = client.get("/sources")
    assert r_fresh.status_code == 200
    changes_fresh = {c["name"]: c for c in r_fresh.json()["sources"][0]["openspec"]["changes"]}
    assert changes_fresh["active-one"]["title"] == "Active One Slow Background"


def test_never_wipe_snapshot_past_max_stale_serves_stale_fast_while_revalidating(
    openspec_env, monkeypatch: pytest.MonkeyPatch
):
    client: TestClient = openspec_env["client"]
    home: Path = openspec_env["home"]
    repo: Path = openspec_env["repo"]
    proposal = repo / "openspec" / "changes" / "active-one" / "proposal.md"

    # 1. Prime cache snapshot
    r0 = client.get("/sources")
    assert r0.status_code == 200
    assert r0.json().get("stale") is None

    # 2. Age entry well past _SOURCES_MAX_STALE_S (120s) and mutate proposal on disk
    time.sleep(0.01)
    _write(proposal, "# Active One Post Max Stale\n")
    entry = plugin_api._get_sources_cache_entry(str(home))
    with entry.lock:
        entry.ts -= (plugin_api._SOURCES_MAX_STALE_S + 60.0)
        snap_before = entry.snapshot
        assert snap_before is not None

    orig_source_payload = plugin_api._source_payload
    refresh_release = threading.Event()
    refresh_started = threading.Event()

    def _slow_source_payload(*args, **kwargs):
        refresh_started.set()
        refresh_release.wait(timeout=3.0)
        return orig_source_payload(*args, **kwargs)

    monkeypatch.setattr(plugin_api, "_source_payload", _slow_source_payload)

    # First poll triggers background refresh (soft_deadline=0.05s) and serves stale snapshot
    t0 = time.perf_counter()
    r_stale_1 = client.get("/sources")
    elapsed_1_ms = (time.perf_counter() - t0) * 1000.0
    assert refresh_started.is_set()
    assert r_stale_1.status_code == 200
    assert elapsed_1_ms < 200.0, f"Expected soft-deadline stale fallback <200ms, got {elapsed_1_ms:.2f}ms"
    body_stale_1 = r_stale_1.json()
    assert body_stale_1.get("stale") is True
    assert "stale" in r_stale_1.headers.get("x-cache", "").lower()
    changes_stale_1 = {c["name"]: c for c in body_stale_1["sources"][0]["openspec"]["changes"]}
    assert changes_stale_1["active-one"]["title"] == "Active One"

    # Snapshot must NEVER have been wiped to None nor mutated in-place with "stale"
    with entry.lock:
        assert entry.snapshot is snap_before
        assert "stale" not in entry.snapshot.payload

    # Follow-up poll (including ?cwd= projection) while background refresh is still running returns immediately (<50ms)
    nested_cwd = str(repo / "subdir" / "nested")
    t1 = time.perf_counter()
    r_stale_2 = client.get("/sources", params={"cwd": nested_cwd})
    elapsed_2_ms = (time.perf_counter() - t1) * 1000.0
    assert r_stale_2.status_code == 200
    assert elapsed_2_ms < 50.0, f"Expected immediate in-flight stale response <50ms, got {elapsed_2_ms:.2f}ms"
    body_stale_2 = r_stale_2.json()
    assert body_stale_2.get("stale") is True
    assert body_stale_2["sessionSource"]["id"] == openspec_env["source"]["id"]
    assert "stale" in r_stale_2.headers.get("x-cache", "").lower()

    # 3. Release background refresh and verify fresh payload replaces stale cleanly
    refresh_release.set()
    deadline = time.time() + 3.0
    while time.time() < deadline:
        with entry.lock:
            if entry.in_flight is None:
                break
        time.sleep(0.01)

    r_fresh = client.get("/sources")
    assert r_fresh.status_code == 200
    body_fresh = r_fresh.json()
    assert "stale" not in body_fresh
    assert r_fresh.headers.get("x-cache") in ("hit", "fresh")
    changes_fresh = {c["name"]: c for c in body_fresh["sources"][0]["openspec"]["changes"]}
    assert changes_fresh["active-one"]["title"] == "Active One Post Max Stale"


def test_cold_boot_exceeding_soft_budget_returns_non_cached_warming_stub_under_250ms(
    openspec_env, monkeypatch: pytest.MonkeyPatch
):
    assert plugin_api._SOURCES_COLD_SOFT_BUDGET_S == 0.15
    client: TestClient = openspec_env["client"]
    home: Path = openspec_env["home"]

    # Ensure true cold state (entry.snapshot is None)
    plugin_api.shutdown_sources_cache(wait=True, timeout_s=2.0)
    plugin_api.invalidate_sources_cache(home)
    entry = plugin_api._get_sources_cache_entry(str(home))
    with entry.lock:
        assert entry.snapshot is None

    orig_source_payload = plugin_api._source_payload
    cold_started = threading.Event()
    cold_release = threading.Event()

    def _slow_cold_payload(*args, **kwargs):
        cold_started.set()
        cold_release.wait(timeout=3.0)
        return orig_source_payload(*args, **kwargs)

    monkeypatch.setattr(plugin_api, "_source_payload", _slow_cold_payload)

    t0 = time.perf_counter()
    r_warm_stub = client.get("/sources")
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert cold_started.is_set()
    assert r_warm_stub.status_code == 200
    assert elapsed_ms < 250.0, f"Cold soft budget breached 250ms: {elapsed_ms:.2f}ms"
    assert r_warm_stub.json() == {"sources": [], "warming": True}
    assert "no-store" in r_warm_stub.headers.get("cache-control", "").lower()
    assert r_warm_stub.headers.get("x-cache") == "warming"
    assert "etag" not in r_warm_stub.headers

    # Empty warming stub must NOT be cached in entry.snapshot while worker runs
    with entry.lock:
        assert entry.snapshot is None
        assert entry.value is None
        assert entry.in_flight is not None

    # Release cold worker; next GET /sources serves real populated snapshot
    cold_release.set()
    deadline = time.time() + 3.0
    while time.time() < deadline:
        with entry.lock:
            if entry.in_flight is None:
                break
        time.sleep(0.01)

    r_populated = client.get("/sources")
    assert r_populated.status_code == 200
    pop_json = r_populated.json()
    assert "warming" not in pop_json
    assert len(pop_json["sources"]) == 1
    assert r_populated.headers.get("etag")


def test_router_mount_starts_background_warmup_on_cold_boot(openspec_env):
    home: Path = openspec_env["home"]

    # 1. ASGI router startup mount warms cache in background with zero HTTP requests
    plugin_api.shutdown_sources_cache(wait=True, timeout_s=2.0)
    plugin_api.invalidate_sources_cache(home)
    entry = plugin_api._get_sources_cache_entry(str(home))
    with entry.lock:
        assert entry.snapshot is None
        assert entry.in_flight is None

    fresh_app = FastAPI()
    fresh_app.include_router(plugin_api.router)
    with TestClient(fresh_app):
        deadline = time.time() + 3.0
        while time.time() < deadline:
            with entry.lock:
                if entry.snapshot is not None:
                    break
            time.sleep(0.01)

    with entry.lock:
        assert entry.snapshot is not None
        assert len(entry.snapshot.payload["sources"]) == 1

    # 2. Direct create_router() / module-mount prewarm also populates cold cache without HTTP traffic
    plugin_api.shutdown_sources_cache(wait=True, timeout_s=2.0)
    plugin_api.invalidate_sources_cache(home)
    entry2 = plugin_api._get_sources_cache_entry(str(home))
    with entry2.lock:
        assert entry2.snapshot is None

    plugin_api.create_router(prewarm=True)
    deadline = time.time() + 3.0
    while time.time() < deadline:
        with entry2.lock:
            if entry2.snapshot is not None:
                break
        time.sleep(0.01)

    with entry2.lock:
        assert entry2.snapshot is not None
        assert len(entry2.snapshot.payload["sources"]) == 1


def test_typed_win64_io_counters_report_nonzero_process_reads(tmp_path: Path):
    if os.name != "nt":
        pytest.skip("Windows GetProcessIoCounters check")
    sample = tmp_path / "io_probe.bin"
    sample.write_bytes(b"x" * 65536)
    _ = sample.read_bytes()
    ops, rb = _read_io_counters()
    assert ops > 0 and rb > 0, f"Expected non-zero Win64 GetProcessIoCounters, got {(ops, rb)}"


def test_warm_polls_skip_sources_tree_signature_within_interval_and_invalidate_immediately(
    openspec_env, monkeypatch: pytest.MonkeyPatch
):
    assert plugin_api._SOURCES_SIG_CHECK_INTERVAL_S == 5.0
    client: TestClient = openspec_env["client"]
    home: Path = openspec_env["home"]
    repo: Path = openspec_env["repo"]
    nested_cwd = str(repo / "subdir" / "nested")

    # Prime both /sources and /sources?cwd= projection
    r0 = client.get("/sources")
    assert r0.status_code == 200
    etag0 = r0.headers["etag"]
    r_cwd0 = client.get("/sources", params={"cwd": nested_cwd})
    assert r_cwd0.status_code == 200
    cwd_etag0 = r_cwd0.headers["etag"]

    sig_calls: list[int] = []
    tp_calls: list[int] = []
    orig_tree_sig = plugin_api._sources_tree_signature
    orig_tp = plugin_api.run_in_threadpool

    async def _spy_tp(func, *args, **kwargs):
        tp_calls.append(1)
        return await orig_tp(func, *args, **kwargs)

    monkeypatch.setattr(plugin_api, "_sources_tree_signature", lambda *a, **kw: sig_calls.append(1) or orig_tree_sig(*a, **kw))
    monkeypatch.setattr(plugin_api, "run_in_threadpool", _spy_tp)

    # Warm polls within _SOURCES_SIG_CHECK_INTERVAL_S: 0 tree-sig walks AND 0 threadpool hops
    assert client.get("/sources").status_code == 200
    assert client.get("/sources", headers={"If-None-Match": etag0}).status_code == 304
    assert client.get("/sources", params={"cwd": nested_cwd}).status_code == 200
    assert client.get("/sources", params={"cwd": nested_cwd}, headers={"If-None-Match": cwd_etag0}).status_code == 304
    assert sig_calls == []
    assert tp_calls == []

    # Elapsed >= _SOURCES_SIG_CHECK_INTERVAL_S re-runs _sources_tree_signature once and refreshes timestamp
    entry = plugin_api._get_sources_cache_entry(str(home))
    with entry.lock:
        entry.last_sig_check_mono -= (plugin_api._SOURCES_SIG_CHECK_INTERVAL_S + 0.5)
    assert client.get("/sources").status_code == 200
    assert len(sig_calls) == 1

    # Immediate mutation invalidation (0s lag inside 5s interval)
    extra_repo = repo.parent / "extra_openspec_repo"
    _write(extra_repo / "openspec" / "changes" / "c1" / "proposal.md", "# Extra\n")
    r_add = client.post("/sources", json={"path": str(extra_repo), "name": "extra"})
    assert r_add.status_code == 200
    r_after_mut = client.get("/sources")
    assert r_after_mut.status_code == 200
    assert len(r_after_mut.json()["sources"]) == 2


def test_stalled_cold_scan_returns_warming_200_when_soft_budget_set_and_504_without_soft_budget(
    openspec_env,
):
    import concurrent.futures
    from fastapi import HTTPException

    client: TestClient = openspec_env["client"]
    home: Path = openspec_env["home"]

    plugin_api.shutdown_sources_cache(wait=True, timeout_s=2.0)
    plugin_api.invalidate_sources_cache(home)
    entry = plugin_api._get_sources_cache_entry(str(home))

    running_fut1: concurrent.futures.Future = concurrent.futures.Future()
    assert running_fut1.set_running_or_notify_cancel()
    running_fut2: concurrent.futures.Future = concurrent.futures.Future()
    assert running_fut2.set_running_or_notify_cancel()

    try:
        # Simulate a cold scan wedged past _SOURCES_COLD_TIMEOUT_S
        with entry.lock:
            entry.state = "COMPUTING_COLD"
            entry.value = None
            entry.snapshot = None
            entry.in_flight = running_fut1
            entry.cold_started_mono = time.monotonic() - (plugin_api._SOURCES_COLD_TIMEOUT_S + 1.0)
            gen_before = entry.gen

        # 1. HTTP GET /sources (cold_soft_budget_s=0.15) MUST return 200 warming instead of 504!
        resp = client.get("/sources")
        assert resp.status_code == 200
        assert resp.json() == {"sources": [], "warming": True}
        assert resp.headers.get("x-cache") == "warming"
        assert "no-store" in resp.headers.get("cache-control", "").lower()
        with entry.lock:
            assert entry.gen == gen_before + 1
            assert entry.state == "EMPTY"
            assert entry.cancel_event.is_set()

        # 2. Callers with cold_soft_budget_s=None still raise 504 on stalled cold timeout
        with entry.lock:
            entry.state = "COMPUTING_COLD"
            entry.in_flight = running_fut2
            entry.cold_started_mono = time.monotonic() - (plugin_api._SOURCES_COLD_TIMEOUT_S + 1.0)
        with pytest.raises(HTTPException) as exc_info:
            plugin_api._resolve_cached_sources_snapshot(home, cold_soft_budget_s=None)
        assert exc_info.value.status_code == 504
    finally:
        running_fut1.set_result(None)
        running_fut2.set_result(None)
