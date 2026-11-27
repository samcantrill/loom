"""Protected production composition for the managed-local daemon."""

from __future__ import annotations

from loom.serialization.configuration import read_configuration_json

from loom._sqlite_policy import SQLitePolicy, connect_existing

from . import _coordinator_run_progress as _run_progress
from ._coordinator_run_progress import (
    LocalDaemonExecutionOutcome as LocalDaemonExecutionOutcome,
    _profile_satisfies_requirement,
)
from ._ready_window import ReadyWindowScheduler, ScanYield
from ._coordinator_run_authority import _ScopedCoordinatorAuthority as _ScopedCoordinatorAuthority

from ._action_results import action_attempt_cancelled, action_attempt_needed, attach_action_fence
from ._continuation import ContinuationConflict, ContinuationPending
from ._embedded_recovery import EmbeddedRecovery
from ._recovery_retry import RecoveryWorkers, _RecoveryRetry
from ._run_observations import DispatchObservations, ObservationSteps, RunObservations, RunSteps, TerminalSteps
from ._slurm_admission import SlurmAdmissionDeferred
from . import _slurm_retry

from .shared_execution import SHARED_EXECUTION_CAPABILITY, STAGING_CONTINUATION_CAPABILITY, attributes as shared_attributes, qualifications

from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
from ._validated_context_cache import ValidatedContextCache
from ._phase_timing import phase
from ._slurm_task_page import TaskFacts, read_recoveries, read_task_page
from threading import Lock
from time import monotonic, monotonic_ns
from types import MappingProxyType
from typing import Any, cast

from loom.artifacts import ArtifactRef
from loom.diagnostics.diagnostic_failure import project_diagnostic_failure
from loom.pipeline.execution import StageWorkerRequest
from loom.pipeline.execution.reliability import (
    record_resolved_reliability_policy_fact,
    record_retry_decision_for_stage_result,
    record_stage_reliability_transition,
)
from loom.pipeline.execution.models import (
    EXECUTION_FAILURE_SCHEMA_VERSION,
    ExecutionFailure,
    StageWorkerResult,
    redact_executor_metadata,
)
from loom.pipeline.reliability import (
    RetryDecisionRecord,
    StageAttemptTransaction,
    StageAttemptTransactionState,
    TimeoutOutcomeRecord,
)
from loom.pipeline.reliability import ReliabilityPolicy
from loom.pipeline.executors.slurm.ready_stage import (
    _ready_stage_requested_gpu_count as _slurm_requested_gpu_count,
    ReadyStageState,
    SlurmReadyStageProfile,
    SlurmReadyStageSubmission,
    map_ready_stage,
)
from loom.pipeline.executors.slurm.errors import (
    SlurmPlanningError,
    SlurmResourceMappingError,
)
from loom.pipeline.execution.errors import PlanExecutionError
from loom.pipeline.planning.errors import StageFingerprintError
from loom.pipeline.execution.lifecycle import bind_stage_inputs
from loom.queue._managed_local import (
    AgentResourceProvider,
    AssignmentState,
    ManagedAssignment,
    ManagedLocalError,
    ManagedOfferSnapshot,
    ManagedOfferUnavailable,
    ObserveRequest,
    ObserveResult,
    SQLiteAgentJournal,
    SQLiteCoordinatorAssignments,
    _assignment_from_dict,
    _read_decline_reason,
    _compose_agent_resource_providers,
    _persist_managed_result,
    _release_revision,
    _prepare_local_workspace,
    _run_reserved_local_assignment,
    _require_agent_journal_schema,
    _require_coordinator_assignment_schema,
    run_managed_local_assignment,
)
from loom.pipeline.orchestration import (
    ExecutionRequirement,
    ManagedExecutionRequirement,
    SchedulingProjectionState,
    SQLiteStageWorkStore,
    _raise_for_store_schema,
    StageWorkRecord,
)
from loom.pipeline.planning import (
    StageFingerprintRecord,
    AttemptReadiness,
    ExecutionPlan,
    PlanAction,
    StagePlan,
    build_stage_fingerprint,
)
from loom.pipeline.runtime import (
    ExecutionRouteKind,
    RunOptions,
    ResolvedStagePlacement,
    ResolvedStageRuntimeOptions,
    parallel_execution_options,
    resolve_run_runtime,
)
from loom.pipeline.specs import PipelineSpec, parse_pipeline_config
from loom.pipeline.status import RunStatus, StageStatus
from loom.pipeline.stores import (
    AuthorityStoreError,
    CancellationEpochRequest,
    CoordinatorAdmissionRequest,
    LocalRunStore,
    RunReliabilityStore,
)
from loom.pipeline.stores.read_models import (
    AuthoritativeRunSnapshot,
    BackendRevision,
    LifecycleReason,
    ReliabilityPolicyFact,
    ReliabilityPolicyScope,
    ReliabilityStatusDetail,
)
from loom.pipeline.stores.authority import (
    ExecutionFence,
    PreparedAttemptBindRejected,
)
from loom.scheduling import (
    Candidate,
    CapacityAtom,
    ComponentRegistry,
    ExactQuantity,
    HardConstraintEvaluator,
    PreferenceScorer,
    ResourceAvailabilityEnvelope,
    ResourceInventoryEnvelope,
    ResourcePlanner,
    SchedulingComponentDescriptor,
    SchedulingError,
    SchedulingKernel,
    SchedulingPolicy,
)
from loom.serialization import (
    PlainData,
    ensure_plain_data,
    freeze_plain_data,
    thaw_plain_data,
)
from loom.timestamps import parse_timestamp, utc_timestamp

from .errors import QueueConflictError, QueueServiceError
from .coordinator_authority import (
    CoordinatorAuthorityFactory,
    CoordinatorAuthorityStore,
)
from .submitted_execution import SELECTED_INPUT_WORKER_CONTRACT, SubmittedContainerCapability, SUBMITTED_CONTAINER_CAPABILITY
from ._remote_stage_execution import (
    _execution_target_id,
    ResidentProfileDescriptor,
    _ResidentAssignmentBundle,
    _ResidentAssignmentWorkspace,
    _RemoteExecutionReport,
    _validate_remote_semantic_data,
)
from ._agent_process_supervisor import (
    AgentProcessSupervisorClient,
    AgentProcessSupervisorError,
    SupervisorLaunchState,
    SupervisorLaunchConfiguration,
)
from .agent_sessions import (
    AgentAssignmentControl,
    AgentOffer,
    _managed_containment_evidence,
    _target_remote_delivery,
)
from .local_daemon import (
    LocalDaemon,
    LocalDaemonAdmission,
    LocalDaemonAdmissionState,
    LocalDaemonConfig,
    LocalDaemonSchedulingComponents,
    ManagedRecoveryTarget,
    RecoverUnknownAssignment,
    SlurmRecoveryTarget,
    _default_scheduling_components,
)
from ._context_preparation import PreparedAdmissionContext
from ._context_timing import timing_for
from ._coordinator_transactions import sqlite_busy
from .local_daemon_runtime import load_managed_local_runtime_record
from ._agent_slurm import AgentSlurmJobs, SlurmSubmissionProjection
from .slurm_ready_stage import (
    SQLiteSlurmStageAssignments,
    SlurmAgentTaskRecord,
    SlurmStageAssignment,
    SlurmStageDelivery,
    SlurmStageRecord,
    _require_schema as _require_slurm_assignment_schema,
)


_SLURM_STORAGE_LIMIT = 32


class _ReservationBusy(ManagedLocalError):
    """A reader or writer prevented this scheduling turn from committing."""


class _SlurmPublicationRequired(Exception):
    """Shared-output verification awaiting fresh authority before acceptance."""

    def __init__(self, execution, record, fence):
        super().__init__("SLURM output verification remains pending")
        self.execution, self.record, self.fence = execution, record, fence
        self.roots = freeze_plain_data(execution.config.coordinator_shared_roots)
        self.prepared = None

    def prepare(self):
        from ._shared_publication import prepare_publication

        self.prepared = prepare_publication(
            self.record.delivery, self.record.report, self.roots,
            agent_id=self.record.assignment.agent_id, fence=self.fence,
        )

    def prepare_guarded(self):
        with self.execution._daemon_owner()._publication_guards.hold(self.record.assignment.assignment_id):
            self.prepare()

    def validates(self, execution, record, fence):
        return (
            self.prepared is not None and self.execution is execution
            and self.fence == fence and self.record.assignment == record.assignment
            and self.record.delivery == record.delivery and self.record.report == record.report
            and self.record.bootstrap_incarnation == record.bootstrap_incarnation
            and self.record.fence == record.fence
            and self.roots == freeze_plain_data(execution.config.coordinator_shared_roots)
        )


class _SlurmRetentionRequired(Exception):
    """Validated release continuation; never a wire acknowledgement."""

    def __init__(self, execution: LocalDaemonExecution, record: SlurmStageRecord, evidence: Mapping[str, PlainData]):
        super().__init__("SLURM recovery retention remains pending")
        self.execution = execution
        self.record = record
        self.evidence = cast(Mapping[str, PlainData], freeze_plain_data(evidence, path="SLURM release evidence"))
        self.roots = cast(Mapping[str, PlainData], freeze_plain_data(execution.config.coordinator_shared_roots, path="SLURM release roots"))
        self.completed = False
        self.prepared = None

    def retain(self) -> None:
        from ._shared_recovery import prepare_retention

        from ._phase_timing import phase
        with phase("slurm.recovery_retention", operation_id=self.record.assignment.operation_id), self.execution._daemon_owner()._connection() as conn:
            self.prepared = prepare_retention(
                conn,
                {"provider_release_proof_json": self.evidence["release"], "fence": self.record.fence},
                self.record.delivery, self.roots,
                agent_id=self.record.assignment.agent_id,
            )
        self.completed = True

    def commit(self) -> None:
        from ._shared_recovery import commit_retention

        with self.execution._daemon_owner()._connection() as conn:
            commit_retention(conn, self.prepared)
            conn.commit()

    def retain_guarded(self) -> None:
        with self.execution._daemon_owner()._publication_guards.hold(self.record.assignment.assignment_id):
            self.retain()

    def validates(self, execution: LocalDaemonExecution, record: SlurmStageRecord,
                  evidence: Mapping[str, PlainData]) -> bool:
        return (
            self.completed and self.execution is execution
            and self.record.assignment == record.assignment
            and self.record.fence == record.fence
            and self.record.bootstrap_incarnation == record.bootstrap_incarnation
            and self.record.delivery == record.delivery
            and self.evidence == freeze_plain_data(evidence, path="SLURM release evidence")
            and self.roots == freeze_plain_data(execution.config.coordinator_shared_roots, path="SLURM release roots")
        )


@dataclass(frozen=True)
class _LocalCapacityObservation:
    candidate: Candidate
    observations: Mapping[str, ObserveResult]
    descriptors: Mapping[str, SchedulingComponentDescriptor]
    sampled_at: float


@dataclass(frozen=True, slots=True)
class ManagedLocalIntent:
    plan: ExecutionPlan
    runtime: Mapping[str, ResolvedStageRuntimeOptions]
    placements: Mapping[str, ResolvedStagePlacement]
    execution_requirements: Mapping[str, ManagedExecutionRequirement]
    pipeline: PipelineSpec
    digest: str
    max_parallel_stages: int | None
    continue_independent: bool = False
    project_contracts_present: bool = True




def _worker_runtime(
    intent: ManagedLocalIntent, stage_name: str
) -> ResolvedStageRuntimeOptions:
    """Join the immutable post-demand placement to a worker's runtime handoff."""

    placement = intent.placements[stage_name]
    return replace(
        intent.runtime[stage_name],
        resources=placement.resource_request,
        resource_policy=placement.resource_policy,
        resource_selection=placement.resource_selection,
    )


def _require_retained_resource_handoff_match(
    retained_runtime: Mapping[str, object],
    expected_runtime: ResolvedStageRuntimeOptions,
) -> None:
    """Reject a retained worker whose resource meaning differs from placement.

    This deliberately compares the persisted plain-data handoff rather than
    object identity: durable decoders can yield tuples or immutable maps, while
    placement remains the authority for demand, policy, and concrete selection.
    """

    fields = ("resources", "resource_policy", "resource_selection")
    if any(field not in retained_runtime for field in fields):
        raise QueueConflictError(
            "retained worker resource handoff is incomplete; prepare a fresh identity"
        )
    expected = expected_runtime._to_worker_metadata()
    retained = {field: retained_runtime[field] for field in fields}
    projected = {field: expected[field] for field in fields}
    try:
        retained_plain = thaw_plain_data(
            freeze_plain_data(retained, path="retained worker resource handoff"),
            path="retained worker resource handoff",
        )
    except Exception as exc:
        raise QueueConflictError(
            "retained worker resource handoff is invalid; prepare a fresh identity"
        ) from exc
    if retained_plain != projected:
        raise QueueConflictError(
            "retained worker resource handoff differs from placement; investigate retained input or prepare a fresh identity"
        )


def _validate_agent_provider_composition(
    providers: Sequence[AgentResourceProvider],
    planners: Mapping[str, ResourcePlanner],
) -> dict[str, AgentResourceProvider]:
    """Reject provider/planner skew before an offer can expose capacity.

    Providers are checked one at a time.  In particular, a CPU provider is
    never compared with a GPU planner merely because both are configured.
    """

    for provider in providers:
        if (
            not hasattr(provider, "descriptor")
            or not hasattr(provider, "claim_contracts")
            or not callable(getattr(provider, "observe", None))
        ):
            raise QueueServiceError("agent resource provider is invalid")
        kind = provider.descriptor.kind
        planner = planners.get(kind)
        if planner is None:
            raise QueueServiceError(
                f"agent resource provider has no active planner for {kind!r}"
            )
        if not set(provider.claim_contracts) & set(planner.claim_contracts):
            raise QueueServiceError(
                f"agent resource provider has no claim-contract intersection for {kind!r}"
            )
        if any(contract.kind != kind for contract in provider.claim_contracts):
            raise QueueServiceError(
                f"agent resource provider has an invalid claim contract for {kind!r}"
            )
    try:
        return _compose_agent_resource_providers(providers)
    except ManagedLocalError as exc:
        raise QueueServiceError(str(exc)) from exc


