"""``core.inspect``: the tier machine's contract, pinned AT THE CORE.

The command-surface behavior is pinned by ``test_inspect_characterization.py``
(byte-identical ``--json``/cache shapes) and ``test_inspect_partial_refresh.py``
(the T2 pass); this file pins the core function's own envelope contract - the
forks the CLI pre-resolves away, the write discipline per tier, the two disclosed
hardenings, silence, and DTO serializability.
"""

from __future__ import annotations

import json
import shlex
from dataclasses import asdict
from enum import Enum

import pytest
from docker.errors import APIError

from caffeinated_whale_cli.core import docker as core_docker
from caffeinated_whale_cli.core import inspect as core_inspect
from caffeinated_whale_cli.core.envelope import Status
from caffeinated_whale_cli.core.errors import CwcliError, ErrorKind
from tests.batched_probes import emulate_batched

BENCH = "/workspace/development/frappe-bench"


class FakeFrappeContainer:
    """Answers the exact probes the tier machine issues, recording every call.

    Modeled on ``test_inspect_partial_refresh.FakeFrappeContainer``; adds the
    marker/currentsite probes and a ``status``/``reload``/``start`` surface so the
    core's run-state resolution works against it.
    """

    def __init__(self, apps, sites, bench_path=BENCH, status="running"):
        self.bench_path = bench_path
        self.apps = list(apps)
        self.sites = dict(sites)
        self.status = status
        self.labels = {"com.docker.compose.service": "frappe"}
        self.name = "proj-frappe-1"
        self.calls: list = []
        self.start_calls = 0

    def reload(self):
        pass

    def start(self):
        self.start_calls += 1
        self.status = "running"

    def exec_run(self, cmd, workdir=None):
        batched = emulate_batched(self, cmd)
        if batched is not None:
            return batched
        self.calls.append(cmd)
        b = self.bench_path

        if isinstance(cmd, (list, tuple)):  # marker reads are list-form
            return (1, b"")
        if cmd.startswith("sh -c '") and "echo SITE" in cmd and "site_config.json" in cmd:
            entry = shlex.split(cmd)[-1].rsplit("/", 1)[-1]
            return (0, b"SITE\n") if entry in self.sites else (0, b"NOTASITE\n")
        if "test -d" in cmd:
            return (0, b"")
        if cmd.startswith("find "):
            root = cmd.split()[1].rstrip("/")
            if self.bench_path.startswith(root + "/"):
                return (0, f"{b}/apps".encode())
            return (0, b"")
        if cmd == f"ls -1 {b}/apps":
            return (0, "\n".join(self.apps).encode())
        if cmd == f"ls -1 {b}/sites":
            listing = ["apps.txt", "common_site_config.json", *self.sites.keys()]
            return (0, "\n".join(listing).encode())
        if cmd == f"cat {b}/sites/common_site_config.json":
            return (0, json.dumps({"default_site": next(iter(self.sites), "")}).encode())
        if cmd.startswith(f"cat {b}/sites/") and cmd.endswith("/site_config.json"):
            return (0, json.dumps({"db_name": "testdb"}).encode())
        if cmd.startswith("bench --site ") and "list-apps" in cmd:
            site = cmd.split()[2]
            return (0, "\n".join(self.sites.get(site, [])).encode())
        return (1, b"")

    def ran_find(self) -> bool:
        return any(isinstance(c, str) and c.startswith("find ") for c in self.calls)


@pytest.fixture()
def wired(monkeypatch):
    """In-memory cache + the core docker boundary patched; returns (store, writes, install)."""
    store: dict[str, dict] = {}
    writes: list = []

    def fake_get(name):
        return store.get(name)

    def fake_cache(name, benches):
        writes.append([dict(b) for b in benches])
        store[name] = {"project_name": name, "bench_instances": benches, "last_updated": "now"}

    monkeypatch.setattr(core_inspect.db_utils, "get_cached_project_data", fake_get)
    monkeypatch.setattr(core_inspect.db_utils, "cache_project_data", fake_cache)
    monkeypatch.setattr(core_inspect.config_utils, "load_config", lambda: {})

    def install(container):
        monkeypatch.setattr(core_docker, "get_project_containers", lambda name: [container])

    return store, writes, install


def _seed(store, available_apps=("frappe",), installed=("frappe 15.0.0 version-15",)):
    store["proj"] = {
        "project_name": "proj",
        "bench_instances": [
            {
                "path": BENCH,
                "sites": [{"name": "dev.local", "installed_apps": list(installed)}],
                "available_apps": list(available_apps),
            }
        ],
        "last_updated": "earlier",
    }


