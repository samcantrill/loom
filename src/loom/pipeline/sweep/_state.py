"""Local submission records. The native coordinator owns execution.

Only initial plan publication creates the database. Opening an existing sweep
must never turn lost submission evidence into permission to launch new work.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, Any

from loom.serialization import thaw_plain_data

from .errors import SweepManifestError

if TYPE_CHECKING:
    from .manifest import SweepManifest
    from .trials import SweepTrialRecord

FILE = "dispatch.sqlite"


def terminal(observation: dict[str, Any]) -> bool:
    return (observation.get("admission") or {}).get("state") in {
        "SUCCEEDED",
        "FAILED",
        "CANCELLED",
    } or (observation.get("operation") or {}).get("state") in {
        "failed",
        "cancelled",
        "conflict",
    }


def occupies_slot(record: dict[str, Any]) -> bool:
    return not record.get("dispatch_failed") and not terminal(
        record.get("observation") or {}
    )


def needs_attention(record: dict[str, Any]) -> bool:
    return bool(
        occupies_slot(record)
        or record.get("retry_request")
        or (terminal(record.get("observation") or {}) and "cleanup" not in record)
    )


def _identity(manifest: SweepManifest) -> tuple[Any, ...]:
    return (
        1,
        manifest.sweep_id,
        manifest.metadata["plan_fingerprint"],
        manifest.trial_count,
    )


def initialize(
    root: Path, manifest: SweepManifest, trials: tuple[SweepTrialRecord, ...]
) -> None:
    path = root / FILE
    try:
        path.touch(mode=0o600, exist_ok=False)
    except FileExistsError as exc:
        raise SweepManifestError(
            "Existing dispatch state without a complete plan"
        ) from exc
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            PRAGMA journal_mode=DELETE;
            PRAGMA synchronous=EXTRA;
            BEGIN IMMEDIATE;
            CREATE TABLE identity(version INTEGER, sweep TEXT, fingerprint TEXT, size INTEGER);
            CREATE TABLE dispatch(
                position INTEGER PRIMARY KEY,
                trial_id TEXT UNIQUE NOT NULL,
                body TEXT,
                busy INTEGER NOT NULL DEFAULT 0,
                attention INTEGER NOT NULL DEFAULT 0,
                ready INTEGER NOT NULL DEFAULT 1,
                checksum TEXT
            );
            CREATE INDEX busy_slots ON dispatch(position) WHERE busy=1;
            CREATE INDEX pending ON dispatch(position) WHERE ready=1;
            CREATE INDEX outstanding ON dispatch(position) WHERE attention=1;
        """)
        db.execute("INSERT INTO identity VALUES (?,?,?,?)", _identity(manifest))
        db.executemany(
            "INSERT INTO dispatch(position,trial_id) VALUES (?,?)",
            ((t.trial_index, t.trial_id) for t in trials),
        )


@contextmanager
def _open(
    root: Path, manifest: SweepManifest, *, write: bool
) -> Iterator[sqlite3.Connection]:
    mode = "rw" if write else "ro"
    uri = (root / FILE).absolute().as_uri() + "?mode=" + mode
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=15)) as db, db:
            if write:
                db.execute("PRAGMA synchronous=EXTRA")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            if db.execute("SELECT * FROM identity").fetchall() != [_identity(manifest)]:
                raise SweepManifestError("Wrong sweep dispatch database or plan")
            yield db
    except sqlite3.Error as exc:
        raise SweepManifestError(
            f"Cannot access retained sweep state at {root / FILE}"
        ) from exc


def recover(root: Path, manifest: SweepManifest) -> None:
    with _open(root, manifest, write=True):
        pass


def _checksum(key: str, body: str) -> str:
    return sha256(f"{key}\0{body}".encode()).hexdigest()


def _decode(row: tuple[Any, ...]) -> dict[str, Any] | None:
    key, body, busy, attention, ready, checksum = row
    if body is None and (busy, attention, ready, checksum) == (0, 0, 1, None):
        return None
    if isinstance(body, str) and checksum == _checksum(key, body):
        record = json.loads(body)
        if (busy, attention, ready) == (
            occupies_slot(record),
            needs_attention(record),
            bool(record.get("dispatch_failed")),
        ):
            return record
    raise SweepManifestError(f"Corrupt dispatch evidence for {key}")


_COLUMNS = "trial_id,body,busy,attention,ready,checksum"


def snapshot(root: Path, manifest: SweepManifest) -> SweepManifest:
    """Build the existing read-only projection once for status and collection."""
    if manifest.schema_version == 1 and (root / FILE).exists():
        raise SweepManifestError("Legacy manifest conflicts with retained SQLite state")
    if manifest.schema_version == 1 or "plan_fingerprint" not in manifest.metadata:
        return manifest
    if "native_runs" in manifest.metadata:
        raise SweepManifestError("Conflicting inline and SQLite dispatch state")
    rows = {}
    with _open(root, manifest, write=False) as db:
        count = 0
        for position, *row in db.execute(
            f"SELECT position,{_COLUMNS} FROM dispatch ORDER BY position"
        ):
            count += 1
            if position != count - 1 or row[0] != f"trial-{count:04d}":
                raise SweepManifestError("Invalid dispatch trial order")
            record = _decode(tuple(row))
            if record is not None:
                rows[row[0]] = record
        if count != manifest.trial_count:
            raise SweepManifestError("Missing dispatch trial records")
    if not rows:
        return manifest
    return replace(manifest, metadata={**manifest.metadata, "native_runs": rows})


def _window_choice(db: sqlite3.Connection, limit: int, tried: set[str]) -> str | None:
    # A retained request takes priority over selecting another trial. Indexes
    # avoid walking the succeeded prefix as the window advances.
    for (key,) in db.execute(
        "SELECT trial_id FROM dispatch WHERE attention=1 ORDER BY position"
    ):
        if key not in tried:
            return key
    if db.execute("SELECT count(*) FROM dispatch WHERE busy=1").fetchone()[0] < limit:
        for (key,) in db.execute(
            "SELECT trial_id FROM dispatch WHERE ready=1 ORDER BY position"
        ):
            if key not in tried:
                return key
    return None


def update[T](
    root: Path,
    manifest: SweepManifest,
    target: str | tuple[int, set[str]],
    change: Callable[[dict[str, Any], str], T],
    *,
    waiting: bool = False,
) -> T | None:
    """Choose and mutate one trial atomically, releasing the lock before any send."""
    with _open(root, manifest, write=True) as db:
        key = target if isinstance(target, str) else _window_choice(db, *target)
        if key is None:
            return None
        row = db.execute(
            f"SELECT {_COLUMNS} FROM dispatch WHERE trial_id=?", (key,)
        ).fetchone()
        if row is None:
            raise SweepManifestError(f"Missing dispatch slot {key}")
        previous = _decode(row)
        if waiting and (previous is None or previous.get("dispatch_failed")):
            if db.execute("SELECT 1 FROM dispatch WHERE busy=1 LIMIT 1").fetchone():
                return None
        rows = {} if previous is None else {key: previous}
        result = change(rows, key)
        record = rows[key]
        body = json.dumps(
            thaw_plain_data(record), allow_nan=False, separators=(",", ":")
        )
        if body != row[1]:
            db.execute(
                """UPDATE dispatch SET body=?,busy=?,attention=?,ready=?,checksum=?
                          WHERE trial_id=?""",
                (
                    body,
                    occupies_slot(record),
                    needs_attention(record),
                    bool(record.get("dispatch_failed")),
                    _checksum(key, body),
                    key,
                ),
            )
        return result
