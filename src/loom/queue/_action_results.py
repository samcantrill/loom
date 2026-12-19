"""Durable action claims and graph demands in the native coordinator store.

This owner performs bounded database mutations only. Authority reads, artifact
hashing, installed verification and process control belong to its caller and are
joined through retained claim revisions and original producer identities.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager, contextmanager
import json
import sqlite3
from typing import TYPE_CHECKING, Any, Iterator
from uuid import uuid4

from loom.fingerprints import hash_mapping
from loom.serialization import PlainData, stable_json_bytes

from .errors import QueueConflictError


if TYPE_CHECKING:
    from loom.pipeline.orchestration import StageWorkRecord


def initialize_action_results(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE action_claims (
        claim_id TEXT PRIMARY KEY, scope_key TEXT NOT NULL,
        execution_key TEXT NOT NULL, scope_json TEXT NOT NULL,
        identity_json TEXT NOT NULL, owner_run_uri TEXT NOT NULL,
        owner_node TEXT NOT NULL, attempt_id TEXT, assignment_id TEXT,
        fencing_token TEXT, state TEXT NOT NULL, revision INTEGER NOT NULL,
        result_json TEXT, failure_json TEXT,
        UNIQUE(scope_key, execution_key))""")
    conn.execute("""CREATE TABLE action_demands (
        run_uri TEXT NOT NULL, node TEXT NOT NULL,
        claim_id TEXT NOT NULL REFERENCES action_claims(claim_id),
        state TEXT NOT NULL, binding_json TEXT,
        PRIMARY KEY(run_uri, node))""")
    conn.execute("CREATE INDEX action_demands_claim ON action_demands(claim_id, state)")
    conn.execute("""CREATE TABLE action_graph_cancellations (
        run_uri TEXT PRIMARY KEY, operation_id TEXT NOT NULL)""")


def ensure_attempt_lookup_indexes(conn: sqlite3.Connection) -> None:
    """Index exact attempt and graph lookups used by submit-agent polls and reservation checks."""
    conn.execute("CREATE INDEX IF NOT EXISTS action_claims_by_owner_attempt "
                 "ON action_claims(owner_run_uri, attempt_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS managed_admissions_by_run_uri "
                 "ON managed_admissions(run_uri)")


