"""Administrator passwords cwcli generated for new sites, kept sealed on this machine (UI-pure).

``cwcli axi new-site --generate-admin-password`` creates a site whose Administrator
password nobody typed: cwcli makes it, gives it to ``bench new-site`` through the
exec environment, and keeps it here instead of printing it, so it never reaches a
caller's stdout or a log that stores command lines. The web UI's site page shows it
to an Admin on request.

The store is ``<cwcli home>/site-admin-passwords.json`` (0600; 0660 to the cwcli
group on a shared install), keyed by ``<project>|<bench path>|<site>``, so sites of one
name on two benches of an instance never share an entry. Each password is sealed with
AES-256-GCM under the same machine key as the integrations' secrets
(``core.integrations.seal``), bound to its key, so a copied store is unreadable
elsewhere and an entry cannot be moved to another site. Dropping the site, or removing
its instance with its volumes, forgets it; a restore that sets a new Administrator
password forgets it; restoring another site's set carries that site's entry along.
``cwcli run ... set-admin-password`` replaces it with the date of that change
(:func:`changed_outside`), so the web UI says the password changed instead of showing
the old one.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from ..utils import config_utils, shared_home
from . import integrations
from .errors import CwcliError, ErrorKind

if TYPE_CHECKING:
    from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey


def store_path() -> Path:
    return config_utils.cwcli_home() / "site-admin-passwords.json"


def _key(project: str, bench_path: str, site: str) -> str:
    return f"{project}|{bench_path}|{site}"


def _load() -> dict:
    try:
        with open(store_path(), encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        raise CwcliError(
            ErrorKind.PRECONDITION, "site_secrets.unreadable", f"{store_path()} is unreadable: {e}"
        ) from e
    return data if isinstance(data, dict) else {}


def _save(data: dict) -> None:
    path = store_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, shared_home.file_mode(0o600))
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1, sort_keys=True)
        os.replace(tmp, path)
        os.chmod(path, shared_home.file_mode(0o600))
        shared_home.apply_group(path)
    except OSError as e:
        raise CwcliError(
            ErrorKind.PRECONDITION, "site_secrets.unwritable", f"Cannot write {path}: {e}"
        ) from e


def seal(project: str, bench_path: str, site: str, password: str) -> str:
    """Seal ``password`` for ``site`` and check the store reads and is writable, so a
    caller can refuse BEFORE creating the site rather than lose a password nobody saw."""
    _load()
    path = store_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        raise CwcliError(
            ErrorKind.PRECONDITION, "site_secrets.unwritable", f"Cannot write {path}: {e}"
        ) from e
    if not os.access(path.parent, os.W_OK) or (path.exists() and not os.access(path, os.W_OK)):
        raise CwcliError(ErrorKind.PRECONDITION, "site_secrets.unwritable", f"Cannot write {path}.")
    return integrations.seal(password, f"site-admin-password:{_key(project, bench_path, site)}")


def remember(project: str, bench_path: str, site: str, sealed: str) -> None:
    """Keep ``site``'s Administrator password as :func:`seal` sealed it, replacing any
    earlier one."""
    from .schedules import StoreLock

    with StoreLock(store_path()):
        data = _load()
        data[_key(project, bench_path, site)] = {"sealed": sealed, "at": _now()}
        _save(data)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def reveal(project: str, bench_path: str, site: str) -> str | None:
    """The password cwcli kept for ``site``, or None when it kept none."""
    key = _key(project, bench_path, site)
    entry = _load().get(key)
    if not isinstance(entry, dict) or not entry.get("sealed"):
        return None
    return integrations.unseal(str(entry["sealed"]), f"site-admin-password:{key}")


def kept_at(project: str, bench_path: str, site: str) -> str | None:
    """When cwcli kept ``site``'s password (ISO 8601, UTC), or None."""
    entry = _load().get(_key(project, bench_path, site))
    return str(entry.get("at")) if isinstance(entry, dict) and entry.get("at") else None


def changed_at(project: str, bench_path: str, site: str) -> str | None:
    """When ``site``'s kept password was changed outside cwcli's own verbs, or None."""
    entry = _load().get(_key(project, bench_path, site))
    return str(entry["changed_at"]) if isinstance(entry, dict) and entry.get("changed_at") else None


def changed_outside(project: str, bench_path: str, site: str | None) -> None:
    """A command cwcli only passed to bench changed ``site``'s Administrator password:
    replace the password kept for it with the date of the change. ``site=None`` is every
    site on the bench (``--site all``). A site cwcli kept no password for stays absent."""
    from .schedules import StoreLock

    if not store_path().exists():
        return
    prefix = f"{project}|{bench_path}|"
    with StoreLock(store_path()):
        data = _load()
        hits = [
            key
            for key in data
            if (key == _key(project, bench_path, site) if site else key.startswith(prefix))
        ]
        if hits:
            now = _now()
            data.update({key: {"changed_at": now} for key in hits})
            _save(data)


