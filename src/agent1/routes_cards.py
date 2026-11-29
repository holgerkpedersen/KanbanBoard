from flask import (
    Blueprint,
    current_app,
    g,
    request,
    jsonify,
    make_response,
    Response,
)
from typing import Any, Dict
import uuid

from .store import BoardStore
from .models import Card, now_iso, VALID_STATUSES
from .move_check import plan_move
from .security import (
    validate_card_title,
    validate_card_text,
    validate_card_system,
    apply_security_headers,
)


def _get_kanban_sync():
    """Lazy-load kanban_sync to avoid circular imports."""
    try:
        from . import kanban_sync  # type: ignore[import-not-found]
        return kanban_sync
    except ImportError:
        return None


def _parse_ready(value: Any) -> bool:
    """Validate the card's "ready to be worked on" flag.

    Only a strict JSON boolean is accepted. A truthy string like ``"false"``
    would silently mean *true*, so anything else is a 400 rather than a guess.
    """
    if not isinstance(value, bool):
        raise ValueError(f"ready must be true or false, got {value!r}")
    return value


def _card_is_integrated(card_id: str) -> bool:
    """True when the shared map links this card to an Agent1 issue.

    "Integrated" means the card and an Agent1 issue are one piece of work, as
    recorded in ``.card_id_map.json``. A missing sync module or an unreadable
    map answers ``False``: the guard must degrade to "not integrated" instead
    of failing the request, exactly like ``GET /api/cards/linked``.
    """
    kb = _get_kanban_sync()
    if kb is None:
        return False
    try:
        return card_id in kb.linked_card_ids()
    except Exception:  # noqa: BLE001 — a stale map must not 500 the board
        return False


#: Card fields a Ready (read-only) card freezes. Excluded on purpose:
#: ``ready`` itself (unticking is how the card is unlocked), ``updated_at``
#: and ``id``.
_LOCKED_FIELDS = ("title", "text", "system", "tags", "status", "frame_id", "parent_id")


def _content_signature(card: Card) -> tuple:
    """The card's editable content as a comparable value.

    A Ready card is read-only, but both editors POST *every* field on save, so
    "was this a change?" cannot be answered per-field. Comparing the whole
    signature lets an unchanged save through (it is an echo, not an edit) while
    refusing anything that would really alter the card.
    """
    return tuple(
        tuple(value) if isinstance(value := getattr(card, name, None), list) else value
        for name in _LOCKED_FIELDS
    )


def _proposed_signature(card: Card, changes: Dict[str, Any]) -> tuple:
    """The signature the card *would* have once ``changes`` are applied."""
    values = {name: changes.get(name, getattr(card, name, None)) for name in _LOCKED_FIELDS}
    return tuple(
        tuple(value) if isinstance(value, list) else value for value in values.values()
    )


def _locked_error(card: Card) -> Response:
    """409 response for an edit to a card that is Ready (read-only).

    Returns a complete response (headers *and* status) so every call site is a
    plain ``return _locked_error(card)``: wrapping the result again in
    ``apply_security_headers`` would hand it a tuple instead of a Response.
    """
    resp = jsonify({
        "error": (
            f'card {card.id} is Ready and read-only; untick Ready to change it '
            "(an integrated card keeps Ready)"
        )
    })
    resp.status_code = 409
    return apply_security_headers(resp)


def _dedupe_card_tags(tags: list[str]) -> list[str]:
    """De-duplicate card tags (case-insensitive, order preserved).

    Cards accumulate tags from the UI *and* from Agent1 sync emissions; the
    same tag must never appear twice on one card.  The de-dupe lives in
    ``kanban_sync`` (the shared writer); this is the thin route-side wrapper
    that keeps the import lazy — without the module the list passes through
    unchanged.
    """
    kb = _get_kanban_sync()
    if kb is None:
        return list(tags)
    return kb._dedupe_tags(tags)  # noqa: SLF001 — package-internal helper


def _should_sync() -> bool:
    """Return True when card operations should be synced to Agent1.

    Two independent gates must both pass (layered control):

    1. the process-level master switch ``KANBAN_SYNC_ENABLED``, resolved by
       ``kanban_sync.sync_enabled()`` — process environment first, then the
       repo ``.env`` file; and
    2. the *active board* has opted in to agent1 sync via its on-disk
       ``"sync"`` map — a per-board setting the user toggles in the UI.

    A board without the opt-in never emits card ops, so unlinked boards can't
    pollute Agent1's issue ledger or queue.

    Gate 1 MUST go through ``sync_enabled()`` and not read ``os.environ``
    directly. The app startup (``app.create_app``) and the inbound
    ``QueueProcessor`` both resolve the switch through that resolver, so an
    operator who flips it in ``.env`` gets a running sync pipeline. Reading
    only ``os.environ`` here made the Work button answer 409 "agent1 sync is
    not enabled for this board" while the checkbox was ticked — the message
    blamed gate 2, which was correctly set, and the card never reached Agent1.
    """
    kb = _get_kanban_sync()
    if kb is None:
        return False
    if not kb.sync_enabled():
        return False
    return current_store().sync_allowed("agent1")


