"""Shared test support for the Kanban board service tests.

The app enforces a double-submit CSRF token on every ``/api/*`` write
(POST / PUT / DELETE).  In production the token is generated per request
and handed to the browser through the ``<meta name="csrf-token">`` tag;
under ``TESTING`` the app uses a fixed token (see ``create_app``) so a
test client can send a matching ``X-CSRF-Token`` header.

The real guard still runs: requests that omit the header are rejected
with 403, so security assertions keep their meaning.

Usage in tests::

    CSRF = {"X-Requested-With": "XMLHttpRequest", **TEST_CSRF_HEADER}
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


@pytest.fixture(scope="session", autouse=True)
def _sync_switch_isolation():
    """Keep the real repo ``.env`` out of every test's sync-gate decisions.

    ``kanban_sync.sync_enabled()`` resolves the master switch as: process env
    first, then the repo-root ``.env``. The repo now ships a working
    ``.env`` with ``KANBAN_SYNC_ENABLED=1`` (that file is what opens gate 1 of
    the Work button on a real machine), so a test that only clears
    ``os.environ`` no longer means "sync off" — it inherits the developer's
    settings and silently starts queue threads.

    Exporting an explicit value makes the resolver ignore the file entirely,
    which restores the pre-``.env`` baseline: tests get "off by default" and
    any test that wants sync on sets the variable itself (see
    ``test_app_sync_env_file.py``, which also redirects ``_ENV_FILE``).
    """
    saved = os.environ.get("KANBAN_SYNC_ENABLED")
    os.environ["KANBAN_SYNC_ENABLED"] = "0"
    yield
    if saved is None:
        os.environ.pop("KANBAN_SYNC_ENABLED", None)
    else:
        os.environ["KANBAN_SYNC_ENABLED"] = saved


TEST_CSRF_TOKEN = "test-csrf-token"

# Header dict to merge into every mutating test request.
TEST_CSRF_HEADER = {"X-CSRF-Token": TEST_CSRF_TOKEN}


def _harden_pytest_temp_cleanup() -> None:
    """Neutralize a wedge in pytest's atexit temp-dir cleanup on Windows.

    ``_pytest.pathlib.make_numbered_dir_with_cleanup`` registers
    ``cleanup_numbered_dir`` via ``atexit``; it ends with an unguarded
    ``cleanup_dead_symlinks(root)`` sweep whose
    ``left_dir.resolve().exists()`` RE-RAISES ``[WinError 5]`` for an entry
    that is enumerable but not stat-able (observed 2026-11-12: a wedged
    ``pytest-current`` symlink in the machine-global
    ``%TEMP%\\pytest-of-<user>`` root, delete-pending after a crashed or
    privileged run).  Python 3.12 then prints "Exception ignored in atexit
    callback" on EVERY tmp-using run — stderr noise that run wrappers read
    as a failure.  Wrapping the sweep so an unstatable entry is skipped (a
    delete-pending name clears when the OS releases it) removes the noise
    deterministically.  Idempotent and defensive: a no-op if pytest ever
    renames the function.
    """
    import _pytest.pathlib as _pl

    orig = getattr(_pl, "cleanup_dead_symlinks", None)
    if orig is None or getattr(orig, "_temp_cleanup_hardened", False):
        return

    def _safe_cleanup_dead_symlinks(root: object) -> None:
        try:
            orig(root)
        except OSError:
            pass  # wedged entry: leave it for the OS, never raise at exit

    _safe_cleanup_dead_symlinks._temp_cleanup_hardened = True  # type: ignore[attr-defined]
    _pl.cleanup_dead_symlinks = _safe_cleanup_dead_symlinks  # type: ignore[assignment]


_harden_pytest_temp_cleanup()


@pytest.fixture(scope="session", autouse=True)
def _no_test_writes_the_shared_sync_files(tmp_path_factory):
    """Redirect ``kanban_sync``'s shared cross-repo paths into a temp dir.

    ``kanban_sync.DATA_DIR`` is ``Path(os.environ.get("KANBAN_WORKING_DIR",
    "data"))`` — a *relative* path resolved against the cwd at import time, and
    ``CARD_ID_MAP_PATH`` derives from it.  A test that touches the id map or a
    queue without patching these writes the REAL files Agent1 shares.  That is
    not hypothetical: the live ``data/.card_id_map.json`` was found holding 756
    entries, 618 of them junk whose keys embedded the writer's pytest temp root
    (``iss-best-effort-except-C__Users_..._pytest_of_...``), and those junk keys
    made ``linked_card_ids()`` report unrelated cards as integrated.

    Per-test fixtures still point ``DATA_DIR`` at ``tmp_path``; this session
    default only guarantees that a test which *forgets* cannot reach the real
    files.  File NAMES are preserved (``.card_id_map.json``) because tests
    assert on them, and the originals are restored at session end.
    """
    import src.agent1.kanban_sync as ks

    root = tmp_path_factory.mktemp("shared_sync")
    names = (
        "DATA_DIR",
        "QUEUE_AGENT1_TO_KANBAN",
        "QUEUE_KANBAN_TO_AGENT1",
        "CARD_ID_MAP_PATH",
    )
    saved = {name: getattr(ks, name, None) for name in names}

    ks.DATA_DIR = root
    ks.QUEUE_AGENT1_TO_KANBAN = root / "queue-agent1-to-kanban"
    ks.QUEUE_KANBAN_TO_AGENT1 = root / "queue-kanban-to-agent1"
    ks.CARD_ID_MAP_PATH = root / ".card_id_map.json"
    try:
        yield root
    finally:
        for name, value in saved.items():
            if value is not None:
                setattr(ks, name, value)
