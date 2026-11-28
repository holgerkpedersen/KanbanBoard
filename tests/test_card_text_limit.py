"""Regression tests for the card description length limit.

History: the description was first capped at 2000 characters (a stack trace was
silently cut), then the cap was raised to 100 000 while the editor still carried
a ``maxlength`` attribute. The attribute is the real problem: a browser *refuses*
or *cuts* anything past it, so a bigger description could still not be written or
pasted into the field.

What is pinned here now:

* the description field declares **no** ``maxlength`` and no paste handler trims
  what the user writes -- bigger descriptions can be written and pasted;
* the server ceiling is large enough that writing/pasting is effectively
  unlimited, and the request body budget can carry a full-size description;
* a very large description survives create, update, disk persistence and the
  Agent1 issue round-trip unchanged;
* the bound still exists and still answers 400 when it is exceeded;
* the board preview does not build a DOM node with megabytes of text, and a
  click on the preview reveals the whole description.
"""

import json
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.agent1 import create_app
from src.agent1 import kanban_sync
from src.agent1.models import Card, Frame
from src.agent1.security import MAX_CARD_TEXT_LEN
from src.agent1.store import BoardStore

from conftest import TEST_CSRF_HEADER, TEST_CSRF_TOKEN

CSRF = {"X-Requested-With": "XMLHttpRequest", **TEST_CSRF_HEADER}

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "src" / "agent1" / "static"
TEMPLATES = ROOT / "src" / "agent1" / "templates"

# The length that used to be the hard ceiling. A description of this size must
# now be accepted with room to spare.
OLD_LIMIT = 2000

# The ceiling that used to be hard-coded in the editor's maxlength attribute.
PREVIOUS_CAP = 100_000

# A realistic "big paste": well past both old limits, nowhere near the new one.
# Trailing whitespace is stripped by ``validate_length`` (pre-existing rule), so
# the fixtures end on a non-space character and exact equality can be asserted.
BIG_TEXT = ("traceback line with detail\n" * 20_000)[:300_000].rstrip()

# A paste of this size must be accepted end to end. Pasting a whole file or a
# long log into a card is a normal thing to do (~1.6 MB).
PASTE_TEXT = ("pasted log line with detail\n" * 60_000).rstrip()


def _app():
    app = create_app()
    app.config["TESTING"] = True
    app.config["TEST_CSRF_TOKEN"] = TEST_CSRF_TOKEN
    return app


@pytest.fixture()
def client_and_frame():
    c = _app().test_client()
    r = c.post("/api/frames", json={"title": "To Do"}, headers=CSRF)
    assert r.status_code == 201
    return c, r.get_json()["id"]


# ---- the cap itself -------------------------------------------------------

def test_cap_is_far_above_the_old_2000_character_limit():
    assert MAX_CARD_TEXT_LEN > OLD_LIMIT * 100, (
        "the description cap must be lifted well past the old 2000 characters, "
        f"otherwise a paste is still cut (got {MAX_CARD_TEXT_LEN})"
    )


def test_cap_is_far_above_the_editor_maintained_limit():
    """The editor used to allow 100 000 characters; writing must not stop there."""
    assert MAX_CARD_TEXT_LEN >= 10 * PREVIOUS_CAP, (
        "a description past the previous 100 000 character ceiling must be "
        f"accepted (got {MAX_CARD_TEXT_LEN})"
    )


def test_cap_is_still_a_bounded_number():
    """The bound must stay: it guards the board file and the sync queue."""
    assert isinstance(MAX_CARD_TEXT_LEN, int)
    assert MAX_CARD_TEXT_LEN >= 2_000_000


def test_request_body_budget_can_carry_a_full_size_description():
    """A max-size card must fit in the request budget, JSON escaping included.

    The naive rule "budget >= cap * 4" is not enough: a character outside the
    BMP is 4 UTF-8 bytes but escapes to a 12-character surrogate pair
    (``"\\ud83d\\ude00"``), so the real worst case is ``cap * 12``. This test
    measures the escaped body rather than assuming a ratio.
    """
    from src.agent1.app import MAX_CONTENT_LENGTH

    # One non-BMP character per... a full-size description of emoji is the
    # worst escaping case JSON can produce.
    worst_case = json.dumps(
        {"title": "T", "frame_id": "f", "text": "\U0001f600" * MAX_CARD_TEXT_LEN}
    ).encode("utf-8")

    assert len(worst_case) > MAX_CARD_TEXT_LEN * 4, (
        "the fixture must actually exercise the multi-byte escape case"
    )
    assert MAX_CONTENT_LENGTH >= len(worst_case), (
        "the request body cap would reject a legal description once it is "
        f"JSON-escaped: worst case {len(worst_case)} bytes vs budget "
        f"{MAX_CONTENT_LENGTH}"
    )


# ---- API round-trip -------------------------------------------------------

