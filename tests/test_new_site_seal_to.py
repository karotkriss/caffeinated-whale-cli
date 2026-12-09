"""``axi new-site --generate-admin-password --seal-to <key>``.

The generated Administrator password goes back to a caller whose command lines and
output are logged (EPM through JumpServer) only sealed with RSA-OAEP-SHA256 to the
caller's public key, bound to the site by the OAEP label. These pin the key format,
the sealed string's shape, every refusal (before any job or site exists), the
detached job's result, and that the plain password reaches no output or job file.
"""

from __future__ import annotations

import base64
import hashlib

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import dsa, padding, rsa
from typer.testing import CliRunner

from caffeinated_whale_cli import jobs
from caffeinated_whale_cli.commands import axi as axi_mod
from caffeinated_whale_cli.core import site_secrets, supervision
from caffeinated_whale_cli.core.errors import CwcliError

from .test_app_deps_flows import _wire_new_site, world  # noqa: F401 - the fixture
from .test_core_apps import BENCH, container  # noqa: F401 - the fixture
from .test_jobs import fake_spawn  # noqa: F401 - the fixture

SITE = "visa-training.test.gov.gy"
runner = CliRunner()


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _spki(private) -> bytes:
    return private.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )


@pytest.fixture(scope="module")
def keys():
    return {
        bits: rsa.generate_private_key(public_exponent=65537, key_size=bits)
        for bits in (3072, 4096)
    }


@pytest.fixture
def key(keys):
    return _b64url(_spki(keys[3072]))


def open_sealed(sealed: str, site: str, private) -> str:
    """EPM's decrypt, as the interface spec gives it."""
    version, scheme, key_id, body = sealed.split(".", 3)
    assert (version, scheme) == ("v1", "rsa-oaep-sha256")
    assert hashlib.sha256(_spki(private)).hexdigest()[:16] == key_id
    data = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4))
    return private.decrypt(
        data,
        padding.OAEP(
            mgf=padding.MGF1(hashes.SHA256()),
            algorithm=hashes.SHA256(),
            label=f"cwcli/new-site/admin-password/v1|{site}".encode(),
        ),
    ).decode()


class TestSealing:
    @pytest.mark.parametrize("bits,key_len,body_len", [(3072, 563, 512), (4096, 734, 683)])
    def test_a_sealed_password_opens_with_the_private_key_and_the_sites_label(
        self, keys, bits, key_len, body_len
    ):
        key = _b64url(_spki(keys[bits]))
        assert len(key) == key_len and key.startswith("MII")

        sealed = site_secrets.seal_to_key(SITE, "pw-123", key)

        assert sealed.startswith("v1.rsa-oaep-sha256.") and "pw-123" not in sealed
        assert len(sealed.split(".")[3]) == body_len
        assert sealed.split(".")[2] == site_secrets.check_seal_key(key)
        assert open_sealed(sealed, SITE, keys[bits]) == "pw-123"

    def test_another_sites_label_does_not_open_it(self, keys, key):
        sealed = site_secrets.seal_to_key(SITE, "pw-123", key)

        with pytest.raises(ValueError):
            open_sealed(sealed, "other.test.gov.gy", keys[3072])

    def test_sealing_twice_gives_two_strings_for_one_password(self, keys, key):
        first, second = (site_secrets.seal_to_key(SITE, "pw", key) for _ in range(2))

        assert first != second
        assert open_sealed(first, SITE, keys[3072]) == open_sealed(second, SITE, keys[3072])

    def test_a_failed_encryption_names_only_the_exception_class(self, key, monkeypatch):
        def boom(self, *_a, **_k):
            raise RuntimeError("pw-123 leaked")

        monkeypatch.setattr(type(site_secrets._load_seal_key(key)[0]), "encrypt", boom)

        with pytest.raises(CwcliError) as exc:
            site_secrets.seal_to_key(SITE, "pw-123", key)

        assert exc.value.code == "new_site.seal_failed"
        assert exc.value.message.endswith(": RuntimeError.") and "pw-123" not in str(exc.value)
        assert exc.value.__cause__ is None


def _key_of(*, bits=None, private=None) -> str:
    if private is None:
        private = rsa.generate_private_key(public_exponent=65537, key_size=bits)
    return _b64url(_spki(private))


