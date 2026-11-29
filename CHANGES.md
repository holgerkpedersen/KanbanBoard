# Changelog

All notable changes to this board app are documented here, newest first.

## 2026-11-29 (latest) — Feature: a card must be Ready before Agent1 is given it

- **Problem.** Pressing the card's Work button sent whatever the card held,
  including a description the user was still writing. `status` cannot express
  "I have not finished writing this yet": a draft can sit in "Planned" and still
  be incomplete, so there was no state that meant *this one is approved*.
- **Fix.** `Card.ready` (default `False`) is the author's go-ahead, kept
  deliberately separate from `status` — unticking it parks a card without
  losing its column. `POST /api/cards/<id>/ready` toggles it in one click
  without rewriting the description, the card editor carries the same field,
  and the value persists with the board file (`to_dict`/`_load` round-trip).
- **The gate.** `POST /api/cards/<id>/work` now refuses an unready card with
  `409` and a message naming the fix, and queues **nothing** — the two sync
  switches are still checked first, so "sync is off" is never masked by a
  readiness problem the user would fix in vain.
- **Validation.** Only a strict JSON boolean is accepted; `"false"` as a string
  would silently mean *true*, so it is a `400` and the stored flag stays as it
  was. The change is mirrored to Agent1 as a normal `card_update`.
- **UI.** A Ready tick on the board (optimistic, reverted when the server
  refuses), a Ready field in the editor, and a `ready` badge in the tree view,
  so the same card does not read differently in the two views.
- **Verified.** `tests/test_card_ready.py` (8 tests) drives the real routes and
  reads the real queue file back through `kanban_sync.read_queue`.

## 2026-11-29 — Fix: tests no longer pollute the shared issue↔card map

- **Problem.** `kanban_sync.DATA_DIR` is `Path(os.environ.get("KANBAN_WORKING_DIR",
  "data"))` — a **relative** path resolved against the cwd at import time, and
  `CARD_ID_MAP_PATH` and both queues derive from it. Nothing stopped a test from
  writing them, so a pytest run wrote the **live** map that Agent1 shares. The
  map was found with 756 entries, 618 of them junk whose keys embedded the
  writer's temp root (`iss-best-effort-except-C__Users_..._pytest_of_...`).
- **Why it mattered.** The junk was not inert. `linked_card_ids()` treats any key
  whose *value* starts with `iss-` as a card id, so a junk key holding a real
  card id reported that card as integrated against an issue that never existed.
- **Fix, two parts.** (1) `src/agent1/id_map_maintenance.py` prunes entries that
  are provably unusable — a side containing a temp path or a `pytest_of` marker,
  or a side that is neither a 32-hex card id nor an `iss-` issue id (the `i-1`
  placeholder). Pruning is symmetric, so `resolve_id` never returns half of a
  pair. (2) A session-wide autouse fixture in `tests/conftest.py` redirects
  `DATA_DIR`, both queues and `CARD_ID_MAP_PATH` into a temp dir, so a test that
  *forgets* to patch cannot reach the real files; file names are preserved.
- **Verified on the real path.** The live `data/.card_id_map.json` is
  byte-identical (`sha256 b8eba240…`, 10535 bytes) before and after a **full**
  407-test run, with no new `.bak` files; a check of the 215 keys dropped
  against the Nov-14 backup found **0** whose partner is a live board card, so no
  real link was lost. `tests/test_shared_sync_isolation.py` asserts the redirect
  is in force.

## 2026-11-28 — Fix: the silent first-frame fallback now warns

- **Problem.** `_resolve_frame_id` falls back to the board's *first* frame when
  no column matches the requested title. The fallback itself is right — a board
  whose author renamed the columns still has to receive synced cards — but it
  was **silent**. On a board with no "On-going" column, an issue that went
  `in-progress` was filed into "New": the column and the status badge disagreed
  and nothing anywhere said why. The card looked mis-synced; the board was only
  missing a column.
- **Fix.** The fallback logs a warning naming the requested column, the frame it
  used instead and that frame's id. **The return value is unchanged**, so no
  caller behaves differently and every board that works today keeps working —
  the degradation just stops being invisible. The exact-title and alias paths
  stay quiet, and an empty board stays quiet too (the callers already warn about
  that case), so routine syncs produce no log noise.
- **Verified on the real path.** A store with no `On-going` column logs
  `frame 'On-going' has no matching column on this board; falling back to the
  first frame 'New' (f-new)`; the same call against `data/board-agent1.json`,
  which has every column, resolves all three titles cleanly and warns nothing.

## 2026-11-28 — Fix: an issue update moves the card's column, not just its badge

