"""Unified quote-safe shell lexer, Python AST archive scanner, and Stage 1B argv secret linter (stdlib only)."""

from __future__ import annotations

import ast
import posixpath
import re
from collections.abc import Sequence
from typing import Any

ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
OPENSPEC_BIN_NAMES = {"openspec", "openspec.cmd", "openspec.exe", "openspec.bat", "openspec.ps1"}
OPENSPEC_GLOBAL_VALUE_FLAGS = {"-c", "--workdir", "--schema", "--config"}
NPX_BIN_NAMES = {"npx", "npx.cmd", "npx.exe"}
NPX_VALUE_FLAGS = {"-p", "--package", "-c", "--call"}

PWSH_NAMES = {"pwsh", "pwsh.exe", "powershell", "powershell.exe"}
PWSH_BOOL_FLAGS = {"-noprofile", "-nop", "-noninteractive", "-noni", "-nologo", "-nol", "-sta", "-mta"}
PWSH_VALUE_FLAGS = {"-executionpolicy", "-ep", "-windowstyle", "-w", "-inputformat", "-outputformat"}
CMD_NAMES = {"cmd", "cmd.exe"}
POSIX_SH_NAMES = {"sh", "bash", "zsh", "dash", "sh.exe", "bash.exe"}

PYTHON_EXE_RE = re.compile(r"^(?:python(?:\d+(?:\.\d+)?)?|py)(?:\.exe)?$", re.IGNORECASE)
PYTHON_BOOL_FLAGS = {
    "-B",
    "-E",
    "-s",
    "-S",
    "-u",
    "-O",
    "-OO",
    "-I",
    "-q",
    "-v",
    "-b",
    "-d",
    "-i",
    "-P",
    "-x",
    "-3",
}
PYTHON_COMBINED_SHORT_RE = re.compile(r"^-[BEsSuOIqvbdixP]+$")
PYTHON_COMBINED_C_RE = re.compile(r"^-[BEsSuOIqvbdixP]*c(?P<inline>.*)$")
PYTHON_VALUE_FLAGS = {"-W", "-X", "--check-hash-based-pycs"}
PY_LAUNCHER_VER_RE = re.compile(r"^-\d+(?:\.\d+)?(?:-(?:32|64|arm64))?$", re.IGNORECASE)
PYTHON_EXEC_SINKS = ("run", "Popen", "call", "check_call", "check_output", "system", "popen", "terminal")

_SECRET_ARGV_FLAGS = frozenset({"--passphrase", "--password", "--token", "--secret"})
_SAFE_SECRET_FLAGS = frozenset({"--passphrase-fd", "--password-stdin", "--from-stdin", "--password-file", "--token-file"})
_SAFE_READONLY_CMDS = frozenset({"rg", "grep", "egrep", "fgrep", "ag", "findstr", "pytest"})
_RAW_SECRET_PREFIX_RE = re.compile(
    r"(?<![A-Za-z0-9_-])(?P<prefix>sk-|ghp_|eyJhbGci|hch_|pdl_sdbx_)(?P<rest>[A-Za-z0-9._-]{8,})"
)
_INLINE_ENV_VAR_RE = re.compile(r"^\$(?:\{?[A-Za-z_][A-Za-z0-9_]*\}?|env:[A-Za-z_][A-Za-z0-9_]*)$", re.IGNORECASE)


def normalize_exe_name(token: str) -> str:
    """Return lowercase executable stem stripped of directory and common script extensions."""
    cleaned = str(token or "").strip().strip("\"'").replace("\\", "/").rstrip("/")
    if not cleaned:
        return ""
    base = posixpath.basename(cleaned).lower()
    for ext in (".exe", ".cmd", ".bat", ".ps1", ".sh"):
        if base.endswith(ext):
            base = base[: -len(ext)]
            break
    return base


def _exe_basename(token: str) -> str:
    normalized = str(token or "").strip().strip("\"'").replace("\\", "/").rstrip("/")
    return posixpath.basename(normalized).lower()


