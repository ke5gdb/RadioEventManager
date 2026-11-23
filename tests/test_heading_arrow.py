"""Direction-of-travel arrow: the pure show/hide helper (run in Node) and the data plumbing."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from rem.schemas import ResourceOut

ROOT = Path(__file__).resolve().parent.parent

SCRIPT = """
import {
  headingArrowAngle as a, headingText as t, HEADING_MIN_MPS as min,
} from '/shared/js/maplayers.js';
const ok = { course: 270, speed_mps: 8, stale: false };
console.log(JSON.stringify([
  min, a(ok), a({ ...ok, course: -90 }), a({ ...ok, speed_mps: 2.2 }), a({ ...ok, speed_mps: min }),
  a({ ...ok, stale: true }), a({ ...ok, course: null }), a({ ...ok, speed_mps: null }),
  a({ stale: false }), t(ok, 'mi'), t(ok, 'km'), t({ ...ok, speed_mps: 1 }),
]));
"""


def test_resource_out_carries_course_and_speed():
    assert {"last_course", "last_speed"} <= set(ResourceOut.model_fields)


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_heading_arrow_helper():
    src = (ROOT / "rem_shared/static/js/maplayers.js").read_text(encoding="utf-8")
    src = src.replace("'/shared/js/maplayers.js'", "'x'")
    tmp = ROOT / "data" / "_heading_test.mjs"
    tmp.parent.mkdir(exist_ok=True)
    mod = tmp.with_name("_maplayers_copy.mjs")
    mod.write_text(src, encoding="utf-8")
    tmp.write_text(
        SCRIPT.replace("/shared/js/maplayers.js", "./_maplayers_copy.mjs"), encoding="utf-8"
    )
    try:
        out = subprocess.run(
            ["node", "--no-warnings", str(tmp)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
        )
    finally:
        tmp.unlink(missing_ok=True)
        mod.unlink(missing_ok=True)
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout)
    assert got[0] == pytest.approx(2.2352)
    assert got[1:9] == [270, 270, None, 270, None, None, None, None]
    assert got[9] == "heading 270\u00b0 (W) \u00b7 18 mph"
    assert got[10] == "heading 270\u00b0 (W) \u00b7 29 km/h"
    assert got[11] is None
