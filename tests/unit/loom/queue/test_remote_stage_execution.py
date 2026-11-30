from __future__ import annotations

from collections.abc import Mapping
import hashlib
from dataclasses import replace
import json
from pathlib import Path
import pickle
import sqlite3
import sys
from typing import Any, cast

import pytest

import loom.queue._remote_stage_execution as remote_stage_execution
import loom.queue.agent_sessions as agent_sessions
from loom.artifacts import ArtifactRef
from loom.fingerprints import hash_mapping
from loom.pipeline.execution.models import (
    EXECUTION_FAILURE_SCHEMA_VERSION,
    ExecutionFailure,
    STAGE_WORKER_REQUEST_SCHEMA_VERSION,
    StageWorkerRequest,
    StageWorkerResult,
)
from loom.pipeline.planning import StageFingerprintPayload, StageFingerprintRecord
from loom.pipeline.status import StageStatus
from loom.queue import (
    LocalDaemon,
    LocalDaemonConfig,
    LocalDaemonPrincipal,
    LocalDaemonRole,
    ResidentWorkerLaunchProfile,
)
from loom.queue.agent_sessions import (
    AgentOffer,
    AgentProviderDescriptor,
    AgentPolicyConfig,
    AgentPrincipalPolicy,
    AgentRegistration,
    AgentSessionService,
    AgentTransferAuthorizationStaleError,
    _target_remote_delivery,
)
from loom.queue.agent_session_transport import _RemoteAgentJournal
from loom.queue._agent_process_supervisor import ResidentWorkerLaunch, _launch_value
from loom.queue._remote_stage_execution import (
    REGULAR_FILE_RELAY_CAPABILITY,
    REMOTE_EXECUTION_CAPABILITY,
    TRANSFER_CHUNK_BYTES,
    MAX_TRANSFER_BYTES,
    ResidentExecutionProfile,
    ResidentProfileDescriptor,
    _ResidentAssignmentBundle,
    _RemoteArtifact,
    _ResidentAssignmentWorkspace,
    _RemoteExecutionReport,
    _RemoteOutputArtifact,
)
from loom.queue.errors import QueueConflictError, QueueServiceError
from loom.queue.preparation import (
    PREPARATION_STAGE_TARGET,
    PreparationChildInput,
    SharedInputReceipt,
)
from loom.scheduling import (
    CapacityAtom,
    ExactQuantity,
    ResourceClaim,
    ResourceClaimContractDescriptor,
    SchedulingComponentDescriptor,
)
from loom.serialization import PlainData, thaw_plain_data


def _provider_descriptors(*kinds: str) -> tuple[SchedulingComponentDescriptor, ...]:
    return tuple(
        SchedulingComponentDescriptor(
            kind, 1, "1", f"test-{kind}-provider", f"{kind}-configuration"
        )
        for kind in sorted(kinds)
    )


def _agent_provider_descriptors(*kinds: str) -> tuple[AgentProviderDescriptor, ...]:
    return tuple(
        AgentProviderDescriptor(
            descriptor,
            (
                ResourceClaimContractDescriptor(
                    descriptor.kind, 1, f"builtin-{descriptor.kind}-claim-v1"
                ),
            ),
        )
        for descriptor in _provider_descriptors(*kinds)
    )


def _profile(tmp_path: Path) -> ResidentExecutionProfile:
    project_root = tmp_path / "resident-project"
    project_root.mkdir(exist_ok=True)
    return ResidentExecutionProfile(
        ResidentProfileDescriptor(
            "profile-1", "revision-1", "project-1", "env-1", "executor-1"
        ),
        project_root,
        Path(sys.executable),
    )


def test_preparation_profile_preserves_its_binding_across_process_serialization(
    tmp_path: Path,
) -> None:
    roots = {"projects": tmp_path / "snapshots"}
    profile = replace(_profile(tmp_path), preparation_shared_roots=roots)
    retained_launch = profile.launch_profile
    roots["projects"] = tmp_path / "different-snapshots"

    received = pickle.loads(pickle.dumps(profile))
    assert received == profile
    assert received.launch_profile == retained_launch
    assert received.preparation_shared_roots == {"projects": tmp_path / "snapshots"}


def _request(
    profile: ResidentExecutionProfile,
    *,
    stage_config: dict[str, PlainData] | None = None,
    input_binding_state: str = "current",
    fingerprint_schema: int = 2,
    input_metadata: Mapping[str, PlainData] | None = None,
) -> _ResidentAssignmentBundle:
    worker = StageWorkerRequest(
        STAGE_WORKER_REQUEST_SCHEMA_VERSION,
        "run-opaque-1",
        "build",
        1,
        "2020-01-01T00:00:00Z",
        "local",
        {"source": ArtifactRef("source", "file:///coordinator/private", "bytes",
                               metadata=input_metadata or {})},
        StageFingerprintRecord.create(
            algorithm="sha256",
            payload=StageFingerprintPayload(
                schema_version=fingerprint_schema,
                policy_name="loom.stage.semantic",
                policy_version=fingerprint_schema,
                stage_name="build",
                factory_target="pkg.Stage",
                factory_init={},
                stage_config={} if stage_config is None else stage_config,
                fingerprint_fields={},
                declared_inputs={"source": "seed.data"},
                bound_inputs={},
                declared_outputs={
                    "result": {
                        "artifact_type": "bytes",
                        "codec_key": None,
                        "schema_version": 1,
                        "metadata": {},
                    }
                },
                python_version="3.12",
                loom_version="test",
                git={},
                dependencies={},
                extra={},
            ),
            inputs_summary={"stage_name": "build"},
        ),
        "/coordinator/stdout",
        "/coordinator/stderr",
        "/coordinator/trace",
        "/coordinator/result",
        {
            "stage_id": "build",
            "executor": "local",
            "resources": {"entries": {}},
            "resource_policy": {"account_for": "all", "enforce": []},
            "resource_selection": {"account_for": [], "enforce": []},
        },
    )
    from loom.pipeline.stores.input_lineage import AttemptInputBinding, binding_evidence
    retained = (AttemptInputBinding("source", "seed", "data", worker.inputs["source"], None, "external"),)
    worker = replace(worker, metadata={"attempt_input_bindings": [b.to_dict() for b in retained], "attempt_input_evidence": binding_evidence(retained)})
    if input_binding_state != "current":
        metadata = dict(worker.metadata)
        if input_binding_state == "absent":
            del metadata["attempt_input_bindings"]
        else:
            assert input_binding_state == "null"
            metadata["attempt_input_bindings"] = None
        worker = replace(worker, metadata=metadata)
    data = b"input"
    atom = CapacityAtom(
        "cpu", "agent-1:cpu", ExactQuantity(1), "count", ExactQuantity(1)
    )
    claim = ResourceClaim(
        "cpu",
        ResourceClaimContractDescriptor("cpu", 1, "loom.cpu.claim.v1"),
        (atom,),
        1,
    )
    return _ResidentAssignmentBundle.from_worker_request(
        assignment_id="assignment-1",
        stage_work_id="stage-work-1",
        attempt_id="attempt-1",
        offer_id="offer-1",
        claim_id="claim-1",
        worker_request=worker,
        profile=profile.descriptor,
        inputs=(
            _RemoteArtifact(
                "input-1",
                "source",
                hashlib.sha256(data).hexdigest(),
                len(data),
                "seed.data",
                "bytes",
                metadata=input_metadata or {},
            ),
        ),
        declared_outputs=("result",),
        claims=(claim,),
        provider_descriptors=_provider_descriptors("cpu"),
    )


@pytest.mark.parametrize("input_binding_state", ["absent", "null"])
def test_resident_handoff_refuses_unknown_input_bindings(tmp_path, input_binding_state):
    with pytest.raises(ValueError, match="requires retained input bindings"):
        _request(_profile(tmp_path), input_binding_state=input_binding_state)


def test_remote_request_excludes_coordinator_paths_and_derives_agent_paths(
    tmp_path: Path,
) -> None:
    profile = _profile(tmp_path)
    request = _request(profile)
    payload = request.to_dict()
    assert "/coordinator" not in str(payload)
    assert str(profile.project_root) not in str(payload)
    workspace = _ResidentAssignmentWorkspace(tmp_path, request.assignment_id)
    workspace.persist_request(request, profile)
    workspace.stage_input("input-1", b"input")
    workspace.accept()
    worker = workspace.worker_request()
    assert worker.run_uri == "loom-agent:assignment-1"
    assert str(tmp_path / "assignments" / "assignment-1") in worker.stdout_path
    assert "/coordinator" not in worker.stdout_path
    assert worker.metadata["attempt_input_evidence"] == request.worker_metadata["attempt_input_evidence"]
    assert "attempt_input_bindings" not in worker.metadata


def test_remote_workspace_rejects_parent_directory_identity(tmp_path: Path) -> None:
    with pytest.raises(QueueServiceError, match="assignment_id is invalid"):
        _ResidentAssignmentWorkspace(tmp_path, "..")


def _workspace_bytes(root: Path):
    return {
        path.relative_to(root).as_posix(): (
            path.stat().st_mode, path.stat().st_mtime_ns,
            path.read_bytes() if path.is_file() else None,
        )
        for path in (root, *root.rglob("*"))
    }


def test_resident_workspace_refuses_retired_layout_without_initializing(tmp_path):
    root = tmp_path / "assignments" / "retained"
    root.mkdir(parents=True, mode=0o750)
    # The real pre-#247 producer used remote.sqlite, including after #246 added
    # supervisor_launch_json. Current code must not initialize a parallel store.
    with sqlite3.connect(root / "remote.sqlite") as conn:
        conn.executescript("""
            CREATE TABLE request (
                singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
                value_json TEXT NOT NULL, state TEXT NOT NULL, fence TEXT,
                process_execution_id TEXT, process_id INTEGER,
                supervisor_launch_json TEXT, result_json TEXT);
            CREATE TABLE transfers (
                transfer_id TEXT PRIMARY KEY, logical_name TEXT NOT NULL,
                digest TEXT NOT NULL, size_bytes INTEGER NOT NULL,
                direction TEXT NOT NULL, received_bytes INTEGER NOT NULL DEFAULT 0,
                finalized INTEGER NOT NULL DEFAULT 0, descriptor_json TEXT);
            CREATE TABLE events (
                sequence INTEGER PRIMARY KEY, event_id TEXT UNIQUE NOT NULL,
                payload_json TEXT NOT NULL, acknowledged INTEGER NOT NULL DEFAULT 0);
        """)
    before = _workspace_bytes(root)
    for read in (
        lambda: _ResidentAssignmentWorkspace(tmp_path, "retained"),
        lambda: _ResidentAssignmentWorkspace.read_request(root),
        lambda: _ResidentAssignmentWorkspace.read_supervisor_launch_json(tmp_path, "retained"),
    ):
        with pytest.raises(QueueServiceError, match="workspace layout is unsupported"):
            read()
        assert _workspace_bytes(root) == before


@pytest.mark.parametrize("journal_mode", ["delete", "wal"])
def test_resident_workspace_refuses_incomplete_schema_without_repair(tmp_path, journal_mode):
    root = tmp_path / "assignments" / "incomplete"
    root.mkdir(parents=True, mode=0o750)
    # Before this cutover executescript committed each CREATE separately. An
    # interruption after the request table left this incomplete native store.
    conn = sqlite3.connect(root / "resident.sqlite")
    try:
        conn.execute(f"PRAGMA journal_mode={journal_mode}")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute("""CREATE TABLE request (
            singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
            value_json TEXT NOT NULL, state TEXT NOT NULL, fence TEXT,
            process_execution_id TEXT, process_id INTEGER,
            supervisor_launch_json TEXT, result_json TEXT)""")
        conn.commit()
        before = _workspace_bytes(root)
        for read in (
            lambda: _ResidentAssignmentWorkspace(tmp_path, "incomplete"),
            lambda: _ResidentAssignmentWorkspace.read_request(root),
            lambda: _ResidentAssignmentWorkspace.read_supervisor_launch_json(tmp_path, "incomplete"),
        ):
            with pytest.raises(QueueServiceError, match="workspace schema is unsupported"):
                read()
            assert _workspace_bytes(root) == before
        assert [row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )] == ["request"]
    finally:
        conn.close()


def test_resident_workspace_current_reopen_preserves_retained_work(tmp_path):
    profile = _profile(tmp_path)
    request = _request(profile)
    workspace = _ResidentAssignmentWorkspace(tmp_path, request.assignment_id)
    workspace.persist_request(request, profile)
    workspace.stage_input("input-1", b"input")
    workspace.accept()
    workspace.grant("retained-fence")
    before = _workspace_bytes(workspace.root)
    reopened = _ResidentAssignmentWorkspace(tmp_path, request.assignment_id)
    assert reopened.state() == "GRANTED"
    assert reopened.request() == request
    assert reopened.input_path("source").read_bytes() == b"input"
    assert _ResidentAssignmentWorkspace.read_request(workspace.root) == request
    assert _ResidentAssignmentWorkspace.read_supervisor_launch_json(
        tmp_path, request.assignment_id
    ) is None
    assert _workspace_bytes(workspace.root) == before


