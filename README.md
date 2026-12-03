# devflow-mcp

A read-only Python **Model Context Protocol (MCP)** server built with the official `mcp` SDK (`FastMCP`) that gives AI clients like **Claude Desktop** and **Claude Code** structured access to GitHub PRs, changelogs, repo health, GitHub Actions CI logs, and local static code analysis.

---

## Architecture

```mermaid
flowchart LR
    Client["AI Client (Claude Desktop / Claude Code / MCP Inspector)"]
    Server["FastMCP Server: devflow (stdio or streamable-http)"]
    Tools["Tools: GitHub, CI, Code Analysis"]
    ResPrompt["Resource (README) & Prompt (Checklist)"]
    GHClient["Async GitHubClient (TTL Cache + Backoff + Rate Limits)"]
    GitHub["GitHub REST API v3"]
    LocalFS["Local Workspace (Allowed Base Dir Only)"]

    Client <-->|"JSON-RPC over stdio / HTTP"| Server
    Server --> Tools
    Server --> ResPrompt
    Tools -->|"GitHub & CI tools"| GHClient
    ResPrompt -->|"repo://owner/name/readme"| GHClient
    GHClient -->|"HTTPS + Bearer Token"| GitHub
    Tools -->|"radon, ast, TODO scan"| LocalFS
```

---

## Tech Stack

- **Python 3.11+**
- **`mcp[cli]` (`<2.0.0`)** — `FastMCP` server, resources, prompts, and `mcp dev` Inspector
- **`httpx`** — async GitHub REST client with in-memory 5-minute TTL cache & exponential backoff
- **`pydantic`** — typed input/output models and validation
- **`radon`** — cyclomatic complexity analysis
- **`python-dotenv`** — loads local `.env` without hardcoding secrets
- **`pytest` & `pytest-asyncio`** — mocked HTTP and local filesystem test suite

---

## Setup

### 1. Create a virtual environment and install dependencies
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
```

*(macOS / Linux: `source .venv/bin/activate` instead of `Activate.ps1`.)*

### 2. Configure your GitHub token
Copy `.env.example` to `.env` and add a read-only GitHub Personal Access Token:

```powershell
Copy-Item .env.example .env
```

```env
GITHUB_TOKEN=your_token_here
# Optional:
# DEVFLOW_TRANSPORT=stdio
# DEVFLOW_CACHE_TTL=300
# DEVFLOW_MAX_OUTPUT_CHARS=12000
# DEVFLOW_BASE_DIR=.
```

### 3. Run the test suite
```powershell
pytest -v
```

### 4. Run the server
**With MCP Inspector (development):**
```powershell
mcp dev src/devflow/server.py
```

**Over stdio (default):**
```powershell
devflow-mcp
```

**Over HTTP (`streamable-http` on `http://127.0.0.1:8000/mcp`):**
```powershell
devflow-mcp --transport http --host 127.0.0.1 --port 8000
# or via environment variable:
$env:DEVFLOW_TRANSPORT = "http"
devflow-mcp
```

**With Docker:**
```powershell
docker build -t devflow-mcp .
# stdio mode:
docker run --rm -i --env-file .env devflow-mcp
# HTTP mode:
docker run --rm -p 8000:8000 --env-file .env -e DEVFLOW_TRANSPORT=http devflow-mcp
```

---

## Connecting to AI Clients

### Claude Desktop (`claude_desktop_config.json`)

Add `devflow` under `mcpServers` using absolute paths to your `.venv` Python executable and workspace:

```json
{
  "mcpServers": {
    "devflow": {
      "command": "C:\\Users\\sidha\\Desktop\\mcp server\\.venv\\Scripts\\python.exe",
      "args": ["-m", "devflow.server"],
      "cwd": "C:\\Users\\sidha\\Desktop\\mcp server",
      "env": {
        "DEVFLOW_BASE_DIR": "C:\\Users\\sidha\\Desktop\\mcp server"
      }
    }
  }
}
```

*(You can either rely on `.env` in `cwd` or pass `"GITHUB_TOKEN": "..."` inside `"env"`.)*

### Claude Code (`claude mcp add`)

**Local stdio:**
```bash
claude mcp add devflow -- "C:/Users/sidha/Desktop/mcp server/.venv/Scripts/python.exe" -m devflow.server
```

**Remote / local HTTP server:**
Start `devflow-mcp --transport http --port 8000`, then run:
```bash
claude mcp add --transport http devflow http://127.0.0.1:8000/mcp
```

