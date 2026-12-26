# ZeroClaw assistant runtime

This is the Oracle front desk: ZeroClaw in k3s, T3 Code on the fast VM, and one
outbound SSH tunnel between them. The deployment manifests live in
`givilamer2/oracle-vm`; the legacy Copilot bridge and GCP deploy jobs remain
disabled in this repository.

## What runs where

| Host | Process | Purpose |
|---|---|---|
| Oracle VM | `telegram-assistant` pod | ZeroClaw daemon, Telegram, memory, tools, MCP client |
| Oracle VM | `stream` sidecar | Paces streamed Telegram draft edits (throttle, cap, 429 stop) |
| Oracle VM | `reactions` sidecar | Keeps the acknowledgement reaction on inbound Telegram messages |
| Oracle VM | `proactive` sidecar | T3 sentinel, calendar sync/alerts, aurora, watches |
| Oracle VM | `tunnel` sidecar | SSH forwards `127.0.0.1:3773` (T3 MCP) |
| Oracle VM | backup CronJob | Nightly state backup |
| T3 VM | T3 Code | Projects, threads, coding agents, PRs, browser scrapers |
| T3 VM | `assistant-t3-query` | Forced-command SSH helper for the sentinel |
| T3 VM | `assistant-gcp-credits.mjs` | Reads the Cloud Console credit balance for the hourly GCP credit watch |

The Oracle VM does not run a VPN client, browser, or Docker. GitHub Copilot
authentication uses the provider's device flow and its credentials are cached
on the assistant's persistent state volume.

## Prerequisites

- The free VM is Debian/Ubuntu with `systemd`, `python3`, and `ssh`.
- The T3 VM is reachable at `t3code.europe-west1-c.c.robust-helix-466315-c6.internal`
  (same-VPC internal DNS, `10.132.0.2`; its external IP is ephemeral) and has
  T3 Code running.
- A scoped T3 MCP bearer token (command below).
- The old bridge's Telegram token and owner ID can be migrated from
  `/var/lib/codex-telegram/` on the first install.

## First install, without cutover

Extract a release tarball (it contains `assistant/` and `zeroclaw`) and run:

```bash
sudo bash assistant/install.sh
```

If ZeroClaw is already installed, a repo checkout works too:

```bash
sudo env ZEROCLAW_BIN=/usr/local/bin/zeroclaw bash assistant/install.sh
```

This installs ZeroClaw, the Python venv, scripts, identity files, skills, and
systemd units. It does **not** stop the old bridge.

It creates:

```text
/etc/telegram-assistant/secrets.env       0600
/var/lib/telegram-assistant/.ssh/t3_tunnel
/var/lib/telegram-assistant/.ssh/t3_query
/var/lib/telegram-assistant/agents/assistant/workspace/
```

It prints the two public keys. On the T3 VM, run:

```bash
sudo bash assistant/t3/install.sh \
  --tunnel-pub /path/to/t3_tunnel.pub \
  --query-pub /path/to/t3_query.pub \
  --projects "/home/givilamer2/telegram-ai-vm /home/givilamer2/ntnu-campus-ai-studio /home/givilamer2/.t3/scratch"
```

That installs the forced-command wrapper, creates the outbox, and adds
`authorized_keys` entries with `permitopen` / `command=` restrictions. It also
installs `/usr/local/bin/assistant-notify-finding`, which bug-bounty agents
call after Gemini Neon review to queue a concise Telegram alert (severity,
target, one-line title, GitHub report link, plus either estimated/cumulative
bounty or the non-claimable reason) when they verify a new finding; it only
accepts `--repo bug-bounty`. Claimable alerts need `--claimable yes
--bounty-estimate >0` with evidence under `<scope>/claimable/` or
`<scope>/submitted/`; non-claimable/in-review alerts need `--claimable no
--reason ...` with evidence under `<scope>/to_review/`, `<scope>/non-claimable/`
or `<scope>/submitted/` (to-review evidence renders `🔎 In review` instead of
`❌ Non-claimable`). Finding folders must start with a unique positive integer
bug ID (`0007-...`); the helper rejects unnumbered folders and duplicate IDs,
stores the integer `bug_id`, and renders `🐛 **Bug #N**` at the top of every
alert. Submitted alerts require/auto-detect a submission URL
(`--submission-url` or `submission.md`/JSON) and show the Submission link plus
the Report link. It tracks
claimable estimates in `~/.assistant/finding-bounties.json` (stable across
folder moves), writes one atomic JSON item to `~/.assistant/outbox/`, and the
sentinel forwards it within a minute. Auto-generated links require the report
to be pushed to `main`. T3 thread state notifications are off by default
(`T3_THREAD_NOTIFICATIONS=0`); only outbox alerts are forwarded.

