"""Local sparse submission evidence for serial indexed sweeps.

One controller holds the sweep lock. SQLite transactions never wrap provider
code or network calls. A separately retained witness detects rollback of the
dispatch directory, including restoration to an earlier valid database.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import closing, contextmanager, nullcontext
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
from typing import Any
from uuid import uuid4

from loom.serialization import thaw_plain_data

from .errors import SweepManifestError, SweepProtocolError
from .indexed import IndexedPlan
from .runner import _sweep_lock
from .selection import Selection
from ._state import FILE, terminal

HEADER = "indexed.json"
MASK = "positions.bin"
COLUMNS = "ordinal,position,state,body,checksum"


def _hash(*values: object) -> str:
    return sha256(json.dumps(values, separators=(",", ":")).encode()).hexdigest()


def _publish(path: Path, text: str) -> None:
    temp = path.with_name("." + uuid4().hex)
    try:
        with temp.open("x", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        temp.unlink(missing_ok=True)


def state_of(record: dict[str, Any]) -> str:
    if record.get("dispatch_failed"):
        return "DISPATCH_FAILED"
    observation = record.get("observation") or {}
    cleanup = record.get("cleanup")
    if (
        not terminal(observation)
        or cleanup is None
        or (record.get("coordinator_id") and "coordinator" not in cleanup)
        or any(
            role.get("state")
            not in {"persistent/borrowed", "stopped", "retained-for-other-work"}
            for role in cleanup.values()
        )
        or record.get("retry_request")
    ):
        return "UNCERTAIN"
    return (observation.get("admission") or {}).get("state") or "DISPATCH_FAILED"


@dataclass(frozen=True, slots=True)
class Progress:
    revision: int = 0
    next_ordinal: int = 0
    succeeded: int = 0
    failed: int = 0
    binding: str | None = None
    coordinator_id: str | None = None
    settled_digest: str = ""
    active_checksum: str | None = None
    prior: str | None = None

    @property
    def uncertain(self) -> int:
        return self.next_ordinal - self.succeeded - self.failed

    def encode(self, identity: str) -> tuple[str, str]:
        text = json.dumps(asdict(self), separators=(",", ":"))
        return text, _hash(identity, text)


@dataclass(frozen=True, slots=True)
class Store:
    root: Path
    witness: Path
    generation: str
    plan: IndexedPlan
    selection: Selection
    identity: str

    def header(self) -> str:
        selected = self.selection
        sequence = selected._range
        return json.dumps(
            {
                "schema": "loom.indexed.dispatch.v1",
                "generation": self.generation,
                "definition": json.loads(self.plan._definition),
                "selection": {
                    "count": selected.count,
                    "digest": selected.digest,
                    "range": None
                    if sequence is None
                    else [sequence.start, sequence.stop, sequence.step],
                },
            },
            sort_keys=True,
            separators=(",", ":"),
        )

    def initialize(self) -> None:
        path = self.root / FILE
        path.touch(mode=0o600, exist_ok=False)
        body, token = Progress().encode(self.identity)
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript("""
                PRAGMA journal_mode=DELETE;
                PRAGMA synchronous=EXTRA;
                BEGIN IMMEDIATE;
                CREATE TABLE progress(
                    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                    identity TEXT NOT NULL, body TEXT NOT NULL, checksum TEXT NOT NULL
                );
                CREATE TABLE dispatch(
                    ordinal INTEGER PRIMARY KEY, position INTEGER UNIQUE NOT NULL,
                    state TEXT NOT NULL, body TEXT NOT NULL, checksum TEXT NOT NULL
                );
            """)
            db.execute(
                "INSERT INTO progress VALUES (1,?,?,?)", (self.identity, body, token)
            )
        if self.selection._range is None:
            with (self.root / MASK).open("xb") as output:
                for block in self.selection._blocks():
                    output.write(block)
                output.flush()
                os.fsync(output.fileno())
        _publish(self.witness, token)
        _publish(self.root / HEADER, self.header())

    @contextmanager
    def transaction(
        self, *, write: bool = False
    ) -> Iterator[tuple[sqlite3.Connection, Progress]]:
        uri = (self.root / FILE).as_uri() + ("?mode=rw" if write else "?mode=ro")
        try:
            with closing(sqlite3.connect(uri, uri=True, timeout=15)) as db, db:
                if write:
                    db.execute("PRAGMA synchronous=EXTRA")
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                row = db.execute(
                    "SELECT identity,body,checksum FROM progress WHERE singleton=1"
                ).fetchone()
                if (
                    row is None
                    or row[0] != self.identity
                    or row[2] != _hash(self.identity, row[1])
                ):
                    raise SweepManifestError(
                        "Invalid indexed dispatch identity or progress"
                    )
                progress = Progress(**json.loads(row[1]))
                witness = self.witness.read_text()
                if witness != row[2] and witness != progress.prior:
                    raise SweepManifestError(
                        "Restored or conflicting indexed dispatch state"
                    )
                yield db, progress
        except (sqlite3.Error, OSError) as exc:
            raise SweepManifestError(
                f"Cannot access indexed sweep state at {self.root}: {exc}"
            ) from exc

    def decode(self, row: tuple[Any, ...]) -> dict[str, Any]:
        ordinal, position, state, body, checksum = row
        if (
            not 0 <= ordinal < self.selection.count
            or position != self.selection.position_at(ordinal)
            or checksum != _hash(self.identity, ordinal, position, state, body)
        ):
            raise SweepManifestError(
                f"Corrupt dispatch evidence at position {position}"
            )
        record = json.loads(body)
        if state_of(record) != state:
            raise SweepManifestError(f"Invalid state at position {position}")
        return record

    def verify(self, *, recover: bool = False) -> Progress:
        """Audit every committed ordinal and compare independently derived counts."""
        try:
            if (self.root / HEADER).read_text() != self.header():
                raise SweepManifestError(
                    "Indexed definition, selection or generation changed"
                )
            if self.selection._range is None:
                with (self.root / MASK).open("rb") as stream:
                    for block in self.selection._blocks():
                        if stream.read(len(block)) != block:
                            raise SweepManifestError("Corrupt indexed selection")
                    if stream.read(1):
                        raise SweepManifestError("Unexpected indexed selection tail")
        except OSError as exc:
            raise SweepManifestError(f"Missing indexed sweep evidence: {exc}") from exc
        with self.transaction(write=recover) as (db, progress):
            count = succeeded = failed = 0
            prefix, active = "", None
            for row in db.execute(f"SELECT {COLUMNS} FROM dispatch ORDER BY ordinal"):
                if row[0] != count or count != succeeded + failed:
                    raise SweepManifestError(
                        f"Missing or unsettled dispatch ordinal {count}"
                    )
                self.decode(row)
                if row[2] == "UNCERTAIN":
                    active = row[4]
                else:
                    prefix = _hash(prefix, row[4])
                count += 1
                succeeded += row[2] == "SUCCEEDED"
                failed += row[2] not in ("SUCCEEDED", "UNCERTAIN")
            if (count, succeeded, failed) != (
                progress.next_ordinal,
                progress.succeeded,
                progress.failed,
            ):
                raise SweepManifestError("Missing dispatch row or incorrect counts")
            if (prefix, active) != (progress.settled_digest, progress.active_checksum):
                raise SweepManifestError(
                    "Dispatch rows disagree with retained progress"
                )
        # Crash between the SQLite commit and witness publication. Only the
        # immediately preceding checkpoint can be advanced, before any send.
        if recover:
            token = progress.encode(self.identity)[1]
            if self.witness.read_text() != token:
                _publish(self.witness, token)
        return progress

    def commit(
        self,
        progress: Progress,
        position: int,
        record: dict[str, Any],
        *,
        binding: str,
        reserve: bool = False,
        stop_on_failure: bool = True,
    ) -> Progress:
        """Durably reserve the next ordinal or update the sole open request."""
        state = state_of(record)
        body = json.dumps(
            thaw_plain_data(record), allow_nan=False, separators=(",", ":")
        )
        with self.transaction(write=True) as (db, current):
            if current != progress or current.binding not in (None, binding):
                raise SweepManifestError("Indexed dispatch progress changed")
            ordinal = current.next_ordinal if reserve else current.next_ordinal - 1
            if self.selection.position_at(ordinal) != position:
                raise SweepManifestError("Wrong reservation position")
            checksum = _hash(self.identity, ordinal, position, state, body)
            if reserve:
                if (
                    current.uncertain
                    or (current.failed and stop_on_failure)
                    or state != "UNCERTAIN"
                ):
                    raise SweepManifestError(
                        "Indexed serial slot is occupied or blocked"
                    )
                db.execute(
                    "INSERT INTO dispatch VALUES (?,?,?,?,?)",
                    (ordinal, position, state, body, checksum),
                )
            else:
                row = db.execute(
                    f"SELECT {COLUMNS} FROM dispatch WHERE ordinal=?", (ordinal,)
                ).fetchone()
                if (
                    row is None
                    or row[2] != "UNCERTAIN"
                    or row[4] != current.active_checksum
                    or self.decode(row)["request"] != record["request"]
                ):
                    raise SweepManifestError("Missing or conflicting dispatch request")
                db.execute(
                    "UPDATE dispatch SET state=?,body=?,checksum=? WHERE ordinal=?",
                    (state, body, checksum, ordinal),
                )
            owner = record.get("coordinator_id")
            if owner is not None and current.coordinator_id not in (None, owner):
                raise SweepManifestError("Indexed coordinator identity changed")
            updated = replace(
                current,
                coordinator_id=owner or current.coordinator_id,
                settled_digest=current.settled_digest
                if state == "UNCERTAIN"
                else _hash(current.settled_digest, checksum),
                active_checksum=checksum if state == "UNCERTAIN" else None,
                revision=current.revision + 1,
                binding=binding,
                prior=current.encode(self.identity)[1],
                next_ordinal=current.next_ordinal + reserve,
                succeeded=current.succeeded + (state == "SUCCEEDED"),
                failed=current.failed + (state not in ("SUCCEEDED", "UNCERTAIN")),
            )
            payload, token = updated.encode(self.identity)
            db.execute(
                "UPDATE progress SET body=?,checksum=? WHERE singleton=1",
                (payload, token),
            )
        _publish(self.witness, token)
        return updated


def open_store(
    plan: IndexedPlan,
    selection: Selection,
    directory: str | Path,
    generation: str | None,
    witness: str | Path | None,
    *,
    inspect: bool = False,
) -> Store:
    root = Path(directory).resolve()
    checkpoint = (
        Path(witness).resolve()
        if witness is not None
        else root.with_name(f".{root.name}.witness")
    )
    if selection.size != plan.count:
        raise SweepProtocolError("selection does not match plan size")
    if checkpoint.is_relative_to(root):
        raise SweepProtocolError(
            "Keep the progress witness outside the dispatch directory"
        )
    with nullcontext() if inspect else _sweep_lock(root):
        header = root / HEADER
        existing = header.exists()
        if existing:
            try:
                saved = json.loads(header.read_text())["generation"]
            except (OSError, KeyError, ValueError, TypeError) as exc:
                raise SweepManifestError("Invalid indexed dispatch header") from exc
            if generation is not None and generation != saved:
                raise SweepManifestError("Indexed dispatch generation changed")
            generation = saved
        elif (
            inspect
            or generation is not None
            or checkpoint.exists()
            or any(p.name != ".sweep.lock" for p in root.iterdir())
        ):
            raise SweepManifestError("Missing indexed dispatch header")
        else:
            checkpoint.parent.mkdir(parents=True, exist_ok=True)
            generation = uuid4().hex
        if not isinstance(generation, str) or not generation:
            raise SweepManifestError("Invalid dispatch generation")
        identity = _hash(
            "loom.indexed.dispatch.v1",
            generation,
            plan.definition_digest,
            selection.digest,
        )
        store = Store(root, checkpoint, generation, plan, selection, identity)
        if existing:
            store.verify(recover=not inspect)
        else:
            store.initialize()
        return store