class TestTheKeyIsChecked:
    @pytest.mark.parametrize(
        "value,reason",
        [
            ("MII" + "A" * 500 + "=", "it is not base64url"),
            ("MII" + "A" * 500 + "+", "it is not base64url"),
            ("MII" + "A" * 300, "it is not 400 to 800 characters"),
            ("MII" + "A" * 900, "it is not 400 to 800 characters"),
            ("MII" + "A" * 498, "it is not base64url"),  # 501 characters: not a length b64 makes
            (_b64url(b"\x30\x82" + b"\x00" * 400), "it is not a DER SubjectPublicKeyInfo"),
        ],
    )
    def test_a_value_that_is_not_a_key(self, value, reason):
        with pytest.raises(CwcliError) as exc:
            site_secrets.check_seal_key(value)

        assert exc.value.code == "new_site.seal_key_invalid"
        assert exc.value.message == f"--seal-to is not a key cwcli can seal to: {reason}."

    def test_a_bare_pkcs1_rsa_key_is_not_a_subject_public_key_info(self, keys):
        pkcs1 = (
            keys[3072]
            .public_key()
            .public_bytes(serialization.Encoding.DER, serialization.PublicFormat.PKCS1)
        )

        with pytest.raises(CwcliError) as exc:
            site_secrets.check_seal_key(_b64url(pkcs1))

        assert exc.value.message.endswith("it is not a DER SubjectPublicKeyInfo.")

    def test_a_dsa_key_is_not_an_rsa_key(self):
        value = _b64url(_spki(dsa.generate_private_key(key_size=1024)))
        assert 400 <= len(value) <= 800  # inside the window, so the type rule decides

        with pytest.raises(CwcliError) as exc:
            site_secrets.check_seal_key(value)

        assert exc.value.message.endswith("it is not an RSA key.")

    def test_rsa_2048_is_refused_by_its_size(self):
        with pytest.raises(CwcliError) as exc:
            site_secrets.check_seal_key(_key_of(bits=2048))

        assert exc.value.message.endswith("it is not 400 to 800 characters.")

    def test_another_exponent_is_refused(self):
        private = rsa.generate_private_key(public_exponent=3, key_size=3072)

        with pytest.raises(CwcliError) as exc:
            site_secrets.check_seal_key(_key_of(private=private))

        assert exc.value.message.endswith("the public exponent is 3; 65537 is required.")

    def test_another_rsa_size_inside_the_window_is_refused_by_its_bits(self):
        with pytest.raises(CwcliError) as exc:
            site_secrets.check_seal_key(_key_of(bits=3584))

        assert exc.value.message.endswith("the RSA key has 3584 bits; 3072 or 4096 are accepted.")

    def test_the_hint_names_the_accepted_format(self):
        with pytest.raises(CwcliError) as exc:
            site_secrets.check_seal_key("nope")

        assert exc.value.kind.value == "usage"
        assert exc.value.hint == (
            "pass the base64url (no padding) DER SubjectPublicKeyInfo of an RSA-3072 or "
            "RSA-4096 key with exponent 65537"
        )


def _invoke(*args: str):
    return runner.invoke(axi_mod.app, list(args))


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("CWCLI_HOME", str(tmp_path / "cwcli"))
    monkeypatch.delenv("CWCLI_ADMIN_PASSWORD", raising=False)
    jobs._RETRY_SECRETS.clear()
    return tmp_path / "cwcli"


class TestRefusalsBeforeAnythingStarts:
    """Each refusal exits at call time: no job directory, no core call, no site."""

    @pytest.fixture(autouse=True)
    def no_core(self, monkeypatch):
        from caffeinated_whale_cli.core import new_site

        def never(*_a, **_k):
            raise AssertionError("the core must not run")

        monkeypatch.setattr(new_site, "new_site", never)

    @pytest.mark.parametrize("detach", [False, True])
    @pytest.mark.parametrize(
        "extra,env",
        [([], None), (["--admin-password", "given"], None), (["--generate-admin-password"], "x")],
    )
    def test_seal_to_needs_a_generated_password(
        self, home, fake_spawn, key, monkeypatch, detach, extra, env  # noqa: F811
    ):
        if env:
            monkeypatch.setenv("CWCLI_ADMIN_PASSWORD", env)
        args = ["new-site", "p", SITE, *extra, "--seal-to", key]
        result = _invoke(*args, *(["--detach"] if detach else []))

        assert result.exit_code == 2, result.output
        assert "needs --generate-admin-password" in result.stdout
        assert (
            "add --generate-admin-password and drop any given password, or drop --seal-to"
            in result.stdout
        )
        assert fake_spawn == [] and not (home / "jobs").exists()

    @pytest.mark.parametrize("detach", [False, True])
    def test_a_bad_key_is_refused(self, home, fake_spawn, detach):  # noqa: F811
        args = ["new-site", "p", SITE, "--generate-admin-password", "--seal-to", "MIInope"]
        result = _invoke(*args, *(["--detach", "--request-id", "op-1"] if detach else []))

        assert result.exit_code == 2, result.output
        assert (
            "--seal-to is not a key cwcli can seal to: it is not 400 to 800 characters."
            in result.stdout
        )
        assert "job:" not in result.stdout
        assert fake_spawn == [] and not (home / "jobs").exists()