class ActionResults:
    """One store/principal/installation-scoped native selection owner."""

    def __init__(
        self, connection: Callable[[], AbstractContextManager[sqlite3.Connection]]
    ):
        self.connection = connection

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.commit()
            except BaseException:
                conn.rollback()
                raise

    def select(
        self,
        *,
        run_uri: str,
        node: str,
        scope: Mapping[str, PlainData],
        identity: Mapping[str, PlainData],
        attempt_id: str | None = None,
        retry_authorized: bool = False,
    ) -> dict[str, Any]:
        scope_key, execution_key = hash_mapping(scope), identity["digest"]
        with self.transaction() as conn:
            if conn.execute(
                "SELECT 1 FROM action_graph_cancellations WHERE run_uri = ?", (run_uri,)
            ).fetchone():
                raise QueueConflictError("cancelled graph cannot attach action demand")
            demand = conn.execute(
                "SELECT * FROM action_demands WHERE run_uri = ? AND node = ?",
                (run_uri, node),
            ).fetchone()
            if demand is not None:
                claim = _claim(conn, demand["claim_id"])
                if (
                    claim["scope_key"] != scope_key
                    or claim["execution_key"] != execution_key
                ):
                    raise QueueConflictError(
                        "retained action demand identity conflicts"
                    )
                if (
                    retry_authorized
                    and claim["state"] in {"failed", "cancelled"}
                    and (claim["owner_run_uri"], claim["owner_node"]) == (run_uri, node)
                ):
                    if attempt_id is None or attempt_id == claim["attempt_id"]:
                        raise QueueConflictError(
                            "action retry requires a new authorized attempt"
                        )
                    conn.execute(
                        "UPDATE action_claims SET state = 'owned', attempt_id = ?, assignment_id = NULL, fencing_token = NULL, failure_json = NULL, revision = revision + 1 WHERE claim_id = ?",
                        (attempt_id, claim["claim_id"]),
                    )
                    conn.execute(
                        "UPDATE action_demands SET state = 'live' WHERE run_uri = ? AND node = ?",
                        (run_uri, node),
                    )
                    claim = _claim(conn, claim["claim_id"])
                    demand = {"state": "live", "binding_json": None}
                elif (
                    retry_authorized
                    and demand["state"] in {"failed", "detached"}
                    and claim["state"] in {"owned", "succeeded"}
                ):
                    conn.execute(
                        "UPDATE action_demands SET state = 'live' WHERE run_uri = ? AND node = ?",
                        (run_uri, node),
                    )
                    demand = {"state": "live", "binding_json": None}
                return _selection(claim, demand, run_uri, node)
            row = conn.execute(
                "SELECT * FROM action_claims WHERE scope_key = ? AND execution_key = ?",
                (scope_key, execution_key),
            ).fetchone()
            if row is None:
                claim_id = uuid4().hex
                conn.execute(
                    "INSERT INTO action_claims VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, 'owned', 1, NULL, NULL)",
                    (
                        claim_id,
                        scope_key,
                        execution_key,
                        _json(scope),
                        _json(identity),
                        run_uri,
                        node,
                        attempt_id,
                    ),
                )
                row = _claim(conn, claim_id)
            else:
                row = dict(row)
            state = (
                "failed"
                if row["state"] in {"failed", "settling", "cancelled"}
                else "live"
            )
            conn.execute(
                "INSERT INTO action_demands VALUES (?, ?, ?, ?, NULL)",
                (run_uri, node, row["claim_id"], state),
            )
            demand = {"state": state, "binding_json": None}
            return _selection(row, demand, run_uri, node)

    def claim(self, claim_id: str) -> dict[str, Any]:
        with self.connection() as conn:
            return _claim(conn, claim_id)

    def verification_demand_current(
        self, run_uri: str, node: str, claim_id: str, claim_revision: int
    ) -> bool:
        """Check the live demand before waiting on an already-selected verifier."""
        with self.connection() as conn:
            return conn.execute(
                "SELECT 1 FROM action_demands d JOIN action_claims c "
                "ON d.claim_id = c.claim_id WHERE d.run_uri = ? AND d.node = ? "
                "AND d.state = 'live' AND c.claim_id = ? AND c.revision = ? "
                "AND c.state = 'succeeded' AND NOT EXISTS "
                "(SELECT 1 FROM action_graph_cancellations WHERE run_uri = ?)",
                (run_uri, node, claim_id, claim_revision, run_uri),
            ).fetchone() is not None

    def owner(self, run_uri: str, node: str) -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute(
                "SELECT * FROM action_claims WHERE owner_run_uri = ? AND owner_node = ?",
                (run_uri, node),
            ).fetchone()
            return None if row is None else dict(row)

    def attach_fence(
        self,
        claim_id: str,
        *,
        run_uri: str,
        node: str,
        attempt_id: str,
        assignment_id: str,
        fencing_token: str,
    ) -> None:
        with self.transaction() as conn:
            claim = _claim(conn, claim_id)
            if (claim["owner_run_uri"], claim["owner_node"]) != (run_uri, node):
                raise QueueConflictError("action producer identity conflicts")
            fence = (attempt_id, assignment_id, fencing_token)
            retained = tuple(
                claim[key] for key in ("attempt_id", "assignment_id", "fencing_token")
            )
            if retained == fence:
                return
            if claim["state"] != "owned" or retained not in {
                (None, None, None),
                (attempt_id, None, None),
            }:
                raise QueueConflictError("action producer fence conflicts")
            conn.execute(
                "UPDATE action_claims SET attempt_id = ?, assignment_id = ?, fencing_token = ?, revision = revision + 1 WHERE claim_id = ?",
                (*fence, claim_id),
            )

    def publish(
        self,
        claim_id: str,
        *,
        result: Mapping[str, PlainData],
        expected_revision: int,
        attempt_id: str,
        assignment_id: str,
        fencing_token: str,
    ) -> None:
        """Publish only the verified claim revision, preserving exact replay.

        Producer fencing and claim revision are checked in the same transaction.
        An already published identical result is replayable with its original
        revision; changed demand or retry ownership cannot authorize a new result.
        """
        encoded = _json(result)
        with self.transaction() as conn:
            self._publish_in(conn, _claim(conn, claim_id), encoded, expected_revision,
                             attempt_id, assignment_id, fencing_token)

    @staticmethod
    def _publish_in(
        conn: sqlite3.Connection, claim: Mapping[str, Any], encoded: str, expected_revision: int,
        attempt_id: str, assignment_id: str, fencing_token: str,
    ) -> None:
        if tuple(
            claim[key] for key in ("attempt_id", "assignment_id", "fencing_token")
        ) != (attempt_id, assignment_id, fencing_token):
            raise QueueConflictError("action result producer fence conflicts")
        if claim["result_json"] is not None:
            if claim["result_json"] != encoded:
                raise QueueConflictError("immutable action result conflicts")
            return
        if claim["revision"] != expected_revision:
            raise QueueConflictError("verified action claim revision changed before publication")
        if claim["state"] not in {"owned", "settling"}:
            raise QueueConflictError("action claim cannot publish a result")
        conn.execute(
            "UPDATE action_claims SET state = 'succeeded', result_json = ?, revision = revision + 1 WHERE claim_id = ?",
            (encoded, claim["claim_id"]),
        )

    def fail(
        self,
        claim_id: str,
        failure: Mapping[str, PlainData],
        *,
        expected_revision: int | None = None,
    ) -> None:
        with self.transaction() as conn:
            self._fail_in(conn, _claim(conn, claim_id), _json(failure), expected_revision)

    @staticmethod
    def _fail_in(
        conn: sqlite3.Connection, claim: Mapping[str, Any], encoded: str, expected_revision: int | None,
    ) -> None:
        if expected_revision is not None and claim["revision"] != expected_revision:
            return
        if claim["state"] in {"succeeded", "failed", "cancelled"}:
            return
        state = "cancelled" if claim["state"] == "settling" else "failed"
        conn.execute(
            "UPDATE action_claims SET state = ?, failure_json = ?, revision = revision + 1 WHERE claim_id = ?",
            (state, encoded, claim["claim_id"]),
        )

    def settle_verified_in(
        self, conn: sqlite3.Connection, captured: Mapping[str, Any], result: Mapping[str, PlainData],
        failure: Mapping[str, PlainData] | None,
    ) -> None:
        """Apply a completed proof only to its original durable claim and fence."""
        current = _claim(conn, captured["claim_id"])
        keys = ("revision", "owner_run_uri", "owner_node", "attempt_id", "assignment_id", "fencing_token")
        if any(current[key] != captured[key] for key in keys):
            return
        if failure is None:
            self._publish_in(conn, current, _json(result), captured["revision"],
                             captured["attempt_id"], captured["assignment_id"], captured["fencing_token"])
        else:
            self._fail_in(conn, current, _json(failure), captured["revision"])

    def bind(
        self,
        *,
        run_uri: str,
        node: str,
        claim_id: str,
        expected_revision: int,
        result: Mapping[str, PlainData],
        verification: Mapping[str, PlainData],
    ) -> dict[str, PlainData]:
        """Publish a consumer binding after external verification and rechecks."""
        with self.transaction() as conn:
            claim = _claim(conn, claim_id)
            demand = conn.execute(
                "SELECT * FROM action_demands WHERE run_uri = ? AND node = ?",
                (run_uri, node),
            ).fetchone()
            if (
                demand is None
                or demand["claim_id"] != claim_id
                or demand["state"] not in {"live", "bound"}
            ):
                raise QueueConflictError("action demand is no longer live")
            if (
                claim["state"] != "succeeded"
                or claim["revision"] != expected_revision
                or claim["result_json"] != _json(result)
            ):
                raise QueueConflictError(
                    "verified action candidate changed before binding"
                )
            binding: dict[str, PlainData] = {
                "schema_version": 1,
                "claim_id": claim_id,
                "execution_key": claim["execution_key"],
                "origin_run_uri": claim["owner_run_uri"],
                "origin_node_id": claim["owner_node"],
                "result": dict(result),
                "verification": dict(verification),
            }
            encoded = _json(binding)
            if demand["binding_json"] is not None and demand["binding_json"] != encoded:
                raise QueueConflictError("immutable consumer action binding conflicts")
            conn.execute(
                "UPDATE action_demands SET state = 'bound', binding_json = ? WHERE run_uri = ? AND node = ?",
                (encoded, run_uri, node),
            )
            return binding

    def detach_graph(
        self, run_uri: str, operation_id: str
    ) -> tuple[dict[str, Any], ...]:
        """Replay demand detachment using the native coordinator transaction."""
        with self.transaction() as conn:
            return detach_action_graph(conn, run_uri, operation_id)

    def producer_needed(self, run_uri: str, node: str) -> bool:
        with self.connection() as conn:
            return (
                conn.execute(
                    "SELECT 1 FROM action_claims c JOIN action_demands d ON d.claim_id = c.claim_id WHERE c.owner_run_uri = ? AND c.owner_node = ? AND c.state = 'owned' AND d.state = 'live' LIMIT 1",
                    (run_uri, node),
                ).fetchone()
                is not None
            )

    def needed_producer_nodes(self, run_uri: str) -> frozenset[str]:
        """Read the original producer stages that currently serve any live demand."""
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT c.owner_node FROM action_claims c WHERE c.owner_run_uri=? "
                "AND c.state='owned' AND EXISTS (SELECT 1 FROM action_demands d "
                "WHERE d.claim_id=c.claim_id AND d.state='live')", (run_uri,),
            )
            return frozenset(row[0] for row in rows)

    def producers(self, run_uri: str) -> tuple[dict[str, Any], ...]:
        with self.connection() as conn:
            return tuple(
                dict(row)
                for row in conn.execute(
                    "SELECT c.* FROM action_demands d JOIN action_claims c ON c.claim_id = d.claim_id "
                    "WHERE d.run_uri = ? AND c.owner_run_uri = d.run_uri AND c.owner_node = d.node",
                    (run_uri,),
                )
            )


