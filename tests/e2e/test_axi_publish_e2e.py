"""``cwcli axi publish`` / ``cwcli axi unpublish`` against a REAL instance.

The proxy integration is turned on through the shipped daemon's own API against a
local fake of Nginx Proxy Manager's API (``tests/publish_fakes.py``), so the real
integration client, the real integration store and the real instance's published
ports are all exercised; only the proxy service is fake. There is no DNS here, so
the last step (the site answering at its public name) fails, and the verb must
say so: ``ok: false``, exit 1, with the steps before it done.
"""

from __future__ import annotations

import pytest

from ..publish_fakes import NPM_EMAIL, NPM_PASSWORD, FakeNpm
from . import harness
from .conftest import SESSION_ADMIN_PW

pytestmark = [pytest.mark.e2e]

_TOKEN = "cwe2e-axi-publish-token"
SITE = "cwe2e-publish.example.com"


def _site_exists(inst, site: str) -> bool:
    code, _ = harness.exec_in_frappe(inst.name, f"test -d {inst.bench}/sites/{site}")
    return code == 0


@pytest.fixture
def proxied_site(running_instance):
    """A real site with a public-looking name, and the proxy integration on (fake service)."""
    inst = running_instance
    created = harness.run_cwcli(
        "run",
        inst.name,
        "-i",
        "new-site",
        SITE,
        "--db-root-password",
        "123",
        "--admin-password",
        SESSION_ADMIN_PW,
        timeout=300,
    )
    assert created.returncode == 0, created.stdout + created.stderr
    fake = FakeNpm()
    settings = {"url": fake.url, "email": NPM_EMAIL, "forward_host": "127.0.0.1"}
    try:
        with harness.ui_daemon(_TOKEN) as base:
            status, body = harness.api_call(
                base,
                "/api/v1/integrations",
                {
                    "op": "configure",
                    "id": "npm",
                    "settings": settings,
                    "secrets": {"password": NPM_PASSWORD},
                    "enable": True,
                },
                token=_TOKEN,
            )
            assert status == 200 and body["data"]["integration"]["state"] == "on", body
            yield type("P", (), {"inst": inst, "fake": fake})
            harness.api_call(
                base, "/api/v1/integrations", {"op": "disable", "id": "npm"}, token=_TOKEN
            )
    finally:
        fake.close()
        if _site_exists(inst, SITE):
            harness.run_cwcli("axi", "rm-site", inst.name, SITE, "--yes", timeout=600)


def _top(document: str) -> dict[str, str]:
    out = {}
    for line in document.splitlines():
        if line and not line.startswith(" ") and ": " in line:
            key, value = line.split(": ", 1)
            out[key] = value
    return out


def _part_state(document: str, part: str) -> str | None:
    """``state`` under ``parts.<part>`` in the report."""
    lines = document.splitlines()
    for i, line in enumerate(lines):
        if line == f"  {part}:":
            for nested in lines[i + 1 :]:
                if not nested.startswith("    "):
                    break
                if nested.strip().startswith("state: "):
                    return nested.strip()[len("state: ") :]
    return None


def test_publish_makes_the_proxy_host_says_what_failed_and_unpublish_removes_it(proxied_site):
    inst, fake = proxied_site.inst, proxied_site.fake

    first = harness.run_cwcli("axi", "publish", inst.name, SITE, timeout=300)

    # No DNS reaches the fake: the proxy and certificate are made, the check fails.
    assert first.returncode == 1, first.stdout + first.stderr
    assert _top(first.stdout)["ok"] == "false", first.stdout
    assert _part_state(first.stdout, "proxy") == "done", first.stdout
    assert _part_state(first.stdout, "verify") == "failed", first.stdout
    hosts = [h for h in fake.hosts.values() if SITE in h["domain_names"]]
    assert len(hosts) == 1, fake.hosts
    # Forwarded to the bench's real published web port on this machine.
    assert hosts[0]["forward_host"] == "127.0.0.1" and hosts[0]["forward_port"] > 0

    # Running it again repeats only what is missing: still one proxy host.
    again = harness.run_cwcli("axi", "publish", inst.name, SITE, timeout=300)
    assert again.returncode == 1, again.stdout
    assert len([h for h in fake.hosts.values() if SITE in h["domain_names"]]) == 1

    gone = harness.run_cwcli("axi", "unpublish", SITE, timeout=300)
    assert gone.returncode == 0, gone.stdout + gone.stderr
    assert "removed[2]: Proxy host,Certificate" in gone.stdout, gone.stdout
    assert not [h for h in fake.hosts.values() if SITE in h["domain_names"]], fake.hosts
    assert _site_exists(inst, SITE), "unpublish must never touch the site"
