"""Regression: "Ready" makes the card read-only, and integration pins it.

The card asks for four things, and only the first two existed:

1. ready is its own property (Not ready / Ready)           -- already shipped,
2. work is refused until the card is Ready                -- already shipped,
3. *"The card should be Read-only when it's set to Ready"* -- this file,
4. *"It should not be possible to set it to Not ready,
   when the card is integrated"*                          -- this file.

The lock is enforced in the routes, not only in the browser: a UI that merely
greys a field out is a suggestion, and Agent1 sync, the tree view and any
script all talk to the same HTTP endpoints. The rule is deliberately narrow --
a locked card may still be *re-sent verbatim* (both editors submit every field
on save, so an echo must not be refused) and it may still be **worked**, which
is what Ready exists to permit. Nothing may actually change.

Moving and deleting are refused for the same reason the description is: a card
that is being built or integrated must not change column or disappear under
the person working on it. Status travels with the column (``move_check``), so
both are covered by the move guard.

Idempotency matters for a different reason: these locks must never make the
*Agent1 integration* impossible. An issue update that reaches the card through
the sync (not through the routes) still applies, because the sync is the
integration itself, not an edit -- proven by
``test_agent1_sync_still_updates_a_ready_card``.

These tests drive the real Flask routes and read the board file back.
"""

import json
import sys
from pathlib import Path
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

from src.agent1 import create_app, kanban_sync as ks

from conftest import TEST_CSRF_HEADER, TEST_CSRF_TOKEN

CSRF = {"X-Requested-With": "XMLHttpRequest", **TEST_CSRF_HEADER}


class _NullProcessor:
    """Stand-in queue processor: these tests never drain the queue."""

    def __init__(self, app, poll_interval=5.0):
        self.app = app

    def run_forever(self):
        return None

    def stop(self):
        return None


class Board(NamedTuple):
    """The fixture handle: an app client plus the paths a test needs."""

    client: object
    ideas: str  # frame id of the "Ideas" column
    ongoing: str  # frame id of the "On-going" column
    id_map: Path  # redirected .card_id_map.json
    board_path: Path  # the board file, for reload assertions
    queue: Path  # redirected queue-kanban-to-agent1 directory


@pytest.fixture()
def board(tmp_path, monkeypatch):
    """Real app + two columns, with the queue and the id map redirected.

    The id map is redirected to ``tmp_path`` so a test can mark its own card
    "integrated" without touching the shared ``data/.card_id_map.json`` that a
    running Agent1 also reads.
    """
    monkeypatch.setenv("KANBAN_SYNC_ENABLED", "1")
    queue = tmp_path / "queue-kanban-to-agent1"
    monkeypatch.setattr(ks, "QUEUE_KANBAN_TO_AGENT1", queue)
    monkeypatch.setattr(ks, "QueueProcessor", _NullProcessor)
    id_map = tmp_path / ".card_id_map.json"
    monkeypatch.setattr(ks, "CARD_ID_MAP_PATH", id_map)

    working = tmp_path / "data"
    working.mkdir()
    catalog = working / "boards"
    catalog.mkdir()
    app = create_app(
        working_dir=str(working),
        catalog_dir=str(catalog),
        registry_path=str(tmp_path / "active.json"),
    )
    app.config["TESTING"] = True
    app.config["TEST_CSRF_TOKEN"] = TEST_CSRF_TOKEN
    from src.agent1.store import BoardStore

    board_path = working / "board-lock-test.json"
    holder = app.config["LIVE_STORE_HOLDER"]
    with holder["lock"]:
        if holder["store"] is None:
            holder["store"] = BoardStore(path=str(board_path))
            holder["path"] = str(board_path)
        holder["store"].set_sync_settings({"agent1": True})

    client = app.test_client()
    ideas = client.post("/api/frames", json={"title": "Ideas"}, headers=CSRF).get_json()["id"]
    ongoing = client.post(
        "/api/frames", json={"title": "On-going"}, headers=CSRF
    ).get_json()["id"]
    return Board(client, ideas, ongoing, id_map, board_path, queue)


def _new_card(board, frame, **extra):
    body = {"title": "Draft card", "text": "half written", "frame_id": frame}
    body.update(extra)
    resp = board.client.post("/api/cards", json=body, headers=CSRF)
    assert resp.status_code == 201, resp.get_json()
    return resp.get_json()


def _ready_card(board, frame=None):
    return _new_card(board, frame or board.ideas, ready=True)