- **Problem.** The `issue_update` path translated the issue's status into
  `Card.status` — the badge — but never touched `Card.frame_id`, the column the
  card sits in. The two are separate registrations of one workflow state, so an
  issue that went `in-progress` rendered the right badge while the card stayed
  in **Ideas**. Resolving *did* move the card (via `move_card`), which made the
  gap look like a rendering bug instead of a sync bug.
- **Fix.** `_sync_card_to_issue_status` now writes both fields in one place,
  deriving the column from the status through `ISSUE_TO_FRAME` — the same table
  the create and resolve paths already use.
- **Three rules, inherited from `move_check.plan_move`.** A status with no
  column on this board carries no opinion and changes nothing; an *unchanged*
  status is an echo, not a move, so it cannot pull a card out of a column the
  user chose by dragging it; and finished work is never reopened by a late
  status echo — the skip is logged rather than applied silently.
- **Same defect class in the child cards.** `_apply_child_card_create` stamped
  the `[status:...]` trace tag but left `Card.status` at its default, so a
  resolved child card read `open` next to a tag saying it was resolved. The
  badge is now set on both the create and re-emission branches, for statuses the
  board has a vocabulary for only — an unrecognised disposition stays on the tag
  instead of being flattened to `open`. The child keeps its parent's frame:
  hierarchy beats column routing.
- **Re-emission no longer stacks status history.** `[status:a]` and
  `[status:b]` are different strings, so de-duping kept both and a card ended up
  carrying every status it had ever had. The newest status now replaces the old
  one, matching `Card.status`.
- **Tests.** `tests/test_sync_status_frame_agree.py` drives the real
  `_apply_issue_create`/`_apply_issue_update`/`_apply_issue_resolve` and child
  paths over a real `BoardStore`: every `ISSUE_TO_FRAME` status filing into its
  column, a backwards move that is not finished work, the echo guard, finished
  work not reopened, an unmapped status, a board missing the target column, and
  the child-card badge, re-emission, frame and unknown-disposition cases.
  `kanban_sync`'s full suite (388 tests) passes.

## 2026-11-28 (latest) — Fix: deleting a card no longer strands its children

- **Problem.** `BoardStore.delete_card` removed the card from `_cards` and from
  every frame's `card_ids`, but never looked at the cards that named it as
  `parent_id`. Every child of a deleted card kept pointing at an id that no
  longer resolved: the card still rendered, but the tree view could not expand
  it and it could never be reached through its parent. The frame-delete path
  had the same hole, since deleting a frame deletes its cards.
- **Fix.** A single `_detach_card` now owns card removal, and both `delete_card`
  and `delete_frame` (the delete-cards branch) go through it, so the two paths
  cannot drift apart. A child inherits the deleted card's own `parent_id` — the
  branch closes up — and a child of a top-level card is lifted to the top level
  with an empty parent, which is what the card's issue asks for.
- **Boards already affected are repaired on load.** `_load` now also calls
  `_repair_parent_ids()`, which drops a `parent_id` that cannot resolve, cuts a
  card that names itself, and breaks a longer cycle (a cycle makes the tree walk
  non-terminating). It repairs only what is provably broken: a card whose
  parent is missing cannot say where it belonged, so it is lifted to the top
  level rather than guessed at.
- **Same saving rule as the status repair.** The repair rides on `_load`, not a
  file watcher, and `_load` persists only when a counter reports a real change,
  so a rebuilt store cannot loop on its own writes.
- **Tests.** `tests/test_store_orphan_parents.py` drives the real `BoardStore`:
  reparenting to the grandparent, lifting children of a top-level card, the
  general no-orphan invariant, two children at once, persistence across a
  reload, load-time repair of older orphans, a self-parent, a two-card cycle,
  and frame deletion. Nine of the ten failed before the fix.
- **Live board.** Audited the live board for the defect: 0 orphan parents and
  0 bad `frame_id`s across 39 cards, so only the delete path needed the fix.

## 2026-11-28 (latest) — Fix: a card already on the board keeps its status in step

- **Problem.** The move check keeps `Card.status` in step with the destination
  column, but it only runs on a *move*. Cards moved before it existed were
  never repaired, so the live board held 16 of 39 cards sitting in **Finished**
  or **Quality & Assurance** while still claiming to be `open` — the card list
  rendered the wrong badge for work that was already done.
- **Fix.** `BoardStore._load` now calls `_repair_card_statuses()`, which aligns
  every card to the column it already occupies and persists only when
  something actually changed. The decision comes from
  `move_check.reconcile_status`, a name that delegates to the existing
  `plan_move`; the column/status rule therefore stays in one place instead of
  being restated. An unrecognised column still changes nothing and finished
  work is still never reopened.