def forget(project: str, bench_path: str, site: str) -> None:
    """Drop the kept password for ``site`` (a dropped site's password is no use)."""
    _drop(lambda key: key == _key(project, bench_path, site))


def forget_project(project: str) -> None:
    """Drop every password kept for ``project``'s sites."""
    _drop(lambda key: key.startswith(f"{project}|"))


def carry(source: tuple[str, str, str], target: tuple[str, str, str]) -> None:
    """``target`` now holds ``source``'s database, and so its Administrator password:
    keep ``source``'s kept password for ``target`` too, or forget ``target``'s when
    ``source`` has none."""
    kept = reveal(*source)
    if kept is None:
        forget(*target)
    else:
        remember(*target, seal(*target, kept))


def _drop(matches) -> None:
    from .schedules import StoreLock

    if not store_path().exists():
        return
    with StoreLock(store_path()):
        data = _load()
        kept = {key: entry for key, entry in data.items() if not matches(key)}
        if len(kept) != len(data):
            _save(kept)


# ----------------------------------------------------------------- sealing to a caller key

# ``axi new-site --generate-admin-password --seal-to <key>`` also hands the generated
# password back to a caller whose command lines and output are logged (EPM through
# JumpServer), sealed so only the holder of the key's private half can read it.
SEAL_SCHEME = "v1.rsa-oaep-sha256"
_SEAL_KEY_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-")


def _seal_key_invalid(reason: str) -> CwcliError:
    return CwcliError(
        ErrorKind.USAGE,
        "new_site.seal_key_invalid",
        f"--seal-to is not a key cwcli can seal to: {reason}.",
        hint="pass the base64url (no padding) DER SubjectPublicKeyInfo of an RSA-3072 or "
        "RSA-4096 key with exponent 65537",
    )


def _load_seal_key(key: str) -> tuple[RSAPublicKey, str]:
    """The RSA public key ``key`` encodes, and its key id, or a ``seal_key_invalid`` error."""
    import base64
    import hashlib

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    if not isinstance(key, str) or not key or not set(key) <= _SEAL_KEY_CHARS:
        raise _seal_key_invalid("it is not base64url")
    if not 400 <= len(key) <= 800:
        raise _seal_key_invalid("it is not 400 to 800 characters")
    try:
        der = base64.urlsafe_b64decode(key + "=" * (-len(key) % 4))
    except ValueError:
        raise _seal_key_invalid("it is not base64url") from None
    try:
        public = serialization.load_der_public_key(der)
        spki = public.public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
        )
    except (ValueError, TypeError):
        raise _seal_key_invalid("it is not a DER SubjectPublicKeyInfo") from None
    if spki != der:  # load_der_public_key also takes a bare PKCS#1 RSAPublicKey
        raise _seal_key_invalid("it is not a DER SubjectPublicKeyInfo")
    if not isinstance(public, rsa.RSAPublicKey):
        raise _seal_key_invalid("it is not an RSA key")
    if public.key_size not in (3072, 4096):
        raise _seal_key_invalid(
            f"the RSA key has {public.key_size} bits; 3072 or 4096 are accepted"
        )
    exponent = public.public_numbers().e
    if exponent != 65537:
        raise _seal_key_invalid(f"the public exponent is {exponent}; 65537 is required")
    return public, hashlib.sha256(der).hexdigest()[:16]


def check_seal_key(key: str) -> str:
    """The key id of a ``--seal-to`` key (16 hex characters of SHA-256 over its DER
    SubjectPublicKeyInfo); raises ``new_site.seal_key_invalid`` for any other value."""
    return _load_seal_key(key)[1]


def seal_label(site: str) -> bytes:
    """The OAEP label that binds a sealed password to ``site``."""
    return f"cwcli/new-site/admin-password/v1|{site}".encode()


def seal_to_key(site: str, password: str, key: str) -> str:
    """``password`` sealed to ``key`` with RSA-OAEP (SHA-256, MGF1-SHA-256, the site's
    label): ``v1.rsa-oaep-sha256.<key id>.<base64url ciphertext>``. A failure names only
    the exception class, never the password or the exception's text."""
    import base64

    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding

    public, key_id = _load_seal_key(key)
    try:
        ciphertext = public.encrypt(
            password.encode(),
            padding.OAEP(
                mgf=padding.MGF1(hashes.SHA256()),
                algorithm=hashes.SHA256(),
                label=seal_label(site),
            ),
        )
    except Exception as e:  # noqa: BLE001 - reported by class name only, never its text
        raise CwcliError(
            ErrorKind.INTERNAL,
            "new_site.seal_failed",
            f"cwcli could not seal the Administrator password: {type(e).__name__}.",
            hint="nothing was created; report this",
        ) from None
    body = base64.urlsafe_b64encode(ciphertext).decode("ascii").rstrip("=")
    return f"{SEAL_SCHEME}.{key_id}.{body}"
