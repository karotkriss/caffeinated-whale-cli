"""The job page's Copy log: the whole event log as plain text, run under node.

Each event becomes one line and each output block reads as the terminal shows it,
so a pasted log matches the Raw log view rather than the job's JSON events.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

MODULE = Path(__file__).resolve().parents[1] / "webui" / "src" / "data" / "follow.js"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")


def _log_text(events):
    script = (
        f"import {{ logText }} from {json.dumps(MODULE.as_uri())};\n"
        f"console.log(JSON.stringify(logText({json.dumps(events)})));\n"
    )
    out = subprocess.run(
        ["node", "--input-type=module"], input=script, capture_output=True, text=True, check=True
    )
    return json.loads(out.stdout)


def test_events_and_output_blocks_read_as_the_raw_log():
    events = [
        {"seq": 1, "type": "step_start", "at": "t1", "phase": "build", "message": "Building"},
        {"seq": 2, "type": "init_output", "data": {"text": "\x1b[32mok\x1b[0m line one\nhalf "}},
        {"seq": 3, "type": "init_output", "data": {"text": "line\r10%\r100%\n"}},
        {"seq": 4, "type": "step_end", "at": "t2", "phase": "build", "message": "Built"},
        {"seq": 5, "type": "init_output", "message": "still writing"},
    ]
    assert _log_text(events) == (
        "t1  build  Building\nok line one\n100%\nt2  build  Built\nstill writing\n"
    )


def test_an_empty_job_copies_nothing():
    assert _log_text([]) == ""
