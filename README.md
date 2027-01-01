# server-stack

Self-hosted homelab on Proxmox, backed by a TrueNAS NAS.

## Infrastructure overview

```mermaid
graph TB
    USER[User / Browser] --> CF[Cloudflare DNS<br/>xransum.com]
    CF -->|CF tunnel| CLOUDFLARED

    subgraph Proxmox [Proxmox - 192.168.1.168]
        subgraph EDGE [edge-vm - 192.168.1.173]
            CLOUDFLARED[cloudflared] --> NPM[Nginx Proxy Manager]
            CFDDNS[cloudflare-ddns]
        end
        subgraph APPS [services-vm - 192.168.1.169]
            PORTAINER[Portainer]
            MCP[spotbook / liftbook / mealbook / cookbook]
        end
        subgraph GAMES [gameservers-vm - 192.168.1.170]
            PELICAN[Pelican Panel] --> WINGS[Wings + game servers]
        end
        DEVBOX[devbox VMs]
    end

    NAS[TrueNAS - 192.168.1.164<br/>backups, S3]

    NPM --> PORTAINER
    NPM --> MCP
    NPM --> PELICAN
    CFDDNS -->|game server DNS records| CF
    WINGS -->|backups over NFS| NAS
```

## Deployment targets

| Target | Compose file | Services |
|---|---|---|
| `services-vm` (apps) | `compose/docker-compose.yml` | Portainer, MCP services |
| `edge-vm` (ingress) | `compose/docker-compose.edge.yml` | Nginx Proxy Manager, cloudflared, cloudflare-ddns |
| `gameservers-vm` | `compose/docker-compose.gameservers.yml` | Pelican Panel + Wings |

See `compose/README.md` for startup instructions.

## Docs

- `docs/storage.md` - NAS, ZFS pool layout, expansion guide
- `docs/proxmox-compute.md` - VM layout, GPU passthrough, devbox workflow
- `docs/homelab-hardware.md` - hardware BOM
- `docs/mcp-roadmap.md` and `docs/mcp-conventions.md` - MCP services
- `docs/workers/state.md` - current operational state
- `docs/session-log.md` - decision log

## Network

| Service | Purpose | Docs |
| --- | --- | --- |
| cloudflare-ddns | Dynamic DNS updater for grey-cloud Cloudflare records (edge-vm) | [Install & Config](docs/dns-updater.md) |
| cloudflared | Cloudflare Tunnel for public orange-cloud services (edge-vm) | — |
| Nginx Proxy Manager | Reverse proxy + SSL termination (edge-vm) | — |
