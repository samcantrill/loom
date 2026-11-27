"""Shared payload publication for native resident and Slurm assignments."""

from __future__ import annotations

from ._phase_timing import phase

from collections.abc import Mapping
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, cast

from loom.artifacts import ArtifactRef
from loom.io.uris import uri_to_path
from loom.pipeline.stores.atomic import atomic_write_bytes
from loom.pipeline.stores.errors import ArtifactStoreError
from loom.pipeline.stores.shared_artifacts import (
    SHARED_PUBLICATION,
    RECEIPT,
    binding,
    budgets,
    admits_budgets,
    check_budget,
    contained,
    encoded,
    file_identity,
    inventory,
    read_receipt,
    receipt_bytes,
    resolve_binding,
    publication_policy,
    publication_configuration,
    TRUSTED_SHARED_STORAGE,
)
from loom.serialization import PlainData
from .errors import QueueConflictError, QueueServiceError
from .shared_execution import assignment_scope

if TYPE_CHECKING:
    from loom.pipeline.execution.models import StageWorkerResult
    from ._remote_stage_execution import (
        _ResidentAssignmentBundle,
        _ResidentAssignmentWorkspace,
        _RemoteArtifact,
        _RemoteOutputArtifact,
        _RemoteExecutionReport,
    )
    from .slurm_ready_stage import SlurmStageDelivery, SlurmBootstrapWorkspace

    PublicationRequest = _ResidentAssignmentBundle | SlurmStageDelivery
    PublicationWorkspace = _ResidentAssignmentWorkspace | SlurmBootstrapWorkspace

CAPABILITY = "shared-artifact-publication-v1"
TRUSTED_CAPABILITY = "trusted-shared-artifact-publication-v1"


def selected(
    request: PublicationRequest,
) -> tuple[str, Mapping[str, PlainData]] | None:
    scope = assignment_scope(request.fingerprint)
    if scope is None:
        return None
    roots = cast(Mapping[str, Mapping[str, PlainData]], scope["roots"])
    matches = [
        (alias, facts) for alias, facts in roots.items() if "publication" in facts
    ]
    return None if not matches else matches[0]


def identity(
    request: PublicationRequest, *, agent_id: str, fence: str
) -> dict[str, PlainData]:
    return {
        "assignment_id": request.assignment_id,
        "attempt_id": request.attempt_id,
        "stage_name": request.stage_name,
        "attempt": request.attempt,
        "agent_id": agent_id,
        "fence": fence,
    }


def publication_id(identity: Mapping[str, PlainData]) -> str:
    return hashlib.sha256(encoded(identity)).hexdigest()


def staging_relative(request: PublicationRequest, agent_id: str) -> str:
    # Hash only path components whose native identities can contain punctuation.
    machine = hashlib.sha256(agent_id.encode()).hexdigest()
    return f"loom-work/{machine}/{request.assignment_id}/{request.attempt_id}/artifacts/{request.stage_name}"


def attempt_relative(request: PublicationRequest, agent_id: str) -> str:
    """Project the exact assignment attempt owning publication and recovery."""
    return str(PurePosixPath(staging_relative(request, agent_id)).parent.parent)


def staging_tree(
    request: PublicationRequest,
    roots: Mapping[str, PlainData],
    agent_id: str,
    *,
    create: bool = False,
) -> Path:
    selection = selected(request)
    if selection is None:
        raise QueueServiceError("assignment has no shared publication policy")
    alias, facts = selection
    root = cast(Mapping[str, PlainData], roots[alias])
    if not admits_budgets(root.get("publication"), facts["publication"]) or root["access"] != "rw":
        raise QueueConflictError("shared publication policy conflicts")
    base = Path(str(root["host_path"]))
    tree = contained(base, staging_relative(request, agent_id), exists=False)
    if create:
        tree.mkdir(parents=True, exist_ok=True)
    return tree


def workspace_facts(
    workspace: PublicationWorkspace,
) -> tuple[dict[str, Any], dict[str, PlainData]]:
    launch = workspace.publication_binding()
    return launch, identity(
        workspace.request(),
        agent_id=launch["agent_id"],
        fence=launch["execution_fence"],
    )


