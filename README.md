# Telegram to GitHub Copilot

This bridge keeps a private, paired Telegram bot and turns each text message into an official GitHub Copilot app link with the prompt prefilled. The bot does not run an AI model, call the cloud-agent API, or execute work on the VM. Open the link, choose a repository and Cloud if prompted, review the draft, and submit it in GitHub. Nothing is sent to Copilot before you submit.

The link contains the prompt text. Do not send secrets, credentials, or other sensitive information through this bridge. GitHub's [deep-link documentation](https://docs.github.com/en/copilot/how-tos/github-copilot-app/open-with-deep-links) describes the session-link format and confirms that prompts are only drafts until submitted. The separate [agent-tasks REST API](https://docs.github.com/en/rest/agent-tasks/agent-tasks) currently documents task creation as available to Copilot Business and Enterprise subscribers, so this bridge uses the user-facing app instead; GitHub lists Copilot cloud agent as available on paid plans in its [getting-started guide](https://docs.github.com/en/copilot/how-tos/copilot-on-github/use-copilot-agents/overview).

Only plain text is forwarded. Files, voice messages, local task execution, model selection, schedules, queues, task status, and usage reporting are not part of this bridge. Existing local queues and schedules are not migrated. The Douyin recorder remains separate; its recording end time is 18:00.

## Linux setup

The VM needs Docker Engine. The workflow builds the image in GitHub Actions and transfers it through IAP; the image and source bundle are not published to a container registry.

1. Run the installer to create the service account, install Docker, and prepare the systemd unit:

   ```sh
   sudo bash /opt/codex-telegram/prepare-linux.sh
   ```

2. Create the Telegram credentials file with owner-only permissions:

   ```sh
   sudo install -o codex-telegram -g codex-telegram -m 0600 /dev/null /var/lib/codex-telegram/credentials.json
   sudoedit /var/lib/codex-telegram/credentials.json
   ```

   Set its contents to `{"token":"YOUR_TELEGRAM_BOT_TOKEN"}`.

3. Configure the GitHub Actions variables and Workload Identity Federation as described below, then push to `github-cloud-bridge`. The first workflow deployment loads and starts the image and enables the service for reboot. No GitHub token or SSH key is stored on the VM or in Actions.

4. Find the private pairing URL in the service log and open it with your Telegram account:

   ```sh
   sudo journalctl -u codex-telegram -n 50 --no-pager
   ```

The bridge uses Telegram long polling, so it needs outbound connectivity but no inbound web endpoint. GitHub task submission happens in the user's browser/app.

## GitHub Actions deployment

The workflow tests the link builder on pull requests, builds a small Docker image, and deploys pushes to `github-cloud-bridge`. Deployment uses GitHub OIDC through Google Workload Identity Federation and IAP; it does not use a long-lived service-account key, SSH key, or container-registry credential. Give the workflow identity only the Compute Viewer, IAP tunnel, and OS Admin Login access needed for this VM, and restrict the identity provider condition to this repository and branch.

Set these GitHub Actions **repository variables**:

| Variable | Value |
| --- | --- |
| `GCP_PROJECT_ID` | `robust-helix-466315-c6` |
| `GCP_ZONE` | `us-central1-a` |
| `GCP_VM` | `douyin-youtube-compute-daily` |
| `GCP_WORKLOAD_IDENTITY_PROVIDER` | `projects/599508723770/locations/global/workloadIdentityPools/github-cloud-bridge/providers/github-actions` |
| `GCP_DEPLOY_SERVICE_ACCOUNT` | `github-cloud-deployer@robust-helix-466315-c6.iam.gserviceaccount.com` |

The provider accepts only this repository and the `github-cloud-bridge` branch's `deploy.yml` workflow. Its service account has Compute Viewer access, OS Admin Login on the target VM, IAP tunnel access, and permission to use the VM's attached service account. No GitHub Actions secrets are required.
