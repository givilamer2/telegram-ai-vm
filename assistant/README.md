# Outbound-only Telegram relay runtime

This is the Oracle outbound Telegram relay: the deterministic proactive worker
in k3s sends one-way alerts and watches; T3 Code runs on the fast VM. The
deployment manifests live in `givilamer2/oracle-vm`; the legacy Copilot bridge
and GCP deploy jobs remain disabled in this repository.

## What runs where

| Host | Process | Purpose |
|---|---|---|
| Oracle VM | `telegram-assistant` pod (`proactive`) | T3 sentinel/outbox, calendar sync/alerts, aurora, watches, GCP credit alerts; no Telegram listener or agent |
| Oracle VM | `telegram-assistant` pod (`t3-chat-bridge`) | Owner DM bridge to the Chief of Staff thread + single pinned attention dashboard; strict 3-category Telegram allowlist; tracks sent message ids for local `/clear` |
| Oracle VM | `telegram-assistant` pod (`gcp-credits` sidecar) | Headless Chromium + signed-in Cloud Console session for the primary account; serves `GET /credits` on pod loopback `127.0.0.1:9320` |
| Oracle VM | `telegram-assistant` pod (`gcp-credits-secondary` sidecar) | Headless Chromium + signed-in Cloud Console session for the second account; serves `GET /credits` on pod loopback `127.0.0.1:9322` |
| Oracle VM | `telegram-assistant` pod (`web`) | Public dark status dashboard + admin-only schedule controls on port `8080` (`/`, `/healthz`, `/api/status`, `/manage`); no secrets mounted |
| Oracle VM | backup CronJob | Nightly state backup |
| T3 VM | T3 Code | Projects, threads, coding agents, PRs, browser scrapers |
| T3 VM | `assistant-t3-query` | Forced-command SSH helper for T3 thread/outbox state only |

The Oracle VM does not run host Docker or a host VPN client; app containers run
in k3s. GitHub Copilot authentication uses the provider's device flow and its
credentials are cached on the assistant's persistent state volume.

## Prerequisites

- The free VM is Debian/Ubuntu with `systemd`, `python3`, and `ssh`.
- T3 Code runs on the fleet dev host (`t3spot`) and is reached through the T3
  MCP endpoint; the assistant pod needs no direct host SSH.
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
installs `/usr/local/bin/assistant-notify-finding`. Owner directive
2026-12-27: Telegram alerts are **submitted-only**. The helper is called only
after a finding has actually been submitted and is under `<scope>/submitted/`;
non-submitted claimable, non-claimable, candidate, and in-review evidence paths
are skipped with no outbox item. It queues a concise alert (severity, target,
one-line title, GitHub report link, estimated/cumulative bounty) and only
accepts `--repo bug-bounty`. Submitted alerts require/auto-detect a submission
URL (`--submission-url` or `submission.md`/JSON) and show the Submission link
plus the Report link. Finding folders must start with a unique positive integer
bug ID (`0007-...`); the helper rejects unnumbered folders and duplicate IDs,
stores the integer `bug_id`, and renders `🐛 **Bug #N**` at the top of every
alert. It tracks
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

Install the token on the Telegram VM as `T3_MCP_TOKEN` in the bot's secrets
file:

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

## Build and deploy

GitHub Actions is retired; the old deploy workflow file is kept only as a
historical reference and must not be triggered. Verify locally (unit tests,
`py_compile`, shell syntax) before pushing.

Production runs on Oracle VM `k3s` and is reconciled by Flux from
`givilamer2/oracle-vm`. Build and push the `linux/arm64` image on `t3spot`
from the `assistant/` build context, then update the `telegram-assistant`
image tags in `oracle-vm` and push; Flux rolls out the new digest. The legacy
`assistant/install.sh` tarball/IAP flow and root `*.mjs` bridge are inactive.

## Outbound-only Telegram relay

The active k3s deployment runs the `proactive` container plus the dedicated
`gcp-credits` and `web` sidecars in the same pod. The rendered Telegram channel
keeps `enabled = false`, so ZeroClaw never starts a Telegram listener, never
polls `getUpdates`, and never replies to inbound messages. There is no
interactive agent, stream proxy, or reaction watcher in the pod.

