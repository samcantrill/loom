"""Durable preparation through native coordinator admission and worker execution."""

from __future__ import annotations

from tests.support.preparation_reports import load_report

from dataclasses import replace
from collections.abc import Mapping
import json
from pathlib import Path
import sqlite3
import sys
import socket
from threading import Event
from concurrent.futures import ThreadPoolExecutor
import io
from time import monotonic, sleep
from typing import Any, cast

import pytest

from loom.coordinator import CoordinatorClient, CoordinatorClientError, RunRequest
from loom.artifacts import ArtifactRef
from loom.serialization import ensure_plain_data, stable_json_bytes
from loom.pipeline.stores import LocalArtifactStore, LocalRunStore
from loom.io.uris import uri_to_path
from loom.pipeline.execution.models import ExecutionFailure, StageWorkerResult
from loom.pipeline.cleanup import (
    CleanupManagedRoot,
    CleanupSafetyReason,
    CleanupTargetKind,
    CleanupTargetRef,
    assess_local_target_safety,
)
from loom.preparation import CoordinatorPreparation
from loom.queue import CoordinatorSchedulingReload, LocalDaemon, LocalDaemonAdmissionRequest, LocalDaemonOperation, LocalDaemonSocketServer
from loom.coordinator import CoordinatorOperatorClient
from loom.queue.deployment import load_coordinator_service_config
from loom.queue.preparation import PreparationSource, PrepareRunRequest
from loom.queue._remote_stage_execution import ResidentProfileDescriptor
from loom.queue.managed_local_preparation import prepare_managed_run
from loom.pipeline.orchestration import ExecutionRequirement
from loom.queue.errors import QueueConflictError, QueueServiceError
from loom.queue._preparation_operations import PreparationNotAccepted
from loom.queue._remote_stage_execution import (
    REGULAR_FILE_RELAY_CAPABILITY,
    REMOTE_EXECUTION_CAPABILITY,
    ResidentExecutionProfile,
    _ResidentAssignmentWorkspace,
)
from loom.queue.agent_session_transport import (
    AgentTlsClientConfig,
    AgentTlsServerConfig,
    LocalDaemonAgentHttpClient,
    LocalDaemonAgentHttpServer,
    _resident_provider_descriptors,
)
from loom.queue.agent_sessions import AgentOffer, AgentRegistration
from loom.queue.preparation import PREPARATION_INPUT_CAPABILITY, PREPARATION_STAGED_INPUT_CAPABILITY
from loom.queue.resident_readiness import (
    ResidentReadinessRequirements,
    qualified_resident_profile,
)
from tests.support.mutual_tls import certificate_fingerprint, mutual_tls_credentials
from loom.queue._managed_local import (
    AtomResourceProvider,
    ManagedAssignment,
    SQLiteAgentJournal,
)
from loom.cli.main import main


pytestmark = [pytest.mark.integration, pytest.mark.optional_dependency]


def _service(tmp_path: Path, *, mode: str = "shared", local: bool = False):
    pytest.importorskip("weave")
    repository = Path(__file__).resolve().parents[3]
    projects = tmp_path / "projects"
    projects.mkdir()
    (projects / "pipeline.yaml").write_text(
        json.dumps(
            {
                "pipeline": {
                    "name": "example",
                    "stages": [
                        {
                            "name": "produce",
                            "factory": {
                                "_target_": "tests.support.pipeline_execution_stages.JsonProducerStage"
                            },
                            "config": {"value": 41},
                            "resources": {
                                "entries": {
                                    "cpu": {"kind": "cpu", "amount": 1, "unit": "count"}
                                }
                            },
                            "outputs": {
                                "data": {
                                    "artifact_type": "json",
                                    "codec_key": "json.v1",
                                }
                            },
                        }
                    ],
                },
                "runtime": {"executor": "local"},
            }
        )
    )
    agent = tmp_path / "agent.json"
    agent.write_text(
        json.dumps(
            {
                "schema_version": 3,
                "kind": "loom.local-agent-service",
                "agent_root": "deployment/agent",
                "resident_profiles": [
                    {
                        "descriptor": {
                            "profile_id": "existing",
                            "revision": "v1",
                            "project_fingerprint": "project",
                            "environment_fingerprint": "environment",
                            "executor_fingerprint": "executor",
                        },
                        "project_root": str(repository),
                        "python_executable": sys.executable,
                        "cpu_capacity": 1,
                        "memory_capacity_bytes": 0,
                        "gpu_devices": [],
                        "environment": {},
                        "preparation_shared_roots": {"projects": "snapshots"},
                        "readiness": {"imports": ["loom", "loom.preparation", "weave"]},
                    }
                ],
            }
        )
    )
    agent.chmod(0o600)
    coordinator = tmp_path / "coordinator.json"
    coordinator.write_text(
        json.dumps(
            {
                "schema_version": 3,
                "kind": "loom.coordinator-service",
                "deployment_root": "deployment",
                "run_store_root": "runs",
                "machine_id": "coordinator",
                "poll_interval_seconds": 0.01,
                "max_accepted_time_step_seconds": 60,
                "local_agent": {"config": "agent.json", "env_file": None},
                "remote_profiles": [],
                "agent_server": None,
                "agent_policy": {
                    "revision": "v1",
                    "agents": [],
                    "principals": [],
                    "local_owner": {
                        "actions": ["scheduling_reload"],
                        "agent_ids": [],
                        "pools": [],
                    },
                },
                "authority": {"kind": "embedded"},
                "preparation": {
                    "source_roots": {
                        "projects": {
                            "path": "projects",
                            "shared_snapshot_root": "snapshots",
                        }
                    },
                    "profiles": {
                        "existing-project": {
                            "resident_profile_id": "existing",
                            "allowed_source_roots": ["projects"],
                            "source_modes": ["shared"],
                            "runtime_options": {"executor": "local"},
                        }
                    },
                },
            }
        )
    )
    coordinator.chmod(0o600)
    if mode == "staged":
        authored_agent = json.loads(agent.read_text())
        profile = authored_agent["resident_profiles"][0]
        profile.pop("preparation_shared_roots")
        profile["readiness"]["preparation_staged"] = True
        agent.write_text(json.dumps(authored_agent))
        authored = json.loads(coordinator.read_text())
        authored["preparation"]["source_roots"]["projects"].pop("shared_snapshot_root")
        authored["preparation"]["profiles"]["existing-project"]["source_modes"] = [mode]
        coordinator.write_text(json.dumps(authored))
    if local:
        authored = json.loads(coordinator.read_text())
        authored["preparation"]["profiles"]["existing-project"]["configuration_policy"] = "local"
        coordinator.write_text(json.dumps(authored))
    return load_coordinator_service_config(coordinator)


def _request(mode: str = "shared") -> PrepareRunRequest:
    return PrepareRunRequest(
        "prepare-1",
        "target-1",
        PreparationSource(mode, "projects", ".", ("pipeline.yaml",)),
        "pipeline.yaml",
        "existing-project",
    )


@pytest.mark.parametrize(("restart_after_authority_commit", "late_cancellation"), ((False, False), (True, False), (False, True), (True, True)))
def test_prepared_native_failed_admission_explicit_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    restart_after_authority_commit: bool,
    late_cancellation: bool,
) -> None:
    from weave import compose_config
    from loom.pipeline.status import StageStatus
    from loom.pipeline.stores import AuthorityStoreError, LifecycleReason
    from loom.pipeline.stores.authority import ExecutionFence
    from loom.pipeline.stores.sqlite_authority import SQLitePerRunAuthorityStore
    from loom.queue.local_daemon_execution import LocalDaemonExecution

    service = _service(tmp_path)
    pipeline_path = tmp_path / "projects" / "pipeline.yaml"
    authored = json.loads(pipeline_path.read_text())
    stage = authored["pipeline"]["stages"][0]
    other = {
        **json.loads(json.dumps(stage)),
        "name": "other",
        "depends_on": ["produce"],
    }
    authored["pipeline"]["stages"].append(other)
    stage["factory"]["_target_"] = (
        "tests.support.pipeline_execution_stages.FailOnceThenProduceStage"
    )
    stage["config"] = {"marker_path": str(tmp_path / "failed-once")}
    pipeline_path.write_text(json.dumps(authored))
    assert service.daemon.resident_worker_launch_profile is not None
    profile = ResidentProfileDescriptor.from_dict(
        service.daemon.resident_worker_launch_profile.descriptor
    )
    prepared = prepare_managed_run(
        service,
        compose_config(pipeline_path),
        "retry-target",
        execution_requirements={
            name: ExecutionRequirement(
                profile.project_fingerprint,
                profile.environment_fingerprint,
                profile.executor_fingerprint,
            )
            for name in ("produce", "other")
        },
    )
    LocalDaemon.initialize_deployment(service.daemon)
    daemon = LocalDaemon(service.daemon)
    server = LocalDaemonSocketServer(daemon, service.daemon.endpoint)
    daemon.start()
    server.start()
    store = LocalRunStore(service.daemon.run_store_root)
    authority = SQLitePerRunAuthorityStore(prepared.run_uri)
    if late_cancellation:
        from loom.queue import _coordinator_run_progress as progress
        from loom.queue.local_daemon import LocalDaemonAdmissionState

        failure_committed, allow_settlement = Event(), Event()
        settle = progress._settled_terminal_outcome

        def delay_terminal_observation(execution, uri, terminal, **kwargs):
            outcome = settle(execution, uri, terminal, **kwargs)
            if uri == prepared.run_uri and outcome.state is LocalDaemonAdmissionState.FAILED and not allow_settlement.is_set():
                failure_committed.set()
                return progress.LocalDaemonExecutionOutcome(LocalDaemonAdmissionState.ACTIVE, "action result settlement remains in flight")
            return outcome

        monkeypatch.setattr(progress, "_settled_terminal_outcome", delay_terminal_observation)
    ordinary = LocalDaemonAdmissionRequest("retry-item", prepared.run_uri)
    try:
        with CoordinatorClient.from_unix_socket(service.daemon.endpoint) as client:
            admitted = client.submit(ordinary)
            if late_cancellation:
                assert failure_committed.wait(20)
                cancellation = client.cancel("retry-item")
                assert cancellation.cancellation_operation_id
                allow_settlement.set()
            failed = client.wait("retry-item", timeout_seconds=25)
            if late_cancellation:
                assert failed.cancellation_operation_id == cancellation.cancellation_operation_id
                assert failed.blocked_reason == "authority_terminal_before_cancellation"
                assert authority.read_cancellation_epoch_receipt(prepared.run_uri, cancellation.cancellation_operation_id) is None
                with monkeypatch.context() as active_epoch:
                    active_epoch.setattr(LocalDaemonExecution, "cancellation_epoch_receipt", lambda *args: object())
                    with pytest.raises(CoordinatorClientError):
                        client.submit(LocalDaemonAdmissionRequest("retry-item", prepared.run_uri, resume_cancelled_revision=failed.revision))
                with pytest.raises(CoordinatorClientError):
                    client.submit(LocalDaemonAdmissionRequest("retry-item", prepared.run_uri, retry_failed_revision=failed.revision))
            else:
                with pytest.raises(CoordinatorClientError):
                    client.submit(LocalDaemonAdmissionRequest("retry-item", prepared.run_uri, resume_cancelled_revision=failed.revision))

            assert failed.state.value == "FAILED", failed
            snapshot = authority.open_run(prepared.run_uri)
            first_attempt = next(
                item for item in snapshot.stages if item.stage_name == "produce"
            ).attempts[0]
            assert first_attempt.status is StageStatus.FAILED
            retained_result = store.read_stage_worker_result(
                prepared.run_uri, "produce", attempt=1
            )
            assert retained_result is not None
            assert service.daemon.agent_root is not None
            with sqlite3.connect(
                uri_to_path(prepared.run_uri) / ".loom" / "authority.sqlite3"
            ) as conn:
                first_assignment = conn.execute(
                    "SELECT assignment_id FROM managed_attempt_bindings WHERE attempt_id = 'produce-1'"
                ).fetchone()[0]
            workspace = _ResidentAssignmentWorkspace(
                service.daemon.agent_root, first_assignment
            )
            retained_request = workspace.request()
            retained_workspace_result = (
                workspace.root / "worker-result.json"
            ).read_bytes()
            assert client.submit(ordinary) == failed
            with pytest.raises(CoordinatorClientError):
                client.submit(
                    LocalDaemonAdmissionRequest(
                        "retry-item",
                        prepared.run_uri,
                        retry_failed_revision=failed.revision + 1,
                    )
                )
            request = LocalDaemonAdmissionRequest(
                "retry-item",
                prepared.run_uri,
                **({"resume_cancelled_revision": failed.revision} if late_cancellation else {"retry_failed_revision": failed.revision}),
            )
            if restart_after_authority_commit:
                resume = LocalDaemonExecution.resume_failed_admission

                def interrupted_resume(self, *args, **kwargs):
                    resume(self, *args, **kwargs)
                    assert daemon._lifetime.retained()
                    raise OSError("injected interruption after atomic authority retry")

                monkeypatch.setattr(
                    LocalDaemonExecution, "resume_failed_admission", interrupted_resume
                )
                with pytest.raises(CoordinatorClientError):
                    client.submit(request)
                server.stop()
                daemon.stop()
                replay_entered, allow_replay = Event(), Event()

                def pause_background_replay(self, *args, **kwargs):
                    replay_entered.set()
                    assert allow_replay.wait(10)
                    return resume(self, *args, **kwargs)

                monkeypatch.setattr(LocalDaemonExecution, "resume_failed_admission", pause_background_replay)
                daemon = LocalDaemon(service.daemon)
                server = LocalDaemonSocketServer(daemon, service.daemon.endpoint)
                daemon.start()
                server.start()
                with ThreadPoolExecutor(max_workers=1) as controls:
                    try:
                        assert replay_entered.wait(5)
                        controls.submit(daemon.reconcile_once).result(timeout=5)
                        assert daemon._admission(admitted.admission_id).state.value == "FAILED"
                    finally:
                        allow_replay.set()

        def submit_retry():
            with CoordinatorClient.from_unix_socket(
                service.daemon.endpoint
            ) as concurrent:
                return concurrent.submit(request)

        with ThreadPoolExecutor(max_workers=2) as pool:
            replies = list(pool.map(lambda _: submit_retry(), range(2)))
        assert {item.admission_id for item in replies} == {admitted.admission_id}
        with CoordinatorClient.from_unix_socket(service.daemon.endpoint) as client:
            try:
                completed = client.wait("retry-item", timeout_seconds=25)
            except TimeoutError:
                daemon.reconcile_once()
                raise
            assert completed.state.value == "SUCCEEDED", (
                completed,
                daemon._service_error,
            )
            assert client.submit(request) == completed
            if late_cancellation:
                with pytest.raises(CoordinatorClientError):
                    client.submit(LocalDaemonAdmissionRequest("retry-item", prepared.run_uri, retry_failed_revision=failed.revision))
            assert client.submit(ordinary) == completed
        final = authority.open_run(prepared.run_uri)
        final_stages = {item.stage_name: item for item in final.stages}
        assert [attempt.attempt for attempt in final_stages["produce"].attempts] == [
            1,
            2,
        ]
        assert final_stages["produce"].attempts[0] == first_attempt
        assert not list(uri_to_path(prepared.run_uri).rglob("status.json"))
        assert len(final_stages["other"].attempts) == 1
        assert final_stages["other"].status is StageStatus.SUCCEEDED
        assert workspace.request() == retained_request
        assert (
            workspace.root / "worker-result.json"
        ).read_bytes() == retained_workspace_result
        assert (
            store.read_stage_worker_result(prepared.run_uri, "produce", attempt=2)
            is not None
        )
        with sqlite3.connect(
            uri_to_path(prepared.run_uri) / ".loom" / "authority.sqlite3"
        ) as conn:
            rows = conn.execute(
                "SELECT assignment_id, attempt_id, fence FROM managed_attempt_bindings WHERE attempt_id LIKE 'produce-%' ORDER BY attempt_id"
            ).fetchall()
        assert len(rows) == 2
        assert rows[0][2] != rows[1][2]
        with pytest.raises(AuthorityStoreError, match="terminal result conflicts"):
            authority.record_managed_attempt_terminal(
                prepared.run_uri,
                fence=ExecutionFence(*rows[0]),
                status=StageStatus.CANCELLED,
                reason=LifecycleReason(code="worker.cancelled"),
            )
    finally:
        server.stop()
        daemon.stop()


