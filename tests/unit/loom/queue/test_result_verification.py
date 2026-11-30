"""Actual IO capacity and diagnostic ownership of background result audits."""

from threading import Barrier, Event

from typing import Any

import pytest

from loom.queue._phase_timing import observe_phases, phase
from loom.queue._result_verification import ResultVerifications


pytestmark = pytest.mark.unit


def test_one_producer_snapshot_settles_peers_and_skips_a_retried_claim(tmp_path):
    from types import SimpleNamespace

    from loom.pipeline.status import RunStatus, StageStatus
    from loom.queue._action_result_resolution import ActionResultResolution
    from tests.unit.loom.queue.test_action_results import _store

    store = _store(tmp_path)
    owner = object.__new__(ActionResultResolution)
    owner.store = store
    claims = {}
    for node in ("fit", "score"):
        claims[node] = store.select(
            run_uri="owner", node=node, scope={"principal": "one"},
            identity={"digest": node}, attempt_id=node + "-1",
        )["claim"]
    releases = []
    authority = SimpleNamespace(release_action_producer=lambda uri, binding: releases.append(binding.attempt_id))
    observation = owner.producer_steps("owner", authority)
    assert next(observation) is None
    store.fail(claims["fit"]["claim_id"], {"code": "producer_failed"})
    retry = store.select(
        run_uri="owner", node="fit", scope={"principal": "one"},
        identity={"digest": "fit"}, attempt_id="fit-2", retry_authorized=True,
    )["claim"]
    snapshot: Any = SimpleNamespace(
        status=RunStatus.FAILED,
        stages=[SimpleNamespace(stage_name=node, status=StageStatus.FAILED) for node in claims],
    )
    with pytest.raises(StopIteration):
        observation.send(snapshot)
    assert store.claim(retry["claim_id"]) == retry
    assert store.claim(claims["score"]["claim_id"])["state"] == "failed"
    assert releases == ["score-1"]


def test_audits_have_no_backlog_and_close_retains_running_capacity():
    entered = Barrier(3)
    release = Event()
    woke = Event()
    pool = ResultVerifications(woke.set)
    calls = []

    def verify():
        calls.append(True)
        entered.wait(timeout=10)
        assert release.wait(timeout=10)

    try:
        for identity in ("first", "second", "excess", "first"):
            pool.submit(identity, "run", verify)
        entered.wait(timeout=10)
        assert len(calls) == 2
        assert not any(f.done() for f in pool._pending.values())
        pool.close()
        assert pool.running()
        pool.submit("after-close", "run", verify)
        release.set()
        # Wait for both actual workers, without manufacturing capacity on close.
        for job in tuple(pool._pending.values()):
            job.result(timeout=10)
        assert woke.wait(timeout=10)
        assert not pool.running()
        assert set(pool._pending) == {"first", "second"}
        pool.reap()
        assert not pool._pending
        assert len(calls) == 2
    finally:
        release.set()
        pool.close()


def test_worker_failure_is_reported_for_its_claim_without_mutating_parent_timings(caplog):
    woke = Event()
    parent_spans = []
    pool = ResultVerifications(woke.set)

    def verify():
        with phase("publication_inventory_hash"):
            raise OSError("unreadable companion")

    try:
        with observe_phases(parent_spans.append):
            pool.submit("failed", "run", verify)
        assert woke.wait(timeout=10)
        pool.reap()
        assert "Producer settlement failed for failed" in caplog.text
        assert "unreadable companion" in caplog.text
        assert parent_spans == []
        assert not pool.running()
    finally:
        pool.close()


