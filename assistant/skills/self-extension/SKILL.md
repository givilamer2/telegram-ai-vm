---
name: self-extension
description: Turn a repeated one-off workflow into a reviewed skill or a T3-built tool. Use when the user asks for a capability the assistant does not have yet.
surfaces: zeroclaw, t3
always: false
---

# Self-extension

## Before building

1. Check existing built-in tools, MCP tools, skills, cron jobs, and watches.
2. Decide where the capability belongs:
   - a watch spec or cron job, if it is a simple periodic check;
   - a workspace script plus cron, if it is light and only needs the free VM;
   - a change in the `telegram-ai-vm` repo, if it needs a new skill, tool,
     dependency, browser, login, or more than a few seconds of work.

## How the bot can change itself

The free VM runs from `/opt/telegram-assistant` as the `assistant` user; it is
not writable and the bot has no root. Do not edit `/opt`, systemd, or the running
binary directly.

For a persistent feature:

1. Launch a T3 task in the `telegram-ai-vm` project with
   `runtimeMode: "full-access"` and
   `workspaceStrategy: {type: "worktree", baseRef: "origin/main"}`. Each task
   gets a fresh checkout; never edit the project root.
2. Add the feature under `assistant/skills/<name>/SKILL.md` or
   `assistant/scripts/`, with tests.
3. Run `python3 -m unittest discover -s assistant/tests` and
   `python3 assistant/scripts/validate_skills.py`.
4. Push a branch, open a PR, and merge only when checks are green.
5. CI deploys to the free VM and restarts the assistant.

For a quick feature that needs no new code, create a watch, reminder, cron job,
or state file and report it immediately.

## After it works

1. Write a `SKILL.md` with a routing description and exact steps.
2. Put it in `assistant/skills/<name>/` in the repo. The T3 `.fx/skills` link
   points at the same file; CI installs it for ZeroClaw.
3. Validate frontmatter and run a dry run.
4. Report what changed and how the user will know if it breaks.

Never put the bot token or other secrets in a skill, script, branch, or chat.
Never install unreviewed system packages on the free VM.