def test_create_card_accepts_a_large_description(client_and_frame):
    c, fid = client_and_frame
    r = c.post(
        "/api/cards",
        json={"title": "Big", "frame_id": fid, "text": PASTE_TEXT},
        headers=CSRF,
    )
    assert r.status_code == 201
    assert r.get_json()["text"] == PASTE_TEXT


def test_update_card_accepts_a_large_description(client_and_frame):
    c, fid = client_and_frame
    created = c.post(
        "/api/cards", json={"title": "Big", "frame_id": fid}, headers=CSRF
    ).get_json()

    r = c.put(f"/api/cards/{created['id']}", json={"text": PASTE_TEXT}, headers=CSRF)
    assert r.status_code == 200
    assert r.get_json()["text"] == PASTE_TEXT

    # And the value survives a re-read, so nothing truncates it in the store.
    again = c.get(f"/api/cards/{created['id']}").get_json()
    assert again["text"] == PASTE_TEXT


def test_escaped_text_survives_the_json_round_trip(client_and_frame):
    """JSON escaping must not shrink the description budget or alter the text."""
    c, fid = client_and_frame
    text = (
        'line with accents é ü and quotes "x" and a backslash \\ and a tab\there\n'
        * 20_000
    ).rstrip()
    r = c.post(
        "/api/cards",
        json={"title": "Escaped paste", "frame_id": fid, "text": text},
        headers=CSRF,
    )
    assert r.status_code == 201, r.get_data(as_text=True)[:200]
    assert r.get_json()["text"] == text.strip()


def test_description_exactly_at_the_cap_is_accepted(client_and_frame):
    c, fid = client_and_frame
    text = "x" * MAX_CARD_TEXT_LEN
    r = c.post(
        "/api/cards",
        json={"title": "At cap", "frame_id": fid, "text": text},
        headers=CSRF,
    )
    assert r.status_code == 201, r.get_data(as_text=True)[:200]
    assert len(r.get_json()["text"]) == MAX_CARD_TEXT_LEN


def test_description_over_the_cap_is_rejected_with_a_clear_error(client_and_frame):
    """The bound must still fail loudly instead of silently truncating."""
    c, fid = client_and_frame
    too_big = "x" * (MAX_CARD_TEXT_LEN + 1)
    r = c.post(
        "/api/cards",
        json={"title": "Too big", "frame_id": fid, "text": too_big},
        headers=CSRF,
    )
    assert r.status_code == 400
    assert "maximum length" in r.get_json()["error"].lower()


# ---- the editors: nothing may cap what the user writes --------------------

def test_board_editor_field_has_no_maxlength():
    """A maxlength attribute makes the browser cut the paste silently."""
    html = _app().test_client().get("/").data.decode("utf-8")
    field = re.search(r'<textarea id="card-text"[^>]*>', html)
    assert field, "the card description textarea must exist"
    assert "maxlength" not in field.group(0).lower(), (
        "the description field must not cap input; the server validates instead: "
        + field.group(0)
    )


def test_tree_view_editor_field_has_no_maxlength():
    html = _app().test_client().get("/tree-view").data.decode("utf-8")
    field = re.search(r'<textarea id="card-text"[^>]*>', html)
    assert field, "the tree view card editor must exist"
    assert "maxlength" not in field.group(0).lower(), (
        "the description field must not cap input; the server validates instead: "
        + field.group(0)
    )


def test_no_editor_template_caps_the_description():
    """Neither template may reintroduce a maxlength on #card-text."""
    for name in ("index.html", "tree_view.html"):
        markup = (TEMPLATES / name).read_text(encoding="utf-8")
        field = re.search(r"<textarea id=\"card-text\"[^>]*>", markup)
        assert field, f"{name} must keep the #card-text textarea"
        assert "maxlength" not in field.group(0).lower(), (
            f"{name} must not cap the description field"
        )


def test_editors_do_not_trim_pasted_text():
    """No paste handler may clip the clipboard content any more."""
    for name in ("main.js", "treeview.js"):
        js = (STATIC / name).read_text(encoding="utf-8")
        assert 'addEventListener("paste"' not in js, (
            f"{name} must not intercept paste to clip the description"
        )
        assert "did not fit" not in js, (
            f"{name} must not report a paste that was cut off"
        )


def test_editor_shows_a_live_character_count():
    """Without a cap the user still sees how much they have written."""
    js = (STATIC / "main.js").read_text(encoding="utf-8")
    assert "card-text-count" in js, (
        "main.js must keep a character counter next to the description"
    )


# ---- persistence and Agent1 sync -----------------------------------------

def test_large_description_survives_disk_round_trip(tmp_path):
    path = str(tmp_path / "board-x.json")
    store = BoardStore(path=path)

    f = Frame(id="f1", title="To Do")
    store.add_frame(f)
    store.add_card(Card(id="c1", title="Big", text=BIG_TEXT, frame_id="f1"), "f1")

    reloaded = BoardStore(path=path)
    assert reloaded.get_card("c1").text == BIG_TEXT


