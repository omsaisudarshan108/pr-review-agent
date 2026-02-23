"""
runtime/main.py – AgentCore Runtime service (FastAPI).

Endpoints:
  GET  /health       – liveness probe
  POST /v1/review    – submit a PR for AI-powered review

Request / response shapes match examples/input.json and examples/output.json.

Run:
  uvicorn runtime.main:app --port 8000 --reload
"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from .agent import PRReviewAgent
from .guardrails import InputGuardrail, OutputGuardrail

load_dotenv()


# ── Schemas ────────────────────────────────────────────────────────────────────

class ReviewRequest(BaseModel):
    repo: str = Field(
        ...,
        description="Repository identifier, e.g. 'owner/repo'",
        examples=["omsaisudarshan108/acmecloud-support-agent"],
    )
    pr_number: int = Field(
        ...,
        description="Pull-request number",
        ge=1,
        examples=[42],
    )
    language: str = Field(
        default="python",
        description="Primary programming language of the PR",
        examples=["python"],
    )
    reviewer_context: str = Field(
        default="Focus on correctness, security, and maintainability.",
        description="Additional guidance for the AI reviewer",
        examples=["Focus on security vulnerabilities. This PR adds a new authentication endpoint."],
    )


# ── Application lifecycle ──────────────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    if not os.getenv("ANTHROPIC_API_KEY"):
        raise RuntimeError(
            "ANTHROPIC_API_KEY is not set. "
            "Copy .env.example → .env and add your key."
        )
    yield


app = FastAPI(
    title="AgentCore Runtime",
    description=(
        "PR Review agent powered by Claude + AgentCore Gateway (MCP). "
        "Includes input/output guardrails and full explainability tracing."
    ),
    version="1.0.0",
    lifespan=lifespan,
)

# Singletons – one instance per process is fine (stateless)
_input_guard  = InputGuardrail()
_output_guard = OutputGuardrail()


# ── Endpoints ──────────────────────────────────────────────────────────────────

@app.get("/health", tags=["ops"])
async def health() -> dict:
    return {"status": "ok", "service": "agentcore-runtime", "version": "1.0.0"}


@app.post(
    "/v1/review",
    tags=["review"],
    status_code=status.HTTP_200_OK,
    summary="Submit a pull request for AI-powered code review",
    response_description="Structured review with explainability and guardrail results",
)
async def create_review(request: ReviewRequest) -> JSONResponse:
    """
    Workflow:
      1. InputGuardrail scans the payload for secrets / PHI → block if found.
      2. PRReviewAgent connects to the AgentCore Gateway (MCP/SSE), runs ReAct
         loop with Claude, and returns a structured JSON review.
      3. OutputGuardrail validates schema and value ranges → correct / flag.
      4. Return combined response with pr, review, explainability, guardrails.
    """
    payload = request.model_dump()

    # ── Step 1: Input guardrail ────────────────────────────────────────────────
    input_result = _input_guard.check(payload)
    if not input_result.passed:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "error": "Request blocked by input guardrail",
                "flags": input_result.flags,
            },
        )

    # ── Step 2: Run the agent ──────────────────────────────────────────────────
    agent = PRReviewAgent()
    try:
        review_data, trace = await agent.review(
            repo=request.repo,
            pr_number=request.pr_number,
            language=request.language,
            reviewer_context=request.reviewer_context,
        )
    except ConnectionRefusedError:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=(
                "Cannot reach AgentCore Gateway at "
                f"{os.getenv('GATEWAY_URL', 'http://localhost:8001')}. "
                "Make sure `python -m gateway.server` is running."
            ),
        )
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Agent error: {exc}",
        )

    # ── Step 3: Output guardrail ───────────────────────────────────────────────
    output_result = _output_guard.check(review_data)

    # ── Step 4: Compose response ───────────────────────────────────────────────
    return JSONResponse(
        content={
            "pr": {
                "repo":       request.repo,
                "pr_number":  request.pr_number,
                "language":   request.language,
            },
            "review":          review_data,
            "explainability":  trace.to_dict(),
            "guardrails": {
                "input":  input_result.to_dict(),
                "output": output_result.to_dict(),
            },
        }
    )
