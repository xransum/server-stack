"""
git_sync.py — Sync saved recipes to xransum/recipes (personal/ subfolder).

Uses a sparse checkout of the 'main' branch so we never pull all 70K files.
Requires COOKBOOK_GITHUB_TOKEN and COOKBOOK_RECIPES_REPO env vars.

Sync is best-effort: failures are logged and reported but never raise to the caller.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Optional

log = logging.getLogger(__name__)

_BRANCH = "main"
_SUBFOLDER = "personal"


def _safe_handle(handle: str) -> bool:
    """Return True only if handle is safe to use as a filename."""
    return bool(handle) and "/" not in handle and ".." not in handle and "\\" not in handle


def _run(args: list[str], cwd: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        args,
        cwd=cwd,
        check=check,
        capture_output=True,
        text=True,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
    )


def _clone_or_update(repo_url: str, work_dir: str) -> bool:
    """
    Sparse-clone only the personal/ subfolder of the main branch.
    Returns True on success.
    """
    try:
        _run(["git", "init"], cwd=work_dir)
        _run(["git", "remote", "add", "origin", repo_url], cwd=work_dir, check=False)
        _run(["git", "config", "core.sparseCheckout", "true"], cwd=work_dir)
        sparse_path = Path(work_dir) / ".git" / "info" / "sparse-checkout"
        sparse_path.write_text(f"{_SUBFOLDER}/\n")
        result = _run(
            ["git", "fetch", "--depth=1", "origin", _BRANCH],
            cwd=work_dir,
            check=False,
        )
        if result.returncode == 0:
            _run(["git", "checkout", _BRANCH], cwd=work_dir)
        else:
            _run(["git", "checkout", "--orphan", _BRANCH], cwd=work_dir)
            _run(["git", "rm", "-rf", "--cached", "."], cwd=work_dir, check=False)
        return True
    except Exception as exc:
        log.warning("git_sync: clone/update failed: %s", exc)
        return False


def sync_recipe(recipe: dict, login: str = "unknown") -> Optional[str]:
    """
    Write recipe as JSON to personal/<handle>.json and push to origin.
    login: GitHub login for the commit message (display only).
    Returns an error string on failure, None on success.
    """
    handle = recipe.get("handle", "")
    if not _safe_handle(handle):
        log.warning("git_sync: unsafe handle %r, skipping sync", handle)
        return f"unsafe handle: {handle!r}"

    token = os.environ.get("COOKBOOK_GITHUB_TOKEN", "")
    repo = os.environ.get("COOKBOOK_RECIPES_REPO", "")
    if not token or not repo:
        log.info("git_sync: COOKBOOK_GITHUB_TOKEN or COOKBOOK_RECIPES_REPO not set, skipping")
        return None

    if repo.startswith("https://"):
        repo_url = repo.replace("https://", f"https://{token}@")
    else:
        repo_url = f"https://{token}@github.com/{repo}.git"

    with tempfile.TemporaryDirectory(prefix="cookbook-sync-") as work_dir:
        if not _clone_or_update(repo_url, work_dir):
            return "git clone/fetch failed"

        personal_dir = Path(work_dir) / _SUBFOLDER
        personal_dir.mkdir(exist_ok=True)

        file_path = personal_dir / f"{handle}.json"
        payload = {
            "handle":          handle,
            "title":           recipe["title"],
            "description":     recipe.get("description"),
            "source_url":      recipe.get("source_url"),
            "source":          recipe.get("source"),
            "servings":        recipe.get("servings"),
            "prep_time_min":   recipe.get("prep_time_min"),
            "cook_time_min":   recipe.get("cook_time_min"),
            "ingredients":     json.loads(recipe.get("ingredients_json", "[]")),
            "directions":      json.loads(recipe.get("directions_json", "[]")),
            "tags":            json.loads(recipe.get("tags_json", "[]")),
            "created_at":      recipe.get("created_at"),
            "updated_at":      recipe.get("updated_at"),
        }
        file_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")

        try:
            _run(["git", "config", "user.email", "xransum@users.noreply.github.com"], cwd=work_dir)
            _run(["git", "config", "user.name", "xransum"], cwd=work_dir)
            _run(["git", "add", str(file_path)], cwd=work_dir)
            status = _run(["git", "status", "--porcelain"], cwd=work_dir)
            if not status.stdout.strip():
                log.info("git_sync: no changes for %s", handle)
                return None
            _run(
                ["git", "commit", "-m", f"cookbook: upsert {handle} (by {login})"],
                cwd=work_dir,
            )
            _run(["git", "push", "origin", _BRANCH], cwd=work_dir)
            log.info("git_sync: pushed %s to %s/%s", handle, repo, _BRANCH)
            return None
        except subprocess.CalledProcessError as exc:
            log.warning("git_sync: push failed: %s", exc.stderr)
            return f"git push failed: {exc.stderr.strip()}"


def delete_recipe_from_repo(handle: str, login: str = "unknown") -> Optional[str]:
    """
    Delete personal/<handle>.json from the repo and push.
    login: GitHub login for the commit message.
    Returns an error string on failure, None on success.
    """
    if not _safe_handle(handle):
        log.warning("git_sync: unsafe handle %r, skipping delete", handle)
        return f"unsafe handle: {handle!r}"

    token = os.environ.get("COOKBOOK_GITHUB_TOKEN", "")
    repo = os.environ.get("COOKBOOK_RECIPES_REPO", "")
    if not token or not repo:
        return None

    if repo.startswith("https://"):
        repo_url = repo.replace("https://", f"https://{token}@")
    else:
        repo_url = f"https://{token}@github.com/{repo}.git"

    with tempfile.TemporaryDirectory(prefix="cookbook-sync-del-") as work_dir:
        if not _clone_or_update(repo_url, work_dir):
            return "git clone/fetch failed"

        file_path = Path(work_dir) / _SUBFOLDER / f"{handle}.json"
        if not file_path.exists():
            log.info("git_sync: %s not in repo, nothing to delete", handle)
            return None

        try:
            _run(["git", "config", "user.email", "xransum@users.noreply.github.com"], cwd=work_dir)
            _run(["git", "config", "user.name", "xransum"], cwd=work_dir)
            _run(["git", "rm", str(file_path)], cwd=work_dir)
            _run(
                ["git", "commit", "-m", f"cookbook: archive {handle} (by {login})"],
                cwd=work_dir,
            )
            _run(["git", "push", "origin", _BRANCH], cwd=work_dir)
            log.info("git_sync: deleted %s from repo", handle)
            return None
        except subprocess.CalledProcessError as exc:
            log.warning("git_sync: delete push failed: %s", exc.stderr)
            return f"git push failed: {exc.stderr.strip()}"