def _seed_multi(store):
    # Durable identities are SPARSE (a removed bench's index is a tombstone, never
    # reused), so index 2 here at list position 1 pins that narrowing resolves by
    # the durable ``index`` field, never by position in the (already narrowed) list.
    store["proj"] = {
        "project_name": "proj",
        "bench_instances": [
            {
                "index": 0,
                "path": "/workspace/development/bench-a",
                "label": "primary",
                "sites": [{"name": "a.local", "installed_apps": ["frappe 15.0.0 version-15"]}],
                "available_apps": ["frappe"],
            },
            {
                "index": 2,
                "path": "/workspace/development/bench-b",
                "label": None,
                "sites": [],
                "available_apps": ["frappe"],
            },
        ],
        "last_updated": "earlier",
    }


def _matching_container():
    return FakeFrappeContainer(apps=["frappe"], sites={"dev.local": ["frappe 15.0.0 version-15"]})


def _drifted_container():
    return FakeFrappeContainer(
        apps=["frappe", "newapp"],
        sites={"dev.local": ["frappe 15.0.0 version-15", "newapp 1.0.0 develop"]},
    )


# ------------------------------------------------------------------------- the tiers


class TestTier1CacheOnly:
    def test_serves_cache_verbatim_with_zero_container_calls(self, wired):
        store, writes, install = wired
        _seed(store)
        container = _drifted_container()  # disk differs; cache_only must not look
        install(container)

        result = core_inspect.inspect_raw("proj", refresh="cache_only")

        assert result.status is Status.OK
        assert result.data.served_from == "cache"
        assert result.data.degraded is False
        assert result.data.benches == store["proj"]["bench_instances"]
        assert container.calls == []
        assert writes == []

    def test_cache_only_with_no_cache_escalates_to_a_full_inspect(self, wired):
        store, writes, install = wired
        container = _matching_container()
        install(container)

        result = core_inspect.inspect_raw("proj", refresh="cache_only")

        assert result.data.served_from == "full"
        assert container.ran_find()
        assert len(writes) == 1

    def test_unknown_refresh_mode_is_a_usage_error(self, wired):
        with pytest.raises(CwcliError) as excinfo:
            core_inspect.inspect_raw("proj", refresh="fresh-please")
        assert excinfo.value.kind is ErrorKind.USAGE


class TestTier2:
    def test_no_drift_serves_cache_unchanged_and_never_writes(self, wired):
        store, writes, install = wired
        _seed(store)
        container = _matching_container()
        install(container)

        result = core_inspect.inspect_raw("proj")

        assert result.status is Status.OK
        assert result.data.served_from == "partial"
        assert result.data.benches == store["proj"]["bench_instances"]
        assert not container.ran_find()
        assert writes == []

    def test_drift_escalates_to_a_full_inspect_and_only_t3_writes(self, wired):
        store, writes, install = wired
        _seed(store)
        container = _drifted_container()
        install(container)

        result = core_inspect.inspect_raw("proj")

        assert result.data.served_from == "full"
        assert container.ran_find()
        assert len(writes) == 1  # exactly the T3 write; the T2 pass wrote nothing
        assert "newapp" in result.data.benches[0]["available_apps"]

    def test_stopped_project_serves_cache_and_starts_nothing_even_with_auto_start(self, wired):
        store, writes, install = wired
        _seed(store)
        container = FakeFrappeContainer(apps=[], sites={}, status="exited")
        install(container)

        result = core_inspect.inspect_raw("proj", auto_start=True)

        assert result.status is Status.OK
        assert result.data.served_from == "cache"
        assert result.data.benches == store["proj"]["bench_instances"]
        assert container.start_calls == 0
        assert container.calls == []  # not one exec against the stopped project
        assert writes == []

    def test_a_failing_partial_pass_degrades_to_the_cache_without_writing(self, wired):
        store, writes, install = wired
        _seed(store)

        class ExplodingContainer(FakeFrappeContainer):
            def exec_run(self, cmd, workdir=None):
                raise RuntimeError("mid-probe explosion")

        install(ExplodingContainer(apps=[], sites={}))

        result = core_inspect.inspect_raw("proj")

        assert result.status is Status.OK
        assert result.data.served_from == "cache"
        assert result.data.benches == store["proj"]["bench_instances"]
        assert writes == []

    def test_a_missing_project_is_a_hard_error_even_on_a_cache_hit(self, wired, monkeypatch):
        # Pre-migration behavior: the T2 run-state prologue exited on a project
        # whose containers are GONE (not merely stopped); the core preserves that
        # as a typed NOT_FOUND rather than serving the stale cache.
        store, _writes, _install = wired
        _seed(store)
        monkeypatch.setattr(core_docker, "get_project_containers", lambda name: [])

        with pytest.raises(CwcliError) as excinfo:
            core_inspect.inspect_raw("proj")
        assert excinfo.value.kind is ErrorKind.NOT_FOUND