- **Deliberately not a watcher.** The repair runs from `_load` (reached only by
  `__init__`/`set_path`), not from a file watcher, so a rebuilt store cannot
  loop on its own writes.
- **Tests.** `tests/test_store_status_repair.py` runs against the real
  `BoardStore._load` path: Finished→`done`, Quality & Assurance→`reviewing`,
  persistence plus idempotency, an unknown column left alone, finished work
  never reopened, a card with no frame ignored, and a coherent board not
  rewritten.
- **Live board.** Reloading turned 16 drifted cards into 0; the one remaining
  mismatch (a card in **New** whose issue was `resolved`) was moved to
  **Finished** through `POST /api/cards/<id>/move`, not by editing JSON.

## 2026-11-28 (latest) — Fix: a long card description is readable in the tree view

- **Problem.** The tree view cut every description at 120 characters
  (`node.text.substring(0, 120) + "…"`). The rest of the text was already in the
  payload but had no way to be reached, so any card whose description ran past
  one line ended in an ellipsis and was unreadable in `/tree-view`. The board
  view had never had this limit.
- **Fix.** `static/treeview.js` follows the board's pattern
  (`PREVIEW_MAX_CHARS` = 2000 in `static/main.js`): a bounded prefix goes into
  the DOM, and clicking the preview swaps in the whole text in place. The full
  value is looked up by card id through `data-card-text-id`, so a very large
  description neither rides in an HTML attribute nor becomes a huge text node.
- **Two traps closed.** `.text-preview` is claimed by the click handler *before*
  the row toggle (and added to the `[data-card-id], .card-copy` exclusion list),
  or reading a description would fold the card away. `static/style.css` clamps
  the preview to 6 lines with `overflow-wrap: anywhere`, since one unbroken
  token would otherwise widen the card past its column.
- **Stays ES5.** The renderer keeps its no-arrow-function, no-template-literal
  contract, so the IE-mode webviews that `test_tree_view_html_stays_es5`
  guards keep working.
- **Tests.** `test_tree_preview_is_not_cut_at_120_chars` pins that the fixed
  120-char cut is gone and that the click path renders the full text;
  `test_tree_preview_is_clamped_and_expandable` pins the CSS half — a bound
  with no expand affordance leaves the text unreadable, which is the defect.

## 2026-11-28 (later) — Fix: a synced issue's card keeps its status in step

- **Problem.** `kanban_sync` set a `[status:...]` *tag* but never `Card.status`,
  the field the board actually renders. Cards arriving from Agent1 therefore
  all read `open`: an issue filed as `planned` landed in the **Planned** column
  still claiming to be `open`, an update to `in-progress` only changed a tag,
  and a resolved issue was moved to **Finished** by `move_card` (which rewrites
  `frame_id` and nothing else) while its card stayed `open`.
- **Fix.** One helper, `_board_status_for_issue`, translates Agent1's issue
  vocabulary into the board's through the destination column
  (`ISSUE_TO_FRAME` -> `move_check.column_status`), so `resolved`/`wontfix`
  become `done`. Create, update and resolve all set `status` from it; the tag
  stays as the trace record of what Agent1 said.
- **Same defect class.** `_apply_issue_create` filtered stale status tags with
  `startswith("[status:]")`, which no tag ever equals — the prefix is
  `"[status:"`. The create, update and resolve paths now share `_dedupe_tags`
  (and `_with_source`), so a re-emitted card cannot stack the same trace tag
  twice, and a child card re-emission merges tags instead of overwriting the
  user's own.
- **Tests.** Four cases in `tests/test_kanban_sync.py`
  (`test_issue_create_does_not_duplicate_status_as_a_tag`,
  `test_issue_resolve_sets_done_status_not_just_a_tag`,
  `test_issue_resolve_wontfix_also_sets_done_status`,
  `test_issue_update_follows_the_issue_status`). All four were confirmed to
  fail with the status assignments reverted and to pass with the fix.

## 2026-11-28 (earlier) — Feature: a card move is verified, and checked against its column

- **Problem.** Dragging a card reported success without ever reading the card
  back, and nothing kept a card's `status` in step with the column it was
  dropped into. A card dragged to "Finished" still claimed to be `open`, the
  status sent to Agent1 in the sync payload was the stale one, and a move that
  failed to persist still answered `200`.
