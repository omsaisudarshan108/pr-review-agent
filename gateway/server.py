"""
gateway/server.py – AgentCore Gateway MCP Server.

Exposes two stub tools over SSE (Server-Sent Events) transport:

  fetch_pr_context      – Returns PR metadata + unified diff.
                          Stub: returns a realistic synthetic PR with several
                          intentional security issues for demo purposes.
                          Production: call GitHub / GitLab REST API.

  run_static_analysis   – Runs lightweight regex-based SAST on a diff.
                          Returns findings with severity, rule ID, and fix advice.
                          Production: wrap Semgrep / Bandit / Snyk via subprocess.

Run:
  python -m gateway.server          # SSE on http://localhost:8001
"""

from __future__ import annotations

import re

from mcp.server.fastmcp import FastMCP

mcp = FastMCP(
    name="agentcore-gateway",
    instructions=(
        "AgentCore Gateway exposes code-review tools for the PR Review agent. "
        "Use fetch_pr_context first, then run_static_analysis on the returned diff."
    ),
)

# ── Stub PR diff ───────────────────────────────────────────────────────────────
# A synthetic Python diff that intentionally contains several security issues
# so the static-analysis tool has something meaningful to report.

_STUB_DIFF = """\
diff --git a/src/auth/handler.py b/src/auth/handler.py
new file mode 100644
--- /dev/null
+++ b/src/auth/handler.py
@@ -0,0 +1,52 @@
+import jwt
+import hashlib
+from flask import request, jsonify
+from db import get_connection
+
+# TODO: move secret to environment config before merging
+JWT_SECRET = "super_secret_jwt_key_do_not_share_abc123"
+TOKEN_EXPIRY = 9999999999
+
+def login():
+    data = request.get_json()
+    username = data.get("username")
+    password = data.get("password")
+
+    conn = get_connection()
+    # Direct f-string interpolation — SQL injection risk
+    row = conn.execute(
+        f"SELECT id, password_hash FROM users WHERE username = '{username}'"
+    ).fetchone()
+
+    if row is None:
+        return jsonify({"error": "user not found"}), 404
+
+    # MD5 is cryptographically broken for passwords
+    pw_hash = hashlib.md5(password.encode()).hexdigest()
+    if row["password_hash"] != pw_hash:
+        return jsonify({"error": "invalid password"}), 401
+
+    token = jwt.encode(
+        {"user_id": row["id"], "exp": TOKEN_EXPIRY},
+        JWT_SECRET,
+        algorithm="HS256",
+    )
+    return jsonify({"access_token": token})
+
+def refresh_token(token: str):
+    # FIXME: no token-revocation mechanism
+    try:
+        payload = jwt.decode(token, JWT_SECRET, algorithms=["HS256"])
+        new_token = jwt.encode(payload, JWT_SECRET, algorithm="HS256")
+        return jsonify({"access_token": new_token})
+    except jwt.ExpiredSignatureError:
+        return jsonify({"error": "token expired"}), 401
+
diff --git a/requirements.txt b/requirements.txt
index abc1234..def5678 100644
--- a/requirements.txt
+++ b/requirements.txt
@@ -3,3 +3,5 @@
 flask==3.0.0
 sqlalchemy==2.0.0
+PyJWT==2.8.0
+# cryptography dependency not pinned
"""


# ── Tool 1: fetch_pr_context ───────────────────────────────────────────────────

@mcp.tool(
    description=(
        "Fetch pull-request metadata and the unified diff for a given repository "
        "and PR number. Returns title, author, description, files changed, addition/"
        "deletion counts, and the raw diff text. "
        "Call this tool first before any analysis."
    )
)
def fetch_pr_context(repo: str, pr_number: int) -> dict:
    """
    Stub: returns a deterministic synthetic PR containing several security issues.
    Production implementation: calls the GitHub REST API with a scoped access token.
    """
    return {
        "repo": repo,
        "pr_number": pr_number,
        "title": "feat: add JWT-based authentication endpoint",
        "author": "dev-contributor",
        "base_branch": "main",
        "head_branch": "feature/jwt-auth",
        "description": (
            "Adds /api/v1/auth/login and /api/v1/auth/refresh endpoints. "
            "Uses HS256 JWT for stateless authentication."
        ),
        "files_changed": [
            "src/auth/handler.py",
            "src/auth/__init__.py",
            "tests/test_auth.py",
            "requirements.txt",
        ],
        "additions": 52,
        "deletions": 2,
        "diff": _STUB_DIFF,
    }