class TestTier3Forks:
    def test_stopped_project_returns_confirm_start_at_call_time(self, wired):
        _store, writes, install = wired  # no cache -> T3 direct
        install(FakeFrappeContainer(apps=[], sites={}, status="exited"))

        result = core_inspect.inspect_raw("proj")

        assert result.status is Status.NEEDS_CHOICE
        assert result.choice is not None
        assert result.choice.kind == "confirm_start"
        assert writes == []

    def test_offer_choice_false_raises_not_running(self, wired):
        _store, writes, install = wired
        install(FakeFrappeContainer(apps=[], sites={}, status="exited"))

        with pytest.raises(CwcliError) as excinfo:
            core_inspect.inspect_raw("proj", offer_choice=False)
        assert excinfo.value.kind is ErrorKind.NOT_RUNNING
        assert writes == []

    def test_auto_start_suppresses_the_choice_and_proceeds(self, wired):
        # resolve_container_state(auto_start=True) reports start_requested; the
        # actual UI-coupled start is the CALLER's job (cf. core.update). The core
        # proceeds rather than returning a fork.
        _store, writes, install = wired
        container = FakeFrappeContainer(
            apps=["frappe"],
            sites={"dev.local": ["frappe 15.0.0 version-15"]},
            status="exited",
        )
        install(container)

        result = core_inspect.inspect_raw("proj", auto_start=True)

        assert result.status is Status.OK
        assert result.data.served_from == "full"
        assert len(writes) == 1

    def test_full_refresh_on_no_benches_fails_hard(self, wired):
        store, writes, install = wired
        _seed(store)
        # The bench lives outside every search root, so discovery finds nothing.
        container = FakeFrappeContainer(apps=[], sites={}, bench_path="/opt/benches/custom")
        install(container)

        with pytest.raises(CwcliError) as excinfo:
            core_inspect.inspect_raw("proj", refresh="full")
        assert excinfo.value.kind is ErrorKind.NOT_FOUND
        assert "No Bench Instances found" in excinfo.value.message
        assert writes == []

    def test_drift_escalation_that_rediscovers_nothing_degrades_without_persisting(self, wired):
        store, writes, install = wired
        custom_bench = "/opt/benches/custom-bench"
        store["proj"] = {
            "project_name": "proj",
            "bench_instances": [
                {
                    "path": custom_bench,
                    "sites": [
                        {"name": "dev.local", "installed_apps": ["frappe 15.0.0 version-15"]}
                    ],
                    "available_apps": ["frappe"],
                }
            ],
            "last_updated": "earlier",
        }
        # Drift trips (new app), but the bench is outside every search root.
        container = FakeFrappeContainer(
            apps=["frappe", "newapp"],
            sites={"dev.local": ["frappe 15.0.0 version-15"]},
            bench_path=custom_bench,
        )
        install(container)

        result = core_inspect.inspect_raw("proj")

        assert result.status is Status.WARNING
        assert result.data.degraded is True
        assert result.data.served_from == "cache"
        assert result.data.benches == store["proj"]["bench_instances"]
        assert writes == []
        assert any(w.code == "inspect.degraded" for w in result.warnings)


# -------------------------------------------------------------- disclosed hardenings


