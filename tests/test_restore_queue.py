"""Startup restore reservation, destination identity and non-replay contracts."""
# pylint: disable=protected-access,redefined-outer-name
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from app.services import backup_service
from tests.test_backup_service import _holdings, _make_db


@pytest.fixture
def restore_profile(tmp_path, monkeypatch):
    from app import paths

    monkeypatch.setattr(paths, "data_dir", lambda: tmp_path)
    live = tmp_path / "portfolio.db"
    monkeypatch.setattr(backup_service, "live_db_path", lambda: live)
    _make_db(live, ["CURRENT"])
    snapshot = backup_service.backups_dir() / "wanted.db"
    _make_db(snapshot, ["EARLIER"])
    yield live, snapshot
    handle = backup_service._profile_lock_handles.pop(tmp_path / ".runtime.lock", None)
    if handle is not None:
        handle.close()


def test_restore_slot_serializes_queues_and_consumers(restore_profile):
    from app import app_settings

    live, snapshot = restore_profile
    competing = snapshot.with_name("different.db")
    _make_db(competing, ["OTHER"])
    start = Barrier(2, timeout=10)

    def request(backup):
        start.wait()
        try:
            return backup_service.queue_restore(backup.name)["name"]
        except app_settings.RestoreConflictError:
            return None

    def consume(_index):
        start.wait()
        return backup_service.apply_pending_restore()

    with ThreadPoolExecutor(max_workers=2) as pool:
        requests = list(pool.map(request, [snapshot, competing]))
        assert requests.count(None) == 1
        chosen = next(name for name in requests if name)
        pending = dict(app_settings.load_settings()["pending_db_restore"])
        assert pending["snapshot"] == chosen
        assert not pending.get("name")  # v5.16.1 only consumes a top-level name
        results = list(pool.map(consume, range(2)))
    assert results.count(None) == 1
    receipt = next(result for result in results if result)
    assert receipt["name"] == chosen
    assert _holdings(live) == _holdings(snapshot.with_name(chosen))
    assert _holdings(snapshot.with_name(receipt["safety_backup"])) == ["CURRENT"]
    assert len(list(snapshot.parent.glob("pre-manual-restore-*.db"))) == 1


@pytest.mark.parametrize("changed", [
    "database", "replacement", "backup", "during_copy", "late_destination", "legacy",
])
def test_restore_rejects_changed_or_ambiguous_request(restore_profile, monkeypatch, changed):
    from app import app_settings

    live, snapshot = restore_profile
    other = live.with_name("other.db")
    _make_db(other, ["DIFFERENT"])
    if changed == "legacy":
        app_settings.save_settings({"pending_db_restore": {"name": snapshot.name}})
    else:
        backup_service.queue_restore(snapshot.name)
    if changed == "database":
        monkeypatch.setattr(backup_service, "live_db_path", lambda: other)
    elif changed == "replacement":
        other.replace(live)
    elif changed == "backup":
        other.replace(snapshot)
    elif changed in ("during_copy", "late_destination"):
        original = backup_service.shutil.copyfile

        def substitute(source, target):
            if changed == "late_destination" and source == snapshot:
                other.replace(live)
                return original(source, target)
            return original(other if source == snapshot else source, target)

        monkeypatch.setattr(backup_service.shutil, "copyfile", substitute)
    assert backup_service.apply_pending_restore()["status"] == "failed"
    assert app_settings.load_settings()["pending_db_restore"] is None
    assert backup_service.apply_pending_restore() is None
    replaced = changed in ("replacement", "late_destination")
    assert _holdings(live) == (["DIFFERENT"] if replaced else ["CURRENT"])
    if other.exists():
        assert _holdings(other) == ["DIFFERENT"]


def test_queued_restore_never_replays_after_crash_before_receipt(restore_profile, monkeypatch):
    from app import app_settings

    live, snapshot = restore_profile
    backup_service.queue_restore(snapshot.name)
    original = backup_service.restore_backup

    def crash_after_publication(*args, **kwargs):
        original(*args, **kwargs)
        raise SystemExit("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(backup_service, "restore_backup", crash_after_publication)
        with pytest.raises(SystemExit):
            backup_service.apply_pending_restore()
    assert app_settings.load_settings()["pending_db_restore"] == {"consumed": True}
    assert _holdings(live) == ["EARLIER"]
    with sqlite3.connect(str(live)) as writer:
        writer.execute("INSERT INTO holdings(ticker) VALUES ('LATER')")
    writer.close()
    assert backup_service.apply_pending_restore()["status"] == "interrupted"
    assert backup_service.apply_pending_restore() is None
    assert _holdings(live) == ["EARLIER", "LATER"]
    safety, = snapshot.parent.glob("pre-manual-restore-*.db")
    assert _holdings(safety) == ["CURRENT"]


def test_manual_queue_api_conflict_keeps_original_request(restore_profile, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.routers import review

    _, snapshot = restore_profile
    monkeypatch.setattr(review.paths, "is_frozen", lambda: False)
    app = FastAPI()
    app.include_router(review.router)
    client = TestClient(app)
    endpoint = "/api/review/backups/restore"
    first = client.post(endpoint, json={"name": snapshot.name})
    assert first.status_code == 200
    assert client.post(endpoint, json={"name": snapshot.name}).status_code == 409
    summary = client.get("/api/review/backups").json()["pending_restore"]
    assert summary == first.json()["pending"]
    assert summary["name"] == snapshot.name
    assert "sha256" not in summary and "destination" not in summary
