"""Regression: the card "Ready" flag gates ``POST /api/cards/<id>/work``.

The reported problem: Agent1 started working on cards the user was still
writing. ``status`` cannot express "I have not finished writing this yet" —
a draft can sit in "Planned" — so readiness is its own flag on the card:

* a new card is **not** ready (nothing is worked on by surprise),
* ``POST /api/cards/<id>/ready`` toggles it in one click, without rewriting
  the description,
* ``POST /api/cards/<id>/work`` refuses an unready card with a message that
  says what to do, and queues nothing.

These tests drive the real Flask routes and read the real queue file back
through ``kanban_sync.read_queue``.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

from src.agent1 import create_app, kanban_sync as ks

from conftest import TEST_CSRF_HEADER, TEST_CSRF_TOKEN

CSRF = {"X-Requested-With": "XMLHttpRequest", **TEST_CSRF_HEADER}


class _NullProcessor:
    """Stand-in queue processor: the tests read the queue file themselves."""

    def __init__(self, app, poll_interval=5.0):
        self.app = app

    def run_forever(self):
        return None

    def stop(self):
        return None


def _make_app(tmp_path, monkeypatch):
    """Real app, board opted in to agent1 sync, queue redirected to tmp_path."""
    monkeypatch.setenv("KANBAN_SYNC_ENABLED", "1")
    queue = tmp_path / "queue-kanban-to-agent1"
    monkeypatch.setattr(ks, "QUEUE_KANBAN_TO_AGENT1", queue)
    monkeypatch.setattr(ks, "QueueProcessor", _NullProcessor)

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

    board_path = working / "board-ready-test.json"
    holder = app.config["LIVE_STORE_HOLDER"]
    with holder["lock"]:
        if holder["store"] is None:
            holder["store"] = BoardStore(path=str(board_path))
            holder["path"] = str(board_path)
        holder["store"].set_sync_settings({"agent1": True})
    return app.test_client(), queue, str(board_path)


@pytest.fixture()
def board(tmp_path, monkeypatch):
    client, queue, board_path = _make_app(tmp_path, monkeypatch)
    frame = client.post(
        "/api/frames", json={"title": "Ideas"}, headers=CSRF
    ).get_json()["id"]
    return client, queue, frame, board_path


def _work_messages(queue):
    messages, _offset = ks.read_queue(queue)
    return [m for m in messages if m.get("op") == "card_work"]


def _new_card(client, frame, **extra):
    body = {"title": "Draft card", "text": "half written", "frame_id": frame}
    body.update(extra)
    resp = client.post("/api/cards", json=body, headers=CSRF)
    assert resp.status_code == 201, resp.get_json()
    return resp.get_json()


def test_new_card_is_not_ready(board):
    """A freshly created card must not be approved by default."""
    client, _queue, frame, _path = board
    card = _new_card(client, frame)
    assert card["ready"] is False


def test_work_refuses_an_unready_card_and_queues_nothing(board):
    """The reported failure: no go-ahead means no work and a useful message."""
    client, queue, frame, _path = board
    card = _new_card(client, frame)

    resp = client.post(f"/api/cards/{card['id']}/work", json={}, headers=CSRF)

    assert resp.status_code == 409
    assert "ready" in resp.get_json()["error"].lower()
    assert _work_messages(queue) == []


def test_ready_endpoint_turns_a_card_workable(board):
    """One click on Ready is enough for the Work button to accept the card."""
    client, queue, frame, _path = board
    card = _new_card(client, frame)

    resp = client.post(
        f"/api/cards/{card['id']}/ready", json={"ready": True}, headers=CSRF
    )
    assert resp.status_code == 200, resp.get_json()
    assert resp.get_json()["ready"] is True

    work = client.post(f"/api/cards/{card['id']}/work", json={}, headers=CSRF)
    assert work.status_code == 202, work.get_json()
    msgs = _work_messages(queue)
    assert len(msgs) == 1
    assert msgs[0]["source_id"] == card["id"]
    assert msgs[0]["payload"]["ready"] is True


def test_ready_endpoint_unticks_the_flag_again(board):
    """Unticking parks a card again: the next work attempt is refused."""
    client, queue, frame, _path = board
    card = _new_card(client, frame, ready=True)
    assert client.post(
        f"/api/cards/{card['id']}/ready", json={"ready": False}, headers=CSRF
    ).status_code == 200

    work = client.post(f"/api/cards/{card['id']}/work", json={}, headers=CSRF)

    assert work.status_code == 409
    assert _work_messages(queue) == []


def test_ready_flag_survives_a_board_reload(board):
    """Ready lives on the card, so it must survive the JSON round-trip."""
    client, _queue, frame, board_path = board
    card = _new_card(client, frame, ready=True)

    from src.agent1.store import BoardStore

    reloaded = BoardStore(path=board_path)
    stored = reloaded.get_card(card["id"])

    assert stored is not None
    assert stored.ready is True


def test_ready_accepts_only_json_booleans(board):
    """A truthy string would silently mean *true*, so it is a 400."""
    client, _queue, frame, _path = board
    card = _new_card(client, frame)

    resp = client.post(
        f"/api/cards/{card['id']}/ready", json={"ready": "false"}, headers=CSRF
    )

    assert resp.status_code == 400
    # A rejected write must not change the stored flag either.
    after = client.get(f"/api/cards/{card['id']}").get_json()
    assert after["ready"] is False


def test_ready_unknown_card_is_404(board):
    client, _queue, _frame, _path = board
    resp = client.post(
        "/api/cards/does-not-exist/ready", json={"ready": True}, headers=CSRF
    )
    assert resp.status_code == 404


def test_update_can_set_ready_alongside_other_fields(board):
    """The editor sends every field at once; ready rides along with them."""
    client, _queue, frame, _path = board
    card = _new_card(client, frame)

    resp = client.put(
        f"/api/cards/{card['id']}",
        json={"title": "Finished draft", "ready": True},
        headers=CSRF,
    )

    assert resp.status_code == 200, resp.get_json()
    body = resp.get_json()
    assert body["title"] == "Finished draft"
    assert body["ready"] is True