def test_resident_workspace_retains_policy_for_worker_reopen(tmp_path):
    from loom._sqlite_policy import SQLitePolicy
    policy = SQLitePolicy("delete", "extra", 1234)
    profile = _profile(tmp_path)
    request = _request(profile)
    workspace = _ResidentAssignmentWorkspace(
        tmp_path, request.assignment_id, sqlite_policy=policy, durable_files="strict",
        _allow_initialize=True,
    )
    workspace.persist_request(request, profile)
    before = _workspace_bytes(workspace.root)
    # The execution-only worker reopens the retained workspace without access
    # to the parent's role configuration or its authority-host restriction.
    reopened = _ResidentAssignmentWorkspace(
        tmp_path, request.assignment_id, _allow_initialize=False,
    )
    assert reopened.request() == request
    assert reopened.durable_files == "strict"
    with reopened._connect() as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 3
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 1234
    assert _workspace_bytes(workspace.root) == before
    with pytest.raises(QueueConflictError, match="storage policy conflicts"):
        _ResidentAssignmentWorkspace(
            tmp_path, request.assignment_id,
            sqlite_policy=SQLitePolicy("delete", "full"),
        )


def test_resident_explicit_policy_requires_initialization_and_existing_state(tmp_path):
    import sqlite3
    from loom._sqlite_policy import SQLitePolicy
    policy = SQLitePolicy("delete", "extra")
    with pytest.raises(QueueServiceError, match="workspace is missing"):
        _ResidentAssignmentWorkspace(tmp_path, "missing", sqlite_policy=policy)
    assert not (tmp_path / "assignments").exists()
    workspace = _ResidentAssignmentWorkspace(
        tmp_path, "fresh", sqlite_policy=policy, _allow_initialize=True,
    )
    workspace._db.unlink()
    with pytest.raises(sqlite3.OperationalError):
        workspace.has_request()
    assert not workspace._db.exists()


def test_resident_storage_policy_cannot_silently_adopt_legacy_workspace(tmp_path):
    from loom._sqlite_policy import SQLitePolicy
    workspace = _ResidentAssignmentWorkspace(tmp_path, "legacy")
    before = _workspace_bytes(workspace.root)
    with pytest.raises(QueueConflictError, match="storage policy conflicts"):
        _ResidentAssignmentWorkspace(
            tmp_path, "legacy", sqlite_policy=SQLitePolicy("delete", "extra"),
            _allow_initialize=True,
        )
    assert _workspace_bytes(workspace.root) == before


def test_delivered_poll_atomically_retains_an_unresolved_assignment(
    tmp_path: Path,
) -> None:
    agent_root = tmp_path / "agent"
    LocalDaemon.initialize_agent_root(agent_root)
    request = _request(_profile(tmp_path))
    poll_request = {
        "session_id": "session-1",
        "availability_revision": "availability-1",
        "sequence": 1,
        "wait_timeout_ms": 1,
    }
    with sqlite3.connect(agent_root / "control.sqlite") as conn:
        conn.execute(
            "INSERT INTO agent_poll_state_local(session_id, availability_revision, "
            "sequence, request_digest, state, result_json) VALUES "
            "('session-1', 'availability-1', 1, ?, 'PENDING', NULL)",
            (hashlib.sha256(json.dumps(poll_request).encode()).hexdigest(),),
        )
        conn.commit()

    journal = _RemoteAgentJournal(agent_root)
    try:
        journal.complete_poll(
            "session-1",
            1,
            {
                "result": "assignment",
                "sequence": 1,
                "coordinator_epoch": "epoch-1",
                "request": request.to_dict(),
            },
        )
    finally:
        journal.close()

    with sqlite3.connect(agent_root / "control.sqlite") as conn:
        reference = conn.execute(
            "SELECT resolved FROM agent_session_references WHERE session_id = ? "
            "AND reference_kind = 'delivery' AND reference_id = ?",
            ("session-1", request.assignment_id),
        ).fetchone()
        poll_state = conn.execute(
            "SELECT state FROM agent_poll_state_local "
            "WHERE session_id = 'session-1' AND sequence = 1"
        ).fetchone()
    assert reference == (0,)
    assert poll_state == ("DELIVERED",)


@pytest.mark.parametrize("fingerprint_schema", [2, 3])
def test_remote_semantic_request_rejects_path_bearing_fields(tmp_path: Path, fingerprint_schema) -> None:
    request = _request(
        _profile(tmp_path),
        stage_config={"cache_path": "/coordinator/private"},
        fingerprint_schema=fingerprint_schema,
    )
    assert _ResidentAssignmentBundle.from_dict(request.to_dict()) == request
    with pytest.raises(QueueServiceError, match="path-bearing"):
        request.validate_remote_transport()
    with pytest.raises(QueueServiceError, match="path-bearing"):
        _ResidentAssignmentBundle.from_remote_dict(request.to_dict())

    portable_request = _request(_profile(tmp_path))
    metadata_request = replace(
        portable_request,
        worker_metadata={"coordinator_path": "/coordinator/private"},
    )
    with pytest.raises(QueueServiceError, match="path-bearing"):
        metadata_request.validate_remote_transport()
    with pytest.raises(QueueServiceError, match="path-bearing"):
        replace(
            portable_request.inputs[0],
            metadata={"source_url": "https://coordinator.invalid/input"},
        )
    with pytest.raises(QueueServiceError, match="path-bearing"):
        replace(portable_request.inputs[0], metadata={"index": {"path": "relative.json"}})


@pytest.mark.parametrize("fingerprint_schema", [2, 3])
def test_only_fixed_preparation_input_can_cross_the_semantic_path_guard(
    tmp_path: Path, fingerprint_schema,
) -> None:
    profile = _profile(tmp_path)
    request = _request(profile, fingerprint_schema=fingerprint_schema)
    binding = PreparationChildInput(
        "prepare-1",
        "existing",
        "configs/pipeline.yaml",
        SharedInputReceipt("sha256:" + "a" * 64, "projects", "capture-1"),
        profile.descriptor.to_dict(),
    )
    fingerprint = StageFingerprintRecord.from_dict(request.fingerprint)
    prepared_fingerprint = StageFingerprintRecord.create(
        algorithm=fingerprint.algorithm,
        payload=replace(
            fingerprint.payload,
            factory_target=PREPARATION_STAGE_TARGET,
            stage_config=binding.to_dict(),
        ),
        inputs_summary=fingerprint.inputs_summary,
    )
    preparation = replace(request, fingerprint=prepared_fingerprint.to_dict())
    assert (
        _ResidentAssignmentBundle.from_remote_dict(preparation.to_dict()) == preparation
    )
    assert preparation.preparation_input == binding
    with pytest.raises(QueueServiceError, match="path-bearing"):
        replace(
            preparation,
            resolved_runtime={
                **preparation.resolved_runtime,
                "scratch_path": "/worker/private",
            },
        ).validate_remote_transport()
    ordinary_fingerprint = StageFingerprintRecord.create(
        algorithm=fingerprint.algorithm,
        payload=replace(prepared_fingerprint.payload, factory_target="pkg.Stage"),
        inputs_summary=fingerprint.inputs_summary,
    )
    with pytest.raises(QueueServiceError, match="path-bearing"):
        replace(
            request, fingerprint=ordinary_fingerprint.to_dict()
        ).validate_remote_transport()


def test_remote_regular_file_input_rejects_a_symlink(tmp_path: Path) -> None:
    source = tmp_path / "source.data"
    source.write_bytes(b"input")
    link = tmp_path / "source-link.data"
    link.symlink_to(source)
    ref = ArtifactRef("source", link.as_uri(), "bytes")

    with pytest.raises(QueueServiceError, match="regular-file inputs only"):
        _RemoteArtifact.from_local_ref(
            transfer_id="input-1",
            logical_name="source",
            ref=ref,
        )


@pytest.mark.parametrize("version", [1, 2, 3, 4, 5, True, 6.0, "6", 7])
def test_remote_request_rejects_the_old_wire_schema(tmp_path: Path, version) -> None:
    encoded = _request(_profile(tmp_path)).to_dict()
    encoded["schema_version"] = version

    with pytest.raises(QueueServiceError, match="schema is unsupported"):
        _ResidentAssignmentBundle.from_dict(encoded)