- **Fix.** `POST /api/cards/<id>/move` (src/agent1/routes_cards.py) now reads
  the card back after writing it and answers `409` when the move did not take,
  and returns `verified` plus a `coach` verdict. The verdict comes from the new
  pure module `src/agent1/move_check.py`: it maps the destination column title
  to the status that column implies ("Finished" -> `done`, "On-going" ->
  `in-progress`, unknown column -> no claim) and applies it to the card.
- **Advisory, never a veto.** Two cases are reported as warnings and *still*
  applied, because the board belongs to the user: finished work dragged back to
  an earlier column keeps `done` instead of being silently reopened, and a card
  closed with no description is flagged as unverifiable.
- **UI.** static/main.js renders the verdict in a corner notice that fades on
  its own (static/style.css `.board-notice`), so the check is visible without
  an `alert()` and without undoing the user's drag.
- **Tests.** `tests/test_card_move_verification.py` covers the column table, the
  planning rules, move persistence, the `409` path and the notice payload;
  `tests/test_card_status.py::test_status_in_sync_payload_on_move` used to pin
  the defect (it asserted the stale status survived a move to "Done") and now
  asserts the verified status.

## 2026-11-28 — Fix: Expand all / Collapse all die in the IE-mode webviews

- **Problem.** The two buttons on `/tree-view` did nothing, and the tree started
  fully collapsed, although both work in a modern browser. The failure is
  environmental, which is why it was invisible during ordinary testing:
  `static/treeview.js` is ES5-only *because* the webviews rendering this page
  run in IE mode, and IE mode has no `NodeList.prototype.forEach`. Every
  handler called `document.querySelectorAll(sel).forEach(...)`, so it threw
  `document.querySelectorAll(...).forEach is not a function` before touching the
  DOM — the buttons were dead on exactly the browsers they were written for.
- **Fix.** A local `eachNode(selector, fn)` walks the node list with a plain
  index loop, so `expandAll`, `collapseAll` and the initial auto-expand work
  without `NodeList.forEach`. `toggleChildren` also null-checks the icon.
- **Same defect class removed.** `classList.toggle(name, force)` ignores its
  second argument in IE mode, so it *flips* instead of forcing — a re-render
  then left a filter button in the wrong state. A `setClass(el, name, on)`
  helper uses explicit `add`/`remove`; `#filter-integrated` and
  `#show-descriptions` go through it.
- **Tests.** `tests/test_tree_view_ie_mode.py` drives the real page in a real
  browser with `delete NodeList.prototype.forEach` installed before any page
  script runs, then asserts the buttons actually change the DOM and the load
  state, with no `pageerror` raised. A plain Chromium run cannot catch this
  class of bug; the test was confirmed to fail on the old code (both cases) and
  to pass on the fix. It skips when Playwright or a browser binary is missing.

## 2026-11-14 (later) — Fix: the description is no longer capped at all

- **Problem.** Raising the ceiling to 100 000 did not remove the limitation. The
  editors still carried `maxlength="{{ card_text_max_len }}"`, and a browser
  *refuses or cuts* input past that attribute — so a big description still could
  not be written or pasted, and the 100 000 ceiling was the real limit.
- **Fix.** Both editors (`index.html`, `tree_view.html`) declare no `maxlength`
  on `#card-text` at all, and the paste handlers that trimmed the clipboard are
  gone from `main.js` and `treeview.js`. Whatever is typed or pasted stays in the
  field.
- **The server ceiling is now out of the way.** `MAX_CARD_TEXT_LEN` is
  `2_000_000` (about 400 000 words). The request body budget is sized against
  the *worst* JSON escape, not the character count: a character outside the BMP
  (emoji, rare CJK) is 4 UTF-8 bytes and becomes a 12-character
  `"\udXXX\udXXX"` surrogate pair, so a full-size description can need 24 MB on
  the wire. `MAX_CONTENT_LENGTH` is `32 MiB` for that reason — an earlier 8 MiB
  budget would have answered a legal all-emoji paste with a bare 413 while the
  counter said it fit. A card at the ceiling is accepted; one character over
  answers 400 with a clear error instead of dropping text. The bound stays on
  purpose — it still guards the board JSON, the store and the sync queue.
- **Nothing is silent any more.** A live character counter under the field
  (`#card-text-count`) reports how much is written and turns red only past the
  server ceiling, replacing the "your paste did not fit" alert.
- **The board stays fast.** A multi-megabyte description would become a
  multi-megabyte DOM text node, so `main.js` renders only a
  `PREVIEW_MAX_CHARS` prefix on the card and swaps in the whole text when the
  preview is clicked.
