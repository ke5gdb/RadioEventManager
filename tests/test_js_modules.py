"""Every browser ES module must parse as a module and only import names that exist.

`node --check file.js` does not reliably catch syntax errors in these files (it doesn't parse
them as modules), so a stray `)` once blanked the board and map. This runs the real check.
"""

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_browser_modules_parse_and_imports_resolve():
    result = subprocess.run(
        ["node", "--experimental-vm-modules", "--no-warnings", "scripts/check_js.mjs"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
