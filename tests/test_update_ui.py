# pylint: disable=protected-access,redefined-outer-name,unused-argument,unnecessary-lambda
"""Presence and wiring of the in-app Software Update UI.

Follows the project convention of asserting on the shipped template/JS/CSS so a
refactor that drops a required hook is caught. Behavior of the underlying
endpoints is covered by test_system_router / test_update_service.
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_update_markup_present():
    html = (ROOT / "templates/index.html").read_text(encoding="utf-8")

    # Passive indicators.
    assert 'id="update-pill"' in html
    assert 'id="nav-update-dot"' in html
    assert 'id="nav-software-update"' in html
    assert 'onclick="FolioUpdates.open()"' in html

    # The sheet and its state regions.
    assert 'id="update-sheet"' in html
    assert 'role="dialog"' in html.split('id="update-sheet"')[1][:120]
    assert 'aria-modal="true"' in html.split('id="update-sheet"')[1][:160]
    for marker in (
        'id="update-sheet-title"', 'id="update-sub"', 'id="update-progress"',
        'id="update-notes"', 'id="update-trust"', 'id="update-primary"',
        'id="update-secondary"', 'id="update-skip"', 'id="update-restore"',
        'id="update-pref-auto"', 'id="update-pref-notify"',
        'id="update-rollback"', 'id="update-rollback-restore-data"',
        'id="update-rollback-restore-settings"', 'id="update-rollback-settings-note"',
        'reactivate an old Anthropic API key',
    ):
        assert marker in html, marker

    # Script include.
    assert "/static/js/updates.js" in html


def test_updates_js_exposes_api_and_states():
    js = (ROOT / "static/js/updates.js").read_text(encoding="utf-8")

    assert "window.FolioUpdates" in js
    # The sheet is a modal: it takes containment from the shared seam instead
    # of trapping Tab while leaving the dashboard behind it reachable.
    assert "window.FolioModalSurface.open(el.updateSheet" in js
    assert "fallbackFocus" in js
    for fn in ("function open(", "function openAndCheck(", "function close("):
        assert fn in js, fn

    # Talks only to the system API.
    assert "/api/system/version" in js
    assert "/api/system/update/check" in js
    assert "/api/system/update/status" in js
    assert "/api/system/update/settings" in js
    assert "/api/system/update/skip" in js

    # Error taxonomy in the UI: reason-specific titles (TLS/rate-limit/etc.),
    # and a local API failure must NOT be mislabeled as network "offline".
    assert "ERROR_TITLES" in js
    assert "Couldn't securely check for updates" in js
    assert "GitHub rate limit reached" in js
    assert 'state.reason = "local"' in js
    assert "update_failed" in js  # macOS swap-failure toast

    # Every lifecycle state has a render branch.
    for status in (
        '"checking"', '"up_to_date"', '"available"', '"downloading"',
        '"verifying"', '"backing_up"', '"installing"', '"ready"', '"offline"', '"error"',
    ):
        assert status in js, status

    # Notes are escaped before any limited formatting is applied (XSS guard) —
    # quotes too, since the link rule inserts the captured URL into href="$2".
    assert 'replace(/&/g, "&amp;")' in js
    assert 'replace(/"/g, "&quot;")' in js
    # Accessibility: focus trap + Escape handling, both delegated to the shared
    # modal seam (asserted on the open() call above) so the sheet also gets the
    # inert background its own trap never had.
    assert "onEscape" in js
    assert "close(); return true;" in js
    # Post-update confirmation.
    assert "showUpdatedToast" in js
    assert "just_updated" in js
    # Rollback flow.
    assert "openRollbackConfirm" in js
    assert "/api/system/rollback" in js
    assert "rollback=1" in js
    # Rollback safety: checkbox resets on each open, Restore button gated on
    # the live can_rollback signal (not just settings metadata) and disabled
    # while an update is actively in progress.
    assert "updateRollbackRestoreData.checked = false" in js
    assert "rollbackInfo.can_rollback" in js
    assert "WORKING[state.status]" in js
    # Dismissing the sheet (X/Escape/backdrop) must clear rollbackMode, or the
    # next open() incorrectly jumps straight back into rollback-confirm.
    close_start = js.index("function close() {")
    close_body = js[close_start:close_start + 700]
    assert "rollbackMode = false" in close_body


def test_update_styles_present():
    css = (ROOT / "static/css/style.css").read_text(encoding="utf-8")
    for selector in (
        ".fs-update-pill", ".fs-update-panel", ".fs-update-notes",
        ".fs-update-trust", ".fs-update-btn--primary", ".fs-switch",
        ".fs-update-toast", "prefers-reduced-motion",
    ):
        assert selector in css, selector
