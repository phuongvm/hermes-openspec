"""tools.py must use normal imports (no path-based loader) for sibling modules."""
from __future__ import annotations

import ast
import importlib
import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_ALLOWED_SPEC_LOADER_FUNC = "_load_governance_core"


def _find_tools_import_seam_violations(source: str) -> list[str]:
    tree = ast.parse(source, filename="tools.py")
    violations: list[str] = []

    def _walk(node: ast.AST, func_stack: tuple[str, ...]) -> None:
        next_stack = func_stack
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name == "_load_sibling":
                violations.append(f"line {node.lineno}: forbidden _load_sibling function definition")
            next_stack = (*func_stack, node.name)
        elif isinstance(node, ast.Name):
            if node.id == "_load_sibling":
                violations.append(f"line {node.lineno}: forbidden _load_sibling reference")
            elif node.id == "spec_from_file_location" and (
                not func_stack or func_stack[0] != _ALLOWED_SPEC_LOADER_FUNC
            ):
                violations.append(
                    f"line {node.lineno}: spec_from_file_location outside {_ALLOWED_SPEC_LOADER_FUNC}()"
                )
        elif isinstance(node, ast.Attribute):
            if node.attr == "_load_sibling":
                violations.append(f"line {node.lineno}: forbidden _load_sibling attribute")
            elif node.attr == "spec_from_file_location" and (
                not func_stack or func_stack[0] != _ALLOWED_SPEC_LOADER_FUNC
            ):
                violations.append(
                    f"line {node.lineno}: spec_from_file_location outside {_ALLOWED_SPEC_LOADER_FUNC}()"
                )
        elif isinstance(node, ast.alias):
            for ident in (node.name, node.asname or ""):
                if "_load_sibling" in ident.split("."):
                    violations.append("forbidden _load_sibling import alias")
                if "spec_from_file_location" in ident.split(".") and (
                    not func_stack or func_stack[0] != _ALLOWED_SPEC_LOADER_FUNC
                ):
                    violations.append(
                        f"spec_from_file_location import outside {_ALLOWED_SPEC_LOADER_FUNC}()"
                    )

        for child in ast.iter_child_nodes(node):
            _walk(child, next_stack)

    _walk(tree, ())
    return violations


def test_tools_has_no_path_based_loader():
    text = (ROOT / "tools.py").read_text(encoding="utf-8")
    assert _find_tools_import_seam_violations(text) == []


def test_tools_seam_checker_rejects_sibling_loader_or_outside_spec_from_file_location():
    base = (ROOT / "tools.py").read_text(encoding="utf-8")
    assert _find_tools_import_seam_violations(
        base + "\n_x = importlib.util.spec_from_file_location('cli_resolver', 'cli_resolver.py')\n"
    )
    assert _find_tools_import_seam_violations(
        base
        + "\ndef _other_loader():\n"
        + "    return importlib.util.spec_from_file_location('registry', 'registry.py')\n"
    )
    assert _find_tools_import_seam_violations(
        base + "\ndef _load_sibling(name):\n    return name\n"
    )


def test_dashboard_plugin_api_retains_path_loader():
    text = (ROOT / "dashboard" / "plugin_api.py").read_text(encoding="utf-8")
    assert "spec_from_file_location" in text


def test_top_level_import_shares_module_identity():
    import tools

    assert tools._cli_resolver is importlib.import_module("cli_resolver")
    assert tools._artifacts_index is importlib.import_module("artifacts_index")
    assert sys.modules["cli_resolver"] is tools._cli_resolver
    assert tools._registry_module() is importlib.import_module("registry")


def test_package_import_shares_module_identity():
    pkg_name = "openspec_pkg_seam_probe"
    spec = importlib.util.spec_from_file_location(
        pkg_name, ROOT / "__init__.py", submodule_search_locations=[str(ROOT)]
    )
    pkg = importlib.util.module_from_spec(spec)
    sys.modules[pkg_name] = pkg
    try:
        spec.loader.exec_module(pkg)
        tools_mod = importlib.import_module(f"{pkg_name}.tools")
        assert tools_mod._cli_resolver is importlib.import_module(f"{pkg_name}.cli_resolver")
        assert tools_mod._artifacts_index is importlib.import_module(f"{pkg_name}.artifacts_index")
        assert tools_mod._registry_module() is importlib.import_module(f"{pkg_name}.registry")
    finally:
        for name in [n for n in sys.modules if n == pkg_name or n.startswith(pkg_name + ".")]:
            del sys.modules[name]
