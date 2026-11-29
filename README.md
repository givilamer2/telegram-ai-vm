# Telegram to GitHub Copilot

This bridge keeps a private, paired Telegram bot and turns each text message into an official GitHub Copilot app link with the prompt prefilled. The bot does not run an AI model, call the cloud-agent API, or execute work on the VM. Open the link, choose a repository and Cloud if prompted, review the draft, and submit it in GitHub. Nothing is sent to Copilot before you submit.

The link contains the prompt text. Do not send secrets, credentials, or other sensitive information through this bridge. GitHub's [deep-link documentation](https://docs.github.com/en/copilot/how-tos/github-copilot-app/open-with-deep-links) describes the session-link format and confirms that prompts are only drafts until submitted. The separate [agent-tasks REST API](https://docs.github.com/en/rest/agent-tasks/agent-tasks) currently documents task creation as available to Copilot Business and Enterprise subscribers, so this bridge uses the user-facing app instead; GitHub lists Copilot cloud agent as available on paid plans in its [getting-started guide](https://docs.github.com/en/copilot/how-tos/copilot-on-github/use-copilot-agents/overview).

Only plain text is forwarded. Files, voice messages, local task execution, model selection, schedules, queues, task status, and usage reporting are not part of this bridge. Existing local queues and schedules are not migrated. The Douyin recorder remains separate; its recording end time is 18:00.

## Linux setup

Node.js 20 or newer must be available at `/usr/bin/node`.

1. Run the installer to create the service account and install the systemd unit:

   ```sh
   sudo bash /opt/codex-telegram/prepare-linux.sh
   ```

2. Create the Telegram credentials file with owner-only permissions:

   ```sh
   sudo install -o codex-telegram -g codex-telegram -m 0600 /dev/null /var/lib/codex-telegram/credentials.json
   sudoedit /var/lib/codex-telegram/credentials.json
   ```

   Set its contents to `{"token":"YOUR_TELEGRAM_BOT_TOKEN"}`.

3. Start the bot:

   ```sh
   sudo systemctl enable --now codex-telegram
   ```

4. Find the private pairing URL in the service log and open it with your Telegram account:

   ```sh
   sudo journalctl -u codex-telegram -n 50 --no-pager
   ```

The bridge uses Telegram long polling, so it needs outbound connectivity but no inbound tunnel or public web endpoint. No GitHub token is stored on the VM; GitHub authentication and task submission happen in the user's browser/app.
