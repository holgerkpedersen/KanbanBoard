from flask import (
    Blueprint,
    current_app,
    g,
    request,
    jsonify,
    make_response,
    Response,
)
from typing import Any, Dict, List
import uuid

from .store import BoardStore
from .models import Frame, Card
from .routes_cards import _get_kanban_sync, _should_sync
from .security import (
    validate_frame_title,
    apply_security_headers,
)


def current_store() -> BoardStore:
    """Return the BoardStore for this request.

    Prefers the per-request store bound on ``g`` by the app's
    ``before_request`` hook (which is what the multi-board switcher
    updates). Falls back to the bootstrap store passed in at blueprint
    construction time, so single-board tests keep working.
    """
    store = g.get("board_store")
    if store is not None:
        return store
    fallback = current_app.config.get("BOOTSTRAP_STORE")
    assert fallback is not None, "No BoardStore configured for this request"
    return fallback


def create_frame_blueprint(store: BoardStore) -> Blueprint:
    bp = Blueprint("frames", __name__)

    @bp.route("", methods=["POST"])
    def create_frame() -> Response:
        data: Dict[str, Any] = request.get_json(silent=True) or {}
        try:
            title = validate_frame_title(str(data.get("title", "")))
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        store = current_store()
        # The board's first frame becomes its default frame. A card must always
        # be reachable from some frame, so the frame cards fall back to when
        # another frame is deleted can never itself be deleted.
        is_default = not store.get_all_frames()
        frame = Frame(
            id=uuid.uuid4().hex, title=title, card_ids=[], is_reserved=is_default
        )
        store.add_frame(frame)
        resp = jsonify(frame.to_dict())
        resp.status_code = 201
        return apply_security_headers(resp)

    @bp.route("", methods=["GET"])
    def list_frames() -> Response:
        frames = current_store().get_all_frames()
        return apply_security_headers(
            jsonify([f.to_dict() for f in frames])
        )

    @bp.route("/board", methods=["GET"])
    def get_board() -> Response:
        store = current_store()
        frames = store.get_all_frames()
        board = []
        for f in frames:
            board.append(
                {
                    "id": f.id,
                    "title": f.title,
                    # The UI needs the flag to disable the delete control and
                    # to offer the reserved frame as the rescue destination.
                    # Without it every frame looks deletable.
                    "is_reserved": f.is_reserved,
                    "cards": [c.to_dict() for c in store.get_cards_in_frame(f.id)],
                }
            )
        return apply_security_headers(jsonify(board))

    @bp.route("/<frame_id>", methods=["GET"])
    def read_frame(frame_id: str) -> Response:
        frame = current_store().get_frame(frame_id)
        if frame is None:
            return jsonify({"error": "not found"}), 404
        return apply_security_headers(jsonify(frame.to_dict()))

    @bp.route("/<frame_id>", methods=["PUT"])
    def update_frame(frame_id: str) -> Response:
        store = current_store()
        frame = store.get_frame(frame_id)
        if frame is None:
            return jsonify({"error": "not found"}), 404
        data: Dict[str, Any] = request.get_json(silent=True) or {}
        if "title" in data:
            try:
                frame.title = validate_frame_title(str(data["title"]))
            except ValueError as exc:
                return jsonify({"error": str(exc)}), 400
        if "is_reserved" in data:
            if not isinstance(data["is_reserved"], bool):
                return jsonify({"error": "is_reserved must be a boolean"}), 400
            if not data["is_reserved"] and frame.is_reserved:
                # Refuse to *unreserve the last* reserved frame: the board must
                # always keep one undeletable parking column. Reserving another
                # frame releases this one automatically (see BoardStore).
                return jsonify(
                    {"error": "board must keep a reserved frame"}
                ), 409
            frame.is_reserved = data["is_reserved"]
        store.update_frame(frame)
        return apply_security_headers(jsonify(frame.to_dict()))

    @bp.route("/<frame_id>", methods=["DELETE"])
    def delete_frame(frame_id: str) -> Response:
        """Delete a frame without losing its cards.

        Query parameter ``move_to=<frame_id>`` names the frame the cards move
        into. It defaults to the board's default (reserved) frame, so a plain
        delete re-homes the cards instead of destroying them. The default
        frame itself can never be deleted, which guarantees that a fallback
        frame always exists.
        """
        store = current_store()
        frame = store.get_frame(frame_id)
        if frame is None:
            return jsonify({"error": "not found"}), 404
        if frame.is_reserved:
            return jsonify(
                {"error": "this frame is reserved and cannot be deleted"}
            ), 409
        move_to = request.args.get("move_to") or None
        if move_to is None:
            # Default to the reserved frame: the cards must stay reachable.
            fallback = store.get_reserved_frame()
            if fallback is None:
                # Legacy board with no reserved frame: the store promotes the
                # first remaining frame while deleting, so name that one here
                # to keep the Agent1 mirror in step with the rescue.
                remaining = [
                    f for f in store.get_all_frames() if f.id != frame_id
                ]
                fallback = remaining[0] if remaining else None
            if fallback is not None and fallback.id != frame_id:
                move_to = fallback.id
        if move_to is not None:
            dest = store.get_frame(move_to)
            if dest is None or dest.id == frame_id:
                return jsonify({"error": "invalid move_to frame"}), 400
        moved_ids = [cid for cid in frame.card_ids] if move_to is not None else []
        if not store.delete_frame(frame_id, dest_frame_id=move_to):
            return jsonify({"error": "delete failed"}), 409

        # Mirror the rescue into Agent1 so linked issues are reassigned to the
        # destination column instead of silently lingering in a column that no
        # longer exists. Only the cards that actually moved are sent, matching
        # the single-card move route.
        if moved_ids and _should_sync():
            kb = _get_kanban_sync()
            dest_frame = store.get_frame(move_to) if move_to else None
            if kb and dest_frame is not None:
                for cid in moved_ids:
                    card = store.get_card(cid)
                    if card is None:
                        continue
                    kb.enqueue({
                        "op": "card_move",
                        "source_id": card.id,
                        "payload": {
                            "frame_id": dest_frame.id,
                            "frame_title": dest_frame.title,
                            "status": card.status,
                        },
                    })

        resp = make_response("", 204)
        return apply_security_headers(resp)

    @bp.route("/reorder", methods=["POST"])
    def reorder_frames() -> Response:
        data: Dict[str, Any] = request.get_json(silent=True) or {}
        order = data.get("order")
        if not isinstance(order, list) or not all(
            isinstance(fid, str) for fid in order
        ):
            return jsonify({"error": "order required"}), 400
        current_store().reorder_frames(order)
        return apply_security_headers(jsonify({"ok": True}))

    @bp.route("/tree", methods=["GET"])
    def get_board_tree() -> Response:
        """Return the board as a card tree: each frame lists parent cards,
        and every parent carries its ``children`` list of direct child cards.

        Cards without a ``parent_id`` are treated as roots.  Child cards that
        also happen to have children are recursed automatically so the result
        is a proper n-ary tree (not just one level).

        A maximum depth of 50 prevents infinite recursion from circular
        parent_id references in corrupt board data.
        """
        MAX_TREE_DEPTH = 50

        store = current_store()
        all_cards: Dict[str, Card] = {c.id: c for c in store.get_all_cards()}

        def _build_tree(card_id: str, depth: int) -> Dict[str, Any]:
            if depth > MAX_TREE_DEPTH:
                return {"id": card_id, "title": "(truncated)", "children": []}
            card = all_cards[card_id]
            node: Dict[str, Any] = card.to_dict()
            children = [
                cid for cid, c in all_cards.items() if c.parent_id == card_id
            ]
            # Sort children by title for stable rendering.
            children.sort(key=lambda cid: (all_cards[cid].title or "").lower())
            node["children"] = [_build_tree(cid, depth + 1) for cid in children]
            return node

        tree: List[Dict[str, Any]] = []
        for frame in store.get_all_frames():
            root_ids = [
                cid for cid in frame.card_ids
                if all_cards[cid].parent_id == "" or cid not in all_cards
            ]
            # Sort roots by title.
            root_ids.sort(key=lambda cid: (all_cards[cid].title or "").lower())
            tree.append({
                "frame_id": frame.id,
                "frame_title": frame.title,
                "parents": [_build_tree(cid, 1) for cid in root_ids],
            })

        return apply_security_headers(jsonify(tree))

    return bp
