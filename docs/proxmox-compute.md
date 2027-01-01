# Proxmox Compute

Proxmox VE bare-metal host running the full service stack as isolated VMs.
All persistent data lives on the NAS (see `docs/storage.md`); the compute
server is intentionally stateless with respect to data.

---

## Why Proxmox + VMs (not bare-metal Docker, not LXC)

**Why not bare-metal Docker?**
A single OS running everything provides no isolation. A bad container,
a kernel panic from an NVIDIA driver issue, or a rogue game server can
take down every service. VMs provide hard resource limits and fault
isolation.

**Why VMs over LXC?**
- NVIDIA GPU passthrough is straightforward with VMs (PCIe passthrough).
  It is significantly more complex and fragile with unprivileged LXC
  containers.
- Docker-in-LXC requires privileged mode or nested virtualization flags
  that create security surface area.
- VM snapshots are first-class in Proxmox and cover the entire system state,
  not just data.
- The migration target for the existing `server-stack` repo is Docker Compose,
  not LXC.

**Why Docker Compose inside the VMs?**
The existing stack already has systemd service definitions and the migration
path is to Docker Compose (see `compose/`). Running Docker inside a Debian VM
keeps the service definitions portable — the same `docker-compose.yml` can run
on any Docker host regardless of whether it's in Proxmox, on bare metal, or
in a cloud VM.

---

## VM layout

> **Compute server hardware (ordered Oct 2026 -- see `docs/homelab-hardware.md`):**
> - CPU: AMD Ryzen 9 7950X3D (AM5, 16c/32t, 5.7GHz boost, 3D V-Cache)
> - Motherboard: ASUS ProArt X870E-CREATOR WiFi
> - RAM: 64GB G.Skill Trident Z5 DDR5-6000 CL36 (2x32GB)
> - Cooler: Noctua NH-D15 G2 chromax.Black (AM5)
> - GPU: NVIDIA RTX 2070 (PCIe passthrough to services-vm; running Ollama for local LLM inference)
> - Boot NVMe: WD Green SN350 250GB (Proxmox OS)
> - VM NVMe: Samsung 990 Pro 2TB (VM disk images)
> - Network: 10Gtek X550-AT2 10GbE NIC
> - PSU: Seasonic Focus GX-850W ATX 3.1 (spare unit from NAS order)
>

| VM | vCPU | RAM | Local disk | GPU | Purpose |
|---|---|---|---|---|---|
| `services-vm` | 10 cores | 24 GB | 64 GB | RTX 2070 (PCIe PT) | App stack |
| `gameservers-vm` | 8 cores | 32 GB | 32 GB | None | Pelican Panel + Wings + game containers |
| `devbox-template` | 4 cores | 8 GB | 32 GB (thin) | None | Template only, never run directly |
| `devbox-N` | 4 cores | 8 GB | Thin clone | None | On-demand dev work |

> **Host allocation note:** these allocations assume the 7950X3D physical host
> (16c/32t total). Leave 2 cores and ~8GB unallocated on the host for Proxmox
> overhead.

> **Note on gameservers-vm RAM:** Some games are very RAM-hungry.
> Minecraft with mods: 6–12 GB per instance. Valheim/Palworld: 4–8 GB.
> CS2/Source: 2–4 GB. If running multiple game servers simultaneously,
> 32 GB RAM for this VM may be needed. See per-game resource notes in
> `compose/docker-compose.gameservers.yml`.

> **Why gameservers-vm must be a full KVM VM (not LXC):** game servers are
> managed by Pelican, whose Wings daemon runs each game in its own Docker
> container. Wings requires a real kernel with full Docker support and does
> **not** run inside an unprivileged LXC/OpenVZ container. `gameservers-vm` is
> a KVM VM, which satisfies this. Do not "optimize" it into an LXC later.

---

---

## NFS mounts inside VMs

gameservers-vm mounts the NAS for Pelican backups. Add to `/etc/fstab` on gameservers-vm:

```
# gameservers-vm -- backup target only, not live world mount
192.168.1.164:/mnt/media/gameservers    /mnt/gameservers    nfs    rw,sync,hard,intr    0 0
```

Use `hard,intr` (not `soft`) for NFS mounts. `soft` mounts silently return
EIO on timeout, which corrupts SQLite databases. `hard,intr` retries indefinitely
but allows Ctrl-C to interrupt.