def detach_action_graph(
    conn: sqlite3.Connection, run_uri: str, operation_id: str
) -> tuple[dict[str, Any], ...]:
    """Atomically detach demands with acceptance of the graph cancellation."""
    previous = conn.execute(
        "SELECT operation_id FROM action_graph_cancellations WHERE run_uri = ?",
        (run_uri,),
    ).fetchone()
    if previous is not None and previous[0] != operation_id:
        raise QueueConflictError("action graph cancellation identity conflicts")
    conn.execute(
        "INSERT OR IGNORE INTO action_graph_cancellations VALUES (?, ?)",
        (run_uri, operation_id),
    )
    ids = tuple(
        row[0]
        for row in conn.execute(
            "SELECT claim_id FROM action_demands WHERE run_uri = ?", (run_uri,)
        )
    )
    conn.execute(
        "UPDATE action_demands SET state = 'detached' WHERE run_uri = ?", (run_uri,)
    )
    settling = []
    for claim_id in ids:
        claim = _claim(conn, claim_id)
        live = conn.execute(
            "SELECT 1 FROM action_demands WHERE claim_id = ? AND state = 'live' LIMIT 1",
            (claim_id,),
        ).fetchone()
        if live is None and claim["state"] == "owned":
            conn.execute(
                "UPDATE action_claims SET state = 'settling', revision = revision + 1 WHERE claim_id = ?",
                (claim_id,),
            )
            claim = _claim(conn, claim_id)
        if claim["state"] == "settling":
            settling.append(claim)
    return tuple(settling)