`proactive` runs the deterministic T3 outbox sentinel, calendar sync/alerts,
aurora checks, watches, and the GCP credit watch. Those jobs write durable
items to `state/attention.json`. The `t3-chat-bridge` sidecar maintains **one
single pinned live dashboard** in the owner DM (created/edited in place every
refresh; default on) and sends only allowlisted push alerts. Routine "all
clear" chatter and background reports are suppressed by default.

Telegram visibility is a strict allowlist of three owner-facing categories:

- **Unplanned usage resets** — unexpected/anomalous provider usage resets.
- **2FA login** — portal sign-in/verify gates, CAPTCHA/Turnstile, and GCP
  account session errors.
- **Quota bucket open** — a quota bucket/cap or submission slot opening up for
  submission.

Everything else in `attention.json` — including bounty approvals, routine
`♻️ Quota reset` timers, proactive job failures, generic errors/FYI, low GCP
credit warnings, decisions/blockers, calendar reminders, and updates — stays
available to the web tracker but is never rendered on the Telegram dashboard
or pushed. Resolved items disappear on the next reconciliation/edit; an
allowlisted urgent item is pushed at most once per fingerprint across
refreshes and restarts. The dashboard also renders the live **GCP Credit
Burn** block when `state/gcp-credits.json` exists.

`assistant-notify` now records an attention item through `scripts/attention.py`
(`state/attention.json`, locked and atomic 0600). Legacy direct delivery via
`zeroclaw channel send` remains available with `ASSISTANT_NOTIFY_MODE=direct`,
`ASSISTANT_NOTIFY_DIRECT=1`, or `assistant-notify --direct`. The
`attention.py` CLI also supports `upsert`, `resolve`, `clear`, `list`,
`render`, and `notify`; `notify` defaults non-urgent items to a 24h TTL and
suppresses routine all-green text unless `--force` is passed.

Key bridge environment flags:

- `T3_BRIDGE_DASHBOARD_ENABLED` / legacy `T3_CHAT_BRIDGE_DASHBOARD` controls
  the single pinned dashboard (default `1`; set `0` to disable).
- `T3_BRIDGE_DASHBOARD_PIN` / legacy `T3_CHAT_BRIDGE_DASHBOARD_PIN` controls
  pinning that dashboard (default `1`).
- `T3_CHAT_BRIDGE_ATTENTION_ALERTS=0` disables push alerts for the three
  allowlisted categories (default `1`).
- `T3_CHAT_BRIDGE_DASHBOARD_INTERVAL` sets the dashboard refresh interval
  (default `5` seconds).
- `ATTENTION_TRACKER_URL` points at the tracker `/api/board` JSON endpoint
  (for example `http://bug-tracker.bug-tracker.svc.cluster.local/api/board`);
  when set, the bridge reconciles tracker approvals and login/verify gates into
  the attention store. `ATTENTION_TRACKER_PUBLIC_URL` overrides the public
  tracker link (default `https://tracker.jiaqiz.duckdns.org`).
- `T3_CHAT_BRIDGE_ATTENTION_FILE` / `ATTENTION_STATE_FILE` override the shared
  store path (default: sibling `attention.json` of the bridge state file).
- `HORIZON_NEWS_TELEGRAM=1` opts back into the old direct Horizon briefing
  message; default is web only (`/news`).
- `GCP_CREDITS_DAILY_REPORT=1` opts back into the legacy daily credit report;
  default is suppressed (only allowlisted login/reset/quota-open items and the
  dashboard credit burn block are shown).
- `T3_THREAD_NOTIFICATIONS=1` remains the legacy immediate thread callback
  switch for non-bridge callers; the attention store is reconciled from thread
  snapshots regardless.

The legacy `telegram_stream_proxy.py` and `telegram_reactions.py` scripts remain
for reference but are not part of the active relay deployment.

### Bidirectional owner DM bridge

The `t3-chat-bridge` sidecar (`scripts/t3_chat_bridge.py`) adds a minimal
deterministic bridge from the owner's Telegram private DM to the Chief of
Staff T3 Code thread:

- **Inbound:** long-polls `getUpdates`, accepts only the owner's private DM
  (`OWNER_ID` from `secrets.env`, strict chat/user allowlist), deduplicates by
  `update_id`, and calls `t3_thread_send` with `mode="auto"` and
  `clientRequestId=tg-<update_id>`. Phase 1 handles text only; media messages
  receive a brief phase-2 notice.
