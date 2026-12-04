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


def _site_exists(inst, site: str) -> bool:
    code, _ = harness.exec_in_frappe(inst.name, f"test -d {inst.bench}/sites/{site}")
    return code == 0


def _wait_terminal(job_id: str) -> str:
    return harness.wait_until(
        lambda: (doc if _top(doc := _show(job_id)[0]).get("state") in _TERMINAL else None),
        timeout=900,
        interval=2,
        desc=f"job {job_id} to finish",
    )


def test_a_detached_site_with_a_generated_password_then_a_detached_drop(running_instance):
    """The whole remote-caller loop on a real bench: create a site as a detached job
    with a password cwcli generates and keeps (repeating the call returns the same
    job), log in with that password, then drop the site as a detached job, which
    also forgets the password."""
    from caffeinated_whale_cli.core import site_secrets

    inst = running_instance
    site = "cwe2e-detach.localhost"
    try:
        create = ("axi", "new-site", inst.name, site, "--generate-admin-password", "--detach")
        start = harness.run_cwcli(*create, "--request-id", "cwe2e-detach-create", timeout=120)
        assert start.returncode == 0, start.stdout + start.stderr
        job = _top(start.stdout)["job"]
        assert _top(start.stdout)["reused"] == "false", start.stdout

        again = harness.run_cwcli(*create, "--request-id", "cwe2e-detach-create", timeout=120)
        assert again.returncode == 0, again.stdout + again.stderr
        assert _top(again.stdout)["job"] == job and _top(again.stdout)["reused"] == "true"

        document = _wait_terminal(job)
        assert _top(document)["state"] == "succeeded", document
        assert "admin_password_kept: true" in document, document
        assert _site_exists(inst, site)

        # The kept password is real: Frappe accepts it for Administrator. It was never
        # on any document a caller read.
        password = site_secrets.reveal(inst.name, inst.bench, site)
        assert password and password not in start.stdout + again.stdout + document
        code, out = harness.exec_in_frappe(
            inst.name,
            "curl -s -o /dev/null -w '%{http_code}' "
            f"-H 'Host: {site}' --data-urlencode usr=Administrator "
            f"--data-urlencode pwd={password} http://127.0.0.1:8000/api/method/login",
        )
        assert code == 0 and out.strip().endswith("200"), out

        # A finished job is left as it is.
        stopped = harness.run_cwcli("axi", "jobs", "interrupt", job)
        assert stopped.returncode == 0, stopped.stdout
        assert "state: succeeded" in stopped.stdout
        assert "interrupt_requested: false" in stopped.stdout

        drop = harness.run_cwcli(
            "axi", "rm-site", inst.name, site, "--yes", "--if-present", "--detach",
            "--request-id", "cwe2e-detach-drop", timeout=120,
        )  # fmt: skip
        assert drop.returncode == 0, drop.stdout + drop.stderr
        dropped = _wait_terminal(_top(drop.stdout)["job"])
        assert _top(dropped)["state"] == "succeeded", dropped
        assert not _site_exists(inst, site)
        assert site_secrets.reveal(inst.name, inst.bench, site) is None
    finally:
        if _site_exists(inst, site):
            harness.run_cwcli("axi", "rm-site", inst.name, site, "--yes", timeout=600)
