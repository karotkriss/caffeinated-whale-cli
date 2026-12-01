"""``restore --send`` picks its backup from the command line.

``--latest`` and ``--backup-file`` select the backup set to send (its database
plus the matching public files, private files and site config) without the
interactive menu, so a send can be scripted. Without either, a TTY still gets
the menu and a non-TTY refuses with a non-zero exit instead of hanging.
These tests drive the real grouping and selection code over scan records shaped
exactly as ``scan_backups_for_all_sites`` builds them; only the container and
the sendme subprocess are stubbed (the copy-out records what would be sent).
"""

from __future__ import annotations

import pytest
import typer

from caffeinated_whale_cli.commands import restore as restore_mod
from caffeinated_whale_cli.core import restore as core_restore
from caffeinated_whale_cli.core.envelope import Result, Status

SITE = "development.localhost"
OTHER = "other.localhost"

NEW = "20251112_105638"
OLD = "20251111_090000"


def _record(site: str, filename: str) -> dict:
    parsed = core_restore.parse_backup_filename(
        filename, site_slug=core_restore.transform_site_name_to_backup_format(site)
    )
    assert parsed is not None
    parsed["full_path"] = f"/bench/sites/{site}/private/backups/{filename}"
    parsed["site_dir"] = site
    return parsed


def _set(site: str, ts: str, *, with_files: bool) -> list[dict]:
    slug = core_restore.transform_site_name_to_backup_format(site)
    names = [f"{ts}-{slug}-database.sql.gz"]
    if with_files:
        names += [
            f"{ts}-{slug}-files.tar",
            f"{ts}-{slug}-private-files.tar",
            f"{ts}-{slug}-site_config_backup.json",
        ]
    return [_record(site, n) for n in names]


BACKUPS = (
    _set(SITE, NEW, with_files=True)
    + _set(SITE, OLD, with_files=False)
    + _set(OTHER, "20251113_120000", with_files=True)
)


class _SentError(Exception):
    """Raised by the stubbed copy-out once it has recorded the payload."""


@pytest.fixture
def send(monkeypatch):
    sent: list[list[str]] = []
    menu_calls: list[object] = []
    preflight_calls: list[object] = []

    def copy_out(container, files, dest):
        sent.append(list(files))
        raise _SentError

    def site_preflight(project, *, site, bench_path):
        preflight_calls.append(site)
        return Result(status=Status.OK, data=site or SITE)

    def menu(options, site, offer_remote):
        menu_calls.append(options)
        return None  # cancelled

    monkeypatch.setattr(restore_mod, "_get_frappe_container", lambda project: object())
    monkeypatch.setattr(
        restore_mod.core_restore, "scan_backups_for_all_sites", lambda c, b: list(BACKUPS)
    )
    monkeypatch.setattr(restore_mod.core_restore, "site_preflight", site_preflight)
    monkeypatch.setattr(restore_mod.core_restore, "copy_backup_files_out", copy_out)
    monkeypatch.setattr(restore_mod, "_check_transfer_free_space", lambda *a, **k: None)
    monkeypatch.setattr(restore_mod, "_render_backup_menu", menu)
    monkeypatch.setattr(restore_mod.sys.stdin, "isatty", lambda: False)

    def run(**kwargs):
        params = dict(site=SITE, bench_path="/bench", verbose=False)
        params.update(kwargs)
        restore_mod._run_send("proj", **params)

    run.sent = sent
    run.menu_calls = menu_calls
    run.preflight_calls = preflight_calls
    return run


def _names(paths: list[str]) -> list[str]:
    return [p.rsplit("/", 1)[-1] for p in paths]


def test_latest_sends_the_newest_target_set_with_its_files(send):
    with pytest.raises(_SentError):
        send(latest=True)

    slug = "development_localhost"
    assert _names(send.sent[0]) == [
        f"{NEW}-{slug}-database.sql.gz",
        f"{NEW}-{slug}-files.tar",
        f"{NEW}-{slug}-private-files.tar",
        f"{NEW}-{slug}-site_config_backup.json",
    ]
    # The newer other-site backup is never picked by --latest.
    assert send.menu_calls == []


