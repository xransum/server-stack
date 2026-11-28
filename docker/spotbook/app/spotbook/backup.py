"""
backup.py — Thin re-export from mcp_common for spotbook.
"""
from mcp_common.backup import run_backup, start_backup_scheduler, restore_from_backup

__all__ = ["run_backup", "start_backup_scheduler", "restore_from_backup"]
