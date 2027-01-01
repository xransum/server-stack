# Worker 1 — Game Servers

## Status
✅  completed

## Trigger
Independent — can be started anytime. Does not depend on other workers.

---

## Opening Prompt (paste this verbatim to start the session)

```
You are Worker 3. Your only job is setting up the gameservers-vm on Proxmox
and deploying Pelican Panel + Wings. Do not do anything outside this scope.
Read this file for all context you need.
When your job is complete, update the ## Status section of this file to "✅ completed",
add a ## Completion Notes section describing what was done and any decisions that shifted,
commit this file, push it, then ask me to confirm everything looks good before closing.

SECURITY: NEVER commit API keys, tokens, passwords, or webhook URLs to the repo. Use placeholders only. If you accidentally do, stop immediately and tell the user before pushing.

Context file: docs/workers/worker-3-gameservers.md in the xransum/server-stack repo.
```

---

## Infrastructure

- **Proxmox**: 192.168.1.168, `ssh proxmox` (homelab key `~/.ssh/homelab`, root user)
- **services-vm**: 192.168.1.169, `ssh services-vm` (homelab key, ransum user) — already running, do not disturb
- **NAS**: 192.168.1.164, `ssh truenas` (homelab key, truenas_admin user)
- **Repo**: `https://github.com/xransum/server-stack` (clone at `/opt/services/server-stack` on services-vm)
- **homelab pubkey**: `ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIJ2qXOfPmNuK8Pp/YNCPgWcpWHqh0pltJEh3tI9r7EDH homelab`

## Proxmox Storage

- Boot disk: WD Green SN350 250GB (nvme0n1) — Proxmox OS
- VM storage: Samsung 990 Pro 2TB (nvme1n1) — LVM-thin pool named `data`, VG named `data`
- services-vm is VM ID 100 on this pool

## gameservers-vm Specs (from docs/proxmox-compute.md)

- **VM ID**: pick next available (101+)
- **Name**: `gameservers-vm`
- **OS**: Ubuntu 24.04 LTS
- **vCPU**: 8 cores (host type)
- **RAM**: 32GB, ballooning disabled
- **Disk**: 32GB thin-provisioned on `data` pool
- **Network**: VirtIO on vmbr0
- **Machine**: q35, BIOS: OVMF (UEFI)
- **No GPU**

## NAS Game Server Storage

- `/mnt/dev/gameservers/` — Pelican backup target (not live worlds)
- Live worlds run on gameservers-vm local disk via Wings
- NFS exports from NAS are scoped to `192.168.1.0/24` — gameservers-vm will be on that subnet

---

## Job Steps

### Step 1 — Create gameservers-vm on Proxmox

Create the VM via Proxmox UI or CLI with the specs above.
Install Ubuntu 24.04 LTS.

SSH hardening (same as all homelab VMs):
```bash
# On gameservers-vm as root:
mkdir -p ~/.ssh
echo "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIJ2qXOfPmNuK8Pp/YNCPgWcpWHqh0pltJEh3tI9r7EDH homelab" >> ~/.ssh/authorized_keys
chmod 700 ~/.ssh && chmod 600 ~/.ssh/authorized_keys
sed -i 's/^#*PasswordAuthentication.*/PasswordAuthentication no/' /etc/ssh/sshd_config
sed -i 's/^#*PubkeyAuthentication.*/PubkeyAuthentication yes/' /etc/ssh/sshd_config
systemctl restart ssh
```

Add to Windows SSH config (`~/.ssh/config`):
```
Host gameservers-vm
    HostName <LAN IP>
    User <username>
    IdentityFile ~/.ssh/homelab
```

### Step 2 — Install Tailscale on gameservers-vm

```bash
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up --accept-routes
```

Authenticate via the URL shown. Update SSH config with Tailscale IP:
```
Host gameservers-vm-ts
    HostName <tailscale IP>
    User <username>
    IdentityFile ~/.ssh/homelab
```

### Step 3 — Install Docker on gameservers-vm

```bash
curl -fsSL https://get.docker.com | sh
sudo usermod -aG docker $USER
```

### Step 4 — Clone repo and deploy Pelican

```bash
git clone https://github.com/xransum/server-stack.git /opt/gameservers/server-stack
cd /opt/gameservers/server-stack/compose
cp .env.example .env
# Edit .env: set PELICAN_APP_URL=https://pelican.xransum.com and PELICAN_DB_PASSWORD=<strong password>
docker compose -f docker-compose.gameservers.yml up -d
```

