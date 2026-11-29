from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List


def now_iso() -> str:
    """Current UTC time as an ISO 8601 string (second precision).

    Stored verbatim on cards and board files; the frontend converts to
    browser-local calendar days for date-range filtering.
    """
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


# Statuses that the Kanban board recognises.  The list is the source of truth;
# every UI dropdown, search filter and sync payload draws from it so nothing
# drifts out of step.
VALID_STATUSES: frozenset[str] = frozenset({
    "open",
    "planned",
    "in-progress",
    "reviewing",
    "done",
})


@dataclass
class Card:
    id: str
    title: str
    text: str
    frame_id: str
    parent_id: str = ""  # Optional reference to another card's id for tree hierarchy.
    tags: List[str] = field(default_factory=list)
    system: str = ""
    # ISO 8601 UTC timestamps. Empty string means "unknown" (cards created
    # before timestamps existed). A move counts as an update.
    created_at: str = ""
    updated_at: str = ""
    # Current workflow status for the card.  Must be one of VALID_STATUSES.
    # Default is "open".
    status: str = "open"
    # The user's go-ahead for this card ("ready to be worked on").
    #
    # Ready answers a different question from ``status``: status says where the
    # card *is* in the workflow, ready says whether the person who wrote it is
    # finished writing it.  A card can sit in "Planned" and still be a draft.
    # Unticking it parks a card without losing its column, which is why it is
    # its own flag instead of an extra status value.
    #
    # Default is False: a card that appears on the board has not been approved
    # yet, so nothing is worked on by surprise.
    ready: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "text": self.text,
            "frame_id": self.frame_id,
            "parent_id": self.parent_id,
            "tags": self.tags,
            "system": self.system,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "status": self.status,
            "ready": self.ready,
        }


@dataclass
class Frame:
    id: str
    title: str
    card_ids: List[str] = field(default_factory=list)
    # A reserved frame is a permanent parking column: it can never be deleted,
    # and it is the default destination when the user deletes a frame but
    # chooses to keep its cards. At most one frame per board is reserved.
    is_reserved: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "card_ids": self.card_ids,
            "is_reserved": self.is_reserved,
        }
