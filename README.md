# Kanban Board

A single-page Kanban board built with **Flask** (Python 3.12) and **vanilla
HTML/CSS/JS** (no external JS/CSS frameworks). Board state is **persisted to
disk** as JSON, so it survives restarts with no database.

## Features

- **Frames (columns):** create, rename inline, delete (its cards move into the
  default frame instead of being lost), and drag-and-drop to reorder horizontally.
  The board's first frame is its default frame: it cannot be deleted and it holds
  the cards of any deleted frame, so every card always stays in a frame.
- **Cards (tasks):** create, edit (title / description / tags / system field),
  delete, and drag-and-drop vertically within a frame or horizontally across frames.
- **Descriptions are effectively unlimited:** the field carries no `maxlength`, so
  a long log, stack trace or document can be typed or pasted whole. The server
  accepts up to 2 000 000 characters and answers 400 above it instead of
  truncating; a live counter next to the field reports the count. On the board the
  description is clamped to six lines and expands on click, so a huge description
  never stretches its column or slows rendering.
- **Card ID:** every card shows its ID on the board and in a read-only field in the
  edit dialog, each with a Copy button (async Clipboard API, with a legacy fallback),
  so a card can be referenced unambiguously in tickets, commits and chat.
- **Search:** a global search bar filters cards in real time by title, description,
  tags, or system (the card's System property), and the match is case-insensitive.
- **Card timestamps:** every card carries a creation time and a last-update time;
  editing a card refreshes its update timestamp. The edit dialog shows both dates.
- **Filter bar:** calendar date-range pickers for each of the four boundaries
  (created / updated, from / to) plus one toggle chip per tag used on the board.
  All filters combine with AND. A range group matches when its inclusive day span
  (in browser-local time) contains the card's timestamp; open ends are ignored; an
  empty tag selection is inactive. A Clear button resets everything, and switching
  boards always starts unfiltered. Filtering is client-side only: hidden cards stay
  on the board untouched — no data changes.
- **Integrated cards:** a card that is linked to an Agent1 issue renders with a
  distinct accent colour and a 🔗 badge, and the "🔗 Integrated" toggle in the filter
  bar narrows the view to exactly those cards (combined with the other filters).
  Linkage is derived read-only from the shared `.card_id_map.json` — the feature
  adds no queue messages and changes no board schema.
- **Drag sounds:** subtle, fully synthesized (Web Audio) pick-up / move / frame-slide
  cues — no audio asset files. Sounds are **off by default**; click the 🔊/🔇 button in
  the top bar (or the first-run prompt) to enable, and your choice is remembered in
  `localStorage`.
- **Security:** CSP + hardening headers on every response, CSRF-style header required
  on all mutating requests, server-side input length validation, and XSS-safe DOM
  rendering (only `textContent` / `createElement`, never `innerHTML`).
- **Multi-board support:** a board catalog lives in the server's seed folder; pick a
  board from the switcher UI to load it into memory. Upload new boards via the API or
  browse them from the file picker, which pre-fills the "Open" form.
- **Theme switcher:** choose between light, dark, and high-contrast themes.

## Run it

```bash
# from the repo root (C:\Dev\Kanban)
python -m pip install -r requirements.txt
python -m src.agent1.app
```

Then open <http://127.0.0.1:5000> in a browser.

> Note: `debug` is intentionally `False`. You can override the on-disk location with
> the `KANBAN_WORKING_DIR` environment variable (default: `data/`). The active board
> file lives at `<working_dir>/board-<catalog_id>.json`.
> The `data/` directory is gitignored — it holds your local board state and is never
> committed.

## Agent1 sync settings

Two **independent** gates must both be on before a card reaches Agent1 (the Work
button, and every outbound card op):

| Gate | Where it lives | Read by |
| --- | --- | --- |
| 1. master switch `KANBAN_SYNC_ENABLED` | process env, else the **Kanban repo's own** `.env` | `kanban_sync.sync_enabled()` |
| 2. per-board opt-in `{"sync": {"agent1": true}}` | the "Agent1 sync" checkbox in the Boards dialog, stored in the board file | `BoardStore.sync_allowed()` |

Gate 1 is resolved from this repo's root — **not** from a sibling checkout.
An `Agent1\.env` with `KANBAN_SYNC_ENABLED=1` does not open gate 1 for the Kanban
app. With gate 1 closed, Work answers:

```
409 {"error": "agent1 sync is not enabled for this board"}
```

That message names gate 2, so a ticked checkbox is not proof the switch is on.

### Per-card gate: Ready

On top of the two switches, a card must be **Ready** before the Work button
queues it. Readiness is the author's go-ahead, and it is a separate flag
because `status` cannot express it: a draft can legitimately sit in "Planned"
while it is still being written.

- A new card is **not** ready — nothing is worked on by surprise.
- Tick **Ready** on the card (or in the card editor) to approve it. Both the
  board and the tree view have the checkbox, because they edit the same cards.
- `POST /api/cards/<id>/ready` sets it in one click and never rewrites the
  description; the change is mirrored to Agent1 like any other card edit.

**A Ready card is read-only.** While the flag is set the routes refuse every
content change (title, description, tags, system, status, parent, column) and
refuse delete and move with `409` — a card that is being built must not change
under the build. Two calls still get through, on purpose:

- **Saving the card unchanged.** Both editors submit every field on save, so an
  echo of the stored values is not treated as an edit (it also sends no
  `card_update` to Agent1).
- **Work.** Ready exists to permit it.

Unticking Ready is the only way out, so no editor may disable that checkbox.
Once Agent1 reports the card as integrated, the flag is pinned on: `409` on any
attempt to set it back to Not ready.

While the flag is unset, Work answers:

```
409 {"error": "card <id> is not ready to be worked on yet (tick Ready on the card first)"}
```

To enable sync on a machine that launches the app without exporting variables,
copy `.env.example` to `.env` in the repo root and set:

```ini
KANBAN_SYNC_ENABLED=1
KANBAN_WORKING_DIR=C:\Dev\Kanban\data
```

`KANBAN_WORKING_DIR` is the **shared queue root** — Agent1's bridge resolves the
same variable from its own `.env`, and both sides must land on one physical
directory (`queue-kanban-to-agent1/` and `queue-agent1-to-kanban/`). Set it to an
absolute path: the relative default follows the launch directory, so a launcher
starting the app from elsewhere silently points at an empty tree. `.env` is
gitignored; `.env.example` is tracked.

Restart the app after editing `.env` — the queue paths are computed at import.

## Data storage

- The running app persists frames and cards to a per-board working copy under the
  working directory (e.g. `data/board-default.json`).
- Tests use an in-memory store (no file is written), so they stay deterministic.

## API (JSON)

All mutating requests require the header `X-Requested-With: XMLHttpRequest`.

| Method | Path                  | Description                          |
|--------|-----------------------|--------------------------------------|
| GET    | `/api/frames`         | List frames (id, title, card_ids)    |
| POST   | `/api/frames`         | Create frame `{title}`               |
| GET    | `/api/frames/<id>`    | Read a frame                         |
| PUT    | `/api/frames/<id>`    | Rename frame `{title}`               |
| DELETE | `/api/frames/<id>`     | Delete frame; cards move to the default frame (`?move_to=<id>` to choose) |
| POST   | `/api/frames/reorder` | Reorder frames `{order:[ids]}`       |
| GET    | `/api/frames/board`   | Frames with their cards (for render) |
| GET    | `/api/cards`          | List all cards                       |
| POST   | `/api/cards`          | Create card `{frame_id, title, text?, tags?, system?, ready?}` |
| GET    | `/api/cards/<id>`     | Read a card                          |
| PUT    | `/api/cards/<id>`     | Update card `{title,text,tags,system?,ready?}` |
| DELETE | `/api/cards/<id>`     | Delete a card                        |
| POST   | `/api/cards/<id>/move`| Move card `{frame_id,index?}`; verifies the move and returns `verified` + a `coach` verdict |
| POST   | `/api/cards/<id>/ready`| Tick or untick the card's Ready flag `{ready}`; returns the card |
| POST   | `/api/cards/<id>/work`| Queue a `card_work` message for Agent1; refused with 409 while the card is not Ready |
| GET    | `/api/boards`         | List catalog boards + active pointer |
| POST   | `/api/boards/select`  | Open a catalog board `{catalog_id}`  |
| POST   | `/api/boards/reset`   | Re-seed working copy from catalog    |
| POST   | `/api/boards/upload`  | Ingest a board (JSON body or `.json` multipart file) into the catalog; `?activate=1` also selects it |

## Moving a card

A move is verified before it is reported. `POST /api/cards/<id>/move` reads the
card back after writing it, so a move that did not take effect answers `409`
instead of `200`. The response carries two extra keys:

| Key        | Meaning                                                        |
|------------|----------------------------------------------------------------|
| `verified` | `true` only when the stored card really sits in the new column  |
| `coach`    | the sanity check: `status`, `status_changed`, `column_status`, `warn`, `message` |

The check keeps a card's `status` in step with the column it lives in, because
the column says *where* a card is and the status says *where it is in the
workflow*. "Finished" implies `done`, "On-going" implies `in-progress`, and a
column nobody recognises makes no claim at all.

Two cases are reported to the user as warnings, and neither one blocks the
drag — the board belongs to the user:

- finished work dragged back to an earlier column is *not* silently reopened;
  it keeps `done` and the notice says how to reopen it deliberately;
- a card moved into a closed column with no description is flagged, because
  there is nothing to verify it against.

The verdict is applied server-side and shown in the browser as a corner notice,
so the card and the workflow agree even when the user never opens the modal.

### The same rule on the sync path

Agent1 sends issue status, not columns, so `kanban_sync` derives the column
from the status through the same `ISSUE_TO_FRAME` table the create and resolve
paths use, and writes `status` **and** `frame_id` together in one place
(`_sync_card_to_issue_status`). Writing the badge alone left the two
registrations disagreeing: the card claimed `in-progress` while still sitting
in "Ideas".

It inherits the move check's rules, so a sync can never do what a drag is
forbidden to do: an unmapped status makes no claim and changes nothing, an
unchanged status is an *echo* rather than a move (so it cannot pull a card out
of a column the user chose), and finished work is never reopened by a late
status echo — the skip is logged instead.

Child cards emitted per work item carry their own status badge too, but keep
their parent's frame: hierarchy beats column routing.

### When a column is missing, say so

A board that has no column for a status still receives the card: the resolver
falls back to the board's first frame, because a board whose author renamed the
columns should not silently stop syncing. That fallback used to be invisible,
which made a *missing column* look like a sync bug — an `in-progress` issue filed
into "New" disagreed with its own badge and nothing recorded why.

The fallback now logs a warning with the requested column, the frame used
instead and its id. The resolved frame is unchanged, so this only makes an
existing degradation diagnosable. Exact-title and alias matches, and the
empty-board case the callers already handle, stay quiet.

## Tests

```bash
python -m pytest tests
```