def _cli_result(*arguments: str, expected_exit: int = 0):
    stdout, stderr = io.StringIO(), io.StringIO()
    code = main(["queue", *arguments, "--format", "json"], stdout=stdout, stderr=stderr)
    assert code == expected_exit, (stdout.getvalue(), stderr.getvalue())
    return json.loads(stdout.getvalue())


def _result(operation: LocalDaemonOperation) -> Mapping[str, Any]:
    assert operation.kind in {"prepare_run", "run"}
    assert isinstance(operation.result, Mapping)
    return operation.result


@pytest.mark.parametrize(
    ("mode", "family"),
    (("shared", "embedded"), ("staged", "embedded"), ("shared", "authenticated")),
)
def test_native_unix_prepare_publish_submit_and_reconnect(
    tmp_path: Path, mode: str, family: str
) -> None:
    service = _service(tmp_path, mode=mode)
    if family == "authenticated":
        from fastapi.testclient import TestClient
        from urllib.parse import urlsplit
        from loom.authority._repository import initialize_authority_repository
        from loom.authority.app import create_authority_app
        from loom.authority.services import repository_authority_services
        from loom.pipeline.stores import AuthorityClient
        from loom.pipeline.stores.coordinator_authority import (
            authenticated_coordinator_authority_factory,
        )

        repository = initialize_authority_repository(
            tmp_path / "authority", service_generation="generation-1"
        )
        api = TestClient(
            create_authority_app(
                services=repository_authority_services(
                    repository, workspace_id="workspace"
                )
            )
        )

        def transport(url, payload, timeout):
            response = api.post(urlsplit(url).path, json=payload)
            assert response.status_code == 200
            return response.json()

        factory = authenticated_coordinator_authority_factory(
            AuthorityClient("https://authority.test", transport=transport),
            service_id="coordinator",
            workspace_id="workspace",
            service_generation="generation-1",
        )
        service = replace(
            service,
            daemon=replace(service.daemon, coordinator_authority_factory=factory),
        )
    LocalDaemon.initialize_deployment(service.daemon)
    daemon = LocalDaemon(service.daemon, preparation=CoordinatorPreparation(service))
    server = LocalDaemonSocketServer(daemon, service.daemon.endpoint)
    daemon.start()
    server.start()
    try:
        with CoordinatorClient.from_unix_socket(service.daemon.endpoint) as client:
            accepted = client.prepare_run(_request(mode))
            assert accepted.state == "pending"
            completed = client.wait_operation(
                accepted.operation_id, timeout_seconds=25
            ).operation
            assert completed.state == "applied", (
                completed.to_dict(),
                daemon._service_error,
            )
            receipt = _result(completed)["prepared_run"]
            from loom.pipeline.status import RunStatus

            factory = service.daemon.coordinator_authority_factory
            assert factory is not None
            assert (
                factory(receipt["run_uri"]).open_run(receipt["run_uri"]).status
                is RunStatus.PLANNED
            )
            assert _result(completed)["preflight_status"] == "PASS"
            assert _result(completed)["report_ref"] is not None
            assert client.prepare_run(_request(mode)) == completed
            store = LocalRunStore(service.daemon.run_store_root)
            assert (
                store.read_stage_worker_result(receipt["run_uri"], "produce", attempt=1)
                is None
            )
            assert _result(completed)["preparation_admission_id"] != accepted.operation_id
            coordinator_id = _result(completed)["coordinator_id"]
        with CoordinatorClient.from_unix_socket(
            service.daemon.endpoint, expected_coordinator_id=coordinator_id
        ) as client:
            assert client.operation(accepted.operation_id) == completed
            admitted = client.submit(
                LocalDaemonAdmissionRequest("execute-target", receipt["run_uri"])
            )
            outcome = client.wait("execute-target", timeout_seconds=25)
            assert outcome.state.value == "SUCCEEDED", outcome
            detail = client.admission(admitted.admission_id)
            assert detail.admission.run_uri == receipt["run_uri"]
            worker_result = StageWorkerResult.from_dict(
                store.read_stage_worker_result(receipt["run_uri"], "produce", attempt=1)
            )
            assert LocalArtifactStore(
                store.local_artifact_root(receipt["run_uri"])
            ).load(worker_result.outputs["data"]) == {"value": 41}
    finally:
        server.stop()
        daemon.stop()


@pytest.mark.parametrize("missing", ("capability", "selected_profile", "staged_capability"))
def test_unqualified_or_different_profile_cannot_take_preparation_but_runs_ordinary_work(
    tmp_path: Path, missing: str
) -> None:
    mode = "staged" if missing == "staged_capability" else "shared"
    service = _service(tmp_path, mode=mode)
    config_path = tmp_path / "coordinator.json"
    if missing in {"capability", "staged_capability"}:
        agent_path = tmp_path / "agent.json"
        authored = json.loads(agent_path.read_text())
        if missing == "capability":
            authored["resident_profiles"][0].pop("preparation_shared_roots")
        else:
            authored["resident_profiles"][0]["readiness"].pop("preparation_staged")
            authored["resident_profiles"][0]["readiness"]["preparation"] = True
        agent_path.write_text(json.dumps(authored))
    else:
        assert service.daemon.resident_worker_launch_profile is not None
        profile = ResidentProfileDescriptor.from_dict(
            service.daemon.resident_worker_launch_profile.descriptor
        )
        selected = replace(profile, profile_id="selected-remote")
        authored = json.loads(config_path.read_text())
        authored["remote_profiles"] = [selected.to_dict()]
        authored["preparation"]["profiles"]["existing-project"][
            "resident_profile_id"
        ] = selected.profile_id
        config_path.write_text(json.dumps(authored))
    service = load_coordinator_service_config(config_path)
    admitted_child = Event()

    class ObservedDaemon(LocalDaemon):
        def _submit(self, *args, **kwargs):
            admission = super()._submit(*args, **kwargs)
            if kwargs.get("preparation_operation_id") is not None:
                admitted_child.set()
            return admission

    LocalDaemon.initialize_deployment(service.daemon)
    from weave import compose_config

    assert service.daemon.resident_worker_launch_profile is not None
    local_profile = ResidentProfileDescriptor.from_dict(
        service.daemon.resident_worker_launch_profile.descriptor
    )
    ordinary = prepare_managed_run(
        service,
        compose_config(tmp_path / "projects" / "pipeline.yaml"),
        "ordinary",
        execution_requirements={
            "produce": ExecutionRequirement(
                local_profile.project_fingerprint,
                local_profile.environment_fingerprint,
                local_profile.executor_fingerprint,
            ),
        },
    )
    daemon = ObservedDaemon(service.daemon, preparation=CoordinatorPreparation(service))
    daemon.start()
    server = LocalDaemonSocketServer(daemon, service.daemon.endpoint)
    server.start()
    try:
        with CoordinatorClient.from_unix_socket(service.daemon.endpoint) as client:
            client.prepare_run(_request(mode))
            assert admitted_child.wait(25)
            daemon.reconcile_once()
            operation = client.operation("prepare-1")
            assert operation.state == "pending"
            child_id = _result(operation)["preparation_admission_id"]
            deadline = monotonic() + 25
            child = client.admission(child_id).admission
            while child.state.value == "PENDING_AUTHORITY":
                assert monotonic() < deadline, child
                sleep(0.02)
                child = client.admission(child_id).admission
            # Admission projection can be ACTIVE between scheduling passes;
            # native assignments establish whether an ineligible worker ran it.
            assert child.state.value in {"ACTIVE", "WAITING"}, child
            with sqlite3.connect(service.daemon.execution_database) as conn:
                assert (
                    conn.execute(
                        "SELECT COUNT(*) FROM coordinator_assignments WHERE run_uri = ?",
                        (child.run_uri,),
                    ).fetchone()[0]
                    == 0
                )
            client.submit(LocalDaemonAdmissionRequest("ordinary", ordinary.run_uri))
            assert (
                client.wait("ordinary", timeout_seconds=25).state.value == "SUCCEEDED"
            )
            assert client.operation("prepare-1").state == "pending"
            with sqlite3.connect(service.daemon.execution_database) as conn:
                assert (
                    conn.execute(
                        "SELECT COUNT(*) FROM coordinator_assignments WHERE run_uri = ?",
                        (child.run_uri,),
                    ).fetchone()[0]
                    == 0
                )
            client.cancel_preparation("prepare-1")
            assert (
                client.wait_operation("prepare-1", timeout_seconds=25).operation.state
                == "cancelled"
            )
    finally:
        server.stop()
        daemon.stop()


def _damaged_native_report_environment(root: Path, fault: str) -> dict[str, str]:
    installed = root / "damaged-report-producer"
    installed.mkdir()
    (installed / "sitecustomize.py").write_text(
        "import os\n"
        "from dataclasses import replace\n"
        "from loom.diagnostics import PreflightResult, PreflightCheckStatus\n"
        "import loom.preparation as preparation\n"
        "import loom._preparation_report as reports\n"
        "encode = preparation.stable_json_bytes\n"
        "def encoded(obj, **kwargs):\n"
        "    if os.environ['LOOM_TEST_REPORT_FAULT'] == 'malformed_json' and isinstance(obj, dict) and 'input_manifest_digest' in obj:\n"
        "        return b'{invalid json'\n"
        "    return encode(obj, **kwargs)\n"
        "preparation.stable_json_bytes = encoded\n"
        "save = reports.save_composition_evidence\n"
        "def changed(value, path):\n"
        "    fault = os.environ['LOOM_TEST_REPORT_FAULT']\n"
        "    if fault == 'profile':\n"
        "        value['profile_descriptor']['revision'] = 'another-installation'\n"
        "    elif fault == 'requirements':\n"
        "        value['execution_requirements']['produce']['environment_fingerprint'] = 'another-environment'\n"
        "    elif fault == 'missing_requirement':\n"
        "        value['execution_requirements'] = {}\n"
        "    elif fault == 'malformed_preflight':\n"
        "        value['preflight']['checks'] = None\n"
        "    elif fault == 'malformed_requirements':\n"
        "        value['execution_requirements']['produce']['environment_fingerprint'] = None\n"
        "    elif fault == 'malformed_pipeline':\n"
        "        value['composition']['resolved']['pipeline']['stages'] = None\n"
        "    elif fault == 'malformed_runtime':\n"
        "        value['composition']['resolved']['runtime'] = {'invalid_field': True}\n"
        "    elif fault == 'required_unavailable':\n"
        "        preflight = PreflightResult.from_dict(value['preflight'])\n"
        "        checks = (replace(preflight.checks[0], status=PreflightCheckStatus.SKIP, details={'applicability': 'required'}), *preflight.checks[1:])\n"
        "        value['preflight'] = PreflightResult(checks, preflight.groups).to_dict()\n"
        "    primary = save(value, path)\n"
        "    if fault == 'malformed_companion':\n"
        "        path.write_bytes(b'{invalid companion')\n"
        "    return primary\n"
        "reports.save_composition_evidence = changed\n"
    )
    return {"PYTHONPATH": str(installed), "LOOM_TEST_REPORT_FAULT": fault}


