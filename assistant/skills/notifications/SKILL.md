---
name: notifications
description: Decide whether an update should interrupt the user now or stay silent. Use for T3 events, reminders, calendar alerts, aurora, watches, and failures.
surfaces: zeroclaw
always: true
---

# Notifications

## Interrupt now

- A T3 task completes, asks a question, fails, is interrupted, or is blocked.
- A PR that is ready to merge, or CI failed on a PR the user cares about.
- A calendar event starting within 30 minutes.
- An aurora window that meets the configured Kp/cloud/dark thresholds.
- A safety, security, or data-loss issue.
- A deadline less than two hours away.

## Stay silent

- FYI changes or summaries with no action and no new information.
- Duplicate or no-op notices.

## No quiet hours

Send every real notification immediately, including overnight. The owner's
devices handle it. Never queue a completion for a morning brief and never
suppress a finished task.

## Format

- Apply `telegram-format`: bold headline and `•` bullets.
- First line: what happened and whether action is needed.
- Then at most three short lines.
- Mention the project by name. Use plain language, not run IDs, thread IDs,
  logs, or tool names. Use an https PR/CI link only when it helps the user
  decide; never paste `t3-thread://`.
- No `-` lists, tables, logs, raw JSON, or duplicated sentinel messages.
- Use `assistant-notify` for deterministic alerts; use a normal reply for
  conversational answers.