- **The Agent1 sync queue carries it too.** The outbound queue is JSONL, so a
  big description becomes *one* very long line — a line-size cap or a
  bounded-buffer reader would let a card save on the board yet never reach
  Agent1. `enqueue()`/`read_queue()` use a plain file write and `read_text()`,
  so there is no such ceiling; a new test proves a multi-megabyte description
  comes back byte-identical and stays on a single line (the newlines inside it
  are JSON-escaped, so the reader cannot split it into two messages).
- **Tests.** `tests/test_card_text_limit.py` now pins all of it: no `maxlength`
  in either template or rendered page, no paste handler, a 1.6 MB description
  round-tripping create/update/re-read, the page-load payload
  (`GET /api/frames/board`) carrying the whole text, disk persistence and the
  Agent1 issue round-trip, the full card → issue → queue → issue → card path,
  400 above the cap, and the bounded preview.

## 2026-11-14 — Feature: card descriptions hold 100 000 characters, not 2 000

- **Problem.** A card description was capped at 2 000 characters in three
  places that had to agree: `security.MAX_CARD_TEXT_LEN` (server validation) and
  the hardcoded `maxlength="2000"` in both editors (`index.html`,
  `tree_view.html`). Pasting a stack trace or a pasted issue body was cut off
  with no message. Larger text could not be written or pasted at all.
- **Fix.** `MAX_CARD_TEXT_LEN` is now `100_000`, and the templates read it
  through Flask (`card_text_max_len`), so the browser and the server can never
  disagree. The bound is *raised, not removed*: it is still the last line of
  defence for the board JSON, the store and the Agent1 sync queue, and an
  unbounded field would be a paste-bomb. `tests/test_card_text_limit.py` pins
  the value, rejects a hardcoded `maxlength` in any editor, and proves the API
  round-trips a 100 000-character description.
- **Paste overflow is now visible.** The browser silently truncates a paste
  that exceeds `maxlength`, so `main.js` and `treeview.js` trim only the pasted
  text and say how many characters did not fit. Text already in the field is
  never touched.
- **The board stays readable.** A 100 000-character description would stretch
  its column, so `.card-text` is clamped to six lines (and breaks unbroken
  tokens); clicking it expands the text in place.
- **Data-loss fix on the Agent1 path.** `kanban_sync.card_to_issue_data()`
  assigned `evidence` only when the description contained a `\n\n---\n`
  delimiter, so a card synced to Agent1 without one arrived with an **empty**
  issue body. The whole description is now the evidence in that case.

## 2026-11-13 — Fix (part 2): Work button still refused because gate 1 lives in this repo's `.env`

- **Symptom.** After the resolver fix below, the Work button dialog was
  unchanged: `agent1 sync is not enabled for this board`, with "Agent1 sync"
  ticked.
- **Root cause: a config gap, not a code path.** The Work gate has two
  independent switches. The checkbox satisfies gate 2 (board file on disk held
  `{"sync": {"agent1": true}}`). Gate 1 — the process-level master switch
  `KANBAN_SYNC_ENABLED` — is resolved from the **Kanban repo root**'s `.env`.
  The operator's `KANBAN_SYNC_ENABLED=1` sits in `C:\Dev\Agent1\.env`, a
  different checkout, and nothing exported it into the Kanban process. With no
  `Kanban\.env` at all, `sync_enabled()` returned `False`, gate 1 failed, and
  the route answered with gate 2's message. Reproduced directly:
  `sync_enabled() = False` while `sync_allowed('agent1') = True`.
- **Fix (config).** Added `Kanban\.env` with `KANBAN_SYNC_ENABLED=1` and an
  absolute `KANBAN_WORKING_DIR=C:\Dev\Kanban\data`, plus `.env.example`
  documenting both gates, the cross-repo caveat, and the shared queue root.
- **`.gitignore`:** added `.env` / `.env.local` — the repo had no ignore rule for
  it, so a machine-local settings file risked being committed.
- **Test:** `tests/test_card_work_sync_switch.py::test_shipped_config_enables_both_sync_gates`
  pins the deployment contract (`.env` present, gate 1 on from the file alone,
  queue root shared with Agent1, `.env.example` tracked). Verified red with
  `.env` renamed away, green with it restored.
- **Docs:** README gained an "Agent1 sync settings" section: the two-gate table,
  the exact 409 text, why a sibling repo's `.env` does not apply, and the
  restart requirement.

## 2026-11-13 — Fix: Work button said "agent1 sync is not enabled" while the checkbox was ticked

- **Gap.** Pressing the card's Work button returned
  `409 {"error": "agent1 sync is not enabled for this board"}` even though
  "Agent1 sync" was checked in the board dialog. The card never reached Agent1.
