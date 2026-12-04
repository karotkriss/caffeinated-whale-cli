"""A generated site Administrator password is kept sealed, never in clear on disk."""

from __future__ import annotations

import json
import stat

import pytest

from caffeinated_whale_cli.core import site_secrets
from caffeinated_whale_cli.core.errors import CwcliError


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("CWCLI_HOME", str(tmp_path))
    return tmp_path


BENCH = "/workspace/frappe-bench"


def _keep(project, site, password, bench=BENCH):
    site_secrets.remember(project, bench, site, site_secrets.seal(project, bench, site, password))


def test_a_kept_password_reads_back_and_is_not_on_disk_in_clear():
    _keep("proj", "erp.example.com", "Zq-generated-pw")

    assert site_secrets.reveal("proj", BENCH, "erp.example.com") == "Zq-generated-pw"
    raw = site_secrets.store_path().read_text()
    assert "Zq-generated-pw" not in raw
    assert stat.S_IMODE(site_secrets.store_path().stat().st_mode) == 0o600


def test_an_unknown_site_has_none():
    assert site_secrets.reveal("proj", BENCH, "nope.example.com") is None


def test_forgetting_removes_it_and_is_safe_to_repeat():
    _keep("proj", "erp.example.com", "pw")

    site_secrets.forget("proj", BENCH, "erp.example.com")
    site_secrets.forget("proj", BENCH, "erp.example.com")

    assert site_secrets.reveal("proj", BENCH, "erp.example.com") is None


def test_a_sealed_entry_moved_to_another_site_does_not_open():
    _keep("proj", "a.example.com", "pw-a")
    data = json.loads(site_secrets.store_path().read_text())
    data[f"proj|{BENCH}|b.example.com"] = data[f"proj|{BENCH}|a.example.com"]
    site_secrets.store_path().write_text(json.dumps(data))

    with pytest.raises(CwcliError):
        site_secrets.reveal("proj", BENCH, "b.example.com")


def test_forgetting_a_project_drops_only_that_projects_passwords():
    _keep("proj", "a.example.com", "pw-a")
    _keep("proj", "b.example.com", "pw-b")
    _keep("proj2", "a.example.com", "pw-other")

    site_secrets.forget_project("proj")

    assert site_secrets.reveal("proj", BENCH, "a.example.com") is None
    assert site_secrets.reveal("proj", BENCH, "b.example.com") is None
    assert site_secrets.reveal("proj2", BENCH, "a.example.com") == "pw-other"


def test_a_corrupt_store_refuses_to_seal_before_anything_is_kept():
    site_secrets.store_path().write_text("{not json")

    with pytest.raises(CwcliError) as exc:
        site_secrets.seal("proj", BENCH, "erp.example.com", "pw")

    assert exc.value.code == "site_secrets.unreadable"


def test_a_store_that_cannot_be_written_is_a_typed_error(monkeypatch):
    _keep("proj", "erp.example.com", "pw")

    def refuse(*_a, **_k):
        raise PermissionError("read-only file system")

    monkeypatch.setattr(site_secrets.os, "replace", refuse)
    with pytest.raises(CwcliError) as exc:
        site_secrets.forget("proj", BENCH, "erp.example.com")

    assert exc.value.code == "site_secrets.unwritable"


def test_same_named_sites_on_two_benches_keep_their_own_passwords():
    _keep("proj", "erp.localhost", "bench-0-pw", bench="/workspace/bench-0")
    _keep("proj", "erp.localhost", "bench-1-pw", bench="/workspace/bench-1")

    site_secrets.forget("proj", "/workspace/bench-1", "erp.localhost")

    assert site_secrets.reveal("proj", "/workspace/bench-0", "erp.localhost") == "bench-0-pw"
    assert site_secrets.reveal("proj", "/workspace/bench-1", "erp.localhost") is None


def test_carrying_copies_the_source_password_or_forgets_a_stale_target():
    _keep("proj", "a.localhost", "a-pw")
    _keep("q", "b.localhost", "stale-b-pw")

    site_secrets.carry(("proj", BENCH, "a.localhost"), ("q", BENCH, "b.localhost"))
    assert site_secrets.reveal("q", BENCH, "b.localhost") == "a-pw"

    site_secrets.carry(("proj", BENCH, "none.localhost"), ("q", BENCH, "b.localhost"))
    assert site_secrets.reveal("q", BENCH, "b.localhost") is None


def test_a_change_outside_cwcli_replaces_the_password_with_its_date():
    _keep("proj", "erp.example.com", "old-generated-pw")

    site_secrets.changed_outside("proj", BENCH, "erp.example.com")

    assert site_secrets.reveal("proj", BENCH, "erp.example.com") is None
    assert site_secrets.kept_at("proj", BENCH, "erp.example.com") is None
    assert site_secrets.changed_at("proj", BENCH, "erp.example.com").endswith("Z")
    assert "old-generated-pw" not in site_secrets.store_path().read_text()
    # A password cwcli keeps again later replaces the note.
    _keep("proj", "erp.example.com", "new-generated-pw")
    assert site_secrets.reveal("proj", BENCH, "erp.example.com") == "new-generated-pw"
    assert site_secrets.changed_at("proj", BENCH, "erp.example.com") is None


def test_a_change_to_a_site_cwcli_kept_nothing_for_records_nothing():
    _keep("proj", "erp.example.com", "pw-1")
    before = site_secrets.store_path().read_text()

    site_secrets.changed_outside("proj", BENCH, "other.example.com")

    assert site_secrets.store_path().read_text() == before
    assert site_secrets.changed_at("proj", BENCH, "other.example.com") is None


def test_a_change_to_every_site_marks_only_that_benches_sites():
    _keep("proj", "a.example.com", "pw-a")
    _keep("proj", "b.example.com", "pw-b")
    _keep("proj", "a.example.com", "pw-other-bench", bench="/workspace/frappe-bench-2")

    site_secrets.changed_outside("proj", BENCH, None)

    assert site_secrets.reveal("proj", BENCH, "a.example.com") is None
    assert site_secrets.reveal("proj", BENCH, "b.example.com") is None
    assert site_secrets.reveal("proj", "/workspace/frappe-bench-2", "a.example.com") == (
        "pw-other-bench"
    )