> **Important:** Keep app databases on local VM disk. SQLite over NFS has locking
> issues and is slow.

---

## NVIDIA 2070 PCIe passthrough (services-vm)

The 2070 is passed through to `services-vm`.

### Proxmox host setup

1. Enable IOMMU in BIOS (AMD: SVM + IOMMU / Intel: VT-d + VT-x)
2. Add to `/etc/default/grub`:
   ```
   # AMD (7950X3D — confirmed hardware)
   GRUB_CMDLINE_LINUX_DEFAULT="quiet amd_iommu=on iommu=pt"
   ```
3. `update-grub && reboot`
4. Blacklist the NVIDIA driver on the Proxmox host (the GPU must not be
   claimed by the host — only the VM can use it):
   ```
   echo "blacklist nouveau" >> /etc/modprobe.d/blacklist.conf
   echo "blacklist nvidia" >> /etc/modprobe.d/blacklist.conf
   echo "options vfio-pci ids=<vendor:device>" >> /etc/modprobe.d/vfio.conf
   update-initramfs -u && reboot
   ```
   Get the vendor:device IDs with `lspci -nn | grep -i nvidia`.
5. In Proxmox UI: services-vm → Hardware → Add → PCI Device → select the 2070
   → check "All Functions" and "Primary GPU" if it's the only GPU.

### Inside services-vm

```bash
# Install NVIDIA drivers
sudo apt install nvidia-driver firmware-misc-nonfree

# Install NVIDIA container toolkit for Docker
curl -fsSL https://nvidia.github.io/libnvidia-container/gpgkey | sudo gpg --dearmor -o /usr/share/keyrings/nvidia-container-toolkit-keyring.gpg
curl -s -L https://nvidia.github.io/libnvidia-container/stable/deb/nvidia-container-toolkit.list | \
  sed 's#deb https://#deb [signed-by=/usr/share/keyrings/nvidia-container-toolkit-keyring.gpg] https://#g' | \
  sudo tee /etc/apt/sources.list.d/nvidia-container-toolkit.list
sudo apt update && sudo apt install nvidia-container-toolkit
sudo nvidia-ctk runtime configure --runtime=docker
sudo systemctl restart docker

# Verify
nvidia-smi
docker run --rm --gpus all nvidia/cuda:12.0-base nvidia-smi
```

---

## Devbox workflow

Devboxes are for dev work — coding from phone (NeoServer) and laptop, both
on LAN and off-network over Tailscale.

### Creating the template VM

1. Create a new VM in Proxmox with Debian 12 (or your preferred distro)
2. Install base packages: `git curl vim tmux htop build-essential`
3. Install Tailscale: `curl -fsSL https://tailscale.com/install.sh | sh`
4. Configure SSH: key auth only, disable password auth
5. Snapshot: Proxmox UI → VM → Snapshots → Take Snapshot → name "clean-base"
6. Convert to template: right-click VM → Convert to Template

### Spinning up a devbox

```bash
# In Proxmox UI or via CLI
qm clone <template-id> <new-id> --name devbox-work --full 0

# Start it
qm start <new-id>

# SSH over Tailscale (once it registers)
ssh devbox-work.your-tailnet
```

### Archiving a devbox

```bash
# Snapshot current state before destroying
qm snapshot <id> final-state --description "done with this project"

# If you want to keep it on NAS for later restoration:
vzdump <id> --dumpdir /mnt/dev/backups/ --compress zstd

# Destroy
qm destroy <id>
```

### Restoring from archive

```bash
qm restore <new-id> /mnt/dev/backups/<archive>.vma.zst
qm start <new-id>
```

---

## Game server workflow (gameservers-vm)

Game servers are managed by **Pelican** (the actively maintained Beta successor
to Pterodactyl). Pelican has two parts:

- **Panel** -- the web UI and API, always-on, reverse-proxied like other HTTP
  services.
- **Wings** -- the node daemon that runs each game server in its own Docker
  container from a Pelican "egg" (per-game template). Wings requires a full
  KVM VM (see VM layout note) and runs on `gameservers-vm`.

Each game = its own Pelican server (egg/container), started on demand. The
stack is never run all at once -- there is not enough RAM to run every game
concurrently.

