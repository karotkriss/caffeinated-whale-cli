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


def _keep(project, site, password):
    site_secrets.remember(project, site, site_secrets.seal(project, site, password))


def test_a_kept_password_reads_back_and_is_not_on_disk_in_clear():
    _keep("proj", "erp.example.com", "Zq-generated-pw")

    assert site_secrets.reveal("proj", "erp.example.com") == "Zq-generated-pw"
    raw = site_secrets.store_path().read_text()
    assert "Zq-generated-pw" not in raw
    assert stat.S_IMODE(site_secrets.store_path().stat().st_mode) == 0o600


def test_an_unknown_site_has_none():
    assert site_secrets.reveal("proj", "nope.example.com") is None


def test_forgetting_removes_it_and_is_safe_to_repeat():
    _keep("proj", "erp.example.com", "pw")

    site_secrets.forget("proj", "erp.example.com")
    site_secrets.forget("proj", "erp.example.com")

    assert site_secrets.reveal("proj", "erp.example.com") is None


def test_a_sealed_entry_moved_to_another_site_does_not_open():
    _keep("proj", "a.example.com", "pw-a")
    data = json.loads(site_secrets.store_path().read_text())
    data["proj/b.example.com"] = data["proj/a.example.com"]
    site_secrets.store_path().write_text(json.dumps(data))

    with pytest.raises(CwcliError):
        site_secrets.reveal("proj", "b.example.com")


def test_forgetting_a_project_drops_only_that_projects_passwords():
    _keep("proj", "a.example.com", "pw-a")
    _keep("proj", "b.example.com", "pw-b")
    _keep("proj2", "a.example.com", "pw-other")

    site_secrets.forget("proj")

    assert site_secrets.reveal("proj", "a.example.com") is None
    assert site_secrets.reveal("proj", "b.example.com") is None
    assert site_secrets.reveal("proj2", "a.example.com") == "pw-other"


def test_a_corrupt_store_refuses_to_seal_before_anything_is_kept():
    site_secrets.store_path().write_text("{not json")

    with pytest.raises(CwcliError) as exc:
        site_secrets.seal("proj", "erp.example.com", "pw")

    assert exc.value.code == "site_secrets.unreadable"


def test_a_store_that_cannot_be_written_is_a_typed_error(monkeypatch):
    _keep("proj", "erp.example.com", "pw")

    def refuse(*_a, **_k):
        raise PermissionError("read-only file system")

    monkeypatch.setattr(site_secrets.os, "replace", refuse)
    with pytest.raises(CwcliError) as exc:
        site_secrets.forget("proj", "erp.example.com")

    assert exc.value.code == "site_secrets.unwritable"
