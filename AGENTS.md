# AGENTS — telegram-ai-vm

Telegram bot that runs the ZeroClaw + T3 Code assistant runtime alongside the
legacy Copilot bridge.

## Orientation (read before grepping)

Start with this guide and use `rg`/read for specific files. The core
abstractions are `MessageDispatcher`, `LiveAnalyzer`, `LiveRecorder`,
`DouyinRoomResolver` and `ProxyHandler`.

Graphify is optional and local-only on `t3code`: inside this repo run
`graphify update .` if useful, then `graphify explain <symbol>` /
`graphify affected <file>`. `graphify-out/` is gitignored; never commit it or
add CI workflows for it.

## Layout

- `assistant/` — **active** ZeroClaw + T3 Code runtime. See
  [`assistant/README.md`](./assistant/README.md) and [`PLAN.md`](./PLAN.md).
- Root `*.mjs` (`telegram.mjs`, `copilot.mjs`, `queue.mjs`, `threads.mjs`, …) —
  **legacy** Copilot bridge. It stays the default until the `ASSISTANT_DEPLOY`
  repository variable is `true`.
- `douyin-recorder/` — Douyin live-stream recorder and toolkit.
- [`deploy.yml`](./.github/workflows/deploy.yml) — tests, builds the image and
  deploys `main` through IAP when `ASSISTANT_DEPLOY=true` (it also accepts
  `workflow_dispatch` modes).
- `runtime/` and `config.json` are live state, not source.

## Hard rules

- **Never commit secrets.** The Telegram token, owner credentials, provider
  keys (`providers.env`), `douyin-recorder/youtube-oauth.json`, `.env` files
  and any runtime state stay out of Git. Put only environment-variable *names*
  in config.
- **Keep `deploy.yml` safe.** Deployment is main-only and IAP-gated; do not
  widen triggers, remove the `ASSISTANT_DEPLOY` guard, or add secrets.
- The legacy bridge is still production for some flows: change `assistant/`
  and root `*.mjs` independently and keep the cutover reversible.

## Fleet context

For cross-host fleet topology, tunnels and live state, run `fleet-context` or
consult `givilamer2/platform` (private).
