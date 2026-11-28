"""Tests for the reserved (undeletable) frame and the card-rescue delete mode.

Background: deleting a frame used to cascade-delete every card in it with no
way back. The board therefore carries one *reserved* frame that can never be
deleted, and ``DELETE /api/frames/<id>`` accepts ``?move_to=<frame>`` so the
cards of a deleted column are moved into it instead of being destroyed.

These tests pin both guarantees at the store level and through the real HTTP
routes, because the UI relies on the server enforcing them.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

from src.agent1.models import Card, Frame
from src.agent1.store import BoardStore


# ---- helpers ---------------------------------------------------------------
def _board(tmp_path) -> BoardStore:
    return BoardStore(path=str(tmp_path / "board.json"))


def _reserved_board(tmp_path) -> BoardStore:
    """A board with one reserved frame ``keep`` and one normal frame ``drop``."""
    s = _board(tmp_path)
    s.add_frame(Frame(id="keep", title="Keep", card_ids=[], is_reserved=True))
    s.add_frame(Frame(id="drop", title="Drop", card_ids=[]))
    s.add_card(Card(id="k1", title="old", text="", frame_id="keep"), "keep")
    s.add_card(Card(id="d1", title="one", text="", frame_id="drop"), "drop")
    s.add_card(Card(id="d2", title="two", text="", frame_id="drop"), "drop")
    return s


# ---- store: reserve semantics ---------------------------------------------
def test_is_reserved_defaults_false_and_round_trips(tmp_path):
    s = _board(tmp_path)
    s.add_frame(Frame(id="f1", title="Plain", card_ids=[]))
    assert s.get_frame("f1").is_reserved is False

    s.add_frame(Frame(id="f2", title="Park", card_ids=[], is_reserved=True))
    assert s.get_frame("f2").is_reserved is True

    # The flag must survive a restart, else the reserved frame becomes
    # deletable again after every reload.
    reopened = BoardStore(path=str(tmp_path / "board.json"))
    assert reopened.get_frame("f2").is_reserved is True
    assert reopened.get_frame("f1").is_reserved is False


def test_get_reserved_frame_returns_the_reserved_one(tmp_path):
    s = _reserved_board(tmp_path)
    assert s.get_reserved_frame().id == "keep"

    plain = _board(tmp_path / "plain")
    plain.add_frame(Frame(id="f1", title="Plain", card_ids=[]))
    assert plain.get_reserved_frame() is None


def test_only_one_frame_is_reserved_per_board(tmp_path):
    """Reserving a frame releases any previously reserved frame."""
    s = _reserved_board(tmp_path)
    s.update_frame(Frame(id="drop", title="Drop", card_ids=[], is_reserved=True))

    assert s.get_frame("drop").is_reserved is True
    assert s.get_frame("keep").is_reserved is False
    reserved = [f.id for f in s.get_all_frames() if f.is_reserved]
    assert reserved == ["drop"]

    # add_frame must uphold the same invariant.
    s.add_frame(Frame(id="third", title="Third", card_ids=[], is_reserved=True))
    assert [f.id for f in s.get_all_frames() if f.is_reserved] == ["third"]


# ---- store: delete semantics ----------------------------------------------
def test_reserved_frame_cannot_be_deleted_and_cards_survive(tmp_path):
    s = _reserved_board(tmp_path)

    assert s.delete_frame("keep") is False
    assert s.delete_frame("keep", dest_frame_id="drop") is False

    assert s.get_frame("keep") is not None
    assert sorted(c.id for c in s.get_cards_in_frame("keep")) == ["k1"]
    assert s.get_card("k1") is not None


def test_delete_frame_with_destination_moves_cards_instead_of_deleting(
    tmp_path,
):
    s = _reserved_board(tmp_path)

    assert s.delete_frame("drop", dest_frame_id="keep") is True

    assert s.get_frame("drop") is None
    assert s.get_card("d1") is not None
    assert s.get_card("d2") is not None
    # Cards are re-homed and the destination's card_ids is reconciled.
    assert s.get_card("d1").frame_id == "keep"
    assert sorted(c.id for c in s.get_cards_in_frame("keep")) == [
        "d1",
        "d2",
        "k1",
    ]

    # The rescue must be persisted, not just in memory.
    reopened = BoardStore(path=str(tmp_path / "board.json"))
    assert reopened.get_frame("drop") is None
    assert sorted(c.id for c in reopened.get_cards_in_frame("keep")) == [
        "d1",
        "d2",
        "k1",
    ]


def test_delete_frame_with_unknown_or_self_destination_is_refused(tmp_path):
    s = _reserved_board(tmp_path)

    assert s.delete_frame("drop", dest_frame_id="nope") is False
    assert s.delete_frame("drop", dest_frame_id="drop") is False

    # Refusal must not mutate anything.
    assert s.get_frame("drop") is not None
    assert sorted(c.id for c in s.get_cards_in_frame("drop")) == ["d1", "d2"]


def test_delete_missing_frame_returns_false(tmp_path):
    s = _reserved_board(tmp_path)
    assert s.delete_frame("ghost") is False


# ---- HTTP routes -----------------------------------------------------------
CSRF = "test-csrf-token"
CSRF_HEADERS = {"X-CSRF-Token": CSRF}


@pytest.fixture()
def client(tmp_path):
    """Flask test client bound to a real temp-file store.

    ``create_app()`` allocates an ephemeral working dir, so nothing here can
    reach the user's live board.  The seeded store is injected through the
    app's own ``LIVE_STORE_HOLDER`` — the same object the per-request hook
    binds onto ``g`` — so the routes under test run their real code path.
    """
    from src.agent1.app import create_app

    app = create_app()
    app.config["TESTING"] = True
    app.config["TEST_CSRF_TOKEN"] = CSRF
    store = _reserved_board(tmp_path)
    app.config["LIVE_STORE_HOLDER"]["store"] = store

    with app.test_client() as c:
        c.store = store  # type: ignore[attr-defined]
        yield c


def test_board_payload_exposes_is_reserved(client):
    resp = client.get("/api/frames/board")
    assert resp.status_code == 200
    by_title = {f["title"]: f for f in resp.get_json()}
    assert by_title["Keep"]["is_reserved"] is True
    assert by_title["Drop"]["is_reserved"] is False


def test_delete_reserved_frame_is_refused_with_409(client):
    resp = client.delete("/api/frames/keep", headers=CSRF_HEADERS)
    assert resp.status_code == 409
    assert "reserved" in resp.get_json()["error"]
    assert client.store.get_frame("keep") is not None
    assert client.store.get_card("k1") is not None


def test_delete_frame_move_to_keeps_cards(client):
    resp = client.delete("/api/frames/drop?move_to=keep", headers=CSRF_HEADERS)
    assert resp.status_code == 204

    assert client.store.get_frame("drop") is None
    assert sorted(c.id for c in client.store.get_cards_in_frame("keep")) == [
        "d1",
        "d2",
        "k1",
    ]


def test_delete_frame_without_move_to_moves_cards_to_the_default_frame(client):
    """A plain delete must not destroy cards.

    The default (reserved) frame is where a deleted column's cards go when the
    caller names no destination, so forgetting ``?move_to=`` loses nothing.
    """
    resp = client.delete("/api/frames/drop", headers=CSRF_HEADERS)
    assert resp.status_code == 204

    assert client.store.get_frame("drop") is None
    assert client.store.get_card("d1") is not None
    assert client.store.get_card("d2") is not None
    assert client.store.get_card("d1").frame_id == "keep"
    assert sorted(c.id for c in client.store.get_cards_in_frame("keep")) == [
        "d1",
        "d2",
        "k1",
    ]


def test_delete_frame_with_invalid_move_to_is_rejected(client):
    for bad in ("ghost", "drop"):
        resp = client.delete(
            f"/api/frames/drop?move_to={bad}", headers=CSRF_HEADERS
        )
        assert resp.status_code == 400, bad
    assert client.store.get_frame("drop") is not None
    assert sorted(c.id for c in client.store.get_cards_in_frame("drop")) == [
        "d1",
        "d2",
    ]


def test_put_can_reserve_a_frame(client):
    resp = client.put(
        "/api/frames/drop", json={"is_reserved": True}, headers=CSRF_HEADERS
    )
    assert resp.status_code == 200
    assert resp.get_json()["is_reserved"] is True
    assert client.store.get_frame("keep").is_reserved is False


def test_put_cannot_unreserve_the_last_reserved_frame(client):
    """The board must always keep one undeletable column."""
    resp = client.put(
        "/api/frames/keep", json={"is_reserved": False}, headers=CSRF_HEADERS
    )
    assert resp.status_code == 409
    assert client.store.get_frame("keep").is_reserved is True


def test_put_rejects_non_boolean_is_reserved(client):
    resp = client.put(
        "/api/frames/drop", json={"is_reserved": "yes"}, headers=CSRF_HEADERS
    )
    assert resp.status_code == 400


# ---- the board always keeps a default frame -------------------------------
def test_first_created_frame_becomes_the_default_frame():
    """A fresh board's first column is the undeletable default frame.

    Regression: a board created through the UI has no reserved frame, so
    deleting a column passed no ``move_to`` and the store cascade-deleted
    every card in it.
    """
    from conftest import TEST_CSRF_HEADER, TEST_CSRF_TOKEN
    from src.agent1 import create_app

    app = create_app()
    app.config["TESTING"] = True
    app.config["TEST_CSRF_TOKEN"] = TEST_CSRF_TOKEN
    c = app.test_client()
    csrf = {"X-Requested-With": "XMLHttpRequest", **TEST_CSRF_HEADER}

    first = c.post("/api/frames", json={"title": "New"}, headers=csrf).get_json()
    second = c.post("/api/frames", json={"title": "Done"}, headers=csrf).get_json()

    assert first["is_reserved"] is True
    assert second["is_reserved"] is False

    # The default frame cannot be deleted, so a fallback frame always exists.
    assert c.delete(f"/api/frames/{first['id']}", headers=csrf).status_code == 409


def test_deleting_a_frame_on_a_default_less_board_rescues_its_cards(tmp_path):
    """Deleting a frame must never destroy its cards, even on a legacy board.

    A board file written before the default frame existed has frames but none
    reserved. The delete promotes the first remaining frame instead of
    cascading into it -- and loading the board alone writes nothing.
    """
    seed = {
        "frames": [
            {"id": "f1", "title": "New", "card_ids": ["c1"]},
            {"id": "f2", "title": "Scratch", "card_ids": ["c2"]},
        ],
        "cards": [
            {"id": "c1", "title": "keep", "frame_id": "f1"},
            {"id": "c2", "title": "rescue", "frame_id": "f2"},
        ],
        "sync": {},
    }
    import json

    path = tmp_path / "board.json"
    path.write_text(json.dumps(seed), encoding="utf-8")
    before = path.stat().st_mtime_ns

    store = BoardStore(path=str(path))
    # Opening a board must not rewrite it.
    assert path.stat().st_mtime_ns == before
    assert store.get_reserved_frame() is None

    assert store.delete_frame("f2") is True
    assert store.get_card("c2") is not None
    assert store.get_card("c2").frame_id == "f1"
    # The promotion is persisted together with the delete.
    assert BoardStore(path=str(path)).get_frame("f1").is_reserved is True


def test_store_refuses_to_delete_the_default_frame(tmp_path):
    s = _reserved_board(tmp_path)
    assert s.delete_frame("keep") is False
    assert s.get_frame("keep") is not None
    assert s.get_card("k1") is not None
