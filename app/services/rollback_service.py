"""Restore the previous version safely, without ever losing current data.

A rollback point is recorded before each in-app update (see
:mod:`app.services.update_installer`): the outgoing version plus a verified
snapshot of the database and ``.env`` at that moment. Rolling back:

1. Takes a *fresh* verified backup of the CURRENT data first, so whichever data
   the user ends up with, the other copy is always recoverable — a rollback can
   never corrupt or silently discard newer data.
2. Optionally queues the pre-update snapshot for a clean restart of the current
   binary (the user's explicit choice); the
   default keeps current data, which an older binary can still read because
   migrations are additive-only.
3. Reinstalls the previous version's binary — from the archived installer if
   present, otherwise re-downloaded from that version's release — then quits so
   the installer can run.

The data steps are fully offline (backups are local). Only reinstalling the
binary may need the network; if verification is unavailable, current data is
kept and the user is pointed at the releases page.
"""
from __future__ import annotations

import logging
from pathlib import Path

from app import app_settings
from app.services import (
    backup_service,
    update_downloader,
    update_installer,
    update_log,
    update_service,
)
from app.services.update_service import UpdateStatus

logger = logging.getLogger(__name__)

def _rollback_point() -> dict | None:
    return app_settings.load_settings().get("rollback_point")


def can_rollback() -> bool:
    """True when a rollback point with an existing, verified DB backup is present."""
    point = _rollback_point()
    if not point or not point.get("db_backup"):
        return False
    return Path(point["db_backup"]).exists()


def rollback(  # pylint: disable=too-many-return-statements
    restore_data: bool = False, restore_settings: bool = False,
) -> dict:
    """Roll back to the previous version. See module docstring for the contract."""
    if (not isinstance(restore_data, bool) or not isinstance(restore_settings, bool)
            or (restore_settings and not restore_data)):
        raise ValueError("Restore settings only alongside an explicit data rollback")
    # An explicit rollback may replace a downloaded update; checks may not.
    claimed, state = update_service.claim(UpdateStatus.BACKING_UP, expected=UpdateStatus.READY)
    if not claimed:
        claimed, state = update_service.claim(UpdateStatus.BACKING_UP)
    if not claimed:
        return state

    rollback_point = _rollback_point()
    if app_settings.load_settings().get("pending_db_restore") is not None:
        return update_service.mark(
            UpdateStatus.ERROR, error="A restore is already queued. Review Backup Vault."
        )
    if not rollback_point or not rollback_point.get("db_backup"):
        return update_service.mark(
            UpdateStatus.ERROR, error="There's no previous version to restore."
        )

    # 1. Always snapshot current data first — nothing newer is ever lost.
    try:
        backup_service.create_verified_backup(
            label="pre-rollback",
        )
    except Exception as exc:  # pylint: disable=broad-except
        logger.error("Pre-rollback safety backup failed: %s", type(exc).__name__)
        return update_service.mark(
            UpdateStatus.ERROR,
            error="Couldn't safeguard your current data, so the rollback was paused.",
        )

    # Verify the exact installer before requesting any data transition.
    verified_installer = _resolve_previous_installer(rollback_point)
    if verified_installer is None:
        update_log.event("rollback: previous installer unavailable or unverified")
        return update_service.mark(
            UpdateStatus.ERROR,
            error="Your data is safe. The previous installer couldn't be verified. "
            "Reinstall it from the releases page to finish rolling back.",
        )
    installer, installer_digest = verified_installer

    if restore_data:
        return _queue_data_rollback(
            rollback_point, installer, installer_digest, restore_settings=restore_settings
        )

    try:
        if update_downloader.compute_sha256(installer) != installer_digest:
            raise ValueError("Verified installer changed before handoff")
        update_installer.launch_installer(installer, installer_digest)
    except Exception:  # pylint: disable=broad-except
        logger.exception("Failed to launch rollback installer")
        return update_service.mark(
            UpdateStatus.ERROR, error="Couldn't start the previous version's installer."
        )

    update_log.event(f"rollback handoff to version={rollback_point.get('version')}")
    state = update_service.mark(UpdateStatus.INSTALLING)
    update_installer.schedule_exit()
    return state



def _queue_data_rollback(
    rollback_point: dict, installer, installer_digest: str, *, restore_settings: bool = False,
) -> dict:
    """Persist explicit consent for the current binary's next clean startup."""
    try:
        backup_service.queue_restore(
            Path(rollback_point["db_backup"]).name,
            rollback=rollback_point,
            installer=installer,
            installer_sha256=installer_digest,
            restore_settings=restore_settings,
        )
    except app_settings.RestoreConflictError:
        return update_service.mark(
            UpdateStatus.ERROR, error="A restore is already queued. Review Backup Vault."
        )
    except Exception as exc:  # pylint: disable=broad-except
        logger.error("Could not queue rollback: %s", type(exc).__name__)
        return update_service.mark(
            UpdateStatus.ERROR,
            error=("Couldn't queue the requested data and settings. Check the backups "
                   "or try again with settings unchecked." if restore_settings else
                   "Couldn't queue the rollback. Your data is unchanged."),
        )
    # Only the current binary can guarantee the new startup safety boundary.
    return update_service.mark(UpdateStatus.ROLLBACK_PENDING)


def _resolve_previous_installer(rollback_point: dict):
    """Return the installer path and its trusted release digest, or refuse."""
    version = rollback_point.get("version")
    if not version:
        return None
    try:
        info = update_service.fetch_release_info(version)
        if not info or not info.asset_name or not info.sha256_url:
            return None
        archived = rollback_point.get("installer")
        if archived and Path(archived).is_file():
            dest = Path(archived)
        else:
            if not info.download_url:
                return None
            dest = update_downloader.archive_dir() / info.asset_name
            update_downloader.download_update(info.download_url, dest)
        digest = update_installer.verify_release_installer(dest, info.to_dict())
        if not digest:
            logger.error("Rollback installer failed verification")
            return None
        return dest, digest
    except Exception:  # pylint: disable=broad-except
        logger.exception("Failed to verify previous installer")
        return None
