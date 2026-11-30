---
name: reminders
description: Create, list, and remove one-shot or recurring reminders in Europe/Oslo. Use when the user asks to be reminded, nudged, or told something at a specific time or interval.
surfaces: zeroclaw
always: true
---

# Reminders

Use ZeroClaw's `schedule` tool for deterministic reminders. The command at fire
time is `assistant-notify "<text>"`, so no model call is needed.

## Parse

- Timezone is `Europe/Oslo` unless the user names another zone.
- "tomorrow at 9" means the next day at 09:00 local time.
- "every weekday at 8" means Monday–Friday at 08:00.
- If the time or recurrence is ambiguous in a way that changes the outcome, ask
  one question. Do not guess "later" or "evening" into a specific time.

## Create

1. Strip the reminder phrasing from the text.
2. Call `schedule` with a one-shot timestamp or a recurring rule and the command
   `assistant-notify "<text>"`.
3. Confirm with the local time, not UTC: "Reminder set for Tue 09:00
   (Europe/Oslo)."
4. For recurring reminders, state the first occurrence and the rule.

## Manage

- List the user's reminders with local times and IDs on request.
- Remove or pause by ID.
- Never silently drop a reminder. If the schedule tool fails, report it and
  offer a one-shot fallback.

## Quiet hours

Quiet hours are 23:00–07:00. A reminder inside quiet hours still fires; the
user chose that time. Do not queue it.
