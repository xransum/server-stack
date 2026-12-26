# Storage

NAS-backed persistent storage for the homelab. Backups and the S3
backing store live on the NAS. The compute VMs are
stateless with respect to data — a full wipe of the compute server loses
nothing except running state.

---

## Why a dedicated NAS

Running storage on the same machine as compute creates a single point of
failure and makes hardware upgrades painful (can't upgrade compute without
touching storage). A dedicated NAS means:

- Compute server can be rebuilt, reinstalled, or replaced without touching
  a single backup
- Storage can be expanded independently of compute
- ZFS scrubs and resilver operations don't compete with compute CPU budget
- TrueNAS provides a stable, purpose-built UI for pool management, snapshots,
  and NFS export config

---

## OS: TrueNAS Scale

TrueNAS Scale is Debian-based with native ZFS, a web UI covering pool
management/snapshots/NFS/SMB exports, and a built-in app catalog for
optional services (MinIO for S3, etc.). Chosen over alternatives:

| Option | Why rejected |
|---|---|
| Plain Debian + ZFS + Cockpit | More control, but you're reinventing the TrueNAS UI for no gain on a storage-only box |
| Unraid | License cost, mergerFS-style storage (no ZFS native), less battle-tested with ZFS compared to TrueNAS |
| FreeNAS (legacy) | Superseded by TrueNAS |

---

## ZFS pool layout

### Why mirror vdevs, not RAIDZ

**This is the most important storage decision in the plan. Read it before
buying drives.**

RAIDZ (1/2/3) vdev shape is **fixed at creation**. A 4-drive RAIDZ1 vdev
cannot become a 6-drive RAIDZ2 without destroying and recreating the pool.
Expansion means adding a completely new RAIDZ vdev (which must match the
original stripe width), or rebuilding from scratch.

Mirror vdevs are fully flexible. You start with one 2-drive mirror (one vdev).
When you're ready to add capacity, you run `zpool add <pool> mirror <dev1>
<dev2>` and the pool grows immediately — same mount point, same NFS export,
same Docker volume paths, zero downtime. Add as many mirror pairs as your
chassis has bays.

```
# Example: media pool growing over time

# Day 1 — 2 drives, 12TB usable
zpool create media mirror sda sdb
# /mnt/media is 12TB

# Month 3 — add a second pair, no downtime
zpool add media mirror sdc sdd
# /mnt/media is now 24TB

# Month 6 — add a third pair
zpool add media mirror sde sdf
# /mnt/media is now 36TB
```

TrueNAS wraps this in a GUI ("Add VDEV" → select two drives → confirm).
Nothing pointing at `/mnt/media` (NFS exports, bind mounts) ever needs to change.

Trade-off: mirror vdevs have 50% capacity overhead (2 drives per TB of
usable space) vs RAIDZ2's ~33% overhead on large stripe widths. For a
personal NAS this is acceptable — drives are cheap relative to
the operational simplicity gained. If raw capacity is the priority,
mergerFS+SnapRAID can reach ~85% utilization, but SnapRAID parity is
rebuilt nightly (data written between runs is temporarily unprotected)
and TrueNAS doesn't manage it natively.

### Pool definitions

| Pool | Purpose | Starting drives | Topology | Usable (current) | Max usable (24-bay NAS) |
|---|---|---|---|---|---|
| `media` | Game backups and general storage | 2× 10TB + 2× 9.1TB (added 2026-10-21) | 2× Mirror vdevs (mixed capacity) | ~20TB | ~160TB (8 mirror pairs) |
| `s3` | S3/object storage backing | 2× 12TB | Mirror vdevs | 12TB | Expand as needed |
| `boot` | TrueNAS OS | 1× 223.6GB SSD | Single | — | — |

> **Note:** A `dev` pool was planned but never created. Devbox VM disks live on Proxmox's
> local LVM-thin pool (`data`), not on TrueNAS. Game server backups land under `media/gameservers/`
> (not a separate `dev/gameservers/` dataset).

> **MinIO deployment note:** The `s3` pool backs a native MinIO TrueNAS Scale
> app at `/mnt/s3/store`. MinIO is not part of the `media-vm` Docker Compose
> stack.

> **Note on the boot drive:** Do not use USB flash drives for the TrueNAS
> OS. They fail under constant writes within 1–2 years. Use a cheap SSD or
> NVMe (even 32GB). If the motherboard has M.2 slots, put TrueNAS there and
> leave all SATA/SAS bays for data drives.

> **Note on drive sizes:** ZFS uses the smaller drive size per vdev. If you
> add a 16TB pair to a pool of 12TB mirror vdevs, the new vdev contributes
> 12TB, not 16TB. Keep drive sizes consistent per vdev, or be aware of this
> when mixing sizes in the future.

---

## Dataset and mount layout

All pools are divided into ZFS datasets. Datasets are the unit of NFS
export, snapshot policy, and quota enforcement in TrueNAS.

```
media/
  gameservers/        <- Pelican game-server backup target (not live worlds)

s3/
  store/              <- MinIO backing store dataset
```

---

## NFS export configuration (TrueNAS)

NFS shares exported from TrueNAS (actual configuration):

| Share | Dataset | Client | Options |
|---|---|---|---|
| `/mnt/media/gameservers` | `media/gameservers` | gameservers-vm IP | `rw, hard, intr, _netdev, noatime` |

Restrict exports to the specific VM/host IPs (not `*`) so the NAS is not
accidentally accessible to any device on the LAN.

---

## Snapshot policy

ZFS snapshots are near-instant and space-efficient (copy-on-write). TrueNAS
manages snapshot schedules via its UI.

Recommended schedule:

| Dataset | Hourly | Daily | Weekly | Monthly | Retention |
|---|---|---|---|---|---|
| `s3/store` | No | Yes | Yes | No | 7d / 4w |
| `dev/gameservers` | No | Yes | Yes | No | 7d / 4w |
| `dev/vmdisks` | No | Yes | No | No | 7d |

> **`dev/gameservers` is a backup target, not a live world mount.** Live game
> worlds run on the `gameservers-vm` local disk (Pelican Wings data dir).
> Pelican pushes scheduled backups into this dataset, and the ZFS snapshots
> above give a second, independent restore path on top of the Pelican backups.

Snapshots are local to the NAS. For off-site backup, TrueNAS supports
ZFS replication to a remote TrueNAS instance or cloud (e.g. Backblaze B2
via rclone). Out of scope for initial setup but worth adding later.

---

## Scrubs

ZFS scrubs verify data integrity against checksums. Schedule a monthly
scrub on all pools in TrueNAS. Scrubs on spinning rust take 12–24 hours
for large pools but run at low priority and do not impact normal I/O
meaningfully.

---

## Adding drives (operational procedure)

When you're ready to expand `media` pool with a new pair of drives:

1. Install drives in the NAS chassis
2. TrueNAS → Storage → `media` pool → Add VDEV
3. Select "Mirror" topology, select the two new drives
4. Confirm — pool expands immediately
5. Verify: TrueNAS pool status should show the new vdev and increased size
6. No service restarts required. NFS clients see the expanded space
   transparently.

Update `docs/homelab-hardware.md` with the new drive count and purchase date
when you do this.

---

## Decisions deferred

| Decision | Options | Notes |
|---|---|---|
| Off-site backup | Backblaze B2 + rclone replication / second TrueNAS at a friend's place / none | Not blocking initial setup |
| SMB shares | Not configured initially — NFS covers all Linux VM use cases | Add SMB later if Windows/macOS client access is needed |
