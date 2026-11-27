"""Canonical stdlib-only governance core shared by Antigravity App and Hermes Agent."""

from __future__ import annotations

from typing import Literal, TypedDict

CORE_CONTRACT_VERSION = "2.0.0"


class GateDecision(TypedDict):
    decision: Literal["allow", "deny"]
    gate_id: str
    reason_code: str
    reason: str
    denied_cmd: str | None


class ProofFinding(TypedDict):
    line: int
    task_text: str
    code: str
    severity: Literal["error", "warning"]
    message: str


class SecretLeak(TypedDict):
    flag: str
    code: str
    token_preview: str


from . import artifacts_index, audit_log, gate_policy, proof_validator, shell_guard
from .audit_log import ALLOWED_AUDIT_KEYS, emit_audit_event, resolve_hermes_home

__all__ = [
    "ALLOWED_AUDIT_KEYS",
    "CORE_CONTRACT_VERSION",
    "GateDecision",
    "ProofFinding",
    "SecretLeak",
    "artifacts_index",
    "audit_log",
    "emit_audit_event",
    "gate_policy",
    "proof_validator",
    "resolve_hermes_home",
    "shell_guard",
]