@pytest.mark.parametrize("retired_shape", ["version", "target_alias"])
def test_retired_fingerprint_is_refused_before_assignment_retention(
    tmp_path: Path, retired_shape: str
) -> None:
    profile = _profile(tmp_path)
    encoded = cast(Any, _request(profile).to_dict())
    fingerprint = encoded["fingerprint"]
    if retired_shape == "version":
        fingerprint["schema_version"] = fingerprint["payload"]["schema_version"] = 1
        fingerprint["fingerprint"] = hash_mapping(fingerprint["payload"])
    else:
        fingerprint["payload"]["target_path"] = fingerprint["payload"].pop("factory_target")
    workspace = _ResidentAssignmentWorkspace(tmp_path, encoded["assignment_id"])
    before = {p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}

    with pytest.raises(QueueServiceError, match="resident stage fingerprint is invalid"):
        workspace.persist_request(_ResidentAssignmentBundle.from_dict(encoded), profile)

    assert not workspace.has_request()
    assert {p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == before


def test_launch_is_unreachable_until_inputs_and_grant_are_durable(
    tmp_path: Path,
) -> None:
    profile = _profile(tmp_path)
    request = _request(profile)
    workspace = _ResidentAssignmentWorkspace(tmp_path, request.assignment_id)
    workspace.persist_request(request, profile)
    with pytest.raises(QueueConflictError, match="durable grant"):
        workspace.mark_process_started("execution-1", 101)
    with pytest.raises(QueueConflictError, match="not durable"):
        workspace.accept()
    workspace.stage_input("input-1", b"input")
    workspace.accept()
    with pytest.raises(QueueConflictError, match="durable grant"):
        workspace.mark_process_started("execution-1", 101)
    workspace.grant("fence-1")
    workspace.mark_process_started("execution-1", 101)
    workspace.mark_process_started("execution-1", 101)
    with pytest.raises(QueueConflictError, match="identity conflicts"):
        workspace.mark_process_started("execution-2", 102)


@pytest.mark.parametrize("status", [StageStatus.SUCCEEDED, StageStatus.FAILED])
def test_workspace_joins_actual_launch_controls_without_rewriting_worker_bytes(
    tmp_path: Path,
    status: StageStatus,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = _profile(tmp_path)
    request = _request(profile)
    workspace = _ResidentAssignmentWorkspace(tmp_path, request.assignment_id)
    workspace.persist_request(request, profile)
    workspace.stage_input("input-1", b"input")
    workspace.accept()
    workspace.grant("fence-1")
    controls = (
        {
            "resource": "gpu",
            "owner": "managed_provider",
            "mechanism": "provider_environment_binding",
            "disposition": "requested",
        },
    )
    launch = ResidentWorkerLaunch(
        supervisor_id="supervisor-1",
        continuity_epoch="epoch-1",
        agent_id="agent-1",
        session_id="session-1",
        assignment_id=request.assignment_id,
        process_execution_id="execution-1",
        execution_fence="fence-1",
        launch_operation_id="launch-1",
        bundle_digest="a" * 64,
        workspace_root=workspace.root,
        profile=profile.launch_profile,
        environment={"CUDA_VISIBLE_DEVICES": "GPU-12345678-1234-1234-1234-123456789abc"},
        schema_version=2,
        resource_controls=controls,
    )
    workspace.persist_supervisor_launch(json.dumps(_launch_value(launch)))
    workspace.mark_process_started("execution-1", 101)
    output = workspace.root / "result.data"
    output.write_bytes(b"output")
    failure = (
        None
        if status is StageStatus.SUCCEEDED
        else ExecutionFailure(
            schema_version=1,
            run_uri=f"loom-agent:{request.assignment_id}",
            stage_name=request.stage_name,
            attempt=request.attempt,
            failed_at="2020-01-01T00:00:01Z",
            executor="local",
            failure_type="stage_exception",
            message="application failed after launch",
        )
    )
    result = StageWorkerResult(
        schema_version=1,
        run_uri=f"loom-agent:{request.assignment_id}",
        stage_name=request.stage_name,
        attempt=request.attempt,
        status=status,
        started_at="2020-01-01T00:00:00Z",
        finished_at="2020-01-01T00:00:01Z",
        executor_name="local",
        failure=failure,
        outputs={"result": ArtifactRef("result", output.as_uri(), "bytes")}
        if status is StageStatus.SUCCEEDED
        else {},
        executor_metadata={"process_created": False, "application_detail": "retained", "native_claim_observation": {"actual_gpu_uuids": ["GPU-forged"]}},
    )
    result_path = workspace.root / "worker-result.json"
    result_path.write_text(json.dumps(result.to_dict()))
    original_bytes = result_path.read_bytes()
    workspace.persist_worker_result(result)
    report = workspace.retain_outputs()
    assert report.executor_metadata is not None
    claim = cast(Mapping[str, Any], report.executor_metadata["native_claim_observation"])
    assert tuple(claim["actual_gpu_uuids"]) == ("GPU-12345678-1234-1234-1234-123456789abc",)
    assert claim["source"] == "native_supervisor_launch"
    assert report.process_created is True
    assert report.resource_controls == ({**controls[0], "disposition": "applied"},)
    if report.failure is not None:
        failure_controls = report.failure.executor_metadata["resource_controls"]
        assert isinstance(failure_controls, (list, tuple))
        assert isinstance(failure_controls[0], Mapping)
        assert failure_controls[0]["disposition"] == "applied"
    saved = workspace.worker_result()
    assert saved is not None
    assert saved.executor_metadata["application_detail"] == "retained"
    workspace.persist_worker_result(result)
    assert workspace.retain_outputs().to_dict() == report.to_dict()
    assert result_path.read_bytes() == original_bytes
    timings = [cast(dict[str, Any], payload) for _, _, payload in workspace.pending_events() if payload.get("kind") == "native_timing"]
    assert len(timings) == 2
    assert all(item["spans"][0]["action"] == "output_retention" for item in timings)
    assert all(item["spans"][0]["elapsed_nanoseconds"] >= 0 for item in timings)

    def unavailable_diagnostics(*args):
        raise OSError("diagnostics unavailable")

    monkeypatch.setattr(workspace, "append_event", unavailable_diagnostics)
    assert workspace.retain_outputs().to_dict() == report.to_dict()


def test_event_acknowledgements_change_each_row_once_across_restart(tmp_path):
    workspace = _ResidentAssignmentWorkspace(tmp_path, "event-history")
    with sqlite3.connect(workspace._db) as conn:
        conn.executemany(
            "INSERT INTO events(sequence, event_id, payload_json) VALUES (?, ?, '{}')",
            ((i, f"event-{i}") for i in range(1, 1025)),
        )
        conn.execute("CREATE TABLE updated(value INTEGER)")
        conn.execute("INSERT INTO updated VALUES (0)")
        conn.execute("CREATE TRIGGER count_updates AFTER UPDATE ON events BEGIN UPDATE updated SET value = value + 1; END")
    assert len(workspace.pending_events(through=1000, limit=32)) == 32
    for i in range(1, 1025):
        workspace.acknowledge_event(i)
    workspace.acknowledge_event(1024)
    with pytest.raises(QueueConflictError, match="gap"):
        workspace.acknowledge_event(1025)
    with sqlite3.connect(workspace._db) as conn:
        assert conn.execute("SELECT value FROM updated").fetchone()[0] == 1024
        conn.execute("DROP TRIGGER count_updates")
        conn.execute("DROP TABLE updated")
    reopened = _ResidentAssignmentWorkspace(tmp_path, "event-history")
    assert reopened.last_event_sequence() == 1024
    assert reopened.pending_events() == ()


def test_terminal_event_relay_includes_events_arriving_during_last_exchange(tmp_path):
    from types import SimpleNamespace
    from loom.queue.agent_session_transport import LocalDaemonAgentHttpClient

    workspace = _ResidentAssignmentWorkspace(tmp_path, "event-handoff")
    workspace.record_event(1, "first", {})
    sent = []

    def send(session_id, assignment_id, *, sequence, event_id, payload):
        sent.append(event_id)
        if event_id == "first":
            workspace.append_event("last", {"kind": "timing"})
        return {"assignment_id": assignment_id, "acknowledged_sequence": sequence}

    client = SimpleNamespace(_assignment_call=lambda sid, aid, operation: operation(), report_event=send, _supports_event_batch=False)
    LocalDaemonAgentHttpClient._flush_workspace_events(
        cast(LocalDaemonAgentHttpClient, client), "session", workspace, final=True,
    )
    assert sent == ["first", "last"]
    assert workspace.pending_events() == ()


def test_input_replay_and_event_sequence_are_durable_and_exact(tmp_path: Path) -> None:
    profile = _profile(tmp_path)
    request = _request(profile)
    workspace = _ResidentAssignmentWorkspace(tmp_path, request.assignment_id)
    workspace.persist_request(request, profile)
    crash_window_part = workspace.root / "input-staging" / "input-1.part"
    crash_window_part.parent.mkdir(parents=True)
    crash_window_part.write_bytes(b"input")
    workspace.stage_input("input-1", b"input")
    workspace.stage_input("input-1", b"input")
    with pytest.raises(QueueConflictError, match="durable bytes"):
        workspace.stage_input("input-1", b"other")
    workspace.record_event(1, "event-1", {"kind": "accepted"})
    workspace.record_event(1, "event-1", {"kind": "accepted"})
    with pytest.raises(QueueConflictError, match="gap"):
        workspace.record_event(3, "event-3", {"kind": "bad"})
    workspace.accept()
    workspace.grant("fence-1")
    workspace.mark_process_started("execution-1", 101)
    output = workspace.root / "outputs" / "result"
    output.parent.mkdir(parents=True)
    output.write_bytes(b"output")
    workspace.persist_worker_result(
        StageWorkerResult(
            schema_version=1,
            run_uri="loom-agent:assignment-1",
            stage_name="build",
            attempt=1,
            status=StageStatus.SUCCEEDED,
            started_at="2020-01-01T00:00:00Z",
            finished_at="2020-01-01T00:00:01Z",
            executor_name="local",
            outputs={
                "result": ArtifactRef(
                    "result.data",
                    output.resolve().as_uri(),
                    "bytes",
                    metadata={"quality": "verified"},
                )
            },
            exit_code=0,
            executor_metadata={
                "request": {"executor": "local", "stage_name": "build"},
                "command": ["python", "--workspace", str(workspace.root)],
                "stdout": "private worker output",
            },
        )
    )
    report = workspace.retain_outputs()
    assert report.outputs[0].logical_name == "result"
    assert report.outputs[0].metadata == {"quality": "verified"}
    replayed = _RemoteExecutionReport.from_dict(report.to_dict())
    assert replayed.outputs[0].metadata == {"quality": "verified"}
    assert replayed.schema_version == 6
    assert replayed.output_kind == "relay"
    assert replayed.process_created is True
    assert replayed.executor_metadata is not None
    assert replayed.executor_metadata["request"] == {
        "executor": "local",
        "stage_name": "build",
    }
    assert (
        replayed.to_dict()["executor_metadata"] == report.to_dict()["executor_metadata"]
    )
    assert "private worker output" not in json.dumps(report.to_dict())
    assert str(workspace.root) not in json.dumps(report.to_dict())
    with sqlite3.connect(":memory:") as conn:
        conn.row_factory = sqlite3.Row
        conn.execute(
            "CREATE TABLE remote_transfers(assignment_id TEXT, direction TEXT, "
            "logical_name TEXT, private_path TEXT, descriptor_json TEXT, "
            "finalized INTEGER)"
        )
        conn.execute(
            "INSERT INTO remote_transfers VALUES (?, 'output', ?, ?, ?, 1)",
            (
                request.assignment_id,
                "result",
                str(workspace.root / "retained-outputs" / "result"),
                json.dumps(
                    report.outputs[0].to_dict(),
                    sort_keys=True,
                    separators=(",", ":"),
                ),
            ),
        )
        coordinator_refs = AgentSessionService._coordinator_output_refs(
            tuple(conn.execute("SELECT * FROM remote_transfers ORDER BY logical_name"))
        )
    assert coordinator_refs["result"].metadata == {"quality": "verified"}
    assert str(workspace.root) not in str(report.to_dict())


def test_resident_no_start_failure_is_durable_without_process_identity(
    tmp_path: Path,
) -> None:
    profile = _profile(tmp_path)
    request = _request(profile)
    workspace = _ResidentAssignmentWorkspace(tmp_path, request.assignment_id)
    workspace.persist_request(request, profile)
    workspace.stage_input("input-1", b"input")
    workspace.accept()
    workspace.grant("fence-1")
    failure = ExecutionFailure(
        schema_version=EXECUTION_FAILURE_SCHEMA_VERSION,
        run_uri=f"loom-agent:{request.assignment_id}",
        stage_name=request.stage_name,
        attempt=request.attempt,
        failed_at="2020-01-01T00:00:00Z",
        executor="local",
        failure_type="executor_infrastructure",
        message="selected 'cpu' control has no active claim",
        details={"process_created": False},
    )
    result = StageWorkerResult(
        schema_version=1,
        run_uri=f"loom-agent:{request.assignment_id}",
        stage_name=request.stage_name,
        attempt=request.attempt,
        status=StageStatus.FAILED,
        started_at="2020-01-01T00:00:00Z",
        finished_at="2020-01-01T00:00:00Z",
        executor_name="local",
        failure=failure,
        exit_code=1,
    )
    with pytest.raises(QueueConflictError, match="grant or supervisor"):
        workspace.persist_failed_before_start(result, fence="wrong-fence")
    workspace.persist_failed_before_start(result, fence="fence-1")
    report = workspace.retain_outputs()
    assert report.process_created is False
    assert report.failure == failure
    assert (
        _RemoteExecutionReport.from_dict(report.to_dict()).to_dict() == report.to_dict()
    )


def test_retired_minimal_result_is_refused() -> None:
    legacy = {
        "schema_version": 1,
        "assignment_id": "assignment-1",
        "stage_name": "build",
        "attempt": 1,
        "status": "FAILED",
        "started_at": "2020-01-01T00:00:00Z",
        "finished_at": "2020-01-01T00:00:01Z",
        "executor_name": "local",
        "outputs": [],
        "failure_type": "stage_exception",
        "message": "resident stage execution failed",
        "exception_type": "builtins.RuntimeError",
        "exit_code": 1,
    }
    with pytest.raises(QueueServiceError, match="schema is unsupported"):
        _RemoteExecutionReport.from_dict(legacy)


def test_current_remote_report_preserves_full_failure_and_owner_start_proof(
    tmp_path: Path,
) -> None:
    message = "nested worker failure " + "x" * 2048
    failure = ExecutionFailure(
        schema_version=EXECUTION_FAILURE_SCHEMA_VERSION,
        run_uri="loom-agent:assignment-1",
        stage_name="build",
        attempt=1,
        failed_at="2020-01-01T00:00:00Z",
        executor="local",
        failure_type="executor_infrastructure",
        message=message,
        details={"diagnostic_failure": {"message": "nested cause"}},
    )
    report = _RemoteExecutionReport(
        assignment_id="assignment-1",
        stage_name="build",
        attempt=1,
        status=StageStatus.FAILED,
        started_at="2020-01-01T00:00:00Z",
        finished_at="2020-01-01T00:00:01Z",
        executor_name="local",
        failure_type=failure.failure_type,
        message=message,
        exception_type=failure.exception_type,
        failure=failure,
        process_created=None,
        schema_version=6,
        executor_metadata={},
    )
    retained = report.to_dict()
    assert retained["executor_metadata"] == {}
    replayed = _RemoteExecutionReport.from_dict(retained)
    assert replayed.failure == failure
    assert json.dumps(replayed.to_dict(), sort_keys=True) == json.dumps(
        retained, sort_keys=True
    )
    assert replayed.executor_metadata == {}
    with pytest.raises(QueueServiceError, match="shape is invalid"):
        _RemoteExecutionReport.from_dict({key: value for key, value in retained.items() if key != "executor_metadata"})
    with pytest.raises(QueueConflictError, match="summary conflicts"):
        _RemoteExecutionReport(
            assignment_id="assignment-1",
            stage_name="wrong-stage",
            attempt=1,
            status=StageStatus.FAILED,
            started_at="2020-01-01T00:00:00Z",
            finished_at="2020-01-01T00:00:01Z",
            executor_name="local",
            failure_type=failure.failure_type,
            message=message,
            exception_type=failure.exception_type,
            failure=failure,
            schema_version=6,
            executor_metadata={},
        )
    for obsolete in (1, 2, 3, 4, 5, True, 6.0, "6", 7):
        with pytest.raises(QueueServiceError, match="schema is unsupported"):
            _RemoteExecutionReport.from_dict({**retained, "schema_version": obsolete})
    with pytest.raises(QueueServiceError, match="output kind is unsupported"):
        _RemoteExecutionReport.from_dict({**retained, "output_kind": "old"})
    shared_failure = replace(report, output_kind="shared")
    assert _RemoteExecutionReport.from_dict(shared_failure.to_dict()) == shared_failure
    assert shared_failure.outputs == ()
    profile = _profile(tmp_path)
    request = _request(profile)
    workspace = _ResidentAssignmentWorkspace(tmp_path, request.assignment_id)
    workspace.persist_request(request, profile)
    workspace.stage_input("input-1", b"input")
    workspace.accept()
    workspace.grant("fence-1")
    cancelled = StageWorkerResult(
        schema_version=1,
        run_uri=f"loom-agent:{request.assignment_id}",
        stage_name=request.stage_name,
        attempt=request.attempt,
        status=StageStatus.CANCELLED,
        started_at="2020-01-01T00:00:00Z",
        finished_at="2020-01-01T00:00:00Z",
        executor_name="local",
        exit_code=1,
    )
    workspace.persist_cancelled_before_start(cancelled)
    assert workspace.retain_outputs().process_created is False


def test_input_publish_before_commit_replay_adopts_only_exact_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile = _profile(tmp_path)
    data = b"a" * (TRANSFER_CHUNK_BYTES + 7)
    initial = _request(profile)
    request = replace(
        initial,
        inputs=(
            replace(
                initial.inputs[0],
                digest=hashlib.sha256(data).hexdigest(),
                size_bytes=len(data),
            ),
        ),
    )
    workspace = _ResidentAssignmentWorkspace(tmp_path, request.assignment_id)
    workspace.persist_request(request, profile)
    first = data[:TRANSFER_CHUNK_BYTES]
    final = data[TRANSFER_CHUNK_BYTES:]
    assert workspace.stage_input_chunk("input-1", 0, first, final=False) == len(first)

    original_publish = remote_stage_execution._publish_staged_file

    def crash_after_publish(staging: Path, target: Path) -> None:
        original_publish(staging, target)
        raise RuntimeError("simulated crash after input publication")

    monkeypatch.setattr(
        remote_stage_execution, "_publish_staged_file", crash_after_publish
    )
    with pytest.raises(RuntimeError, match="after input publication"):
        workspace.stage_input_chunk("input-1", len(first), final, final=True)
    monkeypatch.setattr(
        remote_stage_execution, "_publish_staged_file", original_publish
    )

    assert workspace.stage_input_chunk("input-1", len(first), final, final=True) == len(
        data
    )
    with sqlite3.connect(workspace._db) as conn:
        assert conn.execute(
            "SELECT received_bytes, finalized FROM transfers WHERE transfer_id = ?",
            ("input-1",),
        ).fetchone() == (len(data), 1)
        conn.execute(
            "UPDATE transfers SET received_bytes = ?, finalized = 0 "
            "WHERE transfer_id = ?",
            (len(first), "input-1"),
        )
        conn.commit()
    workspace.input_path("source").write_bytes(b"conflict")
    with pytest.raises(QueueConflictError, match="conflicts with durable identity"):
        workspace.stage_input_chunk("input-1", len(first), final, final=True)
    with sqlite3.connect(workspace._db) as conn:
        assert conn.execute(
            "SELECT received_bytes, finalized FROM transfers WHERE transfer_id = ?",
            ("input-1",),
        ).fetchone() == (len(first), 0)


@pytest.mark.parametrize(
    ("ceiling", "last_state"),
    [
        (1, "BOUND"),
        (2, "BOUND"),
        (6, "BOUND"),
        (2, "GRANTED"),
        (2, "RUNNING"),
        (2, "RESULT_RETAINED"),
        (2, "TERMINAL"),
    ],
)
def test_target_ceiling_counts_unreleased_work_and_preserves_replay(
    tmp_path: Path, ceiling: int, last_state: str
) -> None:
    from tests.unit.loom.queue.test_agent_sessions import _config, _policy, _view

    profile = _profile(tmp_path)
    capabilities = (
        "python",
        REMOTE_EXECUTION_CAPABILITY,
        REGULAR_FILE_RELAY_CAPABILITY,
    )
    policy = _policy()
    policy = replace(
        policy, agents=(replace(policy.agents[0], capabilities=capabilities),)
    )
    config = replace(_config(tmp_path, policy), remote_profiles=(profile.descriptor,))
    LocalDaemon.initialize(config)
    daemon = LocalDaemon(config)
    daemon.start()
    try:
        view = _view(daemon)
        hello = view.handshake()
        session = view.register(
            AgentRegistration(
                "register-ceiling",
                str(hello["coordinator_id"]),
                str(hello["coordinator_epoch"]),
                "root-ceiling",
                "config-1",
                "inventory-1",
                "availability-1",
                ("default",),
                capabilities,
                retirement_verifier="01" * 32,
            )
        )
        offer = AgentOffer(
            session.session_id,
            session.coordinator_epoch,
            "config-1",
            "inventory-1",
            "availability-1",
            8,
            8 * 1024**3,
            30,
            _agent_provider_descriptors("cpu", "memory"),
            resident_profiles=(profile.descriptor,),
            max_concurrent_assignments=ceiling,
        )
        view.publish_offer(offer, idempotency_key="offer-ceiling")
        source = tmp_path / "input"
        source.write_bytes(b"input")
        requests = [
            replace(
                _request(profile),
                assignment_id=f"assignment-{index}",
                attempt_id=f"attempt-{index}",
                stage_work_id=f"work-{index}",
                claim_id=f"claim-{index}",
            )
            for index in range(ceiling + 1)
        ]

        def target(request):
            _target_remote_delivery(
                daemon,
                session_id=session.session_id,
                availability_revision="availability-1",
                request=request,
                run_uri="file:///run",
                input_paths={"input-1": source},
            )

        for request in requests[:-1]:
            target(request)
        with sqlite3.connect(config.control_database) as conn:
            # These are native lifecycle states: only acknowledged release frees a slot.
            conn.execute(
                "UPDATE remote_assignments SET state = ? WHERE assignment_id = ?",
                (last_state, requests[-2].assignment_id),
            )
        target(requests[0])
        with pytest.raises(QueueConflictError, match="ceiling is exhausted"):
            target(requests[-1])
        with sqlite3.connect(config.control_database) as conn:
            assert (
                conn.execute("SELECT COUNT(*) FROM agent_deliveries").fetchone()[0]
                == ceiling
            )
            assert (
                conn.execute("SELECT COUNT(*) FROM remote_assignments").fetchone()[0]
                == ceiling
            )
            conn.execute(
                "UPDATE remote_assignments SET state = 'RELEASED' WHERE assignment_id = ?",
                (requests[-2].assignment_id,),
            )
        target(requests[-1])
        with sqlite3.connect(config.control_database) as conn:
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM remote_assignments WHERE state != 'RELEASED'"
                ).fetchone()[0]
                == ceiling
            )
    finally:
        daemon.stop()


