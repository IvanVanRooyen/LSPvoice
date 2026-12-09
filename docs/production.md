# LSPvoice production deployment: design, decisions and runbook

Status: updated 9 Dec 2026 (first updated 7 Dec after engineering's review); for engineering to
confirm the open points in section 6. The files it refers to are in `deploy/` (repository paths throughout).
Background and the original decisions table: [deployment-plan.md](deployment-plan.md); the
staff-testing server: [home-server.md](home-server.md).

**Names.** LSPvoice is this application (the service, image, settings, dashboard and documents).
LSPcare is the company's bedside TV service: callers hear "LSPcare's virtual support assistant", the
website is LSPcare's, and `lspcare-inventory.json` is LSPcare's own bed export. Settings were renamed
from `LSPCARE_*` to `LSPVOICE_*` and the config file from `twilio-pilot.json` to `lspvoice.json` on
7 Dec; the old names are still read.

Placeholders: `voice.example.com` (the voice agent's public hostname), `registry.example.com` (an
image registry), `<vpn-address>` (the VPS's address on the company VPN).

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
- **No privacy review or greeting notice.** Engineering's review (7 Dec) asks for this to be
  confirmed by whoever owns privacy and compliance before patients call: callers give names, phone
  numbers and possibly health details; that text passes through Twilio and Anthropic, which may
  process it outside Australia, and is kept as transcripts, so NSW health privacy law and the rules
  on overseas disclosure are likely to apply. **Open: for the project lead.**

Recommended by engineering's review (7 Dec), for the project lead to confirm:
- **Separate production credentials,** so the staff-testing server (a home server behind a
  Cloudflare tunnel) never holds them: a Twilio subaccount for production (with the support number),
  a production Anthropic API key, and a production Zoho OAuth client.

## 3. The VPS

- **Size:** 2 vCPU, 4 GB RAM, 40 GB disk is ample (each call mostly waits on the APIs).
- **OS:** any current Linux with Docker Engine and the compose plugin (for example Ubuntu 24.04 LTS).
- **Firewall, inbound:** 443 from anywhere to the reverse proxy (Twilio's addresses aren't fixed;
  the agent rejects requests without a valid Twilio signature); **80 too if the certificate uses
  Let's Encrypt HTTP-01**; SSH from the company network or VPN only; everything else closed.
- **Firewall, outbound HTTPS:** `api.twilio.com`, `api.anthropic.com`, the image registry, and
  Zoho: `accounts.zoho.com` and `desk.zoho.com` for an organisation in Zoho's US data centre (ours,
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

| File | What it does |
|---|---|
| `deploy/compose.production.yaml` | Runs `agent` and `dashboard` from a released image (no building on the VPS): read-only, unprivileged, all capabilities dropped, log rotation, memory limits, health checks; conversation text kept out of Docker's logs |
| `deploy/.env.production.example` | Every setting the VPS needs: image and tag, data folder, bind addresses and ports, public URL, backup key, time zone, dashboard sign-in |
| `deploy/release.sh` | Builds the image from the exact commit (`git archive`: no untracked or uncommitted files), runs the voice-agent tests inside the built image, then pushes it or saves it as a file; records the image digest in `release-log.txt` |
| `deploy/deploy.sh` | `./deploy.sh [--force] <commit>`: gets that image, drains (new calls get the fallback), waits until no call is in progress and nobody is queued (`--force` skips the wait), restarts, checks the agent, the dashboard and the public path, prints the digest and the rollback command |
| `deploy/backup.sh` | Archives the private folder, encrypted with age to `BACKUP_AGE_RECIPIENT`, keeps 30 days; run nightly |
| `deploy/twilio-fallback.xml` | The fallback message, to paste into a TwiML Bin |
| `Dockerfile` | The image: `python:3.14-slim` (pin a digest with `PYTHON_IMAGE`), dependencies pinned in `voice-agent/requirements.txt`, the code, knowledge and flows |

Every call's transcript records the commit that answered it. The image takes it from the `VERSION`
file, which `git archive` fills in with the commit (`export-subst` in `.gitattributes`), so building
from an export needs no build setting: `docker build -t lspvoice:<commit> .` in the unpacked export.
An image built straight from a checkout works the same but records the version as "unknown".

## 5. Running it safely

### Releasing (by hand)

1. In a checkout of the repository at the commit to release:
   `deploy/release.sh registry.example.com/lspvoice/lspvoice`. It builds `lspvoice:<commit>` from
   that commit only, runs the tests inside the image without network, pushes it and logs its digest.
   Without a registry: `deploy/release.sh --save`, copy `lspvoice-<commit>.tar.gz` to the VPS, and
   `gunzip -c lspvoice-<commit>.tar.gz | docker load` there (with `LSPVOICE_IMAGE=lspvoice`).
   To pin the base image: `PYTHON_IMAGE=python:3.14-slim@sha256:<digest> deploy/release.sh …`.
2. Staging first (the staff-testing server), then on the VPS: `./deploy.sh <commit>`. Compare the
   digest it prints with the one in `release-log.txt` (registry tags can be overwritten).
3. Rolling back: `./deploy.sh --force <previous commit>` (printed by every deploy).

### Deploys don't cut calls

`deploy.sh` first **drains** the agent: while `/data/private/draining` exists, `/voice` answers 503
and Twilio plays the fallback message, so no call can start between the idle check and the restart.
It then waits until no call is in progress and nobody is queued (up to 30 minutes), restarts, and
the new agent removes the drain file. `--force` skips the wait, for a broken release or a rollback:
calls in progress are cut. An aborted deploy removes the drain file again.

### Where call text can end up

- **Transcripts** in the data folder (`transcripts/`), with the reviews and issues: on the
  encrypted disk, in the encrypted backups, under the retention period (decision 8).
- **Not Docker's logs:** `LSPVOICE_LOG_CALL_TEXT=off` (set in the production compose file) keeps
  conversation lines out of the container output, which Docker stores in its own folder outside the
  data folder. What remains there is timing, errors (secrets redacted) and ticket numbers, rotated at
  5 × 10 MB per container.
- **Backups:** encrypted with age before they leave the folder; keep the private key off the VPS.

### Dashboard sign-in

Accounts are `login:role:password` entries in `DASHBOARD_ACCOUNTS`. Store a hash in place of each
password: `docker compose -f compose.production.yaml run --rm dashboard python auth.py --hash`
prints `pbkdf2-sha256.<iterations>.<salt>.<hash>`, which goes in the password's place. Plain
passwords still work, for the staff-testing server.

## 5a. The reverse proxy (engineering's own)

Engineering provides HTTPS in front of the agent with its own reverse proxy. It must:

- **Terminate HTTPS** for the voice hostname with a valid, publicly trusted certificate (Twilio
  rejects self-signed ones), and forward to `http://127.0.0.1:8101` (or `AGENT_BIND:AGENT_PORT`).
- **Forward only Twilio's paths:** `/voice`, `/end`, `/relay` (WebSocket), `/queue/wait`,
  `/queue/choice`, `/queue/left` and `/queue/rejoin`, as POST (and the WebSocket upgrade for
  `/relay`). Everything else, `/health` included, answers 404 from the internet. `/health` shows
  whether credentials are present and the ticket mode: check it from the VPS or from an allow-listed
  monitoring address.
- **Pass WebSockets** for `/relay`, with read and send timeouts of **at least 16 minutes**: each call
  holds one WebSocket for up to 15.
- **Not rewrite the host or the path.** Twilio signs every request with the exact URL it called, and
  the agent checks it against its configured public URL (`https://<voice hostname>`, no prefix).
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
    location ~ ^/(voice|end|relay|queue/(wait|choice|left|rejoin))$ {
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
| 4 | Image registry | A private registry engineering already has; otherwise `release.sh --save` and copy the file | Engineering |
| 5 | Where the repository lives | Move it from the project lead's GitHub account to a company organisation (or company Git); until then engineering gets a `git archive` export (zip) of each release | Project lead, engineering |
| 6 | **The production phone number** | Keep the published support number and forward it to Twilio, or port it in | Project lead, support |
| 7 | **Fallback message** | Apologise and hang up (prepared); or forward to a staffed support line during hours | Project lead, support |
| 8 | Transcript retention | Keep 90 days, then delete (needs a small retention job) | Project lead |
| 9 | Backups | Nightly `backup.sh` (encrypted), copied off the VPS, 30 days | Engineering |
| 10 | Monitoring and alerts | Uptime check on `/health` from an allow-listed address; Twilio debugger alerts by email; disk space | Engineering |
| 11 | Who may deploy, and when | Project lead or engineering, outside busy hours, staging first | Both |
| 12 | **Privacy and compliance** | Confirm with whoever owns privacy before patients call (section 2) | Project lead |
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

1. **Engineering:** VPS, firewall, VPN, DNS and certificate, reverse proxy, registry (items 1–4).
2. **Production credentials** (item 13): the project lead creates them; they go straight into the
   VPS's private folder, never through the staff-testing server.
3. **First deployment on the VPS:**
   ```sh
   sudo mkdir -p /srv/lspvoice-prod/data/{private,runs} && sudo chown -R 10001:10001 /srv/lspvoice-prod/data
   sudo chmod 700 /srv/lspvoice-prod/data/private
   # copy deploy/ to /srv/lspvoice-prod/deploy, then:
   cp .env.production.example .env        # fill in; dashboard passwords as hashes (section 5)
   age-keygen -o backup-key.txt           # on a machine other than the VPS; its public key → BACKUP_AGE_RECIPIENT
   # private/: lspvoice.json, zoho-desk.json, lspcare-inventory.json (owner 10001, files 600)
   ./deploy.sh <commit>                   # starts the agent and dashboard, checks them
   # reverse proxy: voice.example.com → http://127.0.0.1:8101, Twilio's paths only (section 5a)
   ```
4. **Production settings** (dashboard → Settings, or `configure.py --set`): production mode (once
   built), tickets live, ticket subject prefix, texting live, calls at once 6, queue on.
5. **Fallback:** Twilio Console → TwiML Bins → create one from `deploy/twilio-fallback.xml`, then
   `docker compose -f compose.production.yaml exec agent python configure.py --fallback-url <its URL>`.
   Twilio uses it when `/voice` returns an error (also while draining for a deploy) or doesn't answer
   within 15 seconds; it doesn't apply to a call already talking to the agent.
6. **Point a number at it and test:** `configure.py --public-url https://voice.example.com`, then
   `--update-number` (a temporary or test number first), and make test calls. Test the fallback by
   stopping the agent and calling.
7. **Cut-over:** point the support number at production at a quiet time; watch the first calls on
   the dashboard. Rolling back = pointing the number back.
8. **After:** daily review of calls for the first two weeks, then weekly; releases through staging.

## 9. Operating (on the VPS, in the deployment folder)

| Task | Command |
|---|---|
| Deploy | `./deploy.sh <commit>` |
| Roll back, or deploy a fix now | `./deploy.sh --force <commit>` |
| Status | `docker compose -f compose.production.yaml ps` |
| Logs | `docker compose -f compose.production.yaml logs -f agent` (also `dashboard`) |
| Change a setting | Dashboard → Settings, or `docker compose -f compose.production.yaml exec agent python configure.py --set key=value` |
| Calls in progress | Dashboard live call panel, or `... exec agent python transcripts.py --list` |
| Backup | `./backup.sh /var/backups/lspvoice 30` (nightly from root's crontab) |
| A dashboard password hash | `docker compose -f compose.production.yaml run --rm dashboard python auth.py --hash` |
| Point the number here | `... exec agent python configure.py --public-url https://voice.example.com`, then `--update-number` |
| Set the fallback | `... exec agent python configure.py --fallback-url <TwiML Bin URL>` |

## 10. Questions for engineering

1. Which VPS provider and plan, in a Sydney region? Who looks after the OS and Docker updates?
2. How should the VPS join the company VPN, and what address will the dashboard listen on? Is TLS
   needed for the dashboard inside the VPN?
3. Which hostname for the voice agent, and who manages DNS and its certificate (HTTP-01 needs port 80)?
4. Which reverse proxy, and can it meet section 5a (Twilio's paths only, WebSockets open 16 minutes,
   host and path unchanged, no buffering)?
5. Is there a private image registry we should push to, or should releases be copied to the VPS?
6. Should the repository move to a company GitHub organisation (or other company Git)?
7. Off-VPS backups: where should the encrypted archives go, and who holds the age private key?
8. Monitoring: which uptime and alerting tools, the monitoring address to allow for `/health`, and
   who is alerted out of hours?
9. Who may deploy to production, and is an approval step needed?
10. Any security review needed before go-live?