- **Root cause: two resolvers for one switch.** The outbound gate
  `routes_cards._should_sync()` read the process-level master switch from
  `os.environ` only (`KANBAN_SYNC_ENABLED != "1"` → refuse). Every other
  consumer — app startup in `app.create_app()` and the inbound
  `QueueProcessor` — resolves it through `kanban_sync.sync_enabled()`, which
  reads the process environment first and then the repo `.env` file. An
  operator who flips the switch in `.env` therefore got a running sync pipeline
  whose Work button stayed shut. Worse, the gate reports a single message for
  both of its gates, so the 409 blamed the per-board opt-in — which was
  genuinely `{"agent1": true}` on disk — and pointed at the one setting that
  was correct.
- **Fix: one resolver, one truth.** `_should_sync()` now calls
  `kanban_sync.sync_enabled()`, so gate 1 is resolved exactly like the rest of
  the app; the per-board gate 2 is unchanged and still fails closed. The
  docstring records why reading `os.environ` directly here is wrong. The now
  unused `import os` was dropped from `routes_cards.py`.
- **Regression tests.** `tests/test_card_work_sync_switch.py` (5) drives the
  real Flask route: `.env`-only switch queues `card_work` (the reported
  failure, red before the fix); a board opt-out still yields the 409 that names
  it; master switch off in both layers writes nothing to the queue; an explicit
  process-env `0` overrides `.env`; and `_should_sync()` tracks
  `sync_enabled()`. Full suite: 251 passed.

## 2026-11-12 - Fix: pytest exit noise from a wedged pytest-current link

- **Gap.** Every tmp-using pytest run on the machine ended with
  Exception ignored in atexit callback + PermissionError: [WinError 5]
  on .../Temp/pytest-of-Holger/pytest-current - a wedged symlink
  (enumerable, but every open/stat/delete gets error 5: delete-pending
  after a crashed or privileged run). Exit code stayed 0, but the stderr
  noise makes run wrappers report failures and confuses the agent loop.
- **Root cause.** pytest registers cleanup_numbered_dir via texit;
  its cleanup_dead_symlinks(root) sweep does an unguarded
  left_dir.resolve().exists() that re-raises WinError 5 for such an
  entry instead of returning False. The link cannot be removed from
  userspace right now (rmdir/DeleteFileW/RemoveDirectoryW/rename all
  error 5); delete-pending names clear when the OS releases them, and a
  normal (unprivileged) shell cannot even recreate pytest-current
  (os.symlink -> WinError 1314), so this is a one-off artifact.
- **Fix: guard the sweep.** 	ests/conftest.py now arms
  _harden_pytest_temp_cleanup() at import: it wraps
  _pytest.pathlib.cleanup_dead_symlinks so an unstatable entry is
  skipped (OSError only; the wrap is idempotent and a no-op if pytest
  ever renames the function). Regression tests:
  	ests/test_pytest_temp_cleanup_guard.py (4).

## 2026-11-05 — Security: CSRF tokens now expire

- **Gap.** Tokens minted by the 2026-11-05 fix were immortal. The payload was
  pure randomness, so a token that once verified kept verifying forever: a
  stolen `kanban_csrf` cookie stayed usable indefinitely.
- **Fix: signed expiry inside the payload.** The payload is now
  `<entropy><issue-time><lifetime>`, all hex (32 + 16 + 8 chars), and all of
  it sits inside the HMAC region — so neither the issue time nor the lifetime
  can be stretched without breaking the signature, and expiry needs no
  server-side state. `csrf_token_is_current` refuses a token past its window;
  `issue_csrf_token` rotates one out on the next page load. The lifetime is
  baked in per token (read from `KANBAN_CSRF_MAX_AGE`, default 12 hours)
  rather than looked up at validation time, so changing the setting cannot
  reject a page's own still-valid token. Legacy tokens with no readable issue
  time count as expired and get rotated. No API changes; no frontend changes.
- **Tests.** New `tests/test_csrf_token_expiry.py` (13 tests) covers age
  reading, refusal of an old-but-correctly-signed token, tampering with the
  timestamp, legacy-token rotation, safe fallback for a malformed
  `KANBAN_CSRF_MAX_AGE`, and the production path end-to-end (`TESTING=False`):
  a stale token is refused with `"CSRF token expired"`, a fresh one still
  writes. Full suite is 212 passed.

## 2026-11-05 — Fix: every browser write was rejected with 403