class TestHardenings:
    def test_a_non_utf8_probe_byte_no_longer_kills_the_inspect(self, wired):
        _store, writes, install = wired

        class MojibakeContainer(FakeFrappeContainer):
            def exec_run(self, cmd, workdir=None):
                if isinstance(cmd, str) and cmd == f"ls -1 {self.bench_path}/apps":
                    self.calls.append(cmd)
                    return (0, b"frappe\n\xff\xfe-app")  # invalid UTF-8 mid-listing
                return super().exec_run(cmd, workdir=workdir)

        install(MojibakeContainer(apps=["frappe"], sites={"dev.local": ["frappe 15"]}))

        result = core_inspect.inspect_raw("proj")  # no cache -> full inspect

        assert result.status is Status.OK  # completed, where it used to crash
        assert len(writes) == 1

    def test_a_dropped_daemon_connection_mid_fanout_is_typed_and_writes_nothing(self, wired):
        _store, writes, install = wired

        class DroppingContainer(FakeFrappeContainer):
            def exec_run(self, cmd, workdir=None):
                if isinstance(cmd, str) and cmd.startswith("find "):
                    raise APIError("connection aborted mid-fan-out")
                return super().exec_run(cmd, workdir=workdir)

        install(DroppingContainer(apps=[], sites={}))

        with pytest.raises(CwcliError) as excinfo:
            core_inspect.inspect_raw("proj")
        assert excinfo.value.kind is ErrorKind.DOCKER
        assert writes == []  # crash-without-corruption, now typed

    def test_an_uncached_bench_whose_read_left_no_record_is_named_and_not_cached(self, wired):
        _store, writes, install = wired

        class DyingReadContainer(FakeFrappeContainer):
            def exec_run(self, cmd, workdir=None):
                if isinstance(cmd, list) and cmd[2] == core_inspect.bench_read._READ_SH:
                    failed = core_inspect.bench_read.FAILED
                    return (0, f"\n{failed}139\t{self.bench_path}\n".encode())
                return super().exec_run(cmd, workdir=workdir)

        install(DyingReadContainer(apps=["frappe"], sites={"a.localhost": ["frappe"]}))

        result = core_inspect.inspect_raw("proj", refresh="full")

        assert result.data.served_from == "full"
        assert [(w.code, w.text) for w in result.warnings] == [
            (
                "inspect.bench_unread",
                f"Could not read bench {BENCH} (its read process exited with code 139).",
            )
        ]
        assert writes == [[]]

    def test_an_unreadable_site_keeps_its_cached_apps_and_reports_them_unverified(self, wired):
        store, writes, install = wired
        _seed(store)
        store["proj"]["bench_instances"][0]["sites"].append(
            {"name": "ok.local", "installed_apps": ["frappe 15.0.0 version-15"]}
        )

        class BrokenSiteContainer(FakeFrappeContainer):
            def exec_run(self, cmd, workdir=None):
                if isinstance(cmd, str) and cmd.startswith("bench --site dev.local list-apps"):
                    return (1, b"")
                return super().exec_run(cmd, workdir=workdir)

        install(
            BrokenSiteContainer(apps=["frappe"], sites={"dev.local": [], "ok.local": ["frappe"]})
        )

        result = core_inspect.inspect("proj", refresh="full")

        sites = {s.name: s for s in result.data.benches[0].sites}
        assert sites["dev.local"].installed_apps == ["frappe 15.0.0 version-15"]
        assert sites["dev.local"].installed_apps_verified is False
        assert sites["ok.local"].installed_apps == ["frappe"]
        assert sites["ok.local"].installed_apps_verified is True
        cached = {s["name"]: s["installed_apps"] for s in writes[-1][0]["sites"]}
        assert cached["dev.local"] == ["frappe 15.0.0 version-15"]
        assert "inspect.site_unread" in [w.code for w in result.warnings]


class _DiscoveryContainer:
    """Answers only the per-root ``find`` + bench-shape probes discovery is emulated from.

    ``bench_dirs`` lists each real bench dir; every ``find``
    returns the ones nested under the queried root, so overlapping roots surface
    the same bench more than once (which the dedup must collapse).
    """

    def __init__(self, bench_dirs):
        self.bench_dirs = list(bench_dirs)
        self.finds: list[str] = []

    def reload(self):
        pass

    def exec_run(self, cmd, workdir=None):
        batched = emulate_batched(self, cmd)
        if batched is not None:
            return batched
        if cmd.startswith("find "):
            root = cmd.split()[1].rstrip("/")
            self.finds.append(root)
            # a root may be an ancestor of a bench OR the bench dir itself (init
            # registers the bench dir as its own custom search root).
            hits = [f"{b}/apps" for b in self.bench_dirs if b == root or b.startswith(root + "/")]
            return (0, "\n".join(hits).encode())
        if "test -d" in cmd:  # bench-shape check, via tests/batched_probes
            return (0, b"")
        return (1, b"")


