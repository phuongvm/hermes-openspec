"""Regression tests for bare-Python HERMES_HOME fallback in registry.py (Task 2.1)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _run_bare_python(code: str, env_overrides: dict[str, str]) -> subprocess.CompletedProcess[str]:
    import os

    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    env["HERMES_GOVERNANCE_AUDIT_DISABLE"] = "1"
    env.update(env_overrides)
    return subprocess.run(
        [sys.executable, "-B", "-E", "-c", code],
        cwd=str(ROOT),
        env=env,
        text=True,
        capture_output=True,
        timeout=15,
        check=False,
    )


def test_registry_imports_and_resolves_hermes_home_without_hermes_constants(tmp_path: Path):
    fake_home = tmp_path / "custom_hermes_home"
    fake_home.mkdir(parents=True)

    code = """
import os, sys
from pathlib import Path
sys.modules["hermes_constants"] = None
sys.path = [p for p in sys.path if "hermes-agent" not in p.replace("\\\\", "/")]
sys.path.insert(0, str(Path.cwd()))

import registry

home = registry._get_hermes_home()
db = registry.db_path()
print(f"HOME={home}")
print(f"DB={db}")
assert home == Path(os.environ["HERMES_HOME"]).expanduser()
assert db == home / "openspec.db"
"""
    proc = _run_bare_python(code, {"HERMES_HOME": str(fake_home)})
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    assert f"DB={fake_home / 'openspec.db'}" in proc.stdout


def test_registry_falls_back_to_default_dot_hermes_when_env_unset_or_blank(tmp_path: Path):
    fake_user_home = tmp_path / "fake_user"
    fake_user_home.mkdir(parents=True)

    code = """
import os, sys
from pathlib import Path
sys.modules["hermes_constants"] = None
sys.path = [p for p in sys.path if "hermes-agent" not in p.replace("\\\\", "/")]
sys.path.insert(0, str(Path.cwd()))
os.environ["HERMES_HOME"] = "   "

import registry

home = registry._get_hermes_home()
assert home == Path.home() / ".hermes", f"unexpected home: {home}"
print("OK_DEFAULT_HOME")
"""
    proc = _run_bare_python(
        code,
        {
            "HERMES_HOME": "",
            "USERPROFILE": str(fake_user_home),
            "HOME": str(fake_user_home),
        },
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    assert "OK_DEFAULT_HOME" in proc.stdout


def test_openspec_context_and_resolve_project_succeed_without_hermes_constants(tmp_path: Path):
    fake_home = tmp_path / "hermes_home"
    fake_home.mkdir(parents=True)
    repo_root = tmp_path / "demo_repo"
    change_dir = repo_root / "openspec" / "changes" / "feat-bare-py"
    (change_dir / "explorations").mkdir(parents=True)
    (change_dir / "reviews").mkdir(parents=True)
    (change_dir / "specs" / "core").mkdir(parents=True)
    (repo_root / "openspec" / "specs" / "core").mkdir(parents=True)
    (change_dir / "proposal.md").write_text("# Bare Python Change\n", encoding="utf-8")
    (change_dir / "tasks.md").write_text("- [ ] 1.1 Verify bare python\n", encoding="utf-8")
    (change_dir / "explorations" / "2026-12-24-exp.md").write_text("# Exp\n", encoding="utf-8")
    (change_dir / "reviews" / "findings-proposal-v1.md").write_text("Verdict: APPROVED\n", encoding="utf-8")
    (repo_root / "openspec" / "specs" / "core" / "spec.md").write_text(
        "# Core Specification\n\n## Purpose\nCore purpose.\n\n## Requirements\n",
        encoding="utf-8",
    )

    code = f"""
import json, sys
from pathlib import Path
sys.modules["hermes_constants"] = None
sys.path = [p for p in sys.path if "hermes-agent" not in p.replace("\\\\", "/")]
sys.path.insert(0, str(Path.cwd()))

import registry
import tools

assert tools._registry_module() is registry
registry.add_source({str(repo_root)!r}, "demo")

ctx = json.loads(tools.openspec_context({{"identifier": "demo"}}))
assert ctx["ok"] is True, ctx
assert Path(ctx["path"]) == Path({str(repo_root)!r})
assert [c["name"] for c in ctx["changes"]] == ["feat-bare-py"]
assert len(ctx["specs"]) == 1
assert len(ctx["explorations"]) == 1
assert len(ctx["reviews"]) == 1

tasks_res = json.loads(tools.openspec_task_list({{"identifier": "demo", "change": "feat-bare-py"}}))
assert tasks_res["ok"] is True, tasks_res
assert tasks_res["counts"]["total"] == 1
print(json.dumps({{"ok": True, "name": ctx["name"]}}))
"""
    proc = _run_bare_python(code, {"HERMES_HOME": str(fake_home)})
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    assert payload == {"ok": True, "name": "demo"}
