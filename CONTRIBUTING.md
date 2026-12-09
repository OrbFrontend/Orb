# Contributing to Orb

Thanks for wanting to contribute. Bug reports, feature requests, and feedback from using Orb with different models are all useful contributions. If you do want to send code, the sections after the first one cover what to do before opening a PR.

## 1. Open an issue

Issues are the easiest way to contribute. Search the existing ones first and add to a matching issue instead of opening a duplicate.

**Bug reports** - include enough to reproduce the problem, below are suggestions, not strictly required:

- What you did, what you expected, and what happened instead.
- The Orb commit or version, your OS, and the browser if it's a frontend problem.
- The model and inference backend you used (e.g. llama.cpp, LM Studio, a hosted API), and which passes were enabled (Director, Writer, Editor).
- Relevant backend logs or browser console errors.

**Feature requests** - describe the problem you're trying to solve. Read the [Quick rules](#6-quick-rules) and [Vision](#7-vision) first.

**Questions, ideas, and feedback** - use [GitHub Discussions](https://github.com/OrbFrontend/Orb/discussions) instead, including reports of how well (or badly) a particular model works with Orb. Keep issues for confirmed bugs and focused feature requests.

## 2. Get things running locally

Make sure the feature or fix works first.

Start the backend with `./run_unix.sh` (or `run_windows.bat` on Windows). Python 3.11+ required.

### Where to extend

[Where to Extend](docs/architecture/extending.md) maps each kind of change to the
code and contract that own it. [AGENTS.md](AGENTS.md) lists the dependency rules.

## 3. Run the checks

Everything is in `scripts/`. The scripts create and sync `.venv` themselves. Run them before you push:

- **Tests** - `./scripts/tests.sh all`
- **Format** - `./scripts/format_backend.sh` and `./scripts/format_frontend.sh`
- **Lint** - `./scripts/lint.sh` (Ruff, Pyright, the backend and frontend layer checks, and Biome)
- **Compatibility** - `./scripts/compatibility_test.sh`
- **Security (optional)** - `./scripts/security_check.sh`

If any of these fail, fix it before submitting. CI runs the tests, format, and lint checks.

For documentation changes, install `requirements-docs.txt` into the development
venv and run `python -m mkdocs build --strict`.

## 4. Open a PR

- Keep it focused. One feature or fix per PR.
- Write a summary in the PR description that explains the what and the why.
- Link any related issues.

## 5. AI-assisted contributions

AI-generated code is welcome, but it needs extra scrutiny. If you're using an AI coding tool (Claude Code, Codex, Cursor, etc.), point it at `AGENTS.md` at the repo root first. It holds the layer rules and project conventions these tools need to produce correct code, and points to the architecture notes in `docs/architecture/` for prompt assembly, streaming, and the database.

## 6. Quick rules

- Small models first. If a feature doesn't work on something like Gemma 4 26B4A, it probably doesn't belong here.
- Only use agentic functionalities when absolutely needed - we will not have useless tools like `dice_roll`
- Keep the agent's scope tight - less freedom, fewer hallucinations.
- If something can be done with an algorithm, don't use an LLM for it.
- AI-generated code is accepted. It will be manually reviewed just like human written code. But must be subjected to more testing.
- What about support for other languages? => The repo is optimized for English only, especially the text analysis. You'd probably wanna fork if your use case is non-English.

## 7. Vision

- This is a writing/RP frontend and it will not pretend to be anything else. For general assistant tasks, use proper frontends like llama-ui or Open-WebUI.
- There will not be support for code execution, file browsing, web uploads, etc. basically anything that opens up an RCE attack surface that may compromise the user's machine and personal data.
- Orb's workflow is a chat frontend, we will not bloat it into a pseudo game engine with arbitrarily complex features that require learning (e.g. locations, maps, global stat tracking, convoluted scripts, etc.).