@pytest.mark.parametrize("cancel", [False, True])
def test_terminal_admission_waits_for_its_unsettled_action_claim(tmp_path, cancel):
    from types import SimpleNamespace

    from loom.queue._coordinator_run_progress import (
        LocalDaemonExecutionOutcome,
        _settled_terminal_outcome,
    )
    from loom.queue.local_daemon import LocalDaemonAdmissionState
    from tests.unit.loom.queue.test_action_results import _select, _store

    store = _store(tmp_path)
    claim = _select(store)["claim"]
    terminal = LocalDaemonExecutionOutcome(
        LocalDaemonAdmissionState.CANCELLED if cancel
        else LocalDaemonAdmissionState.SUCCEEDED
    )
    execution: Any = SimpleNamespace(
        _action_resolution=SimpleNamespace(store=store),
        coordinator=SimpleNamespace(list_run_live_states=lambda uri: ()),
    )
    if cancel:
        store.detach_graph("run-a", "cancel-a")
    outcome = _settled_terminal_outcome(
        execution, "run-a", terminal,
        slurm_in_flight=False, slurm_diagnostic=None,
    )
    assert outcome.state is LocalDaemonAdmissionState.ACTIVE
    assert outcome.reason == "action result settlement remains in flight"
    store.fail(claim["claim_id"], {"code": "candidate_unavailable"})
    assert _settled_terminal_outcome(
        execution, "run-a", terminal,
        slurm_in_flight=False, slurm_diagnostic=None,
    ) == terminal


@pytest.mark.parametrize(
    "change", ["none", "cancel", "shared_cancel", "epoch", "scheduling_epoch", "authority", "retry", "corrupt", "final_cancel", "final_epoch"]
)
def test_delayed_proof_rechecks_demand_epochs_and_authority(tmp_path, monkeypatch, change):
    from types import SimpleNamespace

    from loom.queue._action_result_resolution import ActionResultResolution
    from loom.queue.errors import QueueConflictError
    from tests.unit.loom.queue.test_action_results import _select, _store

    store = _store(tmp_path)
    identity = _select(store)["claim"]["claim_id"]
    store.attach_fence(
        identity, run_uri="run-a", node="generate", attempt_id="attempt-a",
        assignment_id="assignment-a", fencing_token="fence-a",
    )
    if change == "shared_cancel":
        _select(store, "run-b")
    captured = store.claim(identity)
    entered, release, woke = Event(), Event(), Event()
    pool = ResultVerifications(woke.set)
    from threading import RLock
    from loom.queue import _phase_timing

    guard = RLock()
    daemon = SimpleNamespace(
        _result_verifications=pool, _epoch="epoch", _scheduling_epoch="schedule",
        _connection=store.connection, _state_guard=lambda: guard, _stop=Event(), _execution=object(),
    )
    resolver = object.__new__(ActionResultResolution)
    resolver.daemon, resolver.store, resolver.execution = daemon, store, daemon._execution
    diagnostics = []
    monkeypatch.setenv("LOOM_QUALIFICATION_TIMINGS", "all")
    monkeypatch.setattr(_phase_timing, "log_phases", diagnostics.append)
    checked = []

    def check_authority(claim, result, *, snapshot=None):
        if snapshot is not None:
            return {}
        checked.append(claim["claim_id"])
        if change == "final_cancel":
            store.detach_graph("run-a", "cancel-a")
        elif change == "final_epoch":
            daemon._scheduling_epoch = "successor"
        if change == "authority":
            raise QueueConflictError("action candidate original authority changed")
        return {}

    monkeypatch.setattr(resolver, "_checked_result_outputs", check_authority)

    def verify(outputs):
        entered.set()
        assert release.wait(timeout=10)
        if change == "corrupt":
            raise OSError("companion became unreadable")

    try:
        from loom.pipeline.status import StageStatus
        monkeypatch.setattr(resolver, "_verify_artifacts", verify)
        stage = SimpleNamespace(stage_name="generate", status=StageStatus.SUCCEEDED, artifact_facts=[],
                                latest_commit=SimpleNamespace(to_dict=lambda: {"attempt_id": "attempt-a"}))
        snapshot: Any = SimpleNamespace(stages=[stage], status=None)
        resolver._observe_result(captured, None, snapshot)
        worker = pool._pending[identity]
        assert entered.wait(timeout=10)
        if change in {"cancel", "shared_cancel"}:
            store.detach_graph("run-a", "cancel-a")
        elif change == "epoch":
            daemon._epoch = "successor"
        elif change == "scheduling_epoch":
            daemon._scheduling_epoch = "successor"
        elif change == "retry":
            store.fail(identity, {"code": "producer_failed"})
            retry = store.select(
                run_uri="run-a", node="generate", scope={"principal": "one"},
                identity={"digest": "a" * 64}, attempt_id="attempt-b",
                retry_authorized=True,
            )
            assert retry["decision"] == "owner"
            store.attach_fence(
                identity, run_uri="run-a", node="generate", attempt_id="attempt-b",
                assignment_id="assignment-b", fencing_token="fence-b",
            )
        release.set()
        assert woke.wait(timeout=10)
        # Commit happens on this original worker before another scheduling turn.
        worker.result(timeout=10)
        record, = [item for item in diagnostics if item["operation_id"] == identity]
        assert record["related"]["producer_run_uri"] == "run-a"
        assert sum(span["action"] == "bulk_capacity_wait" for span in record["spans"]) == 1
        assert sum(span["action"] == "action_result_settlement" for span in record["spans"]) == 1
        assert ("run", "run-a") in pool.bulk.ready_scopes() or change in {
            "cancel", "epoch", "scheduling_epoch", "retry",
        }
        completion, = [span for item in diagnostics if item["operation_id"] == identity
                       for span in item["spans"] if span["action"] == "action_result_completion_apply"]
        assert completion["outcome"] == "complete"
        assert completion["elapsed_nanoseconds"] >= 0
        current = store.claim(identity)
        if change in {"none", "shared_cancel"}:
            assert current["state"] == "succeeded"
            assert current["result_json"] is not None
            assert checked == [identity]
        else:
            assert current["result_json"] is None
            assert current["state"] == {
                "cancel": "settling", "epoch": "owned",
                "scheduling_epoch": "owned", "authority": "failed",
                "retry": "owned", "corrupt": "failed",
                "final_epoch": "owned", "final_cancel": "settling",
            }[change]
            assert checked == ([identity] if change in {"authority", "final_cancel", "final_epoch"} else [])
        # Completion consumption cannot publish a second time.
        observed = len(diagnostics)
        pool.reap()
        assert len(diagnostics) == observed
        assert store.claim(identity) == current
    finally:
        release.set()
        pool.close()


