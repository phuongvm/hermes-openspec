"""Tests for OpenSpec dashboard plugin API sources caching, singleflight SWR,
invalidation, no-replacement-while-running worker limits, and shutdown.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

import pytest

from dashboard import plugin_api


@pytest.fixture(autouse=True)
def _reset_cache():
    plugin_api.shutdown_sources_cache(wait=True, timeout_s=2.0)
    plugin_api.invalidate_sources_cache()
    yield
    plugin_api.shutdown_sources_cache(wait=True, timeout_s=2.0)
    plugin_api.invalidate_sources_cache()


def _setup_mock_source(tmp_path: Path) -> tuple[Path, Path]:
    hermes_home = tmp_path / "hermes_home"
    hermes_home.mkdir(parents=True, exist_ok=True)
    (hermes_home / "openspec.db").write_bytes(b"mock openspec db")

    repo_dir = tmp_path / "repo1"
    os_dir = repo_dir / "openspec"
    (os_dir / "changes" / "change-1").mkdir(parents=True, exist_ok=True)
    (os_dir / "changes" / "change-1" / "proposal.md").write_text("# Change 1\n", encoding="utf-8")
    (os_dir / "changes" / "change-1" / "tasks.md").write_text("- [ ] Task 1\n", encoding="utf-8")
    (os_dir / "specs" / "spec-1").mkdir(parents=True, exist_ok=True)
    (os_dir / "specs" / "spec-1" / "spec.md").write_text("# Spec 1\n", encoding="utf-8")
    (os_dir / "ideas").mkdir(parents=True, exist_ok=True)

    return hermes_home, repo_dir


def test_sources_tree_signature_changes_on_filesystem_edit(tmp_path):
    hermes_home, repo_dir = _setup_mock_source(tmp_path)
    registered = [{"id": "r1", "path": str(repo_dir), "name": "repo1"}]

    sig1 = plugin_api._sources_tree_signature(hermes_home, registered)
    time.sleep(0.01)

    # 1. Creating a new change directory updates mtime and signature
    (repo_dir / "openspec" / "changes" / "change-2").mkdir(parents=True, exist_ok=True)
    sig2 = plugin_api._sources_tree_signature(hermes_home, registered)
    assert sig1 != sig2

    # 2. Directly editing nested tasks.md updates mtime/size and signature (W-1)
    time.sleep(0.01)
    (repo_dir / "openspec" / "changes" / "change-1" / "tasks.md").write_text("- [x] Task 1 done\n", encoding="utf-8")
    sig3 = plugin_api._sources_tree_signature(hermes_home, registered)
    assert sig2 != sig3


def test_get_cached_sources_payload_coalesces_concurrent_cold_requests(tmp_path, monkeypatch):
    hermes_home, repo_dir = _setup_mock_source(tmp_path)
    registered = [{"id": "r1", "path": str(repo_dir), "name": "repo1"}]
    monkeypatch.setattr(plugin_api, "_registered_sources", lambda: registered)
    monkeypatch.setattr(plugin_api, "_hermes_home", lambda: hermes_home)

    calls = []
    orig_payload = plugin_api._source_payload

    def _slow_source_payload(*args, **kwargs):
        calls.append(1)
        time.sleep(0.08)
        return orig_payload(*args, **kwargs)

    monkeypatch.setattr(plugin_api, "_source_payload", _slow_source_payload)

    barrier = threading.Barrier(4)
    results: list[Any] = [None] * 4

    def _worker(idx):
        barrier.wait(timeout=5.0)
        results[idx] = plugin_api._get_cached_sources_payload(hermes_home)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)

    assert len(calls) == 1
    assert all(r is not None and "sources" in r for r in results)


def test_stale_while_revalidate_returns_stale_on_slow_refresh(tmp_path, monkeypatch):
    hermes_home, repo_dir = _setup_mock_source(tmp_path)
    registered = [{"id": "r1", "path": str(repo_dir), "name": "repo1"}]
    monkeypatch.setattr(plugin_api, "_registered_sources", lambda: registered)
    monkeypatch.setattr(plugin_api, "_hermes_home", lambda: hermes_home)

    first = plugin_api._get_cached_sources_payload(hermes_home)
    assert len(first["sources"]) == 1

    entry = plugin_api._get_sources_cache_entry(str(hermes_home))
    # Age past fresh TTL
    with entry.lock:
        entry.ts -= (plugin_api._SOURCES_FRESH_TTL_S + 1.0)

    slow_started = threading.Event()

    orig_submit = plugin_api._SOURCES_CACHE_EXECUTOR.submit

    def _gated_submit(fn, *args, **kwargs):
        def _wrapper():
            slow_started.set()
            time.sleep(0.40)
            return fn(*args, **kwargs)

        return orig_submit(_wrapper)

    monkeypatch.setattr(plugin_api._SOURCES_CACHE_EXECUTOR, "submit", _gated_submit)

    t0 = time.perf_counter()
    stale_resp = plugin_api._get_cached_sources_payload(hermes_home)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    # Soft deadline is 0.05s (50ms < 250ms plugin budget); stale response returned in < 200ms
    assert 30.0 <= elapsed_ms < 200.0
    assert len(stale_resp["sources"]) == 1
    assert stale_resp.get("stale") is True

    # Wait for first refresh to settle, then age past MAX_STALE_S: snapshot is NEVER wiped
    deadline = time.time() + 3.0
    while time.time() < deadline:
        with entry.lock:
            if entry.in_flight is None:
                break
        time.sleep(0.01)

    with entry.lock:
        entry.ts -= (plugin_api._SOURCES_MAX_STALE_S + 5.0)
        assert (time.time() - entry.ts) > plugin_api._SOURCES_MAX_STALE_S
        assert entry.snapshot is not None

    t1 = time.perf_counter()
    post_max_stale = plugin_api._get_cached_sources_payload(hermes_home)
    post_elapsed_ms = (time.perf_counter() - t1) * 1000.0
    assert post_elapsed_ms < 200.0
    assert len(post_max_stale["sources"]) == 1
    assert post_max_stale.get("stale") is True


def test_no_replacement_while_running_and_barrier_held_worker(tmp_path, monkeypatch):
    hermes_home, repo_dir = _setup_mock_source(tmp_path)
    registered = [{"id": "r1", "path": str(repo_dir), "name": "repo1"}]
    monkeypatch.setattr(plugin_api, "_registered_sources", lambda: registered)
    monkeypatch.setattr(plugin_api, "_hermes_home", lambda: hermes_home)

    worker_entered = threading.Event()
    worker_release = threading.Event()
    executions = []

    def _barrier_collector(entry, gen, cancel_event, home):
        executions.append(gen)
        try:
            worker_entered.set()
            worker_release.wait(timeout=5.0)
            if cancel_event.is_set():
                return
            with entry.lock:
                if entry.gen == gen:
                    entry.value = {"sources": []}
                    entry.state = "FRESH"
        finally:
            with entry.lock:
                entry.in_flight = None
                entry.cond.notify_all()

    monkeypatch.setattr(plugin_api, "_run_sources_collector", _barrier_collector)

    # 1. Trigger cold scan in background thread
    t = threading.Thread(target=lambda: plugin_api._get_cached_sources_payload(hermes_home))
    t.start()
    assert worker_entered.wait(timeout=5.0)

    entry = plugin_api._get_sources_cache_entry(str(hermes_home))
    with entry.lock:
        assert entry.in_flight is not None
        assert entry.in_flight.running()
        # Verify in_flight.cancel() returns False when already running
        assert entry.in_flight.cancel() is False

    # 2. Call invalidate while worker is running
    plugin_api.invalidate_sources_cache(hermes_home)
    with entry.lock:
        assert entry.cancel_event.is_set()
        # Strict invariant: running worker retains slot until exit
        assert entry.in_flight is not None

    # 3. Attempting another read while running worker is held must NOT launch a second worker
    t2 = threading.Thread(target=lambda: plugin_api._get_cached_sources_payload(hermes_home))
    t2.start()
    time.sleep(0.05)
    assert len(executions) == 1, "Expected max_concurrent_workers_per_key == 1 strictly enforced"

    # 4. Release worker and verify clean exit
    worker_release.set()
    t.join(timeout=6.0)
    t2.join(timeout=6.0)

    with entry.lock:
        assert entry.in_flight is None


def test_shutdown_sources_cache_cancels_pending_and_waits_for_running(tmp_path, monkeypatch):
    hermes_home, repo_dir = _setup_mock_source(tmp_path)
    entry = plugin_api._get_sources_cache_entry(str(hermes_home))

    worker_entered = threading.Event()
    worker_done = threading.Event()

    def _slow_task():
        worker_entered.set()
        time.sleep(0.2)
        worker_done.set()

    fut = plugin_api._get_sources_cache_executor().submit(_slow_task)
    entry.in_flight = fut
    assert worker_entered.wait(timeout=5.0)

    ex = plugin_api._get_sources_cache_executor()
    plugin_api.shutdown_sources_cache(wait=True, timeout_s=3.0)
    assert worker_done.is_set()
    assert entry.in_flight is None
    assert ex._shutdown is True


def test_shutdown_sources_cache_respects_bounded_timeout(tmp_path):
    hermes_home, repo_dir = _setup_mock_source(tmp_path)
    entry = plugin_api._get_sources_cache_entry(str(hermes_home))

    worker_entered = threading.Event()
    worker_release = threading.Event()

    def _stuck_task():
        worker_entered.set()
        worker_release.wait(timeout=5.0)

    fut = plugin_api._get_sources_cache_executor().submit(_stuck_task)
    entry.in_flight = fut
    assert worker_entered.wait(timeout=5.0)

    t0 = time.perf_counter()
    plugin_api.shutdown_sources_cache(wait=True, timeout_s=0.05)
    elapsed = time.perf_counter() - t0

    assert elapsed < 0.20, f"Shutdown hook took {elapsed:.3f}s, exceeding bounded timeout"
    worker_release.set()


def test_invalidation_wired_across_mutation_endpoints(tmp_path, monkeypatch):
    hermes_home, repo_dir = _setup_mock_source(tmp_path)
    monkeypatch.setattr(plugin_api, "_hermes_home", lambda: hermes_home)

    invalidations = []
    monkeypatch.setattr(plugin_api, "invalidate_sources_cache", lambda *a, **kw: invalidations.append(1))

    class MockRegistry:
        def add_source(self, path, name):
            return {"id": "s1", "path": path, "name": name, "token": "tok1"}

        def remove_source(self, source_id):
            return True

        def update_source(self, source_id, path, name):
            return {"id": source_id, "path": path, "name": name, "token": "tok1"}

        def get_source(self, source_id):
            if source_id == "s2":
                return {"id": "s2", "path": str(tmp_path / "uninit_repo"), "name": "uninit"}
            return {"id": source_id, "path": str(repo_dir), "name": "repo1"}

        def list_sources(self):
            return []

        def change_token(self, name):
            return "tok_" + name

    (tmp_path / "uninit_repo").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(plugin_api, "_registry", MockRegistry())

    # 1. add_source
    plugin_api.add_source(plugin_api._SourceCreate(path=str(repo_dir), name="repo1"))
    assert len(invalidations) == 1

    # 2. remove_source
    plugin_api.remove_source("s1")
    assert len(invalidations) == 2

    # 3. update_source
    plugin_api.update_source("s1", plugin_api._SourceCreate(path=str(repo_dir), name="updated"))
    assert len(invalidations) == 3

    # 4. init_source
    plugin_api.init_source("s2")
    assert len(invalidations) == 4
