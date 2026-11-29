/*
 * Node test for the Ready read-only helper in static/cardlock.js.
 *
 * No browser/jsdom needed: the module only reads `card.ready` and writes
 * `disabled` / `hidden` / `textContent` on plain objects, so tiny fakes that
 * implement exactly those surfaces are enough. This runs the REAL shipped code
 * against the same contract main.js and treeview.js use.
 */
const assert = require("assert");
const CardLock = require("../src/agent1/static/cardlock.js");

let passes = 0;
function check(name, fn) {
  fn();
  passes += 1;
  console.log("PASS " + name);
}

// A fake form field: only the properties the lock is allowed to touch.
function fakeField() {
  return { disabled: false };
}

// A fake notice element: starts visible with stale text, as it would after a
// previous card that was not locked.
function fakeNotice() {
  return { hidden: false, textContent: "stale" };
}

function bundle() {
  return {
    fields: CardLock.fieldIds().map(fakeField),
    notice: fakeNotice(),
    save: fakeField(),
  };
}

check("a Ready card is locked", () => {
  assert.strictEqual(CardLock.isLocked({ ready: true }), true);
});

check("a card that is not Ready is not locked", () => {
  assert.strictEqual(CardLock.isLocked({ ready: false }), false);
});

check("a missing ready flag counts as not Ready", () => {
  assert.strictEqual(CardLock.isLocked({ title: "no flag" }), false);
});

check("a new card (no object yet) is never locked", () => {
  assert.strictEqual(CardLock.isLocked(null), false);
  assert.strictEqual(CardLock.isLocked(undefined), false);
});

check("only a literal true locks: a string does not", () => {
  assert.strictEqual(CardLock.isLocked({ ready: "true" }), false);
});

check("the notice explains the way out and is empty when unlocked", () => {
  const lockedText = CardLock.noticeText({ ready: true });
  assert.ok(lockedText.length > 0, "locked notice must not be empty");
  assert.ok(/read-only/i.test(lockedText), "notice must say it is read-only");
  assert.ok(/untick ready/i.test(lockedText), "notice must say how to unlock");
  assert.strictEqual(CardLock.noticeText({ ready: false }), "");
});

check("locking disables every content field and the Save button", () => {
  const parts = bundle();
  const locked = CardLock.applyLock(parts, { ready: true });
  assert.strictEqual(locked, true);
  assert.strictEqual(parts.fields.length, CardLock.fieldIds().length);
  parts.fields.forEach((field) => assert.strictEqual(field.disabled, true));
  assert.strictEqual(parts.save.disabled, true);
  assert.strictEqual(parts.notice.hidden, false);
  assert.ok(parts.notice.textContent.length > 0);
});

check("unlocking re-enables everything and hides the notice", () => {
  const parts = bundle();
  const locked = CardLock.applyLock(parts, { ready: false });
  assert.strictEqual(locked, false);
  parts.fields.forEach((field) => assert.strictEqual(field.disabled, false));
  assert.strictEqual(parts.save.disabled, false);
  assert.strictEqual(parts.notice.hidden, true);
  assert.strictEqual(parts.notice.textContent, "");
});

check("the lock is reversible on the SAME elements, card after card", () => {
  // The modal is reused: opening a Ready card after a free one must lock it,
  // and opening a free card after a Ready one must free it again.
  const parts = bundle();
  CardLock.applyLock(parts, { ready: true });
  CardLock.applyLock(parts, { ready: false });
  assert.strictEqual(parts.fields[0].disabled, false);
  assert.strictEqual(parts.notice.hidden, true);
  CardLock.applyLock(parts, { ready: true });
  assert.strictEqual(parts.fields[0].disabled, true);
  assert.strictEqual(parts.notice.hidden, false);
});

check("the Ready checkbox is not a locked field", () => {
  // Unticking Ready is the only way out, so it must stay usable.
  assert.strictEqual(CardLock.fieldIds().indexOf("card-ready"), -1);
  assert.strictEqual(CardLock.fieldIds().indexOf("card-title"), 0);
});