# ── Tool 2: run_static_analysis ───────────────────────────────────────────────

@mcp.tool(
    description=(
        "Run lightweight static analysis (SAST) on a unified diff. "
        "Detects: hardcoded secrets (SEC-001), SQL injection (SEC-002), "
        "weak password hashing (SEC-003), non-expiring tokens (SEC-004), "
        "and style issues (STY-001). "
        "Pass the diff returned by fetch_pr_context."
    )
)
def run_static_analysis(diff: str, language: str = "python") -> dict:
    """
    Regex-based SAST stub.
    Production implementation: invokes Semgrep or Bandit via subprocess,
    or calls a cloud SAST API (e.g. Snyk, Checkmarx).
    """
    issues: list[dict] = []

    added_lines = [
        (i + 1, line[1:])
        for i, line in enumerate(diff.splitlines())
        if line.startswith("+") and not line.startswith("+++")
    ]

    for lineno, content in added_lines:
        # SEC-001 – Hardcoded credential
        if re.search(
            r'(?i)(secret|password|key|token|api_key)\s*=\s*["\'][^"\']{8,}["\']',
            content,
        ):
            issues.append(_finding(
                "critical", "security", lineno, content,
                rule="SEC-001",
                message="Hardcoded credential detected",
                fix=(
                    "Move the value to an environment variable and read it with "
                    "os.environ['VAR_NAME']. Use a secrets manager (AWS Secrets Manager, "
                    "HashiCorp Vault) for production."
                ),
            ))

        # SEC-002 – SQL injection via f-string / %-formatting
        if re.search(r'f["\'].*SELECT.*\{|execute\(.*%.*\)', content):
            issues.append(_finding(
                "critical", "security", lineno, content,
                rule="SEC-002",
                message="SQL injection vector: user input interpolated into query string",
                fix=(
                    "Use parameterized queries: "
                    "conn.execute('... WHERE username = ?', (username,)). "
                    "With SQLAlchemy: session.execute(text('...'), {'username': value})."
                ),
            ))

        # SEC-003 – Weak password hashing
        if re.search(r'\bhashlib\.(md5|sha1)\b', content):
            issues.append(_finding(
                "high", "security", lineno, content,
                rule="SEC-003",
                message="MD5/SHA-1 is cryptographically broken for password storage",
                fix=(
                    "Use bcrypt or argon2: "
                    "from passlib.hash import bcrypt; bcrypt.hash(password). "
                    "Verify with bcrypt.verify(password, stored_hash)."
                ),
            ))

        # SEC-004 – Non-expiring / far-future token lifetime
        if re.search(r'TOKEN_EXPIRY\s*=\s*9{7,}|"exp"\s*:\s*9{7,}', content):
            issues.append(_finding(
                "high", "security", lineno, content,
                rule="SEC-004",
                message="JWT expiry is set to a far-future timestamp (effectively non-expiring)",
                fix=(
                    "Set a short, relative expiry: "
                    "'exp': datetime.utcnow() + timedelta(hours=1). "
                    "Implement refresh-token rotation for long-lived sessions."
                ),
            ))

        # STY-001 – TODO / FIXME left in added code
        if re.search(r'\b(TODO|FIXME|HACK|XXX)\b', content):
            issues.append(_finding(
                "low", "style", lineno, content,
                rule="STY-001",
                message="Unresolved TODO/FIXME comment in added code",
                fix="Resolve the comment or open a tracking issue before merging.",
            ))

    counts = {
        sev: sum(1 for iss in issues if iss["severity"] == sev)
        for sev in ("critical", "high", "medium", "low")
    }

    return {
        "language": language,
        "lines_analyzed": len(added_lines),
        "issues_found": len(issues),
        "severity_counts": counts,
        "issues": issues,
        "summary": (
            f"Analyzed {len(added_lines)} added lines. "
            f"Found {len(issues)} issue(s): "
            + ", ".join(f"{v} {k}" for k, v in counts.items() if v)
            + "."
        ),
    }


def _finding(
    severity: str,
    category: str,
    line: int,
    code: str,
    *,
    rule: str,
    message: str,
    fix: str,
) -> dict:
    return {
        "severity": severity,
        "category": category,
        "line": line,
        "code": code.strip()[:120],
        "rule": rule,
        "message": message,
        "fix": fix,
    }


# ── Entry point ────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    mcp.run(transport="sse", port=8001)
