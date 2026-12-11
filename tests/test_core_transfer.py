"""Phase 2 of the backups spec: clone and move (single and batch) compose capture,
new-site, restore and the rm-site gate; the sendme leg bundles sets into one ticket and
files what it receives. Everything below the composition is stubbed; the sendme binary
is a script so the pty path and the ticket parse run for real."""

from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import stat
import types
from pathlib import Path

import pytest

from caffeinated_whale_cli.core import backup_store as store
from caffeinated_whale_cli.core import transfer
from caffeinated_whale_cli.core.envelope import Result, Status
from caffeinated_whale_cli.core.errors import CwcliError


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "cwcli_home", lambda: tmp_path)
    monkeypatch.setattr(store, "PROJECTS_DIR", tmp_path / "projects")
    return tmp_path


def _set(home, project, site, sid="20260101_000000-b0", verified=True):
    d = home / "backups" / project / site / sid
    d.mkdir(parents=True)
    (d / f"{sid}-database.sql.gz").write_bytes(b"x")
    man = {
        "id": sid,
        "project": project,
        "site": site,
        "bench_index": 0,
        "created_at": "2026-01-01T00:00:00Z",
        "reason": "manual",
        "note": None,
        "with_files": False,
        "verified": verified,
        "size": 1,
        "frappe_version": "16.1.0",
        "apps": ["frappe", "erpnext"],
        "path": str(d),
        "parts": [
            {"kind": "database", "filename": f"{sid}-database.sql.gz", "size": 1, "sha256": "0"}
        ],
        "checks": [],
    }
    (d / "set.json").write_text(json.dumps(man))
    return store.find_set(f"{project}/{site}/{sid}")


def _restored():
    return store.RestoreFromSetReport(
        set_key="k",
        project="q",
        bench_path="/b",
        site="s",
        restored=True,
        migrate_ran=True,
        migrate_ok=True,
        config_merged=True,
        config_backup_path=None,
        post_checks=[],
        report={},
    )


class Calls:
    def __init__(self):
        self.log = []


@pytest.fixture
def composed(monkeypatch, home):
    calls = Calls()

    def capture(project, *, site, bench, with_files, reason, note, on_event):
        calls.log.append(("capture", site, reason))
        return Result(
            status=Status.OK,
            data=_set(home, project, site, sid=f"20260101_0000{len(calls.log):02d}-b0"),
        )

    def new_site(project, *, site, admin_password, bench, apps, db_root_password, reload, on_event):
        calls.log.append(("new_site", project, site, tuple(apps), reload))
        return Result(status=Status.OK, data=object())

    def restore_set(
        key, *, project, site, bench, mariadb_root_password, consent, config_mode, on_event
    ):
        calls.log.append(("restore", key, project, site, config_mode))

        return Result(status=Status.OK, data=_restored())

    def drop_site(project, site, *, bench, consent, db_root_password, on_event):
        calls.log.append(("drop", project, site, consent))
        return Result(status=Status.OK, data=object())

    monkeypatch.setattr(transfer.backup_store, "capture", capture)
    monkeypatch.setattr(transfer.core_new_site, "new_site", new_site)
    monkeypatch.setattr(transfer.backup_store, "restore_set", restore_set)
    monkeypatch.setattr(transfer.core_rm_site, "drop_site", drop_site)
    monkeypatch.setattr(transfer, "_site_exists", lambda p, b, s: s == "exists.localhost")
    return calls


def test_a_clone_captures_creates_and_restores_and_keeps_the_source(composed):
    events = []
    r = transfer.transfer_sites(
        "p",
        [("a.localhost", "b.localhost")],
        mode="clone",
        admin_password="x",
        mariadb_root_password="root",
        on_event=events.append,
    )
    assert r.data.ok and r.data.items[0].created and r.data.items[0].restored
    assert [c[0] for c in composed.log] == ["capture", "new_site", "restore"]
    assert composed.log[1][3] == ("erpnext",)  # the set's apps minus frappe
    # The restore that follows restarts the bench, so the site creation does not too.
    assert composed.log[1][4] is False
    assert not any(c[0] == "drop" for c in composed.log)
    progress = [e for e in events if isinstance(e, transfer.TransferProgress)]
    assert (progress[0].done, progress[0].total, progress[-1].done) == (0, 1, 1)


