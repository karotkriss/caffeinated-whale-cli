"""Administrator passwords cwcli generated for new sites, kept sealed on this machine (UI-pure).

``cwcli axi new-site --generate-admin-password`` creates a site whose Administrator
password nobody typed: cwcli makes it, gives it to ``bench new-site`` through the
exec environment, and keeps it here instead of printing it, so it never reaches a
caller's stdout or a log that stores command lines. The web UI's site page shows it
to an Admin on request.

The store is ``<cwcli home>/site-admin-passwords.json`` (0600; 0660 to the cwcli
group on a shared install), keyed by ``<project>/<site>``. Each password is sealed
with AES-256-GCM under the same machine key as the integrations' secrets
(``core.integrations.seal``), bound to its key, so a copied store is unreadable
elsewhere and an entry cannot be moved to another site. Dropping the site, or removing
its instance with its volumes, forgets it; moving or copying it carries it along.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

from ..utils import config_utils, shared_home
from . import integrations
from .errors import CwcliError, ErrorKind


def store_path() -> Path:
    return config_utils.cwcli_home() / "site-admin-passwords.json"


def _key(project: str, site: str) -> str:
    return f"{project}/{site}"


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


def seal(project: str, site: str, password: str) -> str:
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
    return integrations.seal(password, f"site-admin-password:{_key(project, site)}")


def remember(project: str, site: str, sealed: str) -> None:
    """Keep ``site``'s Administrator password as :func:`seal` sealed it, replacing any
    earlier one."""
    from .schedules import StoreLock

    with StoreLock(store_path()):
        data = _load()
        data[_key(project, site)] = {
            "sealed": sealed,
            "at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        }
        _save(data)


def has(project: str, site: str) -> bool:
    return _key(project, site) in _load()


def reveal(project: str, site: str) -> str | None:
    """The password cwcli kept for ``site``, or None when it kept none."""
    key = _key(project, site)
    entry = _load().get(key)
    if not isinstance(entry, dict) or not entry.get("sealed"):
        return None
    return integrations.unseal(str(entry["sealed"]), f"site-admin-password:{key}")


def forget(project: str, site: str | None = None) -> None:
    """Drop the kept password for ``site``, or every one kept for ``project`` when
    ``site`` is None (a dropped site's password is no use)."""
    from .schedules import StoreLock

    if not store_path().exists():
        return
    with StoreLock(store_path()):
        data = _load()
        kept = {
            key: entry
            for key, entry in data.items()
            if not (key.startswith(f"{project}/") if site is None else key == _key(project, site))
        }
        if len(kept) != len(data):
            _save(kept)