`t3-projects.json` must list every project the bot launches tasks in, plus
`~/.t3/scratch` for no-project tasks. The sentinel only polls those paths, so a
missing entry means the bot never gets that task's completion notice.

Issue the full-access MCP token on T3, as the T3 user:

```bash
python3 assistant/t3/mint-mcp-token.py --output ~/.assistant/t3-mcp-token
```

A plain `t3 auth session issue` token is capped at `approval-required`, even
with `--subject mcp-client`. Tasks launched with it stop for a human in the T3
UI. The mint script issues the session through the CLI, adds the
`rtc: "full-access"` ceiling T3 uses for MCP callers, and writes the token
`0600` without printing it. Revoke the session later with
`t3 auth session revoke <sessionId>`; the script prints the ID.

Install the token on the Telegram VM as `T3_MCP_TOKEN`, or store it as the
GitHub Actions secret and use the token workflow:

```bash
gh secret set T3_MCP_TOKEN < ~/.assistant/t3-mcp-token
```

Put it in the bot's secrets file:

```bash
sudoedit /etc/telegram-assistant/secrets.env
```

Required values:

```sh
TELEGRAM_BOT_TOKEN='...'
T3_MCP_TOKEN='...'
OWNER_ID='123456789'
CALENDAR_ICS_URLS=''          # optional; or use calendars.json
ASSISTANT_BACKUP_BUCKET=''    # optional, e.g. gs://bucket/assistant
```

Calendar feeds are read-only Google Calendar secret ICS URLs. Put them in
`/etc/telegram-assistant/calendars.json`:

```json
[
  {"name": "Personal", "url": "https://calendar.google.com/calendar/ical/.../basic.ics"}
]
```

Watches live in
`/var/lib/telegram-assistant/agents/assistant/workspace/state/watches.json`.
Start from `config/watches.example.json`.

Then cut over:

```bash
sudo bash assistant/install.sh --cutover
```

The installer preflights the T3 query key and T3 MCP before it
stops `codex-telegram.service`. It then masks the legacy unit: the VM's stale
GCP `startup-script` otherwise tries to re-enable and restart the old bridge on
every boot. On failure the installer restores and unmasks the old bridge.

Rollback:

```bash
sudo bash assistant/install.sh --rollback
```

Rollback unmasks the legacy unit and restores the unit file that the mask moved
to `codex-telegram.service.disabled`.

## CI/CD

The `assistant-build` job runs on every PR and main push:

- Python unit tests
- shared-skill validation
- shell/Python syntax and ShellCheck
- pinned ZeroClaw download + SHA-256 check
- release tarball artifact

The `deploy-assistant` job runs on `main` only when the repository variable
`ASSISTANT_DEPLOY` is `true`. It copies the tarball through IAP, extracts it,
and runs `install.sh --cutover`. The old bridge deploy is skipped automatically
when `ASSISTANT_DEPLOY=true`.

Set `ASSISTANT_DEPLOY=true` only after the keys and secrets above are in place.
The deploy rolls back to `codex-telegram` if the new service is unhealthy.

## Telegram reactions

