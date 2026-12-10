"""Whose data is this, and where may a client-supplied id point.

Every feature keeps what a person uploads or generates in a directory named by
a session id, and the client sends that id back to read, change or download the
result. Two things used to go unchecked:

* The id was joined to a path as received. ``../`` or an absolute path in it
  reached directories outside the feature's own (``Path("/a") / "/b"`` is
  ``/b``), so a request could write into, or read from, any directory the
  container can reach.

* Nobody recorded who the data belonged to. Knowing an id was enough to read
  or overwrite somebody else's work, and ids travel in URLs and access logs.

``session_dir`` answers the first: only an id in the exact form the server
issues (a lowercase uuid4) is accepted, and the resulting path must stay under
the feature's base directory. ``claim`` and ``owns`` answer the second: the
directory records the account that created it, and every later request must
come from the same account.

``purge_expired`` removes session directories older than
STORAGE_RETENTION_HOURS (24 by default, 0 keeps them forever). Nothing removed
them before, so uploads and generated files piled up until the disk filled.

Requests that carry no person — a machine token from API_TOKENS, or a
deployment with authentication disabled — share the owner ``machine``. They are
operator scripts by definition and never see the data of anyone who signed in.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import re
import shutil
import threading
import time
import uuid
from pathlib import Path

from flask import g

OWNER_FILE = ".owner.json"
MACHINE_OWNER = "machine"

_SESSION_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")

_logger = logging.getLogger(__name__)

# Sweep each base directory at most this often, from the request that creates
# a new session.
_SWEEP_INTERVAL_SEC = 600
_last_sweep: dict[str, float] = {}
_sweep_lock = threading.Lock()


def new_session_id() -> str:
    return str(uuid.uuid4())


def is_session_id(value: object) -> bool:
    """True for an id in the form the server issues, and nothing else."""
    return isinstance(value, str) and bool(_SESSION_ID.fullmatch(value))


def current_owner() -> str:
    """The account making this request, as stored in the owner file."""
    user = g.get("user")
    if user:
        return str(user["id"])
    return MACHINE_OWNER


def session_dir(base: Path | str, session_id: object) -> Path | None:
    """``base/session_id``, or None when the id is malformed or escapes *base*."""
    if not is_session_id(session_id):
        return None
    root = Path(base).resolve()
    path = (root / str(session_id)).resolve()
    if path.parent != root:
        return None
    return path


def claim(directory: Path) -> None:
    """Record the current account as the owner of *directory*, creating it."""
    purge_expired(directory.parent)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / OWNER_FILE).write_text(json.dumps({"owner": current_owner()}), encoding="utf-8")


def _retention_seconds() -> float:
    try:
        hours = float(os.getenv("STORAGE_RETENTION_HOURS", "24"))
    except ValueError:
        hours = 24.0
    return hours * 3600


def purge_expired(base: Path | str) -> int:
    """Remove session directories under *base* untouched for the retention time.

    Only directories named like a session id are considered, so nothing else
    kept under *base* is ever removed. Returns how many were removed.
    """
    retention = _retention_seconds()
    if retention <= 0:
        return 0
    base = Path(base)
    key = str(base)
    now = time.time()
    with _sweep_lock:
        if now - _last_sweep.get(key, 0.0) < _SWEEP_INTERVAL_SEC:
            return 0
        _last_sweep[key] = now
    removed = 0
    try:
        entries = list(base.iterdir())
    except OSError:
        return 0
    for entry in entries:
        if not _SESSION_ID.fullmatch(entry.name) or entry.is_symlink() or not entry.is_dir():
            continue
        try:
            newest = max(
                [entry.stat().st_mtime] + [child.stat().st_mtime for child in entry.iterdir()]
            )
        except OSError:
            continue
        if now - newest > retention:
            shutil.rmtree(entry, ignore_errors=True)
            removed += 1
    if removed:
        _logger.info("Removed %d expired session directories from %s", removed, base)
    return removed


def owner_of(directory: Path) -> str | None:
    try:
        data = json.loads((directory / OWNER_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    owner = data.get("owner") if isinstance(data, dict) else None
    return owner if isinstance(owner, str) else None


def owns(directory: Path | None) -> bool:
    """True if *directory* exists and was created by the current account.

    Directories from before ownership was recorded have no owner file and are
    refused: there is no way to tell whose they are.
    """
    if directory is None:
        return False
    owner = owner_of(directory)
    return owner is not None and hmac.compare_digest(owner, current_owner())


def owned_session_dir(base: Path | str, session_id: object) -> Path | None:
    """``session_dir`` that also belongs to the current account, else None."""
    directory = session_dir(base, session_id)
    return directory if owns(directory) else None