@pytest.mark.parametrize("mode,fault", (("shared", None), ("staged", None), ("shared", "malformed_companion"), ("staged", "malformed_json")))
def test_https_prepares_on_one_worker_then_executes_on_another(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    fault: str | None,
) -> None:
    import loom.queue.agent_session_transport as transport

    from loom.queue.agent_sessions import AgentSessionService
    original_declare = AgentSessionService.declare_outputs
    def declare_native_pair(owner, session_id, assignment_id, *, fence, authorization_id, authorization_revision, report):
        if report.output_kind == "preparation_report":
            downgraded = replace(report, output_kind="relay", outputs=tuple(replace(item, preparation_report_transfer=None) for item in report.outputs))
            with pytest.raises(QueueConflictError, match="native preparation transfer capability"):
                original_declare(owner, session_id, assignment_id, fence=fence, authorization_id=authorization_id, authorization_revision=authorization_revision, report=downgraded)
        return original_declare(owner, session_id, assignment_id, fence=fence, authorization_id=authorization_id, authorization_revision=authorization_revision, report=report)
    monkeypatch.setattr(AgentSessionService, "declare_outputs", declare_native_pair)
    original_commit = AgentSessionService.commit_result
    def commit_complete_pair(owner, session_id, assignment_id, *, fence):
        root = owner._daemon.config.coordinator_root / "remote-relay" / assignment_id / "outputs"
        if (root / "report").is_file():
            pair = root / "report-publication"
            assert (pair / "report.json").is_file()
            assert (pair / "report.composition.json").is_file()
        return original_commit(owner, session_id, assignment_id, fence=fence)
    monkeypatch.setattr(AgentSessionService, "commit_result", commit_complete_pair)
    _service(tmp_path, mode=mode)
    prepare_request = _request(mode)
    if mode == "staged":
        (tmp_path / "projects" / "included.txt").write_bytes(b"x" * (96 * 1024))
        prepare_request = replace(prepare_request, source=replace(
            prepare_request.source, include=("pipeline.yaml", "included.txt")
        ))
    credentials = mutual_tls_credentials(tmp_path / "tls")
    repository = Path(__file__).resolve().parents[3]
    base = ResidentExecutionProfile(
        ResidentProfileDescriptor(
            "prepare-profile", "v1", "project", "environment", "executor"
        ),
        repository,
        Path(sys.executable),
        readiness_requirements=ResidentReadinessRequirements(
            imports=("loom", "loom.preparation", "weave")
        ),
    )
    preparer = qualified_resident_profile(
        replace(
            base,
            environment={} if fault is None else _damaged_native_report_environment(tmp_path, fault),
            preparation_shared_roots={"projects": tmp_path / "snapshots"} if mode == "shared" else {},
            readiness_requirements=replace(base.readiness_requirements, preparation_staged=mode == "staged"),
        )
    )
    executor = qualified_resident_profile(
        replace(
            base,
            descriptor=replace(base.descriptor, profile_id="execute-profile"),
        )
    )
    assert preparer.readiness_result is not None
    assert executor.readiness_result is not None
    assert preparer.readiness_result.preparation_ready
    assert (
        executor.readiness_result.ok and not executor.readiness_result.preparation_ready
    )
    assert preparer.readiness_identity == executor.readiness_identity
    other_project = tmp_path / "different-project"
    (other_project / "src").mkdir(parents=True)
    (other_project / "src" / "identity.py").write_text("PROJECT = 'different'\n")
    incompatible = qualified_resident_profile(
        replace(
            base,
            descriptor=replace(base.descriptor, profile_id="different-project-profile"),
            project_root=other_project,
            readiness_requirements=replace(
                base.readiness_requirements, source_roots=("src",)
            ),
        )
    )
    assert incompatible.readiness_result is not None
    assert incompatible.readiness_result.ok
    assert (
        incompatible.descriptor.project_fingerprint
        != executor.descriptor.project_fingerprint
    )
    ordinary_capabilities = (
        "python",
        REMOTE_EXECUTION_CAPABILITY,
        REGULAR_FILE_RELAY_CAPABILITY,
    )
    preparation_capabilities = (
        *ordinary_capabilities, PREPARATION_INPUT_CAPABILITY,
        *((PREPARATION_STAGED_INPUT_CAPABILITY,) if mode == "staged" else ()),
    )
    config_path = tmp_path / "coordinator.json"
    authored = json.loads(config_path.read_text())
    authored["local_agent"] = None
    authored["remote_profiles"] = [
        preparer.descriptor.to_dict(),
        executor.descriptor.to_dict(),
        incompatible.descriptor.to_dict(),
    ]
    authored["preparation"]["profiles"]["existing-project"]["resident_profile_id"] = (
        preparer.descriptor.profile_id
    )
    authored["agent_policy"]["agents"] = [
        {
            "credential_id": certificate,
            "principal_id": agent,
            "agent_id": agent,
            "pools": ["default"],
            "capabilities": list(capabilities),
            "gpu_devices": [],
        }
        for certificate, agent, capabilities in (
            ("agent", "worker-b", preparation_capabilities),
            ("other", "worker-c", ordinary_capabilities),
        )
    ]
    authored["agent_policy"]["principals"] = [
        {
            "credential_id": "query",
            "principal_id": "client",
            "role": "client",
            "actions": [],
            "agent_ids": [],
            "pools": [],
        },
    ]
    config_path.write_text(json.dumps(authored))
    pipeline_path = tmp_path / "projects" / "pipeline.yaml"
    pipeline = json.loads(pipeline_path.read_text())
    pipeline["pipeline"]["stages"][0]["placement"] = {"target": "worker-c"}
    pipeline_path.write_text(json.dumps(pipeline))
    service = load_coordinator_service_config(config_path)
    assert service.daemon.agent_root is None
    assert service.resident_readiness is None
    LocalDaemon.initialize_deployment(service.daemon)
    daemon = LocalDaemon(service.daemon, preparation=CoordinatorPreparation(service))
    daemon.start()
    server = LocalDaemonAgentHttpServer(
        daemon,
        AgentTlsServerConfig(
            "localhost",
            0,
            credentials["server"].with_suffix(".crt"),
            credentials["server"].with_suffix(".key"),
            credentials["ca"].with_suffix(".crt"),
            {
                certificate_fingerprint(credentials[name].with_suffix(".crt")): name
                for name in ("agent", "other", "query")
            },
        ),
    )
    server.start()
    url = f"https://localhost:{server.port}"
    connection_path = tmp_path / "client.json"
    connection_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "kind": "loom.coordinator-client",
                "transport": {
                    "kind": "https",
                    "url": url,
                    "server_ca_path": str(credentials["ca"].with_suffix(".crt")),
                    "certificate_path": str(credentials["query"].with_suffix(".crt")),
                    "private_key_path": str(credentials["query"].with_suffix(".key")),
                },
            }
        )
    )
    connection_path.chmod(0o600)
    agents = []
    agent_configs = []
    sessions = []
    try:
        for profile, certificate, capabilities in (
            (preparer, "agent", preparation_capabilities),
            (executor, "other", ordinary_capabilities),
        ):
            agent_config = AgentTlsClientConfig(
                url,
                credentials["ca"].with_suffix(".crt"),
                credentials[certificate].with_suffix(".crt"),
                credentials[certificate].with_suffix(".key"),
                tmp_path / f"remote-{certificate}" / "agent",
                (profile,) if certificate == "agent" else (profile, incompatible),
            )
            agent_configs.append(agent_config)
            assert agent_config.agent_root is not None
            LocalDaemonAgentHttpClient.initialize_agent_root(agent_config)
            agent = LocalDaemonAgentHttpClient(agent_config)
            agents.append(agent)
            handshake = agent.handshake()
            registration = AgentRegistration(
                f"register-{certificate}",
                str(handshake["coordinator_id"]),
                str(handshake["coordinator_epoch"]),
                agent.agent_root_id,
                "config-1",
                "inventory-1",
                "availability-1",
                ("default",),
                capabilities,
            )
            if certificate == "other":
                with pytest.raises(
                    QueueServiceError, match="preparation qualification"
                ):
                    agent.register(
                        replace(
                            registration, declared_capabilities=preparation_capabilities
                        )
                    )
                with sqlite3.connect(
                    agent_config.agent_root / "control.sqlite"
                ) as conn:
                    assert (
                        conn.execute(
                            "SELECT COUNT(*) FROM agent_registration_intents"
                        ).fetchone()[0]
                        == 0
                    )
            session = agent.register(registration)
            sessions.append(session)
            agent.publish_offer(
                AgentOffer(
                    session.session_id,
                    session.coordinator_epoch,
                    session.config_revision,
                    session.inventory_revision,
                    session.availability_revision,
                    1,
                    0,
                    30,
                    _resident_provider_descriptors(profile, session.agent_id),
                    resident_profiles=(
                        (
                            profile if certificate == "agent" else incompatible
                        ).descriptor,
                    ),
                ),
                idempotency_key=f"offer-{certificate}",
            )

        dropped = Event()
        reply = transport._Handler._reply

        def drop_accepted_reply(handler, status, value):
            result = value.get("result")
            if (
                isinstance(result, Mapping)
                and result.get("kind") == "prepare_run"
                and result.get("operation_id") == "prepare-1"
                and not dropped.is_set()
            ):
                dropped.set()
                handler.close_connection = True
                handler.connection.shutdown(socket.SHUT_RDWR)
                return
            reply(handler, status, value)

        monkeypatch.setattr(transport._Handler, "_reply", drop_accepted_reply)
        with CoordinatorClient.from_connection_file(connection_path) as client:
            description = client.describe_connection()
            assert description.source_modes == (mode,)
            with pytest.raises(CoordinatorClientError) as wrong:
                client.prepare_run(
                    prepare_request, expected_coordinator_id="wrong-coordinator"
                )
            assert wrong.value.mutation_outcome == "not_applied"
            staged = replace(
                prepare_request, source=replace(prepare_request.source, mode="staged" if mode == "shared" else "shared")
            )
            for native in (False, True):
                with pytest.raises(CoordinatorClientError) as unsupported:
                    if native:
                        client._native_call(
                            "prepare_run",
                            {"request": staged.to_dict()},
                            None,
                            negotiate=False,
                        )
                    else:
                        client.prepare_run(staged)
                assert unsupported.value.code == "unsupported"
                assert unsupported.value.mutation_outcome == "not_applied"
            with sqlite3.connect(service.daemon.control_database) as conn:
                assert (
                    conn.execute(
                        "SELECT COUNT(*) FROM preparation_operations"
                    ).fetchone()[0]
                    == 0
                )
            with pytest.raises(CoordinatorClientError) as lost:
                client.prepare_run(prepare_request)
            assert dropped.is_set() and lost.value.mutation_outcome == "unknown"

        with CoordinatorClient.from_connection_file(connection_path) as client:
            replay = client.prepare_run(
                prepare_request, expected_coordinator_id=description.coordinator_id
            )
            assert replay.operation_id == "prepare-1"
            if mode == "staged":
                import loom.queue.preparation as preparation_inputs

                persisted_chunks = []
                original_chunk = _ResidentAssignmentWorkspace.stage_input_chunk

                def interrupt_after_chunk(workspace, transfer_id, offset, data, *, final):
                    observed = original_chunk(workspace, transfer_id, offset, data, final=final)
                    if not final and not persisted_chunks:
                        persisted_chunks.append(workspace.root)
                        raise RuntimeError("interrupted staged input transfer")
                    return observed

                monkeypatch.setattr(_ResidentAssignmentWorkspace, "stage_input_chunk", interrupt_after_chunk)
                with pytest.raises(RuntimeError, match="interrupted staged input transfer"):
                    agents[0].execute_one(sessions[0].session_id, sessions[0].availability_revision,
                                          sequence=1, wait_timeout_ms=5000)
                assert len(persisted_chunks) == 1
                workspace_root = persisted_chunks[0]
                assert not tuple(workspace_root.glob("preparation-input-*"))
                assert client.operation("prepare-1").state == "pending"
                ready_receipt = _result(client.operation("prepare-1"))["input_receipt"]
                (tmp_path / "projects" / "pipeline.yaml").write_text("edited after ready capture")
                agents[0].close()
                agents[0] = LocalDaemonAgentHttpClient(agent_configs[0])
                monkeypatch.setattr(_ResidentAssignmentWorkspace, "stage_input_chunk", original_chunk)

                original_unpack = preparation_inputs._unpack_staged_archive
                interrupted_extraction = []

                def interrupt_extraction(archive_path, destination, digest):
                    directory = original_unpack(archive_path, destination, digest)
                    if destination.is_relative_to(workspace_root) and not interrupted_extraction:
                        interrupted_extraction.append(destination)
                        raise RuntimeError("interrupted staged input extraction")
                    return directory

                monkeypatch.setattr(preparation_inputs, "_unpack_staged_archive", interrupt_extraction)
                with pytest.raises(QueueConflictError, match="cannot poll"):
                    agents[0].wait_for_work(sessions[0].session_id, sessions[0].availability_revision,
                                            sequence=1, wait_timeout_ms=5000)
                with pytest.raises(RuntimeError, match="interrupted staged input extraction"):
                    agents[0].resume_retained_work()
                assert len(interrupted_extraction) == 1
                assert not interrupted_extraction[0].exists()
                assert not tuple(workspace_root.glob("preparation-input-*"))
                assert _result(client.operation("prepare-1"))["input_receipt"] == ready_receipt
                agents[0].close()
                agents[0] = LocalDaemonAgentHttpClient(agent_configs[0])
                monkeypatch.setattr(preparation_inputs, "_unpack_staged_archive", original_unpack)

            if mode == "staged":
                (result,) = agents[0].resume_retained_work()
                assert agents[0].resume_retained_work() == ()
            else:
                result = agents[0].execute_one(
                    sessions[0].session_id,
                    sessions[0].availability_revision,
                    sequence=1,
                    wait_timeout_ms=5000,
                )
            assert result["state"] == "RELEASED", result
            prepared = client.wait_operation("prepare-1", timeout_seconds=25).operation
            if fault is not None:
                assert (prepared.state, prepared.code) == ("failed", "preparation_child_failed"), prepared
                assert _result(prepared)["prepared_run"] is None
                assert not (service.daemon.run_store_root / "target-1").exists()
                child = client.admission(_result(prepared)["preparation_admission_id"]).admission
                assert child.state.value == "FAILED"
                assert agents[0].resume_retained_work() == ()
                with sqlite3.connect(service.daemon.execution_database) as conn:
                    assert conn.execute("SELECT COUNT(*) FROM coordinator_assignments WHERE state != 'released'").fetchone()[0] == 0
                stored = LocalRunStore(service.daemon.run_store_root).read_stage_worker_result(child.run_uri, "prepare", attempt=1)
                assert stored is not None
                failure = StageWorkerResult.from_dict(stored).failure
                assert isinstance(failure, ExecutionFailure)
                assert failure.details["worker_result"] == "invalid_preparation_report_closure"
                assert "preparation" in failure.message.lower()
                actual = list((agent_configs[0].agent_root / "assignments").rglob("worker-result.json"))
                assert len(actual) == 1
                original = StageWorkerResult.from_dict(json.loads(actual[0].read_text()))
                assert original.status.value == "SUCCEEDED"
                primary = uri_to_path(original.outputs["report"].uri)
                assert (primary.read_bytes() == b"{invalid json") if fault == "malformed_json" else ((primary.parent / "report.composition.json").read_bytes() == b"{invalid companion")
                return
            assert prepared.state == "applied", prepared
            assert _result(prepared)["input_receipt"]["mode"] == mode
            if mode == "staged":
                assert not (tmp_path / "snapshots").exists()
                assert not (tmp_path / "remote-agent" / "projects").exists()
            child = client.admission(
                _result(prepared)["preparation_admission_id"]
            ).admission
            assert child.state.value == "SUCCEEDED"
            from loom.preparation import load_preparation_report
            published = ArtifactRef.from_dict(dict(_result(prepared)["report_ref"]))
            published_path = uri_to_path(published.uri)
            assert (published_path.parent / "report.composition.json").is_file()
            worker_results = list((agent_configs[0].agent_root / "assignments").rglob("worker-result.json"))
            assert len(worker_results) == 1
            original = StageWorkerResult.from_dict(json.loads(worker_results[0].read_text())).outputs["report"]
            assert replace(original, uri=published.uri) == published
            assert load_preparation_report(published, published_path) == load_preparation_report(original, uri_to_path(original.uri))
            assert "preparation_report_transfer" not in published.metadata
            assert len(client.admissions().admissions) == 1
            target_uri = _result(prepared)["prepared_run"]["run_uri"]
            client.submit(LocalDaemonAdmissionRequest("remote-target", target_uri))
            unavailable = agents[1].wait_for_work(
                sessions[1].session_id,
                sessions[1].availability_revision,
                sequence=1,
                wait_timeout_ms=250,
            )
            assert unavailable["result"] == "wait", unavailable
            with sqlite3.connect(service.daemon.execution_database) as conn:
                assert (
                    conn.execute(
                        "SELECT COUNT(*) FROM coordinator_assignments WHERE run_uri = ?",
                        (target_uri,),
                    ).fetchone()[0]
                    == 0
                )
            agents[1].publish_offer(
                AgentOffer(
                    sessions[1].session_id,
                    sessions[1].coordinator_epoch,
                    sessions[1].config_revision,
                    sessions[1].inventory_revision,
                    sessions[1].availability_revision,
                    1,
                    0,
                    30,
                    _resident_provider_descriptors(executor, sessions[1].agent_id),
                    resident_profiles=(executor.descriptor,),
                ),
                idempotency_key="offer-compatible-c",
            )
            executed = agents[1].execute_one(
                sessions[1].session_id,
                sessions[1].availability_revision,
                sequence=2,
                wait_timeout_ms=5000,
            )
            assert executed["state"] == "RELEASED", executed
            assert (
                client.wait("remote-target", timeout_seconds=25).state.value
                == "SUCCEEDED"
            )
            with sqlite3.connect(service.daemon.execution_database) as conn:
                owners = conn.execute(
                    "SELECT run_uri, agent_id FROM coordinator_assignments"
                ).fetchall()
            assert (child.run_uri, "worker-b") in owners
            assert (target_uri, "worker-c") in owners
            assert len(owners) == 2
            store = LocalRunStore(service.daemon.run_store_root)
            result = store.read_stage_worker_result(target_uri, "produce", attempt=1)
            assert result is not None
            output = StageWorkerResult.from_dict(result).outputs["data"]
            assert LocalArtifactStore(store.local_artifact_root(target_uri)).load(
                output
            ) == {"value": 41}
            if mode == "staged":
                cancel_request = replace(prepare_request, operation_id="cancel-transfer", run_name="cancel-transfer")
                client.prepare_run(cancel_request)
                session_b = agents[0]._require_journal().session(sessions[0].session_id)
                agents[0].publish_offer(AgentOffer(
                    session_b.session_id, session_b.coordinator_epoch,
                    session_b.config_revision, session_b.inventory_revision,
                    session_b.availability_revision, 1, 0, 30,
                    _resident_provider_descriptors(preparer, session_b.agent_id),
                    resident_profiles=(preparer.descriptor,),
                ), idempotency_key="offer-cancel-transfer")
                assert daemon._execution is not None
                cancellation_durable = Event()
                fan_out = daemon._execution._fan_out_remote_cancellation

                def observed_cancellation(run_uri, operation_id):
                    settling = fan_out(run_uri, operation_id)
                    cancellation_durable.set()
                    return settling

                monkeypatch.setattr(daemon._execution, "_fan_out_remote_cancellation", observed_cancellation)
                original_accept = _ResidentAssignmentWorkspace.accept
                cancelled_during_delivery = []

                def cancel_before_inputs_ready(workspace):
                    binding = workspace.request().preparation_input
                    if binding is not None and binding.operation_id == "cancel-transfer":
                        cancelled_during_delivery.append(workspace.assignment_id)
                        assert client.cancel_preparation("cancel-transfer").state == "pending"
                        assert cancellation_durable.wait(25)
                        assert client.operation("cancel-transfer").state == "pending"
                    return original_accept(workspace)

                monkeypatch.setattr(_ResidentAssignmentWorkspace, "accept", cancel_before_inputs_ready)
                cancelled_assignment = agents[0].execute_one(
                    session_b.session_id, session_b.availability_revision,
                    sequence=2, wait_timeout_ms=5000,
                )
                assert cancelled_assignment["state"] == "CANCELLED_BEFORE_GRANT", cancelled_assignment
                assert len(cancelled_during_delivery) == 1
                cancelled = client.wait_operation("cancel-transfer", timeout_seconds=25).operation
                assert cancelled.state == "cancelled", cancelled
                assert not (service.daemon.run_store_root / "cancel-transfer").exists()
                cancelled_child = client.admission(_result(cancelled)["preparation_admission_id"]).admission
                assert cancelled_child.state.value == "CANCELLED"
            for agent in agents:
                agent.shutdown_clean()
    finally:
        for agent in agents:
            agent.close()
        server.stop()
        daemon.stop()