def test_targeted_current_poll_delivers_only_the_exact_durable_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    capabilities = (
        "python",
        REMOTE_EXECUTION_CAPABILITY,
        REGULAR_FILE_RELAY_CAPABILITY,
    )
    policy = AgentPolicyConfig(
        agents=(
            AgentPrincipalPolicy(
                "credential-1", "principal-1", "agent-1", ("default",), capabilities
            ),
        )
    )
    config = LocalDaemonConfig(
        tmp_path / "coordinator",
        tmp_path / "agent",
        tmp_path / "runs",
        ResidentWorkerLaunchProfile(
            Path.cwd(),
            Path(sys.executable),
            ResidentProfileDescriptor(
                "test-local", "v1", "test-project", "test-environment", "test-executor"
            ).to_dict(),
        ),
        agent_policy=policy,
    )
    LocalDaemon.initialize(config)
    now = ["2026-01-01T00:00:00Z"]
    daemon = LocalDaemon(config, clock=lambda: now[0])
    daemon.start()
    try:
        view = daemon.agent_view(
            LocalDaemonPrincipal("principal-1", LocalDaemonRole.AGENT, "credential-1")
        )
        handshake = view.handshake()
        session = view.register(
            AgentRegistration(
                "register-1",
                str(handshake["coordinator_id"]),
                str(handshake["coordinator_epoch"]),
                "agent-root-1",
                "config-1",
                "inventory-1",
                "availability-1",
                ("default",),
                capabilities,
                retirement_verifier="01" * 32,
            )
        )
        profile = _profile(tmp_path)
        view.publish_offer(
            AgentOffer(
                session.session_id,
                session.coordinator_epoch,
                "config-1",
                "inventory-1",
                "availability-1",
                1,
                1,
                30,
                _agent_provider_descriptors("cpu", "memory"),
                resident_profiles=(profile.descriptor,),
            ),
            idempotency_key="offer-1",
        )
        request = _request(profile)
        input_path = tmp_path / "input.data"
        input_path.write_bytes(b"input")
        binding = PreparationChildInput(
            "prepare-1",
            "existing",
            "configs/pipeline.yaml",
            SharedInputReceipt("sha256:" + "a" * 64, "projects", "capture-1"),
            profile.descriptor.to_dict(),
        )
        fingerprint = StageFingerprintRecord.from_dict(request.fingerprint)
        preparation = replace(
            request,
            fingerprint=StageFingerprintRecord.create(
                algorithm=fingerprint.algorithm,
                payload=replace(
                    fingerprint.payload,
                    factory_target=PREPARATION_STAGE_TARGET,
                    stage_config=binding.to_dict(),
                ),
                inputs_summary=fingerprint.inputs_summary,
            ).to_dict(),
        )
        from loom.queue.shared_execution import SHARED_EXECUTION_SCOPE
        shared = replace(request, fingerprint=StageFingerprintRecord.create(
            algorithm=fingerprint.algorithm,
            payload=replace(fingerprint.payload, fingerprint_fields={SHARED_EXECUTION_SCOPE: {
                "capability": "shared-execution-v1", "roots": {}, "locations": []}}),
            inputs_summary=fingerprint.inputs_summary,
        ).to_dict())
        with pytest.raises(QueueServiceError, match="lacks shared-execution-v1"):
            _target_remote_delivery(daemon, session_id=session.session_id, availability_revision="availability-1",
                request=shared, run_uri="file:///coordinator/run", input_paths={"input-1": input_path})
        with pytest.raises(QueueServiceError, match="lacks preparation-input-v2"):
            _target_remote_delivery(
                daemon,
                session_id=session.session_id,
                availability_revision="availability-1",
                request=preparation,
                run_uri="file:///coordinator/run",
                input_paths={"input-1": input_path},
            )
        with sqlite3.connect(config.control_database) as conn:
            assert (
                conn.execute("SELECT COUNT(*) FROM agent_deliveries").fetchone()[0] == 0
            )
        with pytest.raises(QueueServiceError, match="path-bearing"):
            _target_remote_delivery(
                daemon,
                session_id=session.session_id,
                availability_revision="availability-1",
                request=_request(
                    profile,
                    stage_config={"cache_path": "/coordinator/private"},
                ),
                run_uri="file:///coordinator/run",
                input_paths={"input-1": input_path},
            )
        _target_remote_delivery(
            daemon,
            session_id=session.session_id,
            availability_revision="availability-1",
            request=request,
            run_uri="file:///coordinator/run",
            input_paths={"input-1": input_path},
        )
        _target_remote_delivery(
            daemon,
            session_id=session.session_id,
            availability_revision="availability-1",
            request=request,
            run_uri="file:///coordinator/run",
            input_paths={"input-1": input_path},
        )
        with pytest.raises(QueueConflictError, match="owner identity conflicts"):
            _target_remote_delivery(
                daemon,
                session_id=session.session_id,
                availability_revision="availability-1",
                request=request,
                run_uri="file:///coordinator/other-run",
                input_paths={"input-1": input_path},
            )
        delivered = view.wait_for_work(
            session.session_id, "availability-1", sequence=1, wait_timeout_ms=1
        )
        assert delivered["result"] == "assignment"
        assert (
            thaw_plain_data(delivered["request"], path="request") == request.to_dict()
        )
        first_authorization = view.authorize_transfers(
            session.session_id,
            request.assignment_id,
            expected_revision=0,
            operation_id=f"{request.assignment_id}:authorize:1",
        )
        now[0] = "2026-01-01T00:01:01Z"
        with pytest.raises(AgentTransferAuthorizationStaleError):
            view.read_input_chunk(
                session.session_id,
                request.assignment_id,
                "input-1",
                offset=0,
                authorization_id=str(first_authorization["authorization_id"]),
                authorization_revision=1,
            )
        renewed = view.authorize_transfers(
            session.session_id,
            request.assignment_id,
            expected_revision=1,
            operation_id=f"{request.assignment_id}:authorize:2",
        )
        chunk = view.read_input_chunk(
            session.session_id,
            request.assignment_id,
            "input-1",
            offset=0,
            authorization_id=str(renewed["authorization_id"]),
            authorization_revision=2,
        )
        assert chunk["next_offset"] == 5
        assert chunk["final"] is True
        output_data = b"o" * (TRANSFER_CHUNK_BYTES + 11)
        output = _RemoteOutputArtifact(
            "output-1",
            "result",
            hashlib.sha256(output_data).hexdigest(),
            len(output_data),
            "result.data",
            "bytes",
            None,
            1,
            None,
            None,
            None,
        )
        with sqlite3.connect(config.control_database) as conn:
            conn.execute(
                "UPDATE remote_assignments SET state = 'RUNNING', fence = ? "
                "WHERE assignment_id = ?",
                ("fence-1", request.assignment_id),
            )
            conn.commit()
        view.declare_outputs(
            session.session_id,
            request.assignment_id,
            fence="fence-1",
            authorization_id=str(renewed["authorization_id"]),
            authorization_revision=2,
            report=_RemoteExecutionReport(
                request.assignment_id,
                request.stage_name,
                request.attempt,
                StageStatus.SUCCEEDED,
                "2026-01-01T00:00:00Z",
                "2026-01-01T00:00:01Z",
                "local",
                outputs=(output,),
                exit_code=0,
                executor_metadata={},
            ),
        )
        first_output = output_data[:TRANSFER_CHUNK_BYTES]
        final_output = output_data[TRANSFER_CHUNK_BYTES:]
        view.upload_output_chunk(
            session.session_id,
            request.assignment_id,
            output.transfer_id,
            offset=0,
            data=first_output,
            final=False,
            authorization_id=str(renewed["authorization_id"]),
            authorization_revision=2,
        )
        original_publish = agent_sessions._publish_staged_file

        def crash_after_publish(staging: Path, target: Path) -> None:
            original_publish(staging, target)
            raise RuntimeError("simulated crash after output publication")

        monkeypatch.setattr(agent_sessions, "_publish_staged_file", crash_after_publish)
        with pytest.raises(RuntimeError, match="after output publication"):
            view.upload_output_chunk(
                session.session_id,
                request.assignment_id,
                output.transfer_id,
                offset=len(first_output),
                data=final_output,
                final=True,
                authorization_id=str(renewed["authorization_id"]),
                authorization_revision=2,
            )
        monkeypatch.setattr(agent_sessions, "_publish_staged_file", original_publish)
        assert view.upload_output_chunk(
            session.session_id,
            request.assignment_id,
            output.transfer_id,
            offset=len(first_output),
            data=final_output,
            final=True,
            authorization_id=str(renewed["authorization_id"]),
            authorization_revision=2,
        ) == {
            "transfer_id": output.transfer_id,
            "received_bytes": len(output_data),
            "final": True,
        }
        output_target = (
            config.coordinator_root
            / "remote-relay"
            / request.assignment_id
            / "outputs"
            / output.logical_name
        )
        assert output_target.read_bytes() == output_data
        with sqlite3.connect(config.control_database) as conn:
            assert conn.execute(
                "SELECT received_bytes, finalized FROM remote_transfers "
                "WHERE assignment_id = ? AND direction = 'output' AND transfer_id = ?",
                (request.assignment_id, output.transfer_id),
            ).fetchone() == (len(output_data), 1)
            conn.execute(
                "UPDATE remote_transfers SET received_bytes = ?, finalized = 0 "
                "WHERE assignment_id = ? AND direction = 'output' AND transfer_id = ?",
                (len(first_output), request.assignment_id, output.transfer_id),
            )
            conn.commit()
        output_target.write_bytes(b"conflict")
        with pytest.raises(QueueConflictError, match="conflicts with durable identity"):
            view.upload_output_chunk(
                session.session_id,
                request.assignment_id,
                output.transfer_id,
                offset=len(first_output),
                data=final_output,
                final=True,
                authorization_id=str(renewed["authorization_id"]),
                authorization_revision=2,
            )
        with sqlite3.connect(config.control_database) as conn:
            assert conn.execute(
                "SELECT received_bytes, finalized FROM remote_transfers "
                "WHERE assignment_id = ? AND direction = 'output' AND transfer_id = ?",
                (request.assignment_id, output.transfer_id),
            ).fetchone() == (len(first_output), 0)
        retained_input = (
            config.coordinator_root
            / "remote-relay"
            / request.assignment_id
            / "inputs"
            / "input-1"
        )
        retained_input.write_bytes(b"other")
        with pytest.raises(QueueConflictError, match="bytes conflict"):
            _target_remote_delivery(
                daemon,
                session_id=session.session_id,
                availability_revision="availability-1",
                request=request,
                run_uri="file:///coordinator/run",
                input_paths={"input-1": input_path},
            )
        with pytest.raises(QueueConflictError, match="current offer"):
            _target_remote_delivery(
                daemon,
                session_id=session.session_id,
                availability_revision="availability-1",
                request=replace(request, assignment_id="assignment-expired"),
                run_uri="file:///coordinator/run",
                input_paths={"input-1": input_path},
            )
    finally:
        daemon.stop()


