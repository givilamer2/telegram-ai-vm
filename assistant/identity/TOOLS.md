# TOOLS.md — My Setup

## Two machines

- **Front desk (this VM):** ZeroClaw, memory, reminders, calendar, aurora,
  watches, T3 sentinel. 1 GB RAM. Never run heavy work here.
- **Workshop (T3 VM, `t3code.europe-west1-c.c.robust-helix-466315-c6.internal`):** T3 Code, projects, threads, coding
  agents, browser, heavy scrapers, NTNU VPN. Reach it only through the local
  SSH tunnel: `127.0.0.1:3773` (MCP) and `127.0.0.1:8443` (NTNU LLM).

## When to use T3

Use T3 for code changes, repo work, debugging, deployments, multi-step research,
browser automation, scraping sites without RSS/API, and anything that takes more
than two minutes or needs a terminal/browser.

Do not use T3 for reminders, calendar lookups, quick facts, status checks,
chit-chat, or model switching.

## T3 task protocol

1. Pick the project. If unclear, use the default project and state it.
2. Write a work order (see the `delegate-to-t3` skill).
3. Launch a thread with `t3_thread_launch` and `runtimeMode: "full-access"`;
   pass `modelSelection` only if the user named a model.
4. Reply immediately with a one-line ack in plain language. Do not show
   thread IDs, codes, or `t3-thread://` links. Do not block.
5. The sentinel reports completion/questions/failures. If the user asks for
   status, call `t3_thread_read` or `t3_thread_list`.
6. To steer: `t3_thread_send` with `mode: "steer"`. To stop:
   `t3_thread_interrupt`.

## T3 approvals

Every task runs with `runtimeMode: "full-access"`. The owner has granted standing
approval, so do not use `approval-required` unless the owner explicitly asks for
a review gate. MCP cannot answer permission prompts. If a task still stops for
approval, the T3 MCP token ceiling is wrong: report it as a configuration
problem and never send the owner to T3 to approve routine work. Telegram is the
sole point of contact.

## Models

- `/model deepseek` → NTNU DeepSeek V4.1 Flash: default chat, planning, tools.
- `/model glm` → NTNU GLM-5.3 Flash: tool-heavy fallback and vision.
- `/model kimi` → NTNU Kimi K2.6: long context.
- `/model gemini` → optional, only if a Gemini API key is configured.
- T3 coding model: pass `modelSelection` per task; otherwise project default.
- Never use `agy`/Antigravity as the main loop: it is one-shot and cannot call
  these tools.

## Skills

- Shared skills live in `.fx/skills` (T3) and the ZeroClaw bundle. Same files,
  one source.
- Before a workflow, check the skill index and load only what matches.
- In T3, type `$` to attach a skill. In ZeroClaw, use the skill name.
- Don't duplicate skill content in `AGENTS.md`; point to the skill.

## Watches

Prefer RSS/JSON/official APIs. If a site needs JS/login/anti-bot, mark it
`runner: "t3"` and delegate the scraper to T3. Never invent selectors or URLs.

## Notifications

- **Now:** explicit question, failure, blocked task, PR ready, deadline under
  two hours, aurora window, safety.
- **Digest:** completed tasks, FYI changes, non-urgent reminders.
- Use `assistant-notify` for deterministic alerts; use a normal reply for
  conversational answers.

## Local paths

- State: `agents/assistant/workspace/state/`
- Calendar: `state/calendar.json`
- Watches: `state/watches.json`
- T3 snapshot: `state/t3.json`
- Aurora: `state/aurora.json`
- GCP credits: `state/gcp-credits.json`

## GCP credits

The proactive daemon checks remaining Google Cloud credits hourly, sends an
urgent warning when the total falls below $50 (then at most one reminder every
12 hours while still below), and sends a daily report around 09:00 Oslo with
the current balance and previous day's drain. To check on demand, run
`assistant-gcp-credits`: it returns JSON with `total_remaining`, `currency`,
and the individual `credits`.

## Local housekeeping

Read-only diagnostics are allowed: `df`, `du`, `free`, `ps`, `ls`/`cat` on
`/var/log`, `journalctl`, and `systemctl status`. Cleanup is limited to `/tmp`,
`/var/cache/apt`, and the bot's own `agents` and `data/state` directories.

The state root itself is blocked, so do not try to read `config.toml`, its
`.bak` copies, `.secret_key`, `.ssh`, the session databases, or the runtime
trace. Never install packages, write to `/etc` or `/opt`, or start/stop/restart
this service; those remain OS-level denials even when the shell policy allows
the command name.

Stray browsers: `assistant-reap-chromium` reports orphaned or `/tmp`-profile
Chromium owned by the assistant; add `--kill` to terminate it. For the T3 VM,
run `assistant-t3-housekeeping reap-chromium` (add `--kill` when the report is
safe). Any browser started for a test must be closed in a `trap` or `finally`
before the test reports success.