def test_a_move_needs_consent_and_drops_the_source_only_after_the_copy_answers(composed):
    with pytest.raises(CwcliError) as e:
        transfer.transfer_sites(
            "p",
            [("a.localhost", "a.localhost")],
            mode="move",
            target_project="q",
            admin_password="x",
            mariadb_root_password="root",
        )
    assert e.value.code == "transfer.consent"
    r = transfer.transfer_sites(
        "p",
        [("a.localhost", "a.localhost")],
        mode="move",
        target_project="q",
        admin_password="x",
        mariadb_root_password="root",
        consent=True,
    )
    assert r.data.ok and r.data.items[0].dropped
    assert [c[0] for c in composed.log] == ["capture", "new_site", "restore", "drop"]
    assert composed.log[-1] == ("drop", "p", "a.localhost", True)


def test_a_batch_stops_at_the_first_failure_and_touches_nothing_after_it(composed, monkeypatch):
    def failing_restore(key, **kw):
        if "second" in kw["site"]:
            raise CwcliError(transfer.ErrorKind.PRECONDITION, "x", "db said no")

        return Result(status=Status.OK, data=_restored())

    monkeypatch.setattr(transfer.backup_store, "restore_set", failing_restore)
    r = transfer.transfer_sites(
        "p",
        [("one", "one.localhost"), ("two", "second.localhost"), ("three", "third.localhost")],
        mode="move",
        target_project="q",
        admin_password="x",
        mariadb_root_password="root",
        consent=True,
    )
    items = r.data.items
    assert r.status is Status.WARNING and not r.data.ok
    assert [i.ok for i in items] == [True, False]  # the third was never started
    assert items[1].error == "db said no" and not items[1].dropped
    assert not any(c[0] == "capture" and c[1] == "three" for c in composed.log)


def test_an_existing_target_site_needs_consent_before_anything_runs(composed):
    r = transfer.transfer_sites(
        "p", [("a.localhost", "exists.localhost")], admin_password="x", mariadb_root_password="root"
    )
    assert r.status is Status.NEEDS_CHOICE and r.data is None
    assert r.choice.kind == "confirm_overwrite" and r.choice.param == "consent"
    assert "exists.localhost" in r.choice.prompt
    assert composed.log == []


def test_an_existing_target_is_backed_up_before_overwrite_then_restored_into(composed):
    r = transfer.transfer_sites(
        "p",
        [("a.localhost", "exists.localhost")],
        admin_password="x",
        mariadb_root_password="root",
        consent=True,
    )
    assert r.data.ok and not r.data.items[0].created and r.data.items[0].safety_set_key
    assert [c[:3] for c in composed.log[:2]] == [
        ("capture", "a.localhost", "clone"),
        ("capture", "exists.localhost", "before-overwrite"),
    ]
    assert [c[0] for c in composed.log] == ["capture", "capture", "restore"]
    assert "before-overwrite" in store.REASONS


def test_a_safety_backup_that_does_not_verify_leaves_the_target_untouched(
    composed, monkeypatch, home
):
    def capture(project, *, site, bench, with_files, reason, note, on_event):
        composed.log.append(("capture", site, reason))
        return Result(
            status=Status.OK,
            data=_set(
                home,
                project,
                site,
                sid=f"20260101_0000{len(composed.log):02d}-b0",
                verified=reason != "before-overwrite",
            ),
        )

    monkeypatch.setattr(transfer.backup_store, "capture", capture)
    r = transfer.transfer_sites(
        "p",
        [("a.localhost", "exists.localhost")],
        mode="move",
        admin_password="x",
        mariadb_root_password="root",
        consent=True,
    )
    item = r.data.items[0]
    assert not r.data.ok and not item.restored and not item.dropped
    assert "exists.localhost is left untouched" in item.error
    assert not any(c[0] in ("restore", "drop") for c in composed.log)