def test_local_assignment_rejects_changed_binding_and_remote_export(tmp_path: Path) -> None:
    from loom.queue.preparation import LOCAL_PREPARATION_SCOPE

    profile = _profile(tmp_path)
    request = _request(profile)
    fingerprint = StageFingerprintRecord.from_dict(request.fingerprint)
    local = StageFingerprintRecord.create(
        algorithm=fingerprint.algorithm,
        payload=replace(fingerprint.payload, fingerprint_fields={LOCAL_PREPARATION_SCOPE: {
            "agent_id": "agent-1", "binding_fingerprint": profile.launch_profile.fingerprint,
        }}),
        inputs_summary=fingerprint.inputs_summary,
    )
    request = replace(request, fingerprint=local.to_dict())
    workspace = _ResidentAssignmentWorkspace(tmp_path / "agent", request.assignment_id)
    workspace.persist_request(request, profile)
    # A reopening process receives the durable scope even when config changes.
    reopened = _ResidentAssignmentWorkspace(tmp_path / "agent", request.assignment_id)
    assert reopened.request() == request
    changed = replace(profile, preparation_shared_roots={"data": tmp_path / "different"})
    with pytest.raises(QueueConflictError, match="binding identity"):
        reopened.persist_request(request, changed)
    with pytest.raises(QueueServiceError, match="unresolved local"):
        request.validate_remote_transport()
    with pytest.raises(QueueServiceError, match="unresolved local"):
        _ResidentAssignmentBundle.from_remote_dict(request.to_dict())


@pytest.mark.parametrize("backend", ["apptainer", "docker"])
def test_local_container_launch_reopens_without_recursive_worker_materialization(
    tmp_path: Path, backend: str,
) -> None:
    from loom.queue._agent_process_supervisor import _launch_from_value
    from loom.queue.preparation import LOCAL_PREPARATION_SCOPE

    image = tmp_path / "installed.sif"
    image.write_bytes(b"command construction fixture")
    binding = {
        "kind": backend,
        "container": {"image": {"reference": (
            str(image) if backend == "apptainer" else "sha256:" + "a" * 64
        )}},
        "options": {"command": sys.executable},
        "python_executable": "/opt/installed/bin/python",
        "daemon_endpoint": None if backend == "apptainer" else "unix:///var/run/docker.sock",
    }
    profile = replace(_profile(tmp_path), container=binding)
    request = _request(profile)
    fingerprint = StageFingerprintRecord.from_dict(request.fingerprint)
    scoped = StageFingerprintRecord.create(
        algorithm=fingerprint.algorithm,
        payload=replace(fingerprint.payload, fingerprint_fields={LOCAL_PREPARATION_SCOPE: {
            "agent_id": "agent-1", "binding_fingerprint": profile.launch_profile.fingerprint,
        }}),
        inputs_summary=fingerprint.inputs_summary,
    )
    request = replace(request, fingerprint=scoped.to_dict(), resolved_runtime={
        **request.resolved_runtime, "resources": {"schema_version": 2, "entries": {}},
    })
    workspace = _ResidentAssignmentWorkspace(tmp_path / "agent", request.assignment_id)
    workspace.persist_request(request, profile)
    workspace.stage_input("input-1", b"input")
    workspace.accept()
    workspace.grant("fence-1")
    launch = ResidentWorkerLaunch(
        supervisor_id="supervisor-1", continuity_epoch="epoch-1", agent_id="agent-1",
        session_id="session-1", assignment_id=request.assignment_id,
        process_execution_id="execution-1", execution_fence="fence-1",
        launch_operation_id="launch-1", bundle_digest="a" * 64,
        workspace_root=workspace.root, profile=profile.launch_profile, environment={},
    )
    argv, digest, controls = launch.command_argv, launch.spec_digest, launch.resource_controls
    workspace.persist_supervisor_launch(json.dumps(_launch_value(launch)))

    reopened = _ResidentAssignmentWorkspace(tmp_path / "agent", request.assignment_id)
    retained = reopened.supervisor_launch_json()
    assert retained is not None
    decoded = _launch_from_value(json.loads(retained))
    assert decoded.command_argv == argv
    assert decoded.spec_digest == digest and decoded.resource_controls == controls
    worker = reopened.worker_request()
    assert worker.resolved_runtime == request.resolved_runtime
    assert worker.fingerprint == scoped
    assert worker.inputs["source"].uri == reopened.input_path("source").as_uri()
    assert worker.metadata["attempt_input_evidence"] == request.worker_metadata["attempt_input_evidence"]
    # A reachable profile reload cannot replace the retained local binding.
    changed = replace(profile, preparation_shared_roots={"data": tmp_path / "different"})
    with pytest.raises(QueueConflictError, match="binding identity"):
        reopened.persist_request(request, changed)


def test_shared_assignment_preserves_bound_scope_and_live_root_binding(tmp_path):
    from loom.queue.shared_execution import SHARED_EXECUTION_SCOPE, qualifications, stage_scope
    from loom.queue.agent_session_transport import _decode
    root = tmp_path / "data"
    root.mkdir()
    (root / "challenge").write_bytes(b"shared")
    (root / "selected").write_bytes(b"content")
    roots = {"data": {"host_path": str(root), "container_path": "/loom/data", "access": "ro",
        "challenge": {"path": "challenge", "sha256": hashlib.sha256(b"shared").hexdigest()}}}
    profile = replace(_profile(tmp_path), shared_roots=roots)
    base = _request(profile)
    config = {"input": {"kind": "loom.shared-location", "schema_version": 1, "root_id": "data", "path": "selected"}}
    scope = stage_scope(config, {}, {"roots": qualifications(roots)})
    payload = replace(StageFingerprintRecord.from_dict(base.fingerprint).payload,
                      stage_config=config, fingerprint_fields={SHARED_EXECUTION_SCOPE: scope})
    fingerprint = StageFingerprintRecord.create(algorithm="sha256", payload=payload, inputs_summary={"stage_name": "build"})
    request = replace(base, fingerprint=fingerprint.to_dict())
    assert request.schema_version == 6
    assert _ResidentAssignmentBundle.from_remote_dict(request.to_dict()) == request
    with pytest.raises(QueueServiceError, match="schema is unsupported"):
        _ResidentAssignmentBundle.from_remote_dict({**request.to_dict(), "schema_version": 4})
    with pytest.raises(QueueServiceError, match="schema is unsupported"):
        _ResidentAssignmentBundle.from_remote_dict({**request.to_dict(), "schema_version": 99})
    response = {"ok": True, "result": {"result": "assignment", "request": request.to_dict()}}
    assert _decode(json.dumps(response).encode()) == response
    workspace = _ResidentAssignmentWorkspace(tmp_path / "agent", request.assignment_id)
    workspace.persist_request(request, profile)
    (root / "challenge").write_bytes(b"wrong")
    # Exact replay joins the retained request rather than qualifying new work.
    workspace.persist_request(request, profile)
    fresh = _ResidentAssignmentWorkspace(tmp_path / "fresh-agent", request.assignment_id)
    with pytest.raises(QueueServiceError, match="bytes mismatch"):
        fresh.persist_request(request, profile)
    assert not fresh.has_request()


def test_exact_request_replay_does_not_touch_unavailable_shared_input(tmp_path, monkeypatch):
    workspace, profile, _, _ = _shared_publication_workspace(tmp_path, data=True)
    request = workspace.request()
    (tmp_path / "data").rename(tmp_path / "unavailable-input")

    def forbid(*args, **kwargs):
        raise AssertionError("request replay must not qualify input storage")

    monkeypatch.setattr(remote_stage_execution, "require_bindings", forbid)
    workspace.persist_request(request, profile)
    with pytest.raises(QueueConflictError, match="conflicts with durable state"):
        workspace.persist_request(replace(request, prepared_at="2020-01-02T00:00:00Z"), profile)