def split_command_segments(cmd_line: str) -> list[list[str]]:
    """Lex a shell command line into command segments without corrupting Windows backslashes."""
    segments: list[list[str]] = []
    cur_seg: list[str] = []
    cur_tok: list[str] = []
    in_single = False
    in_double = False
    n = len(cmd_line)
    i = 0

    def _flush_tok() -> None:
        if cur_tok:
            cur_seg.append("".join(cur_tok))
            cur_tok.clear()

    def _flush_seg() -> None:
        _flush_tok()
        if cur_seg:
            segments.append(list(cur_seg))
            cur_seg.clear()

    while i < n:
        ch = cmd_line[i]
        if in_single:
            if ch == "'":
                if i + 1 < n and cmd_line[i + 1] == "'":
                    cur_tok.append("'")
                    i += 2
                    continue
                in_single = False
                i += 1
                continue
            cur_tok.append(ch)
            i += 1
            continue

        if in_double:
            if ch in ("\\", "`") and i + 1 < n and cmd_line[i + 1] == '"':
                cur_tok.append('"')
                i += 2
                continue
            if ch == '"':
                in_double = False
                i += 1
                continue
            cur_tok.append(ch)
            i += 1
            continue

        if ch == "'":
            in_single = True
            i += 1
            continue
        if ch == '"':
            in_double = True
            i += 1
            continue
        if ch == "$" and i + 1 < n and cmd_line[i + 1] == "(":
            _flush_seg()
            i += 2
            continue
        if ch in (";", "\n", "\r", "(", ")"):
            _flush_seg()
            i += 1
            continue
        if ch == "&":
            if i + 1 < n and cmd_line[i + 1] == "&":
                _flush_seg()
                i += 2
                continue
            if not cur_seg and not cur_tok:
                i += 1
                continue
        if ch == "|":
            _flush_seg()
            if i + 1 < n and cmd_line[i + 1] == "|":
                i += 2
            else:
                i += 1
            continue
        if ch.isspace():
            _flush_tok()
            i += 1
            continue

        cur_tok.append(ch)
        i += 1

    _flush_seg()
    return segments


def _split_segments_with_quotes(cmd_line: str) -> list[list[tuple[str, str]]]:
    """Lex command into segments of (token_value, quote_kind: 'none'|'single'|'double')."""
    segments: list[list[tuple[str, str]]] = []
    cur_seg: list[tuple[str, str]] = []
    cur_tok: list[str] = []
    tok_quote = "none"
    in_single = False
    in_double = False
    n = len(cmd_line)
    i = 0

    def _flush_tok() -> None:
        nonlocal tok_quote
        if cur_tok:
            cur_seg.append(("".join(cur_tok), tok_quote))
            cur_tok.clear()
        tok_quote = "none"

    def _flush_seg() -> None:
        _flush_tok()
        if cur_seg:
            segments.append(list(cur_seg))
            cur_seg.clear()

    while i < n:
        ch = cmd_line[i]
        if in_single:
            if ch == "'":
                if i + 1 < n and cmd_line[i + 1] == "'":
                    cur_tok.append("'")
                    i += 2
                    continue
                in_single = False
                i += 1
                continue
            cur_tok.append(ch)
            i += 1
            continue

        if in_double:
            if ch in ("\\", "`") and i + 1 < n and cmd_line[i + 1] == '"':
                cur_tok.append('"')
                i += 2
                continue
            if ch == '"':
                in_double = False
                i += 1
                continue
            cur_tok.append(ch)
            i += 1
            continue

        if ch == "'":
            if not cur_tok:
                tok_quote = "single"
            in_single = True
            i += 1
            continue
        if ch == '"':
            if not cur_tok:
                tok_quote = "double"
            in_double = True
            i += 1
            continue
        if ch in (";", "\n", "\r"):
            _flush_seg()
            i += 1
            continue
        if ch == "&" and i + 1 < n and cmd_line[i + 1] == "&":
            _flush_seg()
            i += 2
            continue
        if ch == "|":
            _flush_seg()
            i += 2 if (i + 1 < n and cmd_line[i + 1] == "|") else 1
            continue
        if ch.isspace():
            _flush_tok()
            i += 1
            continue

        cur_tok.append(ch)
        i += 1

    _flush_seg()
    return segments


