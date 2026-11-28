"""
backup.py — Daily SQLite online backup with rotation and Discord alerts.

Uses sqlite3.backup() (safe for live DBs). Runs as a background thread.

Usage:
    from mcp_common.backup import run_backup, start_backup_scheduler

    # One-shot (e.g. before a migration):
    run_backup(db_path, backup_dir, service_name="spotbook")

    # Background scheduler (call from lifespan):
    start_backup_scheduler(db_path, backup_dir, service_name="spotbook",
                           discord_webhook=webhook_url)
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

log = logging.getLogger(__name__)

BACKUP_KEEP_COUNT = 14
BACKUP_INTERVAL_SECONDS = 86400  # 24 hours
BACKUP_HOUR_UTC = 3              # run at 03:00 UTC


def run_backup(
    db_path: str,
    backup_dir: str,
    service_name: str = "mcp",
    discord_webhook: str = "",
) -> bool:
    """
    Run one backup of db_path into backup_dir.
    Backup filename: <service_name>-YYYYMMDDTHHMMSSZ.db
    Returns True on success, False on failure.
    """
    from .discord import notify as discord_notify

    backup_path = Path(backup_dir)
    backup_path.mkdir(parents=True, exist_ok=True)

    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    dest = backup_path / f"{service_name}-{ts}.db"

    try:
        src = sqlite3.connect(db_path)
        dst = sqlite3.connect(str(dest))
        try:
            src.backup(dst)
            dst.close()
        finally:
            src.close()

        log.info("Backup completed: %s", dest)
        _prune_backups(backup_path, service_name)
        return True

    except Exception as e:
        log.error("Backup failed: %s", e)
        discord_notify(
            discord_webhook,
            f":warning: **{service_name} backup failed**: {e}",
            service_name=service_name,
        )
        return False


def _prune_backups(backup_dir: Path, service_name: str) -> None:
    """Remove oldest backup files beyond BACKUP_KEEP_COUNT."""
    files = sorted(
        backup_dir.glob(f"{service_name}-*.db"),
        key=lambda f: f.stat().st_mtime,
    )
    cutoff = len(files) - BACKUP_KEEP_COUNT
    if cutoff > 0:
        for f in files[:cutoff]:
            try:
                f.unlink()
                log.info("Pruned old backup: %s", f)
            except Exception as e:
                log.warning("Could not prune %s: %s", f, e)


def restore_from_backup(backup_file: str, db_path: str) -> None:
    """
    Restore the database from a backup file.
    Call manually from the command line; not invoked automatically.
    """
    src = sqlite3.connect(backup_file)
    dst = sqlite3.connect(db_path)
    try:
        src.backup(dst)
        log.info("Restored %s → %s", backup_file, db_path)
    finally:
        src.close()
        dst.close()


def _backup_loop(
    db_path: str,
    backup_dir: str,
    service_name: str,
    discord_webhook: str,
) -> None:
    """Background thread: run backup once per day at BACKUP_HOUR_UTC."""
    log.info(
        "Backup scheduler started for %s (daily at %02d:00 UTC)",
        service_name, BACKUP_HOUR_UTC,
    )
    while True:
        now = datetime.now(timezone.utc)
        next_run = now.replace(
            hour=BACKUP_HOUR_UTC, minute=0, second=0, microsecond=0
        )
        if next_run <= now:
            next_run = next_run + timedelta(days=1)

        sleep_seconds = (next_run - now).total_seconds()
        log.debug("Next backup in %.0f seconds", sleep_seconds)
        time.sleep(sleep_seconds)

        run_backup(db_path, backup_dir, service_name=service_name,
                   discord_webhook=discord_webhook)


def start_backup_scheduler(
    db_path: str,
    backup_dir: str,
    service_name: str = "mcp",
    discord_webhook: str = "",
) -> threading.Thread:
    """Start the backup background thread. Returns the thread object."""
    t = threading.Thread(
        target=_backup_loop,
        args=(db_path, backup_dir, service_name, discord_webhook),
        daemon=True,
        name=f"{service_name}-backup",
    )
    t.start()
    return t
