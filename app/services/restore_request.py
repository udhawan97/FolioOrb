"""One-shot restore requests for the next clean launch of this profile."""
from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

from app import app_settings, paths
from app.services import update_downloader

logger = logging.getLogger(__name__)


def resolve_vault_file(vault: Path, name: str, suffix: str) -> Path:
    raw = str(name or "").strip()
    safe = Path(raw).name
    if not raw or safe != raw or not safe.endswith(suffix):
        raise ValueError("Invalid backup name")
    path = vault / safe
    if (vault.is_symlink() or path.is_symlink() or path.resolve().parent != vault.resolve()
            or (path.exists() and not path.is_file())):
        raise ValueError("Invalid backup name")
    return path.resolve()


def destination(live: Path) -> dict:
    """Bind consent to one profile database while allowing late writes to that file."""
    target = live.resolve()
    if live.is_symlink() or not target.is_relative_to(paths.data_dir().resolve()):
        raise ValueError("Restore requires a database inside this profile")
    identity = None
    if target.exists():
        metadata = target.stat()
        identity = [metadata.st_dev, metadata.st_ino]
    return {"path": str(target), "identity": identity}


def reserve(
    backup: Path, live: Path, *, rollback: dict | None, installer: Path | None,
    installer_sha256: str | None, restore_settings: bool,
) -> dict:
    """Pin verified bytes and destination while the caller holds the backup lock."""
    if not isinstance(restore_settings, bool) or (restore_settings and rollback is None):
        raise ValueError("Settings restoration requires an explicit data rollback")
    # 5.16.1 consumes any dict with a top-level 'name'. It must ignore this
    # request until a capable runtime can check the full consent record.
    pending = {
        "snapshot": backup.name,
        "sha256": update_downloader.compute_sha256(backup),
        "destination": destination(live),
        "kind": "manual" if rollback is None else "rollback",
        "restore_settings": restore_settings,
        "requested_at": datetime.now(timezone.utc).isoformat(),
    }
    if rollback is not None:
        expected = rollback.get("db_sha256", pending["sha256"])
        if (Path(rollback["db_backup"]).resolve() != backup or expected != pending["sha256"]
                or not installer or not installer_sha256):
            raise ValueError("Rollback snapshot or installer unavailable")
        pending.update(installer=str(installer), installer_sha256=installer_sha256)
        if restore_settings:
            pending.update(_settings_snapshot(rollback, backup.parent))
    app_settings.save_settings({"pending_db_restore": pending})
    return pending_summary(pending)


def _settings_snapshot(rollback: dict, vault: Path) -> dict:
    source = Path(rollback.get("env_backup") or "")
    saved = resolve_vault_file(vault, source.name, ".env")
    if source.resolve() != saved or not saved.is_file():
        raise ValueError("Saved settings are unavailable")
    digest = update_downloader.compute_sha256(saved)
    if rollback.get("env_sha256", digest) != digest:
        raise ValueError("Saved settings changed since the update")
    return {"environment": saved.name, "environment_sha256": digest}


def pending_summary(pending: dict | None) -> dict | None:
    """Expose only the fields needed to review an accepted request."""
    if not isinstance(pending, dict) or not pending.get("snapshot"):
        return None
    return {
        "name": pending["snapshot"],
        "kind": pending.get("kind"),
        "requested_at": pending.get("requested_at"),
        "restore_settings": pending.get("restore_settings") is True,
    }


def validate(pending: dict, live: Path, vault: Path) -> Path:
    """Refuse legacy or inconsistent consent before any writes to the live profile."""
    is_rollback = pending.get("kind") == "rollback"
    if ("name" in pending or pending.get("kind") not in ("manual", "rollback")
            or pending.get("destination") != destination(live)
            or not isinstance(pending.get("restore_settings"), bool)):
        raise ValueError("Restore requires fresh confirmation")
    if pending["restore_settings"] and not is_rollback:
        raise ValueError("Restore requires fresh confirmation")
    if is_rollback:
        if not pending.get("installer_sha256") or update_downloader.compute_sha256(
            Path(pending["installer"])
        ) != pending["installer_sha256"]:
            raise ValueError("Queued installer changed; current data retained")
    requested = resolve_vault_file(vault, pending["snapshot"], ".db")
    if update_downloader.compute_sha256(requested) != pending.get("sha256"):
        raise ValueError("Queued backup changed since confirmation")
    return requested


def complete(pending: dict, result: dict, vault: Path, restore_env: Callable) -> dict:
    """Persist the data and settings outcomes before handing off to an older binary."""
    if result["status"] == "restored" and pending["kind"] == "rollback":
        result["environment_status"] = _restore_settings(pending, vault, restore_env)
        result["installer_status"] = (
            "held" if result["environment_status"] == "failed" else "pending"
        )
    notice = result.get("installer_status")
    if result["status"] != "restored":
        notice = "interrupted" if result["status"] == "interrupted" else "refused"
    app_settings.save_settings({
        "pending_db_restore": None, "last_db_restore": result, "restore_notice": notice,
    })
    if result.get("installer_status") == "pending":
        _handoff_rollback(pending, result)
        app_settings.save_settings({
            "last_db_restore": result,
            "restore_notice": "failed" if result["installer_status"] == "failed" else None,
        })
    return result


def _restore_settings(pending: dict, vault: Path, restore_env: Callable) -> str:
    if pending["restore_settings"] is False:
        return "preserved"
    try:
        saved = resolve_vault_file(vault, pending["environment"], ".env")
        digest = pending["environment_sha256"]
        if saved.is_file() and digest and restore_env(saved, expected_sha256=digest):
            return "restored"
    except Exception as exc:  # pylint: disable=broad-except
        logger.error("Could not restore saved settings: %s", type(exc).__name__)
    return "failed"


def _handoff_rollback(pending: dict, result: dict) -> None:
    from app.services import update_installer

    try:
        if update_downloader.compute_sha256(Path(pending["installer"])) != (
            pending["installer_sha256"]
        ):
            raise ValueError("Queued installer changed before handoff")
        update_installer.launch_installer(pending["installer"], pending["installer_sha256"])
        result["installer_status"] = "installing"
    except Exception:
        logger.exception("Earlier data restored, but rollback installer could not start")
        result["installer_status"] = "failed"