check("fieldIds() cannot be mutated through the returned array", () => {
  const ids = CardLock.fieldIds();
  const expected = CardLock.fieldIds().length;
  ids.push("card-ready");
  ids.length = 0;
  assert.strictEqual(CardLock.fieldIds().length, expected);
});

check("missing optional parts do not raise", () => {
  assert.strictEqual(CardLock.applyLock({ fields: [null] }, { ready: true }), true);
  assert.strictEqual(CardLock.applyLock({}, { ready: true }), true);
  assert.strictEqual(CardLock.applyLock(null, { ready: true }), true);
});

// --- hasPendingChanges: "may Ready be ticked right now?" ---------------------
// Ticking Ready freezes what the SERVER holds, so ticking it while unsaved
// edits sit in the form would silently drop those edits. The editor refuses
// that tick, and this predicate is what it asks.
const storedCard = {
  title: "Ship the lock",
  text: "The card is read-only once Ready.",
  system: "kanban",
  tags: ["ui", "lock"],
  status: "todo",
  parent_id: "",
  frame_id: "frame-1",
};

function form(overrides) {
  return Object.assign(
    {
      title: storedCard.title,
      text: storedCard.text,
      system: storedCard.system,
      tags: storedCard.tags.slice(),
      status: storedCard.status,
      parentId: storedCard.parent_id,
      frameId: storedCard.frame_id,
    },
    overrides || {}
  );
}

check("an untouched form has no pending changes", () => {
  assert.strictEqual(CardLock.hasPendingChanges(form(), storedCard), false);
});

check("tags compare as a normalised set, not as raw text", () => {
  // " ui , lock " typed by hand is the same card: no edit to lose.
  assert.strictEqual(CardLock.hasPendingChanges(form({ tags: [" ui", "lock "] }), storedCard), false);
  assert.strictEqual(CardLock.hasPendingChanges(form({ tags: ["ui", "lock", ""] }), storedCard), false);
  assert.strictEqual(CardLock.hasPendingChanges(form({ tags: ["ui"] }), storedCard), true);
  assert.strictEqual(CardLock.hasPendingChanges(form({ tags: ["ui", "lock", "new"] }), storedCard), true);
});

check("editing any compared field counts as a pending change", () => {
  assert.strictEqual(CardLock.hasPendingChanges(form({ title: "Other" }), storedCard), true);
  assert.strictEqual(CardLock.hasPendingChanges(form({ text: "rewritten" }), storedCard), true);
  assert.strictEqual(CardLock.hasPendingChanges(form({ system: "other" }), storedCard), true);
  assert.strictEqual(CardLock.hasPendingChanges(form({ status: "done" }), storedCard), true);
  assert.strictEqual(CardLock.hasPendingChanges(form({ parentId: "card-9" }), storedCard), true);
  assert.strictEqual(CardLock.hasPendingChanges(form({ frameId: "frame-2" }), storedCard), true);
});

check("whitespace-only differences are not an edit", () => {
  assert.strictEqual(CardLock.hasPendingChanges(form({ title: "  Ship the lock  " }), storedCard), false);
  assert.strictEqual(CardLock.hasPendingChanges(form({ text: storedCard.text + "\n" }), storedCard), false);
});

check("a field the editor does not edit is skipped, not read as cleared", () => {
  // The board editor has no status/column field. Passing undefined must not
  // look like "the user cleared it" -- that would block every tick on it.
  const boardForm = { title: storedCard.title, text: storedCard.text,
    system: storedCard.system, tags: storedCard.tags.slice(), parentId: "" };
  assert.strictEqual(CardLock.hasPendingChanges(boardForm, storedCard), false);
});

check("a new card has nothing to lose, and no card means no changes", () => {
  assert.strictEqual(CardLock.hasPendingChanges({ title: "typed" }, null), false);
  assert.strictEqual(CardLock.hasPendingChanges(null, null), false);
});

check("a card with no text and an empty form has no pending changes", () => {
  const empty = { title: "t", text: undefined, system: undefined, tags: undefined };
  assert.strictEqual(
    CardLock.hasPendingChanges({ title: "t", text: "", system: "", tags: [] }, empty),
    false
  );
});

console.log("ALL PASS (" + passes + ")");
