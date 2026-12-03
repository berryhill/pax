# Contributing to Pax

Thanks for contributing to Pax! Because this repository is frequently worked on by both humans and multiple concurrent AI coding agents, we enforce strict **git worktree and branch isolation** so `main` always stays clean and deployable.

## Workflow: Worktrees & Branches

1. **Keep `main` clean.** Do not develop directly on `main`.
2. **Create an isolated worktree per issue or task:**
   ```bash
   git fetch origin
   git worktree add -b feat/issue-14-camera-pip .worktrees/issue-14-camera-pip origin/main
   cd .worktrees/issue-14-camera-pip
   ```
   - `.worktrees/` is gitignored at the repository root.
   - Use conventional prefixes: `feat/`, `fix/`, `refactor/`, `docs/`, `chore/`.
   - Keep each worktree focused on **one issue or cohesive change**.
3. **Develop and test inside the worktree:**
   - **Python bridge (`bridge/`):**
     ```bash
     cd bridge
     uv run pytest tests
     ```
   - **Browser extension (`browser-extension/`):**
     ```bash
     cd browser-extension
     npm test
     ```
   - **Pipecat server (`pipecat-server/`):**
     ```bash
     cd pipecat-server
     uv run pytest tests
     ```
   - **Mobile app:** The Android client now lives in the private companion repository `berryhill/pax-mobile`. Keep `docs/test-vectors/qr-onboarding-v1.json` in lockstep when updating QR onboarding contracts.
4. **Commit clearly and open a PR** targeting `main` (referencing `Closes #N` or `Refs #N` where applicable).
5. **Clean up once merged:**
   ```bash
   git worktree remove .worktrees/issue-14-camera-pip
   git branch -d feat/issue-14-camera-pip
   git worktree prune
   ```

## Repo Hygiene & Security

- Never commit secrets, bearer tokens, `.env` files, or local runtime logs (`bridge/logs/`).
- Keep tracked code, tests, docs, and `*.example.*` templates free of personal names, private hostnames, or local paths; use generic placeholders (`local-host`, `workstation`, `my-repo`, etc.).
- See [AGENTS.md](AGENTS.md) for additional rules specific to automated and voice-dispatched coding agents.
