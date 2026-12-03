---
name: ship-pax
description: End-to-end delivery workflow for Pax. Drives changes from an isolated git worktree through tests, commit, push, PR with verification report, merge to main, worktree cleanup, and live bridge/build verification.
---

# Ship Pax — End-to-End Delivery Workflow

Every coding task in Pax must ship end-to-end — never stop at an unpushed branch or an unmerged PR without a verification report.

## Guardrails
- **Worktree isolation:** Never edit directly on `main`. Work inside `.worktrees/<slug>` branched from up-to-date `main`.
- **Two-strike stop rule:** If an approach fails twice on the same blocker, stop stacking workarounds and report the exact root cause plus a concise pivot option.
- **Secret and PII hygiene:** Never commit or print secrets, bearer tokens, `.env` files, personal names, or private hostnames into tracked files.

## Steps
1. **Isolate:** Confirm you are on a dedicated worktree branch created from `main`.
2. **Implement and test:** Make the minimal clean change and run the relevant suites:
   - Bridge: `cd bridge && uv run pytest tests`
   - Pipecat server: `cd pipecat-server && uv run pytest tests`
   - Browser extension: `cd browser-extension && npm test`
   - Website (`berryhill/pax-website`, `../pax-website`): `cd ../pax-website && npm run build && npm test`
   - Android (`berryhill/pax-mobile`, `../pax-mobile`): `cd ../pax-mobile/android/app && ./gradlew :app:testNowakeDebugUnitTest` (and `:app:assembleNowakeDebug` for UI/manifest/build changes)
   - Shared MCP/REST/QR contract changes: run both bridge tests here and Android tests in `berryhill/pax-mobile`, keeping `docs/test-vectors/qr-onboarding-v1.json` in lockstep.
3. **Commit, push, and open PR:** Commit cleanly, push the branch to `origin`, and open a Pull Request against `main` via `gh pr create` including a concise summary, exact verification commands/results, and `Closes #N` / `Refs #N` when tied to an issue.
4. **Merge and clean up:** Once checks and mergeability are green, merge to `main` (`gh pr merge --squash --delete-branch`), fast-forward the root `main` checkout (`git pull --ff-only origin main`), remove the finished worktree, and run `git worktree prune`.
5. **Verify live:**
   - If bridge code changed and `pax-fleet-bridge.service` is active, restart it and confirm healthy service and HTTP status.
   - Report exact changes, test results, PR number/merge state, and live verification outcome.
