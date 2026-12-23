"""Bounded serial dispatch for frozen indexed sweep selections."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from loom.serialization import stable_json_dumps

from ._indexed_state import COLUMNS, HEADER, MASK, Store, open_store
from .dispatch import (
    _accepted,
    _observed_owner,
    _record_failure,
    _record_observation,
    _retain_trial,
)
from .errors import SweepManifestError, SweepProtocolError
from .indexed import IndexedPlan, plan_sweep_indexed
from .runner import _sweep_lock, build_trial_id
from .selection import Selection

if TYPE_CHECKING:
    from loom.coordinator import RunRequest


@dataclass(frozen=True, slots=True)
class DispatchSummary:
    """Disjoint counts over a single committed projection."""

    selected_count: int
    unselected_count: int
    pending_count: int
    uncertain_count: int
    failed_count: int
    succeeded_count: int
    revision: int


@dataclass(frozen=True, slots=True)
class DispatchStatus:
    """One selected global position. Pending positions have no request."""

    position: int
    trial_id: str
    run_uri: str
    state: str
    revision: int
    request: RunRequest | None = None
    observation: dict[str, Any] | None = None
    cleanup: dict[str, Any] | None = None
    error: str | None = None


def _validate_reply(record: dict[str, Any], observation: dict[str, Any]) -> None:
    request = record["request"]
    operation_id = request["preparation"]["operation_id"]
    admission = observation.get("admission")
    before = (record.get("observation") or {}).get("admission") or {}
    owner = _observed_owner(record)
    actual = (observation.get("connection") or {}).get("coordinator_id")
    if (
        observation.get("operation_id") != operation_id
        or (observation.get("operation") or {}).get("operation_id", operation_id)
        != operation_id
        or (owner is not None and actual != owner)
        or (
            admission is not None
            and (
                not admission.get("admission_id")
                or (
                    owner is not None
                    and (
                        admission.get("coordinator_id") != owner
                        or type(admission.get("revision")) is not int
                        or admission["revision"] < 1
                    )
                )
                or (
                    before
                    and before.get("revision") is not None
                    and admission.get("revision") == before.get("revision")
                    and admission["state"] != before["state"]
                )
                or (before and admission["admission_id"] != before["admission_id"])
                or admission.get("queue_item_id") != request["queue_item_id"]
                or admission.get("run_uri")
                != request["preparation"]["run_options"]["run_uri"]
            )
        )
    ):
        raise SweepProtocolError("native reply conflicts with indexed trial request")


@dataclass(frozen=True, slots=True)
class IndexedDispatch:
    """One local controller and a durable prefix of a frozen selection."""

    _store: Store
    _inspect: bool = False

    @property
    def plan(self) -> IndexedPlan:
        return self._store.plan

    @property
    def generation(self) -> str:
        return self._store.generation

    @property
    def selection(self) -> Selection:
        return self._store.selection

    def summary(self) -> DispatchSummary:
        with self._store.transaction() as (_, current):
            return DispatchSummary(
                self.selection.count,
                self.selection.size - self.selection.count,
                self.selection.count - current.next_ordinal,
                current.uncertain,
                current.failed,
                current.succeeded,
                current.revision,
            )

    def iter_status(
        self,
        *,
        after_position: int = -1,
        limit: int | None = None,
        revision: int | None = None,
    ) -> Iterator[DispatchStatus]:
        """Stream selected positions using keyset pages at a fixed revision."""
        yield from self._rows(after_position, limit, revision, results_only=False)

    def iter_results(
        self,
        *,
        after_position: int = -1,
        limit: int | None = None,
        revision: int | None = None,
    ) -> Iterator[DispatchStatus]:
        """Stream every reservation, including failures and unresolved work."""
        yield from self._rows(after_position, limit, revision, results_only=True)

    def _rows(
        self,
        after: int,
        limit: int | None,
        revision: int | None,
        *,
        results_only: bool,
    ) -> Iterator[DispatchStatus]:
        from loom.coordinator import RunRequest

        if (
            type(after) is not int
            or after < -1
            or (limit is not None and (type(limit) is not int or limit < 0))
        ):
            raise SweepProtocolError("invalid indexed page bounds")
        store = self._store
        start = self.selection._after(after)
        stop = (
            self.selection.count
            if limit is None
            else min(self.selection.count, start + limit)
        )
        while start < stop:
            # Close the transaction before yielding to a potentially slow consumer.
            with store.transaction() as (db, current):
                if revision is not None and revision != current.revision:
                    raise SweepManifestError("Indexed status changed during export")
                revision = current.revision
                if results_only:
                    stop = min(stop, current.next_ordinal)
                end = min(start + 64, stop)
                rows = db.execute(
                    f"SELECT {COLUMNS} FROM dispatch WHERE ordinal>=? AND ordinal<? ORDER BY ordinal",
                    (start, end),
                ).fetchall()
            for ordinal in range(start, end):
                position = self.selection.position_at(ordinal)
                uri = store.plan.run_uri_at(position)
                key = build_trial_id(position)
                if ordinal >= current.next_ordinal:
                    yield DispatchStatus(position, key, uri, "PENDING", revision)
                    continue
                if ordinal - start >= len(rows) or rows[ordinal - start][0] != ordinal:
                    raise SweepManifestError(
                        f"Missing indexed result at position {position}"
                    )
                row = rows[ordinal - start]
                record = store.decode(row)
                yield DispatchStatus(
                    position,
                    key,
                    uri,
                    row[2],
                    revision,
                    RunRequest.from_dict(record["request"]),
                    record.get("observation"),
                    record.get("cleanup"),
                    record.get("error"),
                )
            start = end

    def run(
        self,
        *,
        request_template: RunRequest,
        deployment: str | Path,
        max_in_flight: int = 1,
        stop_on_failure: bool = True,
        timeout_seconds: float | None = None,
    ) -> DispatchSummary:
        """Reconcile the open slot before rendering or reserving another trial."""
        from loom import run
        from loom.coordinator import RunRequest
        from loom._run import _validate_run_arguments

        if self._inspect:
            raise SweepProtocolError(
                "Use create_dispatch with the trusted plan to resume"
            )
        if (
            not isinstance(request_template, RunRequest)
            or request_template.mode != "exact"
        ):
            raise SweepProtocolError(
                "indexed dispatch requires an exact native RunRequest"
            )
        if (
            type(max_in_flight) is not int
            or max_in_flight != 1
            or type(stop_on_failure) is not bool
        ):
            raise SweepProtocolError("indexed dispatch requires a single serial slot")
        _validate_run_arguments(
            request_template, wait=True, timeout_seconds=timeout_seconds
        )
        path = Path(deployment).resolve()
        binding = sha256(
            stable_json_dumps(
                {
                    "template": request_template.to_dict(),
                    "deployment": str(path),
                    "selection": sha256(path.read_bytes()).hexdigest()
                    if path.is_file()
                    else None,
                }
            ).encode()
        ).hexdigest()
        store = self._store
        with _sweep_lock(store.root):
            current = store.verify(recover=True)
            if current.binding not in (None, binding):
                raise SweepProtocolError(
                    "deployment or native template conflicts with retained intent"
                )
            while current.uncertain or current.next_ordinal < self.selection.count:
                replay = bool(current.uncertain)
                if not replay and stop_on_failure and current.failed:
                    break
                ordinal = current.next_ordinal - int(replay)
                position = self.selection.position_at(ordinal)
                if replay:
                    with store.transaction() as (db, _):
                        row = db.execute(
                            f"SELECT {COLUMNS} FROM dispatch WHERE ordinal=?",
                            (ordinal,),
                        ).fetchone()
                        if row is None:
                            raise SweepManifestError(
                                f"Missing request at position {position}"
                            )
                        record = store.decode(row)
                    request = RunRequest.from_dict(record["request"])
                    if not _accepted(record):
                        record["acceptance_unresolved"] = True
                else:
                    trial = store.plan.trial_at(position)
                    runs: dict[str, Any] = {}
                    request = _retain_trial(runs, trial, request_template, path)
                    record = runs[trial.trial_id]
                    current = store.commit(
                        current,
                        position,
                        record,
                        binding=binding,
                        reserve=True,
                        stop_on_failure=stop_on_failure,
                    )

                def retain_owner(owner: str) -> None:
                    nonlocal current
                    if (
                        current.coordinator_id is not None
                        and current.coordinator_id != owner
                    ):
                        raise SweepProtocolError("indexed deployment owner changed")
                    if _observed_owner(record) is None:
                        record["coordinator_id"] = owner
                        current = store.commit(
                            current, position, record, binding=binding
                        )
                    elif owner != _observed_owner(record):
                        raise SweepProtocolError(
                            "native coordinator changed during recovery"
                        )

                try:
                    outcome = run(
                        request,
                        deployment=path,
                        wait=True,
                        timeout_seconds=timeout_seconds,
                        expected_coordinator_id=current.coordinator_id
                        or _observed_owner(record),
                        _on_owner=retain_owner,
                        _recover_accepted=_accepted(record) if replay else None,
                    )
                except (SweepManifestError, SweepProtocolError):
                    raise
                except Exception as exc:
                    _record_failure(record, exc)
                    record["error"] = str(exc)
                else:
                    observation = cast(dict[str, Any], outcome.observation.to_dict())
                    _validate_reply(record, observation)
                    _record_observation(record, observation, outcome.cleanup)
                current = store.commit(current, position, record, binding=binding)
                if current.uncertain:
                    break
            return self.summary()


def create_dispatch(
    plan: IndexedPlan,
    *,
    selection: Selection | None = None,
    directory: str | Path,
    generation: str | None = None,
    witness: str | Path | None = None,
) -> IndexedDispatch:
    """Create or reopen an indexed sweep. A supplied generation requires recovery."""
    selected = Selection.all(plan.count) if selection is None else selection
    return IndexedDispatch(open_store(plan, selected, directory, generation, witness))


def read_dispatch(
    directory: str | Path,
    *,
    witness: str | Path | None = None,
) -> IndexedDispatch:
    """Open an existing projection for inspection without starting a controller."""
    root = Path(directory)

    def unavailable(position: int):
        raise SweepProtocolError("Adapter bindings require the trusted provider")

    try:
        header = json.loads((root / HEADER).read_text())
        definition = header["definition"]
        adapter = definition["provider"]["metadata"].get("provider_digest")
        plan = plan_sweep_indexed(
            definition["spec"],
            run_uri_root=definition["run_uri_root"],
            proposal_at=None if adapter is None else unavailable,
            provider_digest=adapter,
        )
        sequence = header["selection"]["range"]
        if sequence is None:
            with (root / MASK).open("rb") as source:
                selected = Selection._read_positions(source, count=plan.count)
        else:
            selected = Selection.from_positions(range(*sequence), count=plan.count)
        store = open_store(
            plan, selected, root, header["generation"], witness, inspect=True
        )
        return IndexedDispatch(store, _inspect=True)
    except (
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        OSError,
        OverflowError,
    ) as exc:
        raise SweepManifestError(f"Cannot read indexed sweep at {root}: {exc}") from exc


__all__ = [
    "DispatchStatus",
    "DispatchSummary",
    "IndexedDispatch",
    "create_dispatch",
    "read_dispatch",
]
