---
name: deploy-github
description: Default deployment skill. Commit session changes, push to git remote, and monitor the GitHub Actions workflow until completion. Use when the user says "deploy", asks to deploy the app, deploy via git push, push and deploy, or deploy via GitHub Actions or CI.
---

# Deploy via GitHub Actions

Commit session changes, push commits to `origin/main`, wait for `.github/workflows/deploy.yml` to finish, and report the final state.

## 1. Pre-flight Check & Commit

```powershell
git status --short --branch
git rev-list --count "origin/main..HEAD"
```

- **Wrong branch**: `.github/workflows/deploy.yml` triggers only on `main`. If not on `main`, stop and ask the user how to proceed.
- **Session changes**: Stage and commit modified or new files related to the current session (never commit binary files per `AGENTS.md`). Leave unrelated changes unstaged; if ambiguous, ask the user before staging.
- **Nothing to push** (`0` ahead after committing): Inform the user `main` is already up to date with `origin/main`, then check the latest run for `HEAD` (skip step 2 and run step 3 with `-Wait` if in progress, or without `-Wait` if already completed).

## 2. Push to Remote

Inspect changed files before pushing:

```powershell
$headSha = (git rev-parse HEAD).Trim()
git diff --name-only "origin/main..HEAD"
git push origin main
```

Check `.github/workflows/deploy.yml` `paths-ignore` (`**.md`, `docs/**`, `skills/**`, `.vscode/**`, `*.bat`, `LICENSE`, `legacy/**`). If every pushed file matches `paths-ignore`, report that `git push` succeeded and no new `Deploy to Cloud Run` workflow was triggered, then run step 3 without `-HeadSha`/`-Wait` to show the latest run state.

## 3. Wait for Workflow Completion

Run `check_actions.ps1` with `-Wait` (use `NotificationTimeoutSeconds: 900` so backgrounded runs wake automatically when done; do not poll manually):

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "G:\projects\ForeignCards\check_actions.ps1" -Workflow deploy.yml -HeadSha <HEAD_SHA> -Wait
```

## 4. Report State

Reply only with the final outcome using a status icon (no workflow name, run ID, commit SHA, jobs, timestamps, or URL):
- Success: `✅ Deployment succeeded.`
- Failure / other conclusion: `❌ Deployment failed (<conclusion>).`
