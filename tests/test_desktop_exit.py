# pylint: disable=protected-access,redefined-outer-name,unused-argument,unnecessary-lambda
"""Guards for the desktop shell's process-exit path.

The frozen app must terminate via os._exit (bypassing interpreter finalization),
not via a normal return/SystemExit. Finalization flushes stdout/stderr while
uvicorn's server thread and the cache-warmup / update-scheduler daemon threads
may hold the buffer lock, which aborts the process with a fatal
`_enter_buffered_busy` error — the macOS "quit unexpectedly" crash dialog that
appeared on every quit. The close tests simulate pywebview events and capture
deferred work so readiness and cancellation races are deterministic.
"""
import ast
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.services import launch_health, update_installer
from desktop import main as desktop_main

SRC = Path(__file__).resolve().parents[1] / "desktop" / "main.py"


def _source():
    return SRC.read_text(encoding="utf-8")


def test_hard_exit_uses_os_exit():
    src = _source()
    assert "def _hard_exit(" in src
    # _hard_exit must call os._exit (not sys.exit / return), or finalization runs.
    hard = src[src.index("def _hard_exit("):]
    hard = hard[: hard.index("\n\n\n") if "\n\n\n" in hard else len(hard)]
    assert "os._exit(" in hard


def test_entrypoint_exits_hard_not_via_systemexit():
    src = _source()
    # The module entrypoint must funnel through _hard_exit, never raise
    # SystemExit (which would run the crashing finalization path).
    assert "_hard_exit(_run())" in src
    assert "raise SystemExit" not in src


def test_entrypoint_catches_escaping_exceptions():
    """An exception escaping main() must still leave via _hard_exit, not unwind
    through interpreter finalization (which re-triggers the crash)."""
    src = _source()
    run_fn = src[src.index("def _run("):]
    run_fn = run_fn[: run_fn.index("\nif __name__")]
    assert "return main()" in run_fn
    # Catches BaseException (covers RuntimeError from webview.start(), OSError
    # from sockets, thread-start failures, etc.) so nothing reaches finalization.
    assert "except BaseException" in run_fn


def test_quit_hook_flushes_before_exit():
    """The install/rollback quit hook must go through _hard_exit, not a raw exit."""
    src = _source()
    quit_fn = src[src.index("def _quit_app("):]
    quit_fn = quit_fn[: quit_fn.index("\n\n")]
    assert "_hard_exit(0)" in quit_fn


def test_no_bare_return_from_windowed_path_reaches_finalization():
    """main() must not fall off the end (implicit None -> finalization); every
    reachable path returns an int that __main__ hands to _hard_exit."""
    tree = ast.parse(_source())
    main_fn = next(
        node for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "main"
    )
    # Every return in main() returns a value (never a bare `return`).
    for node in ast.walk(main_fn):
        if isinstance(node, ast.Return):
            assert node.value is not None, "bare return in main() leaks to finalization"


def test_smoke_path_isolates_database_and_skips_restore():
    """Local frozen smoke checks must not mutate the user's live data directory."""
    src = _source()
    main_fn = src[src.index("def main("):src.index("\n\ndef _safe_download_name")]
    assert "_configure_smoke_environment()" in main_fn
    assert "if not smoke:" in main_fn
    assert "backup_service.apply_pending_restore()" in main_fn


class _WindowEvent(threading.Event):
    handler = None

    def __iadd__(self, handler):
        self.handler = handler
        return self

    def fire(self):
        self.set()
        return self.handler() if self.handler else None


def _window(monkeypatch, platform="win32"):
    events = SimpleNamespace(loaded=_WindowEvent(), closing=_WindowEvent(), closed=_WindowEvent())
    window = SimpleNamespace(events=events, destroy=Mock(), tasks=[], exits=[])

    def thread(*, target, daemon):
        assert daemon
        return SimpleNamespace(start=lambda: window.tasks.append(target))

    webview = SimpleNamespace(create_window=lambda *args, **kwargs: window, start=lambda: None)
    monkeypatch.setitem(sys.modules, "webview", webview)
    monkeypatch.setattr(desktop_main, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(desktop_main, "_hard_exit", window.exits.append)
    monkeypatch.setattr(desktop_main, "threading", SimpleNamespace(
        Thread=thread, Lock=threading.Lock, Event=threading.Event,
    ))
    monkeypatch.setattr(launch_health, "should_offer_rollback", lambda: False)
    monkeypatch.setattr(launch_health, "mark_launch_healthy", lambda: None)
    monkeypatch.setattr(update_installer, "register_exit_hook",
                        lambda hook: setattr(window, "quit", hook))
    assert desktop_main._launch_window("http://127.0.0.1:8000") == 0
    assert not window.tasks
    return window


def test_early_windows_close_and_installer_quit_share_one_deferred_destroy(monkeypatch):
    window = _window(monkeypatch)
    assert window.events.closing.fire() is False
    assert window.events.closing.fire() is False
    window.quit()
    window.destroy.assert_not_called()
    window.events.loaded.fire()

    def destroy():
        window.quit()
        assert window.events.closing.fire() is True
        window.events.closed.fire()

    window.destroy.side_effect = destroy
    window.tasks[0]()
    window.destroy.assert_called_once_with()
    assert len(window.tasks) == 1 and not window.exits


@pytest.mark.parametrize("already_closed", [True, False])
def test_early_close_worker_retires_if_native_close_wins(monkeypatch, already_closed):
    window = _window(monkeypatch)
    window.quit()
    if already_closed:
        window.events.closed.fire()
    else:
        window.events.loaded.fire()
        assert window.events.closing.fire() is True
    window.tasks[0]()
    window.destroy.assert_not_called()
    assert not window.exits


def test_windows_navigation_does_not_defer_normal_close(monkeypatch):
    window = _window(monkeypatch)
    window.events.loaded.fire()
    window.events.loaded.clear()
    assert window.events.closing.fire() is True
    assert not window.tasks


def test_windows_early_close_timeout_reports_failure(monkeypatch):
    window = _window(monkeypatch)
    assert window.events.closing.fire() is False
    wait = Mock(return_value=False)
    monkeypatch.setattr(threading.Event, "wait", wait)
    window.tasks[0]()
    wait.assert_called_once_with(15)
    window.destroy.assert_not_called()
    assert window.exits == [1]


def test_windows_destroy_failure_is_not_a_successful_exit(monkeypatch):
    window = _window(monkeypatch)
    window.events.loaded.fire()
    window.destroy.side_effect = RuntimeError("destroy failed")
    window.quit()
    window.tasks[0]()
    assert window.exits == [1]


def test_non_windows_exit_hook_uses_direct_destroy(monkeypatch):
    window = _window(monkeypatch, "darwin")
    assert window.events.closing.handler is None
    window.quit()
    window.destroy.assert_called_once_with()
    assert not window.tasks
