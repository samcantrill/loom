"""Fixed one-shot SLURM bootstrap using protected out-of-band configuration."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
import base64
import hashlib
import json
from math import isfinite
import os
from pathlib import Path
import stat
import sys
import time
from types import MappingProxyType
from typing import Literal, Mapping, cast
from uuid import uuid4

from loom.pipeline.context import ProcessContainmentOwner
from loom.pipeline.errors import RuntimeResourceError
from loom.pipeline.execution.stage_worker import execute_resident_stage_worker_request
from loom.pipeline.stores.atomic import _ensure_durable_parent, atomic_write_bytes
from loom.scheduling import SchedulingComponentDescriptor
from loom.serialization import PlainData, thaw_plain_data

from ._agent_transport_policy import AgentTransportPolicy, parse_transport_policy
from ._remote_stage_execution import _decode_chunk
from .agent_session_transport import (
    AgentTlsClientConfig,
    LocalDaemonAgentHttpClient,
    _IndeterminateAgentProtocolError,
)
from ._slurm_result_transport import SharedSlurmResult
from .errors import QueueConflictError, QueueServiceError
from .slurm_ready_stage import SlurmBootstrapWorkspace, SlurmStageDelivery


SLURM_BOOTSTRAP_CONFIG_ENV = "LOOM_SLURM_BOOTSTRAP_CONFIG"
_ROLE = "slurm_bootstrap"


@dataclass(frozen=True, slots=True)
class SlurmBootstrapClientConfig:
    """Protected compute-side composition; this value never enters the script."""

    url: str
    server_ca_path: Path
    certificate_path: Path
    private_key_path: Path
    workspace_root: Path
    project_root: Path
    profile_id: str
    profile_configuration_fingerprint: str
    credential_policy_revision: str
    project_fingerprint: str
    environment_fingerprint: str
    executor_fingerprint: str
    executor_name: str
    capability_file_path: Path | None = None
    bootstrap_deadline_seconds: float = 300.0
    reconnect_seconds: float = 1.0
    transport_policy: AgentTransportPolicy | None = None
    durable_files: Literal["best_effort", "strict"] = "best_effort"
    credential_delivery: Mapping[str, str] | None = None
    use_allocation_tmpdir: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "transport_policy", parse_transport_policy(self.transport_policy))
        if not isinstance(self.use_allocation_tmpdir, bool):
            raise QueueServiceError("SLURM use_allocation_tmpdir must be boolean")
        if not isinstance(self.durable_files, str) or self.durable_files not in {"best_effort", "strict"}:
            raise QueueServiceError("SLURM bootstrap durable_files is invalid")
        if any(
            isinstance(value, bool) or not isinstance(value, (int, float))
            for value in (self.reconnect_seconds, self.bootstrap_deadline_seconds)
        ) or not (
            0 < self.reconnect_seconds <= self.bootstrap_deadline_seconds <= 86400
        ):
            raise QueueServiceError("SLURM bootstrap deadline policy is invalid")
        for name in (
            "profile_id",
            "profile_configuration_fingerprint",
            "credential_policy_revision",
            "project_fingerprint",
            "environment_fingerprint",
            "executor_fingerprint",
            "executor_name",
        ):
            value = getattr(self, name)
            if not isinstance(value, str) or not value:
                raise QueueServiceError(f"SLURM bootstrap {name} is invalid")
        if self.executor_name != "local":
            raise QueueServiceError("SLURM bootstrap executor is unsupported")
        if self.credential_delivery is None:
            if not isinstance(self.capability_file_path, Path) or not self.capability_file_path.is_absolute():
                raise QueueServiceError("SLURM bootstrap capability_file_path is invalid")
        else:
            delivery = self.credential_delivery
            if (
                self.capability_file_path is not None
                or not isinstance(delivery, Mapping)
                or set(delivery) != {"kind", "root", "descriptor"}
                or delivery["kind"] != "user_private_file_v1"
                or any(not isinstance(value, str) or not value for value in delivery.values())
            ):
                raise QueueServiceError("SLURM bootstrap credential delivery is invalid")
            from loom.pipeline.executors.slurm.trusted_user import SlurmUserPrivateFileProvider

            SlurmUserPrivateFileProvider(root=delivery["root"], descriptor=delivery["descriptor"])
            object.__setattr__(self, "credential_delivery", MappingProxyType(dict(delivery)))
            if self.durable_files != "strict":
                raise QueueServiceError("trusted-user bootstrap requires strict durable_files")
        workspace = Path(self.workspace_root).resolve()
        project = Path(self.project_root).resolve()
        object.__setattr__(self, "workspace_root", workspace)
        object.__setattr__(self, "project_root", project)

    def qualify(self) -> None:
        """Check compute-side paths at startup; declaration loading performs no writes."""
        if not self.project_root.is_dir():
            raise QueueServiceError("SLURM resident project root is unavailable")
        if self.durable_files == "strict":
            _ensure_durable_parent(self.workspace_root)
        else:
            self.workspace_root.mkdir(parents=True, exist_ok=True)
        self.workspace_root.chmod(0o700)
        if stat.S_IMODE(self.workspace_root.stat().st_mode) & 0o077:
            raise QueueServiceError("SLURM bootstrap workspace must be private")

    @property
    def tls(self) -> AgentTlsClientConfig:
        return AgentTlsClientConfig(
            transport_policy=self.transport_policy,
            url=self.url,
            server_ca_path=self.server_ca_path,
            certificate_path=self.certificate_path,
            private_key_path=self.private_key_path,
        )

    @classmethod
    def from_file(cls, path: str | Path) -> "SlurmBootstrapClientConfig":
        source = Path(path)
        if not source.is_file() or stat.S_IMODE(source.stat().st_mode) & 0o077:
            raise QueueServiceError("SLURM bootstrap config must be a private file")
        try:
            value = json.loads(source.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise QueueServiceError("SLURM bootstrap config is invalid") from exc
        expected = {
            "url",
            "server_ca_path",
            "certificate_path",
            "private_key_path",
            "workspace_root",
            "project_root",
            "profile_id",
            "profile_configuration_fingerprint",
            "credential_policy_revision",
            "project_fingerprint",
            "environment_fingerprint",
            "executor_fingerprint",
            "executor_name",
            "capability_file_path",
        }
        tagged = isinstance(value, Mapping) and "schema_version" in value
        if tagged:
            if type(value["schema_version"]) is not int or value["schema_version"] != 1:
                raise QueueServiceError("SLURM bootstrap schema is unsupported")
            expected = expected - {"capability_file_path"} | {"schema_version", "credential_delivery"}
        string_fields = expected - {"schema_version", "credential_delivery"}
        if (
            not isinstance(value, Mapping)
            or set(value) - {"bootstrap_deadline_seconds", "reconnect_seconds", "durable_files", "transport_policy", "use_allocation_tmpdir"}
            != expected
            or any(
                not isinstance(value[key], str) or not value[key] for key in string_fields
            )
        ):
            raise QueueServiceError("SLURM bootstrap config fields are invalid")
        return cls(
            url=cast(str, value["url"]),
            server_ca_path=Path(cast(str, value["server_ca_path"])),
            certificate_path=Path(cast(str, value["certificate_path"])),
            private_key_path=Path(cast(str, value["private_key_path"])),
            workspace_root=Path(cast(str, value["workspace_root"])),
            project_root=Path(cast(str, value["project_root"])),
            profile_id=cast(str, value["profile_id"]),
            profile_configuration_fingerprint=cast(
                str, value["profile_configuration_fingerprint"]
            ),
            credential_policy_revision=cast(str, value["credential_policy_revision"]),
            project_fingerprint=cast(str, value["project_fingerprint"]),
            environment_fingerprint=cast(str, value["environment_fingerprint"]),
            executor_fingerprint=cast(str, value["executor_fingerprint"]),
            executor_name=cast(str, value["executor_name"]),
            capability_file_path=None if tagged else Path(cast(str, value["capability_file_path"])),
            bootstrap_deadline_seconds=cast(
                float, value.get("bootstrap_deadline_seconds", 300.0)
            ),
            reconnect_seconds=cast(float, value.get("reconnect_seconds", 1.0)),
            transport_policy=parse_transport_policy(value.get("transport_policy")),
            durable_files=cast(Literal["best_effort", "strict"], value.get("durable_files", "strict" if tagged else "best_effort")),
            credential_delivery=cast(Mapping[str, str] | None, value.get("credential_delivery")),
            use_allocation_tmpdir=cast(bool, value.get("use_allocation_tmpdir", False)),
        )


def load_slurm_bootstrap_config() -> SlurmBootstrapClientConfig:
    value = os.environ.get(SLURM_BOOTSTRAP_CONFIG_ENV)
    if not value:
        raise QueueServiceError("protected SLURM bootstrap config is unavailable")
    return SlurmBootstrapClientConfig.from_file(value)


def _before_start_retry(
    operation: Callable[[], Mapping[str, PlainData]],
    *,
    deadline: float,
    delay: float,
    diagnostic: Path,
    last_completed: str = "initialization",
    awaiting: str = "coordinator",
    durable_files: Literal["best_effort", "strict"] = "best_effort",
) -> Mapping[str, PlainData]:
    while time.monotonic() < deadline:
        try:
            value = operation()
        except _IndeterminateAgentProtocolError:
            time.sleep(min(delay, max(0, deadline - time.monotonic())))
            continue
        if time.monotonic() < deadline:
            return value
    failure = {
        "failure": "slurm_bootstrap_deadline_expired", "offline_grant": False,
        "last_completed": last_completed, "awaiting": awaiting,
    }
    atomic_write_bytes(diagnostic, json.dumps(failure).encode(), durability=durable_files)
    raise QueueServiceError(f"SLURM bootstrap deadline expired; no offline grant (awaiting {awaiting})")


def run_slurm_bootstrap(
    *,
    operation_id: str,
    request_digest: str,
    config: SlurmBootstrapClientConfig | None = None,
    allocation_directory: str | None = None,
) -> None:
    """Execute one granted attempt and publish its durable result before exit."""

    selected = config or load_slurm_bootstrap_config()
    # The protected path is bootstrap-only capability material. Authored stage
    # code runs later in this process and must not inherit its location.
    os.environ.pop(SLURM_BOOTSTRAP_CONFIG_ENV, None)
    job_id = os.environ.get("SLURM_JOB_ID")
    if not job_id or not job_id.isdecimal():
        raise QueueServiceError("SLURM_JOB_ID is unavailable or invalid")
    selected.qualify()
    cluster = os.environ.get("SLURM_CLUSTER_NAME")
    incarnation = _operation_incarnation(
        selected.workspace_root, operation_id, durable_files=selected.durable_files,
    )
    client = LocalDaemonAgentHttpClient(selected.tls)
    deadline_path = selected.workspace_root / (
        "bootstrap-deadline-" + _sha256(operation_id) + ".json"
    )
    retained_deadline = deadline_path.exists()
    if not retained_deadline:
        atomic_write_bytes(
            deadline_path,
            json.dumps(
                {
                    "operation_id": operation_id,
                    "deadline": time.time() + selected.bootstrap_deadline_seconds,
                }
            ).encode(),
            durability=selected.durable_files,
        )
    deadline_value = json.loads(deadline_path.read_text())
    if deadline_value.get("operation_id") != operation_id:
        raise QueueConflictError("SLURM bootstrap deadline identity conflicts")
    if retained_deadline and selected.durable_files == "strict":
        atomic_write_bytes(deadline_path, deadline_path.read_bytes(), durability="strict")
    retained_until = float(deadline_value["deadline"])
    if not isfinite(retained_until):
        raise QueueServiceError("SLURM bootstrap deadline is invalid")
    # Wall time only bridges restarts. Elapsed time in this invocation cannot
    # be extended by an NTP step or by a slow/repeated transport attempt.
    deadline = time.monotonic() + min(
        selected.bootstrap_deadline_seconds, max(0, retained_until - time.time()),
    )
    diagnostic = selected.workspace_root / (
        "bootstrap-failure-" + _sha256(operation_id) + ".json"
    )

    last_completed = "initialization"
    waiting_for_submission = False

    def prestart(
        operation: str, value: Mapping[str, PlainData]
    ) -> Mapping[str, PlainData]:
        nonlocal last_completed, waiting_for_submission
        reply = _before_start_retry(
            lambda: client.call_application(_ROLE, operation, value),
            deadline=deadline,
            delay=selected.reconnect_seconds,
            diagnostic=diagnostic,
            durable_files=selected.durable_files,
            last_completed=last_completed,
            awaiting="submission_ack" if operation == "inputs_ready" and waiting_for_submission else operation,
        )
        waiting_for_submission = reply.get("state") == "awaiting_submission_ack"
        if not waiting_for_submission:
            last_completed = operation
        return reply

    try:
        handshake = _before_start_retry(
            lambda: client.handshake(role=_ROLE),
            deadline=deadline,
            delay=selected.reconnect_seconds,
            diagnostic=diagnostic,
            durable_files=selected.durable_files,
            awaiting="handshake",
        )
        last_completed = "handshake"
        capabilities = handshake.get("capabilities")
        descriptor = SchedulingComponentDescriptor.from_dict(
            thaw_plain_data(
                handshake.get("profile_descriptor"), path="SLURM profile descriptor"
            )
        )
        if (
            handshake.get("profile_id") != selected.profile_id
            or descriptor.configuration_fingerprint
            != selected.profile_configuration_fingerprint
            or handshake.get("credential_policy_revision")
            != selected.credential_policy_revision
            or not isinstance(capabilities, (list, tuple))
            or "slurm-ready-stage-bootstrap-v1" not in capabilities
        ):
            raise QueueConflictError("SLURM bootstrap profile handshake conflicts")
        if selected.credential_delivery is None:
            assert selected.capability_file_path is not None
            capability_path = selected.capability_file_path
            capability = _read_job_private_capability(capability_path)
        else:
            from loom.pipeline.executors.slurm.trusted_user import SlurmUserPrivateFileProvider

            provider = SlurmUserPrivateFileProvider(
                root=selected.credential_delivery["root"],
                descriptor=selected.credential_delivery["descriptor"],
            )
            capability_path = provider.path_for(operation_id)
            capability = provider.read_capability(operation_id=operation_id, request_digest=request_digest)
        registration_response = prestart(
            "register",
            {
                "operation_id": operation_id,
                "request_digest": request_digest,
                "job_id": job_id,
                "cluster": cluster,
                "incarnation": incarnation,
                "capability": _encode(capability),
            },
        )
        # Authenticated replies are recursively frozen. Normalize the complete
        # registration before its durable JSON and result-publication consumers.
        registration = cast(Mapping[str, PlainData], thaw_plain_data(
            registration_response, path="SLURM registration",
        ))
        assignment_id = _string(registration, "assignment_id")
        delivery = SlurmStageDelivery.from_dict(
            thaw_plain_data(registration.get("delivery"), path="SLURM delivery")
        )
        if (
            delivery.assignment_id != assignment_id
            or delivery.profile_id != selected.profile_id
            or delivery.project_fingerprint != selected.project_fingerprint
            or delivery.environment_fingerprint != selected.environment_fingerprint
            or delivery.executor_fingerprint != selected.executor_fingerprint
            or delivery.executor_name != selected.executor_name
        ):
            raise QueueConflictError("SLURM resident profile identity conflicts")
        from ._attempt_timing import assignment_milestone, stage_invocation
        assignment_milestone("assignment_received", delivery)
        storage = cast(Mapping[str, object], registration.get("result_storage"))
        transport = SharedSlurmResult(storage, assignment_id, compute=True)
        workspace = SlurmBootstrapWorkspace(
            selected.workspace_root, assignment_id, durable_files=selected.durable_files,
        )
        workspace.persist_registration(registration)
        _unlink_job_private_capability(capability_path, durable_files=selected.durable_files)
        workspace.persist_delivery(delivery)
        from .shared_execution import STAGING_CONTINUATION_CAPABILITY, assignment_requires_staging_continuation

        if assignment_requires_staging_continuation(delivery.fingerprint) and STAGING_CONTINUATION_CAPABILITY not in capabilities:
            raise QueueServiceError(f"coordinator lacks {STAGING_CONTINUATION_CAPABILITY}")
        container_policy = None
        shared_roots = None
        if delivery.submitted_execution is not None:
            from ._submitted_container_policy import SubmittedContainerPolicy
            from .submitted_execution import assignment_binding

            container_policy = SubmittedContainerPolicy.from_dict(registration.get("submitted_container_policy"))
            if selected.use_allocation_tmpdir:
                container_policy = container_policy.with_allocation_tmpdir(os.environ.get("TMPDIR"))
            binding = assignment_binding(delivery.fingerprint)
            assert binding is not None
            launch_profile = container_policy.launch_profile(
                binding[0], workspace=workspace.root, selected_capability=binding[1],
            )
            shared_roots = launch_profile.shared_roots
        for item in delivery.inputs:
            from loom.pipeline.stores.shared_artifacts import binding as shared_binding
            if shared_binding(item.metadata) is not None:
                continue
            offset = 0
            while True:
                response = prestart(
                    "input",
                    {
                        "assignment_id": assignment_id,
                        "incarnation": incarnation,
                        "transfer_id": item.transfer_id,
                        "offset": offset,
                    },
                )
                data = _decode_chunk(response.get("data"))
                final = response.get("final")
                if not isinstance(final, bool):
                    raise QueueServiceError("SLURM input response is invalid")
                offset = workspace.stage_input_chunk(
                    item.transfer_id, offset, data, final=final
                )
                if final:
                    break
        def stage_inputs() -> Mapping[str, PlainData]:
            if shared_roots is None:
                workspace.accept_inputs()
            else:
                workspace.accept_inputs(shared_roots=shared_roots)
            return {}

        _before_start_retry(
            stage_inputs, deadline=deadline, delay=selected.reconnect_seconds, diagnostic=diagnostic,
            durable_files=selected.durable_files, last_completed=last_completed, awaiting="input_staging",
        )
        last_completed = "inputs_staged"
        while True:
            readiness = prestart(
                "inputs_ready",
                {"assignment_id": assignment_id, "incarnation": incarnation},
            )
            if readiness.get("state") == "input_ready":
                break
            if readiness.get("state") != "awaiting_submission_ack":
                raise QueueServiceError("SLURM input-readiness response is invalid")
            # A fast job can register before sbatch returns to its owning agent.
            time.sleep(min(selected.reconnect_seconds, max(0, deadline - time.monotonic())))
        grant = prestart(
            "grant",
            {"assignment_id": assignment_id, "incarnation": incarnation},
        )
        fence = _string(grant, "fence")
        from ._slurm_start import SLURM_REPLAYABLE_START_CAPABILITY, intended_execution_id

        # This nonce belongs to this live invocation, not the durable workspace
        # incarnation. HTTP retries reuse it; a new process must get a new nonce.
        start_request = (
            {"request_id": "start-" + uuid4().hex}
            if SLURM_REPLAYABLE_START_CAPABILITY in capabilities else {}
        )
        permit = prestart(
            "start",
            {
                "assignment_id": assignment_id,
                "incarnation": incarnation,
                "fence": fence,
                **start_request,
            },
        )
        permitted = permit.get("permitted")
        if not isinstance(permitted, bool):
            raise QueueServiceError("SLURM start-permit response is invalid")
        if permitted:
            process_execution_id = intended_execution_id(assignment_id, incarnation)
            try:
                client.call_application(
                    _ROLE,
                    "started",
                    {
                        "assignment_id": assignment_id,
                        "incarnation": incarnation,
                        "fence": fence,
                        "process_execution_id": process_execution_id,
                    },
                )
            except _IndeterminateAgentProtocolError:
                # The current start permit was consumed before observer loss.
                # Result relay remains separately replayable from this workspace.
                pass
            try:
                if container_policy is not None:
                    from ._slurm_submitted_worker import run_submitted_stage

                    result_identity = cast(Mapping[str, PlainData], registration["result_identity"])
                    assignment = cast(Mapping[str, PlainData], result_identity["assignment"])
                    result = run_submitted_stage(
                        workspace, container_policy, agent_id=cast(str, assignment["agent_id"]), fence=fence,
                        allocation_target=cast(str | None, registration.get("allocation_storage_target")),
                        allocation_directory=allocation_directory,
                    )
                else:
                    os.chdir(selected.project_root)
                    if str(selected.project_root) not in sys.path:
                        sys.path.insert(0, str(selected.project_root))
                    from ._phase_timing import PhaseTimings
                    timings = PhaseTimings()
                    result = execute_resident_stage_worker_request(
                        worker_request=workspace.worker_request(),
                        stage_invocation=stage_invocation(delivery, timings),
                        workspace_root=workspace.root,
                        process_containment_owner=ProcessContainmentOwner.OUTER_BOUNDARY,
                    )
                    result = replace(result, executor_metadata={**result.executor_metadata, "native_timings": timings.payload()})
                report = workspace.retain_result(result)
            except (QueueServiceError, QueueConflictError, RuntimeResourceError, ValueError, OSError) as exc:
                transport.failure(str(exc))
                raise
        else:
            report = workspace.retained_report()
            if report is None:
                raise QueueConflictError(
                    "SLURM authored-root permit is consumed without a retained result"
                )
        identity = dict(cast(Mapping[str, PlainData], registration["result_identity"]))
        identity["fence"] = fence
        transport.publish(identity, report, workspace.output_chunk)
        # Publication is sufficient for compute exit. The original submit agent
        # authenticates delivery after reconnect; no callback can delete bytes.
    finally:
        client.close()


def _operation_incarnation(
    root: Path, operation_id: str, *,
    durable_files: Literal["best_effort", "strict"] = "best_effort",
) -> str:
    if not operation_id or any(ord(char) < 32 for char in operation_id):
        raise QueueServiceError("SLURM operation identity is invalid")
    path = root / "operations" / _sha256(operation_id) / "incarnation"
    if path.is_file():
        value = path.read_text(encoding="utf-8").strip()
        if value:
            if durable_files == "strict":
                # A prior publication may have lost its directory-sync response.
                atomic_write_bytes(path, (value + "\n").encode(), durability="strict")
            return value
        raise QueueServiceError("SLURM bootstrap incarnation is corrupt")
    value = "bootstrap-" + uuid4().hex
    atomic_write_bytes(path, (value + "\n").encode(), durability=durable_files)
    path.chmod(0o600)
    return value


def _read_job_private_capability(path: Path) -> bytes:
    try:
        descriptor = os.lstat(path)
        if not stat.S_ISREG(descriptor.st_mode) or stat.S_ISLNK(descriptor.st_mode):
            raise QueueServiceError("SLURM capability file is not a regular file")
        if descriptor.st_size < 16 or descriptor.st_size > 4096:
            raise QueueServiceError("SLURM capability file size is invalid")
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        try:
            opened = os.fstat(fd)
            if not stat.S_ISREG(opened.st_mode) or opened.st_ino != descriptor.st_ino:
                raise QueueServiceError("SLURM capability file changed during read")
            value = os.read(fd, 4097)
        finally:
            os.close(fd)
    except OSError as exc:
        raise QueueServiceError("SLURM job-private capability is unavailable") from exc
    if len(value) != descriptor.st_size:
        raise QueueServiceError("SLURM capability file is invalid")
    return value


def _unlink_job_private_capability(
    path: Path, *, durable_files: Literal["best_effort", "strict"] = "best_effort",
) -> None:
    try:
        path.unlink()
        if durable_files == "strict":
            from ._remote_stage_execution import _fsync_directory

            _fsync_directory(path.parent)
    except OSError as exc:
        raise QueueServiceError("SLURM job-private capability unlink failed") from exc


def _string(value: Mapping[str, PlainData], key: str) -> str:
    item = value.get(key)
    if not isinstance(item, str) or not item:
        raise QueueServiceError(f"SLURM bootstrap {key} is invalid")
    return item


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _encode(value: bytes) -> str:
    return base64.b64encode(value).decode("ascii")


__all__ = [
    "SLURM_BOOTSTRAP_CONFIG_ENV",
    "SlurmBootstrapClientConfig",
    "load_slurm_bootstrap_config",
    "run_slurm_bootstrap",
]