class TestDiscoverySearchRoots:
    def test_bare_workspace_root_is_searched(self, monkeypatch):
        monkeypatch.setattr(core_inspect.config_utils, "load_config", lambda: {})
        container = _DiscoveryContainer([])

        core_inspect.discover_benches(container)

        # bare /workspace is added; the deeper roots stay because the devcontainer
        # bench (/workspace/development/frappe-bench) has its apps at depth 3 from
        # bare /workspace, out of maxdepth-2 reach.
        assert "/workspace" in container.finds
        assert "/workspace/development" in container.finds
        assert "/home/frappe/workspace/development" in container.finds

    def test_a_hand_made_bench_under_workspace_is_found(self, monkeypatch):
        monkeypatch.setattr(core_inspect.config_utils, "load_config", lambda: {})
        container = _DiscoveryContainer(["/workspace/hand-made-bench"])

        found = core_inspect.discover_benches(container)

        assert found == ["/workspace/hand-made-bench"]

    def test_a_path_known_via_custom_root_and_the_default_yields_one_row(self, monkeypatch):
        # A bench registered as a custom path that ALSO sits under the new default
        # /workspace root is discovered by both, but must appear exactly once so the
        # path-keyed numeric identity is never reminted.
        bench = "/workspace/shared-bench"
        monkeypatch.setattr(
            core_inspect.config_utils,
            "load_config",
            lambda: {"search_paths": {"custom_bench_paths": [bench]}},
        )
        container = _DiscoveryContainer([bench])

        found = core_inspect.discover_benches(container)

        assert found == [bench]  # deduped, and sorted order is the selector contract


# ------------------------------------------------------------------ boundary hygiene


def _assert_plain(value, path="$"):
    if isinstance(value, dict):
        for k, v in value.items():
            _assert_plain(v, f"{path}.{k}")
    elif isinstance(value, list):
        for idx, v in enumerate(value):
            _assert_plain(v, f"{path}[{idx}]")
    else:
        assert value is None or isinstance(
            value, (str, int, float, bool)
        ), f"non-plain value at {path}: {value!r}"
        assert not isinstance(value, Enum), f"enum leaked at {path}"


class TestBoundary:
    def test_the_core_prints_nothing_at_all(self, wired, capsys):
        store, _writes, install = wired
        _seed(store)
        install(_drifted_container())  # exercise T2 + escalation + T3 + the write

        core_inspect.inspect_raw("proj")
        core_inspect.inspect("proj")

        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err == ""

    def test_the_typed_report_is_plain_serializable_data(self, wired):
        store, _writes, install = wired
        store["proj"] = {
            "project_name": "proj",
            "bench_instances": [
                {
                    "path": BENCH,
                    "sites": [
                        {
                            "name": "dev.local",
                            "installed_apps": ["frappe 15.0.0 version-15"],
                            "site_config": {"db_name": "x"},
                        }
                    ],
                    "available_apps": ["frappe"],
                    "label": "primary",
                    "current_site": "dev.local",
                    "common_site_config": {"default_site": ""},
                }
            ],
            "last_updated": "earlier",
        }

        result = core_inspect.inspect("proj", refresh="cache_only")

        report = result.data
        assert report is not None
        _assert_plain(asdict(report))
        bench = report.benches[0]
        assert bench.index == 0
        assert bench.label == "primary"
        # default_site resolution: common_site_config.default_site is FALSY here,
        # so the currentsite.txt pointer is the fallback that resolves.
        assert bench.default_site == "dev.local"
        assert bench.sites[0].has_site_config is True
        # A cache_only read never observes the site's apps live, so the ref is
        # served REMEMBERED and the honest token says so.
        assert report.served_from == "cache"
        assert bench.sites[0].installed_apps_verified is False
        # The config CONTENT never crosses the typed boundary.
        assert "db_name" not in json.dumps(asdict(report))

    def test_verbose_trace_rides_the_event_channel_not_warnings(self, wired):
        _store, _writes, install = wired
        install(_matching_container())
        events: list = []

        result = core_inspect.inspect_raw("proj", on_event=events.append)  # cache miss -> T3

        assert result.warnings == []  # debug echoes never ride the envelope
        kinds = {type(e) for e in events}
        assert core_inspect.InspectCommand in kinds
        assert core_inspect.InspectTrace in kinds


