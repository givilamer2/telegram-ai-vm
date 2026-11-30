---
name: telegram-format
description: Format every Telegram reply with Telegram-supported rich text, compact status blocks, safe https links, emoji, code, quotes, and media instead of generic Markdown.
surfaces: zeroclaw
always: true
---

# Telegram formatting

The Telegram channel sends Markdown. Unsupported syntax or custom URL schemes
make Telegram reject the message and fall back to raw plain text.

## Rules

- Lead with the outcome in plain language: what happened, what it means, what
  comes next.
- Translate tool output. Never show run IDs, thread IDs, paths, logs, status
  codes, model names, commit hashes, or raw URLs unless the user asks.
- **Bold** the headline and project names. Use *italic* sparingly for meta.
- Start list items with `•`; never `-`, `*`, or `1.` lists. Telegram does not
  render Markdown lists.
- Do not use `#` headings, tables, horizontal rules, HTML tags, nested lists, or
  footnotes.
- Use `inline code` only for a command or time the user actually needs.
  Hide IDs, run numbers, paths, and status codes unless asked.
- Use fenced code blocks, with a language, only when the user asks for code
  or a log.
- Use one short `>` blockquote for a summary or quote.
- Put an emoji at the start of status lines only: 🟢 done, 🟡 running,
  🔴 blocked, ⚪ planned, ✨ note. Do not decorate every line.
- Links are `[label](https://...)` only. Never emit `t3-thread://` or any other
  custom scheme. Don't show thread IDs or codes; mention the task by name.
  Use https links only when they are useful to the user (PR, CI, a real page).
- Images are `![alt](https://...)`; files are `[name](https://...)`. Only public
  https URLs.
- Keep the message under 4096 characters. Aim for 1–3 sentences or 3 bullets.

## Status example

**Two things are done; three are still moving.**

• The Google sign-in is the one I'm focused on.
• The recorder fix and the cleanup are finished.

I'll ping you when the rest land.

> One of them needs your call.

## Reminder example

**Reminder** — stretch in 10 minutes.
> Set for 22:40 (Europe/Oslo).

## T3 example

**On it** — I'm fixing the recorder quality.
I'll let you know when it's done.

## Fallback

If Telegram rejects a draft edit, send the same content as plain text with `•`
bullets and no markup. Never dump raw URLs or a list of Markdown links.
