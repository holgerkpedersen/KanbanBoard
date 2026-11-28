"""Bidirectional Kanban ↔ Agent1 sync — disk-backed JSONL enqueueing (Kanban side).

When a change occurs in Kanban (card created, updated, moved), it is immediately
appended to the target Agent1 queue on disk. A background reader thread processes
queued messages when the Flask app runs.

Queue layout (one directory SHARED with Agent1, so both processes see the same
files)::

    <KANBAN_WORKING_DIR>/
        queue-agent1-to-kanban/   ← Agent1 writes here (Kanban reads)
        │   ├── messages.jsonl
        │   └── offset.txt        ← reader cursor only (see enqueue())
        queue-kanban-to-agent1/   ← Kanban writes here (Agent1 reads)
            ├── messages.jsonl
            └── offset.txt

``KANBAN_WORKING_DIR`` must resolve to the same path on both sides; Agent1
defaults to this checkout's ``data/`` directory.

Message format (one JSON object per line)::

    {seq, ts, op, source_id, target_ref, payload, retry_count, processed}
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict

from .models import VALID_STATUSES, now_iso
# The column → status table lives in one place (``move_check``) so the sync and
# the move route cannot disagree about what a column means.
from .move_check import column_status

logger = logging.getLogger(__name__)

# --- Queue paths ---------------------------------------------------------------

KANBAN_WORKING_DIR = os.environ.get("KANBAN_WORKING_DIR", "data")
DATA_DIR = Path(KANBAN_WORKING_DIR)

# Names describe the DIRECTION of travel, not the side that owns the file.
# The original "in"/"out" naming was a defect in itself: "queue-kanban-out"
# meant Agent1→Kanban on Agent1's side but Kanban→Agent1 here, so even with a
# shared root the two sides read and wrote different queues.
QUEUE_AGENT1_TO_KANBAN = DATA_DIR / "queue-agent1-to-kanban"   # Agent1 writes, we read
QUEUE_KANBAN_TO_AGENT1 = DATA_DIR / "queue-kanban-to-agent1"   # we write, Agent1 reads

# Must match Agent1's CARD_ID_MAP_PATH: one shared issue↔card mapping.
CARD_ID_MAP_PATH = DATA_DIR / ".card_id_map.json"

# --- Master switch --------------------------------------------------------------

_SYNC_ENV_VAR = "KANBAN_SYNC_ENABLED"
# Repo-root .env (the app runs with cwd == repo root; DATA_DIR is "data").
_ENV_FILE = DATA_DIR.parent / ".env"


def sync_enabled() -> bool:
    """Resolve the process-level sync master switch.

    Two layers, in priority order (the same resolution Agent1's bridge uses):

      1. the process environment (``KANBAN_SYNC_ENABLED``) — wins if set;
      2. the repo ``.env`` file — the documented place an operator flips the
         switch when the app is started by hand, a scheduler or a service
         wrapper that does not export variables.

    Reading only ``os.environ`` made the ``.env`` switch dead: the app booted
    with sync silently off, the Agent1→Kanban queue stopped draining, and
    resolved issues never moved their cards to Finished.

    A value is "on" when it is non-empty and not ``0``/``false``/``no``/``off``
    (case-insensitive). Any read failure means off — sync must fail closed.
    """
    raw = os.environ.get(_SYNC_ENV_VAR)
    if raw is None:
        try:
            for line in _ENV_FILE.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line.startswith("#"):
                    continue
                key, sep, value = line.partition("=")
                if sep and key.strip() == _SYNC_ENV_VAR:
                    raw = value.strip().strip("'\"")
                    break
        except OSError:
            return False
    if raw is None:
        return False
    return raw.strip().lower() not in ("", "0", "false", "no", "off")

_OFFSET_LOCKS: Dict[str, threading.Lock] = {}
_offset_locks_lock = threading.Lock()

# A message that fails this many times is moved to <queue_dir>/dead_letters/.
# Patchable at module level so tests can redirect the dead-letter directory.
MAX_RETRIES = 3
DEAD_LETTER_DIR: Path | None = None


def _seq_counter(queue_dir: Path) -> int:
    """Return next monotonically increasing sequence number for this queue."""
    # The writer's sequence counter lives in its OWN file (seq.txt).  It must
    # NOT be offset.txt: that file is the *reader's* cursor, and the reader is a
    # different process.  Sharing one file between "next seq" and "lines
    # consumed" meant every enqueue advanced the counterpart's cursor past the
    # line it had just written, so no message was ever delivered.
    return _read_int(queue_dir / "seq.txt") + 1


def _read_int(path: Path) -> int:
    """Read an integer from a counter file, tolerating a missing/garbled file."""
    try:
        return int(path.read_text(encoding="utf-8").strip())
    except (ValueError, OSError):
        return 0


def _seq_lock_for(queue_dir: Path) -> threading.Lock:
    """Get a per-queue lock for offset updates."""
    key = str(queue_dir)
    with _offset_locks_lock:
        if key not in _OFFSET_LOCKS:
            _OFFSET_LOCKS[key] = threading.Lock()
        return _OFFSET_LOCKS[key]


def enqueue(message: dict[str, Any], queue_dir: Path | None = None) -> int:
    """Append a single message to the target queue's messages.jsonl.

    Returns the sequence number assigned to this message.
    """
    if queue_dir is None:
        queue_dir = QUEUE_KANBAN_TO_AGENT1

    queue_dir.mkdir(parents=True, exist_ok=True)
    msg_file = queue_dir / "messages.jsonl"

    message["ts"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    message.setdefault("retry_count", 0)
    message.setdefault("processed", False)

    lock = _seq_lock_for(queue_dir)
    with lock:
        seq = _seq_counter(queue_dir)
        message["seq"] = seq

        line = json.dumps(message, ensure_ascii=False) + "\n"
        with open(msg_file, "a", encoding="utf-8") as f:
            f.write(line)
            f.flush()
            os.fsync(f.fileno())

        # Only the writer's own counter moves here; offset.txt is left to the
        # reader (read_queue/advance_offset) so a fresh message stays visible.
        (queue_dir / "seq.txt").write_text(str(seq), encoding="utf-8")

    logger.info("Enqueued [%s] seq=%d to %s", message.get("op"), seq, msg_file)
    return seq


# --- Issue ↔ Card ID mapping ---------------------------------------------------

def _load_id_map() -> dict[str, str]:
    """Load the issue↔card bidirectional mapping shared with Agent1.

    The filename must match Agent1's ``CARD_ID_MAP_PATH`` (``.card_id_map.json``)
    and both sides must resolve the same ``DATA_DIR`` — otherwise each side
    keeps a private mapping and issue_update/issue_resolve never match a card.
    """
    id_map_path = CARD_ID_MAP_PATH
    if id_map_path.exists():
        try:
            data = json.loads(id_map_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (json.JSONDecodeError, OSError):
            pass
    return {}


def _replace_id_map(tmp_name: str, id_map_path: Path) -> None:
    """Atomically replace the shared map, retrying transient Windows locks.

    ``os.replace`` is a rename (atomic on both NTFS and POSIX).  A short
    ``PermissionError`` here is a sharing violation from an antivirus/indexer
    that briefly opened the destination, so retry with backoff; a persistent
    failure propagates and the inbound message is retried later.
    """
    last: OSError | None = None
    for attempt in range(6):
        try:
            os.replace(tmp_name, id_map_path)
            return
        except PermissionError as exc:
            last = exc
            time.sleep(0.05 * (attempt + 1))
    if last is not None:
        raise last


#: Serialises writers inside this process.  Cross-process safety comes from the
#: unique temp file + atomic replace (Agent1's bridge writes the same map).
_ID_MAP_LOCK = threading.Lock()


def _save_id_map(mapping: dict[str, str]) -> None:
    """Save the shared issue↔card mapping atomically and concurrently safely.

    The old writer used a FIXED temp name (``.card_id_map.json.tmp``).  Two
    writers — the Agent1 bridge (which already uses a unique name) or a second
    Kanban process — made Windows refuse the second open with PermissionError.
    A unique temp file removes the shared name; the atomic replace keeps the
    map readable in full at every moment.
    """
    id_map_path = CARD_ID_MAP_PATH
    id_map_path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(mapping, indent=2, ensure_ascii=False) + "\n"
    with _ID_MAP_LOCK:
        fd, tmp_name = tempfile.mkstemp(
            prefix=id_map_path.name + ".", suffix=".tmp", dir=str(id_map_path.parent)
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            _replace_id_map(tmp_name, id_map_path)
        finally:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def link_ids(source_id: str, target_id: str) -> None:
    """Record a bidirectional ID pair and save it."""
    mapping = _load_id_map()
    mapping[source_id] = target_id
    mapping[target_id] = source_id  # reverse lookup
    _save_id_map(mapping)


def resolve_id(source_id: str) -> str | None:
    """Look up the counterpart ID for a known source ID."""
    mapping = _load_id_map()
    return mapping.get(source_id)


# Agent1 issue ids all start with this prefix (e.g. ``iss-general-kanban_<card>``).
# The id map is bidirectional, so the prefix is what tells an Agent1 issue id
# apart from a Kanban card id inside it.
ISSUE_ID_PREFIX = "iss-"


def linked_card_ids() -> set[str]:
    """Return the ids of Kanban cards that are linked to an Agent1 issue.

    The shared ``.card_id_map.json`` stores every pair twice (issue→card and
    card→issue), so a card id is any *key* whose value starts with
    ``ISSUE_ID_PREFIX``.  A missing, unreadable or malformed map yields an
    empty set: the caller must degrade to "nothing is integrated", never raise.
    """
    ids: set[str] = set()
    for key, value in _load_id_map().items():
        if isinstance(value, str) and value.startswith(ISSUE_ID_PREFIX):
            ids.add(key)
    return ids


# --- Issue → Card conversion ---------------------------------------------------

# Issue status → board frame *title*.  These are titles, not ids: a board is
# stored keyed by opaque frame ids, so every lookup has to go through
# ``_resolve_frame_id``.  The canonical seed boards start with "Ideas".
ISSUE_TO_FRAME = {
    "open": "Ideas",
    "planned": "Planned",
    "in-progress": "On-going",
    "reviewing": "Quality & Assurance",
    "resolved": "Finished",
    "wontfix": "Finished",
}

# Titles that mean the same frame on other boards, so the sync still lands
# somewhere sensible when a board was seeded with different labels.
FRAME_TITLE_ALIASES: dict[str, tuple[str, ...]] = {
    "Ideas": ("Ideas", "Issues", "Inbox", "Backlog"),
    "Planned": ("Planned", "To Do", "Todo"),
    "On-going": ("On-going", "Ongoing", "In Progress", "In-Progress"),
    "Quality & Assurance": ("Quality & Assurance", "Review", "Reviewing", "QA"),
    "Finished": ("Finished", "Done", "Resolved", "Complete"),
}


def _resolve_frame_id(store: Any, title: str) -> str | None:
    """Resolve a frame *title* (or a raw frame id) to the store's real frame id.

    Cards are stored against frame ids, so a hard-coded title can never be
    used directly.  Tries the exact title, then known aliases, and finally
    falls back to the board's first frame.

    The fallback is deliberate — a board whose author renamed the columns
    still has to receive synced cards somewhere — but it is also how a card
    lands in the *wrong* column with nothing said.  An issue that went
    ``in-progress`` on a board with no "On-going" column was filed into
    "Ideas", and the only symptom was a card whose column disagreed with its
    own status badge.  So the fallback warns: the return value is unchanged,
    but the reason a card sits where it does is now in the log.
    """
    frames = store.get_all_frames()
    if not frames:
        return None
    if any(f.id == title for f in frames):  # caller already passed an id
        return title
    for candidate in FRAME_TITLE_ALIASES.get(title, (title,)):
        for frame in frames:
            if frame.title.strip().lower() == candidate.strip().lower():
                return frame.id
    fallback = frames[0]
    logger.warning(
        "frame %r has no matching column on this board; falling back to the "
        "first frame %r (%s). Add a %r column to file these cards correctly.",
        title,
        fallback.title,
        fallback.id,
        title,
    )
    return fallback.id


def _status_of(issue: dict[str, Any]) -> str:
    """Extract an issue status from a payload, tolerating tag-only payloads."""
    status = issue.get("status")
    if isinstance(status, str) and status:
        return status
    for tag in issue.get("tags", []) or []:
        if isinstance(tag, str) and tag.startswith("[status:"):
            return tag[len("[status:"):-1]
    return "open"


def _board_status_for_issue(issue_status: str) -> str:
    """Translate an Agent1 issue status into the board's own status vocabulary.

    Agent1 says ``resolved``/``wontfix`` where the board says ``done``, so the
    status is derived through the destination column (``ISSUE_TO_FRAME`` ->
    ``column_status``) rather than copied across.  Anything the table has no
    opinion on falls back to ``open``, the same default ``Card`` carries.
    """
    implied = column_status(ISSUE_TO_FRAME.get(issue_status, "Ideas"))
    if implied:
        return implied
    return issue_status if issue_status in VALID_STATUSES else "open"


def _sync_card_to_issue_status(store: Any, card: Any, issue_status: str) -> bool:
    """Keep a card's status **and** column in step with one issue status.

    ``Card.status`` and ``Card.frame_id`` are two registrations of the same
    workflow state: the badge and the column the card sits in.  The update
    path rewrote the badge and left the card in its old frame, so an issue
    that went ``in-progress`` showed the right status while still sitting in
    "Ideas" — the drift this function closes.  Agent1 knows only the status,
    so the column is derived from it through ``ISSUE_TO_FRAME``, the same
    table the create and resolve paths already use.

    Returns True when the card changed.  Changing *both* in one place is the
    point: writing the status alone (the old behaviour) leaves the two
    registrations disagreeing, which is worse than moving neither.

    Three rules, so the sync cannot do something a user's drag is forbidden
    to do (see ``move_check.plan_move``):

    * a status with no column on this board makes no claim — nothing changes;
    * only a real *transition* moves a card.  A status echo (the issue still
      carries the status the card already shows) must not pull the card out
      of a column the user chose, so an unchanged status is a no-op;
    * finished work is never reopened by a status echo: a ``done`` card is
      left alone even when the issue still claims an earlier status, and the
      skip is logged rather than applied silently.

    ``card.status`` is read as the *pre-update* value: the caller must not
    overwrite it before calling.
    """
    if issue_status not in ISSUE_TO_FRAME:
        # No column exists for this status, so it carries no opinion about
        # where the card belongs. Also stops an unrecognised status from
        # being defaulted to "open" and silently reopening work.
        return False

    board_status = _board_status_for_issue(issue_status)
    previous = getattr(card, "status", "")
    if not board_status or board_status == previous:
        return False  # a status echo is not a move

    if previous == "done" and board_status != "done":
        logger.info(
            "issue_update: card %s is done; not reopening it for a status "
            "echo from %s",
            getattr(card, "id", "?"),
            issue_status,
        )
        return False

    target_title = ISSUE_TO_FRAME.get(issue_status)
    target_frame_id = _resolve_frame_id(store, target_title) if target_title else None
    card.status = board_status
    if target_frame_id and getattr(card, "frame_id", "") != target_frame_id:
        store.move_card(card.id, target_frame_id)
    return True


def issue_to_card_data(issue: dict[str, Any]) -> dict[str, Any]:
    """Convert an Agent1 issue dict into Kanban card payload data."""
    # Combine evidence and suggested_approach with a delimiter
    parts: list[str] = []
    if issue.get("evidence"):
        parts.append(issue["evidence"])
    if issue.get("suggested_approach"):
        parts.append(f"Approach:\n{issue['suggested_approach']}")

    text = "\n\n---\n".join(parts)

    # Build tags from category and severity
    tags: list[str] = [
        f"[{issue.get('category', 'general')}]",
        f"[severity:{issue.get('severity', 'low')}]",
        f"[status:{issue.get('status', 'open')}]",
    ]

    return {
        "title": issue["title"],
        "text": text,
        "tags": tags,
        # "harnessfix" is Agent1's Python package name, not an external system.
        # Stamping it here labelled every mirrored issue as a foreign system
        # (which the card purge now discards outright).  The authoring system
        # of a card built from an Agent1 issue is Agent1.
        "system": "Agent1",
        # Carried through so Kanban can nest this card under a parent card.
        "parent_id": issue.get("parent_id") or issue.get("parent_card_id") or "",
    }


# --- Card → Issue conversion ---------------------------------------------------

def card_to_issue_data(card: dict[str, Any]) -> dict[str, Any]:
    """Convert a Kanban card dict into Agent1 issue payload data."""
    text = card.get("text", "")
    evidence = ""
    suggested_approach = ""
    if "\n\n---\n" in text:
        evidence, _, suggested_approach = text.partition("\n\n---\n")
        suggested_approach = suggested_approach.lstrip()
    else:
        # No "evidence / approach" delimiter: the whole description is the
        # evidence. Without this the text was dropped on the floor, so a card
        # synced to Agent1 arrived with an empty issue body.
        evidence = text

    category = "general"
    severity = "low"
    status = "open"
    for tag in card.get("tags", []):
        if tag.startswith("[severity:"):
            severity = tag[len("[severity:"):-1]
        elif tag.startswith("[status:"):
            status = tag[len("[status:"):-1]
        elif tag.startswith("[") and tag.endswith("]") and ":" not in tag:
            category = tag[1:-1]

    return {
        "title": card["title"],
        "category": category,
        "severity": severity,
        "evidence": evidence,
        "suggested_approach": suggested_approach,
        "status": status,
        "tags": card.get("tags", []),
    }


# --- Apply functions (Kanban processes Agent1 inbound messages) ----------------

def _payload_of(msg: dict[str, Any], *, require_title: bool = False) -> dict[str, Any] | None:
    """Extract the inner issue payload, or ``None`` when the message is malformed.

    A queue file is external input: a truncated line or a bad producer can
    yield a non-dict payload or a missing title.  Returning ``None`` lets the
    caller reject the message as a failure (which routes it to the
    dead-letter directory) instead of raising out of the processor.
    """
    payload = msg.get("payload", msg)
    if not isinstance(payload, dict):
        return None
    if require_title and not str(payload.get("title", "")).strip():
        return None
    return payload


def _location_card_ids(msg: dict[str, Any]) -> list[str]:
    """Card ids named by ``kanban:<id>`` entries in the payload's locations."""
    issue = _payload_of(msg)
    if not isinstance(issue, dict):
        return []
    ids: list[str] = []
    for loc in (issue.get("locations") or []):
        if isinstance(loc, str) and loc.startswith("kanban:"):
            ids.append(loc.split(":", 1)[1])
    return ids


def _resolve_card_id_for_message(
    msg: dict[str, Any], store: Any = None
) -> tuple[str | None, str, str | None]:
    """Resolve the Kanban card id referenced by an issue message.

    Returns ``(card_id, origin, mapped_card_id)``.  ``origin`` tells the
    caller where the id came from:

    - ``"target_ref"``: an explicit Kanban card id supplied by the sender.
    - ``"map"``: a bidirectional issue↔card mapping entry.
    - ``"locations"``: a ``kanban:<id>`` location found in the payload.
    - ``"unmapped"``: no card id could be resolved.

    The origin is used to distinguish a permanent "untracked card" no-op
    from a loud anomaly where a mapped card should exist.

    When *store* is given, a map entry pointing at a card that no longer
    exists falls back to a live ``kanban:`` location instead of resolving to
    the dead id.  The id map outlives the cards it names — a duplicate-card
    repair deletes a mirror card but leaves the issue keyed to it — and a
    resolve that trusted the stale entry failed on every attempt until it was
    dead-lettered, while the issue's real card sat open on the board.
    """
    source_id = msg.get("source_id", "")
    target_ref = msg.get("target_ref", "")
    mapped_card_id = resolve_id(source_id) if source_id else None

    if target_ref:
        return target_ref, "target_ref", mapped_card_id

    location_ids = _location_card_ids(msg)

    if mapped_card_id:
        if store is not None and store.get_card(mapped_card_id) is None:
            for location_id in location_ids:
                if location_id != mapped_card_id and store.get_card(location_id) is not None:
                    logger.info(
                        "stale id map: source %s pointed at missing card %s; "
                        "using live location %s instead",
                        source_id,
                        mapped_card_id,
                        location_id,
                    )
                    return location_id, "locations", mapped_card_id
        return mapped_card_id, "map", mapped_card_id

    if location_ids:
        return location_ids[0], "locations", mapped_card_id

    return None, "unmapped", mapped_card_id


def _existing_card_for_create(msg: dict[str, Any], store: Any) -> str | None:
    """Return the card an ``issue_create`` already refers to, if any.

    Driven by the same sources as ``_resolve_card_id_for_message`` but checking
    that the card still EXISTS.  The payload ``locations`` matter: an issue
    created from a Kanban card carries ``kanban:<card id>``, and the mirror
    message Agent1 sends back must link that card instead of creating a second
    one.  The old create path only consulted the id map, so every issue that
    originated from a card was duplicated on the board.
    """
    source_id = msg.get("source_id", "")
    mapped = resolve_id(source_id) if source_id else None
    candidates: list[str] = [str(msg.get("target_ref") or "")]
    # ``locations`` before the map: an issue created FROM a card must link
    # that original card even if the map already points at a mirror/echo card
    # (the 2026-11-13 duplicate-card repair).  A missing location falls
    # through to the map.
    issue = _payload_of(msg) or {}
    for loc in issue.get("locations") or []:
        if isinstance(loc, str) and loc.startswith("kanban:"):
            candidates.append(loc.split(":", 1)[1])
    if mapped:
        candidates.append(str(mapped))
    for candidate in candidates:
        if candidate and store.get_card(candidate) is not None:
            return candidate
    return None


def _apply_issue_create(msg: dict[str, Any], store: Any) -> bool:
    """Create a Kanban card from an Agent1 issue CREATE message.

    ``msg`` is the full envelope (``{op, source_id, payload}``), not the
    inner payload: the issue id that we have to remember for later
    update/resolve messages lives on the envelope.
    """
    issue = _payload_of(msg, require_title=True)
    if issue is None:
        logger.warning("issue_create: malformed payload, ignoring: %r", msg.get("payload"))
        return False
    data = issue_to_card_data(issue)

    # Idempotency guard.  The id map is bidirectional, and Agent1's card→issue
    # apply path calls ``make_issue()``, which enqueues an ``issue_create``
    # straight back here.  Without this check that echo would add a *second*
    # card for the same issue; the second card maps to the same issue, so the
    # next poll would echo again and the board would grow without bound.
    # The payload's ``kanban:<id>`` location covers the common case where the
    # issue was created FROM an existing card: link that card, never clone it.
    source_id = msg.get("source_id", "") or issue.get("id", "")
    existing_card_id = _existing_card_for_create(msg, store)
    if existing_card_id:
        if source_id:
            link_ids(source_id, existing_card_id)
        logger.info(
            "issue_create: card %s already exists for issue %s, linked instead "
            "of creating an echo card",
            existing_card_id,
            source_id,
        )
        return True

    status = _status_of(issue)
    target_title = ISSUE_TO_FRAME.get(status, "Ideas")
    target_frame_id = _resolve_frame_id(store, target_title)
    if target_frame_id is None:
        logger.warning("issue_create: board has no frames, cannot place card")
        return False

    # Build card with proper tags
    tags = _dedupe_tags(
        # Drop any stale [status:...] tag: the status is a field on the card,
        # and a tag carrying it too renders the status twice on the board.  The
        # prefix is "[status:" — "[status:]" matches no tag at all.
        [t for t in data["tags"] if not t.startswith("[status:")]
    )
    from .models import Card
    import uuid
    # The card's status must agree with the column it is filed into.  Without
    # this the card kept the "open" default, so an issue filed as planned
    # landed in "Planned" while still claiming to be open — the same
    # column/status incoherence the move route guards against.
    card_status = _board_status_for_issue(status)
    card = Card(
        id=uuid.uuid4().hex,
        title=data["title"],
        text=data["text"],
        frame_id=target_frame_id,
        parent_id=str(data.get("parent_id") or ""),
        tags=tags,
        status=card_status,
        # Agent1 built this card from its own issue; "harnessfix" (the package
        # name) was the wrong label and the purge discards cards carrying it.
        system="Agent1",
    )

    # Record the ID mapping BEFORE adding the card.  The map is the only
    # idempotency key for a retried issue_create: if the write fails after the
    # card exists, the unconsumed message is retried and would add a duplicate
    # card every cycle.  Linking first makes a failed map write leave the
    # board untouched.  A stale map entry whose card was never added is
    # harmless — the next create sees store.get_card() is None and relinks.
    if source_id:
        link_ids(source_id, card.id)

    store.add_card(card, target_frame_id)

    logger.info("Applied issue_create: card %s for issue %s", card.id, source_id)
    return True


def _apply_issue_update(msg: dict[str, Any], store: Any) -> bool:
    """Update a Kanban card from an Agent1 issue UPDATE message.

    ``msg`` is the full envelope; the issue id used for lookup is on the
    envelope while the field values live in ``msg["payload"]``.
    """
    source_id = msg.get("source_id", "")
    target_ref = msg.get("target_ref", "")

    if not source_id and not target_ref:
        return False

    card_id, origin, mapped_card_id = _resolve_card_id_for_message(msg, store)

    if not card_id:
        if source_id:
            logger.info(
                "issue_update: untracked source %s has no card; treating as quiet no-op",
                source_id,
            )
            return True
        logger.warning(
            "issue_update: no matching card for source=%s, target=%s",
            source_id,
            target_ref,
        )
        return False

    card = store.get_card(card_id)
    if card is None:
        if origin == "target_ref":
            logger.warning("issue_update: card %s not found (target_ref=%s)", card_id, card_id)
            return False
        if origin == "map" or card_id == mapped_card_id:
            logger.warning(
                "issue_update: mapped card %s not found for source=%s",
                card_id,
                source_id,
            )
            return False
        logger.info(
            "issue_update: untracked card %s not found; treating as quiet no-op (source=%s)",
            card_id,
            source_id,
        )
        return True

    issue = _payload_of(msg)
    if issue is None:
        logger.warning("issue_update: malformed payload for source=%s, ignoring", source_id)
        return False
    data = issue_to_card_data(issue)
    updated = False

    if "title" in data and data["title"]:
        card.title = data["title"]
        updated = True
    if "text" in data:
        card.text = data["text"]
        updated = True
    if "parent_id" in data and data.get("parent_id") is not None:
        new_pid = str(data["parent_id"] or "")
        if new_pid and store.get_card(new_pid) is None:
            logger.warning("issue_update: parent not found: %s", new_pid)
        else:
            card.parent_id = new_pid
            updated = True

    new_status = _status_of(issue)
    if data.get("tags"):
        # Keep exactly one [status:...] trace tag, in the issue's vocabulary.
        tags = [t for t in (getattr(card, "tags", []) or []) if not t.startswith("[status:")]
        if new_status:
            tags.append(f"[status:{new_status}]")
        card.tags = _dedupe_tags(tags)
        updated = True
    # The status field drives the board, so it has to follow the issue too.
    # Setting only the tag left an updated issue reading "open" on its card.
    # Status AND column are updated together, in one place: they are two
    # registrations of one workflow state, so writing the badge alone leaves
    # the card claiming "in-progress" while sitting in "Ideas". The helper
    # reads ``card.status`` as the pre-update value, so it must run before
    # anything else overwrites the field — and it, not this function, decides
    # whether the status may change at all (an unchanged status is a no-op,
    # and finished work is never reopened).
    if new_status and _sync_card_to_issue_status(store, card, new_status):
        updated = True

    if updated:
        store.update_card(card)
        logger.info("Applied issue_update to card %s", card_id)

    return True


def _apply_issue_resolve(msg: dict[str, Any], store: Any) -> bool:
    """Resolve/wontfix an Agent1 issue → move the Kanban card to Finished."""
    source_id = msg.get("source_id", "")
    target_ref = msg.get("target_ref", "")

    if not source_id and not target_ref:
        return False

    card_id, origin, mapped_card_id = _resolve_card_id_for_message(msg, store)

    if not card_id:
        # A resolve for a source this board never created (no map entry, no
        # target_ref, no kanban: location) has no card to act on and can never
        # gain one by being retried. Resolve is an idempotent terminal op, so
        # the late/repeated echo of an issue that was never a card here is a
        # quiet no-op. A *mapped* card id landing in this branch means the
        # mapping points at nothing, which is a real anomaly and stays loud.
        if origin == "unmapped" and source_id:
            logger.info(
                "issue_resolve: untracked source %s has no card; treating as quiet no-op",
                source_id,
            )
            return True
        logger.warning(
            "%s: no matching card for source=%s, target=%s",
            msg.get("op", ""),
            source_id,
            target_ref,
        )
        return False

    card = store.get_card(card_id)
    if card is None:
        if origin == "target_ref":
            logger.warning("issue_resolve: card %s not found (target_ref=%s)", card_id, card_id)
            return False
        if origin == "map" or card_id == mapped_card_id:
            logger.warning(
                "issue_resolve: mapped card %s not found for source=%s",
                card_id,
                source_id,
            )
            return False
        logger.info(
            "issue_resolve: untracked card %s not found; treating as quiet no-op (source=%s)",
            card_id,
            source_id,
        )
        return True

    # Move to Finished. ``get_frame``/``move_card`` take a frame *id*, so the
    # title has to be resolved first — passing "Finished" directly silently
    # did nothing because no frame id equals that string.
    finished_frame_id = _resolve_frame_id(store, "Finished")
    if finished_frame_id is None:
        logger.warning("issue_resolve: board has no frames, cannot move card %s", card_id)
        return False

    if not store.move_card(card_id, finished_frame_id):
        logger.warning("issue_resolve: could not move card %s to Finished", card_id)
        return False

    # Keep exactly one [status:...] trace tag, in the issue's own vocabulary.
    tags = [t for t in (getattr(card, "tags", []) or []) if not t.startswith("[status:")]
    payload = msg.get("payload")
    disposition = payload.get("disposition", "resolved") if isinstance(payload, dict) else "resolved"
    tags.append(f"[status:{disposition}]")
    card.tags = _dedupe_tags(tags)
    # Moving the card to Finished is only half the story: ``move_card`` sets
    # ``frame_id`` and leaves ``status`` alone, so a resolved issue's card sat
    # in Finished still claiming to be open.  Closing work always means
    # ``done`` on this board, whatever Agent1 calls the disposition.
    card.status = _board_status_for_issue(disposition or "resolved")
    store.update_card(card)

    logger.info("Applied issue_resolve: moved card %s to Finished", card_id)
    return True


# --- Inbound processor ---------------------------------------------------------

def _dedupe_tags(tags: list[str]) -> list[str]:
    """Return *tags* with duplicates removed, order preserved.

    Cards accumulate trace tags (``[status:...]``, ``[op:...]``, ``[issue:...]``,
    ``[session:...]``, ``[source:...]``) on every sync emission; if a writer
    appends without checking, the same tag stacks up and the board renders it
    twice.  Matching is case-insensitive for text tags (the first spelling
    wins); non-string entries pass through untouched.
    """
    out: list[str] = []
    seen: set[str] = set()
    for t in tags:
        if isinstance(t, str):
            key = t.strip().lower()
            if key in seen:
                continue
            seen.add(key)
            out.append(t)
        else:
            # Non-string value (stray int/None from a malformed payload):
            # drop it — a card tag is a string by contract.
            continue
    return out


def _with_source(tags: list[str], source_id: str) -> list[str]:
    """Add the ``[source:<id>]`` tag that ties a child card to its work item."""
    if not source_id:
        return _dedupe_tags(list(tags))
    out = [t for t in tags if not t.startswith("[source:")]
    out.append(f"[source:{source_id}]")
    return _dedupe_tags(out)


def _find_child_by_source(store: Any, parent_id: str, source_id: str) -> Any:
    """The child card of *parent_id* already created for *source_id*, if any.

    Matched on the ``[source:<id>]`` tag written at creation time.  Returns
    ``None`` when *source_id* is empty (legacy senders), so an unstamped
    message keeps the original create-a-card behaviour.
    """
    if not source_id:
        return None
    marker = f"[source:{source_id}]"
    for card in store.get_all_cards():
        if getattr(card, "parent_id", "") != parent_id:
            continue
        if marker in (getattr(card, "tags", []) or []):
            return card
    return None


def _apply_child_card_create(msg: dict[str, Any], store: Any) -> bool:
    """Create a Kanban child card from an Agent1 child-card CREATE message.

    This is the Kanban-side half of the work-visibility bridge: Agent1 emits
    a ``child_card_create`` op carrying ``parent_id`` + a work summary, and the
    reader nests the resulting card under the parent via ``parent_id``.

    Best-effort and additive: a missing parent card, a missing frame, or a
    missing title is a quiet no-op (never raises into the queue processor,
    which would dead-letter the message).  The child card is created in the
    parent's own frame so the tree grouping stays consistent with the board's
    existing hierarchy.
    """
    payload = msg.get("payload")
    if payload is None or not isinstance(payload, dict):
        logger.warning("child_card_create: malformed payload, ignoring: %r", payload)
        return False

    parent_id = payload.get("parent_id")
    if not isinstance(parent_id, str) or not parent_id:
        logger.warning(
            "child_card_create: no parent_id in payload, ignoring: %r", payload
        )
        return False

    parent = store.get_card(parent_id)
    if parent is None:
        logger.info(
            "child_card_create: parent card %s not found; child skipped (best-effort)",
            parent_id,
        )
        return False

    # Title/text: the work summary the child card represents.  If the sender
    # didn't supply one, leave the card title/text empty rather than fabricate
    # a fact — a missing fact stays None/empty, never a guessed string.
    title = str(payload.get("title") or "").strip()
    text = str(payload.get("text") or "").strip()
    if not title and not text:
        logger.warning(
            "child_card_create: parent %s has no title/text in payload; card created empty",
            parent_id,
        )

    # Surface the resolved/issue status on the child card so the board shows
    # what work has been done (issue_resolve emits a child card carrying the
    # disposition in `status`). Also carry op/issue_id in the tags for trace.
    tags = list(payload.get("tags") or [])
    status = payload.get("status")
    child_status = ""
    if isinstance(status, str) and status:
        tags = [t for t in tags if not t.startswith("[status:")]
        tags.append(f"[status:{status}]")
        # The tag is only a trace; the badge the board renders comes from
        # ``Card.status``.  Setting the tag alone left a resolved child card
        # reading "open" — the same field/tag drift the parent path had.
        # Only a status the board has a vocabulary for is converted, so an
        # unrecognised disposition stays on the tag instead of being
        # flattened to "open".  The child deliberately stays in its parent's
        # frame (hierarchy wins over column routing), so this sets the field
        # without moving the card.
        if status in ISSUE_TO_FRAME:
            child_status = _board_status_for_issue(status)
    op = payload.get("op")
    if isinstance(op, str) and op and not any(t.startswith("[op:") for t in tags):
        tags.append(f"[op:{op}]")
    issue_id = payload.get("issue_id")
    if isinstance(issue_id, str) and issue_id and not any(
        t.startswith("[issue:") for t in tags
    ):
        tags.append(f"[issue:{issue_id}]")

    # Stamp the acting Agent1 session so the board shows *who* did the work.
    sess = payload.get("agent1_session")
    if isinstance(sess, str) and sess:
        tag = f"[session:{sess}]"
        tags = [t for t in tags if not t.startswith("[session:")]
        tags.append(tag)

    # Create in the parent's own frame (not a child frame, since the board
    # only groups by parent_id and does not manage child frames).
    frame_id = parent.frame_id
    from .models import Card
    import uuid

    # Idempotency: Agent1 re-emits this op for the same work item on every
    # milestone (create, promote, resolve), keyed by ``source_id``.  One work
    # item must stay ONE child card — create it on first sight, then update it
    # in place.  Without this the board grows a new child card per emission.
    source_id = str(msg.get("source_id") or "")
    existing = _find_child_by_source(store, parent_id, source_id)
    if existing is not None:
        existing.title = title or existing.title
        if text:
            existing.text = text
        # Merge with the child's existing tags instead of overwriting them: a
        # re-emission carries only its own trace tags, and replacing the list
        # wholesale drops the user's free-text tags.  The merge is de-duped so
        # the same tag never stacks up across emissions.
        # Status tags are the exception to merging: ``[status:a]`` and
        # ``[status:b]`` are different strings, so de-duping keeps BOTH and the
        # card ends up carrying its whole status history.  The newest status
        # replaces the old one, exactly like ``Card.status``.
        merged = [
            t
            for t in (getattr(existing, "tags", []) or [])
            if not t.startswith("[status:")
        ] + _with_source(tags, source_id)
        existing.tags = _dedupe_tags(merged)
        # A re-emission that carries a new disposition must move the badge
        # too, so the child card does not keep reporting its first status.
        if child_status and child_status != getattr(existing, "status", ""):
            existing.status = child_status
        existing.updated_at = now_iso()
        store.update_card(existing)
        logger.info(
            "Applied child_card_create: updated child %s under parent %s",
            existing.id,
            parent_id,
        )
        return True

    child = Card(
        id=uuid.uuid4().hex,
        title=title or f"[work] {parent_id}",
        text=text,
        frame_id=frame_id,
        parent_id=parent_id,
        tags=_with_source(tags, source_id),
        # The parent's frame decides the column; the status field carries the
        # child's own workflow state so the badge matches its [status:] tag.
        status=child_status or "open",
        # Authored by Agent1 (the issue's own work card), not by a system
        # called "harnessfix" — that was the package name, and the card purge
        # discards any card carrying it.
        system="Agent1",
    )

    store.add_card(child, frame_id)

    logger.info("Applied child_card_create: child %s under parent %s", child.id, parent_id)
    return True


def _apply_card_claimed(msg: dict[str, Any], store: Any) -> bool:
    """Acknowledge an Agent1 ``card_claimed`` advisory notification.

    Agent1 announces that an agent has claimed a card so other agents can
    avoid duplicate work.  The claim is advisory and lives in Agent1's own
    ``.card_claims.json``; this board has no owner field to store it in.  The
    message is therefore consumed as a quiet no-op (``True``) rather than
    retried into a dead letter.  A malformed payload is still rejected.
    """
    payload = _payload_of(msg, require_title=False)
    if payload is None:
        logger.warning("card_claimed: malformed payload, ignoring: %r", msg.get("payload"))
        return False
    card_id = payload.get("card_id") or msg.get("target_ref") or ""
    logger.info("card_claimed: advisory claim on card %s acknowledged", card_id or "?")
    return True


def _process_single_message(msg: dict[str, Any], store: Any) -> bool:
    """Apply a single inbound message. Returns True on success."""
    op = msg.get("op", "")
    # Malformed payloads are rejected at the dispatcher so they route to the
    # dead-letter directory; _payload_of falls back to the envelope when the
    # "payload" key is absent, so only a present non-dict value is rejected.
    payload = msg.get("payload")
    if payload is not None and not isinstance(payload, dict):
        logger.warning("%s: malformed payload, ignoring: %r", op, payload)
        return False

    if op == "issue_create":
        return _apply_issue_create(msg, store)
    elif op == "issue_update":
        return _apply_issue_update(msg, store)
    elif op == "issue_resolve":
        return _apply_issue_resolve(msg, store)
    elif op == "child_card_create":
        return _apply_child_card_create(msg, store)
    elif op == "card_claimed":
        return _apply_card_claimed(msg, store)
    else:
        logger.warning("Unknown inbound op: %s", op)
        return False


def _quarantine_malformed(
    queue_dir: Path, idx: int, line: str, exc: Exception
) -> None:
    """Preserve an unparseable queue line instead of losing it to the log.

    A line that is not JSON can never be retried into success, so re-reading it
    forever is pointless — but silently dropping it destroys the only copy of
    whatever the sender wrote.  Quarantining satisfies both: the offset moves
    past the bad line and the raw bytes survive for inspection.
    """
    try:
        dl_dir = _dead_letter_dir(queue_dir)
        dl_dir.mkdir(parents=True, exist_ok=True)
        dl_file = dl_dir / f"malformed_line_{idx}.jsonl"
        dl_file.write_text(
            json.dumps(
                {"seq": idx + 1, "error": str(exc), "raw": line},
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        logger.error(
            "Quarantined malformed JSON from queue line %d to %s: %s",
            idx, dl_file, exc,
        )
    except OSError as write_exc:  # noqa: BLE001 — never break the read loop
        logger.error(
            "Could not quarantine malformed queue line %d (%s); line dropped",
            idx, write_exc,
        )


def read_queue(queue_dir: Path) -> tuple[list[dict[str, Any]], int]:
    """Read new lines from the queue's messages.jsonl starting at offset.txt.

    Returns (new_messages, next_offset).  A line with invalid JSON can never
    be retried into success, so it is quarantined to the dead-letter
    directory and the offset advances past it.  Re-reading it forever was
    the old behaviour: one bad byte re-logged an error on every poll for
    the life of the queue, and the bytes were lost to nothing but the log.
    """
    queue_dir = queue_dir.resolve()
    msg_file = queue_dir / "messages.jsonl"
    if not msg_file.exists():
        return [], 0

    try:
        current_offset = int(
            (queue_dir / "offset.txt").read_text(encoding="utf-8").strip()
        )
    except (ValueError, OSError):
        current_offset = 0

    lines = []
    try:
        content = msg_file.read_text(encoding="utf-8")
        lines = content.splitlines()
    except OSError as exc:
        logger.error("Failed to read queue file %s: %s", msg_file, exc)
        return [], current_offset

    new_messages: list[dict[str, Any]] = []
    next_offset = current_offset

    for idx, line in enumerate(lines):
        if idx < current_offset:
            continue
        next_offset = idx + 1

        line = line.strip()
        if not line:
            continue

        try:
            msg = json.loads(line)
            new_messages.append(msg)
        except json.JSONDecodeError as exc:
            _quarantine_malformed(queue_dir, idx, line, exc)

    return new_messages, next_offset


def advance_offset(queue_dir: Path, offset: int) -> None:
    """Update the queue's offset.txt to mark messages as processed.

    Guarded by the per-queue lock: the offset is shared state and an
    unguarded write can lose an update when the poller thread and a manual
    ``--process-in`` run overlap.
    """
    queue_dir = queue_dir.resolve()
    with _seq_lock_for(queue_dir):
        (queue_dir / "offset.txt").write_text(str(offset), encoding="utf-8")


def _dead_letter_dir(queue_dir: Path) -> Path:
    """Directory that quarantines permanently failing messages.

    Defaults to ``<queue_dir>/dead_letters`` but honours the module-level
    ``DEAD_LETTER_DIR`` override (tests redirect it into tmp_path).
    """
    return DEAD_LETTER_DIR if DEAD_LETTER_DIR is not None else queue_dir / "dead_letters"


def _record_failure(queue_dir: Path, msg: dict[str, Any]) -> None:
    """Persist an incremented retry_count so retries can actually accumulate.

    The queue is an append-only JSONL log, so a failed message is rewritten at
    the tail with ``retry_count + 1``; that keeps the failure durable across
    process restarts, which is what makes dead-lettering reachable at all.
    """
    retry_count = int(msg.get("retry_count", 0)) + 1
    msg["retry_count"] = retry_count

    if retry_count >= MAX_RETRIES:
        dl_dir = _dead_letter_dir(queue_dir)
        dl_dir.mkdir(parents=True, exist_ok=True)
        dl_file = dl_dir / f"seq_{msg.get('seq', '?')}.jsonl"
        dl_file.write_text(
            json.dumps(msg, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        logger.error(
            "Dead-lettered seq=%s after %d attempts to %s",
            msg.get("seq"), retry_count, dl_file,
        )
        return

    msg["processed"] = False
    with open(queue_dir / "messages.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(msg, ensure_ascii=False) + "\n")


def process_inbound(store: Any, queue_dir: Path | None = None) -> int:
    """Read and apply all pending inbound messages. Returns count applied.

    Every message consumed advances the offset — including failures, which are
    re-queued at the tail with a higher ``retry_count``. Without that, a single
    poison message would pin the offset and stall the whole queue forever.
    """
    if queue_dir is None:
        queue_dir = QUEUE_AGENT1_TO_KANBAN

    new_messages, next_offset = read_queue(queue_dir)
    applied = 0

    for msg in new_messages:
        op = msg.get("op", "")

        if msg.get("processed"):
            continue

        try:
            success = _process_single_message(msg, store)
            if not success:
                raise RuntimeError(f"_process_{op} returned False")
            applied += 1
        except Exception:
            logger.exception("Failed to apply %s message: %r", op, msg)
            _record_failure(queue_dir, msg)

    if new_messages:
        advance_offset(queue_dir, next_offset)
        logger.info(
            "Processed %d/%d messages from %s (offset now %d)",
            applied, len(new_messages), queue_dir, next_offset,
        )

    return applied


# --- Background processor thread -----------------------------------------------

class QueueProcessor:
    """Background thread that polls an inbound queue and processes messages."""

    def __init__(self, app: Any, queue_dir: Path | None = None, poll_interval: float = 5.0):
        if queue_dir is None:
            queue_dir = QUEUE_AGENT1_TO_KANBAN
        self.app = app
        self.queue_dir = queue_dir
        self.poll_interval = poll_interval
        self._stop_event = threading.Event()
        # Set while the per-board gate is holding messages back, so we log
        # the condition once instead of once per poll.
        self._gate_logged = False

    def run_once(self) -> int:
        """Process one batch of pending messages. Returns count applied."""
        try:
            holder = self.app.config.get("LIVE_STORE_HOLDER")
            if holder is None or holder["store"] is None:
                return 0
            store = holder["store"]
            # Per-board opt-in gate: while the active board has not allowed
            # agent1 sync we HOLD messages in the queue (no offset advance)
            # instead of applying them to a board that opted out. They get
            # picked up once a synced board becomes active; duplicate
            # protection for re-applied issue_create lives in _apply_issue_create.
            allows = getattr(store, "sync_allowed", None)
            if callable(allows) and not allows("agent1"):
                if not self._gate_logged:
                    logger.info(
                        "Holding inbound queue %s: active board has agent1 sync disabled",
                        self.queue_dir,
                    )
                    self._gate_logged = True
                return 0
            self._gate_logged = False
            return process_inbound(store, self.queue_dir)
        except Exception as exc:
            logger.error("QueueProcessor error: %s", exc, exc_info=True)
            return 0

    def run_forever(self) -> None:
        """Poll the queue continuously until stopped."""
        while not self._stop_event.is_set():
            try:
                self.run_once()
            except Exception as exc:
                logger.error("QueueProcessor fatal error: %s", exc, exc_info=True)

            for _ in range(int(self.poll_interval * 10)):
                if self._stop_event.is_set():
                    break
                time.sleep(0.1)

    def stop(self) -> None:
        """Signal the processor thread to exit."""
        self._stop_event.set()


# --- CLI entry point -----------------------------------------------------------

def _cli_store(board_path: str | None = None) -> Any:
    """Build the store the CLI applies inbound messages to.

    ``process_inbound`` mutates a live board; passing ``None`` (as this CLI
    used to) made every op dereference ``store.get_card`` on ``None`` and
    crash, so manual queue draining never worked at all.  Resolution order:

      1. ``--board`` (``board_path``) — an explicit working copy;
      2. the registry's active board — ``data/active.json`` pointing at
         ``data/board-<id>.json``, exactly what the web app applies to;
      3. ``None`` — nothing to apply to; the caller reports and exits non-zero.
    """
    from .store import BoardStore

    path = board_path
    if not path:
        registry_path = DATA_DIR / "active.json"
        working_dir = DATA_DIR
        try:
            from .board_registry import BoardRegistry

            active = BoardRegistry(path=str(registry_path)).get_active()
            if active:
                candidate = Path(working_dir) / f"board-{active}.json"
                if candidate.is_file():
                    path = str(candidate)
        except Exception as exc:  # noqa: BLE001 — CLI must report, not crash
            logger.warning("CLI store: registry lookup failed: %s", exc)

    if not path:
        return None
    return BoardStore(path=path)


def main() -> int:
    """CLI entry point for manual queue processing."""
    import argparse
    import sys

    parser = argparse.ArgumentParser(description="Process Agent1 sync queues")
    parser.add_argument("--process-in", action="store_true", help="Process inbound (Agent1→Kanban)")
    parser.add_argument("--queue-dir", type=str, help="Queue directory to process")
    parser.add_argument(
        "--board",
        type=str,
        help="Board working copy to apply messages to "
        "(default: the active board from data/active.json)",
    )
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO)

    if args.process_in:
        qdir = Path(args.queue_dir) if args.queue_dir else QUEUE_AGENT1_TO_KANBAN
        store = _cli_store(args.board)
        if store is None:
            print(
                "No board to apply messages to: pass --board <path> or set an "
                "active board (data/active.json). Refusing to run without a store.",
                file=sys.stderr,
            )
            return 2
        count = process_inbound(store, qdir)
        print(f"Processed {count} messages from {qdir}")
        return 0
    else:
        parser.print_help()
        return 1


if __name__ == "__main__":
    import sys
    sys.exit(main())