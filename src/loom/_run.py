"""Shared availability, native run acceptance, observation and cleanup composition."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
import json
import math
from pathlib import Path, PurePosixPath
import sqlite3
import time
from typing import cast
from uuid import uuid4

from loom._proc_stat import read_process_stat
from loom.coordinator import CoordinatorClientError, RunObservation, RunRequest
from loom.deployment import AvailableDeployment, DeploymentSelection, ensure_available, load_deployment
from loom.queue.errors import QueueConfigError, QueueError
from loom.queue._coordinator_control import control_error
from loom.queue.local_daemon import LocalDaemonAdmissionDetail, LocalDaemonAdmissionState
from loom.serialization import PlainData


@dataclass(frozen=True)
class RunOutcome:
    """Native run facts and separate per-role cleanup evidence.

    Detached or timed-out callers keep accepted identities. Cleanup never changes
    authority results and never cancels another run or kills an unresolved worker.
    """

    observation: RunObservation
    cleanup: Mapping[str, PlainData]

    def to_dict(self) -> dict[str, PlainData]:
        return {**self.observation.to_dict(), "cleanup": dict(self.cleanup)}


def _process_receipt(root: Path) -> tuple[str, dict[str, PlainData]]:
    with sqlite3.connect(
        f"{(root / 'control.sqlite').as_uri()}?mode=ro", uri=True
    ) as conn:
        rows = dict(
            conn.execute(
                "SELECT key,value FROM root_metadata WHERE key IN ('service_lifetime', 'service_process')"
            )
        )
    if rows.get("service_lifetime") != "run":
        return "persistent/borrowed", {}
    value = json.loads(rows.get("service_process", "{}"))
    if value.get("stopped"):
        try:
            current = read_process_stat(value["pid"])
            alive = current.start_ticks == value["started"] and current.state != "Z"
        except FileNotFoundError:
            alive = False
        if not alive:
            return "stopped", value
    return "running", value


def _owned_assignments_pending(
    available: AvailableDeployment, observation: RunObservation, deadline: float
) -> bool:
    """Distinguish this invocation's release from another run's retained work.

    Terminal science can precede assignment release. Read only the target and
    its preparation admission; global retention alone cannot distinguish them.
    These observations never authorize service shutdown.
    """
    admission_ids = []
    if observation.admission is not None:
        admission_ids.append(observation.admission.admission_id)
    if observation.operation is not None and isinstance(observation.operation.result, Mapping):
        preparation_id = observation.operation.result.get("preparation_admission_id")
        if isinstance(preparation_id, str) and preparation_id not in admission_ids:
            admission_ids.append(preparation_id)
    for admission_id in admission_ids:
        detail = cast(LocalDaemonAdmissionDetail, available.client._native_call(
            "admission", {"admission_id": admission_id}, available.connection_id,
            deadline=deadline,
        ))
        if detail.owners.get("remote_release_pending") is True:
            return True
        for name in ("assignment", "slurm"):
            owner = detail.owners.get(name)
            if not isinstance(owner, Mapping) or owner.get("availability") != "available":
                return True  # Unavailable release evidence stays bounded by cleanup's deadline.
            rows = owner.get("assignments", ())
            if any(isinstance(row, Mapping) and row.get("state") != "released"
                   for row in cast(tuple[PlainData, ...], rows)):
                return True
        agent = detail.owners.get("execution")
        if isinstance(agent, Mapping) and agent.get("availability") == "available":
            if any(isinstance(row, Mapping) and row.get("state") not in {
                "declined", "providers_released", "released",
            } for row in cast(tuple[PlainData, ...], agent.get("journal", ()))):
                return True
    return False


def _cleanup_step(
    available: AvailableDeployment, observation: RunObservation, deadline: float
) -> dict[str, PlainData] | None:
    roles = available.roles
    result: dict[str, PlainData] = {}
    if "coordinator" not in roles:
        result["coordinator"] = {"state": "persistent/borrowed"}
    pending = False
    retained = None
    blocked = None
    own_pending = True
    try:
        projection = available.client._native_call(
            "service_lifetime", {}, available.connection_id, deadline=deadline
        )
        retained, blocked = projection["retained"], projection["cleanup_blocked"]
        if retained and blocked is None and any(
            role["identity"]["lifetime"] == "run" for role in roles.values()
        ):
            own_pending = _owned_assignments_pending(available, observation, deadline)
            if not own_pending:
                # Our last release may have cleared the earlier global sample while
                # reading the admissions. Only a later retained sample identifies other work.
                retained = None
                projection = available.client._native_call(
                    "service_lifetime", {}, available.connection_id, deadline=deadline
                )
                retained, blocked = projection["retained"], projection["cleanup_blocked"]
    except CoordinatorClientError:
        pass
    for name, role in roles.items():
        root = Path(role["identity"]["root"])
        if name == "coordinator":
            root /= "coordinator"
        try:
            state, evidence = _process_receipt(root)
        except (OSError, sqlite3.Error, ValueError) as exc:
            state, evidence = "cleanup-blocked", {"diagnostic": str(exc)}
        if state == "running":
            if blocked is not None:
                state = "cleanup-blocked"
                evidence = {**evidence, "diagnostic": blocked}
            elif retained and not own_pending:
                state = "retained-for-other-work"
            elif time.monotonic() >= deadline:
                state = "cleanup-blocked"
            else:
                pending = True
        result[name] = cast(PlainData, {"state": state, "evidence": evidence})
    return None if pending else result


def _cleanup(
    available: AvailableDeployment, observation: RunObservation, deadline: float
) -> dict[str, PlainData]:
    while True:
        result = _cleanup_step(available, observation, deadline)
        if result is not None:
            return result
        time.sleep(min(0.05, max(0, deadline - time.monotonic())))


def _validate_run_arguments(
    request: RunRequest,
    *,
    wait: bool,
    timeout_seconds: float | None,
) -> None:
    """Validate call arguments before deployment IO or an identity receipt."""
    if not isinstance(request, RunRequest) or not isinstance(wait, bool):
        raise QueueConfigError("run request/wait is invalid")
    if timeout_seconds is not None and (
        type(timeout_seconds) not in (int, float)
        or not math.isfinite(timeout_seconds)
        or timeout_seconds < 0
    ):
        raise QueueConfigError("run timeout is invalid")


def _validate_run_selection(request: RunRequest, selection: DeploymentSelection) -> None:
    """Validate the selected source closure before availability or a receipt."""
    preparation = request.preparation
    source = preparation.source
    selected = selection.source
    captured_source = (
        preparation.execution is not None
        and source.mode == selected.mode
        and source.root == selected.root
        and PurePosixPath(source.path).is_relative_to(selected.path)
        and all(
            any(PurePosixPath(item).is_relative_to(parent) for parent in selected.include)
            for item in source.include
        )
    )
    if (
        (source != selected and not captured_source)
        or preparation.preparation_profile != selection.preparation_profile
    ):
        raise QueueConfigError("run preparation conflicts with deployment selection")
    for path in (preparation.config_path, *preparation.overlays):
        if not any(
            include == "." or path == include or path.startswith(include + "/")
            for include in source.include
        ):
            raise QueueConfigError(
                "experiment path is outside the preparation source closure"
            )


def _start_exact(
    available: AvailableDeployment, request: RunRequest, *,
    deadline: float, expected_coordinator_id: str | None,
) -> RunObservation:
    """Submit against the bound owner and capture its first durable response."""
    available.client._guard("start_run", {"request": request.to_dict()}, expected_coordinator_id)
    operation = available.client._native_call(
        "start_run",
        {"request": request.to_dict()},
        available.connection_id,
        deadline=deadline,
    )
    return RunObservation(
        request.preparation.operation_id, operation, None, None, available.description
    )


def _run_outcome(
    available: AvailableDeployment, observation: RunObservation, *,
    wait: bool, deadline: float | None,
) -> RunOutcome:
    """Project the observed result and per-role cleanup after releasing the attachment."""
    terminal = (
        observation.operation is not None
        and observation.operation.state in {"failed", "cancelled", "conflict"}
    )
    terminal = terminal or (
        observation.admission is not None
        and observation.admission.state
        in {
            LocalDaemonAdmissionState.SUCCEEDED,
            LocalDaemonAdmissionState.FAILED,
            LocalDaemonAdmissionState.CANCELLED,
        }
    )
    if wait and terminal:
        cleanup_deadline = min(
            time.monotonic() + available.selection.startup_seconds,
            deadline if deadline is not None else math.inf,
        )
        cleanup = _cleanup(available, observation, cleanup_deadline)
    else:
        cleanup = {
            name: {
                "state": "persistent/borrowed"
                if role["identity"]["lifetime"] == "persistent"
                else "retained-for-other-work"
            }
            for name, role in available.roles.items()
        }
        cleanup.setdefault("coordinator", {"state": "persistent/borrowed"})
        if (
            observation.admission is not None
            and observation.admission.state == LocalDaemonAdmissionState.BLOCKED
        ):
            for role in cleanup.values():
                if role["state"] != "persistent/borrowed":
                    role["state"] = "cleanup-blocked"
    return _role_outcome(available, observation, cast(Mapping[str, PlainData], cleanup))


def _role_outcome(
    available: AvailableDeployment, observation: RunObservation, cleanup: Mapping[str, PlainData],
) -> RunOutcome:
    coordinator = available.roles.get("coordinator")
    if coordinator is not None and "agent" in coordinator["ids"]:
        cleanup = {**cleanup, "agent": {
            "state": cast(dict[str, PlainData], cleanup["coordinator"])["state"],
            "cohosted_with": "coordinator",
            "service_id": coordinator["ids"]["agent"],
        }}
    return RunOutcome(observation, cast(Mapping[str, PlainData], cleanup))


def run(
    request: RunRequest,
    *,
    deployment: str | Path,
    wait: bool = True,
    timeout_seconds: float | None = None,
    _deadline: float | None = None,
    expected_coordinator_id: str | None = None,
    _on_owner: Callable[[str], None] | None = None,
    _recover_accepted: bool | None = None,
) -> RunOutcome:
    """Start/reuse selected roles and accept exactly the supplied native intent.

    Startup and dispatch share the caller deadline and the deployment startup
    limit. Observation timeout/interrupt detaches; cancellation is always explicit.
    Config and overlays must be in the selected project-relative source closure.
    Adapters may pass their existing absolute deadline and an additional owner
    guard; capacity acquisition never resets that deadline.
    """
    _validate_run_arguments(request, wait=wait, timeout_seconds=timeout_seconds)
    deadline = None if timeout_seconds is None else time.monotonic() + timeout_seconds
    if _deadline is not None:
        deadline = min(deadline if deadline is not None else math.inf, _deadline)
    selection = load_deployment(deployment)
    _validate_run_selection(request, selection)
    preparation = request.preparation
    startup_deadline = min(
        time.monotonic() + selection.startup_seconds,
        deadline if deadline is not None else math.inf,
    )
    try:
        available = ensure_available(
            selection, attachment_id=preparation.operation_id, deadline=startup_deadline,
            expected_coordinator_id=expected_coordinator_id,
        )
    except CoordinatorClientError as exc:
        raise CoordinatorClientError(
            exc.code, boundary=exc.boundary, operation="start_run",
            ids={**exc.ids, **control_error(exc.code, "start_run", {"request": request.to_dict()}).ids},
            evidence_refs=exc.evidence_refs, mutation_outcome="not_applied",
        ) from exc
    release_deadline = deadline
    try:
        owner = available.connection_id
        if expected_coordinator_id is not None and owner != expected_coordinator_id:
            raise control_error("conflict", "start_run", {"request": request.to_dict()})
        if _on_owner is not None:
            _on_owner(owner)
        if _recover_accepted is None:
            observation = _start_exact(
                available, request, deadline=startup_deadline, expected_coordinator_id=owner,
            )
        else:
            # A retained intent can precede the first send. Only a precise
            # missing-operation reply can authorize its original exact send.
            try:
                observation = available.client.observe_run(
                    preparation.operation_id, wait=False,
                    timeout_seconds=max(0.0, startup_deadline - time.monotonic()),
                    expected_coordinator_id=owner,
                )
            except CoordinatorClientError as exc:
                if (
                    _recover_accepted
                    or exc.code != "not_found"
                    or exc.operation != "operation"
                    or exc.ids.get("operation_id") != preparation.operation_id
                ):
                    raise
                observation = _start_exact(
                    available, request, deadline=startup_deadline, expected_coordinator_id=owner,
                )
        operation = observation.operation
        observation_deadline = deadline
        if selection.wait_seconds is not None:
            observation_deadline = min(
                time.monotonic() + selection.wait_seconds,
                deadline if deadline is not None else math.inf,
            )
        if wait:
            release_deadline = observation_deadline
            while True:
                try:
                    timeout = (
                        None
                        if observation_deadline is None
                        else max(0, observation_deadline - time.monotonic())
                    )
                    observation = available.client.observe_run(
                        preparation.operation_id, timeout_seconds=timeout, expected_coordinator_id=owner,
                    )
                    if observation.operation is None:
                        observation = replace(observation, operation=operation)
                    break
                except (KeyboardInterrupt, EOFError):
                    break
                except CoordinatorClientError as exc:
                    if exc.code == "deadline_exceeded":
                        break
                    if exc.code != "unavailable":
                        raise
                    if (
                        observation_deadline is not None
                        and time.monotonic() >= observation_deadline
                    ):
                        break
                    # Reopen the same bound owners to read completed native facts;
                    # observation recovery never sends a new run request.
                    available.client.close()
                    try:
                        available = ensure_available(
                            selection,
                            attachment_id="observe-" + uuid4().hex,
                            deadline=observation_deadline, expected_coordinator_id=owner,
                        )
                        if available.connection_id != owner:
                            raise control_error("conflict", "observe_run", {"operation_id": preparation.operation_id})
                    except CoordinatorClientError as reopen_error:
                        if reopen_error.code in {"unavailable", "deadline_exceeded"}:
                            break
                        raise
        try:
            available.release(release_deadline)
        except QueueError:
            pass
        return _run_outcome(available, observation, wait=wait, deadline=deadline)
    finally:
        try:
            available.release(release_deadline)
        except QueueError:
            pass
        available.client.close()