class TestForeground:
    def test_the_report_carries_the_sealed_password_and_never_the_plain_one(
        self, home, keys, key, monkeypatch
    ):
        from caffeinated_whale_cli.core import new_site
        from caffeinated_whale_cli.core.envelope import Result, Status

        seen = {}

        def fake_new_site(project, **kwargs):
            seen.update(kwargs)
            return Result(
                status=Status.OK,
                data=new_site.NewSiteReport(
                    project=project,
                    bench_path="/w/b",
                    site=kwargs["site"],
                    admin_password_kept=True,
                    admin_password_sealed=site_secrets.seal_to_key(
                        kwargs["site"], kwargs["admin_password"], kwargs["seal_to"]
                    ),
                ),
            )

        monkeypatch.setattr(new_site, "new_site", fake_new_site)
        monkeypatch.setattr(axi_mod.cache, "recache_project", lambda *a, **k: True)

        result = _invoke("new-site", "p", SITE, "--generate-admin-password", "--seal-to", key)

        assert result.exit_code == 0, result.output
        assert seen["seal_to"] == key and seen["keep_admin_password"] is True
        assert seen["admin_password"] not in result.output
        (line,) = [x for x in result.stdout.splitlines() if x.startswith("admin_password_sealed:")]
        assert open_sealed(line.split(": ", 1)[1], SITE, keys[3072]) == seen["admin_password"]

    def test_without_seal_to_the_output_gains_only_a_null_field(self, home, monkeypatch):
        from caffeinated_whale_cli.core import new_site
        from caffeinated_whale_cli.core.envelope import Result, Status

        seen = {}

        def fake_new_site(project, **kwargs):
            seen.update(kwargs)
            return Result(
                status=Status.OK,
                data=new_site.NewSiteReport(
                    project=project,
                    bench_path="/w/b",
                    site=kwargs["site"],
                    admin_password_kept=True,
                ),
            )

        monkeypatch.setattr(new_site, "new_site", fake_new_site)
        monkeypatch.setattr(axi_mod.cache, "recache_project", lambda *a, **k: True)

        result = _invoke("new-site", "p", SITE, "--generate-admin-password")

        assert result.exit_code == 0, result.output
        assert seen["seal_to"] is None
        assert "admin_password_sealed: null" in result.stdout


def _wire_bench_ops(monkeypatch, new_site, log):
    from caffeinated_whale_cli.core import db_access

    monkeypatch.setattr(db_access, "verify_root_password", lambda *_a, **_k: None)
    monkeypatch.setattr(db_access, "widen_after_create", lambda *_a, **_k: (False, None))
    monkeypatch.setattr(new_site.db_password, "resolve", lambda *_a, **_k: "root")
    monkeypatch.setattr(new_site, "frappe_major", lambda *_a: 15)
    monkeypatch.setattr(
        new_site,
        "reload_for_installed_apps",
        lambda *_a, **_k: supervision.ResyncOutcome(
            attempted=False, restarted=[], unserved_sites=[], error=None
        ),
    )

    def run(_c, cmd, *, phase, environment=None, **_k):
        log.append((phase, cmd, dict(environment or {})))

    monkeypatch.setattr(new_site, "_run_exec", run)


class TestCore:
    def test_a_refused_key_stops_before_the_site_exists(
        self, home, world, container, monkeypatch  # noqa: F811
    ):
        new_site = _wire_new_site(monkeypatch, container)
        log: list = []
        _wire_bench_ops(monkeypatch, new_site, log)

        with pytest.raises(CwcliError) as exc:
            new_site.new_site(
                "proj",
                site=SITE,
                admin_password="pw",
                keep_admin_password=True,
                seal_to="MIInope",
            )

        assert exc.value.code == "new_site.seal_key_invalid" and log == []

    def test_seal_to_without_keeping_the_password_is_refused(
        self, home, world, container, key, monkeypatch  # noqa: F811
    ):
        new_site = _wire_new_site(monkeypatch, container)
        log: list = []
        _wire_bench_ops(monkeypatch, new_site, log)

        with pytest.raises(CwcliError) as exc:
            new_site.new_site("proj", site=SITE, admin_password="pw", seal_to=key)

        assert exc.value.code == "new_site.seal_needs_generated" and log == []

    def test_a_failed_sealing_stops_before_the_site_exists(
        self, home, world, container, key, monkeypatch  # noqa: F811
    ):
        new_site = _wire_new_site(monkeypatch, container)
        log: list = []
        _wire_bench_ops(monkeypatch, new_site, log)

        def fail(*_a):
            raise CwcliError(site_secrets.ErrorKind.INTERNAL, "new_site.seal_failed", "x")

        monkeypatch.setattr(site_secrets, "seal_to_key", fail)

        with pytest.raises(CwcliError) as exc:
            new_site.new_site(
                "proj", site=SITE, admin_password="pw", keep_admin_password=True, seal_to=key
            )

        assert exc.value.code == "new_site.seal_failed" and log == []


