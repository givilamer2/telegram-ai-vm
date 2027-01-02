# AGENTS — telegram-ai-vm

Telegram bot runtime for the ZeroClaw + T3 Code assistant: a deterministic
`proactive` worker and owner DM bridge running on Oracle VM k3s, managed by
Flux from `givilamer2/oracle-vm`.

## Orientation (read before grepping)

Start with this guide and `assistant/README.md`, then use `rg`/read for
specific files. The core abstractions are `MessageDispatcher`,
`LiveAnalyzer`, `LiveRecorder`, `DouyinRoomResolver` and `ProxyHandler`.

Graphify is optional and local-only on `t3spot`: inside this repo run
`graphify update .` if useful, then `graphify explain <symbol>` /
`graphify affected <file>`. `graphify-out/` is gitignored; never commit it or
add CI workflows for it.

## Layout

- `assistant/` — **active** ZeroClaw + T3 Code runtime. See
  [`assistant/README.md`](./assistant/README.md) and [`PLAN.md`](./PLAN.md).
- Root `*.mjs` (`telegram.mjs`, `copilot.mjs`, `queue.mjs`, `threads.mjs`, …) —
  **legacy/inactive** Copilot bridge, kept for reference only. It is no longer
  the default production path.
- `douyin-recorder/` — Douyin live-stream recorder and toolkit.
- `.github/workflows/deploy.yml` — **retired**; GitHub Actions is disabled and
  must not be used for builds, tests, or deploys.
- `runtime/` and `config.json` are live state, not source.

## Deployment

- Production runs on Oracle VM `k3s`; `givilamer2/oracle-vm` holds the
  manifests and Flux reconciles changes automatically.
- Build and push the `linux/arm64` image locally on `t3spot` with
  `docker buildx` to `ghcr.io/givilamer2/telegram-assistant:<commit-sha>`, then
  update the image tags in `oracle-vm` and push.
- There is no GitHub Actions, IAP, or tarball deploy path. Verify locally with
  tests and `py_compile` before pushing.

## Hard rules

- **Never commit secrets.** The Telegram token, owner credentials, provider
  keys (`providers.env`), `douyin-recorder/youtube-oauth.json`, `.env` files
  and any runtime state stay out of Git. Put only environment-variable *names*
  in config. No private emails or internal IPs in public repos.
- **No CI workflows.** Never add, trigger, or wait on GitHub Actions; verify
  and build locally or via `outsource run` before deploying.
- The root `*.mjs` bridge is legacy/inactive: change `assistant/` and root
  `*.mjs` independently if it is ever revived.

## Fleet context

For cross-host fleet topology, tunnels, build hosts, and live state, run
`fleet-context` or consult `givilamer2/platform` (private).