def current_store() -> BoardStore:
    """Return the BoardStore for this request (per-request g-bound, with
    bootstrap fallback). See ``routes_frames.current_store``."""
    store = g.get("board_store")
    if store is not None:
        return store
    fallback = current_app.config.get("BOOTSTRAP_STORE")
    assert fallback is not None, "No BoardStore configured for this request"
    return fallback


def create_card_blueprint(store: BoardStore) -> Blueprint:
    bp = Blueprint("cards", __name__)

    @bp.route("", methods=["POST"])
    def create_card() -> Response:
        data: Dict[str, Any] = request.get_json(silent=True) or {}
        frame_id = data.get("frame_id")
        if not isinstance(frame_id, str):
            return jsonify({"error": "frame_id required"}), 400
        store = current_store()
        if store.get_frame(frame_id) is None:
            return jsonify({"error": "frame not found"}), 404
        try:
            title = validate_card_title(str(data.get("title", "")))
            text = validate_card_text(str(data.get("text", "")))
            system = validate_card_system(str(data.get("system", "")))
            raw_status = data.get("status", "open")
            if not isinstance(raw_status, str) or raw_status not in VALID_STATUSES:
                return jsonify({"error": f"invalid status: {raw_status!r}"}), 400
            ready = _parse_ready(data.get("ready", False))
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        raw_tags = data.get("tags", [])
        tags = _dedupe_card_tags(
            [str(t) for t in raw_tags] if isinstance(raw_tags, list) else []
        )
        parent_id = data.get("parent_id", "")
        if not isinstance(parent_id, str):
            parent_id = ""
        created = now_iso()
        card = Card(
            id=uuid.uuid4().hex,
            title=title,
            text=text,
            frame_id=frame_id,
            parent_id=parent_id,
            tags=tags,
            system=system,
            created_at=created,
            updated_at=created,
            status=raw_status,
            ready=ready,
        )
        store.add_card(card, frame_id)

        # Enqueue card creation to Agent1 if sync is enabled
        if _should_sync():
            kb = _get_kanban_sync()
            if kb:
                kb.enqueue({
                    "op": "card_create",
                    "source_id": card.id,
                    "payload": card.to_dict(),
                })

        resp = jsonify(card.to_dict())
        resp.status_code = 201
        return apply_security_headers(resp)

    @bp.route("", methods=["GET"])
    def list_cards() -> Response:
        cards = current_store().get_all_cards()
        return apply_security_headers(jsonify([c.to_dict() for c in cards]))

    @bp.route("/linked", methods=["GET"])
    def linked_cards() -> Response:
        """Card ids that are integrated with an Agent1 issue.

        Read-only view of the shared ``.card_id_map.json`` — no writes, no
        schema changes, so it cannot affect the sync pipeline.  When the sync
        module is unavailable the answer is "nothing is linked".
        """
        kb = _get_kanban_sync()
        ids: list[str] = []
        if kb is not None:
            try:
                ids = sorted(kb.linked_card_ids())
            except Exception:  # noqa: BLE001 — endpoint must never 500 on a stale map
                ids = []
        return apply_security_headers(jsonify({"card_ids": ids}))

    @bp.route("/<card_id>", methods=["GET"])
    def read_card(card_id: str) -> Response:
        card = current_store().get_card(card_id)
        if card is None:
            return jsonify({"error": "not found"}), 404
        return apply_security_headers(jsonify(card.to_dict()))

    @bp.route("/<card_id>", methods=["PUT"])
    def update_card_endpoint(card_id: str) -> Response:
        store = current_store()
        card = store.get_card(card_id)
        if card is None:
            return jsonify({"error": "not found"}), 404
        data: Dict[str, Any] = request.get_json(silent=True) or {}
        # Validate first, apply second. A Ready (read-only) card must be refused
        # *before* any field is written, otherwise a locked card would be half
        # updated by the time the refusal is decided.
        changes: Dict[str, Any] = {}
        if "title" in data:
            try:
                changes["title"] = validate_card_title(str(data["title"]))
            except ValueError as exc:
                return jsonify({"error": str(exc)}), 400
        if "text" in data:
            try:
                changes["text"] = validate_card_text(str(data["text"]))
            except ValueError as exc:
                return jsonify({"error": str(exc)}), 400
        if "system" in data:
            try:
                changes["system"] = validate_card_system(str(data["system"]))
            except ValueError as exc:
                return jsonify({"error": str(exc)}), 400
        if "tags" in data:
            raw_tags = data["tags"]
            changes["tags"] = _dedupe_card_tags(
                [str(t) for t in raw_tags] if isinstance(raw_tags, list) else []
            )
        if "status" in data:
            new_status = str(data["status"])
            if new_status not in VALID_STATUSES:
                return jsonify({"error": f"invalid status: {new_status!r}"}), 400
            changes["status"] = new_status
        if "frame_id" in data:
            fid = str(data["frame_id"])
            if store.get_frame(fid) is None:
                return jsonify({"error": "frame not found"}), 404
            changes["frame_id"] = fid
        if "parent_id" in data:
            pid = str(data["parent_id"])
            # Validate that the parent exists (empty string means no parent).
            if pid and store.get_card(pid) is None:
                return jsonify({"error": f"parent not found: {pid}"}), 404
            changes["parent_id"] = pid
        new_ready: bool | None = None
        if "ready" in data:
            try:
                new_ready = _parse_ready(data["ready"])
            except ValueError as exc:
                return jsonify({"error": str(exc)}), 400

        # --- the Ready lock -------------------------------------------------
        # Ready is the user's go-ahead, and a card that is being built must not
        # change underneath the work. Both editors submit every field on save,
        # so an identical re-send is accepted (an echo, not an edit); anything
        # that really differs is refused.
        if card.ready and _proposed_signature(card, changes) != _content_signature(card):
            return _locked_error(card)
        # An integrated card is shared with an Agent1 issue, so its approval is
        # pinned on: unticking it would stall the work the link represents.
        if new_ready is False and card.ready and _card_is_integrated(card.id):
            return apply_security_headers(
                jsonify({
                    "error": (
                        f"card {card.id} is integrated with an Agent1 issue; "
                        "Ready cannot be turned off"
                    )
                })
            ), 409

        # A save that changes nothing is an echo, not an edit: both editors send
        # every field at once, so re-sending them untouched must not bump the
        # timestamp or push a pointless update to Agent1.
        unchanged = (
            _proposed_signature(card, changes) == _content_signature(card)
            and (new_ready is None or new_ready == card.ready)
        )
        if unchanged:
            return apply_security_headers(jsonify(card.to_dict()))

        for name, value in changes.items():
            setattr(card, name, value)
        if new_ready is not None:
            card.ready = new_ready
        # Any accepted update refreshes the card's updated_at timestamp.
        card.updated_at = now_iso()
        store.update_card(card)

        # Enqueue card update to Agent1 if sync is enabled
        if _should_sync():
            kb = _get_kanban_sync()
            if kb:
                kb.enqueue({
                    "op": "card_update",
                    "source_id": card.id,
                    "payload": card.to_dict(),
                })

        return apply_security_headers(jsonify(card.to_dict()))

    @bp.route("/<card_id>/work", methods=["POST"])
    def work_card(card_id: str) -> Response:
        """Hand a card to Agent1 for execution (the board's Work button).

        Only queues a ``card_work`` request; Agent1 decides whether and how to
        act on it. Fails closed: without the sync opt-in nothing is queued.
        """
        store = current_store()
        card = store.get_card(card_id)
        if card is None:
            return jsonify({"error": "not found"}), 404
        # Pipeline diagnostics come first: "sync is off" and "this board never
        # opted in" describe whether work *can* be queued at all, so they must
        # not be masked by a readiness problem the user would fix in vain.
        if not _should_sync():
            return apply_security_headers(
                jsonify({"error": "agent1 sync is not enabled for this board"})
            ), 409
        kb = _get_kanban_sync()
        if kb is None:
            return apply_security_headers(
                jsonify({"error": "agent1 sync module unavailable"})
            ), 503
        # "Ready" is the user's go-ahead. Working an unapproved card would hand
        # Agent1 a draft, so it is refused here — the board says why instead of
        # silently queueing nothing.
        if not card.ready:
            return apply_security_headers(
                jsonify({
                    "error": (
                        f'card {card_id} is not ready to be worked on yet '
                        "(tick Ready on the card first)"
                    )
                })
            ), 409
        frame = store.get_frame(card.frame_id)
        kb.enqueue({
            "op": "card_work",
            "source_id": card.id,
            "payload": {
                "card_id": card.id,
                "title": card.title,
                "text": card.text,
                "status": card.status,
                "ready": card.ready,
                "frame_title": frame.title if frame is not None else "",
            },
        })
        resp = jsonify({"queued": True, "card_id": card.id})
        resp.status_code = 202
        return apply_security_headers(resp)

    @bp.route("/<card_id>/ready", methods=["POST"])
    def set_card_ready(card_id: str) -> Response:
        """Tick or untick a card's "ready to be worked on" flag.

        A dedicated endpoint (instead of only a field on PUT) because this is a
        one-click toggle on the card: it must not rewrite the description, and
        it must report a change that did not happen as an error rather than as
        success. The change is mirrored to Agent1 like any other card edit, so
        the issue side sees the same approval the board shows.
        """
        data: Dict[str, Any] = request.get_json(silent=True) or {}
        try:
            ready = _parse_ready(data.get("ready"))
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

        # An integrated card belongs to an Agent1 issue as much as to the board,
        # so its approval is pinned on: turning Ready off would revoke the
        # go-ahead the integration is acting on. Ticking it on stays allowed.
        existing = current_store().get_card(card_id)
        if not ready and existing is not None and existing.ready and _card_is_integrated(card_id):
            return apply_security_headers(
                jsonify({
                    "error": (
                        f"card {card_id} is integrated with an Agent1 issue; "
                        "Ready cannot be turned off"
                    )
                })
            ), 409

        card = current_store().set_card_ready(card_id, ready)
        if card is None:
            return jsonify({"error": "not found"}), 404

        if _should_sync():
            kb = _get_kanban_sync()
            if kb:
                kb.enqueue({
                    "op": "card_update",
                    "source_id": card.id,
                    "payload": card.to_dict(),
                })

        return apply_security_headers(jsonify(card.to_dict()))

    @bp.route("/<card_id>", methods=["DELETE"])
    def delete_card_endpoint(card_id: str) -> Response:
        if current_store().get_card(card_id) is None:
            return jsonify({"error": "not found"}), 404
        store = current_store()
        card = store.get_card(card_id)
        # A Ready card is being built or is already integrated: deleting it
        # would pull the work out from under Agent1. Untick Ready first.
        if card.ready:
            return _locked_error(card)

        store.delete_card(card_id)

        # Enqueue card deletion to Agent1 if sync is enabled
        if _should_sync():
            kb = _get_kanban_sync()
            if kb:
                kb.enqueue({
                    "op": "card_delete",
                    "source_id": card.id,
                    "payload": {"frame_id": card.frame_id},
                })

        resp = make_response("", 204)
        return apply_security_headers(resp)

    @bp.route("/<card_id>/move", methods=["POST"])
    def move_card(card_id: str) -> Response:
        store = current_store()
        card = store.get_card(card_id)
        if card is None:
            return jsonify({"error": "not found"}), 404
        # A Ready card is read-only, and the column is part of its content: a
        # card must not change column while it is being built. A move to the
        # column it already sits in changes nothing, so it stays allowed.
        target = (request.get_json(silent=True) or {}).get("frame_id")
        if card.ready and target != card.frame_id:
            return _locked_error(card)
        data: Dict[str, Any] = request.get_json(silent=True) or {}
        fid = data.get("frame_id")
        moved_frame = store.get_frame(fid) if isinstance(fid, str) else None
        if moved_frame is None:
            return jsonify({"error": "invalid frame"}), 400
        index = data.get("index")
        index = index if isinstance(index, int) else None
        # A move counts as a change to the card: refresh updated_at. The
        # store's move_card looks up this same card object and persists it.
        card.updated_at = now_iso()

        # Verify (and repair) the card's own status against the destination
        # column *before* the move is reported.  A card's frame says where it
        # is and its status says where it is in the workflow; nothing used to
        # keep the two in step, so a card dragged to "Finished" still claimed
        # to be "open".  The decision is advisory — it is applied to the card
        # but a questionable move is never refused.
        coach = plan_move(card, moved_frame.title)
        if coach.status_changed:
            card.status = coach.status

        if not store.move_card(card_id, fid, index):
            return jsonify({"error": "move failed"}), 400

        # Read the card back rather than trusting the request: a move that did
        # not take effect must not be reported as success.
        verified = store.get_card(card_id)
        if verified is None or verified.frame_id != fid:
            return jsonify({"error": "move verification failed"}), 409

        # Enqueue card move to Agent1 if sync is enabled.
        # The frame *title* travels with the opaque frame id: Agent1 maps a
        # column to an issue status by name ("Finished" -> resolved), and a
        # uuid can never be looked up in that table.  Sending only the id made
        # every move fall back to "open".
        if _should_sync():
            kb = _get_kanban_sync()
            if kb:
                kb.enqueue({
                    "op": "card_move",
                    "source_id": card.id,
                    "payload": {
                        "frame_id": fid,
                        "frame_title": moved_frame.title,
                        "status": card.status,
                    },
                })

        body = card.to_dict()
        body["verified"] = True
        body["coach"] = coach.to_dict()
        return apply_security_headers(jsonify(body))

    return bp