---

## Tools, Resources & Prompts

### Tools

| Tool | Description | Example Input | Example Output |
| :--- | :--- | :--- | :--- |
| `list_open_pull_requests` | List open PRs with number, title, author, and age in days | `{"repo": "octocat/hello-world", "limit": 5}` | `{"repo": "octocat/hello-world", "count": 1, "pull_requests": [{"number": 42, "title": "Add caching", "author": "alice", "age_days": 3}]}` |
| `summarize_pull_request` | Summarize PR stats, changed files, and risk flags | `{"repo": "acme/app", "pr_number": 12}` | `{"pr_number": 12, "title": "Update auth", "files_changed": 2, "additions": 480, "deletions": 60, "risk_flags": ["large_diff", "touches_config_or_security", "no_tests_changed"]}` |
| `generate_changelog` | Group commits between tags into Features, Fixes, and Chores | `{"repo": "acme/app", "from_tag": "v1.0.0", "to_tag": "v1.1.0"}` | `{"total_commits": 3, "features": [{"sha": "1111111", "message": "feat: add http mode", "author": "alice"}], "fixes": [...], "chores": [...]}` |
| `get_repo_health` | Open issues, stale PRs, last commit date, contributors, 0-100 score | `{"repo": "acme/app"}` | `{"open_issues": 12, "open_prs": 2, "stale_prs": 1, "last_commit_date": "2026-12-01T10:00:00Z", "contributor_count": 3, "health_score": 94}` |
| `get_ci_status` | Latest GitHub Actions runs with status, conclusion, and duration | `{"repo": "acme/app", "branch": "main"}` | `{"branch": "main", "count": 1, "runs": [{"run_id": 9001, "name": "CI", "status": "completed", "conclusion": "success", "duration_seconds": 135}]}` |
| `find_failing_tests` | Extract failing test names and errors from failed CI job logs | `{"repo": "acme/app", "run_id": 555}` | `{"failed_jobs": ["unit-tests"], "failing_tests": [{"job_name": "unit-tests", "test_name": "test_rate_limiting", "error_message": "AssertionError: assert 1 == 3"}]}` |
| `analyze_repo_complexity` | Top 10 functions by cyclomatic complexity using `radon` | `{"path": "src"}` | `{"files_scanned": 8, "total_functions": 32, "top_functions": [{"file": "src/devflow/github_client.py", "name": "GitHubClient._get", "line": 152, "complexity": 14, "rank": "C"}]}` |
| `find_dead_code` | Detect unused imports and unreferenced functions via Python `ast` | `{"path": "src"}` | `{"files_scanned": 8, "unused_imports": [], "unused_functions": []}` |
| `find_todo_comments` | Locate `TODO`, `FIXME`, and `HACK` comments with file & line number | `{"path": "src"}` | `{"files_scanned": 8, "count": 1, "items": [{"file": "src/app.py", "line": 14, "tag": "TODO", "text": "add pagination"}]}` |

### Resource & Prompt

- **Resource:** `repo://{owner}/{name}/readme` — Fetches the repository's `README.md` as truncated Markdown.
- **Prompt:** `code_review_checklist(repo, pr_number)` — Guides an AI reviewer through PR summarization, CI inspection, local static analysis, and a security/testing checklist.

---

## Security

- **Secrets Management:** `GITHUB_TOKEN` is loaded from environment / `.env` via `python-dotenv`, marked `Field(repr=False)` in `Settings`, and never hardcoded, printed, or logged. `.env` is excluded in `.gitignore` and `.dockerignore`.
- **Read-Only Operations:** All GitHub, CI, and filesystem tools perform read-only queries; no tool writes files, commits code, or mutates repositories.
- **Input Validation & Path Traversal Protection:** Every repository argument is strictly validated against `owner/name` (rejecting extra slashes and `..`). Every local `path` argument is resolved against `DEVFLOW_BASE_DIR` via `resolve_safe_path`, blocking directory traversal (`../`) and escaping symlinks.
- **STDERR-Only Logging:** All logs go exclusively to `sys.stderr` so `stdio` JSON-RPC frames on `stdout` are never corrupted.
- **Structured Errors & Output Truncation:** Validation, HTTP, and filesystem errors return structured JSON error objects rather than raw stack traces, and large payloads (logs, READMEs, comment scans) are truncated to `DEVFLOW_MAX_OUTPUT_CHARS`.