def _mark_integrated(board, card_id, issue_id="iss-general-kanban_test"):
    """Write the shared map so the card reads as linked to an Agent1 issue."""
    board.id_map.write_text(
        json.dumps({card_id: issue_id, issue_id: card_id}), encoding="utf-8"
    )


def _get(board, card_id):
    return board.client.get(f"/api/cards/{card_id}").get_json()


# --- 3. Read-only while Ready -------------------------------------------------


def test_ready_card_refuses_a_description_edit(board):
    """The card is being built: the body must not change under the build."""
    card = _ready_card(board)

    resp = board.client.put(
        f"/api/cards/{card['id']}",
        json={"title": "Draft card", "text": "rewritten while ready"},
        headers=CSRF,
    )

    assert resp.status_code == 409
    assert "ready" in resp.get_json()["error"].lower()
    assert _get(board, card["id"])["text"] == "half written"


def test_ready_card_refuses_tags_system_and_status_edits(board):
    """Every content field is frozen, not just the description."""
    card = _ready_card(board)

    for payload in ({"tags": ["sudden"]}, {"system": "Billing"}, {"status": "done"}):
        resp = board.client.put(f"/api/cards/{card['id']}", json=payload, headers=CSRF)
        assert resp.status_code == 409, payload

    after = _get(board, card["id"])
    assert after["tags"] == []
    assert after["system"] == ""
    assert after["status"] == "open"


def test_ready_card_refuses_a_rename(board):
    """The title is the card's identity on the board, so it is frozen too."""
    card = _ready_card(board)

    resp = board.client.put(
        f"/api/cards/{card['id']}", json={"title": "Renamed while ready"}, headers=CSRF
    )

    assert resp.status_code == 409
    assert _get(board, card["id"])["title"] == "Draft card"


def test_ready_card_accepts_being_saved_unchanged(board):
    """Both editors submit every field on save: an echo is not an edit."""
    card = _ready_card(board)

    resp = board.client.put(
        f"/api/cards/{card['id']}",
        json={
            "title": card["title"],
            "text": card["text"],
            "tags": [],
            "system": "",
            "parent_id": "",
            "ready": True,
        },
        headers=CSRF,
    )

    assert resp.status_code == 200, resp.get_json()
    assert resp.get_json()["text"] == "half written"
    # An unchanged save must not push a pointless update through the bridge.
    assert resp.get_json()["updated_at"] == card["updated_at"]
    messages, _offset = ks.read_queue(board.queue)
    assert [m for m in messages if m.get("op") == "card_update"] == []


def test_ready_card_cannot_be_moved(board):
    """A card under integration must not change column underneath it."""
    card = _ready_card(board)

    resp = board.client.post(
        f"/api/cards/{card['id']}/move", json={"frame_id": board.ongoing}, headers=CSRF
    )

    assert resp.status_code == 409
    assert _get(board, card["id"])["frame_id"] == board.ideas


def test_ready_card_cannot_be_deleted(board):
    card = _ready_card(board)

    resp = board.client.delete(f"/api/cards/{card['id']}", headers=CSRF)

    assert resp.status_code == 409
    assert board.client.get(f"/api/cards/{card['id']}").status_code == 200


def test_unticking_ready_unlocks_the_card(board):
    """The lock is the flag, so clearing the flag restores editing."""
    card = _ready_card(board)

    assert board.client.post(
        f"/api/cards/{card['id']}/ready", json={"ready": False}, headers=CSRF
    ).status_code == 200

    resp = board.client.put(
        f"/api/cards/{card['id']}", json={"text": "edited after unlocking"}, headers=CSRF
    )
    assert resp.status_code == 200, resp.get_json()
    assert resp.get_json()["text"] == "edited after unlocking"


def test_ready_card_can_still_be_worked(board):
    """Ready exists to *permit* work, so the locks must never block it."""
    card = _ready_card(board)

    resp = board.client.post(f"/api/cards/{card['id']}/work", json={}, headers=CSRF)

    assert resp.status_code == 202, resp.get_json()


def test_an_unready_card_stays_fully_editable(board):
    """The lock must not leak onto drafts: they are meant to be written."""
    card = _new_card(board, board.ideas)

    resp = board.client.put(
        f"/api/cards/{card['id']}", json={"text": "still writing"}, headers=CSRF
    )

    assert resp.status_code == 200, resp.get_json()
    assert resp.get_json()["text"] == "still writing"


# --- 4. Integrated cards cannot be set to Not ready ---------------------------