@pytest.mark.parametrize("backend", ["apptainer", "docker"])
def test_owner_rejected_saved_launch_retains_identity_and_truthful_no_start_report(tmp_path, backend):
    from loom.queue._agent_process_supervisor import (
        AgentProcessSupervisor, SupervisorLaunchState, _SupervisorNoStartError,
    )
    from loom.queue._managed_local import ManagedProcessStartError, _start_failed_worker_result
    from tests.unit.loom.queue.test_agent_process_supervisor import (
        _shared_container_request, _retain_shared_launch,
    )

    profile, request, data = _shared_container_request(tmp_path, backend=backend)
    agent = tmp_path / "agent"
    agent.mkdir()
    supervisor = AgentProcessSupervisor.initialize(
        agent, agent_id="agent-A", profiles=(profile.launch_profile,)
    )
    launch = _retain_shared_launch(supervisor, tmp_path, profile, request)
    workspace = _ResidentAssignmentWorkspace(agent, request.assignment_id)
    encoded = json.dumps(_launch_value(launch))
    workspace.persist_supervisor_launch(encoded)
    retained_launch = workspace.supervisor_launch_json()
    assert retained_launch is not None
    assert json.loads(retained_launch) == json.loads(encoded)
    data.rename(tmp_path / "unavailable")
    with pytest.raises(_SupervisorNoStartError):
        supervisor.launch(launch)
    result = _start_failed_worker_result(workspace.worker_request(), ManagedProcessStartError("input unavailable"))
    with pytest.raises(QueueConflictError, match="supervisor launch"):
        workspace.persist_failed_before_start(result, fence=launch.execution_fence)
    assert supervisor.reject_unstarted_assignment(request.assignment_id)
    assert supervisor.query(launch).state is SupervisorLaunchState.NOT_ACCEPTED
    workspace.persist_failed_before_start(
        result, fence=launch.execution_fence, supervisor_rejected=True
    )
    report = workspace.retain_outputs()
    assert report.status is StageStatus.FAILED
    assert report.process_created is False
    assert workspace.supervisor_launch_json() == retained_launch
    assert report.executor_metadata is not None
    controls = report.executor_metadata["resource_controls"]
    assert isinstance(controls, (tuple, list))
    assert all(isinstance(record, Mapping) and record["disposition"] != "applied"
               for record in controls)
    (tmp_path / "unavailable").rename(data)
    with pytest.raises(_SupervisorNoStartError, match="durably rejected"):
        supervisor.launch(launch)
    assert workspace.retain_outputs() == report


def _shared_publication_workspace(tmp_path, *, limits=None, assignment_id="assignment-1", container=False, data=False, second_output=False):
    from loom.queue.shared_execution import SHARED_EXECUTION_SCOPE, qualifications, stage_scope
    from loom.queue._shared_publication import worker_artifact_root
    root = tmp_path / "shared"
    root.mkdir(exist_ok=True)
    (root / "challenge").write_bytes(b"shared")
    roots = {"outputs": {"host_path": str(root), "container_path": "/loom/outputs", "access": "rw",
        "challenge": {"path": "challenge", "sha256": hashlib.sha256(b"shared").hexdigest()},
        "publication": limits or {"max_members": 1024, "max_payload_bytes": 256 * 1024 * 1024, "max_manifest_bytes": 1024 * 1024}}}
    selection = {}
    if data:
        source = tmp_path / "data"
        source.mkdir()
        (source / "challenge").write_bytes(b"shared")
        (source / "payload.bin").write_bytes(b"original input")
        roots["data"] = {"host_path": str(source), "container_path": "/loom/data", "access": "ro",
            "challenge": {"path": "challenge", "sha256": hashlib.sha256(b"shared").hexdigest()}}
        selection = {"input": {"kind": "loom.shared-location", "schema_version": 1,
                               "root_id": "data", "path": "."}}
    profile = replace(_profile(tmp_path), shared_roots=roots)
    if container:
        image = tmp_path / "worker.sif"
        image.write_bytes(b"command-only fixture")
        profile = replace(profile, container={"kind": "apptainer", "container": {"image": {"reference": str(image)}},
            "options": {"command": sys.executable}, "python_executable": "/opt/python", "daemon_endpoint": None})
    request = _request(profile)
    scoped = stage_scope(selection, {}, {"roots": qualifications(roots)})
    fingerprint = StageFingerprintRecord.from_dict(request.fingerprint)
    request = replace(request, assignment_id=assignment_id, fingerprint=StageFingerprintRecord.create(
        algorithm=fingerprint.algorithm, payload=replace(fingerprint.payload, fingerprint_fields={SHARED_EXECUTION_SCOPE: scoped}),
        inputs_summary=fingerprint.inputs_summary).to_dict())
    request = replace(request, resolved_runtime={**request.resolved_runtime,
        "resources": {"schema_version": 2, "entries": {}}})
    if second_output:
        fingerprint = StageFingerprintRecord.from_dict(request.fingerprint)
        request = replace(request, declared_outputs=("result", "companion"),
            fingerprint=StageFingerprintRecord.create(algorithm=fingerprint.algorithm,
                payload=replace(fingerprint.payload, declared_outputs={
                    **fingerprint.payload.declared_outputs,
                    "companion": {"artifact_type": "bytes", "codec_key": None, "schema_version": 1, "metadata": {}}}),
                inputs_summary=fingerprint.inputs_summary).to_dict())
    workspace = _ResidentAssignmentWorkspace(tmp_path / "agent", request.assignment_id)
    workspace.persist_request(request, profile)
    workspace.stage_input("input-1", b"input")
    workspace.accept()
    workspace.grant("fence-1")
    launch = ResidentWorkerLaunch(supervisor_id="supervisor-1", continuity_epoch="epoch-1", agent_id="agent-1",
        session_id="session-1", assignment_id=request.assignment_id, process_execution_id="execution-1",
        execution_fence="fence-1", launch_operation_id="launch-1",
        bundle_digest=hashlib.sha256(remote_stage_execution._canonical_json(request.to_dict()).encode()).hexdigest(),
        workspace_root=workspace.root, profile=profile.launch_profile, environment={})
    if container:
        from loom.pipeline.runtime._resource_controls import _validated_resource_controls

        launch = replace(launch, resource_controls=_validated_resource_controls(
            launch.container_command.metadata.get("resource_controls")))
    workspace.persist_supervisor_launch(json.dumps(_launch_value(launch)))
    workspace.mark_process_started("execution-1", 101)
    artifacts = worker_artifact_root(workspace)
    assert artifacts is not None
    output = artifacts / request.stage_name / "primary.json"
    output.write_bytes(b'{"companion":"values.bin"}')
    (output.parent / "values.bin").write_bytes(b"companion-bytes")
    (output.parent / "catalog").mkdir()
    (output.parent / "catalog" / "checkpoint").write_bytes(b"checkpoint")
    result = StageWorkerResult(schema_version=1, run_uri=f"loom-agent:{request.assignment_id}", stage_name=request.stage_name,
        attempt=request.attempt, status=StageStatus.SUCCEEDED, started_at="2020-01-01T00:00:00Z",
        finished_at="2020-01-01T00:00:01Z", executor_name="local",
        outputs={"result": ArtifactRef("build/result", output.as_uri(), "bytes", checksum="sha256:" + hashlib.sha256(output.read_bytes()).hexdigest())},
        executor_metadata={})
    if second_output:
        companion = output.parent / "values.bin"
        result = replace(result, outputs={**result.outputs, "companion": ArtifactRef(
            "build/companion", companion.as_uri(), "bytes",
            checksum="sha256:" + hashlib.sha256(companion.read_bytes()).hexdigest())})
    workspace.persist_worker_result(result)
    return workspace, profile, launch, result


@pytest.mark.parametrize("consumer", ["commit", "action_result"])
def test_shared_commit_verifies_one_closure_and_every_output_association(tmp_path, monkeypatch, consumer):
    from loom.queue import _shared_publication as publication
    from loom.pipeline.stores.errors import ArtifactStoreError

    workspace, profile, _, _ = _shared_publication_workspace(tmp_path, second_output=True)
    report = workspace.retain_outputs()
    outputs = publication.publish(workspace.request(), report, profile.shared_roots,
                                  agent_id="agent-1", fence="fence-1")
    from loom.queue._action_result_resolution import ActionResultResolution

    verify = (publication.verify_outputs if consumer == "commit" else
              object.__new__(ActionResultResolution)._verify_artifacts)
    original = publication.read_receipt
    checked = []

    def inspect(*args, **kwargs):
        checked.append(args[0])
        return original(*args, **kwargs)

    monkeypatch.setattr(publication, "read_receipt", inspect)
    from loom.queue._phase_timing import PhaseTimings, observe_phases
    from loom.pipeline.stores.shared_artifacts import binding

    timings = PhaseTimings()
    with observe_phases(timings.observe):
        verify(outputs)
    assert len(checked) == 1
    reference = binding(outputs["result"].metadata)
    assert reference is not None
    receipt = cast(dict[str, Any], original(checked[0], reference))
    span, = cast(list[dict[str, Any]], timings.spans)
    assert span["attributes"] == {
        "publication_id": reference["publication_id"],
        "member_count": len(receipt["members"]),
        "payload_bytes": sum(member["size_bytes"] for member in receipt["members"]),
    }
    # Each logical association is still checked when another output already
    # verified the same inventory. The closure itself remains byte-identical.
    with pytest.raises(ArtifactStoreError, match="association"):
        verify({"result": outputs["result"], "companion": outputs["result"]})
    verify(outputs)
    assert len(checked) == 3  # New operations never reuse prior filesystem proof.
    Path(outputs["companion"].uri.removeprefix("file://")).write_bytes(b"corrupted")
    with pytest.raises(ArtifactStoreError, match="closure integrity"):
        verify(outputs)


