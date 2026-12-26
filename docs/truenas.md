# TrueNAS

TrueNAS Scale NAS appliance. It is a separate physical machine on the LAN, not a VM.

- **LAN IP:** 192.168.1.164
- **SSH:** `ssh truenas-lan` (homelab key, `truenas_admin` user)
- **Web UI:** https://nas.xransum.com

## NFS exports

| TrueNAS dataset | Mounted on | Used by |
|---|---|---|
| `media/gameservers` | gameservers-vm at `/mnt/gameservers` | Pelican backups |

The pool is still named `media`. Renaming a ZFS pool means exporting and
re-importing it and fixing every path that references it, so it was left alone.

## UID mapping

NFS maps ownership by numeric UID. `truenas_admin` is uid 950 while the VM users
are uid 1000, so directories created on the NAS are not writable from a VM. Set
**Mapall User = ransum** (uid 1000) on any new share before mounting it.

## Tailscale

Runs as a TrueNAS app. It authenticates with a Tailscale OAuth client, which
requires the node to advertise a tag (`tag:homelab`).

The app's healthcheck is `tailscale status`, so it never becomes healthy with an
empty state directory. To recover, run the same Tailscale image once by hand with
the state directory mounted and `--advertise-tags=tag:homelab`, let it
authenticate, remove that container, then start the app.

## Known limitations

- **NFS root squash is enabled**, so `sudo chmod` over NFS fails.
- **1GbE bottleneck** - the switch is 1GbE only. See `docs/proxmox-compute.md`.