- **Bug.** The CSRF guard shipped on 2026-11-03 broke the board in a real
  browser. `before_request` minted a fresh random token on *every* request,
  and validation compared the `X-CSRF-Token` header against that per-request
  value. A page carries the token from the GET that rendered it, so by the
  time the browser posted, the server expected a different number: every
  create/update/delete returned `403 {"error":"CSRF validation failed"}`.
  The suite never saw it — under `TESTING` a fixed token is configured, and
  no test built the app the way production does.
- **Fix: signed double-submit cookie.** The token is now
  `<payload>.<HMAC-SHA256(payload)>`, keyed by a server secret
  (`KANBAN_CSRF_SECRET`, or a random per-process secret). `issue_csrf_token`
  reuses the client's `kanban_csrf` cookie when its signature verifies and
  mints a new one otherwise, so the value is stable across reloads and tabs.
  Validation requires the header to match the cookie (the double-submit
  property) *and* the signature to verify, so an attacker who can set the
  cookie from outside cannot forge a passing pair. The cookie is written with
  `SameSite=Lax`, path `/`, and `Secure` when TLS is terminated upstream
  (`X-Forwarded-Proto`). No API changes; no frontend changes.
- **Tests.** New `tests/test_csrf_production_flow.py` builds the app with
  `TESTING` left off — the production path. It proves the page token is
  accepted, that a missing and a forged token are rejected, that the token
  survives consecutive writes, and that it is stable across requests. The
  three behavioural tests fail on the old code and pass on the new; the full
  suite is 199 passed.

## 2026-11-04 — Integrated cards get a colour and a filter

- **Integrated-card highlight.** A card linked to an Agent1 issue is now
  marked on the board: a left border and background tint (`.card-integrated`)
  plus a 🔗 badge, so it reads as "a card that belongs to the Agent1 system"
  at a glance. The colour adapts per theme (light, dark, high-contrast).
- **Filter.** The filter bar gains an "integrated" toggle chip. Turning it on
  keeps only cards whose id appears in `/api/cards/linked`; off (the default)
  is inactive and shows everything. It combines with search and the other
  filters under AND, and switching boards resets it.
- **API.** `GET /api/cards/linked` returns `{card_ids: [...]}` — the ids of
  cards with a mapping in this board's id map. It is read-only, needs no CSRF
  token, and reports an empty list when there is no id map.
- **Tests.** New `tests/test_linked_cards.py` (endpoint shape, empty-map case,
  no CSRF needed) and `tests/test_card_integrated_style.py` (CSS markers, badge
  markup, theme coverage). The JS filter helper already covers the integrated
  predicate in `tests/test_search_filter.js`.

## 2026-11-03 — CSRF tokens on every API write, and a quiet resolve no-op


- **Security: double-submit CSRF token.** Every mutating `/api/*` request
  (POST / PUT / DELETE) now requires an `X-CSRF-Token` header that matches
  the per-request token handed to the browser through the
  `<meta name="csrf-token">` tag. Requests without a matching token are
  rejected with 403, so a page on another origin can no longer mutate the
  board state of a user who happens to have the app open. Under `TESTING`
  the app uses a fixed token so test clients can send the header; the real
  guard still runs in tests, and requests that omit it keep failing with 403.
- **Tests.** New `tests/conftest.py` exports `TEST_CSRF_TOKEN` /
  `TEST_CSRF_HEADER`, and every test module that issues a mutating request
  merges the header in, so the suite exercises the guarded path rather than
  bypassing it.
- **Fix: untracked `issue_resolve` dead-lettered the queue.** The sync
  resolved an inbound resolve to a card id via `_resolve_card_id_for_message`,
  which reports where the id came from (`target_ref`, `map`, `locations` or
  `unmapped`). A resolve whose source this board never created can never gain
  a card by being retried, so it is now a quiet no-op keyed on that *origin*
  and is consumed as applied. Keying it on the message op instead swallowed
  every unresolved resolve, including a map entry pointing at a deleted card;
  that case stays loud and returns False. `test_kanban_sync.py` pins both
  branches plus the queue-level contract: an untracked resolve is applied once
  and produces no dead letter.

## 2026-11-02 — The card editor grows with its description field

- **Width follow.** Dragging the description field wider now widens the whole
  editor panel, so the other fields stay aligned inside it instead of the field
  poking out of the panel. The field is `resize: both` (it was `vertical`) and
  no longer carries a `max-width`, which would have capped the drag at the
  current panel width and left the feature doing nothing. `.card-modal-card`
  gains `flex: 0 0 auto` so its width is honoured inside the flex overlay
  instead of being pinned to its content-based minimum, plus `min-width: 0`;
  the existing `max-width: 94vw` still keeps the widened panel on screen.
