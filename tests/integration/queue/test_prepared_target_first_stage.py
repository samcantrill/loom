"""Exercise the interval between prepared target acceptance and its first stage."""
from threading import Event

import pytest

from loom.coordinator import RunRequest
from loom.preparation import CoordinatorPreparation
from loom.queue import LocalDaemon
from tests.integration.queue.test_preparation_operations import _request, _service

pytestmark = [pytest.mark.integration, pytest.mark.optional_dependency]


@pytest.mark.parametrize("interval", ["accepted", "activated"])
def test_prepared_target_starts_outside_current_discovery_page(tmp_path, monkeypatch, interval):
    service = _service(tmp_path)
    LocalDaemon.initialize_deployment(service.daemon)
    daemon = LocalDaemon(service.daemon, preparation=CoordinatorPreparation(service))
    daemon.start()
    scan = daemon._admission_scan
    take = scan.take
    resumed = Event()
    hidden = Event()
    target = "target-first-work"

    def retained_page(admissions, visit, **kwargs):
        visible = []
        for admission in admissions:
            pending = admission.state.value == "PENDING_AUTHORITY"
            if admission.queue_item_id == target and not resumed.is_set() and pending == (interval == "accepted"):
                hidden.set()
                continue
            visible.append(admission)
        return take(visible, visit, **kwargs)

    contexts = daemon._contexts
    submit = contexts.try_submit

    def observe_request(admission, epochs, load, **kwargs):
        result = submit(admission, epochs, load, **kwargs)
        pending = admission.state.value == "PENDING_AUTHORITY"
        if result and admission.queue_item_id == target and kwargs.get("resume") and pending == (interval == "accepted"):
            resumed.set()
        return result

    monkeypatch.setattr(scan, "take", retained_page)
    monkeypatch.setattr(contexts, "try_submit", observe_request)
    try:
        daemon.start_run(RunRequest(_request(), target), principal_id="caller")
        operation = daemon.wait_operation("prepare-1", timeout=45).operation
        assert operation.state == "applied", operation
        assert resumed.wait(8), (interval, hidden.is_set(), daemon._admission(operation.result["admission"]["admission_id"]).state.value)
        assert daemon._wait(target, timeout_seconds=45).state.value == "SUCCEEDED"
        with daemon._connection() as conn:
            assert conn.execute("SELECT count(*) FROM managed_admissions WHERE queue_item_id = ?", (target,)).fetchone()[0] == 1
    finally:
        daemon.stop()


@pytest.mark.parametrize("activated", [False, True], ids=["pending-authority", "waiting"])
def test_exact_replay_revisits_original_admitted_before_restart(tmp_path, monkeypatch, activated):
    from loom.queue.errors import QueueConflictError

    service = _service(tmp_path)
    LocalDaemon.initialize_deployment(service.daemon)
    target = "target-replayed-after-restart"
    request = RunRequest(_request(), target)
    daemon = LocalDaemon(service.daemon, preparation=CoordinatorPreparation(service))
    daemon.start()
    submit = daemon._contexts.try_submit

    def before_shutdown(admission, *args, **kwargs):
        if admission.queue_item_id == target:
            return False
        return submit(admission, *args, **kwargs)

    monkeypatch.setattr(daemon._contexts, "try_submit", before_shutdown)
    try:
        daemon.start_run(request, principal_id="caller")
        original = daemon.wait_operation("prepare-1", timeout=45).operation
        assert original.state == "applied"
        retained = original.result["admission"]
        identity = retained["admission_id"]
        pending = daemon._admission(identity)
        assert pending.state.value == "PENDING_AUTHORITY"
        if activated:
            from loom.queue.local_daemon import LocalDaemonAdmissionState

            daemon._execution._admission_context(pending)
            assert daemon._activate_admission(identity)
            daemon._set_state(identity, LocalDaemonAdmissionState.WAITING, reason="awaiting scheduling decision")
    finally:
        daemon.stop()

    resumed = Event()
    daemon = LocalDaemon(service.daemon, preparation=CoordinatorPreparation(service))
    allow_scheduling = Event()
    serve = daemon._serve

    def serve_after_replay():
        if allow_scheduling.wait(30):
            serve()

    monkeypatch.setattr(daemon, "_serve", serve_after_replay)
    daemon.start()
    scan = daemon._admission_scan
    take = scan.take

    def other_admissions(rows, visit, **kwargs):
        return take([a for a in rows if a.admission_id != identity], visit, **kwargs)

    monkeypatch.setattr(scan, "take", other_admissions)
    bulk = daemon._result_verifications.bulk
    notify = bulk.resume

    def record(scope):
        if scope == ("run", retained["run_uri"]):
            resumed.set()
        notify(scope)

    monkeypatch.setattr(bulk, "resume", record)
    try:
        with pytest.raises(QueueConflictError):
            daemon.start_run(request, principal_id="other-caller")
        assert not resumed.is_set()
        replay = daemon.start_run(request, principal_id="caller")
        assert replay.result["admission"]["admission_id"] == identity
        assert resumed.wait(3), "exact replay did not wake the retained scientific target"
        allow_scheduling.set()
        assert daemon._wait(target, timeout_seconds=45).state.value == "SUCCEEDED"
        resumed.clear()
        assert daemon.start_run(request, principal_id="caller").state == "applied"
        assert not resumed.is_set()
        with daemon._connection() as conn:
            assert conn.execute("SELECT count(*) FROM managed_admissions WHERE queue_item_id = ?", (target,)).fetchone()[0] == 1
    finally:
        allow_scheduling.set()
        daemon.stop()


