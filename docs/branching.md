# Branch and worktree policy

This repo is private on GitHub Free, so native branch protection is unavailable.
The CI policy job enforces the important part: **a direct push to `main` does
not deploy**. Only a commit that is the merge commit of a merged pull request
with successful `build` and `assistant-build` checks can deploy.

## Rules

1. `main` is the integration and deploy branch. Do not edit it directly.
2. Every code task gets its own branch and worktree, based on `origin/main`.
   Never share a worktree between two agents.
3. Open a pull request. Merge only after `build` and `assistant-build` pass.
4. Use squash merge. The repository is configured squash-only and deletes the
   branch after merge.
5. Only `main` deploys. A direct push changes the branch but the `policy` job
   fails and all deploy jobs are skipped.
6. Run one assistant poller per Telegram bot token. Do not run a preview with the
   production token.
7. Keep the Mini App in its own worktree/repo. It has its own deployment and
   must not go through the assistant deploy.

## Telegram bot self-extension

Persistent features are added by launching a T3 task in the `telegram-ai-vm`
project with a fresh worktree, opening a PR, and merging when CI is green. Light
features (watches, reminders, cron, state) need no branch.

## Manual operations

`workflow_dispatch` ops (status, cutover, rollback, smoke) are still allowed and
can deploy for recovery. They are manual, not automatic.

If the repo is made public or moved to GitHub Pro, replace the CI policy with
native branch protection requiring a PR and the same checks.
