# Production deployment: design, decisions and runbook

Status: prepared 3 Dec 2026 for discussion with engineering. The files it refers to are in
`deploy/` and `.github/workflows/ci.yml`. The background and the original decisions table are in
[deployment-plan.md](deployment-plan.md); the staff-testing server is in [home-server.md](home-server.md).

Placeholders: `voice.example.com` (the voice agent's public hostname), `dashboard.example.com`,
`<owner>` (the GitHub account or organisation that holds the repository), `<host>` (the server).

## 1. What goes live

The same system that staff are testing now, at Royal North Shore only (about 1,000 beds):

| Part | What it is | Where it runs |
|---|---|---|
| Voice agent (`app.py`) | Answers calls from Twilio over HTTPS and a WebSocket; up to 6 at once, then a queue | Container `agent`, one process |
| Dashboard (`dashboard.py`) | Calls, reviews, issues, settings; sign-in with roles | Container `dashboard`, never public |
| Ingress | A public HTTPS hostname for Twilio | Cloudflare tunnel container, or Caddy, or the company proxy |
| Private data | Credentials, settings, inventory, transcripts, reviews, issues, queue and logs | A folder on the host, mounted into both containers |
| External services | Twilio (calls, speech, texts), Anthropic (Claude Sonnet 5.5), Zoho Desk (tickets) | Outbound HTTPS from the host |

```
 Caller ──phone──► Twilio ──HTTPS + WSS──► voice.example.com ──► [ingress] ──► agent :8101 ──► Anthropic API
                     ▲                                                          │  └────────► Zoho Desk API
                     └──────────── texts, queue moves (Twilio REST API) ◄───────┘
 Staff ──VPN / SSO──► dashboard :8102 (same host, reads the same private folder)
```

The host needs little: 2 vCPU, 4 GB RAM and 40 GB disk is ample (each call is mostly waiting on
the APIs). Expected cost is in the project lead's scale and cost plan (outside the repository): about
US$0.35–0.40 per call, mostly Twilio.

## 2. Hosting options

The package runs unchanged on either; the difference is how Twilio reaches it.

| | Internal company server | Australian VPS (Sydney region) |
|---|---|---|
| Fits when | Engineering already runs Docker hosts internally | No suitable internal host, or the company prefers cloud |
| Inbound access for Twilio | Hard without a tunnel (firewall, DMZ, certificate) | Easy (public IP) |
| Recommended ingress | **Cloudflare tunnel** (outbound only: no firewall changes) | Cloudflare tunnel, or Caddy (`--profile caddy`, automatic HTTPS) |
| Data location | On premises | Australian data centre |
| Indicative cost | Existing hardware | About A$40–80 a month |

**Recommendation:** whichever engineering already operates, with the **Cloudflare tunnel** as the
ingress. It is the set-up the staff test has run on since 28 Nov, needs no inbound ports, gives the
dashboard a hostname behind **Cloudflare Access** (company sign-in) instead of a VPN, and works the
same on an internal server or a VPS. Caddy is the fallback for a VPS without Cloudflare; the company's
own reverse proxy also works if it meets the requirements in section 4.

## 3. What has been prepared

| File | What it does |
|---|---|
| `.github/workflows/ci.yml` | On every push and pull request: the offline tests (no secrets, no API calls) and a line-ending check. On `main`: builds the image and pushes `ghcr.io/<owner>/lspvoice:<commit>` and `:main` |
| `deploy/compose.production.yaml` | Runs a CI-built image (no building on the host): `agent` and `dashboard`, read-only, unprivileged, log rotation, memory limits, health checks; ingress profiles `tunnel` and `caddy` |
| `deploy/.env.production.example` | Every setting the host needs: image and tag, data folder, ports, time zone, ingress, dashboard sign-in |
| `deploy/Caddyfile` | HTTPS for the voice hostname only (ingress option B) |
| `deploy/deploy.sh` | `./deploy.sh <commit>`: pulls that image, **waits until no call is in progress and nobody is queued**, restarts, checks `/health`, prints the rollback command |
| `deploy/backup.sh` | Archives the private folder (owner-only), keeps 30 days; run nightly from cron or a timer |

The image is the same one the staff-testing server builds (`Dockerfile`), so what is tested is what
goes live. Every call's transcript records the commit that answered it.

## 4. Requirements for engineering

- **Public HTTPS hostname** with a valid certificate, reaching `agent:8101`. WebSockets (`/relay`)
  must pass through with idle timeouts of at least 16 minutes (a call lasts up to 15).
- **No rewriting of the host or path:** Twilio signs each request with the exact URL it called, and
  the agent checks it against its configured public URL.
- **Outbound HTTPS** to `api.twilio.com`, `api.anthropic.com`, `accounts.zoho.com` and `desk.zoho.com`
  (US data centre for our Zoho organisation), plus Cloudflare if the tunnel is used.
- **One agent process, one replica.** Calls, the queue and ticket status live in memory. A restart
  cuts calls in progress: deploy with `deploy.sh`, which waits for a quiet moment.
- **Private folder** owned by uid 10001, folders 700 and files 600 (the agent refuses credentials
  others can read). It holds secrets and call text: encrypted disk, owner-only backups.
- **Time zone** `Australia/Sydney` (Royal North Shore is in NSW; the staff test used Adelaide time).
- **Images** from the GitHub container registry. The package is private: the host needs a read-only
  token (`docker login ghcr.io`) or the package must be made pullable by the host.

## 5. Decisions needed

| # | Decision | Recommendation | Who |
|---|---|---|---|
| 1 | Internal server or Australian VPS | Whatever engineering already runs; otherwise a Sydney VPS | Engineering |
| 2 | Ingress | Cloudflare tunnel; Caddy or the company proxy as alternatives | Engineering |
| 3 | Hostnames and DNS | `voice.<company domain>` for Twilio; `voicedash.<company domain>` behind Cloudflare Access | Engineering, DNS owner |
| 4 | Where the repository and images live | Move the repository to the company's GitHub organisation; images in its container registry | Project lead, engineering |
| 5 | Accounts in the company's name | Twilio, Anthropic and Zoho API access owned by company accounts, two admins each, auto top-up on (decided for spend) | Project lead, finance |
| 6 | Secrets | The private folder (works today); a secret manager writing it at start-up if engineering prefers | Engineering |
| 7 | Environments | Staging (test number) and production (support number) on the same host, separate folders and projects | Engineering, project lead |
| 8 | **The production phone number** | Keep the published support number and forward it to Twilio, or port it in; decide the human fallback and out-of-hours behaviour | Project lead, support |
| 9 | When the agent is down | A Twilio fallback URL (a TwiML Bin) that apologises and forwards to the support line | Project lead |
| 10 | **Transcripts in production** | Keep them on (reviews and troubleshooting depend on them), with a retention period, e.g. 90 days | Project lead, privacy |
| 11 | **Privacy review** | Before patients: caller audio and text pass through Twilio (with its speech providers), Anthropic and Zoho, some outside Australia; a short notice in the greeting may be needed | Project lead, privacy |
| 12 | Backups | Nightly `backup.sh`, copied off the host to encrypted storage, 30 days | Engineering |
| 13 | Dashboard access | Cloudflare Access with company sign-in in front of the dashboard's own accounts | Engineering, project lead |
| 14 | Monitoring and alerts | Uptime check on `/health`; Twilio debugger alerts by email; disk space; who is alerted | Engineering |
| 15 | Release process | Merge to `main` → CI builds the image → `deploy.sh <commit>` at a quiet time, staging first | Engineering, project lead |
| 16 | Who operates it | Engineering runs the host; the project lead owns prompts, knowledge, flows and settings | Both |

## 6. Changes to the agent before real patients call

These are code or settings changes on our side, not hosting. None is large.

1. **A production mode.** The prompt still says it is "answering a staff-test line" and to use
   "fictional patient details only", and tells staff testers how to report a problem. A setting
   (`audience = staff_test | live`) should switch the prompt and turn the report-problem tool off.
2. **Ticket subject prefix:** `[TEST] ` today; empty (or the agreed prefix) in production.
3. **Cash advance:** the agent offers 24 hours; the website terms (clause 9) say 12. Align one.
4. **Retention job:** deleting transcripts and reviews older than the agreed period (decision 10).
5. **Website decisions still open** (concessions wording, support numbers, the website helpdesk):
   see the project lead's map of the voucher website (outside the repository).
6. **Payment links** (the payment system's API, requested 2 Dec): when ready, the texted link becomes one per caller.

## 7. Go-live plan

1. **Decisions** in section 5, especially 1–4, 8, 10 and 11.
2. **Host and CI.** Provision the host; push to `main` once so CI publishes an image; give the host
   read access to the registry.
3. **Staging.** On the host: a folder with `deploy/` and `.env` (staging values, test number), the
   private folder copied from the staff-testing server, then `./deploy.sh <commit>`. Point the test
   number at it (`docker compose exec agent python configure.py --public-url https://… ` then
   `--update-number`). Staff testing moves from the home server to staging; the home server stops.
4. **Production.** A second folder and `.env` (production values, company accounts), production
   settings (production mode, tickets live, subject prefix), dashboard accounts, backups and alerts.
   Test with a temporary number first.
5. **Cut-over.** Point the support number at production at a quiet time, with the Twilio fallback
   URL set. Watch the first calls on the dashboard. Rolling back = pointing the number back.
6. **After.** Daily review of calls for the first two weeks, then weekly; releases through staging.

## 8. Operating (production host)

| Task | Command (in the deployment folder) |
|---|---|
| Deploy or roll back | `./deploy.sh <commit>` |
| Status | `docker compose -f compose.production.yaml ps` |
| Logs | `docker compose -f compose.production.yaml logs -f agent` |
| Change a setting | Dashboard → Settings, or `docker compose -f compose.production.yaml exec agent python configure.py --set key=value` |
| Calls in progress | Dashboard live call panel, or `... exec agent python transcripts.py --list` |
| Backup | `./backup.sh /var/backups/lspvoice 30` (nightly, as root) |
| Point the number here | `... exec agent python configure.py --public-url https://voice.example.com`, then `--update-number` |

## 9. Questions for engineering

1. Internal server or VPS, and which one? Does it already run Docker, and who looks after it?
2. Can we use Cloudflare (tunnel and Access) on the company domain, or should Twilio come in through
   the company's reverse proxy? If the proxy: can it keep WebSockets open for 16 minutes and pass
   the host and path unchanged?
3. Which hostnames, and who manages DNS and certificates?
4. Should the repository move to the company GitHub organisation, and is GitHub Actions with the
   GitHub container registry acceptable, or is there a company CI and registry?
5. How should secrets be held: the mounted private folder, or a secret manager?
6. Disk encryption, backups (where off-host, how long kept) and access to call transcripts: what
   does the company standard require for data that may include patients' names and phone numbers?
7. Monitoring: which uptime and alerting tools, and who gets the alerts out of hours?
8. Staging and production on one host, or separate hosts?
9. Who may deploy, and is an approval needed for a production release?
10. Any security review or penetration test needed before go-live, and how long does it take?