def worker_artifact_root(
    workspace: PublicationWorkspace, *, container: bool = False
) -> Path | None:
    request = workspace.request()
    if selected(request) is None:
        return None
    launch, owner = workspace_facts(workspace)
    from .shared_execution import execution_roots

    roots = execution_roots(launch["profile"]["shared_roots"], container=container)
    tree = staging_tree(request, roots, launch["agent_id"], create=True)
    marker = tree / RECEIPT
    if not marker.exists():
        atomic_write_bytes(marker, encoded({"schema_version": 1, "identity": owner}))
    return tree.parent


EXECUTION_LOGS = "loom.execution_logs"
RECOVERY_COMPLETE = "loom.recovery_complete"


def _retain_execution_logs(workspace: Any, result: Any, tree: Path, *, sealed: bool) -> dict[str, str]:
    """Retain settled native log streams in the existing output publication.

    The managed worker invokes retention only after process-group containment.
    No arbitrary paths from application output metadata are used as log sources.
    """
    if not any(RECOVERY_COMPLETE in ref.metadata for ref in result.outputs.values()):
        return {}
    import shutil
    from loom.pipeline.stores.atomic import unique_temp_path, replace_file

    logs = {}
    for stream in ("stdout", "stderr", "traceback"):
        relative = f"_loom/logs/{stream}.log"
        source = workspace.root / "logs" / f"{stream}.log"
        destination = contained(tree, relative, exists=False)
        if sealed:
            if stream == "traceback" and not destination.exists():
                continue
            contained(tree, relative)
        else:
            if stream == "traceback" and not source.exists():
                continue
            source = contained(workspace.root, f"logs/{stream}.log")
            if destination.exists():
                if file_identity(source) != file_identity(destination):
                    raise QueueConflictError("settled execution log replay conflicts")
            else:
                temporary = unique_temp_path(destination)
                try:
                    with os.fdopen(os.open(source, os.O_RDONLY | os.O_NOFOLLOW), "rb") as reader:
                        with temporary.open("xb") as writer:
                            shutil.copyfileobj(reader, writer, length=1024 * 1024)
                            writer.flush()
                            os.fsync(writer.fileno())
                    replace_file(temporary, destination)
                finally:
                    temporary.unlink(missing_ok=True)
        logs[stream] = relative
    return logs