def test_report_and_result_consumers_share_actual_io_capacity():
    entered = Barrier(3)
    release = Event()
    pool = ResultVerifications(lambda: None)

    def blocked(*args):
        entered.wait(timeout=10)
        assert release.wait(timeout=10)
        return "hydrated"

    def verify(*args) -> None:
        blocked(*args)

    try:
        report = pool.bulk.submit("preparation", "report_hydration", blocked)
        assert report is not None
        pool.submit("producer", "run", verify)
        entered.wait(timeout=10)
        assert pool.bulk.submit("excess-report", "report_hydration", blocked) is None
        pool.submit("excess-producer", "run", verify)
        release.set()
        assert report.result(timeout=10) == "hydrated"
        for job in tuple(pool._pending.values()):
            job.result(timeout=10)
        assert set(pool._pending) == {"producer"}
        pool.reap()
        assert not pool.running()
    finally:
        release.set()
        pool.close()



def test_fair_waiter_survives_skipped_owner_visits_and_new_work_cannot_overtake():
    from loom.queue._bulk_operations import BulkOperations

    pool = BulkOperations(lambda: None)
    entered = Barrier(3)
    release = Event()

    def occupy():
        entered.wait(timeout=10)
        assert release.wait(timeout=10)

    def offer(name):
        with pool.offering(("owner", name)):
            return pool.submit(name, "audit", lambda: name)

    try:
        running = [pool.submit(str(index), "occupied", occupy) for index in range(2)]
        entered.wait(timeout=10)
        assert offer("older") is None
        assert offer("later") is None
        release.set()
        for future in running:
            assert future is not None
            future.result(timeout=10)
        # Later work is revisited repeatedly while the older owner's scan is elsewhere.
        for _ in range(8):
            assert offer("later") is None
            with pool.offering(("owner", "unrelated")):
                pass
        older = offer("older")
        assert older is not None and older.result(timeout=10) == "older"
        assert offer("older") is None  # A new operation cannot jump the later waiter.
        later = offer("later")
        assert later is not None and later.result(timeout=10) == "later"
    finally:
        release.set()
        pool.close()


