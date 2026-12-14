"""Slow retained-input IO must not own the coordinator control path."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from typing import cast

import pytest

from loom.queue import (
    LocalDaemon, LocalDaemonAdmissionRequest, LocalDaemonAdmissionState,
    LocalDaemonConfig, LocalDaemonPrincipal, LocalDaemonRole,
)
from loom.queue.agent_sessions import AgentOfferRenewal
from loom.queue import local_daemon_execution
from tests.integration.queue.test_local_daemon_production import _persist_sleep_run
from tests.unit.loom.queue.test_agent_sessions import _offer, _policy, _register, _view


@pytest.mark.parametrize("operation", ["renew", "poll", "cancel"])
@pytest.mark.parametrize("boundary", ["context", "owner_store", "authority", "scheduling"])
def test_blocked_reconciliation_keeps_control_responsive(tmp_path, monkeypatch, operation, boundary):
    # Keep the production coordinator and stores, but drive its cycles explicitly.
    monkeypatch.setattr(LocalDaemon, "_serve", lambda self: self._stop.wait())
    root = tmp_path / "runs"
    run_uri = _persist_sleep_run(root, run_name="slow", stage_name="stage")
    config = LocalDaemonConfig(tmp_path / "coordinator", None, root, None,
                               cpu_capacity=0, agent_policy=_policy())
    LocalDaemon.initialize(config)
    daemon = LocalDaemon(config)
    daemon.start()
    entered, release = Event(), Event()
    executor = ThreadPoolExecutor(max_workers=2)
    reconciliation = None
    try:
        client = daemon.client_view(LocalDaemonPrincipal("client", LocalDaemonRole.CLIENT))
        client.submit(LocalDaemonAdmissionRequest("slow", run_uri))
        session = _register(daemon)
        offer = _view(daemon).publish_offer(
            _offer(session.session_id, session.coordinator_epoch), idempotency_key="offer"
        )
        from loom.pipeline.stores.sqlite_authority import SQLitePerRunAuthorityStore
        from loom.scheduling import SchedulingKernel

        execution = daemon._execution
        assert execution is not None
        owner, name = {
            "context": (local_daemon_execution, "load_managed_local_intent"),
            "owner_store": (execution, "open_owner_stores"),
            "authority": (SQLitePerRunAuthorityStore, "bind_coordinator_admission"),
            "scheduling": (SchedulingKernel, "decide"),
        }[boundary]
        original = getattr(owner, name)

        def blocked_load(*args, **kwargs):
            entered.set()
            assert release.wait(10), "test did not release retained-input IO"
            return original(*args, **kwargs)

        monkeypatch.setattr(owner, name, blocked_load)
        reconciliation = executor.submit(_drive_until, daemon, entered.is_set)
        assert entered.wait(2)
        if operation == "renew":
            renewal = AgentOfferRenewal(session.session_id, str(offer["offer_id"]), "availability-1", 1)
            result = executor.submit(_view(daemon).renew_offer, renewal).result(2)
            assert result["offer_id"] == offer["offer_id"]
        elif operation == "poll":
            result = executor.submit(_view(daemon).wait_for_work, session.session_id,
                                     "availability-1", sequence=1, wait_timeout_ms=1).result(2)
            assert result["result"] == "wait"
        else:
            result = executor.submit(client.cancel, "slow").result(2)
            assert result.state is LocalDaemonAdmissionState.CANCELLATION_REQUESTED
            assert result.cancellation_operation_id
        assert not release.is_set()
    finally:
        release.set()
        if reconciliation is not None:
            reconciliation.result(10)
        executor.shutdown()
        daemon.stop()


def test_state_lock_diagnostics_report_after_release_and_cannot_change_outcome():
    from threading import Lock
    from loom.queue._phase_timing import observe_phases, phase, state_lock

    lock = Lock()
    payloads = []

    def report(payload):
        assert lock.acquire(blocking=False), "diagnostics ran inside critical section"
        lock.release()
        payloads.append(payload)
        raise OSError("diagnostic sink unavailable")

    with observe_phases(report), state_lock(lock):
        with phase("short_transition"):
            assert payloads == []
    assert len(payloads) == 1
    assert {span["action"] for span in payloads[0]["spans"]} == {
        "coordinator_state_lock_wait", "coordinator_state_lock_hold", "short_transition"
    }


def _drive_until(daemon, predicate):
    from time import monotonic

    deadline = monotonic() + 5
    while not predicate():
        observed = daemon._wake.snapshot()
        daemon.reconcile_once()
        if predicate():
            return
        remaining = deadline - monotonic()
        assert remaining > 0, "reconciliation made no progress"
        daemon._wake.wait_for_change(observed, min(remaining, daemon.config.poll_interval_seconds))


@pytest.mark.parametrize("saturated", [False, True])
def test_blocked_admissions_preserve_bounded_capacity_and_peer_progress(tmp_path, monkeypatch, saturated):
    monkeypatch.setattr(LocalDaemon, "_serve", lambda self: self._stop.wait())
    root = tmp_path / "runs"
    uris = [_persist_sleep_run(root, run_name=f"run-{i}", stage_name="stage") for i in range(3)]
    config = LocalDaemonConfig(tmp_path / "coordinator", None, root, None, cpu_capacity=0)
    LocalDaemon.initialize(config)
    daemon = LocalDaemon(config)
    daemon.start()
    releases = [Event(), Event()]
    entered = [Event(), Event(), Event()]
    try:
        client = daemon.client_view(LocalDaemonPrincipal("client", LocalDaemonRole.CLIENT))
        admissions = [client.submit(LocalDaemonAdmissionRequest(str(i), uri)) for i, uri in enumerate(uris)]
        original = local_daemon_execution.load_managed_local_intent

        def blocked_load(config, uri, **kwargs):
            index = uris.index(uri)
            entered[index].set()
            if index == 0 or (saturated and index == 1):
                assert releases[index].wait(10)
            return original(config, uri, **kwargs)

        monkeypatch.setattr(local_daemon_execution, "load_managed_local_intent", blocked_load)
        daemon.reconcile_once()
        assert entered[0].wait(2) and entered[1].wait(2)
        execution = daemon._execution
        assert execution is not None
        if saturated:
            client.cancel("0")
            # Repeated callers and cancellation cannot create an executor backlog
            # or reclaim a slot still occupied by the underlying storage call.
            for _ in range(10):
                daemon.reconcile_once()
            assert not entered[2].is_set()
            assert len(daemon._contexts._pending) == 2
            assert daemon.status().coordinator_id
            releases[1].set()
        _drive_until(daemon, lambda: bool(execution.stage_work_store.list_stage_work(
            admission_id=admissions[2].admission_id)))
        assert not releases[0].is_set()
        assert len(daemon._contexts._pending) <= 2
        assert execution.stage_work_store.list_stage_work(admission_id=admissions[0].admission_id) == ()
    finally:
        for release in releases:
            release.set()
        daemon.stop()


def test_waiting_admission_reconciliation_preserves_revision(tmp_path, monkeypatch):
    monkeypatch.setattr(LocalDaemon, "_serve", lambda self: self._stop.wait())
    root = tmp_path / "runs"
    uri = _persist_sleep_run(root, run_name="waiting", stage_name="stage")
    config = LocalDaemonConfig(tmp_path / "coordinator", None, root, None, cpu_capacity=0)
    LocalDaemon.initialize(config)
    daemon = LocalDaemon(config)
    daemon.start()
    try:
        client = daemon.client_view(LocalDaemonPrincipal("client", LocalDaemonRole.CLIENT))
        admission = client.submit(LocalDaemonAdmissionRequest("waiting", uri))
        _drive_until(daemon, lambda: daemon._admission(admission.admission_id).state.value == "WAITING")
        before = daemon._admission(admission.admission_id)
        execution = daemon._execution
        assert execution is not None
        reconcile = execution.reconcile_admission
        observed = Event()

        def revisit(*args, **kwargs):
            outcome = reconcile(*args, **kwargs)
            observed.set()
            return outcome

        monkeypatch.setattr(execution, "reconcile_admission", revisit)
        _drive_until(daemon, observed.is_set)
        assert daemon._admission(admission.admission_id) == before
    finally:
        daemon.stop()


def test_production_sweep_advances_through_original_population_with_saturated_loaders(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(LocalDaemon, "_serve", lambda self: self._stop.wait())
    root = tmp_path / "runs"
    uris = [
        _persist_sleep_run(root, run_name=f"run-{index}", stage_name="stage")
        for index in range(36)
    ]
    config = LocalDaemonConfig(tmp_path / "coordinator", None, root, None, cpu_capacity=0)
    LocalDaemon.initialize(config)
    daemon = LocalDaemon(config)
    daemon.start()
    release = Event()
    both_entered = [Event(), Event()]
    loaded = set()
    try:
        client = daemon.client_view(LocalDaemonPrincipal("client", LocalDaemonRole.CLIENT))
        initial = [client.submit(LocalDaemonAdmissionRequest(str(i), uri))
                   for i, uri in enumerate(uris[:35])]
        execution = daemon._execution
        assert execution is not None
        load = execution.load_context

        def slow_first_two(admission):
            index = uris.index(admission.run_uri)
            if index < 2:
                both_entered[index].set()
                assert release.wait(10)
            loaded.add(admission.admission_id)
            return load(admission)

        monkeypatch.setattr(execution, "load_context", slow_first_two)
        bulk = daemon._result_verifications.bulk
        occupied = [bulk.submit(str(i), "occupied", release.wait, 15) for i in range(2)]
        assert all(future is not None for future in occupied)
        off_page = ("run", initial[-1].run_uri)
        with bulk.offering(off_page):
            assert bulk.submit("pending", "inspect", lambda: None) is None
        assert {row.admission_id for row in daemon.reconcile_once()} == {
            row.admission_id for row in initial[:2]
        }
        assert bulk.scopes(off_page) == {off_page}
        assert all(entered.wait(2) for entered in both_entered)
        late = client.submit(LocalDaemonAdmissionRequest("late", uris[-1]))
        assert daemon.reconcile_once() == ()
        assert not loaded
        release.set()

        from time import monotonic

        deadline = monotonic() + 30
        while daemon._admission_scan.high_water is not None:
            assert monotonic() < deadline, "original admission sweep did not finish"
            observed = daemon._wake.snapshot()
            visited = daemon.reconcile_once()
            assert len(visited) <= 32
            assert late.admission_id not in {row.admission_id for row in visited}
            daemon._wake.wait_for_change(observed, 0.1)
        _drive_until(daemon, lambda: {row.admission_id for row in initial} <= loaded)
        # The newcomer belongs to the next finite sweep, which may revisit all
        # 35 original admissions on shared storage. Assert bounded, monotonic
        # progress instead of giving that whole sweep a single-operation wait.
        deadline = monotonic() + 30
        while late.admission_id not in loaded:
            assert monotonic() < deadline, "newcomer admission sweep did not finish"
            observed = daemon._wake.snapshot()
            boundary, after = daemon._admission_scan.high_water, daemon._admission_scan.after
            visited = daemon.reconcile_once()
            assert len(visited) <= 32
            assert len(daemon._contexts._pending) <= 2
            if boundary == daemon._admission_scan.high_water and after is not None:
                assert daemon._admission_scan.after is not None
                assert daemon._admission_scan.after >= after
            daemon._wake.wait_for_change(observed, 0.1)
    finally:
        release.set()
        daemon.stop()


@pytest.mark.parametrize("change", ["cancel", "scheduling"])
def test_preparation_is_discarded_when_its_authorization_changes(tmp_path, monkeypatch, change):
    from concurrent.futures import CancelledError
    from loom.queue import CoordinatorSchedulingReload

    monkeypatch.setattr(LocalDaemon, "_serve", lambda self: self._stop.wait())
    root = tmp_path / "runs"
    uri = _persist_sleep_run(root, run_name="stale", stage_name="stage")
    config = LocalDaemonConfig(tmp_path / "coordinator", None, root, None,
                               cpu_capacity=0, agent_policy=_policy())
    LocalDaemon.initialize(config)
    daemon = LocalDaemon(config, trusted_scheduling_loader=lambda: config)
    status = daemon.start()
    entered, release = Event(), Event()
    try:
        client = daemon.client_view(LocalDaemonPrincipal("client", LocalDaemonRole.CLIENT))
        admission = client.submit(LocalDaemonAdmissionRequest("stale", uri))
        original = local_daemon_execution.load_managed_local_intent

        def blocked_load(*args, **kwargs):
            entered.set()
            assert release.wait(10)
            return original(*args, **kwargs)

        monkeypatch.setattr(local_daemon_execution, "load_managed_local_intent", blocked_load)
        daemon.reconcile_once()
        assert entered.wait(2)
        pending = daemon._contexts._pending[admission.admission_id].future
        if change == "cancel":
            client.cancel("stale")
        else:
            receipt = daemon.operator_view(LocalDaemonPrincipal("operator", LocalDaemonRole.OPERATOR)).reload_scheduling(
                CoordinatorSchedulingReload("reload", status.scheduling_epoch, "test stale preparation"))
            assert receipt["state"] == "applied"
        release.set()
        with pytest.raises(CancelledError, match="superseded before binding"):
            pending.result(2)
        daemon.reconcile_once()
        execution = daemon._execution
        assert execution is not None
        assert not execution.stage_work_store.list_stage_work()
        assert not execution.coordinator.list_run_live_states(uri)
    finally:
        release.set()
        daemon.stop()


@pytest.mark.parametrize("boundary", ["authority", "delivery_decode"])
def test_cancellation_wins_while_start_authority_is_blocked(tmp_path, monkeypatch, boundary):
    from dataclasses import replace
    import json
    from loom.queue.agent_sessions import AgentRegistration
    from loom.queue._remote_stage_execution import REMOTE_EXECUTION_CAPABILITY, REGULAR_FILE_RELAY_CAPABILITY, _ResidentAssignmentBundle
    from tests.unit.loom.queue.test_agent_sessions import _TEST_RETIREMENT_VERIFIER
    from tests.unit.loom.queue.test_remote_stage_execution import _profile, _request

    monkeypatch.setattr(LocalDaemon, "_serve", lambda self: self._stop.wait())
    root = tmp_path / "runs"
    uri = _persist_sleep_run(root, run_name="permit", stage_name="stage")
    capabilities = ("python", REMOTE_EXECUTION_CAPABILITY, REGULAR_FILE_RELAY_CAPABILITY)
    policy = _policy()
    policy = replace(policy, agents=(replace(policy.agents[0], capabilities=capabilities),))
    config = LocalDaemonConfig(tmp_path / "coordinator", None, root, None, cpu_capacity=0, agent_policy=policy)
    LocalDaemon.initialize(config)
    daemon = LocalDaemon(config)
    daemon.start()
    entered, release = Event(), Event()
    executor = ThreadPoolExecutor(max_workers=2)
    permit = None
    try:
        client = daemon.client_view(LocalDaemonPrincipal("client", LocalDaemonRole.CLIENT))
        client.submit(LocalDaemonAdmissionRequest("permit", uri))
        handshake = _view(daemon).handshake()
        session = _view(daemon).register(AgentRegistration(
            idempotency_key="register-permit", coordinator_id=str(handshake["coordinator_id"]),
            coordinator_epoch=str(handshake["coordinator_epoch"]), agent_root_id="root-permit",
            config_revision="config-1", inventory_revision="inventory-1", availability_revision="availability-1",
            declared_pools=("default",), declared_capabilities=capabilities,
            retirement_verifier=_TEST_RETIREMENT_VERIFIER,
        ))
        # A retained grant is the supported producer of a start-permission request.
        with daemon._connection() as conn:
            conn.execute(
                "INSERT INTO remote_assignments(assignment_id, session_id, availability_revision, issuer_epoch, "
                "run_uri, stage_work_id, stage_name, attempt, attempt_id, profile_json, state, fence) "
                "VALUES ('assignment-permit', ?, 'availability-1', ?, ?, 'work-permit', 'stage', 1, "
                "'attempt-permit', '{}', 'GRANTED', 'fence-permit')",
                (session.session_id, session.coordinator_epoch, uri),
            )
            conn.commit()

        def blocked_authority(*args, **kwargs):
            entered.set()
            assert release.wait(10)
            return True

        if boundary == "delivery_decode":
            bundle = replace(_request(_profile(tmp_path)), assignment_id="assignment-permit")
            with daemon._connection() as conn:
                conn.execute(
                    "INSERT INTO agent_deliveries(assignment_id, session_id, availability_revision, "
                    "coordinator_epoch, request_json, state) VALUES (?, ?, ?, ?, ?, 'DELIVERED')",
                    (bundle.assignment_id, session.session_id, session.availability_revision,
                     session.coordinator_epoch, json.dumps(bundle.to_dict())),
                )
                conn.commit()
            decode = _ResidentAssignmentBundle.from_remote_dict

            def paused_decode(value):
                blocked_authority()
                return decode(value)

            monkeypatch.setattr(_ResidentAssignmentBundle, "from_remote_dict", staticmethod(paused_decode))
            monkeypatch.setattr(daemon._execution, "remote_start_permit", lambda *_a, **_kw: pytest.fail("cancelled"))
        else:
            monkeypatch.setattr(daemon._execution, "remote_start_permit", blocked_authority)
        permit = executor.submit(_view(daemon).start_permit, session.session_id, "assignment-permit", fence="fence-permit")
        assert entered.wait(2)
        cancelled = executor.submit(client.cancel, "permit").result(2)
        assert cancelled.cancellation_operation_id
        assert not release.is_set()
        release.set()
        assert permit.result(2) is False
        with daemon._connection() as conn:
            assert conn.execute("SELECT start_permitted FROM remote_assignments WHERE assignment_id = 'assignment-permit'").fetchone()[0] == 0
    finally:
        release.set()
        if permit is not None:
            permit.result(10)
        executor.shutdown()
        daemon.stop()


def test_replacement_observation_allows_renewal_but_fences_late_replay(tmp_path, monkeypatch):
    from loom.queue import _agent_session_replacement
    from loom.queue.agent_sessions import SessionReplacementRequest
    from loom.queue.errors import QueueServiceError
    from tests.unit.loom.queue.test_agent_sessions import _config

    monkeypatch.setattr(LocalDaemon, "_serve", lambda self: self._stop.wait())
    config = _config(tmp_path)
    LocalDaemon.initialize(config)
    now = ["2026-01-01T00:00:00Z"]
    daemon = LocalDaemon(config, clock=lambda: now[0])
    daemon.start()
    assert daemon._execution is not None
    daemon._execution.open_owner_stores()
    entered, release = Event(), Event()
    original = _agent_session_replacement._replacement_authority_facts

    def blocked(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        return original(*args, **kwargs)

    monkeypatch.setattr(_agent_session_replacement, "_replacement_authority_facts", blocked)
    try:
        session = _register(daemon)
        view = _view(daemon)
        offer = view.publish_offer(_offer(session.session_id, session.coordinator_epoch), idempotency_key="offer")
        renewal = AgentOfferRenewal(session.session_id, str(offer["offer_id"]), "availability-1", 1)
        operator = daemon.operator_view(LocalDaemonPrincipal("operator", LocalDaemonRole.OPERATOR))
        now[0] = "2026-01-01T00:00:31Z"
        with ThreadPoolExecutor(max_workers=2) as executor:
            replacing = executor.submit(operator.replace_agent_session, SessionReplacementRequest("replace", "agent-a", "lost root"))
            try:
                if not entered.wait(2):
                    replacing.result(1)
                    pytest.fail("replacement did not reach authority observation")
                receipt = executor.submit(view.renew_offer, renewal).result(2)
                assert receipt["offer_id"] == offer["offer_id"]
                assert not release.is_set()
            finally:
                # Empty replacement requires absent current eligibility. The
                # renewed offer expires while observation is still pending.
                now[0] = "2026-01-01T00:01:02Z"
                release.set()
            assert replacing.result(2)["state"] == "decision"
        with pytest.raises(QueueServiceError, match="not authorized"):
            view.renew_offer(renewal)
        with daemon._connection() as conn:
            assert conn.execute("SELECT current FROM agent_offers WHERE offer_id = ?", (offer["offer_id"],)).fetchone()[0] == 0
    finally:
        release.set()
        daemon.stop()


@pytest.mark.parametrize("change", ["cancel", "scheduling"])
def test_slow_worker_preparation_cannot_reserve_after_authorization_changes(tmp_path, monkeypatch, change):
    from loom.queue import CoordinatorSchedulingReload
    from tests.integration.queue.test_local_daemon_production import _daemon_config, _supervisor_launch_count

    monkeypatch.setattr(LocalDaemon, "_serve", lambda self: self._stop.wait())
    from dataclasses import replace
    config = replace(_daemon_config(tmp_path, cpu_capacity=1), agent_policy=_policy())
    uri = _persist_sleep_run(config.run_store_root, run_name="stale-reservation", stage_name="stage")
    LocalDaemon.initialize(config)
    daemon = LocalDaemon(config, trusted_scheduling_loader=lambda: config)
    status = daemon.start()
    entered, release = Event(), Event()
    from loom.pipeline import execution as pipeline_execution
    original = pipeline_execution.prepare_stage_attempt

    def blocked(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        return original(*args, **kwargs)

    monkeypatch.setattr(pipeline_execution, "prepare_stage_attempt", blocked)
    try:
        client = daemon.client_view(LocalDaemonPrincipal("client", LocalDaemonRole.CLIENT))
        client.submit(LocalDaemonAdmissionRequest("stale-reservation", uri))
        with ThreadPoolExecutor(max_workers=2) as executor:
            reconciling = executor.submit(_drive_until, daemon, entered.is_set)
            try:
                assert entered.wait(2)
                if change == "cancel":
                    assert executor.submit(client.cancel, "stale-reservation").result(2).cancellation_operation_id
                else:
                    operator = daemon.operator_view(LocalDaemonPrincipal("operator", LocalDaemonRole.OPERATOR))
                    receipt = executor.submit(operator.reload_scheduling, CoordinatorSchedulingReload(
                        "reload", status.scheduling_epoch, "stale prepared worker")).result(2)
                    assert receipt["state"] == "applied"
                assert not release.is_set()
            finally:
                release.set()
            reconciling.result(5)
        assert daemon._execution is not None
        assert not daemon._execution.coordinator.list_run_live_states(uri)
        assert _supervisor_launch_count(config) == 0
        if change == "cancel":
            execution = daemon._execution
            _drive_until(daemon, lambda: not execution._ready_preparations._pending)
    finally:
        release.set()
        daemon.stop()


def test_qualification_timings_retain_every_request_identity(monkeypatch):
    from loom.queue import _phase_timing as timing

    captured = []
    monkeypatch.setenv("LOOM_QUALIFICATION_TIMINGS", "all")
    monkeypatch.setattr(timing, "log_phases", captured.append)
    for sequence in range(1, 4):
        payload = {"renewal": {"session_id": "session", "offer_id": "offer", "sequence": sequence}}
        with timing.request_phases(), timing.phase("renew", operation_id=timing.request_identity(payload)):
            pass
    assert [entry["spans"][0]["operation_id"] for entry in captured] == [
        "session:offer:1", "session:offer:2", "session:offer:3",
    ]

def test_waiting_admission_reads_before_a_long_run_takes_its_next_slice():
    from types import SimpleNamespace
    from loom.queue._bulk_operations import BulkOperations
    from loom.queue._context_preparation import PreparedAdmissionContext
    from loom.queue._run_observations import RunObservationPending, RunObservations
    from loom.queue.local_daemon import LocalDaemonAdmission
    from loom.queue.local_daemon_execution import LocalDaemonExecutionOutcome

    readers = RunObservations(lambda: None)
    bulk = BulkOperations(lambda: None)
    entered = {key: Event() for key in ("held", "long", "new")}
    release = {key: Event() for key in entered}
    calls = []
    admissions = {
        key: LocalDaemonAdmission(
            key, key, "coordinator", key, "intent", "owner", LocalDaemonAdmissionState.ACTIVE,
            "2026-01-01T00:00:00Z", key,
        )
        for key in entered
    }
    epochs = ("daemon", "policy")

    def read(key):
        calls.append(key)
        entered[key].set()
        assert release[key].wait(5)
        return object()

    def steps():
        yield
        yield
        return LocalDaemonExecutionOutcome(LocalDaemonAdmissionState.SUCCEEDED)

    def advance(key):
        with pytest.raises(RunObservationPending):
            read_context = cast(PreparedAdmissionContext, (None, SimpleNamespace(open_run=read)))
            readers.advance(admissions[key], epochs, read_context, steps, bulk)

    try:
        advance("held")
        advance("long")
        assert entered["held"].wait(5) and entered["long"].wait(5)
        advance("new")
        assert not entered["new"].is_set()
        first_read = readers._current["long"].read
        assert first_read is not None
        release["long"].set()
        first_read.result(timeout=5)
        assert [job.admission.admission_id for job in readers.completed()] == ["long"]
        advance("long")
        assert entered["new"].wait(5)
        assert calls.count("long") == 1
    finally:
        for unblock in release.values():
            unblock.set()
        readers.close()
        bulk.close()

@pytest.mark.parametrize(("stage_count", "direct"), [(32, False), (43, False), (48, False), (320, False), (48, True), (320, True)])
def test_queued_root_keeps_its_turn_across_stage_pages(stage_count, direct):
    from types import SimpleNamespace
    from loom.queue._bulk_operations import BulkOperations
    from loom.queue._coordinator_run_progress import _reconcile_admission_steps, reconcile_admission
    from loom.queue._run_observations import RunObservationPending, RunObservations
    from loom.queue.local_daemon import LocalDaemonAdmission
    from loom.pipeline.orchestration import InMemoryStageWorkStore
    from tests.unit.loom.pipeline.test_orchestration import _authority, _plan, _placement, _requirements, _stage

    uri = "file:///paged-root"
    scope = ("run", uri)
    peer = ("run", "file:///peer")
    credit = Event()
    wake = Event()
    readers = RunObservations(wake.set)
    bulk = BulkOperations(wake.set, reuse_context_capacity=credit.is_set)
    plan = _plan(uri, _stage("fit"), *(_stage(f"score-{i}", upstream=("fit",)) for i in range(stage_count - 1)))
    intent = SimpleNamespace(plan=plan, placements={k: _placement() for k in plan.stage_order},
                             execution_requirements=_requirements(plan), continue_independent=True)
    adm = LocalDaemonAdmission("admission", "queue", "coordinator", uri, "intent", "owner",
                               LocalDaemonAdmissionState.WAITING, "2026-01-01T00:00:00Z", "bound")
    authority = _authority(uri)
    def empty(*args, **kwargs):
        yield from ()
    def slurm(*args):
        yield from ()
        return False, None
    requested = []
    needed = True
    def resolve(admission, intent, auth, stage, readiness, revision, snapshot):
        assert stage.stage_name == "fit"
        requested.append(stage.stage_name)
        if needed:
            bulk.submit(uri + ":fit", "reuse_context_preparation", lambda: None)
        yield from ()
        return revision
    selector = SimpleNamespace(producer_steps=empty, resolve_steps=resolve)
    hints = SimpleNamespace(retain_run=lambda *args: None, retain=lambda *args: None)
    daemon = SimpleNamespace(_epoch="epoch", _scheduling_epoch="policy", _accepted_snapshot=lambda: (1, 1), _wake=wake,
                             _result_verifications=SimpleNamespace(bulk=bulk))
    owner = SimpleNamespace(_daemon_owner=lambda: daemon, _recover_remote_reservations=empty,
        _action_resolution=selector, cancellation_operation=lambda *args: None,
        _reconcile_slurm_steps=slurm, _failure_policy_allows_new_work=lambda *args: True,
        _ready_preparations=hints, _scheduling_waits=hints, _terminal_steps=empty,
        stage_work_store=InMemoryStageWorkStore(), coordinator_id="coordinator",
        _orchestration_after={}, daemon=daemon, config=SimpleNamespace(remote_profiles=(), container_capabilities=()))
    owner._cycle_contexts, owner._cycle_context_epochs, owner._cycle_context_revisions = {}, {}, {}
    owner._admission_context = lambda *a, **kw: (intent, authority)

    def reconcile():
        if direct:
            return reconcile_admission(owner, adm)
        while True:
            readers.completed()
            try:
                return readers.advance(adm, ("epoch", "policy"), (intent, authority),
                    lambda: _reconcile_admission_steps(owner, adm, intent, authority), bulk)
            except RunObservationPending:
                wake.wait(5)
                wake.clear()
    try:
        reconcile()
        assert requested and scope in bulk.scopes(("run",))
        with bulk.offering(peer):
            assert bulk.submit("peer:fit", "reuse_context_preparation", lambda: None) is None
        reconcile()
        credit.set()
        assert bulk.ready_scopes()[0] == scope
        credit.clear()
        needed = False
        reconcile()
        reconcile()
        credit.set()
        assert bulk.ready_scopes() == (peer,)
    finally:
        readers.close()
        bulk.close()
