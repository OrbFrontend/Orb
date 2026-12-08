# AGENTS.md — Orb Codebase Guide

Keep this file focused on durable project conventions. Put feature-specific behavior in the relevant code, tests, or architecture documentation.

## Project

Orb is an agentic roleplay and writing application with a Python/FastAPI backend and a vanilla JavaScript frontend. The backend uses venv Python 3.11+, aiosqlite, SQLite, and uvicorn. Conversation generation runs through optional Director, Writer, and Editor passes.

## Backend layout

The backend is split into layers with explicit allowed dependency edges:

1. `api/` — HTTP routes and schemas
2. `pipeline/` — conversation turn orchestration
3. `features/` and `workflows/` — sibling product composition inputs
4. `prompting/` — deterministic, provider-independent model-facing construction
5. `inference/` and `analysis/` — model execution and pure text analysis
6. `database/` — schema, migrations, queries, and row models
7. `core/` — dependency-free shared utilities and types, but NOT a dump site

Lower layers must not import higher layers or peer feature slices. Use dependency inversion when a lower layer needs higher-layer behavior. Keep pure logic separate from integration code and persistence.

Feature slices should expose a small facade, keep local contracts near their logic, and persist through the database layer rather than reaching into unrelated features.

Before changing prompt assembly, pass ordering, tool schemas, or streaming behavior, read the relevant document in `docs/architecture/`.

Write tests conservatively, only write high-impact ones.

## Validation

Use the repository scripts from the project root:

```sh
./scripts/format_backend.sh
./scripts/format_frontend.sh
./scripts/lint.sh
./scripts/tests.sh all
```
