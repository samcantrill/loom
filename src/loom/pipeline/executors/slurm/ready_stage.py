"""Explicit ready-stage SLURM mapping and at-most-one submission ownership."""

from __future__ import annotations

from loom._sqlite_policy import SQLitePolicy, connect_existing, initialize_database

from collections.abc import Callable, Generator, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import StrEnum
from functools import partial
import hashlib
import json
import math
import os
import re
from pathlib import Path
import sqlite3
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, cast

from loom.pipeline.executors.apptainer import ApptainerExecOptions
from loom.pipeline.executors.containers import (
    ContainerMount,
    ContainerMountMode,
    ContainerOptions,
    ContainerEnvironment,
    parse_container_options,
)
from loom.pipeline.resources import ResourceRequest
from loom.pipeline.runtime.placement import ExecutionRouteKind, ResolvedStagePlacement
from loom.scheduling import SchedulingComponentDescriptor
from loom.serialization import (
    PlainData,
    freeze_plain_data,
    stable_json_dumps,
    thaw_plain_data,
)
from loom.timestamps import utc_timestamp

from .commands import (
    SlurmCommandResult,
    SlurmCommandRunner,
    parse_sbatch_parsable_output,
    ready_stage_client_environment,
    ready_stage_command_policy,
)
from .errors import SlurmCommandOutputLimitError, SlurmPlanningError, SlurmResourceMappingError
from .history import (
    SlurmAccountingIdentity, SlurmHistoryPolicy, history_cluster,
    operation_job_name, parse_accounting_rows, parse_history_policy,
)
from .container import wrap_slurm_command_with_apptainer
from .options import SlurmCommandArgv
from .rendering import render_gpu_allocation_environment, render_sbatch_directive
from .resources import SlurmSbatchDirective, map_slurm_resources

if TYPE_CHECKING:
    from .trusted_user import SlurmUserPrivateFileProvider


READY_STAGE_REQUEST_SCHEMA_VERSION = 4
_RETAINED_NATIVE_READY_STAGE_REQUEST_SCHEMA_VERSION = 3
READY_STAGE_SUBMISSION_SCHEMA_VERSION = 3
_HISTORY_SUBMISSION_SCHEMA_VERSION = 4
_HELPER_ENVELOPE_VERSION = 2
_PROFILE_IMPLEMENTATION_FINGERPRINT = "loom.slurm.ready-stage-profile.v1"
_OPERATION_MARKER_PREFIX = "loom-op-v1:"
_SUBMISSION_TABLE = "ready_stage_submissions"
_SLURM_BOOTSTRAP_CONFIG_ENV = "LOOM_SLURM_BOOTSTRAP_CONFIG"


def _run_command_steps[T](
    steps: Generator[Callable[[], SlurmCommandResult] | _SubmissionAuthorization, Any, T],
) -> T:
    """Synchronous adapter; async owners advance the same journal transitions."""
    try:
        effect = next(steps)
        while True:
            if isinstance(effect, _SubmissionAuthorization):
                raise SlurmPlanningError("deferred submission requires an acknowledgement owner")
            try:
                result = effect()
            except BaseException as error:
                effect = steps.throw(error)
            else:
                effect = steps.send(result)
    except StopIteration as done:
        return done.value


@dataclass(frozen=True, slots=True)
class SlurmContainmentReceipt:
    """A bounded site-owned proof for one retained ready-stage operation."""

    state: str
    evidence_id: str | None = None
    evidence_revision: str | None = None
    echo: Mapping[str, PlainData] | None = None
    diagnostic_code: str | None = None

    @property
    def contained(self) -> bool:
        return self.state == "CONTAINED"


@dataclass(frozen=True, slots=True)
class SlurmContainmentHelper:
    """One protected, retained site helper invocation.

    This is deliberately a process boundary rather than a composition-time
    Python callback.  The descriptor and executable identity are incorporated
    into the retained profile fingerprint below.
    """

    descriptor: str
    argv: tuple[str, ...]
    timeout_seconds: float = 5.0
    process_policy: str | None = None

    def __post_init__(self) -> None:
        _safe_text(self.descriptor)
        if not self.argv or any(
            not isinstance(value, str) or not value for value in self.argv
        ):
            raise SlurmPlanningError("SLURM containment helper command is invalid")
        if (
            not isinstance(self.timeout_seconds, (int, float))
            or self.timeout_seconds <= 0
        ):
            raise SlurmPlanningError("SLURM containment helper timeout is invalid")
        if self.process_policy is not None:
            if self.process_policy != "bounded-v1":
                raise SlurmPlanningError("SLURM containment helper process policy is unsupported")
            if isinstance(self.timeout_seconds, bool) or not 0 < self.timeout_seconds <= 3600:
                raise SlurmPlanningError("bounded containment helper timeout must be in (0, 3600]")
            if not math.isfinite(self.timeout_seconds):
                raise SlurmPlanningError("bounded containment helper timeout must be finite")

    def resolve(
        self, request: Mapping[str, PlainData]
    ) -> Mapping[str, PlainData] | None:
        import subprocess
        from loom._bounded_process import ProcessOutputLimitError, run_bounded_process

        try:
            payload = stable_json_dumps(dict(request)).encode("utf-8")
            if self.process_policy is None:
                completed = subprocess.run(
                    self.argv, input=payload, stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL, check=False, timeout=float(self.timeout_seconds),
                )
            else:
                # A larger request cannot fit in a valid bounded response echo.
                if len(payload) > 16_384:
                    return None
                completed = run_bounded_process(
                    self.argv, input=payload, timeout=float(self.timeout_seconds),
                    environment=None, output_limit=16_384,
                )
            if completed.returncode != 0 or len(completed.stdout) > 16_384:
                return None
            value = json.loads(completed.stdout.decode("utf-8"))
            return (
                cast(Mapping[str, PlainData], value)
                if isinstance(value, Mapping)
                else None
            )
        except (
            OSError,
            ProcessOutputLimitError,
            subprocess.SubprocessError,
            UnicodeDecodeError,
            json.JSONDecodeError,
        ):
            return None


def resolve_slurm_containment(
    profile: "SlurmReadyStageProfile", request: Mapping[str, PlainData]
) -> SlurmContainmentReceipt:
    """Ask one retained protected helper, failing closed on every weak result."""

    helper = profile.containment_helper
    if helper is None:
        return SlurmContainmentReceipt("UNKNOWN")
    try:
        if profile.accounting_history is not None:
            identity = SlurmAccountingIdentity.from_dict(request.get("accounting_identity"))
            if (
                (identity.job_id, identity.cluster) != (request.get("job_id"), request.get("cluster_id"))
                or identity.cluster != profile.cluster
                or identity.user_id != profile.accounting_history.user_id
                or identity.job_name != operation_job_name(cast(str, request.get("submission_operation_id")))
            ):
                return SlurmContainmentReceipt("UNKNOWN")
        value = helper.resolve(request)
        if isinstance(value, Mapping) and set(value) == {"state", "diagnostic"}:
            diagnostic = value["diagnostic"]
            if (
                value["state"] == "UNKNOWN"
                and isinstance(diagnostic, Mapping)
                and set(diagnostic) == {"schema_version", "code"}
                and type(diagnostic["schema_version"]) is int
                and diagnostic["schema_version"] == 1
                and diagnostic["code"] == "terminal_controller_record_retained"
            ):
                return SlurmContainmentReceipt(
                    "UNKNOWN", diagnostic_code="terminal_controller_record_retained",
                )
            return SlurmContainmentReceipt("UNKNOWN")
        if not isinstance(value, Mapping) or set(value) != {
            "state",
            "evidence_id",
            "evidence_revision",
            "echo",
        }:
            return SlurmContainmentReceipt("UNKNOWN")
        if value["state"] != "CONTAINED":
            return SlurmContainmentReceipt("UNKNOWN")
        evidence_id = value["evidence_id"]
        evidence_revision = value["evidence_revision"]
        echo = value["echo"]
        if (
            not isinstance(evidence_id, str)
            or not evidence_id
            or not isinstance(evidence_revision, str)
            or not evidence_revision
            or not isinstance(echo, Mapping)
            or dict(echo) != dict(request)
        ):
            return SlurmContainmentReceipt("UNKNOWN")
        return SlurmContainmentReceipt(
            "CONTAINED",
            evidence_id=evidence_id,
            evidence_revision=evidence_revision,
            echo=cast(Mapping[str, PlainData], echo),
        )
    except Exception:
        return SlurmContainmentReceipt("UNKNOWN")


@dataclass(frozen=True, slots=True)
class JobPrivateFilePrepared:
    """The verifier-only durable receipt for a prepared bootstrap capability."""

    receipt: str
    verifier: str
    expires_at: str
    path: str
    descriptor: str

    def __post_init__(self) -> None:
        for value in (
            self.receipt,
            self.verifier,
            self.expires_at,
            self.path,
            self.descriptor,
        ):
            _safe_text(value)


