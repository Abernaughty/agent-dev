# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

A Stateful AI Workforce — a LangGraph-orchestrated team of three AI agents (Architect, Lead Dev, QA) with a SvelteKit dashboard for real-time monitoring. Agents collaborate via structured JSON blueprints, execute code in E2B sandboxes, and persist knowledge through Chroma tiered memory.

## Current State

The core pipeline is built and working end-to-end:

- **Orchestration** — LangGraph state machine (`src/orchestrator.py`) running the 3-agent plan → build → test loop with tool binding, retry logic, multi-file task decomposition, and a Planner stage (GitHub pre-fetch, read-only filesystem tools) in front of the Architect.
- **Execution** — E2B sandboxed micro-VMs with template routing (Python-only vs fullstack Node/pnpm/SvelteKit) and a code application pipeline that writes agent output to the workspace. Remote GitHub workspaces with optional PR creation are supported.
- **Memory** — Chroma tiered memory (L0-Core / L0-Discovered / L1 / L2) with an approval flow for agent-discovered entries.
- **Dashboard** — FastAPI backend (REST + SSE) and SvelteKit frontend fully wired: task timelines, blueprint/agent/memory detail views, PR lifecycle blade (diffs, reviews, task↔PR linking), chat view with Planner messages, and cost view.

For what's planned next, see the Roadmap section in README.md and the open issues on the project board.

## Commands

### Orchestrator (dev-suite)

```bash
cd dev-suite
uv sync                                    # Install all dependencies
uv run python -m src                       # Run orchestrator
uv run python -m src --task "description"  # Run with a task
uv run pytest tests/ -v                    # Run all tests
uv run pytest tests/test_api.py -v         # Run API tests only
uv run pytest tests/test_e2e.py -v         # Run E2E tests
uv run ruff check src/ tests/              # Lint
uv run ty check src --baseline ty-baseline.json  # Type check (only new issues fail)
```

### Dashboard API

```bash
cd dev-suite
uv sync --group api
uv run --group api uvicorn src.api.main:app --reload --port 8000
```

### Dashboard Frontend

```bash
cd dashboard
pnpm install
pnpm dev          # Start dev server at http://localhost:5173
pnpm build        # Production build
pnpm check        # Type checking
```

### Dev Environment (VS Code)

Use the compound task to start both servers in parallel:

- **Ctrl+Shift+P** > "Tasks: Run Task" > **Start Dev Environment**
- Or run individually: "FastAPI Backend" / "SvelteKit Dashboard"

### Smoke Test

```bash
# Full E2E smoke test (stages 0-2, makes real LLM calls ~$0.05-0.50)
bash scripts/smoke-test.sh

# Dry run -- stages 0-1 only (no LLM calls, no cost)
bash scripts/smoke-test.sh --dry-run

# Infrastructure health check only
bash scripts/verify-stack.sh
```

**Canonical test prompt** (used by smoke-test.sh Stage 2):
> Create a Python function called `greet` in a new file `greet.py` that takes a name parameter and returns a greeting string

This prompt exercises the full Architect -> Lead Dev -> QA loop with minimal token cost. Use it when validating the pipeline after changes to the orchestrator, API, or dashboard wiring.

### E2B Sandbox Templates

Custom templates give agents access to frontend toolchains (Node.js, pnpm, svelte-check) in addition to Python.

```bash
# Build the fullstack-dev template (run from repo root)
e2b template build \
  --name fullstack-dev \
  --dockerfile dev-suite/sandbox-templates/fullstack-dev/e2b.Dockerfile \
  --path .

# Copy the resulting template ID to dev-suite/.env:
# E2B_TEMPLATE_FULLSTACK=<template-id-from-build-output>
```

**Rebuild when:** `dashboard/package.json`, `dashboard/pnpm-lock.yaml`, or `dev-suite/pyproject.toml` changes. See `dev-suite/sandbox-templates/fullstack-dev/README.md` for full details.

**Template routing:** The `select_template_for_files()` function in `e2b_runner.py` automatically selects the fullstack template when Blueprint target files include `.svelte`, `.ts`, `.js`, or `.css` extensions. Python-only tasks use the default bare sandbox.

## Architecture

### Orchestrator (dev-suite/)

LangGraph state machine orchestrating three agents in a plan -> build -> test loop:

- **Architect** (default: `gemini-3-flash-preview`) — Creates structured JSON blueprints. Never writes code.
- **Lead Dev** (default: `claude-sonnet-5-5`) — Executes blueprints. Writes and refactors code in E2B sandboxes.
- **QA Agent** (default: `claude-sonnet-5-5`) — Runs tests, audits security, writes structured failure reports.

Models are configurable via `ARCHITECT_MODEL` / `DEVELOPER_MODEL` / `QA_MODEL` / `PLANNER_MODEL` in `dev-suite/.env`. Defaults live in `src/model_defaults.py`.

Key modules:
- `src/orchestrator.py` — LangGraph state machine with retry logic (max 3 attempts + token budget)
- `src/agents/` — Agent definitions (architect.py, planner.py, qa.py); the Lead Dev node lives in orchestrator.py
- `src/memory/` — Chroma vector store with L0/L1/L2 tiered metadata
- `src/sandbox/` — E2B sandbox runner with structured JSON output wrappers and template routing
- `src/tools/` — MCP bridge (mcp_bridge.py), tool providers (provider.py, mcp_provider.py)
- `src/api/` — FastAPI backend with REST + SSE endpoints, Bearer auth
- `src/cli.py` — CLI interface
- `src/tracing.py` — Langfuse observability integration

