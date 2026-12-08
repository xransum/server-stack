# AGENTS.md — server-stack conventions and rules

This file is the authoritative reference for AI agents (OpenCode, Claude,
Cursor, Aider, etc.) working in this repo. Read it before making any changes.

---

## Security Rules — ENFORCED, NO EXCEPTIONS

- **NEVER** commit API keys, tokens, passwords, webhook URLs, or any credentials to this repo
- **NEVER** hardcode secrets in worker completion notes — use placeholders like `<redacted>` or `get from app Settings → General`
- All secrets live in `compose/.env`, `queue-cleaner.env`, `rdt-blocklist.env` on media-vm only
- These files are in `.gitignore` and must never be force-added
- If a secret was accidentally committed: stop, tell the user immediately, do NOT push
- API keys in docs must use format: `get from Sonarr Settings → General → API Key`

---

## Project purpose

Docker Compose stack for a self-hosted Proxmox homelab backed by a TrueNAS NAS
over NFS. Three active VMs: `edge-vm` handles ingress (NPM + cloudflared +
cloudflare-ddns), `media-vm` runs the media stack (Plex, Sonarr, Radarr, etc.),
and `gameservers-vm` runs game servers under Pelican (Panel + Wings). See
`docs/proxmox-compute.md` for VM layout and `docs/workers/state.md` for current
operational state.

The native systemd target (`serverhub`, Debian 12) is **fully decommissioned**
as of 2026-10-21. `services/` unit files are kept as historical reference only.

---

## Repository layout

```
definitions/          Prowlarr custom Cardigann YAML indexer definitions
docker/               Dockerfile per custom service (one dir per service)
  <service>/
    Dockerfile
    example.env
compose/              Docker Compose stack (active production)
  docker-compose.yml
  docker-compose.edge.yml
  docker-compose.gameservers.yml
  .env.example
  README.md
docs/                 One markdown file per service + planning/architecture docs
scripts/              Python scripts for custom services (stdlib only, no pip)
services/             systemd unit files (.service, .timer, @-template units)
```

---

## Naming conventions

| Artifact | Convention | Example |
|---|---|---|
| Service name | `kebab-case` | `byparr-proxy` |
| Script | `scripts/<name>.py` | `scripts/byparr-proxy.py` |
| systemd unit | `services/<name>.service` | `services/byparr-proxy@.service` |
| Env file (server) | `/etc/<name>/<instance>.env` | `/etc/byparr-proxy/apibay.env` |
| Env example (repo) | `scripts/<name>.env.example` | `scripts/byparr-proxy.env.example` |
| Doc | `docs/<name>.md` | `docs/byparr-proxy.md` |
| Dockerfile dir | `docker/<name>/` | `docker/byparr-proxy/` |
| Docker env example | `docker/<name>/example.env` | `docker/byparr-proxy/example.env` |
| Compose service | same as service name | `byparr-proxy-apibay` |

---

## Code style

- **Python**: stdlib only. No pip, no venv, no third-party packages for
  custom scripts. All config via environment variables. Run as `nobody`
  for stateless services (pure HTTP proxy/transform, no filesystem access).
  If a service needs filesystem access, use a dedicated system user.
- **Shell**: avoid interactive prompts. Use
  `echo 'PASSWORD' | sudo -S -p '' -v && sudo <cmd>` for scripted sudo
  on the target server. Write payloads to temp files, scp, then ssh-execute
  (PowerShell mangles inline-quoted JSON).
- **YAML**: 2-space indent, no tabs. Cardigann definitions go in `definitions/`.

---

## Commit message convention

```
service-name: imperative summary of what changed

Optional longer body explaining why, referencing any bugs or gotchas.
```

Examples:
- `byparr-proxy: add apibay instance via byparr-unwrap chain`
- `apibay-byparr: hardcode proxy URL to work around Cardigann encoder`
- `docs: add Docker install sections to all service docs`

---

## Parity rules — ENFORCED

These must be satisfied in the same commit as the triggering change. Do not
defer them to a follow-up commit.

