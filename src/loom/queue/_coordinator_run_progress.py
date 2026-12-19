"""Progress already accepted runs and invoke the current placement policy.

The composition retains its cycle contexts, scheduling epoch and launch lock.
These operations drive the existing graph, cancellation and settlement owners;
per-run authority still decides lifecycle and successful output commitment.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, cast

from loom.pipeline.orchestration import READY_WINDOW_LIMIT, RunOrchestrator, SubmittedContainerRequirement
from .submitted_execution import SubmittedContainerCapability
from loom.pipeline.planning import PlanAction
from loom.pipeline.runtime import ExecutionRouteKind
from loom.pipeline.status import StageStatus
from loom.scheduling import PolicyDecisionState
from ._admission_scan import SchedulingAdmissions
from ._context_timing import timing_for
from ._recovery_retry import _RecoveryRetry
from ._run_observations import ObservationSteps, RunObservationPending, RunSteps
from ._managed_contracts import ManagedLocalError, ManagedOfferUnavailable
from ._remote_stage_execution import ResidentProfileDescriptor
from .errors import QueueServiceError
from .local_daemon import LocalDaemonAdmissionState
from ._phase_timing import phase

if TYPE_CHECKING:
    from loom.pipeline.orchestration import ManagedExecutionRequirement, SQLiteStageWorkStore, StageWorkRecord
    from loom.pipeline.stores.read_models import AuthoritativeRunSnapshot
    from ._context_preparation import DispatchContextRetry, PreparedAdmissionContext
    from ._coordinator_run_authority import _ScopedCoordinatorAuthority
    from .local_daemon import LocalDaemonAdmission
    from .local_daemon_execution import LocalDaemonExecution, ManagedLocalIntent


_STAGES_PER_TURN = 32


@dataclass(frozen=True, slots=True)
class LocalDaemonExecutionOutcome:
    state: LocalDaemonAdmissionState
    reason: str | None = None
    stage_sweep_complete: bool = True


def _dispatch_offering(self, record, phase):
    from contextlib import nullcontext

    if self.daemon is None:
        return nullcontext()
    return self.daemon._result_verifications.bulk.offering(
        ("dispatch", record.run_uri, record.stage_work_id, phase),
    )


def reconcile_admission(
    self: LocalDaemonExecution, admission: LocalDaemonAdmission,
    *, prepared_intent: ManagedLocalIntent | None = None, prepared_context: PreparedAdmissionContext | None = None,
    dispatch_work_id: str | None = None,
) -> LocalDaemonExecutionOutcome:
    """Reconcile one run into durable ready work without selecting capacity."""

    if self.daemon is not None:
        self._cycle_context_revisions[admission.admission_id] = admission.revision
        self._cycle_context_epochs.setdefault(admission.admission_id, (self.daemon._epoch, self.daemon._scheduling_epoch))
    intent, scoped_authority = (self._admission_context(admission, prepared_intent=prepared_intent)
                               if prepared_context is None else prepared_context)
    previous = self._cycle_contexts.get(admission.admission_id)
    if previous is not None and previous[1] is not scoped_authority:
        if (old_timing := timing_for(previous)) is not None:
            old_timing.discard("retained", "replaced")
    context = (intent, scoped_authority)
    self._cycle_contexts[admission.admission_id] = context
    timing = timing_for(context)
    if timing is not None:
        timing.installed()

    def steps() -> RunSteps:
        if timing is not None:
            timing.advance("run_reconciliation")
        outcome = yield from _reconcile_admission_steps(self, admission, intent, scoped_authority)
        if outcome.state not in {
            LocalDaemonAdmissionState.SUCCEEDED,
            LocalDaemonAdmissionState.FAILED,
            LocalDaemonAdmissionState.CANCELLED,
        }:
            return outcome
        self._ready_preparations.retain_run(admission.run_uri, set())
        self._scheduling_waits.retain(admission.run_uri, set())
        self._orchestration_after.pop(admission.admission_id, None)
        if self._action_resolution is not None:
            yield from self._action_resolution.producer_steps(admission.run_uri, scoped_authority)
        slurm_in_flight, slurm_diagnostic = yield from self._reconcile_slurm_steps(admission.run_uri, scoped_authority)
        return _settled_terminal_outcome(
            self,
            admission.run_uri,
            outcome,
            slurm_in_flight=slurm_in_flight,
            slurm_diagnostic=slurm_diagnostic,
        )

    if self.daemon is not None and prepared_context is not None:
        if admission.state is LocalDaemonAdmissionState.PENDING_AUTHORITY and admission.cancellation_operation_id is None:
            # Binding succeeded. Activation changes the admission revision, so
            # a read started with the pre-activation revision could never apply.
            activated = self.admission_activated(admission.admission_id)
            if activated:
                if timing is not None:
                    timing.advance("admission_activation")
                # The old revision was consumed by binding. Reopen the current
                # one through the same bounded continuation path as other IO.
                self.daemon._result_verifications.bulk.resume(("run", admission.run_uri))
            else:
                self.daemon._wake.set()
            raise RunObservationPending()
        epochs = self.daemon._epoch, self.daemon._scheduling_epoch

        def offer_ready(work_id: str) -> None:
            self._ready_continuations.offer(work_id)
            if timing is not None:
                timing.resume_work_id = work_id
                timing.event("context_resume_offered", stage_work_id=work_id)

        if dispatch_work_id is not None:
            next_step = self._ready_preparations.context_resume_step(dispatch_work_id)
            if next_step == "owned":
                dispatch_work_id = None  # The preparation pool already signals its own completions.
            elif next_step == "descriptors" or self.dispatch_observations.snapshot_for_preparation(admission, epochs) is not None:
                offer_ready(dispatch_work_id)
                dispatch_work_id = None
        outcome = self.run_observations.advance(
            admission, epochs, prepared_context, steps, self.daemon._result_verifications.bulk,
            dispatch_work_id=dispatch_work_id,
        )
        if dispatch_work_id is not None and admission.admission_id in self._observed_ready:
            offer_ready(dispatch_work_id)
        return outcome
    elif self.daemon is None:
        return _drive_run_steps(steps(), scoped_authority, admission.run_uri)
    else:
        bulk = self.daemon._result_verifications.bulk
        scope = ("run", admission.run_uri)
        seen = set()
        complete = True
        try:
            with bulk.offering(scope, across_turns=seen):
                outcome = _drive_run_steps(steps(), scoped_authority, admission.run_uri)
                complete = outcome.stage_sweep_complete
                return outcome
        finally:
            bulk.finish_offering(scope, seen, complete=complete)


def _drive_run_steps[T](
    steps: ObservationSteps[T], authority: _ScopedCoordinatorAuthority, run_uri: str,
) -> T:
    try:
        request = next(steps)
        while True:
            try:
                result = authority.open_run(run_uri) if request is None else request()
            except Exception as error:
                request = steps.throw(error)
            else:
                request = steps.send(result)
    except StopIteration as settled:
        return settled.value
    finally:
        steps.close()


def _reconcile_admission_steps(
    self: LocalDaemonExecution,
    admission: LocalDaemonAdmission,
    intent: ManagedLocalIntent,
    scoped_authority: _ScopedCoordinatorAuthority,
) -> RunSteps:
    from loom.pipeline.orchestration import SchedulingProjectionState

    yield from self._recover_remote_reservations(admission, scoped_authority)
    action_resolver = self._action_resolution
    cancelling = admission.cancellation_operation_id is not None or self.cancellation_operation(admission.admission_id) is not None
    if cancelling:
        outcome = yield from self._cancel_steps(admission, scoped_authority, intent.plan.stage_order)
        if action_resolver is None or action_resolver.store.needed_producer_nodes(
            admission.run_uri
        ).isdisjoint(intent.plan.stage_order):
            self._ready_preparations.retain_run(admission.run_uri, set())
            return outcome
    else:
        if action_resolver is not None:
            yield from action_resolver.producer_steps(admission.run_uri, scoped_authority)
        if admission.state is LocalDaemonAdmissionState.PENDING_AUTHORITY:
            self.admission_activated(admission.admission_id)

    placements = dict(intent.placements)
    orchestrator = RunOrchestrator(
        authority=scoped_authority,
        store=self.stage_work_store,
        owner_id=self.coordinator_id,
    )
    order = intent.plan.stage_order
    after = self._orchestration_after.get(admission.admission_id)
    remaining = len(order) if after is None else len(order) - order.index(after) - 1
    sweep_complete = False
    # One captured admission context covers one finite READY page. Each
    # 32-stage slice yields to other admissions for a fresh authority snapshot.
    for _ in range(READY_WINDOW_LIMIT // _STAGES_PER_TURN):
        _decision_as_of, snapshot_time = self._daemon_owner()._accepted_snapshot()
        slurm_in_flight, slurm_diagnostic = yield from self._reconcile_slurm_steps(admission.run_uri, scoped_authority)
        snapshot = yield
        eligible = {
            stage.stage_name for stage in snapshot.stages
            if stage.status is StageStatus.PENDING
        }
        if cancelling and eligible:
            eligible.intersection_update(action_resolver.store.needed_producer_nodes(admission.run_uri))
        if not cancelling and not self._failure_policy_allows_new_work(intent, snapshot):
            eligible.clear()
        self._ready_preparations.retain_run(admission.run_uri, eligible)
        self._scheduling_waits.retain(admission.run_uri, eligible)
        terminal = None if cancelling else (yield from self._terminal_steps(
            admission,
            intent.plan,
            snapshot,
            scoped_authority,
            continue_independent=intent.continue_independent,
        ))
        if terminal is not None and not cancelling:
            return terminal
        steps = orchestrator._ready_steps(
            admission_id=admission.admission_id,
            plan=intent.plan,
            authority_snapshot=snapshot,
            placements=placements,
            execution_requirements=intent.execution_requirements,
            resolve_ready=cancelling or action_resolver is not None,
            ready_at=snapshot_time,
            run_priority=admission.run_priority,
            enqueue_sequence=admission.enqueue_sequence,
            max_work_items=min(_STAGES_PER_TURN, remaining) if remaining else 1,
            after_stage=after,
        )
        action_revision = None
        superseded = False
        try:
            while True:
                with phase("coordinator.orchestrate_ready"):
                    try:
                        stage_plan, readiness, expected = steps.send(action_revision)
                    except StopIteration as done:
                        for record in done.value:
                            if record.scheduling_state is SchedulingProjectionState.READY:
                                self._scheduling_waits.ready(record)
                        break
                action_revision = None
                if readiness.action is PlanAction.RUN:
                    if cancelling:
                        if action_resolver is None or not action_resolver.store.producer_needed(admission.run_uri, stage_plan.stage_name):
                            action_revision = expected
                    elif action_resolver is not None:
                        action_revision = yield from action_resolver.resolve_steps(
                            admission, intent, scoped_authority, stage_plan, readiness, expected, snapshot,
                        )
                    continue
                if cancelling:
                    continue
                # The planner's original stage facts remain valid only through
                # its own prior commits. Recompute on any intervening revision.
                current = yield
                if current.revision != expected:
                    superseded = True
                    break
                action_revision = self._apply_controller_action(
                    scoped_authority, admission.run_uri, stage_plan, readiness,
                    admission=admission, snapshot=current,
                )
        finally:
            steps.close()
        if superseded:
            continue
        after = orchestrator.next_stage
        if after is None or after == order[-1]:
            self._orchestration_after.pop(admission.admission_id, None)
            sweep_complete = True
            break
        self._orchestration_after[admission.admission_id] = after
        remaining = len(order) - order.index(after) - 1
        self._daemon_owner()._wake.set()
        if cancelling:
            break
    slurm_in_flight, slurm_diagnostic = yield from self._reconcile_slurm_steps(admission.run_uri, scoped_authority)
    snapshot = yield
    terminal = None if cancelling else (yield from self._terminal_steps(
        admission,
        intent.plan,
        snapshot,
        scoped_authority,
        continue_independent=intent.continue_independent,
    ))
    if terminal is not None:
        return terminal
    if not cancelling and self.daemon is not None and (
        self.config.remote_profiles or self.config.container_capabilities
    ):
        self._observed_ready[admission.admission_id] = snapshot
    if cancelling:
        outcome = yield from self._cancel_steps(admission, scoped_authority, intent.plan.stage_order)
        return replace(outcome, stage_sweep_complete=sweep_complete)
    if slurm_in_flight or any(
        stage.status in {StageStatus.SUBMITTED, StageStatus.RUNNING}
        for stage in snapshot.stages
    ):
        return LocalDaemonExecutionOutcome(
            LocalDaemonAdmissionState.ACTIVE,
            slurm_diagnostic or "assignment execution remains in flight",
            stage_sweep_complete=sweep_complete,
        )
    return LocalDaemonExecutionOutcome(
        LocalDaemonAdmissionState.WAITING,
        slurm_diagnostic
        or "awaiting scheduling decision",
        stage_sweep_complete=sweep_complete,    )


def _settled_terminal_outcome(
    self: LocalDaemonExecution,
    run_uri: str,
    terminal: LocalDaemonExecutionOutcome,
    *,
    slurm_in_flight: bool,
    slurm_diagnostic: str | None,
) -> LocalDaemonExecutionOutcome:
    """Publish terminal truth only after ordinary assignment release settles."""

    if slurm_in_flight:
        return LocalDaemonExecutionOutcome(
            LocalDaemonAdmissionState.ACTIVE,
            slurm_diagnostic or "SLURM release remains durably in flight",
        )
    if any(
        not self._recovery_retains_assignment(assignment_id)
        for assignment_id, _state in self.coordinator.list_run_live_states(run_uri)
    ):
        return LocalDaemonExecutionOutcome(
            LocalDaemonAdmissionState.ACTIVE,
            "managed assignment release remains durably in flight",
        )
    resolver = self._action_resolution
    if resolver is not None and any(
        claim["state"] in {"owned", "settling"}
        for claim in resolver.store.producers(run_uri)
    ):
        # Keep the admission eligible for reconciliation while an audit is
        # running or waiting for a bounded worker slot. Its final observation
        # also releases the producer's authority continuation.
        return LocalDaemonExecutionOutcome(
            LocalDaemonAdmissionState.ACTIVE,
            "action result settlement remains in flight",
        )
    return terminal


def _dispatch_policy_allows(self, admission, intent, snapshot, record):
    # The cancellation epoch explicitly exempts an owned producer with live demand.
    # A cancelled sibling belongs to that graph; other fail-fast checks still apply.
    if admission.cancellation_operation_id is not None and self._action_attempt_needed(record.run_uri, record.attempt_id):
        return self._failure_policy_allows_new_work(intent, snapshot, exempt_graph_cancellation=True)
    return self._failure_policy_allows_new_work(intent, snapshot)


def _current_ready_attempt(snapshot: AuthoritativeRunSnapshot, record: StageWorkRecord) -> bool:
    if snapshot.revision.sequence < record.authority_revision.sequence:
        return False
    stages = {stage.stage_name: stage for stage in snapshot.stages}
    stage = stages.get(record.stage_name)
    if stage is None or stage.status is not StageStatus.PENDING or not stage.attempts:
        return False
    attempt = max(stage.attempts, key=lambda item: item.attempt)
    if attempt.attempt_id != record.attempt_id or attempt.status is not StageStatus.PENDING:
        return False
    for name, commit_id in record.upstream_commits.items():
        upstream = stages.get(name)
        if upstream is None or upstream.latest_commit is None or upstream.latest_commit.commit_id != commit_id:
            return False
    return True


def _advance_ready_inputs(self, record, admission, context, epochs, *, anticipated):
    """Advance host-independent IO; report whether this route can prepare before placement."""
    if record.placement.route.kind is not ExecutionRouteKind.MANAGED_AGENT:
        # A Slurm submit agent preflights its offer and GPU budget before any
        # preparation-report IO. Its route resumes through the same selector.
        return False
    profiles = (*self.config.remote_profiles, *self.config.container_capabilities)
    remote = any(_profile_satisfies_requirement(profile, record.execution_requirement) for profile in profiles)
    if anticipated and not remote:
        return False
    key = (record.run_uri, record.stage_name)
    if anticipated:
        wait = self._ready_preparations.anticipation_wait(key)
        if wait is not None:
            queued = self._ready_preparations.request_queued_ns(key, record.stage_work_id)
            if queued is not None:
                self._scheduling_waits.queued(record, queued)
                _, prepared = self._ready_preparations.request_for_descriptors(key, record.stage_work_id)
                if prepared is not None and remote:
                    self._prepared_input_descriptors(record, prepared)
            else:
                self._scheduling_waits.prequeue(record, wait)
            return True
    intent, _ = context
    if not anticipated:
        owned, prepared = self._ready_preparations.request_for_descriptors(key, record.stage_work_id)
        if owned:
            queued = self._ready_preparations.request_queued_ns(key, record.stage_work_id)
            if queued is not None:
                self._scheduling_waits.queued(record, queued)
            if prepared is not None and remote:
                self._prepared_input_descriptors(record, prepared)
            return True
    snapshot = (self._observed_ready.get(admission.admission_id)
                or self.dispatch_observations.snapshot_for_preparation(admission, epochs))
    if snapshot is None or snapshot.revision.sequence < record.authority_revision.sequence:
        self._scheduling_waits.prequeue(record, "snapshot_unavailable")
        return True
    if not _dispatch_policy_allows(self, admission, intent, snapshot, record):
        self._scheduling_waits.prequeue(record, "run_policy")
        return True
    if not _current_ready_attempt(snapshot, record):
        self._scheduling_waits.prequeue(record, "snapshot_unavailable")
        return True
    self._scheduling_waits.prequeue(record, "unknown")
    try:
        if anticipated:
            self._prepared_ready_request(record, snapshot, intent, speculative=True)
        else:
            self._prepared_ready_request(record, snapshot, intent)
    finally:
        # A queued build may already have failed by the time poll returns.
        if (timing := timing_for(context)) is not None and self._ready_preparations.request_queued_ns(
            key, record.stage_work_id,
        ) is not None:
            timing.advance("stage_preparation")
    return True


def _disabled_slurm_routes(self):
    if self.daemon is None:
        return set()
    return {identity for identity, profile in self._scheduling.retained_slurm_profiles.items() if not profile.available}


def _dispatch_route_enabled(record, disabled_routes):
    route = record.placement.route
    return (route.kind is not ExecutionRouteKind.SLURM
            or (route.profile_id, route.profile_configuration_fingerprint) not in disabled_routes)


def retry_dispatch_context(self: LocalDaemonExecution, epochs) -> None:
    """Recheck a refused dispatch demand against its current admission and exact READY attempt."""
    from loom.pipeline.orchestration import SchedulingProjectionState

    daemon = self._daemon_owner()

    def needed(admission: LocalDaemonAdmission, retry: DispatchContextRetry) -> bool | None:
        if self.continuation_context(admission, epochs) is not None or self.run_observations.awaiting_read(
            admission, epochs, daemon._result_verifications.bulk,
        ):
            return False
        disabled = _disabled_slurm_routes(self)
        record = self.stage_work_store.find_stage_work(retry.work_id)
        if (record is not None and record.scheduling_state is SchedulingProjectionState.READY
            and _dispatch_route_enabled(record, disabled)
            and not self._attempt_cancel_requested(record.run_uri, record.attempt_id)):
            return True

        # Ownership is per admission revision. Losing one producer or witness
        # need not cancel the siblings sharing this context.
        from ._action_results import launchable_page
        page, after = self.stage_work_store.ready_siblings(admission.admission_id, retry.sibling_after)
        others = tuple(r for r in page if r.stage_work_id != retry.work_id and _dispatch_route_enabled(r, disabled))
        if others:
            with self.config.connect_database(self.config.control_database) as conn:
                siblings = launchable_page(conn, others)
                if siblings:
                    retry.work_id = siblings[0].stage_work_id
                    return True
        retry.sibling_after = after
        return False if after is None else None

    daemon._contexts.retry_dispatch(epochs, daemon._lookup_schedulable_admissions, needed, self.prepare_admission_context)


def _request_stage_context(self, admission, epochs, record):
    return self.daemon._contexts.try_submit(
        admission, epochs, self.prepare_admission_context, dispatch_work_id=record.stage_work_id,
        observe_demand=lambda kind, timing: self._scheduling_waits.context_demand(record, kind, timing),
    )


def resume_ready_inputs(self, work_ids, admissions, epochs):
    """Revisit exact prerequisites ahead of discovery. The global policy still places work."""
    from loom.pipeline.orchestration import SchedulingProjectionState
    from ._action_results import launchable_page

    prepared = []
    for work_id in work_ids:
        record = self.stage_work_store.find_stage_work(work_id)
        if record is None or record.scheduling_state is not SchedulingProjectionState.READY:
            continue
        self._scheduling_waits.ready(record, scanned=True)
        admissions.include({record.admission_id})
        admission = admissions.get(record.admission_id)
        if admission is None:
            continue
        context = self.continuation_context(admission, epochs)
        if context is None:
            if not self.run_observations.awaiting_read(admission, epochs, self.daemon._result_verifications.bulk):
                _request_stage_context(self, admission, epochs, record)
            self._scheduling_waits.prequeue(record, "context_unavailable")
            continue
        prepared.append((record, admission, context))
    if not prepared:
        return
    # This is an advisory dispatch pass. Reservation and bootstrap still validate
    # the current cancellation and shared demand in their own transactions.
    with self.config.connect_database(self.config.control_database) as conn:
        allowed = {r.stage_work_id for r in launchable_page(conn, tuple(r for r, _, _ in prepared))}
    for record, admission, context in prepared:
        work_id = record.stage_work_id
        if work_id not in allowed:
            self.dispatch_observations.retire_work(admission.admission_id, work_id)
            continue
        timing = timing_for(context)
        self._scheduling_waits.context_visit(record, timing)
        hinted = timing is not None and timing.resume_work_id == work_id
        key = record.run_uri, record.stage_name
        before = self._ready_preparations.request_queued_ns(key, work_id) if hinted else None
        step = self._ready_preparations.context_resume_step(work_id) if hinted else None
        try:
            selected = self.dispatch_observations.selected(admission.admission_id, work_id)
            _advance_ready_inputs(self, record, admission, context, epochs, anticipated=not selected)
            if self._ready_preparations.request_queued_ns(key, work_id) is not None:
                self.dispatch_observations.transferred(admission, epochs, work_id)
        except Exception:
            # The selected route owns the durable decision about a failed preparation.
            continue
        finally:
            if hinted and timing is not None:
                timing.resume_work_id = None
                queued = self._ready_preparations.request_queued_ns(key, work_id)
                outcome = "new_request" if queued is not None and queued != before else (
                    "existing_request" if queued is not None else "no_request")
                if step == "descriptors" and self._ready_preparations.context_resume_step(work_id) == "owned":
                    outcome = "new_descriptors"
                timing.event("context_resume_examined", stage_work_id=work_id, outcome=outcome)


def _without_saturated_slurm_work(self, admissions, window, disabled_routes, waiting_outcomes):
    """Recheck known GPU waits before spending a context or authority read on the same wait."""
    from loom.pipeline.executors.slurm.errors import SlurmPlanningError
    from loom.pipeline.executors.slurm.ready_stage import _ready_stage_requested_gpu_count
    from .slurm_ready_stage import _slurm_operation_id
    import sqlite3

    requested = {}
    work = {}
    for record in window:
        admission = admissions.get(record.admission_id)
        if (admission is None or admission.blocked_reason != "slurm_gpu_capacity_reserved"
            or admission.state is not LocalDaemonAdmissionState.WAITING
            or record.placement.route.kind is not ExecutionRouteKind.SLURM
            or not _dispatch_route_enabled(record, disabled_routes)):
            continue
        try:
            quantity = _ready_stage_requested_gpu_count(record.placement.resource_request)
        except SlurmPlanningError:
            continue  # Normal dispatch owns resource mapping diagnostics.
        if quantity:
            operation = _slurm_operation_id(record)
            requested[operation] = quantity
            work[operation] = record
    if not requested:
        return window
    policy = self.config.slurm_admission
    if policy is None or policy.max_reserved_gpus is None:
        return window
    try:
        deferred = self.slurm_assignments.deferred_gpu_operations(requested, policy.max_reserved_gpus)
    except (sqlite3.Error, QueueServiceError):
        return window  # Fall through to normal per-stage diagnostics and reservation.
    if not deferred:
        return window
    excluded = set()
    for operation in deferred:
        record = work[operation]
        excluded.add(record.stage_work_id)
        admissions.visited_dispatch.add(("dispatch", record.run_uri, record.stage_work_id))
        self._scheduling_waits.prequeue(record, "slurm_gpu_capacity")
        self._scheduling_waits.record(record.run_uri, record.stage_name, "reservation")
        if waiting_outcomes is not None and record.admission_id in waiting_outcomes:
            waiting_outcomes[record.admission_id] = LocalDaemonExecutionOutcome(
                LocalDaemonAdmissionState.WAITING, "slurm_gpu_capacity_reserved",
            )
    return tuple(record for record in window if record.stage_work_id not in excluded)


def _schedule_window(
    self: LocalDaemonExecution, admissions: Mapping[str, LocalDaemonAdmission],
    page: tuple[StageWorkRecord, ...], *,
    waiting_outcomes: dict[str, LocalDaemonExecutionOutcome] | None = None,
) -> tuple[str, LocalDaemonExecutionOutcome] | None:
    disabled_routes = _disabled_slurm_routes(self)
    if (not any(_dispatch_route_enabled(record, disabled_routes) for record in page)
        and not any(record.admission_id in (waiting_outcomes or {}) for record in page)):
        # Disabled routes cannot retain dispatch tickets. The only remaining
        # work here is publishing a newly reconciled admission's waiting reason.
        if isinstance(admissions, SchedulingAdmissions):
            admissions.visited_dispatch.update(("dispatch", record.run_uri, record.stage_work_id) for record in page)
        for record in page:
            self._scheduling_waits.prequeue(record, "no_eligible_offer")
        return None

    decision_as_of, snapshot_time = self._daemon_owner()._accepted_snapshot()
    # Read the page's cancellation preflight over one control connection. The
    # actual reservation rechecks the current cancellation and offer.
    from ._action_results import launchable_page

    with self.config.connect_database(self.config.control_database) as conn:
        window = launchable_page(conn, page)
    if not window:
        return None
    # A release before agent acceptance reopens the existing projection. A
    # retry can reach dispatch before the next admission reconciliation sweep.
    for record in window:
        self._scheduling_waits.ready(record, scanned=True)
    if isinstance(admissions, SchedulingAdmissions):
        admissions.include({record.admission_id for record in window})
        admissions.visited_dispatch.update(
            ("dispatch", record.run_uri, record.stage_work_id) for record in window
            if record.admission_id in self._cycle_contexts
        )
        window = _without_saturated_slurm_work(self, admissions, window, disabled_routes, waiting_outcomes)
        if not window:
            return None
    daemon = self.daemon
    epochs = (None, None) if daemon is None else (daemon._epoch, daemon._scheduling_epoch)
    if daemon is not None:
        # READY projections outlive an admission sweep. Revalidate their retained
        # intent through the same bounded context loader before allocating work.
        ready_admissions: dict[str, StageWorkRecord] = {}
        for record in window:
            if _dispatch_route_enabled(record, disabled_routes):
                ready_admissions.setdefault(record.admission_id, record)
        for identity, record in ready_admissions.items():
            admission = admissions.get(identity)
            if admission is not None and self._cycle_context_revisions.get(identity) != admission.revision:
                self.discard_dispatch_context(identity, reason="admission_revision_changed")
            if admission is not None and self._cycle_context_epochs.get(identity) != epochs:
                if self.run_observations.awaiting_read(admission, epochs, daemon._result_verifications.bulk):
                    continue
                if not _request_stage_context(self, admission, epochs, record):
                    break
        # A refused load can end this pass before later retained rows are
        # visited. Every context exposed to placement still needs both fences.
        admissions = {key: value for key, value in admissions.items()
                      if self._cycle_context_epochs.get(key) == epochs
                      and self._cycle_context_revisions.get(key) == value.revision}
    contexts = self._cycle_contexts
    exhausted_admissions: set[str] = set()
    active_counts: dict[str, int] = {}
    early_work: set[str] = set()
    for record in window:
        admission = admissions.get(record.admission_id)
        if record.placement.route.kind not in {
            ExecutionRouteKind.MANAGED_AGENT,
            ExecutionRouteKind.SLURM,
        }:
            continue
        context = contexts.get(record.admission_id)
        if admission is None or context is None:
            self._scheduling_waits.prequeue(record, "context_unavailable")
            continue
        self._scheduling_waits.context_visit(record, timing_for(context))
        limit = context[0].max_parallel_stages
        if limit is not None and admission.run_uri not in active_counts:
            active_counts[admission.run_uri] = self.coordinator.run_active_assignment_count(admission.run_uri)
        if limit is not None and active_counts[admission.run_uri] >= limit:
            exhausted_admissions.add(record.admission_id)
            self._scheduling_waits.record(record.run_uri, record.stage_name, "reservation")
            self._scheduling_waits.capacity(record, "run_parallel_limit")
            self._scheduling_waits.prequeue(record, "run_parallel_limit")
        elif daemon is not None:
            try:
                if _advance_ready_inputs(self, record, admission, context, epochs, anticipated=True):
                    early_work.add(record.stage_work_id)
            except Exception:
                # Route-specific eligibility will report/retry the exact preparation.
                self._scheduling_waits.prequeue(record, "unknown")
                early_work.add(record.stage_work_id)
    remote_targets = self._remote_candidates()
    configured_hosts = {rule.agent_id for rule in self.config.agent_policy.agents}
    all_slots_full = (self.agent_id is None and bool(configured_hosts)
                      and configured_hosts.issubset(self._full_offer_hosts))
    local_candidate = (
        self._candidate_for_dispatch()
        if self.agent_id is not None and self.local_profile_ready and any(
            record.admission_id in contexts and record.admission_id in admissions
            and record.placement.route.kind is ExecutionRouteKind.MANAGED_AGENT for record in window
        )
        else None
    )
    observed_offers = {target.offer_id for _, target in remote_targets.values()}
    local_timing = self._local_offer_timing() if local_candidate is not None else None
    if local_timing is not None:
        observed_offers.add(local_timing[0])
    self._scheduling_waits.current_offers(observed_offers, epochs)

    def dispatch_snapshot(
        admission: LocalDaemonAdmission, authority: _ScopedCoordinatorAuthority, record: StageWorkRecord,
    ) -> AuthoritativeRunSnapshot | None:
        self._scheduling_waits.context_progress(record, timing_for(contexts[record.admission_id]), "selection")
        if self.daemon is None:
            return authority.open_run(admission.run_uri)
        identity = admission.admission_id
        try:
            snapshot = self.dispatch_observations.poll(
                admission, epochs, lambda: authority.open_run(admission.run_uri),
                timing=timing_for(contexts[identity]),
                work_id=record.stage_work_id, peers={peer.stage_work_id for peer in window
                    if peer.admission_id == identity and peer.placement.route.kind == record.placement.route.kind},
            )
        except Exception as error:
            with self.daemon._state_guard():
                retry = self.daemon._admission_retries.setdefault(admission.run_uri, _RecoveryRetry())
            retry.failed(error, operation_id=admission.authority_operation_id, admission_id=identity,
                         state=(admission.revision, epochs[1]))
            self.daemon._record_admission_health(identity, "unavailable")
            snapshot = None
        if snapshot is None:
            self._scheduling_waits.prequeue(record, "snapshot_unavailable")
            self._scheduling_waits.capacity(record, "snapshot_unavailable")
            self._scheduling_waits.record(record.run_uri, record.stage_name, "snapshot_unavailable")
            exhausted_admissions.add(identity)
            return None
        if not _current_ready_attempt(snapshot, record):
            self.dispatch_observations.invalidate_admission(identity)
            self._scheduling_waits.prequeue(record, "snapshot_unavailable")
            self._scheduling_waits.capacity(record, "snapshot_unavailable")
            exhausted_admissions.add(identity)
            return None
        return snapshot

    excluded_work: set[str] = set()
    attempted_slurm: set[str] = set()
    profiles = {key: target.profile for key, (_, target) in remote_targets.items()}
    candidates = [candidate for _, (candidate, _) in sorted(remote_targets.items())]
    if local_candidate is not None and local_candidate.candidate_id not in profiles:
        launch = self.config.resident_worker_launch_profile
        if launch is not None:
            profiles[local_candidate.candidate_id] = ResidentProfileDescriptor.from_dict(launch.descriptor)
            candidates.insert(0, local_candidate)
    compatible = {record.stage_work_id: frozenset(
        key for key, profile in profiles.items()
        if _profile_satisfies_requirement(profile, record.execution_requirement)
    ) for record in window if record.admission_id in contexts and record.admission_id in admissions
       and record.placement.route.kind is ExecutionRouteKind.MANAGED_AGENT}
    while True:
        managed_records = tuple(
            record
            for record in window
            if record.stage_work_id not in excluded_work
            and record.admission_id in admissions
            and record.admission_id in contexts
            and record.admission_id not in exhausted_admissions
            and record.placement.route.kind is ExecutionRouteKind.MANAGED_AGENT
        )
        # Admission fairness belongs to this shared route selector. The native
        # resident kernel still owns resource feasibility and stage selection.
        groups = tuple(dict.fromkeys(record.admission_id for record in managed_records))
        decision = None
        for admission_id in groups or (None,):
            group = tuple(record for record in managed_records if record.admission_id == admission_id)
            decision = self._scheduling.kernel(group).decide(
                work=tuple(record.to_work_item() for record in group),
                candidates=candidates,
                as_of=snapshot_time, compatible_candidates=compatible,
            )
            if decision.state is PolicyDecisionState.SELECT:
                break
        assert decision is not None  # The empty group still receives a decision.
        selected_id = (
            decision.stage_work_id
            if decision.state is PolicyDecisionState.SELECT
            else None
        )
        selected_index = next(
            (
                index
                for index, record in enumerate(window)
                if record.stage_work_id == selected_id
            ),
            len(window),
        )
        for record in window[: selected_index + 1]:
            if (
                record.stage_work_id in attempted_slurm
                or record.admission_id not in admissions
                or record.admission_id not in contexts
                or record.admission_id in exhausted_admissions
                or record.placement.route.kind is not ExecutionRouteKind.SLURM
            ):
                continue
            attempted_slurm.add(record.stage_work_id)
            admission = admissions[record.admission_id]
            intent, authority = contexts[record.admission_id]
            profile = self._slurm_profile(
                cast(str, record.placement.route.profile_id),
                cast(str, record.placement.route.profile_configuration_fingerprint),
            )
            if not profile.available:
                self._scheduling_waits.prequeue(record, "no_eligible_offer")
                self._scheduling_waits.record(record.run_uri, record.stage_name, "host_eligibility")
                if waiting_outcomes is not None and admission.admission_id in waiting_outcomes:
                    waiting_outcomes[admission.admission_id] = LocalDaemonExecutionOutcome(
                        LocalDaemonAdmissionState.WAITING, "slurm_route_unavailable_or_unmappable",
                    )
                continue
            snapshot = dispatch_snapshot(admission, authority, record)
            if snapshot is None:
                continue
            if self.daemon is not None:
                self.dispatch_observations.transferred(admission, epochs, record.stage_work_id)
            if not _dispatch_policy_allows(self, admission, intent, snapshot, record):
                self._scheduling_waits.prequeue(record, "run_policy")
                exhausted_admissions.add(record.admission_id)
                continue
            with _dispatch_offering(self, record, "execution"):
                outcome = self._dispatch_slurm_ready(
                    admission=admission,
                    intent=intent,
                    authority=authority,
                    snapshot=snapshot,
                    stage_work_id=record.stage_work_id,
                )
            if (
                outcome is not None
                and outcome.state is LocalDaemonAdmissionState.WAITING
                and waiting_outcomes is not None
                and admission.admission_id in waiting_outcomes
            ):
                # Preserve a concrete deferral without returning early and
                # starving other ready work. In-flight runs remain ACTIVE.
                waiting_outcomes[admission.admission_id] = outcome
            if (
                outcome is not None
                and outcome.state is LocalDaemonAdmissionState.ACTIVE
            ):
                self._scheduling_waits.clear(record.run_uri, record.stage_name)
                return admission.admission_id, outcome
        if selected_id is None:
            for pending in managed_records:
                target_host = pending.placement.target
                if target_host in self._full_offer_hosts or (target_host is None and all_slots_full):
                    reason = "assignment_slots_full"
                elif not candidates or (target_host is not None and not any(
                    c.attributes.get("target") == target_host for c in candidates
                )):
                    reason = "capacity_unknown"
                else:
                    reason = "no_eligible_offer"
                self._scheduling_waits.capacity(pending, reason)
                # Capacity gates an unqueued request only when its route cannot
                # prepare independently. Preserve the observed early IO blocker.
                if pending.stage_work_id not in early_work:
                    self._scheduling_waits.prequeue(pending, reason)
                self._scheduling_waits.record(pending.run_uri, pending.stage_name, "host_eligibility")
            return None
        record = _stage_work(self.stage_work_store, selected_id)
        admission = admissions.get(record.admission_id)
        if admission is None:
            excluded_work.add(record.stage_work_id)
            continue
        intent, authority = contexts[record.admission_id]
        snapshot = dispatch_snapshot(admission, authority, record)
        if snapshot is None:
            excluded_work.add(record.stage_work_id)
            continue
        if not _dispatch_policy_allows(self, admission, intent, snapshot, record):
            if self.daemon is not None:
                self.dispatch_observations.invalidate_admission(record.admission_id)
            self._scheduling_waits.prequeue(record, "run_policy")
            self._scheduling_waits.capacity(record, "run_policy")
            exhausted_admissions.add(record.admission_id)
            continue
        candidate_id = cast(str, decision.candidate_id)
        remote_target = remote_targets.get(candidate_id)
        if remote_target is not None:
            blocker = self._remote_preparation_wait(intent=intent, snapshot=snapshot, record=record)
            if (daemon is not None and (blocker == "attempt_preparation_error"
                    or self._ready_preparations.request_queued_ns((record.run_uri, record.stage_name), record.stage_work_id) is not None)):
                self.dispatch_observations.transferred(admission, epochs, record.stage_work_id)
            if blocker is not None:
                self._scheduling_waits.capacity(record, blocker)
                self._scheduling_waits.record(record.run_uri, record.stage_name, blocker)
                excluded_work.add(record.stage_work_id)
                continue
        timing = ((remote_target[1].offer_id, remote_target[1].expires_ns)
                  if remote_target is not None else local_timing)
        if timing is not None:
            available = self._ready_preparations.request_available_ns(
                (record.run_uri, record.stage_name), record.stage_work_id,
            )
            self._scheduling_waits.eligible(record, *timing, available)
        try:
            self._scheduling_waits.prequeue(record, "unknown")
            with _dispatch_offering(self, record, "execution"):
                started = self._execute(
                    admission=admission,
                    intent=intent,
                    authority=authority,
                    snapshot=snapshot,
                    record=record,
                    decision=decision,
                    remote_targets={
                        key: value[1] for key, value in remote_targets.items()
                    },
                    decision_as_of=decision_as_of,
                    execution_started=lambda: None,
                )
        except ManagedOfferUnavailable:
            self._scheduling_waits.capacity(record, "capacity_unknown")
            candidates = [item for item in candidates if item.candidate_id != candidate_id]
            continue
        except ManagedLocalError as exc:
            # The reserve operation is the final capacity and
            # max-parallel CAS.  A concurrent run-limit loser is
            # bypassed, while other offer/reservation failures end this
            # turn so an unresolved offer cannot be reinterpreted.
            if str(exc) == "run active-assignment limit reached":
                self._scheduling_waits.capacity(record, "run_parallel_limit")
                exhausted_admissions.add(record.admission_id)
                continue
            self._scheduling_waits.capacity(record, "capacity_unknown")
            return None
        if daemon is not None and (started or self._ready_preparations.request_queued_ns(
            (record.run_uri, record.stage_name), record.stage_work_id,
        ) is not None):
            self.dispatch_observations.transferred(admission, epochs, record.stage_work_id)
        if not started:
            excluded_work.add(record.stage_work_id)
            continue
        self._scheduling_waits.clear(record.run_uri, record.stage_name)
        return admission.admission_id, LocalDaemonExecutionOutcome(
            LocalDaemonAdmissionState.ACTIVE,
            "assignment was durably accepted",
        )


def _profile_satisfies_requirement(
    profile: ResidentProfileDescriptor | SubmittedContainerCapability,
    requirement: ManagedExecutionRequirement,
) -> bool:
    """Compare inert identities before any reservation or delivery."""

    if isinstance(requirement, SubmittedContainerRequirement):
        return isinstance(profile, SubmittedContainerCapability) and profile.satisfies(requirement)
    if isinstance(profile, SubmittedContainerCapability):
        return False
    return (
        profile.project_fingerprint == requirement.project_fingerprint
        and profile.environment_fingerprint == requirement.environment_fingerprint
        and profile.executor_fingerprint == requirement.executor_fingerprint
    )


def _stage_work(store: SQLiteStageWorkStore, stage_work_id: str) -> StageWorkRecord:
    record = store.find_stage_work(stage_work_id)
    if record is None:
        raise QueueServiceError("selected stage work disappeared before reservation")
    return record