def test_integrated_card_cannot_be_marked_not_ready(board):
    """Once integrated, the approval is no longer the user's to revoke."""
    card = _ready_card(board)
    _mark_integrated(board, card["id"])

    resp = board.client.post(
        f"/api/cards/{card['id']}/ready", json={"ready": False}, headers=CSRF
    )

    assert resp.status_code == 409
    assert "integrat" in resp.get_json()["error"].lower()
    assert _get(board, card["id"])["ready"] is True


def test_integrated_card_cannot_lose_ready_through_the_editor(board):
    """The same refusal on PUT: the editor sends ready with every field."""
    card = _ready_card(board)
    _mark_integrated(board, card["id"])

    resp = board.client.put(
        f"/api/cards/{card['id']}",
        json={"title": card["title"], "text": card["text"], "ready": False},
        headers=CSRF,
    )

    assert resp.status_code == 409
    assert _get(board, card["id"])["ready"] is True


def test_integrated_card_can_still_be_marked_ready(board):
    """The guard pins Ready *on*; it never blocks approving a linked card."""
    card = _new_card(board, board.ideas)
    _mark_integrated(board, card["id"])

    resp = board.client.post(
        f"/api/cards/{card['id']}/ready", json={"ready": True}, headers=CSRF
    )

    assert resp.status_code == 200, resp.get_json()
    assert resp.get_json()["ready"] is True


def test_an_unlinked_card_can_still_be_unticked(board):
    """The refusal is about integration, not Ready becoming permanent."""
    card = _ready_card(board)
    _mark_integrated(board, card["id"], issue_id="card-not-an-issue")

    resp = board.client.post(
        f"/api/cards/{card['id']}/ready", json={"ready": False}, headers=CSRF
    )

    assert resp.status_code == 200, resp.get_json()
    assert resp.get_json()["ready"] is False


def test_a_corrupt_id_map_does_not_lock_the_flag(board):
    """No readable map means "nothing is integrated", never a 500."""
    card = _ready_card(board)
    board.id_map.write_text("not json at all", encoding="utf-8")

    resp = board.client.post(
        f"/api/cards/{card['id']}/ready", json={"ready": False}, headers=CSRF
    )

    assert resp.status_code == 200, resp.get_json()


# --- The locks must not break the integration ---------------------------------


def test_agent1_sync_still_updates_a_ready_card(board):
    """The sync *is* the integration, so it edits a locked card legitimately.

    Enforcing the read-only rule in the store would break this path, and Agent1
    could never report progress on the cards it works on.
    """
    card = _ready_card(board)

    from src.agent1.store import BoardStore

    store = BoardStore(path=str(board.board_path))
    applied = ks._apply_issue_update(
        {
            "op": "issue_update",
            "source_id": "iss-general-kanban_test",
            "target_ref": card["id"],
            "payload": {
                "id": "iss-general-kanban_test",
                "title": "Draft card",
                "status": "in-progress",
                "evidence": "[work] making progress",
            },
        },
        store,
    )

    assert applied is True
    stored = BoardStore(path=str(board.board_path)).get_card(card["id"])
    assert stored is not None
    assert stored.status == "in-progress"
    assert stored.ready is True  # the sync never clears the approval


# --- Both editors must be able to reach the flag ------------------------------


@pytest.mark.parametrize("path", ["/", "/tree-view"])
def test_every_editor_can_tick_and_untick_ready(board, path):
    """Both views edit the same cards, so both need the Ready control.

    The tree view read ``#card-ready`` and the lock notice long before its
    template had either element, so a Ready card opened there was read-only
    with no way out: unticking is the only unlock. This pins the wiring
    (checkbox + notice + helper script) on both pages.
    """
    body = board.client.get(path).get_data(as_text=True)

    assert 'id="card-ready"' in body, f"{path} is missing the Ready checkbox"
    assert "card-lock-notice" in body, f"{path} is missing the lock notice"
    assert "cardlock.js" in body, f"{path} does not load the lock helper"


def test_the_ready_box_is_not_inside_the_locked_field_list():
    """Unticking Ready is the way out, so the helper must never disable it."""
    static = (
        Path(__file__).resolve().parents[1] / "src" / "agent1" / "static" / "cardlock.js"
    ).read_text(encoding="utf-8")
    locked_ids = static.split("]", 1)[0]
    assert '"card-ready"' not in locked_ids, (
        "card-ready must not appear in LOCKED_FIELD_IDS"
    )
