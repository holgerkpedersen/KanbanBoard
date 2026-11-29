import errno
import json
import os
import threading
import time
import uuid
from typing import Any, Dict, List, Optional

from .models import VALID_STATUSES, Card, Frame, now_iso
from .move_check import reconcile_status

#: Transient OS error codes worth retrying inside a guarded atomic write.
#: ``ERROR_SHARING_VIOLATION`` (32) is the recurring Windows failure where
#: ``os.replace`` onto a destination that is momentarily held by another
#: handle raises ``PermissionError: [WinError 32]``; the neighbouring codes
#: cover the access / lock variants.
_TRANSIENT_ERRNOS = frozenset({errno.EACCES, errno.EAGAIN, 32, 33})

#: Retry policy for transient failures inside :func:`atomic_write_json`.
_ATOMIC_WRITE_ATTEMPTS = 5
_ATOMIC_WRITE_BACKOFF_SECONDS = 0.05


def _is_transient_os_error(exc: BaseException) -> bool:
    """True for transient Windows sharing / lock violations (retryable)."""
    if not isinstance(exc, OSError):
        return False
    codes = {getattr(exc, "errno", None), getattr(exc, "winerror", None)}
    return any(
        code is not None and int(code) in _TRANSIENT_ERRNOS for code in codes
    )


def atomic_write_json(path: str, data: Any) -> None:
    """Write ``data`` as JSON to ``path`` atomically (tmp + os.replace).

    Shared by :class:`BoardStore` and the board registry so both use the
    same crash-safe write semantics. The parent directory is created if
    it doesn't exist.

    The temp sidecar gets a unique name per write so concurrent writers can
    never clobber each other's in-flight file, and transient Windows sharing
    violations (``PermissionError: [WinError 32]``) are retried with backoff
    instead of failing the mutation outright - which is what used to
    dead-letter every mutating Kanban sync message.
    """
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    tmp = os.path.join(directory, f"{os.path.basename(path)}.{uuid.uuid4().hex}.tmp")
    last_exc: Optional[BaseException] = None
    for attempt in range(_ATOMIC_WRITE_ATTEMPTS):
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=2)
            os.replace(tmp, path)
            return
        except OSError as exc:
            last_exc = exc
            if not _is_transient_os_error(exc) or attempt == _ATOMIC_WRITE_ATTEMPTS - 1:
                break
            time.sleep(_ATOMIC_WRITE_BACKOFF_SECONDS * (2**attempt))
    try:
        os.unlink(tmp)
    except OSError:
        pass
    if last_exc is not None:
        raise last_exc
    raise OSError("atomic write failed")


def _clean_sync_map(value: Any) -> Dict[str, bool]:
    """Validate a raw ``sync`` map from disk or the API.

    Only string keys with strict boolean values survive; anything else is
    discarded so corrupt settings can never crash loading (same tolerance as
    the rest of :meth:`BoardStore._load`). Absent or malformed input yields an
    empty map, which means "no external system may sync this board".
    """
    if not isinstance(value, dict):
        return {}
    return {str(k): v for k, v in value.items() if isinstance(v, bool)}


