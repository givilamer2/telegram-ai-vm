# Handover: Telegram cloud assistant

## Status

Implemented and deployed on 2026-11-30. The bot is a ZeroClaw assistant on the
free GCP VM. T3 Code runs separately on the `t3code` VM and is reached over one
outbound SSH tunnel. The old Copilot bridge is stopped and masked. This document
keeps the original goal and constraints as background.

## Current deployment snapshot

- **Telegram VM**: free `e2-micro` in `us-central1-a`, GCP instance name
  `douyin-youtube-compute-daily`. It runs the ZeroClaw assistant, the SSH tunnel
  to T3, the proactive daemon, and the untouched Douyin recorder. The intended
  display name is `telegram-vm`; GCP instance names are immutable, so the
  actual rename requires recreating the instance. See
  `docs/rename-telegram-vm.md`.
- **T3 VM**: `t3code`, `n4a-standard-8`, same-VPC internal DNS
  `t3code.europe-west1-c.c.robust-helix-466315-c6.internal` (`10.132.0.2`; its
  external IP is ephemeral). T3 Code itself runs here, not on the Telegram VM.
  The Telegram VM forwards to `127.0.0.1:3773` (T3 MCP) and
  `llm.hpc.ntnu.no:443` through the tunnel.
- **External IP**: ephemeral. Never copy it into docs or scripts; look it up:
  `gcloud compute instances describe douyin-youtube-compute-daily --project=robust-helix-466315-c6 --zone=us-central1-a --format='value(networkInterfaces[0].accessConfigs[0].natIP)'`.
  The value previously recorded in `docs/rename-telegram-vm.md`
  (`34.69.80.68`) was stale and answered SSH from a different host, which looks
  exactly like a rejected key (`Permission denied (publickey)`) while the VM's
  own auth log shows nothing.
- **SSH access**: `enable-oslogin=FALSE` since 2026-11-30. The login is the
  plain local user `givilamer2`, created from the instance metadata `ssh-keys`
  entry. With OS Login enabled, sshd applies a `Match` block setting
  `AuthorizedKeysFile /dev/null`, so `~/.ssh/authorized_keys`, the Console
  "SSH keys" metadata editor, and instance or project metadata keys all stop
  authenticating; only OS Login certificates (Console SSH button, `gcloud
  compute ssh`) work. Plain `sshd -T` hides `Match` blocks — check with
  `sudo sshd -T -C user=<user>,host=<host>,addr=<ip> | grep -i authorizedkeysfile`.
- **Deploys**: CI reaches the VM through IAP with `gcloud compute ssh`, which
  pushes a key to instance metadata unless OS Login is on. The deploy service
  account lacks `compute.instances.setMetadata` (`github-cloud-deployer@`), so
  with OS Login disabled the deploy job fails with `Required
  'compute.instances.setMetadata'` (workflow run 46533801871, `mode=status`).
  Restore deploys by granting `roles/compute.instanceAdmin.v1` on the instance,
  or a custom role holding only `compute.instances.setMetadata`.
- **Boot safety**: the VM's old GCP `startup-script` still tries to re-enable
  `codex-telegram.service`. The installer and the `legacy-mask` ops mode mask
  that unit, and rollback unmasks/restores it. Editing instance metadata needs
  the project owner.
- **Recorder**: `douyin-daily.timer` is enabled and active; the next run is
  shown by `systemctl list-timers`. It does not reference the old instance name.
  Do not change its files or services.

## User's goal

The user wants to converse with their Telegram bot naturally, like they do with ChatGPT, and regain the useful functionality they had with their former Codex Assistant bot. They then paused implementation because they want to "run you in cloud." Treat cloud-hosted inference/assistant capability as a core requirement; do not assume that a link to GitHub Copilot's cloud agent is equivalent to an ongoing conversational assistant.

Before choosing an architecture, establish which official cloud-hosted route supports persistent, interactive Telegram conversations under the user's GitHub Student plan and/or NTNU access. Distinguish:

