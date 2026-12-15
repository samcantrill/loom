"""Offline, operation-specific retirement of submitted image execution.

The caller keeps all coordinator owner locks through physical collection.
Journal decisions precede release of any pin, even with several coordinators.
A crash is reconciled by repeating the same operation. Inspection still reads
the original preparation, admission, result and source records.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from contextlib import ExitStack, closing, contextmanager
import hashlib
import json
from pathlib import Path
import re
import sqlite3
from typing import TYPE_CHECKING

from loom.pipeline.cleanup.preparation_pins import _release_image_pin
from loom.serialization import stable_json_bytes

from .errors import QueueConflictError, QueueServiceError
from ._owner_store import _verify_owner_store_binding
from ._service_lifetime import _REMOTE_RELEASE_PENDING

if TYPE_CHECKING:
    from ._local_daemon_config import LocalDaemonConfig


def require_replayable(conn: sqlite3.Connection, operation_id: str) -> None:
    """Reject retired operation IDs before admission or replay of a retained request."""
    if conn.execute(
        "SELECT 1 FROM daemon_metadata WHERE key=?",
        ("image-retirement:" + operation_id,),
    ).fetchone():
        raise QueueConflictError(
            "submitted image execution retired; submit with a new operation ID"
        )


def _observe(
    config: LocalDaemonConfig,
    coordinator_id: str,
    root: Path,
    digest: str,
    *,
    abandon_failed: bool,
) -> list[dict]:
    records = []
    runs = set()
    with closing(config.connect_database(config.control_database)) as conn:
        if (
            conn.execute(
                "SELECT 1 FROM recovery_operations WHERE state NOT IN ('closed','superseded') LIMIT 1"
            ).fetchone()
            or conn.execute(
                "SELECT 1 FROM daemon_metadata WHERE key LIKE 'admission-retry:%' "
                "AND json_extract(value,'$.state')='pending' LIMIT 1"
            ).fetchone()
        ):
            raise QueueConflictError("pending recovery or admission retry")
        for row in conn.execute(
            """SELECT p.operation_id, p.state, p.intent_digest, a.admission_id,
                      a.revision, a.state, json_extract(p.request_json,'$.execution.image.location'),
                      child.state, m.value, a.run_uri, child.run_uri,
                      (p.kind='prepare_run' AND p.target_name IS NULL AND p.queue_item_id IS NULL
                       AND json_type(p.selected_json,'$.action_verification')='object')
               FROM preparation_operations p
               LEFT JOIN managed_admissions a ON a.queue_item_id=p.queue_item_id
               LEFT JOIN managed_admissions child ON child.admission_id=p.child_admission_id
               LEFT JOIN daemon_metadata m ON m.key='image-retirement:' || p.operation_id
               WHERE json_extract(p.request_json,'$.execution.image.sha256')=?
               ORDER BY p.operation_id""",
            (digest,),
        ):
            (
                op,
                state,
                intent,
                admission,
                revision,
                status,
                location,
                child,
                previous,
                target_uri,
                child_uri,
                verifier,
            ) = row
            runs.update(uri for uri in (target_uri, child_uri) if uri)
            selected = json.loads(location)
            binding = config.coordinator_shared_roots[selected["root_id"]]
            if (
                Path(str(binding["host_path"])) != root  # type: ignore[index]
                or selected["path"] != f"{digest}/image.sif"
            ):
                raise QueueConflictError("submitted image location conflicts")
            settled = (
                state == "applied"
                and (
                    status in ("SUCCEEDED", "CANCELLED")
                    or (verifier and child == "SUCCEEDED")
                )
            ) or (state == "cancelled" and status is None)
            failed = (state == "applied" and status == "FAILED") or (
                state == "failed" and status is None
            )
            child_settled = child in (None, "SUCCEEDED", "CANCELLED") or (
                child == "FAILED" and state == "failed" and (abandon_failed or previous)
            )
            if not child_settled or not (
                settled or (failed and (abandon_failed or previous))
            ):
                raise QueueConflictError(
                    "image has an unsettled or recoverable operation"
                )
            record = dict(
                coordinator_id=coordinator_id,
                operation_id=op,
                state=state,
                intent_digest=intent,
                admission_id=admission,
                revision=revision,
                admission_state=status,
            )
            if previous:
                decision = json.loads(previous)
                if (
                    decision["operation"] != record
                    or decision["image_sha256"] != digest
                ):
                    raise QueueConflictError("retirement receipt conflicts")
            records.append(record)
        run_list = json.dumps(sorted(runs))
        if conn.execute(
            f"SELECT 1 FROM remote_assignments WHERE {_REMOTE_RELEASE_PENDING} "
            "AND run_uri IN (SELECT value FROM json_each(?)) LIMIT 1",
            (run_list,),
        ).fetchone():
            raise QueueConflictError("image has an outstanding remote assignment")
    with closing(config.connect_database(config.execution_database)) as execution:
        _verify_owner_store_binding(
            execution, role="coordinator", stable_id=coordinator_id
        )
        if execution.execute(
            "SELECT 1 FROM coordinator_assignments WHERE state!='released' "
            "AND run_uri IN (SELECT value FROM json_each(?)) LIMIT 1",
            (run_list,),
        ).fetchone():
            raise QueueConflictError("image has an outstanding resident assignment")
        if execution.execute(
            "SELECT 1 FROM slurm_stage_assignments WHERE state!='released' "
            "AND (instr(delivery_json,?) OR delivery_json IS NULL OR instr(request_json,?) "
            "OR run_uri IN (SELECT value FROM json_each(?))) LIMIT 1",
            (digest, digest, run_list),
        ).fetchone():
            raise QueueConflictError(
                "image has an outstanding assignment or publication"
            )
    return records


def _check_pins(root: Path, digest: str, records: Sequence[dict]) -> None:
    namespace = root / ".loom-preparation-pins"
    directory = namespace / hashlib.sha256(digest.encode()).hexdigest()
    if namespace.is_symlink() or directory.is_symlink():
        raise QueueConflictError("invalid submitted image pin namespace")
    if not directory.exists():
        return
    expected = {}
    for record in records:
        coordinator, op = record["coordinator_id"], record["operation_id"]
        name = hashlib.sha256((coordinator + "\0" + op).encode()).hexdigest() + ".json"
        expected[name] = stable_json_bytes(
            dict(
                schema_version=1,
                coordinator_id=coordinator,
                operation_id=op,
                name=digest,
            )
        )
    for pin in directory.iterdir():
        if (
            pin.is_symlink()
            or not pin.is_file()
            or pin.name not in expected
            or pin.read_bytes() != expected[pin.name]
        ):
            raise QueueConflictError("unresolved submitted image pin")


class _Maintenance:
    def __init__(self, root: Path, owners: Mapping[str, LocalDaemonConfig]) -> None:
        self.root = root
        self.owners = owners
        self.active = True

    def retire(
        self,
        digest: str,
        *,
        operations: Sequence[dict],
        no_replay_plan_sha256: str,
        abandon_failed: bool = False,
        check_only: bool = False,
    ) -> list[dict]:
        """Commit an exact no-replay decision or require prior retirement for collection."""
        if not self.active or not all(
            re.fullmatch("[0-9a-f]{64}", value)
            for value in (digest, no_replay_plan_sha256)
        ):
            raise QueueServiceError(
                "invalid maintenance session or retirement identity"
            )
        image = self.root / digest / "image.sif"
        if (
            image.resolve(strict=True) != image
            or not image.is_file()
            or image.stat().st_mode & 0o222
        ):
            raise QueueConflictError("invalid submitted image")
        records = [
            record
            for identity, config in self.owners.items()
            for record in _observe(
                config, identity, self.root, digest, abandon_failed=abandon_failed
            )
        ]
        if records != list(operations):
            raise QueueConflictError("submitted image consumer or revision changed")
        _check_pins(self.root, digest, records)
        decisions = []
        for record in records:
            config = self.owners[record["coordinator_id"]]
            key = "image-retirement:" + record["operation_id"]
            with (
                closing(config.connect_database(config.control_database)) as conn,
                conn,
            ):
                row = conn.execute(
                    "SELECT value FROM daemon_metadata WHERE key=?", (key,)
                ).fetchone()
                if row is None:
                    if check_only:
                        raise QueueConflictError(
                            "image still has replayable operations"
                        )
                    decision = dict(
                        operation=record,
                        image_sha256=digest,
                        no_replay_plan_sha256=no_replay_plan_sha256,
                        abandon_failed=abandon_failed,
                    )
                    conn.execute(
                        "INSERT INTO daemon_metadata(key, value) VALUES (?,?)",
                        (key, json.dumps(decision, sort_keys=True)),
                    )
                else:
                    decision = json.loads(row[0])
                decisions.append(decision)
        if check_only:
            pins = (
                self.root
                / ".loom-preparation-pins"
                / hashlib.sha256(digest.encode()).hexdigest()
            )
            if pins.exists():
                raise QueueConflictError("image pin release is incomplete")
        else:
            for record in records:
                _release_image_pin(
                    image.parent,
                    coordinator_id=record["coordinator_id"],
                    operation_id=record["operation_id"],
                )
        return decisions


@contextmanager
def image_maintenance(
    root: Path,
    owners: Mapping[str, LocalDaemonConfig],
) -> Iterator[_Maintenance]:
    """Exclude startup, replay, pinning and dispatch on all named coordinator roots.

    The operator must supply every deployment sharing this root and exclude
    external publishers for the duration. Unknown pins fail closed.
    """
    from .local_daemon import _acquire_lock, _open_root
    from .retirement import require_unretired

    if not owners or root.resolve(strict=True) != root or not root.is_dir():
        raise QueueServiceError(
            "image maintenance requires an existing shared root and owners"
        )
    with ExitStack() as locks:
        for identity, config in sorted(owners.items()):
            directory = config.coordinator_root
            if config.storage is not None:
                config.storage.require_owner()
            locks.enter_context(_acquire_lock(directory))
            if _open_root(directory, role="coordinator") != identity:
                raise QueueConflictError("coordinator identity changed")
            require_unretired(directory)
            if not any(
                isinstance(value, Mapping) and value.get("host_path") == str(root)
                for value in config.coordinator_shared_roots.values()
            ):
                raise QueueConflictError("coordinator does not own this image root")
        session = _Maintenance(root, owners)
        try:
            yield session
        finally:
            session.active = False