### Step 5 — Configure Pelican Panel

Access Panel at `http://<gameservers-vm-ip>:80` initially.
Create admin user:
```bash
docker compose -f docker-compose.gameservers.yml exec panel php artisan p:user:make
```

Register the Wings node in the Panel UI:
- Panel → Admin → Nodes → Create Node
- Copy the Wings config token
- On gameservers-vm: paste token into Wings config

### Step 6 — Add pelican.xransum.com to CF tunnel

The CF tunnel runs on services-vm. Add a proxy host in NPM:
- `pelican.xransum.com` → `http://<gameservers-vm-LAN-IP>:80`

Then add to tunnel ingress via Cloudflare API or dashboard.
Also add CNAME DNS record: `pelican.xransum.com` → tunnel CNAME (orange cloud).

### Step 7 — Add NFS mount for game backups (optional)

```bash
sudo mkdir -p /mnt/gameservers
# Add to /etc/fstab:
# 192.168.1.164:/mnt/dev/gameservers /mnt/gameservers nfs rw,hard,intr,_netdev,noatime 0 0
sudo mount -a
```

### Step 8 — Create first game server in Pelican

Use the Panel UI to create a game server from an egg.
Set RAM/CPU limits per game at creation time (no universal default).

### Step 9 — Port forwards (user does this on router)

Per game server, ask user to add a port forward on the router:
- mc1: `25565 TCP → gameservers-vm IP`
- mc2: `25566 TCP → gameservers-vm IP`
- valheim: `2456-2457 UDP → gameservers-vm IP`
- satisfactory: `7777 UDP → gameservers-vm IP`
- factorio: `34197 UDP → gameservers-vm IP`

cloudflare-ddns on services-vm already keeps all these subdomains updated with home IP.

### Step 10 — Migrate old game server data from serverhub (if applicable)

serverhub has `/home/minecraft/` and `/home/steam/` with world saves.
Copy these to the appropriate game server data dirs in Pelican/Wings.
Coordinate with user on which worlds to migrate.

### Step 11 — Update repo

Commit any config changes. Update `docs/session-log.md`.

---

## Success Criteria

- [ ] gameservers-vm created and accessible via SSH
- [ ] Tailscale installed and authed
- [ ] Docker running
- [ ] Pelican Panel accessible at pelican.xransum.com
- [ ] Wings node registered in Panel
- [ ] At least one game server created and running
- [ ] Port forward set up for that game server

---

## Operational Notes (read before touching anything)

### Wings config auto-update gotcha — IMPORTANT
Wings has `ignore_panel_config_updates: true` set in `/etc/pelican/config.yml`.
This was necessary because Wings auto-overwrites its own config from the Panel
node settings on restart, which wiped out the correct port/SSL settings and
broke the stack.

**Consequence:** if you change node settings in the Panel UI (port, SSL mode,
FQDN, etc.), those changes will NOT take effect automatically. You must:
1. Manually edit `/etc/pelican/config.yml` on gameservers-vm to match
2. `sudo systemctl restart wings`

Do NOT set `ignore_panel_config_updates: false` — Wings will overwrite the
config with whatever the Panel says and break itself (SSL cert path will be
empty, causing Wings to fail to start).

### Wings WebSocket routing
Browser WebSocket connects via: Browser → CF Tunnel → NPM (services-vm:443) → Wings (gameservers-vm:8080)

Direct LAN DNS (grey-cloud A record pointing to a private IP) does NOT work
in modern Chrome/Firefox — browsers block it via Private Network Access
protection. The CF Tunnel is required for the Panel console WebSocket.

NPM proxy host for gameservers-vm.xransum.com:
- Forward: http://192.168.1.170:8080
- SSL: Let's Encrypt cert (auto-renews via NPM)
- WebSocket upgrade: enabled
- SSL forced: DISABLED (tunnel terminates SSL, NPM proxies plain HTTP to Wings)

### Starting a server for the first time
All modpack servers use `./server_start.sh` as the startup command. On first
boot the script detects that `libraries/` is missing and runs the NeoForge/Forge
installer automatically. This takes 2-5 minutes and looks like it's hanging —
it's not. Watch the console output.

