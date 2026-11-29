"use strict";

// Read-only behaviour for a card that is Ready.
//
// "Ready" is the user's go-ahead for Agent1 to build the card. While it is
// ticked the server refuses every content change (title, description, tags,
// system, status, parent, column) with 409, and it refuses delete. Without a
// UI counterpart the editor would still open, let the user rewrite everything
// and only then answer with an alert: the work is lost at the last moment.
//
// This file holds only DOM-independent logic -- it takes plain objects that
// expose `disabled` / `hidden` / `textContent`, not a document -- so the Node
// test in tests/test_cardlock_js.js runs the REAL shipped code instead of a
// copy of it. main.js and treeview.js load it as the global `CardLock`.

(function (root) {
  // Every input the server treats as card content. The Ready checkbox itself
  // is NOT here: unticking it is the only way out of the lock.
  var LOCKED_FIELD_IDS = [
    "card-title",
    "card-text",
    "card-tags",
    "card-system",
    "card-status",
    "card-parent",
    "card-frame",
  ];

  // The ids of the fields the lock covers. Returned as a copy so a caller
  // that sorts or splices it cannot corrupt the next call.
  function fieldIds() {
    return LOCKED_FIELD_IDS.slice();
  }

  // A card is locked exactly when it is Ready. An absent card (a new card
  // being written) is never locked, and a missing flag counts as not Ready.
  function isLocked(card) {
    return Boolean(card) && card.ready === true;
  }

  // The sentence shown above the editor fields, or "" when the card is free.
  function noticeText(card) {
    if (!isLocked(card)) return "";
    return (
      "This card is Ready, so it is read-only: Agent1 builds it as it is. " +
      "Untick Ready on the card to edit it again."
    );
  }

  // Trim a value, mapping anything non-string to "".
  function text(value) {
    return typeof value === "string" ? value.trim() : "";
  }

  // Normalise a tag list for comparison: strings only, trimmed, no blanks.
  function tags(value) {
    if (!Array.isArray(value)) return [];
    return value.map(text).filter(Boolean);
  }

  // True when the editor's current values differ from what the server stores.
  //
  // This matters for one reason: unticking Ready is persisted immediately, so
  // ticking Ready *while unsaved edits sit in the form* would freeze those
  // edits and silently drop them on the next open. Callers refuse that tick.
  //   snapshot: { title, text, tags, system, status, parentId, frameId }
  function hasPendingChanges(snapshot, card) {
    if (!card) return false;
    var now = snapshot || {};
    if (text(now.title) !== text(card.title)) return true;
    if (text(now.text) !== text(card.text)) return true;
    if (text(now.system) !== text(card.system)) return true;
    if (JSON.stringify(tags(now.tags)) !== JSON.stringify(tags(card.tags))) return true;
    // Status and the two placement fields are optional in some editors, so an
    // undefined value means "this editor does not edit it" rather than "clear".
    if (now.status !== undefined && text(now.status) !== text(card.status)) return true;
    if (now.parentId !== undefined && text(now.parentId) !== text(card.parent_id)) return true;
    if (now.frameId !== undefined && text(now.frameId) !== text(card.frame_id)) return true;
    return false;
  }

  // Apply the lock to a bundle of plain element-likes:
  //   { fields: [element, ...], notice: element|null, save: element|null }
  // Returns true when the card is locked, so callers can branch on the result.
  function applyLock(elements, card) {
    var parts = elements || {};
    var locked = isLocked(card);

    (parts.fields || []).forEach(function (field) {
      if (field) field.disabled = locked;
    });

    var notice = parts.notice;
    if (notice) {
      notice.textContent = noticeText(card);
      notice.hidden = !locked;
    }

    // A disabled Save makes the state visible where the user acts, and the
    // submit handler refuses anyway in case the button is re-enabled.
    if (parts.save) parts.save.disabled = locked;

    return locked;
  }

  var api = {
    fieldIds: fieldIds,
    isLocked: isLocked,
    noticeText: noticeText,
    hasPendingChanges: hasPendingChanges,
    applyLock: applyLock,
  };

  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  } else {
    root.CardLock = api;
  }
})(typeof window !== "undefined" ? window : globalThis);