ZeroClaw 0.9.0 adds one of its fixed acknowledgement emoji (⚡️ 👌 👀 🔥 👍) to
an incoming Telegram message, then clears it when the turn finishes. The pinned
config schema exposes only `ack_reactions` (on/off); there is no retention or
emoji setting. To keep the reaction, the rendered config sets
`ack_reactions = false`, and `telegram-assistant-reactions.service` tails
ZeroClaw's structured runtime trace and calls the Bot API `setMessageReaction`
with the same emoji pool. Nothing clears it after the reply, so the reaction
stays on the user's message.

The watcher reads the trace from
`/var/lib/telegram-assistant/data/state/runtime-trace.jsonl` and the bot token
from the existing `/etc/telegram-assistant/secrets.env`. Override the trace path
with `ASSISTANT_RUNTIME_TRACE` in the service environment if the ZeroClaw data
directory changes. No new secret or user-facing setting is required.

## Streaming replies

ZeroClaw's `stream_mode = "partial"` sends the first draft immediately and
edits it as model text arrives. The rendered config routes Telegram Bot API
calls through `telegram-assistant-stream.service`
(`assistant/scripts/telegram_stream_proxy.py`) so a long reply cannot flood
Telegram with edits. The filter allows one interim edit per chat every 1.5
seconds, caps interim edits at 20 per message, and stops interim edits after a
429. Final edits always pass unchanged, including ZeroClaw's HTML parse mode,
so the last visible text is the complete reply; error paths replace the draft
with ZeroClaw's error message instead of leaving it truncated.

Settings live in `/etc/telegram-assistant/telegram-stream.json`, seeded from
`config/telegram-stream.example.json` on first install and preserved on later
upgrades. Set `"enabled": false` there and restart the stream service to
forward every edit without pacing. The proxy binds to `127.0.0.1:8082` only.

## Models

Default: GitHub Copilot GPT-4.1, using ZeroClaw's native Copilot provider and
GitHub OAuth device flow. On first use, the pod logs a GitHub verification URL
and one-time code; authorize it with an account that has Copilot access. The
provider caches short-lived API credentials under the persistent assistant
state, so authorization survives pod restarts. Copilot also handles vision
requests; no extra provider key or VPN tunnel is needed.

T3 coding models are chosen per task via `modelSelection`; otherwise T3 uses the
project default.

## GCP trial credits watch

`telegram-assistant-proactive` runs `gcp_credits.py` hourly. It calls the T3
query key with `gcp-credits`; on T3, `/usr/local/bin/assistant-gcp-credits.mjs`
opens the Cloud Console Billing Credits page in the signed-in Chrome session
(CDP `127.0.0.1:9319`; it starts Chrome on the `songgen-xvfb` display `:99` if
the endpoint is down), captures the page's `creditsQuery` response, closes the
tab, and returns the active credits. The public Cloud Billing API does not
expose remaining credit balances, so the signed-in browser session is the data
source. The helper is installed by `assistant/t3/install.sh`; rerun that on T3
after pulling changes.

The check sums active credits in the billing currency (SGD), records the result
in `state/gcp-credits.json`, appends each hourly balance to
`state/gcp-credits-history.json` (14 days), and sends one urgent Telegram
warning when the total drops below **$50**, then at most one reminder every
**12 hours** while it stays below. It re-arms when the total returns above $50.
Tune with `GCP_CREDITS_THRESHOLD` and `GCP_CREDITS_COOLDOWN_MINUTES` in the
proactive service environment. The bot can also check on demand with
`assistant-gcp-credits` on the free VM; it prints the raw JSON.

At the first check at or after **09:00 Europe/Oslo**, once per local day, it
also sends a daily report with the current balance, each credit's remaining
value, and the **previous day's drain** (current total compared with the
history sample nearest 24 hours earlier). The first daily report is sent once
24h of history exists, so after a fresh install it starts the next morning.
Tune the hour with `GCP_CREDITS_REPORT_HOUR` and keep more history with
`GCP_CREDITS_HISTORY_DAYS`.

