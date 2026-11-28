"""Column/status coherence for card moves — the AI check behind a move.

A Kanban column ("frame") says where a card *is*; ``Card.status`` says where
the card is in the workflow.  The two are supposed to agree, and until this
module existed nothing made them: ``POST /api/cards/<id>/move`` changed
``frame_id`` and left ``status`` alone, which is how 19 cards ended up sitting
in the **Finished** column while still claiming to be ``open``.

``plan_move`` is the check. Given the card and the destination column it
answers, before the move is reported:

* did the column imply a status (``Finished`` -> ``done``)?
* does the card agree with it?
* is the user about to do something they probably do not want — reopening
  finished work, or closing a card that has no description to verify?
* is the card *in* the right place at all?

The verdict is advisory by design (``warn`` + ``message``): a drag is never
vetoed, because a board is a human's tool and the user may know better.  The
one thing the check will not do is silently move a card *backwards*: a
``done`` card dragged to an earlier column keeps ``done`` and is told why.
That asymmetry is deliberate — closing work is progress, reopening finished
work is a decision the user must make explicitly with the status dropdown.

Status vocabulary: ``VALID_STATUSES`` in ``models`` is the board's own set and
is the only thing this module may return.  Agent1's issue ledger uses a
different vocabulary (``resolved``/``wontfix``); ``kanban_sync`` owns that
translation, so ``Finished`` maps to ``done`` here and nowhere else.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Optional

from .models import VALID_STATUSES, Card

# The column -> status table.  Keys are lower-cased and stripped; the UI's
# numeric prefix ("#3 Finished") is removed before lookup.  This mirrors the
# table Agent1 keeps in ``harnessfix/kanban_bridge.py`` (its
# ``FRAME_TO_STATUS``), except that the value here is a *board* status:
# Agent1's ``resolved``/``wontfix`` pair is its own vocabulary, not ours.
FRAME_TO_STATUS: Dict[str, str] = {
    "issues": "open",
    "new": "open",
    "open": "open",
    "backlog": "open",
    "planned": "planned",
    "planning": "planned",
    "on-going": "in-progress",
    "ongoing": "in-progress",
    "in progress": "in-progress",
    "in-progress": "in-progress",
    "quality & assurance": "reviewing",
    "quality and assurance": "reviewing",
    "reviewing": "reviewing",
    "review": "reviewing",
    "finished": "done",
    "done": "done",
    "closed": "done",
}

# How urgent each status is.  A move that raises this number is forward
# progress; a move that lowers it attempts to reopen work.
_STAGE: Dict[str, int] = {
    "open": 0,
    "planned": 1,
    "in-progress": 2,
    "reviewing": 3,
    "done": 4,
}


def column_status(title: Optional[str]) -> str:
    """Return the status implied by a column title, or ``""`` if unknown.

    Only a value in ``VALID_STATUSES`` is ever returned; an unrecognised
    column (a user can create any frame they like) yields ``""`` so callers
    can tell "no opinion" apart from "open".
    """
    if not isinstance(title, str):
        return ""
    key = title.strip().lower()
    # The UI renders "#3 Finished"; the count is decoration, not identity.
    # A bare "#Issues" has no count to drop, so only strip a leading number.
    if key.startswith("#"):
        key = key[1:]
        parts = key.split(None, 1)
        if len(parts) == 2 and parts[0].isdigit():
            key = parts[1]
    key = " ".join(key.split())
    status = FRAME_TO_STATUS.get(key, "")
    return status if status in VALID_STATUSES else ""


@dataclass
class MoveDecision:
    """The AI check's verdict on one move."""

    status: str  # the status the card should carry *after* the move
    status_changed: bool  # does it differ from what the card had?
    column_status: str  # status implied by the destination column, "" if none
    warn: bool  # True when the move looks wrong and the user should be told
    message: str  # one sentence for the user; never empty on a warn

    def to_dict(self) -> Dict[str, Any]:
        return {
            "status": self.status,
            "status_changed": self.status_changed,
            "column_status": self.column_status,
            "warn": self.warn,
            "message": self.message,
        }


def reconcile_status(card: Card, frame_title: Optional[str]) -> MoveDecision:
    """Repair a card whose status disagrees with the column it already sits in.

    This is deliberately the *same* rule as :func:`plan_move` and delegates to
    it, because a card that is already in a column is in exactly the state a
    move produces.  The rule therefore stays in one place: an unknown column
    makes no claim, finished work is never silently reopened, and otherwise
    the column wins.

    It exists as its own name because it is applied *without* a move, by
    :meth:`store.BoardStore._repair_card_statuses`, to heal boards written
    before the move check existed.  Those boards hold cards sitting in
    "Finished" and "Quality & Assurance" that still claim to be ``open``,
    so the board list showed the wrong badge for work that was already done.
    """
    return plan_move(card, frame_title)


def plan_move(card: Card, dest_title: Optional[str]) -> MoveDecision:
    """Decide the post-move status and sanity-check that the card belongs there.

    Rules, in order:

    1. An unknown column makes no status claim — the card keeps its status
       and no complaint is invented.
    2. Finished work is never reopened by a drag: if the card is ``done`` and
       the destination is an earlier column, it stays ``done`` and the user is
       told how to reopen it deliberately.
    3. Otherwise the column wins: the card takes the column's status.
    4. A card moved *into* a closed column with no description is flagged —
       it cannot be verified as genuinely finished.
    """
    current = card.status if card.status in VALID_STATUSES else "open"
    implied = column_status(dest_title)

    if not implied:
        return MoveDecision(
            status=current,
            status_changed=False,
            column_status="",
            warn=False,
            message="",
        )

    status_changed = implied != current

    if current == "done" and _STAGE.get(implied, 0) < _STAGE["done"]:
        return MoveDecision(
            status=current,
            status_changed=False,
            column_status=implied,
            warn=True,
            message=(
                f"The card moved to '{dest_title}', but finished work is not "
                "reopened by a move. Change its status to reopen it."
            ),
        )

    if implied == "done":
        text = card.text if isinstance(card.text, str) else ""
        if not text.strip():
            return MoveDecision(
                status=implied,
                status_changed=status_changed,
                column_status=implied,
                warn=True,
                message=(
                    "The card moved to "
                    f"'{dest_title}' but has no description, so what is being "
                    "finished cannot be verified. Add a description if the "
                    "work is real."
                ),
            )
        if status_changed:
            return MoveDecision(
                status=implied,
                status_changed=True,
                column_status=implied,
                warn=False,
                message=f"Marked as done because the card moved to '{dest_title}'.",
            )
        return MoveDecision(
            status=implied,
            status_changed=False,
            column_status=implied,
            warn=False,
            message="",
        )

    if status_changed:
        return MoveDecision(
            status=implied,
            status_changed=True,
            column_status=implied,
            warn=False,
            message=f"Status updated to '{implied}' for the column '{dest_title}'.",
        )

    return MoveDecision(
        status=implied,
        status_changed=False,
        column_status=implied,
        warn=False,
        message="",
    )
