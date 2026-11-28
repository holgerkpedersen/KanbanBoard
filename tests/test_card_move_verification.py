"""A card move must verify itself and sanity-check that the card belongs there.

``POST /api/cards/<id>/move`` used to move the card and change nothing else:
``status`` stayed whatever it was, so a card dragged to "Finished" kept saying
``open`` (19 of them did). Nothing read the board back either — the route
trusted its own inputs.

The move now answers two questions before it reports success:

1. **Did it apply?**  ``move_card`` reads the card back from the store and
   compares ``frame_id`` with the requested destination; a mismatch is a 409,
   not a silent success.
2. **Does the card belong there?**  ``move_check.plan_move`` compares the
   card's own ``status`` with the status the destination *column* implies
   (``Finished`` -> ``done``) and returns a coach verdict. The column wins for
   forward moves, finished work is never silently reopened, and a move that
   looks wrong is still *allowed* — it is reported, never blocked.

The move itself is never vetoed: the user can always drag a card anywhere.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

from src.agent1 import create_app
from src.agent1.models import VALID_STATUSES, Card
from src.agent1 import move_check as mc

from conftest import TEST_CSRF_HEADER, TEST_CSRF_TOKEN

CSRF = {"X-Requested-With": "XMLHttpRequest", **TEST_CSRF_HEADER}


@pytest.fixture()
def client(tmp_path):
    """A throwaway board; sync stays off (conftest pins KANBAN_SYNC_ENABLED)."""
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
    return app.test_client()


def _frame(client, title):
    r = client.post("/api/frames", json={"title": title}, headers=CSRF)
    assert r.status_code == 201, r.get_json()
    return r.get_json()["id"]


def _card(client, frame_id, title="Card", status="open", text=""):
    r = client.post(
        "/api/cards",
        json={"title": title, "text": text, "frame_id": frame_id, "status": status},
        headers=CSRF,
    )
    assert r.status_code == 201, r.get_json()
    return r.get_json()


def _move(client, card_id, frame_id):
    return client.post(
        f"/api/cards/{card_id}/move", json={"frame_id": frame_id}, headers=CSRF
    )


# ---- pure module: the column -> status table ------------------------------


@pytest.mark.parametrize(
    "title,expected",
    [
        ("Issues", "open"),
        ("New", "open"),
        ("Open", "open"),
        ("  issues  ", "open"),  # case/whitespace insensitive
        ("#Issues", "open"),  # the UI number prefix is noise
        ("Planned", "planned"),
        ("On-going", "in-progress"),
        ("ongoing", "in-progress"),
        ("In Progress", "in-progress"),
        ("Quality & Assurance", "reviewing"),
        ("quality and assurance", "reviewing"),
        ("Finished", "done"),
        ("finished", "done"),
    ],
)
def test_column_status_maps_each_known_column(title, expected):
    assert mc.column_status(title) == expected


@pytest.mark.parametrize("title", ["", "   ", "Backlog of ideas", "Someday", "x"])
def test_column_status_is_empty_for_unknown_columns(title):
    """An unknown column must not invent a status."""
    assert mc.column_status(title) == ""


def test_column_status_never_returns_an_invalid_status():
    for title in mc.FRAME_TO_STATUS:
        assert mc.column_status(title) in VALID_STATUSES


def test_finished_column_maps_to_done_not_resolved():
    """``done`` is the board's own vocabulary; ``resolved`` is Agent1's."""
    assert mc.column_status("Finished") == "done"
    assert mc.column_status("Finished") in VALID_STATUSES


# ---- pure module: the coach ----------------------------------------------


def _card_model(status="open", text="a description"):
    return Card(id="c1", title="Card", text=text, frame_id="f-open", status=status)


def test_planned_column_advances_an_open_card():
    d = mc.plan_move(_card_model("open"), "Planned")
    assert d.status == "planned"
    assert d.status_changed is True
    assert d.warn is False
    assert d.message  # something is reported, but it is not a complaint


def test_finished_column_marks_the_card_done():
    d = mc.plan_move(_card_model("in-progress"), "Finished")
    assert d.status == "done"
    assert d.status_changed is True
    assert d.warn is False


def test_reopening_a_finished_card_is_flagged_not_applied():
    """Dragging finished work back keeps ``done`` and says why."""
    d = mc.plan_move(_card_model("done"), "New")
    assert d.status == "done", "finished work must not be silently reopened"
    assert d.status_changed is False
    assert d.warn is True
    assert "finish" in d.message.lower()


def test_card_in_finished_column_but_open_status_is_flagged_and_fixed():
    """The 19 stale cards: column says Finished, status says open."""
    d = mc.plan_move(_card_model("open"), "Finished")
    assert d.status == "done"
    assert d.status_changed is True
    assert d.warn is False
    assert "Finished" in d.message


def test_unknown_column_makes_no_status_change_and_no_fake_complaint():
    d = mc.plan_move(_card_model("in-progress"), "Someday / maybe")
    assert d.status == "in-progress"
    assert d.status_changed is False
    assert d.warn is False


def test_a_card_without_a_description_cannot_be_verified():
    d = mc.plan_move(_card_model("open", text="   "), "Finished")
    assert d.warn is True
    assert d.status == "done"  # still closed, but the user is told
    assert "description" in d.message.lower()


def test_invalid_stored_status_is_treated_as_open():
    d = mc.plan_move(_card_model("bogus"), "Planned")
    assert d.status == "planned"


def test_decision_is_json_friendly():
    payload = mc.plan_move(_card_model("done"), "New").to_dict()
    assert set(payload) == {"warn", "message", "status", "status_changed", "column_status"}
    assert isinstance(payload["message"], str)


# ---- the route: verification + coaching ----------------------------------


def test_move_to_finished_sets_status_done_and_persists(client):
    new = _frame(client, "New")
    finished = _frame(client, "Finished")
    card = _card(client, new, status="in-progress")

    r = _move(client, card["id"], finished)
    assert r.status_code == 200
    assert r.get_json()["status"] == "done"
    assert r.get_json()["frame_id"] == finished
    # Read back through a second request: the change is on disk, not just
    # in the move response.
    assert client.get(f"/api/cards/{card['id']}").get_json()["status"] == "done"


def test_move_reports_a_coach_verdict(client):
    new = _frame(client, "New")
    finished = _frame(client, "Finished")
    card = _card(client, new, status="open", text="a real description")

    coach = _move(client, card["id"], finished).get_json()["coach"]
    assert coach["warn"] is False
    assert coach["status_changed"] is True
    assert coach["column_status"] == "done"
    assert coach["message"]


def test_completing_a_card_with_no_description_is_flagged(client):
    """Closing an empty card is warned about, but still allowed.

    One real card on the live board sits in Finished with no body at all, so
    the check reports it rather than pretending the work is verified.
    """
    new = _frame(client, "New")
    finished = _frame(client, "Finished")
    card = _card(client, new, status="open", text="")

    body = _move(client, card["id"], finished).get_json()
    assert body["coach"]["warn"] is True
    assert body["status"] == "done"
    assert body["frame_id"] == finished


def test_move_is_verified_against_the_store(client):
    """The response reports where the card really is, not where it was sent."""
    new = _frame(client, "New")
    planned = _frame(client, "Planned")
    card = _card(client, new)
    r = _move(client, card["id"], planned)
    assert r.status_code == 200
    assert client.get(f"/api/cards/{card['id']}").get_json()["frame_id"] == planned


def test_moving_an_unknown_card_is_404(client):
    assert _move(client, "no-such-card", _frame(client, "New")).status_code == 404


def test_moving_to_an_unknown_frame_is_400(client):
    new = _frame(client, "New")
    card = _card(client, new)
    assert _move(client, card["id"], "no-such-frame").status_code == 400


def test_a_misplaced_move_is_reported_but_still_applied(client):
    """The AI check advises; the user's drag is never blocked."""
    finished = _frame(client, "Finished")
    new = _frame(client, "New")
    card = _card(client, finished, status="done", text="shipped")

    r = _move(client, card["id"], new)
    assert r.status_code == 200, "a move must never be vetoed"
    body = r.get_json()
    assert body["frame_id"] == new, "the card really moves"
    assert body["coach"]["warn"] is True
    assert body["status"] == "done"

    stored = client.get(f"/api/cards/{card['id']}").get_json()
    assert stored["frame_id"] == new
    assert stored["status"] == "done"


def test_every_move_answers_verification_questions(client):
    """``verified`` states that the destination was read back and matched."""
    new = _frame(client, "New")
    planned = _frame(client, "Planned")
    card = _card(client, new)
    assert _move(client, card["id"], planned).get_json()["verified"] is True


def test_move_keeps_the_rest_of_the_card_payload_intact(client):
    new = _frame(client, "New")
    planned = _frame(client, "Planned")
    card = _card(client, new, title="Keep me", text="body", status="open")
    body = _move(client, card["id"], planned).get_json()
    assert body["id"] == card["id"]
    assert body["title"] == "Keep me"
    assert body["text"] == "body"
    assert set(body) >= {"id", "title", "text", "tags", "frame_id", "status", "coach"}


def test_status_after_every_move_is_a_valid_status(client):
    cols = ["New", "Planned", "On-going", "Quality & Assurance", "Finished", "Someday"]
    ids = {c: _frame(client, c) for c in cols}
    card = _card(client, ids["New"])
    for col in cols:
        body = _move(client, card["id"], ids[col]).get_json()
        assert body["status"] in VALID_STATUSES, f"{col} produced {body['status']!r}"
