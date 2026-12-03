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

## 2. End-to-End Delivery, Verification & Safety

- **Ship end-to-end always (never stop at a local branch):** A code change is not complete until it is verified, committed, pushed, opened as a Pull Request against `main` with a concise summary and exact verification report (`Closes #N` or `Refs #N` when tied to an issue), merged once checks/mergeability are green, synced back to `main`, and the finished worktree is cleaned up.
- **Verify before committing or reporting completion:**
  - Bridge changes: `cd bridge && uv run pytest tests`
  - Pipecat server changes: `cd pipecat-server && uv run pytest tests`
  - Browser extension changes: `cd browser-extension && npm test`
  - Version parity & Lane 1 isolation: `./scripts/release.sh --check` and `./scripts/check-lane1-isolation.sh`
  - The Android mobile client lives in the private companion repo `berryhill/pax-mobile` (typically checked out alongside this repo as `../pax-mobile`); keep `docs/test-vectors/qr-onboarding-v1.json` and shared MCP/REST contracts in sync across both repos.
  - The product website and brand design system live in the private companion repo `berryhill/pax-website` (typically checked out alongside this repo as `../pax-website`, verified via `npm run build && npm test`).
- **Verify live runtime where applicable:** After merging bridge changes to `main`, restart the local bridge service if active and confirm it is healthy.
- **Two-strike stop rule:** If an implementation or deployment approach fails twice on the same blocker, stop stacking workarounds and report the exact root cause plus a concise pivot option.
- **Commit inside your worktree before finishing.** Never leave half-finished uncommitted edits behind on `main` (and if blocked from merging, push the branch, open a PR documenting the exact blocker, and state clearly what remains).
- **Never force-push or rewrite shared history (`main`).**
- **No secrets or personal identifiers in tracked files:** Never commit API keys, bearer tokens, `.env`, local machine hostnames, personal emails/names, or private project names into tracked source, tests, or example templates. Local overrides (`bridge/.env`, `bridge/fleet_context.md`, `bridge/fleet_agents.json`, `bridge/hermes-dispatch-pump.yaml`) are gitignored.

## 3. Headless / Voice-Dispatched Agent Discipline

- When invoked via Pax (`agy -p` / background fleet dispatch), **finish the full end-to-end delivery and verification before emitting your final response** — do not end your turn early saying `"Waiting for..."` while subagents or background commands are still running, and do not stop at an unpushed branch.
- Keep final summaries concise (2–5 plain spoken sentences: what changed, exact verification results, PR/merge/commit status, live service/build state, and any remaining blocker).
