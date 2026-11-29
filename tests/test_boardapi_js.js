/*
 * Node test for the shared board API client in static/boardapi.js.
 *
 * Why this file exists: the Ready checkbox on the BOARD view (main.js) threw
 * "Api.setCardReady is not a function". The method was added to boardapi.js
 * and treeview.js, but main.js keeps its OWN copy of the Api object and never
 * got the new method. Nothing tested that every endpoint the UI calls exists
 * on both clients, so the gap reached the user as a broken button.
 *
 * This test runs the REAL shipped code (no jsdom): it loads boardapi.js in a
 * fake browser global, drives each method through a stubbed fetch, and asserts
 * the method every page calls is present on BOTH clients. A method added to
 * one client and forgotten on the other now fails here.
 */
const assert = require("assert");
const fs = require("fs");
const path = require("path");
const vm = require("vm");

// Checks run in order; async ones are awaited so a failure fails the run (and
// an unhandled rejection cannot crash the process after a "PASS" line).
let passes = 0;
const queue = [];
function check(name, fn) {
  queue.push(async () => {
    await fn();
    passes += 1;
    console.log("PASS " + name);
  });
}

// ---- Load the REAL boardapi.js as a browser would -------------------------
// The UMD wrapper prefers `module.exports` when present, so run it in a context
// with no `module`: that is the branch that sets `root.BoardApi`.
function loadBoardApi(fetchStub) {
  const src = fs.readFileSync(
    path.join(__dirname, "../src/agent1/static/boardapi.js"),
    "utf8"
  );
  // boardapi.js reads the CSRF meta tag at load time, so it needs a document.
  // The sandbox owns `fetch` because the module closes over its own global.
  const sandbox = {
    self: {},
    console,
    fetch: fetchStub || (() => Promise.resolve({ ok: true, status: 204 })),
    document: {
      querySelector() { return null; },
      cookie: "",
    },
  };
  vm.createContext(sandbox);
  vm.runInContext(src, sandbox);
  return sandbox.self.BoardApi;
}

const BoardApi = loadBoardApi();

// ---- Load main.js's Api the same way the board page gets it ---------------
// main.js is not a module and its top-level `const Api` is not reachable from
// outside the script (a vm `const` does not attach to globalThis), so extract
// the Api block by line range and evaluate that verbatim. The range is derived
// from the file, not hardcoded: if the block moves, the test still finds it;
// if it cannot be found, the test fails loudly instead of passing vacuously.
function extractMainApiSource() {
  const src = fs.readFileSync(
    path.join(__dirname, "../src/agent1/static/main.js"),
    "utf8"
  );
  const lines = src.replace(/\r\n/g, "\n").split("\n");
  let start = -1;
  for (let i = 0; i < lines.length; i += 1) {
    if (/^const Api = \{$/.test(lines[i])) {
      start = i;
      break;
    }
  }
  assert.notStrictEqual(start, -1, "main.js: `const Api = {` not found");
  let end = -1;
  for (let i = start + 1; i < lines.length; i += 1) {
    if (/^\};$/.test(lines[i])) {
      end = i;
      break;
    }
  }
  assert.notStrictEqual(end, -1, "main.js: end of the Api block not found");
  return lines.slice(start, end + 1).join("\n");
}

function loadMainApi() {
  const sandbox = {
    console,
    api: (method, p) => ({ method, path: p }),
    currentCsrfToken: () => "test-token",
  };
  vm.createContext(sandbox);
  // `const Api` is script-local, so return it from the evaluated source.
  const value = vm.runInContext(
    extractMainApiSource() + "\nApi;",
    sandbox
  );
  assert.ok(value && typeof value === "object", "main.js Api did not evaluate");
  return value;
}

const MainApi = loadMainApi();

// ---- 1. The method that broke --------------------------------------------
check("boardapi exposes setCardReady", () => {
  assert.strictEqual(typeof BoardApi.Api.setCardReady, "function");
});

check("main.js Api exposes setCardReady (the board view's Ready checkbox)", () => {
  assert.ok(MainApi, "main.js Api did not load");
  assert.strictEqual(
    typeof MainApi.setCardReady,
    "function",
    "main.js has its own Api object; a method missing there is the " +
      '"Api.setCardReady is not a function" bug'
  );
});

// ---- 2. The general guard: no page may call a method its client lacks -----
// Every Api.<method> called from a page script must exist on that page's client.
check("every Api method main.js calls exists on main.js's Api", () => {
  const src = fs.readFileSync(
    path.join(__dirname, "../src/agent1/static/main.js"),
    "utf8"
  );
  const called = new Set();
  for (const m of src.matchAll(/\bApi\.([A-Za-z_]\w*)/g)) called.add(m[1]);
  const missing = [...called].filter((k) => typeof MainApi[k] !== "function");
  assert.deepStrictEqual(
    missing,
    [],
    "main.js calls methods its own Api does not define: " + missing.join(", ")
  );
});

check("every Api method treeview.js calls exists on boardapi's Api", () => {
  const src = fs.readFileSync(
    path.join(__dirname, "../src/agent1/static/treeview.js"),
    "utf8"
  );
  const called = new Set();
  for (const m of src.matchAll(/\bApi\.([A-Za-z_]\w*)/g)) called.add(m[1]);
  const missing = [...called].filter((k) => typeof BoardApi.Api[k] !== "function");
  assert.deepStrictEqual(
    missing,
    [],
    "treeview.js calls methods boardapi.js does not define: " + missing.join(", ")
  );
});

// ---- 3. The endpoint contract: Ready posts to /ready ----------------------
// A one-click toggle must never rewrite the description, so it needs its own
// endpoint. Assert the URL and body shape against a stubbed fetch.
check("setCardReady POSTs {ready:true} to /api/cards/<id>/ready", async () => {
  const seen = [];
  // Re-load so the module closes over the stubbed fetch.
  const fresh = loadBoardApi((url, opts) => {
    seen.push({ url, opts });
    return Promise.resolve({
      ok: true,
      status: 200,
      headers: { get() { return null; } },
      json: () => Promise.resolve({ ready: true }),
    });
  });
  await fresh.Api.setCardReady("abc123", true);
  assert.strictEqual(seen.length, 1, "expected exactly one request");
  assert.strictEqual(seen[0].url, "/api/cards/abc123/ready");
  assert.strictEqual(seen[0].opts.method, "POST");
  assert.strictEqual(JSON.parse(seen[0].opts.body).ready, true);
});

check("setCardReady coerces a falsy ready to false (untick)", async () => {
  const seen = [];
  const fresh = loadBoardApi((url, opts) => {
    seen.push({ url, opts });
    return Promise.resolve({
      ok: true,
      status: 200,
      headers: { get() { return null; } },
      json: () => Promise.resolve({ ready: false }),
    });
  });
  await fresh.Api.setCardReady("abc123", undefined);
  assert.strictEqual(JSON.parse(seen[0].opts.body).ready, false);
});

// Run every queued check in order; a rejection fails the process.
// "ALL PASS" is the marker tests/test_boardapi_js.py looks for, matching the
// other *_js.js tests in this repo.
(async () => {
  for (const run of queue) await run();
  console.log("\n" + passes + " boardapi checks passed");
  console.log("ALL PASS");
})().catch((err) => {
  console.error("FAIL " + err.message);
  process.exit(1);
});