def test_large_description_survives_the_agent1_issue_round_trip():
    card = {"title": "Big", "text": BIG_TEXT, "tags": ["[general]"]}
    issue = kanban_sync.card_to_issue_data(card)
    # With no "---" delimiter the whole description lands in `evidence`.
    assert issue["evidence"] == BIG_TEXT

    back = kanban_sync.issue_to_card_data(
        {"title": "Big", "evidence": BIG_TEXT, "status": "open"}
    )
    assert back["text"] == BIG_TEXT


# ---- board preview -------------------------------------------------------

def test_long_description_is_clamped_on_the_board():
    """A big description must not stretch its column."""
    css = (STATIC / "style.css").read_text(encoding="utf-8")
    block = re.search(r"\.card-text\s*\{(.*?)\}", css, re.S).group(1)
    assert "-webkit-line-clamp" in block, "the preview must clamp to a few lines"
    assert "overflow-wrap: anywhere" in block, (
        "one unbroken token would otherwise widen the card past the column"
    )
    assert ".card-text-expanded" in css, "the clamped preview must be expandable"


def test_preview_click_expands_without_opening_the_editor():
    js = (STATIC / "main.js").read_text(encoding="utf-8")
    handler = re.search(r'text\.addEventListener\("click".*?\}\);', js, re.S)
    assert handler, "main.js must wire the preview click"
    assert "card-text-expanded" in handler.group(0)
    assert "stopPropagation" in handler.group(0), (
        "without it the click also opens the editor"
    )


def test_preview_only_renders_a_bounded_prefix_and_expands_to_the_full_text():
    """A megabyte description must not become a megabyte DOM text node."""
    js = (STATIC / "main.js").read_text(encoding="utf-8")
    assert "previewText" in js, "main.js must bound the preview text it renders"
    assert "PREVIEW_MAX_CHARS" in js, "the preview bound must be a named constant"
    body = re.search(r"function previewText\(.*?\n\}", js, re.S)
    assert body, "previewText must exist"
    assert "slice(" in body.group(0), "the preview must be a prefix, not the whole text"
    # Expanding must give the user the whole description, not the prefix.
    assert "card.text" in js


# ---- the Agent1 sync queue must carry it too -----------------------------

def test_large_description_survives_the_sync_queue(tmp_path):
    """The outbound queue is JSONL: a big description is ONE very long line.

    A line-size cap, or a reader working on a bounded buffer, would truncate
    or quarantine the message, so a big card could be saved yet never reach
    Agent1. This drives the real ``enqueue``/``read_queue`` pair.
    """
    queue_dir = tmp_path / "queue-kanban-to-agent1"
    message = {
        "op": "card_work",
        "source_id": "c1",
        "payload": {"card_id": "c1", "title": "Big", "text": PASTE_TEXT},
    }
    seq = kanban_sync.enqueue(message, queue_dir)

    messages, _offset = kanban_sync.read_queue(queue_dir)
    assert [m["seq"] for m in messages] == [seq], "the message must be readable back"
    assert messages[0]["payload"]["text"] == PASTE_TEXT, (
        "the sync queue must carry the whole description, not a truncated line"
    )

    # One line only: newlines inside the description are JSON-escaped, so the
    # reader can never split a big description across two "messages".
    raw = (queue_dir / "messages.jsonl").read_text(encoding="utf-8")
    assert raw.count("\n") == 1, "a description must not be split across JSONL lines"
    assert len(raw) > len(PASTE_TEXT), "the fixture must be a genuinely big line"


def test_large_description_survives_card_to_issue_to_queue_to_issue_to_card(tmp_path):
    """The full card -> issue -> queue -> issue -> card path, end to end."""
    queue_dir = tmp_path / "queue-kanban-to-agent1"
    issue = kanban_sync.card_to_issue_data({"title": "Big", "text": PASTE_TEXT})
    assert issue["evidence"] == PASTE_TEXT

    kanban_sync.enqueue(
        {"op": "issue_update", "source_id": "iss-1", "payload": issue}, queue_dir
    )
    (msg,) = kanban_sync.read_queue(queue_dir)[0]

    back = kanban_sync.issue_to_card_data(msg["payload"])
    assert back["text"] == PASTE_TEXT


# ---- the page load payload must carry it ---------------------------------

def test_board_payload_carries_the_whole_description(client_and_frame):
    """``GET /api/frames/board`` is what the browser loads on every page view.

    It serialises *every* card's full text. If it truncated (or dropped) a big
    description, the text would be saved on disk yet never reach the screen.
    """
    c, fid = client_and_frame
    created = c.post(
        "/api/cards",
        json={"title": "Big", "frame_id": fid, "text": PASTE_TEXT},
        headers=CSRF,
    ).get_json()

    board = c.get("/api/frames/board")
    assert board.status_code == 200
    payload = board.get_json()
    frame = next(f for f in payload if f["id"] == fid)
    card = next(x for x in frame["cards"] if x["id"] == created["id"])
    assert card["text"] == PASTE_TEXT, (
        "the page-load payload must carry the whole description, not a preview"
    )