| Trigger | Required update |
|---|---|
| New or changed `scripts/<name>.py` | Update `docker/<name>/Dockerfile` and the relevant service block in `compose/docker-compose.yml` |
| New or changed `services/<name>.service` | Update `compose/docker-compose.yml` service block (restart policy, env, volumes) |
| New or changed env schema (added/removed/renamed vars) | Update `docker/<name>/example.env` AND `compose/docker-compose.yml` `env_file:`/`environment:` section |
| New service doc `docs/<name>.md` | Doc must include both "Native install" and "Docker install" sections. Docker section may say "see compose/README.md" until lab is live but must exist. |
| New Cardigann YAML `definitions/<name>.yml` | Add a note in `docs/byparr-proxy.md` "Adding more indexers" section |

Third-party services (Plex, Sonarr, Radarr, Prowlarr, etc.) use official
upstream Docker images — no Dockerfile needed, but `compose/docker-compose.yml`
must have the service block.

---

## Documentation philosophy

Docs are **decision logs**, not just how-to guides. Future maintainers
(including the original author, six months later) must be able to read a
doc and understand:

1. **Why this service exists** — the problem it solves, not just what it does
2. **Decisions made and alternatives rejected** — with enough context to
   understand why (e.g. "we chose ZFS mirror vdevs over RAIDZ because vdev
   shape is fixed at creation and we need to add drives in pairs without
   rebuilding")
3. **Gotchas discovered the hard way** — with the root cause, not just the
   symptom (e.g. the Cardigann URL-encoder bug, Byparr wrapping non-HTML
   in Firefox plaintext-viewer HTML)
4. **What was explicitly deferred and why** — open decisions must be flagged
   as such with the options and the reason for deferral
5. **Current known limitations** — clearly distinguished from bugs (e.g.
   "1337x solve fails upstream, not our config")

Every significant decision must also be logged in `docs/session-log.md`
with the date, context, and outcome.

---

## Deployment targets

### Native systemd (fully decommissioned — `serverhub`)

Services ran as systemd units on Debian 12. serverhub was physically
decommissioned 2026-10-21 — drives pulled, GPU moved to Proxmox.
`services/` unit files are kept as historical reference only.
See `docs/workers/worker-2-decommission.md`.

### Docker Compose (active production — `edge-vm` + `media-vm` on Proxmox)

**edge-vm** (192.168.1.173, Tailscale 100.106.60.22) — ingress layer, operational as of 2026-10-21.

- SSH: `ssh edge-vm` (homelab key, ransum user, passwordless sudo)
- Compose file: `/opt/edge/server-stack/compose/docker-compose.edge.yml`
- Services: nginx-proxy-manager, cloudflared, cloudflare-ddns
- All traffic (CF tunnel + Tailscale-only grey-cloud) enters here

**media-vm** (192.168.1.169, Tailscale 100.107.1.14) — application stack, operational as of 2026-10-19.

- SSH: `ssh media-vm` (homelab key, ransum user, passwordless sudo)
- Compose files: `/opt/media/server-stack/compose/`
- Active profiles: media, indexers, cloudflare-bypass (proxy profile removed — lives on edge-vm)

---

## Credentials reference (values in `~/.env` on Windows — NEVER commit values)

All secrets live in `~/.env` on the Windows host. Keys are listed here so agents
know which variable to read. Values are NEVER recorded in this repo.

| Key in `~/.env` | Used for |
|---|---|
| `SSH_PASSWORD` | ransum user password on homelab VMs (media-vm, edge-vm, etc.) |
| `NPM_PASSWORD` | Nginx Proxy Manager admin password (`admin@xransum.com`) |
| `CF_DDNS_TOKEN` | Cloudflare API token — Zone:DNS permissions for xransum.com (DDNS + cert DNS-01) |
| `CF_TUNNEL_EDIT_TOKEN` | Cloudflare API token — Zero Trust tunnel config edit (tunnel ingress rules) |
| `PORTAINER_PASSWORD` | Portainer admin password |
| `TORBOX_API_KEY` | TorBox API key |
| `DEBIAN_DEVBOX_PASSWORD` | Debian devbox VM password |

**Discord webhook:** The webhook URL is stored in `compose/spotbook.env` on media-vm as
`SPOTBOOK_DISCORD_WEBHOOK`. All MCP services share the same webhook URL — copy the value
from spotbook.env to `<SERVICE>_DISCORD_WEBHOOK` in the new service's env file on media-vm.
Never commit the webhook URL to git.

**How to read a value in PowerShell without exposing it:**
```powershell
$raw = [System.IO.File]::ReadAllBytes("$env:USERPROFILE\.env")
$text = [System.Text.Encoding]::UTF8.GetString($raw)
$val = (($text -split "`n" | Where-Object { $_ -match "^KEY_NAME=" }) `
    -replace "^KEY_NAME=","" -replace "`r","").Trim().Trim('"').Trim("'")