class TestInstalledAppsVerifiedToken:
    """The fail-honest verified-or-remembered token on per-site installed_apps.

    A ``git checkout`` inside an app changes the ref carried in ``installed_apps``
    but touches neither the ``apps/`` listing nor the site set, so the cheap T1/T2
    tiers serve a stale ref while labeling the read ``cache``/``partial``. The
    token (and its warning) is how a caller tells a verified ref from a remembered
    one - the same fail-honest contract ``core.where`` carries. See the module.
    """

    def _warning_codes(self, result):
        return {w.code for w in result.warnings}

    def test_cache_only_serves_remembered_and_warns(self, wired):
        store, _writes, install = wired
        _seed(store)
        install(_drifted_container())  # cache_only must not look; token stays honest

        result = core_inspect.inspect("proj", refresh="cache_only")

        assert result.data.served_from == "cache"
        assert result.data.benches[0].sites[0].installed_apps_verified is False
        assert "inspect.apps_unverified" in self._warning_codes(result)

    def test_partial_no_drift_serves_remembered_and_warns(self, wired):
        # The exact defect shape: T2 confirms no drift and serves the cached ref,
        # which a checkout could have moved out from under it.
        store, _writes, install = wired
        _seed(store)
        install(_matching_container())

        result = core_inspect.inspect("proj")

        assert result.data.served_from == "partial"
        assert result.data.benches[0].sites[0].installed_apps_verified is False
        assert "inspect.apps_unverified" in self._warning_codes(result)

    def test_full_inspect_observes_the_ref_and_vouches(self, wired):
        store, _writes, install = wired
        _seed(store)
        install(_matching_container())

        result = core_inspect.inspect("proj", refresh="full")

        assert result.data.served_from == "full"
        assert result.data.benches[0].sites[0].installed_apps_verified is True
        assert "inspect.apps_unverified" not in self._warning_codes(result)

    def test_no_installed_apps_stays_quiet(self, wired):
        # Nothing remembered to be stale about -> no unverified nag.
        store, _writes, install = wired
        _seed(store, installed=())
        install(_matching_container())

        result = core_inspect.inspect("proj", refresh="cache_only")

        assert result.data.benches[0].sites[0].installed_apps_verified is False
        assert "inspect.apps_unverified" not in self._warning_codes(result)


class TestBenchSelector:
    """``--bench <index|label>`` narrows the OUTPUT of every tier to one bench,
    via the same ``bench_labels.resolve_bench`` selector every other bench-scoped
    verb uses. Exercised against the cache-served tiers (T1/T2), which is where
    every tier's final ``benches`` list funnels through the one narrowing choke
    point (``_select_bench``) shared with the T3 full-inspect path.
    """

    def test_no_selector_reports_every_bench_unchanged(self, wired):
        store, _writes, _install = wired
        _seed_multi(store)

        result = core_inspect.inspect_raw("proj", refresh="cache_only")

        assert len(result.data.benches) == 2

    def test_numeric_index_narrows_to_one_bench(self, wired):
        store, _writes, _install = wired
        _seed_multi(store)

        # index 2, NOT list position 1 - proves the match is by durable identity.
        result = core_inspect.inspect_raw("proj", refresh="cache_only", bench="2")

        assert len(result.data.benches) == 1
        assert result.data.benches[0]["path"] == "/workspace/development/bench-b"

    def test_label_narrows_to_one_bench(self, wired):
        store, _writes, _install = wired
        _seed_multi(store)

        result = core_inspect.inspect_raw("proj", refresh="cache_only", bench="primary")

        assert len(result.data.benches) == 1
        assert result.data.benches[0]["path"] == "/workspace/development/bench-a"

    def test_unknown_selector_raises_the_shared_bench_not_found_error(self, wired):
        store, _writes, _install = wired
        _seed_multi(store)

        with pytest.raises(CwcliError) as excinfo:
            core_inspect.inspect_raw("proj", refresh="cache_only", bench="nope")

        assert excinfo.value.kind is ErrorKind.NOT_FOUND
        assert excinfo.value.code == "bench.not_found"

    def test_unknown_selector_precedes_full_refresh_start_choice(self, wired):
        store, writes, install = wired
        _seed_multi(store)
        container = FakeFrappeContainer(apps=[], sites={}, status="exited")
        install(container)

        with pytest.raises(CwcliError) as excinfo:
            core_inspect.inspect_raw("proj", refresh="full", bench="nope")

        assert excinfo.value.kind is ErrorKind.NOT_FOUND
        assert excinfo.value.code == "bench.not_found"
        assert container.start_calls == 0
        assert writes == []

    def test_full_refresh_can_select_a_new_live_bench(self, wired, monkeypatch):
        store, writes, install = wired
        _seed(store)
        container = _matching_container()
        install(container)
        gathered = [
            {
                "path": "/workspace/development/bench-a",
                "label": "primary",
                "sites": [],
                "available_apps": ["frappe"],
            },
            {
                "path": "/workspace/development/bench-b",
                "label": "staging",
                "sites": [],
                "available_apps": ["frappe"],
            },
        ]
        monkeypatch.setattr(
            core_inspect,
            "discover_benches",
            lambda _container, on_event=None: [b["path"] for b in gathered],
        )
        monkeypatch.setattr(
            core_inspect,
            "_gather_benches",
            lambda _container, paths, _emit, _warnings, _previous: [
                next(b for b in gathered if b["path"] == path) for path in paths
            ],
        )

        result = core_inspect.inspect_raw("proj", refresh="full", bench="1")

        assert [bench["path"] for bench in result.data.benches] == [
            "/workspace/development/bench-b"
        ]
        assert writes == [gathered]

    def test_typed_report_is_narrowed_too(self, wired):
        store, _writes, _install = wired
        _seed_multi(store)

        result = core_inspect.inspect("proj", refresh="cache_only", bench="0")

        assert len(result.data.benches) == 1
        assert result.data.benches[0].path == "/workspace/development/bench-a"


