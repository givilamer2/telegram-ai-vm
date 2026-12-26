# Telegram AI bridge

> **Active runtime:** the ZeroClaw + T3 Code assistant runs on Oracle in k3s
> and is deployed from [`givilamer2/oracle-vm`](https://github.com/givilamer2/oracle-vm).
> The legacy Copilot bridge and GCP deploy jobs in this repository remain
> disabled. The acknowledgement reaction stays on the user's Telegram message
> after the reply; see [`assistant/README.md`](assistant/README.md#telegram-reactions).

The bridge keeps its Telegram bot, pairing, queue, schedules, and UI while using the GitHub Copilot SDK for coding-agent sessions. It supports GitHub Copilot Fusion Standard and configured OpenAI-compatible providers.

## T3 live board / Telegram Mini App

The T3 tactical board (agent-display LIVE/SYS/NEURAL/HQ themes) now lives in the
[`t3code_setup`](https://github.com/givilamer2/t3code_setup) project under
[`display/`](https://github.com/givilamer2/t3code_setup/tree/main/display).

## Chat, projects, sessions, and branches

Send ordinary messages to chat with the agent. Use `/workspace` to choose a Git project, clone a GitHub repository, continue a saved Copilot session, or switch branches. `/sessions` and `/branches` open those pickers directly, and `/new` starts a fresh conversation. `/link` opens the selected repository and branch in the GitHub Copilot app.

Projects are discovered under `projectRoot` in `config.json` (defaults to `workspace`). Each project must be a Git checkout. Switching project or branch starts a new conversation so a session cannot silently continue in the wrong repository. Cloning and repository listing use the service account's `gh auth` login. Branch switching refuses to run when local edits would be overwritten and reports that instead of a raw Git error.

## Models and credentials

- **Copilot Fusion Standard** is the default. On Linux, authenticate the service account with GitHub CLI:

  ```sh
  sudo -u codex-telegram env HOME=/var/lib/codex-telegram gh auth login
  ```

  Complete GitHub's device-code flow and confirm the account has Copilot access.
- Linux reads provider secrets from `/var/lib/codex-telegram/providers.env`, which the installer creates with owner-only permissions. Add custom provider keys there, then restart the service. Custom provider definitions belong in `config.json`; put only environment-variable *names* such as `apiKeyEnv` in that file. A model must declare `toolCalls: true` to appear in the coding-agent picker. Keep keys out of Telegram, `config.json`, and source control.

Example custom provider:

```json
{
  "providers": [{
    "name": "custom",
    "type": "openai",
    "baseUrl": "https://example.invalid/v1",
    "apiKeyEnv": "CUSTOM_API_KEY",
    "models": [{
      "id": "tool-model",
      "name": "Custom tool model",
      "toolCalls": true
    }]
  }]
}
```

Fusion uses GitHub authentication; external models use their configured provider key. The SDK's BYOK provider surface is experimental, so validate an endpoint/model pair before relying on it for unattended work. Copilot quota reporting is available only for Fusion; other providers may report token counts but billing is provider-specific.

The SDK requires Node.js `^20.19.0 || >=22.12.0` at `/usr/bin/node`; install a supported system-wide version before running the installer. After deployment, run `prepare-linux.sh` as root. The existing Linux service/state paths are retained for compatibility. Migration clears the old Codex thread ID because it cannot be resumed by Copilot; it preserves Telegram credentials, pairing/owner, queued prompts, and schedules. The separate Douyin recorder starts checking for the live stream at 13:30 Europe/Berlin, checks every 10 seconds, records the original (best) quality, and keeps recording until the Douyin live ends; it has no fixed end time.

## Docker deployment

The GitHub Actions workflow tests the bridge and builds a Docker image; Oracle runtime deployment is managed by `givilamer2/oracle-vm`. The container runs the Copilot SDK and needs:

- a writable `/var/lib/codex-telegram` mount for Telegram state, Copilot sessions, and the workspace;
- `gh auth login` credentials for the service account, or a `GH_TOKEN`/`GITHUB_TOKEN` environment variable;
- outbound network access to GitHub and any configured model provider;
- enough memory for the Copilot runtime (the service currently limits the container to 450 MiB; raise it if the runtime is killed).

The image installs the Linux Copilot runtime package during `npm ci`. The container does not include Python voice transcription; voice messages report that transcription is unavailable unless the host provides the `.audio-venv` runtime described by `audio.mjs`.

## Runtime and hosting choices

| Harness | Strongest fit | Why it was not substituted here |
|---|---|---|
| Pi | Embeddable TypeScript coding agent with broad provider support and an SDK/RPC surface; best alternative to evaluate if multi-provider coding becomes the priority. | Does not preserve the current Fusion integration and would require adapting the existing Telegram bridge/UI. |
| ZeroClaw | Rust-based, lightweight multi-channel agent runtime. | More of a standalone runtime replacement than a small transport swap; extra migration risk for the existing bot UX. |
| PicoClaw | Go-based runtime prioritizing a very small resource footprint. | Lightweight, but not the safest choice when the priority is a full-featured coding harness plus the existing bridge. |

The Copilot SDK was retained because it exposes Fusion while allowing the bridge's Telegram UX and persistent state to remain in place.

Cloudflare Tunnel is free, but this polling bridge does not need an inbound tunnel; a tunnel also does not remove a GCP VM's external IPv4 charge. Workers Free has a 10 ms CPU limit per invocation and is not a persistent Linux shell/workspace for this bridge. Cloudflare Containers require the Workers Paid plan, which starts at $5/month. Google's listed in-use external IPv4 price is $0.005/hour (about $3.65/month at 730 hours). A no-public-IPv4 GCP setup may save that fee, but test Telegram connectivity over IPv6 before removing IPv4.

Check the exact Compute Engine machine type before right-sizing. For example, `m2-ultramem-208` has 208 vCPUs and 5,888 GB of RAM; that is far beyond what this remote-inference bridge needs by itself. Measure actual memory/CPU use first, especially if other workloads share the VM.

References: [Copilot SDK BYOK](https://docs.github.com/copilot/how-tos/copilot-sdk/auth/byok), [Pi](https://github.com/earendil-works/pi), [ZeroClaw](https://github.com/zeroclaw-labs/zeroclaw), [PicoClaw](https://github.com/sipeed/picoclaw), [Cloudflare Tunnel](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/), [Cloudflare Workers pricing and limits](https://developers.cloudflare.com/workers/platform/pricing/), [Google Cloud network pricing](https://cloud.google.com/vpc/network-pricing), and [Compute Engine memory-optimized machine series](https://cloud.google.com/compute/docs/memory-optimized-machines).