- GitHub Copilot app/cloud-agent deep links (user manually opens and submits a draft);
- Copilot SDK, which uses a coding-agent runtime and may require a local runtime process;
- any supported cloud API/agent-task interface and its plan restrictions;
- NTNU's OpenAI-compatible endpoint, which may require the VM to join NTNU's supported network/VPN.

Verify current product/API/plan details from official sources before implementing. Prefer a genuinely conversational backend with durable conversation state, not one-off task links. If a cloud route cannot provide the requested behavior, report the practical alternatives before making a consequential architecture change.

## Prior bot capabilities to preserve where feasible

The earlier implementation at git commit `78c371d` is a useful source of truth for the Codex Assistant UX. It included natural-language coding tasks and persistent threads, workspace tools, task progress/status, steering and stop controls, approval/question prompts, queued prompts with edit/cancel, schedules/reminders/conditional alerts, model settings, usage/quota reporting, Telegram reply context, file attachments (20 MB Telegram download cap), and voice/audio transcription. Review its original Codex-era history too if feature parity is unclear. Do not blindly copy the old implementation: it was migrated to the Copilot SDK but was never deployed as the current bot, and it runs a local agent runtime.

The user previously requested model agnosticism, particularly NTNU OpenAI-compatible models. NTNU endpoint: `https://llm.hpc.ntnu.no/v1`; reachability may require NTNU network/VPN. Never put API keys or bot tokens in Telegram, source control, or chat output.

## Legacy Copilot-era state (superseded)

- Repository: `givilamer2/telegram-ai-vm`, branch `main`.
- The deployed Telegram bot is a private paired **conversational bridge** backed by the GitHub Copilot SDK (Fusion Standard). It keeps persistent sessions, runs coding tasks in a selected Git project, and supports project/session/branch pickers.
- Main current files: `bridge.mjs`, `copilot.mjs`, `workspace.mjs`, `projects.mjs`, `github-link.mjs`, `telegram.mjs`, `Dockerfile`, `prepare-linux.sh`, `.github/workflows/deploy.yml`, `deploy/deploy-container.sh`, `deploy/load-image.sh`.
- CI builds/tests and deploys to the GCP VM through IAP using GitHub OIDC/Workload Identity Federation. VM target: `douyin-youtube-compute-daily`, project `robust-helix-466315-c6`, zone `us-central1-a`.
- The VM authenticates to GitHub with `gh` credentials at `/var/lib/codex-telegram/.config/gh/hosts.yml`; the SDK resolves them automatically.
- The VM disk is small (~9.7 GB). `deploy/load-image.sh` removes superseded bridge images before unpacking a new one, and `deploy/deploy-container.sh` prunes old tags after a verified rollout.
- The workflow ships and installs both deploy scripts on every rollout, because the VM runs installed copies from `/usr/local/sbin`.

## Hard constraint

The Douyin recorder is separate. Do not modify its files or services. Its scheduled recording end time is already 18:00; preserve it.

## Suggested next-chat workflow

1. Re-check the current branch and official Copilot/NTNU cloud capabilities.
2. Select a backend that supports ordinary back-and-forth chat, persistent conversation context, and the desired tools/features; document any Student-plan or network limitation.
3. Implement against the current Telegram pairing/state and CI deployment pattern, restoring prior UX selectively and safely. Keep secrets in the VM's protected configuration.
4. Add focused tests, build the deployment image, verify startup and a live conversation with authentication handled securely, and deploy only when the chosen backend is actually configured.
5. Confirm the Douyin recorder files were not changed and report exactly what remains for the user to authenticate/configure.

## Remaining optional work

- Voice transcription needs Python and faster-whisper in the container; it is currently unavailable there.
- NTNU models require the VM to reach `https://llm.hpc.ntnu.no/v1` (network/VPN) and `NTNU_API_KEY` in `/var/lib/codex-telegram/providers.env`.