**Storage model:** live game worlds and configs live on the **local VM disk**
(Wings data directory). This avoids SQLite/world-file corruption and latency
from running live game state over NFS. Durability comes from **Pelican
scheduled backups** pushed to the NAS `media/gameservers` dataset (mounted at
`/mnt/gameservers`, backup target only), which keeps ZFS snapshot retention.

Backup/restore workflow:
1. Configure a Pelican backup schedule per server targeting `/mnt/gameservers`.
2. The NAS retains ZFS snapshots of `media/gameservers` (7d / 4w) on top of the
   Pelican backups, giving two independent restore paths.
3. To restore a world: create the server from its egg, then restore the latest
   Pelican backup (or pull from a NAS snapshot) into the Wings data directory.

Per-game resource limits are set on each Pelican server when it is stood up.
These are left as TODOs until each game is actually created -- requirements
vary significantly per game and per modpack.

### Adding a new Minecraft server -- complete runbook

This documents exactly what is required. Every step is mandatory. Skipping
any of them will break the console WebSocket, crash Wings on boot, or leave
the server unreachable.

**Before you start:** confirm `pelican.xransum.com` NPM proxy host has
`allow_websocket_upgrade: true` and the `location /api/` advanced config
block (see Wings WebSocket routing below). This is a one-time setup that
should already be in place.

#### 1. Pick a port slot

| Slot | TCP port | Subdomain | Status |
|---|---|---|---|
| mc1 | 25565 | mc1.xransum.com | ATM10 v7.1 |
| mc2 | 25566 | mc2.xransum.com | Prominence II |
| mc3 | 25567 | mc3.xransum.com | ATM9 |
| mc4+ | 25568-25571 | -- | available |

Pick the next available port. If using a voicechat mod, note its UDP port too
(Simple Voice Chat defaults to 24454).

#### 2. Create allocations in Pelican via the application API

Generate an application API key via tinker on gameservers-vm if you don't
have one (key_type=2, papp_ prefix, permissions set to READ|WRITE for all
resources -- see session-log 2027-01-01 for the exact tinker commands).

```bash
# On gameservers-vm -- list existing allocations
curl -s -H 'Authorization: Bearer <papp_key>' \
  http://localhost/api/application/nodes/1/allocations?per_page=100

# Create a new allocation (e.g. port 25568)
curl -s -X POST \
  -H 'Authorization: Bearer <papp_key>' \
  -H 'Content-Type: application/json' \
  -d '{"ip":"0.0.0.0","ports":["25568"]}' \
  http://localhost/api/application/nodes/1/allocations
```

#### 3. Create the server via the application API

```bash
curl -s -X POST \
  -H 'Authorization: Bearer <papp_key>' \
  -H 'Content-Type: application/json' \
  -d '{
    "name": "<name>",
    "user": 1,
    "egg": <egg_id>,
    "image": "ghcr.io/pelican-eggs/yolks:java_<17|21>",
    "startup": "bash start.sh",
    "environment": {
      "LOADER_VERSION": "latest",
      "FABRIC_VERSION": "latest",
      "MC_VERSION": "<version>",
      "SERVER_JARFILE": "fabric-server-launcher.jar"
    },
    "limits": {"memory": 14336, "swap": 0, "disk": 0, "io": 500, "cpu": 800, "threads": null},
    "feature_limits": {"databases": 0, "allocations": null, "backups": 3},
    "allocation": {"default": <alloc_id>, "additional": [<voicechat_alloc_id>]}
  }' \
  http://localhost/api/application/servers
```

Egg IDs on this node: 1=Factorio, 2=Valheim, 3=Satisfactory, 14=Fabric,
13=NeoForge, 15=Forge.

#### 4. Copy server files into the Wings volume

```bash
UUID=<uuid-from-step-3>
unzip -q /tmp/serverpack.zip -d /tmp/sp-extract
# Patch server.properties if needed (port, etc.)
sed -i 's/\r//' /tmp/sp-extract/ModdedMCSERVER/server.properties
sed -i 's/^server-port=.*/server-port=<port>/' /tmp/sp-extract/ModdedMCSERVER/server.properties
# Also set WAIT_FOR_USER_INPUT=false -- required for headless operation
sed -i 's/^WAIT_FOR_USER_INPUT=true/WAIT_FOR_USER_INPUT=false/' \
  /tmp/sp-extract/ModdedMCSERVER/variables.txt
sudo cp -a /tmp/sp-extract/ModdedMCSERVER/. /var/lib/pelican/volumes/$UUID/
sudo chown -R pelican:pelican /var/lib/pelican/volumes/$UUID/
```