class TestAppCopiesFlags:
    """BUG-10: a full inspect flags a symlinked or wrong-copy app; cheap tiers don't."""

    def _patch(self, monkeypatch, *, diverged=False, is_symlink=False):
        def _fake(_c, bench, apps):
            return {
                a: core_inspect.resolvers.AppImport(
                    app=a,
                    entry=f"{bench}/apps/{a}",
                    is_symlink=is_symlink,
                    resolved_path=(
                        "/workspace/.hdsrc/frappe" if is_symlink else f"{bench}/apps/{a}"
                    ),
                    imported_path=("/workspace/.hdsrc/frappe" if diverged else None),
                    diverged=diverged,
                    checked=True,
                )
                for a in apps
            }

        # Both read paths interpret the probe through app_imports_from_probe.
        monkeypatch.setattr(
            core_inspect.resolvers,
            "app_imports_from_probe",
            lambda bench, apps, _out: _fake(None, bench, apps),
        )

    def test_full_inspect_flags_a_wrong_copy(self, wired, monkeypatch):
        store, _writes, install = wired
        _seed(store)
        install(_matching_container())
        self._patch(monkeypatch, diverged=True)

        result = core_inspect.inspect("proj", refresh="full")

        assert result.data.served_from == "full"
        copies = result.data.benches[0].app_copies
        assert copies and copies[0].diverged is True
        assert copies[0].imported_path == "/workspace/.hdsrc/frappe"

    def test_full_inspect_flags_a_symlink(self, wired, monkeypatch):
        store, _writes, install = wired
        _seed(store)
        install(_matching_container())
        self._patch(monkeypatch, is_symlink=True)

        result = core_inspect.inspect("proj", refresh="full")

        copies = result.data.benches[0].app_copies
        assert copies and copies[0].is_symlink is True

    def test_a_cache_only_read_carries_no_app_copies(self, wired, monkeypatch):
        store, _writes, _install = wired
        _seed(store)
        self._patch(monkeypatch, diverged=True)  # must be ignored: no live read happens

        result = core_inspect.inspect("proj", refresh="cache_only")

        assert result.data.benches[0].app_copies == []


class _RemotesContainer(FakeFrappeContainer):
    """Also answers the app-remotes read: one ``apps/<dir>/.git/config<TAB>name<TAB>url``
    line per ``[remote ...]`` url, by default carrying a credential and a ``.git`` suffix."""

    remotes = {
        "upstream": "https://oauth2:tok@gitlab.example.com/Example-Group/Sub-Group/field-service.git"
    }

    def exec_run(self, cmd, workdir=None):
        if isinstance(cmd, list) and "/.git/config" in cmd[-1]:
            self.calls.append(cmd)
            lines = (
                f'apps/field_service/.git/config\t"{name}"]\t{url}\n'
                for name, url in self.remotes.items()
            )
            return (0, "".join(lines).encode())
        return super().exec_run(cmd, workdir)

    def read_remotes(self) -> bool:
        return any(isinstance(c, list) and "/.git/config" in c[-1] for c in self.calls)