class SlurmJobPrivateFileProvider:
    """Concrete protected-profile binding for ``job_private_file_v1``.

    This deliberately is not a provider protocol: deployment composition owns
    one site helper invocation.  The helper owns generation, durable replay,
    protected allocation staging, and revocation; Loom sees verifier-only
    results.
    """

    delivery_kind = "job_private_file_v1"

    def __init__(
        self,
        *,
        fixed_path: str,
        descriptor: str,
        helper_argv: Sequence[str],
    ) -> None:
        _safe_text(fixed_path)
        _safe_text(descriptor)
        argv = tuple(helper_argv)
        if not argv or any(
            not isinstance(item, str) or not item or "\x00" in item for item in argv
        ):
            raise SlurmPlanningError("job-private capability helper is invalid")
        self.fixed_path = fixed_path
        self.descriptor = descriptor
        self._helper_argv = argv

    def prepare(
        self, *, operation_id: str, request_digest: str
    ) -> JobPrivateFilePrepared:
        operation_id = _safe_text(operation_id)
        request_digest = _safe_text(request_digest)
        result = self._invoke(
            {
                "version": _HELPER_ENVELOPE_VERSION,
                "action": "prepare",
                "operation_id": operation_id,
                "request_digest": request_digest,
                "fixed_path": self.fixed_path,
                "descriptor": self.descriptor,
            }
        )
        expected = {
            "version",
            "action",
            "operation_id",
            "request_digest",
            "receipt",
            "verifier",
            "expires_at",
            "path",
            "descriptor",
        }
        if (
            set(result) != expected
            or result.get("version") != _HELPER_ENVELOPE_VERSION
            or result.get("action") != "prepare"
        ):
            raise SlurmPlanningError("job-private capability helper result is invalid")
        if (
            result.get("operation_id") != operation_id
            or result.get("request_digest") != request_digest
        ):
            raise SlurmPlanningError("job-private capability helper identity conflicts")
        if (
            result.get("path") != self.fixed_path
            or result.get("descriptor") != self.descriptor
        ):
            raise SlurmPlanningError("job-private capability helper binding conflicts")
        verifier = result.get("verifier")
        if (
            not isinstance(verifier, str)
            or len(verifier) != 64
            or any(char not in "0123456789abcdef" for char in verifier)
        ):
            raise SlurmPlanningError("job-private capability verifier is invalid")
        return JobPrivateFilePrepared(
            receipt=cast(str, result["receipt"]),
            verifier=verifier,
            expires_at=cast(str, result["expires_at"]),
            path=cast(str, result["path"]),
            descriptor=cast(str, result["descriptor"]),
        )

    def revoke(self, prepared: JobPrivateFilePrepared) -> None:
        """Request definite terminal cleanup without passing capability material."""

        result = self._invoke(
            {
                "version": _HELPER_ENVELOPE_VERSION,
                "action": "revoke",
                "receipt": prepared.receipt,
                "verifier": prepared.verifier,
                "path": prepared.path,
                "descriptor": prepared.descriptor,
            }
        )
        if result != {
            "version": _HELPER_ENVELOPE_VERSION,
            "action": "revoke",
            "receipt": prepared.receipt,
        }:
            raise SlurmPlanningError(
                "job-private capability helper revocation is invalid"
            )

    def _invoke(self, request: Mapping[str, object]) -> Mapping[str, object]:
        import subprocess

        payload = stable_json_dumps(cast(dict[str, PlainData], request))
        try:
            completed = subprocess.run(
                self._helper_argv,
                input=payload + "\n",
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env={"PATH": os.defpath},
                check=False,
                timeout=30,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise SlurmPlanningError(
                "job-private capability helper is unavailable"
            ) from exc
        if completed.returncode != 0 or len(completed.stdout) > 4096:
            raise SlurmPlanningError("job-private capability helper is unavailable")
        try:
            return _mapping(
                json.loads(completed.stdout), "job-private capability helper result"
            )
        except (json.JSONDecodeError, SlurmPlanningError) as exc:
            raise SlurmPlanningError(
                "job-private capability helper result is invalid"
            ) from exc


class ReadyStageState(StrEnum):
    INTENT = "intent"
    SUBMITTING = "submitting"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    UNKNOWN = "unknown"
    CONFLICT = "conflict"


@dataclass(frozen=True, slots=True)
class SlurmReadyStageProfile:
    """Protected site-owned profile for one concrete ready-stage route."""

    profile_id: str
    partition: str
    max_outstanding: int | None
    bootstrap_argv: tuple[str, ...]
    runner: SlurmCommandRunner
    command_adapter_fingerprint: str
    bootstrap_principal_id: str
    credential_reference: str
    coordinator_endpoint: str
    project_fingerprint: str
    environment_fingerprint: str
    executor_fingerprint: str
    job_private_file_provider: SlurmJobPrivateFileProvider | SlurmUserPrivateFileProvider
    result_storage: Mapping[str, object] | None = None
    container_options: ContainerOptions | Mapping[str, object] | None = None
    apptainer_options: ApptainerExecOptions | Mapping[str, object] | None = None
    submitted_container_policy: Mapping[str, PlainData] | None = None
    executor_name: str = "local"
    credential_policy_revision: str = "slurm-policy-1"
    account: str | None = None
    qos: str | None = None
    time: str | None = None
    cluster: str | None = None
    available: bool = True
    poll_interval_seconds: float = 1.0
    containment_helper: SlurmContainmentHelper | None = field(default=None, repr=False)
    descriptor: SchedulingComponentDescriptor = field(init=False)
    accounting_history: SlurmHistoryPolicy | None = None
    requeue: bool | None = None
    batch_shell: str | None = None
    batch_working_directory: str | None = None
    batch_output_path: str | None = None
    allocation_storage: Mapping[str, PlainData] | None = None

    def __post_init__(self) -> None:
        for name in ("batch_shell", "batch_working_directory", "batch_output_path"):
            value = getattr(self, name)
            if value is not None:
                try:
                    _safe_text(value)
                except SlurmPlanningError as exc:
                    raise SlurmPlanningError(f"ready-stage {name} requires an absolute path without whitespace") from exc
                if (not Path(value).is_absolute() or ".." in Path(value).parts
                    or any(char in value for char in "\"'\\#\x7f")):
                    raise SlurmPlanningError(f"ready-stage {name} requires an absolute literal path without traversal or quoting")
        if self.requeue is not None and type(self.requeue) is not bool:
            raise SlurmPlanningError("ready-stage requeue must be a boolean or None")
        history = parse_history_policy(self.accounting_history)
        if history is not None:
            history_cluster(self.cluster)
            if ready_stage_command_policy(self.runner) is None:
                raise SlurmPlanningError("accounting history requires bounded command_policy")
        object.__setattr__(self, "accounting_history", history)
        for value in (
            self.profile_id,
            self.partition,
            self.command_adapter_fingerprint,
            self.bootstrap_principal_id,
            self.credential_reference,
            self.coordinator_endpoint,
            self.project_fingerprint,
            self.environment_fingerprint,
            self.executor_fingerprint,
            self.executor_name,
            self.credential_policy_revision,
        ):
            _safe_text(value)
        for value in (self.account, self.qos, self.cluster, self.time):
            if value is not None:
                _safe_text(value)
        if self.max_outstanding is not None and (
            isinstance(self.max_outstanding, bool)
            or not isinstance(self.max_outstanding, int)
            or not 1 <= self.max_outstanding <= 10_000
        ):
            raise SlurmPlanningError("ready-stage profile limit is invalid")
        if (
            isinstance(self.poll_interval_seconds, bool)
            or not isinstance(self.poll_interval_seconds, (int, float))
            or not 0.05 <= self.poll_interval_seconds <= 3600
        ):
            raise SlurmPlanningError("ready-stage polling interval is invalid")
        if not isinstance(self.available, bool):
            raise SlurmPlanningError("ready-stage profile availability is invalid")
        if self.executor_name != "local":
            raise SlurmPlanningError(
                "ready-stage profile executor is not supported by the fixed bootstrap"
            )
        from .trusted_user import SlurmUserPrivateFileProvider

        if not isinstance(self.job_private_file_provider, (SlurmJobPrivateFileProvider, SlurmUserPrivateFileProvider)):
            raise SlurmPlanningError("ready-stage profile requires a supported capability provider")
        container = (
            None
            if self.container_options is None
            else (
                self.container_options
                if isinstance(self.container_options, ContainerOptions)
                else parse_container_options(self.container_options)
            )
        )
        apptainer = (
            None
            if container is None
            else (
                self.apptainer_options
                if isinstance(self.apptainer_options, ApptainerExecOptions)
                else ApptainerExecOptions.from_dict(self.apptainer_options)
            )
        )
        if container is None and self.apptainer_options is not None:
            raise SlurmPlanningError(
                "ready-stage Apptainer options require a selected container"
            )
        if container is not None:
            if isinstance(self.job_private_file_provider, SlurmUserPrivateFileProvider):
                raise SlurmPlanningError("trusted-user delivery requires native bootstrap; fixed bootstrap containers are unsupported")
            _validate_ready_stage_container_delivery(
                container, self.job_private_file_provider
            )
        object.__setattr__(self, "container_options", container)
        object.__setattr__(self, "apptainer_options", apptainer)
        submitted_policy = self.submitted_container_policy
        if submitted_policy is not None:
            if container is not None:
                raise SlurmPlanningError(
                    "a Slurm profile cannot combine a fixed bootstrap image and submitted images"
                )
            # The native deployment layer owns the policy codec. The scheduler
            # adapter binds its plain declaration without importing queue code.
            submitted_policy = cast(Mapping[str, PlainData], freeze_plain_data(
                _plain_mapping(submitted_policy, "submitted container policy")
            ))
            object.__setattr__(self, "submitted_container_policy", submitted_policy)
        if self.allocation_storage is not None:
            storage = _plain_mapping(self.allocation_storage, "allocation_storage")
            if set(storage) != {"gres", "count", "environment", "target"}:
                raise SlurmPlanningError("allocation_storage requires gres, count, environment and target")
            gres, count = storage["gres"], storage["count"]
            variable, target = storage["environment"], storage["target"]
            if (not isinstance(gres, str) or not re.fullmatch(r"[a-z][a-z0-9_]*", gres)
                    or gres == "gpu" or type(count) is not int or count < 1
                    or not isinstance(variable, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]*", variable)):
                raise SlurmPlanningError("invalid allocation_storage GRES, count or environment variable")
            mounts = (submitted_policy or {}).get("mounts", ())
            if (not isinstance(target, str) or target == "/" or not Path(target).is_absolute()
                    or not isinstance(mounts, (list, tuple)) or not any(
                        isinstance(mount, Mapping) and mount.get("target") == target
                        and mount.get("mode") == "rw" for mount in mounts)):
                raise SlurmPlanningError("allocation_storage must select a writable submitted container mount")
            object.__setattr__(self, "allocation_storage", freeze_plain_data(storage))
        argv = tuple(self.bootstrap_argv)
        if (len(argv) not in {2, 4}
            or any(not isinstance(item, str) or not item or "\x00" in item for item in argv)
            or argv[1] != "slurm-bootstrap"
            or not (argv[0] == "loom" or (Path(argv[0]).is_absolute() and Path(argv[0]).name == "loom"))
            or len(argv) == 4 and (argv[2] != "--config" or not Path(argv[3]).is_absolute())):
            raise SlurmPlanningError(
                "ready-stage profile must invoke the fixed Loom bootstrap"
            )
        object.__setattr__(self, "bootstrap_argv", argv)
        storage = self.result_storage
        if storage is not None:
            if set(storage) != {"agent_root", "compute_root", "retention_bytes"}:
                raise SlurmPlanningError("SLURM result storage fields are invalid")
            for key in ("agent_root", "compute_root"):
                if (
                    not isinstance(storage[key], str)
                    or not Path(cast(str, storage[key])).is_absolute()
                ):
                    raise SlurmPlanningError(
                        "SLURM result storage roots must be absolute"
                    )
            quota = storage["retention_bytes"]
            if (
                isinstance(quota, bool)
                or not isinstance(quota, int)
                or quota < 65 * 1024 * 1024
            ):
                raise SlurmPlanningError("SLURM result retention quota is invalid")
            object.__setattr__(self, "result_storage", MappingProxyType(dict(storage)))
        payload = {
            "profile_id": self.profile_id,
            "partition": self.partition,
            "account": self.account,
            "qos": self.qos,
            **({"time": self.time} if self.time is not None else {}),
            **({"requeue": self.requeue} if self.requeue is not None else {}),
            **{
                name: getattr(self, name)
                for name in ("batch_shell", "batch_working_directory", "batch_output_path")
                if getattr(self, name) is not None
            },
            "cluster": self.cluster,
            **({"allocation_storage": dict(self.allocation_storage)} if self.allocation_storage else {}),
            "max_outstanding": self.max_outstanding,
            "bootstrap_argv": list(argv),
            "command_adapter_fingerprint": self.command_adapter_fingerprint,
            "bootstrap_principal_id": self.bootstrap_principal_id,
            "credential_reference_digest": _digest(self.credential_reference),
            "coordinator_endpoint_digest": _digest(self.coordinator_endpoint),
            "project_fingerprint": self.project_fingerprint,
            "environment_fingerprint": self.environment_fingerprint,
            "executor_fingerprint": self.executor_fingerprint,
            "executor_name": self.executor_name,
            "credential_policy_revision": self.credential_policy_revision,
            "capability_delivery_kind": self.job_private_file_provider.delivery_kind,
            "capability_descriptor": self.job_private_file_provider.descriptor,
            **(
                {"capability_path": self.job_private_file_provider.fixed_path}
                if isinstance(self.job_private_file_provider, SlurmJobPrivateFileProvider)
                else {"capability_binding": dict(self.job_private_file_provider.binding_identity())}
            ),
            "containment_helper_descriptor": (
                None
                if self.containment_helper is None
                else self.containment_helper.descriptor
            ),
            "containment_helper_argv": (
                None
                if self.containment_helper is None
                else list(self.containment_helper.argv)
            ),
            "containment_helper_timeout_seconds": (
                None
                if self.containment_helper is None
                else float(self.containment_helper.timeout_seconds)
            ),
        }
        command_policy = ready_stage_command_policy(self.runner)
        if self.containment_helper is not None and self.containment_helper.process_policy is not None:
            payload["containment_helper_process_policy"] = self.containment_helper.process_policy
        if command_policy is not None:
            payload["command_policy"] = command_policy.to_dict()
        client_environment = ready_stage_client_environment(self.runner)
        if client_environment is not None:
            payload["client_environment"] = {
                "kind": "explicit-client-environment-v1", "variables": dict(client_environment),
            }
        if history is not None:
            payload["accounting_history"] = history.to_dict()
        if storage is not None:
            payload["result_storage"] = dict(storage)
        if submitted_policy is not None:
            payload["submitted_container_policy"] = thaw_plain_data(submitted_policy)
        if self.poll_interval_seconds != 1.0:
            payload["poll_interval_seconds"] = float(self.poll_interval_seconds)
        if container is not None:
            # The protected profile fingerprint binds every selected container
            # value, while the request receipt below exposes only redacted data.
            payload["container"] = container.to_dict()
            payload["apptainer"] = cast(ApptainerExecOptions, apptainer).to_dict()
        object.__setattr__(
            self,
            "descriptor",
            SchedulingComponentDescriptor(
                kind="slurm_profile",
                contract_version=1,
                implementation_version="1",
                implementation_fingerprint=_PROFILE_IMPLEMENTATION_FINGERPRINT,
                configuration_fingerprint=_digest(stable_json_dumps(payload)),
            ),
        )

    @property
    def configuration_fingerprint(self) -> str:
        return self.descriptor.configuration_fingerprint

    def preflight(self, *, started_after: str | None = None) -> str | None:
        """Validate required command and durable discovery capabilities."""

        del started_after
        if not self.available:
            return "slurm_profile_unavailable"
        try:
            for command in ("sbatch", "squeue", "sacct", "scancel"):
                self.runner.require(command)
            if self.accounting_history is not None:
                if not all(callable(getattr(self.runner, method, None)) for method in (
                    "discover_named_operation", "scancel_named_operation",
                )):
                    return "slurm_profile_operation_discovery_unavailable"
                return None
            if not callable(self.runner.discover_live_operations) or not callable(
                self.runner.discover_accounted_operations
            ):
                return "slurm_profile_operation_discovery_unavailable"
        except Exception:
            return "slurm_profile_operation_discovery_unavailable"
        return None


@dataclass(frozen=True, slots=True)
class SlurmReadyStageRequest:
    operation_id: str
    stage_work_id: str
    run_uri: str
    attempt_id: str
    profile_id: str
    profile_descriptor: SchedulingComponentDescriptor
    placement_fingerprint: str
    directives: tuple[SlurmSbatchDirective, ...]
    script: str
    digest: str
    script_digest: str
    container_metadata: Mapping[str, PlainData] | None = None
    schema_version: int = READY_STAGE_REQUEST_SCHEMA_VERSION

    def __post_init__(self) -> None:
        if self.schema_version not in {
            _RETAINED_NATIVE_READY_STAGE_REQUEST_SCHEMA_VERSION,
            READY_STAGE_REQUEST_SCHEMA_VERSION,
        }:
            raise SlurmPlanningError("ready-stage request schema is unsupported")
        for value in (
            self.operation_id,
            self.stage_work_id,
            self.attempt_id,
            self.profile_id,
            self.placement_fingerprint,
            self.digest,
            self.script_digest,
        ):
            _safe_text(value)
        _safe_text(self.run_uri, allow_uri=True)
        if not isinstance(self.profile_descriptor, SchedulingComponentDescriptor):
            raise SlurmPlanningError("ready-stage profile descriptor is invalid")
        directives = tuple(self.directives)
        if any(not isinstance(item, SlurmSbatchDirective) for item in directives):
            raise SlurmPlanningError("ready-stage directives are invalid")
        if not isinstance(self.script, str) or not self.script:
            raise SlurmPlanningError("ready-stage script is required")
        metadata = self.container_metadata
        if self.schema_version == _RETAINED_NATIVE_READY_STAGE_REQUEST_SCHEMA_VERSION:
            if metadata is not None:
                raise SlurmPlanningError(
                    "retained native ready-stage request cannot select a container"
                )
        elif not isinstance(metadata, Mapping):
            raise SlurmPlanningError(
                "container ready-stage request metadata is required"
            )
        if metadata is not None:
            metadata = cast(
                Mapping[str, PlainData],
                _plain_mapping(metadata, "ready-stage container metadata"),
            )
        object.__setattr__(self, "directives", directives)
        object.__setattr__(self, "container_metadata", metadata)
        expected = _digest(stable_json_dumps(self.semantic_dict()))
        if self.digest != expected:
            raise SlurmPlanningError("ready-stage request digest conflicts")
        if self.script_digest != _digest(self.script):
            raise SlurmPlanningError("ready-stage script digest conflicts")

    def semantic_dict(self) -> dict[str, PlainData]:
        value: dict[str, PlainData] = {
            "schema_version": self.schema_version,
            "operation_id": self.operation_id,
            "stage_work_id": self.stage_work_id,
            "run_uri": self.run_uri,
            "attempt_id": self.attempt_id,
            "profile_id": self.profile_id,
            "profile_descriptor": self.profile_descriptor.to_dict(),
            "placement_fingerprint": self.placement_fingerprint,
            "directives": [item.to_dict() for item in self.directives],
        }
        if self.container_metadata is not None:
            value["container_metadata"] = dict(self.container_metadata)
        return value

    def to_dict(self, *, include_digest: bool = True) -> dict[str, PlainData]:
        value: dict[str, PlainData] = {
            "schema_version": self.schema_version,
            "operation_id": self.operation_id,
            "stage_work_id": self.stage_work_id,
            "run_uri": self.run_uri,
            "attempt_id": self.attempt_id,
            "profile_id": self.profile_id,
            "profile_descriptor": self.profile_descriptor.to_dict(),
            "placement_fingerprint": self.placement_fingerprint,
            "directives": [item.to_dict() for item in self.directives],
            "script": self.script,
            "script_digest": self.script_digest,
        }
        if self.container_metadata is not None:
            value["container_metadata"] = dict(self.container_metadata)
        if include_digest:
            value["digest"] = self.digest
        return value

    @classmethod
    def from_dict(cls, value: object) -> "SlurmReadyStageRequest":
        mapping = _mapping(value, "ready-stage request")
        base_fields = {
            "schema_version",
            "operation_id",
            "stage_work_id",
            "run_uri",
            "attempt_id",
            "profile_id",
            "profile_descriptor",
            "placement_fingerprint",
            "directives",
            "script",
            "digest",
            "script_digest",
        }
        schema_version = mapping.get("schema_version")
        if schema_version not in {
            _RETAINED_NATIVE_READY_STAGE_REQUEST_SCHEMA_VERSION,
            READY_STAGE_REQUEST_SCHEMA_VERSION,
        }:
            raise SlurmPlanningError("ready-stage request schema is unsupported")
        expected = (
            base_fields
            if schema_version == _RETAINED_NATIVE_READY_STAGE_REQUEST_SCHEMA_VERSION
            else base_fields | {"container_metadata"}
            if schema_version == READY_STAGE_REQUEST_SCHEMA_VERSION
            else set()
        )
        if set(mapping) != expected:
            raise SlurmPlanningError("ready-stage request fields are unsupported")
        raw_directives = mapping["directives"]
        if not isinstance(raw_directives, Sequence) or isinstance(
            raw_directives, (str, bytes)
        ):
            raise SlurmPlanningError("ready-stage request directives are invalid")
        return cls(
            operation_id=cast(str, mapping["operation_id"]),
            stage_work_id=cast(str, mapping["stage_work_id"]),
            run_uri=cast(str, mapping["run_uri"]),
            attempt_id=cast(str, mapping["attempt_id"]),
            profile_id=cast(str, mapping["profile_id"]),
            profile_descriptor=SchedulingComponentDescriptor.from_dict(
                mapping["profile_descriptor"]
            ),
            placement_fingerprint=cast(str, mapping["placement_fingerprint"]),
            directives=tuple(
                SlurmSbatchDirective.from_dict(item) for item in raw_directives
            ),
            script=cast(str, mapping["script"]),
            digest=cast(str, mapping["digest"]),
            script_digest=cast(str, mapping["script_digest"]),
            container_metadata=cast(
                Mapping[str, PlainData] | None, mapping.get("container_metadata")
            ),
            schema_version=cast(int, schema_version),
        )


def map_ready_stage(
    *,
    placement: ResolvedStagePlacement,
    profile: SlurmReadyStageProfile,
    operation_id: str,
    stage_work_id: str,
    run_uri: str,
    attempt_id: str,
    _check_commands: bool = True,
) -> SlurmReadyStageRequest:
    """Translate every supported hard semantic or reject before submission."""

    if placement.route.kind is not ExecutionRouteKind.SLURM:
        raise SlurmPlanningError("stage is not explicitly routed to SLURM")
    if (
        placement.route.profile_id != profile.profile_id
        or placement.route.profile_descriptor != profile.descriptor
        or placement.route.profile_configuration_fingerprint
        != profile.configuration_fingerprint
    ):
        raise SlurmPlanningError("slurm_profile_changed")
    profile_diagnostic = (
        profile.preflight()
        if _check_commands
        else (None if profile.available else "slurm_profile_unavailable")
    )
    if profile_diagnostic is not None:
        raise SlurmPlanningError(profile_diagnostic)
    if (
        placement.hard_constraints
        or placement.target is not None
        or placement.pool_name != "default"
    ):
        raise SlurmResourceMappingError("slurm_hard_requirement_unmappable")
    resources = map_slurm_resources(placement.resource_request)
    marker = operation_marker(operation_id)
    directives: list[SlurmSbatchDirective] = [
        SlurmSbatchDirective("partition", profile.partition, "profile")
    ]
    if profile.account is not None:
        directives.append(SlurmSbatchDirective("account", profile.account, "profile"))
    if profile.qos is not None:
        directives.append(SlurmSbatchDirective("qos", profile.qos, "profile"))
    if profile.time is not None:
        directives.append(SlurmSbatchDirective("time", profile.time, "profile"))
    if profile.requeue is not None:
        directives.append(SlurmSbatchDirective(
            "requeue" if profile.requeue else "no-requeue", True, "profile",
        ))
    for name, value in (
        ("chdir", profile.batch_working_directory),
        ("output", profile.batch_output_path),
    ):
        if value is not None:
            directives.append(SlurmSbatchDirective(name, value, "profile"))
    storage_argument = ""
    if profile.allocation_storage is not None:
        storage = profile.allocation_storage
        extra = f"{storage['gres']}:{storage['count']}"
        gpu = next((item for item in resources if item.name == "gres"), None)
        if gpu is not None:
            resources = tuple(item for item in resources if item.name != "gres")
            extra = f"{gpu.value},{extra}"
        directives.append(SlurmSbatchDirective("gres", extra, "profile"))
        # Expand on the compute node. A site bootstrap may scrub the environment.
        variable = storage["environment"]
        storage_argument = f' --allocation-directory "${{{variable}:?missing allocation storage}}"'
    directives.extend(resources)
    directives.append(SlurmSbatchDirective("comment", marker, "operation"))
    if profile.accounting_history is not None:
        directives.extend((
            SlurmSbatchDirective("job-name", operation_job_name(operation_id), "operation"),
            SlurmSbatchDirective("clusters", history_cluster(profile.cluster), "profile"),
        ))
    command = SlurmCommandArgv(launcher_argv=profile.bootstrap_argv)
    container_metadata: Mapping[str, PlainData] | None = None
    container = profile.container_options
    if container is not None:
        if not isinstance(container, ContainerOptions):
            raise SlurmPlanningError("ready-stage container selection is invalid")
        command = wrap_slurm_command_with_apptainer(
            command,
            container_options=_container_command_options(container),
            apptainer_options=profile.apptainer_options,
            resources=placement.resource_request,
        )
        container_metadata = {
            **_redact_ready_container_metadata(command.metadata),
            "bootstrap_environment": _SLURM_BOOTSTRAP_CONFIG_ENV,
        }
        requested_gpu_count = _ready_stage_requested_gpu_count(
            placement.resource_request
        )
        if requested_gpu_count:
            # Job-side validation has not run yet.  Retain only the requested
            # outer allocation and leave actual visibility observation pending.
            container_metadata["gpu_visibility"] = {
                "requested_gpu_count": requested_gpu_count,
                "visible_gpu_count": None,
            }
    argv = " ".join(_shell_quote(item) for item in command.argv)
    schema_version = (
        _RETAINED_NATIVE_READY_STAGE_REQUEST_SCHEMA_VERSION
        if container_metadata is None
        else READY_STAGE_REQUEST_SCHEMA_VERSION
    )
    semantic: dict[str, PlainData] = {
        "schema_version": schema_version,
        "operation_id": operation_id,
        "stage_work_id": stage_work_id,
        "run_uri": run_uri,
        "attempt_id": attempt_id,
        "profile_id": profile.profile_id,
        "profile_descriptor": profile.descriptor.to_dict(),
        "placement_fingerprint": placement.fingerprint,
        "directives": [item.to_dict() for item in directives],
    }
    if container_metadata is not None:
        semantic["container_metadata"] = dict(container_metadata)
    request_digest = _digest(stable_json_dumps(semantic))
    script_lines = [
        "#!/usr/bin/env bash" if profile.batch_shell is None else f"#!{profile.batch_shell}",
        *(render_sbatch_directive(item) for item in directives),
        "set -euo pipefail",
        *(
            [
                f': "${{{_SLURM_BOOTSTRAP_CONFIG_ENV}:?ready-stage container bootstrap config is unavailable}}"',
                f'export APPTAINERENV_{_SLURM_BOOTSTRAP_CONFIG_ENV}="${{{_SLURM_BOOTSTRAP_CONFIG_ENV}}}"',
                f'export SINGULARITYENV_{_SLURM_BOOTSTRAP_CONFIG_ENV}="${{{_SLURM_BOOTSTRAP_CONFIG_ENV}}}"',
            ]
            if container_metadata is not None
            else []
        ),
        *render_gpu_allocation_environment(
            _ready_stage_requested_gpu_count(placement.resource_request)
        ),
        (
            f"exec {argv} --operation-id {_shell_quote(operation_id)} "
            f"--request-digest {_shell_quote(request_digest)}{storage_argument}"
        ),
        "",
    ]
    script = "\n".join(script_lines)
    return SlurmReadyStageRequest(
        operation_id=operation_id,
        stage_work_id=stage_work_id,
        run_uri=run_uri,
        attempt_id=attempt_id,
        profile_id=profile.profile_id,
        profile_descriptor=profile.descriptor,
        placement_fingerprint=placement.fingerprint,
        directives=tuple(directives),
        script=script,
        digest=request_digest,
        script_digest=_digest(script),
        container_metadata=container_metadata,
        schema_version=schema_version,
    )


@dataclass(frozen=True, slots=True)
class SlurmReadyStageSubmission:
    request: SlurmReadyStageRequest
    state: ReadyStageState
    created_at: str
    job_id: str | None = None
    cluster: str | None = None
    evidence: str | None = None
    scheduler_state: str | None = None
    scheduler_source: str | None = None
    scheduler_observed_at: str | None = None
    conflicting_handles: tuple[tuple[str, str | None], ...] = ()
    start_consumed: bool = False
    cancel_requested: bool = False
    capability: JobPrivateFilePrepared | None = None
    schema_version: int = READY_STAGE_SUBMISSION_SCHEMA_VERSION
    accounting_identity: SlurmAccountingIdentity | None = None

    def __post_init__(self) -> None:
        if self.schema_version not in {READY_STAGE_SUBMISSION_SCHEMA_VERSION, _HISTORY_SUBMISSION_SCHEMA_VERSION}:
            raise SlurmPlanningError("ready-stage submission schema is unsupported")
        if not isinstance(self.request, SlurmReadyStageRequest):
            raise SlurmPlanningError("ready-stage submission request is invalid")
        object.__setattr__(self, "state", ReadyStageState(self.state))
        _safe_text(self.created_at, allow_uri=True)
        for value in (
            self.job_id,
            self.cluster,
            self.evidence,
            self.scheduler_state,
            self.scheduler_source,
            self.scheduler_observed_at,
        ):
            if value is not None:
                _safe_text(value)
        if self.state is ReadyStageState.ACCEPTED and self.job_id is None:
            raise SlurmPlanningError("accepted ready-stage handle is missing")
        if self.state is not ReadyStageState.ACCEPTED and self.job_id is not None:
            raise SlurmPlanningError("non-accepted ready-stage has a handle")
        if self.accounting_identity is not None:
            identity = self.accounting_identity
            if (
                self.schema_version != _HISTORY_SUBMISSION_SCHEMA_VERSION
                or not isinstance(identity, SlurmAccountingIdentity)
                or (identity.job_id, identity.cluster) != (self.job_id, self.cluster)
                or identity.job_name != operation_job_name(self.request.operation_id)
            ):
                raise SlurmPlanningError("ready-stage accounting identity conflicts")
        if not isinstance(self.start_consumed, bool) or not isinstance(
            self.cancel_requested, bool
        ):
            raise SlurmPlanningError("ready-stage submission flags are invalid")
        if self.capability is not None and not isinstance(
            self.capability, JobPrivateFilePrepared
        ):
            raise SlurmPlanningError("ready-stage capability receipt is invalid")
        if self.state is not ReadyStageState.INTENT and self.capability is None:
            raise SlurmPlanningError(
                "ready-stage submission requires a prepared capability"
            )
        if self.scheduler_source not in {None, "squeue", "sacct", "unavailable"}:
            raise SlurmPlanningError("ready-stage scheduler source is invalid")
        if self.scheduler_source is None and any(
            value is not None
            for value in (self.scheduler_state, self.scheduler_observed_at)
        ):
            raise SlurmPlanningError("ready-stage scheduler observation is incomplete")
        if self.scheduler_source is not None and self.scheduler_observed_at is None:
            raise SlurmPlanningError(
                "ready-stage scheduler observation time is missing"
            )
        if self.scheduler_state is not None and self.scheduler_source == "unavailable":
            raise SlurmPlanningError(
                "unavailable scheduler evidence cannot carry state"
            )
        raw_handles = tuple(self.conflicting_handles)
        handles: list[tuple[str, str | None]] = []
        for item in raw_handles:
            if not isinstance(item, (tuple, list)) or len(item) != 2:
                raise SlurmPlanningError("ready-stage conflicting handles are invalid")
            job_id, cluster = item
            _job_id(job_id)
            if cluster is not None:
                _safe_text(cluster)
            handles.append((cast(str, job_id), cast(str | None, cluster)))
        normalized_handles = tuple(handles)
        if len(normalized_handles) > 16 or len(set(normalized_handles)) != len(
            normalized_handles
        ):
            raise SlurmPlanningError("ready-stage conflicting handles are invalid")
        if self.state is ReadyStageState.CONFLICT:
            if len(normalized_handles) < 2:
                raise SlurmPlanningError("ready-stage conflict lacks exact handles")
        elif normalized_handles:
            raise SlurmPlanningError("non-conflicting submission has conflict handles")
        object.__setattr__(self, "conflicting_handles", normalized_handles)

    def to_dict(self) -> dict[str, PlainData]:
        value: dict[str, PlainData] = {
            "schema_version": self.schema_version,
            "request": self.request.to_dict(),
            "state": self.state.value,
            "created_at": self.created_at,
            "job_id": self.job_id,
            "cluster": self.cluster,
            "evidence": self.evidence,
            "scheduler_state": self.scheduler_state,
            "scheduler_source": self.scheduler_source,
            "scheduler_observed_at": self.scheduler_observed_at,
            "conflicting_handles": [
                {"job_id": job_id, "cluster": cluster}
                for job_id, cluster in self.conflicting_handles
            ],
            "start_consumed": self.start_consumed,
            "cancel_requested": self.cancel_requested,
            "capability": (
                None
                if self.capability is None
                else {
                    "receipt": self.capability.receipt,
                    "verifier": self.capability.verifier,
                    "expires_at": self.capability.expires_at,
                    "path": self.capability.path,
                    "descriptor": self.capability.descriptor,
                }
            ),
        }
        if self.schema_version == _HISTORY_SUBMISSION_SCHEMA_VERSION:
            value["accounting_identity"] = (
                None if self.accounting_identity is None else self.accounting_identity.to_dict()
            )
        return value

    @classmethod
    def from_dict(cls, value: object) -> "SlurmReadyStageSubmission":
        mapping = _mapping(value, "ready-stage submission")
        expected = {
            "schema_version",
            "request",
            "state",
            "created_at",
            "job_id",
            "cluster",
            "evidence",
            "scheduler_state",
            "scheduler_source",
            "scheduler_observed_at",
            "conflicting_handles",
            "start_consumed",
            "cancel_requested",
            "capability",
        }
        if mapping.get("schema_version") == _HISTORY_SUBMISSION_SCHEMA_VERSION:
            expected.add("accounting_identity")
        if set(mapping) != expected:
            raise SlurmPlanningError("ready-stage submission fields are unsupported")
        raw_handles = mapping["conflicting_handles"]
        if not isinstance(raw_handles, Sequence) or isinstance(
            raw_handles, (str, bytes)
        ):
            raise SlurmPlanningError("ready-stage conflicting handles are invalid")
        handles: list[tuple[str, str | None]] = []
        for item in raw_handles:
            handle = _mapping(item, "ready-stage conflicting handle")
            if set(handle) != {"job_id", "cluster"}:
                raise SlurmPlanningError(
                    "ready-stage conflicting handle fields are unsupported"
                )
            handles.append(
                (cast(str, handle["job_id"]), cast(str | None, handle["cluster"]))
            )
        raw_capability = mapping["capability"]
        capability = None
        if raw_capability is not None:
            parsed_capability = _mapping(raw_capability, "ready-stage capability")
            if set(parsed_capability) != {
                "receipt",
                "verifier",
                "expires_at",
                "path",
                "descriptor",
            }:
                raise SlurmPlanningError(
                    "ready-stage capability fields are unsupported"
                )
            capability = JobPrivateFilePrepared(
                receipt=cast(str, parsed_capability["receipt"]),
                verifier=cast(str, parsed_capability["verifier"]),
                expires_at=cast(str, parsed_capability["expires_at"]),
                path=cast(str, parsed_capability["path"]),
                descriptor=cast(str, parsed_capability["descriptor"]),
            )
        return cls(
            request=SlurmReadyStageRequest.from_dict(mapping["request"]),
            state=ReadyStageState(cast(str, mapping["state"])),
            created_at=cast(str, mapping["created_at"]),
            job_id=cast(str | None, mapping["job_id"]),
            cluster=cast(str | None, mapping["cluster"]),
            evidence=cast(str | None, mapping["evidence"]),
            scheduler_state=cast(str | None, mapping["scheduler_state"]),
            scheduler_source=cast(str | None, mapping["scheduler_source"]),
            scheduler_observed_at=cast(str | None, mapping["scheduler_observed_at"]),
            conflicting_handles=tuple(handles),
            start_consumed=cast(bool, mapping["start_consumed"]),
            cancel_requested=cast(bool, mapping["cancel_requested"]),
            capability=capability,
            schema_version=cast(int, mapping["schema_version"]),
            accounting_identity=(
                None if mapping.get("accounting_identity") is None else
                SlurmAccountingIdentity.from_dict(mapping["accounting_identity"])
            ),
        )


@dataclass(frozen=True)
class _SubmissionAuthorization:
    """A journal-owner acknowledgement boundary before the external command."""

    submission: SlurmReadyStageSubmission


class SQLiteReadyStageSubmissions:
    """The sole durable owner of one ready-stage ``sbatch`` invocation."""

    def __init__(self, path: str | Path, *, _allow_initialize: bool = True, sqlite_policy: SQLitePolicy | None = None) -> None:
        self.path = Path(path)
        self._allow_initialize = _allow_initialize
        self._sqlite_policy = sqlite_policy
        if _allow_initialize:
            self._initialize()

    def _initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                (_SUBMISSION_TABLE,),
            ).fetchone()
            if (
                existing is not None
                and int(conn.execute("PRAGMA user_version").fetchone()[0]) != 3
            ):
                raise SlurmPlanningError("ready-stage submission store is unsupported")
            conn.execute(
                f"CREATE TABLE IF NOT EXISTS {_SUBMISSION_TABLE} ("
                "operation_id TEXT PRIMARY KEY, state TEXT NOT NULL, "
                "value_json TEXT NOT NULL)"
            )
            columns = {
                str(row[1])
                for row in conn.execute(f"PRAGMA table_info({_SUBMISSION_TABLE})")
            }
            if columns != {"operation_id", "state", "value_json"}:
                raise SlurmPlanningError("ready-stage submission store is unsupported")
            conn.execute("PRAGMA user_version = 3")

    def _open_existing(self) -> None:
        if not self.path.is_file():
            raise SlurmPlanningError("ready-stage submission store is missing")
        with self._connect(require_existing=True) as conn:
            columns = {
                str(row[1])
                for row in conn.execute(f"PRAGMA table_info({_SUBMISSION_TABLE})")
            }
            version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if version != 3 or columns != {"operation_id", "state", "value_json"}:
            raise SlurmPlanningError("ready-stage submission store is unsupported")

    def prepare(
        self, request: SlurmReadyStageRequest, profile: SlurmReadyStageProfile,
        script_path: str | Path,
    ) -> SlurmReadyStageSubmission:
        """Synchronous adapter around the same intent and receipt owners."""
        self._require_profile(request, profile)
        if Path(script_path).read_text(encoding="utf-8") != request.script:
            raise SlurmPlanningError("ready-stage script bytes conflict")
        current = self._prepare_intent(request, profile)
        if current.capability is not None or current.state is not ReadyStageState.INTENT:
            return current
        prepared = profile.job_private_file_provider.prepare(
            operation_id=request.operation_id, request_digest=request.digest,
        )
        return self._install_prepared_capability(request, profile, prepared)

    def _prepare_intent(
        self, request: SlurmReadyStageRequest, profile: SlurmReadyStageProfile,
    ) -> SlurmReadyStageSubmission:
        """Journal-owner transition; filesystem effects are a separate boundary."""
        self._require_profile(request, profile)
        with self._transaction() as conn:
            row = conn.execute(
                f"SELECT value_json FROM {_SUBMISSION_TABLE} WHERE operation_id = ?",
                (request.operation_id,),
            ).fetchone()
            if row is not None:
                current = _submission_from_json(str(row[0]))
                if current.request != request:
                    raise SlurmPlanningError("ready-stage submission replay conflicts")
                if current.state is not ReadyStageState.INTENT:
                    return current
            else:
                current = SlurmReadyStageSubmission(
                    request=request,
                    state=ReadyStageState.INTENT,
                    created_at=utc_timestamp(),
                    schema_version=(
                        READY_STAGE_SUBMISSION_SCHEMA_VERSION if profile.accounting_history is None
                        else _HISTORY_SUBMISSION_SCHEMA_VERSION
                    ),
                )
                conn.execute(
                    f"INSERT INTO {_SUBMISSION_TABLE} VALUES (?, ?, ?)",
                    (
                        request.operation_id,
                        current.state.value,
                        _submission_json(current),
                    ),
                )
        return current

    def _install_prepared_capability(
        self, request: SlurmReadyStageRequest, profile: SlurmReadyStageProfile,
        prepared: JobPrivateFilePrepared,
    ) -> SlurmReadyStageSubmission:
        self._require_profile(request, profile)
        current = self.read(request.operation_id)
        if current.request != request:
            raise SlurmPlanningError("ready-stage capability request conflicts")
        if current.capability is not None:
            if current.capability != prepared:
                raise SlurmPlanningError("ready-stage capability receipt conflicts")
            return current
        if current.state is not ReadyStageState.INTENT:
            raise SlurmPlanningError("ready-stage capability owner changed")
        return self._compare_and_set(
            request.operation_id, expected=ReadyStageState.INTENT,
            value=replace(current, capability=prepared),
        )

    def submit(
        self,
        request: SlurmReadyStageRequest,
        profile: SlurmReadyStageProfile,
        script_path: str | Path,
        *,
        before_runner: Callable[[SlurmReadyStageSubmission], bool | None] | None = None,
    ) -> SlurmReadyStageSubmission:
        """Persist intent and ``SUBMITTING`` before the one automatic call."""

        self.prepare(request, profile, script_path)
        return self._submit_prepared(request, profile, script_path, before_runner=before_runner)

    def _submit_prepared(
        self, request: SlurmReadyStageRequest, profile: SlurmReadyStageProfile,
        script_path: str | Path, *,
        before_runner: Callable[[SlurmReadyStageSubmission], bool | None] | None = None,
    ) -> SlurmReadyStageSubmission:
        return _run_command_steps(self._submit_prepared_steps(request, profile, script_path, before_runner=before_runner))

    def _submit_prepared_steps(
        self, request: SlurmReadyStageRequest, profile: SlurmReadyStageProfile,
        script_path: str | Path, *,
        before_runner: Callable[[SlurmReadyStageSubmission], bool | None] | None = None,
        defer_authorization: bool = False,
    ) -> Generator[Callable[[], SlurmCommandResult] | _SubmissionAuthorization, Any, SlurmReadyStageSubmission]:
        """Submit after the agent's bounded IO owner prepared the exact script."""
        import subprocess

        self._require_profile(request, profile)
        current = self.read(request.operation_id)
        if current.request != request:
            raise SlurmPlanningError("ready-stage submission request conflicts")
        if current.state is not ReadyStageState.INTENT:
            return current
        if current.capability is None:
            raise SlurmPlanningError("ready-stage submission is not prepared")
        submitting = replace(current, state=ReadyStageState.SUBMITTING)
        with self._transaction() as conn:
            claimed = (
                conn.execute(
                    f"UPDATE {_SUBMISSION_TABLE} SET state = ?, value_json = ? "
                    "WHERE operation_id = ? AND state = ?",
                    (
                        submitting.state.value,
                        _submission_json(submitting),
                        request.operation_id,
                        ReadyStageState.INTENT.value,
                    ),
                ).rowcount
                == 1
            )
        if not claimed:
            return self.read(request.operation_id)
        authorized = (yield _SubmissionAuthorization(submitting)) if defer_authorization else (
            None if before_runner is None else before_runner(submitting)
        )
        if authorized is False:
            return self._record_outcome(
                request.operation_id,
                ReadyStageState.REJECTED,
                evidence="slurm_submit_suppressed_before_call",
            )
        script = Path(script_path)
        try:
            result = yield partial(profile.runner.sbatch,
                script,
                comment=operation_marker(request.operation_id),
                environment={},
            )
        except subprocess.TimeoutExpired:
            return self._record_outcome(
                request.operation_id,
                ReadyStageState.UNKNOWN,
                evidence=(
                    "slurm_submit_timeout"
                    if ready_stage_command_policy(profile.runner) is not None
                    else "slurm_submit_unknown"
                ),
            )
        except BaseException:  # noqa: BLE001 - call outcome is intentionally unknown.
            return self._record_outcome(
                request.operation_id,
                ReadyStageState.UNKNOWN,
                evidence="slurm_submit_unknown",
            )
        if not result.ok:
            if ready_stage_command_policy(profile.runner) is not None:
                return self._record_outcome(
                    request.operation_id,
                    ReadyStageState.UNKNOWN,
                    evidence="slurm_submit_command_failed",
                )
            return self._record_outcome(
                request.operation_id,
                ReadyStageState.REJECTED,
                evidence="slurm_submit_definitely_rejected",
            )
        try:
            parsed = parse_sbatch_parsable_output(result.stdout)
            if profile.accounting_history is not None and parsed.cluster not in {None, profile.cluster}:
                raise SlurmPlanningError("submission returned another cluster")
        except Exception:
            return self._record_outcome(
                request.operation_id,
                ReadyStageState.UNKNOWN,
                evidence="slurm_submit_unusable_success",
            )
        try:
            return self._record_outcome(
                request.operation_id,
                ReadyStageState.ACCEPTED,
                job_id=parsed.job_id,
                cluster=parsed.cluster or profile.cluster,
            )
        except Exception:
            return self._record_outcome(
                request.operation_id,
                ReadyStageState.UNKNOWN,
                evidence="slurm_submit_handle_persist_unknown",
            )

    def reconcile(
        self, operation_id: str, profile: SlurmReadyStageProfile
    ) -> SlurmReadyStageSubmission:
        return _run_command_steps(self._reconcile_steps(operation_id, profile))

    def _reconcile_steps(
        self, operation_id: str, profile: SlurmReadyStageProfile
    ) -> Generator[Callable[[], SlurmCommandResult], SlurmCommandResult, SlurmReadyStageSubmission]:
        current = self.read(operation_id)
        self._require_profile(current.request, profile)
        if current.state not in {ReadyStageState.SUBMITTING, ReadyStageState.UNKNOWN}:
            return current
        if profile.accounting_history is not None:
            identity, _state, diagnostic = yield from self._named_accounting_steps(current, profile)
            if identity is None:
                return self._record_outcome(operation_id, ReadyStageState.UNKNOWN, evidence=diagnostic)
            return self._record_outcome(
                operation_id, ReadyStageState.ACCEPTED,
                job_id=identity.job_id, cluster=identity.cluster,
                evidence="slurm_operation_reconciled", accounting_identity=identity,
            )
        marker = operation_marker(operation_id)
        try:
            live = yield profile.runner.discover_live_operations
            retained = yield partial(profile.runner.discover_accounted_operations,
                started_after=current.created_at
            )
            if not live.ok or not retained.ok:
                raise SlurmPlanningError("operation discovery is unavailable")
            matches = _operation_matches(
                marker=marker,
                cluster=profile.cluster,
                live=live,
                retained=retained,
            )
        except Exception:
            return self._record_outcome(
                operation_id,
                ReadyStageState.UNKNOWN,
                evidence="slurm_discovery_unknown",
            )
        if len(matches) == 1:
            job_id, cluster = next(iter(matches))
            return self._record_outcome(
                operation_id,
                ReadyStageState.ACCEPTED,
                job_id=job_id,
                cluster=cluster,
                evidence="slurm_operation_reconciled",
            )
        if len(matches) > 1:
            return self._record_outcome(
                operation_id,
                ReadyStageState.CONFLICT,
                evidence="slurm_operation_multiple_matches",
                conflicting_handles=_sorted_handles(matches),
            )
        return self._record_outcome(
            operation_id,
            ReadyStageState.UNKNOWN,
            evidence="slurm_operation_not_found",
        )

    def _named_accounting(
        self, current: SlurmReadyStageSubmission, profile: SlurmReadyStageProfile,
        *, result: SlurmCommandResult | Exception | None = None, observed_at: str | None = None,
    ) -> tuple[SlurmAccountingIdentity | None, str | None, str]:
        return _run_command_steps(self._named_accounting_steps(current, profile, result=result, observed_at=observed_at))

    def _named_accounting_steps(
        self, current: SlurmReadyStageSubmission, profile: SlurmReadyStageProfile,
        *, result: SlurmCommandResult | Exception | None = None, observed_at: str | None = None,
    ) -> Generator[Callable[[], SlurmCommandResult], SlurmCommandResult, tuple[SlurmAccountingIdentity | None, str | None, str]]:
        import subprocess

        policy = profile.accounting_history
        assert policy is not None
        try:
            start, end = policy.window(current.created_at, observed_at or utc_timestamp())
            selection = {
                "job_name": operation_job_name(current.request.operation_id),
                "user_id": policy.user_id, "cluster": history_cluster(profile.cluster),
                "started_after": start, "ended_before": end,
            }
            if isinstance(result, Exception):
                raise result
            if result is None:
                result = yield partial(getattr(profile.runner, "discover_named_operation"), **selection)
            if not result.ok:
                return None, None, "slurm_history_command_failed"
            rows = parse_accounting_rows(result.stdout, **selection)
        except subprocess.TimeoutExpired:
            return None, None, "slurm_history_timeout"
        except SlurmCommandOutputLimitError:
            return None, None, "slurm_history_output_limit"
        except Exception:
            return None, None, "slurm_history_unavailable"
        if not rows:
            return None, None, "slurm_history_not_found"
        if len(rows) != 1:
            return None, None, "slurm_history_ambiguous"
        identity, state = rows[0]
        if (
            current.job_id is not None
            and (current.job_id, current.cluster) != (identity.job_id, identity.cluster)
            or current.accounting_identity is not None and current.accounting_identity != identity
        ):
            return None, None, "slurm_history_identity_conflict"
        return identity, state, "slurm_history_observed"

    def _apply_accounting_observation(
        self, operation_id: str, profile: SlurmReadyStageProfile,
        result: SlurmCommandResult | Exception, *, observed_at: str,
    ) -> SlurmReadyStageSubmission:
        """Apply one cycle's complete filtered response without another query."""
        current = self.read(operation_id)
        self._require_profile(current.request, profile)
        if profile.accounting_history is None:
            raise SlurmPlanningError("batch observation requires accounting history")
        if current.state not in {ReadyStageState.ACCEPTED, ReadyStageState.SUBMITTING, ReadyStageState.UNKNOWN}:
            return current
        identity, state, diagnostic = self._named_accounting(
            current, profile, result=result, observed_at=observed_at,
        )
        if current.state is not ReadyStageState.ACCEPTED:
            if identity is None:
                return self._record_outcome(operation_id, ReadyStageState.UNKNOWN, evidence=diagnostic)
            current = self._record_outcome(
                operation_id, ReadyStageState.ACCEPTED,
                job_id=identity.job_id, cluster=identity.cluster,
                evidence=diagnostic, accounting_identity=identity,
            )
        if current.job_id is None:
            return current
        return self._record_observation(
            operation_id, expected_job_id=current.job_id,
            scheduler_state=state, scheduler_source="sacct" if identity is not None else "unavailable",
            observed_at=observed_at, accounting_identity=identity, evidence=diagnostic,
        )

    def read(self, operation_id: str) -> SlurmReadyStageSubmission:
        with self._connect(require_existing=True) as conn:
            row = conn.execute(
                f"SELECT value_json FROM {_SUBMISSION_TABLE} WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
        if row is None:
            raise SlurmPlanningError("SLURM submission is not durable")
        return _submission_from_json(str(row[0]))

    def find(self, operation_id: str) -> SlurmReadyStageSubmission | None:
        """Return an exact retained operation without masking store failures."""

        with self._connect(require_existing=True) as conn:
            row = conn.execute(
                f"SELECT value_json FROM {_SUBMISSION_TABLE} WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
        return None if row is None else _submission_from_json(str(row[0]))

    def list_nonterminal(self) -> tuple[SlurmReadyStageSubmission, ...]:
        with self._connect(require_existing=True) as conn:
            rows = tuple(
                conn.execute(
                    f"SELECT value_json FROM {_SUBMISSION_TABLE} "
                    "WHERE state NOT IN ('rejected', 'conflict') ORDER BY operation_id"
                )
            )
        return tuple(_submission_from_json(str(row[0])) for row in rows)

    def suppress_before_submit(self, operation_id: str) -> SlurmReadyStageSubmission:
        """Close an INTENT with durable proof that ``sbatch`` was never invoked."""

        with self._transaction() as conn:
            row = conn.execute(
                f"SELECT value_json FROM {_SUBMISSION_TABLE} WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
            if row is None:
                raise SlurmPlanningError("SLURM submission is not durable")
            current = _submission_from_json(str(row[0]))
            if current.state is ReadyStageState.REJECTED:
                return current
            if current.state is not ReadyStageState.INTENT:
                raise SlurmPlanningError(
                    "only an unsubmitted SLURM intent can be suppressed"
                )
            suppressed = replace(
                current,
                state=ReadyStageState.REJECTED,
                evidence="slurm_submit_suppressed_before_call",
            )
            conn.execute(
                f"UPDATE {_SUBMISSION_TABLE} SET state = ?, value_json = ? "
                "WHERE operation_id = ?",
                (
                    suppressed.state.value,
                    _submission_json(suppressed),
                    operation_id,
                ),
            )
        return suppressed

    def consume_start(self, operation_id: str) -> bool:
        """Atomically consume the one authored-root permit after acceptance."""

        with self._transaction() as conn:
            row = conn.execute(
                f"SELECT value_json FROM {_SUBMISSION_TABLE} WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
            if row is None:
                raise SlurmPlanningError("SLURM submission is not durable")
            current = _submission_from_json(str(row[0]))
            if current.state is not ReadyStageState.ACCEPTED:
                raise SlurmPlanningError("SLURM start requires an accepted handle")
            if current.start_consumed:
                return False
            consumed = replace(current, start_consumed=True)
            result = conn.execute(
                f"UPDATE {_SUBMISSION_TABLE} SET state = ?, value_json = ? "
                "WHERE operation_id = ? AND value_json = ?",
                (
                    consumed.state.value,
                    _submission_json(consumed),
                    operation_id,
                    str(row[0]),
                ),
            )
            return result.rowcount == 1

    def associate_handle(
        self,
        operation_id: str,
        profile: SlurmReadyStageProfile,
        *,
        job_id: str,
        cluster: str | None,
    ) -> SlurmReadyStageSubmission:
        """Associate an exact bootstrap-observed handle, including response races."""

        _job_id(job_id)
        resolved_cluster = cluster or profile.cluster
        if profile.accounting_history is not None and resolved_cluster != profile.cluster:
            raise SlurmPlanningError("SLURM bootstrap cluster conflicts with history policy")
        current = self.read(operation_id)
        self._require_profile(current.request, profile)
        return self._record_outcome(
            operation_id,
            ReadyStageState.ACCEPTED,
            job_id=job_id,
            cluster=resolved_cluster,
            evidence="slurm_bootstrap_handle_associated",
            bootstrap_association=True,
        )

    def request_cancel(
        self, operation_id: str, profile: SlurmReadyStageProfile, *,
        _after_observation: Callable[[SlurmReadyStageSubmission], None] | None = None,
    ) -> SlurmReadyStageSubmission:
        return _run_command_steps(self._request_cancel_steps(operation_id, profile, _after_observation=_after_observation))

    def _request_cancel_steps(
        self, operation_id: str, profile: SlurmReadyStageProfile, *,
        _after_observation: Callable[[SlurmReadyStageSubmission], None] | None = None,
    ) -> Generator[Callable[[], SlurmCommandResult], SlurmCommandResult, SlurmReadyStageSubmission]:
        import subprocess

        current = self.read(operation_id)
        self._require_profile(current.request, profile)
        if current.job_id is None:
            raise SlurmPlanningError("SLURM cancel requires an exact known handle")
        if current.cancel_requested:
            return current
        job_id = current.job_id
        if profile.accounting_history is not None:
            current = yield from self._observe_steps(operation_id, profile)
            # The agent schedules observation independently from cancellation.
            # Report this retained fact before a cancel diagnostic replaces it.
            if _after_observation is not None:
                _after_observation(current)
            if current.scheduler_source != "sacct" or current.accounting_identity is None:
                return self._record_cancel(
                    operation_id, expected_job_id=job_id,
                    requested=False, evidence="slurm_cancel_identity_unavailable",
                )
        try:
            result = yield (
                partial(profile.runner.scancel, job_ids=(job_id,))
                if profile.accounting_history is None else
                partial(getattr(profile.runner, "scancel_named_operation"), current.accounting_identity)
            )
        except subprocess.TimeoutExpired:
            return self._record_cancel(
                operation_id, expected_job_id=job_id, requested=False,
                evidence=(
                    "slurm_cancel_timeout"
                    if ready_stage_command_policy(profile.runner) is not None
                    else "slurm_cancel_unknown"
                ),
            )
        except Exception:
            return self._record_cancel(
                operation_id,
                expected_job_id=job_id,
                requested=False,
                evidence="slurm_cancel_unknown",
            )
        return self._record_cancel(
            operation_id,
            expected_job_id=job_id,
            requested=result.ok,
            evidence=(
                "slurm_cancel_requested"
                if result.ok
                else "slurm_cancel_unknown"
                if ready_stage_command_policy(profile.runner) is not None
                else "slurm_cancel_request_rejected"
            ),
        )

    def observe(
        self, operation_id: str, profile: SlurmReadyStageProfile
    ) -> SlurmReadyStageSubmission:
        return _run_command_steps(self._observe_steps(operation_id, profile))

    def _observe_steps(
        self, operation_id: str, profile: SlurmReadyStageProfile
    ) -> Generator[Callable[[], SlurmCommandResult], SlurmCommandResult, SlurmReadyStageSubmission]:
        """Retain one bounded exact-handle scheduler fact without lifecycle inference."""

        current = self.read(operation_id)
        self._require_profile(current.request, profile)
        if current.job_id is None:
            raise SlurmPlanningError("SLURM observation requires an exact known handle")
        if profile.accounting_history is not None:
            identity, state, diagnostic = yield from self._named_accounting_steps(current, profile)
            return self._record_observation(
                operation_id, expected_job_id=current.job_id,
                scheduler_state=state, scheduler_source="sacct" if identity is not None else "unavailable",
                observed_at=utc_timestamp(), accounting_identity=identity, evidence=diagnostic,
            )
        source = "unavailable"
        state: str | None = None
        try:
            live = yield partial(profile.runner.squeue, job_ids=(current.job_id,))
            if live.ok:
                state = _exact_scheduler_state(
                    live, job_id=current.job_id, source="squeue"
                )
                if state is not None:
                    source = "squeue"
            if state is None:
                retained = yield partial(profile.runner.sacct, job_ids=(current.job_id,))
                if retained.ok:
                    state = _exact_scheduler_state(
                        retained, job_id=current.job_id, source="sacct"
                    )
                    if state is not None:
                        source = "sacct"
        except Exception:
            source = "unavailable"
            state = None
        return self._record_observation(
            operation_id,
            expected_job_id=current.job_id,
            scheduler_state=state,
            scheduler_source=source,
            observed_at=utc_timestamp(),
        )

    def _require_profile(
        self, request: SlurmReadyStageRequest, profile: SlurmReadyStageProfile
    ) -> None:
        if (
            request.profile_id != profile.profile_id
            or request.profile_descriptor != profile.descriptor
        ):
            raise SlurmPlanningError("ready-stage profile identity conflicts")

    def _compare_and_set(
        self,
        operation_id: str,
        *,
        expected: ReadyStageState,
        value: SlurmReadyStageSubmission,
    ) -> SlurmReadyStageSubmission:
        with self._transaction() as conn:
            result = conn.execute(
                f"UPDATE {_SUBMISSION_TABLE} SET state = ?, value_json = ? "
                "WHERE operation_id = ? AND state = ?",
                (
                    value.state.value,
                    _submission_json(value),
                    operation_id,
                    expected.value,
                ),
            )
            if result.rowcount == 1:
                return value
            row = conn.execute(
                f"SELECT value_json FROM {_SUBMISSION_TABLE} WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
        if row is None:
            raise SlurmPlanningError("SLURM submission is not durable")
        return _submission_from_json(str(row[0]))

    def _record_outcome(
        self,
        operation_id: str,
        state: ReadyStageState,
        *,
        job_id: str | None = None,
        cluster: str | None = None,
        evidence: str | None = None,
        bootstrap_association: bool = False,
        conflicting_handles: Sequence[tuple[str, str | None]] = (),
        accounting_identity: SlurmAccountingIdentity | None = None,
    ) -> SlurmReadyStageSubmission:
        """Record one closed outcome without regressing stronger concurrent facts."""

        if state not in {
            ReadyStageState.ACCEPTED,
            ReadyStageState.REJECTED,
            ReadyStageState.UNKNOWN,
            ReadyStageState.CONFLICT,
        }:
            raise SlurmPlanningError("ready-stage call outcome is invalid")
        with self._transaction() as conn:
            row = conn.execute(
                f"SELECT value_json FROM {_SUBMISSION_TABLE} WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
            if row is None:
                raise SlurmPlanningError("SLURM submission is not durable")
            current = _submission_from_json(str(row[0]))
            if current.state is ReadyStageState.CONFLICT:
                return current
            if current.state is ReadyStageState.REJECTED:
                if bootstrap_association:
                    raise SlurmPlanningError(
                        "SLURM bootstrap cannot associate a rejected submission"
                    )
                return current
            if current.state is ReadyStageState.ACCEPTED:
                if state is ReadyStageState.CONFLICT:
                    handles = tuple(
                        sorted(
                            {
                                *conflicting_handles,
                                (cast(str, current.job_id), current.cluster),
                            },
                            key=lambda item: (item[0], item[1] or ""),
                        )
                    )
                    value = replace(
                        current,
                        state=ReadyStageState.CONFLICT,
                        job_id=None,
                        cluster=None,
                        evidence=evidence,
                        conflicting_handles=handles,
                        accounting_identity=None,
                    )
                elif state is ReadyStageState.ACCEPTED:
                    if current.job_id != job_id or current.cluster != cluster:
                        value = replace(
                            current,
                            state=ReadyStageState.CONFLICT,
                            job_id=None,
                            cluster=None,
                            evidence="slurm_bootstrap_handle_conflict",
                            conflicting_handles=(
                                (cast(str, current.job_id), current.cluster),
                                (cast(str, job_id), cluster),
                            ),
                            accounting_identity=None,
                        )
                    else:
                        if accounting_identity is None or current.accounting_identity == accounting_identity:
                            return current
                        if current.accounting_identity is not None:
                            raise SlurmPlanningError("SLURM accounting identity changed concurrently")
                        value = replace(current, accounting_identity=accounting_identity, evidence=evidence)
                else:
                    # An exact accepted handle is stronger than a late unknown or
                    # rejection classification from the original call path.
                    return current
            else:
                if current.state not in {
                    ReadyStageState.SUBMITTING,
                    ReadyStageState.UNKNOWN,
                }:
                    raise SlurmPlanningError(
                        "SLURM call outcome cannot update this submission"
                    )
                value = replace(
                    current,
                    state=state,
                    job_id=job_id,
                    cluster=cluster,
                    evidence=evidence,
                    conflicting_handles=(
                        tuple(conflicting_handles)
                        if state is ReadyStageState.CONFLICT
                        else ()
                    ),
                    accounting_identity=accounting_identity,
                )
            conn.execute(
                f"UPDATE {_SUBMISSION_TABLE} SET state = ?, value_json = ? "
                "WHERE operation_id = ?",
                (value.state.value, _submission_json(value), operation_id),
            )
        return value

    def _record_cancel(
        self,
        operation_id: str,
        *,
        expected_job_id: str,
        requested: bool,
        evidence: str,
    ) -> SlurmReadyStageSubmission:
        with self._transaction() as conn:
            row = conn.execute(
                f"SELECT value_json FROM {_SUBMISSION_TABLE} WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
            if row is None:
                raise SlurmPlanningError("SLURM submission is not durable")
            current = _submission_from_json(str(row[0]))
            if current.job_id != expected_job_id:
                raise SlurmPlanningError("SLURM cancel handle changed concurrently")
            value = replace(
                current,
                cancel_requested=current.cancel_requested or requested,
                evidence=evidence,
            )
            conn.execute(
                f"UPDATE {_SUBMISSION_TABLE} SET state = ?, value_json = ? "
                "WHERE operation_id = ?",
                (
                    value.state.value,
                    _submission_json(value),
                    operation_id,
                ),
            )
        return value

    def _record_observation(
        self,
        operation_id: str,
        *,
        expected_job_id: str,
        scheduler_state: str | None,
        scheduler_source: str,
        observed_at: str,
        accounting_identity: SlurmAccountingIdentity | None = None,
        evidence: str | None = None,
    ) -> SlurmReadyStageSubmission:
        with self._transaction() as conn:
            row = conn.execute(
                f"SELECT value_json FROM {_SUBMISSION_TABLE} WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
            if row is None:
                raise SlurmPlanningError("SLURM submission is not durable")
            current = _submission_from_json(str(row[0]))
            if current.job_id != expected_job_id:
                raise SlurmPlanningError(
                    "SLURM observation handle changed concurrently"
                )
            if accounting_identity is not None and current.accounting_identity not in {None, accounting_identity}:
                raise SlurmPlanningError("SLURM accounting identity changed concurrently")
            value = replace(
                current,
                scheduler_state=scheduler_state,
                scheduler_source=scheduler_source,
                scheduler_observed_at=observed_at,
                accounting_identity=current.accounting_identity or accounting_identity,
                evidence=current.evidence if evidence is None else evidence,
            )
            conn.execute(
                f"UPDATE {_SUBMISSION_TABLE} SET state = ?, value_json = ? "
                "WHERE operation_id = ?",
                (value.state.value, _submission_json(value), operation_id),
            )
        return value

    def _connect(self, *, require_existing: bool = False) -> sqlite3.Connection:
        if self._sqlite_policy is not None:
            connect = connect_existing if require_existing else initialize_database
            return connect(self.path, policy=self._sqlite_policy, isolation_level="")
        if require_existing:
            return sqlite3.connect(f"{self.path.resolve().as_uri()}?mode=rw", uri=True)
        return sqlite3.connect(self.path)

    def _transaction(self) -> "_SQLiteTransaction":
        return _SQLiteTransaction(self.path, sqlite_policy=self._sqlite_policy)


class _SQLiteTransaction:
    def __init__(self, path: Path, *, sqlite_policy: SQLitePolicy | None = None) -> None:
        self.path = path
        self._sqlite_policy = sqlite_policy
        self.conn: sqlite3.Connection | None = None

    def __enter__(self) -> sqlite3.Connection:
        self.conn = (
            sqlite3.connect(self.path) if self._sqlite_policy is None else
            connect_existing(self.path, policy=self._sqlite_policy, isolation_level="")
        )
        try:
            self.conn.execute("BEGIN IMMEDIATE")
        except BaseException:
            self.conn.close()
            raise
        return self.conn

    def __exit__(self, exc_type, exc, traceback) -> None:
        assert self.conn is not None
        try:
            if exc_type is None:
                self.conn.commit()
            else:
                self.conn.rollback()
        finally:
            self.conn.close()


def operation_marker(operation_id: str) -> str:
    _safe_text(operation_id)
    allowed = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_.:@+"
    if any(char not in allowed for char in operation_id):
        raise SlurmPlanningError("ready-stage operation marker is invalid")
    marker = _OPERATION_MARKER_PREFIX + operation_id
    if len(marker) > 120:
        raise SlurmPlanningError("ready-stage operation marker is too long")
    return marker


def _operation_matches(
    *,
    marker: str,
    cluster: str | None,
    live: SlurmCommandResult,
    retained: SlurmCommandResult,
) -> set[tuple[str, str | None]]:
    matches: set[tuple[str, str | None]] = set()
    for raw in live.stdout.splitlines():
        line = raw.strip()
        if not line:
            continue
        fields = line.split("|")
        if len(fields) != 2:
            raise SlurmPlanningError("live operation discovery row is malformed")
        job_id, comment = fields
        if comment == marker:
            _job_id(job_id)
            matches.add((job_id, cluster))
    for raw in retained.stdout.splitlines():
        line = raw.strip().removesuffix("|")
        if not line:
            continue
        fields = line.split("|")
        if len(fields) != 3:
            raise SlurmPlanningError("accounted operation discovery row is malformed")
        job_id, comment, row_cluster = fields
        if comment == marker:
            _job_id(job_id)
            resolved_cluster = row_cluster or cluster
            if cluster is not None and resolved_cluster != cluster:
                continue
            matches.add((job_id, resolved_cluster))
    normalized: set[tuple[str, str | None]] = set()
    by_job_id: dict[str, set[str | None]] = {}
    for job_id, row_cluster in matches:
        by_job_id.setdefault(job_id, set()).add(row_cluster)
    for job_id, clusters in by_job_id.items():
        concrete = {item for item in clusters if item is not None}
        if len(concrete) == 1:
            normalized.add((job_id, next(iter(concrete))))
        elif concrete:
            normalized.update((job_id, item) for item in concrete)
        else:
            normalized.add((job_id, None))
    return normalized


def _exact_scheduler_state(
    result: SlurmCommandResult, *, job_id: str, source: str
) -> str | None:
    matches: list[str] = []
    for raw in result.stdout.splitlines():
        line = raw.strip().removesuffix("|")
        if not line:
            continue
        fields = line.split("|")
        if len(fields) != 3:
            raise SlurmPlanningError("scheduler observation row is malformed")
        row_job_id, raw_state, _detail = fields
        if row_job_id != job_id:
            continue
        state = raw_state.strip().upper().split(maxsplit=1)[0].removesuffix("+")
        if not state or any(not (char.isalnum() or char == "_") for char in state):
            raise SlurmPlanningError("scheduler observation state is malformed")
        matches.append(state)
    if len(matches) > 1 or len(set(matches)) > 1:
        raise SlurmPlanningError("scheduler observation identity is ambiguous")
    if source not in {"squeue", "sacct"}:
        raise SlurmPlanningError("scheduler observation source is invalid")
    return None if not matches else matches[0]


def _sorted_handles(
    values: Iterable[tuple[str, str | None]],
) -> tuple[tuple[str, str | None], ...]:
    return tuple(sorted(set(values), key=lambda item: (item[0], item[1] or ""))[:16])


def _submission_json(value: SlurmReadyStageSubmission) -> str:
    return json.dumps(
        value.to_dict(), sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def _submission_from_json(value: str) -> SlurmReadyStageSubmission:
    parsed = json.loads(value)
    return SlurmReadyStageSubmission.from_dict(parsed)


def _mapping(value: object, path: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping) or any(not isinstance(key, str) for key in value):
        raise SlurmPlanningError(f"{path} must be a string-keyed mapping")
    return cast(Mapping[str, object], value)


def _plain_mapping(value: object, path: str) -> Mapping[str, PlainData]:
    try:
        normalized = freeze_plain_data(value, path=path)
    except Exception as exc:
        raise SlurmPlanningError(f"{path} must be plain data") from exc
    thawed = thaw_plain_data(normalized, path=path)
    if not isinstance(thawed, Mapping):
        raise SlurmPlanningError(f"{path} must be a mapping")
    return cast(Mapping[str, PlainData], dict(thawed))


def _validate_ready_stage_container_delivery(
    container: ContainerOptions,
    provider: SlurmJobPrivateFileProvider,
) -> None:
    """Require the selected SIF to retain the fixed bootstrap's inputs."""

    environment = cast(ContainerEnvironment, container.environment)
    if _SLURM_BOOTSTRAP_CONFIG_ENV in environment.variables:
        raise SlurmPlanningError(
            "ready-stage container cannot persist the bootstrap config value"
        )
    if _SLURM_BOOTSTRAP_CONFIG_ENV not in environment.required_host_variables:
        raise SlurmPlanningError(
            "ready-stage container must require the bootstrap config environment"
        )
    mounts = cast(tuple[ContainerMount, ...], container.mounts)
    capability_path = Path(provider.fixed_path)
    if not any(
        _mount_exposes(mount, capability_path)
        and mount.mode is ContainerMountMode.READ_WRITE
        for mount in mounts
    ):
        raise SlurmPlanningError(
            "ready-stage container must provide a writable capability path"
        )


def _container_command_options(container: ContainerOptions) -> ContainerOptions:
    """Leave bootstrap's protected runtime value to the job-side outer boundary."""

    environment = cast(ContainerEnvironment, container.environment)
    return replace(
        container,
        environment=replace(
            environment,
            required_host_variables=tuple(
                name
                for name in environment.required_host_variables
                if name != _SLURM_BOOTSTRAP_CONFIG_ENV
            ),
        ),
    )


def _ready_stage_requested_gpu_count(resources: ResourceRequest) -> int:
    """Return the validated outer Slurm GPU request for job-side admission."""

    entry = resources.entries.get("gpu")
    if entry is None:
        return 0
    amount = entry.amount
    if isinstance(amount, bool) or not isinstance(amount, int) or amount < 0:
        raise SlurmPlanningError("ready-stage GPU resource amount is invalid")
    return amount


def _redact_ready_container_metadata(
    metadata: Mapping[str, PlainData],
) -> dict[str, PlainData]:
    """Use the public execution view for durable ready container receipts."""
    from loom.pipeline.execution.models import redact_executor_metadata

    return redact_executor_metadata(metadata, public=True)


def _mount_exposes(mount: ContainerMount, path: Path) -> bool:
    """Whether one mount exposes a same-path bootstrap file in the container."""

    source = Path(mount.source)
    target = Path(mount.target)
    try:
        relative = path.relative_to(source)
    except ValueError:
        return False
    return target / relative == path


def _job_id(value: object) -> str:
    if not isinstance(value, str) or not value.isdigit():
        raise SlurmPlanningError("ready-stage scheduler job ID is invalid")
    return value


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _safe_text(value: object, *, allow_uri: bool = False) -> str:
    if not isinstance(value, str) or not value or len(value) > 1024:
        raise SlurmPlanningError("SLURM ready-stage identity is invalid")
    if any(ord(char) < 32 for char in value):
        raise SlurmPlanningError("SLURM ready-stage identity is invalid")
    if not allow_uri and any(char.isspace() for char in value):
        raise SlurmPlanningError("SLURM ready-stage identity is invalid")
    return value


def _shell_quote(value: str) -> str:
    return "'" + value.replace("'", "'\\''") + "'"


__all__ = [
    "READY_STAGE_REQUEST_SCHEMA_VERSION",
    "READY_STAGE_SUBMISSION_SCHEMA_VERSION",
    "SlurmContainmentReceipt",
    "ReadyStageState",
    "SQLiteReadyStageSubmissions",
    "SlurmReadyStageProfile",
    "SlurmReadyStageRequest",
    "SlurmReadyStageSubmission",
    "resolve_slurm_containment",
    "map_ready_stage",
    "operation_marker",
]
