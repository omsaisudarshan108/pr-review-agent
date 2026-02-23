"""
runtime/guardrails.py – Input and output guardrails for the PR Review agent.

InputGuardrail
  Pre-flight scan of the incoming PR payload.
  Blocks requests that contain real credentials or PHI patterns so that
  sensitive data is never forwarded to the LLM or logged.

OutputGuardrail
  Post-processing validation of the agent's JSON review.
  Ensures required fields are present, enumerations are valid, and
  numeric scores are in range.  Corrects minor violations in-place and
  flags them so callers can see what was adjusted.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any


# ── Result type ────────────────────────────────────────────────────────────────

@dataclass
class GuardrailResult:
    passed: bool
    flags: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"passed": self.passed, "flags": self.flags}


# ── Pattern libraries ──────────────────────────────────────────────────────────

# Credentials / secrets that must never be sent to the LLM
_SECRET_PATTERNS: list[tuple[str, str]] = [
    (
        r"(?i)(api[_-]?key|aws_access_key_id|aws_secret_access_key)\s*[=:]\s*"
        r"['\"][A-Za-z0-9+/=]{20,}['\"]",
        "Possible API key or AWS credential in payload",
    ),
    (
        r"AKIA[0-9A-Z]{16}",
        "AWS Access Key ID pattern detected",
    ),
    (
        r"-----BEGIN (RSA |EC |OPENSSH )?PRIVATE KEY-----",
        "PEM private-key block detected",
    ),
    (
        r"(?i)password\s*[=:]\s*['\"][^'\"]{8,}['\"]",
        "Hardcoded password literal detected",
    ),
]

# PHI / PII patterns (no real data should ever be used)
_PHI_PATTERNS: list[tuple[str, str]] = [
    (r"\b\d{3}-\d{2}-\d{4}\b", "Potential US Social Security Number"),
    (r"\b\d{4}[- ]\d{4}[- ]\d{4}[- ]\d{4}\b", "Potential credit-card number"),
    (
        r"(?i)\b(dob|date.of.birth)\b.{0,30}\b\d{1,2}[/-]\d{1,2}[/-]\d{2,4}\b",
        "Potential date-of-birth near PHI keyword",
    ),
]


# ── Input guardrail ────────────────────────────────────────────────────────────

class InputGuardrail:
    """
    Scans the full request payload (flattened to a string) for secrets and PHI.
    A blocked request is refused before the agent is invoked.
    """

    def check(self, payload: dict) -> GuardrailResult:
        text = _flatten(payload)
        flags: list[dict] = []

        for pattern, label in _SECRET_PATTERNS:
            if re.search(pattern, text):
                flags.append({
                    "category": "secret",
                    "label": label,
                    "action": "blocked",
                })

        for pattern, label in _PHI_PATTERNS:
            if re.search(pattern, text):
                flags.append({
                    "category": "phi",
                    "label": label,
                    "action": "blocked",
                })

        return GuardrailResult(passed=len(flags) == 0, flags=flags)


# ── Output guardrail ───────────────────────────────────────────────────────────

class OutputGuardrail:
    """
    Validates the agent's structured review dict.
    Minor violations (out-of-range confidence, unknown recommendation) are
    corrected in-place and flagged so the caller sees what changed.
    Schema violations (missing required fields) cause passed=False.
    """

    _REQUIRED_FIELDS = {"summary", "recommendation", "confidence", "issues", "suggestions"}
    _VALID_RECOMMENDATIONS = {"approve", "request_changes", "comment"}

    def check(self, review: dict) -> GuardrailResult:
        flags: list[dict] = []

        # Required-field check
        missing = self._REQUIRED_FIELDS - set(review.keys())
        if missing:
            flags.append({
                "category": "schema",
                "label": f"Missing required fields: {sorted(missing)}",
                "action": "rejected",
            })
            return GuardrailResult(passed=False, flags=flags)

        # Confidence range check (auto-clamp)
        conf = review.get("confidence", -1)
        if not isinstance(conf, (int, float)) or not 0.0 <= float(conf) <= 1.0:
            corrected = max(0.0, min(1.0, float(conf) if isinstance(conf, (int, float)) else 0.5))
            flags.append({
                "category": "range",
                "label": f"confidence={conf!r} clamped to {corrected}",
                "action": "clamped",
            })
            review["confidence"] = corrected

        # Recommendation enum check (auto-default)
        rec = review.get("recommendation", "")
        if rec not in self._VALID_RECOMMENDATIONS:
            flags.append({
                "category": "enum",
                "label": (
                    f"recommendation={rec!r} is not one of "
                    f"{sorted(self._VALID_RECOMMENDATIONS)}; defaulted to 'comment'"
                ),
                "action": "defaulted",
            })
            review["recommendation"] = "comment"

        # Issues list type check
        if not isinstance(review.get("issues"), list):
            flags.append({
                "category": "schema",
                "label": "'issues' must be a list",
                "action": "corrected",
            })
            review["issues"] = []

        return GuardrailResult(passed=len(flags) == 0, flags=flags)


# ── Helper ─────────────────────────────────────────────────────────────────────

def _flatten(obj: Any, _depth: int = 0) -> str:
    """Recursively stringify a nested structure for regex scanning."""
    if _depth > 5:
        return ""
    if isinstance(obj, str):
        return obj
    if isinstance(obj, dict):
        return " ".join(_flatten(v, _depth + 1) for v in obj.values())
    if isinstance(obj, (list, tuple)):
        return " ".join(_flatten(item, _depth + 1) for item in obj)
    return str(obj)
