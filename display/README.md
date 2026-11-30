# T3 tactical board

The [agent-display](https://github.com/cyberdaddyleo/agent-display) shell with
four live themes:

- **LIVE** — real T3 Code environments, projects, threads, and pending work.
- **SYS** — real VM telemetry: CPU, memory, disk, network, load, processes, and
  user services.
- **NEURAL** — the original upstream neural ring, patched with real T3 projects,
  threads, statuses, and feed data.
- **HQ** — the original 3D headquarters office scene, with its demo HUD hidden
  and replaced by a live T3 projects/threads overlay.

The board is designed to run on the T3 VM and be opened as a **Telegram Mini
App**. Nine upstream demo themes remain hidden; LIVE, SYS, NEURAL, and HQ are in
the picker and navigation rotation.

`T` cycles `LIVE → SYS → NEURAL → HQ → LIVE`. Direct hashes are `#live`, `#sys`,
`#neural`, and `#hq`.

## Mobile navigation

- **Quick double-tap left/right** to move to the previous/next page. Left half
  goes back, right half goes forward. One-finger gestures stay with the theme,
  so the NEURAL ring can orbit normally. Buttons, links, form controls, an open
  theme picker, and an open thread drawer are excluded.
- On desktop, press **T** or use the layer/theme button.
- The four enabled pages are mobile-first; the other upstream 1920-wide demos
  are hidden for now.

## What LIVE shows

| Area | Source |
| --- | --- |
| Environments | Local T3 environment plus every environment linked with `t3 environment` |
| Projects | `t3_project_list` for each environment |
| Threads | `t3_thread_list` (all projects, up to 300 per environment) |
| Running / waiting / done | Thread status from T3 |
| Needs you | Pending requests, blocked thread waits, and `waiting` threads |
| PRs | Per-thread pull request counts |
| Models / runtime / branch | Thread metadata |
| Recent messages | On tap: `t3_thread_read` for that thread |

The LIVE page is **read-only**. It does not send messages, approve requests, or
change T3 settings.

## What NEURAL shows

| Area | Source |
| --- | --- |
| Ring projects | `t3_project_list`, one node per project |
| Ring threads | `t3_thread_list`, real title/status/progress satellites |
| Centre | The live environment label and total thread count |
| Status ring | Real running / waiting / done / failed / project / thread counts |
| Left column | Real project and thread rows with status and progress |
| Live feed | The most recently updated real T3 threads |
| Needs you | Pending requests and waiting threads (crawler row) |
| Hover/tap detail | Real title, status, project, linked nodes, and progress |

The original upstream **NEURAL RING** (WebGL / three.js) is kept and patched
rather than replaced. Its simulated task engine is disabled; a read-only
adapter feeds it `GET /api/snapshot` every 6 seconds. One-finger drag orbits,
pinch or the `+`/`−` buttons zoom, the mouse wheel zooms on desktop, and
double-tap left/right switches pages. All labels and statuses are English.

## What HQ shows

| Area | Source |
| --- | --- |
| Office scene | The original HQ 3D headquarters from `agent-display` |
| Bottom metrics | Real completed / running / needs-you / thread totals |
| Project chips | `t3_project_list`, with real thread and active counts |
| NOW line | The highest-priority real running or waiting T3 thread |
| Data refresh | `GET /api/snapshot` every ~6 seconds |
| Controls | Drag to orbit, pinch or the `+` / `−` buttons to zoom, double-tap to change pages |

HQ keeps the original office scene and hides the demo HUD, labels, task modals,
and sample numbers. A compact English overlay supplies the live T3 data. The
animated people and office props are decorative; every number and label shown
in the overlay comes from T3.

## What SYS shows

| Area | Source |
| --- | --- |
| CPU / per-core / load | `/proc/stat`, `os.loadavg()` |
| Memory / swap | `/proc/meminfo` |
| Disk / | `statfs('/')` |
| Network RX/TX and rate | `/proc/net/dev`, deltas between samples |
| Top processes | `ps -eo pid,cpu,mem,rss,comm` (no command-line arguments) |
| Services | `systemctl --user is-active t3code agent-display agent-display-tunnel` |
| Board info | Node PID, uptime, RSS, last T3 snapshot |

SYS is read-only and needs no sudo. `/api/system` is behind the same board
token as `/api/snapshot`.

## Architecture

```text
Telegram Mini App
      │  HTTPS
      ▼
Cloudflare quick tunnel (or a named tunnel / your own domain)
      │  http://127.0.0.1:8787
      ▼
display/server.mjs ──► display/lib/t3.mjs ──► T3 MCP 127.0.0.1:3773/mcp
      │                                             │
      └── serves dist/index.html                    └── T3 environments
```

- `server.mjs` serves the patched `agent-display` page, `/api/snapshot`,
  `/api/thread`, and `/api/system`.
- `lib/t3.mjs` speaks MCP over HTTP with a scoped **read-only** bearer token.
- `lib/system.mjs` samples `/proc`, `statfs`, `ps`, and user services.
- `scripts/tunnel.mjs` starts cloudflared, records the public URL, and can set
  the Telegram bot menu button.
- The page is token-gated: the public URL contains a 32-byte board token in the
  path, and the API also accepts a valid Telegram `initData` signature when a
  bot token is configured.

## Quick start (on the T3 VM)

```bash
cd display
node scripts/init.mjs          # OAuth read-only token + board token, mode 600
node server.mjs                # foreground test on 127.0.0.1:8787
```

In another shell:

```bash
cd display
node scripts/tunnel.mjs        # prints the public base URL, writes state
cat ~/.local/state/agent-display/public-url.json
```

`public-url.json` contains:

```json
{
  "baseUrl": "https://….trycloudflare.com",
  "pairUrl": "https://….trycloudflare.com/d/<token>/#live",
  "mode": "quick"
}
```

`pairUrl` is the URL to give to Telegram. It contains the board token; treat it
as a password. Open it with `#sys` (or press `T` from LIVE) for VM telemetry.

### Run as user services

```bash
cd display
bash scripts/install-service.sh
systemctl --user status agent-display agent-display-tunnel
systemctl --user list-timers agent-display-refresh.timer
journalctl --user -u agent-display -u agent-display-tunnel -f
```

The installer uses the existing `~/.config/agent-display/env`, starts the board
on `127.0.0.1:8787`, and starts a quick tunnel. User services are enabled for
`givilamer2`; linger is already on.

## Add it to the Telegram bot

### Option A — BotFather (no bot token leaves the Telegram VM)

1. Open `@BotFather` → `/mybots` → your bot.
2. **Bot Settings → Configure Mini App → Enable Mini App**.
3. Set the URL to the `pairUrl` from `public-url.json`.
4. Open the bot menu. The Mini App button opens the LIVE board.

You can also use **Bot Settings → Configure menu button** for a custom label.

### Option B — automatic menu button

Put the bot token in the protected env file:

```sh
TELEGRAM_BOT_TOKEN='…'
# optional, locks initData to one Telegram user
DISPLAY_OWNER_ID='123456789'
MENU_TEXT='T3 Board'
```

Then restart the tunnel:

```bash
systemctl --user restart agent-display-tunnel
```

`scripts/tunnel.mjs` runs whenever the public URL changes. With
`DISPLAY_OWNER_ID` set it installs a **per-chat** `web_app` menu button and keeps
a persistent **Open T3 Board** message updated with the current URL. The
assistant's global commands menu can reset the default button, but the per-chat
button and the message survive that. Without `DISPLAY_OWNER_ID` it sets the
global button instead.

This duplicates the bot token on the T3 VM; keep the env file at mode `600`.
Option A avoids the duplication. `DISPLAY_OWNER_ID` is also required for
Telegram `initData`; without it, initData auth is disabled.

## "All environments"

T3 only exposes environments that this machine has **linked to itself**:

```bash
t3 environment list --json
```

At the time of writing that list is empty, so the board shows only the local
`t3code` environment. To add another machine:

```bash
# on the other machine
t3 pair

# on this machine
t3 environment link <url> --pairing-code <code> --access read-only
```

After that, `t3 environment list` has the remote environment and the board
includes it automatically on the next poll. Linking in the other direction
(other machine → this VM) does not make that machine visible here.

## Configuration

`~/.config/agent-display/env` (created by `scripts/init.mjs`):

| Key | Purpose |
| --- | --- |
| `DISPLAY_TOKEN` | 64-hex board token used in `/d/<token>/` and the API |
| `T3_MCP_URL` | Default `http://127.0.0.1:3773/mcp` |
| `T3_MCP_CLIENT_ID` | OAuth client registered with T3; reused for refreshes |
| `T3_MCP_BEARER_TOKEN` | OAuth `orchestration:read` session, 30 days; refreshed by timer |
| `PORT` | Default `8787`; the server binds `127.0.0.1` by default |
| `HOST` | Set `0.0.0.0` only if you really need LAN access |
| `TELEGRAM_BOT_TOKEN` | Optional; enables automatic menu button and initData |
| `DISPLAY_OWNER_ID` | Optional; restricts initData to one Telegram user |
| `MENU_TEXT` | Optional menu button label |
| `TUNNEL_TOKEN` | Optional named Cloudflare tunnel token |
| `PUBLIC_URL` | Required with a named tunnel, e.g. `https://board.example.com` |
| `SNAPSHOT_TTL_MS` | Server-side snapshot cache; default `2500` |
| `T3_MCP_TOKEN_EXPIRES_AT` | Set by `init.mjs`; the refresh timer checks it |

For a stable URL, create a named Cloudflare tunnel, point it at
`http://127.0.0.1:8787`, set `TUNNEL_TOKEN` and `PUBLIC_URL`, then restart
`agent-display-tunnel`. A quick tunnel is fine for a personal demo but has no
uptime guarantee and gets a new hostname on restart. Cloudflare Tunnel is used
because this VM has no inbound 80/443 listener and the GCP firewall is not
managed by the service account.

## Security

- The T3 token is an OAuth session scoped to `orchestration:read` and expires after 30 days. The `agent-display-refresh.timer` runs `init.mjs --refresh` daily and replaces it when less than 7 days remain.
- The board token is a 32-byte random value, sent in the URL path. The page
  stores it only in the browser and the API accepts it as a bearer token or an
  HttpOnly cookie.
- Telegram `initData` validation is implemented (`X-Telegram-Init-Data`) and
  requires **both** `TELEGRAM_BOT_TOKEN` and `DISPLAY_OWNER_ID`; without the
  owner id it stays disabled.
- The quick tunnel itself is public; the token path is the access control.
  Cloudflare can see the traffic. For a stronger setup, use a named tunnel with
  Cloudflare Access, or keep the board on a private tunnel/VPN.
- Rotate with `node scripts/init.mjs --force`; it restarts the board and tunnel
  and prints a new board token. Update the BotFather/menu URL. Revoke the old
  OAuth client in T3 **Settings → Sharing & access → Authorized clients** (it is
  named `T3 Tactical Board`), or revoke the session shown by `t3 auth session list`.
- The CSP allows the upstream themes' Google Fonts, jsDelivr three.js, inline
  scripts, and WebGL eval. Remove those themes if you need a tighter policy.

## Development

```bash
cd display
npm test                     # auth, MCP client, system parsers, snapshot mapping, build
npm run refresh              # check/refresh the OAuth token now
node scripts/build.mjs       # writes dist/index.html
REBUILD=1 node server.mjs
```

The vendor page is not edited in place. `scripts/build.mjs` injects:

- `<div id="host-live">`, `<template id="tpl-live">`, and `mountLive`
- `<div id="host-sys">`, `<template id="tpl-sys">`, and `mountSys`
- the original `<div id="host-neural">`, `<template id="tpl-neural">`, and
  `mountNeural` are replaced with the patched NEURAL source
- the LIVE/SYS picker cards; the original NEURAL and HQ cards are relabelled and re-enabled
- the real-data adapter is inserted inside `mountNeural`
- `src/hq-live.js` hides the HQ demo HUD and injects the live office overlay
- the Telegram WebApp script and a no-referrer meta tag

`src/live-theme.html` / `src/live-theme.js` are the T3 board; `src/sys-theme.html` /
`src/sys-theme.js` are the VM telemetry page. The NEURAL theme lives in
`src/neural-original.template.html` and `src/neural-original.code.js` (the
upstream template/mount, retained and patched), with the real-data bridge in
`src/neural-live-adapter.js`. The HQ live overlay is in `src/hq-live.js`.

## Token refresh

The OAuth access token is valid for 30 days. `agent-display-refresh.timer`
runs daily; `init.mjs --refresh` verifies the current token against MCP and only
requests a new one when it is invalid or within 7 days of expiry. The refresh is
local and non-interactive: it creates a short-lived `t3 auth pairing` code,
approves the registered OAuth client at `read-only`, exchanges the code,
revokes the previous OAuth session, and then restarts `agent-display.service` if
the token changed.

## Limitations

- The upstream demo themes 01–10 other than patched NEURAL and the HQ office
  scene are still present but disabled and hidden. They contain their original
  simulated data.
- LIVE, SYS, NEURAL, and the HQ data overlay are the real pages. The HQ office
  people/props are decorative animation, not real T3 agents.
- SYS samples on demand; the first response has no CPU delta, so the page asks
  again after ~0.7s. CPU history is browser-local and resets on reload.
- SYS uses the board process user's view of `ps` and `systemctl --user`; it does
  not use sudo and does not read other users' service managers.
- The LIVE theme reads at most 300 threads per environment per poll and only
  asks for pending/queue counts on up to 20 active threads.
- Message previews are limited to the latest 8 items and 1,600 characters each.
- The board does not show token usage or billing; T3's MCP surface does not
  expose those here.
- A quick tunnel hostname changes when the process restarts. If `TELEGRAM_BOT_TOKEN`
  is configured, the menu button follows the new URL automatically; otherwise
  update BotFather manually.

## License

The vendored `agent-display` code is PolyForm Noncommercial 1.0.0. See
`vendor/agent-display/LICENSE` and `vendor/agent-display/SOURCE.md`. Keep the
original copyright notice if you redistribute it.