class BoardStore:
    """In-memory board store with optional JSON-file persistence.

    When ``path`` is provided the store loads its state from that file on
    startup and writes it back (atomically) after every mutation, so frames
    and cards survive process restarts. When ``path`` is ``None`` the store
    is purely in-memory (used by the test suite).

    The store also carries a top-level ``sync`` map (e.g.
    ``{"agent1": true}``) recording which external systems this board has
    opted in to syncing with. Like frames and cards it round-trips through
    the board file, so the setting survives restarts and is visible to both
    sides of a sync link (the Agent1 bridge reads it straight from disk).

    The store is bound to a single file. The board-switcher feature uses
    :meth:`set_path` to atomically swap the active file at runtime; the
    in-memory state is replaced and reloaded under the same lock that
    serialises mutations, so concurrent writers can't observe a torn state.
    """

    def __init__(self, path: Optional[str] = None) -> None:
        self._lock = threading.RLock()
        self._frames: Dict[str, Frame] = {}
        self._cards: Dict[str, Card] = {}
        self._frame_order: List[str] = []
        self._sync_settings: Dict[str, bool] = {}
        self._path: Optional[str] = path
        if path:
            self._load()

    @property
    def path(self) -> Optional[str]:
        """The on-disk file this store is bound to, or ``None`` for in-memory."""
        with self._lock:
            return self._path

    def set_path(self, path: Optional[str]) -> None:
        """Atomically rebind this store to a different file.

        In-memory state is discarded and reloaded from ``path``. If ``path``
        is ``None`` the store becomes a fresh in-memory board. Safe to call
        while other requests are in flight; the same lock that serialises
        mutations also serialises the swap.
        """
        with self._lock:
            self._path = path
            self._frames = {}
            self._cards = {}
            self._frame_order = []
            self._sync_settings = {}
            if path:
                self._load()

    # ---- persistence -------------------------------------------------------
    def _snapshot(self) -> Dict[str, object]:
        return {
            "frames": [
                self._frames[fid].to_dict()
                for fid in self._frame_order
                if fid in self._frames
            ],
            "cards": [c.to_dict() for c in self._cards.values()],
            # Always written (even when empty) so the opt-in state is explicit
            # on disk and readable by external systems without loading us.
            "sync": dict(self._sync_settings),
        }

    def _save(self) -> None:
        if not self._path:
            return
        atomic_write_json(self._path, self._snapshot())

    def _load(self) -> None:
        assert self._path is not None
        if not os.path.exists(self._path):
            return
        try:
            with open(self._path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, json.JSONDecodeError):
            # Corrupt or unreadable file: start from a clean board rather
            # than crashing the whole app.
            return

        self._frames = {}
        self._cards = {}
        self._frame_order = []
        self._sync_settings = _clean_sync_map(data.get("sync"))
        for f in data.get("frames", []):
            frame = Frame(
                id=f["id"],
                title=f["title"],
                card_ids=list(f.get("card_ids", [])),
                is_reserved=bool(f.get("is_reserved", False)),
            )
            self._frames[frame.id] = frame
            self._frame_order.append(frame.id)
        for c in data.get("cards", []):
            card = Card(
                id=c["id"],
                title=c["title"],
                text=c.get("text", ""),
                frame_id=c["frame_id"],
                parent_id=str(c.get("parent_id", "") or ""),
                tags=list(c.get("tags", [])),
                system=c.get("system", ""),
                created_at=str(c.get("created_at", "")),
                updated_at=str(c.get("updated_at", "")),
                status=c.get("status", "open"),
                ready=bool(c.get("ready", False)),
            )
            self._cards[card.id] = card

        # Reconcile frame membership with the actual cards so the two views
        # can never disagree (e.g. after a partially-written file).
        for frame in self._frames.values():
            frame.card_ids = [cid for cid in frame.card_ids if cid in self._cards]
        for card in self._cards.values():
            frame = self._frames.get(card.frame_id)
            if frame and card.id not in frame.card_ids:
                frame.card_ids.append(card.id)

        # Repair state a board written by an older build can still carry: a
        # status that disagrees with its column, and a parent id that names a
        # card which no longer exists.
        repaired = self._repair_card_statuses()
        repaired += self._repair_parent_ids()
        if repaired:
            self._save()

    def _repair_card_statuses(self) -> int:
        """Align each card's status with the column it sits in; return how many.

        A card's frame says where it is and its status says where it is in the
        workflow, and the two must agree.  ``POST /api/cards/<id>/move`` keeps
        them in step, but cards moved *before* that check existed were never
        repaired, so they sat in "Finished" while still claiming to be
        ``open`` and the board rendered the wrong badge.

        The decision comes from :func:`move_check.reconcile_status`, the same
        rule a move applies, so an unrecognised column changes nothing and
        finished work is never silently reopened.
        """
        repaired = 0
        for card in self._cards.values():
            frame = self._frames.get(card.frame_id)
            if frame is None:
                continue
            decision = reconcile_status(card, frame.title)
            if decision.status_changed and decision.status in VALID_STATUSES:
                card.status = decision.status
                repaired += 1
        return repaired

    def _detach_card(self, card_id: str) -> bool:
        """Remove ``card_id`` from the board and reparent its children.

        A child's ``parent_id`` names a card, so deleting that card without
        touching the children leaves every one of them pointing at an id that
        can never be resolved: the card renders, but the tree view cannot
        expand it and it can never be selected through its parent.  Children
        therefore inherit the deleted card's own ``parent_id`` -- the branch
        closes up, exactly as the card's issue asks -- and a card that was at
        the top level hands its children an empty parent, lifting them there.

        Returns ``True`` when the card existed.  The caller saves.
        """
        card = self._cards.pop(card_id, None)
        if card is None:
            return False
        for child in self._cards.values():
            if child.parent_id == card_id:
                child.parent_id = card.parent_id
        return True

    def _repair_parent_ids(self) -> int:
        """Drop parent references that cannot resolve; return how many.

        Repair only what is provably broken.  A card whose parent is *missing*
        cannot say where it belonged, so it is lifted to the top level rather
        than guessed at -- the deleted card's own parent is not recorded
        anywhere once the card is gone.  The same pass cuts a card that names
        itself, and any longer cycle, because a cycle makes the tree walk
        non-terminating.
        """
        repaired = 0
        for card in self._cards.values():
            if card.parent_id and card.parent_id not in self._cards:
                card.parent_id = ""
                repaired += 1

        # Break cycles: walk each chain, and cut the link that returns to a
        # card already seen on it.
        for card in self._cards.values():
            if not card.parent_id:
                continue
            seen = {card.id}
            current = card
            while current.parent_id:
                nxt = self._cards.get(current.parent_id)
                if nxt is None:
                    break
                if nxt.id in seen:
                    current.parent_id = ""
                    repaired += 1
                    break
                seen.add(nxt.id)
                current = nxt
        return repaired

    def _ensure_default_frame(self, exclude: str = "") -> Optional[Frame]:
        """Return the board's default (reserved) frame, promoting one if needed.

        Every card has to stay reachable from some frame, so a board without a
        reserved frame has nowhere to park cards when a frame is deleted.  A
        board that already has one keeps it.  A board that has none promotes
        its first frame -- skipping ``exclude``, which is the frame about to be
        deleted.  An empty board gets nothing: frames are created by the user.

        This mutates only in memory.  Callers that save right away (the delete
        path) persist the promotion; loading a board never does, so opening a
        file never rewrites it.
        """
        existing = self.get_reserved_frame()
        if existing is not None:
            return existing
        for frame_id in self._frame_order:
            if frame_id == exclude:
                continue
            frame = self._frames.get(frame_id)
            if frame is not None:
                frame.is_reserved = True
                return frame
        return None

    # ---- frames ------------------------------------------------------------
    def add_frame(self, frame: Frame) -> None:
        with self._lock:
            if frame.id not in self._frames:
                self._frame_order.append(frame.id)
            if frame.is_reserved:
                # Keep the invariant "at most one reserved frame per board".
                for other in self._frames.values():
                    if other.id != frame.id and other.is_reserved:
                        other.is_reserved = False
            self._frames[frame.id] = frame
            self._save()

    def reorder_frames(self, order: List[str]) -> None:
        with self._lock:
            if all(fid in self._frames for fid in order):
                self._frame_order = list(order)
            self._save()

    def get_frame(self, frame_id: str) -> Optional[Frame]:
        with self._lock:
            return self._frames.get(frame_id)

    def get_all_frames(self) -> List[Frame]:
        with self._lock:
            return [
                self._frames[fid] for fid in self._frame_order if fid in self._frames
            ]

    def update_frame(self, frame: Frame) -> None:
        with self._lock:
            if frame.id in self._frames:
                if frame.is_reserved:
                    # Only one frame per board may be reserved: reserve this
                    # one and release any other.
                    for other in self._frames.values():
                        if other.id != frame.id and other.is_reserved:
                            other.is_reserved = False
                self._frames[frame.id] = frame
                self._save()

    def get_reserved_frame(self) -> Optional[Frame]:
        """Return the board's reserved (undeletable) frame, if any."""
        with self._lock:
            for fid in self._frame_order:
                frame = self._frames.get(fid)
                if frame is not None and frame.is_reserved:
                    return frame
            return None

    def delete_frame(
        self, frame_id: str, dest_frame_id: Optional[str] = None
    ) -> bool:
        """Delete ``frame_id``, never deleting the default (reserved) frame.

        Every card must stay reachable from a frame, so this method can never
        leave a card behind in a column that no longer exists:

        * pass ``dest_frame_id`` to move the cards into that frame;
        * pass ``None`` and they fall back to the board's default (reserved)
          frame;
        * with no default frame at all the cards are deleted with the frame --
          the historical cascade, kept only for a board that never got a
          default frame.

        Returns ``False`` when the frame does not exist, when it is the
        default frame, or when ``dest_frame_id`` does not name a different,
        existing frame. Nothing is mutated in that case.
        """
        with self._lock:
            frame = self._frames.get(frame_id)
            if frame is None or frame.is_reserved:
                return False
            dest: Optional[Frame] = None
            if dest_frame_id is not None:
                dest = self._frames.get(dest_frame_id)
                if dest is None or dest.id == frame_id:
                    return False
            else:
                # No explicit destination: park the cards in the default frame
                # so deleting a column can never destroy them.  A legacy board
                # with no default frame promotes one here, skipping the frame
                # being deleted; ``_save()`` below persists that.
                fallback = self._ensure_default_frame(exclude=frame_id)
                if fallback is not None:
                    dest = fallback
            for card_id in list(frame.card_ids):
                card = self._cards.get(card_id)
                if dest is not None:
                    if card is not None:
                        card.frame_id = dest.id
                        if card.id not in dest.card_ids:
                            dest.card_ids.append(card.id)
                else:
                    self._detach_card(card_id)
            self._frames.pop(frame_id, None)
            if frame_id in self._frame_order:
                self._frame_order.remove(frame_id)
            self._save()
            return True

    # ---- cards -------------------------------------------------------------
    def add_card(self, card: Card, frame_id: str) -> None:
        with self._lock:
            self._cards[card.id] = card
            frame = self._frames.get(frame_id)
            if frame and card.id not in frame.card_ids:
                frame.card_ids.append(card.id)
            self._save()

    def get_card(self, card_id: str) -> Optional[Card]:
        with self._lock:
            return self._cards.get(card_id)

    def get_all_cards(self) -> List[Card]:
        with self._lock:
            return list(self._cards.values())

    def move_card(
        self, card_id: str, to_frame_id: str, index: Optional[int] = None
    ) -> bool:
        with self._lock:
            card = self._cards.get(card_id)
            if card is None:
                return False
            target = self._frames.get(to_frame_id)
            if target is None:
                return False
            source = self._frames.get(card.frame_id)
            if source is not None and card.id in source.card_ids:
                source.card_ids.remove(card.id)
            if index is None or index < 0 or index > len(target.card_ids):
                target.card_ids.append(card.id)
            else:
                target.card_ids.insert(index, card.id)
            card.frame_id = to_frame_id
            self._save()
            return True

    def get_cards_in_frame(self, frame_id: str) -> List[Card]:
        with self._lock:
            frame = self._frames.get(frame_id)
            if not frame:
                return []
            return [self._cards[cid] for cid in frame.card_ids if cid in self._cards]

    def update_card(self, card: Card) -> None:
        with self._lock:
            if card.id in self._cards:
                self._cards[card.id] = card
                self._save()

    def set_card_ready(self, card_id: str, ready: bool) -> Optional[Card]:
        """Set the card's "ready to be worked on" flag; return the card.

        Returns ``None`` when the card does not exist, so the caller can answer
        404 instead of reporting a change that never happened. The flag is
        stored on the card itself and therefore persists with the board file.
        """
        with self._lock:
            card = self._cards.get(card_id)
            if card is None:
                return None
            card.ready = bool(ready)
            card.updated_at = now_iso()
            self._save()
            return card

    def delete_card(self, card_id: str) -> None:
        with self._lock:
            if not self._detach_card(card_id):
                return
            for frame in self._frames.values():
                if card_id in frame.card_ids:
                    frame.card_ids.remove(card_id)
            self._save()

    # ---- external sync settings --------------------------------------------
    def get_sync_settings(self) -> Dict[str, bool]:
        """Copy of the per-system opt-in map (e.g. ``{"agent1": True}``)."""
        with self._lock:
            return dict(self._sync_settings)

    def set_sync_settings(self, settings: Any) -> None:
        """Replace the sync map and persist it to the board file.

        Non-dict input or non-bool entries are discarded (see
        :func:`_clean_sync_map`); the API layer does its own strict
        validation so users get a 400 for malformed payloads instead of
        silent dropping.
        """
        with self._lock:
            self._sync_settings = _clean_sync_map(settings)
            self._save()

    def sync_allowed(self, system: str) -> bool:
        """True when this board has opted in to syncing with ``system``."""
        with self._lock:
            return bool(self._sync_settings.get(system))
