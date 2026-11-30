---
name: notifications
description: Decide whether an update should interrupt the user now, wait for the morning brief, or stay silent. Use for T3 events, reminders, calendar alerts, aurora, watches, and failures.
surfaces: zeroclaw
always: true
---

# Notifications

## Interrupt now

- An explicit question from T3.
- A T3 task that failed, was interrupted, or is blocked on approval.
- A PR that is ready to merge, or CI failed on a PR the user cares about.
- A calendar event starting within 30 minutes.
- An aurora window that meets the configured Kp/cloud/dark thresholds.
- A safety, security, or data-loss issue.
- A deadline less than two hours away.

## Morning brief / digest

- Completed T3 tasks that are not time-critical.
- Non-urgent watch matches.
- FYI changes, summaries, and open loops.
- Anything that arrives during quiet hours and is not urgent.

## Quiet hours

23:00–07:00 Europe/Oslo. Urgent messages bypass quiet hours. Non-urgent
messages go to `state/notification-queue.json` and are flushed after 07:00.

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