def test_owner_withdrawal_removes_waiter_without_retaining_payload_or_running_it():
    import gc
    import weakref
    from loom.queue._bulk_operations import BulkOperations

    class Payload:
        pass

    pool = BulkOperations(lambda: None)
    entered = Barrier(3)
    release = Event()
    calls = []

    def occupy():
        entered.wait(timeout=10)
        assert release.wait(timeout=10)

    try:
        running = [pool.submit(str(index), "occupied", occupy) for index in range(2)]
        entered.wait(timeout=10)
        payload = Payload()
        reference = weakref.ref(payload)
        with pool.offering(("preparation", "cancelled")):
            assert pool.submit("cancelled", "capture", calls.append, payload) is None
        del payload
        gc.collect()
        assert reference() is None
        # Visiting the cancelled owner offers no IO and withdraws its old ticket.
        with pool.offering(("preparation", "cancelled")):
            pass
        release.set()
        for future in running:
            assert future is not None
            future.result(timeout=10)
        with pool.offering(("preparation", "live")):
            live = pool.submit("live", "capture", calls.append, "live")
        assert live is not None
        live.result(timeout=10)
        assert calls == ["live"]
    finally:
        release.set()
        pool.close()


def test_retired_run_waiter_does_not_block_other_owner_or_free_running_io():
    from loom.queue._bulk_operations import BulkOperations

    pool = BulkOperations(lambda: None)
    entered = Barrier(3)
    release = Event()
    calls = []

    def occupy():
        entered.wait(timeout=10)
        assert release.wait(timeout=10)

    try:
        running = [pool.submit(str(index), "occupied", occupy) for index in range(2)]
        entered.wait(timeout=10)
        with pool.offering(("run", "retired")):
            assert pool.submit("retired", "reuse", calls.append, "retired") is None
        with pool.offering(("preparation", "live")):
            assert pool.submit("live", "capture", calls.append, "live") is None
        pool.retain(("run",), set())
        assert pool.running()
        with pool.offering(("preparation", "live")):
            assert pool.submit("live", "capture", calls.append, "live") is None
        release.set()
        for future in running:
            assert future is not None
            future.result(timeout=10)
        with pool.offering(("preparation", "live")):
            future = pool.submit("live", "capture", calls.append, "live")
        assert future is not None
        future.result(timeout=10)
        assert calls == ["live"]
    finally:
        release.set()
        pool.close()


def test_dispatch_scan_withdraws_unselected_work_but_preserves_unvisited_run():
    from loom.queue._bulk_operations import BulkOperations

    pool = BulkOperations(lambda: None)
    entered = Barrier(3)
    release = Event()
    unavailable = ("dispatch", "run-a", "stage-a", "execution")
    waiting_context = ("dispatch", "run-b", "stage-b", "execution")

    def occupy():
        entered.wait(timeout=10)
        assert release.wait(timeout=10)

    try:
        running = [pool.submit(str(index), "occupied", occupy) for index in range(2)]
        entered.wait(timeout=10)
        for scope in (unavailable, waiting_context):
            with pool.offering(scope):
                assert pool.submit(scope[2], "request", lambda: None) is None
        # Only run-a has a prepared context. Its current capacity scan selects
        # no candidate; run-b has not had an opportunity to refresh its waiter.
        with pool.visiting({("dispatch", "run-a")}):
            pass
        assert pool.scopes(("dispatch",)) == {waiting_context}
        release.set()
        for future in running:
            assert future is not None
            future.result(timeout=10)
        with pool.visiting({("dispatch", "run-b")}):
            with pool.offering(waiting_context):
                future = pool.submit("stage-b", "request", lambda: "prepared")
        assert future is not None and future.result(timeout=10) == "prepared"
        assert pool.scopes(("dispatch",)) == set()
    finally:
        release.set()
        pool.close()


