"""Regression test: /tree-view controls must work in an IE-mode webview.

The reported bug: the "Expand all" and "Collapse all" buttons do nothing, and
the tree starts fully collapsed. Modern Chromium hides it, because the failure
is *environmental*: ``static/treeview.js`` is documented as ES5-only precisely
because the webviews rendering this page run in IE mode, which has **no**
``NodeList.prototype.forEach``. Every handler did

    document.querySelectorAll(sel).forEach(...)

so it threw ``document.querySelectorAll(...).forEach is not a function`` and
the buttons were dead on exactly the browsers they were written for.

This test therefore drives the REAL page in a real browser with that one API
removed before any page script runs, then asserts the buttons actually change
the DOM. A plain Chromium run cannot catch this class of bug.

Playwright is optional: the module skips when it (or a browser binary) is
unavailable, like the Node-based JS tests skip without ``node``.
"""

import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.agent1 import create_app

from conftest import TEST_CSRF_HEADER, TEST_CSRF_TOKEN

sync_playwright = pytest.importorskip(
    "playwright.sync_api", reason="playwright is not installed"
).sync_playwright

CSRF = {"X-Requested-With": "XMLHttpRequest", **TEST_CSRF_HEADER}

# Runs in the page: report how each nested <ul> and toggle icon looks.
PROBE = """() => {
  const uls = Array.prototype.slice.call(
    document.querySelectorAll(".tree ul")
  );
  return {
    displays: uls.map(function (u) { return u.style.display || "(empty)"; }),
    expandedIcons: document.querySelectorAll(".toggle-icon.expanded").length,
  };
}"""


@pytest.fixture()
def board(tmp_path):
    """A live app with a parent -> child -> grandchild tree, served on a port."""
    from werkzeug.serving import make_server

    app = create_app(working_dir=str(tmp_path / "board"))
    app.config["TESTING"] = True
    app.config["TEST_CSRF_TOKEN"] = TEST_CSRF_TOKEN
    app.config["TESTING"] = True

    client = app.test_client()
    frame_id = client.post(
        "/api/frames", json={"title": "Issues"}, headers=CSRF
    ).get_json()["id"]

    def add(title, parent=""):
        body = {"title": title, "frame_id": frame_id}
        if parent:
            body["parent_id"] = parent
        resp = client.post("/api/cards", json=body, headers=CSRF)
        assert resp.status_code == 201, resp.get_json()
        return resp.get_json()["id"]

    child = add("child card", add("parent card"))
    add("grandchild card", child)

    server = make_server("127.0.0.1", 0, app, threaded=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/tree-view"
    finally:
        server.shutdown()
        thread.join(timeout=10)


@pytest.fixture(scope="module")
def browser():
    try:
        with sync_playwright() as pw:
            instance = pw.chromium.launch()
            try:
                yield instance
            finally:
                instance.close()
    except Exception as exc:  # missing binary, sandbox, etc.
        pytest.skip(f"chromium unavailable: {exc}")


def _open(browser, url, ie_mode):
    page = browser.new_page()
    errors = []
    page.on("pageerror", lambda err: errors.append(str(err)))
    if ie_mode:
        # IE-mode webviews never had NodeList.prototype.forEach.
        page.add_init_script("delete NodeList.prototype.forEach;")
    page.goto(url, wait_until="networkidle")
    page.wait_for_selector("#tree-root .card-parent", timeout=20000)
    time.sleep(0.3)
    return page, errors


def test_expand_and_collapse_work_in_ie_mode(browser, board):
    """Both buttons must change the DOM when NodeList.forEach is absent."""
    page, errors = _open(browser, board, ie_mode=True)
    try:
        before = page.evaluate(PROBE)
        assert before["displays"], "the tree rendered no nested lists"
        # The page starts with the tree expanded (only the top list visible).
        assert before["expandedIcons"] >= 1

        page.click("#collapse-all")
        time.sleep(0.3)
        collapsed = page.evaluate(PROBE)
        assert "none" in collapsed["displays"], (
            "Collapse all did not hide any nested list — the handler threw "
            f"(page errors: {errors})"
        )
        assert collapsed["expandedIcons"] == 0

        page.click("#expand-all")
        time.sleep(0.3)
        expanded = page.evaluate(PROBE)
        assert expanded["displays"] == before["displays"], (
            "Expand all did not restore every nested list"
        )
        assert expanded["expandedIcons"] == before["expandedIcons"]

        assert errors == [], f"page raised JS errors: {errors}"
    finally:
        page.close()


def test_tree_expands_on_load_in_ie_mode(browser, board):
    """The initial auto-expand must not be killed by the same missing API."""
    page, errors = _open(browser, board, ie_mode=True)
    try:
        state = page.evaluate(PROBE)
        assert state["expandedIcons"] >= 1, (
            "the tree did not auto-expand on load in IE mode "
            f"(page errors: {errors})"
        )
        assert errors == [], f"page raised JS errors: {errors}"
    finally:
        page.close()