- **Architecture.** The sizing maths lives in `static/modalwidth.js` as pure
  functions (`clamp`, `cardWidthForTextarea`, `planSizes`) so it is testable in
  Node without a browser; `main.js` only reads the DOM, writes the widths and
  owns the `ResizeObserver`. The observer watches the panel as well as the
  field, a `syncingCardWidth` flag stops the two writers from chasing each
  other, and each open resets to the stylesheet width so a width dragged for
  one card does not leak into the next.
- **Fix: the JS and CSS caps disagreed.** `planSizes` capped the panel at the
  full viewport while `style.css` caps it at `94vw`. Since `max-width` still
  applies to the inline width, the browser rendered a narrower panel than the
  field was sized for and the field overflowed — the exact bug the feature
  exists to prevent. Both now use the same 94% figure (`VIEWPORT_FRACTION`),
  and a test asserts the two numbers match.
- **Tests.** New `tests/test_modalwidth_js.py` drives the real shipped helper
  through Node (`tests/test_modalwidth_js.js`); `tests/test_card_modal.py` pins
  the CSS contract (`resize: both`, no `max-width`, the flex/min/max properties,
  full-width fields), the script load order before `main.js`, the `main.js`
  wiring, and the CSS/JS cap agreement.

## 2026-11-02 — Copyable card IDs + roomier card editor

- **Copyable card ID.** Every card now shows its ID on the board and, for
  existing cards, in a read-only field in the edit dialog — each with its own
  Copy button. Copying uses the async Clipboard API and falls back to a
  hidden-textarea `execCommand` path, so it works outside secure contexts
  (plain-HTTP LAN access). `CardId.copyText` is a pure helper in
  `static/cardid.js` that never raises: it reports success as a boolean, and
  both call sites then flash "Copied" / "Copy failed" feedback.
- **Fix: card ID row leaked onto "New card".** `.modal-id-field` sets
  `display: flex`, which overrides the `hidden` attribute, so a brand-new card
  showed an empty ID input and a dead Copy button. Added
  `.modal-id-field[hidden] { display: none; }` (same pattern already used by
  `.sfx-prompt[hidden]`).
- **Card editor sizing.** The editor inherited the 440px default panel with no
  `max-height` and no `overflow`, so on shorter viewports the form ran past the
  bottom of the screen and took the ID row and the Save/Cancel buttons with it.
  It now uses `.card-modal-card` (`width: min(640px, 94vw)`, `max-height: 88vh`,
  `overflow: auto`) and the description textarea is 8 rows and vertically
  resizable. The Copy button has a fixed min-width so its feedback label does
  not shift the row, and the ID input gets `min-width: 0` so it shrinks instead
  of overflowing.
- **Tests.** New `tests/test_card_modal.py` pins the copyable-ID markup, the
  `[hidden]` rule (verified to fail without the fix), the resized/scrolling
  editor, and the textarea height.

## 2026-11-01 — Card timestamps + date-range and tag filtering

Plan: `.docs/plans/2026-11-01-kard-filters-plan.md` (committed as `58ee11c`).

- **Card timestamps.** Cards now carry `created_at` (set at creation) and
  `updated_at` (refreshed on every content update), stored as ISO 8601 UTC
  strings in the board JSON. The card edit dialog shows both dates for
  existing cards (`#card-dates`).
- **Filter bar.** A new filter bar under the search field offers four
  calendar date-range pickers (created from/to, updated from/to) and one
  toggle chip per tag used on the board. All groups combine with AND; a
  range matches when its inclusive day span in browser-local time contains
  the card's timestamp; open ends are ignored; an empty tag selection is
  inactive. A Clear button resets everything; switching boards always
  starts unfiltered. Filtering is client-side only — hidden cards stay on
  the board untouched.
- **Architecture.** The matching rules moved to `static/search.js` as pure
  functions (`localDateOf`, `daySpan`, `dateRangesActive`, `filtersActive`,
  `matchesQuery`, `filterCard`) so they are unit-testable in Node without a
  browser; `main.js` only wires DOM events and calls `CardSearch.filterCard`.
- **Tests.** New Python suite `tests/test_dates.py` (server timestamps,
  full-journey store/API round-trip, JSON contract) and extended
  `tests/test_search_filter.js` (day-span boundaries, inclusive ranges,
  tag AND semantics, combined query+tag+date filtering). The board-wiring
  delegation test was updated for the new `filterCard` entry point.

## Earlier

- `fix(store): make the shared atomic write unique-named and retrying` (`e9eb508`)
- `fix(search): include card System property in Kanban board search` (`c1532ca`)