def _extract_unquoted_subshells(cmd_line: str) -> list[str]:
    """Extract `$(...)` and POSIX backtick `` `...` `` subshells outside single-quoted strings."""
    found: list[str] = []
    in_single = False
    in_double = False
    n = len(cmd_line)
    i = 0

    while i < n:
        ch = cmd_line[i]
        if in_single:
            if ch == "'":
                if i + 1 < n and cmd_line[i + 1] == "'":
                    i += 2
                    continue
                in_single = False
            i += 1
            continue

        if in_double:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                in_double = False
                i += 1
                continue
        else:
            if ch == "'":
                in_single = True
                i += 1
                continue
            if ch == '"':
                in_double = True
                i += 1
                continue
            if ch == "\\" and i + 1 < n:
                i += 2
                continue

        if ch == "$" and i + 1 < n and cmd_line[i + 1] == "(":
            depth = 1
            j = i + 2
            while j < n and depth > 0:
                if cmd_line[j] == "(":
                    depth += 1
                elif cmd_line[j] == ")":
                    depth -= 1
                j += 1
            if depth == 0:
                inner = cmd_line[i + 2 : j - 1].strip()
                if inner:
                    found.append(inner)
                i = j
                continue

        if ch == "`":
            # In PowerShell, backtick before a single quote/double quote/n/r/t is an escape, not POSIX subshell.
            j = i + 1
            while j < n:
                if cmd_line[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if cmd_line[j] == "`":
                    break
                j += 1
            if j < n and cmd_line[j] == "`":
                inner = cmd_line[i + 1 : j].strip()
                if inner:
                    found.append(inner)
                i = j + 1
                continue

        i += 1

    return found


def _unwrap_leading_prefixes(tokens: Sequence[str]) -> list[str]:
    idx = 0
    total = len(tokens)
    while idx < total:
        tok = tokens[idx]
        low_base = _exe_basename(tok)
        if tok in ("&", ".") or low_base in ("env", "nohup", "sudo", "command", "builtin", "time"):
            idx += 1
            continue
        if tok.startswith("&") and len(tok) > 1:
            rest = list(tokens[idx:])
            rest[0] = tok[1:]
            return _unwrap_leading_prefixes(rest)
        if ENV_ASSIGN_RE.match(tok):
            idx += 1
            continue
        break
    return list(tokens[idx:])


def inspect_openspec_subcommand(args_after_exe: Sequence[str]) -> str | None:
    """Return `'openspec archive'` / `'openspec bulk-archive'` if tokens invoke archive, else None."""
    idx = 0
    total = len(args_after_exe)
    while idx < total:
        tok = str(args_after_exe[idx] or "").strip().strip("\"'")
        if not tok:
            idx += 1
            continue
        low = tok.lower()
        if low in OPENSPEC_GLOBAL_VALUE_FLAGS:
            idx += 2
            continue
        if any(low.startswith(f"{flag}=") for flag in ("--workdir", "--schema", "--config")):
            idx += 1
            continue
        if low.startswith("-"):
            idx += 1
            continue
        if low in ("archive", "bulk-archive"):
            return f"openspec {low}"
        return None
    return None


def _inspect_npx_openspec(tokens: Sequence[str]) -> str | None:
    idx = 1
    total = len(tokens)
    while idx < total:
        tok = tokens[idx]
        low = tok.lower()
        if low in NPX_VALUE_FLAGS:
            idx += 2
            continue
        if low.startswith("-"):
            idx += 1
            continue
        if _exe_basename(tok) in OPENSPEC_BIN_NAMES or low == "@fission-ai/openspec":
            return inspect_openspec_subcommand(tokens[idx + 1 :])
        return None
    return None


def _extract_pwsh_subcommand(tokens: Sequence[str]) -> str | None:
    idx = 1
    total = len(tokens)
    while idx < total:
        low = tokens[idx].lower()
        if low in ("-file", "-f"):
            return None
        if low in ("-command", "-c"):
            return " ".join(tokens[idx + 1 :]) if idx + 1 < total else None
        if low in PWSH_BOOL_FLAGS:
            idx += 1
            continue
        if low in PWSH_VALUE_FLAGS:
            idx += 2
            continue
        if not low.startswith("-"):
            return " ".join(tokens[idx:])
        idx += 1
    return None


def _extract_cmd_subcommand(tokens: Sequence[str]) -> str | None:
    for idx in range(1, len(tokens)):
        low = tokens[idx].lower()
        if low in ("/c", "/k") and idx + 1 < len(tokens):
            return " ".join(tokens[idx + 1 :])
    return None


def _extract_posix_sh_subcommand(tokens: Sequence[str]) -> str | None:
    for idx in range(1, len(tokens)):
        tok = tokens[idx]
        if tok == "-c" or (tok.startswith("-") and not tok.startswith("--") and tok.endswith("c")):
            if idx + 1 < len(tokens):
                return tokens[idx + 1]
    return None


def _extract_python_inline_code(tokens: Sequence[str]) -> str | None:
    idx = 1
    total = len(tokens)
    while idx < total:
        tok = tokens[idx]
        if tok == "-c":
            return tokens[idx + 1] if idx + 1 < total else None
        m_comb_c = PYTHON_COMBINED_C_RE.match(tok)
        if m_comb_c:
            inline = m_comb_c.group("inline")
            if inline:
                return inline
            return tokens[idx + 1] if idx + 1 < total else None
        if tok in PYTHON_BOOL_FLAGS or PYTHON_COMBINED_SHORT_RE.match(tok) or PY_LAUNCHER_VER_RE.match(tok):
            idx += 1
            continue
        if tok in PYTHON_VALUE_FLAGS:
            idx += 2
            continue
        if (
            (tok.startswith("-W") and len(tok) > 2)
            or (tok.startswith("-X") and len(tok) > 2)
            or tok.startswith("--check-hash-based-pycs=")
        ):
            idx += 1
            continue
        if tok == "-m":
            return None
        if not tok.startswith("-"):
            return None
        idx += 1
    return None


def _ast_node_strings(node: ast.AST) -> list[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, ast.JoinedStr):
        parts: list[str] = []
        for val in node.values:
            if isinstance(val, ast.Constant) and isinstance(val.value, str):
                parts.append(val.value)
            else:
                parts.append("placeholder")
        return ["".join(parts)]
    if isinstance(node, (ast.List, ast.Tuple)):
        out: list[str] = []
        for elt in node.elts:
            out.extend(_ast_node_strings(elt))
        return out
    return []


def inspect_python_code_for_openspec_archive(code: str, _depth: int = 0) -> str | None:
    """Inspect inline Python / `execute_code` payloads for `openspec archive` / `bulk-archive` calls."""
    raw = str(code or "").strip()
    if not raw or _depth > 6:
        return None
    try:
        tree = ast.parse(raw)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func_name = ""
            if isinstance(node.func, ast.Name):
                func_name = node.func.id
            elif isinstance(node.func, ast.Attribute):
                base = node.func.value.id if isinstance(node.func.value, ast.Name) else ""
                func_name = f"{base}.{node.func.attr}" if base else node.func.attr

            all_args = list(node.args) + [kw.value for kw in node.keywords if kw.value is not None]

            if func_name == "openspec_cli" or func_name.endswith(".openspec_cli"):
                for arg_node in all_args:
                    if isinstance(arg_node, ast.Dict):
                        for k, v in zip(arg_node.keys, arg_node.values):
                            if isinstance(k, ast.Constant) and k.value in ("command", "args"):
                                strs = _ast_node_strings(v)
                                if len(strs) == 1:
                                    segs = split_command_segments(strs[0])
                                    toks = segs[0] if segs else []
                                    if toks and normalize_exe_name(toks[0]) == "openspec":
                                        toks = toks[1:]
                                    hit = inspect_openspec_subcommand(toks)
                                    if hit:
                                        return hit
                                elif len(strs) > 1:
                                    toks = list(strs)
                                    if toks and normalize_exe_name(toks[0]) == "openspec":
                                        toks = toks[1:]
                                    hit = inspect_openspec_subcommand(toks)
                                    if hit:
                                        return hit
                    else:
                        for s in _ast_node_strings(arg_node):
                            segs = split_command_segments(s)
                            toks = segs[0] if segs else []
                            if toks and normalize_exe_name(toks[0]) == "openspec":
                                toks = toks[1:]
                            hit = inspect_openspec_subcommand(toks)
                            if hit:
                                return hit

            if not any(func_name == sink or func_name.endswith("." + sink) for sink in PYTHON_EXEC_SINKS):
                continue

            for arg_node in all_args:
                if isinstance(arg_node, (ast.List, ast.Tuple)):
                    arg_tokens = _unwrap_leading_prefixes(_ast_node_strings(arg_node))
                    if arg_tokens and _exe_basename(arg_tokens[0]) in OPENSPEC_BIN_NAMES:
                        hit = inspect_openspec_subcommand(arg_tokens[1:])
                        if hit:
                            return hit
                else:
                    for s in _ast_node_strings(arg_node):
                        hit = find_denied_openspec_archive(s, _depth + 1)
                        if hit:
                            return hit
    except SyntaxError:
        if re.search(
            r"(?:subprocess\.\w+|os\.(?:system|popen))\s*\([^)]*openspec(?:\.exe|\.cmd)?['\"\s,]+(?:bulk-)?archive\b",
            raw,
            re.IGNORECASE | re.DOTALL,
        ):
            return "openspec archive"
    return None


def find_denied_openspec_archive(cmd_line: str, _depth: int = 0) -> str | None:
    """Detect direct, chained, subshell, backtick (quote-aware), or inline-Python `openspec archive` calls."""
    if not cmd_line or _depth > 6:
        return None

    for inner_expr in _extract_unquoted_subshells(cmd_line):
        hit = find_denied_openspec_archive(inner_expr, _depth + 1)
        if hit:
            return hit

    for raw_seg in split_command_segments(cmd_line):
        tokens = _unwrap_leading_prefixes(raw_seg)
        if not tokens:
            continue

        exe = _exe_basename(tokens[0])
        if exe in OPENSPEC_BIN_NAMES:
            hit = inspect_openspec_subcommand(tokens[1:])
            if hit:
                return hit
            continue

        if exe in NPX_BIN_NAMES:
            hit = _inspect_npx_openspec(tokens)
            if hit:
                return hit
            continue

        if PYTHON_EXE_RE.match(exe):
            py_code = _extract_python_inline_code(tokens)
            if py_code:
                hit = inspect_python_code_for_openspec_archive(py_code, _depth + 1)
                if hit:
                    return hit
            continue

        sub_cmd: str | None = None
        if exe in PWSH_NAMES:
            sub_cmd = _extract_pwsh_subcommand(tokens)
        elif exe in CMD_NAMES:
            sub_cmd = _extract_cmd_subcommand(tokens)
        elif exe in POSIX_SH_NAMES:
            sub_cmd = _extract_posix_sh_subcommand(tokens)

        if sub_cmd:
            hit = find_denied_openspec_archive(sub_cmd, _depth + 1)
            if hit:
                return hit

    return None


def _preview_token(raw: str) -> str:
    if len(raw) <= 8:
        return raw[:3] + "***"
    return raw[:6] + "***"


def find_cli_argv_secret_leaks(cmd_line: str) -> list[dict[str, Any]]:
    """Static Stage 1B `tasks.md` proof linter catching secrets passed on CLI `argv`.

    NOT wired into runtime `run_command` (Vaultwarden owns runtime secret blocking).
    Allows safe flags (`--passphrase-fd`, `--password-stdin`, `--from-stdin`), single-quoted
    `'$VAR'` references, and read-only search/commit invocations (`rg`, `grep`, `git commit -m`).
    """
    text = str(cmd_line or "").strip()
    if not text:
        return []

    leaks: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    def _add(flag: str, code: str, preview: str) -> None:
        key = (flag, code)
        if key not in seen:
            seen.add(key)
            leaks.append({"flag": flag, "code": code, "token_preview": preview})

    for seg in _split_segments_with_quotes(text):
        if not seg:
            continue
        # Skip leading env assignments / prefix wrappers to determine command verb
        idx = 0
        while idx < len(seg) and (
            ENV_ASSIGN_RE.match(seg[idx][0])
            or normalize_exe_name(seg[idx][0]) in ("env", "nohup", "sudo", "command", "builtin", "time")
        ):
            idx += 1
        if idx >= len(seg):
            continue

        cmd_stem = normalize_exe_name(seg[idx][0])
        # Skip benign commit messages / grep / pytest filter expressions for flag checks
        is_git_commit = cmd_stem == "git" and idx + 1 < len(seg) and seg[idx + 1][0].lower() == "commit"
        is_readonly_search = cmd_stem in _SAFE_READONLY_CMDS

        j = idx + 1
        while j < len(seg):
            tok, qkind = seg[j]
            low = tok.lower()

            # Check raw literal secret prefixes regardless of flag unless inside search/test-k
            if not is_readonly_search:
                m_raw = _RAW_SECRET_PREFIX_RE.search(tok)
                if m_raw:
                    _add("raw_literal", "RAW_SECRET_LITERAL", _preview_token(m_raw.group(0)))

            if is_git_commit or is_readonly_search:
                j += 1
                continue

            if "=" in tok:
                flag_part, _, val_part = tok.partition("=")
                f_low = flag_part.lower()
                if f_low in _SAFE_SECRET_FLAGS:
                    j += 1
                    continue
                if f_low in _SECRET_ARGV_FLAGS and val_part:
                    if qkind == "single" and _INLINE_ENV_VAR_RE.match(val_part):
                        j += 1
                        continue
                    _add(f_low, "CLI_ARGV_SECRET_FLAG", _preview_token(val_part))
                    j += 1
                    continue

            if low in _SAFE_SECRET_FLAGS:
                j += 2
                continue

            if low in _SECRET_ARGV_FLAGS and j + 1 < len(seg):
                val_tok, val_q = seg[j + 1]
                if val_q == "single" and _INLINE_ENV_VAR_RE.match(val_tok):
                    j += 2
                    continue
                if val_tok and not val_tok.startswith("-"):
                    _add(low, "CLI_ARGV_SECRET_FLAG", _preview_token(val_tok))
                j += 2
                continue

            j += 1

    return leaks
