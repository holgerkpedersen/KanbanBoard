"""Run the Node unit test for the Ready read-only helper from pytest.

pytest is the single test entry point for this repo (``python -m pytest tests``),
but ``static/cardlock.js`` is plain browser JS. Rather than re-implement the
lock logic in Python -- which would test a simulation of the shipped code --
this runs the real file with Node.

The module is DOM-independent (it writes ``disabled`` / ``hidden`` /
``textContent`` on plain objects), so no jsdom or browser is needed. The
server-side half of the same contract is covered by
``tests/test_card_ready_lock.py``.
"""

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node is not installed")


def test_card_lock_helper():
    """A Ready card's editor fields are disabled, and unlocking restores them."""
    script = ROOT / "tests" / "test_cardlock_js.js"
    proc = subprocess.run(
        [NODE, str(script)],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, (
        f"test_cardlock_js.js failed\n"
        f"--- stdout ---\n{proc.stdout}\n"
        f"--- stderr ---\n{proc.stderr}"
    )
    assert "ALL PASS" in proc.stdout, (
        f"test_cardlock_js.js did not report ALL PASS\n"
        f"--- stdout ---\n{proc.stdout}\n"
        f"--- stderr ---\n{proc.stderr}"
    )