```
Replace `KEY_NAME` with the actual key. This handles BOM, CRLF, and surrounding quotes.

**CF_TUNNEL_EDIT_TOKEN gotcha:** When assigning to a PowerShell variable, hardcode
the token value directly rather than parsing from .env — the token starts with `cfut_`
and the .env parsing sometimes gets confused by surrounding quotes. Verify with
`$cfTunnelToken.Substring(0,10)` before using.

---

## Nginx Proxy Manager (NPM) API — edge-vm

**NEVER modify the NPM SQLite database directly.** Direct DB edits do not regenerate
nginx configs and corrupt the running state. Always use the REST API.

**Base URL:** `http://localhost:81` from edge-vm (use this, not the public URL —
hitting `https://npm.xransum.com` causes redirect loops when ssl_forced is set).
Credential: `NPM_PASSWORD` from `~/.env`, email `admin@xransum.com`.

**Get token (run on edge-vm via script file):**
```bash
TOKEN=$(curl -s -X POST http://localhost:81/api/tokens \
  -H 'Content-Type: application/json' \
  -d '{"identity":"admin@xransum.com","secret":"<NPM_PASSWORD>"}' \
  | python3 -c "import sys,json; print(json.load(sys.stdin).get('token',''))")
```

**Create proxy host:**
```bash
curl -s -X POST http://localhost:81/api/nginx/proxy-hosts \
  -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"domain_names":["<hostname>"],"forward_scheme":"http","forward_host":"<ip>",
       "forward_port":<port>,"certificate_id":<cert_id>,"ssl_forced":false,
       "allow_websocket_upgrade":false,"block_exploits":true,
       "advanced_config":"proxy_buffering off;","enabled":true,"locations":[]}'
```

**ssl_forced MUST be false.** CF Tunnel already enforces HTTPS end-to-end. Setting
ssl_forced=true causes redirect loops because CF sends plain HTTP to NPM.

**MCP services need `"advanced_config":"proxy_buffering off;"`** — without it,
streaming MCP responses are buffered and the connector times out.

**Request wildcard cert (DNS-01 via Cloudflare):**
- Use `CF_DDNS_TOKEN` from `~/.env` for `dns_provider_credentials`.
- meta schema (NPM v3+): `dns_challenge`, `dns_provider`, `dns_provider_credentials`,
  `propagation_seconds` only. No `letsencrypt_email` or `letsencrypt_agree` in meta —
  those are top-level or not needed. Any extra meta fields → 400 "must NOT have
  additional properties".
- `certificate_id` from the created cert goes in each proxy host.

```bash
curl -s -X POST http://localhost:81/api/nginx/certificates \
  -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"provider":"letsencrypt","nice_name":"xransum wildcard",
       "domain_names":["*.xransum.com","xransum.com"],
       "meta":{"dns_challenge":true,"dns_provider":"cloudflare",
               "dns_provider_credentials":"dns_cloudflare_api_token = <CF_DDNS_TOKEN>",
               "propagation_seconds":30}}'
```

**CRITICAL — do not wipe the NPM DB.** If the NPM password is unknown:
1. Reset via bcrypt in the auth table (NOT the user table — password is in `auth.secret`).
2. Use `bcrypt` node module at `/app/node_modules/bcrypt` with cost factor 13.
3. Restart NPM after updating the hash.
4. Never delete `database.sqlite` — it contains all proxy hosts, certs, and access lists.