def cancel_action_producer(
    conn: sqlite3.Connection, run_uri: str, attempt_id: str
) -> None:
    """Administrative containment revokes shared continuation for one attempt."""
    conn.execute(
        "UPDATE action_claims SET state = 'settling', revision = revision + 1 "
        "WHERE owner_run_uri = ? AND attempt_id = ? AND state = 'owned'",
        (run_uri, attempt_id),
    )


def action_attempt_needed(
    conn: sqlite3.Connection, run_uri: str, attempt_id: str
) -> bool:
    """Read the exact live-demand decision in the caller's launch transaction."""
    return (
        conn.execute(
            "SELECT 1 FROM action_claims c JOIN action_demands d ON d.claim_id = c.claim_id WHERE c.owner_run_uri = ? AND c.attempt_id = ? AND c.state = 'owned' AND d.state = 'live' LIMIT 1",
            (run_uri, attempt_id),
        ).fetchone()
        is not None
    )


def action_attempt_cancelled(
    conn: sqlite3.Connection, run_uri: str, attempt_id: str
) -> bool:
    """A settling claim or an unexempted graph cancellation denies launch."""
    claim = conn.execute(
        "SELECT state FROM action_claims WHERE owner_run_uri = ? AND attempt_id = ?",
        (run_uri, attempt_id),
    ).fetchone()
    cancellation = conn.execute(
        "SELECT cancellation_operation_id FROM managed_admissions WHERE run_uri = ?",
        (run_uri,),
    ).fetchone()
    cancelled = cancellation is not None and cancellation[0] is not None
    state = claim[0] if claim is not None else None
    return _denies_launch(state, cancelled, cancelled and state == "owned"
                         and action_attempt_needed(conn, run_uri, attempt_id))


