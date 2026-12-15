"""Native action ownership survives races, cancellation and coordinator reopen."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
import sqlite3
from threading import Barrier

import pytest

from loom.queue._action_results import ActionResults, initialize_action_results
from loom.queue.errors import QueueConflictError


def _store(tmp_path: Path) -> ActionResults:
    path = tmp_path / "actions.sqlite"
    if not path.exists():
        with sqlite3.connect(path) as conn:
            initialize_action_results(conn)

    @contextmanager
    def connection():
        with sqlite3.connect(path) as conn:
            conn.row_factory = sqlite3.Row
            yield conn

    return ActionResults(connection)


def _select(store, run="run-a", node="generate", *, principal="one", key="a"):
    return store.select(
        run_uri=run,
        node=node,
        scope={"principal": principal},
        identity={"digest": key * 64},
    )


def _publish(store, claim):
    store.attach_fence(
        claim,
        run_uri="run-a",
        node="generate",
        attempt_id="attempt-a",
        assignment_id="assignment-a",
        fencing_token="fence-a",
    )
    result = {"commit": "original-commit", "artifact": "original-artifact"}
    store.publish(
        claim,
        result=result,
        expected_revision=store.claim(claim)["revision"],
        attempt_id="attempt-a",
        assignment_id="assignment-a",
        fencing_token="fence-a",
    )
    return result


def test_authority_grant_uses_selected_attempt_and_reopens_only_unresolved_stage(tmp_path):
    from types import SimpleNamespace

    from loom.pipeline.stores.authority import ExecutionFence
    from loom.queue._action_result_resolution import ActionResultResolution

    store = _store(tmp_path)
    claim = _select(store)["claim"]
    assert _select(store, "consumer")["decision"] == "wait"
    reads = []

    def open_run(uri):
        reads.append(uri)
        return SimpleNamespace(stages=[SimpleNamespace(
            stage_name="generate", attempts=[SimpleNamespace(attempt_id=name) for name in ("from-authority", "other")]
        )])

    resolver = object.__new__(ActionResultResolution)
    resolver.store = store
    resolver.execution = SimpleNamespace(_authority_store=lambda uri: SimpleNamespace(open_run=open_run))
    fence = ExecutionFence("assignment", "from-authority", "fence")
    resolver.attach_fence("consumer", fence)
    assert reads == []
    assert store.claim(claim["claim_id"])["assignment_id"] is None
    resolver.attach_fence("run-a", fence)
    assert reads == ["run-a"]
    assert store.claim(claim["claim_id"])["assignment_id"] == "assignment"
    resolver.attach_fence("run-a", fence)
    assert reads == ["run-a"]
    with pytest.raises(QueueConflictError, match="producer fence conflicts"):
        resolver.attach_fence("run-a", ExecutionFence("successor", "other", "different"))
    assert reads == ["run-a", "run-a"]


def test_racing_demands_have_one_producer_and_reopen_retains_it(tmp_path):
    store = _store(tmp_path)
    barrier = Barrier(2)

    def select(run):
        barrier.wait()
        return _select(store, run)

    with ThreadPoolExecutor(max_workers=2) as pool:
        selections = tuple(pool.map(select, ("run-a", "run-b")))
    assert {selection["decision"] for selection in selections} == {"owner", "wait"}
    assert len({selection["claim"]["claim_id"] for selection in selections}) == 1
    reopened = _store(tmp_path)
    for run, original in zip(("run-a", "run-b"), selections, strict=True):
        assert _select(reopened, run) == original
    assert _select(reopened, "run-c", principal="two")["decision"] == "owner"
    assert _select(reopened, "run-d", key="b")["decision"] == "owner"


def test_cancel_creator_retains_shared_producer_until_final_demand(tmp_path):
    store = _store(tmp_path)
    claim = _select(store)["claim"]["claim_id"]
    assert _select(store, "run-b")["decision"] == "wait"
    assert store.detach_graph("run-a", "cancel-a") == ()
    assert _store(tmp_path).producer_needed("run-a", "generate")
    assert store.needed_producer_nodes("run-a") == {"generate"}
    assert store.needed_producer_nodes("run-b") == set()
    (settling,) = store.detach_graph("run-b", "cancel-b")
    assert settling["claim_id"] == claim
    assert settling["state"] == "settling"
    assert not store.producer_needed("run-a", "generate")
    assert not store.needed_producer_nodes("run-a")
    assert store.detach_graph("run-b", "cancel-b") == (settling,)
    with pytest.raises(QueueConflictError, match="cancelled graph"):
        _select(store, "run-b")
    assert _select(store, "run-c")["decision"] == "failed"


def test_binding_keeps_original_result_and_rejects_cancel_during_verification(tmp_path):
    store = _store(tmp_path)
    claim = _select(store)["claim"]["claim_id"]
    result = _publish(store, claim)
    candidate = _select(store, "run-b")["claim"]
    assert store.verification_demand_current("run-b", "generate", claim, candidate["revision"])
    assert not store.verification_demand_current("run-b", "generate", claim, candidate["revision"] - 1)
    binding = store.bind(
        run_uri="run-b",
        node="generate",
        claim_id=claim,
        expected_revision=candidate["revision"],
        result=result,
        verification={"verdict": "verified"},
    )
    assert binding["origin_run_uri"] == "run-a"
    assert binding["result"] == result
    assert _select(_store(tmp_path), "run-b")["binding"] == binding
    assert not store.verification_demand_current("run-b", "generate", claim, candidate["revision"])
    _select(store, "run-c")
    assert store.verification_demand_current("run-c", "generate", claim, candidate["revision"])
    store.detach_graph("run-c", "cancel-c")
    assert not store.verification_demand_current("run-c", "generate", claim, candidate["revision"])
    with pytest.raises(QueueConflictError, match="no longer live"):
        store.bind(
            run_uri="run-c",
            node="generate",
            claim_id=claim,
            expected_revision=candidate["revision"],
            result=result,
            verification={"verdict": "verified"},
        )
    assert store.claim(claim)["state"] == "succeeded"


def test_stale_fence_cannot_publish_and_failed_producer_is_not_a_miss(tmp_path):
    store = _store(tmp_path)
    claim = _select(store)["claim"]["claim_id"]
    _publish(store, claim)
    with pytest.raises(QueueConflictError, match="fence conflicts"):
        store.publish(
            claim,
            result={"commit": "stale"},
            expected_revision=store.claim(claim)["revision"],
            attempt_id="attempt-a",
            assignment_id="assignment-a",
            fencing_token="stale",
        )
    other = _select(store, "run-failed", key="b")["claim"]["claim_id"]
    store.fail(other, {"code": "producer_failed"})
    selected = _select(_store(tmp_path), "run-waiter", key="b")
    assert selected["decision"] == "failed"
    assert selected["claim"]["owner_run_uri"] == "run-failed"


def test_only_authorized_owner_retry_reopens_failure_and_stale_observer_cannot_fail_it(
    tmp_path,
):
    store = _store(tmp_path)
    selected = store.select(
        run_uri="owner",
        node="fit",
        scope={},
        identity={"digest": "same"},
        attempt_id="fit-1",
    )
    claim = selected["claim"]
    store.fail(
        claim["claim_id"],
        {"code": "producer_failed"},
        expected_revision=claim["revision"],
    )
    assert (
        store.select(
            run_uri="owner",
            node="fit",
            scope={},
            identity={"digest": "same"},
            attempt_id="fit-2",
        )["decision"]
        == "failed"
    )
    retry = store.select(
        run_uri="owner",
        node="fit",
        scope={},
        identity={"digest": "same"},
        attempt_id="fit-2",
        retry_authorized=True,
    )
    assert retry["decision"] == "owner"
    assert retry["claim"]["claim_id"] == claim["claim_id"]
    store.fail(
        claim["claim_id"],
        {"code": "old_attempt_failure"},
        expected_revision=claim["revision"],
    )
    assert store.claim(claim["claim_id"])["state"] == "owned"
    store.attach_fence(
        claim["claim_id"],
        run_uri="owner",
        node="fit",
        attempt_id="fit-2",
        assignment_id="assignment-2",
        fencing_token="fence-2",
    )
    with pytest.raises(QueueConflictError, match="fence conflicts"):
        store.publish(
            claim["claim_id"],
            result={"commit": "old"},
            expected_revision=claim["revision"],
            attempt_id="fit-1",
            assignment_id="assignment-1",
            fencing_token="fence-1",
        )


def test_delayed_verified_result_cannot_publish_after_final_demand_detaches(tmp_path):
    store = _store(tmp_path)
    claim_id = _select(store)["claim"]["claim_id"]
    fence = dict(attempt_id="attempt-a", assignment_id="assignment-a", fencing_token="fence-a")
    store.attach_fence(claim_id, run_uri="run-a", node="generate", **fence)
    verified_revision = store.claim(claim_id)["revision"]
    result = {"commit": "original", "artifact": "checked"}
    store.detach_graph("run-a", "cancel-a")
    current = store.claim(claim_id)
    assert current["revision"] != verified_revision
    with pytest.raises(QueueConflictError, match="revision changed"):
        _store(tmp_path).publish(claim_id, result=result,
                                expected_revision=verified_revision, **fence)
    assert store.claim(claim_id) == current


def test_verified_publication_replays_original_revision_but_not_changed_result(tmp_path):
    store = _store(tmp_path)
    claim_id = _select(store)["claim"]["claim_id"]
    fence = dict(attempt_id="attempt-a", assignment_id="assignment-a", fencing_token="fence-a")
    store.attach_fence(claim_id, run_uri="run-a", node="generate", **fence)
    verified_revision = store.claim(claim_id)["revision"]
    result = {"commit": "original", "artifact": "checked"}
    store.publish(claim_id, result=result, expected_revision=verified_revision, **fence)
    published = store.claim(claim_id)
    assert published["revision"] > verified_revision
    _store(tmp_path).publish(claim_id, result=result, expected_revision=verified_revision, **fence)
    assert store.claim(claim_id) == published
    with pytest.raises(QueueConflictError, match="immutable action result"):
        store.publish(claim_id, result={"commit": "different"},
                      expected_revision=verified_revision, **fence)


def test_launchable_page_reads_one_snapshot_and_preserves_shared_demand(tmp_path):
    from types import SimpleNamespace
    from loom.queue._action_results import action_attempt_cancelled, launchable_page

    store = _store(tmp_path)
    _select(store)
    _select(store, run="peer")
    with store.connection() as conn:
        conn.execute("CREATE TABLE managed_admissions(admission_id TEXT PRIMARY KEY, "
                     "run_uri TEXT, state TEXT, cancellation_operation_id TEXT)")
        rows = [
            ("owner", "run-a", "WAITING", "cancel"), ("peer", "peer", "ACTIVE", None),
            ("stopped", "stop", "WAITING", "cancel"), ("historical", "done", "SUCCEEDED", None),
        ]
        conn.executemany("INSERT INTO managed_admissions VALUES (?,?,?,?)", rows)
        conn.execute("UPDATE action_claims SET attempt_id='attempt-a'")
        conn.commit()
        work = tuple(SimpleNamespace(admission_id=key, run_uri=uri, attempt_id="attempt-a")
                     for key, uri, _, _ in rows)
        statements = []
        conn.set_trace_callback(statements.append)
        assert launchable_page(conn, work * 32) == (work[0], work[1]) * 32
        conn.set_trace_callback(None)
        assert sum(s.startswith("SELECT") for s in statements) == 3
        assert not conn.in_transaction
        assert [action_attempt_cancelled(conn, r.run_uri, r.attempt_id) for r in work[:3]] == [False, False, True]
        # The exact reservation-time read observes cancellation after the advisory page.
        conn.execute("UPDATE action_demands SET state='detached'")
        conn.commit()
        assert action_attempt_cancelled(conn, "run-a", "attempt-a")
        assert launchable_page(conn, work) == (work[1],)
        conn.execute("UPDATE action_claims SET state='settling'")
        conn.commit()
        assert launchable_page(conn, work) == (work[1],)
