# AGENTS — telegram-ai-vm

Telegram bot that runs the ZeroClaw + T3 Code assistant runtime alongside the
legacy Copilot bridge.

## Orientation (read before grepping)

1. Read [`graphify-out/GRAPH_REPORT.md`](./graphify-out/GRAPH_REPORT.md) —
   architecture map, communities and god nodes — before searching the tree.
2. Ask the graph structural questions instead of grepping blind:

   ```bash
   graphify query "how does a Telegram message reach a coding-agent session?"
   graphify explain "MessageDispatcher"
   graphify callers connect
   ```

   Install with `uv tool install graphifyy` if it is missing.
3. Only then use `rg`/read on the specific files the graph points at. The core
   abstractions are `MessageDispatcher`, `LiveAnalyzer`, `LiveRecorder`,
   `DouyinRoomResolver` and `ProxyHandler`.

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

## Graphify

- `graphify-out/` is generated. Never hand-edit `graph.json`,
  `GRAPH_REPORT.md`, `graph.html` or `manifest.json`.
- [`.github/workflows/graphify.yml`](./.github/workflows/graphify.yml)
  refreshes the graph on every push to `main` and commits
  `chore(graphify): refresh knowledge graph [graphify-auto] [skip ci]`.
- Locally run `graphify update . --force` (local AST extraction, no API tokens).
- Only the four tracked outputs are committed; `graphify-out/cache/` and
  `graphify-out/.graphify_*` are ignored.

## Fleet context

For cross-host fleet topology, tunnels and live state, run `fleet-context` or
consult `givilamer2/platform` (private).
