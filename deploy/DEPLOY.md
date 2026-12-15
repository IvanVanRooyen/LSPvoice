# Deploying LSPvoice (production)

This folder is one release of LSPvoice: everything needed to build and run it with Docker. The
development team owns the code, testing and releases; each release arrives as `lspvoice-<release>.zip`
(numbered 1.0, 1.05, 1.10 and so on; `curl -s http://127.0.0.1:8101/health` shows the live one)
(already tested), and production builds and deploys it from this folder. No git, registry or other
tools are needed. The full design and its reasons are in `docs/production.md`.

## What the VPS needs

- Linux with **Docker CE** and its **compose plugin** (`docker compose version` should print v2.x).
  This folder's `compose.yaml` describes the two containers; you don't need to write or edit any.
- `unzip`, `curl`, and `age` for encrypted backups (`apt install unzip curl age` on Ubuntu).
- The reverse proxy, firewall, VPN and DNS described in `docs/production.md` (sections 3 and 5a).

## Layout on the VPS

Everything lives under one folder, `/srv/lspvoice` in this runbook. Another place works the same,
for example `/opt/lspvoice`: `deploy.sh` uses the folder its release sits in (`<folder>/releases/...`),
so use that path wherever this runbook says `/srv/lspvoice`:

```
/srv/lspvoice/
  .env                    settings, kept for every release (from .env.example; owner root, mode 600)
  data/                   ALL of LSPvoice's data: never inside a container or a release folder
    private/              credentials, settings, inventory, transcripts, reviews, issues, queue, call logs
    runs/                 test-run results
  releases/
    lspvoice-<release>/    one folder per release, unzipped as delivered
  current -> releases/lspvoice-<release>/   the live release (deploy.sh sets it)
```

**Data and logs stay outside the containers.** The containers are read-only: everything LSPvoice
writes goes to `/srv/lspvoice/data`, which is mounted in. Container logs go to the host's journal.
So a new release, a rebuild, or removing the containers (`docker compose down`) never touches the
data or the logs. Back up `/srv/lspvoice/data` and `/srv/lspvoice/.env`.

**Never delete, move or recreate `data/private`.** It holds the credentials, settings, bed list and
dashboard accounts, none of which are in any release: a new release can't bring them back. If its
owner or permissions are ever wrong (`PermissionError` in the logs, or `/health` saying the inventory
cannot be read), fix them in place: `sudo chown -R 10001:10001 /srv/lspvoice/data`, folders 700,
files 600, then `docker compose up -d --force-recreate`.

## First install (once)

```sh
sudo mkdir -p /srv/lspvoice/releases /srv/lspvoice/data/private /srv/lspvoice/data/runs
sudo chown -R 10001:10001 /srv/lspvoice/data          # the containers run as uid 10001
sudo chmod 700 /srv/lspvoice/data /srv/lspvoice/data/private /srv/lspvoice/data/runs
```

1. Unzip the first release (next section, steps 1 to 3), then copy its `.env.example` to
   `/srv/lspvoice/.env`, fill it in (`chmod 600`), and keep `LSPVOICE_DATA=/srv/lspvoice/data`.
   `VOICE_PUBLIC_URL` is required: the voice hostname, e.g. `https://voice.example.com` (no path).
2. Put the private files the development team sends (through the channel you choose, never email)
   into `/srv/lspvoice/data/private/`: `lspvoice.json`, `zoho-desk.json`, `lspcare-inventory.json`.
   Then `sudo chown 10001:10001 /srv/lspvoice/data/private/*` and `sudo chmod 600 /srv/lspvoice/data/private/*`
   (the agent refuses credentials that others can read).
3. Run `./deploy.sh` in the release folder (below).
4. Point the Twilio number at it, from `/srv/lspvoice/current`:
   `docker compose exec agent python configure.py --update-number`. It checks the address answers,
   points the number at `VOICE_PUBLIC_URL` + `/voice`, reads it back from Twilio and prints the old
   and new address. A test call then shows on this dashboard within seconds.

## Deploying a release

1. Copy `lspvoice-<release>.zip` to the VPS and check its SHA-256 against the one the development team
   sent: `sha256sum lspvoice-<release>.zip`.
2. `cd /srv/lspvoice/releases && unzip /path/to/lspvoice-<release>.zip`
3. `cd lspvoice-<release>`
4. `./deploy.sh`

`deploy.sh` links `.env` to `/srv/lspvoice/.env`, builds the image `lspvoice:<release>` while calls
carry on, then stops new calls (they hear the fallback message), waits until no call is in progress
and nobody is queued (up to 30 minutes), restarts both containers on the new image, and checks that
the agent reports the new version, the dashboard answers and the public path works. It ends by
printing the command to roll back.

Without the script, the same is `ln -s /srv/lspvoice/.env .env && docker compose up -d --build` in the
release folder, but that restarts at once and cuts any call in progress.

## Rolling back

Run `./deploy.sh --force` in the previous release's folder (the exact command is printed by every
deploy). Its image is still on the VPS, so nothing is rebuilt; `--force` restarts without waiting.

## Everyday commands

Run these in `/srv/lspvoice/current`:

| Task | Command |
|---|---|
| Status | `docker compose ps` (both should be "healthy") |
| Which release is live | `curl -s http://127.0.0.1:8101/health` (`"version"`) |
| Change the voice hostname | Edit `VOICE_PUBLIC_URL` in `/srv/lspvoice/.env`, then `docker compose up -d` and `docker compose exec agent python configure.py --update-number` |
| Logs | `docker compose logs -f agent` (or `dashboard`); also `journalctl CONTAINER_TAG=lspvoice-prod-agent-1` |
| Restart (cuts calls in progress) | `docker compose restart agent` |
| Stop | `docker compose down` (data and logs are kept; callers hear the fallback message) |
| Dashboard accounts | Managed by owners on the dashboard's Accounts page; nothing to do here. If no owner can sign in: `docker compose exec dashboard python auth.py --set-password <login> --role owner` |
| Nightly backup (cron, as root) | `30 2 * * * /srv/lspvoice/current/backup.sh /srv/lspvoice-backups` (encrypted to `BACKUP_AGE_RECIPIENT`; copy them off the VPS) |
| Tidy old releases | keep the last two; `docker image rm lspvoice:<old release>` and remove its folder |

Don't edit files in a release folder: changes come as a new release from the development team. The
only file you edit is `/srv/lspvoice/.env` (then `docker compose up -d` in `current` applies it).
