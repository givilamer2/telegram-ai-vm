# Vendored agent-display

- Upstream: https://github.com/cyberdaddyleo/agent-display
- Commit: `ff44824a741d9b2a767b82f39d3dd34c75c87e3f` (v10.0, 2026-10-28)
- Files: `index.html`, `README.md`, `LICENSE`
- License: PolyForm Noncommercial 1.0.0. The original notice is kept in the
  HTML header and the LICENSE file.

`display/scripts/build.mjs` injects the LIVE/SYS themes at build time and replaces
the original NEURAL template/mount with the patched copies under `src/` so the
ring keeps upstream visuals while using real T3 data. The HQ office scene is
kept as-is; `src/hq-live.js` hides its demo HUD and adds a real T3 overlay. The
vendored file is not edited in place, so it can be refreshed from upstream later.
