"""``cwcli axi jobs list/show`` against a REAL job.

An agent or script follows the durable job the web UI's detached work writes,
without the web UI: it reads the job's state and pages through its events with
``axi jobs show``.

The job is a real ``unlock`` started through the shipped daemon's own API against
the shared instance, so the record, its events and its result are the ones the
worker writes; removing a site's locks folder leaves the instance as it found it.
"""

from __future__ import annotations

import pytest

from . import harness

pytestmark = [pytest.mark.e2e]

_TOKEN = "cwe2e-axi-jobs-token"
_TERMINAL = {"succeeded", "failed", "interrupted", "unknown", "needs_choice"}


@pytest.fixture
def unlock_job(running_instance):
    """A finished real ``unlock`` job, started through the shipped ``cwcli ui`` daemon."""
    with harness.ui_daemon(_TOKEN) as base:
        status, body = harness.api_call(
            base,
            "/api/v1/jobs",
            {
                "verb": "unlock",
                "target": {"project": running_instance.name, "site": harness.DEFAULT_SITE},
                "args": {},
            },
            token=_TOKEN,
        )
        assert status == 202, body
        job_id = body["data"]["id"]
        # Followed with the verb under test, the way a caller without the web UI would.
        harness.wait_until(
            lambda: _top(_show(job_id)[0]).get("state") in _TERMINAL,
            timeout=300,
            interval=1,
            desc=f"job {job_id} to finish",
        )
        yield type("J", (), {"id": job_id, "project": running_instance.name})


def _show(job_id: str, *flags: str) -> tuple[str, int]:
    result = harness.run_cwcli("axi", "jobs", "show", job_id, *flags, timeout=120)
    return result.stdout, result.returncode


def _top(document: str) -> dict[str, str]:
    """The document's top-level ``key: value`` lines."""
    out = {}
    for line in document.splitlines():
        if line and not line.startswith(" ") and ": " in line:
            key, value = line.split(": ", 1)
            out[key] = value
    return out


def test_a_finished_job_reads_back_and_pages_through_its_events(unlock_job):
    document, code = _show(unlock_job.id)
    top = _top(document)

    assert code == 0
    assert top["state"] == "succeeded", document
    assert top["verb"] == "unlock" and top["exit_code"] == "0"
    assert top["events_remaining"] == "0"
    rows = [line.strip() for line in document.splitlines() if line.startswith("  ")]
    types = {row.split(",")[2] for row in rows if row[:1].isdigit() and row.count(",") >= 2}
    assert {"job_started", "job_finished"} <= types, document
    # The worker's typed result is the core's own outcome.
    assert f"{harness.DEFAULT_SITE}/locks" in document.split("\nresult:", 1)[1], document

    first, _ = _show(unlock_job.id, "--limit", "1")
    assert _top(first)["next_after"] == "1"
    remaining = int(_top(first)["events_remaining"])
    assert remaining >= 1, first
    rest, _ = _show(unlock_job.id, "--after", "1", "--limit", "1000")
    assert _top(rest)["events_remaining"] == "0"
    assert f"events[{remaining}]" in rest


def test_the_list_names_the_job_and_an_unknown_id_is_not_found(unlock_job):
    listed = harness.run_cwcli("axi", "jobs", "list", "--project", unlock_job.project)
    assert listed.returncode == 0, listed.stdout + listed.stderr
    assert any(
        line.strip().startswith(f"{unlock_job.id},unlock,{unlock_job.project},")
        for line in listed.stdout.splitlines()
    ), listed.stdout

    unknown = harness.run_cwcli("axi", "jobs", "show", "20000101000000-000000000000")
    assert unknown.returncode == 1, unknown.stdout
    assert unknown.stdout.startswith("error: ")
    assert "cwcli axi jobs list" in unknown.stdout
