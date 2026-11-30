# Rename the Telegram VM to `telegram-vm`

GCP Compute Engine instance names are immutable. There is no in-place rename.
The safe rename is to stop the old instance, make a machine image, create
`telegram-vm` from that image, verify it, and then remove the old instance.

This machine also runs the untouched Douyin recorder and the new ZeroClaw
assistant, so the image route is intentional: it preserves the boot disk,
service account, tags, metadata, systemd units, SSH host keys, assistant state,
and the recorder's timer.

## Current facts

| Item | Value |
| --- | --- |
| Project | `robust-helix-466315-c6` |
| Zone | `us-central1-a` |
| Current instance | `douyin-youtube-compute-daily` |
| Target instance | `telegram-vm` |
| Machine type | `e2-micro` |
| Boot disk | `douyin-youtube-compute-daily`, 10 GB |
| Service account | `douyin-daily-runner@robust-helix-466315-c6.iam.gserviceaccount.com` |
| Network tag | `codex-telegram-webhook` |
| External IP | ephemeral — query it, never hardcode (see below) |
| Recorder | `douyin-daily.timer` enabled; no old-instance-name references |

## Before starting

- Run as the project owner, or as a principal with
  `roles/compute.instanceAdmin.v1` and `roles/iam.serviceAccountUser` on
  `douyin-daily-runner`.
- The GitHub deploy service account
  `github-cloud-deployer@robust-helix-466315-c6.iam.gserviceaccount.com`
  **cannot** do this today: it can SSH through IAP but lacks
  `compute.instances.setMetadata`, create, and delete.
- Expect a few minutes of assistant and recorder downtime. The recorder is
  normally idle after its 18:00 Europe/Berlin end time. Check first:

```bash
gcloud compute ssh douyin-youtube-compute-daily \
  --project=robust-helix-466315-c6 --zone=us-central1-a \
  --tunnel-through-iap --quiet \
  --command='systemctl is-active douyin-daily.service || true; systemctl list-timers douyin-daily.timer --no-pager'
```

If the recorder service is active, wait for it to finish. Its unit has
`RuntimeMaxSec=3h`.

## Rename

### 1. Stop the old instance

```bash
gcloud compute instances stop douyin-youtube-compute-daily \
  --project=robust-helix-466315-c6 --zone=us-central1-a --quiet
```

### 2. Make a machine image

```bash
gcloud compute machine-images create telegram-vm-image \
  --project=robust-helix-466315-c6 \
  --source-instance=douyin-youtube-compute-daily \
  --source-instance-zone=us-central1-a
```

The image name `telegram-vm-image` is a rollback point. Keep it until the new
instance has been stable for a few days.

### 3. Create `telegram-vm`

```bash
gcloud compute instances create telegram-vm \
  --project=robust-helix-466315-c6 \
  --zone=us-central1-a \
  --machine-type=e2-micro \
  --source-machine-image=telegram-vm-image \
  --tags=codex-telegram-webhook
```

A machine image normally restores the service account, scopes, metadata, and
tags. If the new instance is missing the service account or scopes, recreate it
with these flags (after deleting the failed attempt):

```bash
--service-account=douyin-daily-runner@robust-helix-466315-c6.iam.gserviceaccount.com \
--scopes=https://www.googleapis.com/auth/cloud-platform
```

The external IP is ephemeral and will change. Nothing currently depends on it
inbound: the assistant polls Telegram, the T3 tunnel is outbound, and the
recorder uses outbound Google APIs. For interactive SSH, look it up:

```bash
gcloud compute instances describe douyin-youtube-compute-daily \
  --project=robust-helix-466315-c6 --zone=us-central1-a \
  --format='value(networkInterfaces[0].accessConfigs[0].natIP)'
```

The address recorded here in earlier revisions (`34.69.80.68`) was stale. It
answered SSH from a different host, so connections failed with `Permission
denied (publickey)` while this VM's auth log recorded no attempt at all.

### 4. Verify the instance shape

```bash
gcloud compute instances describe telegram-vm \
  --project=robust-helix-466315-c6 --zone=us-central1-a \
  --format='yaml(name,status,machineType,tags,serviceAccounts,metadata.items.key,networkInterfaces[0].accessConfigs)'
```

Expected:

