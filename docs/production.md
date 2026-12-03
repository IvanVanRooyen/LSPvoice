# Production deployment: design, decisions and runbook

Status: updated 3 Dec 2026 with the project lead's decisions; for engineering to confirm the open
points in section 5. The files it refers to are in `deploy/`. Background and the original decisions
table: [deployment-plan.md](deployment-plan.md); the staff-testing server: [home-server.md](home-server.md).

Placeholders: `voice.example.com` (the voice agent's public hostname), `registry.example.com` (an
image registry), `<vpn-address>` (the VPS's address on the company VPN).

## 1. What goes live

The system staff are testing now, at Royal North Shore only (about 1,000 beds), on an Australian VPS:

| Part | What it is | Reachable from |
|---|---|---|
| Reverse proxy (engineering's own) | HTTPS for Twilio at the voice hostname, passing requests to the agent | The internet, port 443 |
| `agent` (`app.py`) | The voice agent, plain HTTP on 8101: up to 6 calls at once, then a queue | The reverse proxy only |
| `dashboard` (`dashboard.py`) | Calls, reviews, issues, settings; sign-in with roles | **The company VPN only** |
| Private data | Credentials, settings, inventory, transcripts, reviews, issues, queue and logs | A folder on the VPS, mounted into the agent and dashboard |
| Twilio fallback | A TwiML Bin hosted by Twilio: what callers hear when the agent is down | Twilio itself |

```
 Caller ──phone──► Twilio ──HTTPS + WSS──► voice.example.com:443 ──► proxy ──► agent ──► Anthropic API
                     │  ▲                                                        │  └──► Zoho Desk API
                     │  └──── texts, queue moves (Twilio REST API) ◄─────────────┘
                     └── agent down or too slow ──► TwiML Bin: "Sorry … try again in a few minutes"
 Staff ──company VPN──► <vpn-address>:8102 ──► dashboard (same VPS, same private folder)
```

Decided (3 Dec 2026):
- **Hosting:** an Australian VPS (Sydney region).
- **Transcripts:** kept in production (reviews and troubleshooting depend on them).
- **No privacy review or greeting notice** is needed.
- **Accounts:** Twilio, Zoho and Anthropic are already in the company's name, with auto top-up for
  spend. The GitHub repository is still under the project lead's own account.
- **Releases:** built by hand (no CI pipeline) and pushed when needed.
- **Dashboard:** internal only, through the company VPN. No Cloudflare.
- **Twilio fallback:** needed, for when the agent is down.

## 2. The VPS

- **Size:** 2 vCPU, 4 GB RAM, 40 GB disk is ample (each call mostly waits on the APIs). About
  A$40–80 a month in a Sydney region.
- **OS:** any current Linux with Docker Engine and the compose plugin (for example Ubuntu 24.04 LTS).
- **Firewall:** inbound 443 from anywhere to the reverse proxy (Twilio's addresses aren't fixed; the
  agent rejects requests without a valid Twilio signature); SSH from the company
  network or VPN only; everything else closed. Outbound HTTPS to `api.twilio.com`,
  `api.anthropic.com`, `accounts.zoho.com`, `desk.zoho.com` and the image registry.
- **Company VPN:** the VPS joins it (a VPN client or site-to-site link), and the dashboard listens
  only on that address (`DASHBOARD_BIND=<vpn-address>`).
- **DNS:** an A record for the voice hostname pointing at the VPS's public IP.
- **Disk:** encrypted if the provider offers it; the private folder holds secrets and call text.
- **Time zone:** `Australia/Sydney` in the containers (Royal North Shore is in NSW; the staff test
  used Adelaide time).

Staging (the test number) stays on the staff-testing server (`compose.yaml`), which already runs it;
the VPS runs production only. A release goes to staging first, then production.

## 3. Files

| File | What it does |
|---|---|
| `deploy/compose.production.yaml` | Runs `agent` and `dashboard` from a released image (no building on the VPS): read-only, unprivileged, log rotation, memory limits, health checks. The agent is published on `AGENT_BIND:AGENT_PORT` for the reverse proxy |
| `deploy/.env.production.example` | Every setting the VPS needs: image and tag, data folder, ports, time zone, voice hostname, dashboard address and sign-in |
| `deploy/release.sh` | Builds the image for the current commit, **runs every offline test inside it**, then pushes it to a registry, or with `--save` writes a file to copy to the VPS |
| `deploy/deploy.sh` | `./deploy.sh <commit>`: gets that image, **waits until no call is in progress and nobody is queued**, restarts, checks `/health`, prints the rollback command |
| `deploy/backup.sh` | Archives the private folder (owner-only), keeps 30 days; run nightly from cron |
| `deploy/twilio-fallback.xml` | The fallback message, to paste into a TwiML Bin |

The image is built from the same `Dockerfile` as the staff-testing server, so what is tested is what
goes live, and every call's transcript records the commit that answered it.

## 4. Releasing (by hand)

1. On a PC or server with Docker, in a clean checkout of the commit to release:
   `deploy/release.sh registry.example.com/lspcare/lspvoice`. It refuses uncommitted changes, builds
   `lspvoice:<commit>`, runs the offline tests inside the image without network, and pushes.
   Without a registry: `deploy/release.sh --save`, copy `lspvoice-<commit>.tar.gz` to the VPS and
   run `gunzip -c lspvoice-<commit>.tar.gz | docker load` there (with `LSPVOICE_IMAGE=lspvoice`).
2. Staging first (the staff-testing server), then on the VPS, in the deployment folder:
   `./deploy.sh <commit>`. It waits for a quiet moment (up to 30 minutes), restarts, checks health.
3. Rolling back: `./deploy.sh <previous commit>` (printed by every deploy).

## 4a. The reverse proxy (engineering's own)

Engineering provides HTTPS in front of the agent with its own reverse proxy (nginx, Traefik,
HAProxy, a load balancer, or the company's existing proxy). It must:

- **Terminate HTTPS** for the voice hostname with a valid, publicly trusted certificate (Twilio
  rejects self-signed ones), and forward to `http://127.0.0.1:8101` (or `AGENT_BIND:AGENT_PORT`).
- **Pass WebSockets** for `/relay` (the `Upgrade` and `Connection` headers), with read and send
  timeouts of **at least 16 minutes**: each call holds one WebSocket for up to 15.
- **Not rewrite the host or the path.** Twilio signs every request with the exact URL it called,
  and the agent checks it against its configured public URL (`configure.py --public-url`). The
  public URL must be exactly `https://<voice hostname>` with no path prefix.
- **Not buffer or cache** responses (`/voice` answers in under a second; the WebSocket streams).
- Publish nothing else: not the dashboard, not `/health` beyond what monitoring needs.

An nginx example (the same logic applies to any proxy):

```nginx
server {
    listen 443 ssl;
    server_name voice.example.com;
    ssl_certificate     /etc/ssl/voice.example.com/fullchain.pem;
    ssl_certificate_key /etc/ssl/voice.example.com/privkey.pem;

    location / {
        proxy_pass http://127.0.0.1:8101;
        proxy_http_version 1.1;
        proxy_set_header Host $host;                 # unchanged, for Twilio's signature
        proxy_set_header Upgrade $http_upgrade;      # WebSocket (/relay)
        proxy_set_header Connection $connection_upgrade;
        proxy_read_timeout 1000s;                    # > 15-minute calls
        proxy_send_timeout 1000s;
        proxy_buffering off;
    }
}
map $http_upgrade $connection_upgrade { default upgrade; '' close; }
```

Check it with `curl -s https://voice.example.com/health` (from outside) and a test call.

## 5. Still to decide or confirm

| # | Item | Recommendation | Who |
|---|---|---|---|
| 1 | Which VPS provider and plan | A Sydney region from a provider engineering already uses | Engineering |
| 2 | Voice hostname and DNS | `voice.<company domain>`, A record to the VPS | Engineering, DNS owner |
| 3 | How the VPS joins the company VPN | Whatever the VPN supports for servers (client or site-to-site) | Engineering |
| 4 | Image registry | A private registry engineering already has; otherwise `release.sh --save` and copy the file | Engineering |
| 5 | Where the repository lives | Move it from the project lead's GitHub account to a company organisation (or company Git) | Project lead, engineering |
| 6 | **The production phone number** | Keep the published support number and forward it to Twilio, or port it in | Project lead, support |
| 7 | **Fallback message** | Apologise and hang up (prepared); or forward to a staffed support line during hours | Project lead, support |
| 8 | Transcript retention | Keep 90 days, then delete (needs a small retention job) | Project lead |
| 9 | Backups | Nightly `backup.sh`, copied off the VPS to encrypted storage, 30 days | Engineering |
| 10 | Monitoring and alerts | Uptime check on `https://voice.example.com/health`; Twilio debugger alerts by email; disk space | Engineering |
| 11 | Who may deploy, and when | Project lead or engineering, outside busy hours, staging first | Both |

## 6. Changes to the agent before go-live

Code and settings on our side, none large:

1. **A production mode.** The prompt still says it is "answering a staff-test line" and to use
   "fictional patient details only", and invites staff testers to report problems. A setting
   (`audience = staff_test | live`) should switch the prompt and turn the report-problem tool off.
2. **Ticket subject prefix:** `[TEST] ` today; empty (or an agreed prefix) in production.
3. **Cash advance:** the agent offers 24 hours; the website terms (clause 9) say 12. Align one.
4. **Retention job** for transcripts and reviews (item 8).
5. **Open website questions** (concessions wording, support numbers, the website helpdesk).
6. **Payment links:** when the payment system's API is ready (requested 2 Dec), the texted link
   becomes one per caller.

## 7. Go-live plan

1. **Engineering:** VPS, firewall, VPN, DNS, registry (items 1–4).
2. **First deployment on the VPS:**
   ```sh
   sudo mkdir -p /srv/lspvoice-prod/data/{private,runs} && sudo chown -R 10001:10001 /srv/lspvoice-prod/data
   sudo chmod 700 /srv/lspvoice-prod/data/private
   # copy deploy/ to /srv/lspvoice-prod/deploy, then:
   cp .env.production.example .env        # fill in (section 2, and DASHBOARD_* secrets)
   # private folder: credentials and inventory from the staff-testing server (owner 10001, files 600)
   ./deploy.sh <commit>                   # starts the agent and dashboard
   # reverse proxy: voice.example.com → http://127.0.0.1:8101 (section 4a)
   curl -s https://voice.example.com/health
   ```
3. **Production settings** (dashboard → Settings, or `configure.py --set`): production mode (once
   built), tickets live, ticket subject prefix, texting live, calls at once 6, queue on.
4. **Fallback:** Twilio Console → TwiML Bins → create one from `deploy/twilio-fallback.xml`, then
   `docker compose -f compose.production.yaml exec agent python configure.py --fallback-url <its URL>`.
   Twilio uses it when `/voice` returns an error or doesn't answer within 15 seconds (it doesn't
   apply to a call already talking to the agent). The staff-test number can have it too.
5. **Point a number at it and test:** `configure.py --public-url https://voice.example.com`, then
   `--update-number` (first a temporary or the test number), and make test calls. Test the fallback
   by stopping the agent (`docker compose -f compose.production.yaml stop agent`) and calling.
6. **Cut-over:** point the support number at production at a quiet time; watch the first calls on
   the dashboard. Rolling back = pointing the number back.
7. **After:** daily review of calls for the first two weeks, then weekly; releases through staging.

## 8. Operating (on the VPS, in the deployment folder)

| Task | Command |
|---|---|
| Deploy or roll back | `./deploy.sh <commit>` |
| Status | `docker compose -f compose.production.yaml ps` |
| Logs | `docker compose -f compose.production.yaml logs -f agent` (also `dashboard`) |
| Change a setting | Dashboard → Settings, or `docker compose -f compose.production.yaml exec agent python configure.py --set key=value` |
| Calls in progress | Dashboard live call panel, or `... exec agent python transcripts.py --list` |
| Backup | `./backup.sh /var/backups/lspvoice 30` (nightly from root's crontab) |
| Point the number here | `... exec agent python configure.py --public-url https://voice.example.com`, then `--update-number` |
| Set the fallback | `... exec agent python configure.py --fallback-url <TwiML Bin URL>` |

## 9. Questions for engineering

1. Which VPS provider and plan, in a Sydney region? Who looks after the OS and Docker updates?
2. How should the VPS join the company VPN, and what address will the dashboard listen on?
3. Which hostname for the voice agent, and who manages DNS and its certificate?
4. Which reverse proxy will sit in front of the agent, and can it meet section 4a (WebSockets open
   16 minutes, host and path unchanged, no buffering)?
5. Is there a private image registry we should push to, or should releases be copied to the VPS?
6. Should the repository move to a company GitHub organisation (or other company Git)?
7. Disk encryption and off-VPS backups: what does the company standard require for data that may
   include patients' names and phone numbers, and where should backups go?
8. Monitoring: which uptime and alerting tools, and who is alerted out of hours?
9. Who may deploy to production, and is an approval step needed?
10. Any security review needed before go-live?