@pytest.mark.parametrize("replay", [False, True])
def test_pending_preparation_child_binds_outside_current_discovery_page(tmp_path, monkeypatch, replay):
    from time import monotonic, sleep
    from loom.queue._preparation_operations import PREPARATION_RUN_PREFIX
    from loom.queue.errors import QueueConflictError

    service = _service(tmp_path)
    LocalDaemon.initialize_deployment(service.daemon)
    daemon = LocalDaemon(service.daemon, preparation=CoordinatorPreparation(service))
    daemon.start()
    scan = daemon._admission_scan
    take = scan.take
    bulk = daemon._result_verifications.bulk
    notify = bulk.resume
    allow_child = Event()
    notified = Event()
    if not replay:
        allow_child.set()

    def later_page(admissions, visit, **kwargs):
        visible = [a for a in admissions if not (
            a.queue_item_id.startswith(PREPARATION_RUN_PREFIX) and a.state.value == "PENDING_AUTHORITY"
        )]
        return take(visible, visit, **kwargs)

    def deliver(scope):
        if scope[0] == "run" and scope[1].rsplit("/", 1)[-1].startswith(PREPARATION_RUN_PREFIX):
            if not allow_child.is_set():
                return
            notified.set()
        notify(scope)

    monkeypatch.setattr(scan, "take", later_page)
    monkeypatch.setattr(bulk, "resume", deliver)
    request = RunRequest(_request(), "science-after-child")
    try:
        first = daemon.start_run(request, principal_id="caller")
        if replay:
            deadline = monotonic() + 30
            while not daemon.operation(first.operation_id).result.get("preparation_admission_id"):
                assert monotonic() < deadline
                sleep(0.025)
            child = daemon.operation(first.operation_id).result["preparation_admission_id"]
            assert daemon._admission(child).state.value == "PENDING_AUTHORITY"
            allow_child.set()
            with pytest.raises(QueueConflictError):
                daemon.start_run(request, principal_id="other-caller")
            assert not notified.is_set()
            assert daemon.start_run(request, principal_id="caller").operation_id == first.operation_id
        assert notified.wait(8), "the accepted preparation child's first authority bind was never scheduled"
        assert daemon.wait_operation(first.operation_id, timeout=45).operation.state == "applied"
        with daemon._connection() as conn:
            assert conn.execute("SELECT count(*) FROM managed_admissions WHERE queue_item_id LIKE 'loom-preparation-%'").fetchone()[0] == 1
    finally:
        daemon.stop()