def test_a_new_target_site_needs_no_consent_and_no_safety_backup(composed):
    r = transfer.transfer_sites(
        "p", [("a.localhost", "fresh.localhost")], admin_password="x", mariadb_root_password="root"
    )
    assert r.data.ok and r.data.items[0].safety_set_key is None
    assert [c[0] for c in composed.log] == ["capture", "new_site", "restore"]


def test_the_transfer_reasons_are_store_reasons():
    assert {"clone", "move", "received"} <= set(store.REASONS)


def test_a_move_whose_copy_fails_its_post_checks_keeps_the_source(composed, monkeypatch):
    def failing_checks(key, **kw):
        composed.log.append(("restore", key))
        rep = _restored()
        return Result(
            status=Status.WARNING,
            data=store.RestoreFromSetReport(
                **{
                    **{f: getattr(rep, f) for f in rep.__dataclass_fields__},
                    "post_checks": [store.BackupCheck("login", False, "no answer")],
                }
            ),
        )

    monkeypatch.setattr(transfer.backup_store, "restore_set", failing_checks)
    r = transfer.transfer_sites(
        "p",
        [("a.localhost", "b.localhost")],
        mode="move",
        admin_password="x",
        mariadb_root_password="root",
        consent=True,
    )
    assert not r.data.ok and not r.data.items[0].dropped
    assert not any(c[0] == "drop" for c in composed.log)


def test_the_same_bench_named_two_ways_is_still_refused_as_onto_itself(composed, monkeypatch):
    from caffeinated_whale_cli.core import resolvers

    monkeypatch.setattr(
        resolvers, "cached_benches", lambda p: [{"index": 0, "path": "/workspace/frappe-bench"}]
    )
    with pytest.raises(CwcliError) as e:
        transfer.transfer_sites(
            "p",
            [("a.localhost", "a.localhost")],
            mode="move",
            target_bench="0",
            admin_password="x",
            mariadb_root_password="root",
            consent=True,
        )
    assert e.value.code == "transfer.same_site" and composed.log == []


def test_cloning_a_site_onto_itself_is_refused_before_anything_runs(composed):
    with pytest.raises(CwcliError) as e:
        transfer.transfer_sites(
            "p", [("a.localhost", "a.localhost")], admin_password="x", mariadb_root_password="root"
        )
    assert e.value.code == "transfer.same_site" and composed.log == []


def _fake_sendme(tmp_path, bundle: Path | None = None) -> Path:
    script = tmp_path / "sendme"
    script.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = send ]; then\n'
        "  echo \"imported $2\"; echo 'to get this data, use'; echo 'sendme receive blobacqaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'; sleep 30\n"
        f"else\n  cp -r '{bundle}'/. .\nfi\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script


def test_send_bundles_the_sets_prints_one_ticket_and_cleans_its_outbox(home, monkeypatch, tmp_path):
    a = _set(home, "p", "a.localhost")
    b = _set(home, "p", "b.localhost")
    monkeypatch.setattr(
        transfer, "_sendme", lambda _emit: contextlib.nullcontext(str(_fake_sendme(tmp_path)))
    )
    events = []
    seen = {"stop": False}

    def on_event(e):
        events.append(e)
        if isinstance(e, transfer.Ticket):
            seen["stop"] = True

    r = transfer.send_sets([a.key, b.key], on_event=on_event, stop=lambda: seen["stop"])
    assert r.data["ticket"].startswith("blobacqaaaa") and r.data["sets"] == [a.key, b.key]
    assert not (home / "backups" / ".outbox").exists()  # bundle removed, outbox dir pruned
    assert (home / "backups" / "p" / "a.localhost").is_dir()  # the store itself untouched


def test_send_refuses_an_unverified_set(home, monkeypatch, tmp_path):
    bad = _set(home, "p", "a.localhost", verified=False)
    monkeypatch.setattr(
        transfer, "_sendme", lambda _emit: contextlib.nullcontext(str(_fake_sendme(tmp_path)))
    )
    with pytest.raises(CwcliError) as e:
        transfer.send_sets([bad.key])
    assert e.value.code == "transfer.set_unverified"