**Proxy host list (all forward to `192.168.1.169` unless noted):**

| Domain | Port | Notes |
|---|---|---|
| plex.xransum.com | 32400 | Grey-cloud direct (NOT CF tunnel). Own cert, not wildcard. `allow_websocket_upgrade=true`. Router port forward 443→media-vm. |
| overseerr.xransum.com | 5055 | |
| sonarr.xransum.com | 8989 | |
| radarr.xransum.com | 7878 | |
| prowlarr.xransum.com | 9696 | |
| tautulli.xransum.com | 8181 | |
| rdt.xransum.com | 6500 | |
| calibre.xransum.com | 8083 | |
| npm.xransum.com | 81 | forward_host: 127.0.0.1 |
| pelican.xransum.com | 80 | |
| gameservers-vm.xransum.com | 8080 | forward_host: 192.168.1.170 |
| shelfmark.xransum.com | 8084 | |
| spotbook.xransum.com | 8086 | proxy_buffering off |
| liftbook.xransum.com | 8087 | proxy_buffering off |
| mealbook.xransum.com | 8088 | proxy_buffering off |
| cookbook.xransum.com | 8089 | proxy_buffering off |

---

## Cloudflare Tunnel API

Tunnel ID: `8cd27584-61f9-4d09-bf14-09d5573ad366`
Account ID: `94c207587df6ed66cb4ad913101cc76a`
Zone ID: `8b8f0d48410e46dc68583aefda2f5cb8`
Token: `CF_TUNNEL_EDIT_TOKEN` from `~/.env`

**Get current ingress config:**
```powershell
Invoke-RestMethod `
  -Uri "https://api.cloudflare.com/client/v4/accounts/94c207587df6ed66cb4ad913101cc76a/cfd_tunnel/8cd27584-61f9-4d09-bf14-09d5573ad366/configurations" `
  -Headers @{ "Authorization" = "Bearer $cfToken" } -Method GET
```

**Update ingress config (PUT replaces entire config — always include all rules + catch-all):**
```powershell
$newIngress = @(
  @{ hostname="service.xransum.com"; service="http://nginx-proxy-manager:80" },
  # ... all other rules ...
  @{ service="http_status:404" }  # catch-all MUST be last
)
$body = @{ config = @{ ingress = $newIngress } } | ConvertTo-Json -Depth 5
Invoke-RestMethod `
  -Uri "https://api.cloudflare.com/client/v4/accounts/94c207587df6ed66cb4ad913101cc76a/cfd_tunnel/8cd27584-61f9-4d09-bf14-09d5573ad366/configurations" `
  -Headers @{ "Authorization" = "Bearer $cfToken"; "Content-Type" = "application/json" } `
  -Method PUT -Body $body
```

**Add DNS CNAME for new hostname** (use `CF_DDNS_TOKEN`, not tunnel token):
```powershell
Invoke-RestMethod `
  -Uri "https://api.cloudflare.com/client/v4/zones/8b8f0d48410e46dc68583aefda2f5cb8/dns_records" `
  -Headers @{ "Authorization" = "Bearer $ddnsToken"; "Content-Type" = "application/json" } `
  -Method POST `
  -Body (@{ type="CNAME"; name="<subdomain>"; content="8cd27584-61f9-4d09-bf14-09d5573ad366.cfargotunnel.com"; proxied=$true; ttl=1 } | ConvertTo-Json)
```

**Current ingress rules** (all route to `nginx-proxy-manager:80`):
overseerr, sonarr, radarr, prowlarr, tautulli, rdt, calibre, npm, pelican,
gameservers-vm, shelfmark, spotbook, liftbook, mealbook, cookbook + http_status:404 catch-all.

**Adding a new MCP service checklist:**
1. Deploy container on media-vm, verify `/health` on LAN port
2. Add CF tunnel ingress rule (PUT the full config with new rule added)
3. Add DNS CNAME via Cloudflare API (CF_DDNS_TOKEN)
4. Add NPM proxy host via API (NPM_PASSWORD, localhost:81 from edge-vm)
   - ssl_forced=false, proxy_buffering off for MCP services
5. Create GitHub OAuth app (one per service, callback `https://<name>.xransum.com/github/callback`)
6. Create `compose/<service>.env` on media-vm with secrets (gitignored)
7. Verify connector auth end-to-end in Claude

