# Repository Agent Rules (Pax)

These rules apply to every AI coding agent (`agy`, Hermes, subagents) and contributor working in this repository.

## 1. Git Worktree & Branch Isolation (Mandatory)

- **Never edit code directly on `main`.** Keep the root `main` checkout clean at all times so concurrent read-only inspections, voice sessions, and background agents never collide on a dirty working tree.
- **Always create a dedicated git worktree and branch** for any file edits, bug fixes, or feature work:
  ```bash
  git worktree add -b <type>/<short-slug> .worktrees/<short-slug> main
  ```
  Use branch prefixes `feat/`, `fix/`, `refactor/`, `docs/`, or `chore/` (include the GitHub issue number when applicable, e.g., `feat/issue-14-camera-pip`).
- **One scoped task or issue per worktree.** Do not bundle multiple unrelated issues into a single branch or working tree.
- **Never touch another agent's active worktree** unless explicitly asked to take over or inspect it (`git worktree list`).
- **Read-only tasks** (audits, status checks, code questions) do **not** need a worktree and must leave `git status` clean.
- **Clean up after merge:** Once a branch is merged into `main`, remove its worktree and prune metadata:
  ```bash
  git worktree remove .worktrees/<short-slug>
  git worktree prune
  ```

## 2. Commits, Verification & Safety

- **Verify before committing or reporting completion:**
  - Bridge changes: `cd bridge && uv run pytest tests`
  - Android changes: `cd android/app && ./gradlew :app:testNowakeDebugUnitTest`
  - Run both when touching shared MCP/REST contracts.
- **Commit inside your worktree before finishing.** Never leave half-finished uncommitted edits behind on `main` (and if running low on time, commit WIP cleanly on your feature branch and state exactly what remains).
- **Never force-push or rewrite shared history (`main`).** Only push or open PRs when requested or clearly part of the task.
- **No secrets or personal identifiers in tracked files:** Never commit API keys, bearer tokens, `.env`, local machine hostnames, personal emails/names, or private project names into tracked source, tests, or example templates. Local overrides (`bridge/.env`, `bridge/fleet_context.md`, `bridge/fleet_agents.json`, `bridge/hermes-dispatch-pump.yaml`) are gitignored.

## 3. Headless / Voice-Dispatched Agent Discipline

- When invoked via Pax (`agy -p` / background fleet dispatch), **finish the full task and verification before emitting your final response** — do not end your turn early saying `"Waiting for..."` while subagents or background commands are still running.
- Keep final summaries concise (2–5 plain spoken sentences: what changed, exact verification results, branch/commit/PR state, and any remaining blocker).
