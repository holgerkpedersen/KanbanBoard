"""Regression tests: a card's status is repaired to match the column it sits in.

A card's frame says *where* it is; its status says *where it is in the
workflow*.  ``POST /api/cards/<id>/move`` keeps the two in step, but cards
moved before that check existed were never repaired — 16 of 39 cards on the
live board sat in "Finished" / "Quality & Assurance" while still claiming to
be ``open``, so the board rendered the wrong badge.

``BoardStore._load`` now heals such a board on read via
``move_check.reconcile_status``, which is the very rule a move applies.
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.agent1.store import BoardStore


def _board(tmp_path, cards, frames=None):
    """Write a board file with one reserved frame per title given in `cards`."""
    frames = frames or {}
    payload = {
        "frames": [
            {"id": fid, "title": title, "card_ids": []}
            for fid, title in frames.items()
        ],
        "cards": cards,
    }
    path = tmp_path / "board.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _card(cid, frame_id, status, text="some description"):
    return {
        "id": cid,
        "title": "card " + cid,
        "text": text,
        "frame_id": frame_id,
        "status": status,
    }


def _status_on_disk(path):
    data = json.loads(path.read_text(encoding="utf-8"))
    return {c["id"]: c["status"] for c in data["cards"]}


def test_card_in_finished_column_is_repaired_to_done(tmp_path):
    """The live-board bug: sitting in Finished while claiming to be open."""
    path = _board(
        tmp_path,
        [_card("c1", "f-fin", "open")],
        {"f-fin": "Finished"},
    )

    BoardStore(str(path))

    assert _status_on_disk(path)["c1"] == "done"


def test_card_in_quality_column_is_repaired_to_reviewing(tmp_path):
    path = _board(
        tmp_path,
        [_card("c1", "f-qa", "open")],
        {"f-qa": "Quality & Assurance"},
    )

    BoardStore(str(path))

    assert _status_on_disk(path)["c1"] == "reviewing"


def test_repair_is_persisted_and_idempotent(tmp_path):
    """The repair must reach disk, and a second load must change nothing."""
    path = _board(
        tmp_path,
        [_card("c1", "f-fin", "open")],
        {"f-fin": "Finished"},
    )

    store = BoardStore(str(path))
    assert store.get_card("c1").status == "done"
    assert _status_on_disk(path)["c1"] == "done"
    # Nothing left to repair on the healed board.
    assert store._repair_card_statuses() == 0


def test_unknown_column_makes_no_claim(tmp_path):
    """A user-created column has no status opinion, so the card is untouched."""
    path = _board(
        tmp_path,
        [_card("c1", "f-x", "in-progress")],
        {"f-x": "Explorations"},
    )

    BoardStore(str(path))

    assert _status_on_disk(path)["c1"] == "in-progress"


def test_finished_card_in_earlier_column_is_not_reopened(tmp_path):
    """Reopening finished work is a deliberate act, never a side effect."""
    path = _board(
        tmp_path,
        [_card("c1", "f-new", "done")],
        {"f-new": "New"},
    )

    BoardStore(str(path))

    assert _status_on_disk(path)["c1"] == "done"


def test_card_with_unknown_frame_is_left_alone(tmp_path):
    path = _board(
        tmp_path,
        [_card("c1", "f-gone", "open")],
        {"f-fin": "Finished"},
    )

    BoardStore(str(path))

    assert _status_on_disk(path)["c1"] == "open"


def test_coherent_board_is_not_rewritten(tmp_path):
    """A board that already agrees must not be touched (no gratuitous write)."""
    path = _board(
        tmp_path,
        [_card("c1", "f-fin", "done")],
        {"f-fin": "Finished"},
    )
    before = path.stat().st_mtime_ns

    BoardStore(str(path))

    assert path.stat().st_mtime_ns == before