class TestAppRemotes:
    def test_a_live_read_carries_each_apps_remote_without_its_credentials(self, wired):
        store, _writes, install = wired
        _seed(store)
        container = _RemotesContainer(apps=["frappe"], sites={"dev.local": ["frappe 15.0.0"]})
        install(container)

        result = core_inspect.inspect("proj", app_remotes=True)

        assert result.data.served_from == "partial"
        assert result.data.benches[0].app_remotes == {
            "field_service": ["https://gitlab.example.com/example-group/sub-group/field-service"]
        }

    def test_each_remote_is_named_masked_and_inline_credentials_warned(self, wired):
        store, _writes, install = wired
        _seed(store)
        container = _RemotesContainer(apps=["frappe"], sites={"dev.local": ["frappe 15.0.0"]})
        container.remotes = {"upstream": "https://ci:tok-SECRET@gitlab.com/org/field_service"}
        install(container)

        result = core_inspect.inspect("proj", with_git_remotes=True)

        [remote] = result.data.benches[0].git_remotes
        assert (remote.app, remote.name, remote.url, remote.inline_credentials) == (
            "field_service",
            "upstream",
            "https://***@gitlab.com/org/field_service",
            True,
        )
        assert "app.remote_inline_credentials" in [w.code for w in result.warnings]
        assert "tok-SECRET" not in repr(result)

    def test_the_remote_a_checkout_fetches_from_comes_first(self, wired):
        store, _writes, install = wired
        _seed(store)
        container = _RemotesContainer(apps=["frappe"], sites={"dev.local": ["frappe 15.0.0"]})
        container.remotes = {
            "origin": "https://github.com/acme/field_service",
            "upstream": "https://github.com/frappe/field_service",
        }
        install(container)

        result = core_inspect.inspect("proj", app_remotes=True)

        assert result.data.benches[0].app_remotes == {
            "field_service": [
                "https://github.com/frappe/field_service",
                "https://github.com/acme/field_service",
            ]
        }

    def test_it_is_read_only_when_asked(self, wired):
        store, _writes, install = wired
        _seed(store)
        container = _RemotesContainer(apps=["frappe"], sites={"dev.local": ["frappe 15.0.0"]})
        install(container)

        result = core_inspect.inspect("proj")

        assert result.data.benches[0].app_remotes is None
        assert not container.read_remotes()

    def test_a_cache_served_read_has_none(self, wired):
        store, _writes, install = wired
        _seed(store)
        container = _RemotesContainer(apps=["frappe"], sites={"dev.local": ["frappe 15.0.0"]})
        install(container)

        result = core_inspect.inspect("proj", refresh="cache_only", app_remotes=True)

        assert result.data.benches[0].app_remotes is None
        assert not container.read_remotes()

    def test_a_failed_read_is_none_not_an_empty_map(self, wired):
        store, _writes, install = wired
        _seed(store)
        container = FakeFrappeContainer(apps=["frappe"], sites={"dev.local": ["frappe 15.0.0"]})
        install(container)

        result = core_inspect.inspect("proj", app_remotes=True, with_git_remotes=True)

        assert result.data.served_from == "partial"
        assert result.data.benches[0].app_remotes is None
        assert result.data.benches[0].git_remotes is None

    def test_each_field_is_filled_only_when_asked(self, wired):
        store, _writes, install = wired
        _seed(store)
        container = _RemotesContainer(apps=["frappe"], sites={"dev.local": ["frappe 15.0.0"]})
        install(container)

        only_masked = core_inspect.inspect("proj", with_git_remotes=True).data.benches[0]
        assert only_masked.app_remotes is None
        assert [r.app for r in only_masked.git_remotes] == ["field_service"]

        only_normalized = core_inspect.inspect("proj", app_remotes=True).data.benches[0]
        assert only_normalized.git_remotes is None
        assert list(only_normalized.app_remotes) == ["field_service"]

    def test_axi_inspect_shows_real_remote_urls_not_normalized_ones(self, wired):
        from typer.testing import CliRunner

        from caffeinated_whale_cli.commands import axi as axi_mod

        store, _writes, install = wired
        _seed(store)
        container = _RemotesContainer(apps=["frappe"], sites={"dev.local": ["frappe 15.0.0"]})
        container.remotes = {"upstream": "git@github.com:frappe/field_service.git"}
        install(container)

        out = CliRunner().invoke(axi_mod.app, ["inspect", "proj"]).stdout

        assert "git@github.com:frappe/field_service.git" in out
        assert "https://github.com/frappe/field_service" not in out
