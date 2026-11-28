"""Regression tests: an issue status change must move the card's column too.

Kanban registers a card's workflow state twice — ``Card.status`` (the badge)
and ``Card.frame_id`` (the column it sits in).  The ``issue_update`` path
rewrote the badge from the issue status but never touched the frame, so an
issue that went ``in-progress`` showed the right status while the card stayed
in "Ideas".  Resolving worked (``_apply_issue_resolve`` moves the card), which
made the gap look like a rendering problem instead of a sync bug.

``_sync_card_to_issue_status`` closes it, and these tests pin the three rules it
inherits from ``move_check.plan_move`` so the sync can never do something a
user's drag is forbidden to do: an unmapped status makes no claim, an unchanged
status is an echo rather than a move, and finished work is never reopened.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

from src.agent1 import kanban_sync as ks
from src.agent1.models import Card, Frame
from src.agent1.store import BoardStore

FRAME_TITLES = ["Ideas", "Planned", "On-going", "Quality & Assurance", "Finished"]


@pytest.fixture(autouse=True)
def _isolate_id_map(monkeypatch, tmp_path):
    """Keep the shared queue and id-map paths inside ``tmp_path``."""
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setattr(ks, "DATA_DIR", data)
    monkeypatch.setattr(ks, "QUEUE_AGENT1_TO_KANBAN", data / "queue-agent1-to-kanban")
    monkeypatch.setattr(ks, "QUEUE_KANBAN_TO_AGENT1", data / "queue-kanban-to-agent1")
    monkeypatch.setattr(ks, "CARD_ID_MAP_PATH", data / ".card_id_map.json")


@pytest.fixture
def store(tmp_path):
    board = BoardStore(path=str(tmp_path / "board.json"))
    for title in FRAME_TITLES:
        board.add_frame(Frame(id=f"f-{title.lower().replace(' ', '-')}", title=title))
    return board


def _only_card(store):
    cards = store.get_all_cards()
    assert len(cards) == 1, cards
    return cards[0]


def _frame_title(store, card):
    frame = store.get_frame(card.frame_id)
    assert frame is not None, card.frame_id
    return frame.title


def _create(store, source_id="iss-1", status="open", title="work"):
    ks._apply_issue_create(
        {"op": "issue_create", "source_id": source_id,
         "payload": {"title": title, "status": status}},
        store,
    )
    return _only_card(store)


def _update(store, source_id, status):
    return ks._apply_issue_update(
        {"op": "issue_update", "source_id": source_id,
         "payload": {"title": "work", "status": status,
                     "tags": [f"[status:{status}]"]}},
        store,
    )


# ---------------------------------------------------------------------------
# The defect
# ---------------------------------------------------------------------------

def test_status_change_moves_card_to_matching_column(store):
    """``in-progress`` must file the card in "On-going", not leave it in "Ideas"."""
    card = _create(store)
    assert _frame_title(store, card) == "Ideas"

    assert _update(store, "iss-1", "in-progress") is True

    card = _only_card(store)
    assert card.status == "in-progress", card.status
    assert _frame_title(store, card) == "On-going", _frame_title(store, card)


@pytest.mark.parametrize(
    "issue_status,expected_frame",
    [
        ("planned", "Planned"),
        ("in-progress", "On-going"),
        ("reviewing", "Quality & Assurance"),
        ("resolved", "Finished"),
    ],
)
def test_every_issue_status_files_into_its_column(store, issue_status, expected_frame):
    """Each status in ``ISSUE_TO_FRAME`` moves the card to that column."""
    _create(store)
    assert _update(store, "iss-1", issue_status) is True
    card = _only_card(store)
    assert _frame_title(store, card) == expected_frame, _frame_title(store, card)


def test_backwards_status_change_also_moves_the_column(store):
    """``in-progress`` -> ``planned`` is not finished work, so it may move back."""
    _create(store, status="in-progress")
    assert _frame_title(store, _only_card(store)) == "On-going"

    _update(store, "iss-1", "planned")

    card = _only_card(store)
    assert _frame_title(store, card) == "Planned"
    assert card.status == "planned"


# ---------------------------------------------------------------------------
# The guards (same rules as move_check.plan_move)
# ---------------------------------------------------------------------------

def test_echo_of_the_current_status_does_not_move_the_card(store):
    """Re-sending the same status must not relocate a deliberately placed card."""
    _create(store, status="in-progress")
    other = store.get_frame("f-planned")
    assert other is not None
    store.move_card(_only_card(store).id, other.id)  # user drags it

    _update(store, "iss-1", "in-progress")

    card = _only_card(store)
    assert _frame_title(store, card) == "Planned", "a status echo must not re-file"


def test_finished_work_is_not_reopened_by_a_status_echo(store):
    """A ``done`` card must not be dragged back by a late ``open`` update."""
    card = _create(store)
    ks._apply_issue_resolve(
        {"op": "issue_resolve", "source_id": "iss-1",
         "payload": {"disposition": "resolved"}},
        store,
    )
    card = _only_card(store)
    assert card.status == "done"
    assert _frame_title(store, card) == "Finished"

    _update(store, "iss-1", "open")

    card = _only_card(store)
    assert _frame_title(store, card) == "Finished", _frame_title(store, card)
    assert card.status == "done", card.status


def test_unknown_status_leaves_the_card_in_its_column(store):
    """A status with no frame mapping is not a reason to move anything."""
    card = _create(store, status="in-progress")
    before = card.frame_id

    _update(store, "iss-1", "blocked")

    card = _only_card(store)
    assert card.frame_id == before


# ---------------------------------------------------------------------------
# The helper on its own
# ---------------------------------------------------------------------------

def test_helper_reports_whether_it_changed_the_card(store):
    card = _create(store)
    assert ks._sync_card_to_issue_status(store, card, "planned") is True
    store.update_card(card)
    card = _only_card(store)
    assert _frame_title(store, card) == "Planned"
    assert card.status == "planned"
    # Same status again -> a status echo, not a change.
    assert ks._sync_card_to_issue_status(store, card, "planned") is False


def test_helper_tolerates_a_board_without_matching_frames(tmp_path):
    """No matching column: the status still follows, the card does not move.

    ``_resolve_frame_id`` falls back to the board's first frame, so a board
    with no "On-going" column files the card where it already is. Losing the
    status as well would make the helper silent, so the status must still be
    recorded — only the move is impossible.
    """
    board = BoardStore(path=str(tmp_path / "solo.json"))
    board.add_frame(Frame(id="only", title="Ideas"))
    card = Card(id="c1", title="t", text="body", frame_id="only", status="open")
    board.add_card(card, "only")

    assert ks._sync_card_to_issue_status(board, card, "in-progress") is True
    card = board.get_card("c1")
    assert card.frame_id == "only"
    assert card.status == "in-progress"


# ---------------------------------------------------------------------------
# The same drift in the work-visibility child cards
# ---------------------------------------------------------------------------

def _child_msg(parent_id, source_id, status, title="child work"):
    return {
        "op": "child_card_create",
        "source_id": source_id,
        "payload": {"parent_id": parent_id, "title": title,
                    "text": "done", "status": status},
    }


def _children(store):
    return [c for c in store.get_all_cards() if c.parent_id]


def test_child_card_status_follows_its_tag(store):
    """A resolved child card must not keep the default ``open`` badge.

    ``_apply_child_card_create`` stamped the ``[status:resolved]`` trace tag
    but never set ``Card.status``, so the board rendered "open" next to a tag
    saying the work was resolved — the parent path's defect, reproduced on
    the child cards Agent1 emits per work item.
    """
    parent = _create(store)
    assert ks._apply_child_card_create(
        _child_msg(parent.id, "src-1", "resolved"), store
    ) is True

    child = _children(store)[0]
    assert "[status:resolved]" in child.tags
    assert child.status == "done", child.status


def test_child_card_reemission_updates_the_status(store):
    """A later emission of the same work item must move the badge forward."""
    parent = _create(store)
    ks._apply_child_card_create(_child_msg(parent.id, "src-2", "in-progress"), store)
    assert _children(store)[0].status == "in-progress"

    ks._apply_child_card_create(_child_msg(parent.id, "src-2", "resolved"), store)

    children = _children(store)
    assert len(children) == 1, "re-emission must not spawn a second child"
    assert children[0].status == "done", children[0].status
    assert "[status:resolved]" in children[0].tags
    # The trace tag must not stack up.
    assert sum(t.startswith("[status:") for t in children[0].tags) == 1


def test_child_card_stays_in_the_parent_frame(store):
    """Hierarchy beats column routing: the status follows, the card does not move."""
    parent = _create(store)
    ks._apply_child_card_create(_child_msg(parent.id, "src-3", "resolved"), store)

    child = _children(store)[0]
    assert child.frame_id == parent.frame_id
    assert child.status == "done"


def test_child_card_unknown_disposition_keeps_the_default_status(store):
    """A disposition with no board vocabulary stays on the tag, not as a status."""
    parent = _create(store)
    ks._apply_child_card_create(_child_msg(parent.id, "src-4", "blocked-on-upstream"), store)

    child = _children(store)[0]
    assert "[status:blocked-on-upstream]" in child.tags
    assert child.status == "open", child.status


def test_child_card_wontfix_maps_to_done(store):
    """``wontfix`` is a known disposition: the board calls it ``done``.

    ``ISSUE_TO_FRAME`` routes it to "Finished", so a child card must show the
    board's own word for it rather than the issue vocabulary.
    """
    parent = _create(store)
    ks._apply_child_card_create(_child_msg(parent.id, "src-5", "wontfix"), store)

    child = _children(store)[0]
    assert child.status == "done", child.status