class TestDetachedJob:
    def _run(self, home, fake_spawn, monkeypatch, container, key, *extra):  # noqa: F811
        new_site = _wire_new_site(monkeypatch, container)
        self.log: list = []
        _wire_bench_ops(monkeypatch, new_site, self.log)
        monkeypatch.setattr(jobs.cache, "recache_project", lambda *a, **k: True)

        started = _invoke(
            "new-site",
            "proj",
            SITE,
            "--generate-admin-password",
            "--seal-to",
            key,
            "--detach",
            "--request-id",
            "SOP-00015-new_site",
            *extra,
        )
        assert started.exit_code == 0, started.output
        job_id = started.stdout.split("job: ", 1)[1].split()[0]
        password = fake_spawn[-1][1]["env"]["CWCLI_JOB_ADMIN_PASSWORD"]
        monkeypatch.setenv("CWCLI_JOB_ADMIN_PASSWORD", password)
        code = jobs.run_job(job_id)
        assert code == 0, jobs.read_job(job_id).get("error")
        return started, job_id, password

    def test_jobs_show_carries_the_sealed_password_and_no_job_file_holds_the_plain_one(
        self, home, fake_spawn, monkeypatch, world, container, keys, key  # noqa: F811
    ):
        started, job_id, password = self._run(home, fake_spawn, monkeypatch, container, key)

        record = jobs.read_job(job_id, include_events=True)
        assert record["state"] == "succeeded"
        assert record["args"]["seal_generated_admin_to"] == key
        sealed = record["result"]["admin_password_sealed"]
        assert open_sealed(sealed, SITE, keys[3072]) == password
        # cwcli still keeps its own copy under the machine key.
        assert record["result"]["admin_password_kept"] is True
        assert site_secrets.reveal("proj", BENCH, SITE) == password
        key_id = sealed.split(".")[2]
        assert any(
            e.get("message") == f"Sealed the generated Administrator password to key {key_id}."
            for e in record["events"]
        )
        # bench new-site got the same password, through the exec environment only.
        (create,) = [entry for entry in self.log if entry[0] == "new_site"]
        assert create[2]["CWCLI_ADMIN_PASSWORD"] == password and password not in create[1]

        shown = _invoke("jobs", "show", job_id)
        assert f"admin_password_sealed: {sealed}" in shown.stdout
        for output in (started.output, shown.output):
            assert password not in output
        job_files = [p for p in (home / "jobs").rglob("*") if p.is_file()]
        assert job_files
        for path in job_files:
            assert password.encode() not in path.read_bytes(), path

    def test_the_same_request_id_returns_the_same_job_and_sealed_password(
        self, home, fake_spawn, monkeypatch, world, container, key  # noqa: F811
    ):
        _started, job_id, _password = self._run(home, fake_spawn, monkeypatch, container, key)
        sealed = jobs.read_job(job_id)["result"]["admin_password_sealed"]

        again = _invoke(
            "new-site",
            "proj",
            SITE,
            "--generate-admin-password",
            "--seal-to",
            key,
            "--detach",
            "--request-id",
            "SOP-00015-new_site",
        )

        assert again.exit_code == 0 and f"job: {job_id}" in again.stdout
        assert "reused: true" in again.stdout and len(fake_spawn) == 1
        assert jobs.read_job(job_id)["result"]["admin_password_sealed"] == sealed

    def test_the_same_request_id_with_another_key_is_a_conflict(
        self, home, fake_spawn, monkeypatch, world, container, keys, key  # noqa: F811
    ):
        self._run(home, fake_spawn, monkeypatch, container, key)
        other = _b64url(_spki(keys[4096]))

        again = _invoke(
            "new-site",
            "proj",
            SITE,
            "--generate-admin-password",
            "--seal-to",
            other,
            "--detach",
            "--request-id",
            "SOP-00015-new_site",
        )

        assert again.exit_code == 1 and len(fake_spawn) == 1
        assert "request id" in again.stdout.lower()


def test_the_seal_key_arg_passes_the_secret_free_spec_check():
    jobs._validate_spec(
        "new-site",
        {"project": "p", "site": SITE},
        {"remember_generated_admin": True, "seal_generated_admin_to": "MII"},
    )