### Running multiple servers simultaneously
All servers default to allocation mc1:25565. To run two simultaneously:
1. In Pelican → server settings → change its Primary Allocation to one of
   the unused ports (25568-25571 for the additional servers)
2. Make sure the corresponding port forward exists on the router

### NAS backups
NAS backup target is mounted at /mnt/gameservers on gameservers-vm.
Live game data stays on local disk (/var/lib/pelican/volumes/).
Set up per-server backup schedules in Pelican UI when each server goes live.
NAS path: media/gameservers dataset (NOT dev/gameservers — that pool doesn't exist).

### Server UUIDs (Wings data dirs under /var/lib/pelican/volumes/)
| Server | UUID prefix |
|---|---|
| ATM10 v7.1 | 83c95aef |
| ATM10 v4.5 | a4595ff6 |
| ATM9 v0.3.2 | 5f275f4a |
| ATM9 Sky v1.1.1 | 39d94756 |
| BMC4 v30.5 | 1b557ac4 |
| DH + Iris v0.4.2 | 1ca0348a |
| Sky Factory 4 v4.2.4 | 276e9e1c |

---

## Out of Scope

- Do NOT touch services-vm Docker services
- Do NOT touch DNS records other than pelican.xransum.com
- Do NOT decommission serverhub (that's Worker 2)
- Do NOT set up devboxes (that's Worker 4)

---

## Completion Notes

Completed 2026-10-19.

### What was deployed

- `gameservers-vm` created on Proxmox (VM 101): Ubuntu 24.04, 12 vCPU, 32GB RAM,
  512GB NVMe (LVM-thin on data pool), static IP 192.168.1.170
- Tailscale: 100.117.244.86
- Pelican Panel: https://pelican.xransum.com (Docker, SQLite, CF Tunnel → NPM)
- Wings: native systemd binary, plain HTTP on :8080, proxied via NPM on services-vm
- NFS backup target: nas:/mnt/media/gameservers → /mnt/gameservers
  (doc said /mnt/dev/gameservers but dev pool doesn't exist on TrueNAS)

### Decisions that shifted from the plan

- **Wings not Docker**: no official Pelican Docker image for Wings exists.
  Native binary + systemd is the only supported install method.
- **Pelican compose simplified**: original compose had wrong image names
  (pelican-dev instead of pelican), MariaDB, Redis, and Wings container —
  all removed. New compose is panel-only with SQLite.
- **Wings WebSocket via CF Tunnel**: direct LAN DNS approach (grey-cloud A record
  pointing to LAN IP) fails in modern browsers due to Private Network Access
  protection. CF Tunnel → NPM → Wings is the correct architecture.
- **NPM on services-vm proxies Wings**: gameservers-vm.xransum.com orange-cloud
  CNAME → CF Tunnel → NPM (192.168.1.169) → Wings (192.168.1.170:8080).
  NPM cert auto-renews via DNS-01 Cloudflare challenge.
- **NAS path correction**: /mnt/dev/gameservers → /mnt/media/gameservers
  (dev pool does not exist; media pool used instead).
- **server_start.sh as startup command**: all modpack servers use ./server_start.sh
  which self-installs the modloader on first boot. Auto-restart disabled in each
  script (Pelican manages restarts).

### Game servers migrated

7 servers from serverhub:/home/minecraft/ → /var/lib/pelican/volumes/:

| Server | Modloader | Java | UUID prefix |
|---|---|---|---|
| ATM10 v7.1 | NeoForge 21.1.234 | 21 | 83c95aef |
| ATM10 v4.5 | NeoForge 21.1.191 | 21 | a4595ff6 |
| ATM9 v0.3.2 | Forge 1.20.1-47.3.7 | 17 | 5f275f4a |
| ATM9 Sky v1.1.1 | Forge 1.20.1-47.2.20 | 17 | 39d94756 |
| BMC4 v30.5 | Forge 1.20.1-47.3.3 | 17 | 1b557ac4 |
| DH + Iris v0.4.2 | Fabric | 21 | 1ca0348a |
| Sky Factory 4 v4.2.4 | Forge 1.12.2 | 8 | 276e9e1c |

ATM10 v7.1 confirmed working end-to-end (mc1.xransum.com connects in-game).
Remaining 6 servers migrated but not yet started.

### Not done (out of scope or deferred)

- Steam game servers: no worlds worth keeping, will create fresh
- Serverhub decommission: Worker 2 scope
- Per-server Pelican backup schedules: set up when each server goes live
