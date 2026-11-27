"""Tier 0 Stage 1B CLI pre-flight validator for OpenSpec tasks.md Proof commands (stdlib only).

Runs strictly as a Stage 1B CLI (never spawned inside synchronous PreToolUse), grandfathering
all in-flight Phase 2 v1 changes by construction. Governed by HERMES_GOVERNANCE_V2=off|shadow|enforce.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

if __package__:
    from . import shell_guard
else:  # Direct CLI script invocation: python ... core/proof_validator.py --tasks ...
    _here = str(Path(__file__).resolve().parent)
    if _here not in sys.path:
        sys.path.insert(0, _here)
    import shell_guard  # type: ignore[no-redef]

_TASK_RE = re.compile(r"^\s*[-*+]\s*\[\s\]\s+(?P<text>.+?)\s*$")
_DONE_TASK_RE = re.compile(r"^\s*[-*+]\s*\[[xX]\]\s+")
_HEADING_RE = re.compile(r"^\s*#{1,6}\s+")
_PROOF_LINE_RE = re.compile(r"^\s*(?:[-*+]\s+)?\**Proof\**\s*:\s*(?P<cmd>.+?)\s*$", re.IGNORECASE)
_FENCE_OPEN_RE = re.compile(r"^\s*```(?P<lang>[A-Za-z0-9_-]*)\s*$")
_FENCE_CLOSE_RE = re.compile(r"^\s*```\s*$")
_NO_PROOF_RE = re.compile(r"(?<!`)\[no-proof\](?!`)", re.IGNORECASE)
_PLACEHOLDER_RE = re.compile(r"(?:<(?:cmd|command|path|slug|url|host|token)>|\bTBD\b|\bTODO\b|\bFIXME\b)", re.IGNORECASE)
_ADMIN_CONTEXT_RE = re.compile(r"\b(?:root|admin|administrator|privileged)\b", re.IGNORECASE)
_PWSH_CMD_PREFIX_RE = re.compile(r"^(?:pwsh(?:\.exe)?|powershell(?:\.exe)?)\b", re.IGNORECASE)
_POSIX_SHELL_PREFIX_RE = re.compile(r"^(?:bash|sh)(?:\.exe)?\s+-[A-Za-z]*c\s+(?P<body>.+)$", re.IGNORECASE)
_BARE_PYTHON_NAMES = frozenset({"python", "python3", "python.exe", "python3.exe"})

_VALID_MODES = frozenset({"off", "shadow", "enforce"})


def resolve_governance_v2_mode(mode: str | None = None) -> str:
    raw = (mode if mode is not None else os.environ.get("HERMES_GOVERNANCE_V2", "off")).strip().lower()
    return raw if raw in _VALID_MODES else "off"


def _strip_outer_backticks(raw: str) -> str:
    s = raw.strip()
    if len(s) >= 2 and s[0] == "`" and s[-1] == "`":
        return s[1:-1].strip()
    return s


def _extract_pwsh_inner_command(cmd: str) -> str | None:
    """Extract the inner script string if cmd invokes `pwsh -Command '...'`."""
    m = re.search(r"(?:^|\s)-(?:Command|c)\s+(?P<rest>.+)$", cmd, re.IGNORECASE)
    if not m:
        return None
    rest = m.group("rest").strip()
    if len(rest) >= 2 and rest[0] == "'" and rest[-1] == "'":
        return rest[1:-1].replace("''", "'")
    if len(rest) >= 2 and rest[0] == '"' and rest[-1] == '"':
        return rest[1:-1].replace('`"', '"').replace('\\"', '"')
    return rest


def _extract_tasks_with_proofs(text: str) -> list[dict[str, Any]]:
    """Parse unchecked `- [ ]` tasks and associate immediate Proof: lines or indented fenced blocks."""
    lines = text.splitlines()
    tasks: list[dict[str, Any]] = []
    i = 0
    n = len(lines)

    while i < n:
        line = lines[i]
        m_task = _TASK_RE.match(line)
        if not m_task:
            i += 1
            continue

        task_line_no = i + 1
        task_text = m_task.group("text").strip()
        proofs: list[dict[str, Any]] = []
        j = i + 1
        while j < n:
            nxt = lines[j]
            if _TASK_RE.match(nxt) or _DONE_TASK_RE.match(nxt) or _HEADING_RE.match(nxt):
                break
            m_proof = _PROOF_LINE_RE.match(nxt)
            if m_proof:
                cmd = _strip_outer_backticks(m_proof.group("cmd"))
                proofs.append({"line": j + 1, "cmd": cmd, "lang": ""})
                j += 1
                continue
            m_fence = _FENCE_OPEN_RE.match(nxt)
            if m_fence:
                lang = m_fence.group("lang").strip().lower()
                fence_line = j + 1
                body_lines: list[str] = []
                j += 1
                while j < n and not _FENCE_CLOSE_RE.match(lines[j]):
                    body_lines.append(lines[j])
                    j += 1
                if j < n and _FENCE_CLOSE_RE.match(lines[j]):
                    j += 1
                body = "\n".join(body_lines).strip()
                if body:
                    proofs.append({"line": fence_line, "cmd": body, "lang": lang})
                continue
            j += 1

        tasks.append({"line": task_line_no, "text": task_text, "proofs": proofs})
        i = j

    return tasks


def _batch_check_pwsh_syntax(
    snippets: list[dict[str, Any]],
    *,
    timeout_s: float = 5.0,
) -> tuple[bool, list[dict[str, Any]]]:
    """Validate all PowerShell snippets in a single `pwsh` AST parse invocation."""
    if not snippets:
        return True, []
    pwsh_bin = shutil.which("pwsh") or shutil.which("powershell")
    if not pwsh_bin:
        return False, []

    payload_b64 = base64.b64encode(json.dumps(snippets).encode("utf-8")).decode("ascii")
    ps_script = (
        "$raw = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String([Console]::In.ReadToEnd().Trim()));"
        "$items = $raw | ConvertFrom-Json;"
        "$out = @();"
        "foreach ($it in $items) {"
        "  $errs = $null;"
        "  [void][System.Management.Automation.Language.Parser]::ParseInput([string]$it.code, [ref]$null, [ref]$errs);"
        "  if ($errs -and $errs.Count -gt 0) {"
        "    $msg = ($errs | ForEach-Object { $_.Message }) -join '; ';"
        "    $out += @{ id = $it.id; error = $msg };"
        "  }"
        "};"
        "ConvertTo-Json -InputObject @($out) -Compress"
    )
    try:
        proc = subprocess.run(
            [pwsh_bin, "-NoProfile", "-NonInteractive", "-Command", ps_script],
            input=payload_b64,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=timeout_s,
            check=False,
        )
        if proc.returncode != 0:
            return False, []
        parsed = json.loads((proc.stdout or "[]").strip() or "[]")
        if isinstance(parsed, dict):
            parsed = [parsed]
        return True, [p for p in parsed if isinstance(p, dict)]
    except Exception:
        return False, []


def _check_posix_syntax(
    snippets: list[dict[str, Any]],
    *,
    timeout_s: float = 5.0,
) -> tuple[bool, list[dict[str, Any]]]:
    """Validate POSIX shell snippets via batched `bash -n` (single invocation on clean tasks)."""
    if not snippets:
        return True, []
    bash_bin = shutil.which("bash") or shutil.which("sh")
    if not bash_bin:
        return False, []

    batched_script = "\n".join(str(item["code"]) for item in snippets) + "\n"
    try:
        batch_proc = subprocess.run(
            [bash_bin, "-n"],
            input=batched_script,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=timeout_s,
            check=False,
        )
        if batch_proc.returncode == 0:
            return True, []
    except Exception:
        return False, []

    errors: list[dict[str, Any]] = []
    for item in snippets:
        try:
            proc = subprocess.run(
                [bash_bin, "-n"],
                input=str(item["code"]),
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=timeout_s,
                check=False,
            )
            if proc.returncode != 0:
                err_msg = (proc.stderr or proc.stdout or "bash -n syntax error").strip().splitlines()[0]
                errors.append({"id": item["id"], "error": err_msg})
        except Exception:
            return False, errors
    return True, errors


def _has_bare_python_on_windows(cmd: str) -> bool:
    for seg in shell_guard.split_command_segments(cmd):
        tokens = shell_guard._unwrap_leading_prefixes(seg)
        if not tokens:
            continue
        raw_exe = tokens[0].strip().strip("\"'")
        if "/" in raw_exe or "\\" in raw_exe:
            continue
        if raw_exe.lower() in _BARE_PYTHON_NAMES:
            return True
    return False


def _has_sudo_invocation(cmd: str) -> bool:
    for seg in shell_guard.split_command_segments(cmd):
        if not seg:
            continue
        idx = 0
        while idx < len(seg) and shell_guard.ENV_ASSIGN_RE.match(seg[idx]):
            idx += 1
        if idx < len(seg) and shell_guard.normalize_exe_name(seg[idx]) == "sudo":
            return True
    return False


def validate_tasks_proofs(
    tasks_path: Path | str,
    *,
    mode: str | None = None,
    platform: str = sys.platform,
    subprocess_timeout_s: float = 5.0,
) -> dict[str, Any]:
    """Validate unchecked leaf tasks' Proof commands in `tasks.md`."""
    resolved_mode = resolve_governance_v2_mode(mode)
    if resolved_mode == "off":
        return {"ok": True, "mode": "off", "tasks_checked": 0, "findings": []}

    path = Path(tasks_path)
    if not path.is_file():
        finding = {
            "line": 0,
            "task_text": "",
            "code": "TASKS_FILE_NOT_FOUND",
            "severity": "warning" if resolved_mode == "shadow" else "error",
            "message": f"tasks.md not found: {path}",
        }
        return {
            "ok": resolved_mode == "shadow",
            "mode": resolved_mode,
            "tasks_checked": 0,
            "findings": [finding],
        }

    text = path.read_text(encoding="utf-8", errors="replace")
    tasks = _extract_tasks_with_proofs(text)
    findings: list[dict[str, Any]] = []
    pwsh_batch: list[dict[str, Any]] = []
    posix_batch: list[dict[str, Any]] = []
    snippet_meta: dict[str, dict[str, Any]] = {}

    def _add_finding(line: int, task_text: str, code: str, message: str, *, force_warning: bool = False) -> None:
        sev = "warning" if (force_warning or resolved_mode == "shadow") else "error"
        findings.append({
            "line": line,
            "task_text": task_text,
            "code": code,
            "severity": sev,
            "message": message,
        })

    is_windows = platform.lower().startswith("win")
    checked = 0

    for t_idx, task in enumerate(tasks):
        t_text = task["text"]
        t_line = task["line"]
        if _NO_PROOF_RE.search(t_text):
            continue
        checked += 1

        proofs = task["proofs"]
        if not proofs:
            _add_finding(
                t_line,
                t_text,
                "MISSING_PROOF",
                "Unchecked task requires a concrete `Proof:` command or explicit `[no-proof]` tag.",
            )
            continue

        for p_idx, prf in enumerate(proofs):
            cmd = prf["cmd"]
            p_line = prf["line"]
            lang = prf["lang"]

            if _PLACEHOLDER_RE.search(cmd):
                _add_finding(
                    p_line,
                    t_text,
                    "PLACEHOLDER_PROOF",
                    f"Proof command contains placeholder token: {cmd[:80]}",
                )
                continue

            if is_windows and _has_bare_python_on_windows(cmd):
                _add_finding(
                    p_line,
                    t_text,
                    "BARE_PYTHON_WINDOWS",
                    "Bare `python`/`python3` on Windows PATH is unreliable; use explicit venv path (e.g. `O:/workspaces/oss/hermes-agent/.venv/Scripts/python.exe`).",
                )

            if _has_sudo_invocation(cmd) and not _ADMIN_CONTEXT_RE.search(t_text):
                _add_finding(
                    p_line,
                    t_text,
                    "SUDO_NON_INTERACTIVE",
                    "Proof invokes `sudo` without explicit admin/root task context.",
                )

            for leak in shell_guard.find_cli_argv_secret_leaks(cmd):
                _add_finding(
                    p_line,
                    t_text,
                    leak["code"],
                    f"Secret passed via CLI argv ({leak['flag']}={leak['token_preview']}); use stdin/fd/env instead.",
                )

            sid = f"{t_idx}:{p_idx}"
            if lang in ("powershell", "pwsh", "ps1"):
                pwsh_batch.append({"id": sid, "code": cmd})
                snippet_meta[sid] = {"line": p_line, "task_text": t_text}
            elif _PWSH_CMD_PREFIX_RE.match(cmd):
                pwsh_batch.append({"id": f"{sid}:outer", "code": cmd})
                snippet_meta[f"{sid}:outer"] = {"line": p_line, "task_text": t_text}
                inner = _extract_pwsh_inner_command(cmd)
                if inner:
                    pwsh_batch.append({"id": f"{sid}:inner", "code": inner})
                    snippet_meta[f"{sid}:inner"] = {"line": p_line, "task_text": t_text}
            elif lang in ("bash", "sh", "zsh"):
                posix_batch.append({"id": sid, "code": cmd})
                snippet_meta[sid] = {"line": p_line, "task_text": t_text}
            else:
                m_sh = _POSIX_SHELL_PREFIX_RE.match(cmd)
                if m_sh:
                    body = m_sh.group("body").strip()
                    if len(body) >= 2 and body[0] == body[-1] and body[0] in ("'", '"'):
                        body = body[1:-1]
                    posix_batch.append({"id": sid, "code": body})
                    snippet_meta[sid] = {"line": p_line, "task_text": t_text}

    if pwsh_batch:
        pwsh_avail, pwsh_errs = _batch_check_pwsh_syntax(pwsh_batch, timeout_s=subprocess_timeout_s)
        if not pwsh_avail:
            _add_finding(
                0,
                "",
                "SKIP_UNAVAILABLE_SHELL",
                "PowerShell (`pwsh`) unavailable on PATH; skipped PowerShell AST syntax checks.",
                force_warning=True,
            )
        else:
            for err in pwsh_errs:
                meta = snippet_meta.get(str(err.get("id")), {"line": 0, "task_text": ""})
                _add_finding(
                    meta["line"],
                    meta["task_text"],
                    "PWSH_SYNTAX_ERROR",
                    f"PowerShell AST parse error: {err.get('error', 'invalid syntax')}",
                )

    if posix_batch:
        posix_avail, posix_errs = _check_posix_syntax(posix_batch, timeout_s=subprocess_timeout_s)
        if not posix_avail:
            _add_finding(
                0,
                "",
                "SKIP_UNAVAILABLE_SHELL",
                "POSIX shell (`bash`/`sh`) unavailable on PATH; skipped POSIX `-n` syntax checks.",
                force_warning=True,
            )
        else:
            for err in posix_errs:
                meta = snippet_meta.get(str(err.get("id")), {"line": 0, "task_text": ""})
                _add_finding(
                    meta["line"],
                    meta["task_text"],
                    "POSIX_SYNTAX_ERROR",
                    f"POSIX shell syntax error: {err.get('error', 'invalid syntax')}",
                )

    has_errors = any(f["severity"] == "error" for f in findings)
    return {
        "ok": not has_errors,
        "mode": resolved_mode,
        "tasks_checked": checked,
        "findings": findings,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Tier 0 Stage 1B OpenSpec tasks.md Proof validator")
    parser.add_argument("--tasks", required=True, help="Path to OpenSpec tasks.md")
    parser.add_argument("--mode", choices=["off", "shadow", "enforce"], default=None, help="Override HERMES_GOVERNANCE_V2")
    parser.add_argument("--json", dest="as_json", action="store_true", help="Emit structured JSON output")
    args = parser.parse_args(argv)

    result = validate_tasks_proofs(Path(args.tasks), mode=args.mode)
    if args.as_json:
        sys.stdout.write(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    else:
        status = "PASS" if result["ok"] else "FAIL"
        sys.stdout.write(
            f"[{status}] proof_validator mode={result['mode']} tasks_checked={result['tasks_checked']} "
            f"findings={len(result['findings'])}\n"
        )
        for f in result["findings"]:
            sys.stdout.write(f"  L{f['line']} [{f['severity'].upper()}:{f['code']}] {f['message']}\n")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
