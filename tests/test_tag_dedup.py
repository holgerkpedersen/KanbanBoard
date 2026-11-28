"""Regression tests for tag de-duplication on Kanban cards (card caf17c34).

Agent1 appends trace tags (`[status:...]`, `[op:...]`, `[issue:...]`,
`[session:...]`, `[source:...]`) to card tags on every sync emission.  The
same tag must never appear twice on one card, and the user's own free-text
tags (e.g. `agent1`) must be de-duplicated case-insensitively while keeping
the first spelling.

Fixtures use unique ids so they cannot collide with other tests' cards.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.agent1.kanban_sync import _dedupe_tags, _apply_child_card_create
from src.agent1.models import Card
from src.agent1 import create_app

from conftest import TEST_CSRF_HEADER, TEST_CSRF_TOKEN

CSRF = {"X-Requested-With": "XMLHttpRequest", **TEST_CSRF_HEADER}


# ---- helper-level tests ---------------------------------------------------

def test_dedupe_removes_exact_duplicates():
    assert _dedupe_tags(["agent1", "agent1", "kanban"]) == ["agent1", "kanban"]


def test_dedupe_is_case_insensitive_and_keeps_first_spelling():
    assert _dedupe_tags(["Agent1", "agent1", "AGENT1"]) == ["Agent1"]


def test_dedupe_keeps_bracketed_trace_tags_once():
    tags = ["[status:open]", "[op:issue_create]", "[status:open]"]
    assert _dedupe_tags(tags) == ["[status:open]", "[op:issue_create]"]


def test_dedupe_preserves_order_and_drops_non_strings():
    assert _dedupe_tags(["b", 1, "a", None, "b"]) == ["b", "a"]


def test_dedupe_on_empty_returns_empty():
    assert _dedupe_tags([]) == []


# ---- API-level tests: POST /api/cards ------------------------------------

def _client_with_frame():
    app = create_app()
    app.config["TESTING"] = True
    app.config["TEST_CSRF_TOKEN"] = TEST_CSRF_TOKEN
    c = app.test_client()
    r = c.post("/api/frames", json={"title": "Dedup ToDo"}, headers=CSRF)
    return c, r.get_json()["id"]


def test_create_card_dedupes_tags():
    c, fid = _client_with_frame()
    r = c.post(
        "/api/cards",
        json={
            "title": "dup tags",
            "text": "",
            "frame_id": fid,
            "tags": ["agent1", "agent1", "kanban", "Agent1"],
        },
        headers=CSRF,
    )
    assert r.status_code == 201
    assert r.get_json()["tags"] == ["agent1", "kanban"]


def test_update_card_dedupes_tags():
    c, fid = _client_with_frame()
    r = c.post(
        "/api/cards",
        json={"title": "dup tags upd", "text": "", "frame_id": fid,
              "tags": ["agent1"]},
        headers=CSRF,
    )
    cid = r.get_json()["id"]
    r = c.put(
        f"/api/cards/{cid}",
        json={"tags": ["kanban", "kanban", "agent1", "KANBAN"]},
        headers=CSRF,
    )
    assert r.status_code == 200
    assert r.get_json()["tags"] == ["kanban", "agent1"]


# ---- sync-level tests: child_card_create ---------------------------------

class _Store:
    """Minimal store stub for the sync applier (same shape as other sync tests)."""

    def __init__(self, cards):
        self._cards = {c.id: c for c in cards}

    def get_card(self, card_id):
        return self._cards.get(card_id)

    def get_all_cards(self):
        return list(self._cards.values())

    def add_card(self, card, frame_id):
        self._cards[card.id] = card

    def update_card(self, card):
        self._cards[card.id] = card


def _child_msg(tags):
    return {
        "op": "child_card_create",
        "source_id": "src-dedup-1",
        "payload": {
            "parent_id": "parent-dedup-1",
            "title": "child dedup",
            "text": "",
            "status": "resolved",
            "op": "issue_resolve",
            "issue_id": "iss-dedup-1",
            "agent1_session": "default",
            "tags": tags,
        },
    }


def test_child_card_create_dedupes_incoming_tags():
    parent = Card(id="parent-dedup-1", title="P", text="", frame_id="f1",
                  tags=[])
    store = _Store([parent])
    msg = _child_msg(["agent1", "agent1", "[default]", "[default]"])
    assert _apply_child_card_create(msg, store) is True

    children = [c for c in store.get_all_cards() if c.parent_id == "parent-dedup-1"]
    assert len(children) == 1
    tags = children[0].tags
    lower = [t.lower() for t in tags]
    assert len(lower) == len(set(lower)), tags
    # trace tags are present exactly once each
    for marker in ("[status:resolved]", "[op:issue_resolve]",
                   "[issue:iss-dedup-1]", "[session:default]",
                   "[source:src-dedup-1]"):
        assert tags.count(marker) == 1, (marker, tags)


def test_child_card_update_path_dedupes_tags():
    parent = Card(id="parent-dedup-1", title="P", text="", frame_id="f1",
                  tags=[])
    child = Card(id="child-dedup-1", title="c", text="", frame_id="f1",
                 parent_id="parent-dedup-1",
                 tags=["[source:src-dedup-1]", "agent1"])
    store = _Store([parent, child])
    # Re-emission carries the same tags again -> must not stack up.
    msg = _child_msg(["agent1", "[status:open]"])
    assert _apply_child_card_create(msg, store) is True

    tags = store.get_card("child-dedup-1").tags
    lower = [t.lower() for t in tags]
    assert len(lower) == len(set(lower)), tags
    assert tags.count("[source:src-dedup-1]") == 1