- **Outbound:** polls `t3_thread_read` for completed local
  `assistant_message` items only (never tool calls, reasoning, user messages,
  or subagent chatter), seeds the cursor to the current latest thread item on
  first start or thread repoint, chunks replies for Telegram's 4096-character
  limit, renders Markdown entities with plain-text fallback, and retries
  transient Telegram 429/5xx responses. Replies are sent as plain messages
  with no inline buttons; legacy dead `chat:settle` / `chat:d:*` callback taps
  are answered with a short "Removed" toast without forwarding to T3. Routine
  all-green status replies are suppressed locally instead of forwarded.
  Incoming owner chat `message_id`s and bridged bot reply `message_id`s are
  tracked with timestamps in `exchange_messages` so `/clear` can delete both,
  separate from the pinned dashboard and standalone owner cards/media queued
  through `owner-card-outbox.json`. Replies are always plain messages (no
  inline buttons); the retired `/settle` flow is gone and `/settle` text is
  forwarded to T3 like any other message.
- **Single pinned dashboard:** the bridge maintains one pinned live dashboard
  message in the owner DM (no multi-card batches). It renders only the three
  allowlisted categories (`Unplanned usage resets`, `2FA login`, `Quota bucket
  open`), the **GCP Credit Burn** block when credit state is available, and an
  `Updated ... UTC` timestamp; login items link `Sign in` directly to their real
  target URL and never fall back to the tracker. If nothing is allowlisted the
  dashboard shows a single `<b>All clear</b>` body. The content hash skips
  Telegram API calls when unchanged; otherwise it edits the same message in
  place with web-page previews disabled. If the message is missing or cannot be
  edited (`400`), it creates and pins a fresh one. `message is not modified` is
  treated as a successful no-op. Push alerts using the same allowlist are sent
  once per urgent item fingerprint. On startup the bridge idempotently retires
  any legacy multi-card `card_messages` (unpin + delete best-effort, keeping a
  valid standalone `dashboard_message_id`, preserving standalone history in
  `sent_messages`, and suppressing old alert bursts). Legacy leftover `Settled`
  chat cards from the removed settle flow are also deleted once on startup
  (benign 400s ignored), removed from `sent_messages`, and cleared from state.
- **`/status`:** local exact command (optional `@botname`), never forwarded to
  T3 and never flips `active_channel`. It deletes the owner's command message
  when `<48h`, retires legacy cards if present, best-effort syncs the tracker
  with a bounded timeout (falling back to cached `attention.json`), and
  creates/refreshes the single pinned dashboard in place without sending a
  multi-card batch or duplicate alerts.
- **BotFather commands:** on startup the bridge best-effort registers
  `setMyCommands` (`status`, `clear`, `start`) for the Telegram
  command menu; failures are non-fatal and logged cleanly.
- **`/clear`:** intercepted locally in the bridge and never forwarded to T3 or
  logged as message text. It deletes tracked dashboard and legacy card
  messages, tracked bot messages, and tracked incoming owner chat messages sent
  within Telegram's 48-hour window (bounded parallel; benign 400 errors such as
  `message can't be deleted` / `message to delete not found` are pruned and
  older messages are skipped), attempts to delete the recent command message
  itself, clears exchange/card/dashboard/sent-message state, and resends exactly
  one fresh pinned dashboard with a concise clear notice (or a plain fallback
  notice if the dashboard is disabled). Messages older than 48h are skipped
  (Telegram cannot delete them).
- **`/start`:** intercepted locally (including `@botname` and deep-link
  arguments, case-insensitive), never forwarded to T3, never changes
  `active_channel`; it deletes the command message and old tracked messages
  best-effort, clears chat state, and sends one fresh pinned dashboard (or
  concise help text when the dashboard is disabled).
- **State:** `telegram_offset`, `outbound_thread_id`, `outbound_cursor`,
  `seen_item_ids`, `dashboard_message_id`/`dashboard_last_hash` (single pinned
  dashboard pointer), `exchange_messages` (`message_id`, `sent_at`,
  `direction`), `callback_tokens`, `dismissals` (incident-scoped by content
  fingerprint), legacy `card_messages` (retired on startup), and bounded
  `sent_messages` (`message_id` + timestamp, last 200) are stored atomically
  in `state/t3-chat-bridge.json` (mode 0600) on `/var/lib/telegram-assistant`
  (uid 994). Legacy state files missing the newer keys load cleanly with
  empty `exchange_messages` collections; legacy `settled_messages` entries are
  loaded only for the idempotent startup cleanup and then cleared. Health
  status is written to `/tmp/t3-chat-bridge-health.json` for probes.