@pytest.mark.parametrize("run_intent", [False, True])
def test_running_preparation_cancellation_waits_for_native_resource_release(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    run_intent: bool,
) -> None:
    _service(tmp_path)
    installed = tmp_path / "existing-installation"
    installed.mkdir()
    (installed / "blocking_recipe.py").write_text(
        "import os, socket\n"
        "def recipe():\n"
        "    with socket.create_connection(('127.0.0.1', int(os.environ['LOOM_TEST_RECIPE_PORT'])), timeout=30) as connection:\n"
        "        connection.sendall(b'ready')\n"
        "        connection.recv(1)\n"
        "    return {'value': 41}\n"
    )
    distribution = installed / "blocking_recipe-1.0.dist-info"
    distribution.mkdir()
    (distribution / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: blocking-recipe\nVersion: 1.0\n"
    )
    (distribution / "entry_points.txt").write_text(
        "[loom.recipes]\nblocking-value = blocking_recipe:recipe\n"
    )
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    listener.settimeout(25)
    agent_path = tmp_path / "agent.json"
    authored = json.loads(agent_path.read_text())
    authored["resident_profiles"][0]["environment"] = {
        "PYTHONPATH": str(installed),
        "LOOM_TEST_RECIPE_PORT": str(listener.getsockname()[1]),
    }
    agent_path.write_text(json.dumps(authored))
    pipeline_path = tmp_path / "projects" / "pipeline.yaml"
    pipeline = json.loads(pipeline_path.read_text())
    pipeline["pipeline"]["stages"][0]["config"] = {"_recipe_": "blocking-value"}
    pipeline_path.write_text(json.dumps(pipeline))
    service = load_coordinator_service_config(tmp_path / "coordinator.json")
    release_entered, allow_release = Event(), Event()
    release = AtomResourceProvider.release

    def delayed_release(provider, command):
        release_entered.set()
        assert allow_release.wait(25)
        return release(provider, command)

    monkeypatch.setattr(AtomResourceProvider, "release", delayed_release)
    LocalDaemon.initialize_deployment(service.daemon)
    daemon = LocalDaemon(service.daemon, preparation=CoordinatorPreparation(service))
    daemon.start()
    execution = daemon._execution
    assert execution is not None
    assignments = execution.coordinator
    read_releases = assignments.child_assignments_released
    sample_read, allow_sample = Event(), Event()
    rechecked, allow_recheck = Event(), Event()
    scans = []
    # The outer run control collects its group after its own child has settled.
    sampled_index = 2 if run_intent else 1

    def pause_sample(uris):
        value = read_releases(uris)
        scans.append((uris, value))
        if len(scans) == sampled_index:
            sample_read.set()
            assert allow_sample.wait(20)
        elif len(scans) == sampled_index + 1:
            rechecked.set()
            assert allow_recheck.wait(20)
        return value

    monkeypatch.setattr(assignments, "child_assignments_released", pause_sample)
    server = LocalDaemonSocketServer(daemon, service.daemon.endpoint)
    server.start()
    connection = None
    try:
        with CoordinatorClient.from_unix_socket(service.daemon.endpoint) as client:
            if run_intent:
                client.start_run(RunRequest(_request(), "target-admission"))
            else:
                client.prepare_run(_request())
            connection, _ = listener.accept()
            assert connection.recv(5) == b"ready"
            operation = client.operation("prepare-1")
            child = client.admission(
                _result(operation)["preparation_admission_id"]
            ).admission
            assert child.state.value == "ACTIVE"
            cancellation = client.cancel_run_operation("prepare-1") if run_intent else client.cancel_preparation("prepare-1")
            assert cancellation.state == "pending"
            assert release_entered.wait(25)
            from loom.queue.local_daemon import _request_admission_cancellation
            with daemon._connection() as conn:
                conn.execute("BEGIN IMMEDIATE")
                before = conn.execute(
                    "SELECT state, revision, cancellation_operation_id FROM managed_admissions WHERE admission_id=?",
                    (child.admission_id,),
                ).fetchone()
                assert before[0] in {"CANCELLATION_REQUESTED", "CANCELLING"}
                replay = _request_admission_cancellation(conn, child.queue_item_id, principal_id="repeat-observer")
                assert (replay.state.value, replay.revision, replay.cancellation_operation_id) == tuple(before)
                conn.commit()
            observation = client.wait_operation("prepare-1", timeout_seconds=0)
            assert observation.operation.state == "pending"
            assert client.operation(cancellation.operation_id).state == "pending"
            with sqlite3.connect(service.daemon.execution_database) as conn:
                assert (
                    conn.execute(
                        "SELECT COUNT(*) FROM coordinator_assignments WHERE run_uri = ? AND state != 'released'",
                        (child.run_uri,),
                    ).fetchone()[0]
                    == 1
                )
            assert not (service.daemon.run_store_root / "target-1").exists()
            with sqlite3.connect(service.daemon.execution_database) as writer:
                writer.execute("BEGIN IMMEDIATE")
                assert not read_releases((child.run_uri,))
            allow_release.set()
            try:
                assert sample_read.wait(20)
                assert scans[-1] == ((child.run_uri,), True)
                with ThreadPoolExecutor(max_workers=1) as pool:
                    pool.submit(daemon.reconcile_once).result(timeout=4)
                # A real new reference commits during the physical-owner read.
                # Keep its own capture from starting before its cancellation.
                with daemon._preparations._reconcile_lock:
                    client.prepare_run(replace(_request(), operation_id="peer-proof", run_name="peer-proof"))
                    client.cancel_preparation("peer-proof")
                allow_sample.set()
                assert rechecked.wait(15)
                observed = client.operation(cancellation.operation_id)
                assert observed.state == "pending"
            finally:
                allow_sample.set()
                allow_recheck.set()
            cancelled = client.wait_operation("prepare-1", timeout_seconds=25).operation
            assert cancelled.state == "cancelled"
            if run_intent:
                control = client.wait_operation(cancellation.operation_id, timeout_seconds=25).operation
                assert control.kind == "cancel_run" and control.state == "applied"
            else:
                assert client.cancel_preparation("prepare-1") == cancelled
            assert (
                client.admission(child.admission_id).admission.state.value
                == "CANCELLED"
            )
            assert _result(cancelled)["prepared_run"] is None
            assert (
                SQLiteAgentJournal(
                    service.daemon.agent_journal, _allow_initialize=False
                ).retained_claim_commands()
                == ()
            )
            assert len(client.admissions().admissions) == 1
    finally:
        allow_sample.set()
        allow_recheck.set()
        allow_release.set()
        if connection is not None:
            connection.close()
        listener.close()
        server.stop()
        daemon.stop()


def test_restart_reopens_real_nonterminal_admission_and_retained_worker_journal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from weave import compose_config
    from loom.queue.local_daemon_execution import LocalDaemonExecution

    _service(tmp_path)
    config_path = tmp_path / "coordinator.json"
    authored = json.loads(config_path.read_text())
    authored.pop("preparation")
    config_path.write_text(json.dumps(authored))
    agent_path = tmp_path / "agent.json"
    authored = json.loads(agent_path.read_text())
    authored["resident_profiles"][0].pop("preparation_shared_roots")
    agent_path.write_text(json.dumps(authored))
    service = load_coordinator_service_config(config_path)
    LocalDaemon.initialize_deployment(service.daemon)
    assert service.daemon.resident_worker_launch_profile is not None
    assert service.daemon.agent_root is not None
    profile = ResidentProfileDescriptor.from_dict(
        service.daemon.resident_worker_launch_profile.descriptor
    )
    requirements = {
        "produce": ExecutionRequirement(
            profile.project_fingerprint,
            profile.environment_fingerprint,
            profile.executor_fingerprint,
        )
    }
    source = tmp_path / "projects" / "pipeline.yaml"
    complete = prepare_managed_run(
        service, compose_config(source), "complete", execution_requirements=requirements
    )
    barrier = tmp_path / "worker-barrier"
    authored = json.loads(source.read_text())
    authored["pipeline"]["stages"][0]["factory"] = {
        "_target_": "tests.support.pipeline_execution_stages.ReleaseStage"
    }
    authored["pipeline"]["stages"][0]["config"] = {
        "marker_dir": str(barrier),
        "timeout_seconds": 60,
    }
    source.write_text(json.dumps(authored))
    active = prepare_managed_run(
        service, compose_config(source), "active", execution_requirements=requirements
    )
    first = LocalDaemon(service.daemon)
    first.start()
    server = LocalDaemonSocketServer(first, service.daemon.endpoint)
    server.start()
    try:
        with CoordinatorClient.from_unix_socket(service.daemon.endpoint) as client:
            client.submit(LocalDaemonAdmissionRequest("complete", complete.run_uri))
            assert (
                client.wait("complete", timeout_seconds=25).state.value == "SUCCEEDED"
            )
            client.submit(LocalDaemonAdmissionRequest("active", active.run_uri))
            deadline = monotonic() + 25
            while not (barrier / "produce.started").exists():
                assert monotonic() < deadline
                sleep(0.01)
            coordinator_id = client.status().coordinator_id
            admissions = client.admissions().admissions
            assert {row.state.value for row in admissions} == {"SUCCEEDED", "ACTIVE"}
    finally:
        server.stop()
        first.stop()

    journal = SQLiteAgentJournal(service.daemon.agent_journal, _allow_initialize=False)
    retained = journal.retained_claim_commands()
    assert len(retained) == 1
    assert isinstance(retained[0].assignment, ManagedAssignment)
    assert retained[0].assignment.run_uri == active.run_uri
    worker_files = {
        path: path.read_bytes()
        for path in (
            service.daemon.agent_journal,
            service.daemon.agent_root / "control.sqlite",
        )
    }
    assert {path: path.read_bytes() for path in worker_files} == worker_files
    assert (
        SQLiteAgentJournal(service.daemon.agent_journal, _allow_initialize=False).retained_claim_commands()
        == retained
    )

    entered = Event()
    resume = LocalDaemonExecution.resume_retained_local_work

    def observe_resume(execution):
        entered.set()
        return resume(execution)

    monkeypatch.setattr(
        LocalDaemonExecution, "resume_retained_local_work", observe_resume
    )
    replacement = LocalDaemon(service.daemon)
    try:
        with ThreadPoolExecutor(max_workers=1) as threads:
            starting = threads.submit(replacement.start)
            assert entered.wait(25)
            assert not starting.done()
            (barrier / "release").touch()
            starting.result(timeout=25)
        assert replacement.status().coordinator_id == coordinator_id
        assert replacement._admission_for_queue_item("complete").admission_id == next(
            row.admission_id for row in admissions if row.queue_item_id == "complete"
        )
        outcome = replacement._wait("active", timeout_seconds=25)
        assert outcome.state.value == "SUCCEEDED"
        assert outcome.admission_id == next(
            row.admission_id for row in admissions if row.queue_item_id == "active"
        )
        assert (
            SQLiteAgentJournal(
                service.daemon.agent_journal, _allow_initialize=False
            ).retained_claim_commands()
            == ()
        )
        with sqlite3.connect(service.daemon.execution_database) as conn:
            assert (
                conn.execute("SELECT COUNT(*) FROM coordinator_assignments").fetchone()[
                    0
                ]
                == 2
            )
        store = LocalRunStore(service.daemon.run_store_root)
        result = StageWorkerResult.from_dict(
            store.read_stage_worker_result(active.run_uri, "produce", attempt=1)
        )
        assert LocalArtifactStore(store.local_artifact_root(active.run_uri)).load(
            result.outputs["data"]
        ) == {"stage": "produce"}
    finally:
        (barrier / "release").touch()
        replacement.stop()