@pytest.mark.parametrize("work_seconds", [0.0, 4.0])
def test_bulk_timing_separates_original_capacity_wait_from_worker_execution(monkeypatch, work_seconds):
    from loom.queue import _bulk_operations as bulk_module, _phase_timing as timing

    clock = [0.0]
    records = []
    monkeypatch.setattr(bulk_module, "monotonic", lambda: clock[0])
    monkeypatch.setattr(timing, "monotonic", lambda: clock[0])
    monkeypatch.setattr(timing, "log_phases", records.append)
    monkeypatch.setattr(timing, "_operation_samples", iter([1] * 10))
    pool = bulk_module.BulkOperations(lambda: None)
    entered = Barrier(3)
    release = Event()
    parent = []

    def occupy():
        entered.wait(timeout=10)
        assert release.wait(timeout=10)

    def work():
        clock[0] = 3.0 + work_seconds
        return "verified"

    try:
        running = [pool.submit(str(index), "occupied", occupy) for index in range(2)]
        entered.wait(timeout=10)
        with pool.offering(("run", "measured")):
            assert pool.submit("measured", "audit", work) is None
        clock[0] = 3.0
        release.set()
        for future in running:
            assert future is not None
            future.result(timeout=10)
        with observe_phases(parent.append), pool.offering(("run", "measured")):
            future = pool.submit("measured", "audit", work)
        assert future is not None and future.result(timeout=10) == "verified"
        report, = [record for record in records if record["operation_id"] == "measured"]
        spans = {span["action"]: span for span in report["spans"]}
        assert spans["bulk_capacity_wait"]["elapsed_nanoseconds"] == 3_000_000_000
        assert spans["audit"]["elapsed_nanoseconds"] == round(work_seconds * 1_000_000_000)
        assert parent == []
    finally:
        release.set()
        pool.close()


def test_bulk_backlog_retains_one_window_of_fifo_positions():
    from loom.queue._bulk_operations import BulkOperations

    pool = BulkOperations(lambda: None)
    release = Event()
    try:
        for name in ("a", "b"):
            assert pool.submit(name, "occupied", release.wait, 10) is not None
        for index in range(257):
            with pool.offering(("preparation", str(index))):
                assert pool.submit(str(index), "read", lambda: None) is None
        assert len(pool.scopes(("preparation",))) == 256
        assert ("preparation", "256") not in pool.scopes(("preparation",))
        pool.discard(("preparation", "0"))
        with pool.offering(("preparation", "256")):
            assert pool.submit("256", "read", lambda: None) is None
        assert ("preparation", "256") in pool.scopes(("preparation",))
    finally:
        release.set()
        pool.close()

def test_mixed_backlog_gives_each_class_a_worker_and_rotates_forward_work():
    from loom.queue._bulk_operations import BulkOperations

    pool = BulkOperations(lambda: None)
    gates = [Event() for _ in range(5)]

    def offer(name, action, gate, *, producer=None, handoff=False):
        with pool.offering(("preparation" if handoff else "run", name), handoff=handoff):
            return pool.submit(name, action, gate.wait, 10, settlement_run=producer)

    try:
        first = offer("one", "reuse", gates[0])
        second = offer("two", "reuse", gates[1])
        assert first is not None and second is not None
        assert offer("three", "reuse", gates[2]) is None
        # The parent's durable child link becomes visible on its next visit.
        with pool.offering(("preparation", "parent")):
            assert pool.submit("parent", "publish", gates[2].wait, 10) is None
        assert offer("parent", "publish", gates[2], handoff=True) is None
        assert offer("a", "settle", gates[3], producer="a") is None
        assert offer("b", "settle", gates[4], producer="b") is None

        gates[0].set()
        assert first.result(timeout=10)
        assert offer("three", "reuse", gates[2]) is None
        assert offer("parent", "publish", gates[2], handoff=True) is None
        settlement = offer("a", "settle", gates[3], producer="a")
        assert settlement is not None
        gates[1].set()
        assert second.result(timeout=10)
        assert offer("b", "settle", gates[4], producer="b") is None
        assert offer("three", "reuse", gates[2]) is None
        parent = offer("parent", "publish", gates[2], handoff=True)
        assert parent is not None
        gates[2].set()
        assert parent.result(timeout=10)
        assert offer("next-parent", "publish", gates[2], handoff=True) is None
        reuse = offer("three", "reuse", gates[2])
        assert reuse is not None and reuse.result(timeout=10)
        with pool.offering(("preparation", "next-parent")):
            pass
        # The remaining settlement borrows the second slot immediately.
        peer = offer("b", "settle", gates[4], producer="b")
        assert peer is not None
    finally:
        for gate in gates:
            gate.set()
        pool.close()