def _denies_launch(claim_state: str | None, graph_cancelled: bool, live_demand: bool) -> bool:
    return claim_state in {"settling", "cancelled"} or (graph_cancelled and not live_demand)


def launchable_page(conn: sqlite3.Connection, page: tuple[StageWorkRecord, ...]) -> tuple[StageWorkRecord, ...]:
    """Read one advisory cancellation snapshot. Reservation checks again at commit."""
    if not page:
        return ()
    conn.execute("BEGIN")
    try:
        ids = json.dumps(sorted({r.admission_id for r in page}))
        owners = {row[0]: row[1] is not None for row in conn.execute(
            "SELECT admission_id, cancellation_operation_id FROM managed_admissions "
            "WHERE admission_id IN (SELECT value FROM json_each(?)) "
            "AND state NOT IN ('SUCCEEDED','FAILED','CANCELLED','BLOCKED')", (ids,),
        )}
        current = tuple(r for r in page if r.admission_id in owners)
        if not current:
            return ()
        uris = json.dumps(sorted({r.run_uri for r in current}))
        claims = {(uri, attempt): (state, claim_id) for uri, attempt, state, claim_id in conn.execute(
            "SELECT owner_run_uri, attempt_id, state, claim_id FROM action_claims "
            "WHERE owner_run_uri IN (SELECT value FROM json_each(?))", (uris,),
        )}
        needed_ids = set()
        for record in current:
            if owners[record.admission_id]:
                claim = claims.get((record.run_uri, record.attempt_id))
                if claim is not None and claim[0] == "owned":
                    needed_ids.add(claim[1])
        live = {row[0] for row in conn.execute(
            "SELECT DISTINCT claim_id FROM action_demands WHERE state='live' "
            "AND claim_id IN (SELECT value FROM json_each(?))", (json.dumps(sorted(needed_ids)),),
        )} if needed_ids else set()
        def allowed(record: StageWorkRecord) -> bool:
            state, claim_id = claims.get((record.run_uri, record.attempt_id), (None, None))
            return not _denies_launch(state, owners[record.admission_id], claim_id in live)
        return tuple(r for r in current if allowed(r))
    finally:
        conn.rollback()


def attach_action_fence(
    conn: sqlite3.Connection,
    run_uri: str,
    attempt_id: str,
    assignment_id: str,
    fencing_token: str,
    *,
    allow_settling: bool = False,
) -> None:
    """Retain an exact grant without changing ownership or reviving a settling claim."""
    row = conn.execute(
        "SELECT claim_id, state, assignment_id, fencing_token FROM action_claims WHERE owner_run_uri = ? AND attempt_id = ?",
        (run_uri, attempt_id),
    ).fetchone()
    if row is None:
        return
    if (row[2], row[3]) == (assignment_id, fencing_token):
        return
    if (row[1] != "owned" and not (allow_settling and row[1] == "settling")) or (row[2], row[3]) != (None, None):
        raise QueueConflictError("action producer fence conflicts")
    conn.execute(
        "UPDATE action_claims SET assignment_id = ?, fencing_token = ?, revision = revision + 1 WHERE claim_id = ?",
        (assignment_id, fencing_token, row[0]),
    )


def _claim(conn: sqlite3.Connection, claim_id: str) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM action_claims WHERE claim_id = ?", (claim_id,)
    ).fetchone()
    if row is None:
        raise QueueConflictError("action claim is unavailable")
    return dict(row)


def _selection(
    claim: Mapping[str, Any], demand: Mapping[str, Any], run_uri: str, node: str
) -> dict[str, Any]:
    decision = (
        "bound"
        if demand["state"] == "bound"
        else "failed"
        if demand["state"] in {"failed", "detached"}
        or claim["state"] in {"failed", "settling", "cancelled"}
        else "candidate"
        if claim["state"] == "succeeded"
        else "owner"
        if (claim["owner_run_uri"], claim["owner_node"]) == (run_uri, node)
        else "wait"
    )
    return {
        "decision": decision,
        "claim": dict(claim),
        "binding": None
        if demand["binding_json"] is None
        else json.loads(demand["binding_json"]),
    }


def _json(value: Mapping[str, PlainData]) -> str:
    return stable_json_bytes(dict(value)).decode("utf-8")
