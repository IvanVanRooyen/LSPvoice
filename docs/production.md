# LSPvoice production deployment: design, decisions and runbook

Status: updated 9 Dec 2026 after engineering's second reply (releases are self-contained zips that
engineering builds and deploys; no git or registry). For engineering to confirm the open points in
section 6. Repository paths are used throughout; in a release zip the files from `deploy/` sit at the
top of the folder (section 4), and `DEPLOY.md` there is engineering's runbook.
Background and the original decisions table: [deployment-plan.md](deployment-plan.md); the
staff-testing server: [home-server.md](home-server.md).

**Names.** LSPvoice is this application (the service, image, settings, dashboard and documents).
LSPcare is the company's bedside TV service: callers hear "LSPcare's virtual support assistant", the
website is LSPcare's, and `lspcare-inventory.json` is LSPcare's own bed export. Settings were renamed
from `LSPCARE_*` to `LSPVOICE_*` and the config file from `twilio-pilot.json` to `lspvoice.json` on
7 Dec; the old names are still read.

Placeholders: `voice.example.com` (the voice agent's public hostname) and `<vpn-address>` (the VPS's
address on the company VPN).

## 1. What goes live

The system staff are testing now, at Royal North Shore only (about 1,000 beds), on an Australian VPS:

| Part | What it is | Reachable from |
|---|---|---|
| Reverse proxy (engineering's own) | HTTPS for Twilio at the voice hostname, passing only Twilio's paths to the agent | The internet, port 443 |
| `agent` (`app.py`) | The voice agent, plain HTTP on 8101: up to 6 calls at once, then a queue | The reverse proxy only |
| `dashboard` (`dashboard.py`) | Calls, reviews, issues, settings; sign-in with roles | **The company VPN only** |
| Private data | Credentials, settings, inventory, transcripts, reviews, issues, queue and logs | A folder on the VPS, mounted into the agent and dashboard |
| Twilio fallback | A TwiML Bin hosted by Twilio: what callers hear when the agent is down or restarting | Twilio itself |

```
 Caller ──phone──► Twilio ──HTTPS + WSS──► voice.example.com:443 ──► proxy ──► agent ──► Anthropic API
                     │  ▲                                                        │  └──► Zoho Desk API
                     │  └──── texts, queue moves (Twilio REST API) ◄─────────────┘
                     └── agent down, draining or too slow ──► TwiML Bin: "Sorry … try again in a few minutes"
 Staff ──company VPN──► <vpn-address>:8102 ──► dashboard (same VPS, same private folder)
```

## 2. Decisions so far

Project lead, 3 Dec 2026:
- **Hosting:** an Australian VPS (Sydney region).
- **Transcripts:** kept in production (reviews and troubleshooting depend on them).
- **Accounts:** Twilio, Zoho and Anthropic are in the company's name, with auto top-up.
- **Releases:** built by hand (no CI pipeline) and deployed when needed.
- **Dashboard:** internal only, through the company VPN.
- **Twilio fallback:** needed.
- **No privacy review or greeting notice.** Engineering's review (7 Dec) asked for this to be
  confirmed; the project lead confirmed it on 9 Dec. **Closed.**

Project lead with engineering, 9 Dec 2026:
- **Development and production are separate.** The development team owns the application: changes,
  testing, versions, the repository and decisions. Engineering (production) builds the image and
  deploys it. Engineering never needs the repository or git.
- **Releases are self-contained zips.** Each release is `lspvoice-<commit>.zip`, made and tested by the
  development team (`deploy/make_release.py`), with the source and everything needed to build and run
  it. Engineering unzips it on the VPS and runs `./deploy.sh` (or `docker compose up -d --build`) in
  the folder. Docker CE with the compose plugin is the only tooling needed.
- **Data and logs stay outside the containers,** so a new release never touches them (section 5).

Recommended by engineering's review (7 Dec), for the project lead to confirm:
- **Separate production credentials,** so the staff-testing server (a home server behind a
  Cloudflare tunnel) never holds them: a Twilio subaccount for production (with the support number),
  a production Anthropic API key, and a production Zoho OAuth client.

## 3. The VPS

- **Size:** 2 vCPU, 4 GB RAM, 40 GB disk is ample (each call mostly waits on the APIs).
- **OS:** any current Linux with **Docker CE** and its compose plugin (`docker compose`, v2), for
  example Ubuntu 24.04 LTS; plus `unzip`, `curl` and `age`.
- **Firewall, inbound:** 443 from anywhere to the reverse proxy (Twilio's addresses aren't fixed;
  the agent rejects requests without a valid Twilio signature); **80 too if the certificate uses
  Let's Encrypt HTTP-01**; SSH from the company network or VPN only; everything else closed.
- **Firewall, outbound HTTPS:** `api.twilio.com`, `api.anthropic.com`; for building each release,
  Docker Hub (the `python:3.14-slim` base image), `deb.debian.org` (one package) and `pypi.org` with
  `files.pythonhosted.org` (Python packages); and Zoho: `accounts.zoho.com` and `desk.zoho.com` for an organisation in Zoho's US data centre (ours,
  per `zoho-desk.json`); an Australian-data-centre organisation uses `accounts.zoho.com.au` and
  `desk.zoho.com.au`.