def _provider_composition_fingerprint(
    providers: Mapping[str, AgentResourceProvider],
) -> str:
    """Compare provider contracts by their public, configuration-owned identity."""

    payload = [
        {
            "resource_kind": kind,
            "descriptor": provider.descriptor.to_dict(),
            "claim_contracts": [
                contract.to_dict()
                for contract in sorted(
                    provider.claim_contracts, key=lambda item: item.key
                )
            ],
        }
        for kind, provider in sorted(providers.items())
    ]
    return hashlib.sha256(
        json.dumps(
            payload, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
    ).hexdigest()


def _production_preference_scorers() -> Mapping[str, PreferenceScorer]:
    """Compatibility-free view of the explicit built-in composition."""

    return {
        item.descriptor.kind: item
        for item in _default_scheduling_components().preference_scorers
    }


@dataclass(frozen=True, slots=True)
class _CoordinatorSchedulingEpoch:
    """One immutable active/retained coordinator scheduling composition."""

    epoch_id: str
    registry: ComponentRegistry
    planner_kinds: tuple[str, ...]
    hard_evaluator_kinds: tuple[str, ...]
    preference_scorer_kinds: tuple[str, ...]
    policy_kind: str
    active_slurm_profiles: Mapping[str, SlurmReadyStageProfile]
    retained_slurm_profiles: Mapping[tuple[str, str], SlurmReadyStageProfile]

    def available_slurm_profiles(
        self,
    ) -> dict[tuple[str, str], SlurmReadyStageProfile]:
        profiles = dict(self.retained_slurm_profiles)
        profiles.update(
            {
                (profile.profile_id, profile.configuration_fingerprint): profile
                for profile in self.active_slurm_profiles.values()
            }
        )
        return profiles

    def active_planners(self) -> dict[str, ResourcePlanner]:
        return {
            kind: cast(ResourcePlanner, self.registry.active(kind))
            for kind in self.planner_kinds
        }

    def planners_for_record(
        self, record: StageWorkRecord
    ) -> dict[str, ResourcePlanner]:
        planners = self.active_planners()
        planners.update(
            {
                kind: cast(ResourcePlanner, self.registry.retained(descriptor))
                for kind, descriptor in record.placement.planner_descriptors.items()
            }
        )
        return planners

    def kernel(self, records: Sequence[StageWorkRecord]) -> SchedulingKernel:
        active_planners = self.active_planners()
        active_hard = {
            kind: cast(HardConstraintEvaluator, self.registry.active(kind))
            for kind in self.hard_evaluator_kinds
        }
        active_preferences = {
            kind: cast(PreferenceScorer, self.registry.active(kind))
            for kind in self.preference_scorer_kinds
        }
        work_planners: dict[str, dict[str, ResourcePlanner]] = {}
        work_hard: dict[str, dict[str, HardConstraintEvaluator]] = {}
        work_preferences: dict[str, dict[str, PreferenceScorer]] = {}
        for record in records:
            planners = dict(active_planners)
            planners.update(
                {
                    kind: cast(ResourcePlanner, self.registry.retained(descriptor))
                    for kind, descriptor in record.placement.planner_descriptors.items()
                }
            )
            hard_descriptors: dict[str, SchedulingComponentDescriptor] = {}
            for spec in record.placement.hard_constraints:
                if spec.descriptor is None:
                    raise QueueConflictError(
                        "referenced hard evaluator descriptor is unavailable"
                    )
                _add_exact_descriptor(hard_descriptors, spec.evaluator, spec.descriptor)
            hard = dict(active_hard)
            hard.update(
                {
                    kind: cast(
                        HardConstraintEvaluator, self.registry.retained(descriptor)
                    )
                    for kind, descriptor in hard_descriptors.items()
                }
            )
            preference_descriptors: dict[str, SchedulingComponentDescriptor] = {}
            for spec in record.placement.preferences:
                if spec.descriptor is None:
                    raise QueueConflictError(
                        "referenced preference scorer descriptor is unavailable"
                    )
                _add_exact_descriptor(
                    preference_descriptors, spec.scorer, spec.descriptor
                )
            preferences = dict(active_preferences)
            preferences.update(
                {
                    kind: cast(PreferenceScorer, self.registry.retained(descriptor))
                    for kind, descriptor in preference_descriptors.items()
                }
            )
            work_planners[record.stage_work_id] = planners
            work_hard[record.stage_work_id] = hard
            work_preferences[record.stage_work_id] = preferences
        policy = cast(SchedulingPolicy, self.registry.active(self.policy_kind))
        return SchedulingKernel(
            planners=active_planners,
            hard_evaluators=active_hard,
            preference_scorers=active_preferences,
            work_planners=work_planners,
            work_hard_evaluators=work_hard,
            work_preference_scorers=work_preferences,
            policy=policy,
            component_epoch=self.epoch_id,
        )


@dataclass(frozen=True, slots=True)
class _CoordinatorReloadPlan:
    """Complete validated owner-local replacement installed by one live swap."""

    scheduling: _CoordinatorSchedulingEpoch
    providers: Mapping[str, AgentResourceProvider]
    local_capacity: tuple[CapacityAtom, ...]
    capacity: tuple[CapacityAtom, ...]
    coordinator: SQLiteCoordinatorAssignments
    authority_for_run: CoordinatorAuthorityFactory


def _add_exact_descriptor(
    values: dict[str, SchedulingComponentDescriptor],
    kind: str,
    descriptor: SchedulingComponentDescriptor,
) -> None:
    current = values.setdefault(kind, descriptor)
    if current != descriptor:
        raise QueueConflictError(
            "one work item cannot mix component versions for one kind"
        )


def _build_scheduling_epoch(
    *,
    epoch_id: str,
    composition: LocalDaemonSchedulingComponents,
    active_slurm_profiles: Mapping[str, SlurmReadyStageProfile],
    retained_slurm_profiles: Mapping[tuple[str, str], SlurmReadyStageProfile]
    | None = None,
    current: _CoordinatorSchedulingEpoch | None = None,
    referenced_descriptors: Sequence[SchedulingComponentDescriptor] = (),
) -> _CoordinatorSchedulingEpoch:
    registry = ComponentRegistry(epoch_id=epoch_id)
    active_components = (
        *composition.planners,
        *composition.hard_evaluators,
        *composition.preference_scorers,
        composition.policy,
    )
    for component in active_components:
        registry.register(component)
    if referenced_descriptors and current is None:
        raise QueueConflictError("retained components require an existing epoch")
    active_by_key = {
        component.descriptor.key: component for component in active_components
    }
    for descriptor in sorted(
        {item.key: item for item in referenced_descriptors}.values(),
        key=lambda item: item.key,
    ):
        assert current is not None
        try:
            retained = current.registry.retained(descriptor)
        except SchedulingError as exc:
            raise QueueConflictError(
                "referenced scheduling component is unavailable"
            ) from exc
        replacement = active_by_key.get(descriptor.key)
        if replacement is not None:
            if replacement is not retained:
                raise QueueConflictError(
                    "scheduling reload would reinterpret a retained component"
                )
            continue
        registry.register(retained, active=False)
    registry.freeze()
    return _CoordinatorSchedulingEpoch(
        epoch_id=epoch_id,
        registry=registry,
        planner_kinds=tuple(item.resource_kind for item in composition.planners),
        hard_evaluator_kinds=tuple(
            item.descriptor.kind for item in composition.hard_evaluators
        ),
        preference_scorer_kinds=tuple(
            item.descriptor.kind for item in composition.preference_scorers
        ),
        policy_kind=composition.policy.descriptor.kind,
        active_slurm_profiles=MappingProxyType(dict(active_slurm_profiles)),
        retained_slurm_profiles=MappingProxyType(dict(retained_slurm_profiles or {})),
    )


@dataclass(frozen=True, slots=True)
class _RemoteCandidateTarget:
    agent_id: str
    session_id: str
    offer_id: str
    availability_revision: str
    scheduling_availability_revision: str
    inventory_revision: str
    offer: AgentOffer
    profile: ResidentProfileDescriptor | SubmittedContainerCapability
    availability_atoms: tuple[CapacityAtom, ...]
    reflected_claim_ids: tuple[str, ...]
    expires_ns: int = 0


def _replacement_scheduling_identities(
    *,
    offer_id: str,
    availability_revision: str,
    withheld_claim_ids: tuple[str, ...],
) -> tuple[str, str]:
    """Give each coordinator-owned net-capacity projection a fresh identity."""

    withheld = json.dumps(withheld_claim_ids, sort_keys=True, separators=(",", ":"))
    scheduling_offer_id = (
        "replacement-offer-"
        + hashlib.sha256(
            f"{offer_id}\0{availability_revision}\0{withheld}".encode("utf-8")
        ).hexdigest()
    )
    scheduling_availability_revision = (
        "replacement-availability-"
        + hashlib.sha256(
            f"{availability_revision}\0{withheld}".encode("utf-8")
        ).hexdigest()
    )
    return scheduling_offer_id, scheduling_availability_revision


def _connect_existing_sqlite(path: Path, *, sqlite_policy: SQLitePolicy | None = None) -> sqlite3.Connection:
    if sqlite_policy is not None:
        return connect_existing(path, policy=sqlite_policy, isolation_level="")
    return sqlite3.connect(f"{path.resolve().as_uri()}?mode=rw", uri=True)


def _coordinator_capacity(config: LocalDaemonConfig) -> tuple[CapacityAtom, ...]:
    """Protected upper bounds for local and policy-authorized agent namespaces."""

    maximum = 2**63 - 1
    local_atoms = config.agent_resource_capacity
    amounts: dict[tuple[str, str], tuple[int, str]] = {}
    gpu_atoms: list[CapacityAtom] = []
    for atom in local_atoms:
        if atom.owner_resource_kind == "gpu":
            gpu_atoms.append(atom)
            continue
        if atom.amount.denominator != 1:
            raise QueueServiceError(
                "coordinator capacity requires integral non-GPU provider atoms"
            )
        amounts[atom.key] = (atom.amount.numerator, atom.unit)
    for rule in config.agent_policy.agents:
        amounts[("cpu", f"{rule.agent_id}:cpu")] = (maximum, "count")
        amounts[("memory", f"{rule.agent_id}:memory")] = (maximum, "B")
        gpu_atoms.extend(
            device.capacity_atom(f"{rule.agent_id}:{device.device_id}")
            for device in rule.gpu_devices
        )
    return tuple(
        CapacityAtom(kind, key, ExactQuantity(amount), unit, ExactQuantity(1))
        for (kind, key), (amount, unit) in sorted(amounts.items())
    ) + tuple(gpu_atoms)


def ensure_child_release_indexes(conn: sqlite3.Connection) -> None:
    """Scope cancellation probes to the child's live native and SLURM rows."""
    conn.execute("CREATE INDEX IF NOT EXISTS coordinator_unreleased_run "
                 "ON coordinator_assignments(run_uri) WHERE state != 'released'")
    conn.execute("CREATE INDEX IF NOT EXISTS slurm_unreleased_run "
                 "ON slurm_stage_assignments(run_uri) WHERE state != 'released'")


def initialize_local_daemon_owner_stores(
    config: LocalDaemonConfig,
    *,
    coordinator_id: str = "coordinator",
    agent_id: str | None = "agent",
) -> None:
    """Create the two current runtime-owner stores for a fresh daemon root."""

    capacity = _coordinator_capacity(config)
    SQLiteStageWorkStore(config.execution_database, sqlite_policy=config.sqlite_policy)._initialize()
    SQLiteCoordinatorAssignments(config.execution_database, capacity, sqlite_policy=config.sqlite_policy)._initialize()
    SlurmSubmissionProjection(
        config.execution_database, _allow_initialize=True,
        sqlite_policy=config.sqlite_policy, schema_version=config.slurm_schema_version,
    )._open_existing()
    SQLiteSlurmStageAssignments(
        config.execution_database, config.slurm_transfer_root,
        sqlite_policy=config.sqlite_policy, schema_version=config.slurm_schema_version,
    )._initialize()
    with config.connect_database(config.execution_database) as conn:
        ensure_child_release_indexes(conn)
    _bind_owner_store(
        config.execution_database, role="coordinator", stable_id=coordinator_id
    , sqlite_policy=config.sqlite_policy)
    if agent_id is not None:
        SQLiteAgentJournal(config.agent_journal, sqlite_policy=config.sqlite_policy)._initialize()
        assert config.agent_root is not None
        if config.slurm_profiles:
            AgentSlurmJobs.initialize(config.agent_root, sqlite_policy=config.sqlite_policy)
        _bind_owner_store(config.agent_journal, role="local-agent", stable_id=agent_id, sqlite_policy=config.sqlite_policy)
    _initialize_owner_status_revisions(config)


def local_daemon_owner_stores_available(
    config: LocalDaemonConfig,
    *,
    coordinator_id: str = "coordinator",
    agent_id: str | None = "agent",
) -> bool:
    """Whether both retained runtime owners can still be opened read-only."""

    try:
        _require_local_daemon_owner_stores(
            config, coordinator_id=coordinator_id, agent_id=agent_id
        )
    except QueueServiceError:
        return False
    return True


def _require_local_daemon_owner_stores(
    config: LocalDaemonConfig,
    *,
    coordinator_id: str,
    agent_id: str | None,
) -> None:
    """Check the same owners without discarding a failed proof's cause."""

    try:
        # Other shared-store readers can recover SQLite journals in place.
        # Admit Slurm storage read-only before any of those writable opens.
        SQLiteSlurmStageAssignments(
            config.execution_database,
            config.slurm_transfer_root,
            _allow_initialize=False,
            sqlite_policy=config.sqlite_policy, schema_version=config.slurm_schema_version,
        )._open_existing()
        # These projections share one database. Read their schemas and the
        # retained owner binding from the same configured connection and snapshot.
        with closing(_connect_existing_sqlite(config.execution_database, sqlite_policy=config.sqlite_policy)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN")
            _raise_for_store_schema(conn)
            _require_coordinator_assignment_schema(conn)
            SlurmSubmissionProjection(
                config.execution_database, schema_version=config.slurm_schema_version,
            )._require_schema(conn)
            _verify_owner_store_binding(
                conn, role="coordinator", stable_id=coordinator_id
            )
            axes = {
                str(row[0])
                for row in conn.execute(
                    "SELECT axis FROM local_daemon_status_revisions"
                )
            }
        agent_revision = True
        if agent_id is not None:
            with closing(_connect_existing_sqlite(config.agent_journal, sqlite_policy=config.sqlite_policy)) as conn:
                conn.row_factory = sqlite3.Row
                conn.execute("BEGIN")
                _require_agent_journal_schema(conn)
                _verify_owner_store_binding(
                    conn, role="local-agent", stable_id=agent_id
                )
                agent_revision = conn.execute(
                    "SELECT revision FROM local_daemon_status_revision"
                ).fetchone()
        if not {"scheduling", "assignment"}.issubset(axes) or agent_revision is None:
            raise QueueServiceError(
                "retained daemon owner status revisions are unavailable"
            )
    except Exception as exc:
        raise QueueServiceError("retained daemon owner state is unavailable") from exc


def local_daemon_owner_work_is_retained(
    config: LocalDaemonConfig,
    *,
    coordinator_id: str,
    agent_id: str | None,
) -> bool:
    """Return only a validated cross-owner retained-work result."""

    _require_local_daemon_owner_stores(
        config, coordinator_id=coordinator_id, agent_id=agent_id
    )
    if agent_id is None:
        return False
    try:
        journal = SQLiteAgentJournal(config.agent_journal, _allow_initialize=False, sqlite_policy=config.sqlite_policy)
        coordinator = SQLiteCoordinatorAssignments(
            config.execution_database,
            _coordinator_capacity(config),
            _allow_initialize=False,
         sqlite_policy=config.sqlite_policy)
        return bool(journal.retained_claim_commands()) or bool(
            coordinator.retained_assignments(agent_id=config.machine_id)
        )
    except ManagedLocalError as exc:
        raise QueueServiceError(
            "local daemon retained-work proof is unavailable"
        ) from exc


def _bind_owner_store(path: Path, *, role: str, stable_id: str, sqlite_policy: SQLitePolicy | None = None) -> None:
    with _connect_existing_sqlite(path, sqlite_policy=sqlite_policy) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS local_daemon_owner_identity "
            "(role TEXT PRIMARY KEY, stable_id TEXT NOT NULL)"
        )
        rows = tuple(
            conn.execute("SELECT role, stable_id FROM local_daemon_owner_identity")
        )
        if not rows:
            conn.execute(
                "INSERT INTO local_daemon_owner_identity(role, stable_id) VALUES (?, ?)",
                (role, stable_id),
            )
        elif rows != ((role, stable_id),):
            raise sqlite3.DatabaseError("retained daemon owner identity is invalid")
        conn.commit()


def _verify_owner_store_binding(
    conn: sqlite3.Connection, *, role: str, stable_id: str
) -> None:
    rows = tuple(
        tuple(row) for row in conn.execute("SELECT role, stable_id FROM local_daemon_owner_identity")
    )
    if rows != ((role, stable_id),):
        raise sqlite3.DatabaseError("retained daemon owner identity is invalid")


def _initialize_owner_status_revisions(config: LocalDaemonConfig) -> None:
    with config.connect_database(config.execution_database) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS local_daemon_status_revisions (
                axis TEXT PRIMARY KEY,
                revision INTEGER NOT NULL
            );
            INSERT OR IGNORE INTO local_daemon_status_revisions(axis, revision)
                VALUES ('scheduling', 0), ('assignment', 0);
            CREATE TRIGGER IF NOT EXISTS local_daemon_scheduling_insert
                AFTER INSERT ON stage_work
                BEGIN UPDATE local_daemon_status_revisions
                    SET revision = revision + 1 WHERE axis = 'scheduling'; END;
            CREATE TRIGGER IF NOT EXISTS local_daemon_scheduling_update
                AFTER UPDATE ON stage_work
                BEGIN UPDATE local_daemon_status_revisions
                    SET revision = revision + 1 WHERE axis = 'scheduling'; END;
            CREATE TRIGGER IF NOT EXISTS local_daemon_preparation_insert
                AFTER INSERT ON preparation_intents
                BEGIN UPDATE local_daemon_status_revisions
                    SET revision = revision + 1 WHERE axis = 'scheduling'; END;
            CREATE TRIGGER IF NOT EXISTS local_daemon_assignment_insert
                AFTER INSERT ON coordinator_assignments
                BEGIN UPDATE local_daemon_status_revisions
                    SET revision = revision + 1 WHERE axis = 'assignment'; END;
            CREATE TRIGGER IF NOT EXISTS local_daemon_assignment_update
                AFTER UPDATE ON coordinator_assignments
                BEGIN UPDATE local_daemon_status_revisions
                    SET revision = revision + 1 WHERE axis = 'assignment'; END;
            CREATE TRIGGER IF NOT EXISTS local_daemon_offer_insert
                AFTER INSERT ON coordinator_offers
                BEGIN UPDATE local_daemon_status_revisions
                    SET revision = revision + 1 WHERE axis = 'assignment'; END;
            CREATE TRIGGER IF NOT EXISTS local_daemon_offer_update
                AFTER UPDATE ON coordinator_offers
                BEGIN UPDATE local_daemon_status_revisions
                    SET revision = revision + 1 WHERE axis = 'assignment'; END;
            CREATE TRIGGER IF NOT EXISTS local_daemon_assignment_event_insert
                AFTER INSERT ON coordinator_events
                BEGIN UPDATE local_daemon_status_revisions
                    SET revision = revision + 1 WHERE axis = 'assignment'; END;
            CREATE TRIGGER IF NOT EXISTS local_daemon_slurm_assignment_insert
                AFTER INSERT ON slurm_stage_assignments
                BEGIN UPDATE local_daemon_status_revisions
                    SET revision = revision + 1 WHERE axis = 'assignment'; END;
            CREATE TRIGGER IF NOT EXISTS local_daemon_slurm_assignment_update
                AFTER UPDATE ON slurm_stage_assignments
                BEGIN UPDATE local_daemon_status_revisions
                    SET revision = revision + 1 WHERE axis = 'assignment'; END;
            CREATE TRIGGER IF NOT EXISTS local_daemon_slurm_submission_insert
                AFTER INSERT ON ready_stage_submissions
                BEGIN UPDATE local_daemon_status_revisions
                    SET revision = revision + 1 WHERE axis = 'assignment'; END;
            CREATE TRIGGER IF NOT EXISTS local_daemon_slurm_submission_update
                AFTER UPDATE ON ready_stage_submissions
                BEGIN UPDATE local_daemon_status_revisions
                    SET revision = revision + 1 WHERE axis = 'assignment'; END;
            """
        )
        conn.commit()
    if config.agent_root is not None:
        with config.connect_database(config.agent_journal) as conn:
            conn.executescript(
                """
            CREATE TABLE IF NOT EXISTS local_daemon_status_revision (
                revision INTEGER NOT NULL
            );
            INSERT INTO local_daemon_status_revision(revision)
                SELECT 0 WHERE NOT EXISTS (
                    SELECT 1 FROM local_daemon_status_revision
                );
            CREATE TRIGGER IF NOT EXISTS local_daemon_agent_assignment_insert
                AFTER INSERT ON assignments
                BEGIN UPDATE local_daemon_status_revision SET revision = revision + 1; END;
            CREATE TRIGGER IF NOT EXISTS local_daemon_agent_assignment_update
                AFTER UPDATE ON assignments
                BEGIN UPDATE local_daemon_status_revision SET revision = revision + 1; END;
            CREATE TRIGGER IF NOT EXISTS local_daemon_agent_event_insert
                AFTER INSERT ON events
                BEGIN UPDATE local_daemon_status_revision SET revision = revision + 1; END;
                """
            )
            conn.commit()




def load_managed_local_intent(
    config: LocalDaemonConfig,
    run_uri: str,
    *,
    slurm_profiles: Mapping[tuple[str, str], SlurmReadyStageProfile] | None = None,
    cache: ValidatedContextCache[ManagedLocalIntent] | None = None,
) -> ManagedLocalIntent:
    """Load and validate the one canonical local admission intent."""

    def decode(store: LocalRunStore) -> ManagedLocalIntent:
        run_path = store.local_run_dir(run_uri).resolve()
        configured_root = config.run_store_root.resolve()
        try:
            run_path.relative_to(configured_root)
        except ValueError as exc:
            raise QueueServiceError(
                "run_uri is outside the configured local run store"
            ) from exc
        store.open_run(run_uri)
        record = load_managed_local_runtime_record(store, run_uri)
        plan_payload = store.read_plan(run_uri)
        if plan_payload is None:
            raise QueueServiceError("managed-local admission requires a persisted plan")
        plan = ExecutionPlan.from_dict(plan_payload)
        exact_plan = ExecutionPlan.from_dict(record["plan"])
        if plan != exact_plan or plan.run_uri != run_uri:
            raise QueueServiceError(
                "persisted execution plan conflicts with exact runtime record"
            )
        snapshot = store.read_config_snapshot(run_uri, "resolved")
        if snapshot is None:
            raise QueueServiceError(
                "managed-local admission requires a resolved config snapshot"
            )
        decoded = read_configuration_json(snapshot, path="config/resolved.json")
        if (
            hashlib.sha256(snapshot.encode("utf-8")).hexdigest()
            != record["pipeline_digest"]
        ):
            raise QueueServiceError(
                "resolved pipeline snapshot conflicts with exact runtime record"
            )
        if not isinstance(decoded, Mapping) or "pipeline" not in decoded:
            raise QueueServiceError(
                "resolved config snapshot must contain a pipeline definition"
            )
        pipeline = parse_pipeline_config(decoded["pipeline"])
        if set(plan.stage_order) != set(pipeline.stage_names):
            raise QueueServiceError(
                "persisted plan and resolved pipeline stage identities differ"
            )
        unsupported_actions = {
            stage.action
            for stage in plan.stage_plans
            if stage.action not in {PlanAction.RUN, PlanAction.REUSE, PlanAction.SKIP}
        }
        if unsupported_actions:
            raise QueueServiceError(
                "managed-local admission does not support plan actions: "
                + ", ".join(sorted(action.value for action in unsupported_actions))
            )
        runtime_options = RunOptions.from_dict(record["runtime_options"])
        runtime = resolve_run_runtime(runtime_options, stage_ids=pipeline.stage_names)
        placements_payload = record["placements"]
        if not isinstance(placements_payload, Mapping) or set(placements_payload) != set(
            pipeline.stage_names
        ):
            raise QueueServiceError(
                "exact runtime record placements conflict with pipeline"
            )
        placements = {
            name: ResolvedStagePlacement.from_dict(payload)
            for name, payload in placements_payload.items()
        }
        requirements_payload = record["execution_requirements"]
        if not isinstance(requirements_payload, Mapping):
            raise QueueServiceError(
                "exact runtime record execution requirements are invalid"
            )
        try:
            execution_requirements = {
                name: ExecutionRequirement.from_dict(payload)
                for name, payload in requirements_payload.items()
            }
        except Exception as exc:
            raise QueueServiceError(
                "exact runtime record execution requirements are invalid"
            ) from exc
        if set(execution_requirements) != set(pipeline.stage_names):
            raise QueueServiceError(
                "exact runtime record execution requirements conflict with pipeline"
            )
        from .preparation import (
            LOCAL_PREPARATION_SCOPE,
            _local_scope,
            _require_local_binding,
        )

        for stage in pipeline.stages:
            scope = _local_scope(stage.fingerprint_fields.get(LOCAL_PREPARATION_SCOPE))
            _require_local_binding(
                scope, config.resident_worker_launch_profile, agent_id=config.machine_id
            )
            if scope is not None and placements[stage.name].target != scope["agent_id"]:
                raise QueueServiceError("local preparation retained placement conflicts")
        allowed_targets = {config.machine_id} | {
            rule.agent_id for rule in config.agent_policy.agents
        }
        available_slurm_profiles = (
            {
                (profile.profile_id, profile.configuration_fingerprint): profile
                for profile in config.slurm_profiles
            }
            if slurm_profiles is None
            else dict(slurm_profiles)
        )
        for placement in placements.values():
            if placement.route.kind is ExecutionRouteKind.MANAGED_AGENT and (
                placement.target is not None and placement.target not in allowed_targets
            ):
                raise QueueServiceError(
                    "exact runtime record targets an unauthorized managed agent"
                )
            if placement.route.kind is ExecutionRouteKind.SLURM:
                profile = available_slurm_profiles.get(
                    (
                        cast(str, placement.route.profile_id),
                        cast(
                            str,
                            placement.route.profile_configuration_fingerprint,
                        ),
                    )
                )
                if (
                    profile is None
                    or placement.route.profile_descriptor != profile.descriptor
                    or placement.route.profile_configuration_fingerprint
                    != profile.configuration_fingerprint
                ):
                    raise QueueServiceError(
                        "exact runtime record names a changed or unavailable SLURM profile"
                    )
        if (
            parallel_execution_options(runtime_options).max_parallel_stages
            != record["max_parallel_stages"]
        ):
            raise QueueServiceError("exact runtime record concurrency conflicts")
        from loom.pipeline._project_contracts import prepared_contracts_digest

        return ManagedLocalIntent(
            plan,
            runtime,
            placements,
            execution_requirements,
            pipeline,
            str(record["digest"]),
            cast(int | None, record["max_parallel_stages"]),
            parallel_execution_options(runtime_options).continue_independent,
            prepared_contracts_digest(store, run_uri) is not None,
        )


    selected = cache if cache is not None else ValidatedContextCache[ManagedLocalIntent](1)
    return selected.load(config, run_uri, slurm_profiles=slurm_profiles, decode=decode)


def _validate_intent_bindings(config, intent, slurm_profiles):
    """Recheck current site permissions even when retained intent bytes are unchanged."""
    pipeline, placements = intent.pipeline, intent.placements
    from .preparation import (
        LOCAL_PREPARATION_SCOPE,
        _local_scope,
        _require_local_binding,
    )

    for stage in pipeline.stages:
        scope = _local_scope(stage.fingerprint_fields.get(LOCAL_PREPARATION_SCOPE))
        _require_local_binding(
            scope, config.resident_worker_launch_profile, agent_id=config.machine_id
        )
        if scope is not None and placements[stage.name].target != scope["agent_id"]:
            raise QueueServiceError("local preparation retained placement conflicts")
    allowed_targets = {config.machine_id} | {
        rule.agent_id for rule in config.agent_policy.agents
    }
    available_slurm_profiles = (
        {
            (profile.profile_id, profile.configuration_fingerprint): profile
            for profile in config.slurm_profiles
        }
        if slurm_profiles is None
        else dict(slurm_profiles)
    )
    for placement in placements.values():
        if placement.route.kind is ExecutionRouteKind.MANAGED_AGENT and (
            placement.target is not None and placement.target not in allowed_targets
        ):
            raise QueueServiceError(
                "exact runtime record targets an unauthorized managed agent"
            )
        if placement.route.kind is ExecutionRouteKind.SLURM:
            profile = available_slurm_profiles.get(
                (
                    cast(str, placement.route.profile_id),
                    cast(
                        str,
                        placement.route.profile_configuration_fingerprint,
                    ),
                )
            )
            if (
                profile is None
                or placement.route.profile_descriptor != profile.descriptor
                or placement.route.profile_configuration_fingerprint
                != profile.configuration_fingerprint
            ):
                raise QueueServiceError(
                    "exact runtime record names a changed or unavailable SLURM profile"
                )



def _validate_recovery_request_identity(
    request: RecoverUnknownAssignment, binding: tuple[object, str, str, int, str]
) -> None:
    target, run_uri, stage_name, attempt, _attempt_id = binding
    assignment = getattr(target, "assignment", target)
    if (
        request.run_uri != run_uri
        or request.stage_name != stage_name
        or request.attempt != attempt
        or request.stage_work_id != getattr(assignment, "stage_work_id", None)
    ):
        raise QueueConflictError("recovery request identity conflicts")


def _recovery_retry_policy(
    authority: CoordinatorAuthorityStore,
    run_uri: str,
    stage_name: str,
    attempt: int,
):
    """Read the immutable attempt policy from the authority reliability owner."""

    facts = authority.list_reliability_policy_facts(run_uri, stage_name=stage_name)
    selected = [
        fact
        for fact in facts
        if fact.scope is ReliabilityPolicyScope.ATTEMPT and fact.attempt == attempt
    ]
    if not selected:
        return None
    policy = selected[-1].policy
    return cast(ReliabilityPolicy, policy).retry


def _current_attempt_retry_is_authorized(stage: object) -> bool:
    """Whether authority permits the orchestrator to prepare the next attempt."""

    attempts = getattr(stage, "attempts", ())
    if not attempts:
        return False
    current = attempts[-1]
    return any(
        decision.status.attempt == current.attempt
        and decision.should_retry
        and decision.next_attempt == current.attempt + 1
        for decision in getattr(stage, "retry_decisions", ())
    )


class _AuthorityReliabilityStore:
    """Narrow reliability facade that persists every fact in authority."""

    def __init__(self, authority: CoordinatorAuthorityStore) -> None:
        self._authority = authority

    def write_reliability_policy_fact(
        self, run_uri: str, fact: ReliabilityPolicyFact
    ) -> None:
        self._authority.write_reliability_policy_fact(run_uri, fact)

    def list_reliability_policy_facts(
        self, run_uri: str, *, stage_name: str | None = None
    ) -> tuple[ReliabilityPolicyFact, ...]:
        return self._authority.list_reliability_policy_facts(
            run_uri, stage_name=stage_name
        )

    def write_reliability_status_detail(
        self, run_uri: str, detail: ReliabilityStatusDetail
    ) -> None:
        self._authority.write_reliability_status_detail(run_uri, detail)

    def list_reliability_status_details(
        self, run_uri: str, *, stage_name: str | None = None
    ) -> tuple[ReliabilityStatusDetail, ...]:
        return self._authority.list_reliability_status_details(
            run_uri, stage_name=stage_name
        )

    def write_stage_attempt_transaction(
        self, run_uri: str, transaction: StageAttemptTransaction
    ) -> None:
        self._authority.write_stage_attempt_transaction(run_uri, transaction)

    def read_transaction_chain(
        self, run_uri: str, transaction_id: str
    ) -> tuple[StageAttemptTransaction, ...]:
        return self._authority.read_transaction_chain(run_uri, transaction_id)

    def list_stage_attempt_transactions(
        self, run_uri: str, *, stage_name: str | None = None
    ) -> tuple[StageAttemptTransaction, ...]:
        return self._authority.list_stage_attempt_transactions(
            run_uri, stage_name=stage_name
        )

    def write_retry_decision(self, run_uri: str, decision: RetryDecisionRecord) -> None:
        self._authority.write_retry_decision(run_uri, decision)

    def list_retry_decisions(
        self, run_uri: str, *, stage_name: str | None = None
    ) -> tuple[RetryDecisionRecord, ...]:
        return self._authority.list_retry_decisions(run_uri, stage_name=stage_name)

    def write_timeout_outcome(
        self, run_uri: str, outcome: TimeoutOutcomeRecord
    ) -> None:
        self._authority.write_timeout_outcome(run_uri, outcome)

    def list_timeout_outcomes(
        self, run_uri: str, *, stage_name: str | None = None
    ) -> tuple[TimeoutOutcomeRecord, ...]:
        return self._authority.list_timeout_outcomes(run_uri, stage_name=stage_name)


_PREGRANT_CANCELLATION_STATES = frozenset({
    AssignmentState.REQUEST_DURABLE, AssignmentState.PREPARE_UNKNOWN,
    AssignmentState.PREPARED, AssignmentState.ACCEPTED, AssignmentState.DECLINED,
    AssignmentState.RELEASED,  # The journal checks the definitive decline marker.
})
_PREGRANT_WORKERS = 2


class LocalDaemonExecution:
    """Build and drive the existing Phase 1 and Phase 2 owners."""

    def _shared_assignment_candidate(self, profile, capabilities):
        from ._shared_assignment import CAPABILITY, require_root
        if not {CAPABILITY, SHARED_EXECUTION_CAPABILITY}.issubset(capabilities):
            return False
        config = self._daemon_owner().config
        try:
            require_root(config.assignment_payload_root_id, config.coordinator_shared_roots, profile)
        except QueueServiceError:
            return False
        return True

    def __init__(
        self,
        *,
        config: LocalDaemonConfig,
        coordinator_id: str,
        agent_id: str | None,
        coordinator_epoch: str,
        scheduling_epoch: str,
        cancellation_operation: Callable[[str], str | None],
        admission_activated: Callable[[str], bool | None],
        daemon: LocalDaemon | None = None,
    ) -> None:
        self.config = config
        factory = config.coordinator_authority_factory
        if factory is None:
            raise QueueServiceError("coordinator authority factory is unavailable")
        from ._lifecycle_observers import LifecycleObservers

        self._event_observers = (
            daemon._event_observers if daemon is not None else LifecycleObservers()
        )
        self._authority_for_run = factory
        self._scheduling = _build_scheduling_epoch(
            epoch_id=scheduling_epoch,
            composition=config.scheduling_components,
            active_slurm_profiles={
                item.profile_id: item for item in config.slurm_profiles
            },
        )
        self.coordinator_id = coordinator_id
        self.agent_id = agent_id
        self.coordinator_epoch = coordinator_epoch
        self.cancellation_operation = cancellation_operation
        self.admission_activated = admission_activated
        self.daemon = daemon
        from ._action_result_resolution import ActionResultResolution

        self._action_resolution = None if daemon is None else ActionResultResolution(self)
        self.run_store = LocalRunStore(config.run_store_root)
        self.stage_work_store = SQLiteStageWorkStore(
            config.execution_database, _allow_initialize=False
        , sqlite_policy=config.sqlite_policy)
        self._ready_windows = ReadyWindowScheduler(
            self.stage_work_store._scheduling_window_reader(),
            lambda: self._daemon_owner()._accepted_snapshot()[1],
            lambda: self._daemon_owner()._wake.set(),
        )
        initial_planners = self._scheduling.active_planners()
        configured_providers = tuple(config.agent_resource_providers or ())
        self.providers = (
            _validate_agent_provider_composition(configured_providers, initial_planners)
            if config.agent_root is not None
            else {}
        )
        self.local_capacity = config.agent_resource_capacity
        self.capacity = _coordinator_capacity(config)
        self.coordinator = SQLiteCoordinatorAssignments(
            config.execution_database, self.capacity, _allow_initialize=False
        , sqlite_policy=config.sqlite_policy)
        self.slurm_submissions = SlurmSubmissionProjection(
            config.execution_database, _allow_initialize=False,
            sqlite_policy=config.sqlite_policy, schema_version=config.slurm_schema_version,
        )
        self.slurm_operation_revision = 0
        self.slurm_assignments = SQLiteSlurmStageAssignments(
            config.execution_database,
            config.slurm_transfer_root,
            _allow_initialize=False,
            sqlite_policy=config.sqlite_policy, schema_version=config.slurm_schema_version,
            _on_terminal_operation=None if daemon is None else lambda op: daemon._status_changed.notify("operation:" + op),
        )
        self.journal = (
            SQLiteAgentJournal(config.agent_journal, _allow_initialize=False, sqlite_policy=config.sqlite_policy)
            if config.agent_root is not None
            else None
        )
        self._embedded_recovery = EmbeddedRecovery(self)
        self.open_owner_stores()
        self.supervisor = None
        if config.agent_root is not None:
            profile = config.resident_worker_launch_profile
            if profile is None or agent_id is None:
                raise QueueServiceError("local agent binding is unavailable")
            self.supervisor = AgentProcessSupervisorClient(
                config.agent_root, SupervisorLaunchConfiguration(
                    agent_id, (profile,), storage=config.storage,
                )
            )
        # A new in-memory provider must never begin by advertising capacity that
        # a durable accepted/granted/running/unknown assignment might retain.
        # The agent journal is the only owner that has an exact provider claim;
        # coordinator state without that claim is unsafe to reconstruct.
        retained = (
            () if self.journal is None else self.journal.retained_claim_commands()
        )
        retained_assignment_ids = {
            command.assignment.assignment_id for command in retained
        }
        missing = (
            self._capacity_holding_coordinator_assignments() - retained_assignment_ids
        )
        agent_root = self.config.agent_root
        if missing and (
            agent_root is None
            or any(
                not _ResidentAssignmentWorkspace(
                    agent_root, assignment_id, sqlite_policy=self.config.sqlite_policy, durable_files=self.config.durable_files).has_request()
                for assignment_id in missing
            )
        ):
            raise QueueServiceError(
                "coordinator retained assignment lacks an exact resident bundle"
            )
        for command in retained:
            provider = self.providers.get(command.claim.resource_kind)
            if provider is None:
                raise QueueServiceError(
                    "retained local claim has no configured provider"
                )
            provider.restore_capacity_holding(command)
        self._launch_lock = Lock()
        self._context_cache: ValidatedContextCache[ManagedLocalIntent] = ValidatedContextCache()
        self._cycle_context_revisions: dict[str, int] = {}
        self._cycle_context_epochs: dict[str, tuple[str | None, str | None]] = {}
        self.local_profile_ready = True
        self._sync_slurm_agent_references()
        self._slurm_agent = (
            AgentSlurmJobs(config.agent_root, config.slurm_profiles, sqlite_policy=config.sqlite_policy,
                           durable_files=config.durable_files, asynchronous_preparation=True,
                           wake=lambda: self._daemon_owner()._wake.set())
            if config.agent_root is not None and config.slurm_profiles
            else None
        )
        # A run reconciliation cycle may only project and reserve work.  The
        # existing managed-local saga remains the durable result owner, but it
        # must not hold that run's scheduling turn while a resident worker is
        # executing.  These tasks are deliberately keyed by assignment ID:
        # assignment identity, rather than admission identity, is the durable
        # launch/result boundary.
        self.cancelled_repair_workers = RecoveryWorkers(lambda: self._daemon_owner()._wake.set(), "loom-cancellation-repair")
        self.recovery_workers = RecoveryWorkers(lambda: self._daemon_owner()._wake.set(), "loom-recovery")
        self.admission_retry_workers = RecoveryWorkers(lambda: self._daemon_owner()._wake.set(), "loom-admission-retry")
        self._offer_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="loom-local-offer")
        self._local_capacity_generation = 0
        self._pending_offer: tuple[tuple[str | None, str | None, int], Future[_LocalCapacityObservation]] | None = None
        self._cycle_local_offer: _LocalCapacityObservation | None = None
        self._observed_offer_epochs: tuple[str | None, str | None, int] | None = None
        self._offer_retry = _RecoveryRetry()
        self._owner_check_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="loom-owner-check")
        self._pending_owner_check: tuple[tuple[str | None, str | None], Future[None]] | None = None
        self._local_assignment_workers = ThreadPoolExecutor(
            max_workers=max(2, config.cpu_capacity),
            thread_name_prefix="loom-local-assignment",
        )
        self._pregrant_abort_workers = ThreadPoolExecutor(
            max_workers=_PREGRANT_WORKERS, thread_name_prefix="loom-pregrant-abort",
        )
        self._pregrant_aborts: set[str] = set()
        # Retention must progress even when every resident observer is occupied.
        self._slurm_storage_workers = ThreadPoolExecutor(
            max_workers=2, thread_name_prefix="loom-slurm-storage",
        )
        from ._input_validation import InputValidationPool
        from ._ready_preparation import ReadyPreparationPool
        from ._completion_inbox import CompletionInbox
        from ._scheduling_waits import SchedulingWaits
        self._ready_continuations = CompletionInbox[str](lambda: self._daemon_owner()._wake.set())
        self._completed_local_runs = CompletionInbox[str](lambda: self._daemon_owner()._wake.set())
        self._ready_preparations = ReadyPreparationPool(
            lambda: self._daemon_owner()._wake.set(), on_ready=self._ready_continuations.post,
        )
        self._scheduling_waits = SchedulingWaits()
        self._full_offer_hosts: set[str] = set()
        self._observed_ready: dict[str, AuthoritativeRunSnapshot] = {}
        self.dispatch_observations = DispatchObservations(lambda: self._daemon_owner()._wake.set())
        self.run_observations = RunObservations(lambda: self._daemon_owner()._wake.set(), self._event_observers.offer_audit)
        self._input_validations = InputValidationPool(
            lambda: self._daemon_owner()._wake.set(),
        )
        self._local_assignment_futures: dict[str, Future[None]] = {}
        self._local_preparing: dict[str, str] = {}
        self._slurm_chunk_futures: dict[str, tuple[str, Future[int]]] = {}
        self._slurm_storage_cursor = None
        self._slurm_storage_progress = {}
        self._slurm_storage_progress_lock = Lock()
        self._slurm_storage_errors: dict[str, str] = {}
        self._slurm_storage_failures: dict[str, Exception] = {}
        self._slurm_storage_failed_publications: set[str] = set()
        self._slurm_storage_retry_at: dict[str, float] = {}
        self._slurm_storage_futures: dict[str, tuple[Future[None], _SlurmRetentionRequired | _SlurmPublicationRequired]] = {}
        self._pending_remote_reservations: dict[str, dict[str, ManagedAssignment]] = {}
        self._pending_local_assignment_reconciliation: dict[str, str] = {}
        self._local_assignment_retries: dict[str, _RecoveryRetry] = {}
        self._cycle_contexts: dict[
            str, tuple[ManagedLocalIntent, _ScopedCoordinatorAuthority]
        ] = {}
        self._orchestration_after: dict[str, str] = {}

    def close(self) -> None:
        """Stop only assignment observers after their durable owners settle."""

        self.dispatch_observations.close()
        self.run_observations.close()
        self.cancelled_repair_workers.close()
        self.admission_retry_workers.close()
        self.recovery_workers.close()
        self._offer_worker.shutdown(wait=True, cancel_futures=True)
        self._pending_offer = None
        self._cycle_local_offer = None
        self._owner_check_worker.shutdown(wait=True, cancel_futures=True)
        self._pending_owner_check = None
        self._input_validations.close()
        self._ready_preparations.close()
        if self._slurm_agent is not None:
            self._slurm_agent.close()
        self._pregrant_abort_workers.shutdown(wait=True)
        self._pregrant_aborts.clear()
        self._local_assignment_workers.shutdown(wait=True)
        self._slurm_storage_workers.shutdown(wait=True)
        self._local_assignment_futures.clear()
        self._slurm_storage_futures.clear()
        self._slurm_chunk_futures.clear()
        self._pending_local_assignment_reconciliation.clear()
        self._local_assignment_retries.clear()
        for identity in tuple(self._cycle_contexts):
            self.discard_dispatch_context(identity, reason="shutdown")
        self._cycle_context_epochs.clear()
        self._cycle_context_revisions.clear()

    def shutdown_clean(self) -> None:
        """Use all local authoritative owners before retiring the supervisor."""

        if self.agent_id is None:
            return
        if local_daemon_owner_work_is_retained(
            self.config,
            coordinator_id=self.coordinator_id,
            agent_id=self.agent_id,
        ):
            raise QueueConflictError("local daemon has retained work")
        try:
            assert self.supervisor is not None
            self.supervisor.shutdown_clean()
        except AgentProcessSupervisorError as exc:
            raise QueueConflictError(str(exc)) from exc

    def operation_projection(
        self, operation_id: str
    ) -> dict[str, str | PlainData | None] | None:
        """Project one ready-stage assignment through its owning execution seam.

        The daemon management owner deliberately does not read the ready-stage
        stores itself. This narrow projection preserves the execution owner's
        schema and retention boundary while exposing the assignment lifecycle
        that owns the public operation ID.
        """

        retained = self.slurm_assignments.find_operation(operation_id)
        if retained is None:
            return None
        submission = self.slurm_submissions.find(operation_id)
        _, agent_evidence = self.slurm_assignments.agent_evidence(retained.assignment.assignment_id)
        result: dict[str, PlainData] = {
            "assignment_id": retained.assignment.assignment_id,
            "agent_id": retained.assignment.agent_id,
            "agent_root_id": retained.assignment.agent_root_id,
            "agent_evidence_accepted_at": retained.agent_evidence_accepted_at,
            "run_uri": retained.assignment.run_uri,
            "stage_work_id": retained.assignment.stage_work_id,
            "stage_name": retained.delivery.stage_name,
            "profile_id": retained.assignment.profile_id,
            "request_digest": retained.assignment.request_digest,
            "job_id": None if submission is None else submission.job_id,
            "cluster": None if submission is None else submission.cluster,
            "submission_state": "intent"
            if submission is None
            else submission.state.value,
            "submission_evidence": None if submission is None else submission.evidence,
            "containment_diagnostic": None if agent_evidence is None else agent_evidence.get("containment_diagnostic"),
            "scheduler_state": None
            if submission is None
            else submission.scheduler_state,
            "scheduler_source": None
            if submission is None
            else submission.scheduler_source,
            "scheduler_observed_at": None
            if submission is None
            else submission.scheduler_observed_at,
            "cancel_requested": self._attempt_cancel_requested(retained.assignment.run_uri, retained.assignment.attempt_id),
            "start_consumed": retained.start_consumed,
            "bootstrap_registered": retained.bootstrap_incarnation is not None,
            "input_ready": retained.input_ready,
            "fence_bound": retained.fence is not None,
            "process_execution_id": retained.process_execution_id,
            "loom_result_status": (
                None if retained.report is None else retained.report.status.value
            ),
        }
        return {
            "state": retained.state,
            "code": None if submission is None else submission.evidence,
            "result": freeze_plain_data(result, path="SLURM operation result"),
        }

    def begin_cycle(self) -> None:
        """Observe completed exact assignment work before scheduling again."""

        self._observed_ready.clear()
        if self._action_resolution is not None:
            # Live requests detach demands in their acceptance transaction.
            # Startup repairs retained cancellations before workers resume.
            self._action_resolution.discard_terminal_contexts()
            self._daemon_owner()._result_verifications.reap()

        self.reconcile_slurm_storage()
        if self._slurm_agent is not None:
            # IO completion is already bound to an exact retained assignment.
            # Consuming it must not await a whole run's context/preparation turn.
            for assignment_id in self._slurm_agent.completed_assignments():
                record = self.slurm_assignments.read(assignment_id)
                if record.state in {"reserved", "released"} or self._recovery_retains_assignment(assignment_id):
                    continue
                try:
                    self._drive_local_slurm(record)
                except Exception:
                    # The normal run reconciliation owns error pacing and
                    # diagnostics. Its durable outbox/command remains replayable.
                    self._record_assignment_health(record.assignment.run_uri, "unavailable")
        self._input_validations.retain(
            lambda work_id: (
                (record := self.stage_work_store.find_stage_work(work_id)) is not None
                and record.scheduling_state is SchedulingProjectionState.READY
            )
        )
        for assignment_id, future in tuple(self._local_assignment_futures.items()):
            if not future.done():
                continue
            self._local_assignment_futures.pop(assignment_id, None)
            self._local_capacity_generation += 1
            self._pregrant_aborts.discard(assignment_id)
            for work_id, pending_id in tuple(self._local_preparing.items()):
                if pending_id == assignment_id:
                    self._local_preparing.pop(work_id, None)
            try:
                future.result()
            except Exception as error:
                # The retained assignment is the replay identity; a failed
                # observer must not disappear and permit replacement work.
                run_uri = self._retained_local_assignment_run_uri(assignment_id)
                if run_uri is not None:
                    self._pending_local_assignment_reconciliation[assignment_id] = (
                        run_uri
                    )
                    self._record_assignment_health(run_uri, "unavailable")
                    progress = self._local_recovery_progress(assignment_id, run_uri)
                    fence = None if progress is None else progress[1]
                    self._local_assignment_retries.setdefault(assignment_id, _RecoveryRetry()).failed(
                        error, assignment_id=assignment_id,
                        operation_id=None if fence is None else f"{assignment_id}:launch:{fence}",
                        state=progress,
                    )
            else:
                run_uri = self._pending_local_assignment_reconciliation.get(
                    assignment_id
                )
                if run_uri is not None:
                    self._record_assignment_health(run_uri, "healthy")
                    self._pending_local_assignment_reconciliation.pop(
                        assignment_id, None
                    )
                    self._local_assignment_retries.pop(assignment_id, None)
        for assignment_id, run_uri in tuple(self._pending_local_assignment_reconciliation.items()):
            if assignment_id in self._local_assignment_futures:
                continue
            progress = self._local_recovery_progress(assignment_id, run_uri)
            if not self._local_assignment_retries[assignment_id].ready(progress):
                continue
            executor = self._local_assignment_workers
            if (progress is not None and progress[0] in _PREGRANT_CANCELLATION_STATES
                and progress[1] is None and progress[2] is not None):
                if len(self._pregrant_aborts) >= _PREGRANT_WORKERS:
                    continue
                executor = self._pregrant_abort_workers
                self._pregrant_aborts.add(assignment_id)
            future = executor.submit(
                self._reconcile_exact_local_assignment, assignment_id
            )
            if self.daemon is not None:

                def resume_run(finished: Future[None], owner: str = run_uri) -> None:
                    # Failed recovery already has a paced retry. Successful
                    # recovery can release dependent work or settle the run.
                    if finished.exception() is None:
                        self._completed_local_runs.post(owner)

                future.add_done_callback(resume_run)
            self._local_assignment_futures[assignment_id] = future

    def discard_dispatch_context(self, identity: str, *, reason: str) -> None:
        context = self._cycle_contexts.pop(identity, None)
        if context is not None and (timing := timing_for(context)) is not None:
            timing.discard("retained", reason)
        self._cycle_context_epochs.pop(identity, None)
        self._cycle_context_revisions.pop(identity, None)

    def continuation_context(
        self, admission: LocalDaemonAdmission, epochs: tuple[str | None, str | None],
    ) -> PreparedAdmissionContext | None:
        identity = admission.admission_id
        if self._cycle_context_revisions.get(identity) == admission.revision and self._cycle_context_epochs.get(identity) == epochs:
            return self._cycle_contexts.get(identity)
        return None

    def retain_dispatch_contexts(
        self, invalidated: set[str], epochs: tuple[str | None, str | None], bulk_runs: set[str],
    ) -> None:
        # A run step, requested dispatch observation, or stage preparation can
        # resume on another turn. Keep its checked inputs and scoped binding
        # until it finishes or its admission, policy, or owner is superseded.
        continuing = (
            bulk_runs
            | self._ready_preparations.preparing_runs()
            | self.run_observations.pending_runs()
            | self.dispatch_observations.requested_runs()
        ) - invalidated
        for identity, (intent, _) in tuple(self._cycle_contexts.items()):
            if intent.plan.run_uri in invalidated:
                self.discard_dispatch_context(identity, reason="run_invalidated")
            elif self._cycle_context_epochs.get(identity) != epochs:
                self.discard_dispatch_context(identity, reason="epoch_changed")
            elif intent.plan.run_uri not in continuing:
                self.discard_dispatch_context(identity, reason="no_continuation")

    def next_local_retry_at(self, now: float) -> float | None:
        """Wake for a pending replay without rescheduling its running observer."""
        return min(
            (retry.retry_at for assignment_id, retry in self._local_assignment_retries.items()
             if assignment_id not in self._local_assignment_futures and retry.retry_at > now),
            default=None,
        )

    def _local_recovery_progress(
        self, assignment_id: str, run_uri: str,
    ) -> tuple[AssignmentState | None, str | None, str | None] | None:
        try:
            assert self.journal is not None
            state = self.journal.find_state(assignment_id)
            fence = None if state is None else self.journal.read_grant_fence(assignment_id)
            return state, fence, self._run_cancellation_operation(run_uri)
        except (ManagedLocalError, QueueServiceError, sqlite3.Error, OSError):
            # An unavailable progress hint cannot discard the retained replay.
            return None

    def _record_assignment_health(self, run_uri: str, health: str) -> None:
        daemon = self.daemon
        if daemon is not None:
            daemon._record_admission_health_for_run(run_uri, health)

    def local_assignment_reconciliation_pending(self, run_uri: str) -> bool:
        """Report the one live health override owned by exact replay."""

        return run_uri in self._pending_local_assignment_reconciliation.values()

    def _retained_local_assignment_run_uri(self, assignment_id: str) -> str | None:
        for assignment, _receipt in self.coordinator.retained_assignments(
            agent_id=self.config.machine_id
        ):
            if assignment.assignment_id == assignment_id:
                return assignment.run_uri
        return None

    def _reconcile_exact_local_assignment(self, assignment_id: str) -> None:
        matches = tuple(
            item
            for item in self.coordinator.retained_assignments(
                agent_id=self.config.machine_id
            )
            if item[0].assignment_id == assignment_id
        )
        if not matches:
            return
        if len(matches) != 1:
            raise QueueConflictError("retained local assignment identity conflicts")
        assignment, decision_receipt = matches[0]
        if not self._reconcile_retained_local_assignment(
            assignment,
            decision_receipt,
            suspend_requested=(
                None if self.daemon is None else self.daemon._stop.is_set
            ),
        ):
            raise ManagedLocalError("retained local assignment is intentionally held")

    def _reconcile_retained_local_assignment(
        self,
        assignment: ManagedAssignment,
        decision_receipt: Mapping[str, PlainData],
        *,
        suspend_requested: Callable[[], bool] | None = None,
    ) -> bool:
        """Replay one exact durable assignment without allocating replacement work."""

        assert self.config.agent_root is not None
        assert self.config.resident_worker_launch_profile is not None
        assert self.journal is not None
        assert self.supervisor is not None
        if self._recovery_retains_assignment(assignment.assignment_id):
            return False
        workspace = _ResidentAssignmentWorkspace(
            self.config.agent_root, assignment.assignment_id, sqlite_policy=self.config.sqlite_policy, durable_files=self.config.durable_files)
        request = workspace.request()
        if (
            request.assignment_id != assignment.assignment_id
            or request.stage_work_id != assignment.stage_work_id
            or request.stage_name != assignment.stage_name
            or request.attempt != assignment.attempt
            or request.attempt_id != assignment.attempt_id
            or request.offer_id != assignment.offer_id
            or request.claim_id != assignment.claim_id
        ):
            raise QueueConflictError(
                "retained resident bundle conflicts with coordinator identity"
            )
        raw_worker_request = self.run_store.read_stage_worker_request(
            assignment.run_uri,
            assignment.stage_name,
            attempt=assignment.attempt,
        )
        if raw_worker_request is None:
            raise QueueConflictError(
                "retained local assignment has no prepared worker request"
            )
        authority_store = self._authority_store(assignment.run_uri)
        intent = load_managed_local_intent(
            self.config,
            assignment.run_uri,
            slurm_profiles=self._scheduling.available_slurm_profiles(),
        )
        expected_runtime = _worker_runtime(intent, assignment.stage_name)
        _require_retained_resource_handoff_match(
            request.resolved_runtime, expected_runtime
        )
        retained_worker_request = StageWorkerRequest.from_dict(raw_worker_request)
        _require_retained_resource_handoff_match(
            retained_worker_request.resolved_runtime, expected_runtime
        )
        scoped_authority = _ScopedCoordinatorAuthority(
            authority_store,
            run_uri=assignment.run_uri,
            coordinator_id=self.coordinator_id,
            ordinary_mutation_frozen=self._ordinary_mutation_frozen,
            on_grant=None if self._action_resolution is None else self._action_resolution.attach_fence,
        )
        coordinator_state = self.coordinator.state(assignment.assignment_id)
        journal_state = self.journal.find_state(assignment.assignment_id)
        if (
            coordinator_state in {"reserved", "bound", "accepted"}
            and (journal_state is None or journal_state in _PREGRANT_CANCELLATION_STATES)
            and (journal_state is None or self.journal.read_grant_fence(assignment.assignment_id) is None)
            and self._run_cancellation_operation(assignment.run_uri) is not None
            and self._install_run_cancellation_if_requested(
                assignment.run_uri, scoped_authority, intent.plan.stage_order,
                attempt_id=assignment.attempt_id,
            )
        ):
            if journal_state is None:
                self._settle_unjournaled_reservation(
                    scoped_authority, assignment.run_uri, assignment.assignment_id,
                    assignment.attempt_id, coordinator_state,
                )
                return True
            try:
                scoped_authority.unbind_prepared_attempt(
                    assignment.run_uri, assignment_id=assignment.assignment_id,
                    attempt_id=assignment.attempt_id,
                )
            except AuthorityStoreError:
                # A grant can commit immediately before cancellation and lose
                # its reply. Recover its original fence through the ordinary
                # grant/replay path below. An effective epoch fences new work.
                if journal_state is not AssignmentState.ACCEPTED:
                    raise
            else:
                state = self.journal.cancel_pregrant(assignment.assignment_id, self.providers)
                if state is AssignmentState.DECLINED:
                    _release_revision(
                        journal=self.journal, assignment=assignment, providers=self.providers,
                        operation="declined", release=self.journal.release_declined,
                    )
                self.coordinator.cancellation_release_pregrant(assignment.assignment_id)
                return True
        try:
            run_managed_local_assignment(
                coordinator=self.coordinator,
                authority=scoped_authority,
                journal=self.journal,
                assignment=assignment,
                worker_request=retained_worker_request,
                claims=request.claims,
                providers=self.providers,
                run_store=self.run_store,
                max_parallel_stages=intent.max_parallel_stages,
                cancellation_requested=lambda: (
                    self._install_run_cancellation_if_requested(
                        assignment.run_uri,
                        scoped_authority,
                        intent.plan.stage_order,
                        attempt_id=assignment.attempt_id,
                    )
                ),
                decision_receipt=decision_receipt,
                decision_revision=self._reserved_decision_revision(assignment),
                agent_root=self.config.agent_root,
                supervisor=self.supervisor,
                resident_launch_profile=self.config.resident_worker_launch_profile,
                embedded_recovery=self._embedded_recovery,
                suspend_requested=suspend_requested, durable_files=self.config.durable_files)
        except PreparedAttemptBindRejected:
            return True
        except ManagedLocalError:
            if not self._is_exact_retained_unknown(assignment.assignment_id):
                raise
            return False
        return True

    def resume_retained_local_work(self) -> None:
        """Join every local supervisor operation before daemon availability."""

        if self._action_resolution is not None:
            self._action_resolution.reconcile_cancellations()
        embedded_agent = self.config.machine_id if self.agent_id is not None else None
        for assignment in self.coordinator.prestart_remote_reservations(embedded_agent_id=embedded_agent):
            if not self._remote_delivery_retained(assignment.assignment_id):
                self._pending_remote_reservations.setdefault(assignment.run_uri, {})[assignment.assignment_id] = assignment
        if self.agent_id is None:
            return
        assert self.journal is not None

        intentionally_retained: set[str] = set()
        for assignment, decision_receipt in self.coordinator.retained_assignments(
            agent_id=self.config.machine_id
        ):
            if not self._reconcile_retained_local_assignment(
                assignment, decision_receipt
            ):
                intentionally_retained.add(assignment.assignment_id)
        retained_commands = self.journal.retained_claim_commands()
        if any(
            command.assignment.assignment_id not in intentionally_retained
            for command in retained_commands
        ):
            raise QueueConflictError(
                "retained local assignment reconciliation is incomplete"
            )
        allowed_claim_ids = {
            command.assignment.claim_id
            for command in retained_commands
            if command.assignment.assignment_id in intentionally_retained
        }
        for kind, provider in sorted(self.providers.items()):
            observed = provider.observe(
                ObserveRequest(
                    self.config.machine_id,
                    self.coordinator_epoch,
                    f"startup-reconciled:{kind}",
                )
            )
            if not set(observed.live_claim_ids).issubset(allowed_claim_ids):
                raise QueueConflictError(
                    "startup provider observation retains unresolved claims"
                )

    def _recovery_retains_assignment(self, assignment_id: str) -> bool:
        daemon = self.daemon
        return (
            False
            if daemon is None
            else daemon._recovery_retains_assignment(assignment_id)
        )

    def _is_exact_retained_unknown(self, assignment_id: str) -> bool:
        if self.journal is None:
            return False
        try:
            return self.coordinator.state(
                assignment_id
            ) == "unknown" and self.journal.read_state(assignment_id) in {
                AssignmentState.PREPARE_UNKNOWN,
                AssignmentState.ACTIVATION_UNKNOWN,
                AssignmentState.START_UNKNOWN,
            }
        except ManagedLocalError:
            return False

    @property
    def scheduling_epoch(self) -> str:
        return self._scheduling.epoch_id

    @property
    def planners(self) -> Mapping[str, ResourcePlanner]:
        return MappingProxyType(self._scheduling.active_planners())

    @property
    def slurm_profiles(
        self,
    ) -> Mapping[tuple[str, str], SlurmReadyStageProfile]:
        return MappingProxyType(self._scheduling.available_slurm_profiles())

    @property
    def gpu_planner(self) -> ResourcePlanner:
        return self._scheduling.active_planners()["gpu"]

    def validate_fresh_intent(self, intent: ManagedLocalIntent) -> None:
        """Validate active scheduling and shared delivery before fresh admission."""

        running = {item.stage_name for item in intent.plan.stage_plans if item.action is PlanAction.RUN}
        for stage_name, placement in intent.placements.items():
            for kind, descriptor in placement.planner_descriptors.items():
                self._require_active_descriptor(kind, descriptor)
            for spec in placement.hard_constraints:
                if spec.descriptor is None:
                    raise QueueConflictError(
                        "managed runtime hard evaluator is unresolved"
                    )
                self._require_active_descriptor(spec.evaluator, spec.descriptor)
            for spec in placement.preferences:
                if spec.descriptor is None:
                    raise QueueConflictError(
                        "managed runtime preference scorer is unresolved"
                    )
                self._require_active_descriptor(spec.scorer, spec.descriptor)
            if placement.route.kind is ExecutionRouteKind.SLURM:
                profile = self._scheduling.active_slurm_profiles.get(
                    cast(str, placement.route.profile_id)
                )
                if (
                    profile is None
                    or profile.descriptor != placement.route.profile_descriptor
                    or profile.configuration_fingerprint
                    != placement.route.profile_configuration_fingerprint
                ):
                    raise QueueConflictError(
                        "managed runtime SLURM profile is not active"
                    )
                admission = self.config.slurm_admission
                if (
                    stage_name in running
                    and admission is not None
                    and admission.max_reserved_gpus is not None
                    and _slurm_requested_gpu_count(placement.resource_request) > admission.max_reserved_gpus
                ):
                    raise QueueConflictError("SLURM request exceeds GPU reservation budget")
        if self.config.assignment_payload_root_id is None:
            from ._shared_assignment import _AssignmentPayloadRootRequired
            from .shared_execution import SHARED_EXECUTION_SCOPE, scope
            local = self.config.resident_worker_launch_profile
            local_descriptor = None if local is None else ResidentProfileDescriptor.from_dict(local.descriptor)
            for stage in intent.pipeline.stages:
                if stage.name not in running:
                    continue
                required = scope(stage.fingerprint_fields.get(SHARED_EXECUTION_SCOPE))
                placement = intent.placements[stage.name]
                if required is None or placement.route.kind is not ExecutionRouteKind.MANAGED_AGENT:
                    continue
                local_matches = (
                    placement.target in (None, self.config.machine_id)
                    and local_descriptor is not None
                    and bool(local_descriptor.shared_roots)
                    and _profile_satisfies_requirement(local_descriptor, intent.execution_requirements[stage.name])
                    and all(local_descriptor.shared_roots.get(alias) == facts
                        for alias, facts in cast(Mapping[str, PlainData], required["roots"]).items())
                )
                if not local_matches:
                    raise _AssignmentPayloadRootRequired()

    def _require_active_descriptor(
        self, kind: str, descriptor: SchedulingComponentDescriptor
    ) -> None:
        try:
            component = self._scheduling.registry.active(kind)
        except SchedulingError as exc:
            raise QueueConflictError(
                "managed runtime scheduling component is not active"
            ) from exc
        if getattr(component, "descriptor", None) != descriptor:
            raise QueueConflictError(
                "managed runtime scheduling component is from another epoch"
            )

    def open_owner_stores(self) -> None:
        """Recheck retained owners before any new scheduling mutation."""

        try:
            _require_local_daemon_owner_stores(
                self.config,
                coordinator_id=self.coordinator_id,
                agent_id=self.agent_id,
            )
        except Exception:
            raise QueueServiceError(
                "retained daemon owner state is unavailable"
            ) from None

    def owner_stores_ready(self, epochs: tuple[str | None, str | None]) -> bool:
        """Consume one checked generation or start one background validation."""
        pending = self._pending_owner_check
        if pending is not None:
            prior_epochs, future = pending
            if not future.done():
                return False
            self._pending_owner_check = None
            if epochs == prior_epochs:
                future.result()
                return True
        daemon = self._daemon_owner()
        check = self._owner_check_worker.submit(self.open_owner_stores)
        self._pending_owner_check = epochs, check
        check.add_done_callback(lambda _: daemon._wake.set())
        return False

    def load_context(self, admission: LocalDaemonAdmission) -> ManagedLocalIntent:
        """Read and validate inputs without binding or mutating execution owners."""
        from ._phase_timing import phase

        with phase("execution_context_loading", operation_id=admission.authority_operation_id):
            intent = load_managed_local_intent(
                self.config,
                admission.run_uri,
                slurm_profiles=self._scheduling.available_slurm_profiles(),
                cache=self._context_cache,
            )
            if intent.digest != admission.intent_digest:
                raise QueueConflictError(
                    "persisted managed-local plan or runtime changed after admission"
                )
            return intent

    def _admission_context(
        self, admission: LocalDaemonAdmission,
        *, prepared_intent: ManagedLocalIntent | None = None,
    ) -> tuple[ManagedLocalIntent, _ScopedCoordinatorAuthority]:
        """Bind validated inputs through the retained authority operation identity."""
        self.open_owner_stores()
        intent = self.load_context(admission) if prepared_intent is None else prepared_intent
        return self._bind_admission_context(admission, intent)

    def prepare_admission_context(
        self, admission: LocalDaemonAdmission, epochs: tuple[str | None, str | None],
    ) -> PreparedAdmissionContext:
        """Load and bind one immutable admission without occupying the scheduler."""
        daemon = self._daemon_owner()
        lifetime = daemon._publication_guards
        intent = self.load_context(admission)
        self.open_owner_stores()
        with lifetime.hold("admission-bind-" + admission.authority_operation_id):
            with daemon._state_guard():
                if (daemon._execution is not self or (daemon._epoch, daemon._scheduling_epoch) != epochs
                    or daemon._stop.is_set() or daemon._admission(admission.admission_id).revision != admission.revision):
                    raise CancelledError("admission preparation superseded before binding")
            return self._bind_admission_context(admission, intent)

    def _bind_admission_context(
        self, admission: LocalDaemonAdmission, intent: ManagedLocalIntent,
    ) -> PreparedAdmissionContext:
        authority = self._authority_store(admission.run_uri)
        receipt = authority.bind_coordinator_admission(
            admission.run_uri,
            CoordinatorAdmissionRequest(
                operation_id=admission.authority_operation_id,
                coordinator_id=self.coordinator_id,
                run_uri=admission.run_uri,
                intent_digest=admission.intent_digest,
            ),
        )
        if receipt.request.intent_digest != admission.intent_digest:
            raise QueueConflictError(
                "authority admission receipt does not match retained intent"
            )
        scoped_authority = _ScopedCoordinatorAuthority(
            authority,
            run_uri=admission.run_uri,
            coordinator_id=self.coordinator_id,
            ordinary_mutation_frozen=self._ordinary_mutation_frozen,
            on_grant=None if self._action_resolution is None else self._action_resolution.attach_fence,
        )
        return intent, scoped_authority

    def validate_admission_retry(
        self, admission: LocalDaemonAdmission, *, resume_cancelled: bool = False
    ) -> AuthoritativeRunSnapshot:
        """Require available, released owners before recording retry intent."""
        from .coordinator_authority import ManagedAdmissionRetryAuthority

        _intent, authority = self._admission_context(admission)
        if not isinstance(
            self._authority_store(admission.run_uri), ManagedAdmissionRetryAuthority
        ):
            raise QueueServiceError("managed admission retry authority is unavailable")
        if self.coordinator.list_run_live_states(
            admission.run_uri
        ) or self.local_assignment_reconciliation_pending(admission.run_uri):
            raise QueueConflictError(
                "managed admission retry requires released assignments"
            )
        snapshot = authority.open_run(admission.run_uri)
        allowed = {RunStatus.CANCELLED} if resume_cancelled else {RunStatus.FAILED, RunStatus.INTERRUPTED}
        if snapshot.status not in allowed:
            raise QueueConflictError(
                "managed admission retry requires failed authority state"
            )
        return snapshot

    def resume_failed_admission(
        self,
        admission: LocalDaemonAdmission,
        *,
        operation_id: str,
        expected_revision: BackendRevision,
        resume_cancelled: bool = False,
    ) -> None:
        from .coordinator_authority import ManagedAdmissionRetryAuthority

        intent, _scoped = self._admission_context(admission)
        authority = self._authority_store(admission.run_uri)
        if not isinstance(authority, ManagedAdmissionRetryAuthority):
            raise QueueServiceError("managed admission retry authority is unavailable")
        if self.coordinator.list_run_live_states(
            admission.run_uri
        ) or self.local_assignment_reconciliation_pending(admission.run_uri):
            raise QueueConflictError(
                "managed admission retry requires released assignments"
            )
        authority.resume_failed_admission(
            admission.run_uri,
            admission=CoordinatorAdmissionRequest(
                operation_id=admission.authority_operation_id,
                coordinator_id=self.coordinator_id,
                run_uri=admission.run_uri,
                intent_digest=admission.intent_digest,
            ),
            operation_id=operation_id,
            expected_revision=expected_revision,
            stage_names=intent.plan.stage_order,
            **({"resume_cancelled": True, "cancellation_operation_id": admission.cancellation_operation_id}
               if resume_cancelled else {}),
        )

    def reconcile_admission(
        self, admission: LocalDaemonAdmission,
        *, prepared_intent: ManagedLocalIntent | None = None, prepared_context: PreparedAdmissionContext | None = None,
        dispatch_work_id: str | None = None,
    ) -> LocalDaemonExecutionOutcome:
        """Reconcile one run into durable ready work without selecting capacity."""
        return _run_progress.reconcile_admission(self, admission, prepared_intent=prepared_intent,
                                                 prepared_context=prepared_context, dispatch_work_id=dispatch_work_id)


    def _settled_terminal_outcome(
        self,
        run_uri: str,
        terminal: LocalDaemonExecutionOutcome,
        *,
        slurm_in_flight: bool,
        slurm_diagnostic: str | None,
    ) -> LocalDaemonExecutionOutcome:
        """Publish terminal truth only after ordinary assignment release settles."""
        return _run_progress._settled_terminal_outcome(
            self, run_uri, terminal, slurm_in_flight=slurm_in_flight,
            slurm_diagnostic=slurm_diagnostic,
        )

    def schedule_once(
        self, admissions: Mapping[str, LocalDaemonAdmission], *,
        deadline: float | None = None,
        waiting_outcomes: dict[str, LocalDaemonExecutionOutcome] | None = None,
    ) -> tuple[str, LocalDaemonExecutionOutcome] | ScanYield | None:
        """Select and durably start one assignment from the global ready window."""
        return self._ready_windows.select(
            admissions, lambda page: _run_progress._schedule_window(self, admissions, page, waiting_outcomes=waiting_outcomes),
            deadline=deadline,
        )

    def advance(self, admission: LocalDaemonAdmission) -> LocalDaemonExecutionOutcome:
        """Compatibility wrapper for one-admission embedded callers."""

        outcome = self.reconcile_admission(admission)
        if outcome.state not in {
            LocalDaemonAdmissionState.ACTIVE,
            LocalDaemonAdmissionState.WAITING,
        }:
            return outcome
        waiting = {admission.admission_id: outcome} if outcome.state is LocalDaemonAdmissionState.WAITING else {}
        scheduled = self.schedule_once({admission.admission_id: admission}, waiting_outcomes=waiting)
        return waiting.get(admission.admission_id, outcome) if scheduled is None or scheduled is ScanYield.MORE else scheduled[1]

    def _sync_slurm_agent_references(self) -> None:
        with self.config.connect_database(self.config.control_database) as conn:
            for record in self.slurm_assignments.list_unreleased():
                if record.state == "reserved":
                    continue
                assignment = record.assignment
                conn.execute(
                    "INSERT OR IGNORE INTO agent_coordinator_references(session_id, reference_kind, reference_id, resolved) "
                    "SELECT session_id, 'assignment', ?, 0 FROM agent_sessions WHERE agent_id=? AND agent_root_id=?",
                    (
                        assignment.assignment_id,
                        assignment.agent_id,
                        assignment.agent_root_id,
                    ),
                )

    def _slurm_recoveries(
        self, assignment_ids: tuple[str, ...],
    ) -> dict[str, list[tuple[str, str, bool]]]:
        """Read the recovery requests and their withholding decisions for one task page."""
        with self.config.connect_database(self.config.control_database) as conn:
            return read_recoveries(conn, assignment_ids)

    def _slurm_task(
        self, record: SlurmStageRecord | SlurmAgentTaskRecord, facts: TaskFacts | None = None,
        submission: SlurmReadyStageSubmission | None = None,
    ) -> dict[str, PlainData]:
        profile = self._slurm_profile(
            record.assignment.profile_id, record.assignment.profile_configuration_fingerprint,
        )
        identity = record.assignment.assignment_id
        if facts is None:
            now = self._terminal_accepted_time() if record.terminal_observation is not None else None
            facts = TaskFacts(
                self._slurm_recoveries((identity,)).get(identity, ()),
                self._attempt_cancel_requested(record.assignment.run_uri, record.assignment.attempt_id),
                self._terminal_probe_due(record, now),
            )
            if profile.accounting_history is not None or facts.probe_due:
                submission = self.slurm_submissions.find(record.assignment.operation_id)
        history = self._slurm_history_from_submission(profile, submission)
        recovery_proof = None
        recovery_closed = False
        for encoded, state, _ in facts.recoveries:
            if state == "closed":
                recovery_closed = True
            elif profile.containment_helper is not None:
                request = RecoverUnknownAssignment.from_dict(json.loads(encoded))
                recovery_proof = self._slurm_recovery_proof(request, record, profile, history=history)
        return {
            "terminal_result_probe": self._terminal_probe_from_submission(record, submission)
            if facts.probe_due and recovery_proof is None and not recovery_closed else None,
            "result_identity": None if recovery_closed else self.slurm_result_identity(record),
            "recovery_request": recovery_proof,
            "schema_version": 1,
            "assignment": record.assignment.to_dict(),
            "request": dict(record.request),
            "expected_sequence": record.agent_sequence,
            "cancel_requested": facts.cancelled,
            "job_id": record.job_id,
            "cluster": record.cluster,
            "compute_release_requested": record.compute_release_requested,
            "release_requested": record.state
            in {"terminal", "logical_released", "rejected"},
            "containment_request": {
                "assignment_id": record.assignment.assignment_id,
                "agent_id": record.assignment.agent_id,
                "agent_root_id": record.assignment.agent_root_id,
                "submission_operation_id": record.assignment.operation_id,
                "profile_id": record.assignment.profile_id,
                "profile_configuration_fingerprint": record.assignment.profile_configuration_fingerprint,
                "cluster_id": record.cluster,
                "job_id": record.job_id,
                "bootstrap_incarnation_id": record.bootstrap_incarnation,
                "process_execution_id": record.process_execution_id,
                "execution_fence": record.fence,
                **history,
            },
        }

    @staticmethod
    def _slurm_history_from_submission(
        profile: SlurmReadyStageProfile, submission: SlurmReadyStageSubmission | None,
    ) -> dict[str, PlainData]:
        if profile.accounting_history is None:
            return {}
        identity = None if submission is None else submission.accounting_identity
        return {"accounting_identity": None if identity is None else identity.to_dict()}

    def slurm_agent_task_page(
        self, agent_id: str, agent_root_id: str, *, cursor: str | None = None,
    ) -> dict[str, PlainData]:
        """Build outside coordinator ownership and recheck actionable inputs before returning."""
        return read_task_page(self, agent_id, agent_root_id, cursor)

    def relay_slurm_result(
        self, agent_id: str, agent_root_id: str, evidence: Mapping[str, PlainData],
        *, _defer_publication: bool = False, _publication: _SlurmPublicationRequired | None = None,
        _defer_output: bool = False,
    ) -> Mapping[str, PlainData]:
        from ._slurm_result_transport import validate_identity
        from ._remote_stage_execution import _decode_chunk

        assignment_id = str(evidence.get("assignment_id"))
        record = self.slurm_assignments.read(assignment_id)
        if (record.assignment.agent_id, record.assignment.agent_root_id) != (
            agent_id,
            agent_root_id,
        ):
            raise QueueConflictError("SLURM result belongs to another submit agent")
        validate_identity(evidence.get("identity"), self.slurm_result_identity(record))
        if (
            record.fence is None
            or record.bootstrap_incarnation is None
            or not record.start_consumed
        ):
            raise QueueConflictError("SLURM result has no consumed execution grant")
        operation = evidence.get("result_operation")
        if operation == "report":
            report = _RemoteExecutionReport.from_dict(evidence.get("report"))
            # A lost started notification does not revoke a consumed start permit.
            if record.state == "granted":
                self.slurm_assignments.mark_running(
                    assignment_id,
                    record.bootstrap_incarnation,
                    record.fence,
                    "slurm-root-"
                    + hashlib.sha256(
                        (assignment_id + "\0" + record.bootstrap_incarnation).encode()
                    ).hexdigest(),
                )
            self.slurm_assignments.declare_report(
                assignment_id, record.bootstrap_incarnation, record.fence, report
            )
            return {"accepted": True}
        if operation == "output":
            if _defer_output:
                return self._poll_slurm_output(record, evidence)
            received = self.slurm_assignments.write_output_chunk(
                assignment_id,
                record.bootstrap_incarnation,
                str(evidence.get("transfer_id")),
                cast(int, evidence.get("offset")),
                _decode_chunk(evidence.get("data")),
                final=cast(bool, evidence.get("final")),
            )
            return {"received": received}
        if operation == "commit":
            if record.publication_cancelled_at is not None:
                raise QueueConflictError("SLURM publication was superseded by cancellation")
            if record.publication_completed_at is not None:
                return {"acknowledged": True}
            self._slurm_finalize_record(record, record.fence, _defer_publication=_defer_publication, _publication=_publication)
            return {"acknowledged": True}
        raise QueueServiceError("SLURM result operation is invalid")

    def _poll_slurm_output(self, record, evidence):
        """Bounded chunk IO; durable received offsets own restart/replay."""
        from ._remote_stage_execution import _decode_chunk

        assignment_id = record.assignment.assignment_id
        encoded = json.dumps(thaw_plain_data(evidence), sort_keys=True, separators=(",", ":"))
        key = hashlib.sha256(encoded.encode()).hexdigest()
        pending = self._slurm_chunk_futures.get(assignment_id)
        reason = "output_transfer"
        if pending is not None and pending[0] != key and pending[1].done():
            del self._slurm_chunk_futures[assignment_id]
            pending = None
        if pending is None:
            # Finished entries are disposable: replay can recover the same
            # acknowledgement from durable offsets and exact published bytes.
            for old, (_, future) in tuple(self._slurm_chunk_futures.items()):
                if len(self._slurm_chunk_futures) < 8:
                    break
                if future.done():
                    del self._slurm_chunk_futures[old]
            if len(self._slurm_chunk_futures) >= 8 or self._slurm_storage_count() >= _SLURM_STORAGE_LIMIT:
                reason = "storage_capacity"
            else:
                data = _decode_chunk(evidence.get("data"))

                def write():
                    with self._daemon_owner()._publication_guards.hold(assignment_id):
                        return self.slurm_assignments.write_output_chunk(
                            assignment_id, record.bootstrap_incarnation,
                            str(evidence.get("transfer_id")), evidence.get("offset"), data,
                            final=evidence.get("final"),
                        )

                future = self._slurm_storage_workers.submit(write)
                self._slurm_chunk_futures[assignment_id] = pending = key, future
                future.add_done_callback(lambda _: self._daemon_owner()._wake.set())
        if pending is not None and pending[0] == key and pending[1].done():
            try:
                return {"received": pending[1].result()}
            except Exception:
                del self._slurm_chunk_futures[assignment_id]
                raise
        return {
            "assignment_id": assignment_id, "identity": evidence["identity"],
            "result_operation": "output", "transfer_id": evidence.get("transfer_id"),
            "offset": evidence.get("offset"), "disposition": "pending",
            "reason": reason, "retry_after_seconds": 0.05,
        }

    def _slurm_storage_count(self):
        return len(self._slurm_storage_futures) + sum(
            not future.done() for _, future in self._slurm_chunk_futures.values()
        )

    def slurm_result_identity(self, record: SlurmStageRecord | SlurmAgentTaskRecord) -> dict[str, PlainData]:
        return {
            "coordinator_id": self.coordinator_id,
            "assignment": record.assignment.to_dict(),
            "incarnation": record.bootstrap_incarnation,
            "fence": record.fence,
        }

    def acknowledge_slurm_agent(
        self, agent_id: str, agent_root_id: str, evidence: Mapping[str, PlainData],
        *, _defer_retention: bool = False, _retained: _SlurmRetentionRequired | None = None,
        _defer_publication: bool = False, _publication: _SlurmPublicationRequired | None = None,
        _defer_output: bool = False,
    ) -> Mapping[str, PlainData]:
        if "result_operation" in evidence:
            if self._daemon_owner()._recovery_fences_ordinary_terminal(str(evidence.get("assignment_id"))):
                raise QueueConflictError(
                    "ordinary SLURM result is frozen by guarded recovery"
                )
            return self.relay_slurm_result(
                agent_id, agent_root_id, evidence,
                _defer_publication=_defer_publication, _publication=_publication,
                _defer_output=_defer_output,
            )
        if (
            set(evidence) - {"containment_diagnostic", "terminal_result_probe"}
            != {
                "schema_version",
                "provider_released",
                "assignment",
                "submission",
                "release",
                "recovery_evidence",
                "sequence",
            }
            or evidence.get("schema_version") != 1
        ):
            raise QueueServiceError("SLURM evidence version or fields are unsupported")
        if not isinstance(evidence.get("provider_released"), bool):
            raise QueueServiceError("SLURM provider release is invalid")
        if "containment_diagnostic" in evidence and evidence["containment_diagnostic"] != "terminal_controller_record_retained":
            raise QueueServiceError("SLURM containment diagnostic is invalid")
        for field in ("release", "recovery_evidence"):
            if evidence[field] is not None and not isinstance(evidence[field], Mapping):
                raise QueueServiceError("SLURM containment evidence is invalid")
        if evidence["provider_released"] is True and evidence["release"] is None:
            raise QueueConflictError("SLURM provider release requires containment")
        assignment = SlurmStageAssignment.from_dict(evidence.get("assignment"))
        release = evidence.get("release")
        record = (
            self.slurm_assignments.read_agent_task(assignment.assignment_id)
            if release is None
            else self.slurm_assignments.read(assignment.assignment_id)
        )
        if record.assignment != assignment or (
            assignment.agent_id,
            assignment.agent_root_id,
        ) != (agent_id, agent_root_id):
            raise QueueConflictError("SLURM evidence owner conflicts")
        submission = SlurmReadyStageSubmission.from_dict(evidence.get("submission"))
        if submission.request.to_dict() != dict(record.request):
            raise QueueConflictError("SLURM evidence request conflicts")
        probe = evidence.get("terminal_result_probe")
        if isinstance(probe, Mapping):
            probe = thaw_plain_data(probe)
        if probe is not None:
            from ._slurm_terminal_recovery import probe_request

            if (not isinstance(probe, Mapping) or set(probe) != {"request", "state"}
                or record.terminal_observation is None
                or probe["request"] != probe_request(record.terminal_observation)
                or probe["state"] not in ("missing", "available", "unavailable", "invalid")):
                raise QueueConflictError("SLURM terminal result probe conflicts")
        sequence = evidence.get("sequence")
        if isinstance(sequence, bool) or not isinstance(sequence, int):
            raise QueueServiceError("SLURM evidence sequence is invalid")
        if isinstance(release, Mapping):
            assert isinstance(record, SlurmStageRecord)
            if self._recovery_retains_assignment(assignment.assignment_id):
                raise QueueConflictError(
                    "ordinary SLURM release is frozen by guarded recovery"
                )
            if submission.state is not ReadyStageState.REJECTED or release != {
                "kind": "definite_rejection"
            }:
                if (
                    release.get("state") != "CONTAINED"
                    or release.get("echo")
                    != self._slurm_task(record)["containment_request"]
                ):
                    raise QueueConflictError(
                        "SLURM release lacks exact containment evidence"
                    )
                if (
                    record.state not in {"terminal", "logical_released", "released"}
                    and not (record.publication_requested_at is not None and record.report is not None)
                    and not self._attempt_cancel_requested(assignment.run_uri, assignment.attempt_id)
                ):
                    raise QueueConflictError("SLURM live assignment cannot release")
        self.slurm_assignments.accept_agent_evidence(
            assignment.assignment_id, sequence, evidence
        )
        if isinstance(probe, Mapping):
            self.slurm_assignments.record_terminal_probe(assignment.assignment_id, probe)
        # Exact replay completes a crash between durable acceptance and projection.
        self.slurm_submissions.acknowledge(submission)
        capability = submission.capability
        if capability is not None:
            profile = self._slurm_profile(assignment.profile_id, assignment.profile_configuration_fingerprint)
            trusted_user = profile.job_private_file_provider.delivery_kind == "user_private_file_v1"
            capability_policy = {
                "delivery_kind": "user_private_file_v1",
                "expires_at": capability.expires_at,
            } if trusted_user else {}
            self.slurm_assignments.install_capability(
                assignment.assignment_id,
                operation_id=assignment.operation_id,
                request_digest=assignment.request_digest,
                profile_id=assignment.profile_id,
                profile_descriptor=assignment.profile_descriptor,
                verifier=capability.verifier,
                **capability_policy,
            )
            if submission.state is ReadyStageState.SUBMITTING:
                self.slurm_assignments.mark_submission_eligible(
                    assignment.assignment_id,
                    operation_id=assignment.operation_id,
                    request_digest=assignment.request_digest,
                    profile_id=assignment.profile_id,
                    profile_descriptor=assignment.profile_descriptor,
                    verifier=capability.verifier,
                    **capability_policy,
                )
        if submission.state is not ReadyStageState.INTENT and not (
            submission.job_id is None and record.job_id is not None
        ):
            self.slurm_assignments.record_submission(
                assignment.assignment_id,
                state=submission.state.value,
                job_id=submission.job_id,
                cluster=submission.cluster,
            )
        if isinstance(release, Mapping):
            record = self.slurm_assignments.read(assignment.assignment_id)
            if (record.publication_requested_at is not None and record.publication_completed_at is None and record.publication_cancelled_at is None
                and not self._attempt_cancel_requested(assignment.run_uri, assignment.attempt_id)):
                # Containment has been checked above; publication still owns the
                # scientific result, so physical release must not synthesize it.
                if evidence.get("provider_released") is True:
                    self.slurm_assignments.release_compute(assignment.assignment_id, sequence, evidence)
                    return {"assignment_id": assignment.assignment_id, "sequence": sequence,
                            "disposition": "pending", "reason": "output_publication",
                            "retry_after_seconds": 5}
                return {"sequence": sequence, "cancel_requested": False}
            if submission.state is ReadyStageState.REJECTED and release == {
                "kind": "definite_rejection"
            }:
                self._remote_authority(assignment.run_uri).unbind_prepared_attempt(
                    assignment.run_uri,
                    assignment_id=assignment.assignment_id,
                    attempt_id=assignment.attempt_id,
                )
            else:
                if (
                    release.get("state") != "CONTAINED"
                    or release.get("echo")
                    != self._slurm_task(record)["containment_request"]
                ):
                    raise QueueConflictError(
                        "SLURM release lacks exact containment evidence"
                    )
                if record.state not in {"terminal", "logical_released", "released"}:
                    if not self._attempt_cancel_requested(assignment.run_uri, assignment.attempt_id):
                        raise QueueConflictError("SLURM live assignment cannot release")
                    authority = self._remote_authority(assignment.run_uri)
                    if record.fence is None:
                        authority.unbind_prepared_attempt(
                            assignment.run_uri,
                            assignment_id=assignment.assignment_id,
                            attempt_id=assignment.attempt_id,
                        )
                    else:
                        authority.record_managed_attempt_terminal(
                            assignment.run_uri,
                            fence=ExecutionFence(
                                assignment.assignment_id,
                                assignment.attempt_id,
                                record.fence,
                            ),
                            status=StageStatus.CANCELLED,
                            reason=LifecycleReason(
                                code="worker.slurm_cancelled",
                                detail={"containment": dict(release)},
                            ),
                        )
                    self.slurm_assignments.mark_contained_cancelled(
                        assignment.assignment_id
                    )
                    record = self.slurm_assignments.read(assignment.assignment_id)
            if record.state in {"terminal", "rejected"}:
                self.slurm_assignments.advance(
                    assignment.assignment_id,
                    expected=record.state,
                    next_state="logical_released",
                )
            if (record.publication_requested_at is not None and record.publication_completed_at is None
                and self._attempt_cancel_requested(assignment.run_uri, assignment.attempt_id)):
                assert record.fence is not None  # Publication requires an accepted execution fence.
                self.slurm_assignments.cancel_publication(assignment.assignment_id, record.fence)
                record = self.slurm_assignments.read(assignment.assignment_id)
            if evidence.get("provider_released") is True:
                from ._shared_recovery import WIRE

                # Accepted exact containment/revocation owns unfinished retention.
                # Final release and cleanup still wait for the retained outcome.
                if self.slurm_assignments.schema_version >= 5:
                    self.slurm_assignments.release_compute(assignment.assignment_id, sequence, evidence)
                if record.publication_cancelled_at is not None:
                    pending = self._slurm_storage_futures.get(assignment.assignment_id)
                    if pending is not None and isinstance(pending[1], _SlurmPublicationRequired):
                        if not pending[0].done():
                            return {"assignment_id": assignment.assignment_id, "sequence": sequence,
                                    "disposition": "pending", "reason": "assignment_storage_busy",
                                    "retry_after_seconds": 5}
                        # Cancellation supersedes the result, not the running IO.
                        # Settle it before release even when no recovery tree exists.
                        del self._slurm_storage_futures[assignment.assignment_id]
                    if assignment.assignment_id in self._slurm_storage_failed_publications:
                        self._slurm_storage_failed_publications.discard(assignment.assignment_id)
                        self._slurm_storage_failures.pop(assignment.assignment_id, None)
                        self._slurm_storage_errors.pop(assignment.assignment_id, None)
                        self._slurm_storage_retry_at.pop(assignment.assignment_id, None)
                if (record.fence is not None and record.state != "released"
                    and WIRE in record.delivery.worker_metadata):
                    if _retained is not None:
                        if not _retained.validates(self, record, evidence):
                            raise QueueConflictError("SLURM recovery retention context changed")
                        _retained.commit()
                    else:
                        retention = _SlurmRetentionRequired(self, record, evidence)
                        if _defer_retention:
                            raise retention
                        retention.retain()
                        retention.commit()
                if (record.state != "released" and record.terminal_observation is not None
                    and record.terminal_observation.get("phase") == "bootstrap"):
                    # The provider has confirmed physical containment and revoked the
                    # capability. An interrupted retry decision replays on this receipt.
                    self._record_bootstrap_retry(record)
                self.slurm_assignments.release(assignment.assignment_id)
                with self.config.connect_database(self.config.control_database) as conn:
                    conn.execute(
                        "UPDATE agent_coordinator_references SET resolved=1 WHERE reference_kind='assignment' AND reference_id=?",
                        (assignment.assignment_id,),
                    )
        return {
            "sequence": sequence,
            "cancel_requested": self._attempt_cancel_requested(assignment.run_uri, assignment.attempt_id),
        }

    def _perform_slurm_storage(self, continuation):
        key = continuation.record.assignment.assignment_id
        started = datetime.now(timezone.utc).isoformat()
        with self._slurm_storage_progress_lock:
            self._slurm_storage_progress[key] = {
                "started_at": started, "last_progress_at": started,
                "phase": "verifying_publication" if isinstance(continuation, _SlurmPublicationRequired) else "sealing_recovery",
            }
        try:
            if isinstance(continuation, _SlurmPublicationRequired):
                continuation.prepare_guarded()
            else:
                continuation.retain_guarded()
        except Exception:
            with self._slurm_storage_progress_lock:
                self._slurm_storage_progress[key] = {**self._slurm_storage_progress[key],
                    "last_progress_at": datetime.now(timezone.utc).isoformat(), "phase": "failed"}
            raise
        with self._slurm_storage_progress_lock:
            self._slurm_storage_progress[key] = {**self._slurm_storage_progress[key],
                "last_progress_at": datetime.now(timezone.utc).isoformat(), "phase": "prepared"}

    def slurm_storage_observations(self, run_uri):
        """Explain pending effects; process-local worker facts are not receipts."""
        observations = []
        for record in self.slurm_assignments.list_run_unreleased(run_uri):
            key = record.assignment.assignment_id
            pending = self._slurm_storage_futures.get(key)
            failure = self._slurm_storage_errors.get(key)
            _, evidence = self.slurm_assignments.agent_evidence(key)
            retention = evidence is not None and evidence.get("provider_released") is True
            publication = record.publication_requested_at is not None and record.publication_completed_at is None and record.publication_cancelled_at is None
            state = ("retry_wait" if failure and self._slurm_storage_retry_at.get(key, 0) > monotonic()
                     else "failed" if failure else "commit_pending" if pending and pending[0].done()
                     else "running" if pending and pending[0].running() else "queued" if pending
                     else "pending" if retention or publication else "idle")
            with self._slurm_storage_progress_lock:
                progress = dict(self._slurm_storage_progress.get(key, {}))
            chunk = self._slurm_chunk_futures.get(key)
            observations.append({
                "assignment_id": key,
                "result_transfer": {
                    "state": "idle" if chunk is None else "received" if chunk[1].done() and chunk[1].exception() is None
                    else "failed" if chunk[1].done() else "running" if chunk[1].running() else "queued",
                    "worker_state_consistency": "process_local",
                },
                "compute": {"state": "released" if record.compute_released_at else "reserved",
                            "released_at": record.compute_released_at},
                "publication": {"state": "cancelled" if record.publication_cancelled_at else "applied" if record.publication_completed_at else
                                state if record.publication_requested_at else "not_requested",
                                "accepted_at": record.publication_requested_at,
                                "completed_at": record.publication_completed_at},
                "storage": {"state": state,
                            "kind": ("publication" if isinstance(pending[1], _SlurmPublicationRequired)
                                     else "recovery_retention") if pending else None,
                            "worker_state_consistency": "process_local",
                            "progress": progress or None,
                            "accepted_evidence_at": record.agent_evidence_accepted_at,
                            "retry_after_seconds": max(0, self._slurm_storage_retry_at.get(key, 0) - monotonic()),
                            "last_error": failure},
            })
        return {"availability": "available", "assignments": observations}

    def reconcile_slurm_storage(self):
        """Advance durable effects even without a connected submit agent."""
        records = self.slurm_assignments.pending_storage_page(after=self._slurm_storage_cursor)
        for record in records:
            assignment = record.assignment
            self._slurm_storage_cursor = assignment.assignment_id
            try:
                _, retained_evidence = self.slurm_assignments.agent_evidence(assignment.assignment_id)
                cancelled_release = (
                    retained_evidence is not None
                    and isinstance(retained_evidence.get("release"), Mapping)
                    and self._attempt_cancel_requested(assignment.run_uri, assignment.attempt_id)
                )
                if cancelled_release:
                    # Recover a crash after authority cancellation but before the
                    # publication supersession marker, without an agent poll.
                    evidence = retained_evidence
                elif record.publication_requested_at is not None and record.publication_completed_at is None and record.publication_cancelled_at is None:
                    evidence = {"assignment_id": assignment.assignment_id,
                                "identity": self.slurm_result_identity(record), "result_operation": "commit"}
                else:
                    evidence = retained_evidence
                    if evidence is None:
                        continue
                self.acknowledge_slurm_pending(assignment.agent_id, assignment.agent_root_id, evidence)
            except Exception as error:
                self._slurm_storage_errors[assignment.assignment_id] = str(error)
        if len(records) < 32:
            self._slurm_storage_cursor = None

    def acknowledge_slurm_pending(self, agent_id, agent_root_id, evidence, *, _defer_output=False):
        """Accept exact evidence and poll bounded storage without waiting on IO.

        Called under the cycle lock by authenticated sessions or reconciliation
        of previously retained evidence. Futures never own durable intent.
        """
        if self.slurm_assignments.schema_version < 5:
            raise QueueServiceError("pending SLURM effects require execution schema 5")
        publication = evidence.get("result_operation") == "commit"
        if not publication and evidence.get("provider_released") is not True:
            return self.acknowledge_slurm_agent(agent_id, agent_root_id, evidence, _defer_output=_defer_output)
        assignment_id = (evidence.get("assignment_id") if publication
                         else evidence.get("assignment", {}).get("assignment_id"))
        pending = self._slurm_storage_futures.get(assignment_id)
        completed = None
        if pending is not None and pending[0].done():
            try:
                pending[0].result()
            except Exception as error:
                if isinstance(pending[1], _SlurmPublicationRequired):
                    self._slurm_storage_failed_publications.add(assignment_id)
                self._slurm_storage_failures[assignment_id] = error
                self._slurm_storage_errors[assignment_id] = str(error)
                self._slurm_storage_retry_at[assignment_id] = monotonic() + 5
                del self._slurm_storage_futures[assignment_id]
                pending = None
            else:
                completed = pending[1]
        try:
            reply = self.acknowledge_slurm_agent(
                agent_id, agent_root_id, evidence,
                _defer_retention=True, _defer_publication=True,
                _retained=completed if isinstance(completed, _SlurmRetentionRequired) else None,
                _publication=completed if isinstance(completed, _SlurmPublicationRequired) else None,
            )
        except (_SlurmRetentionRequired, _SlurmPublicationRequired) as continuation:
            pending = self._slurm_storage_futures.get(assignment_id)
            if pending is not None:
                previous = pending[1]
                if type(previous) is not type(continuation):
                    identity = ({"identity": evidence["identity"], "result_operation": "commit"}
                                if publication else {"sequence": evidence["sequence"]})
                    return {"assignment_id": assignment_id, **identity, "disposition": "pending",
                            "reason": "assignment_storage_busy", "retry_after_seconds": 5}
                if (previous.record.assignment != continuation.record.assignment
                    or previous.record.fence != continuation.record.fence
                    or previous.record.delivery != continuation.record.delivery
                    or previous.roots != continuation.roots
                    or getattr(previous, "evidence", None) != getattr(continuation, "evidence", None)
                    or previous.record.report != continuation.record.report):
                    raise QueueConflictError("SLURM pending storage context changed")
            reason = "output_publication" if publication else "recovery_retention"
            if pending is None:
                failure = self._slurm_storage_failures.get(assignment_id)
                if failure is not None and not isinstance(failure, OSError):
                    raise QueueConflictError(f"SLURM storage effect failed: {failure}") from failure
                if monotonic() < self._slurm_storage_retry_at.get(assignment_id, 0):
                    reason = "storage_retry"
                elif self._slurm_storage_count() >= _SLURM_STORAGE_LIMIT:
                    reason = "storage_capacity"
                else:
                    future = self._slurm_storage_workers.submit(
                        self._perform_slurm_storage, continuation,
                    )
                    self._slurm_storage_futures[assignment_id] = (future, continuation)
                    future.add_done_callback(lambda _: self._daemon_owner()._wake.set())
            identity = ({"identity": evidence["identity"], "result_operation": "commit"}
                        if publication else {"sequence": evidence["sequence"]})
            return {"assignment_id": assignment_id, **identity, "disposition": "pending",
                    "reason": reason, "retry_after_seconds": 5}
        if reply.get("disposition") == "pending":
            return reply
        if completed is not None:
            self._slurm_storage_futures.pop(assignment_id, None)
        with self._slurm_storage_progress_lock:
            self._slurm_storage_progress.pop(assignment_id, None)
        self._slurm_storage_failures.pop(assignment_id, None)
        self._slurm_storage_retry_at.pop(assignment_id, None)
        self._slurm_storage_errors.pop(assignment_id, None)
        current = self.slurm_assignments.read(assignment_id)
        return {**reply, "assignment_id": assignment_id, "disposition": "applied",
                "result_committed": current.publication_completed_at is not None}

    def _drive_local_slurm(self, record: SlurmStageRecord) -> None:
        if self._slurm_agent is None or record.assignment.agent_id != self.agent_id:
            return
        identity = record.assignment.assignment_id
        pending = self._slurm_storage_futures.get(identity)
        retained = None
        if pending is not None:
            future, retained = pending
            if not future.done():
                return
            # Completed tokens are disposable. A single replay can finish
            # publication and then request recovery retention for this assignment.
            del self._slurm_storage_futures[identity]
            future.result()
        try:
            self._slurm_agent.step(
                self._slurm_task(record),
                lambda evidence: self.acknowledge_slurm_agent(
                    record.assignment.agent_id, record.assignment.agent_root_id, evidence,
                    _defer_retention=True, _defer_output=True,
                    _retained=retained if isinstance(retained, _SlurmRetentionRequired) else None,
                    _defer_publication=True,
                    _publication=retained if isinstance(retained, _SlurmPublicationRequired) else None,
                ),
                # Completing storage verification is independent of scheduler
                # progress. Do not drop the prepared effect behind a poll delay.
                resume_storage=retained is not None,
                allow_submission=retained is None,
            )
        except (_SlurmRetentionRequired, _SlurmPublicationRequired) as continuation:
            # Embedded Slurm has no HTTP request thread to yield the cycle lock.
            # Its durable unacknowledged receipt is retried after bounded worker
            # verification/retention completes; no acknowledgement is released early.
            if identity not in self._slurm_storage_futures and self._slurm_storage_count() < _SLURM_STORAGE_LIMIT:
                future = self._slurm_storage_workers.submit(
                    continuation.prepare_guarded if isinstance(continuation, _SlurmPublicationRequired)
                    else continuation.retain_guarded,
                )
                self._slurm_storage_futures[identity] = (future, continuation)
                future.add_done_callback(lambda _: self._daemon_owner()._wake.set())
            return

    def _release_slurm_assignment(self, assignment_id: str) -> None:
        record = self.slurm_assignments.read(assignment_id)
        if record.state == "released":
            return
        if record.state in {"terminal", "rejected"}:
            self.slurm_assignments.advance(
                assignment_id, expected=record.state, next_state="logical_released"
            )
        elif record.state != "logical_released":
            raise QueueConflictError("SLURM assignment is not releasable")
        self._drive_local_slurm(self.slurm_assignments.read(assignment_id))
        if self.slurm_assignments.read(assignment_id).state != "released":
            raise SlurmPlanningError("slurm_release_awaiting_acknowledgement")

    def _reserved_decision_revision(self, assignment: ManagedAssignment | SlurmStageAssignment) -> BackendRevision:
        work = self.stage_work_store.find_stage_work(assignment.stage_work_id)
        if work is None:
            raise QueueConflictError("reservation stage work is missing")
        # An old reservation lacks its scheduling revision. Its immutable preparation
        # revision is conservative: replay an accepted bind or requeue for a new decision.
        if work.scheduling_diagnostics.get("assignment_id") != assignment.assignment_id:
            return work.authority_revision
        revision = work.scheduling_diagnostics.get("decision_revision")
        return work.authority_revision if revision is None else BackendRevision.from_dict(revision)

    def _bind_slurm_reservation(
        self, authority: _ScopedCoordinatorAuthority, assignment: SlurmStageAssignment,
        revision: BackendRevision,
    ) -> bool:
        try:
            authority.bind_prepared_attempt(
                assignment.run_uri, assignment_id=assignment.assignment_id,
                attempt_id=assignment.attempt_id, expected_revision=revision,
            )
        except PreparedAttemptBindRejected:
            self._release_unbound_slurm(assignment.assignment_id)
            return False
        self.slurm_assignments.advance(assignment.assignment_id, expected="reserved", next_state="bound")
        return True

    def _release_unbound_slurm(self, assignment_id: str) -> None:
        # Pre-upgrade reservations may already own a session reference.
        with self.config.connect_database(self.config.control_database) as conn:
            conn.execute(
                "UPDATE agent_coordinator_references SET resolved=1 "
                "WHERE reference_kind='assignment' AND reference_id=?", (assignment_id,),
            )
        self.slurm_assignments.release_unbound(assignment_id)

    def _reject_slurm_assignment(
        self, record: SlurmStageRecord, authority: _ScopedCoordinatorAuthority
    ) -> None:
        """Perform the definite-rejection release saga in its only safe order."""

        if record.state != "rejected":
            raise QueueConflictError("SLURM assignment is not definitely rejected")
        # The authority call is idempotent.  It is intentionally separate from
        # every release owner so a crash leaves the same rejected record for
        # replay and can never free capacity while the fence is still bound.
        authority.unbind_prepared_attempt(
            record.assignment.run_uri,
            assignment_id=record.assignment.assignment_id,
            attempt_id=record.assignment.attempt_id,
        )
        self._release_slurm_assignment(record.assignment.assignment_id)

    def _reconcile_slurm_steps(
        self,
        run_uri: str,
        authority: _ScopedCoordinatorAuthority,
    ) -> ObservationSteps[tuple[bool, str | None]]:
        steps = self._slurm_record_steps(run_uri, authority)
        pending_error: Exception | None = None
        value = None
        try:
            while True:
                # Attribute scheduler work to this phase and run each requested
                # observation or guarded recovery on its original bounded worker.
                with phase("coordinator.reconcile_slurm_run"):
                    try:
                        request = steps.send(value) if pending_error is None else steps.throw(pending_error)
                    except StopIteration as settled:
                        return settled.value
                try:
                    value = yield request
                except Exception as error:
                    pending_error = error
                else:
                    pending_error = None
        finally:
            steps.close()

    def _slurm_record_steps(
        self, run_uri: str, authority: _ScopedCoordinatorAuthority,
    ) -> ObservationSteps[tuple[bool, str | None]]:
        if self._slurm_agent is not None and self.agent_id is not None:
            agent_id = self.agent_id
            # Replay can carry the final provider-release proof. Use the
            # same retained storage worker as the authenticated session.
            acknowledge = (self.acknowledge_slurm_pending if self.slurm_assignments.schema_version >= 5
                           else self.acknowledge_slurm_agent)
            self._slurm_agent.replay_pending(lambda evidence: acknowledge(agent_id, agent_id, evidence))
        records = self.slurm_assignments.list_run_unreleased(run_uri)
        if not records:
            return False, None
        in_flight = False
        diagnostic: str | None = None
        for retained in records:
            record = retained
            assignment_id = record.assignment.assignment_id
            if self._recovery_retains_assignment(assignment_id):
                diagnostic = diagnostic or "slurm_guarded_recovery_pending"
                continue
            if record.state == "accepted" and self._claim_failed_slurm_bootstrap(record, authority):
                record = self.slurm_assignments.read(assignment_id)
            if record.state == "bootstrap_failed":
                self.slurm_assignments.advance(assignment_id, expected="bootstrap_failed", next_state="terminal")
                record = self.slurm_assignments.read(assignment_id)
            if record.state in {"granted", "running"} and record.report is not None and record.fence is not None:
                snapshot = yield
                if self.slurm_assignments.read(assignment_id) != record or self._recovery_retains_assignment(assignment_id):
                    in_flight = True
                    continue
                if self._reconcile_slurm_terminal_assignment(record, authority, snapshot):
                    record = self.slurm_assignments.read(assignment_id)
            if record.state in {"logical_released", "terminal", "rejected"}:
                try:
                    if record.state == "rejected":
                        self._reject_slurm_assignment(record, authority)
                    else:
                        self._release_slurm_assignment(assignment_id)
                except SlurmPlanningError:
                    in_flight = True
                    diagnostic = diagnostic or "slurm_release_awaiting_acknowledgement"
                    continue
                if record.state == "rejected":
                    diagnostic = diagnostic or "slurm_submission_rejected"
                continue
            if record.state == "conflict":
                in_flight = True
                diagnostic = diagnostic or "slurm_submission_conflict"
                continue
            if record.state == "reserved":
                if not self._bind_slurm_reservation(
                    authority, record.assignment, self._reserved_decision_revision(record.assignment),
                ):
                    continue
                self._sync_slurm_agent_references()
                record = self.slurm_assignments.read(assignment_id)
            self._drive_local_slurm(record)
            record = self.slurm_assignments.read(assignment_id)
            if record.state == "released":
                continue
            terminal_diagnostic = yield from self._terminal_without_report_steps(record)
            diagnostic = diagnostic or terminal_diagnostic
            in_flight = True
        return in_flight, diagnostic

    def _claim_failed_slurm_bootstrap(
        self, record: SlurmStageRecord, authority: _ScopedCoordinatorAuthority,
    ) -> bool:
        from loom.pipeline.executors.slurm.history import operation_job_name

        policy = self.config.slurm_terminal_recovery
        if (policy is None or not policy.enabled or record.bootstrap_incarnation is None
            or record.fence is not None or record.start_consumed or record.process_execution_id is not None
            or record.report_present):
            return False
        assignment = record.assignment
        submission = self.slurm_submissions.find(assignment.operation_id)
        if (submission is None or submission.scheduler_source != "sacct"
            or submission.scheduler_state not in {"FAILED", "TIMEOUT", "CANCELLED"}
            or submission.accounting_identity is None):
            return False
        physical = submission.accounting_identity
        if ((submission.job_id, submission.cluster) != (record.job_id, record.cluster)
            or (physical.job_id, physical.cluster, physical.job_name) != (
                record.job_id, record.cluster, operation_job_name(assignment.operation_id))):
            return False
        now = self._terminal_accepted_time()
        if now is None:
            return False
        facts: dict[str, PlainData] = {
            "assignment_id": assignment.assignment_id, "incarnation": record.bootstrap_incarnation,
            "accounting": physical.to_dict(), "scheduler_state": submission.scheduler_state,
        }
        reason = LifecycleReason(code="worker.slurm_bootstrap_failed",
                                 message="SLURM job ended before its worker was granted execution",
                                 detail=facts)
        with self.config.connect_database(self.config.control_database) as conn:
            # The grant owner takes this same lock. The authority CAS also
            # arbitrates a grant that survived a crash before local projection.
            conn.execute("BEGIN IMMEDIATE")
            fresh = self.slurm_assignments.read(assignment.assignment_id)
            if (fresh.state != "accepted" or fresh.bootstrap_incarnation != record.bootstrap_incarnation
                or fresh.job_id != record.job_id or fresh.cluster != record.cluster
                or fresh.fence is not None or fresh.start_consumed or fresh.process_execution_id is not None
                or fresh.report_present):
                return False
            if action_attempt_cancelled(conn, assignment.run_uri, assignment.attempt_id):
                snapshot = authority.open_run(assignment.run_uri)
                if not any(attempt.attempt_id == assignment.attempt_id and attempt.reason == reason
                           for stage in snapshot.stages if stage.stage_name == assignment.stage_name
                           for attempt in stage.attempts):
                    return False
            if not authority.fail_prepared_attempt(
                assignment.run_uri, assignment_id=assignment.assignment_id,
                attempt_id=assignment.attempt_id, reason=reason,
            ):
                return False
            self.slurm_assignments.claim_failed_bootstrap(fresh, facts, now)
        return True

    def _record_bootstrap_retry(self, record: SlurmStageRecord) -> None:
        assignment = record.assignment
        observation = record.terminal_observation
        assert observation is not None
        at = str(observation["first_observed_at"])
        failure = ExecutionFailure(
            schema_version=EXECUTION_FAILURE_SCHEMA_VERSION, run_uri=assignment.run_uri,
            stage_name=assignment.stage_name, attempt=assignment.attempt, failed_at=at,
            executor="slurm-bootstrap", failure_type="executor_infrastructure",
            message="SLURM job ended before its worker was granted execution",
            details={"assignment_id": assignment.assignment_id, "job_id": record.job_id},
        )
        self._record_terminal_retry(
            self._authority_store(assignment.run_uri), run_uri=assignment.run_uri,
            stage_name=assignment.stage_name, attempt=assignment.attempt,
            status=StageStatus.FAILED, recorded_at=at, failure=failure,
        )

    def _terminal_accounting_identity(self, record: SlurmStageRecord | SlurmAgentTaskRecord) -> dict[str, PlainData] | None:
        if not self._terminal_identity_candidate(record):
            return None
        return self._terminal_identity_from_submission(record, self.slurm_submissions.find(record.assignment.operation_id))

    @staticmethod
    def _terminal_identity_candidate(record: SlurmStageRecord | SlurmAgentTaskRecord) -> bool:
        return (not record.report_present and record.state in {"granted", "running", "unknown"}
                and record.start_consumed and record.fence is not None and record.bootstrap_incarnation is not None
                and record.cluster is not None)

    def _terminal_identity_from_submission(
        self, record: SlurmStageRecord | SlurmAgentTaskRecord, submission: SlurmReadyStageSubmission | None,
    ) -> dict[str, PlainData] | None:
        if (submission is None or submission.scheduler_source != "sacct"
            or submission.scheduler_state not in {"TIMEOUT", "FAILED", "CANCELLED", "COMPLETED"}
            or submission.accounting_identity is None
            or (submission.job_id, submission.cluster) != (record.job_id, record.cluster)):
            return None
        return {
            "result": self.slurm_result_identity(record),
            "accounting": submission.accounting_identity.to_dict(),
            "scheduler_state": submission.scheduler_state,
        }

    def _terminal_accepted_time(self) -> str | None:
        with self.config.connect_database(self.config.control_database) as conn:
            return self._read_terminal_accepted_time(conn)

    @staticmethod
    def _read_terminal_accepted_time(conn: sqlite3.Connection) -> str | None:
        state = dict(conn.execute(
            "SELECT key, value FROM daemon_metadata WHERE key IN "
            "('accepted_time_health', 'accepted_time_high_water')"
        ))
        return state.get("accepted_time_high_water") if state.get("accepted_time_health") == "healthy" else None

    def _terminal_probe_due(self, record: SlurmStageRecord | SlurmAgentTaskRecord, now: str | None) -> bool:
        policy = self.config.slurm_terminal_recovery
        observation = record.terminal_observation
        return bool(policy is not None and policy.enabled and observation is not None and now is not None
                    and (parse_timestamp(now) - parse_timestamp(str(observation["first_observed_at"]))).total_seconds()
                    >= policy.terminal_result_grace_seconds)

    def _terminal_probe_from_submission(
        self, record: SlurmStageRecord | SlurmAgentTaskRecord, submission: SlurmReadyStageSubmission | None,
    ) -> dict[str, PlainData] | None:
        from ._slurm_terminal_recovery import probe_request

        observation = record.terminal_observation
        if (observation is None or not self._terminal_identity_candidate(record)
                or self._terminal_identity_from_submission(record, submission) != observation["identity"]):
            return None
        return probe_request(observation)

    def _terminal_result_probe(self, record: SlurmStageRecord | SlurmAgentTaskRecord) -> dict[str, PlainData] | None:
        if record.terminal_observation is None or not self._terminal_probe_due(record, self._terminal_accepted_time()):
            return None
        return self._terminal_probe_from_submission(record, self.slurm_submissions.find(record.assignment.operation_id))

    def _reconcile_terminal_without_report(
        self, record: SlurmStageRecord, authority: _ScopedCoordinatorAuthority,
    ) -> str | None:
        return _run_progress._drive_run_steps(self._terminal_without_report_steps(record), authority, record.assignment.run_uri)

    def _terminal_without_report_steps(self, record: SlurmStageRecord) -> ObservationSteps[str | None]:
        """Initiate the existing guarded owner from current report and accounting evidence."""
        if self.config.slurm_terminal_recovery is None or not self.config.slurm_terminal_recovery.enabled:
            return None
        identity = self._terminal_accounting_identity(record)
        if identity is None:
            return None
        now = self._terminal_accepted_time()
        if now is None:
            return "slurm_terminal_clock_unhealthy"
        self.slurm_assignments.observe_terminal_once(record.assignment.assignment_id, identity, now)
        record = self.slurm_assignments.read(record.assignment.assignment_id)
        if self._terminal_result_probe(record) is None:
            return "slurm_terminal_result_grace"
        observation = record.terminal_observation
        assert observation is not None
        probe = observation["probe"]
        if not isinstance(probe, Mapping):
            return "slurm_terminal_result_inspection_pending"
        if probe["state"] != "missing":
            return "slurm_terminal_result_" + str(probe["state"])
        assignment = record.assignment
        recovery_id = "terminal-" + hashlib.sha256(
            json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        with self.config.connect_database(self.config.control_database) as conn:
            prior = conn.execute("SELECT state FROM recovery_operations WHERE recovery_id=?", (recovery_id,)).fetchone()
        if prior is not None:
            return "slurm_terminal_recovery_" + str(prior[0])
        snapshot = yield
        if (self.slurm_assignments.read(assignment.assignment_id) != record
            or self._terminal_accounting_identity(record) != identity or self._terminal_result_probe(record) is None
            or self._recovery_retains_assignment(assignment.assignment_id)):
            return None
        attempt = next((
            attempt for stage in snapshot.stages if stage.stage_name == assignment.stage_name
            for attempt in stage.attempts if attempt.attempt_id == assignment.attempt_id
        ), None)
        if attempt is None or attempt.status not in {StageStatus.SUBMITTED, StageStatus.RUNNING}:
            return None
        from ._slurm_start import intended_execution_id

        request = RecoverUnknownAssignment(
            recovery_id=recovery_id, run_uri=assignment.run_uri,
            stage_name=assignment.stage_name, attempt=assignment.attempt,
            stage_work_id=assignment.stage_work_id, assignment_id=assignment.assignment_id,
            process_execution_id=record.process_execution_id or intended_execution_id(assignment.assignment_id, cast(str, record.bootstrap_incarnation)),
            execution_fence=cast(str, record.fence),
            target=SlurmRecoveryTarget(assignment.profile_id, assignment.operation_id, cast(str, record.cluster), cast(str, record.job_id), cast(str, record.bootstrap_incarnation)),
            expected_state_version=attempt.revision.sequence,
            requested_outcome="failed", consider_retry=False,
            reason="Exact terminal Slurm accounting; result absent after grace period",
        )
        daemon = self._daemon_owner()
        admission = daemon.admission_for_run_uri(assignment.run_uri)
        from .local_daemon import _RecoveryNotAccepted

        try:
            yield daemon._scheduled_recovery(request, "loom:terminal-recovery", admission)
        except _RecoveryNotAccepted:
            return None
        return "slurm_terminal_recovery_pending"

    def settle_continuation(
        self, admission: LocalDaemonAdmission, *, accepted_at: str,
        observe_snapshot: _slurm_retry.ObserveRetrySnapshot | None = None,
        admit_recovery: _slurm_retry.AdmitRetryRecovery | None = None,
    ) -> ContinuationPending | ContinuationConflict | None:
        """Collect provider evidence before verifying and freezing a target revision."""
        unresolved = _slurm_retry.reconcile(
            self, admission.run_uri, accepted_at=accepted_at,
            observe_snapshot=observe_snapshot, admit_recovery=admit_recovery,
        )
        if unresolved is not None:
            return unresolved
        if admission.state in {LocalDaemonAdmissionState.FAILED, LocalDaemonAdmissionState.CANCELLED} and (
            self.coordinator.list_run_live_states(admission.run_uri)
            or self.local_assignment_reconciliation_pending(admission.run_uri)
        ):
            return ContinuationPending("waiting_for_assignment_release")
        return None

    def _reconcile_slurm_terminal_assignment(
        self,
        record: SlurmStageRecord,
        authority: _ScopedCoordinatorAuthority,
        snapshot: AuthoritativeRunSnapshot,
    ) -> bool:
        """Mirror exact authority terminal evidence before provider release.

        A bootstrap may lose its response after committing the authority result,
        leaving the assignment in ``granted`` or ``running``.  The retained
        report, assignment/attempt binding, fence, and authority stage result
        must all agree before this recovery advances the assignment.  This
        keeps an authority-terminal admission retryable until the shared revoke
        owner receives a definite acknowledgement.
        """

        if record.state not in {"granted", "running"}:
            return False
        report = record.report
        fence = record.fence
        if report is None or fence is None:
            return False
        stage = next(
            (
                item
                for item in snapshot.stages
                if item.stage_name == record.assignment.stage_name
            ),
            None,
        )
        if stage is None or stage.status is not report.status:
            return False
        granted = authority.grant_prepared_attempt(
            record.assignment.run_uri,
            assignment_id=record.assignment.assignment_id,
            attempt_id=record.assignment.attempt_id,
        )
        if granted.fencing_token != fence:
            raise QueueConflictError("SLURM terminal fence conflicts")
        self.slurm_assignments.mark_terminal(record.assignment.assignment_id)
        return True

    def recovery_has_ordinary_winner(self, request: RecoverUnknownAssignment) -> bool:
        """Recheck complete ordinary truth before containment and before close."""

        binding = self._recovery_binding(request)
        run_uri, stage_name, attempt, attempt_id = binding[1:]
        authority = self._authority_store(run_uri)
        snapshot = authority.open_run(run_uri)
        for stage in snapshot.stages:
            if stage.stage_name != stage_name:
                continue
            for item in stage.attempts:
                if item.attempt != attempt or item.attempt_id != attempt_id:
                    continue
                if item.status in {
                    StageStatus.SUCCEEDED,
                    StageStatus.FAILED,
                    StageStatus.CANCELLED,
                }:
                    detail = {} if item.reason is None else item.reason.detail
                    return detail.get("recovery_id") != request.recovery_id
                break
        if isinstance(request.target, SlurmRecoveryTarget):
            record = cast(SlurmStageRecord, binding[0])
            if record.report is None or record.fence is None:
                return False
            try:
                self.slurm_assignments.committed_result(
                    record.assignment.assignment_id,
                    cast(str, record.bootstrap_incarnation),
                    record.fence,
                )
            except QueueConflictError:
                return False
            return True
        if self._managed_target_is_remote(request.assignment_id):
            return self._remote_result_is_complete(request.assignment_id)
        assert self.journal is not None
        return self.journal.read_result(request.assignment_id) is not None

    def validate_recovery_admission(self, request: RecoverUnknownAssignment) -> None:
        """Require an exact current unknown target before recovery is durable."""

        binding = self._recovery_binding(request)
        run_uri, stage_name, attempt, attempt_id = binding[1:]
        snapshot = self._authority_store(run_uri).open_run(run_uri)
        matches = [
            item
            for stage in snapshot.stages
            if stage.stage_name == stage_name
            for item in stage.attempts
            if item.attempt == attempt and item.attempt_id == attempt_id
        ]
        if len(matches) != 1:
            raise QueueConflictError("recovery authority identity conflicts")
        current = matches[0]
        if (
            current.revision.sequence != request.expected_state_version
            or current.status not in {StageStatus.SUBMITTED, StageStatus.RUNNING}
        ):
            raise QueueConflictError("recovery expected state conflicts")
        if not self._recovery_binding_is_unknown(request, binding):
            raise QueueConflictError("recovery target is not in an exact unknown state")

    def recovery_target_is_still_unknown(
        self, request: RecoverUnknownAssignment
    ) -> bool:
        """Recheck the target-owned unknown fact after intent wins admission."""

        binding = self._recovery_binding(request)
        return self._recovery_binding_is_unknown(request, binding)

    def _recovery_binding_is_unknown(
        self,
        request: RecoverUnknownAssignment,
        binding: tuple[object, str, str, int, str],
    ) -> bool:
        if isinstance(request.target, SlurmRecoveryTarget):
            record = cast(SlurmStageRecord, binding[0])
            if request.recovery_id.startswith(_slurm_retry.PROVIDER_RECOVERY_PREFIX):
                outcome = _slurm_retry.terminal_state(self, record)
                if (record.report is not None or self._run_cancellation_operation(request.run_uri) is not None
                    or outcome is None or request.reason != _slurm_retry.reason(outcome)):
                    # A cancellation, changed accounting or late worker report
                    # supersedes an uncommitted close. Replay a CAS that already
                    # won before a coordinator crash using the journaled evidence.
                    snapshot = self._authority_store(request.run_uri).open_run(request.run_uri)
                    return any(
                        item.attempt_id == record.assignment.attempt_id and item.reason is not None
                        and item.reason.detail.get("recovery_id") == request.recovery_id
                        for stage in snapshot.stages if stage.stage_name == request.stage_name
                        for item in stage.attempts
                    )
            if record.report is not None:
                return False
            if record.state == "unknown":
                return True
            prestart = (
                record.state == "granted" and record.start_consumed
                and record.bootstrap_incarnation is not None and record.fence is not None
                and record.process_execution_id is None
            )
            if record.state != "running" and not prestart:
                return False
            submission = self.slurm_submissions.find(record.assignment.operation_id)
            return submission is not None and (
                (not prestart and (submission.scheduler_source == "unavailable"
                                   or submission.scheduler_state == "UNKNOWN"))
                or (
                    submission.scheduler_source == "sacct"
                    and submission.scheduler_state in _slurm_retry.GUARDED_TERMINAL_STATES
                    # The submission owner validates and retains the accounting
                    # incarnation. Eligibility alone never proves containment.
                    and submission.accounting_identity is not None
                    and (submission.job_id, submission.cluster)
                    == (record.job_id, record.cluster)
                )
            )
        if self._managed_target_is_remote(request.assignment_id):
            with self.config.connect_database(self.config.control_database) as conn:
                conn.row_factory = sqlite3.Row
                row = conn.execute(
                    "SELECT state, report_json, session_id FROM remote_assignments "
                    "WHERE assignment_id = ?",
                    (request.assignment_id,),
                ).fetchone()
                if row is None or row["report_json"] is not None:
                    return False
                coordinator_state = self.coordinator.state(request.assignment_id)
                if coordinator_state == "unknown":
                    return str(row["state"]) in {"GRANTED", "RUNNING", "UNKNOWN"}
                if coordinator_state not in {"granted", "running"} or str(
                    row["state"]
                ) not in {"GRANTED", "RUNNING"}:
                    return False
                offer = conn.execute(
                    "SELECT MAX(expires_at) AS expires_at FROM agent_offers "
                    "WHERE session_id = ?",
                    (str(row["session_id"]),),
                ).fetchone()
            observed_at = (
                utc_timestamp()
                if self.daemon is None
                else self._daemon_owner()._clock()  # noqa: SLF001
            )
            # Draining invalidates current offers without erasing their expiry.
            # Require every retained offer to have expired before recovery.
            return (
                offer is not None
                and offer["expires_at"] is not None
                and str(offer["expires_at"]) < observed_at
            )
        return self._is_exact_retained_unknown(request.assignment_id)

    def resolve_recovery_evidence(
        self, request: RecoverUnknownAssignment
    ) -> tuple[str, Mapping[str, PlainData] | None]:
        """Return target-owned evidence, a pending remote request, or UNKNOWN."""

        binding = self._recovery_binding(request)
        if isinstance(request.target, SlurmRecoveryTarget):
            record = cast(SlurmStageRecord, binding[0])
            profile = self._slurm_profile(
                record.assignment.profile_id,
                record.assignment.profile_configuration_fingerprint,
            )
            if profile.containment_helper is None:
                return "unknown", None
            proof = self._slurm_recovery_proof(request, record, profile)
            self._drive_local_slurm(record)
            _, acknowledged = self.slurm_assignments.agent_evidence(
                record.assignment.assignment_id
            )
            evidence = (
                None if acknowledged is None else acknowledged.get("recovery_evidence")
            )
            if not isinstance(evidence, Mapping) or evidence.get("echo") != proof:
                return "pending", None
            self._validate_persisted_recovery_evidence(request, binding, evidence)
            return "contained", evidence
        if self._managed_target_is_remote(request.assignment_id):
            return self._remote_managed_recovery_evidence(request)
        assert self.config.agent_root is not None
        assert self.supervisor is not None
        assignment = cast(ManagedAssignment, binding[0])
        workspace = _ResidentAssignmentWorkspace(
            self.config.agent_root, assignment.assignment_id, sqlite_policy=self.config.sqlite_policy, durable_files=self.config.durable_files)
        raw = workspace.supervisor_launch_json()
        if raw is None:
            return "unknown", None
        try:
            from ._managed_local import _launch_from_value

            launch = _launch_from_value(json.loads(raw))
            if not self._launch_matches_recovery(request, launch):
                return "unknown", None
            receipt = self.supervisor.contain(launch)
            if receipt.state is not SupervisorLaunchState.CONTAINED:
                return "unknown", None
            evidence = _managed_containment_evidence(
                {
                    "kind": "managed_supervisor",
                    "state": "CONTAINED",
                    "supervisor_id": launch.supervisor_id,
                    "continuity_epoch": launch.continuity_epoch,
                    "agent_id": assignment.agent_id,
                    "supervisor_agent_id": launch.agent_id,
                    "session_id": launch.session_id,
                    "assignment_id": launch.assignment_id,
                    "process_execution_id": launch.process_execution_id,
                    "execution_fence": launch.execution_fence,
                    "launch_operation_id": launch.launch_operation_id,
                    "launch_spec_digest": launch.spec_digest,
                    "supervisor_revision": receipt.supervisor_revision,
                    "worker_result_digest": receipt.worker_result_digest,
                }
            )
        except (ManagedLocalError, QueueServiceError, ValueError):
            return "unknown", None
        return "contained", evidence

    def close_recovered_assignment(
        self,
        request: RecoverUnknownAssignment,
        evidence: Mapping[str, PlainData],
        *,
        recorded_at: str,
    ) -> Mapping[str, PlainData]:
        """Close from persisted evidence and write one existing-owner decision."""

        binding = self._recovery_binding(request)
        self._validate_persisted_recovery_evidence(request, binding, evidence)
        run_uri, stage_name, attempt, attempt_id = binding[1:]
        authority_store = self._authority_store(run_uri)
        authority = _ScopedCoordinatorAuthority(
            authority_store,
            run_uri=run_uri,
            coordinator_id=self.coordinator_id,
        )
        status = (
            StageStatus.FAILED
            if request.requested_outcome == "failed"
            else StageStatus.CANCELLED
        )
        if (request.recovery_id.startswith(_slurm_retry.PROVIDER_RECOVERY_PREFIX)
            and not self._recovery_binding_is_unknown(request, binding)):
            return {"recovery_id": request.recovery_id, "state": "superseded", "evidence": "TARGET_STATE_CHANGED"}
        try:
            transition = authority.close_managed_attempt_fence(
                run_uri,
                recovery_id=request.recovery_id,
                fence=ExecutionFence(
                    request.assignment_id, attempt_id, request.execution_fence
                ),
                expected_state_version=request.expected_state_version,
                status=status,
                reason=LifecycleReason(
                    code="operator.recovery_close",
                    message=request.reason,
                    detail={
                        "assignment_id": request.assignment_id,
                        "evidence": dict(evidence),
                    },
                ),
            )
        except AuthorityStoreError as exc:
            if "ordinary terminal fact supersedes recovery" in str(exc):
                return {
                    "recovery_id": request.recovery_id,
                    "state": "superseded",
                    "evidence": "ORDINARY_TERMINAL",
                }
            raise
        decision: RetryDecisionRecord | None = None
        if request.consider_retry:
            decision = self._record_recovery_reliability(
                authority_store,
                request=request,
                stage_name=stage_name,
                attempt=attempt,
                status=status,
                recorded_at=recorded_at,
            )
        return {
            "recovery_id": request.recovery_id,
            "state": "closed",
            "evidence": dict(evidence),
            "revision": transition.revision.sequence,
            "retry_allowed": None if decision is None else decision.should_retry,
            "next_attempt": None if decision is None else decision.next_attempt,
            "physical_ownership": "retained",
        }

    def reconcile_closed_slurm_recovery(
        self, request: RecoverUnknownAssignment, evidence: Mapping[str, PlainData]
    ) -> None:
        """Hand an exact recovery close to ordinary contained provider release.

        The authority close remains the terminal fact; no worker report is
        synthesized. Replays also run for admissions already marked failed.
        Fresh release containment, credential revocation and recovery sealing
        remain with the existing agent/coordinator acknowledgement protocol.
        """
        if not isinstance(request.target, SlurmRecoveryTarget):
            raise QueueConflictError("SLURM recovery release requires a SLURM target")
        binding = self._recovery_binding(request)
        record = cast(SlurmStageRecord, binding[0])
        if record.state == "released":
            return
        self._validate_persisted_recovery_evidence(request, binding, evidence)
        snapshot = self._authority_store(request.run_uri).open_run(request.run_uri)
        matches = [
            attempt
            for stage in snapshot.stages if stage.stage_name == request.stage_name
            for attempt in stage.attempts
            if attempt.attempt == request.attempt and attempt.attempt_id == binding[4]
        ]
        status = StageStatus.FAILED if request.requested_outcome == "failed" else StageStatus.CANCELLED
        if len(matches) != 1:
            raise QueueConflictError("SLURM recovery release authority identity conflicts")
        current = matches[0]
        reason = current.reason
        if (
            current.status is not status or reason is None
            or reason.code != "operator.recovery_close"
            or reason.detail.get("recovery_id") != request.recovery_id
            or reason.detail.get("assignment_id") != request.assignment_id
            or reason.detail.get("evidence") != evidence
        ):
            raise QueueConflictError("SLURM recovery did not win the exact authority close")
        self.slurm_assignments.mark_terminal(request.assignment_id)
        try:
            self._release_slurm_assignment(request.assignment_id)
        except SlurmPlanningError:
            # A later cycle/agent acknowledgement finishes the same release.
            return

    def _record_recovery_reliability(
        self,
        authority: Any,
        *,
        request: RecoverUnknownAssignment,
        stage_name: str,
        attempt: int,
        status: StageStatus,
        recorded_at: str,
    ) -> RetryDecisionRecord:
        failure = (
            None
            if status is StageStatus.CANCELLED
            else ExecutionFailure(
                schema_version=EXECUTION_FAILURE_SCHEMA_VERSION,
                run_uri=request.run_uri,
                stage_name=stage_name,
                attempt=attempt,
                failed_at=recorded_at,
                executor="guarded-recovery",
                failure_type="executor_infrastructure",
                message=request.reason,
                executor_metadata={"recovery_id": request.recovery_id},
                details={"assignment_id": request.assignment_id},
            )
        )
        return self._record_terminal_retry(
            authority, run_uri=request.run_uri, stage_name=stage_name, attempt=attempt,
            status=status, recorded_at=recorded_at, failure=failure,
        )

    def _record_terminal_retry(
        self, authority: Any, *, run_uri: str, stage_name: str, attempt: int,
        status: StageStatus, recorded_at: str, failure: ExecutionFailure | None,
    ) -> RetryDecisionRecord:
        store: RunReliabilityStore = _AuthorityReliabilityStore(authority)
        run_status = authority.open_run(run_uri).status
        intent = load_managed_local_intent(
            self.config,
            run_uri,
            slurm_profiles=self._scheduling.available_slurm_profiles(),
        )
        record_resolved_reliability_policy_fact(
            store,
            run_uri=run_uri,
            stage_name=stage_name,
            attempt=attempt,
            resolved_runtime=intent.runtime[stage_name],
            recorded_at=recorded_at,
        )
        terminal_state = (
            StageAttemptTransactionState.FAILED
            if status is StageStatus.FAILED
            else StageAttemptTransactionState.CANCELLED
        )
        transactions = tuple(
            item
            for item in store.list_stage_attempt_transactions(
                run_uri, stage_name=stage_name
            )
            if item.attempt == attempt
            and item.state
            in {
                StageAttemptTransactionState.FAILED,
                StageAttemptTransactionState.CANCELLED,
            }
        )
        if transactions and any(
            item.state is not terminal_state for item in transactions
        ):
            raise QueueConflictError("recovery reliability transition conflicts")
        if not transactions:
            record_stage_reliability_transition(
                store,
                run_status=run_status, run_uri=run_uri,
                stage_name=stage_name,
                attempt=attempt,
                state=terminal_state,
                stage_status=status,
                recorded_at=recorded_at,
            )
        decisions = tuple(
            item
            for item in store.list_retry_decisions(
                run_uri, stage_name=stage_name
            )
            if item.status.attempt == attempt
        )
        if decisions:
            if len(decisions) != 1:
                raise QueueConflictError("recovery retry decision conflicts")
            return decisions[0]
        decision = record_retry_decision_for_stage_result(
            store,
            run_status=run_status, run_uri=run_uri,
            stage_name=stage_name,
            attempt=attempt,
            stage_status=status,
            recorded_at=recorded_at,
            policy=_recovery_retry_policy(
                authority, run_uri, stage_name, attempt
            ),
            failure=failure,
        )
        return decision

    def _recovery_binding(
        self, request: RecoverUnknownAssignment
    ) -> tuple[object, str, str, int, str]:
        if isinstance(request.target, SlurmRecoveryTarget):
            record = self.slurm_assignments.read(request.assignment_id)
            target = request.target
            process_execution_id = record.process_execution_id
            if (
                process_execution_id is None
                and record.state in {"granted", "terminal", "logical_released", "released"}
                and record.start_consumed and record.bootstrap_incarnation is not None
            ):
                from ._slurm_start import intended_execution_id

                # A grant identifies a possible execution, not evidence of a
                # started process. Exact allocation containment still gates close.
                process_execution_id = intended_execution_id(
                    record.assignment.assignment_id, record.bootstrap_incarnation,
                )
            if (
                record.assignment.operation_id != target.submission_operation_id
                or record.assignment.profile_id != target.profile_id
                or record.job_id != target.job_id
                or record.cluster != target.cluster_id
                or record.bootstrap_incarnation != target.bootstrap_incarnation_id
                or record.fence != request.execution_fence
                or process_execution_id != request.process_execution_id
            ):
                raise QueueConflictError("SLURM recovery target identity conflicts")
            binding = (
                record,
                record.assignment.run_uri,
                record.assignment.stage_name,
                record.assignment.attempt,
                record.assignment.attempt_id,
            )
            _validate_recovery_request_identity(request, binding)
            return binding
        target = cast(ManagedRecoveryTarget, request.target)
        remote = self._managed_target_is_remote(request.assignment_id)
        assignment_agent_id = target.agent_id
        matches = [
            item
            for item in self.coordinator.retained_assignments(
                agent_id=assignment_agent_id
            )
            if item[0].assignment_id == request.assignment_id
            and item[0].session_id == target.session_id
        ]
        if len(matches) != 1:
            raise QueueConflictError("managed recovery target identity conflicts")
        assignment = matches[0][0]
        if remote:
            with self.config.connect_database(self.config.control_database) as conn:
                conn.row_factory = sqlite3.Row
                row = conn.execute(
                    "SELECT r.*, s.agent_id FROM remote_assignments r "
                    "JOIN agent_sessions s ON s.session_id = r.session_id "
                    "WHERE r.assignment_id = ?",
                    (request.assignment_id,),
                ).fetchone()
            process_execution_id = self._remote_process_execution_id(request.assignment_id)
            if process_execution_id is None and row is not None and row["state"] == "GRANTED":
                # The agent may lose startup acknowledgement before publishing
                # its first event. Its root execution identity is deterministic;
                # closing still requires the exact target-owned containment proof.
                process_execution_id = f"{request.assignment_id}:root"
            if (
                row is None
                or str(row["agent_id"]) != target.agent_id
                or str(row["session_id"]) != target.session_id
                or row["fence"] != request.execution_fence
                or str(row["run_uri"]) != request.run_uri
                or str(row["stage_work_id"]) != request.stage_work_id
                or str(row["stage_name"]) != request.stage_name
                or int(row["attempt"]) != request.attempt
                or str(row["attempt_id"]) != assignment.attempt_id
                or process_execution_id != request.process_execution_id
            ):
                raise QueueConflictError("managed recovery target identity conflicts")
        elif (
            self.journal is None
            or self.journal.read_grant_fence(request.assignment_id)
            != request.execution_fence
        ):
            raise QueueConflictError("managed recovery target identity conflicts")
        binding = (
            assignment,
            assignment.run_uri,
            assignment.stage_name,
            assignment.attempt,
            assignment.attempt_id,
        )
        _validate_recovery_request_identity(request, binding)
        return binding

    def _managed_target_is_remote(self, assignment_id: str) -> bool:
        with self.config.connect_database(self.config.control_database) as conn:
            return (
                conn.execute(
                    "SELECT 1 FROM remote_assignments WHERE assignment_id = ?",
                    (assignment_id,),
                ).fetchone()
                is not None
            )

    def _remote_process_execution_id(self, assignment_id: str) -> str | None:
        with self.config.connect_database(self.config.execution_database) as conn:
            row = conn.execute(
                "SELECT payload_json FROM coordinator_events "
                "WHERE assignment_id = ? AND sequence = 1",
                (assignment_id,),
            ).fetchone()
        if row is None:
            return None
        payload = json.loads(str(row[0]))
        value = (
            payload.get("process_execution_id")
            if isinstance(payload, Mapping)
            else None
        )
        return value if isinstance(value, str) else None

    def _remote_result_is_complete(self, assignment_id: str) -> bool:
        with self.config.connect_database(self.config.control_database) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT report_json FROM remote_assignments WHERE assignment_id = ?",
                (assignment_id,),
            ).fetchone()
            if row is None or row["report_json"] is None:
                return False
            report = _RemoteExecutionReport.from_dict(
                json.loads(str(row["report_json"]))
            )
            outputs = tuple(
                conn.execute(
                    "SELECT finalized FROM remote_transfers WHERE assignment_id = ? "
                    "AND direction = 'output'",
                    (assignment_id,),
                )
            )
        return len(outputs) == len(report.outputs) and all(
            bool(item["finalized"]) for item in outputs
        )

    def _remote_managed_recovery_evidence(
        self, request: RecoverUnknownAssignment
    ) -> tuple[str, Mapping[str, PlainData] | None]:
        operation_id = (
            "recover-remote-"
            + hashlib.sha256(
                f"{request.recovery_id}\0{request.assignment_id}".encode()
            ).hexdigest()
        )
        control = AgentAssignmentControl(
            operation_id=operation_id,
            session_id=cast(ManagedRecoveryTarget, request.target).session_id,
            assignment_id=request.assignment_id,
            fence=request.execution_fence,
            process_execution_id=request.process_execution_id,
        )
        encoded = json.dumps(control.value(), sort_keys=True, separators=(",", ":"))
        with self.config.connect_database(self.config.control_database) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT request_json, state, result_code, evidence_json "
                "FROM remote_assignment_controls WHERE assignment_id = ?",
                (request.assignment_id,),
            ).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO remote_assignment_controls("
                    "operation_id, session_id, assignment_id, request_json, state, "
                    "result_code, evidence_json, acknowledged) "
                    "VALUES (?, ?, ?, ?, 'pending_delivery', NULL, NULL, 0)",
                    (
                        operation_id,
                        control.session_id,
                        control.assignment_id,
                        encoded,
                    ),
                )
                conn.commit()
                if self.daemon is not None:
                    self.daemon._poll_waiters.notify(control.session_id)
                return "pending", None
            retained = AgentAssignmentControl.from_value(
                json.loads(str(row["request_json"]))
            )
            if (
                retained.session_id != control.session_id
                or retained.assignment_id != control.assignment_id
                or retained.fence != control.fence
                or retained.process_execution_id != control.process_execution_id
            ):
                conn.commit()
                return "unknown", None
            code = None if row["result_code"] is None else str(row["result_code"])
            raw_evidence = row["evidence_json"]
            conn.commit()
        if code is None:
            return "pending", None
        if code != "contained" or raw_evidence is None:
            return "unknown", None
        value = json.loads(str(raw_evidence))
        if not isinstance(value, Mapping):
            return "unknown", None
        try:
            evidence = _managed_containment_evidence(value)
        except QueueServiceError:
            return "unknown", None
        if not self._managed_evidence_matches(request, evidence):
            return "unknown", None
        return "contained", evidence

    def _launch_matches_recovery(
        self, request: RecoverUnknownAssignment, launch: object
    ) -> bool:
        target = cast(ManagedRecoveryTarget, request.target)
        return (
            getattr(launch, "assignment_id", None) == request.assignment_id
            and (
                self._managed_target_is_remote(request.assignment_id)
                or getattr(launch, "agent_id", None) == self.agent_id
            )
            and getattr(launch, "session_id", None) == target.session_id
            and getattr(launch, "process_execution_id", None)
            == request.process_execution_id
            and getattr(launch, "execution_fence", None) == request.execution_fence
        )

    @staticmethod
    def _managed_evidence_matches(
        request: RecoverUnknownAssignment, evidence: Mapping[str, PlainData]
    ) -> bool:
        target = cast(ManagedRecoveryTarget, request.target)
        return (
            evidence.get("agent_id") == target.agent_id
            and evidence.get("session_id") == target.session_id
            and evidence.get("assignment_id") == request.assignment_id
            and evidence.get("process_execution_id") == request.process_execution_id
            and evidence.get("execution_fence") == request.execution_fence
        )

    def _slurm_recovery_proof(
        self,
        request: RecoverUnknownAssignment,
        record: SlurmStageRecord | SlurmAgentTaskRecord,
        profile: SlurmReadyStageProfile, *, history: dict[str, PlainData] | None = None,
    ) -> dict[str, PlainData]:
        helper = profile.containment_helper
        if helper is None:
            raise QueueServiceError("SLURM containment helper is unavailable")
        if history is None:
            submission = self.slurm_submissions.find(record.assignment.operation_id) if profile.accounting_history is not None else None
            history = self._slurm_history_from_submission(profile, submission)
        return {
            "assignment_id": record.assignment.assignment_id,
            "profile_id": record.assignment.profile_id,
            "profile_configuration_fingerprint": record.assignment.profile_configuration_fingerprint,
            "helper_descriptor": helper.descriptor,
            "submission_operation_id": record.assignment.operation_id,
            "cluster_id": cast(str, record.cluster),
            "job_id": cast(str, record.job_id),
            "bootstrap_incarnation_id": record.bootstrap_incarnation,
            "process_execution_id": request.process_execution_id,
            "execution_fence": request.execution_fence,
            **history,
        }

    def _validate_persisted_recovery_evidence(
        self,
        request: RecoverUnknownAssignment,
        binding: tuple[object, str, str, int, str],
        evidence: Mapping[str, PlainData],
    ) -> None:
        if isinstance(request.target, SlurmRecoveryTarget):
            record = cast(SlurmStageRecord, binding[0])
            profile = self._slurm_profile(
                record.assignment.profile_id,
                record.assignment.profile_configuration_fingerprint,
            )
            proof = self._slurm_recovery_proof(request, record, profile)
            helper = profile.containment_helper
            if (
                set(evidence)
                != {
                    "kind",
                    "state",
                    "helper_descriptor",
                    "evidence_id",
                    "evidence_revision",
                    "echo",
                }
                or evidence.get("kind") != "slurm_helper"
                or evidence.get("state") != "CONTAINED"
                or helper is None
                or evidence.get("helper_descriptor") != helper.descriptor
                or evidence.get("echo") != proof
                or not isinstance(evidence.get("evidence_id"), str)
                or not isinstance(evidence.get("evidence_revision"), str)
            ):
                raise QueueConflictError("persisted SLURM recovery evidence conflicts")
            return
        try:
            managed = _managed_containment_evidence(evidence)
        except QueueServiceError as exc:
            raise QueueConflictError(
                "persisted managed recovery evidence conflicts"
            ) from exc
        if not self._managed_evidence_matches(request, managed):
            raise QueueConflictError("persisted managed recovery evidence conflicts")
        if not self._managed_target_is_remote(request.assignment_id):
            from ._managed_local import _launch_from_value

            assert self.config.agent_root is not None
            raw = _ResidentAssignmentWorkspace(
                self.config.agent_root, request.assignment_id, sqlite_policy=self.config.sqlite_policy, durable_files=self.config.durable_files).supervisor_launch_json()
            if raw is None:
                raise QueueConflictError(
                    "managed recovery launch evidence is unavailable"
                )
            launch = _launch_from_value(json.loads(raw))
            if (
                not self._launch_matches_recovery(request, launch)
                or managed.get("supervisor_id") != launch.supervisor_id
                or managed.get("supervisor_agent_id") != launch.agent_id
                or managed.get("continuity_epoch") != launch.continuity_epoch
                or managed.get("launch_operation_id") != launch.launch_operation_id
                or managed.get("launch_spec_digest") != launch.spec_digest
            ):
                raise QueueConflictError(
                    "persisted managed recovery evidence conflicts"
                )

    def _prepared_ready_request(
        self, record: StageWorkRecord, snapshot: AuthoritativeRunSnapshot,
        intent: ManagedLocalIntent, *, speculative: bool = False,
    ) -> tuple[StageWorkerRequest | None, str | None]:
        from functools import partial
        from ._ready_preparation import prepare_ready_request
        from loom.fingerprints import hash_mapping

        runtime = _worker_runtime(intent, record.stage_name)
        identity = hash_mapping({
            "stage_work_id": record.stage_work_id, "attempt_id": record.attempt_id,
            "plan_fingerprint": record.plan_fingerprint,
            "bound_inputs": record.bound_inputs, "upstream_commits": record.upstream_commits,
            "runtime": runtime._to_worker_metadata(),
        })
        prepare = partial(
            prepare_ready_request, root=self.config.run_store_root,
            record=record, snapshot=snapshot,
            stage=intent.pipeline.get_stage(record.stage_name),
            stage_plan=next(s for s in intent.plan.ordered_stage_plans if s.stage_name == record.stage_name),
            fingerprint_context=intent.plan.fingerprint_context, runtime=runtime,
            produced=_produced_outputs(snapshot),
        )
        gpu = record.placement.resource_request.entries.get("gpu")
        key = record.run_uri, record.stage_name
        try:
            result, reason = self._ready_preparations.poll(
                key, identity, prepare, work_id=record.stage_work_id, speculative=speculative,
                attempt_id=record.attempt_id, admission_id=record.admission_id,
                resource_class="gpu" if gpu is not None and gpu.amount > 0 else "cpu",
            )
        finally:
            queued = self._ready_preparations.request_queued_ns(key, record.stage_work_id)
            if queued is not None:
                self._scheduling_waits.queued(record, queued)
                context = self._cycle_contexts.get(record.admission_id)
                if context is not None:
                    self._scheduling_waits.context_progress(record, timing_for(context), "request_queued", queued)
        if reason == "stage_preparation_capacity":
            self._scheduling_waits.prequeue(record, "preparation_capacity")
        elif reason == "stage_preparation_superseded":
            self._scheduling_waits.prequeue(record, "preparation_owner_held")

        if reason is not None and not speculative:
            self._scheduling_waits.record(record.run_uri, record.stage_name, "request_preparation")
        return result, reason

    def _record_reservation(self, record: StageWorkRecord, assignment_id: str, offer: str | None) -> None:
        available = self._ready_preparations.request_available_ns(
            (record.run_uri, record.stage_name), record.stage_work_id,
        )
        self._scheduling_waits.reserved(record, assignment_id, offer, available)

    def _local_offer_timing(self) -> tuple[str, int] | None:
        observed = self._cycle_local_offer
        if observed is None:
            return None
        return (f"local:{self._local_capacity_generation}:{observed.sampled_at}",
                int((observed.sampled_at + 30) * 1_000_000_000))

    def _prepared_input_descriptors(self, record, worker_request):
        from functools import partial
        from loom.fingerprints import hash_mapping
        from ._ready_preparation import describe_inputs
        return self._ready_preparations.poll(
            (record.run_uri, record.stage_name),
            hash_mapping(worker_request.to_dict()), partial(describe_inputs, worker_request),
            phase="input-descriptors",
        )

    @staticmethod
    def _assignment_input_descriptors(assignment_id, inspected):
        return tuple((replace(descriptor, transfer_id="input-" + hashlib.sha256(
            (assignment_id + "\0" + descriptor.logical_name + "\0" + descriptor.artifact_id).encode()
        ).hexdigest()), path) for descriptor, path in inspected)

    def _prepared_recovery_predecessors(self, record, delivery):
        from functools import partial
        from loom.fingerprints import hash_mapping
        from loom.serialization import freeze_plain_data
        from ._ready_preparation import inspect_recovery_predecessors
        from ._shared_recovery import WIRE

        wire = delivery.worker_metadata.get(WIRE)
        if wire is None or not wire["predecessors"]:
            return True, None
        references = tuple(freeze_plain_data(ref) for ref in wire["predecessors"])
        roots = freeze_plain_data(self.config.coordinator_shared_roots)
        # Binding is recomputed from current durable ownership each cycle.
        # Assignment/offer IDs can change without changing these closures.
        identity = hash_mapping({"attempt_id": record.attempt_id,
                                 "predecessors": list(references), "roots": roots})
        return self._ready_preparations.poll(
            (record.run_uri, record.stage_name), identity,
            partial(inspect_recovery_predecessors, references, roots),
            phase="recovery-predecessors",
        )

    def _dispatch_slurm_ready(
        self,
        *,
        admission: LocalDaemonAdmission,
        intent: ManagedLocalIntent,
        authority: _ScopedCoordinatorAuthority,
        snapshot: AuthoritativeRunSnapshot,
        stage_work_id: str,
    ) -> LocalDaemonExecutionOutcome | None:
        epochs = self._cycle_context_epochs.get(admission.admission_id)
        record = self.stage_work_store.find_stage_work(stage_work_id)
        if (
            record is None
            or record.admission_id != admission.admission_id
            or record.scheduling_state is not SchedulingProjectionState.READY
            or record.placement.route.kind is not ExecutionRouteKind.SLURM
        ):
            return None
        profile = self._slurm_profile(
            cast(str, record.placement.route.profile_id),
            cast(
                str,
                record.placement.route.profile_configuration_fingerprint,
            ),
        )
        # Reopening an unstarted decision advances the projection revision.
        # Keep the prior operation available for exact recovery and inspection.
        operation_id = (
            "slurm-op-"
            + hashlib.sha256(
                (
                    admission.admission_id
                    + "\0"
                    + record.stage_work_id
                    + "\0"
                    + profile.configuration_fingerprint
                    + "\0" + str(record.projection_revision)
                ).encode()
            ).hexdigest()
        )
        assignment_id = (
            "slurm-assignment-"
            + hashlib.sha256(
                (record.stage_work_id + "\0" + operation_id).encode()
            ).hexdigest()
        )
        try:
            # An expired offer must not trigger preparation/report IO while the
            # agent is trying to reconnect through this same coordinator. This
            # is only a preflight; select again below after worker validation.
            from .shared_execution import staging_continuation_required

            stage = intent.pipeline.get_stage(record.stage_name)
            continuing = staging_continuation_required(stage.factory.target_path, stage.stage_config, stage.fingerprint_fields)
            continuation_options = {"require_continuation": True} if continuing else {}
            self._select_slurm_agent(profile, **continuation_options)
            if profile.result_storage is None:
                raise QueueServiceError(
                    "SLURM requires qualified durable result storage"
                )
            budget = self.config.slurm_admission
            requested_gpus = _slurm_requested_gpu_count(record.placement.resource_request)
            if (requested_gpus and budget is not None and budget.max_reserved_gpus is not None
                and self.slurm_assignments.find_operation(operation_id) is None
                and self.slurm_assignments.reserved_gpu_count() + requested_gpus > budget.max_reserved_gpus):
                # Advisory preparation preflight. reserve() remains the atomic
                # admission owner and rechecks the same budget at commit.
                raise SlurmAdmissionDeferred(
                    "slurm_gpu_capacity_reserved", "SLURM GPU reservation budget is full",
                )
            request = map_ready_stage(
                _check_commands=False,
                placement=record.placement,
                profile=profile,
                operation_id=operation_id,
                stage_work_id=record.stage_work_id,
                run_uri=record.run_uri,
                attempt_id=record.attempt_id,
            )
            self._scheduling_waits.prequeue(record, "unknown")
            worker_request, preparation_reason = self._prepared_ready_request(record, snapshot, intent)
            if worker_request is None:
                return LocalDaemonExecutionOutcome(LocalDaemonAdmissionState.WAITING, preparation_reason)
            if (
                worker_request.run_uri != record.run_uri
                or worker_request.stage_name != record.stage_name
                or worker_request.attempt != record.attempt
                or worker_request.executor_name != profile.executor_name
            ):
                raise QueueConflictError("SLURM worker preparation identity conflicts")
            _require_retained_resource_handoff_match(
                worker_request.resolved_runtime,
                _worker_runtime(intent, record.stage_name),
            )
            owner_id, owner_root_id = self._select_slurm_agent(profile, **continuation_options)
            assignment = SlurmStageAssignment(
                agent_id=owner_id,
                agent_root_id=owner_root_id,
                assignment_id=assignment_id,
                operation_id=operation_id,
                run_uri=record.run_uri,
                stage_work_id=record.stage_work_id,
                stage_name=record.stage_name,
                attempt=record.attempt,
                attempt_id=record.attempt_id,
                profile_id=profile.profile_id,
                profile_descriptor=profile.descriptor,
                profile_configuration_fingerprint=profile.configuration_fingerprint,
                request_digest=request.digest,
            )
            from .submitted_execution import assignment_binding
            from ._submitted_container_policy import SubmittedContainerPolicy
            from .shared_execution import assignment_scope
            from loom.fingerprints import hash_mapping

            fingerprint = cast(StageFingerprintRecord, worker_request.fingerprint).to_dict()
            submitted = assignment_binding(fingerprint)
            if submitted is not None:
                if profile.submitted_container_policy is None:
                    raise QueueConflictError("SLURM profile has no submitted container policy")
                policy = SubmittedContainerPolicy.from_dict(profile.submitted_container_policy)
                if policy.capability != submitted[1] and not policy.capability.permits(submitted[1]):
                    raise QueueConflictError("SLURM profile does not authorize the submitted capability")
                policy.capability.require_execution(submitted[0])
                scope = assignment_scope(fingerprint)
                if scope is None:
                    raise QueueConflictError("submitted SLURM work requires shared execution")
                inspection_identity = {
                    "attempt_id": record.attempt_id,
                    "profile_fingerprint": profile.configuration_fingerprint,
                    "worker_request": worker_request.to_dict(),
                }

                def poll_inspection():
                    validation = self._input_validations.poll(
                        record.stage_work_id, inspection_identity,
                        scope, self.config.coordinator_shared_roots,
                    )
                    if validation.reason is None:
                        self._input_validations.discard(record.stage_work_id)
                    return validation, validation.reason

                _, validation_reason = self._ready_preparations.poll_observation(
                    (record.run_uri, record.stage_name),
                    hash_mapping({
                        "identity": inspection_identity, "scope": scope,
                        "roots": self.config.coordinator_shared_roots,
                    }),
                    poll_inspection, phase="input-inspection",
                )
                if validation_reason is not None:
                    self._scheduling_waits.record(record.run_uri, record.stage_name, "request_preparation")
                    return LocalDaemonExecutionOutcome(
                        LocalDaemonAdmissionState.WAITING, validation_reason,
                    )
            inspected, preparation_reason = self._prepared_input_descriptors(record, worker_request)
            if inspected is None:
                self._scheduling_waits.record(record.run_uri, record.stage_name, "request_preparation")
                return LocalDaemonExecutionOutcome(LocalDaemonAdmissionState.WAITING, preparation_reason)
            remote_inputs = []
            input_paths = {}
            from loom.pipeline.stores.shared_artifacts import binding
            for descriptor, source in self._assignment_input_descriptors(assignment.assignment_id, inspected):
                shared_input = binding(descriptor.metadata) is not None
                if shared_input and submitted is None:
                    raise QueueServiceError("SLURM shared inputs require submitted container storage policy")
                remote_inputs.append(descriptor)
                if not shared_input:
                    input_paths[descriptor.transfer_id] = source
            delivery = SlurmStageDelivery.from_worker_request(
                assignment=assignment,
                worker_request=worker_request,
                project_fingerprint=profile.project_fingerprint,
                environment_fingerprint=profile.environment_fingerprint,
                executor_fingerprint=profile.executor_fingerprint,
                inputs=tuple(remote_inputs),
                declared_outputs=tuple(sorted(stage.outputs)),
            )
            from ._shared_recovery import bind_provider_delivery

            with self._daemon_owner()._connection() as conn:
                delivery = bind_provider_delivery(
                    delivery, conn, assignment.run_uri, self.config.coordinator_shared_roots,
                    agent_id=assignment.agent_id, slurm_assignments=self.slurm_assignments,
                    embedded=self._embedded_recovery,
                    verify_trees=False,
                    cancelled_attempts=_cancelled_stage_attempts(snapshot, record.stage_name),
                )
            verified, preparation_reason = self._prepared_recovery_predecessors(record, delivery)
            if verified is None:
                self._scheduling_waits.record(record.run_uri, record.stage_name, "request_preparation")
                return LocalDaemonExecutionOutcome(LocalDaemonAdmissionState.WAITING, preparation_reason)
            self._scheduling_waits.record(record.run_uri, record.stage_name, "reservation")
            self.slurm_assignments.reserve(
                assignment,
                request_json=request.to_dict(),
                delivery=delivery,
                input_paths=input_paths,
                issuer_epoch=self.coordinator_epoch,
                max_parallel_stages=intent.max_parallel_stages,
                max_profile_outstanding=profile.max_outstanding,
                _reservation_transaction=lambda: self._reservation_transaction(
                    record, epochs, slurm_operation_id=assignment.operation_id,
                ),
                decision_revision=snapshot.revision,
                requested_gpu_count=_slurm_requested_gpu_count(record.placement.resource_request),
                max_reserved_gpus=(
                    None if self.config.slurm_admission is None
                    else self.config.slurm_admission.max_reserved_gpus
                ),
            )
            self._record_reservation(record, assignment_id, None)
            self._input_validations.discard(record.stage_work_id)
            if not self._bind_slurm_reservation(authority, assignment, snapshot.revision):
                self._refresh_rejected_decision(admission)
                return LocalDaemonExecutionOutcome(LocalDaemonAdmissionState.WAITING, "scheduling_decision_changed")
            self._sync_slurm_agent_references()
            self._ready_preparations.discard((record.run_uri, record.stage_name))
            self._drive_local_slurm(self.slurm_assignments.read(assignment_id))
            submission = self.slurm_submissions.find(operation_id)
        except _ReservationBusy:
            return LocalDaemonExecutionOutcome(LocalDaemonAdmissionState.WAITING, "reservation_store_busy")
        except SlurmAdmissionDeferred as exc:
            if exc.code == "slurm_gpu_capacity_reserved":
                self._scheduling_waits.prequeue(record, "slurm_gpu_capacity")
            self._scheduling_waits.record(record.run_uri, record.stage_name, "reservation")
            return LocalDaemonExecutionOutcome(LocalDaemonAdmissionState.WAITING, exc.code)
        except SlurmResourceMappingError:
            self._scheduling_waits.prequeue(record, "no_eligible_offer")
            self._scheduling_waits.record(record.run_uri, record.stage_name, "host_eligibility")
            return LocalDaemonExecutionOutcome(
                LocalDaemonAdmissionState.WAITING,
                "slurm_route_unmappable",
            )
        except SlurmPlanningError as exc:
            self._scheduling_waits.prequeue(record, "capacity_unknown")
            self._scheduling_waits.record(record.run_uri, record.stage_name, "host_eligibility")
            diagnostic = str(exc)
            return LocalDaemonExecutionOutcome(
                LocalDaemonAdmissionState.WAITING,
                (
                    diagnostic
                    if diagnostic
                    in {
                        "slurm_profile_unavailable",
                        "slurm_profile_operation_discovery_unavailable",
                        "slurm_profile_changed",
                    }
                    else "slurm_route_unavailable_or_unmappable"
                ),
            )
        except (
            QueueConflictError,
            QueueServiceError,
            OSError,
            ValueError,
        ):
            return LocalDaemonExecutionOutcome(
                LocalDaemonAdmissionState.WAITING,
                "slurm_route_unavailable_or_unmappable",
            )
        return LocalDaemonExecutionOutcome(
            (
                LocalDaemonAdmissionState.WAITING
                if submission is not None
                and submission.state
                in {ReadyStageState.REJECTED, ReadyStageState.CONFLICT}
                else LocalDaemonAdmissionState.ACTIVE
            ),
            {
                ReadyStageState.REJECTED: "slurm_submission_rejected",
                ReadyStageState.CONFLICT: "slurm_submission_conflict",
                ReadyStageState.UNKNOWN: "slurm_submission_unknown",
            }.get(
                ReadyStageState.INTENT if submission is None else submission.state,
                "SLURM assignment awaits its submit agent",
            ),
        )

    def _select_slurm_agent(self, profile: SlurmReadyStageProfile, *, require_continuation: bool = False) -> tuple[str, str]:
        if (
            self.agent_id is not None
            and self._slurm_agent is not None
            and (profile.profile_id, profile.configuration_fingerprint)
            in self._slurm_agent.offered_profiles()
        ):
            return self.agent_id, self.agent_id
        from .agent_sessions import AgentOffer

        policy = (
            self.config.agent_policy
            if self.daemon is None
            else self.daemon._agent_policy
        )
        with self.config.connect_database(self.config.control_database) as conn:
            rows = conn.execute(
                "SELECT s.agent_id, s.agent_root_id, o.offer_json, s.capabilities_json FROM agent_sessions s JOIN agent_offers o ON o.session_id=s.session_id "
                "WHERE s.state='ACTIVE' AND s.policy_revision=? AND o.current=1 AND o.coordinator_epoch=? AND o.expires_at>=? ORDER BY s.agent_id",
                (policy.revision, self.coordinator_epoch, utc_timestamp()),
            ).fetchall()
        for agent_id, root_id, raw, capabilities in rows:
            if require_continuation and STAGING_CONTINUATION_CAPABILITY not in json.loads(capabilities):
                continue
            offer = AgentOffer.from_value(json.loads(raw))
            if (
                profile.profile_id,
                profile.configuration_fingerprint,
            ) in offer.external_slurm_profiles:
                rule = next(
                    (item for item in policy.agents if item.agent_id == agent_id), None
                )
                if (
                    rule is not None
                    and (profile.profile_id, profile.configuration_fingerprint)
                    in rule.external_slurm_profiles
                ):
                    return str(agent_id), str(root_id)
        raise SlurmPlanningError("slurm_profile_unavailable")

    def _slurm_profile(
        self, profile_id: str, configuration_fingerprint: str | None = None
    ) -> SlurmReadyStageProfile:
        profile = (
            self._scheduling.active_slurm_profiles.get(profile_id)
            if configuration_fingerprint is None
            else self._scheduling.retained_slurm_profiles.get(
                (profile_id, configuration_fingerprint)
            )
            or next(
                (
                    item
                    for item in self._scheduling.active_slurm_profiles.values()
                    if item.profile_id == profile_id
                    and item.configuration_fingerprint == configuration_fingerprint
                ),
                None,
            )
        )
        if profile is None:
            raise QueueConflictError("SLURM profile is not configured")
        return profile

    @contextmanager
    def scheduling_reload_guard(self) -> Iterator[None]:
        """Serialize replacement planning and swap with scheduling/start admission."""

        self._launch_lock.acquire()
        try:
            yield
        finally:
            self._launch_lock.release()

    def session_replacement_assignment_facts(
        self, session_id: str
    ) -> tuple[Mapping[str, PlainData], ...]:
        """Enumerate the complete coordinator assignment set for a session."""

        try:
            return self.coordinator.session_assignment_facts(session_id=session_id)
        except ManagedLocalError as exc:
            raise QueueConflictError(
                "old session coordinator inventory is unavailable"
            ) from exc

    def session_replacement_withheld_atoms(
        self,
        *,
        agent_id: str,
        atoms: Sequence[CapacityAtom],
        claim_ids: Sequence[str],
    ) -> tuple[CapacityAtom, ...]:
        """Project a fresh offer after exact old claims are withheld."""

        try:
            return self.coordinator.withhold_claims(
                agent_id=agent_id, atoms=atoms, claim_ids=claim_ids
            )
        except ManagedLocalError as exc:
            raise QueueConflictError(
                "replacement claim withholding is unavailable"
            ) from exc

    def validate_session_replacement_recovery(
        self, request: RecoverUnknownAssignment
    ) -> Mapping[str, PlainData]:
        """Recheck the exact Phase 9E containment and authority-close winner."""

        if not isinstance(request.target, ManagedRecoveryTarget):
            raise QueueConflictError(
                "session replacement requires managed recovery evidence"
            )
        binding = self._recovery_binding(request)
        _record, run_uri, stage_name, attempt, attempt_id = binding
        snapshot = self._authority_store(run_uri).open_run(run_uri)
        matches = [
            item
            for stage in snapshot.stages
            if stage.stage_name == stage_name
            for item in stage.attempts
            if item.attempt == attempt and item.attempt_id == attempt_id
        ]
        if len(matches) != 1:
            raise QueueConflictError(
                "replacement authority assignment identity conflicts"
            )
        current = matches[0]
        expected_status = (
            StageStatus.FAILED
            if request.requested_outcome == "failed"
            else StageStatus.CANCELLED
        )
        detail = {} if current.reason is None else current.reason.detail
        if (
            current.status is not expected_status
            or current.reason is None
            or current.reason.code != "operator.recovery_close"
            or detail.get("recovery_id") != request.recovery_id
            or detail.get("assignment_id") != request.assignment_id
        ):
            raise QueueConflictError(
                "replacement recovery did not win the authority close"
            )
        return freeze_plain_data(
            {
                "recovery_id": request.recovery_id,
                "assignment_id": request.assignment_id,
                "attempt_id": attempt_id,
                "authority_revision": current.revision.sequence,
                "status": current.status.value,
            },
            path="session replacement authority fact",
        )

    def prepare_scheduling_reload(
        self,
        replacement: LocalDaemonConfig,
        scheduling_epoch: str,
    ) -> _CoordinatorReloadPlan:
        """Build the complete replacement epoch before any durable mutation."""

        if replacement.slurm_schema_version != self.slurm_assignments.schema_version:
            raise QueueConflictError("changing SLURM execution schema requires a stopped-owner migration")
        admission = replacement.slurm_admission
        if (
            admission is not None
            and admission.max_reserved_gpus is not None
            and self.slurm_assignments.reserved_gpu_count() > admission.max_reserved_gpus
        ):
            raise QueueConflictError("SLURM GPU budget is below retained reservations")
        if (
            replacement.agent_root is not None
            and replacement.slurm_profiles
            and self._slurm_agent is None
        ):
            raise QueueConflictError(
                "installing SLURM submission requires fresh agent-root initialization"
            )
        replacement_planners = {
            item.resource_kind: item
            for item in replacement.scheduling_components.planners
        }
        replacement_providers = (
            _validate_agent_provider_composition(
                tuple(replacement.agent_resource_providers or ()),
                replacement_planners,
            )
            if replacement.agent_root is not None
            else {}
        )
        replacement_local_capacity = replacement.agent_resource_capacity
        replacement_capacity = _coordinator_capacity(replacement)
        local_provider_changed = (
            replacement.gpu_occupancy_policy != self.config.gpu_occupancy_policy
            or replacement_local_capacity != self.local_capacity
            or _provider_composition_fingerprint(replacement_providers)
            != _provider_composition_fingerprint(self.providers)
        )
        provider_changed = (
            local_provider_changed or replacement_capacity != self.capacity
        )
        # Enrollment adds distinct agent namespaces. Keeping every existing atom
        # unchanged preserves all retained reservations without requiring idle
        # workers. Local provider changes still require quiescence.
        additive_capacity = not local_provider_changed and all(
            atom in replacement_capacity for atom in self.capacity
        )
        # A fully retired remote namespace can disappear while unrelated
        # reservations remain. Native policy validation has proved retirement;
        # this owner separately checks its own exact capacity-holding rows.
        removed_agents = {
            rule.agent_id
            for rule in self.config.agent_policy.agents
            if not any(
                other.agent_id == rule.agent_id
                for other in replacement.agent_policy.agents
            )
        }
        removed_keys = {
            key
            for rule in self.config.agent_policy.agents
            if rule.agent_id in removed_agents
            for key in (
                ("cpu", f"{rule.agent_id}:cpu"),
                ("memory", f"{rule.agent_id}:memory"),
                *(
                    ("gpu", f"{rule.agent_id}:{device.device_id}")
                    for device in rule.gpu_devices
                ),
            )
        }
        retired_capacity = (
            not local_provider_changed
            and bool(removed_agents)
            and all(
                atom in replacement_capacity or atom.key in removed_keys
                for atom in self.capacity
            )
        )
        if retired_capacity:
            with self.config.connect_database(self.config.execution_database) as conn:
                retired_capacity = not any(
                    conn.execute(
                        "SELECT 1 FROM coordinator_assignments WHERE agent_id=? AND state!='released' LIMIT 1",
                        (agent,),
                    ).fetchone()
                    for agent in removed_agents
                )
        if provider_changed and not (additive_capacity or retired_capacity):
            try:
                retained_claims = (
                    ()
                    if self.journal is None
                    else self.journal.retained_claim_commands()
                )
                with self.config.connect_database(self.config.execution_database) as conn:
                    retained_assignment = conn.execute(
                        "SELECT 1 FROM coordinator_assignments "
                        "WHERE state != 'released' LIMIT 1"
                    ).fetchone()
            except (ManagedLocalError, sqlite3.DatabaseError) as exc:
                raise QueueConflictError(
                    "scheduling reload cannot prove provider quiescence"
                ) from exc
            if retained_claims or retained_assignment is not None:
                raise QueueConflictError(
                    "scheduling reload cannot replace capacity with retained work"
                )
        if not local_provider_changed:
            # Equivalent configuration may construct fresh provider objects;
            # retain the current instances that own live in-memory claims.
            replacement_providers = self.providers
            replacement_local_capacity = self.local_capacity
        if provider_changed:
            replacement_coordinator = SQLiteCoordinatorAssignments(
                replacement.execution_database,
                replacement_capacity,
                _allow_initialize=False,
             sqlite_policy=replacement.sqlite_policy)
            try:
                replacement_coordinator._open_existing()
            except ManagedLocalError as exc:
                raise QueueConflictError(
                    "replacement coordinator capacity is unavailable"
                ) from exc
        else:
            replacement_capacity = self.capacity
            replacement_coordinator = self.coordinator
        runtime_placements = self._referenced_runtime_placements()
        retained: dict[tuple[str, str], SlurmReadyStageProfile] = {}
        for placement in runtime_placements:
            if placement.route.kind is not ExecutionRouteKind.SLURM:
                continue
            profile = self._slurm_profile(
                cast(str, placement.route.profile_id),
                cast(str, placement.route.profile_configuration_fingerprint),
            )
            retained[(profile.profile_id, profile.configuration_fingerprint)] = profile
        for record in self.slurm_assignments.list_unreleased():
            profile = self._slurm_profile(
                record.assignment.profile_id,
                record.assignment.profile_configuration_fingerprint,
            )
            retained[(profile.profile_id, profile.configuration_fingerprint)] = profile
        for submission in self.slurm_submissions.list_nonterminal():
            assignment = self.slurm_assignments.find_operation(
                submission.request.operation_id
            )
            # Acceptance records survive scheduler completion and release. The
            # assignment owner decides when their execution profile can retire.
            if assignment is not None and assignment.state == "released":
                continue
            profile = self._slurm_profile(
                submission.request.profile_id,
                submission.request.profile_descriptor.configuration_fingerprint,
            )
            retained[(profile.profile_id, profile.configuration_fingerprint)] = profile
        active = {item.profile_id: item for item in replacement.slurm_profiles}
        if len(active) != len(replacement.slurm_profiles):
            raise QueueConflictError("replacement SLURM profile IDs conflict")
        active_credentials = {
            item.credential_reference: item for item in active.values()
        }
        active_by_key = {
            (item.profile_id, item.configuration_fingerprint): item
            for item in active.values()
        }
        for retained_profile in retained.values():
            same_identity = active_by_key.get(
                (
                    retained_profile.profile_id,
                    retained_profile.configuration_fingerprint,
                )
            )
            if same_identity is not None and same_identity is not retained_profile:
                raise QueueConflictError(
                    "scheduling reload would reinterpret a retained SLURM profile"
                )
            replacement_profile = active_credentials.get(
                retained_profile.credential_reference
            )
            if (
                replacement_profile is not None
                and replacement_profile.bootstrap_principal_id
                != retained_profile.bootstrap_principal_id
            ):
                raise QueueConflictError(
                    "scheduling reload cannot reinterpret a retained credential"
                )
        authority_for_run = replacement.coordinator_authority_factory
        if authority_for_run is None:
            raise QueueConflictError("replacement coordinator authority is unavailable")
        return _CoordinatorReloadPlan(
            scheduling=_build_scheduling_epoch(
                epoch_id=scheduling_epoch,
                composition=replacement.scheduling_components,
                active_slurm_profiles=active,
                retained_slurm_profiles=retained,
                current=self._scheduling,
                referenced_descriptors=self._referenced_component_descriptors(
                    runtime_placements
                ),
            ),
            providers=MappingProxyType(dict(replacement_providers)),
            local_capacity=tuple(replacement_local_capacity),
            capacity=tuple(replacement_capacity),
            coordinator=replacement_coordinator,
            authority_for_run=authority_for_run,
        )

    def apply_scheduling_reload(
        self,
        replacement: LocalDaemonConfig,
        plan: _CoordinatorReloadPlan,
    ) -> None:
        """Install one already-validated scheduling plan without fallible work."""

        self._scheduling = plan.scheduling
        if self._slurm_agent is not None:
            self._slurm_agent.profiles = dict(
                plan.scheduling.available_slurm_profiles()
            )
        self.providers = dict(plan.providers)
        self.local_capacity = plan.local_capacity
        self.capacity = plan.capacity
        self.coordinator = plan.coordinator
        self._authority_for_run = plan.authority_for_run
        self.config = replacement
        self.local_profile_ready = True

    def _referenced_component_descriptors(
        self,
        runtime_placements: Sequence[ResolvedStagePlacement] = (),
    ) -> tuple[SchedulingComponentDescriptor, ...]:
        references: dict[
            tuple[str, int, str, str, str], SchedulingComponentDescriptor
        ] = {
            item.key: item
            for item in self.coordinator.retained_scheduling_descriptors()
        }
        # Accepted preparation may not have published its child/runtime record
        # yet. Its frozen publisher composition still pins these native owners.
        with self._daemon_owner()._connection() as conn:
            preparations = tuple(
                conn.execute(
                    "SELECT selected_json FROM preparation_operations WHERE state IN ('pending', 'applying')"
                )
            )
        for row in preparations:
            selected = json.loads(str(row["selected_json"]))
            scheduling = selected["scheduling"]
            for data in (
                *scheduling["planners"],
                *scheduling["hard_evaluators"],
                *scheduling["preference_scorers"],
                scheduling["policy"],
            ):
                descriptor = SchedulingComponentDescriptor.from_dict(data)
                references[descriptor.key] = descriptor
        for placement in runtime_placements:
            for descriptor in placement.planner_descriptors.values():
                references[descriptor.key] = descriptor
            for spec in placement.hard_constraints:
                if spec.descriptor is None:
                    raise QueueConflictError(
                        "referenced hard evaluator descriptor is unavailable"
                    )
                references[spec.descriptor.key] = spec.descriptor
            for spec in placement.preferences:
                if spec.descriptor is None:
                    raise QueueConflictError(
                        "referenced preference scorer descriptor is unavailable"
                    )
                references[spec.descriptor.key] = spec.descriptor
        snapshots: dict[str, AuthoritativeRunSnapshot] = {}
        terminal_runs = {
            RunStatus.SUCCEEDED,
            RunStatus.FAILED,
            RunStatus.CANCELLED,
            RunStatus.INTERRUPTED,
        }
        active_attempts = {
            StageStatus.PENDING,
            StageStatus.SUBMITTED,
            StageStatus.RUNNING,
        }
        for record in self.stage_work_store.list_stage_work():
            snapshot = snapshots.get(record.run_uri)
            if snapshot is None:
                try:
                    snapshot = self._authority_store(record.run_uri).open_run(
                        record.run_uri
                    )
                except Exception as exc:
                    raise QueueConflictError(
                        "referenced stage-work authority is unavailable"
                    ) from exc
                snapshots[record.run_uri] = snapshot
            if snapshot.status in terminal_runs:
                continue
            attempt = next(
                (
                    attempt
                    for stage in snapshot.stages
                    for attempt in stage.attempts
                    if attempt.attempt_id == record.attempt_id
                ),
                None,
            )
            if attempt is None:
                raise QueueConflictError(
                    "referenced stage work has no exact authority attempt"
                )
            if attempt.status not in active_attempts:
                continue
            for descriptor in record.placement.planner_descriptors.values():
                references[descriptor.key] = descriptor
            for spec in record.placement.hard_constraints:
                if spec.descriptor is None:
                    raise QueueConflictError(
                        "referenced hard evaluator descriptor is unavailable"
                    )
                references[spec.descriptor.key] = spec.descriptor
            for spec in record.placement.preferences:
                if spec.descriptor is None:
                    raise QueueConflictError(
                        "referenced preference scorer descriptor is unavailable"
                    )
                references[spec.descriptor.key] = spec.descriptor
        return tuple(sorted(references.values(), key=lambda item: item.key))

    def _referenced_runtime_placements(
        self,
    ) -> tuple[ResolvedStagePlacement, ...]:
        """Read exact placements pinned by accepted nonterminal admissions."""

        terminal = (
            LocalDaemonAdmissionState.SUCCEEDED.value,
            LocalDaemonAdmissionState.FAILED.value,
            LocalDaemonAdmissionState.CANCELLED.value,
            LocalDaemonAdmissionState.BLOCKED.value,
        )
        try:
            with self.config.connect_database(self.config.control_database) as conn:
                rows = tuple(
                    conn.execute(
                        "SELECT run_uri, intent_digest FROM managed_admissions "
                        "WHERE state NOT IN (?, ?, ?, ?) OR admission_id IN ("
                        "SELECT json_extract(value, '$.admission_id') FROM daemon_metadata "
                        "WHERE key LIKE 'admission-retry:%' AND json_extract(value, '$.state') = 'pending') "
                        "ORDER BY admission_id",
                        terminal,
                    )
                )
            placements: list[ResolvedStagePlacement] = []
            for run_uri, intent_digest in rows:
                record = load_managed_local_runtime_record(self.run_store, str(run_uri))
                if record.get("digest") != str(intent_digest):
                    raise QueueConflictError(
                        "accepted managed runtime intent changed after admission"
                    )
                raw_placements = record.get("placements")
                if not isinstance(raw_placements, Mapping):
                    raise QueueConflictError(
                        "accepted managed runtime placements are unavailable"
                    )
                placements.extend(
                    ResolvedStagePlacement.from_dict(value)
                    for _, value in sorted(raw_placements.items())
                )
            return tuple(placements)
        except QueueConflictError:
            raise
        except Exception as exc:
            raise QueueConflictError(
                "accepted managed runtime references are unavailable"
            ) from exc

    def _apply_controller_action(
        self,
        authority: _ScopedCoordinatorAuthority,
        run_uri: str,
        stage_plan: StagePlan,
        readiness: AttemptReadiness,
        *,
        admission: LocalDaemonAdmission,
        snapshot: AuthoritativeRunSnapshot,
    ) -> BackendRevision | None:
        current = next(
            (
                stage
                for stage in snapshot.stages
                if stage.stage_name == stage_plan.stage_name
            ),
            None,
        )
        if readiness.action is PlanAction.REUSE:
            if current is None or current.status not in {
                StageStatus.SUCCEEDED,
                StageStatus.SKIPPED,
            }:
                raise QueueConflictError(
                    "reused stage is not terminal in authority truth"
                )
            authority.defer_event(
                self._event_observers,
                run_uri,
                event_type="stage.reused",
                stage_name=stage_plan.stage_name,
                revision=replace(snapshot.revision, created_at=admission.accepted_at),
                identity=admission.authority_operation_id,
                payload={
                    "source_commit_id": None
                    if current.latest_commit is None
                    else current.latest_commit.commit_id
                },
            )
            return
        if readiness.action is not PlanAction.SKIP:
            raise QueueConflictError(
                f"unsupported managed-local controller action: {readiness.action.value}"
            )
        if current is not None and current.status is StageStatus.SKIPPED:
            return
        if current is not None and current.status is not StageStatus.PENDING:
            raise QueueConflictError(
                "skipped stage conflicts with authority lifecycle truth"
            )
        transition = authority.transition_stage(
            run_uri,
            stage_plan.stage_name,
            from_status=None if current is None else current.status,
            to_status=StageStatus.SKIPPED,
            expected_revision=snapshot.revision,
            reason=LifecycleReason(
                code="plan.not_selected",
                detail={
                    "readiness_generation": readiness.readiness_generation,
                },
            ),
        )
        return transition.revision

    def _failure_policy_allows_new_work(
        self, intent: ManagedLocalIntent, snapshot: AuthoritativeRunSnapshot,
        *, exempt_graph_cancellation: bool = False,
    ) -> bool:
        if snapshot.status in {
            RunStatus.FAILED,
            RunStatus.INTERRUPTED,
            RunStatus.CANCELLED,
            RunStatus.SUCCEEDED,
        }:
            return False
        if not exempt_graph_cancellation and any(stage.status is StageStatus.CANCELLED for stage in snapshot.stages):
            return False
        return intent.continue_independent or not any(
            stage.status is StageStatus.FAILED
            and not _current_attempt_retry_is_authorized(stage)
            and not self._recovery_failure_is_settling(stage)
            for stage in snapshot.stages
        )

    def _terminal_steps(
        self,
        admission: LocalDaemonAdmission,
        plan: ExecutionPlan,
        snapshot: AuthoritativeRunSnapshot,
        authority: _ScopedCoordinatorAuthority,
        *,
        continue_independent: bool = False,
    ) -> TerminalSteps:
        if snapshot.status is RunStatus.SUCCEEDED:
            return LocalDaemonExecutionOutcome(LocalDaemonAdmissionState.SUCCEEDED)
        if snapshot.status in {RunStatus.FAILED, RunStatus.INTERRUPTED}:
            return LocalDaemonExecutionOutcome(
                LocalDaemonAdmissionState.FAILED,
                f"authority run is {snapshot.status.value}",
            )
        if snapshot.status is RunStatus.CANCELLED:
            return LocalDaemonExecutionOutcome(LocalDaemonAdmissionState.CANCELLED)
        stage_facts = {stage.stage_name: stage for stage in snapshot.stages}
        facts = {name: stage.status for name, stage in stage_facts.items()}
        run_stages = {
            stage.stage_name
            for stage in plan.stage_plans
            if stage.action is PlanAction.RUN
        }
        if any(facts.get(name) is StageStatus.CANCELLED for name in run_stages):
            requested = self._daemon_owner()._cancel(
                admission.queue_item_id,
                principal_id=f"coordinator:{self.coordinator_id}",
            )
            return (yield from self._cancel_steps(requested, authority, plan.stage_order))
        terminal_failures = tuple(
            stage_facts[name]
            for name in run_stages
            if name in stage_facts
            and stage_facts[name].status is StageStatus.FAILED
            and not _current_attempt_retry_is_authorized(stage_facts[name])
            and not self._recovery_failure_is_settling(stage_facts[name])
        )
        if terminal_failures and continue_independent:
            # Failed dependencies cannot become ready without explicit retry.
            # Keep the run live until every unrelated branch has settled.
            blocked = {stage.stage_name for stage in terminal_failures}
            for stage_plan in plan.ordered_stage_plans:
                if any(name in blocked for name in stage_plan.upstream_stages):
                    blocked.add(stage_plan.stage_name)
            if any(
                stage.status in {StageStatus.SUBMITTED, StageStatus.RUNNING}
                for stage in snapshot.stages
            ) or any(
                stage_plan.stage_name not in blocked
                and facts.get(stage_plan.stage_name)
                not in {StageStatus.SUCCEEDED, StageStatus.SKIPPED}
                for stage_plan in plan.ordered_stage_plans
            ):
                return None
        if terminal_failures:
            if any(
                state not in {"terminal", "logical_released"}
                and (
                    not self._recovery_retains_assignment(assignment_id)
                    or self._daemon_owner()._recovery_is_settling(assignment_id)
                )
                for assignment_id, state in self.coordinator.list_run_live_states(
                    admission.run_uri
                )
            ):
                return LocalDaemonExecutionOutcome(
                    LocalDaemonAdmissionState.ACTIVE,
                    "existing assignments are settling after stage failure",
                )
            authority.transition_run(
                plan.run_uri,
                from_status=snapshot.status,
                to_status=RunStatus.FAILED,
                expected_revision=snapshot.revision,
            )
            return LocalDaemonExecutionOutcome(
                LocalDaemonAdmissionState.FAILED,
                "authority reports a failed stage",
            )
        expected = {
            stage.stage_name: (
                {StageStatus.SKIPPED}
                if stage.action is PlanAction.SKIP
                else {StageStatus.SUCCEEDED, StageStatus.SKIPPED}
                if stage.action is PlanAction.REUSE
                else {StageStatus.SUCCEEDED}
            )
            for stage in plan.stage_plans
        }
        if expected and all(
            facts.get(name) in statuses for name, statuses in expected.items()
        ):
            authority.transition_run(
                plan.run_uri,
                from_status=snapshot.status,
                to_status=RunStatus.SUCCEEDED,
                expected_revision=snapshot.revision,
            )
            return LocalDaemonExecutionOutcome(LocalDaemonAdmissionState.SUCCEEDED)
        return None

    def repair_cancelled_admission(self, identity: str, epochs: tuple[str | None, str | None]) -> bool:
        """Reconcile legacy stage cancellation that never finalized its run."""

        daemon = self._daemon_owner()
        admission = daemon._admission(identity)
        if (
            admission.state is not LocalDaemonAdmissionState.CANCELLED
            or admission.cancellation_operation_id is not None
        ):
            return True
        intent, authority = self.prepare_admission_context(admission, epochs)
        snapshot = authority.open_run(admission.run_uri)
        with daemon._state_guard():
            if epochs != (daemon._epoch, daemon._scheduling_epoch) or daemon._stop.is_set():
                raise CancelledError("legacy admission repair superseded")
        if snapshot.status in {
            RunStatus.SUCCEEDED,
            RunStatus.FAILED,
            RunStatus.INTERRUPTED,
            RunStatus.CANCELLED,
        }:
            return True
        run_stages = {
            stage.stage_name
            for stage in intent.plan.stage_plans
            if stage.action is PlanAction.RUN
        }
        if any(
            stage.stage_name in run_stages and stage.status is StageStatus.CANCELLED
            for stage in snapshot.stages
        ):
            from ._coordinator_transactions import short_write
            from .local_daemon import _request_admission_cancellation

            def repair(conn: sqlite3.Connection) -> None:
                if epochs != (daemon._epoch, daemon._scheduling_epoch) or daemon._stop.is_set():
                    raise CancelledError("legacy admission repair superseded")
                _request_admission_cancellation(
                    conn, admission.queue_item_id, principal_id=f"coordinator:{self.coordinator_id}",
                    repair_revision=admission.revision,
                )

            short_write(daemon, repair)
            daemon._wake.set()
        return True

    def _recovery_failure_is_settling(self, stage: object) -> bool:
        reason = getattr(stage, "reason", None)
        code = getattr(reason, "code", None)
        if code not in {"worker.slurm_bootstrap_failed", "operator.recovery_close"}:
            return False
        detail = getattr(reason, "detail", {})
        assignment_id = detail.get("assignment_id") if isinstance(detail, Mapping) else None
        if code == "worker.slurm_bootstrap_failed":
            return isinstance(assignment_id, str) and self.slurm_assignments.read(assignment_id).state != "released"
        daemon = self.daemon
        return (
            isinstance(assignment_id, str)
            and daemon is not None
            and daemon._recovery_is_settling(assignment_id)
        )

    def _cancel(
        self,
        admission: LocalDaemonAdmission,
        authority: _ScopedCoordinatorAuthority,
        stage_names: Sequence[str],
    ) -> LocalDaemonExecutionOutcome:
        return _run_progress._drive_run_steps(
            self._cancel_steps(admission, authority, stage_names), authority, admission.run_uri,
        )

    def _cancel_steps(
        self,
        admission: LocalDaemonAdmission,
        authority: _ScopedCoordinatorAuthority,
        stage_names: Sequence[str],
    ) -> RunSteps:
        operation_id = (
            admission.cancellation_operation_id
            or self.cancellation_operation(admission.admission_id)
        )
        if operation_id is None:
            return LocalDaemonExecutionOutcome(
                LocalDaemonAdmissionState.CANCELLATION_REQUESTED
            )
        # A terminal authority fact wins a late client request.  Installing a
        # cancellation epoch against it is neither needed nor generally a
        # valid authority mutation.
        before = yield
        terminal = {
            RunStatus.SUCCEEDED: LocalDaemonAdmissionState.SUCCEEDED,
            RunStatus.FAILED: LocalDaemonAdmissionState.FAILED,
            RunStatus.INTERRUPTED: LocalDaemonAdmissionState.FAILED,
            RunStatus.CANCELLED: LocalDaemonAdmissionState.CANCELLED,
        }
        if before.status in terminal:
            return LocalDaemonExecutionOutcome(
                terminal[before.status], "authority_terminal_before_cancellation"
            )
        if self._action_resolution is not None:
            self._action_resolution.detach_graph(admission.run_uri, operation_id)
            yield from self._action_resolution.producer_steps(admission.run_uri, authority)
        cancellation_request = CancellationEpochRequest(
            operation_id=operation_id,
            coordinator_id=self.coordinator_id,
            run_uri=admission.run_uri,
            stage_names=tuple(stage_names),
        )
        authority.install_cancellation_epoch(admission.run_uri, cancellation_request)
        # An effective epoch prevents a later bootstrap grant/start, but it is
        # not containment for a job which has already reached the external
        # scheduler.  Fan out only to the exact retained handles and retain
        # every other submission (including SUBMITTING-without-a-handle) for
        # reconciliation.  In particular, do not let a successful scancel
        # response turn the run terminal: it is merely a requested fact.
        # Publish durable outbound stops first. Each physical owner can then
        # advance its own retained operation while the other owners settle.
        remote_pending = self._fan_out_remote_cancellation(admission.run_uri, operation_id)
        local_pending = self._fan_out_local_cancellation(admission.run_uri, authority)
        for record in self.slurm_assignments.list_run_unreleased(admission.run_uri):
            if (record.state == "reserved" and not self._recovery_retains_assignment(record.assignment.assignment_id)
                    and self._attempt_cancel_requested(admission.run_uri, record.assignment.attempt_id)):
                # The epoch fences a new bind. Exact unbind covers a lost accepted bind reply.
                authority.unbind_prepared_attempt(
                    admission.run_uri, assignment_id=record.assignment.assignment_id,
                    attempt_id=record.assignment.attempt_id,
                )
                self._release_unbound_slurm(record.assignment.assignment_id)
        slurm_pending = self._fan_out_slurm_cancellation(admission.run_uri)
        settling = remote_pending or local_pending or slurm_pending
        snapshot = yield
        if snapshot.status is RunStatus.CANCELLED:
            return LocalDaemonExecutionOutcome(LocalDaemonAdmissionState.CANCELLED)
        terminal = {
            RunStatus.SUCCEEDED: LocalDaemonAdmissionState.SUCCEEDED,
            RunStatus.FAILED: LocalDaemonAdmissionState.FAILED,
            RunStatus.INTERRUPTED: LocalDaemonAdmissionState.FAILED,
        }
        if snapshot.status in terminal:
            return LocalDaemonExecutionOutcome(
                terminal[snapshot.status],
                "authority_terminal_before_cancellation",
            )
        if settling:
            return LocalDaemonExecutionOutcome(
                LocalDaemonAdmissionState.CANCELLING,
                "cancellation epoch is installed; one or more owners are settling",
            )
        try:
            final_status = authority.finalize_cancellation(
                admission.run_uri, cancellation_request
            )
        except Exception:
            return LocalDaemonExecutionOutcome(
                LocalDaemonAdmissionState.CANCELLING,
                "cancellation epoch is installed; active or unknown work remains",
            )
        final = {
            RunStatus.SUCCEEDED: LocalDaemonAdmissionState.SUCCEEDED,
            RunStatus.FAILED: LocalDaemonAdmissionState.FAILED,
            RunStatus.INTERRUPTED: LocalDaemonAdmissionState.FAILED,
            RunStatus.CANCELLED: LocalDaemonAdmissionState.CANCELLED,
        }.get(final_status)
        if final is None:
            return LocalDaemonExecutionOutcome(
                LocalDaemonAdmissionState.CANCELLING,
                "cancellation finalization did not reach a terminal authority state",
            )
        if self._action_resolution is not None:
            yield from self._action_resolution.producer_steps(admission.run_uri, authority)
        return LocalDaemonExecutionOutcome(final)

    def _fan_out_local_cancellation(
        self, run_uri: str, authority: _ScopedCoordinatorAuthority
    ) -> bool:
        """Join coordinator and journal truth before allowing terminal cancellation.

        A reservation is releasable only when the journal has no request at all.
        Once the journal owns a request, it alone proves a pre-grant abort.  Any
        grant, launch, unknown state, or failed containment remains settling.
        """

        settling = False
        for assignment_id, coordinator_state in self.coordinator.list_run_live_states(
            run_uri
        ):
            if self._recovery_retains_assignment(assignment_id):
                settling = (
                    self._daemon_owner()._recovery_is_settling(assignment_id)
                    or settling
                )
                continue
            attempt_id = self._attempt_id(assignment_id)
            if self._action_attempt_needed(run_uri, attempt_id):
                settling = True
                continue
            journal_state = None if self.journal is None else self.journal.find_state(assignment_id)
            if journal_state is None and self.daemon is not None and self._remote_delivery_retained(assignment_id):
                # A remote delivery has a separate agent journal and release owner.
                settling = True
                continue
            if assignment_id in self._local_assignment_futures:
                # REQUEST_DURABLE can already have an in-flight provider prepare.
                # A local observer owns that transition until its call returns.
                settling = True
                continue
            if coordinator_state not in {"reserved", "bound", "accepted"}:
                settling = True
                continue
            if journal_state is None:
                # The same bounded stop workers cover embedded and undelivered
                # outbound reservations. An unavailable authority on one run
                # must leave the scheduler free to dispatch its peers' stops.
                if len(self._pregrant_aborts) < _PREGRANT_WORKERS:
                    future = self._pregrant_abort_workers.submit(
                        self._settle_unjournaled_reservation, authority, run_uri,
                        assignment_id, attempt_id, coordinator_state,
                    )
                    self._pregrant_aborts.add(assignment_id)
                    self._local_assignment_futures[assignment_id] = future
                    if self.daemon is not None:
                        future.add_done_callback(
                            lambda done, daemon=self.daemon: daemon._wake.set() if done.exception() is None else None
                        )
                settling = True
                continue
            if (journal_state in _PREGRANT_CANCELLATION_STATES
                and assignment_id not in self._pending_local_assignment_reconciliation):
                # Ordinary observer failure, cancellation and restart all join
                # the same retained assignment. Only one worker may touch it.
                self._pending_local_assignment_reconciliation[assignment_id] = run_uri
                self._local_assignment_retries[assignment_id] = _RecoveryRetry()
                if self.daemon is not None:
                    self.daemon._wake.set()
            settling = True
        return settling

    def _settle_unjournaled_reservation(
        self, authority: _ScopedCoordinatorAuthority, run_uri: str,
        assignment_id: str, attempt_id: str, coordinator_state: str,
    ) -> None:
        authority.unbind_prepared_attempt(run_uri, assignment_id=assignment_id, attempt_id=attempt_id)
        if coordinator_state == "reserved":
            self.coordinator.cancellation_release_unstarted(assignment_id)
        else:
            self.coordinator.cancellation_release_pregrant(assignment_id)

    def _attempt_id(self, assignment_id: str) -> str:
        """Read the immutable authority attempt identity from the coordinator owner."""

        with self.config.connect_database(self.coordinator.path) as conn:
            row = conn.execute(
                "SELECT identity_json FROM coordinator_assignments WHERE assignment_id = ?",
                (assignment_id,),
            ).fetchone()
        if row is None:
            raise QueueConflictError("local cancellation assignment is unavailable")
        value = json.loads(cast(str, row[0]))
        attempt_id = value.get("attempt_id") if isinstance(value, dict) else None
        if not isinstance(attempt_id, str) or not attempt_id:
            raise QueueConflictError("local cancellation attempt identity is invalid")
        return attempt_id

    def _fan_out_slurm_cancellation(self, run_uri: str) -> bool:
        """Authority cancellation suppresses grants; the exact agent contains jobs."""
        for record in self.slurm_assignments.list_run_unreleased(run_uri):
            if record.state != "reserved" and not self._recovery_retains_assignment(record.assignment.assignment_id):
                self._drive_local_slurm(record)
        return any(
            not self._recovery_retains_assignment(record.assignment.assignment_id)
            for record in self.slurm_assignments.list_run_unreleased(run_uri)
        )

    def _fan_out_remote_cancellation(
        self, run_uri: str, cancellation_operation_id: str
    ) -> bool:
        """Retain exact per-assignment controls until each remote owner settles."""

        from .agent_sessions import AgentAssignmentControl

        settling = False
        changed_sessions: set[str] = set()
        with self.config.connect_database(self.config.control_database) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN IMMEDIATE")
            if (
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' "
                    "AND name = 'remote_assignments'"
                ).fetchone()
                is None
            ):
                conn.commit()
                return False
            rows = tuple(
                conn.execute(
                    "SELECT assignment_id, session_id, state, fence, attempt_id "
                    "FROM remote_assignments WHERE run_uri = ? "
                    "AND state != 'RELEASED' ORDER BY assignment_id",
                    (run_uri,),
                )
            )
            for row in rows:
                assignment_id = str(row["assignment_id"])
                if action_attempt_needed(conn, run_uri, str(row["attempt_id"])):
                    settling = True
                    continue
                if self._recovery_retains_assignment(assignment_id):
                    settling = (
                        self._daemon_owner()._recovery_is_settling(assignment_id)
                        or settling
                    )
                    continue
                settling = True
                operation_id = (
                    "cancel-remote-"
                    + hashlib.sha256(
                        f"{cancellation_operation_id}\0{assignment_id}".encode()
                    ).hexdigest()
                )
                control = AgentAssignmentControl(
                    operation_id=operation_id,
                    session_id=str(row["session_id"]),
                    assignment_id=assignment_id,
                    fence=None if row["fence"] is None else str(row["fence"]),
                    process_execution_id=(
                        f"{assignment_id}:root"
                        if str(row["state"])
                        in {"RUNNING", "RESULT_RETAINED", "TERMINAL"}
                        else None
                    ),
                )
                encoded = json.dumps(
                    control.value(), sort_keys=True, separators=(",", ":")
                )
                prior = conn.execute(
                    "SELECT request_json, state FROM remote_assignment_controls "
                    "WHERE assignment_id = ?",
                    (assignment_id,),
                ).fetchone()
                if prior is None:
                    conn.execute(
                        "INSERT INTO remote_assignment_controls("
                        "operation_id, session_id, assignment_id, request_json, "
                        "state, result_code, acknowledged) "
                        "VALUES (?, ?, ?, ?, 'pending_delivery', NULL, 0)",
                        (
                            operation_id,
                            control.session_id,
                            assignment_id,
                            encoded,
                        ),
                    )
                    changed_sessions.add(control.session_id)
                else:
                    retained = AgentAssignmentControl.from_value(
                        json.loads(str(prior["request_json"]))
                    )
                    if (
                        retained.session_id != control.session_id
                        or retained.assignment_id != control.assignment_id
                        or retained.fence != control.fence
                        or (
                            retained.process_execution_id is not None
                            and control.process_execution_id is not None
                            and retained.process_execution_id
                            != control.process_execution_id
                        )
                    ):
                        raise QueueConflictError(
                            "remote cancellation operation conflicts"
                        )
            conn.commit()
        if self.daemon is not None:
            for session_id in changed_sessions:
                self.daemon._poll_waiters.notify(session_id)
        return settling

    def _candidate(self) -> Candidate:
        """Read a synchronous candidate for explicit local inspection."""
        return self._inspect_local_offer(self.providers, self.local_capacity, self.config).candidate

    def _candidate_for_dispatch(self) -> Candidate | None:
        daemon = self._daemon_owner()
        epochs = (daemon._epoch, daemon._scheduling_epoch, self._local_capacity_generation)
        now = monotonic()
        observation = self._cycle_local_offer
        if self._observed_offer_epochs != epochs or (observation is not None and now - observation.sampled_at >= 30):
            self._cycle_local_offer = observation = None
        pending = self._pending_offer
        if pending is not None and pending[1].done():
            submitted_epochs, completed = pending
            self._pending_offer = None
            if submitted_epochs == epochs:
                try:
                    sampled = completed.result()
                except Exception as error:
                    self._offer_retry.failed(error, operation_id="local-capacity-observation", state=epochs)
                    self._cycle_local_offer = observation = None
                else:
                    self._offer_retry = _RecoveryRetry()
                    if now - sampled.sampled_at < 30:
                        self._cycle_local_offer = observation = sampled
                        self._observed_offer_epochs = epochs
        refresh_due = observation is None or now - observation.sampled_at >= self.config.poll_interval_seconds
        if self._pending_offer is None and refresh_due and self._offer_retry.ready(epochs):
            future = self._offer_worker.submit(self._inspect_local_offer, self.providers, self.local_capacity, self.config)
            self._pending_offer = epochs, future
            future.add_done_callback(lambda _: daemon._wake.set())
        return observation.candidate if observation is not None else None

    def _inspect_local_offer(
        self, providers: Mapping[str, AgentResourceProvider], capacity: tuple[CapacityAtom, ...],
        config: LocalDaemonConfig,
    ) -> _LocalCapacityObservation:
        from .preparation import (
            PREPARATION_INPUT_CAPABILITY,
            PREPARATION_STAGED_INPUT_CAPABILITY,
        )

        sampled_at = monotonic()
        inventory: dict[str, ResourceInventoryEnvelope] = {}
        availability: dict[str, ResourceAvailabilityEnvelope] = {}
        observations: dict[str, ObserveResult] = {}
        for kind, provider in providers.items():
            observed = provider.observe(
                ObserveRequest(
                    config.machine_id,
                    self.coordinator_epoch,
                    f"candidate-observe-{kind}-{utc_timestamp()}",
                )
            )
            observations[kind] = observed
            data: Mapping[str, PlainData] = {}
            if kind == "gpu":
                data = cast(
                    Mapping[str, PlainData],
                    {
                        "devices": [
                            device.descriptor.to_dict(
                                device_id=(
                                    f"{config.machine_id}:"
                                    f"{device.descriptor.device_id}"
                                )
                            )
                            for device in config.gpu_devices
                        ]
                    },
                )
            inventory[kind] = ResourceInventoryEnvelope(
                config.machine_id,
                kind,
                observed.availability_revision,
                data=data,
                atoms=tuple(
                    atom
                    for atom in capacity
                    if atom.owner_resource_kind == kind
                ),
            )
            availability[kind] = ResourceAvailabilityEnvelope(
                config.machine_id,
                kind,
                observed.availability_revision,
                data=data,
                atoms=observed.atoms,
            )
        profile = config.resident_worker_launch_profile
        with sqlite3.connect(config.execution_database) as conn:
            outstanding = conn.execute(
                "SELECT COUNT(*) FROM coordinator_assignments "
                "WHERE agent_id=? AND state!='released'",
                (self.agent_id,),
            ).fetchone()[0]
        attributes: dict[str, PlainData] = {"outstanding_assignments": outstanding}
        if profile is not None:
            if profile.shared_roots:
                try:
                    roots = qualifications(profile.shared_roots)
                    attributes.update(shared_attributes({"roots": roots}))
                    if any(
                        self._embedded_recovery.owns_root(alias, root)
                        for alias, root in profile.shared_roots.items()
                    ):
                        attributes["staging_continuation_capability"] = STAGING_CONTINUATION_CAPABILITY
                except QueueServiceError:
                    pass  # Changed mounts withdraw shared eligibility.
            attributes["resident_profile_fingerprint"] = (
                ResidentProfileDescriptor.from_dict(profile.descriptor).fingerprint
            )
            if config.resident_preparation_ready:
                attributes["preparation_input_capability"] = (
                    PREPARATION_INPUT_CAPABILITY
                )
            if config.resident_preparation_staged_ready:
                attributes["preparation_staged_capability"] = (
                    PREPARATION_STAGED_INPUT_CAPABILITY
                )
        candidate = Candidate(
            config.machine_id,
            inventory,
            availability,
            attributes=attributes,
        )
        descriptors = {kind: provider.descriptor for kind, provider in providers.items()}
        return _LocalCapacityObservation(candidate, observations, descriptors, sampled_at)

    def preparation_scheduling_components(
        self, snapshot: Mapping[str, PlainData]
    ) -> LocalDaemonSchedulingComponents:
        """Resolve the accepted inert snapshot through the existing retained registry."""
        from loom.scheduling import SchedulingError
        from ._preparation_operations import PreparationConfigurationUnavailable

        def components(name: str) -> tuple[Any, ...]:
            values = snapshot[name]
            if not isinstance(values, (list, tuple)):
                raise QueueServiceError("preparation scheduling snapshot is invalid")
            return tuple(
                self._scheduling.registry.retained(
                    SchedulingComponentDescriptor.from_dict(item)
                )
                for item in values
            )

        try:
            return LocalDaemonSchedulingComponents(
                planners=components("planners"),
                hard_evaluators=components("hard_evaluators"),
                preference_scorers=components("preference_scorers"),
                policy=cast(
                    SchedulingPolicy,
                    self._scheduling.registry.retained(
                        SchedulingComponentDescriptor.from_dict(snapshot["policy"])
                    ),
                ),
            )
        except SchedulingError as exc:
            raise PreparationConfigurationUnavailable(
                "accepted preparation scheduling implementation is unavailable"
            ) from exc

    def _remote_candidates(
        self,
    ) -> dict[str, tuple[Candidate, _RemoteCandidateTarget]]:
        from .preparation import (
            PREPARATION_INPUT_CAPABILITY,
            PREPARATION_STAGED_INPUT_CAPABILITY,
        )

        self._full_offer_hosts.clear()
        if not (self.config.remote_profiles or self.config.container_capabilities):
            return {}
        observed_ns = monotonic_ns()
        accepted_time, accepted_second = self._daemon_owner()._accepted_snapshot()
        configured = {
            profile.profile_id: profile for profile in self.config.remote_profiles
        }
        configured_containers = {item.policy_id: item for item in self.config.container_capabilities}
        with self.config.connect_database(self.config.control_database) as conn:
            conn.row_factory = sqlite3.Row
            rows = tuple(
                conn.execute(
                    "SELECT o.offer_id, o.offer_json, o.expires_at, "
                    "s.agent_id, s.session_id, s.capabilities_json, r.observed_claim_ids_json "
                    "FROM agent_offers o "
                    "JOIN agent_sessions s ON s.session_id = o.session_id "
                    "LEFT JOIN session_replacements r "
                    "ON r.successor_session_id = s.session_id "
                    "AND r.readiness = 'ready' "
                    "WHERE o.current = 1 AND o.coordinator_epoch = ? "
                    "AND s.state = 'ACTIVE' AND s.coordinator_epoch = ?",
                    (self.coordinator_epoch, self.coordinator_epoch),
                )
            )
            pending_claims: dict[str, set[str]] = {}
            outstanding = dict(
                conn.execute(
                    "SELECT session_id, COUNT(*) FROM remote_assignments "
                    "WHERE state != 'RELEASED' GROUP BY session_id"
                )
            )
            for pending in conn.execute(
                "SELECT a.session_id, d.request_json FROM remote_assignments a "
                "JOIN agent_deliveries d ON d.assignment_id = a.assignment_id "
                "WHERE a.state != 'RELEASED'"
            ):
                request = json.loads(str(pending["request_json"]))
                pending_claims.setdefault(str(pending["session_id"]), set()).add(
                    str(request["claim_id"])
                )
        targets: dict[str, tuple[Candidate, _RemoteCandidateTarget]] = {}
        for row in rows:
            if str(row["expires_at"]) < accepted_time:
                continue
            offer = AgentOffer.from_value(json.loads(str(row["offer_json"])))
            if (
                outstanding.get(str(row["session_id"]), 0)
                >= offer.max_concurrent_assignments
            ):
                self._full_offer_hosts.add(str(row["agent_id"]))
                continue
            # A successor observation never consumes an unresolved admission.
            # Once reflected, provider availability already excludes that claim.
            if pending_claims.get(str(row["session_id"]), set()) - set(
                offer.reflected_claim_ids
            ):
                continue
            matching = tuple(
                profile
                for profile in offer.resident_profiles
                if configured.get(profile.profile_id) == profile
            )
            matching += tuple(
                capability for capability in offer.container_execution_capabilities
                if (configured_containers.get(capability.policy_id) == capability
                    or (SELECTED_INPUT_WORKER_CONTRACT in capability.worker_contracts
                        and capability.policy_id in configured_containers
                        and configured_containers[capability.policy_id].execution_policy_fingerprint
                        == capability.execution_policy_fingerprint))
                and SUBMITTED_CONTAINER_CAPABILITY in json.loads(str(row["capabilities_json"]))
            )
            if not matching:
                continue
            agent_id = str(row["agent_id"])
            detailed_atoms = [
                CapacityAtom(
                    atom.owner_resource_kind,
                    f"{agent_id}:{atom.local_capacity_key}",
                    atom.amount,
                    "B" if atom.owner_resource_kind == "memory" else atom.unit,
                    atom.granularity,
                )
                for atom in offer.capacity_atoms
            ]
            availability_atoms = [
                atom
                for atom in detailed_atoms
                if atom.owner_resource_kind not in {"cpu", "memory"}
            ]
            if offer.cpu:
                availability_atoms.append(
                    CapacityAtom(
                        "cpu",
                        f"{agent_id}:cpu",
                        ExactQuantity(offer.cpu),
                        "count",
                        ExactQuantity(1),
                    )
                )
            if offer.memory_bytes:
                availability_atoms.append(
                    CapacityAtom(
                        "memory",
                        f"{agent_id}:memory",
                        ExactQuantity(offer.memory_bytes),
                        "B",
                        ExactQuantity(1),
                    )
                )
            inventory_atoms = [
                atom for atom in availability_atoms if atom.owner_resource_kind != "gpu"
            ]
            inventory_atoms.extend(
                device.capacity_atom(f"{agent_id}:{device.device_id}")
                for device in offer.gpu_devices
            )
            raw_withheld_claim_ids = row["observed_claim_ids_json"]
            if raw_withheld_claim_ids is None:
                withheld_claim_ids: tuple[str, ...] = ()
                scheduling_offer_id = str(row["offer_id"])
                scheduling_availability_revision = offer.availability_revision
            else:
                try:
                    decoded_claim_ids = json.loads(str(raw_withheld_claim_ids))
                except json.JSONDecodeError as exc:
                    raise QueueConflictError(
                        "replacement claim inventory is invalid"
                    ) from exc
                if (
                    not isinstance(decoded_claim_ids, list)
                    or any(not isinstance(item, str) for item in decoded_claim_ids)
                    or len(set(decoded_claim_ids)) != len(decoded_claim_ids)
                ):
                    raise QueueConflictError("replacement claim inventory is invalid")
                withheld_claim_ids = tuple(sorted(decoded_claim_ids))
                availability_atoms = list(
                    self.session_replacement_withheld_atoms(
                        agent_id=agent_id,
                        atoms=availability_atoms,
                        claim_ids=withheld_claim_ids,
                    )
                )
                (
                    scheduling_offer_id,
                    scheduling_availability_revision,
                ) = _replacement_scheduling_identities(
                    offer_id=str(row["offer_id"]),
                    availability_revision=offer.availability_revision,
                    withheld_claim_ids=withheld_claim_ids,
                )
            inventory: dict[str, ResourceInventoryEnvelope] = {}
            availability: dict[str, ResourceAvailabilityEnvelope] = {}
            for kind in {atom.owner_resource_kind for atom in inventory_atoms}:
                kind_inventory_atoms = tuple(
                    atom for atom in inventory_atoms if atom.owner_resource_kind == kind
                )
                kind_availability_atoms = tuple(
                    atom
                    for atom in availability_atoms
                    if atom.owner_resource_kind == kind
                )
                data: Mapping[str, PlainData] = {}
                if kind == "gpu":
                    data = cast(
                        Mapping[str, PlainData],
                        {
                            "devices": [
                                device.to_dict(
                                    device_id=f"{agent_id}:{device.device_id}"
                                )
                                for device in offer.gpu_devices
                            ]
                        },
                    )
                inventory[kind] = ResourceInventoryEnvelope(
                    agent_id,
                    kind,
                    scheduling_availability_revision,
                    data=data,
                    atoms=kind_inventory_atoms,
                )
                availability[kind] = ResourceAvailabilityEnvelope(
                    agent_id,
                    kind,
                    scheduling_availability_revision,
                    data=data,
                    atoms=kind_availability_atoms,
                )
            expires_ns = observed_ns + (int(parse_timestamp(row["expires_at"]).timestamp())
                                        - accepted_second) * 1_000_000_000
            for profile in sorted(matching, key=_execution_target_id):
                submitted = isinstance(profile, SubmittedContainerCapability)
                candidate_id = ":".join(
                    (agent_id, str(row["session_id"]),
                     ("container:" if submitted else "") + _execution_target_id(profile))
                )
                identity: dict[str, PlainData]
                if isinstance(profile, SubmittedContainerCapability):
                    identity = {"container_policy_id": profile.policy_id,
                                "container_policy_fingerprint": profile.fingerprint,
                                "container_execution_policy_fingerprint": profile.execution_policy_fingerprint}
                else:
                    identity = {
                        "resident_profile_id": profile.profile_id,
                        "resident_profile_revision": profile.revision,
                        "resident_profile_fingerprint": profile.fingerprint,
                        "resident_project_fingerprint": profile.project_fingerprint,
                        "resident_environment_fingerprint": profile.environment_fingerprint,
                        "resident_executor_fingerprint": profile.executor_fingerprint,
                    }
                candidate = Candidate(
                    candidate_id,
                    {
                        kind: replace(envelope, candidate_id=candidate_id)
                        for kind, envelope in inventory.items()
                    },
                    {
                        kind: replace(envelope, candidate_id=candidate_id)
                        for kind, envelope in availability.items()
                    },
                    attributes={
                        "agent_id": agent_id,
                        "target": agent_id,
                        "outstanding_assignments": outstanding.get(str(row["session_id"]), 0),
                        **identity,
                        "artifact_capability": "regular-file-relay-v1",
                        **(shared_attributes({"roots": dict(profile.shared_roots),
                            **({"staging_continuation": {"capability": STAGING_CONTINUATION_CAPABILITY}}
                               if STAGING_CONTINUATION_CAPABILITY in json.loads(str(row["capabilities_json"])) else {}),
                           })
                           if profile.shared_roots and self._shared_assignment_candidate(profile, json.loads(str(row["capabilities_json"]))) else {}),
                        **(
                            {
                                "preparation_input_capability": PREPARATION_INPUT_CAPABILITY
                            }
                            if {
                                PREPARATION_INPUT_CAPABILITY,
                                PREPARATION_STAGED_INPUT_CAPABILITY,
                            }.intersection(json.loads(str(row["capabilities_json"])))
                            else {}
                        ),
                        **(
                            {
                                "preparation_staged_capability": PREPARATION_STAGED_INPUT_CAPABILITY
                            }
                            if PREPARATION_STAGED_INPUT_CAPABILITY
                            in json.loads(str(row["capabilities_json"]))
                            else {}
                        ),
                    },
                    pool_names=offer.pools,
                )
                targets[candidate_id] = (
                    candidate,
                    _RemoteCandidateTarget(
                        agent_id=agent_id,
                        session_id=str(row["session_id"]),
                        offer_id=scheduling_offer_id,
                        availability_revision=offer.availability_revision,
                        scheduling_availability_revision=scheduling_availability_revision,
                        inventory_revision=offer.inventory_revision,
                        offer=offer,
                        expires_ns=expires_ns,
                        profile=profile,
                        availability_atoms=tuple(availability_atoms),
                        reflected_claim_ids=tuple(
                            sorted(
                                set(offer.reflected_claim_ids) | set(withheld_claim_ids)
                            )
                        ),
                    ),
                )
        return targets

    def validate_agent_offer_provider_composition(self, offer: AgentOffer) -> None:
        """Validate each advertised physical provider against its own planner."""

        planners = self._scheduling.active_planners()
        for provider in offer.provider_composition:
            kind = provider.descriptor.kind
            planner = planners.get(kind)
            if planner is None:
                raise QueueServiceError(
                    f"agent resource provider has no active planner for {kind!r}"
                )
            if not set(provider.claim_contracts).intersection(planner.claim_contracts):
                raise QueueServiceError(
                    "agent resource provider has no claim-contract intersection "
                    f"for {kind!r}"
                )

    def _remote_preparation_wait(
        self, *,
        intent: ManagedLocalIntent,
        snapshot: AuthoritativeRunSnapshot,
        record: StageWorkRecord,
    ) -> str | None:
        """Preflight semantic facts; pending IO is distinct from ineligibility."""

        stage = intent.pipeline.get_stage(record.stage_name)
        stage_plan = next(
            item
            for item in intent.plan.ordered_stage_plans
            if item.stage_name == record.stage_name
        )
        try:
            inputs = bind_stage_inputs(
                stage=stage,
                stage_plan=stage_plan,
                produced_outputs=_produced_outputs(snapshot),
            )
            fingerprint = build_stage_fingerprint(
                stage,
                bound_inputs=inputs,
                fingerprint_context=intent.plan.fingerprint_context,
            ).to_dict()
            _validate_remote_semantic_data(
                fingerprint=fingerprint,
                resolved_runtime=_worker_runtime(
                    intent, record.stage_name
                )._to_worker_metadata(),
                worker_metadata={},
            )
            worker, _reason = self._prepared_ready_request(record, snapshot, intent)
            if worker is None:
                return "request_preparation"
            inspected, _reason = self._prepared_input_descriptors(record, worker)
            if inspected is None:
                return "input_descriptors"
        except (OSError, PlanExecutionError, StageFingerprintError, QueueConflictError, QueueServiceError):
            return "attempt_preparation_error"
        return None

    @contextmanager
    def _reservation_transaction(
        self, record: StageWorkRecord, epochs: tuple[str | None, str | None] | None,
        target: _RemoteCandidateTarget | None = None, *, slurm_operation_id: str | None = None,
    ) -> Iterator[sqlite3.Connection]:
        """Stage the exact reservation while cancellation and reload are fenced.

        Commit the control clock first. The execution commit is the only point
        that acquires a claim. SQLite busy at either commit leaves that claim
        unacquired, and the reconciliation owner can yield to a later turn.
        """
        daemon = self._daemon_owner()
        try:
            with daemon._connection() as control, closing(_connect_existing_sqlite(
                self.config.execution_database, sqlite_policy=self.config.sqlite_policy,
            )) as execution:
                control.execute("PRAGMA busy_timeout = 0")
                execution.execute("PRAGMA busy_timeout = 0")
                execution.row_factory = sqlite3.Row
                schema = execution.execute("PRAGMA schema_version").fetchone()[0]
                if slurm_operation_id is None:
                    _require_coordinator_assignment_schema(execution)
                else:
                    _require_slurm_assignment_schema(execution, expected_version=self.slurm_assignments.schema_version)
                with self.scheduling_reload_guard(), daemon._state_guard():
                    committing_claim = False
                    try:
                        control.execute("BEGIN IMMEDIATE")
                        self._require_reservation_authority(control, record, epochs, target, slurm_operation_id)
                        execution.execute("BEGIN IMMEDIATE")
                        _verify_owner_store_binding(execution, role="coordinator", stable_id=self.coordinator_id)
                        if execution.execute("PRAGMA schema_version").fetchone()[0] != schema:
                            raise ManagedLocalError("execution schema changed during reservation")
                        with phase("scheduling_commit"):
                            yield execution
                            control.commit()
                            committing_claim = True
                            execution.commit()
                    except BaseException as exc:
                        execution.rollback()
                        control.rollback()
                        if sqlite_busy(exc):
                            committing_claim = False
                        raise
                    finally:
                        # Unknown execution-commit failures can already own the
                        # claim. Invalidate a prior absence observation as well.
                        if committing_claim:
                            daemon._scheduling_reference_revision += 1
                            if slurm_operation_id is not None:
                                self.slurm_operation_revision += 1
        except sqlite3.OperationalError as exc:
            if not sqlite_busy(exc):
                raise
            raise _ReservationBusy("reservation store is busy") from exc

    def _require_reservation_authority(
        self, conn: sqlite3.Connection, record: StageWorkRecord,
        epochs: tuple[str | None, str | None] | None, target: _RemoteCandidateTarget | None,
        slurm_operation_id: str | None,
    ) -> None:
        daemon = self._daemon_owner()
        if (daemon._stop.is_set() or daemon._execution is not self
            or epochs != (daemon._epoch, daemon._scheduling_epoch)
            or action_attempt_cancelled(conn, record.run_uri, record.attempt_id)):
            raise ManagedLocalError("assignment preparation is no longer authorized")
        if slurm_operation_id is not None:
            # The same state guard orders a public preparation's final
            # identity check with the execution owner's reservation.
            if conn.execute(
                "SELECT 1 FROM preparation_operations WHERE operation_id=? UNION ALL "
                "SELECT 1 FROM preparation_cancellations WHERE operation_id=? LIMIT 1",
                (slurm_operation_id, slurm_operation_id),
            ).fetchone() is not None:
                raise QueueConflictError("SLURM operation identity is owned by a preparation")
        if target is not None:
            current = conn.execute(
                "SELECT o.offer_id, o.expires_at, s.availability_revision, r.observed_claim_ids_json "
                "FROM agent_offers o JOIN agent_sessions s USING(session_id) "
                "LEFT JOIN session_replacements r ON r.successor_session_id = s.session_id AND r.readiness = 'ready' "
                "WHERE o.session_id = ? AND o.current = 1 AND s.state = 'ACTIVE' "
                "AND o.coordinator_epoch = ? AND s.coordinator_epoch = ?",
                (target.session_id, daemon._epoch, daemon._epoch),
            ).fetchone()
            if (current is None or str(current["expires_at"]) < daemon._accepted_time(conn)
                or current["availability_revision"] != target.availability_revision):
                raise ManagedOfferUnavailable("assignment offer changed during preparation")
            offer_id, availability_revision = str(current["offer_id"]), str(current["availability_revision"])
            if current["observed_claim_ids_json"] is not None:
                offer_id, availability_revision = _replacement_scheduling_identities(
                    offer_id=offer_id, availability_revision=availability_revision,
                    withheld_claim_ids=tuple(sorted(json.loads(current["observed_claim_ids_json"]))),
                )
            if (offer_id, availability_revision) != (target.offer_id, target.scheduling_availability_revision):
                raise ManagedOfferUnavailable("assignment capacity projection changed during preparation")

    def _execute(
        self,
        *,
        admission: LocalDaemonAdmission,
        intent: ManagedLocalIntent,
        authority: _ScopedCoordinatorAuthority,
        snapshot: AuthoritativeRunSnapshot,
        record: StageWorkRecord,
        decision: object,
        remote_targets: Mapping[str, _RemoteCandidateTarget],
        decision_as_of: str,
        execution_started: Callable[[], None],
    ) -> bool:
        epochs = self._cycle_context_epochs.get(admission.admission_id)
        if record.stage_work_id in self._local_preparing:
            return False
        selected = getattr(decision, "selected")
        claims = tuple(selected.claims)
        if len({claim.resource_kind for claim in claims}) != len(claims):
            raise QueueServiceError(
                "managed daemon requires one exact claim per resource kind"
            )
        candidate_id = cast(str, getattr(decision, "candidate_id"))
        remote_target = remote_targets.get(candidate_id)
        if remote_target is None and len(self._local_preparing) >= max(2, self.config.cpu_capacity):
            return False
        offer_id = (
            remote_target.offer_id
            if remote_target is not None
            else f"offer-{record.stage_work_id}-{record.projection_revision}"
        )
        assignment_id = (
            "assignment-"
            + hashlib.sha256(
                (
                    admission.admission_id
                    + "\0"
                    + record.stage_work_id
                    + "\0"
                    + offer_id
                    + "\0"
                    + str(record.projection_revision)
                ).encode("utf-8")
            ).hexdigest()
        )
        claim_id = f"claim-{assignment_id}"
        assignment = ManagedAssignment(
            assignment_id=assignment_id,
            run_uri=record.run_uri,
            stage_work_id=record.stage_work_id,
            stage_name=record.stage_name,
            attempt=record.attempt,
            attempt_id=record.attempt_id,
            agent_id=(
                remote_target.agent_id
                if remote_target is not None
                else self.config.machine_id
            ),
            session_id=(
                remote_target.session_id
                if remote_target is not None
                else self.coordinator_epoch
            ),
            offer_id=offer_id,
            claim_id=claim_id,
        )
        decision_planners = self._scheduling.planners_for_record(record)
        if remote_target is None:
            observation = self._cycle_local_offer
            if observation is None:
                return False
            observations = observation.observations
            availability_revision = (
                "local-"
                + hashlib.sha256(
                    "\0".join(
                        observations[kind].availability_revision
                        for kind in sorted(observations)
                    ).encode()
                ).hexdigest()
            )
            provider_descriptors = observation.descriptors
            offer_snapshot = ManagedOfferSnapshot(
                agent_id=self.config.machine_id,
                session_id=self.coordinator_epoch,
                # Slow preparation can outlive a peer's claim/release without
                # changing this stage's projection. Bind the offer identity to
                # the observed capacity so retry can publish fresh evidence.
                offer_revision=offer_id + "-" + availability_revision,
                snapshot_revision=self.coordinator_epoch,
                inventory_revision=f"inventory-{self.coordinator_epoch}",
                availability_revision=availability_revision,
                component_descriptors=tuple(
                    decision_planners[kind].descriptor
                    for kind in sorted(provider_descriptors)
                ),
                provider_descriptors=tuple(
                    provider_descriptors[kind] for kind in sorted(provider_descriptors)
                ),
                atoms=tuple(
                    atom
                    for kind in sorted(observations)
                    for atom in observations[kind].atoms
                ),
                reflected_claim_ids=tuple(
                    sorted(
                        {
                            live_claim_id
                            for result in observations.values()
                            for live_claim_id in result.live_claim_ids
                        }
                    )
                ),
            )
        else:
            provider_descriptors = {
                descriptor.kind: descriptor
                for descriptor in remote_target.offer.provider_descriptors
            }
            offer_snapshot = ManagedOfferSnapshot(
                agent_id=remote_target.agent_id,
                session_id=remote_target.session_id,
                offer_revision=remote_target.offer_id,
                snapshot_revision=(remote_target.scheduling_availability_revision),
                inventory_revision=remote_target.inventory_revision,
                availability_revision=(remote_target.scheduling_availability_revision),
                component_descriptors=tuple(
                    decision_planners[kind].descriptor
                    for kind in sorted(provider_descriptors)
                ),
                provider_descriptors=tuple(
                    provider_descriptors[kind] for kind in sorted(provider_descriptors)
                ),
                atoms=remote_target.availability_atoms,
                reflected_claim_ids=remote_target.reflected_claim_ids,
            )
        canonical_offer_id = self.coordinator.publish_offer(offer_snapshot)
        if canonical_offer_id != offer_id:
            # Reusing unchanged capacity evidence must also reuse its durable
            # identity.  Nothing has been persisted under the proposed ID yet.
            offer_id = canonical_offer_id
            assignment_id = (
                "assignment-"
                + hashlib.sha256(
                    (
                        admission.admission_id
                        + "\0"
                        + record.stage_work_id
                        + "\0"
                        + offer_id
                        + "\0"
                        + str(record.projection_revision)
                    ).encode("utf-8")
                ).hexdigest()
            )
            assignment = replace(
                assignment,
                assignment_id=assignment_id,
                offer_id=offer_id,
                claim_id=f"claim-{assignment_id}",
            )
        stage = intent.pipeline.get_stage(record.stage_name)
        runtime = _worker_runtime(intent, record.stage_name)
        worker_request, _preparation_reason = self._prepared_ready_request(record, snapshot, intent)
        if worker_request is None:
            return False
        if (
            worker_request.run_uri != record.run_uri
            or worker_request.stage_name != record.stage_name
            or worker_request.attempt != record.attempt
        ):
            raise QueueConflictError(
                "managed worker preparation identity differs from authority attempt"
            )
        _require_retained_resource_handoff_match(
            worker_request.resolved_runtime, runtime
        )
        snapshot_revision = (
            remote_target.scheduling_availability_revision
            if remote_target is not None
            else self.coordinator_epoch
        )
        decision_receipt: dict[str, PlainData] = {
            "policy_epoch": getattr(decision, "component_epoch"),
            "policy_descriptor": getattr(decision, "policy_descriptor").to_dict(),
            "stage_work_id": record.stage_work_id,
            "candidate_id": assignment.agent_id,
            "stage_work_revision": record.projection_revision,
            "snapshot_revision": snapshot_revision,
            "offer_revision": offer_id,
            "score_summary": {"preference_vector": list(selected.preference_vector)},
            "fallback_eligible": selected.fallback_eligible,
            "as_of": decision_as_of,
            "reason_codes": ["selected"],
            "component_descriptors": [
                decision_planners[kind].descriptor.to_dict()
                for kind in sorted(claim.resource_kind for claim in claims)
            ],
            "provider_descriptors": [
                provider_descriptors[kind].to_dict()
                for kind in sorted(claim.resource_kind for claim in claims)
            ],
            "claim_contract_descriptors": [
                descriptor.to_dict()
                for descriptor in sorted(
                    {claim.contract for claim in claims},
                    key=lambda item: item.key,
                )
            ],
        }
        if remote_target is not None:
            inspected, _preparation_reason = self._prepared_input_descriptors(record, worker_request)
            if inspected is None:
                return False
            materialized = self._assignment_input_descriptors(assignment.assignment_id, inspected)
            remote_inputs = [descriptor for descriptor, _path in materialized]
            input_paths = {descriptor.transfer_id: path for descriptor, path in materialized}
            delivered = _ResidentAssignmentBundle.from_worker_request(
                assignment_id=assignment.assignment_id,
                stage_work_id=assignment.stage_work_id,
                attempt_id=assignment.attempt_id,
                offer_id=assignment.offer_id,
                claim_id=assignment.claim_id,
                worker_request=worker_request,
                profile=remote_target.profile,
                inputs=tuple(remote_inputs),
                declared_outputs=tuple(sorted(stage.outputs)),
                claims=claims,
                provider_descriptors=tuple(
                    provider_descriptors[claim.resource_kind] for claim in claims
                ),
            )
            from ._shared_recovery import bind_delivery
            with self._daemon_owner()._connection() as conn:
                delivered = bind_delivery(
                    delivered, conn, assignment.run_uri, self._daemon_owner().config.coordinator_shared_roots,
                    session_id=remote_target.session_id, slurm_assignments=self.slurm_assignments,
                    embedded=self._embedded_recovery,
                    verify_trees=False, cancelled_attempts=_cancelled_stage_attempts(snapshot, record.stage_name),
                )
            verified, _preparation_reason = self._prepared_recovery_predecessors(record, delivered)
            if verified is None:
                return False
            if self._attempt_cancel_requested(record.run_uri, record.attempt_id):
                return False
            self._scheduling_waits.record(record.run_uri, record.stage_name, "reservation")
            reserved = False
            try:
                self.coordinator.reserve(
                    assignment,
                    claims,
                    max_parallel_stages=intent.max_parallel_stages,
                    decision_receipt=decision_receipt, decision_revision=snapshot.revision,
                    _reservation_transaction=lambda: self._reservation_transaction(record, epochs, remote_target),
                )
                reserved = True
                self._record_reservation(record, assignment.assignment_id, remote_target.offer_id)
                try:
                    authority.bind_prepared_attempt(
                        assignment.run_uri, assignment_id=assignment.assignment_id,
                        attempt_id=assignment.attempt_id, expected_revision=snapshot.revision,
                    )
                except PreparedAttemptBindRejected:
                    self.coordinator.release_unbound(assignment.assignment_id)
                    self._refresh_rejected_decision(admission)
                    return False
                self.coordinator.advance(
                    assignment.assignment_id,
                    expected="reserved",
                    next_state="bound",
                )
                try:
                    _target_remote_delivery(
                        self._daemon_owner(),
                        session_id=remote_target.session_id,
                        availability_revision=remote_target.availability_revision,
                        request=delivered,
                        run_uri=assignment.run_uri,
                        input_paths=input_paths,
                    )
                except (QueueConflictError, QueueServiceError):
                    if self._remote_delivery_retained(assignment.assignment_id):
                        self._ready_preparations.discard((record.run_uri, record.stage_name))
                        execution_started()
                        return True
                    authority.unbind_prepared_attempt(
                        assignment.run_uri,
                        assignment_id=assignment.assignment_id,
                        attempt_id=assignment.attempt_id,
                    )
                    self.coordinator.release_unaccepted(
                        assignment.assignment_id,
                        reopen_offer=True,
                    )
                    return False
            except Exception as error:
                # Capacity and cancellation refusals leave no claim. An ambiguous
                # commit, bind or delivery must be joined by the run recovery owner.
                if reserved or not isinstance(error, (ManagedLocalError, CancelledError)):
                    self._pending_remote_reservations.setdefault(record.run_uri, {})[assignment.assignment_id] = assignment
                raise
            self._ready_preparations.discard((record.run_uri, record.stage_name))
            execution_started()
            return True
        if self._attempt_cancel_requested(record.run_uri, record.attempt_id):
            return False
        from functools import partial
        from loom.fingerprints import hash_mapping

        journal = self.journal
        supervisor = self.supervisor
        agent_root = self.config.agent_root
        launch_profile = self.config.resident_worker_launch_profile
        if journal is None or supervisor is None:
            raise QueueServiceError("local assignment has no local agent owner")
        if agent_root is None or launch_profile is None:
            raise QueueServiceError("local assignment binding is unavailable")

        # The request phase already owns the exact worker inputs. Preserve the
        # staged assignment across observation-only projection refreshes, but
        # a new offer, policy, claim, or epoch requires its own preparation.
        workspace_identity = hash_mapping({
            "epochs": list(epochs) if epochs is not None else None,
            "decision": {key: value for key, value in decision_receipt.items()
                         if key not in {"stage_work_revision", "as_of"}},
            "claims": [claim.fingerprint for claim in claims],
        })
        stage_key = (record.run_uri, record.stage_name)
        prepared, _reason = self._ready_preparations.poll(
            stage_key, workspace_identity, partial(
                _prepare_local_workspace, assignment=assignment, worker_request=worker_request,
                claims=claims, providers=self.providers, journal=journal, run_store=self.run_store,
                decision_receipt=dict(decision_receipt), agent_root=agent_root,
                resident_launch_profile=launch_profile, durable_files=self.config.durable_files,
                embedded_recovery=self._embedded_recovery,
            ), phase="local-workspace",
        )
        if prepared is None:
            self._scheduling_waits.record(record.run_uri, record.stage_name, "request_preparation")
            return False

        # Only the scheduling owner acquires capacity for a freshly prepared
        # workspace. The decision CAS checks the current projection and the
        # transaction checks cancellation and reload on the committing owner.
        assignment = prepared.assignment
        assignment_id = assignment.assignment_id
        daemon = self._daemon_owner()
        try:
            self._scheduling_waits.record(record.run_uri, record.stage_name, "reservation")
            self.coordinator.reserve(
                assignment, claims, max_parallel_stages=intent.max_parallel_stages,
                decision_receipt=decision_receipt, decision_revision=snapshot.revision,
                _reservation_transaction=lambda: self._reservation_transaction(record, epochs),
            )
        except (ManagedLocalError, CancelledError):
            raise
        except Exception:
            # An execution commit may have succeeded. The recovery owner
            # reads the exact assignment before permitting another attempt.
            self._local_preparing[record.stage_work_id] = assignment_id
            self._pending_local_assignment_reconciliation[assignment_id] = record.run_uri
            self._local_assignment_retries.setdefault(assignment_id, _RecoveryRetry())
            daemon._wake.set()
            raise

        observation = self._local_offer_timing()
        self._record_reservation(record, assignment_id, observation[0] if observation else None)

        def observe_and_finalize() -> None:
            _run_reserved_local_assignment(
                prepared, coordinator=self.coordinator, authority=authority, journal=journal,
                decision_revision=snapshot.revision,
                providers=self.providers, run_store=self.run_store, supervisor=supervisor,
                resident_launch_profile=launch_profile, embedded_recovery=self._embedded_recovery,
                cancellation_requested=lambda: self._install_cancellation_if_requested(
                    admission, authority, intent.plan.stage_order, attempt_id=assignment.attempt_id
                ),
                suspend_requested=daemon._stop.is_set, execution_started=execution_started,
            )

        self._local_capacity_generation += 1
        self._cycle_local_offer = None
        future = self._local_assignment_workers.submit(observe_and_finalize)
        self._local_assignment_futures[assignment_id] = future
        self._local_preparing[record.stage_work_id] = assignment_id
        future.add_done_callback(lambda _, uri=record.run_uri: self._completed_local_runs.post(uri))
        self._ready_preparations.discard(stage_key)
        daemon._activate_admission(admission.admission_id)
        return True

    def _recover_undelivered_remote(self, assignment: ManagedAssignment, authority: _ScopedCoordinatorAuthority) -> None:
        """Undo interrupted pre-delivery dispatch only after joining its exact bind."""
        identity = assignment.assignment_id
        if self._remote_delivery_retained(identity) or self._recovery_retains_assignment(identity):
            return
        state = self.coordinator.prestart_state(identity)
        if state is None:
            return
        if state == "reserved":
            try:
                authority.bind_prepared_attempt(
                    assignment.run_uri, assignment_id=identity, attempt_id=assignment.attempt_id,
                    expected_revision=self._reserved_decision_revision(assignment),
                )
            except PreparedAttemptBindRejected:
                self.coordinator.release_unbound(identity)
                return
            self.coordinator.advance(identity, expected="reserved", next_state="bound")
        authority.unbind_prepared_attempt(assignment.run_uri, assignment_id=identity, attempt_id=assignment.attempt_id)
        self.coordinator.release_unaccepted(identity, reopen_offer=True)

    def _recover_remote_reservations(self, admission: LocalDaemonAdmission, authority: _ScopedCoordinatorAuthority):
        from functools import partial

        pending = self._pending_remote_reservations.get(admission.run_uri)
        if pending is None:
            return
        for identity, assignment in tuple(pending.items()):
            if not self._attempt_cancel_requested(assignment.run_uri, assignment.attempt_id):
                yield partial(self._recover_undelivered_remote, assignment, authority)
            # Cancelled assignments are joined by the existing pre-grant cancellation owner.
            pending.pop(identity)
        if not pending:
            self._pending_remote_reservations.pop(admission.run_uri, None)

    def _refresh_rejected_decision(self, admission: LocalDaemonAdmission) -> None:
        self.dispatch_observations.invalidate_admission(admission.admission_id)
        self._observed_ready.pop(admission.admission_id, None)
        self._completed_local_runs.post(admission.run_uri)

    def _remote_delivery_retained(self, assignment_id: str) -> bool:
        with self.config.connect_database(self.config.control_database) as conn:
            row = conn.execute(
                "SELECT 1 FROM remote_assignments r JOIN agent_deliveries d "
                "ON d.assignment_id = r.assignment_id "
                "WHERE r.assignment_id = ?",
                (assignment_id,),
            ).fetchone()
        return row is not None

    def _install_cancellation_if_requested(
        self,
        admission: LocalDaemonAdmission,
        authority: _ScopedCoordinatorAuthority,
        stage_names: Sequence[str],
        *, attempt_id: str | None = None,
    ) -> bool:
        return self._install_run_cancellation_if_requested(
            admission.run_uri, authority, stage_names, attempt_id=attempt_id
        )

    def _install_run_cancellation_if_requested(
        self,
        run_uri: str,
        authority: _ScopedCoordinatorAuthority,
        stage_names: Sequence[str],
        *, attempt_id: str | None = None,
    ) -> bool:
        operation_id = self._run_cancellation_operation(run_uri)
        if operation_id is None:
            return attempt_id is not None and self._attempt_cancel_requested(run_uri, attempt_id)
        if self._action_resolution is not None:
            self._action_resolution.detach_graph(run_uri, operation_id)
        authority.install_cancellation_epoch(
            run_uri,
            CancellationEpochRequest(
                operation_id=operation_id,
                coordinator_id=self.coordinator_id,
                run_uri=run_uri,
                stage_names=tuple(stage_names),
            ),
        )
        return attempt_id is None or self._attempt_cancel_requested(run_uri, attempt_id)

    def _daemon_owner(self) -> LocalDaemon:
        if self.daemon is None:
            raise QueueServiceError("remote coordinator owner is unavailable")
        return self.daemon

    def remote_accept(self, assignment_id: str) -> str:
        """Advance one delivered, input-durable assignment through grant."""

        record = self._remote_assignment_record(assignment_id)
        authority = self._remote_authority(str(record["run_uri"]))
        state = self.coordinator.state(assignment_id)
        if state == "bound":
            self.coordinator.advance(
                assignment_id, expected="bound", next_state="accepted"
            )
        fence = authority.grant_prepared_attempt(
            str(record["run_uri"]),
            assignment_id=assignment_id,
            attempt_id=str(record["attempt_id"]),
        )
        state = self.coordinator.state(assignment_id)
        if state == "accepted":
            self.coordinator.advance(
                assignment_id, expected="accepted", next_state="granted"
            )
        return fence.fencing_token

    def remote_start_permit(self, assignment_id: str, *, fence: str) -> bool:
        """Fail closed when the exact run cancellation barrier is effective."""

        record = self._remote_assignment_record(assignment_id)
        authority = self._remote_authority(str(record["run_uri"]))
        if self._attempt_cancel_requested(str(record["run_uri"]), str(record["attempt_id"])):
            return False
        granted = authority.grant_prepared_attempt(
            str(record["run_uri"]),
            assignment_id=assignment_id,
            attempt_id=str(record["attempt_id"]),
        )
        if granted.fencing_token != fence:
            raise QueueConflictError("remote start permit fence conflicts")
        return True

    def remote_decline(
        self, assignment_id: str, *, reason_code: str | None = None
    ) -> None:
        """Release a pre-grant assignment after definitive physical decline."""

        record = self._remote_assignment_record(assignment_id)
        authority = self._remote_authority(str(record["run_uri"]))
        state = self.coordinator.state(assignment_id)
        if state == "released":
            if self.coordinator.read_decline_reason(assignment_id) != reason_code:
                raise QueueConflictError("remote decline reason replay conflicts")
            return
        if state != "bound":
            raise QueueConflictError("only a bound remote assignment can be declined")
        saved_reason = self.coordinator.read_decline_reason(assignment_id)
        if saved_reason is not None and saved_reason != reason_code:
            raise QueueConflictError("remote decline reason replay conflicts")
        if reason_code is not None:
            self.coordinator.record_event(
                assignment_id,
                1,
                f"{assignment_id}:definitive_decline",
                {"kind": "definitive_decline", "reason_code": reason_code},
            )
        authority.unbind_prepared_attempt(
            str(record["run_uri"]),
            assignment_id=assignment_id,
            attempt_id=str(record["attempt_id"]),
        )
        self.coordinator.release_unaccepted(assignment_id)

    def remote_started(
        self, assignment_id: str, *, fence: str, process_execution_id: str
    ) -> None:
        record = self._remote_assignment_record(assignment_id)
        authority = self._remote_authority(str(record["run_uri"]))
        granted = authority.grant_prepared_attempt(
            str(record["run_uri"]),
            assignment_id=assignment_id,
            attempt_id=str(record["attempt_id"]),
        )
        if granted.fencing_token != fence:
            raise QueueConflictError("remote execution fence conflicts")
        # A granted launch may create its process after cancellation wins the
        # authority epoch. Retain that physical start for containment without
        # attempting the now-forbidden logical transition to running.
        if not self._attempt_cancel_requested(
            str(record["run_uri"]), str(record["attempt_id"])
        ):
            authority.confirm_execution_started(str(record["run_uri"]), fence=granted)
        state = self.coordinator.state(assignment_id)
        if state == "granted":
            self.coordinator.advance(
                assignment_id, expected="granted", next_state="running"
            )
        self.coordinator.record_event(
            assignment_id,
            1,
            f"{assignment_id}:process-started",
            {"process_execution_id": process_execution_id},
        )

    def remote_event(
        self,
        assignment_id: str,
        *,
        sequence: int,
        event_id: str,
        payload: Mapping[str, PlainData],
    ) -> int:
        # Sequence 1 records a confirmed start or a proven no-start outcome.
        return (
            self.coordinator.record_event(
                assignment_id, sequence + 1, event_id, payload
            )
            - 1
        )

    def remote_publication_fence(self, assignment_id: str, *, fence: str) -> None:
        """Validate current authority ownership before retaining shared publication."""
        record = self._remote_assignment_record(assignment_id)
        authority = self._remote_authority(str(record["run_uri"]))
        granted = authority.grant_prepared_attempt(str(record["run_uri"]),
            assignment_id=assignment_id, attempt_id=str(record["attempt_id"]))
        if granted.fencing_token != fence:
            raise QueueConflictError("shared publication fence conflicts")

    def remote_commit(
        self,
        assignment_id: str,
        *,
        fence: str,
        report: _RemoteExecutionReport,
        outputs: Mapping[str, ArtifactRef],
    ) -> None:
        record = self._remote_assignment_record(assignment_id)
        authority = self._remote_authority(str(record["run_uri"]))
        granted = authority.grant_prepared_attempt(
            str(record["run_uri"]),
            assignment_id=assignment_id,
            attempt_id=str(record["attempt_id"]),
        )
        if granted.fencing_token != fence:
            raise QueueConflictError("remote terminal fence conflicts")
        if report.status is StageStatus.SUCCEEDED:
            authority.record_output_commit(
                str(record["run_uri"]),
                str(record["stage_name"]),
                attempt_id=str(record["attempt_id"]),
                fencing_token=fence,
                outputs=outputs,
                assignment_id=assignment_id,
            )
        else:
            authority.record_managed_attempt_terminal(
                str(record["run_uri"]),
                fence=granted,
                status=report.status,
                reason=LifecycleReason(
                    code=(
                        "early_stop"
                        if report.status is StageStatus.CANCELLED
                        and isinstance(
                            (report.executor_metadata or {}).get("lifecycle_reason"),
                            Mapping,
                        )
                        and cast(
                            Mapping[str, object],
                            (report.executor_metadata or {})["lifecycle_reason"],
                        ).get("code")
                        == "early_stop"
                        else "worker.remote_cancelled"
                        if report.status is StageStatus.CANCELLED
                        else "worker.remote_failed"
                    ),
                    detail={
                        "failure_type": report.failure_type,
                        "message": report.message,
                    },
                ),
            )
            if report.status is StageStatus.CANCELLED and (
                not record["start_permitted"] or report.process_created is False
            ):
                # An exact supervisor rejection can win after the permit reply.
                # That positive no-start result still owns the first event.
                self.coordinator.record_event(
                    assignment_id,
                    1,
                    f"{assignment_id}:start-prevented",
                    {"kind": "cancelled_before_start"},
                )
            elif (
                report.status is StageStatus.FAILED and report.process_created is False
            ):
                self.coordinator.record_event(
                    assignment_id,
                    1,
                    f"{assignment_id}:start-prevented",
                    {"kind": "failed_before_start"},
                )
        self._persist_remote_report_result(str(record["run_uri"]), report, outputs)
        state = self.coordinator.state(assignment_id)
        if state == "running":
            self.coordinator.advance(
                assignment_id, expected="running", next_state="terminal"
            )
        elif state == "granted":
            self.coordinator.advance(
                assignment_id, expected="granted", next_state="terminal"
            )
        state = self.coordinator.state(assignment_id)
        if state == "terminal":
            self.coordinator.advance(
                assignment_id,
                expected="terminal",
                next_state="logical_released",
            )

    def _persist_remote_report_result(
        self,
        run_uri: str,
        report: _RemoteExecutionReport,
        outputs: Mapping[str, ArtifactRef],
        *,
        container_metadata: Mapping[str, PlainData] | None = None,
        scheduler_metadata: Mapping[str, PlainData] | None = None,
    ) -> None:
        metadata: dict[str, PlainData] = {
            **dict(report.executor_metadata or {}),
            "process_created": report.process_created,
        }
        if scheduler_metadata is not None:
            metadata["scheduler"] = redact_executor_metadata(
                scheduler_metadata, public=True
            )
        if report.resource_controls is not None:
            metadata["resource_controls"] = [
                dict(item) for item in report.resource_controls
            ]
        if container_metadata is not None:
            metadata["container"] = dict(container_metadata)
        failure = (
            None if report.failure is None else replace(report.failure, run_uri=run_uri)
        )
        _persist_managed_result(
            self.run_store,
            StageWorkerResult(
                schema_version=1,
                run_uri=run_uri,
                stage_name=report.stage_name,
                attempt=report.attempt,
                status=report.status,
                started_at=report.started_at,
                finished_at=report.finished_at,
                executor_name=report.executor_name,
                outputs=outputs,
                failure=failure,
                exit_code=report.exit_code,
                executor_metadata=metadata,
            ),
        )

    def remote_release(self, assignment_id: str) -> None:
        state = self.coordinator.state(assignment_id)
        if state == "logical_released":
            self.coordinator.advance(
                assignment_id,
                expected="logical_released",
                next_state="released",
            )
        elif state != "released":
            raise QueueConflictError("remote assignment is not logically released")

    def remote_release_recovered(self, request: RecoverUnknownAssignment) -> None:
        """Release only the exact claim covered by a guarded recovery close."""

        if self.coordinator.state(request.assignment_id) == "released":
            return
        self.validate_session_replacement_recovery(request)
        try:
            self.coordinator.release_contained(request.assignment_id)
        except ManagedLocalError as exc:
            raise QueueConflictError(
                "contained remote assignment is not releasable"
            ) from exc

    def slurm_register(
        self,
        *,
        principal_id: str,
        credential_id: str | None,
        operation_id: str,
        request_digest: str,
        job_id: str,
        cluster: str | None,
        incarnation: str,
        capability: str,
    ) -> SlurmStageRecord:
        retained = self.slurm_assignments.read_operation(operation_id)
        profile = self._slurm_profile(
            retained.assignment.profile_id,
            retained.assignment.profile_configuration_fingerprint,
        )
        self._require_slurm_profile_principal(profile, principal_id, credential_id)
        if (
            retained.assignment.profile_id != profile.profile_id
            or retained.assignment.profile_descriptor != profile.descriptor
            or retained.assignment.profile_configuration_fingerprint
            != profile.configuration_fingerprint
            or retained.assignment.request_digest != request_digest
        ):
            raise QueueConflictError("SLURM bootstrap profile conflicts")
        # A rejected capability must not associate or conflict a scheduler
        # handle.  The assignment store owns proof, binding, consumption, and
        # replay in one transaction; only that proof can cross the submission
        # mutation boundary below.
        submission_before = self.slurm_submissions.read(operation_id)
        if submission_before.job_id is not None and (
            submission_before.job_id != job_id or submission_before.cluster != cluster
        ):
            raise QueueConflictError("SLURM bootstrap job handle conflicts")
        registered = self.slurm_assignments.register_bootstrap(
            operation_id,
            request_digest=request_digest,
            job_id=job_id,
            cluster=cluster,
            incarnation=incarnation,
            capability=capability,
            accepted_time=(
                self._daemon_owner()._accepted_snapshot()[0]
                if profile.job_private_file_provider.delivery_kind == "user_private_file_v1"
                else None
            ),
        )
        return registered

    def slurm_input_chunk(
        self,
        *,
        principal_id: str,
        credential_id: str | None,
        assignment_id: str,
        incarnation: str,
        transfer_id: str,
        offset: int,
    ) -> tuple[bytes, bool]:
        self._slurm_authorized_record(
            principal_id, credential_id, assignment_id, incarnation
        )
        return self.slurm_assignments.read_input_chunk(
            assignment_id, incarnation, transfer_id, offset
        )

    def slurm_inputs_ready(
        self,
        *,
        principal_id: str,
        credential_id: str | None,
        assignment_id: str,
        incarnation: str,
    ) -> bool:
        self._slurm_authorized_record(
            principal_id, credential_id, assignment_id, incarnation
        )
        return self.slurm_assignments.mark_input_ready(assignment_id, incarnation)

    def slurm_grant(
        self,
        *,
        principal_id: str,
        credential_id: str | None,
        assignment_id: str,
        incarnation: str,
    ) -> str:
        record = self._slurm_authorized_record(
            principal_id, credential_id, assignment_id, incarnation
        )
        if not record.input_ready:
            raise QueueConflictError("SLURM grant requires durable inputs")
        if record.fence is None and record.state != "accepted":
            raise QueueConflictError("SLURM grant requires a live accepted assignment")
        fence = record.fence
        if fence is None:
            with self.config.connect_database(self.config.control_database) as conn:
                conn.execute("BEGIN IMMEDIATE")
                current = self.slurm_assignments.read(assignment_id)
                if current.fence is None and current.state != "accepted":
                    raise QueueConflictError("SLURM grant requires a live accepted assignment")
                if action_attempt_cancelled(conn, record.assignment.run_uri, record.assignment.attempt_id):
                    raise QueueConflictError("SLURM assignment run is cancelling")
                authority = self._remote_authority(record.assignment.run_uri)
                granted = authority.grant_prepared_attempt(
                    record.assignment.run_uri,
                    assignment_id=assignment_id,
                    attempt_id=record.assignment.attempt_id,
                )
                fence = granted.fencing_token
                attach_action_fence(conn, record.assignment.run_uri, record.assignment.attempt_id, assignment_id, fence)
                self.slurm_assignments.mark_granted(assignment_id, incarnation, fence)
                conn.commit()
        from ._shared_staging_continuation import WIRE as staging_wire, finish_grant_continuation, requested
        if requested(record.delivery) or staging_wire in record.delivery.worker_metadata:
            # A grant reply can cause a container to bind this directory before
            # start permission. Finish the handoff before exposing that reply.
            with self._daemon_owner()._publication_guards.hold(assignment_id):
                def live_owner():
                    current = self._slurm_authorized_record(
                        principal_id, credential_id, assignment_id, incarnation,
                    )
                    if (current.delivery != record.delivery or current.fence != fence
                        or current.state != "granted" or current.start_consumed):
                        raise QueueConflictError("staging continuation grant is no longer live")
                    with self.config.connect_database(self.config.control_database) as conn:
                        if action_attempt_cancelled(conn, current.assignment.run_uri, current.assignment.attempt_id):
                            raise QueueConflictError("staging continuation grant is cancelled")
                    granted = self._remote_authority(current.assignment.run_uri).grant_prepared_attempt(
                        current.assignment.run_uri, assignment_id=assignment_id,
                        attempt_id=current.assignment.attempt_id,
                    )
                    if granted.fencing_token != fence:
                        raise QueueConflictError("staging continuation grant fence conflicts")
                    from ._shared_publication import identity
                    return identity(current.delivery, agent_id=current.assignment.agent_id, fence=fence)

                finish_grant_continuation(
                    record.delivery, self.config.coordinator_shared_roots,
                    agent_id=record.assignment.agent_id, fence=fence,
                    connection=lambda: self.config.connect_database(self.config.control_database),
                    require_live_owner=live_owner,
                )
        return fence

    def slurm_start_permit(
        self,
        *,
        principal_id: str,
        credential_id: str | None,
        assignment_id: str,
        incarnation: str,
        fence: str,
        request_id: str | None = None,
    ) -> bool:
        record = self._slurm_authorized_record(
            principal_id, credential_id, assignment_id, incarnation
        )
        if record.fence != fence or record.state not in {
            "granted",
            "running",
            "terminal",
            "logical_released",
            "released",
        }:
            raise QueueConflictError("SLURM start permit fence conflicts")
        with self.config.connect_database(self.config.control_database) as conn:
            conn.execute("BEGIN IMMEDIATE")
            if action_attempt_cancelled(conn, record.assignment.run_uri, record.assignment.attempt_id):
                conn.commit()
                return False
            if request_id is not None and record.state != "granted":
                conn.commit()
                return False
            from ._shared_staging_continuation import WIRE as staging_wire, requested, require_grant_continuation
            if requested(record.delivery) or staging_wire in record.delivery.worker_metadata:
                require_grant_continuation(
                    record.delivery, conn, agent_id=record.assignment.agent_id, fence=fence,
                )
            permitted = self.slurm_assignments.consume_start(assignment_id, request_id=request_id)
            conn.commit()
            return permitted

    def slurm_started(
        self,
        *,
        principal_id: str,
        credential_id: str | None,
        assignment_id: str,
        incarnation: str,
        fence: str,
        process_execution_id: str,
    ) -> None:
        _safe_identifier(process_execution_id, "SLURM process execution ID")
        record = self._slurm_authorized_record(
            principal_id, credential_id, assignment_id, incarnation
        )
        authority = self._remote_authority(record.assignment.run_uri)
        granted = authority.grant_prepared_attempt(
            record.assignment.run_uri,
            assignment_id=assignment_id,
            attempt_id=record.assignment.attempt_id,
        )
        if granted.fencing_token != fence:
            raise QueueConflictError("SLURM execution fence conflicts")
        authority.confirm_execution_started(record.assignment.run_uri, fence=granted)
        self.slurm_assignments.mark_running(
            assignment_id,
            incarnation,
            fence,
            process_execution_id,
        )

    def slurm_declare_report(
        self,
        *,
        principal_id: str,
        credential_id: str | None,
        assignment_id: str,
        incarnation: str,
        fence: str,
        report: _RemoteExecutionReport,
    ) -> None:
        self._slurm_authorized_record(
            principal_id, credential_id, assignment_id, incarnation
        )
        self.slurm_assignments.declare_report(assignment_id, incarnation, fence, report)

    def slurm_output_chunk(
        self,
        *,
        principal_id: str,
        credential_id: str | None,
        assignment_id: str,
        incarnation: str,
        transfer_id: str,
        offset: int,
        data: bytes,
        final: bool,
    ) -> int:
        self._slurm_authorized_record(
            principal_id, credential_id, assignment_id, incarnation
        )
        return self.slurm_assignments.write_output_chunk(
            assignment_id,
            incarnation,
            transfer_id,
            offset,
            data,
            final=final,
        )

    def slurm_commit_result(
        self,
        *,
        principal_id: str,
        credential_id: str | None,
        assignment_id: str,
        incarnation: str,
        fence: str,
    ) -> None:
        with self._daemon_owner()._publication_guards.hold(assignment_id):
            record = self._slurm_authorized_record(
                principal_id, credential_id, assignment_id, incarnation
            )
            self._slurm_finalize_record(record, fence)

    def _slurm_finalize_record(
        self, record: SlurmStageRecord, fence: str, *,
        _defer_publication: bool = False, _publication: _SlurmPublicationRequired | None = None,
    ) -> None:
        assignment_id = record.assignment.assignment_id
        incarnation = cast(str, record.bootstrap_incarnation)
        authority = self._remote_authority(record.assignment.run_uri)
        granted = authority.grant_prepared_attempt(
            record.assignment.run_uri,
            assignment_id=assignment_id,
            attempt_id=record.assignment.attempt_id,
        )
        if granted.fencing_token != fence:
            raise QueueConflictError("SLURM terminal fence conflicts")
        shared_outputs = None
        if record.report is not None and record.report.output_kind == "shared":
            from ._shared_publication import prepare_publication, accept_publication

            if _publication is not None:
                if not _publication.validates(self, record, fence):
                    raise QueueConflictError("SLURM publication context changed during verification")
                publication = _publication.prepared
            elif _defer_publication:
                if self.slurm_assignments.schema_version >= 5:
                    self.slurm_assignments.request_publication(assignment_id, incarnation, fence)
                raise _SlurmPublicationRequired(self, record, fence)
            else:
                publication = prepare_publication(
                    record.delivery, record.report, self.config.coordinator_shared_roots,
                    agent_id=record.assignment.agent_id, fence=fence,
                )
            # Verification may perform substantial storage IO. Reauthorize the
            # same attempt before publishing, including a concurrent cancellation.
            current = authority.grant_prepared_attempt(
                record.assignment.run_uri, assignment_id=assignment_id,
                attempt_id=record.assignment.attempt_id,
            )
            if current.fencing_token != fence:
                raise QueueConflictError("SLURM publication fence conflicts")
            assert publication is not None  # A prepared publication owns shared outputs.
            shared_outputs = accept_publication(publication)
        report, outputs = self.slurm_assignments.committed_result(
            assignment_id, incarnation, fence, shared_outputs=shared_outputs,
        )
        if report.status is StageStatus.SUCCEEDED:
            authority.record_output_commit(
                record.assignment.run_uri,
                record.assignment.stage_name,
                attempt_id=record.assignment.attempt_id,
                fencing_token=fence,
                outputs=outputs,
                assignment_id=assignment_id,
                supersedes_commit_id=cast(
                    str | None,
                    StageWorkerRequest.from_dict(
                        self.run_store.read_stage_worker_request(
                            record.assignment.run_uri,
                            record.assignment.stage_name,
                            attempt=record.assignment.attempt,
                        )
                    ).metadata.get("managed_output_predecessor"),
                ),
            )
        else:
            authority.record_managed_attempt_terminal(
                record.assignment.run_uri,
                fence=granted,
                status=report.status,
                reason=LifecycleReason(
                    code=(
                        "early_stop"
                        if report.status is StageStatus.CANCELLED
                        and isinstance(
                            (report.executor_metadata or {}).get("lifecycle_reason"),
                            Mapping,
                        )
                        and cast(
                            Mapping[str, object],
                            (report.executor_metadata or {})["lifecycle_reason"],
                        ).get("code")
                        == "early_stop"
                        else "worker.slurm_cancelled"
                        if report.status is StageStatus.CANCELLED
                        else "worker.slurm_failed"
                    ),
                    detail={
                        "failure_type": report.failure_type,
                        "message": report.message,
                    },
                ),
            )
        container_metadata = record.request.get("container_metadata")
        self._persist_remote_report_result(
            record.assignment.run_uri,
            report,
            outputs,
            scheduler_metadata={
                "mode": "ready",
                "job_id": record.job_id,
                "agent_id": record.assignment.agent_id,
                "agent_root_id": record.assignment.agent_root_id,
                "submission_operation_id": record.assignment.operation_id,
                "profile_id": record.assignment.profile_id,
                "profile_configuration_fingerprint": record.assignment.profile_configuration_fingerprint,
                "agent_evidence_accepted_at": record.agent_evidence_accepted_at,
                "observation": {
                    key: value
                    for key, value in self.slurm_submissions.read(
                        record.assignment.operation_id
                    )
                    .to_dict()
                    .items()
                    if key
                    in {"scheduler_state", "scheduler_source", "scheduler_observed_at"}
                },
                "input_ready": record.input_ready,
                "request": dict(record.request),
            },
            container_metadata=(
                cast(Mapping[str, PlainData], container_metadata)
                if isinstance(container_metadata, Mapping)
                else None
            ),
        )
        self.slurm_assignments.mark_terminal(assignment_id)
        self.slurm_assignments.complete_publication(assignment_id, incarnation, fence)

    def slurm_release(
        self,
        *,
        principal_id: str,
        credential_id: str | None,
        assignment_id: str,
        incarnation: str,
    ) -> None:
        self._slurm_authorized_record(
            principal_id, credential_id, assignment_id, incarnation
        )
        record = self.slurm_assignments.read(assignment_id)
        if record.state == "terminal":
            self.slurm_assignments.advance(
                assignment_id, expected="terminal", next_state="logical_released"
            )

    def _slurm_authorized_record(
        self,
        principal_id: str,
        credential_id: str | None,
        assignment_id: str,
        incarnation: str,
    ) -> SlurmStageRecord:
        record = self.slurm_assignments.read(assignment_id)
        profile = self._slurm_profile(
            record.assignment.profile_id,
            record.assignment.profile_configuration_fingerprint,
        )
        self._require_slurm_profile_principal(profile, principal_id, credential_id)
        if (
            record.assignment.profile_id != profile.profile_id
            or record.assignment.profile_descriptor != profile.descriptor
            or record.bootstrap_incarnation != incarnation
        ):
            raise QueueConflictError("SLURM bootstrap authorization conflicts")
        if record.terminal_observation is not None and record.terminal_observation.get("phase") == "bootstrap":
            raise QueueConflictError("SLURM bootstrap already failed before execution")
        return record

    def _slurm_profile_for_principal(
        self, principal_id: str, credential_id: str | None
    ) -> SlurmReadyStageProfile:
        profile = next(
            (
                item
                for item in (
                    *self._scheduling.active_slurm_profiles.values(),
                    *self._scheduling.retained_slurm_profiles.values(),
                )
                if item.bootstrap_principal_id == principal_id
                and item.credential_reference == credential_id
            ),
            None,
        )
        if profile is None:
            raise QueueServiceError("SLURM bootstrap principal is not authorized")
        return profile

    def _slurm_profile_for_credential(
        self, credential_id: str
    ) -> SlurmReadyStageProfile | None:
        return next(
            (
                item
                for item in (
                    *self._scheduling.active_slurm_profiles.values(),
                    *self._scheduling.retained_slurm_profiles.values(),
                )
                if item.credential_reference == credential_id
            ),
            None,
        )

    @staticmethod
    def _require_slurm_profile_principal(
        profile: SlurmReadyStageProfile,
        principal_id: str,
        credential_id: str | None,
    ) -> None:
        if (
            profile.bootstrap_principal_id != principal_id
            or profile.credential_reference != credential_id
        ):
            raise QueueServiceError("SLURM bootstrap principal is not authorized")

    def _remote_assignment_record(self, assignment_id: str) -> sqlite3.Row:
        with self.config.connect_database(self.config.control_database) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT * FROM remote_assignments WHERE assignment_id = ?",
                (assignment_id,),
            ).fetchone()
        if row is None:
            raise QueueConflictError("remote assignment is not retained")
        return row

    def _remote_authority(self, run_uri: str) -> _ScopedCoordinatorAuthority:
        store = self._authority_store(run_uri)
        return _ScopedCoordinatorAuthority(
            store,
            run_uri=run_uri,
            coordinator_id=self.coordinator_id,
            ordinary_mutation_frozen=self._ordinary_mutation_frozen,
        )

    def _authority_store(self, run_uri: str) -> CoordinatorAuthorityStore:
        """Open one configured coordinator/run authority, never SQLite directly."""

        return self._event_observers.authority(
            self._authority_for_run(run_uri), run_uri
        )

    def cancellation_epoch_receipt(self, run_uri: str, operation_id: str):
        """Read cancellation truth through the configured authority adapter."""

        return self._authority_store(run_uri).read_cancellation_epoch_receipt(
            run_uri, operation_id
        )

    def _ordinary_mutation_frozen(self, assignment_id: str) -> bool:
        daemon = self.daemon
        return (
            False
            if daemon is None
            else daemon._recovery_fences_ordinary_terminal(assignment_id)
        )

    def _action_attempt_needed(self, run_uri: str, attempt_id: str) -> bool:
        with self.config.connect_database(self.config.control_database) as conn:
            return action_attempt_needed(conn, run_uri, attempt_id)

    def _attempt_cancel_requested(self, run_uri: str, attempt_id: str) -> bool:
        with self.config.connect_database(self.config.control_database) as conn:
            return action_attempt_cancelled(conn, run_uri, attempt_id)

    def _run_cancellation_operation(self, run_uri: str) -> str | None:
        with self.config.connect_database(self.config.control_database) as conn:
            row = conn.execute(
                "SELECT cancellation_operation_id FROM managed_admissions "
                "WHERE run_uri = ?",
                (run_uri,),
            ).fetchone()
        if row is None or row[0] is None:
            return None
        return str(row[0])

    def _capacity_holding_coordinator_assignments(self) -> set[str]:
        """Return only coordinator states that can retain a physical claim.

        A released coordinator record is proven available.  Earlier logical
        states which have not reached agent acceptance do not yet own a physical
        claim.  Every remaining capacity-holding record must be matched by the
        agent's durable, exact claim rather than a fabricated placeholder.
        """
        if not self.config.execution_database.is_file():
            return set()
        try:
            with self.config.connect_database(self.config.execution_database) as conn:
                rows = conn.execute(
                    "SELECT assignment_id FROM coordinator_assignments "
                    "WHERE state IN ("
                    "'accepted', 'granted', 'running', 'unknown', "
                    "'terminal', 'logical_released'"
                    ")"
                )
                capacity_holding = {str(row[0]) for row in rows}
            remote_assignment_ids: set[str] = set()
            if self.config.control_database.is_file():
                with self.config.connect_database(self.config.control_database) as conn:
                    table = conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type = 'table' "
                        "AND name = 'remote_assignments'"
                    ).fetchone()
                    if table is not None:
                        remote_rows = conn.execute(
                            "SELECT assignment_id FROM remote_assignments"
                        )
                        remote_assignment_ids = {str(row[0]) for row in remote_rows}
        except sqlite3.DatabaseError as exc:
            raise QueueServiceError(
                "coordinator retained assignment state is unavailable"
            ) from exc
        return capacity_holding - remote_assignment_ids




def _cancelled_stage_attempts(snapshot: AuthoritativeRunSnapshot, stage_name: str) -> frozenset[str]:
    return frozenset(
        attempt.attempt_id for stage in snapshot.stages if stage.stage_name == stage_name
        for attempt in stage.attempts if attempt.status is StageStatus.CANCELLED
    )


def _safe_identifier(value: object, field: str) -> str:
    allowed = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_.:@+"
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 160
        or any(char not in allowed for char in value)
    ):
        raise QueueServiceError(f"{field} is invalid")
    return value


def _slurm_state_diagnostic(state: str) -> str | None:
    return {
        "reserved": "slurm_awaiting_authority_bind",
        "bound": "slurm_awaiting_submission",
        "submitting": "slurm_submission_unknown",
        "unknown": "slurm_submission_unknown",
        "conflict": "slurm_submission_conflict",
        "rejected": "slurm_submission_rejected",
        "accepted": "slurm_bootstrap_awaiting_registration",
        "granted": "slurm_bootstrap_awaiting_start",
        "running": "slurm_loom_result_awaiting_commit",
        "terminal": "slurm_result_committed",
        "logical_released": "slurm_release_awaiting_acknowledgement",
        "released": "slurm_released",
    }.get(state)


def _produced_outputs(
    snapshot: AuthoritativeRunSnapshot,
) -> dict[str, dict[str, ArtifactRef]]:
    return {
        stage.stage_name: {
            fact.artifact_name: fact.artifact for fact in stage.artifact_facts
        }
        for stage in snapshot.stages
        if stage.artifact_facts
    }


def _run_result_owner_view(
    config: LocalDaemonConfig,
    admission: LocalDaemonAdmission,
    *,
    snapshot: AuthoritativeRunSnapshot | None,
    authority_failure: Exception | None = None,
    clock: Callable[[], str],
) -> Mapping[str, PlainData]:
    """Project persisted failures and launch controls as one fail-closed view."""

    observed_at = clock()
    try:
        if snapshot is None:
            if authority_failure is None:
                raise QueueServiceError("failed-stage authority is unavailable")
            raise QueueServiceError(
                "failed-stage authority is unavailable"
            ) from authority_failure
        store = LocalRunStore(config.run_store_root)
        store.open_run(admission.run_uri)
        raw_plan = store.read_plan(admission.run_uri)
        if raw_plan is None:
            raise QueueServiceError("run-store plan is unavailable")
        plan = ExecutionPlan.from_dict(raw_plan)
        if plan.run_uri != admission.run_uri:
            raise QueueServiceError("run-store plan does not match admission")
        resolved_snapshot = store.read_config_snapshot(admission.run_uri, "resolved")
        if resolved_snapshot is None:
            raise QueueServiceError("run-store resolved pipeline is unavailable")
        resolved = read_configuration_json(resolved_snapshot, path="config/resolved.json")
        if not isinstance(resolved, Mapping) or "pipeline" not in resolved:
            raise QueueServiceError("run-store resolved pipeline is invalid")
        pipeline = parse_pipeline_config(resolved["pipeline"])
        if set(plan.stage_order) != set(pipeline.stage_names):
            raise QueueServiceError("run-store plan and pipeline disagree")

        failures: list[PlainData] = []
        controls: list[PlainData] = []
        failed_stage_count = 0
        stages = {stage.stage_name: stage for stage in snapshot.stages}
        for stage_name in plan.stage_order:
            stage = stages.get(stage_name)
            if (
                stage is not None
                and stage.status
                in {StageStatus.SUCCEEDED, StageStatus.FAILED, StageStatus.CANCELLED}
                and stage.attempts
            ):
                attempt = stage.attempts[-1].attempt
                result_payload = store.read_stage_worker_result(
                    admission.run_uri, stage_name, attempt=attempt
                )
                if result_payload is not None:
                    result = StageWorkerResult.from_dict(result_payload)
                    if (
                        result.run_uri != admission.run_uri
                        or result.stage_name != stage_name
                        or result.attempt != attempt
                    ):
                        raise QueueServiceError(
                            "persisted stage result conflicts with identity"
                        )
                    evidence = result.executor_metadata.get("resource_controls")
                    if evidence is not None:
                        controls.append(
                            {
                                "stage_name": stage_name,
                                "attempt": attempt,
                                "controls": evidence,
                            }
                        )
            if stage is None or stage.status is not StageStatus.FAILED:
                continue
            failed_stage_count += 1
            if not stage.attempts:
                raise QueueServiceError("failed stage has no authoritative attempt")
            persisted = store.read_stage_failure(admission.run_uri, stage_name)
            if persisted is None:
                raise QueueServiceError("failed stage has no persisted failure")
            failure = ExecutionFailure.from_dict(persisted)
            if (
                failure.run_uri != admission.run_uri
                or failure.stage_name != stage_name
                or failure.attempt != stage.attempts[-1].attempt
            ):
                raise QueueServiceError("persisted stage failure conflicts with status")
            failures.append(failure.to_dict())
        if (
            admission.state is LocalDaemonAdmissionState.FAILED
            and failed_stage_count == 0
        ):
            raise QueueServiceError("failed admission has no persisted failure")
    except Exception as exc:
        return {
            "owner": "run-store",
            "availability": "unavailable",
            "state": "unavailable",
            "observed_at": observed_at,
            "freshness": "unavailable",
            "diagnostic": "run_store_unavailable",
            "diagnostic_failure": project_diagnostic_failure(exc),
            "failures": [],
        }
    return {
        "owner": "run-store",
        "availability": "available",
        "state": "populated" if failures or controls else "empty",
        "observed_at": observed_at,
        "freshness": "current",
        "diagnostic": None,
        "diagnostic_failure": None,
        "failures": failures,
        **({"resource_controls": controls} if controls else {}),
    }


def build_local_daemon_owner_views(
    config: LocalDaemonConfig,
    admissions: tuple[LocalDaemonAdmission, ...],
    *,
    coordinator_id: str = "coordinator",
    agent_id: str | None = "agent",
    clock: Callable[[], str] = utc_timestamp,
    admission_revision: int = 0,
) -> tuple[Mapping[str, PlainData], ...]:
    """Join labelled owner snapshots without claiming cross-owner atomicity."""

    if not admissions:
        return ()
    run_uris = tuple(sorted({item.run_uri for item in admissions}))
    run_placeholders = ",".join("?" for _ in run_uris)
    stage_work_by_run: dict[str, list[dict[str, PlainData]]] = {}
    assignments_by_run: dict[str, list[dict[str, PlainData]]] = {}
    slurm_by_run: dict[str, list[dict[str, PlainData]]] = {}
    slurm_submission_by_operation: dict[str, dict[str, PlainData]] = {}
    agent_work_by_run: dict[str, list[dict[str, PlainData]]] = {}
    execution_available = False
    agent_available = False
    scheduling_revision: int | None = None
    assignment_revision: int | None = None
    agent_revision: int | None = None
    admission_observed_at = clock()
    try:
        with _connect_existing_sqlite(config.execution_database, sqlite_policy=config.sqlite_policy) as conn:
            conn.execute("BEGIN")
            _verify_owner_store_binding(
                conn, role="coordinator", stable_id=coordinator_id
            )
            revisions = {
                str(row[0]): int(row[1])
                for row in conn.execute(
                    "SELECT axis, revision FROM local_daemon_status_revisions"
                )
            }
            scheduling_revision = revisions["scheduling"]
            assignment_revision = revisions["assignment"]
            for (payload,) in conn.execute(
                "SELECT record_json FROM stage_work WHERE run_uri IN ("
                f"{run_placeholders}) ORDER BY stage_work_id",
                run_uris,
            ):
                record = StageWorkRecord.from_dict(json.loads(str(payload)))
                profiles = list(config.remote_profiles)
                if config.resident_worker_launch_profile is not None:
                    profiles.append(ResidentProfileDescriptor.from_dict(
                        config.resident_worker_launch_profile.descriptor
                    ))
                incompatible = (
                    record.scheduling_state.value == "ready"
                    and record.placement.route.kind is ExecutionRouteKind.MANAGED_AGENT
                    and not any(
                        _profile_satisfies_requirement(profile, record.execution_requirement)
                        for profile in profiles
                    )
                )
                stage_work_by_run.setdefault(record.run_uri, []).append(
                    {
                        "stage_work_id": record.stage_work_id,
                        "stage_name": record.stage_name,
                        "state": record.scheduling_state.value,
                        "projection_revision": record.projection_revision,
                        "diagnostic": "incompatible_profile" if incompatible
                        else record.scheduling_diagnostics.get("code"),
                    }
                )
            for row in conn.execute(
                "SELECT assignment_id, identity_json, run_uri, stage_work_id, state, "
                "agent_id, session_id, offer_id, claim_id, receipt_json "
                "FROM coordinator_assignments "
                f"WHERE run_uri IN ({run_placeholders}) ORDER BY assignment_id",
                run_uris,
            ):
                assignment = _assignment_from_dict(json.loads(str(row[1])))
                if (
                    assignment.assignment_id != str(row[0])
                    or assignment.run_uri != str(row[2])
                    or assignment.stage_work_id != str(row[3])
                    or assignment.agent_id != str(row[5])
                    or assignment.session_id != str(row[6])
                    or assignment.offer_id != str(row[7])
                    or assignment.claim_id != str(row[8])
                ):
                    raise QueueServiceError(
                        "coordinator assignment identity conflicts with its index"
                    )
                assignments_by_run.setdefault(str(row[2]), []).append(
                    {
                        "assignment_id": str(row[0]),
                        "target": "managed_agent",
                        "state": str(row[4]),
                        "run_uri": assignment.run_uri,
                        "stage_work_id": assignment.stage_work_id,
                        "stage_name": assignment.stage_name,
                        "attempt": assignment.attempt,
                        "agent_id": assignment.agent_id,
                        "session_id": str(row[6]),
                        "offer_id": str(row[7]),
                        "claim_id": str(row[8]),
                        "decline_reason_code": _read_decline_reason(
                            conn, "coordinator_events", assignment.assignment_id
                        ),
                        "receipt_digest": hashlib.sha256(
                            str(row[9]).encode("utf-8")
                        ).hexdigest(),
                    }
                )
            for operation_id, value_json in conn.execute(
                "SELECT operation_id, value_json FROM ready_stage_submissions "
                "WHERE operation_id IN (SELECT operation_id FROM "
                "slurm_stage_assignments WHERE run_uri IN ("
                f"{run_placeholders}))",
                run_uris,
            ):
                submission = SlurmReadyStageSubmission.from_dict(
                    json.loads(str(value_json))
                )
                slurm_submission_by_operation[str(operation_id)] = {
                    "dispatch_state": submission.state.value,
                    "scheduler_state": submission.scheduler_state,
                    "scheduler_source": submission.scheduler_source,
                    "scheduler_observed_at": submission.scheduler_observed_at,
                    "conflicting_handles": [
                        {"job_id": job_id, "cluster": cluster}
                        for job_id, cluster in submission.conflicting_handles
                    ],
                    "cancel_requested": submission.cancel_requested,
                }
            for row in conn.execute(
                "SELECT assignment_id, run_uri, state, profile_id, operation_id, "
                "job_id, cluster, bootstrap_incarnation, input_ready, fence, "
                "process_execution_id, report_json, identity_json FROM slurm_stage_assignments "
                f"WHERE run_uri IN ({run_placeholders}) ORDER BY assignment_id",
                run_uris,
            ):
                report_status: str | None = None
                if row[11] is not None:
                    report = json.loads(str(row[11]))
                    if isinstance(report, Mapping) and isinstance(
                        report.get("status"), str
                    ):
                        report_status = cast(str, report["status"])
                slurm_by_run.setdefault(str(row[1]), []).append(
                    {
                        "assignment_id": str(row[0]),
                        "target": "slurm",
                        "agent_id": json.loads(str(row[12]))["agent_id"],
                        "agent_root_id": json.loads(str(row[12]))["agent_root_id"],
                        "state": str(row[2]),
                        "profile_id": str(row[3]),
                        "operation_id": str(row[4]),
                        "job_id": None if row[5] is None else str(row[5]),
                        "cluster": None if row[6] is None else str(row[6]),
                        "bootstrap_registered": row[7] is not None,
                        "input_ready": bool(row[8]),
                        "fence_bound": row[9] is not None,
                        "process_execution_id": (
                            None if row[10] is None else str(row[10])
                        ),
                        "loom_result_status": report_status,
                        "diagnostic": _slurm_state_diagnostic(str(row[2])),
                        "submission": slurm_submission_by_operation.get(
                            str(row[4]),
                            {
                                "dispatch_state": "unavailable",
                                "scheduler_state": None,
                                "scheduler_source": None,
                                "scheduler_observed_at": None,
                                "conflicting_handles": [],
                                "cancel_requested": False,
                            },
                        ),
                    }
                )
            execution_available = True
    except Exception:  # corrupt owner data is unavailable, never partial healthy work
        stage_work_by_run.clear()
        assignments_by_run.clear()
        slurm_by_run.clear()
        slurm_submission_by_operation.clear()
        scheduling_revision = None
        assignment_revision = None
        execution_available = False
    execution_observed_at = clock()
    if config.agent_root is not None and agent_id is not None:
        try:
            with _connect_existing_sqlite(config.agent_journal, sqlite_policy=config.sqlite_policy) as conn:
                conn.execute("BEGIN")
                _verify_owner_store_binding(
                    conn, role="local-agent", stable_id=agent_id
                )
                revision_row = conn.execute(
                    "SELECT revision FROM local_daemon_status_revision"
                ).fetchone()
                if revision_row is None:
                    raise sqlite3.DatabaseError("agent status revision is missing")
                agent_revision = int(revision_row[0])
                assignment_ids = tuple(
                    sorted(
                        {
                            cast(str, item["assignment_id"])
                            for values in assignments_by_run.values()
                            for item in values
                        }
                    )
                )
                assignment_placeholders = ",".join("?" for _ in assignment_ids)
                rows = (
                    ()
                    if not assignment_ids
                    else conn.execute(
                        "SELECT assignment_id, identity_json, state, "
                        "process_execution_id, grant_fence, availability_revision "
                        "FROM assignments WHERE assignment_id IN ("
                        f"{assignment_placeholders}) ORDER BY assignment_id",
                        assignment_ids,
                    )
                )
                for row in rows:
                    assignment = _assignment_from_dict(json.loads(str(row[1])))
                    if assignment.assignment_id != str(row[0]):
                        raise QueueServiceError(
                            "agent assignment identity conflicts with its index"
                        )
                    run_uri = assignment.run_uri
                    agent_work_by_run.setdefault(run_uri, []).append(
                        {
                            "assignment_id": str(row[0]),
                            "state": str(row[2]),
                            "process_execution_id": (
                                None if row[3] is None else str(row[3])
                            ),
                            "execution_fence": (
                                None if row[4] is None else str(row[4])
                            ),
                            "availability_revision": (
                                None if row[5] is None else str(row[5])
                            ),
                        }
                    )
                agent_available = True
        except Exception:
            agent_work_by_run.clear()
            agent_revision = None
            agent_available = False
    agent_observed_at = clock()

    views: list[Mapping[str, PlainData]] = []
    for admission in admissions:
        authority_view: dict[str, PlainData]
        authority_observed_at = clock()
        snapshot: AuthoritativeRunSnapshot | None = None
        authority_failure: Exception | None = None
        cancellation_receipt: dict[str, PlainData] | None = None
        try:
            factory = config.coordinator_authority_factory
            if factory is None:
                raise QueueServiceError("coordinator authority factory is unavailable")
            authority = factory(admission.run_uri)
            snapshot = authority.open_run(admission.run_uri)
            if admission.cancellation_operation_id is not None:
                receipt = authority.read_cancellation_epoch_receipt(
                    admission.run_uri, admission.cancellation_operation_id
                )
                cancellation_receipt = None if receipt is None else receipt.to_dict()
        except Exception as exc:
            authority_failure = exc
            authority_view = {
                "owner": "per-run-authority",
                "availability": "unavailable",
                "state": "unavailable",
                "diagnostic": "authority_unavailable",
                "observed_at": authority_observed_at,
                "freshness": "unavailable",
            }
        else:
            authority_view = {
                "owner": "per-run-authority",
                "availability": "available",
                "state": snapshot.status.value,
                "observed_at": authority_observed_at,
                "revision": snapshot.revision.to_dict(),
                "stages": {
                    stage.stage_name: stage.status.value for stage in snapshot.stages
                },
                "artifacts": {
                    f"{stage.stage_name}.{fact.artifact_name}": fact.artifact.to_dict()
                    for stage in snapshot.stages
                    for fact in stage.artifact_facts
                },
                "stage_reasons": {
                    stage.stage_name: stage.reason.to_dict()
                    for stage in snapshot.stages
                    if stage.reason is not None
                },
                "attempts": [
                    {
                        "stage_name": stage.stage_name,
                        "attempt": attempt.attempt,
                        "attempt_id": attempt.attempt_id,
                        "state": attempt.status.value,
                        "revision": attempt.revision.to_dict(),
                    }
                    for stage in snapshot.stages
                    for attempt in stage.attempts
                ],
                "freshness": "current",
            }
        run_result_view = _run_result_owner_view(
            config,
            admission,
            snapshot=snapshot,
            authority_failure=authority_failure,
            clock=clock,
        )
        view = ensure_plain_data(
            {
                "queue_item_id": admission.queue_item_id,
                "run_uri": admission.run_uri,
                "admission": {
                    "owner": "coordinator",
                    "availability": "available",
                    "state": admission.state.value,
                    "accepted_at": admission.accepted_at,
                    "intent_digest": admission.intent_digest,
                    "authority_operation_id": admission.authority_operation_id,
                    "revision": admission_revision,
                    "observed_at": admission_observed_at,
                    "freshness": "current",
                },
                "authority": authority_view,
                "run_result": run_result_view,
                "scheduling": {
                    "owner": "coordinator-stage-work",
                    "availability": "available"
                    if execution_available
                    else "unavailable",
                    "state": (
                        "unavailable"
                        if not execution_available
                        else "populated"
                        if stage_work_by_run.get(admission.run_uri)
                        else "empty"
                    ),
                    "revision": scheduling_revision,
                    "observed_at": execution_observed_at,
                    "freshness": ("current" if execution_available else "unavailable"),
                    "diagnostic": None
                    if execution_available
                    else "execution_store_unavailable",
                    "work": stage_work_by_run.get(admission.run_uri, []),
                },
                "assignment": {
                    "owner": "coordinator-assignments",
                    "availability": "available"
                    if execution_available
                    else "unavailable",
                    "state": (
                        "unavailable"
                        if not execution_available
                        else "populated"
                        if assignments_by_run.get(admission.run_uri)
                        else "empty"
                    ),
                    "revision": assignment_revision,
                    "observed_at": execution_observed_at,
                    "freshness": ("current" if execution_available else "unavailable"),
                    "diagnostic": None
                    if execution_available
                    else "execution_store_unavailable",
                    "assignments": assignments_by_run.get(admission.run_uri, []),
                },
                "slurm": {
                    "owner": "coordinator-slurm",
                    "availability": (
                        "available" if execution_available else "unavailable"
                    ),
                    "state": (
                        "unavailable"
                        if not execution_available
                        else "populated"
                        if slurm_by_run.get(admission.run_uri)
                        else "empty"
                    ),
                    "revision": assignment_revision,
                    "observed_at": execution_observed_at,
                    "freshness": ("current" if execution_available else "unavailable"),
                    "diagnostic": (
                        None if execution_available else "execution_store_unavailable"
                    ),
                    "assignments": slurm_by_run.get(admission.run_uri, []),
                },
                "execution": {
                    "owner": "local-agent",
                    "availability": "available" if agent_available else "unavailable",
                    "state": (
                        "unavailable"
                        if not agent_available
                        else "populated"
                        if agent_work_by_run.get(admission.run_uri)
                        else "empty"
                    ),
                    "revision": agent_revision,
                    "observed_at": agent_observed_at,
                    "freshness": "current" if agent_available else "unavailable",
                    "diagnostic": None
                    if agent_available
                    else "agent_journal_unavailable",
                    "journal": agent_work_by_run.get(admission.run_uri, []),
                },
                "cancellation": {
                    "owner": "coordinator-and-per-run-authority",
                    "availability": authority_view["availability"],
                    "state": (
                        "requested_degraded"
                        if authority_view["availability"] == "unavailable"
                        and admission.cancellation_operation_id is not None
                        else "terminal"
                        if admission.state is LocalDaemonAdmissionState.CANCELLED
                        else "terminal_prevailed"
                        if admission.cancellation_operation_id is not None
                        and admission.state
                        in {
                            LocalDaemonAdmissionState.SUCCEEDED,
                            LocalDaemonAdmissionState.FAILED,
                        }
                        else "settling"
                        if admission.state is LocalDaemonAdmissionState.CANCELLING
                        else "effective"
                        if cancellation_receipt is not None
                        else "requested"
                        if admission.cancellation_operation_id is not None
                        else "not_requested"
                    ),
                    "requested": admission.cancellation_operation_id is not None,
                    "operation_id": admission.cancellation_operation_id,
                    "principal": admission.cancellation_principal_id,
                    "effective": cancellation_receipt is not None,
                    "settling": admission.state is LocalDaemonAdmissionState.CANCELLING,
                    "terminal": admission.state
                    in {
                        LocalDaemonAdmissionState.CANCELLED,
                        LocalDaemonAdmissionState.SUCCEEDED,
                        LocalDaemonAdmissionState.FAILED,
                    },
                    "receipt": cancellation_receipt,
                    "observed_at": authority_observed_at,
                    "freshness": (
                        "current"
                        if authority_view["availability"] == "available"
                        else "unavailable"
                    ),
                },
                "service": {
                    "owner": "local-daemon",
                    "availability": (
                        "available"
                        if (
                            execution_available
                            and agent_available
                            and authority_view["availability"] == "available"
                        )
                        else "unavailable"
                    ),
                    "state": (
                        "healthy"
                        if (
                            execution_available
                            and agent_available
                            and authority_view["availability"] == "available"
                        )
                        else "degraded"
                    ),
                    "diagnostic": (
                        None
                        if (
                            execution_available
                            and agent_available
                            and authority_view["availability"] == "available"
                        )
                        else "owner_status_unavailable"
                    ),
                    "revision": {
                        "admission": admission_revision,
                        "scheduling": scheduling_revision,
                        "assignment": assignment_revision,
                        "execution": agent_revision,
                    },
                    "observed_at": clock(),
                    "freshness": (
                        "current"
                        if (
                            execution_available
                            and agent_available
                            and authority_view["availability"] == "available"
                        )
                        else "unavailable"
                    ),
                },
            },
            path="local_daemon_status.runs",
        )
        if not isinstance(view, dict):
            raise AssertionError("local daemon owner view must be a mapping")
        views.append(view)
    return tuple(views)


__all__ = [
    "LocalDaemonExecution",
    "LocalDaemonExecutionOutcome",
    "ManagedLocalIntent",
    "load_managed_local_intent",
    "build_local_daemon_owner_views",
]
