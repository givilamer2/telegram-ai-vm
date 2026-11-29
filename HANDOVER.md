# Handover: Telegram cloud assistant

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

## Current state

- Repository: `givilamer2/telegram-ai-vm`, worktree `C:\Users\givil\repos\telegram-ai-vm.worktrees\adapt-openai-to-copilot-fusion`.
- Branch: `github-cloud-bridge`; latest pushed commit `fe48dfc` (`Use current GitHub Actions runtimes`).
- The deployed Telegram bot is currently a private paired **link-only bridge**. It prepares GitHub Copilot app links; it does not run conversational AI, retain assistant dialogue, or execute coding tasks.
- Main current files: `bridge.mjs`, `github-link.mjs`, `telegram.mjs`, `Dockerfile`, `prepare-linux.sh`, `.github/workflows/deploy.yml`, `deploy/deploy-container.sh`.
- CI builds/tests and deploys to the GCP VM through IAP using GitHub OIDC/Workload Identity Federation. VM target: `douyin-youtube-compute-daily`, project `robust-helix-466315-c6`, zone `us-central1-a`.
- Prior full Copilot migration code and tests can be inspected with `git show 78c371d:<path>`. The old commit includes `copilot.mjs`, `queue.mjs`, `schedule.mjs`, `settings.mjs`, `threads.mjs`, `usage.mjs`, `questions.mjs`, `attachment.mjs`, `audio.mjs`, and other modules.
- No application-code changes have been made for the cloud-assistant request; the working tree was clean before this handover document was added.
- The previous agent stopped when asked to pause. Resume with research/design/implementation only in the new chat; do not claim a new deployment or authentication is already configured.

## Hard constraint

The Douyin recorder is separate. Do not modify its files or services. Its scheduled recording end time is already 18:00; preserve it.

## Suggested next-chat workflow

1. Re-check the current branch/worktree and official Copilot/NTNU cloud capabilities.
2. Select a backend that supports ordinary back-and-forth chat, persistent conversation context, and the desired tools/features; document any Student-plan or network limitation.
3. Implement against the current Telegram pairing/state and CI deployment pattern, restoring prior UX selectively and safely. Keep secrets in the VM's protected configuration.
4. Add focused tests, build the deployment image, verify startup and a live conversation with authentication handled securely, and deploy only when the chosen backend is actually configured.
5. Confirm the Douyin recorder files were not changed and report exactly what remains for the user to authenticate/configure.