#### 5. Add grey cloud DNS + FIOS port forward

- Cloudflare: add an A record (grey cloud / DNS-only) for the subdomain
  pointing at your home IP. cloudflare-ddns on edge-vm will keep it updated.
  Add the subdomain to `DOMAINS` in `/opt/edge/server-stack/compose/.env`
  on edge-vm and restart cloudflare-ddns.
- FIOS gateway: add TCP port forward for the MC port and UDP for any
  voicechat port, both pointing at `192.168.1.170`.

**Do NOT add the subdomain to the CF Tunnel ingress or NPM.** Game ports
are raw TCP/UDP and cannot go through Cloudflare Tunnel.

#### 6. Start the server from the Pelican panel

On first boot the start script auto-installs the modloader. It looks like
it is hanging for 2-5 minutes -- it is not. Watch the console output.

---

### Wings WebSocket routing and config -- do not break this

The browser console WebSocket connects via:
`Browser -> wss://pelican.xransum.com/api/servers/{uuid}/ws`
`-> CF Tunnel -> NPM (edge-vm) -> location /api/ -> Wings (192.168.1.170:8080)`

**NPM proxy host for `pelican.xransum.com` must have:**
- `forward_host`: `192.168.1.170`, `forward_port`: 80 (Panel)
- `allow_websocket_upgrade`: true
- `advanced_config` with this exact block to split-route /api/ to Wings:

```nginx
location /api/ {
  proxy_pass http://192.168.1.170:8080;
  proxy_http_version 1.1;
  proxy_set_header Upgrade $http_upgrade;
  proxy_set_header Connection upgrade;
  proxy_set_header Host $host;
  proxy_buffering off;
}
```

**Wings config values that must not be changed** (`/etc/pelican/config.yml`):

```yaml
remote: http://localhost          # Panel reachable over LAN -- NOT pelican.xransum.com
allowed_origins:
  - https://pelican.xransum.com   # browser origin for WebSocket CORS
system:
  crash_detection:
    enabled: true                 # restart MC server on crash
    detect_clean_exit_as_crash: true
ignore_panel_config_updates: true # prevents Wings overwriting its own config on restart
```

If `remote` is ever set back to `https://pelican.xransum.com`, Wings will
enter a crash loop on every reboot because it has to route through Cloudflare
to reach the Panel and the connection is unreliable at boot time.

Wings systemd has a drop-in at `/etc/systemd/system/wings.service.d/wait-for-panel.conf`
that polls `http://localhost` before starting Wings. This prevents the race
condition where Wings starts before the Panel Docker container is ready.

---

### Game server DNS and subdomain routing

Game server traffic splits into two categories with different routing:

**HTTP admin panel** (Pelican Panel web UI) routes through Cloudflare
Tunnel -> Nginx PM like all other HTTP services:

| Subdomain | Target | Access |
|---|---|---|
| `pelican.xransum.com` | `gameservers-vm:80` | CF Tunnel |

**Raw TCP/UDP game ports** (actual game client connections) cannot go
through Cloudflare Tunnel (HTTP only). These use direct port forwards on
the FIOS gateway and grey cloud DNS records on `xransum.com`.

Grey cloud records: Cloudflare DNS set to DNS-only (grey cloud, not orange
cloud). The record resolves directly to your home IP. Your home IP is
visible to players — this is acceptable for a private server among friends.

| Subdomain | DNS type | Port | Forward to | Notes |
|---|---|---|---|---|
| `mc1.xransum.com` | A, grey cloud | 25565 | gameservers-vm | |
| `mc2.xransum.com` | A, grey cloud | 25566 | gameservers-vm | Prominence II (Fabric 1.20.1) |
| `mc3.xransum.com` | A, grey cloud | 25567 | gameservers-vm | |
| `valheim.xransum.com` | A, grey cloud | 2456-2457 | gameservers-vm | |
| `satisfactory.xransum.com` | A, grey cloud | 7777 | gameservers-vm | |
| `factorio.xransum.com` | A, grey cloud | 34197 | gameservers-vm | |