def test_reuse_inputs_hash_each_tree_once_and_verify_the_producer_ports(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from loom.queue import _shared_publication as publication
    from loom.queue._action_result_resolution import ActionResultResolution, _InputUnavailable
    from loom.queue._phase_timing import PhaseTimings

    stages, outputs = {}, {}
    for name in ("a", "b"):
        root = tmp_path / name
        root.mkdir()
        workspace, profile, _, _ = _shared_publication_workspace(root, second_output=True)
        outputs[name] = publication.publish(workspace.request(), workspace.retain_outputs(), profile.shared_roots,
                                            agent_id="agent-1", fence="fence-1")
        stages[name] = SimpleNamespace(
            stage_name=name, latest_commit=SimpleNamespace(to_dict=lambda node=name: {"node": node}),
            artifact_facts=[SimpleNamespace(artifact_name=k, artifact=v) for k, v in outputs[name].items()],
        )
    def port(alias, stage, output):
        return SimpleNamespace(input_name=alias, source_stage=stage, source_output=output)

    plan = SimpleNamespace(bound_inputs={"left": port("left", "a", "result")},
                           pending_inputs=[port("extra", "a", "companion"), port("alias", "a", "result"),
                                           port("right", "b", "result")])
    resolver = object.__new__(ActionResultResolution)
    snapshot = SimpleNamespace(stages=tuple(stages.values()))
    reads = []
    read = publication.read_receipt

    def measure(tree, reference):
        reads.append(tree)
        return read(tree, reference)

    monkeypatch.setattr(publication, "read_receipt", measure)
    verified = resolver._verified_inputs(plan, snapshot, PhaseTimings())
    assert verified is not None
    inputs = {k: (v["commit"]["node"], v["output_port"]) for k, v in cast(dict[str, Any], verified).items()}
    assert inputs == {"left": ("a", "result"), "extra": ("a", "companion"),
                                          "alias": ("a", "result"), "right": ("b", "result")}
    assert len(reads) == len(set(reads)) == 2
    companion = next(fact for fact in stages["a"].artifact_facts if fact.artifact_name == "companion")
    for invalid in (outputs["a"]["result"], replace(outputs["a"]["companion"], checksum="sha256:" + "0" * 64)):
        companion.artifact = invalid
        with pytest.raises(_InputUnavailable) as wrong:
            resolver._verified_inputs(plan, snapshot, PhaseTimings())
        assert wrong.value.detail["input_port"] == "extra"
    companion.artifact = outputs["a"]["companion"]
    Path(companion.artifact.uri.removeprefix("file://")).write_bytes(b"changed after verification")
    with pytest.raises(_InputUnavailable) as changed:
        resolver._verified_inputs(plan, snapshot, PhaseTimings())
    assert changed.value.detail["input_port"] == "left"


def test_publication_rechecks_inventory_binding_before_acceptance(tmp_path):
    from loom.queue import _shared_publication as publication
    from loom.pipeline.stores.atomic import atomic_write_bytes
    from loom.pipeline.stores.shared_artifacts import RECEIPT

    workspace, profile, _, _ = _shared_publication_workspace(tmp_path)
    prepared = publication.prepare_publication(workspace.request(), workspace.retain_outputs(),
                                              profile.shared_roots, agent_id="agent-1", fence="fence-1")
    receipt = prepared.available / RECEIPT
    atomic_write_bytes(receipt, receipt.read_bytes())
    with pytest.raises(QueueConflictError, match="binding changed"):
        publication.accept_publication(prepared)
    assert not prepared.final.exists()


@pytest.mark.parametrize("member", ["/host/private", "../outside", "nested/../../outside", "file:private", "http:private", "nested\\outside"])
def test_shared_output_metadata_rejects_external_member_locations(tmp_path, member):
    workspace, _, _, result = _shared_publication_workspace(tmp_path)
    report = workspace._retain_outputs(result)
    descriptor = report.outputs[0]
    with pytest.raises(QueueServiceError, match="member path|paths or URLs"):
        replace(descriptor, metadata={**descriptor.metadata, "diagnostic_index": {"path": member}})


def test_completed_shared_container_reports_and_publishes_without_original_input(tmp_path):
    from loom.queue._shared_publication import publish
    from loom.queue._agent_process_supervisor import _launch_from_value

    workspace, profile, launch, _ = _shared_publication_workspace(tmp_path, container=True, data=True)
    original_digest = launch.spec_digest
    original_command = launch.container_command
    (tmp_path / "data").rename(tmp_path / "unavailable-input")

    retained_launch = workspace.supervisor_launch_json()
    assert retained_launch is not None
    restored = _launch_from_value(json.loads(retained_launch))
    assert restored.spec_digest == original_digest
    assert restored.container_command == original_command
    report = workspace.retain_outputs()
    assert report.status is StageStatus.SUCCEEDED
    assert report.executor_metadata is not None
    assert report.executor_metadata.get("resource_controls") is not None
    refs = publish(workspace.request(), report, profile.shared_roots, agent_id="agent-1", fence="fence-1")
    assert workspace.retain_outputs() == report
    assert publish(workspace.request(), report, profile.shared_roots, agent_id="agent-1", fence="fence-1") == refs


@pytest.mark.parametrize("container", [False, True])
def test_shared_publication_replay_keeps_complete_closure_and_native_identity(tmp_path, container):
    from loom.queue._shared_publication import publish
    from loom.queue._agent_process_supervisor import _launch_from_value
    from loom.pipeline.stores.shared_artifacts import binding
    workspace, profile, launch, _ = _shared_publication_workspace(tmp_path, container=container)
    original_digest = launch.spec_digest
    original_argv = launch.command_argv
    from loom.queue._phase_timing import PhaseTimings, observe_phases

    timings = PhaseTimings()
    report = workspace.retain_outputs()
    retention_events = [payload for _, _, payload in workspace.pending_events()
                        if payload.get("kind") == "native_timing"]
    assert len(retention_events) == 1
    timings.observe(dict(retention_events[0]))
    assert report.schema_version == 6
    assert report.output_kind == "shared"
    assert _RemoteExecutionReport.from_dict(report.to_dict()) == report
    with observe_phases(timings.observe):
        refs = publish(workspace.request(), report, profile.shared_roots, agent_id="agent-1", fence="fence-1")
    # Recovery decodes the retained launch before retaining outputs again.
    retained = workspace.supervisor_launch_json()
    assert retained is not None
    restored = _launch_from_value(json.loads(retained))
    assert restored.spec_digest == original_digest
    assert restored.command_argv == original_argv
    from loom.queue._shared_publication import staging_tree
    assert not staging_tree(workspace.request(), profile.shared_roots, "agent-1").exists()
    assert workspace.retain_outputs() == report
    assert publish(workspace.request(), report, profile.shared_roots, agent_id="agent-1", fence="fence-1") == refs
    tree = Path(refs["result"].uri.removeprefix("file://")).parent
    assert (tree / "values.bin").read_bytes() == b"companion-bytes"
    assert (tree / "catalog" / "checkpoint").read_bytes() == b"checkpoint"
    publication = binding(refs["result"].metadata)
    assert publication is not None
    assert publication["primary"] == "primary.json"
    from loom.pipeline.stores.shared_artifacts import read_receipt

    receipt = cast(dict[str, Any], read_receipt(tree, publication))
    audited = [span for span in cast(list[dict[str, Any]], timings.spans) if span["action"] in {
        "publication_inventory_hash", "publication_sync",
    }]
    assert [span["action"] for span in audited] == [
        "publication_inventory_hash", "publication_inventory_hash", "publication_sync",
    ]
    for span in audited:
        assert span["attributes"] == {
            "publication_id": publication["publication_id"],
            "member_count": len(receipt["members"]),
            "payload_bytes": sum(member["size_bytes"] for member in receipt["members"]),
        }
    assert not (workspace.root / "retained-outputs").exists()
    with pytest.raises(QueueConflictError, match="identity"):
        publish(workspace.request(), report, profile.shared_roots, agent_id="agent-1", fence="obsolete-fence")
    assert (tree / "values.bin").is_file()


@pytest.mark.parametrize("damage", [None, "primary", "companion", "receipt", "missing_receipt"])
def test_shared_publication_replay_prefers_verified_final_over_old_empty_staging(tmp_path, damage):
    from loom.queue._shared_publication import publish, staging_tree

    workspace, profile, _, _ = _shared_publication_workspace(tmp_path, container=True)
    report = workspace.retain_outputs()
    refs = publish(workspace.request(), report, profile.shared_roots, agent_id="agent-1", fence="fence-1")
    final = Path(refs["result"].uri.removeprefix("file://")).parent
    # Older installed supervisors recreated this empty mount path during replay.
    staging = staging_tree(workspace.request(), profile.shared_roots, "agent-1", create=True)
    receipt = final / ".loom-publication.json"
    if damage == "primary":
        (final / "primary.json").write_bytes(b"changed")
    elif damage == "companion":
        (final / "values.bin").write_bytes(b"changed")
    elif damage == "receipt":
        receipt.write_bytes(b"{}")
    elif damage == "missing_receipt":
        receipt.unlink()
    before = {p.relative_to(final): p.read_bytes() for p in final.rglob("*") if p.is_file()}
    if damage is None:
        assert workspace.retain_outputs() == report
    else:
        with pytest.raises(QueueConflictError):
            workspace.retain_outputs()
    assert list(staging.iterdir()) == []
    assert {p.relative_to(final): p.read_bytes() for p in final.rglob("*") if p.is_file()} == before


@pytest.mark.parametrize("limit,value,error", [
    ("max_members", 2, "budget=max_members limit=2 observed_at_least=3"),
    ("max_payload_bytes", 1, "budget=max_payload_bytes limit=1 observed_at_least="),
    ("max_manifest_bytes", 64, "budget=max_manifest_bytes limit=64 observed_at_least="),
])
def test_shared_publication_budget_excess_never_publishes(tmp_path, limit, value, error):
    limits = {"max_members": 1024, "max_payload_bytes": 256 * 1024 * 1024, "max_manifest_bytes": 1024 * 1024}
    limits[limit] = value
    workspace, _, _, _ = _shared_publication_workspace(tmp_path, limits=limits)
    with pytest.raises((QueueConflictError, QueueServiceError), match=error):
        workspace.retain_outputs()
    assert not (tmp_path / "shared" / "loom-artifacts").exists()


@pytest.mark.parametrize("change", ["missing", "changed", "unlisted", "symlink", "fifo"])
def test_shared_publication_rejects_interrupted_or_changed_closure(tmp_path, change):
    from loom.queue._shared_publication import publish
    import os
    workspace, profile, _, result = _shared_publication_workspace(tmp_path)
    report = workspace.retain_outputs()
    tree = Path(result.outputs["result"].uri.removeprefix("file://")).parent
    companion = tree / "values.bin"
    if change == "changed":
        companion.write_bytes(b"different")
    elif change == "unlisted":
        (tree / "late-member").write_bytes(b"late writer")
    else:
        companion.unlink()
        if change == "symlink":
            companion.symlink_to(tree / "primary.json")
        elif change == "fifo":
            os.mkfifo(companion)
    with pytest.raises(QueueConflictError):
        publish(workspace.request(), report, profile.shared_roots, agent_id="agent-1", fence="fence-1")
    assert not (tmp_path / "shared" / "loom-artifacts").exists()


def test_shared_attempts_and_container_mounts_are_disjoint_and_narrow(tmp_path):
    from loom.queue._shared_publication import staging_tree
    first, profile, launch, _ = _shared_publication_workspace(tmp_path, container=True)
    second, _, _, _ = _shared_publication_workspace(tmp_path, assignment_id="assignment-2", container=True)
    first_tree = staging_tree(first.request(), profile.shared_roots, "agent-1")
    second_tree = staging_tree(second.request(), profile.shared_roots, "agent-1")
    assert first_tree != second_tree and first_tree.is_dir() and second_tree.is_dir()
    argv = launch.container_command.argv
    assert any(str(first_tree) in arg and ":rw" in arg for arg in argv)
    assert not any(str(second_tree) in arg for arg in argv)
    assert not any(arg.startswith(str(tmp_path / "shared") + ":") for arg in argv)


def test_shared_input_descriptor_preserves_primary_checksum_contract(tmp_path):
    from loom.queue._shared_publication import publish
    workspace, profile, _, _ = _shared_publication_workspace(tmp_path)
    ref = publish(workspace.request(), workspace.retain_outputs(), profile.shared_roots,
                  agent_id="agent-1", fence="fence-1")["result"]
    retained = ArtifactRef.from_dict({**ref.to_dict(), "checksum": "sha256:" + "0" * 64})
    with pytest.raises(QueueServiceError, match="integrity"):
        _RemoteArtifact.from_local_ref(transfer_id="candidate-input", logical_name="result", ref=retained)


def test_remote_input_admits_historical_publication_under_increased_root_budget(tmp_path):
    from loom.pipeline.planning.fingerprints import _artifact_identity
    from loom.queue.shared_execution import SHARED_EXECUTION_SCOPE, qualifications, stage_scope
    from loom.queue._shared_publication import publish, resolve_input

    workspace, profile, _, _ = _shared_publication_workspace(tmp_path)
    ref = publish(workspace.request(), workspace.retain_outputs(), profile.shared_roots,
                  agent_id="agent-1", fence="fence-1")["result"]
    descriptor, _ = _RemoteArtifact.from_local_ref(transfer_id="historical-input", logical_name="source", ref=ref)
    roots = cast(dict[str, Any], thaw_plain_data(profile.shared_roots))
    roots["outputs"]["publication"] = {
        "max_members": 1_000_000, "max_payload_bytes": 274_877_906_944,
        "max_manifest_bytes": 536_870_912,
    }
    request = workspace.request()
    original = StageFingerprintRecord.from_dict(request.fingerprint)

    def consumer_request():
        scope = stage_scope({}, {}, {"roots": qualifications(roots)})
        fingerprint = StageFingerprintRecord.create(
            algorithm=original.algorithm,
            payload=replace(original.payload,
                bound_inputs={"source": _artifact_identity(ref, source_stage="seed", source_output="data")},
                fingerprint_fields={SHARED_EXECUTION_SCOPE: scope}),
            inputs_summary=original.inputs_summary,
        )
        return replace(request, inputs=(descriptor,), fingerprint=fingerprint.to_dict())

    received = _ResidentAssignmentBundle.from_remote_dict(consumer_request().to_dict())
    assert received.inputs[0].metadata == ref.metadata
    assert resolve_input(received.inputs[0], roots).read_bytes() == b'{"companion":"values.bin"}'
    roots["outputs"]["publication"]["max_members"] = 1
    with pytest.raises(QueueServiceError, match="input root or budget"):
        _ResidentAssignmentBundle.from_remote_dict(consumer_request().to_dict())


def test_execution_binding_preserves_original_identity_and_container_visibility(tmp_path):
    from loom.queue._execution_binding import execution_binding, _container_state_root
    from loom.pipeline.stores import LocalRunStore, path_to_run_uri
    from loom.pipeline.execution.models import StageWorkerRequest
    from loom.pipeline.execution.errors import RunRequestError

    profile = _profile(tmp_path)
    launch = profile.launch_profile
    bundle = _request(profile)
    workspace = _ResidentAssignmentWorkspace(tmp_path / "agent-binding", bundle.assignment_id)
    workspace.persist_request(bundle, profile)
    worker = workspace.worker_request()
    original = replace(worker, run_uri=path_to_run_uri(tmp_path / "runs" / "original-run"))
    store = LocalRunStore(tmp_path / "runs")
    local = execution_binding(original, profile.descriptor.environment_fingerprint, store=store, launch=launch)
    assert local["origin_run_id"] == "original-run"
    assert local["origin_node_id"] == original.stage_name
    assert local["run_state_root"] == str(tmp_path / "runs" / "original-run")
    remote = execution_binding(original, profile.descriptor.environment_fingerprint)
    assert remote["run_state_root"] is None
    assert cast(Any, bundle.worker_metadata["loom.execution_binding"])["origin_run_id"] == "run-opaque-1"
    bad = cast(Any, original.to_dict())
    bad["metadata"]["loom.execution_binding"] = {**local, "origin_node_id": "other"}
    with pytest.raises(RunRequestError):
        StageWorkerRequest.from_dict(bad)
    binding = {
        "kind": "apptainer", "container": {"image": {"reference": str(tmp_path / "image.sif")},
        "mounts": [{"source": str(tmp_path / "runs"), "target": "/durable", "mode": "rw"}]},
        "options": {"command": "/usr/bin/apptainer"}, "python_executable": "python", "daemon_endpoint": None,
    }
    container = replace(launch, container=binding)
    assert _container_state_root(tmp_path / "runs" / "original-run", container) == "/durable/original-run"
    binding["container"]["mounts"][0]["mode"] = "ro"
    assert _container_state_root(tmp_path / "runs" / "original-run", replace(launch, container=binding)) is None
    binding["container"]["mounts"] = []
    assert _container_state_root(tmp_path / "runs" / "original-run", replace(launch, container=binding)) is None


def _assignment_reference_fixture(tmp_path):
    from loom.queue._shared_assignment import publish
    from loom.queue.shared_execution import SHARED_EXECUTION_SCOPE
    root = tmp_path / "control"
    root.mkdir()
    (root / "challenge").write_bytes(b"same-root")
    roots = {"control": {"host_path": str(root), "container_path": None, "access": "rw",
        "challenge": {"path": "challenge", "sha256": hashlib.sha256(b"same-root").hexdigest()}}}
    profile = replace(_profile(tmp_path), shared_roots=roots)
    base = _request(profile)
    record = StageFingerprintRecord.from_dict(base.fingerprint)
    record = StageFingerprintRecord.create(algorithm="sha256", payload=replace(record.payload,
        fingerprint_fields={SHARED_EXECUTION_SCOPE: {"capability": "shared-execution-v1", "roots": {}, "locations": []}}), inputs_summary=record.inputs_summary)
    request = replace(base, fingerprint=record.to_dict())
    encoded = json.dumps(request.to_dict(), sort_keys=True, separators=(",", ":"))
    ref = cast(dict[str, Any], publish(encoded, request, root_id="control", roots=roots, session_id="session-1", issuer_epoch="epoch-1"))
    return profile, request, encoded, ref, root / ref["location"]["path"]


def test_assignment_payload_publication_is_no_clobber_and_control_only(tmp_path):
    from loom.queue._shared_assignment import publish, resolve, require_root
    profile, request, encoded, ref, path = _assignment_reference_fixture(tmp_path)
    assert resolve(ref, profile, session_id="session-1") == request
    assert publish(encoded, request, root_id="control", roots=profile.shared_roots, session_id="session-1", issuer_epoch="epoch-1") == ref
    with pytest.raises(QueueConflictError, match="size mismatch|conflicts"):
        publish(encoded + " ", request, root_id="control", roots=profile.shared_roots, session_id="session-1", issuer_epoch="epoch-1")
    assert path.read_bytes() == encoded.encode()
    with pytest.raises(QueueServiceError, match="assignment_payload_root_id"):
        require_root(None, profile.shared_roots, request.profile)
    with pytest.raises(QueueServiceError, match="mapped and writable"):
        require_root("missing", profile.shared_roots, request.profile)
    with pytest.raises(QueueServiceError, match="not qualified"):
        require_root("control", profile.shared_roots, replace(request.profile, shared_roots={}))
    alternate = Path("/proc/self/root") / path.parents[1].relative_to("/")
    remote = replace(profile, shared_roots={"control": {**cast(dict[str, Any], profile.shared_roots["control"]), "host_path": str(alternate)}})
    assert resolve(ref, remote, session_id="session-1") == request


@pytest.mark.parametrize("damage", ["missing", "truncated", "extra", "changed", "symlink", "parent_symlink", "duplicate", "nonfinite", "identity", "profile", "session", "version", "escape"])
def test_assignment_reference_fails_before_workspace_and_can_replay(tmp_path, damage):
    from loom.queue._shared_assignment import reference, resolve
    profile, request, encoded, ref, path = _assignment_reference_fixture(tmp_path)
    original = json.loads(json.dumps(ref))
    if damage == "missing":
        path.unlink()
    elif damage in {"truncated", "extra", "changed"}:
        path.write_bytes({"truncated": encoded[:-1].encode(), "extra": (encoded + " ").encode(), "changed": encoded.replace("build", "fault").encode()}[damage])
    elif damage == "symlink":
        other = path.with_suffix(".other")
        path.rename(other)
        path.symlink_to(other)
    elif damage == "parent_symlink":
        parent = path.parent
        parent.rename(parent.with_suffix(".other"))
        parent.symlink_to(parent.with_suffix(".other"), target_is_directory=True)
    elif damage in {"duplicate", "nonfinite"}:
        data = ('{"assignment_id":"duplicate",' + encoded[1:]) if damage == "duplicate" else encoded.replace('"attempt":1', '"attempt":NaN')
        path.write_text(data)
        ref.update(size_bytes=len(data.encode()), sha256=hashlib.sha256(data.encode()).hexdigest())
    elif damage == "identity":
        ref["attempt_id"] = "another-attempt"
    elif damage == "profile":
        ref["profile_id"] = "another-profile"
    elif damage == "session":
        ref["session_id"] = "another-session"
    elif damage == "version":
        ref["schema_version"] = 2
    else:
        ref["location"]["path"] = "../escape"
    with pytest.raises((QueueServiceError, QueueConflictError)):
        resolve(cast(dict, reference(ref)), profile, session_id="session-1")
    if damage == "parent_symlink":
        path.parent.unlink()
        path.parent.with_suffix(".other").rename(path.parent)
    if path.is_symlink():
        path.unlink()
    path.write_text(encoded)
    assert resolve(cast(dict, reference(original)), profile, session_id="session-1") == request


@pytest.mark.parametrize("retired", [False, True])
def test_unresolved_reference_journal_current_restart_and_retired_refusal(tmp_path, retired):
    profile, request, encoded, ref, path = _assignment_reference_fixture(tmp_path)
    agent_root = tmp_path / "agent"
    LocalDaemon.initialize_agent_root(agent_root)
    with sqlite3.connect(agent_root / "control.sqlite") as conn:
        if retired:
            conn.execute("ALTER TABLE agent_session_references DROP COLUMN reference_json")
        conn.execute("INSERT INTO agent_poll_state_local VALUES ('session-1', 'availability-1', 1, 'digest', 'PENDING', NULL)")
    if retired:
        before = {p: p.read_bytes() for p in agent_root.rglob("*") if p.is_file()}
        with pytest.raises(QueueServiceError, match="schema is incomplete"):
            _RemoteAgentJournal(agent_root)
        assert {p: p.read_bytes() for p in agent_root.rglob("*") if p.is_file()} == before
        return
    result = {"result": "assignment", "sequence": 1, "coordinator_epoch": "new-epoch", "request": ref}
    journal = _RemoteAgentJournal(agent_root)
    journal.complete_poll("session-1", 1, result)
    journal.close()
    path.unlink()
    journal = _RemoteAgentJournal(agent_root)
    try:
        assert journal.has_unresolved_assignment_references()
        assert journal.delivery_request("session-1", request.assignment_id) == ref
        journal.complete_poll("session-1", 1, result)
        with sqlite3.connect(agent_root / "control.sqlite") as conn:
            assert json.loads(conn.execute("SELECT result_json FROM agent_poll_state_local").fetchone()[0]) == result
        assert not _ResidentAssignmentWorkspace(agent_root, request.assignment_id).has_request()
    finally:
        journal.close()


def _preparation_output(tmp_path):
    from tests.unit.loom.test_preparation_report import _write
    from loom.queue._preparation_report_transfer import frame

    logical, store, reference, companion = _write(tmp_path / "source")
    data, transfer = frame(reference, store.local_path(reference))
    item = _RemoteOutputArtifact(
        transfer_id="output-report",
        logical_name="report",
        digest=hashlib.sha256(data).hexdigest(),
        size_bytes=len(data),
        artifact_id=reference.artifact_id,
        artifact_type=reference.artifact_type,
        codec_key=reference.codec_key,
        artifact_schema_version=reference.schema_version,
        fingerprint=reference.fingerprint,
        producer_stage=reference.producer_stage,
        created_at=reference.created_at,
        metadata=reference.metadata,
        preparation_report_transfer=transfer,
    )
    return logical, reference, companion, data, item


def test_native_preparation_transfer_publishes_pair_and_restores_original_primary(
    tmp_path,
):
    from loom.queue._preparation_report_transfer import publish
    from loom.preparation import load_preparation_report

    logical, original, _companion, data, item = _preparation_output(tmp_path)
    wrapper = tmp_path / "relay" / "report"
    wrapper.parent.mkdir()
    wrapper.write_bytes(data)
    with pytest.raises(QueueConflictError):
        item.local_ref(wrapper)  # A JSON ArtifactRef must never point to framing.
    published = publish(item, wrapper)
    assert replace(original, uri=published.uri) == published
    assert published.checksum != "sha256:" + item.digest
    assert "preparation_report_transfer" not in published.metadata
    from loom.io.uris import uri_to_path

    primary = Path(uri_to_path(published.uri))
    assert load_preparation_report(published, primary) == {
        **logical,
        "report_format": "loom.preparation_report.v3",
    }
    prior = {
        path: (path.read_bytes(), path.stat().st_mtime_ns)
        for path in primary.parent.iterdir()
    }
    assert publish(item, wrapper) == published
    assert {
        path: (path.read_bytes(), path.stat().st_mtime_ns) for path in prior
    } == prior


@pytest.mark.parametrize(
    "damage",
    [
        "old_result",
        "future_result",
        "unmarked_result",
        "null_header",
        "bool_header",
        "future_header",
        "missing_member",
        "outside",
        "equal_paths",
        "overflow",
        "wrong_role",
    ],
)
def test_native_pair_wire_admission_rejects_role_versions_and_header_damage(
    tmp_path, damage
):
    from copy import deepcopy
    from loom.queue._remote_stage_execution import _RemoteExecutionReport

    _logical, _ref, _companion, _data, item = _preparation_output(tmp_path)
    report = _RemoteExecutionReport(
        assignment_id="assignment-report",
        stage_name="prepare",
        attempt=1,
        status=StageStatus.SUCCEEDED,
        started_at="2020-01-01T00:00:00Z",
        finished_at="2020-01-01T00:00:01Z",
        executor_name="local",
        outputs=(item,),
        resource_controls=(),
        process_created=True,
        executor_metadata={},
        output_kind="preparation_report",
    ).to_dict()
    report = cast(Any, report)
    assert _RemoteExecutionReport.from_dict(report).outputs[0] == item
    damaged = deepcopy(report)
    descriptor = damaged["outputs"][0]
    transfer = descriptor["preparation_report_transfer"]
    if damage == "old_result":
        damaged["schema_version"] = 3
    elif damage == "future_result":
        damaged["schema_version"] = 7
    elif damage == "unmarked_result":
        descriptor.pop("preparation_report_transfer")
    elif damage == "null_header":
        descriptor["preparation_report_transfer"] = None
    elif damage == "bool_header":
        transfer["schema_version"] = True
    elif damage == "future_header":
        transfer["schema_version"] = 2
    elif damage == "missing_member":
        transfer.pop("companion")
    elif damage == "outside":
        transfer["companion"]["path"] = "../report.composition.json"
    elif damage == "equal_paths":
        transfer["companion"]["path"] = transfer["primary"]["path"]
    elif damage == "overflow":
        transfer["companion"]["size_bytes"] = MAX_TRANSFER_BYTES
    else:
        descriptor["logical_name"] = "another-output"
    with pytest.raises((QueueServiceError, QueueConflictError)):
        _RemoteExecutionReport.from_dict(damaged)


@pytest.mark.parametrize("damage", ["truncated", "trailing", "member", "symlink"])
def test_native_pair_rejects_damaged_framing_before_any_publication(tmp_path, damage):
    from loom.queue._preparation_report_transfer import publish

    _logical, _ref, _companion, data, item = _preparation_output(tmp_path)
    wrapper = tmp_path / "relay" / "report"
    wrapper.parent.mkdir()
    if damage == "truncated":
        data = data[:-1]
    elif damage == "trailing":
        data += b"x"
    elif damage == "member":
        data = b"x" + data[1:]
    wrapper.write_bytes(data)
    if damage == "symlink":
        other = wrapper.with_name("outside")
        wrapper.rename(other)
        wrapper.symlink_to(other)
    with pytest.raises(QueueConflictError):
        publish(item, wrapper)
    assert not (wrapper.parent / "report-publication").exists()


def test_native_pair_framing_refuses_primary_changed_after_sdk_validation(tmp_path, monkeypatch):
    from loom.io.uris import uri_to_path
    from loom.queue import _preparation_report_transfer as transfer

    _logical, reference, _companion, _data, _item = _preparation_output(tmp_path)
    primary = uri_to_path(reference.uri)
    original = primary.read_bytes()
    load = transfer.load_preparation_report

    def load_then_change(reference, path):
        report = load(reference, path)
        # A reachable mutable filesystem boundary: JSON meaning is unchanged,
        # but the bytes no longer belong to the original committed reference.
        path.write_bytes(path.read_bytes() + b" ")
        return report

    monkeypatch.setattr(transfer, "load_preparation_report", load_then_change)
    with pytest.raises(QueueConflictError, match="primary changed after SDK validation"):
        transfer.frame(reference, primary)
    assert primary.read_bytes() == original + b" "
    assert reference.checksum == "sha256:" + hashlib.sha256(original).hexdigest()