- `status: RUNNING`
- `machineType: e2-micro`
- tag `codex-telegram-webhook`
- service account `douyin-daily-runner@...` with `cloud-platform`
- `enable-oslogin` is `FALSE`, and `block-project-ssh-keys` is still present.
  When OS Login is enabled instead, sshd applies a `Match` block that sets
  `AuthorizedKeysFile /dev/null`: metadata keys and `~/.ssh/authorized_keys`
  stop authenticating and only OS Login certificates (Console SSH, `gcloud
  compute ssh`) work. Verify with
  `sudo sshd -T -C user=<user>,host=<host>,addr=<ip> | grep -i authorizedkeysfile`
  — plain `sshd -T` skips `Match` blocks and reports a misleading
  `.ssh/authorized_keys`.
- an ephemeral external IP

### 5. Point CI at the new name

```bash
gh variable set GCP_VM --body telegram-vm -R givilamer2/telegram-ai-vm
```

### 6. Verify the services and the boot fix

```bash
gcloud compute ssh telegram-vm \
  --project=robust-helix-466315-c6 --zone=us-central1-a \
  --tunnel-through-iap --quiet \
  --command='sudo systemctl is-active telegram-assistant.service telegram-assistant-tunnel.service telegram-assistant-proactive.service; curl -fsS http://127.0.0.1:7788/health; sudo systemctl is-active douyin-daily.timer; sudo systemctl is-enabled codex-telegram.service; sudo systemctl is-active codex-telegram.service || true'
```

Expected:

- all three `telegram-assistant*` units are `active`;
- health returns `status: ok`;
- `douyin-daily.timer` is `active`;
- `codex-telegram.service` is `masked` and `inactive`.

The mask is important. The old GCP `startup-script` still tries to enable and
restart `codex-telegram` on boot. Masking makes that attempt fail harmlessly,
so a reboot cannot bring back a second Telegram poller. The installer also masks
the legacy unit during cutover.

### 7. Smoke-test through the normal CI path

```bash
gh workflow run deploy.yml --ref main -R givilamer2/telegram-ai-vm -f mode=smoke
```

The smoke run sends a Telegram message and checks the model. It may take about a
minute. You can also send the bot a normal Telegram message.

### 8. Remove the old instance

Only after step 6 and 7 pass:

```bash
gcloud compute instances delete douyin-youtube-compute-daily \
  --project=robust-helix-466315-c6 --zone=us-central1-a --quiet
```

Keep `telegram-vm-image` for rollback. Delete it later with:

```bash
gcloud compute machine-images delete telegram-vm-image \
  --project=robust-helix-466315-c6
```

### 9. Optional: remove the stale startup script

The mask already protects the assistant, but removing the dead startup script
avoids a failed boot step. The recorder timer is already enabled on the disk, so
this does not disable it.

```bash
gcloud compute instances remove-metadata telegram-vm \
  --project=robust-helix-466315-c6 --zone=us-central1-a \
  --keys=startup-script
```

## Rollback

Before step 8, the old instance still exists. If the new instance fails:

```bash
gcloud compute instances delete telegram-vm \
  --project=robust-helix-466315-c6 --zone=us-central1-a --quiet
gcloud compute instances start douyin-youtube-compute-daily \
  --project=robust-helix-466315-c6 --zone=us-central1-a
gh variable set GCP_VM --body douyin-youtube-compute-daily \
  -R givilamer2/telegram-ai-vm
```

After step 8, recreate the old name from the image:

```bash
gcloud compute instances create douyin-youtube-compute-daily \
  --project=robust-helix-466315-c6 --zone=us-central1-a \
  --machine-type=e2-micro \
  --source-machine-image=telegram-vm-image \
  --tags=codex-telegram-webhook
```

Then restore the `GCP_VM` variable.

## What survives, and what changes

Survives:

- the boot disk and all files under `/opt`, `/var/lib`, `/etc`;
- the assistant's secrets, state, T3 keys, and the tunnel;
- the recorder's files, timer, and schedule;
- the masked `codex-telegram` unit and its `.disabled` unit file;
- the T3-side authorized keys.

Changes:

- GCP instance name (`telegram-vm`);
- VM hostname (`telegram-vm`);
- external IP;
- instance ID and OS Login host-key alias;
- CI target through the `GCP_VM` repository variable.

The recorder does not reference the old instance name. Its next timer run is
preserved. Do not edit its files or services.
