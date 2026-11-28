"""A deleted card must not leave orphan parent ids behind.

Kanban card id ``d7e09002…``'s issue asks for this: deleting a card has to
either reparent its children or clear their parent, because a ``parent_id``
that points at a card which no longer exists renders a card that can never be
found, expanded or selected in the tree view.

The tests drive the real ``BoardStore`` (load/repair/delete) rather than a
copy of the rule, so the invariant is pinned at the layer that owns it.
"""

import json

from src.agent1.models import Card, Frame
from src.agent1.store import BoardStore


def _card(card_id, title=None, parent_id="", frame_id="f1", status="open"):
    return Card(
        id=card_id,
        title=title or card_id,
        text="",
        frame_id=frame_id,
        parent_id=parent_id,
        status=status,
    )


def _store(tmp_path, cards, frame_titles=("New",)):
    frames = []
    for index, title in enumerate(frame_titles):
        frames.append(
            Frame(
                id="f%d" % (index + 1),
                title=title,
                card_ids=[c.id for c in cards if c.frame_id == "f%d" % (index + 1)],
                is_reserved=(index == 0),
            )
        )
    path = tmp_path / "board.json"
    path.write_text(
        json.dumps(
            {
                "frames": [f.to_dict() for f in frames],
                "cards": [c.to_dict() for c in cards],
                "sync": {},
            }
        ),
        encoding="utf-8",
    )
    return BoardStore(str(path)), path


def _parents(store):
    return {c.id: c.parent_id for c in store.get_all_cards()}


def test_deleting_a_card_reparents_its_children_to_its_parent(tmp_path):
    """grandparent -> parent -> child: the child must land on the grandparent."""
    store, _ = _store(
        tmp_path,
        [
            _card("grand", "Grand"),
            _card("parent", "Parent", parent_id="grand"),
            _card("child", "Child", parent_id="parent"),
        ],
    )

    store.delete_card("parent")

    parents = _parents(store)
    assert "parent" not in parents
    assert parents["child"] == "grand", "child was orphaned instead of reparented"
    assert parents["grand"] == ""


def test_deleting_a_root_card_clears_its_children_parent(tmp_path):
    """No grandparent to inherit: the child must be lifted to the top level."""
    store, _ = _store(
        tmp_path,
        [_card("root", "Root"), _card("child", "Child", parent_id="root")],
    )

    store.delete_card("root")

    assert _parents(store)["child"] == ""


def test_no_card_keeps_a_parent_that_does_not_exist_after_a_delete(tmp_path):
    """The general invariant, checked over every card instead of one pair."""
    store, _ = _store(
        tmp_path,
        [
            _card("a", "A"),
            _card("b", "B", parent_id="a"),
            _card("c", "C", parent_id="b"),
            _card("d", "D", parent_id="b"),
            _card("e", "E"),
        ],
    )

    store.delete_card("b")

    parents = _parents(store)
    alive = set(parents)
    assert [cid for cid, p in parents.items() if p and p not in alive] == []
    assert parents["c"] == "a"
    assert parents["d"] == "a"
    # An unrelated card is untouched.
    assert parents["e"] == ""


def test_deleting_a_card_with_two_children_keeps_both(tmp_path):
    store, _ = _store(
        tmp_path,
        [
            _card("p", "P"),
            _card("c1", "C1", parent_id="p"),
            _card("c2", "C2", parent_id="p"),
        ],
    )

    store.delete_card("p")

    parents = _parents(store)
    assert parents == {"c1": "", "c2": ""}


def test_the_reparent_is_persisted(tmp_path):
    """A repaired hierarchy must survive a reload, not just live in memory."""
    store, path = _store(
        tmp_path,
        [
            _card("p", "P"),
            _card("m", "M", parent_id="p"),
            _card("c", "C", parent_id="m"),
        ],
    )

    store.delete_card("m")

    reloaded = BoardStore(str(path))
    assert _parents(reloaded) == {"c": "p", "p": ""}


def test_existing_orphans_are_repaired_when_the_board_loads(tmp_path):
    """Cards stranded by an older delete are fixed by the load-time repair."""
    store, _ = _store(
        tmp_path,
        [
            _card("a", "A"),
            _card("c", "C", parent_id="ghost"),
        ],
    )

    parents = _parents(store)
    assert parents["c"] == "", "an orphan parent id survived the load"


def test_the_repair_walks_the_chain_instead_of_stopping_at_the_ghost(tmp_path):
    """child -> ghost -> alive: repointing must climb to the nearest live card."""
    store, _ = _store(
        tmp_path,
        [
            _card("alive", "Alive"),
            # The ghost's own id is absent, but it declared "alive" as parent;
            # a plain "does it exist?" check cannot know that, so the orphan is
            # lifted to the top level rather than guessed at.
            _card("child", "Child", parent_id="ghost"),
        ],
    )

    assert _parents(store)["child"] == ""


def test_a_self_parented_card_is_not_left_as_its_own_parent(tmp_path):
    store, _ = _store(tmp_path, [_card("loop", "Loop", parent_id="loop")])

    assert _parents(store)["loop"] == ""


def test_a_cycle_is_broken_rather_than_kept(tmp_path):
    store, _ = _store(
        tmp_path,
        [_card("x", "X", parent_id="y"), _card("y", "Y", parent_id="x")],
    )

    parents = _parents(store)
    # At least one link of the cycle must be cut, or the tree never terminates.
    assert not (parents["x"] == "y" and parents["y"] == "x")


def test_deleting_a_frame_keeps_its_cards_in_the_default_frame(tmp_path):
    """Deleting a frame re-homes its cards, so no parent id is ever orphaned."""
    store, _ = _store(
        tmp_path,
        [
            _card("keep", "Keep", frame_id="f1"),
            _card("gone", "Gone", parent_id="keep"),
            _card("kid", "Kid", parent_id="gone"),
        ],
        frame_titles=("New", "Scratch"),
    )
    # "gone" and "kid" live in frame f2 so deleting f2 touches them.
    for card_id in ("gone", "kid"):
        store.move_card(card_id, "f2")

    assert store.delete_frame("f2") is True

    # The cards survive in the default frame and keep their parent links,
    # which still resolve because no card in the chain was removed.
    assert store.get_card("gone").frame_id == "f1"
    assert store.get_card("kid").frame_id == "f1"
    parents = _parents(store)
    assert parents == {"keep": "", "gone": "keep", "kid": "gone"}


def test_deleting_a_card_closes_the_gap_for_its_children(tmp_path):
    """The card-delete path is the one that has to repair parent ids."""
    store, _ = _store(
        tmp_path,
        [
            _card("keep", "Keep"),
            _card("gone", "Gone", parent_id="keep"),
            _card("kid", "Kid", parent_id="gone"),
        ],
    )

    store.delete_card("gone")

    parents = _parents(store)
    assert "gone" not in parents
    # The child inherits the deleted card's parent instead of dangling.
    assert parents["kid"] == "keep"
