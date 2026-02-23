"""
runtime/agent.py – PR Review Agent (ReAct loop).

Connects to the AgentCore Gateway over MCP/SSE, lists available tools,
and drives a Claude-powered ReAct loop to produce a structured JSON review.

Loop flow:
  1. Ask Claude to review the PR (with tool definitions injected).
  2. Claude calls fetch_pr_context  → Runtime executes via MCP, returns diff.
  3. Claude calls run_static_analysis → Runtime executes via MCP, returns findings.
  4. Claude synthesises a final JSON review (end_turn).
  5. ExplainabilityTrace is populated at every step.
"""

from __future__ import annotations

import json
import os
from typing import Any

import anthropic
from mcp import ClientSession
from mcp.client.sse import sse_client

from .explainability import ExplainabilityTrace

# ── Configuration ──────────────────────────────────────────────────────────────

GATEWAY_URL: str = os.getenv("GATEWAY_URL", "http://localhost:8001")
MODEL: str = os.getenv("ANTHROPIC_MODEL", "claude-sonnet-4-6")
MAX_TURNS: int = 10   # safety cap on ReAct iterations

# ── System prompt ──────────────────────────────────────────────────────────────

_SYSTEM_PROMPT = """\
You are an expert code reviewer embedded in a CI/CD pipeline.

WORKFLOW — follow this order exactly:
1. Call `fetch_pr_context` with the repo and pr_number to retrieve the diff and metadata.
2. Call `run_static_analysis` passing the diff string you received in step 1.
3. Based on both tool results, produce a structured JSON review as your final response.

OUTPUT — your final response must be a single raw JSON object (no markdown fences):
{
  "summary":        "<2–3 sentences: what the PR does and the key findings>",
  "recommendation": "<approve | request_changes | comment>",
  "confidence":     <float 0.0–1.0; your certainty in the recommendation>,
  "issues": [
    {
      "severity":    "<critical | high | medium | low>",
      "category":    "<security | correctness | style | performance>",
      "description": "<what the issue is>",
      "reasoning":   "<why it is a problem and what could go wrong>",
      "suggestion":  "<specific, actionable fix>"
    }
  ],
  "suggestions": ["<positive observation or improvement idea>", ...]
}

RULES:
- Base issues only on what the tools returned.  Do not fabricate findings.
- Every issue MUST have a non-empty `reasoning` field (explainability requirement).
- Lower your confidence for each critical or high issue found.
- `suggestions` must contain at least one positive remark.
- If static analysis returns 0 issues, set recommendation to "approve" and confidence ≥ 0.9.
"""

# Tool-call reasoning labels for the explainability trace
_TOOL_RATIONALE: dict[str, str] = {
    "fetch_pr_context":    "Fetching PR diff and metadata to understand what changed",
    "run_static_analysis": "Running SAST on the diff to surface security and quality issues",
}


# ── Utility ────────────────────────────────────────────────────────────────────

def _mcp_to_anthropic_tool(tool: Any) -> dict:
    """Convert an MCP Tool object to the Anthropic tools-API format."""
    return {
        "name":         tool.name,
        "description":  tool.description or "",
        "input_schema": tool.inputSchema if hasattr(tool, "inputSchema") else {},
    }


# ── Agent ──────────────────────────────────────────────────────────────────────

class PRReviewAgent:
    """
    Stateless agent – create a new instance per request (or reuse; it holds no
    per-request state).  All session state lives in the ExplainabilityTrace and
    the local `messages` list inside `review()`.
    """

    def __init__(self) -> None:
        self._claude = anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])

    async def review(
        self,
        repo: str,
        pr_number: int,
        language: str,
        reviewer_context: str,
    ) -> tuple[dict, ExplainabilityTrace]:
        """
        Run the full ReAct loop and return (review_dict, trace).

        Raises:
            RuntimeError: if the agent exhausts MAX_TURNS without producing output.
            json.JSONDecodeError: if the LLM returns non-JSON in its final turn.
        """
        trace = ExplainabilityTrace()
        trace.step(f"Starting PR review: repo={repo}, pr={pr_number}, lang={language}")

        sse_url = f"{GATEWAY_URL.rstrip('/')}/sse"
        trace.step(f"Connecting to AgentCore Gateway at {sse_url}")

        async with sse_client(url=sse_url) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()

                # Discover tools exposed by the gateway
                tools_resp = await session.list_tools()
                anthropic_tools = [_mcp_to_anthropic_tool(t) for t in tools_resp.tools]
                tool_names = [t["name"] for t in anthropic_tools]
                trace.step(f"Gateway tools available: {tool_names}")

                # Seed the conversation
                messages: list[dict] = [
                    {
                        "role": "user",
                        "content": (
                            f"Please review PR #{pr_number} in the repository '{repo}'. "
                            f"Primary language: {language}. "
                            f"Reviewer context: {reviewer_context}"
                        ),
                    }
                ]

                review_data: dict = {}

                for turn in range(1, MAX_TURNS + 1):
                    trace.step(f"LLM turn {turn}/{MAX_TURNS}")

                    response = self._claude.messages.create(
                        model=MODEL,
                        max_tokens=4096,
                        system=_SYSTEM_PROMPT,
                        tools=anthropic_tools,
                        messages=messages,
                    )

                    # ── Natural end: parse final JSON ──────────────────────────
                    if response.stop_reason == "end_turn":
                        for block in response.content:
                            if hasattr(block, "text"):
                                text = block.text.strip()
                                # Strip accidental markdown fences
                                if text.startswith("```"):
                                    text = text.split("\n", 1)[-1].rsplit("```", 1)[0]
                                if text.startswith("{"):
                                    review_data = json.loads(text)
                                    trace.step("Parsed final JSON review")
                        break

                    # ── Tool-use turn ──────────────────────────────────────────
                    if response.stop_reason == "tool_use":
                        messages.append({"role": "assistant", "content": response.content})
                        tool_results: list[dict] = []

                        for block in response.content:
                            if block.type != "tool_use":
                                continue

                            trace.step(
                                f"Agent calling {block.name}({list(block.input.keys())})"
                            )

                            mcp_result = await session.call_tool(block.name, block.input)

                            # Collect text from all content items
                            result_text = "".join(
                                item.text
                                for item in mcp_result.content
                                if hasattr(item, "text")
                            )

                            try:
                                result_obj = json.loads(result_text)
                            except (json.JSONDecodeError, ValueError):
                                result_obj = {"raw": result_text}

                            trace.record_tool(
                                name=block.name,
                                inputs=block.input,
                                output=result_obj,
                                reasoning=_TOOL_RATIONALE.get(
                                    block.name, "Gathering additional context"
                                ),
                            )

                            tool_results.append({
                                "type":        "tool_result",
                                "tool_use_id": block.id,
                                "content":     result_text or json.dumps({"error": "empty result"}),
                            })

                        messages.append({"role": "user", "content": tool_results})
                        continue

                    # Unexpected stop reason — bail out
                    trace.step(f"Unexpected stop_reason={response.stop_reason!r}; stopping")
                    break

        if not review_data:
            raise RuntimeError(
                f"Agent did not produce a JSON review within {MAX_TURNS} turns."
            )

        # Attach programmatic confidence breakdown to the trace
        issues = review_data.get("issues", [])
        trace.compute_confidence(issues)

        return review_data, trace