def retain(
    workspace: PublicationWorkspace, result: StageWorkerResult
) -> list[_RemoteOutputArtifact]:
    try:
        from ._remote_stage_execution import _RemoteOutputArtifact

        request = workspace.request()
        selection = selected(request)
        assert selection is not None
        alias, facts = selection
        limits = budgets(facts["publication"])
        trusted = publication_policy(facts["publication"]) == TRUSTED_SHARED_STORAGE
        launch, owner = workspace_facts(workspace)
        roots = launch["profile"]["shared_roots"]
        tree = staging_tree(request, roots, launch["agent_id"])
        pub_id = publication_id(owner)
        final_relative = f"loom-artifacts/{pub_id}"
        final = contained(Path(roots[alias]["host_path"]), final_relative, exists=False)
        # Publication is authoritative after rename. Older container supervisors
        # can recreate an empty staging mount while decoding a retained launch.
        # Still verify the final primary bytes and complete receipt below.
        available = final if final.exists() else tree
        logs = _retain_execution_logs(workspace, result, available, sealed=available == final)
        if trusted:
            # Declared primaries and logs enter the receipt. Companion files
            # remain producer-owned; no recursive discovery or verification.
            members_by_path = {}
            for ref in result.outputs.values():
                source = uri_to_path(ref.uri)
                if not source.resolve().is_relative_to(tree.resolve()) and roots[alias]["container_path"] is not None:
                    source = Path(roots[alias]["host_path"]) / source.relative_to(roots[alias]["container_path"])
                relative = source.resolve().relative_to(tree.resolve()).as_posix()
                primary = contained(available, relative)
                if ref.checksum is not None and ref.checksum.startswith("sha256:"):
                    size, digest = primary.stat().st_size, ref.checksum.removeprefix("sha256:")
                else:
                    # Create a primary identity when the producer supplied none;
                    # this never inventories or hashes companion payloads.
                    size, digest = file_identity(primary)
                members_by_path[relative] = {"path": relative, "size_bytes": size, "digest": digest}
            # Logs are a small declared set, not a payload tree inventory.
            for relative in logs.values():
                size, digest = file_identity(contained(available, relative))
                members_by_path[relative] = {"path": relative, "size_bytes": size, "digest": digest}
            members = sorted(members_by_path.values(), key=lambda item: item["path"])
        else:
            with phase("publication_inventory_hash", operation_id=request.assignment_id) as evidence:
                evidence["publication_id"] = pub_id
                members = inventory(available, limits)
                evidence["member_count"] = len(members)
                evidence["payload_bytes"] = sum(cast(int, member["size_bytes"]) for member in members)
        indexed = {str(member["path"]): member for member in members}
        outputs = {}
        for name, ref in result.outputs.items():
            source = uri_to_path(ref.uri)
            if (
                not source.resolve().is_relative_to(tree.resolve())
                and roots[alias]["container_path"] is not None
            ):
                source = Path(roots[alias]["host_path"]) / source.relative_to(
                    roots[alias]["container_path"]
                )
            relative = source.resolve().relative_to(tree.resolve()).as_posix()
            member = indexed.get(relative)
            if member is None or (
                ref.checksum is not None
                and ref.checksum != "sha256:" + str(member["digest"])
            ):
                raise QueueConflictError("shared primary output integrity conflicts")
            from ._preparation_report_transfer import native_role
            if native_role(request.fingerprint):
                from loom.preparation import load_preparation_report
                with phase("preparation_semantic_decode", operation_id=request.assignment_id):
                    load_preparation_report(ref, available / relative)
            outputs[name] = relative
        receipt = {
            "schema_version": 2 if trusted else 1,
            "publication_id": pub_id,
            "identity": owner,
            "members": members,
            "outputs": outputs,
        }
        data = encoded(receipt)
        check_budget("max_manifest_bytes", limits["max_manifest_bytes"], len(data))
        receipt_path = available / RECEIPT
        if receipt_path.exists():
            prior = receipt_bytes(receipt_path, limits["max_manifest_bytes"])
            if (
                prior == encoded({"schema_version": 1, "identity": owner})
                and available == tree
            ):
                atomic_write_bytes(receipt_path, data)
            elif prior != data:
                raise QueueConflictError("shared publication replay conflicts")
        elif available == tree:
            atomic_write_bytes(receipt_path, data)
        else:
            raise QueueConflictError("shared publication receipt is missing")
        descriptors = []
        for name, ref in sorted(result.outputs.items()):
            primary = outputs[name]
            member = indexed[primary]
            reference: dict[str, PlainData] = {
                "schema_version": 2 if trusted else 1,
                "root_id": alias,
                "tree": final_relative,
                "publication_id": pub_id,
                "receipt_digest": hashlib.sha256(data).hexdigest(),
                "primary": primary,
                "budgets": publication_configuration(facts["publication"]),
            }
            descriptors.append(
                _RemoteOutputArtifact(
                    transfer_id="shared-"
                    + hashlib.sha256((pub_id + "\0" + name).encode()).hexdigest(),
                    logical_name=name,
                    digest=str(member["digest"]),
                    size_bytes=cast(int, member["size_bytes"]),
                    artifact_id=ref.artifact_id,
                    artifact_type=ref.artifact_type,
                    codec_key=ref.codec_key,
                    artifact_schema_version=ref.schema_version,
                    fingerprint=ref.fingerprint,
                    producer_stage=ref.producer_stage,
                    created_at=ref.created_at,
                    metadata={
                        **ref.metadata, SHARED_PUBLICATION: reference,
                        **({EXECUTION_LOGS: cast(PlainData, logs)} if logs else {}),
                    },
                )
            )
        return descriptors
    except (ArtifactStoreError, OSError, ValueError) as exc:
        raise QueueConflictError(str(exc)) from exc