If the Google session expires, the check fails and logs to
`journalctl -u telegram-assistant-proactive`, without sending a false warning.
Sign the Chrome profile on T3 back into Google Cloud to restore it.

## Skills

`assistant/skills/<name>/SKILL.md` is the shared source. On the free VM it is
mounted as the agent's `skills` directory. On T3, the same folders are symlinked
into each project's `.fx/skills/` (T3's native root). T3's `$` menu can attach a
discovered skill to any provider thread.

`surfaces` scopes a skill: `zeroclaw` is front-desk only, `t3` is workshop only,
`zeroclaw, t3` is shared. The T3 installer links only `t3` skills.

Rules:

- `SKILL.md` frontmatter needs `name`, a routing `description`, and `surfaces`.
- `always: true` is for policy skills; everything else loads on demand.
- Bot-launched T3 threads have no human to press `$`; the work order must name
  the skill or include its instructions.
- Validate with `python3 assistant/scripts/validate_skills.py`.

## Troubleshooting

```bash
systemctl status telegram-assistant telegram-assistant-reactions \
  telegram-assistant-tunnel telegram-assistant-proactive
journalctl -u telegram-assistant -n 100 --no-pager
/opt/telegram-assistant/venv/bin/python \
  /opt/telegram-assistant/scripts/healthcheck.py
/usr/local/bin/zeroclaw --config-dir /var/lib/telegram-assistant channel doctor
/usr/local/bin/zeroclaw --config-dir /var/lib/telegram-assistant doctor
```

Common failures:

- **T3 MCP 401**: regenerate the token and re-render config.
- **T3 query denied**: the query public key is missing or lacks the forced
  command; rerun `assistant/t3/install.sh`.
- **GCP credit check failed**: the signed-in Chrome at `127.0.0.1:9319` on T3
  is missing or its Google session expired; open the Cloud Console credits page
  in that profile, or check `journalctl -u telegram-assistant-proactive`.
- **Copilot authentication required**: inspect
  `kubectl -n telegram-assistant logs deploy/telegram-assistant -c zeroclaw`
  for the GitHub device verification URL/code, then complete authorization
  with an account that has Copilot access.
- **Telegram conflict**: the old container is still polling; stop
  `codex-telegram.service` before cutover.
- **Free VM OOM**: check `systemd-analyze` / `journalctl -k`; the bot is capped
  at 300 MB, the proactive daemon at 120 MB, the tunnel at 32 MB.
- **`missing field tool_call_id` 400**: the live process accumulated a
  tool-result message with no call id, so every later turn replays the invalid
  request. Restart `telegram-assistant.service` to clear the in-memory history;
  the SQLite transcript itself is valid. The rendered config uses
  `kind = "openai-compatible"` so the adapter repairs the next occurrence.

## Security

- No public inbound ports. Telegram long polling; gateway on `127.0.0.1:7788`.
- T3 tunnel key: forwarding only, `permitopen` to two destinations.
- T3 query key: forced command only.
- MCP token: orchestration scopes, 90-day expiry.
- Secrets: `/etc/telegram-assistant/secrets.env`, mode 0600.
- Rendered `config.toml` also contains the tokens; mode 0600, excluded from
  backups.
- The shell policy allows read-only diagnostics and cleanup commands, but the
  service is an unprivileged user with `NoNewPrivileges` and
  `ProtectSystem=strict`. `apt-get clean`, `journalctl --vacuum`, and
  `docker system prune` still need root or extra group access, so they are
  expected to fail; the policy change does not grant those privileges.
- `assistant-reap-chromium` reports Chromium processes owned by the assistant;
  `--kill` terminates orphaned or `/tmp`-profile browsers. The same reaper is
  installed on T3 and reached with `assistant-t3-housekeeping reap-chromium`.
  Browser tests must close their process in a `trap`/`finally`.
- Custom code runs on T3, not on the free VM.
- `config/tools-policy.json` is generated from the current T3 88-tool list.
  Regenerate it after a T3 upgrade so new tools do not get auto-admitted.
