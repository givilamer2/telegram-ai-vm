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
   - a small reviewed wrapper on the free VM, if it is deterministic and light;
   - a T3 project in `assistant-tools`, if it needs a repo, browser, login,
     heavy dependency, or more than a few seconds of work.

## Proposal

State: inputs, outputs, schedule, failure mode, secrets needed, where it runs,
and how the user will know it broke. Build it in the workspace or on T3, run a
dry run, and report; do not ask for routine approval.

## After it works

1. Write a `SKILL.md` with a routing description and the exact steps.
2. Put it in `assistant-skills/skills/<name>/` (or the repo-specific
   `.fx/skills/<name>/`).
3. Validate frontmatter and mount it into ZeroClaw and T3.
4. Add a test or a dry-run command.

Never install unreviewed code on the free VM. Never give a new script the bot
token unless it must send messages.