---

## Deploy pattern (Windows PowerShell host)

PowerShell's `<<<` herestring and inline JSON quoting are broken. Use this
pattern for anything non-trivial:

```powershell
# Write payload to local temp file
# scp it to server
# ssh-execute on server
scp .\local_script.sh media-vm:/tmp/script.sh
ssh media-vm "bash /tmp/script.sh"
```

For sudo without interactive prompts:
```bash
echo 'PASSWORD' | sudo -S -p '' cp /tmp/file /dest/file
```

---

## Resolved decisions

| Decision | Resolution | Notes |
|---|---|---|
| Reverse proxy | Nginx Proxy Manager (Nginx PM) | Web UI, easy SSL via Let's Encrypt Cloudflare DNS-01 challenge, Docker-native workflow. |
| S3 service | MinIO on TrueNAS Scale | Runs as a native app backed by `/mnt/s3/store`; works with AWS CLI, rclone, and standard S3 SDKs. |
| Compute server CPU/RAM | AMD Ryzen 9 7950X3D + 64GB G.Skill DDR5-6000 CL36 | Ordered Oct 2026. Full BOM and prices in `docs/homelab-hardware.md`. |
| Network switch | Dumb 10GbE switch | TP-Link TL-SX1008 or equivalent. Keep the FIOS gateway for routing; do not buy a MikroTik router. |
| Domain | `xransum.com` | Homelab services live here. `kevin-haas.com` stays pointed at GitHub Pages for the blog. |
| Dynamic DNS for grey-cloud records | cloudflare-ddns container | `favonia/cloudflare-ddns` runs on edge-vm (`docker-compose.edge.yml`). Covers plex.xransum.com and all game server subdomains. Add new subdomains to DOMAINS env var in `/opt/edge/server-stack/compose/.env` on edge-vm and restart. |
| Ingress layer | Dedicated edge-vm | NPM + cloudflared + cloudflare-ddns on edge-vm (192.168.1.173). media-vm is application-only. New services get an NPM proxy host on edge-vm pointing at their LAN IP. |
| One SQLite DB per MCP service | Refined in multi-user job (2026-12-08) | Original decision: blast radius isolation, one file per service. Refined: layout is now `/data/auth.db` (oauth/tokens, per service), `/data/users/<github_id>/<service>.db` (private data per user), `/data/shared/<service>.db` (shared data, cookbook recipes and future mealbook catalog). Auth DB and user DBs are separate files; cross-user reads of private data are structurally impossible. See docs/mcp-jobs/multi-user.md. |
| GitHub OAuth app per MCP service | One app per hostname | Each MCP service gets its own GitHub OAuth app with its own callback URL (`https://<name>.xransum.com/github/callback`). GitHub OAuth apps support a single callback URL per app. Sharing one app across multiple hostnames is not supported. Auth is one-time per connector. |

## Open decisions (do not resolve without updating this file + session log)

| Decision | Options | Notes |
|---|---|---|
| Per-game RAM/CPU limits | Per-game | Set on each Pelican server when it is stood up. Starting estimates in `compose/docker-compose.gameservers.yml`. |
| Shared MCP code | (A) Copy per service — current approach for spotbook. (B) Shared internal package `lib/mcp-common` covering auth, DB helpers, resolver, cap counter, backup, Discord, health. (C) Single shared auth gateway. | Leaning toward option B, built before the next service (liftbook). Not decided. See `docs/mcp-conventions.md`. |
| Nightly read-only reporting export | Cross-service (liftbook + mealbook) joined reporting via a read-only export | Deferred. Claude calling both connectors is sufficient for personal use. Revisit if reporting needs grow. |