- **Repoint:** update `T3_MCP_URL` and `T3_THREAD_ID` in the `oracle-vm`
  Deployment; the changed thread id triggers a fresh cursor seed without
  replaying history. Attachments and voice notes are phase 2.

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

`proactive` runs `gcp_credits.py` hourly against the `GCP_CREDITS_TARGETS`
JSON list. The deployment configures two local sidecar endpoints on the shared
pod loopback: the primary account at `http://127.0.0.1:9320/credits` and the
second account at `http://127.0.0.1:9322/credits` (legacy single-target
`GCP_CREDITS_URL` still works as a fallback). Each sidecar runs headless
Chromium (`chromium-headless-shell`) with its own persistent signed-in Cloud
Console profile mounted at `/var/lib/gcp-credits/profile` and
`/var/lib/gcp-credits/profile-second` on Oracle, using CDP ports `9319` and
`9321` respectively. On request each opens the Cloud Console Billing Credits
page in a temporary tab, captures the page's `creditsQuery` response, closes
the tab, and returns the normalized active credits. The public Cloud Billing
API does not expose remaining credit balances, so the signed-in browser
sessions are the data source. No T3 host or SSH key is involved in the credit
check.

The check records each account's active credits in its own billing currency in
`state/gcp-credits.json` (the primary account is SGD and the second account is
EUR, so mixed currencies are never summed together). When accounts share one
currency it combines them and appends the hourly combined balance to
`state/gcp-credits-history.json` (14 days); with mixed currencies it stores
per-currency totals in the history samples and the dashboard charts each
currency separately. Alerts trigger when the combined same-currency total drops
below **$50**, or in mixed currency mode when any single account falls below
**50 in its own currency**, then at most one reminder every **12 hours** while
it stays below. It re-arms when balances recover. If one account's session is
unavailable, the known balances remain visible and logged, history/alerts are
held back to avoid a false low-credit warning, and the dashboard shows the
per-account error until the profile is signed in again. Tune with
`GCP_CREDITS_THRESHOLD` and `GCP_CREDITS_COOLDOWN_MINUTES` in the proactive
service environment. The `assistant-gcp-credits` wrapper inside the pod prints
the primary sidecar JSON.

Each hourly check also appends per-account timestamped balances to
`state/gcp-credits-snapshots.json` (14-day retention), even when another
account is signed out, so the pinned dashboard's **GCP Credit Burn** line can
compute a rolling daily burn rate. The burn rate uses a rolling up-to-7-day
window with the actual elapsed span between the earliest and latest valid
snapshot; fewer than 24 hours of history shows `collecting`. Balance top-ups
are ignored for spend (only positive balance drops are summed, so burn is
never negative), and the runway verdict compares projected depletion against
the earliest active credit expiry using that earliest bucket's remaining
balance while noting any later-expiring amount; zero balances render
`depleted`. Missing or corrupt snapshot files degrade gracefully to
`collecting` (or omit the block if no live state exists). Legacy combined
history files remain readable as a fallback for single-account currencies.

At the first check at or after **09:00 Europe/Oslo**, once per local day, it can
send a daily report with the current balance, each credit's remaining value,
and the **previous day's drain** (current total compared with the history sample
nearest 24 hours earlier). Routine daily reports are suppressed by default in
attention mode; set `GCP_CREDITS_DAILY_REPORT=1` to opt back into
the legacy report. Tune the hour with `GCP_CREDITS_REPORT_HOUR` and keep more
history with `GCP_CREDITS_HISTORY_DAYS`.

If the Google session expires, that account's check fails and logs in the
`proactive` container without sending a false low-balance warning; the pinned
dashboard shows a `2FA login` sign-in item until the account recovers. Sign the
persistent Chrome profile (`/var/lib/gcp-credits/profile` or
`/var/lib/gcp-credits/profile-second` on Oracle) back into Google Cloud to
restore it.

### Declarative zero-Chrome API mode (opt-in)