def test_settlement_rotates_by_producer_and_keeps_each_runs_claim_order():
    from loom.queue._bulk_operations import BulkOperations

    pool = BulkOperations(lambda: None)
    held, first = Event(), Event()
    calls = []
    claims = {"a": ["a1", "a2", "a3"], "b": ["b1", "b2"], "c": ["c1"]}

    def visit(run):
        with pool.offering(("run", run)):
            for identity in tuple(claims[run]):
                future = pool.submit(identity, "settle", calls.append, identity, settlement_run=run)
                if future is not None:
                    future.result(timeout=10)
                    claims[run].remove(identity)

    try:
        assert pool.submit("other", "reuse", held.wait, 10) is not None
        initial = pool.submit("first", "reuse", first.wait, 10)
        assert initial is not None
        for run in claims:
            visit(run)
        first.set()
        initial.result(timeout=10)
        for _ in range(3):
            for run in claims:
                visit(run)
        assert calls == ["a1", "b1", "c1", "a2", "b2", "a3"]
    finally:
        held.set()
        first.set()
        pool.close()


def test_full_window_admits_competing_class_and_another_producer():
    from loom.queue._bulk_operations import BulkOperations

    pool = BulkOperations(lambda: None)
    release = Event()
    try:
        jobs = [pool.submit(str(i), "held", release.wait, 10) for i in range(2)]
        with pool.offering(("run", "many")):
            for n in range(256):
                assert pool.submit(str(n), "settle", lambda: None, settlement_run="many") is None
        for owner, producer in [("peer", "peer"), ("forward", None)]:
            with pool.offering(("run", owner)):
                assert pool.submit(owner, "work", lambda: None, settlement_run=producer) is None
        release.set()
        for job in jobs:
            assert job is not None and job.result(timeout=10)
        assert set(pool.ready_scopes()) == {("run", "many"), ("run", "forward")}
        with pool.offering(("run", "many"), across_turns=set()):
            start = pool.submit("0", "settle", lambda: None, settlement_run="many")
            assert start is not None
            start.result(timeout=10)
        assert ("run", "peer") in pool.ready_scopes()
    finally:
        release.set()
        pool.close()


def test_report_wait_before_memory_credit_is_visible_and_does_not_block_publisher(monkeypatch):
    from loom.queue import _bulk_operations as bulk_module, _phase_timing as timing

    clock = [1.0]
    records = []
    monkeypatch.setattr(bulk_module, "monotonic", lambda: clock[0])
    monkeypatch.setattr(timing, "log_phases", records.append)
    pool = bulk_module.BulkOperations(lambda: None, report_capacity=lambda: clock[0] >= 8.0)
    scope = ("preparation", "parent")

    def report():
        with pool.offering(scope, handoff=True):
            return pool.submit("parent", "preparation_report_hydration", lambda: "report", child_admission_id="child")

    try:
        assert report() is None and scope in pool.scopes(("preparation",))
        assert scope not in pool.ready_scopes()
        with pool.offering(("preparation", "publisher"), handoff=True):
            job = pool.submit("publisher", "preparation_target_publication", lambda: "published")
            assert job is not None and job.result(timeout=10) == "published"
        clock[0] = 8.0
        assert scope in pool.ready_scopes()
        hydration = report()
        assert hydration is not None and hydration.result(timeout=10) == "report"
        measured, = [record for record in records if record["operation_id"] == "parent"]
        waits = {s["action"]: s["elapsed_nanoseconds"] for s in measured["spans"]}
        assert waits["bulk_capacity_wait"] == 7_000_000_000
        assert waits["bulk_worker_dispatch"] == 0
        assert measured["related"]["child_admission_id"] == "child"
    finally:
        pool.close()
