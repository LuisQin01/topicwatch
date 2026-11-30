"""Run the shipped p1.js race regressions using only Node's standard library."""

import shutil
import subprocess
from pathlib import Path

import pytest


def test_p1_quality_javascript():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for the actual p1.js DOM regressions")
    script = Path(__file__).parent / "js" / "p1_quality.test.cjs"
    result = subprocess.run(
        [node, "--test", str(script)], check=False, capture_output=True, text=True, timeout=30
    )
    assert result.returncode == 0, result.stdout + result.stderr
