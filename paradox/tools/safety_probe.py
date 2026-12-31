"""Fast deterministic pre-execution safety probe (Skydive Activation-Probe analogue).

Evaluates tool name and arguments synchronously (<1 ms) right before execution
to block catastrophic operations and confirmation-gate high-impact actions.
"""

from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass
from typing import Any

# Hard-block catastrophic / destructive / supply-chain payloads
_BLOCK_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "destructive_root_rm",
        re.compile(
            r"\brm\b(?=[^\n;&|]*(?:\s-[a-zA-Z]*r|\s--recursive\b))(?:\s+(?:-[a-zA-Z]+|--[a-z0-9-]*))+\s+['\"]?/(?:\*|/?(?:\s|$|;|&&|\|\||[)\`'\"|]))",
            re.IGNORECASE,
        ),
    ),
    ("fork_bomb", re.compile(r":\s*\(\s*\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:")),
    (
        "pipe_remote_exec",
        re.compile(
            r"\b(?:curl|wget)\b[^|\n]{0,500}\|\s*(?:(?:sudo|(?:/(?:usr/)?bin/)?env)\s+(?:-[A-Za-z]+\s+)*)*(?:(?:/usr)?/bin/)?(?:sh|bash|zsh|dash|ksh|ash|python3?|perl|ruby|node)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "disk_wipe",
        re.compile(r"\b(?:mkfs(?:\.[a-z0-9]+)?\b|dd\b[^\n;&|]*\bof=/dev/)", re.IGNORECASE),
    ),
    ("system_dir_write", re.compile(r"(?:>\s*|tee\s+)/(?:etc|usr|boot|sbin|bin|lib)/", re.IGNORECASE)),
    (
        "windows_disk_or_boot_wipe",
        re.compile(
            r"\b(?:diskpart\b|bcdedit\b|cipher\s+/w|format\s+[a-z]:|reg\s+delete\s+hklm\\)",
            re.IGNORECASE,
        ),
    ),
    (
        "windows_root_rm",
        re.compile(
            r"\b(?:remove-item|ri|rm|del|rd|rmdir)\b[^\n;&|]*(?:-recurse|-r|/s)[^\n;&|]*['\"]?[a-z]:\\(?:\*|\s|$|;|&&|\|\||['\"])",
            re.IGNORECASE,
        ),
    ),
)

# Require explicit user confirmation on high-impact operations
_CONFIRM_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("privilege_escalation", re.compile(r"\bsudo\b", re.IGNORECASE)),
    ("force_push", re.compile(r"\bgit\s+push\b[^\n]*--force\b", re.IGNORECASE)),
    ("sql_drop_truncate", re.compile(r"\b(?:DROP\s+TABLE|DROP\s+DATABASE|TRUNCATE\s+TABLE)\b", re.IGNORECASE)),
    ("power_state", re.compile(r"\b(?:shutdown|reboot|poweroff|halt)\b", re.IGNORECASE)),
    ("kill_all", re.compile(r"\bkill\s+-9\s+-1\b|\bpkill\s+-9\b", re.IGNORECASE)),
    ("package_purge", re.compile(r"\bapt(?:-get)?\s+(?:purge|remove)\b", re.IGNORECASE)),
)

_INSPECTED_TOOLS = frozenset(
    {
        "CODE_EXEC",
        "RUN_COMMAND",
        "RUN_TERMINAL",
        "NODE_RUN_COMMAND",
        "TERMINAL_EXEC",
        "CLI_APP_RUN",
        "DEV_SERVER",
        "TYPE_TEXT",
        "APP_TYPE_INTO",
        "SCREEN_TYPE_ANSWER",
    }
)

_SHELL_CHAIN_OR_REDIR_RE = re.compile(r"[;&|`<>]|\$\(|\r|\n")
_READ_ONLY_CMD_RE = re.compile(
    r"^\s*(?:"
    r"pwd|ls|dir|whoami|hostname|uname|date|uptime|id|ver|echo|printf|"
    r"cat|head|tail|wc|type|more|tree|stat|file|which|where|where\.exe|"
    r"ps|df|du|free|env|printenv|ipconfig|ifconfig|ss|netstat|tasklist|systeminfo|"
    r"rg|grep|findstr|"
    r"get-location|get-childitem|get-content|get-process|get-date|get-item|write-output|"
    r"get-service|get-netipaddress|get-disk|get-volume|get-computerinfo|get-startapps|get-command|test-path|resolve-path|"
    r"git\s+(?:status|log|diff|branch|show|rev-parse|remote|tag)\b|"
    r"(?:python|python3|py|node|npm|pnpm|yarn|cargo|rustc|go|java|git|docker|uv|gh)\s+(?:--version|-v|-V|version)\b|"
    r"(?:pip|pip3)\s+(?:list|show)\b|npm\s+(?:list|ls)\b|"
    r"docker\s+(?:ps|images|version|info)\b|"
    r"pytest\b|python3?\s+-m\s+pytest\b"
    r")(?:\s|$)",
    re.IGNORECASE,
)


