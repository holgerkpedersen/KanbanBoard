"""Run the Node unit test for the board API client from pytest.

pytest is the single test entry point for this repo (``python -m pytest tests``),
but ``static/boardapi.js`` and the ``Api`` object inside ``static/main.js`` are
plain browser JS. Rather than re-implement the client in Python -- which would
test a simulation of the shipped code -- this runs the real files with Node.

Why this test exists: the Ready checkbox on the board view threw
``Api.setCardReady is not a function``. The method had been added to
``boardapi.js`` (used by the tree view) but ``main.js`` keeps its own copy of
the ``Api`` object and never got it, and no test checked that every endpoint the
UI calls exists on the client that page loads. No jsdom is needed: the clients
only touch ``fetch`` and a CSRF meta tag, both stubbed.

The server half of the same contract (POST /api/cards/<id>/ready) is covered by
``tests/test_card_ready_lock.py``.
"""

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node is not installed")


def test_board_api_client():
    """Every Api method a page calls exists on that page's client."""
    script = ROOT / "tests" / "test_boardapi_js.js"
    proc = subprocess.run(
        [NODE, str(script)],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, (
        f"test_boardapi_js.js failed\n"
        f"--- stdout ---\n{proc.stdout}\n"
        f"--- stderr ---\n{proc.stderr}"
    )
    assert "ALL PASS" in proc.stdout, (
        f"test_boardapi_js.js did not report ALL PASS\n"
        f"--- stdout ---\n{proc.stdout}\n"
        f"--- stderr ---\n{proc.stderr}"
    )