Set `GCP_CREDITS_CONFIG_PATH` (or `GCP_CREDITS_CONFIG_JSON`) to a JSON config
kept outside this repository (for example a ConfigMap or an entry in
`telegram-assistant-secrets` `secrets.env`) to run accounts without headless
Chrome. Per-account `mode` selects `scraper` (default), `bigquery`, or `api`
(the zero-Chrome GCP REST mode, which requires a `bigquery` source). Accounts
can be migrated one at a time; scraper accounts keep using the existing
sidecar endpoints.

```json
{
  "version": 1,
  "mode": "scraper",
  "accounts": [
    {
      "id": "primary",
      "label": "Primary",
      "mode": "bigquery",
      "billing_account": "<BILLING_ACCOUNT_ID>",
      "project": "<PROJECT_ID>",
      "currency": "SGD",
      "bigquery": {
        "project": "<PROJECT_ID>",
        "job_project": "<JOB_PROJECT_ID>",
        "dataset": "billing_export",
        "table": "gcp_billing_export_v1_<BILLING_ACCOUNT_ID_SANITIZED>"
      },
      "grants": [
        {
          "id": "trial",
          "display_name": "Free trial credit",
          "value": 300.0,
          "remaining": 120.0,
          "remaining_at": "2027-01-01T00:00:00Z",
          "start_time": "2026-11-01T00:00:00Z",
          "end_time": "2027-02-01T00:00:00Z",
          "match": {"name": "Free trial credit"}
        }
      ]
    }
  ]
}
```

The public Cloud Billing API (`billingAccounts.get/list`, projects) and Cloud
Billing Budgets API only expose account metadata and budget configuration; they
do not expose promotional/trial credit remaining balances or expiry dates (the
Cloud Console `creditsQuery` response is an internal GraphQL endpoint). BigQuery
billing export exposes per-line-item credit consumption (`credits.id`,
`.name`, `.full_name`, `.type`, `.amount`), not remaining balances or
expiries. Each declarative grant therefore carries its original `value`,
expiry (`start_time`/`end_time`), captured baseline `remaining` at
`remaining_at` (or `baseline_at`), and a `match` filter; each check subtracts
live credit consumption since that baseline from the BigQuery export.
Remaining balances are clamped at zero and capped at `value`. The existing
per-account snapshot burn-rate, multi-expiry bucket, alert, and pinned
dashboard rendering logic applies unchanged. Accounts in `api`/`bigquery` mode
never create `gcp-credits-login-*` 2FA login items, and reconcile stale login
items away once healthy.

`bigquery.job_project` is optional and defaults to `bigquery.project`. It is
used for the BigQuery REST query endpoint
(`POST .../projects/{job_project}/queries`, where the runtime identity needs
`bigquery.jobs.create`), while `bigquery.project` remains the data project in
the SQL table reference `{project}.{dataset}.{table}` in the `FROM` clause.
This lets one
least-privilege reader service account run query jobs in its own project
against billing-export tables hosted in other projects without extra IAM.
While a newly enabled billing export table still awaits its initial GCP
backfill (HTTP 404 table not found), the account reports a clear pending
backfill error instead of a zero balance and never emits a 2FA login card.

GCP API credentials are read from `GCP_CREDITS_ADC_JSON` (JSON content),
`GCP_CREDITS_CREDENTIALS_PATH`, `GOOGLE_APPLICATION_CREDENTIALS`, or the
default gcloud ADC path. Both `authorized_user` OAuth refresh tokens and
`service_account` JSON keys (RS256 JWT signed with the standard library) are
supported; never commit credentials. `mode: "api"` additionally validates the
billing account and currency through `cloudbilling.googleapis.com`. Once every
account runs in `api`/`bigquery` mode and checks are healthy, the `gcp-credits`
and `gcp-credits-secondary` Chrome sidecar containers and the
`/var/lib/gcp-credits` volume can be retired from `oracle-vm`.

## Status dashboard