def prepare_publication(
    request: PublicationRequest,
    report: _RemoteExecutionReport,
    roots: Mapping[str, PlainData],
    *,
    agent_id: str,
    fence: str,
) -> PreparedPublication:
    """Verify and sync quiescent worker bytes without coordinator locks."""
    try:
        selection = selected(request)
        if selection is None:
            raise QueueConflictError("shared output was not admitted")
        alias, facts = selection
        root = cast(Mapping[str, PlainData], roots[alias])
        limits = budgets(facts["publication"])
        trusted = publication_policy(facts["publication"]) == TRUSTED_SHARED_STORAGE
        if not admits_budgets(root.get("publication"), facts["publication"]):
            raise QueueConflictError("coordinator publication policy conflicts")
        owner = identity(request, agent_id=agent_id, fence=fence)
        pub_id = publication_id(owner)
        final_relative = f"loom-artifacts/{pub_id}"
        final = contained(Path(str(root["host_path"])), final_relative, exists=False)
        staging = staging_tree(request, roots, agent_id)
        available = final if final.exists() else staging
        receipt = None
        receipt_digest = None
        outputs = {}
        for item in report.outputs:
            reference = binding(item.metadata)
            if (
                reference is None
                or reference["root_id"] != alias
                or reference["publication_id"] != pub_id
                or reference["tree"] != final_relative
                or reference["budgets"] != publication_configuration(facts["publication"])
                or reference["schema_version"] != (2 if trusted else 1)
            ):
                raise QueueConflictError("shared output publication identity conflicts")
            if receipt is None:
                with phase("publication_inventory_hash", operation_id=request.assignment_id) as evidence:
                    evidence["publication_id"] = pub_id
                    receipt = read_receipt(available, reference, limits=limits)
                    audited_members = cast(list[Mapping[str, PlainData]], receipt["members"])
                    evidence["member_count"] = len(audited_members)
                    evidence["payload_bytes"] = sum(cast(int, member["size_bytes"]) for member in audited_members)
                receipt_digest = reference["receipt_digest"]
            elif reference["receipt_digest"] != receipt_digest:
                raise QueueConflictError("shared outputs select different closures")
            if (
                receipt["identity"] != owner
                or cast(Mapping[str, PlainData], receipt["outputs"]).get(
                    item.logical_name
                )
                != reference["primary"]
            ):
                raise QueueConflictError(
                    "shared output ownership or association conflicts"
                )
            member = next(
                member
                for member in cast(list[Mapping[str, PlainData]], receipt["members"])
                if member["path"] == reference["primary"]
            )
            if (member["size_bytes"], member["digest"]) != (
                item.size_bytes,
                item.digest,
            ):
                raise QueueConflictError("shared primary output bytes conflict")
            from ._preparation_report_transfer import native_role
            if native_role(request.fingerprint):
                from loom.preparation import load_preparation_report
                path = available / str(reference["primary"])
                with phase("preparation_semantic_decode", operation_id=request.assignment_id):
                    load_preparation_report(item.local_ref(path), path)
            outputs[item.logical_name] = item.local_ref(
                final / str(reference["primary"])
            )
        if receipt is not None:
            if set(cast(Mapping[str, PlainData], receipt["outputs"])) != set(
                request.declared_outputs
            ):
                raise QueueConflictError("shared output declaration is incomplete")
            if available == staging and not trusted:
                from ._remote_stage_execution import _fsync_directory

                audited_members = cast(list[Mapping[str, PlainData]], receipt["members"])
                with phase("publication_sync", operation_id=request.assignment_id) as evidence:
                    evidence["publication_id"] = pub_id
                    evidence["member_count"] = len(audited_members)
                    evidence["payload_bytes"] = sum(cast(int, member["size_bytes"]) for member in audited_members)
                    for directory, _, files in os.walk(staging, topdown=False):
                        for name in files:
                            descriptor = os.open(
                                Path(directory) / name, os.O_RDONLY | os.O_NOFOLLOW
                            )
                            try:
                                os.fsync(descriptor)
                            finally:
                                os.close(descriptor)
                        _fsync_directory(Path(directory))
        return PreparedPublication(
            outputs, Path(str(root["host_path"])), staging, final, available,
            None if receipt is None else _publication_binding(available),
        )
    except (ArtifactStoreError, OSError, ValueError) as exc:
        raise QueueConflictError(str(exc)) from exc


@dataclass(frozen=True)
class PreparedPublication:
    """One operation's verified tree, awaiting a fresh authority check."""

    outputs: dict[str, ArtifactRef]
    root: Path
    staging: Path
    final: Path
    available: Path
    binding: tuple[tuple[int, int, int, int], ...] | None


