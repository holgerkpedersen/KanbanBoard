"""Regression tests for pruning the shared issue↔card id map.

The shared ``.card_id_map.json`` accumulated 618 junk entries because a test
run wrote its own pytest temp directories into the *live* map: keys of the
shape ``iss-best-effort-except-C__Users_Holger_AppData_Local_Temp_pytest_...``
paired with a perfectly valid 32-hex card id.  ``linked_card_ids()`` then
reported cards as "integrated" on the dashboard because a *card id* is any
key whose value starts with ``iss-`` — those junk keys claimed real cards.

The pruner must therefore be conservative in one direction and strict in the
other:

* drop a pair only when it is provably unusable (a pytest temp path, or a
  side that is neither a card id nor an issue id — the ``i-1`` placeholder);
* never drop a well-formed pair, and never drop one side of a pair while
  keeping the other (``resolve_id`` is bidirectional).
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

from src.agent1 import id_map_maintenance as imm
from src.agent1 import kanban_sync as ks

CARD_A = "a" * 32
CARD_B = "b" * 32
ISSUE_A = f"iss-general-kanban_{CARD_A}"
ISSUE_B = f"iss-general-kanban_{CARD_B}"

JUNK_ISSUE = (
    "iss-best-effort-except-C__Users_Holger_AppData_Local_Temp_pytest_of_"
    "Holger_pytest_8515_test_collect"
)
JUNK_CARD = "c" * 32


@pytest.fixture(autouse=True)
def _isolate_id_map(monkeypatch, tmp_path):
    """Point every id-map path at ``tmp_path``.

    Both modules resolve the map through ``kanban_sync.CARD_ID_MAP_PATH`` at
    call time, so patching the attribute is enough — and without it these
    tests would rewrite the real shared map.
    """
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setattr(ks, "DATA_DIR", data)
    monkeypatch.setattr(ks, "CARD_ID_MAP_PATH", data / ".card_id_map.json")
    return data


def _write_map(data, mapping):
    path = data / ".card_id_map.json"
    path.write_text(json.dumps(mapping, indent=2) + "\n", encoding="utf-8")
    return path


def _mixed_map():
    """One well-formed pair, one pytest-temp pair, one placeholder pair."""
    return {
        ISSUE_A: CARD_A,
        CARD_A: ISSUE_A,
        ISSUE_B: CARD_B,
        CARD_B: ISSUE_B,
        JUNK_ISSUE: JUNK_CARD,
        JUNK_CARD: JUNK_ISSUE,
        "d" * 32: "i-1",  # placeholder value, one-sided
    }


def test_pytest_temp_pair_is_dropped_both_directions():
    keep, dropped = imm.partition_id_map(_mixed_map())

    assert JUNK_ISSUE not in keep
    assert JUNK_CARD not in keep
    assert JUNK_ISSUE in dropped
    assert JUNK_CARD in dropped


def test_placeholder_value_is_dropped():
    keep, dropped = imm.partition_id_map(_mixed_map())

    assert "d" * 32 not in keep
    assert "d" * 32 in dropped


def test_well_formed_pairs_survive():
    keep, _ = imm.partition_id_map(_mixed_map())

    assert keep == {ISSUE_A: CARD_A, CARD_A: ISSUE_A, ISSUE_B: CARD_B, CARD_B: ISSUE_B}


def test_drop_is_never_one_sided():
    """A junk key's counterpart must not be left behind as a dangling entry."""
    keep, _ = imm.partition_id_map(_mixed_map())

    for key, value in keep.items():
        assert value in keep, f"{key} => {value} left dangling"


def test_dry_run_does_not_touch_the_file(_isolate_id_map):
    path = _write_map(_isolate_id_map, _mixed_map())
    before = path.read_text(encoding="utf-8")

    result = imm.prune_id_map(dry_run=True)

    assert result.removed == 3
    assert result.kept == 4
    assert path.read_text(encoding="utf-8") == before
    assert not list(_isolate_id_map.glob(".card_id_map.json.bak-prune-*"))


def test_prune_writes_map_and_backup(_isolate_id_map):
    path = _write_map(_isolate_id_map, _mixed_map())

    result = imm.prune_id_map(dry_run=False)

    assert result.removed == 3
    assert result.backup is not None and result.backup.exists()
    assert json.loads(path.read_text(encoding="utf-8")) == {
        ISSUE_A: CARD_A,
        CARD_A: ISSUE_A,
        ISSUE_B: CARD_B,
        CARD_B: ISSUE_B,
    }
    # The backup is what makes the operation undoable.
    backup = json.loads(Path(result.backup).read_text(encoding="utf-8"))
    assert backup == _mixed_map()


def test_backup_is_restorable_through_the_real_resolver(_isolate_id_map):
    _write_map(_isolate_id_map, _mixed_map())
    result = imm.prune_id_map(dry_run=False)

    assert ks.resolve_id(ISSUE_A) == CARD_A

    Path(result.backup).replace(_isolate_id_map / ".card_id_map.json")
    assert ks.resolve_id(JUNK_ISSUE) == JUNK_CARD


def test_pruning_makes_linked_card_ids_stop_overclaiming(_isolate_id_map):
    """The visible bug: junk keys made real cards look integrated."""
    _write_map(_isolate_id_map, _mixed_map())

    assert ks.linked_card_ids() >= {CARD_A, CARD_B, JUNK_CARD}

    imm.prune_id_map(dry_run=False)

    assert ks.linked_card_ids() == {CARD_A, CARD_B}


def test_clean_map_is_a_no_op(_isolate_id_map):
    path = _write_map(_isolate_id_map, {ISSUE_A: CARD_A, CARD_A: ISSUE_A})
    result = imm.prune_id_map(dry_run=False)

    assert result.removed == 0
    assert result.backup is None
    assert json.loads(path.read_text(encoding="utf-8")) == {
        ISSUE_A: CARD_A,
        CARD_A: ISSUE_A,
    }


def test_missing_map_is_not_an_error(_isolate_id_map):
    result = imm.prune_id_map(dry_run=False)

    assert result.removed == 0
    assert result.kept == 0