def test_latest_without_site_resolves_the_target_site(send):
    with pytest.raises(_SentError):
        send(site=None, latest=True)

    assert send.preflight_calls == [None]
    assert _names(send.sent[0])[0] == f"{NEW}-development_localhost-database.sql.gz"


def test_backup_file_sends_that_set_from_any_site(send):
    filename = "20251113_120000-other_localhost-database.sql.gz"
    with pytest.raises(_SentError):
        send(backup_file=filename)

    names = _names(send.sent[0])
    assert names[0] == filename
    assert "20251113_120000-other_localhost-private-files.tar" in names
    assert send.menu_calls == []


def test_backup_file_accepts_a_full_container_path(send):
    path = f"/bench/sites/{SITE}/private/backups/{OLD}-development_localhost-database.sql.gz"
    with pytest.raises(_SentError):
        send(backup_file=path)

    assert send.sent == [[path]]


def test_unmatched_backup_file_refuses_and_sends_nothing(send):
    with pytest.raises(typer.Exit) as excinfo:
        send(backup_file="20990101_000000-nope-database.sql.gz")

    assert excinfo.value.exit_code == 1
    assert send.sent == []


def test_no_selector_without_a_tty_refuses_before_scanning(send, monkeypatch):
    monkeypatch.setattr(
        restore_mod, "_get_frappe_container", lambda p: pytest.fail("must refuse first")
    )
    with pytest.raises(typer.Exit) as excinfo:
        send()

    assert excinfo.value.exit_code == 1
    assert send.sent == [] and send.menu_calls == []


def test_no_selector_on_a_tty_shows_the_menu(send, monkeypatch):
    monkeypatch.setattr(restore_mod.sys.stdin, "isatty", lambda: True)

    send()  # the stubbed menu cancels, which returns without sending

    assert len(send.menu_calls) == 1
    assert send.sent == []


class TestCommandWiring:
    """The ``restore`` command forwards the selectors to the send path and still
    refuses them with ``--receive``, where the ticket names the backup."""

    def _call(self, monkeypatch, **overrides):
        monkeypatch.setattr(restore_mod, "ensure_sendme_installed", lambda **k: True)
        monkeypatch.setattr(restore_mod, "ensure_containers_running", lambda *a, **k: None)
        monkeypatch.setattr(
            restore_mod, "resolve_bench_path_with_fallback", lambda *a, **k: "/bench"
        )
        params = dict(
            project_name="proj",
            site=SITE,
            latest=False,
            backup_file=None,
            bench=None,
            bench_path=None,
            mariadb_root_username=None,
            mariadb_root_password=None,
            admin_password=None,
            send=False,
            receive=False,
            ticket=None,
            no_recache=False,
            yes=False,
            no_migrate=False,
            verbose=False,
        )
        params.update(overrides)
        # __wrapped__ skips @handle_docker_errors' live Docker check (none in CI).
        restore_mod.restore.__wrapped__(**params)

    def test_send_forwards_the_selectors(self, monkeypatch):
        seen: dict = {}
        monkeypatch.setattr(restore_mod, "_run_send", lambda project, **k: seen.update(k))

        self._call(monkeypatch, send=True, backup_file="x-database.sql.gz")

        assert seen["backup_file"] == "x-database.sql.gz" and seen["latest"] is False

    def test_receive_still_refuses_a_selector(self, monkeypatch):
        monkeypatch.setattr(restore_mod, "_run_receive", lambda *a, **k: pytest.fail("ran"))
        with pytest.raises(typer.Exit) as excinfo:
            self._call(monkeypatch, receive=True, latest=True)
        assert excinfo.value.exit_code == 1