`web.py` serves a dark dashboard from the pod's `web` container on port `8080`
(`GET /`, `GET /api/status`, `GET /healthz`). It shows recently completed
GitHub issues with their completion times, the proactive schedule and last
result of each job (`state/job-status.json`, written by `proactive.py`), GCP
credit balance and history, upcoming calendar events, configured watches,
aurora conditions, the last T3 thread snapshot, and the latest backup. It
never mounts the secrets file and only exposes safe summary fields for
watchers and calendar feeds. The public site is read-only; each check can be
paused/resumed from the admin-only `/manage` page (uses `GET/POST
/api/schedules` and stores flags in `state/schedule.json`). `oracle-vm` exposes
the public page directly and puts `/manage` and `/api/schedules` behind Portal
Google SSO (`Remote-Email` required). The `proactive` daemon and `--once` skip
disabled jobs; an explicit `--job NAME` remains available for a manual run.

## Completed GitHub issues

`completed_issues.py` runs inside `proactive` every 15 minutes and searches
GitHub for issues authored by `givilamer2` (the owner account,
`givilamer2@gmail.com`) that are closed with state reason `completed`, not
`not planned`/`duplicate`. It keeps the last 30 days (max 50 issues) and
writes `state/completed-issues.json`; the dashboard displays each issue's
repository, number, title link, and completion time in Europe/Oslo. The job
needs `GITHUB_TOKEN` (or `GH_TOKEN`) in `secrets.env` with read access to the
account's private repositories. Tune with `GITHUB_ISSUES_DAYS`,
`GITHUB_ISSUES_LIMIT`, and `GITHUB_ISSUES_LOGIN`.

## Horizon news briefing and public frontend

`horizon_news.py` runs inside `proactive` every five minutes and looks for the
latest English digest in `HORIZON_SUMMARY_DIR` (default
`/var/lib/horizon/summaries`). By default it does not send a Telegram message
(the digest is available at `/news`); set `HORIZON_NEWS_TELEGRAM=1` to opt back
into the legacy briefing. When enabled, it sends one Telegram message once per
digest date with the linked headlines and a footer line `See more...` pointing
at `HORIZON_SITE_URL` (default
`https://telegram.jiaqiz.duckdns.org/news`). The message is rendered with the
open-source
[`telegramify-markdown`](https://github.com/sudoskys/telegramify-markdown)
library, which emits plain text plus Telegram `MessageEntity` offsets instead of
fragile `parse_mode` escaping. Sent dates are tracked in
`state/horizon-news.json`, so restarts and overlapping ticks do not duplicate
messages.

The web sidecar serves the full digest at `/news` and keeps an archive at
`/news/YYYY-MM-DD`; both are public read-only routes on the existing
`telegram.jiaqiz.duckdns.org` host. The deployment mounts the Horizon summaries
directory read-only into the `proactive` and `web` containers, and Horizon
chmods each new summary file readable after its daily run.

## Container images

- `assistant/Dockerfile` builds the Python + ZeroClaw assistant image
  (`linux/arm64`; built natively on `t3spot` and imported into Oracle k3s
  containerd).
- `assistant/gcp-credits/Dockerfile` builds the Node + Chromium `gcp-credits`
  sidecar image (`linux/arm64`).
- Deployment manifests and image tags are pinned in
  [`givilamer2/oracle-vm`](https://github.com/givilamer2/oracle-vm).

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
kubectl -n telegram-assistant logs deploy/telegram-assistant -c proactive --tail=100
kubectl -n telegram-assistant get pods
/opt/telegram-assistant/venv/bin/python \
  /opt/telegram-assistant/scripts/proactive.py --once --dry-run
```

Common failures:

- **T3 MCP 401**: regenerate the token and re-render config.
- **T3 query denied**: the query public key is missing or lacks the forced
  command; rerun `assistant/t3/install.sh`.
- **GCP credit check failed**: inspect logs from the affected sidecar
  (`-c gcp-credits` for `/var/lib/gcp-credits/profile`,
  `-c gcp-credits-secondary` for `/var/lib/gcp-credits/profile-second`) and
  verify the signed-in Chrome profile on Oracle; if a Google session expired,
  sign it back into Cloud Console.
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

- No public inbound ports. Outbound-only Telegram relay; no Telegram polling or
  inbound agent listener.
- T3 tunnel key: forwarding only, `permitopen` to two destinations.
- T3 query key: forced command only.
- MCP token: orchestration scopes, 90-day expiry.
- Secrets: `/etc/telegram-assistant/secrets.env`, mode 0600.
- Attention store: `state/attention.json` and its lock are mode 0600, written
  atomically under an advisory file lock.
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