def test_receive_runs_sendme_piped_where_the_os_has_no_pty(home, monkeypatch, tmp_path):
    """Windows has no ``os.openpty``: receive runs sendme as it always did there, piped,
    and still files the download or reports sendme's own failure."""
    monkeypatch.delattr(transfer.os, "openpty")
    other = tmp_path / "other-machine"
    monkeypatch.setattr(store, "cwcli_home", lambda: other)
    _set(other, "my-instance", "shop.localhost")
    monkeypatch.setattr(store, "cwcli_home", lambda: home)
    script = tmp_path / "sendme"
    script.write_text(
        "#!/bin/sh\n"
        "[ -t 2 ] && { echo 'ran on a terminal' >&2; exit 4; }\n"
        "[ -f fail ] || [ -f ../fail ] && { echo 'boom' >&2; exit 1; }\n"
        f"cp -r '{other / 'backups'}'/. .\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setattr(transfer, "_sendme", lambda _emit: contextlib.nullcontext(str(script)))
    monkeypatch.setattr(store, "_bench_index", lambda p, bp: 0)
    events = []
    r = transfer.receive_sets("blob" + "a" * 60, on_event=events.append)
    assert len(r.data["sets"]) == 1 and r.data["sets"][0].startswith("my-instance/shop.localhost/")
    assert not any(isinstance(e, transfer.TransferBytes) for e in events)
    (home / "backups" / ".inbox" / "fail").write_text("")
    with pytest.raises(CwcliError) as e:
        transfer.receive_sets("blob" + "a" * 60)
    assert e.value.code == "transfer.receive_failed" and "boom" in e.value.detail["output"]


def test_receive_files_every_set_in_the_download_into_the_store(home, monkeypatch, tmp_path):
    # the bundle as the sender's outbox laid it out: <project>/<site>/<id>/{set.json, parts}
    other = tmp_path / "other-machine"
    monkeypatch.setattr(store, "cwcli_home", lambda: other)
    a = _set(other, "my-instance", "shop.localhost")
    monkeypatch.setattr(store, "cwcli_home", lambda: home)
    bundle = other / "backups"
    monkeypatch.setattr(
        transfer,
        "_sendme",
        lambda _emit: contextlib.nullcontext(str(_fake_sendme(tmp_path, bundle))),
    )
    monkeypatch.setattr(store, "_bench_index", lambda p, bp: 0)
    events = []
    r = transfer.receive_sets("blob" + "a" * 60, on_event=events.append)
    assert len(r.data["sets"]) == 1 and r.data["sets"][0].startswith("my-instance/shop.localhost/")
    got = store.find_set(r.data["sets"][0])
    assert (
        got is not None
        and got.reason == "received"
        and got.note == "from my-instance:shop.localhost"
    )
    assert (
        not (home / "backups" / ".inbox" / os.listdir(home / "backups" / ".inbox")[0]).exists()
        if os.listdir(home / "backups" / ".inbox")
        else True
    )
    assert isinstance(events[-1], transfer.Received)
    # a single set can be filed under the receiving machine's own project/site
    r2 = transfer.receive_sets(
        "blob" + "a" * 60, project="local", site="shop.local", on_event=events.append
    )
    assert r2.data["sets"][0].startswith("local/shop.local/")
    assert a.key  # the sender's store was read, never written


def test_export_and_import_round_trip_a_set_as_a_tar(home, monkeypatch, tmp_path):
    a = _set(home, "p", "a.localhost")
    out = transfer.export_tar(a.key, tmp_path / "dl")
    assert out.name == "p__a.localhost__20260101_000000-b0.tar"
    # import into another store, filed as the sender filed it, and under a chosen site
    other = tmp_path / "other"
    monkeypatch.setattr(store, "cwcli_home", lambda: other)
    monkeypatch.setattr(store, "_bench_index", lambda p, bp: 0)
    r = transfer.import_tar(out)
    assert r.data["sets"][0].startswith("p/a.localhost/")
    r2 = transfer.import_tar(out, project="q", site="b.localhost")
    assert r2.data["sets"][0].startswith("q/b.localhost/")
    assert not any((other / "backups" / ".inbox").iterdir())


def test_import_refuses_a_tar_that_escapes_its_directory(home, tmp_path):
    import tarfile

    bad = tmp_path / "bad.tar"
    with tarfile.open(bad, "w") as tar:
        info = tarfile.TarInfo("../../escape.json")
        info.size = 2
        import io

        tar.addfile(info, io.BytesIO(b"{}"))
    with pytest.raises(CwcliError) as e:
        transfer.import_tar(bad)
    assert e.value.code == "transfer.tar_unsafe"


@pytest.fixture
def kept(tmp_path, monkeypatch):
    from caffeinated_whale_cli.core import site_secrets

    monkeypatch.setenv("CWCLI_HOME", str(tmp_path / "home"))
    return site_secrets


@pytest.fixture
def restorable(home, monkeypatch):
    """``restore_set`` for real over a stubbed restore core: the target resolves to
    ``/w/target-bench``."""
    from caffeinated_whale_cli.core import restore as core_restore

    def plan(project, *, site, bench, bench_path, downloaded_files, on_event):
        return Result(
            status=Status.OK,
            data=types.SimpleNamespace(
                project_name=project, bench_path="/w/target-bench", site=site
            ),
        )

    monkeypatch.setattr(core_restore, "receive_plan", plan)
    monkeypatch.setattr(core_restore, "snapshot_site_config", lambda *a, **k: None)
    monkeypatch.setattr(
        core_restore, "restore_apply", lambda *a, **k: Result(status=Status.OK, data=_restored())
    )
    monkeypatch.setattr(core_restore, "merge_site_config", lambda *a, **k: True)
    monkeypatch.setattr(core_restore, "run_migrate_and_restart", lambda *a, **k: True)
    monkeypatch.setattr(core_restore, "post_checks", lambda *a, **k: [])
    return home


def _source_set(home, monkeypatch):
    bset = _set(home, "p", "a.localhost")
    monkeypatch.setattr(
        store, "find_set", lambda key: dataclasses.replace(bset, bench_path="/w/src")
    )
    return bset


def test_restoring_another_sites_set_carries_its_kept_password(restorable, kept, monkeypatch):
    bset = _source_set(restorable, monkeypatch)
    kept.remember("p", "/w/src", "a.localhost", kept.seal("p", "/w/src", "a.localhost", "gen-pw"))

    r = store.restore_set(
        bset.key, project="q", site="b.localhost", mariadb_root_password="root", consent=True
    )

    assert r.data.restored and r.warnings == []
    assert kept.reveal("q", "/w/target-bench", "b.localhost") == "gen-pw"


def test_restoring_over_a_site_forgets_a_kept_password_the_set_does_not_carry(
    restorable, kept, monkeypatch
):
    bset = _source_set(restorable, monkeypatch)
    target = ("q", "/w/target-bench", "b.localhost")
    kept.remember(*target, kept.seal(*target, "old-pw"))

    store.restore_set(
        bset.key, project="q", site="b.localhost", mariadb_root_password="root", consent=True
    )

    assert kept.reveal(*target) is None


def test_a_password_store_that_cannot_be_read_is_a_warning_not_a_failed_restore(
    restorable, kept, monkeypatch
):
    bset = _source_set(restorable, monkeypatch)
    kept.store_path().parent.mkdir(parents=True)
    kept.store_path().write_text("{not json")

    r = store.restore_set(
        bset.key, project="q", site="b.localhost", mariadb_root_password="root", consent=True
    )

    assert r.data.restored and [w.code for w in r.warnings] == ["site_secrets.not_carried"]


def test_restoring_another_sites_legacy_set_forgets_the_targets_kept_password(
    restorable, kept, monkeypatch
):
    bset = _set(restorable, "p", "a.localhost")
    monkeypatch.setattr(store, "find_set", lambda key: bset)
    target = ("q", "/w/target-bench", "b.localhost")
    kept.remember(*target, kept.seal(*target, "old-pw"))

    store.restore_set(
        bset.key, project="q", site="b.localhost", mariadb_root_password="root", consent=True
    )

    assert bset.bench_path == "" and kept.reveal(*target) is None
