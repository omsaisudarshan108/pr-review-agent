# AgentCore PR Review Agent

AI-powered pull-request code reviewer built on a two-service architecture:

- **AgentCore Gateway** — MCP (Model Context Protocol) server that exposes stub tools
- **AgentCore Runtime** — FastAPI service that hosts the PR Review agent (Claude ReAct loop)

---

## Architecture

```
Client
  │
  ▼  POST /v1/review
AgentCore Runtime  (FastAPI · port 8000)
  │
  ├─ InputGuardrail   ← blocks secrets / PHI before the LLM ever sees them
  │
  ├─ PRReviewAgent    ← Claude claude-sonnet-4-6 in a ReAct loop
  │       │
  │       │  MCP / SSE
  │       ▼
  │  AgentCore Gateway  (MCP SSE · port 8001)
  │       ├── fetch_pr_context       tool 1
  │       └── run_static_analysis    tool 2
  │
  ├─ OutputGuardrail  ← validates schema, clamps out-of-range values
  │
  └─ Response: { pr, review, explainability, guardrails }
```

### Workflow

1. **Triage** — `InputGuardrail` scans the payload for real credentials or PHI patterns. Blocked requests receive `422`.
2. **Discovery** — the agent connects to the Gateway over SSE and lists available tools.
3. **Fetch** — Claude calls `fetch_pr_context(repo, pr_number)` → receives diff + metadata.
4. **Analyse** — Claude calls `run_static_analysis(diff, language)` → receives SAST findings.
5. **Synthesise** — Claude emits a structured JSON review (end_turn).
6. **Validate** — `OutputGuardrail` checks the review schema and corrects minor violations.
7. **Return** — combined response with `review`, `explainability`, and `guardrails` sections.

---

## Prerequisites

- Python 3.11 or later
- An [Anthropic API key](https://console.anthropic.com/)

---

## Setup

```bash
git clone https://github.com/omsaisudarshan108/pr-review-agent
cd pr-review-agent

python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate

pip install -r requirements.txt

cp .env.example .env
# Open .env and set ANTHROPIC_API_KEY=sk-ant-...
```

---

## Run

Start both services (two separate terminals):

```bash
# Terminal 1 — AgentCore Gateway (MCP SSE on :8001)
python -m gateway.server

# Terminal 2 — AgentCore Runtime (FastAPI on :8000)
uvicorn runtime.main:app --port 8000 --reload
```

Verify both are running:

```bash
curl http://localhost:8000/health
# {"status":"ok","service":"agentcore-runtime","version":"1.0.0"}
```

Interactive API docs (Swagger UI):

```
http://localhost:8000/docs
```

---

## Invoke

### Using the bundled example

```bash
curl -s -X POST http://localhost:8000/v1/review \
     -H "Content-Type: application/json" \
     -d @examples/input.json | python3 -m json.tool
```

### Using Python

```python
import httpx, json

resp = httpx.post(
    "http://localhost:8000/v1/review",
    json=json.load(open("examples/input.json")),
    timeout=120,
)
print(json.dumps(resp.json(), indent=2))
```

### Custom request

```bash
curl -s -X POST http://localhost:8000/v1/review \
     -H "Content-Type: application/json" \
     -d '{
       "repo": "your-org/your-repo",
       "pr_number": 17,
       "language": "python",
       "reviewer_context": "Security-focused review for a public API endpoint."
     }' | python3 -m json.tool
```

---

## Response shape

```jsonc
{
  "pr": { "repo": "…", "pr_number": 42, "language": "python" },

  "review": {
    "summary":        "2-3 sentence overview of the PR and key findings",
    "recommendation": "approve | request_changes | comment",
    "confidence":     0.18,          // LLM self-assessed confidence
    "issues": [
      {
        "severity":    "critical | high | medium | low",
        "category":    "security | correctness | style | performance",
        "description": "What the issue is",
        "reasoning":   "Why it is a problem",   // explainability field
        "suggestion":  "Specific actionable fix"
      }
    ],
    "suggestions": ["Positive observation …"]
  },

  "explainability": {
    "reasoning_chain": ["Starting review …", "[tool:fetch_pr_context] …", "…"],
    "tool_calls": [
      { "tool": "fetch_pr_context", "inputs": {…}, "output_summary": "…", "reasoning": "…" },
      { "tool": "run_static_analysis", "inputs": {…}, "output_summary": "…", "reasoning": "…" }
    ],
    "confidence_breakdown": {
      "security_score": 0.05,
      "correctness_score": 0.70,
      "style_score": 0.90,
      "overall": 0.27,
      "weights": { "security": 0.60, "correctness": 0.30, "style": 0.10 }
    }
  },

  "guardrails": {
    "input":  { "passed": true,  "flags": [] },
    "output": { "passed": false, "flags": [{ "category": "range", "label": "…", "action": "clamped" }] }
  }
}
```

---

## Guardrails

| Layer | What it checks | On violation |
|-------|---------------|--------------|
| **Input** | Hardcoded API keys, AWS credentials, PEM keys, SSNs, credit-card numbers | `HTTP 422` – request blocked |
| **Output** | Required fields present, `confidence` ∈ [0, 1], `recommendation` in allowed enum | Auto-corrects + flags in response |

---

## Explainability

Every response includes:
- **`reasoning_chain`** — ordered log of every decision and tool invocation
- **`tool_calls`** — inputs, summarised output, and stated rationale for each MCP call
- **`confidence_breakdown`** — per-category scores (security 60 %, correctness 30 %, style 10 %) computed programmatically from the issues list

---

## Tradeoffs & Shortcuts

| Decision | Shortcut taken | Production path |
|----------|---------------|-----------------|
| **Stub tools** | `fetch_pr_context` returns a hardcoded synthetic diff; `run_static_analysis` uses regex heuristics | Call the GitHub REST API (with a scoped token); invoke Semgrep / Bandit via subprocess |
| **No auth on Runtime** | The `/v1/review` endpoint is open | Add OAuth 2.0 / API-key middleware |
| **Stateless sessions** | Each request is fully independent | Cache verified diffs; maintain per-repo tool context |
| **Heuristic confidence** | Confidence is a weighted formula over issue counts | Train a calibration model on historical review outcomes |
| **SSE transport** | Works on localhost out of the box | Switch to MCP Streamable HTTP behind a load balancer for production |
| **Single model** | Hard-coded to `claude-sonnet-4-6` | Allow per-request model selection; add a fallback model |

---

## Project structure

```
pr-review-agent/
├── gateway/
│   ├── __init__.py
│   └── server.py           # MCP server: fetch_pr_context + run_static_analysis
├── runtime/
│   ├── __init__.py
│   ├── agent.py            # PRReviewAgent — ReAct loop over MCP tools
│   ├── explainability.py   # ExplainabilityTrace — reasoning chain + confidence
│   ├── guardrails.py       # InputGuardrail + OutputGuardrail
│   └── main.py             # FastAPI app — /health + /v1/review
├── examples/
│   ├── input.json          # Sample request
│   └── output.json         # Pre-generated sample response
├── .env.example
├── .gitignore
├── requirements.txt
└── README.md
```