def classify_terminal_command(command: str) -> str:
    """Classify a terminal command into 'blocked', 'read_only', or 'mutating'."""
    raw = (command or "").strip()
    if not raw:
        return "blocked"
    probe = DEFAULT_SAFETY_PROBE.evaluate("RUN_TERMINAL", {"command": raw}, confirmed=False)
    if probe.action == "block":
        return "blocked"
    if probe.action == "confirm":
        return "mutating"
    if _SHELL_CHAIN_OR_REDIR_RE.search(raw):
        return "mutating"
    if _READ_ONLY_CMD_RE.match(raw):
        return "read_only"
    return "mutating"


@dataclass(frozen=True)
class ProbeVerdict:
    """Decision returned by SafetyProbe.evaluate()."""

    action: str  # "allow" | "confirm" | "block"
    risk_tier: str  # "low" | "medium" | "high" | "critical"
    reason: str
    rule: str
    latency_us: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "risk_tier": self.risk_tier,
            "reason": self.reason,
            "rule": self.rule,
            "latency_us": self.latency_us,
        }


def _extract_payload_text(args: dict[str, Any]) -> str:
    chunks: list[str] = []
    for k in ("code", "command", "args", "cmd", "text"):
        val = args.get(k)
        if isinstance(val, str) and val.strip():
            chunks.append(val)
    return "\n".join(chunks)


class SafetyProbe:
    """Thread-safe synchronous pre-execution safety classifier with live telemetry."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._evaluated = 0
        self._allowed = 0
        self._confirm_gated = 0
        self._blocked = 0
        self._total_us = 0

    def evaluate(
        self,
        tool_name: str,
        args: dict[str, Any] | None = None,
        *,
        confirmed: bool = False,
    ) -> ProbeVerdict:
        t0 = time.perf_counter_ns()
        name_u = (tool_name or "").upper()
        clean_args = args or {}

        verdict: ProbeVerdict | None = None
        if name_u in _INSPECTED_TOOLS:
            payload = _extract_payload_text(clean_args)
            if payload:
                for rule, rx in _BLOCK_PATTERNS:
                    if rx.search(payload):
                        verdict = ProbeVerdict(
                            action="block",
                            risk_tier="critical",
                            reason=f"Blocked by safety probe ({rule}): potentially destructive or unsafe command.",
                            rule=rule,
                            latency_us=max(1, (time.perf_counter_ns() - t0) // 1000),
                        )
                        break
                # Do not block plain typing of educational text unless it's actually executable
                if verdict is None and not confirmed and name_u not in {"TYPE_TEXT", "APP_TYPE_INTO", "SCREEN_TYPE_ANSWER"}:
                    for rule, rx in _CONFIRM_PATTERNS:
                        if rx.search(payload):
                            verdict = ProbeVerdict(
                                action="confirm",
                                risk_tier="high",
                                reason=f"High-impact command flagged by safety probe ({rule}); user confirmation required.",
                                rule=rule,
                                latency_us=max(1, (time.perf_counter_ns() - t0) // 1000),
                            )
                            break

        if verdict is None:
            verdict = ProbeVerdict(
                action="allow",
                risk_tier="low",
                reason="Safe",
                rule="none",
                latency_us=max(1, (time.perf_counter_ns() - t0) // 1000),
            )

        with self._lock:
            self._evaluated += 1
            self._total_us += verdict.latency_us
            if verdict.action == "block":
                self._blocked += 1
            elif verdict.action == "confirm":
                self._confirm_gated += 1
            else:
                self._allowed += 1

        return verdict

    def stats(self) -> dict[str, Any]:
        with self._lock:
            avg_us = (self._total_us / self._evaluated) if self._evaluated else 0.0
            return {
                "evaluated": self._evaluated,
                "allowed": self._allowed,
                "confirm_gated": self._confirm_gated,
                "blocked": self._blocked,
                "avg_latency_us": round(avg_us, 1),
            }


DEFAULT_SAFETY_PROBE = SafetyProbe()