def _publication_binding(tree: Path) -> tuple[tuple[int, int, int, int], ...]:
    # The worker is quiescent. Detect replacement of the tree or its retained
    # inventory across the verification/acceptance boundary without rehashing.
    result = []
    for path in (tree, contained(tree, RECEIPT)):
        value = path.lstat()
        result.append((value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns))
    return tuple(result)


def accept_publication(prepared: PreparedPublication) -> dict[str, ArtifactRef]:
    """Publish after reauthorization; hashing and file fsync already finished."""
    try:
        if prepared.binding is not None:
            contained(prepared.root, prepared.available.relative_to(prepared.root).as_posix())
            contained(prepared.root, prepared.final.relative_to(prepared.root).as_posix(), exists=False)
            if _publication_binding(prepared.available) != prepared.binding:
                raise QueueConflictError("shared publication binding changed during verification")
            if prepared.available == prepared.staging:
                from ._remote_stage_execution import _fsync_directory

                prepared.final.parent.mkdir(parents=True, exist_ok=True)
                # The complete nonempty tree makes an existing winner
                # nonreplaceable. Assignment serialization excludes local races.
                os.rename(prepared.staging, prepared.final)
                _fsync_directory(prepared.final.parent)
                _fsync_directory(prepared.final.parent.parent)
                _fsync_directory(prepared.staging.parent)
        return prepared.outputs
    except (ArtifactStoreError, OSError, ValueError) as exc:
        raise QueueConflictError(str(exc)) from exc


def publish(
    request: PublicationRequest,
    report: _RemoteExecutionReport,
    roots: Mapping[str, PlainData],
    *,
    agent_id: str,
    fence: str,
) -> dict[str, ArtifactRef]:
    """Verify and publish for callers that already own exclusive authority."""
    return accept_publication(prepare_publication(
        request, report, roots, agent_id=agent_id, fence=fence,
    ))


def resolve_input(item: _RemoteArtifact, roots: Mapping[str, PlainData]) -> Path:
    try:
        reference = binding(item.metadata)
        if reference is None:
            raise QueueServiceError("input has no shared publication binding")
        primary = resolve_binding(reference, roots)
        if file_identity(primary) != (item.size_bytes, item.digest):
            raise QueueConflictError("shared input primary identity conflicts")
        return primary
    except (ArtifactStoreError, OSError, ValueError) as exc:
        raise QueueConflictError(str(exc)) from exc


class PublicationVerification:
    """Verify each producer port against its receipt within a single IO operation."""

    def __init__(self) -> None:
        self._verified: dict[tuple[str, bytes], tuple[Mapping[str, PlainData], dict[str, Mapping[str, PlainData]]]] = {}

    def verify(self, name: str, ref: ArtifactRef) -> bool:
        reference = binding(ref.metadata)
        if reference is None:
            return False
        primary = uri_to_path(ref.uri)
        tree = primary
        for _ in PurePosixPath(str(reference["primary"])).parts:
            tree = tree.parent
        if contained(tree, str(reference["primary"])) != primary:
            raise ArtifactStoreError("shared artifact primary binding conflicts")
        key = (str(tree.resolve()), encoded({k: v for k, v in reference.items() if k != "primary"}))
        if key not in self._verified:
            with phase("publication_inventory_hash") as evidence:
                evidence["publication_id"] = reference["publication_id"]
                receipt = read_receipt(tree, reference)
                audited_members = cast(list[Mapping[str, PlainData]], receipt["members"])
                evidence["member_count"] = len(audited_members)
                evidence["payload_bytes"] = sum(cast(int, item["size_bytes"]) for item in audited_members)
            self._verified[key] = (
                cast(Mapping[str, PlainData], receipt["outputs"]),
                {str(item["path"]): item for item in audited_members},
            )
        associations, members = self._verified[key]
        member = members.get(str(reference["primary"]))
        if (associations.get(name) != reference["primary"] or member is None
            or ref.checksum != "sha256:" + str(member["digest"])):
            raise ArtifactStoreError("shared output ownership or association conflicts")
        return True


def verify_outputs(outputs: Mapping[str, ArtifactRef]) -> None:
    """Check every output association and hash each exact closure once per call."""
    publications = PublicationVerification()
    for name, ref in outputs.items():
        publications.verify(name, ref)
