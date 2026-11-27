"""Backward-compatible 3-rung stdlib re-export shim for canonical `core/artifacts_index.py`.

Resolution order (fails closed with ImportError if all three rungs fail):
1. `HERMES_GOVERNANCE_CORE` environment variable (`<dir>/artifacts_index.py`)
2. Local monorepo `.agents/plugins/hermes-governance/core/artifacts_index.py`
3. Synced sibling `_core/artifacts_index.py`
"""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path
from typing import Any


def _find_canonical_artifacts_index() -> Path:
    env_core = os.environ.get("HERMES_GOVERNANCE_CORE", "").strip()
    if env_core:
        cand = Path(env_core) / "artifacts_index.py"
        if cand.is_file():
            return cand.resolve()
        raise ImportError(f"HERMES_GOVERNANCE_CORE set but missing artifacts_index.py: {cand}")

    here = Path(__file__).resolve()
    for ancestor in (here.parent, *here.parents):
        cand = ancestor / ".agents" / "plugins" / "hermes-governance" / "core" / "artifacts_index.py"
        if cand.is_file():
            return cand.resolve()

    sibling = here.parent / "_core" / "artifacts_index.py"
    if sibling.is_file():
        return sibling.resolve()

    raise ImportError(
        "Unable to locate canonical artifacts_index.py via HERMES_GOVERNANCE_CORE, "
        "local monorepo .agents/plugins/hermes-governance/core/, or sibling _core/."
    )


def _load_canonical() -> Any:
    target = _find_canonical_artifacts_index()
    spec = importlib.util.spec_from_file_location("_hermes_canonical_artifacts_index", target)
    if spec is None or spec.loader is None:
        raise ImportError(f"Unable to build import spec for canonical artifacts_index: {target}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_hermes_canonical_artifacts_index"] = mod
    spec.loader.exec_module(mod)
    return mod


_CANONICAL_MOD = _load_canonical()
_CANONICAL_PATH = Path(_CANONICAL_MOD.__file__).resolve()

for _name in dir(_CANONICAL_MOD):
    if _name.startswith("__") and _name.endswith("__"):
        continue
    globals()[_name] = getattr(_CANONICAL_MOD, _name)
