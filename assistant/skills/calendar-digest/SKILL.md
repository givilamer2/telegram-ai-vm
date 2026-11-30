---
name: calendar-digest
description: Write the morning brief and weekly review from local state files. Use at 07:30 or when the user asks for today's schedule, what needs attention, or a weekly summary.
surfaces: zeroclaw
always: false
---

# Calendar and digest

Read only from:

- `state/calendar.json` — synced events;
- `state/t3.json` — the latest sentinel snapshot;
- `state/aurora.json` — last aurora check;
- `state/notification-queue.json` — quiet-hours messages.

Never invent an event, time, or task.

## Morning brief (max 12 lines)

1. **Bold** one-line summary of the day.
2. Up to three time-bound items: `HH:MM` — title; flag conflicts.
3. Up to three tasks that need attention: **project** — status — 8-character
   thread code. Use an https PR/CI link only when one exists.
4. One optional suggestion: weather, aurora, or focus. Omit if nothing useful.

Use Europe/Oslo time. Use `•` bullets, never `-` lists or tables. Apply
`telegram-format`. No "Good morning" paragraph. Never paste `t3-thread://`.

## Weekly review (max 15 lines)

• Completed tasks and merged PRs.
• Open loops and blocked work.
• Next week's calendar highlights.
• Watcher health and T3 tasks that keep failing.
• Three suggested priorities.

## Rules

- All-day events: mention them once in the summary, not as timed items.
- If a section is empty, omit it.
- If the data is stale (last sync older than two hours), say so.
- Do not read secrets or include private calendar details that are not needed.