### Dashboard (dashboard/)

SvelteKit app (Svelte 5 + TailwindCSS v4 + pnpm) with VS Code-inspired layout:

- Uses Svelte context API (setDashboardContext/getDashboardContext in dashboard.svelte.ts)
- +layout.svelte = chrome shell, +page.svelte renders MainContent via context
- SSE client with window event dispatch for real-time updates
- Stores: agents, tasks, memory, prs, connection, dashboard
- Graceful degradation when backends are unavailable (empty state, not errors)

**CRITICAL**: SvelteKit PUBLIC_* env vars use `import { X } from '$env/static/public'` — NOT import.meta.env.
**CRITICAL**: Google Fonts @import MUST precede @import "tailwindcss" in app.css.

### Python Packaging

Uses `uv` with PEP 735 dependency-groups in pyproject.toml (not optional-dependencies). Python 3.13.

### MCP Configuration

MCP server versions pinned in `dev-suite/mcp-config.json`. Filesystem MCP via npx, GitHub MCP via Docker.

## File Structure

```
agent-dev/
├── .vscode/
│   └── tasks.json              # Compound launch (FastAPI + SvelteKit)
├── dev-suite/                  # Python orchestrator
│   ├── src/
│   │   ├── agents/             # Architect, Planner, QA
│   │   ├── api/                # FastAPI backend (main, auth, events, models, state, runner)
│   │   ├── memory/             # Chroma store + seed data
│   │   ├── sandbox/            # E2B runner + template routing
│   │   ├── tools/              # MCP bridge + providers
│   │   ├── orchestrator.py
│   │   ├── cli.py
│   │   └── tracing.py
│   ├── sandbox-templates/      # Custom E2B Dockerfiles
│   │   └── fullstack-dev/      # Node.js + pnpm + SvelteKit
│   │       ├── e2b.Dockerfile
│   │       └── README.md
│   ├── scripts/                # Build scripts (build_fullstack_template.py)
│   ├── tests/                  # 12+ test files, 486+ tests
│   ├── pyproject.toml
│   ├── mcp-config.json
│   └── .env.example
├── dashboard/                  # SvelteKit frontend
│   ├── src/
│   │   ├── lib/                # Stores, SSE client, context, components
│   │   └── routes/             # Layout + page + API proxy routes
│   ├── package.json
│   ├── svelte.config.js
│   └── .env.example
├── scripts/
│   ├── verify-stack.sh         # Infrastructure health check (14 checks)
│   └── smoke-test.sh           # E2E smoke test (stages 0-2)
├── .github/                    # Issue templates, labels
├── CONTRIBUTING.md
└── CLAUDE.md                   # This file
```

## Environment Variables

### dev-suite/.env
- `ANTHROPIC_API_KEY` — Claude API
- `GOOGLE_API_KEY` — Gemini API
- `E2B_API_KEY` — Sandbox execution
- `E2B_TEMPLATE_DEFAULT` — Custom Python sandbox template ID (optional)
- `E2B_TEMPLATE_FULLSTACK` — Fullstack sandbox template ID (Node.js + pnpm + SvelteKit)
- `LANGFUSE_PUBLIC_KEY` / `LANGFUSE_SECRET_KEY` — Observability
- `API_SECRET` — Dashboard API auth
- `ARCHITECT_MODEL` / `DEVELOPER_MODEL` / `QA_MODEL` — Override agent models

### dashboard/.env
- `BACKEND_URL` — API base URL
- `API_SECRET` — Must match API's secret

## GitHub

- **Repo**: Abernaughty/agent-dev
- **Project board**: github.com/users/Abernaughty/projects/3
- **Labels**: 18 configured + `claude-fix`, 3 milestones (Phase 1/2/3)
- **PAT**: Fine-grained for Issues/PRs/Contents; classic for Projects v2 GraphQL

## Git Workflow

Always follow this flow for any code changes:

1. **Branch** — Create a feature branch from `main` (e.g., `feat/issue-79-code-pipeline`, `fix/e2b-template-routing`)
2. **Develop** — Make changes, commit to the feature branch with conventional commit messages
3. **Test** — Run `uv run pytest tests/ -v -m "not integration"` (Python) and `pnpm check` (dashboard) before pushing
4. **Push & PR** — Push the branch and create a PR referencing the issue (e.g., "Closes #79")
5. **CI + Review** — Wait for CI checks and Claude Review action to complete
6. **Fix** — Address any CI failures or review feedback with follow-up commits
7. **Merge** — Only merge after all checks are green

Never commit directly to `main`. Never force-push.

### PR Conventions

- Title: short, imperative (e.g., "Add code application pipeline for Dev agent")
- Body: use the `## Summary` / `## Test plan` format
- Always link the issue with `Closes #N` or `Refs #N`
- One logical change per PR — split unrelated work into separate PRs

### Commit Messages

Follow conventional commits: `feat:`, `fix:`, `refactor:`, `test:`, `docs:`, `chore:`

## Working Style

- **Ask before large changes** — If a task involves more than ~3 files or architectural decisions, discuss the approach first
- **Run tests before PRs** — Don't create a PR until tests pass locally
- **Keep PRs focused** — One issue = one PR. Don't bundle unrelated fixes
- **Use plan mode for complex work** — Start with `/plan` for multi-step tasks to align on approach before writing code
- **Smoke test after orchestrator changes** — Run `bash scripts/smoke-test.sh --dry-run` after touching anything in `src/orchestrator.py`, `src/agents/`, or `src/sandbox/`