def test_cancellation_before_capture_is_durable_and_keeps_the_target_absent(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    LocalDaemon.initialize_deployment(service.daemon)
    daemon = LocalDaemon(service.daemon, preparation=CoordinatorPreparation(service))
    daemon._preparations._reconcile_lock.acquire()
    daemon.start()
    try:
        accepted = daemon.prepare_run(_request(), principal_id="caller")
        with pytest.raises(QueueConflictError, match="another operation"):
            daemon.prepare_run(
                replace(_request(), operation_id="prepare-other"), principal_id="caller"
            )
        with pytest.raises(QueueConflictError, match="intent conflicts"):
            daemon.prepare_run(_request(), principal_id="another-caller")
        with pytest.raises(PreparationNotAccepted, match="result_too_large"):
            daemon.prepare_run(
                replace(_request(), operation_id="p" * (64 * 1024), run_name="other"),
                principal_id="caller",
            )
        with sqlite3.connect(service.daemon.control_database) as conn:
            assert (
                conn.execute("SELECT COUNT(*) FROM preparation_operations").fetchone()[
                    0
                ]
                == 1
            )
            assert (
                conn.execute("SELECT COUNT(*) FROM managed_admissions").fetchone()[0]
                == 0
            )
        assert (
            daemon.cancel_preparation(
                accepted.operation_id, principal_id="caller"
            ).state
            == "pending"
        )
        daemon._preparations._reconcile_lock.release()
        completed = daemon.wait_operation(accepted.operation_id, timeout=10).operation
        assert completed.state == "cancelled"
        assert not (tmp_path / "snapshots").exists()
        assert not (tmp_path / "runs" / "target-1").exists()
        assert daemon.prepare_run(_request(), principal_id="caller") == completed
        with pytest.raises(QueueConflictError, match="intent conflicts"):
            daemon.prepare_run(
                replace(_request(), config_path="changed.yaml"), principal_id="caller"
            )
    finally:
        if daemon._preparations._reconcile_lock.locked():
            daemon._preparations._reconcile_lock.release()
        daemon.stop()


@pytest.mark.parametrize(
    "boundary,mode", (("captured", "shared"), ("child_accepted", "shared"),
                      ("published", "shared"), ("report_unavailable", "shared"),
                      ("captured", "staged"))
)
def test_restart_reuses_capture_and_replays_a_claimed_complete_target(
    tmp_path: Path, boundary: str, mode: str
) -> None:
    service = _service(tmp_path, mode=mode)
    reached = Event()
    prior_request = replace(_request(), operation_id="retained-shared", run_name="retained-shared")
    prior_operation = None
    prior_target = service.daemon.run_store_root / "retained-shared"
    prior_files = {}

    class InterruptedPreparation(CoordinatorPreparation):
        def prepare_child(self, *args, **kwargs):
            if boundary == "captured" and args[1].operation_id == "prepare-1":
                reached.set()
                raise RuntimeError("injected interruption after durable capture")
            return super().prepare_child(*args, **kwargs)

        def publish_target(self, *args, **kwargs):
            receipt = super().publish_target(*args, **kwargs)
            if boundary in {"published", "report_unavailable"}:
                reached.set()
                raise RuntimeError(
                    f"injected interruption after publication of {receipt.run_uri}"
                )
            return receipt

    class InterruptedDaemon(LocalDaemon):
        def _submit(self, *args, **kwargs):
            admitted = super()._submit(*args, **kwargs)
            if boundary == "child_accepted":
                reached.set()
                raise RuntimeError("injected loss of the child admission response")
            return admitted

    LocalDaemon.initialize_deployment(service.daemon)
    config_path = tmp_path / "coordinator.json"
    daemon = InterruptedDaemon(
        service.daemon,
        preparation=InterruptedPreparation(service),
        trusted_scheduling_loader=lambda: (
            load_coordinator_service_config(config_path, current=service).daemon
        ),
    )
    daemon.start()
    server = LocalDaemonSocketServer(daemon, service.daemon.endpoint)
    server.start()
    try:
        if mode == "shared" and boundary == "captured":
            daemon.prepare_run(prior_request, principal_id="caller")
            prior_operation = daemon.wait_operation(prior_request.operation_id, timeout=25).operation
            assert prior_operation.state == "applied", prior_operation
            prior_files = {path.relative_to(prior_target): (path.read_bytes(), path.stat().st_mtime_ns)
                           for path in prior_target.rglob("*") if path.is_file()}
        daemon.prepare_run(_request(mode), principal_id="caller")
        assert reached.wait(25), daemon.operation("prepare-1")
        # Protected changes use the same atomic reload as the CLI. Accepted
        # preparation retains its snapshot even after new preparation is disabled.
        config_data = json.loads(config_path.read_text())
        config_data.pop("preparation")
        config_path.write_text(json.dumps(config_data))
        reloaded = CoordinatorOperatorClient.from_unix_socket(service.daemon.endpoint, expected_coordinator_id=daemon.status().coordinator_id).reload_scheduling(
            CoordinatorSchedulingReload(
                "disable-preparation",
                daemon.status().scheduling_epoch,
                "disable new preparation while retained work reconciles",
            )
        )
        assert reloaded["state"] == "applied", reloaded
    finally:
        server.stop()
        daemon.stop()
    store = LocalRunStore(service.daemon.run_store_root)
    target = service.daemon.run_store_root / "target-1"
    authority_path = Path(".loom/authority.sqlite3")
    authority_files = {authority_path, Path(str(authority_path) + "-wal"), Path(str(authority_path) + "-shm")}

    def lifecycle_rows():
        from contextlib import closing

        with closing(sqlite3.connect(target / authority_path)) as conn:
            return {
                table: tuple(conn.execute(f'SELECT * FROM "{table}"'))
                for (table,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
                if table != "run_annotations"
            }

    authority_before = lifecycle_rows() if boundary in {"published", "report_unavailable"} else None
    before = {
        path.relative_to(target): (path.read_bytes(), path.stat().st_mtime_ns)
        for path in target.rglob("*")
        if path.is_file() and path.relative_to(target) not in authority_files
    }
    (tmp_path / "projects" / "pipeline.yaml").write_text(
        "invalid edited authoring bytes"
    )
    with sqlite3.connect(service.daemon.control_database) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 20
    assert service.daemon.agent_root is not None
    with sqlite3.connect(service.daemon.agent_root / "control.sqlite") as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 12
    service = load_coordinator_service_config(config_path)
    report_unavailable, allow_report = Event(), Event()

    class ReopenedPreparation(CoordinatorPreparation):
        def read_report(self, *args, **kwargs):
            if boundary == "report_unavailable" and not allow_report.is_set():
                report_unavailable.set()
                raise QueueServiceError(
                    "injected temporary report-store unavailability"
                )
            return super().read_report(*args, **kwargs)

    resumed = LocalDaemon(service.daemon, preparation=ReopenedPreparation(service))
    resumed.start()
    try:
        if boundary == "report_unavailable":
            assert report_unavailable.wait(25)
            assert resumed._preparations._reconcile_lock.acquire(timeout=5)
            try:
                pending = resumed.operation("prepare-1")
                assert pending.state == "applying"
                assert pending.code == "preparation_unavailable"
            finally:
                resumed._preparations._reconcile_lock.release()
            allow_report.set()
        completed = resumed.wait_operation("prepare-1", timeout=25).operation
        assert completed.state == "applied", completed
        receipt = _result(completed)["prepared_run"]
        snapshot = store.read_config_snapshot(receipt["run_uri"], "resolved")
        assert snapshot is not None
        from loom.serialization.configuration import read_configuration_json

        resolved = read_configuration_json(snapshot)
        assert cast(Any, resolved)["pipeline"]["stages"][0]["config"] == {"value": 41}
        with sqlite3.connect(service.daemon.control_database) as conn:
            assert (
                conn.execute("SELECT COUNT(*) FROM managed_admissions").fetchone()[0]
                == (2 if prior_operation is not None else 1)
            )
        if boundary in {"published", "report_unavailable"}:
            assert {
                path.relative_to(target): (path.read_bytes(), path.stat().st_mtime_ns)
                for path in target.rglob("*")
                if path.is_file() and path.relative_to(target) not in authority_files
            } == before
            # Initialization after the lost publication response is the sole
            # permitted authority change; lifecycle/provenance rows are intact.
            assert lifecycle_rows() == authority_before
            factory = service.daemon.coordinator_authority_factory
            assert factory is not None
            annotations = factory(receipt["run_uri"]).read_run_annotations(receipt["run_uri"])
            assert annotations is not None
            assert annotations.revision == 1
            assert annotations.initializer_operation_id == "prepare-1"
        managed_root = CleanupManagedRoot(
            "fixture",
            str(tmp_path),
            ownership_key="fixture",
            metadata={"owned_by": "loom"},
        )
        for retained in (
            str(target),
            (
                str(tmp_path / "snapshots" / _result(completed)["input_receipt"]["reference"]["path"])
                if mode == "shared" else _result(completed)["input_receipt"]["reference"]["uri"]
            ),
            _result(completed)["report_ref"]["uri"],
        ):
            decision = assess_local_target_safety(
                CleanupTargetRef(
                    CleanupTargetKind.LOCAL_PATH, retained, ownership_key="fixture"
                ),
                (managed_root,),
            )
            assert (
                decision.reason_code
                is CleanupSafetyReason.RETAINED_PREPARATION_EVIDENCE
            )
        assert resumed.prepare_run(_request(mode), principal_id="caller") == completed
        if prior_operation is not None:
            assert resumed.prepare_run(prior_request, principal_id="caller") == prior_operation
            assert {path.relative_to(prior_target): (path.read_bytes(), path.stat().st_mtime_ns)
                    for path in prior_target.rglob("*") if path.is_file()} == prior_files
    finally:
        resumed.stop()


@pytest.mark.parametrize(
    "fault,code",
    (
        ("checks", "preflight_failed"),
        ("compose", "preparation_child_failed"),
        ("runtime_path", "invalid_preparation_report"),
        ("profile", "installation_mismatch"),
        ("requirements", "installation_mismatch"),
        ("missing_requirement", "invalid_preparation_report"),
        ("malformed_preflight", "invalid_preparation_report"),
        ("malformed_requirements", "invalid_preparation_report"),
        ("malformed_pipeline", "invalid_preparation_report"),
        ("malformed_runtime", "invalid_preparation_report"),
        ("malformed_worker_result", "invalid_preparation_report"),
        ("malformed_json", "preparation_child_failed"),
        ("malformed_companion", "preparation_child_failed"),
        ("worker_result", "invalid_preparation_report"),
        ("checksum", "invalid_preparation_report"),
        ("required_unavailable", "preflight_failed"),
    ),
)
def test_child_failure_or_inconsistent_evidence_never_publishes(
    tmp_path: Path,
    fault: str,
    code: str,
) -> None:
    service = _service(tmp_path)
    source = tmp_path / "projects" / "pipeline.yaml"
    authored = json.loads(source.read_text())
    stage = authored["pipeline"]["stages"][0]
    if fault == "checks":
        stage["inputs"] = {"missing": "unavailable.data"}
    elif fault == "compose":
        stage["config"] = {"_recipe_": "uninstalled-recipe"}
    elif fault == "runtime_path":
        stage["config"] = {"input_path": str(tmp_path / "worker-private")}
    source.write_text(json.dumps(authored))

    if fault == "malformed_companion":
        config = json.loads((tmp_path / "agent.json").read_text())
        config["resident_profiles"][0]["environment"] = _damaged_native_report_environment(tmp_path, fault)
        (tmp_path / "agent.json").write_text(json.dumps(config))
        service = load_coordinator_service_config(tmp_path / "coordinator.json")

    if fault in {
        "profile",
        "requirements",
        "missing_requirement",
        "required_unavailable",
        "malformed_preflight",
        "malformed_requirements",
        "malformed_pipeline",
        "malformed_runtime",
        "malformed_json",
    }:
        # Corrupt the native report before its artifact checksum and output commit.
        agent_path = tmp_path / "agent.json"
        config = json.loads(agent_path.read_text())
        config["resident_profiles"][0]["environment"] = _damaged_native_report_environment(tmp_path, fault)
        agent_path.write_text(json.dumps(config))
        service = load_coordinator_service_config(tmp_path / "coordinator.json")

    class ChangedPersistedEvidence(CoordinatorPreparation):
        def read_report(self, config, admission, request, binding):
            # Exercise disagreement at the existing filesystem evidence boundary,
            # using a real committed child rather than a fabricated admission.
            store = LocalRunStore(config.run_store_root)
            stored_result = store.read_stage_worker_result(
                admission.run_uri, "prepare", attempt=1
            )
            assert stored_result is not None
            result: dict[str, Any] = stored_result
            if fault in {"worker_result", "malformed_worker_result"}:
                if fault == "worker_result":
                    result["outputs"]["report"]["artifact_id"] = "different-report"
                else:
                    result["outputs"]["report"]["artifact_id"] = None
                store.write_stage_worker_result(
                    admission.run_uri, "prepare", result, attempt=1
                )
            elif fault == "checksum":
                reference = ArtifactRef.from_dict(result["outputs"]["report"])
                path = uri_to_path(reference.uri)
                path.write_text('{"changed": true}')
            return super().read_report(config, admission, request, binding)

    LocalDaemon.initialize_deployment(service.daemon)
    daemon = LocalDaemon(service.daemon, preparation=ChangedPersistedEvidence(service))
    daemon.start()
    try:
        daemon.prepare_run(_request(), principal_id="caller")
        failed = daemon.wait_operation("prepare-1", timeout=25).operation
        assert (failed.state, failed.code) == ("failed", code), failed
        assert _result(failed)["prepared_run"] is None
        assert not (service.daemon.run_store_root / "target-1").exists()
        child = daemon._admission(_result(failed)["preparation_admission_id"])
        assert child.state.value == ("FAILED" if fault in {"compose", "malformed_json", "malformed_companion"} else "SUCCEEDED")
        if fault in {"malformed_json", "malformed_companion"}:
            from loom.queue._managed_local import SQLiteAgentJournal
            assert SQLiteAgentJournal(service.daemon.agent_journal, _allow_initialize=False).retained_claim_commands() == ()
            with sqlite3.connect(service.daemon.execution_database) as conn:
                assert conn.execute("SELECT COUNT(*) FROM coordinator_assignments WHERE state != 'released'").fetchone()[0] == 0
            stored = LocalRunStore(service.daemon.run_store_root).read_stage_worker_result(child.run_uri, "prepare", attempt=1)
            assert stored is not None
            failure = StageWorkerResult.from_dict(stored).failure
            assert isinstance(failure, ExecutionFailure)
            assert failure.details["worker_result"] == "invalid_preparation_report_closure"
            assert "preparation" in failure.message.lower()
        if fault == "checks":
            assert _result(failed)["preflight_status"] == "FAIL"
            assert _result(failed)["report_ref"] is not None
        if fault == "required_unavailable":
            assert _result(failed)["report_ref"] is not None
            assert any(
                check["status"] == "SKIP"
                and check["details"].get("applicability") == "required"
                for check in _result(failed)["preflight"]["checks"]
            )
        assert len(daemon.admissions().admissions) == 1
    finally:
        daemon.stop()


def test_preparation_rechecks_slurm_identity_after_an_off_guard_read(tmp_path, monkeypatch):
    from loom.queue.errors import QueueConflictError
    from tests.unit.loom.queue.test_slurm_admission import ReservationFixture

    service = _service(tmp_path)
    monkeypatch.setattr(LocalDaemon, "_serve", lambda self: self._stop.wait())
    LocalDaemon.initialize_deployment(service.daemon)
    daemon = LocalDaemon(service.daemon, preparation=CoordinatorPreparation(service))
    daemon.start()
    sampled, resume = Event(), Event()
    try:
        execution = daemon._execution
        assert execution is not None
        fixture_root = tmp_path / "reservation"
        fixture_root.mkdir()
        fixture = ReservationFixture(fixture_root)
        fixture.work = execution.stage_work_store
        assignment, args = fixture.candidate("competing-stage", 0)
        store = execution.slurm_assignments
        query = store.has_operation
        observations = []

        def pause(identity):
            value = query(identity)
            if identity == assignment.operation_id:
                observations.append(value)
                if len(observations) == 1:
                    sampled.set()
                    assert resume.wait(10)
            return value

        monkeypatch.setattr(store, "has_operation", pause)
        def reserve(candidate, options):
            record = fixture.work.find_stage_work(candidate.stage_work_id)
            assert record is not None
            store.reserve(candidate, **{**options, "max_reserved_gpus": None},
                          _reservation_transaction=lambda: execution._reservation_transaction(
                              record, (daemon._epoch, daemon._scheduling_epoch), slurm_operation_id=candidate.operation_id,
                          ))

        with ThreadPoolExecutor(max_workers=2) as workers:
            pending = workers.submit(
                daemon.prepare_run, replace(_request(), operation_id=assignment.operation_id), principal_id="caller",
            )
            try:
                assert sampled.wait(5)
                workers.submit(reserve, assignment, args).result(timeout=4)
            finally:
                resume.set()
            with pytest.raises(QueueConflictError, match="identity is ambiguous"):
                pending.result(timeout=5)
        assert observations == [False, True]
        with daemon._connection() as conn:
            assert not conn.execute("SELECT 1 FROM preparation_operations WHERE operation_id=?",
                                    (assignment.operation_id,)).fetchone()
        next_assignment, options = fixture.candidate("public-first", 0)
        daemon.prepare_run(replace(_request(), operation_id=next_assignment.operation_id), principal_id="caller")
        with pytest.raises(QueueConflictError, match="owned by a preparation"):
            reserve(next_assignment, options)
        assert not query(next_assignment.operation_id)
    finally:
        resume.set()
        daemon.stop()


def test_run_cancellation_yields_to_peer_reads_and_replays_without_external_probe(tmp_path, monkeypatch):
    from loom.queue import _coordinator_transactions

    service = _service(tmp_path)
    monkeypatch.setattr(LocalDaemon, "_serve", lambda self: self._stop.wait())
    LocalDaemon.initialize_deployment(service.daemon)
    daemon = LocalDaemon(service.daemon, preparation=CoordinatorPreparation(service))
    daemon.start()
    retry, contended = Event(), Event()
    sampled, resume = Event(), Event()
    try:
        accepted = daemon.start_run(RunRequest(_request(), "target"), principal_id="caller")
        execution = daemon._execution
        assert execution is not None
        original = execution.slurm_assignments.has_operation
        probed = []

        def lookup(identity):
            value = original(identity)
            probed.append(identity)
            sampled.set()
            assert resume.wait(8)
            return value

        def wait_to_retry(_seconds):
            contended.set()
            assert retry.wait(8)

        monkeypatch.setattr(execution.slurm_assignments, "has_operation", lookup)
        monkeypatch.setattr(_coordinator_transactions, "sleep", wait_to_retry)
        with ThreadPoolExecutor(max_workers=2) as workers:
            try:
                with daemon._connection() as writer:
                    writer.execute("BEGIN IMMEDIATE")
                    pending = workers.submit(daemon.cancel_run_operation, accepted.operation_id, principal_id="caller")
                    assert contended.wait(4)
                    assert workers.submit(daemon.operation, accepted.operation_id).result(timeout=3).state == "pending"
                    writer.rollback()
                retry.set()
                assert sampled.wait(4)
                assert workers.submit(daemon.operation, accepted.operation_id).result(timeout=3).state == "pending"
            finally:
                resume.set()
                retry.set()
            receipt = pending.result(timeout=5)
        assert receipt.state == "pending"
        assert daemon.cancel_run_operation(accepted.operation_id, principal_id="caller") == receipt
        assert probed == [receipt.operation_id]
        with daemon._connection() as conn:
            assert conn.execute("SELECT COUNT(*) FROM preparation_cancellations").fetchone()[0] == 1
    finally:
        resume.set()
        retry.set()
        daemon.stop()


def test_preparation_rejects_other_operation_ids_and_public_child_submission(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    LocalDaemon.initialize_deployment(service.daemon)
    daemon = LocalDaemon(
        service.daemon,
        preparation=CoordinatorPreparation(service),
        trusted_scheduling_loader=lambda: service.daemon,
    )
    daemon.start()
    server = LocalDaemonSocketServer(daemon, service.daemon.endpoint)
    server.start()
    try:
        occupied = CoordinatorOperatorClient.from_unix_socket(service.daemon.endpoint, expected_coordinator_id=daemon.status().coordinator_id).reload_scheduling(
            CoordinatorSchedulingReload(
                "occupied-id",
                daemon.status().scheduling_epoch,
                "native operation collision",
            ),
        )
        assert occupied["state"] == "applied", occupied
        with CoordinatorClient.from_unix_socket(service.daemon.endpoint) as client:
            with pytest.raises(CoordinatorClientError) as collision:
                client.prepare_run(replace(_request(), operation_id="occupied-id"))
            assert collision.value.code == "conflict"
            assert collision.value.mutation_outcome == "not_applied"
            assert client.operation("occupied-id").kind == "scheduling_reload"
            assert not (tmp_path / "snapshots").exists()
            client.prepare_run(_request())
            prepared = client.wait_operation("prepare-1", timeout_seconds=25).operation
            assert prepared.state == "applied", prepared
            child = client.admission(
                _result(prepared)["preparation_admission_id"]
            ).admission
            for request in (
                LocalDaemonAdmissionRequest("different-queue", child.run_uri),
                LocalDaemonAdmissionRequest(
                    child.queue_item_id, _result(prepared)["prepared_run"]["run_uri"]
                ),
            ):
                with pytest.raises(CoordinatorClientError) as reserved:
                    client.submit(request)
                assert reserved.value.code == "conflict"
                assert reserved.value.mutation_outcome == "not_applied"
            assert len(client.admissions().admissions) == 1
    finally:
        server.stop()
        daemon.stop()


def test_partial_target_is_preserved_as_a_publication_conflict(tmp_path: Path) -> None:
    service = _service(tmp_path)
    target = service.daemon.run_store_root / "target-1"
    target.mkdir(parents=True)
    sentinel = target / "partial-write.json"
    sentinel.write_text("interrupted native publication")
    before = sentinel.read_bytes(), sentinel.stat().st_mtime_ns
    LocalDaemon.initialize_deployment(service.daemon)
    daemon = LocalDaemon(service.daemon, preparation=CoordinatorPreparation(service))
    daemon.start()
    try:
        daemon.prepare_run(_request(), principal_id="caller")
        completed = daemon.wait_operation("prepare-1", timeout=25).operation
        assert (completed.state, completed.code) == ("conflict", "publication_conflict")
        assert _result(completed)["preflight_status"] == "PASS"
        assert _result(completed)["report_ref"] is not None
        assert _result(completed)["prepared_run"] is None
        assert (sentinel.read_bytes(), sentinel.stat().st_mtime_ns) == before
        assert tuple(target.iterdir()) == (sentinel,)
        assert (
            daemon.cancel_preparation("prepare-1", principal_id="caller") == completed
        )
    finally:
        daemon.stop()


def test_peer_finishes_while_cancelled_child_authority_read_is_held(tmp_path, monkeypatch):
    from loom.pipeline.stores.sqlite_authority import SQLitePerRunAuthorityStore

    service = _service(tmp_path)
    entered, release, returned = Event(), Event(), Event()
    original = SQLitePerRunAuthorityStore.read_revision_status
    held_uri = []

    def hold_first_child_read(store, uri):
        observed = original(store, uri)
        if not held_uri and "loom-preparation-" in uri:
            held_uri.append(uri)
            entered.set()
            assert release.wait(90)
            returned.set()
        return observed

    monkeypatch.setattr(SQLitePerRunAuthorityStore, "read_revision_status", hold_first_child_read)
    LocalDaemon.initialize_deployment(service.daemon)
    daemon = LocalDaemon(service.daemon, preparation=CoordinatorPreparation(service))
    daemon.start()
    try:
        daemon.prepare_run(_request(), principal_id="caller")
        assert entered.wait(30), daemon.operation("prepare-1")
        peer = replace(_request(), operation_id="prepare-peer", run_name="peer")
        daemon.start_run(RunRequest(peer, "execute-peer"), principal_id="caller")
        completed = daemon.wait_operation("prepare-peer", timeout=40).operation
        assert completed.state == "applied", completed
        admission = daemon._wait("execute-peer", timeout_seconds=30)
        assert admission.state.value == "SUCCEEDED", admission
        store = LocalRunStore(service.daemon.run_store_root)
        worker = StageWorkerResult.from_dict(store.read_stage_worker_result(admission.run_uri, "produce", attempt=1))
        assert LocalArtifactStore(store.local_artifact_root(admission.run_uri)).load(worker.outputs["data"]) == {"value": 41}

        daemon.cancel_preparation("prepare-1", principal_id="caller")
        cancelled = daemon.wait_operation("prepare-1", timeout=10).operation
        assert cancelled.state == "cancelled", cancelled
        assert not returned.is_set()
        release.set()
        assert returned.wait(5)
        daemon.reconcile_once()
        assert daemon.operation("prepare-1") == cancelled
        assert not (service.daemon.run_store_root / "target-1").exists()
    finally:
        release.set()
        daemon.stop()


def test_validated_reports_survive_publication_capacity_wait(tmp_path, monkeypatch):
    from collections import Counter

    service = _service(tmp_path)
    reads, submissions, publications = Counter(), Counter(), Counter()
    reads_at_first_offer: dict[str, int] = {}
    blocked, release = Event(), Event()
    requests = [
        replace(_request(), operation_id=f"capacity-{i}", run_name=f"capacity-{i}")
        for i in range(2)
    ]

    class CountedPreparation(CoordinatorPreparation):
        def read_report(self, config, admission, request, binding):
            reads[request.operation_id] += 1
            return super().read_report(config, admission, request, binding)

        def publish_target(self, config, request, report):
            # Contention for the renderer can defer an attempt before any target write.
            receipt = super().publish_target(config, request, report)
            publications[request.operation_id] += 1
            return receipt

    LocalDaemon.initialize_deployment(service.daemon)
    daemon = LocalDaemon(service.daemon, preparation=CountedPreparation(service))
    daemon.start()
    bulk = daemon._result_verifications.bulk
    submit = bulk.submit

    def limited(operation_id, action, function, *args, **kwargs):
        if action == "preparation_target_publication" and not release.is_set():
            reads_at_first_offer.setdefault(operation_id, reads[operation_id])
            submissions[operation_id] += 1
            if all(submissions[r.operation_id] >= 3 for r in requests):
                blocked.set()
            return None
        return submit(operation_id, action, function, *args, **kwargs)

    monkeypatch.setattr(bulk, "submit", limited)
    try:
        for request in requests:
            daemon.prepare_run(request, principal_id="caller")
        assert blocked.wait(45), (reads, submissions)
        expected = {request.operation_id: 1 for request in requests}
        # A new child authority revision may require a fresh read before
        # publication is first offered. Repeated capacity refusals must reuse it.
        assert reads_at_first_offer.keys() == expected.keys()
        assert all(count >= 1 for count in reads_at_first_offer.values())
        assert reads == reads_at_first_offer
        release.set()
        daemon._wake.set()
        for request in requests:
            completed = daemon.wait_operation(
                request.operation_id, timeout=25
            ).operation
            assert completed.state == "applied", completed
            assert daemon.prepare_run(request, principal_id="caller") == completed
        assert publications == expected
    finally:
        release.set()
        daemon.stop()


@pytest.mark.parametrize("boundary", ("before_claim", "after_claim"))
def test_cancel_and_publication_race_uses_the_durable_claim(
    tmp_path: Path, boundary: str
) -> None:
    service = _service(tmp_path)
    entered, release = Event(), Event()

    class PausedPreparation(CoordinatorPreparation):
        def read_report(self, *args, **kwargs):
            report = super().read_report(*args, **kwargs)
            if boundary == "before_claim":
                entered.set()
                assert release.wait(25)
            return report

        def publish_target(self, *args, **kwargs):
            if boundary == "after_claim":
                entered.set()
                assert release.wait(25)
            return super().publish_target(*args, **kwargs)

    LocalDaemon.initialize_deployment(service.daemon)
    daemon = LocalDaemon(service.daemon, preparation=PausedPreparation(service))
    daemon.start()
    try:
        daemon.prepare_run(_request(), principal_id="caller")
        assert entered.wait(25), daemon.operation("prepare-1")
        assert daemon._cycle_lock.acquire(timeout=1), (
            "publication I/O held the global cycle lock"
        )
        daemon._cycle_lock.release()
        cancellation = daemon.cancel_preparation("prepare-1", principal_id="caller")
        assert cancellation.state == (
            "pending" if boundary == "before_claim" else "applying"
        )
        release.set()
        completed = daemon.wait_operation("prepare-1", timeout=25).operation
        assert completed.state == (
            "cancelled" if boundary == "before_claim" else "applied"
        ), completed
        assert (service.daemon.run_store_root / "target-1").exists() is (
            boundary == "after_claim"
        )
        assert (
            daemon.cancel_preparation("prepare-1", principal_id="caller") == completed
        )
    finally:
        release.set()
        daemon.stop()


@pytest.mark.parametrize("run_intent", [False, True])
@pytest.mark.parametrize("large", ("preflight", "receipt"))
def test_native_report_projection_omits_large_checks_and_rejects_large_receipts_before_publication(
    tmp_path: Path, large: str, run_intent: bool
) -> None:
    service = _service(tmp_path)
    config_path = tmp_path / "projects" / "pipeline.yaml"
    authored = json.loads(config_path.read_text())
    if large == "preflight":
        authored["runtime"]["notes"] = ["large native check context " * 5000]
    else:
        template = authored["pipeline"]["stages"][0]
        authored["pipeline"]["stages"] = [
            {**template, "name": f"stage_{index:04d}_" + "x" * 80}
            for index in range(800)
        ]
    config_path.write_text(json.dumps(authored))
    LocalDaemon.initialize_deployment(service.daemon)
    daemon = LocalDaemon(service.daemon, preparation=CoordinatorPreparation(service))
    daemon.start()
    try:
        if run_intent:
            daemon.start_run(RunRequest(_request(), "target-admission"), principal_id="caller")
        else:
            daemon.prepare_run(_request(), principal_id="caller")
        # The oversized receipt fixture composes 800 stages under coverage.
        completed = daemon.wait_operation("prepare-1", timeout=90).operation
        assert completed.state == ("applied" if large == "preflight" else "failed"), (
            completed
        )
        assert len(stable_json_bytes(completed.to_dict())) <= 64 * 1024
        assert _result(completed)["preflight_status"] == "PASS"
        reference = ArtifactRef.from_dict(
            ensure_plain_data(_result(completed)["report_ref"])
        )
        report = load_report(service.daemon.run_store_root, reference)
        assert isinstance(report, dict)
        assert report["preflight"]["status"] == "PASS"
        if large == "preflight":
            assert _result(completed)["preflight"] is None
            assert len(stable_json_bytes(report["preflight"])) > 64 * 1024
            assert _result(completed)["prepared_run"] is not None
        else:
            assert completed.code == "result_too_large"
            assert not (service.daemon.run_store_root / "target-1").exists()
    finally:
        daemon.stop()


def test_slurm_target_is_prepared_by_resident_child_without_dispatch(
    tmp_path: Path,
) -> None:
    from loom.pipeline.executors.slurm.commands import FakeSlurmCommandRunner
    from loom.pipeline.status import RunStatus
    from loom.queue.local_daemon_runtime import load_managed_local_runtime_record
    from tests.integration.queue.test_slurm_ready_stage import _profile

    service = _service(tmp_path)
    worker = service.daemon.resident_worker_launch_profile
    assert worker is not None
    runner = FakeSlurmCommandRunner()
    profile = replace(
        _profile(runner, capability_path=tmp_path / "slurm-capability"),
        **{
            key: worker.descriptor[key]
            for key in (
                "project_fingerprint",
                "environment_fingerprint",
                "executor_fingerprint",
            )
        },
    )
    from tests.integration.authority.test_coordinator_authority_api import (
        _authority_factory,
    )
    from loom.pipeline.stores.coordinator_authority import (
        embedded_coordinator_authority,
    )

    _, factory = _authority_factory(tmp_path)
    service = replace(
        service,
        daemon=replace(
            service.daemon,
            slurm_profiles=(profile,),
            coordinator_authority_factory=factory,
        ),
    )
    source = tmp_path / "projects" / "pipeline.yaml"
    authored = json.loads(source.read_text())
    authored["pipeline"]["stages"][0]["placement"] = {
        "execution_route": {"kind": "slurm", "profile": profile.profile_id}
    }
    source.write_text(json.dumps(authored))
    LocalDaemon.initialize_deployment(service.daemon)
    captured = Event()

    class HeldPreparation(CoordinatorPreparation):
        def prepare_child(self, *args, **kwargs):
            captured.set()
            raise OSError("preparation installation temporarily unavailable")

    first = LocalDaemon(service.daemon, preparation=HeldPreparation(service))
    first.start()
    try:
        accepted = first._preparations.accept(_request(), "local-owner")
        assert captured.wait(10)
    finally:
        first.stop()
    for changed in (
        replace(
            service.daemon, coordinator_authority_factory=embedded_coordinator_authority
        ),
        replace(
            service.daemon, slurm_profiles=(replace(profile, partition="different"),)
        ),
    ):
        unavailable = LocalDaemon(changed, preparation=CoordinatorPreparation(service))
        unavailable.start()
        try:
            unavailable.reconcile_once()
            with unavailable._connection() as connection:
                row = connection.execute(
                    "SELECT state, result_code FROM preparation_operations WHERE operation_id = ?",
                    (accepted.operation_id,),
                ).fetchone()
            assert (
                row["state"] == "pending"
                and row["result_code"] == "preparation_unavailable"
            )
            assert not (service.daemon.run_store_root / "target-1").exists()
        finally:
            unavailable.stop()
    daemon = LocalDaemon(service.daemon, preparation=CoordinatorPreparation(service))
    server = LocalDaemonSocketServer(daemon, service.daemon.endpoint)
    daemon.start()
    server.start()
    try:
        with CoordinatorClient.from_unix_socket(service.daemon.endpoint) as client:
            operation = client.operation(accepted.operation_id)
            complete = client.wait_operation(
                operation.operation_id, timeout_seconds=25
            ).operation
            assert complete.state == "applied", complete.to_dict()
            receipt = _result(complete)["prepared_run"]
            store = LocalRunStore(service.daemon.run_store_root)
            record = load_managed_local_runtime_record(store, receipt["run_uri"])
            placements = record["placements"]
            assert isinstance(placements, dict)
            target = placements["produce"]
            assert isinstance(target, dict)
            route = target["route"]
            assert isinstance(route, dict)
            assert route["profile_descriptor"] == profile.descriptor.to_dict()
            factory = service.daemon.coordinator_authority_factory
            assert factory is not None
            assert (
                factory(receipt["run_uri"]).open_run(receipt["run_uri"]).status
                is RunStatus.PLANNED
            )
            assert runner.calls == []
    finally:
        server.stop()
        daemon.stop()


def test_skip_only_prepared_target_terminalizes_without_executing(
    tmp_path: Path,
) -> None:
    from loom.pipeline.status import RunStatus, StageStatus
    from tests.support.lifecycle_observers import captured_events, selected_capture

    service = _service(tmp_path)
    observed = tmp_path / "observer.jsonl"
    service = replace(service, event_observers=selected_capture(observed))
    LocalDaemon.initialize_deployment(service.daemon)
    daemon = LocalDaemon(
        service.daemon, preparation=CoordinatorPreparation(service),
        event_observers=service.event_observers,
    )
    server = LocalDaemonSocketServer(daemon, service.daemon.endpoint)
    daemon.start()
    server.start()
    try:
        with CoordinatorClient.from_unix_socket(service.daemon.endpoint) as client:
            request = replace(
                _request(), run_options={"selectors": {"skip_stages": ["produce"]}}
            )
            operation = client.prepare_run(request)
            complete = client.wait_operation(
                operation.operation_id, timeout_seconds=25
            ).operation
            assert complete.state == "applied", complete.to_dict()
            receipt = _result(complete)["prepared_run"]
            factory = service.daemon.coordinator_authority_factory
            assert factory is not None
            authority = factory(receipt["run_uri"])
            assert authority.open_run(receipt["run_uri"]).status is RunStatus.PLANNED
            client.submit(
                LocalDaemonAdmissionRequest("skip-target", receipt["run_uri"])
            )
            assert (
                client.wait("skip-target", timeout_seconds=25).state.value
                == "SUCCEEDED"
            )
            snapshot = authority.open_run(receipt["run_uri"])
            assert snapshot.status is RunStatus.SUCCEEDED
            assert snapshot.stages[0].status is StageStatus.SKIPPED
            assert not snapshot.stages[0].attempts
            events = authority.list_audit_events(receipt["run_uri"])
            kinds = [event.event_type for event in events]
            assert "stage.skipped" in kinds and "run.completed" in kinds
            assert "stage.started" not in kinds and "run.started" not in kinds
            assert [event.event_id for event in events] == [
                event["event_id"] for event in captured_events(observed, receipt["run_uri"])
            ]
            assert (
                LocalRunStore(service.daemon.run_store_root).read_stage_worker_result(
                    receipt["run_uri"], "produce", attempt=1
                )
                is None
            )
    finally:
        server.stop()
        daemon.stop()


def test_reuse_only_plan_completes_from_planned_without_new_attempt(
    tmp_path: Path,
) -> None:
    from weave import compose_config
    from loom.pipeline import PipelineSpec
    from loom.pipeline.planning import (
        PlanAction,
        build_stage_fingerprint,
        plan_pipeline,
    )
    from loom.pipeline.runtime import RunOptions, build_runtime_metadata
    from loom.pipeline.status import RunStatus, StageStatus, StageStatusRecord
    from loom.pipeline.stores import path_to_run_uri
    from loom.pipeline.stores.coordinator_authority import publish_prepared_run
    from loom.queue.local_daemon_runtime import prepare_managed_local_runtime_record
    from loom.queue.managed_local_preparation import _persist_composed_config
    from tests.support.lifecycle_observers import captured_events, selected_capture

    service = _service(tmp_path)
    observed = tmp_path / "observer.jsonl"
    service = replace(service, event_observers=selected_capture(observed))
    store = LocalRunStore(service.daemon.run_store_root)
    run_uri = path_to_run_uri(service.daemon.run_store_root / "reusable")
    store.create_run(run_uri)
    composed = compose_config(tmp_path / "projects" / "pipeline.yaml")
    pipeline = PipelineSpec.from_config(composed.resolved["pipeline"])
    stage = pipeline.get_stage("produce")
    artifacts = LocalArtifactStore(store.local_artifact_root(run_uri))
    output = artifacts.save(
        {"value": 41},
        stage_name="produce",
        name="data",
        artifact_type="json",
        codec_key="json.v1",
    )
    store.write_stage_status(
        run_uri,
        "produce",
        StageStatusRecord(
            run_uri, "produce", StageStatus.SUCCEEDED, 1, "2026-09-12T00:00:00Z"
        ),
    )
    store.write_stage_inputs(run_uri, "produce", {}, attempt=1)
    store.write_stage_outputs(run_uri, "produce", {"data": output}, attempt=1)
    store.write_stage_fingerprint(
        run_uri,
        "produce",
        build_stage_fingerprint(stage, bound_inputs={}).to_dict(),
        attempt=1,
    )
    store.write_artifact_index(run_uri, {"produce.data": output})
    plan = plan_pipeline(
        pipeline,
        run_uri=run_uri,
        stage_state=store,
        artifact_index=store,
        plans=store,
        artifact_store=artifacts,
        persist=True,
    )
    assert plan.stage_plans[0].action is PlanAction.REUSE
    _persist_composed_config(store, run_uri, composed)
    options = RunOptions(run_uri=run_uri, executor="local")
    store.write_runtime_metadata(
        run_uri,
        build_runtime_metadata(options, stage_ids=pipeline.stage_names).to_dict(),
    )
    digest = prepare_managed_local_runtime_record(
        store=store,
        run_uri=run_uri,
        plan=plan,
        pipeline=pipeline,
        execution_requirements={
            "produce": ExecutionRequirement("project", "environment", "executor")
        },
        options=options,
    )
    publish_prepared_run(service.daemon.coordinator_authority_factory, run_uri, digest)
    factory = service.daemon.coordinator_authority_factory
    assert factory is not None
    from loom.pipeline.stores.sqlite_authority import SQLitePerRunAuthorityStore

    authority = SQLitePerRunAuthorityStore(run_uri)
    allocation = authority.allocate_stage_attempt(
        run_uri, "produce", owner_id="prior-worker", lease_ttl_seconds=30
    )
    assert allocation.lease is not None
    authority.record_output_commit(
        run_uri,
        "produce",
        attempt_id=allocation.attempt.attempt_id,
        fencing_token=allocation.lease.fencing_token,
        outputs={"data": output},
    )
    previous = authority.open_run(run_uri).stages[0].attempts
    previous_events = authority.list_audit_events(run_uri)
    LocalDaemon.initialize_deployment(service.daemon)
    daemon = LocalDaemon(service.daemon, event_observers=service.event_observers)
    server = LocalDaemonSocketServer(daemon, service.daemon.endpoint)
    daemon.start()
    server.start()
    try:
        with CoordinatorClient.from_unix_socket(service.daemon.endpoint) as client:
            client.submit(LocalDaemonAdmissionRequest("reuse-target", run_uri))
            outcome = client.wait("reuse-target", timeout_seconds=25)
            assert outcome.state.value == "SUCCEEDED", outcome
            factory = service.daemon.coordinator_authority_factory
            assert factory is not None
            snapshot = factory(run_uri).open_run(run_uri)
            assert snapshot.status is RunStatus.SUCCEEDED
            assert snapshot.stages[0].attempts == previous
            assert artifacts.load(output) == {"value": 41}
            events = authority.list_audit_events(run_uri)
            kinds = [event.event_type for event in events]
            assert kinds.count("run.completed") == 1
            assert "run.started" not in kinds and "stage.started" not in kinds
            assert events[:len(previous_events)] == previous_events
            assert [event.event_id for event in events[len(previous_events):]] == [
                event["event_id"] for event in captured_events(observed, run_uri)
            ]
    finally:
        server.stop()
        daemon.stop()


@pytest.mark.parametrize("fault,mode", ((None, "shared"), (None, "staged"), ("portable", "shared"), ("untrusted", "shared"), ("target", "shared")))
def test_native_local_file_graph_is_bound_from_preparation_to_execution(
    tmp_path: Path, fault: str | None, mode: str,
) -> None:
    from loom.queue.local_daemon_execution import load_managed_local_intent
    from loom.queue.preparation import LOCAL_PREPARATION_SCOPE

    service = _service(tmp_path, mode=mode, local=fault not in {"portable", "untrusted"})
    path = tmp_path / "projects" / "pipeline.yaml"
    authored = json.loads(path.read_text())
    stage = authored["pipeline"]["stages"][0]
    counter = tmp_path / "local-counter"
    stage["config"].update(counter_path=str(counter), weights_ref={"path": "/data/product"})
    if fault == "untrusted":
        stage["fingerprint"] = {LOCAL_PREPARATION_SCOPE: {
            "agent_id": "coordinator", "binding_fingerprint": "a" * 64,
        }}
    if fault == "target":
        stage["placement"] = {"target": "another-agent"}
    path.write_text(json.dumps(authored))
    LocalDaemon.initialize_deployment(service.daemon)
    daemon = LocalDaemon(service.daemon, preparation=CoordinatorPreparation(service))
    server = LocalDaemonSocketServer(daemon, service.daemon.endpoint)
    daemon.start()
    server.start()
    try:
        with CoordinatorClient.from_unix_socket(service.daemon.endpoint) as client:
            client.prepare_run(_request(mode))
            operation = client.wait_operation("prepare-1", timeout_seconds=25).operation
            if fault is not None:
                assert operation.state in {"failed", "conflict"}, operation.to_dict()
                assert not (service.daemon.run_store_root / "target-1").exists()
                assert not counter.exists()
                return
            assert operation.state == "applied", (operation.to_dict(), daemon._service_error)
            receipt = _result(operation)["prepared_run"]
            from copy import deepcopy
            from loom.preparation import decode_preparation_report
            from loom.queue.preparation import PreparationChildInput

            child = client.admission(_result(operation)["preparation_admission_id"]).admission
            child_intent = load_managed_local_intent(service.daemon, child.run_uri)
            binding = PreparationChildInput.from_dict(child_intent.pipeline.get_stage("prepare").stage_config)
            report_ref = ArtifactRef.from_dict(dict(_result(operation)["report_ref"]))
            report = load_report(LocalRunStore(service.daemon.run_store_root).local_artifact_root(child.run_uri), report_ref)
            assert isinstance(report, dict)
            assert report["schema_version"] == 10
            decode_preparation_report(report, expected=binding)
            stale = deepcopy(report)
            stale["local_scope"]["agent_id"] = "other-agent"
            with pytest.raises(QueueConflictError, match="local policy"):
                decode_preparation_report(stale, expected=binding)
            unsupported = {**report, "schema_version": 4}
            with pytest.raises(QueueServiceError, match="fields"):
                decode_preparation_report(unsupported, expected=binding)
            intent = load_managed_local_intent(service.daemon, receipt["run_uri"])
            stage = intent.pipeline.get_stage("produce")
            launch = service.daemon.resident_worker_launch_profile
            assert launch is not None
            assert stage.fingerprint_fields[LOCAL_PREPARATION_SCOPE] == {
                "agent_id": "coordinator", "binding_fingerprint": launch.fingerprint,
            }
            assert intent.placements["produce"].target == "coordinator"
            assert not counter.exists()
            # Restart reads persisted intent against the new protected launch.
            changed = replace(service.daemon, resident_worker_launch_profile=replace(
                launch, environment={**launch.environment, "LOCAL_BINDING": "changed"},
            ))
            with pytest.raises(QueueConflictError, match="binding identity"):
                load_managed_local_intent(changed, receipt["run_uri"])
            client.submit(LocalDaemonAdmissionRequest("execute-local", receipt["run_uri"]))
            assert client.wait("execute-local", timeout_seconds=25).state.value == "SUCCEEDED"
            assert counter.read_text() == "1"
            store = LocalRunStore(service.daemon.run_store_root)
            worker_result = StageWorkerResult.from_dict(
                store.read_stage_worker_result(receipt["run_uri"], "produce", attempt=1)
            )
            assert LocalArtifactStore(store.local_artifact_root(receipt["run_uri"])).load(
                worker_result.outputs["data"]
            ) == {"value": 41}
    finally:
        server.stop()
        daemon.stop()


@pytest.mark.parametrize("local", (False, True), ids=("portable", "local"))
@pytest.mark.parametrize("indirect", (False, True), ids=("literal", "interpolated"))
@pytest.mark.parametrize("pipeline_reference", (False, True))
def test_preparation_preserves_redacted_output_declarations(
    tmp_path: Path, local: bool, indirect: bool, pipeline_reference: bool,
) -> None:
    from loom.queue.preparation import LOCAL_PREPARATION_SCOPE

    service = _service(tmp_path, local=local)
    path = tmp_path / "projects" / "pipeline.yaml"
    authored = json.loads(path.read_text())
    stage = authored["pipeline"]["stages"][0]
    stage["factory"]["_target_"] = "tests.support.pipeline_execution_stages.TokenizeStage"
    stage["config"] = {"text": "one two"}
    stage["outputs"]["tokens"] = stage["outputs"].pop("data")
    if indirect:
        authored["desired_placement"] = {}
        authored["desired_fingerprint"] = {"api_token": "qualification-only-secret"}
        stage["placement"] = "${desired_placement}"
        stage["fingerprint"] = "${desired_fingerprint}"
    if pipeline_reference:
        authored["matrix"] = {"pipeline": authored["pipeline"]}
        authored["pipeline"] = "${matrix.pipeline}"
    path.write_text(json.dumps(authored))
    LocalDaemon.initialize_deployment(service.daemon)
    daemon = LocalDaemon(service.daemon, preparation=CoordinatorPreparation(service))
    server = LocalDaemonSocketServer(daemon, service.daemon.endpoint)
    daemon.start()
    server.start()
    try:
        with CoordinatorClient.from_unix_socket(service.daemon.endpoint) as client:
            client.prepare_run(_request())
            operation = client.wait_operation("prepare-1", timeout_seconds=25).operation
            assert operation.state == "applied", operation.to_dict()
            result = _result(operation)
            child = client.admission(result["preparation_admission_id"]).admission
            store = LocalRunStore(service.daemon.run_store_root)
            report = load_report(store.local_artifact_root(child.run_uri), ArtifactRef.from_dict(dict(result["report_ref"])))
            assert isinstance(report, dict)
            resolved = report["composition"]["resolved"]["pipeline"]["stages"][0]
            diagnostic = report["composition"]["redacted"]
            if pipeline_reference:
                assert diagnostic["pipeline"] == "${matrix.pipeline}"
                redacted = diagnostic["matrix"]["pipeline"]["stages"][0]
            else:
                redacted = diagnostic["pipeline"]["stages"][0]
            assert resolved["outputs"]["tokens"] == {
                "artifact_type": "json", "codec_key": "json.v1",
            }
            assert redacted["outputs"]["tokens"] == "***REDACTED***"
            if indirect:
                assert redacted["placement"] == "${desired_placement}"
                assert redacted["fingerprint"] == "${desired_fingerprint}"
                assert "qualification-only-secret" not in json.dumps(report["composition"]["redacted"])
                if local:
                    assert resolved["placement"]["target"] == "coordinator"
                    assert resolved["fingerprint"][LOCAL_PREPARATION_SCOPE]["agent_id"] == "coordinator"
            elif local and not pipeline_reference:
                assert redacted["placement"] == resolved["placement"]
                assert redacted["fingerprint"][LOCAL_PREPARATION_SCOPE] == resolved[
                    "fingerprint"
                ][LOCAL_PREPARATION_SCOPE]
            run_uri = result["prepared_run"]["run_uri"]
            client.submit(LocalDaemonAdmissionRequest("execute-tokens", run_uri))
            assert client.wait("execute-tokens", timeout_seconds=25).state.value == "SUCCEEDED"
            worker = StageWorkerResult.from_dict(
                store.read_stage_worker_result(run_uri, "produce", attempt=1)
            )
            assert LocalArtifactStore(store.local_artifact_root(run_uri)).load(
                worker.outputs["tokens"]
            ) == ["one", "two"]
    finally:
        server.stop()
        daemon.stop()


@pytest.mark.parametrize("mode,value,fault", [
    ("shared", "73", None), ("staged", "73", None),
    ("shared", "false", None), ("shared", "73", "mutation"),
    ("shared", "73", "target"), ("shared", "73", "root"),
    ("shared", "73", "installation"), ("shared", "73", "capability"),
    ("shared", "73", "no_key"),
])
def test_installed_project_checks_final_invocation_and_binds_execution(
    tmp_path: Path, mode: str, value: str, fault: str | None,
) -> None:
    from copy import deepcopy
    from loom.preparation import decode_preparation_report
    from loom.queue.preparation import PreparationChildInput
    from loom.queue.local_daemon_execution import load_managed_local_intent

    _service(tmp_path, mode=mode, local=True)
    installation = tmp_path / "installed-project"
    installation.mkdir()
    (installation / "installed_inspector.py").write_text('''
from copy import deepcopy
from loom.pipeline.context import StageContext

def inspect(request):
    assert request['schema_version'] == 3 and request['operation'] == 'prepare'
    composition = deepcopy(request['composition'])
    config = composition['resolved']['pipeline']['stages'][0]['config']
    value = config['value']
    if type(value) is not int or value <= 0:
        raise ValueError('private-path-do-not-expose')
    assert request['effective_run_options']['tags']['final'] == 'explicit'
    assert request['invocation']['overrides'][-1].endswith(str(value))
    evidence = {'checked_value': value, 'installed': __file__}
    fault = config.get('fault')
    if fault == 'mutation':
        config['value'] += 1
    elif fault == 'target':
        config['recovery'] = {'run_uri': request['project_preparation']['target_run_uri'] + '-other'}
    elif fault == 'root':
        config['recovery'] = {'run_uri': 'file:///another-root/target-1'}
    elif fault == 'installation':
        config['recovery'] = {'environment_fingerprint': 'another-installation'}
    return {'schema_version': 99 if fault == 'capability' else 3,
            'composition': composition,
            'evidence': {'namespace': 'example', 'payload': evidence},
            'stage_contracts': {'produce': {'semantic_key': None, 'payload': evidence}},
            'reconciliation_key': None if fault == 'no_key' else {'namespace': 'example', 'version': 1, 'digest': 'a' * 64}}

class Consumer:
    def run(self, context: StageContext, inputs):
        evidence = context.metadata['loom.project_contract']['payload']
        assert evidence['checked_value'] == context.stage_config['value']
        binding = context.metadata['loom.execution_binding']
        assert binding['origin_node_id'] == context.stage_name
        assert binding['run_state_root'] is not None
        assert context.run_uri.startswith('loom-agent:')
        assert 'recovery' not in context.stage_config
        payload = {'value': evidence['checked_value'], 'binding': dict(binding)}
        return {'data': context.save_artifact('data', payload, artifact_type='json', codec_key='json.v1')}
''')
    agent_path = tmp_path / "agent.json"
    agent = json.loads(agent_path.read_text())
    agent["resident_profiles"][0]["environment"]["PYTHONPATH"] = str(installation)
    agent_path.write_text(json.dumps(agent))
    coordinator_path = tmp_path / "coordinator.json"
    coordinator = json.loads(coordinator_path.read_text())
    coordinator["preparation"]["profiles"]["existing-project"]["project_processor"] = {
        "schema_version": 3, "callable": "installed_inspector:inspect",
        "evidence_namespace": "example", "target_prefix": "example-",
    }
    coordinator_path.write_text(json.dumps(coordinator))
    service = load_coordinator_service_config(coordinator_path)
    config_path = tmp_path / "projects" / "pipeline.yaml"
    config = json.loads(config_path.read_text())
    config["pipeline"]["stages"][0]["factory"]["_target_"] = "installed_inspector.Consumer"
    config["pipeline"]["stages"][0]["config"]["fault"] = fault
    config["domain"] = {"budget": 41}
    config["pipeline"]["stages"][0]["config"]["value"] = "${domain.budget}"
    config_path.write_text(json.dumps(config))
    request = replace(_request(mode),
                      overrides=("domain.budget=" + value,),
                      run_options={"tags": {"final": "explicit"}})
    LocalDaemon.initialize_deployment(service.daemon)
    daemon = LocalDaemon(service.daemon, preparation=CoordinatorPreparation(service))
    server = LocalDaemonSocketServer(daemon, service.daemon.endpoint)
    daemon.start()
    server.start()
    try:
        daemon.prepare_run(request, principal_id="caller")
        operation = daemon.wait_operation(request.operation_id, timeout=25).operation
        assert "installed_inspector" not in sys.modules
        result = _result(operation)
        assert result["report_ref"] is not None, operation.to_dict()
        child = daemon.admission(result["preparation_admission_id"]).admission
        store = LocalRunStore(service.daemon.run_store_root)
        report = load_report(store.local_artifact_root(child.run_uri), ArtifactRef.from_dict(dict(result["report_ref"])))
        assert isinstance(report, dict), operation.to_dict()
        assert report["schema_version"] == 10
        if value == "false" or fault not in (None, "no_key"):
            assert operation.state == "failed", operation.to_dict()
            assert report["project_result"] is None
            assert report["preflight"]["status"] == "FAIL"
            assert "private-path-do-not-expose" not in json.dumps(report)
            if value == "false":
                assert service.daemon.agent_root is not None
                logs = list((service.daemon.agent_root / "assignments").glob("*/logs/stderr.log"))
                diagnostic = "\n".join(path.read_text() for path in logs)
                assert "Traceback (most recent call last)" in diagnostic
                assert "installed_inspector.py" in diagnostic
                assert "ValueError: private-path-do-not-expose" in diagnostic
            assert request.run_name is not None
            assert not (service.daemon.run_store_root / request.run_name).exists()
            return
        assert operation.state == "applied", (operation.to_dict(), daemon._service_error)
        binding = PreparationChildInput.from_dict(load_managed_local_intent(service.daemon, child.run_uri).pipeline.get_stage("prepare").stage_config)
        composed, requirements, _ = decode_preparation_report(report, expected=binding)
        if fault == "no_key":
            assert report["project_result"]["reconciliation_key"] is None
        else:
            assert report["project_result"]["reconciliation_key"]["digest"] == "a" * 64
        assert report["requested_composition"]["resolved"]["pipeline"]["stages"][0]["config"]["value"] == 73
        for changed in ("schema_version", "project_preparation", "composition", "invocation",
                        "target", "environment", "options", "project_check", "result_version"):
            stale = deepcopy(report)
            if changed == "schema_version":
                stale[changed] = 99
            elif changed == "project_preparation":
                stale[changed]["processor"]["callable"] = "other:inspect"
            elif changed == "composition":
                stale[changed]["resolved"]["pipeline"]["stages"][0]["config"]["value"] = 1
            elif changed == "invocation":
                stale[changed]["overrides"] = []
            elif changed == "target":
                stale["project_preparation"]["target_run_uri"] += "-other"
            elif changed == "environment":
                stale["profile_descriptor"]["environment_fingerprint"] = "another-installation"
            elif changed == "options":
                stale["effective_run_options"]["tags"]["final"] = "changed"
            elif changed == "project_check":
                stale["preflight"]["checks"] = [c for c in stale["preflight"]["checks"] if c["check_id"] != "config.project_preparation"]
            else:
                stale["project_result"]["schema_version"] = 99
            with pytest.raises((QueueConflictError, QueueServiceError)):
                decode_preparation_report(stale, expected=binding)
        with pytest.raises(QueueConflictError, match="target binding"):
            prepare_managed_run(service, composed, "another-target", execution_requirements=requirements)
        uri = result["prepared_run"]["run_uri"]
        intent = load_managed_local_intent(service.daemon, uri)
        assert "recovery" not in intent.pipeline.get_stage("produce").stage_config
        from loom.serialization.configuration import read_configuration_json

        resolved = read_configuration_json(store.read_config_snapshot(uri, "resolved") or "{}")
        assert "scientific_evidence" not in resolved
        assert report["composition"] == report["requested_composition"]
        assert report["project_contracts"]["produce"]["payload"]["checked_value"] == 73
        with CoordinatorClient.from_unix_socket(service.daemon.endpoint) as client:
            client.submit(LocalDaemonAdmissionRequest("execute-checked", uri))
            assert client.wait("execute-checked", timeout_seconds=25).state.value == "SUCCEEDED"
        worker = StageWorkerResult.from_dict(store.read_stage_worker_result(uri, "produce", attempt=1))
        delivered = LocalArtifactStore(store.local_artifact_root(uri)).load(worker.outputs["data"])
        assert isinstance(delivered, dict)
        assert delivered["value"] == 73
        assert delivered["binding"]["origin_run_id"] == request.run_name
        assert delivered["binding"]["origin_node_id"] == "produce"
        assert Path(delivered["binding"]["run_state_root"]).as_uri() == uri
        assert delivered["binding"]["environment_fingerprint"] == report["profile_descriptor"]["environment_fingerprint"]
    finally:
        server.stop()
        daemon.stop()


def _held_report_renderer(entered, release, render, args):
    entered.touch()
    deadline = monotonic() + 35
    while not release.exists():
        if monotonic() >= deadline:
            raise TimeoutError("renderer barrier timed out")
        sleep(0.02)
    return render(*args)


def test_external_target_lock_and_renderer_leave_capacity_for_image_admission_and_cancel(tmp_path, monkeypatch):
    from collections import Counter
    from concurrent.futures import ProcessPoolExecutor
    import fcntl
    from weave import compose_config
    from loom.queue.local_daemon import LocalDaemonPrincipal, LocalDaemonRole
    from loom.queue.errors import _PreparationTargetBusy
    from loom.pipeline.cleanup.preparation_pins import preparation_path_is_retained
    from tests.unit.loom.queue.test_submitted_execution import _policy, _capability, _execution

    service = _service(tmp_path)
    policy = service.daemon.preparation_policy
    assert policy is not None
    submitted = _policy(tmp_path).profiles["shared-container"]
    service = replace(service, daemon=replace(service.daemon,
        preparation_policy=replace(policy, profiles={**policy.profiles, "shared-container": submitted}),
        container_capabilities=(_capability(tmp_path),)))
    image = tmp_path / "workloads/images/aaa/image.sif"
    image.parent.mkdir(parents=True)
    image.write_bytes(b"x" * 1024)
    image.chmod(0o444)
    ordinary = prepare_managed_run(service, compose_config(tmp_path / "projects/pipeline.yaml"), "ordinary",
                                  execution_requirements={"produce": ExecutionRequirement("project", "environment", "executor")})
    lock_seen = Event()
    reads, applied = Counter(), Counter()

    class Preparation(CoordinatorPreparation):
        def read_report(self, config, admission, request, binding):
            reads[request.operation_id] += 1
            return super().read_report(config, admission, request, binding)

        def publish_target(self, config, request, report):
            try:
                result = super().publish_target(config, request, report)
            except _PreparationTargetBusy:
                if request.operation_id == "locked":
                    lock_seen.set()
                raise
            applied[request.operation_id] += 1
            return result

    entered, release = tmp_path / "rendering", tmp_path / "release-renderer"
    submit = ProcessPoolExecutor.submit

    def controlled_submit(pool, function, *args, **kwargs):
        if function.__name__ == "_decode_publication" and args[4] == "rendering":
            return submit(pool, _held_report_renderer, entered, release, function, args)
        return submit(pool, function, *args, **kwargs)

    monkeypatch.setattr(ProcessPoolExecutor, "submit", controlled_submit)
    LocalDaemon.initialize_deployment(service.daemon)
    daemon = LocalDaemon(service.daemon, preparation=Preparation(service))
    daemon.start()
    client = daemon.client_view(LocalDaemonPrincipal("client", LocalDaemonRole.CLIENT))
    lock_path = service.daemon.run_store_root / ".loom/preparation-locks/locked.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    locked = replace(_request(), operation_id="locked", run_name="locked")
    try:
        with lock_path.open("a+b") as other_publisher:
            fcntl.flock(other_publisher.fileno(), fcntl.LOCK_EX)
            client.prepare_run(locked)
            assert lock_seen.wait(30), daemon.operation("locked")
            client.prepare_run(replace(_request(), operation_id="render", run_name="rendering"))
            deadline = monotonic() + 30
            while not entered.exists() and monotonic() < deadline:
                sleep(0.02)
            assert entered.exists(), daemon.operation("render")
            client.prepare_run(replace(_request(), operation_id="pin", run_name="pin",
                                       preparation_profile="shared-container", execution=_execution()))
            deadline = monotonic() + 10
            while not preparation_path_is_retained(image) and monotonic() < deadline:
                sleep(0.02)
            assert preparation_path_is_retained(image), daemon.operation("pin")
            admitted = client.submit(LocalDaemonAdmissionRequest("ordinary", ordinary.run_uri))
            assert client.cancel("ordinary").cancellation_operation_id is not None
            assert client.wait("ordinary", timeout_seconds=10).state.value == "CANCELLED", admitted
            client.cancel_preparation("pin")
            assert daemon.wait_operation("pin", timeout=10).operation.state == "cancelled"
            assert not (service.daemon.run_store_root / "locked").exists()
            assert not release.exists()
        release.touch()
        done = daemon.wait_operation("locked", timeout=30).operation
        assert done.state == "applied", done
        assert client.prepare_run(locked) == done
        assert reads["locked"] == applied["locked"] == 1
        assert daemon.wait_operation("render", timeout=30).operation.state == "applied"
    finally:
        release.touch()
        daemon.stop()


def test_direct_admission_creator_survives_replay_from_another_transport(tmp_path):
    import os
    from weave import compose_config
    from tests.integration.mcp.test_stdio import _coordinator

    with _coordinator(tmp_path, https=True) as (service, daemon, _):
        local = LocalDaemonSocketServer(daemon, service.daemon.endpoint)
        local.start()
        try:
            with (CoordinatorClient.from_connection_file(tmp_path / "client.json") as https,
                  CoordinatorClient.from_unix_socket(service.daemon.endpoint) as unix):
                profile = service.daemon.resident_worker_launch_profile
                assert profile is not None
                descriptor = profile.descriptor
                execution = ExecutionRequirement(
                    cast(str, descriptor["project_fingerprint"]),
                    cast(str, descriptor["environment_fingerprint"]),
                    cast(str, descriptor["executor_fingerprint"]),
                )
                pipeline = compose_config(tmp_path / "projects" / "pipeline.yaml")
                creators = ((https, unix, "remote", "client"), (unix, https, "local", f"uid:{os.getuid()}"))
                for creator, observer, name, principal in creators:
                    prepared = prepare_managed_run(service, pipeline, name, execution_requirements={"produce": execution})
                    request = LocalDaemonAdmissionRequest(name, prepared.run_uri)
                    first = creator.submit(request)
                    replayed = observer.submit(request)
                    assert replayed.admission_id == first.admission_id
                    assert "admitted_by" not in replayed.to_dict()
                    page = observer.list_queue(principal=principal, include_terminal=True)
                    rows = cast(list[dict[str, Any]], page["admissions"])
                    assert [(row["queue_item_id"], row["admitted_by"]) for row in rows] == [(name, principal)]
        finally:
            local.stop()
