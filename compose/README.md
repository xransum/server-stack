# compose/

Docker Compose stack for `services-vm` and `gameservers-vm` on Proxmox.
**Status: active — deployed on services-vm (192.168.1.169).**

---

## Prerequisites

1. Ubuntu 24.04 VM with Docker and Docker Compose v2 installed
2. `.env` file created from `.env.example` with secrets filled in
3. Per-service env files (`<service>.env`) for each MCP service

---

## services-vm stack (`docker-compose.yml`)

### Profiles

| Profile | Services |
|---|---|
| `apps` | Portainer, spotbook, liftbook, mealbook, cookbook |

The ingress services live on `edge-vm`. See `compose/docker-compose.edge.yml`.

### Quick start - services-vm

```bash
cd compose/
cp .env.example .env
docker compose --profile apps up -d
```

### Quick start — edge-vm (ingress)

```bash
cd compose/
cp .env.example .env
# edit .env — fill in CLOUDFLARE_TUNNEL_TOKEN, CF_DDNS_TOKEN, DOMAINS

docker compose -f docker-compose.edge.yml up -d
```

### Service URLs (internal, access via Tailscale or LAN)

| Service | URL |
|---|---|
| Portainer | https://192.168.1.169:9443 |
| spotbook | http://192.168.1.169:8086 |
| liftbook | http://192.168.1.169:8087 |
| mealbook | http://192.168.1.169:8088 |
| cookbook | http://192.168.1.169:8089 |
| NPM admin (edge-vm) | http://192.168.1.173:81 |

---

## gameservers-vm stack (`docker-compose.gameservers.yml`)

Run on `gameservers-vm` — a separate Proxmox VM with independent resource
allocation. Game servers should not be able to starve the app stack.

Game servers are managed by **Pelican** (Panel + Wings), not by per-game
compose services. This compose stack only stands up the Panel (web UI + API),
its database/cache, and the Wings node daemon. Individual games are created in
the Panel UI from "eggs" and run as Wings-managed containers. See
`docs/proxmox-compute.md` "Game server workflow" and `docs/migration.md`
Phase 5.5.

### Services

| Service | Role |
|---|---|
| `panel` | Pelican Panel web UI + API (always-on, reverse-proxied) |
| `panel-db` | MariaDB backing the Panel |
| `panel-cache` | Redis cache/queue/session store for the Panel |
| `wings` | Node daemon; runs each game server container from its egg |

Live worlds run on the `gameservers-vm` local disk (Wings data dir). Pelican
pushes scheduled backups to the NAS at `/mnt/media/gameservers` (mounted at
`/mnt/gameservers` on gameservers-vm, backup target only).

### Quick start

```bash
cd compose/
cp .env.example .env
# edit .env — set PELICAN_APP_URL and PELICAN_DB_PASSWORD

# Bring up Panel + DB + cache + Wings
docker compose -f docker-compose.gameservers.yml up -d

# Then: create an admin user in the Panel, register the Wings node
# (Panel -> Nodes), and create each game server from its egg. Per-game
# passwords/tokens/world names are set per-server in the Panel, not in .env.
```

---

## Resolved decisions

| Decision | Resolution |
|---|---|
| Reverse proxy | **Nginx Proxy Manager** — web UI, easy SSL via Let's Encrypt Cloudflare DNS-01 |
| S3 service | **MinIO on TrueNAS** — runs as a native TrueNAS app, not in this stack |

See `docs/proxmox-compute.md` for full tradeoff discussion.
