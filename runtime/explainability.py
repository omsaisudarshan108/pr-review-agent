"""
runtime/explainability.py – Explainability tracing for the PR Review agent.

ExplainabilityTrace records:
  • Every reasoning step the agent takes (reasoning_chain)
  • Every MCP tool call with inputs and summarised output (tool_calls)
  • Per-category confidence scores computed from the issues found (confidence_breakdown)

The trace is serialised and included in the API response so consumers can
audit exactly how the agent reached its recommendation.
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass, field
from typing import Any


@dataclass
class ToolCallRecord:
    tool_name: str
    inputs: dict
    output_summary: str
    reasoning: str


@dataclass
class ExplainabilityTrace:
    """
    Mutable trace object built up during a single review session.
    Passed into the agent, populated as the ReAct loop runs, and then
    serialised into the final response payload.
    """

    reasoning_chain: list[str] = field(default_factory=list)
    tool_calls: list[ToolCallRecord] = field(default_factory=list)
    confidence_breakdown: dict[str, float] = field(default_factory=dict)

    # ── Recording helpers ──────────────────────────────────────────────────────

    def step(self, message: str) -> None:
        """Append a free-text reasoning step."""
        self.reasoning_chain.append(message)

    def record_tool(
        self,
        name: str,
        inputs: dict,
        output: Any,
        reasoning: str,
    ) -> None:
        """Record one tool call with its inputs, summarised output, and rationale."""
        raw = str(output)
        summary = raw[:300] + "…" if len(raw) > 300 else raw

        self.tool_calls.append(ToolCallRecord(name, inputs, summary, reasoning))
        self.reasoning_chain.append(f"[tool:{name}] {reasoning}")

    # ── Confidence computation ─────────────────────────────────────────────────

    def compute_confidence(self, issues: list[dict]) -> float:
        """
        Derive per-category confidence scores from the issues list returned by
        the agent, then return the weighted overall score.

        Weights reflect that security issues are the most actionable blocker
        for a code review recommendation.
        """
        critical = sum(1 for i in issues if i.get("severity") == "critical")
        high     = sum(1 for i in issues if i.get("severity") == "high")
        medium   = sum(1 for i in issues if i.get("severity") == "medium")

        security    = max(0.05, 1.0 - critical * 0.35 - high * 0.15 - medium * 0.05)
        correctness = max(0.30, 0.90 - critical * 0.10)
        style       = max(0.50, 0.95 - medium * 0.05)

        # Weighted: security 60 %, correctness 30 %, style 10 %
        overall = security * 0.60 + correctness * 0.30 + style * 0.10

        self.confidence_breakdown = {
            "security_score":    round(security, 2),
            "correctness_score": round(correctness, 2),
            "style_score":       round(style, 2),
            "overall":           round(overall, 2),
            "weights": {
                "security": 0.60,
                "correctness": 0.30,
                "style": 0.10,
            },
        }
        return self.confidence_breakdown["overall"]

    # ── Serialisation ──────────────────────────────────────────────────────────

    def to_dict(self) -> dict:
        return {
            "reasoning_chain": self.reasoning_chain,
            "tool_calls": [
                {
                    "tool": r.tool_name,
                    "inputs": r.inputs,
                    "output_summary": r.output_summary,
                    "reasoning": r.reasoning,
                }
                for r in self.tool_calls
            ],
            "confidence_breakdown": self.confidence_breakdown,
        }