FIOS gateway port forward rules (active):

| External port | Internal IP | Internal port | Protocol |
|---|---|---|---|
| 25565-25571 | 192.168.1.170 | 25565-25571 | TCP |
| 2456-2457 | 192.168.1.170 | 2456-2457 | UDP |
| 7777 | 192.168.1.170 | 7777 | UDP |
| 34197 | 192.168.1.170 | 34197 | UDP |
| 24454 | 192.168.1.170 | 24454 | UDP |

Grey cloud records contain your real home IP and are kept updated automatically
by the `cloudflare-ddns` container running on edge-vm. Only grey cloud records
need updating — orange cloud (proxied) subdomains are unaffected by IP changes.

Minecraft players connect using the subdomain directly. The standard
Minecraft SRV record approach works but is not required since the default
port 25565 is already used:

```dns
# Optional SRV record (if using non-standard port)
_minecraft._tcp.mc.xransum.com  SRV  0 5 25565  mc.xransum.com
```

---

## Tailscale setup

Install Tailscale on the Proxmox host, both VMs, and all devboxes.
Also install on NAS (TrueNAS has a Tailscale app in its catalog).

```bash
curl -fsSL https://tailscale.com/install.sh | sh
tailscale up
```

Once registered, every machine is reachable at `<hostname>.your-tailnet`
from any device with Tailscale running — phone (Tailscale iOS app +
NeoServer for SSH), laptop, anywhere in the world. No port forwarding.

For the NAS: TrueNAS Scale → Apps → Available Applications → Tailscale.

---

## Cloudflare Tunnel (public subdomains)

`cloudflared` runs as a Docker container on **edge-vm** (not services-vm). Creates
an outbound tunnel from your network to Cloudflare's edge — no port forwarding,
no public IP exposure.

See `compose/docker-compose.edge.yml`. All hostnames point at NPM on edge-vm.

---

## Subdomain routing

HTTP traffic routes CF Tunnel -> edge-vm NPM -> backend. Backends use LAN IPs since
edge-vm cannot resolve Docker container names on other VMs.

| Subdomain | Backend | Port | Access |
|---|---|---|---|
| `spotbook.xransum.com` | `192.168.1.169` | 8086 | CF Tunnel |
| `liftbook.xransum.com` | `192.168.1.169` | 8087 | CF Tunnel |
| `mealbook.xransum.com` | `192.168.1.169` | 8088 | CF Tunnel |
| `cookbook.xransum.com` | `192.168.1.169` | 8089 | CF Tunnel |
| `pelican.xransum.com` | `192.168.1.170` | 80 | CF Tunnel |
| `gameservers-vm.xransum.com` | `192.168.1.170` | 8080 | CF Tunnel |
| `npm.xransum.com` | `127.0.0.1` | 81 | CF Tunnel |
| `nas.xransum.com` | `192.168.1.164` | 443 | CF Tunnel |
| `proxmox.xransum.com` | `192.168.1.168` | 8006 | CF Tunnel |
| `docker.xransum.com` | `192.168.1.169` | 9443 | Tailscale only |

---

## Resolved decisions

| Decision | Resolution | Notes |
|---|---|---|
| Compute server CPU/RAM | Ryzen 9 7950X3D (AM5) + 64GB G.Skill DDR5-6000 CL36 | Ordered Oct 2026. See `docs/homelab-hardware.md` for the full BOM and prices. |
| Reverse proxy | Nginx Proxy Manager (Nginx PM) | `jc21/nginx-proxy-manager` in `compose/docker-compose.edge.yml` on edge-vm. |
| S3 service | MinIO on TrueNAS Scale | Native app backed by `/mnt/s3/store`; not part of the services-vm compose stack. |
| Network switch | Dumb 10GbE switch | TP-Link TL-SX1008 or equivalent. Keep the FIOS gateway for routing. |
| Domain | `xransum.com` | Homelab services live here. `kevin-haas.com` stays on GitHub Pages. |

## Open decisions

| Decision | Options | Notes |
|---|---|---|
| Per-game RAM/CPU limits | Per-game | Set on each Pelican server when it is stood up. Starting estimates in `compose/docker-compose.gameservers.yml`. |