- **Company VPN:** the VPS joins it, and the dashboard listens only on that address
  (`DASHBOARD_BIND=<vpn-address>`). The dashboard speaks plain HTTP inside the VPN; put it behind the
  company's internal HTTPS proxy if the standard asks for TLS there too.
- **DNS:** an A record for the voice hostname pointing at the VPS's public IP.
- **Disk:** encrypted; the private folder holds secrets and call text.
- **Time zone:** `Australia/Sydney` in the containers (`TZ`; also the image's default now).

Staging (the test number) stays on the staff-testing server (`compose.yaml`); the VPS runs
production only. A release goes to staging first, then production.

### Why 6 calls at once

From the capacity estimate for about 1,000 beds (3.5-minute calls, 15% of a day's calls in the
busiest hour, Erlang B): at 100 calls a day, 6 lines turn away about 0.03% of callers in the peak
hour, and at 200 a day about 0.7%. Callers beyond 6 wait in a queue (with a callback option) rather
than being turned away. The limit is the `max_calls` setting (1 to 20), so it can rise without a
release once real call volumes are known. One process, no redundancy: a deliberate choice for this
size (calls and the queue are held in memory); a second replica would need shared state.

## 4. Files

A release zip holds one folder, `lspvoice-<commit>/`: the full source of that commit and, at the top,
the files production uses. In the repository they live in `deploy/`; `make_release.py` puts them at
the top of the release.

| In the release | From the repository | What it does |
|---|---|---|
| `DEPLOY.md` | `deploy/DEPLOY.md` | Engineering's runbook: layout on the VPS, first install, deploying, rolling back, everyday commands |
| `compose.yaml` | `deploy/compose.production.yaml` | Builds the image `lspvoice:<commit>` from the folder and runs `agent` and `dashboard`: read-only, unprivileged, all capabilities dropped, memory limits, health checks, logs to the host's journal, conversation text kept out of the logs |
| `.env.example` | `deploy/.env.production.example` | Every setting the VPS needs: data folder, bind addresses and ports, the public address (`VOICE_PUBLIC_URL`), backup key, time zone, dashboard sign-in. Copied once to `/srv/lspvoice/.env` |
| `deploy.sh` | `deploy/deploy.sh` | `./deploy.sh [--force]` in a release folder: builds, drains (new calls get the fallback), waits until no call is in progress and nobody is queued (`--force` skips the wait), restarts, checks the version, the dashboard and the public path, prints the rollback command |
| `backup.sh` | `deploy/backup.sh` | Archives the private data, encrypted with age to `BACKUP_AGE_RECIPIENT`, keeps 30 days; run nightly |
| `twilio-fallback.xml` | `deploy/twilio-fallback.xml` | The fallback message, to paste into a TwiML Bin |
| `Dockerfile` | `Dockerfile` | The image: `python:3.14-slim`, dependencies pinned in `voice-agent/requirements.txt`, the code, knowledge and flows |
| `VERSION` | `VERSION` | The release's commit, written in by `git archive`; every call's transcript records it, and `/health` reports it |

Left out of releases: the staff-testing `compose.yaml` and `.env.example`, development scripts
(`scripts/`, `run.ps1`, `run.sh`), `CLAUDE.md`, and `make_release.py` itself.

## 5. Running it safely

### Releasing

1. **Development team:** the commit runs on staging (the staff-testing server) first. Then it gets the
   next release number (steps of 0.05: 1.0, 1.05, 1.10 ...) as a git tag (`v1.05`), and, from a clean
   checkout of it: `python deploy/make_release.py`. It exports the commit with `git archive` (only
   committed files), writes the number into `RELEASE`, runs every offline test on that export, arranges
   the production files and writes `build/releases/lspvoice-<release>.zip`, printing its SHA-256. The zip and the SHA-256 go to
   engineering by separate channels.
2. **Engineering:** checks the SHA-256, unzips into `/srv/lspvoice/releases/` and runs `./deploy.sh` in
   the new folder (`DEPLOY.md`). The image is built on the VPS from that folder.
3. **Rolling back:** `./deploy.sh --force` in the previous release's folder (printed by every deploy);
   its image is still on the VPS, so nothing is rebuilt.

### Data and logs stay outside the containers

The containers are read-only; LSPvoice writes only to `/data`, a bind mount of `LSPVOICE_DATA`
(`/srv/lspvoice/data` on the host): credentials, settings, inventory, transcripts, reviews, issues,
the call queue and call logs in `private/`, test runs in `runs/`. Settings are in `/srv/lspvoice/.env`,
outside the release folders. Container logs go to the host's journal (logging driver `journald`), not
to a file Docker deletes with the container. So a new release, a rebuild or `docker compose down`
keeps all of it; backups cover `/srv/lspvoice/data` and `/srv/lspvoice/.env`.

### Deploys don't cut calls

`deploy.sh` first **drains** the agent: while `/data/private/draining` exists, `/voice` answers 503
and Twilio plays the fallback message, so no call can start between the idle check and the restart.
It then waits until no call is in progress and nobody is queued (up to 30 minutes), restarts, and
the new agent removes the drain file. `--force` skips the wait, for a broken release or a rollback:
calls in progress are cut. An aborted deploy removes the drain file again.

### Where call text can end up

- **Transcripts** in the data folder (`transcripts/`), with the reviews and issues: on the
  encrypted disk, in the encrypted backups, under the retention period (decision 8).
- **Not the logs:** `LSPVOICE_LOG_CALL_TEXT=off` (set in the production compose file) keeps
  conversation lines out of the container output, which goes to the host's journal. What remains
  there is timing, errors (secrets redacted) and ticket numbers, kept as the journal's own retention
  settings say.
- **Backups:** encrypted with age before they leave the folder; keep the private key off the VPS.

### Dashboard sign-in

Accounts live in the data folder (`private/accounts.json`) and are managed by owners on the
dashboard's Accounts page: add a person, change a role, reset a password, remove access. Anyone can
change their own password (the link under their name). Passwords are stored only as hashes, every
change is in the audit log, and a reset, role change or removal signs that person out at once.
`DASHBOARD_ACCOUNTS` in `.env` only seeds the accounts on the very first start. If no owner can sign
in, engineering resets one on the VPS: in the live release folder,
`docker compose exec dashboard python auth.py --set-password <login> --role owner`.

## 5a. The reverse proxy (engineering's own)

Engineering provides HTTPS in front of the agent with its own reverse proxy. It must:

- **Terminate HTTPS** for the voice hostname with a valid, publicly trusted certificate (Twilio
  rejects self-signed ones), and forward to `http://127.0.0.1:8101` (or `AGENT_BIND:AGENT_PORT`).
- **Forward only Twilio's paths:** `/voice`, `/end`, `/relay` (WebSocket), `/queue/wait`,
  `/queue/choice`, `/queue/left`, `/queue/rejoin`, `/transfer/whisper` and `/transfer/done`, as POST
  (and the WebSocket upgrade for `/relay`). A release that adds a path says so in its message. Everything else, `/health` included, answers 404 from the internet. `/health` shows
  whether credentials are present and the ticket mode: check it from the VPS or from an allow-listed
  monitoring address.
- **Pass WebSockets** for `/relay`, with read and send timeouts of **at least 16 minutes**: each call
  holds one WebSocket for up to 15.
- **Not rewrite the host or the path.** Twilio signs every request with the exact URL it called, and
  the agent checks it against `VOICE_PUBLIC_URL` in `.env` (`https://<voice hostname>`, no prefix).
- **Not buffer or cache** responses.

An nginx example:

```nginx
map $http_upgrade $connection_upgrade { default upgrade; '' close; }

server {
    listen 443 ssl;
    server_name voice.example.com;
    ssl_certificate     /etc/ssl/voice.example.com/fullchain.pem;
    ssl_certificate_key /etc/ssl/voice.example.com/privkey.pem;

    # Only the paths Twilio calls.
    location ~ ^/(voice|end|relay|queue/(wait|choice|left|rejoin)|transfer/(whisper|done))$ {
        proxy_pass http://127.0.0.1:8101;
        proxy_http_version 1.1;
        proxy_set_header Host $host;                 # unchanged, for Twilio's signature
        proxy_set_header Upgrade $http_upgrade;      # WebSocket (/relay)
        proxy_set_header Connection $connection_upgrade;
        proxy_read_timeout 1000s;                    # > 15-minute calls
        proxy_send_timeout 1000s;
        proxy_buffering off;
    }

    # Uptime checks from the monitoring service only (its address in place of the example).
    location = /health {
        allow 192.0.2.10;
        deny all;
        proxy_pass http://127.0.0.1:8101;
    }

    location / { return 404; }
}
```

Check it with a test call; `deploy.sh` checks the path through the proxy when `VOICE_PUBLIC_URL`
is set in `.env` (a request without Twilio's signature is refused by the agent, which proves the
proxy reaches it).

## 6. Still to decide or confirm

| # | Item | Recommendation | Who |
|---|---|---|---|
| 1 | Which VPS provider and plan | A Sydney region from a provider engineering already uses | Engineering |
| 2 | Voice hostname, DNS and certificate | `voice.<company domain>`, A record to the VPS | Engineering, DNS owner |
| 3 | How the VPS joins the company VPN | Whatever the VPN supports for servers | Engineering |
| 4 | How release zips reach the VPS | A channel engineering chooses; the SHA-256 sent separately | Engineering |
| 5 | Where the repository lives | **Decided (9 Dec):** it stays with the development team; engineering gets release zips only | — |
| 6 | **The production phone number** | Keep the published support number and forward it to Twilio, or port it in | Project lead, support |
| 7 | **Fallback message** | Apologise and hang up (prepared); or forward to a staffed support line during hours | Project lead, support |
| 8 | Transcript retention | Keep 90 days, then delete (needs a small retention job) | Project lead |
| 9 | Backups | Nightly `backup.sh` (encrypted), copied off the VPS, 30 days | Engineering |
| 10 | Monitoring and alerts | Uptime check on `/health` from an allow-listed address; Twilio debugger alerts by email; disk space | Engineering |
| 11 | Who may deploy, and when | **Decided (9 Dec):** engineering deploys the releases the development team sends, after staging; at quiet times | — |
| 12 | Privacy and compliance | **Closed (9 Dec):** no privacy review or greeting notice (section 2) | — |
| 13 | **Separate production credentials** | Twilio subaccount, own Anthropic key, own Zoho OAuth client (section 2) | Project lead |

## 7. Changes to the agent before go-live

Code and settings on our side, none large:

1. **A production mode.** The prompt still says it is "answering a staff-test line" and to use
   "fictional patient details only", and invites staff testers to report problems. A setting
   (`audience = staff_test | live`) should switch the prompt and turn the report-problem tool off.
2. **Ticket subject prefix:** `[TEST] ` today; empty (or an agreed prefix) in production.
3. **Cash advance:** the agent says 24 hours; the website terms (clause 9) say 12. Align one.
4. **Retention job** for transcripts and reviews (item 8).
5. **Open website questions** (concessions wording, support numbers, the website helpdesk).
6. **Payment links:** when the payment system's API is ready, the texted link becomes one per caller.

## 8. Go-live plan

1. **Engineering:** VPS with Docker CE, firewall, VPN, DNS and certificate, reverse proxy (items 1–4).
2. **Production credentials** (item 13): the project lead creates them; they go straight into the
   VPS's private folder, never through the staff-testing server.
3. **First deployment on the VPS:** `DEPLOY.md` in the release, "First install": the folders under
   `/srv/lspvoice`, `/srv/lspvoice/.env` from `.env.example` (dashboard passwords as hashes), the
   private files (`lspvoice.json`, `zoho-desk.json`, `lspcare-inventory.json`, owner 10001, files 600),
   then `./deploy.sh`. The age key pair for backups is made on a machine other than the VPS
   (`age-keygen`); only its public key goes in `BACKUP_AGE_RECIPIENT`.
4. **Production settings** (dashboard → Settings, or `configure.py --set`): production mode (once
   built), tickets live, ticket subject prefix, texting live, calls at once 6, queue on.
5. **Fallback:** Twilio Console → TwiML Bins → create one from `deploy/twilio-fallback.xml`, then
   in `/srv/lspvoice/current`: `docker compose exec agent python configure.py --fallback-url <its URL>`.
   Twilio uses it when `/voice` returns an error (also while draining for a deploy) or doesn't answer
   within 15 seconds; it doesn't apply to a call already talking to the agent.
6. **Point a number at it and test:** with `VOICE_PUBLIC_URL` set in `.env`, run `configure.py`
   `--update-number` (a temporary or test number first), and make test calls. Test the fallback by
   stopping the agent and calling.
7. **Cut-over:** point the support number at production at a quiet time; watch the first calls on
   the dashboard. Rolling back = pointing the number back.
8. **After:** daily review of calls for the first two weeks, then weekly; releases through staging.

## 9. Operating (on the VPS, in `/srv/lspvoice/current`)

| Task | Command |
|---|---|
| Deploy a release | in its unzipped folder: `./deploy.sh` |
| Roll back, or deploy a fix now | in that release's folder: `./deploy.sh --force` |
| Which release is live | `curl -s http://127.0.0.1:8101/health` (`"version"`) |
| Status | `docker compose ps` |
| Logs | `docker compose logs -f agent` (also `dashboard`) |
| Change a setting | Dashboard → Settings, or `docker compose exec agent python configure.py --set key=value` |
| Review calls (development team) | Dashboard → Calls, filter, then **Export for review** (owners): one zip with every call in full, the review reports and the issues |
| Calls in progress | Dashboard live call panel, or `docker compose exec agent python transcripts.py --list` |
| Backup | `./backup.sh /var/backups/lspvoice 30` (nightly from root's crontab, as `/srv/lspvoice/current/backup.sh`) |
| Dashboard accounts | Owners, on the Accounts page. Locked out: `docker compose exec dashboard python auth.py --set-password <login> --role owner` |
| Point the number here | `docker compose exec agent python configure.py --update-number` (uses `VOICE_PUBLIC_URL` from `.env`) |
| Set the fallback | `... exec agent python configure.py --fallback-url <TwiML Bin URL>` |
| Transfer to a person | Dashboard → Settings → Transfer to support: on, the support number (a line that rings staff phones directly, with no greeting or voicemail before 40 seconds), hours, ring time, whisper |
| Zoho contact and accounts for tickets | Every ticket's contact is LSPvoice and its account is the hospital's (never a contact made from the caller): `docker compose exec agent python zoho_desk.py --set-contact <LSPvoice contact ID>` and `--set-account "Royal North Shore Hospital" <account ID>`; `zoho_desk.py --check` lists them |

## 10. Questions for engineering

1. Which VPS provider and plan, in a Sydney region? Who looks after the OS and Docker updates?
2. How should the VPS join the company VPN, and what address will the dashboard listen on? Is TLS
   needed for the dashboard inside the VPN?
3. Which hostname for the voice agent, and who manages DNS and its certificate (HTTP-01 needs port 80)?
4. Which reverse proxy, and can it meet section 5a (Twilio's paths only, WebSockets open 16 minutes,
   host and path unchanged, no buffering)?
5. How should release zips (and, once, the private files) reach the VPS?
6. Is the host journal fine for container logs, or should they go to a central log service too?
7. Off-VPS backups: where should the encrypted archives go, and who holds the age private key?
8. Monitoring: which uptime and alerting tools, the monitoring address to allow for `/health`, and
   who is alerted out of hours?
9. Who may deploy to production, and is an approval step needed?
10. Any security review needed before go-live?
