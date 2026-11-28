"""Prune unusable entries from the shared issue↔card id map.

``.card_id_map.json`` is shared with Agent1 and stores every pair twice
(``issue→card`` and ``card→issue``).  It grew to 756 entries, 618 of them
junk, because a test run used the *live* map while running from a pytest
temp directory.  The junk keys look like::

    iss-best-effort-except-C__Users_Holger_AppData_Local_Temp_pytest_...  =>  <real card id>

A third of the map was noise, and it was not harmless noise: the dashboard
decides a card is "integrated" by asking whether the *value* looks like an
issue id (see ``kanban_sync.linked_card_ids``).  A junk key holding a real
card id as its value therefore reported that card as linked to an issue that
does not exist.

Two rules, both deliberately narrow — an entry is dropped only when it is
provably unusable, because silently unlinking a real pair is far worse than
leaving a junk one:

1. **A pytest temp path.**  A side containing a Windows/Linux temp directory
   or a ``pytest_of`` run marker can never be a real issue or card id.
2. **A side that is neither id shape.**  A real pair is one card id (32 hex
   chars) against one issue id (``iss-`` prefix).  The ``i-1`` placeholder
   that ended up as 23 entries' counterpart fails this.

Dropping is symmetric: both directions of a pair go together, so
``resolve_id`` never returns a half of a pair that no longer exists.
"""
from __future__ import annotations

import json
import re
import shutil
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

# The path is read off the module at call time, never imported by value:
# ``kanban_sync.CARD_ID_MAP_PATH`` is derived at import from a *relative*
# ``DATA_DIR``, and both tests and callers redirect it with monkeypatch.
# ``from .kanban_sync import CARD_ID_MAP_PATH`` would bind the original Path
# forever, which is how a pruner can silently rewrite the live shared map.
from . import kanban_sync

ISSUE_ID_PREFIX = kanban_sync.ISSUE_ID_PREFIX

#: A real card id is a UUID4 hex string — exactly what ``uuid.uuid4().hex``
#: yields and what every board file stores.
_CARD_ID_RE = re.compile(r"\A[0-9a-f]{32}\Z", re.IGNORECASE)

#: A pytest run leaves its rootdir in the generated id.  ``pytest_of`` is the
#: marker seen in the polluted map; the temp-dir patterns cover the rest.
_TEMP_PATH_RE = re.compile(
    r"C__Users|AppData|[\\/]Temp[\\/]|[\\/]tmp[\\/]|pytest_of|_Temp_",
    re.IGNORECASE,
)


def _looks_like_card(value: str) -> bool:
    return bool(_CARD_ID_RE.match(value))


def _looks_like_issue(value: str) -> bool:
    return value.startswith(ISSUE_ID_PREFIX)


def _has_temp_path(value: str) -> bool:
    return bool(_TEMP_PATH_RE.search(value))


def is_usable_pair(key: str, value: str) -> bool:
    """True when this map entry can be trusted as an issue↔card link.

    Both sides must be non-empty strings and one side must look like a card
    id while the other looks like an issue id.  Anything that carries a pytest
    temp path is rejected first, so the reason is reported clearly.
    """
    if not isinstance(key, str) or not isinstance(value, str):
        return False
    if not key or not value:
        return False
    if _has_temp_path(key) or _has_temp_path(value):
        return False
    card_side = _looks_like_card(key) or _looks_like_card(value)
    issue_side = _looks_like_issue(key) or _looks_like_issue(value)
    return card_side and issue_side


@dataclass
class PruneResult:
    """Outcome of one prune, whether or not it wrote anything."""

    kept: int = 0
    removed: int = 0
    backup: Path | None = None
    dropped_keys: list[str] = field(default_factory=list)


def partition_id_map(
    mapping: dict[str, Any],
) -> tuple[dict[str, str], list[str]]:
    """Split ``mapping`` into the entries to keep and the keys to drop.

    Pure: it never touches disk, so the dry run and the real run agree by
    construction.
    """
    keep: dict[str, str] = {}
    dropped: list[str] = []
    for key, value in mapping.items():
        if is_usable_pair(key, value):
            keep[key] = value
        else:
            dropped.append(key)

    # Symmetry guard: if a kept entry points at a key we dropped, the pair is
    # broken, so drop the kept half too rather than leave a dangling link.
    dropped_set = set(dropped)
    for key in list(keep):
        if keep[key] in dropped_set:
            del keep[key]
            dropped.append(key)
    return keep, dropped


def _read_map(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}
    return data if isinstance(data, dict) else {}


def prune_id_map(*, dry_run: bool = True, path: Path | None = None) -> PruneResult:
    """Drop unusable entries from the id map, backing it up first.

    ``dry_run`` (the CLI default) reports what *would* change and leaves the
    file byte-identical.  A real run copies the map to a timestamped
    ``.bak-prune-*`` sibling before replacing it, so ``resolve_id`` can be
    restored by moving the backup back — see the tests.
    """
    target = path if path is not None else kanban_sync.CARD_ID_MAP_PATH
    mapping = _read_map(target)
    keep, dropped = partition_id_map(mapping)

    result = PruneResult(
        kept=len(keep), removed=len(dropped), dropped_keys=dropped[:20]
    )
    if not dropped:
        return result
    if dry_run:
        return result

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = target.with_name(f"{target.name}.bak-prune-{stamp}")
    shutil.copy2(target, backup)
    result.backup = backup

    # Same atomic-replace contract as the normal writer: a unique temp file
    # then ``os.replace``, so a reader never sees a half-written map.
    tmp = target.with_name(f"{target.name}.{stamp}.prune.tmp")
    tmp.write_text(json.dumps(keep, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(target)
    return result


def main() -> int:
    """CLI: ``python -m src.agent1.id_map_maintenance [--apply]``."""
    import argparse

    parser = argparse.ArgumentParser(
        description="Prune pytest junk and placeholder pairs from .card_id_map.json"
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="write the pruned map (default: report only, change nothing)",
    )
    args = parser.parse_args()

    result = prune_id_map(dry_run=not args.apply)
    print(
        f"kept={result.kept} removed={result.removed} "
        f"path={kanban_sync.CARD_ID_MAP_PATH}"
    )
    for key in result.dropped_keys:
        print(f"  drop {key[:100]}")
    if result.removed > len(result.dropped_keys):
        print(f"  ... and {result.removed - len(result.dropped_keys)} more")
    if args.apply:
        print(f"backup: {result.backup}" if result.backup else "nothing to prune")
    else:
        print("dry run — pass --apply to write")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
