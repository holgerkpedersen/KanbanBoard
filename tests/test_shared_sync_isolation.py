"""Guard: no test may reach the real cross-repo sync files.

``kanban_sync`` derives ``DATA_DIR`` from a *relative* path (``"data"``)
resolved against the cwd at import time, and ``CARD_ID_MAP_PATH`` /
``QUEUE_*`` hang off it.  Those files are shared with Agent1, so a test that
touches them without patching writes production state.

The damage was real: ``data/.card_id_map.json`` held 756 entries, 618 of them
junk whose keys embedded a pytest temp root, e.g.::

    iss-best-effort-except-C__Users_Holger_AppData_Local_Temp_pytest_of_... => <real card id>

``linked_card_ids()`` treats any key whose value starts with ``iss-`` as a
card id, so those junk keys reported unrelated cards as integrated.

``tests/conftest.py`` now redirects these paths for the whole session.  This
module proves the redirect is actually in force — it deliberately does NOT
patch anything itself, so it observes whatever the session default is.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.agent1 import kanban_sync as ks

REPO_ROOT = Path(__file__).resolve().parents[1]
LIVE_DATA = (REPO_ROOT / "data").resolve()


def _is_inside_live_data(path: Path) -> bool:
    try:
        path.resolve().relative_to(LIVE_DATA)
    except ValueError:
        return False
    return True


def test_card_id_map_is_not_the_shared_live_file():
    """The single most damaging path: the map Agent1 shares."""
    assert not _is_inside_live_data(ks.CARD_ID_MAP_PATH), (
        f"tests would write the live shared id map: {ks.CARD_ID_MAP_PATH}"
    )


def test_sync_data_dir_is_redirected():
    assert not _is_inside_live_data(ks.DATA_DIR), (
        f"tests would write the live shared data dir: {ks.DATA_DIR}"
    )


def test_both_queues_are_redirected():
    """A queue write would be picked up by the running app's reader thread."""
    for queue in (ks.QUEUE_AGENT1_TO_KANBAN, ks.QUEUE_KANBAN_TO_AGENT1):
        assert not _is_inside_live_data(queue), (
            f"tests would write a live sync queue: {queue}"
        )
