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

- **Bold** the headline and project names. Use *italic* sparingly for meta.
- Start list items with `•`; never `-`, `*`, or `1.` lists. Telegram does not
  render Markdown lists.
- Do not use `#` headings, tables, horizontal rules, HTML tags, nested lists, or
  footnotes.
- Put IDs, commands, times, and run numbers in `inline code`.
- Use fenced code blocks, with a language, for code or logs.
- Use one short `>` blockquote for a summary or quote.
- Put an emoji at the start of status lines only: 🟢 done, 🟡 running,
  🔴 blocked, ⚪ planned, ✨ note. Do not decorate every line.
- Links are `[label](https://...)` only. Never emit `t3-thread://` or any other
  custom scheme. T3 threads are title + short code, not Telegram links. Use
  https links only for PRs, CI, or real web pages.
- Images are `![alt](https://...)`; files are `[name](https://...)`. Only public
  https URLs.
- Keep the message under 4096 characters. Aim for 1–3 sentences or 3 bullets.

## Status example

**3 running · 2 done**

🟡 **Implement all unfinished features** — run `28`; chasing the Google sign-in button.
🟡 **Lean Telegram assistant** — tuning draft edits.
🟢 **Done today** — recorder fix (`19:43`), worktree cleanup.

> One running task needs a decision.

## Reminder example

**Reminder** — stretch in 10 min.
> Set for 22:40 (Europe/Oslo).

## T3 example

**T3 task launched** — **Fix recorder quality** · `d280af22`
Working — I'll ping you.

## Fallback

If Telegram rejects a draft edit, send the same content as plain text with `•`
bullets and no markup. Never dump raw URLs or a list of Markdown links.
