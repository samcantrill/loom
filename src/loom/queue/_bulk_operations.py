"""Two actual bulk IO operations shared by coordinator completion owners."""
from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextvars import copy_context
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from time import monotonic
from typing import Any, TypeVar

from ._completion_inbox import CompletionInbox


_T = TypeVar("_T")

type Scope = tuple[str, ...]
type Offer = tuple[Scope, str, str]
type Stamp = tuple[str, float]


def _stamp() -> Stamp:
    return datetime.now(timezone.utc).isoformat(), monotonic()


@dataclass(frozen=True, slots=True)
class _Waiter:
    queued: Stamp
    kind: str
    producer: str | None


class BulkOperations:
    """Disposable capacity; callers retain tokens and apply completed results.

    Submission and shutdown belong to the reconciliation/lifecycle owner.
    Workers only wake that owner and never change this capacity bookkeeping.
    """

    def __init__(self, wake: Callable[[], None], *,
                 report_capacity: Callable[[], bool] = lambda: True) -> None:
        self._workers = ThreadPoolExecutor(max_workers=2, thread_name_prefix="loom-bulk")
        self._active: dict[Future[Any], tuple[Scope, str]] = {}
        self._report_capacity = report_capacity
        self._last_forward = "other"
        self._wake = wake
        self._completed = CompletionInbox[tuple[str, ...]](wake)
        self._closed = False
        self._waiting: dict[Offer, _Waiter] = {}
        self._visiting: set[tuple[str, ...]] | None = None
        self._offering: tuple[Scope, set[Offer], bool] | None = None

    @contextmanager
    def offering(self, scope: Scope, *, across_turns: set[Offer] | None = None,
                 handoff: bool = False) -> Iterator[None]:
        """Refresh waiters only when their owner actually revisits its operation.

        Waiting retains identity only, never a callable, arguments or hydrated
        report. No timeout or assumption about the next scan authorizes expiry.
        """
        if self._visiting is not None:
            self._visiting.add(scope)
        previous = self._offering
        seen: set[Offer] = set() if across_turns is None else across_turns
        self._offering = (scope, seen, handoff)
        try:
            yield
        finally:
            self._offering = previous
            if across_turns is None:
                self.finish_offering(scope, seen)

    def finish_offering(self, scope: tuple[str, ...], seen: set[Offer]) -> None:
        for key in tuple(self._waiting):
            if key[0] == scope and key not in seen:
                self._withdraw(key)

    def scopes(self, prefix: tuple[str, ...]) -> set[tuple[str, ...]]:
        return {key[0] for key in self._waiting if key[0][:len(prefix)] == prefix}

    @contextmanager
    def visiting(self, prefixes: set[tuple[str, ...]]) -> Iterator[None]:
        """Retire unvisited candidates only for owners actually reconsidered."""
        previous = self._visiting
        visited: set[tuple[str, ...]] = set()
        self._visiting = visited
        try:
            yield
            for key in tuple(self._waiting):
                scope = key[0]
                if scope not in visited and any(scope[:len(prefix)] == prefix for prefix in prefixes):
                    self._withdraw(key)
        finally:
            self._visiting = previous

    def discard(self, prefix: tuple[str, ...]) -> None:
        """Withdraw retired owners without changing actual running capacity."""
        for key in tuple(self._waiting):
            if key[0][:len(prefix)] == prefix:
                self._withdraw(key)

    def retain(self, prefix: tuple[str, ...], scopes: set[tuple[str, ...]]) -> None:
        """Retire scopes absent from the owner's current authoritative inventory."""
        for key in tuple(self._waiting):
            if key[0][:len(prefix)] == prefix and key[0] not in scopes:
                self._withdraw(key)

    def _withdraw(self, key: Offer) -> None:
        del self._waiting[key]
        if self._waiting and sum(not job.done() for job in self._active) < 2:
            self._wake()

    def active_runs(self) -> set[str]:
        """An operation actually occupying one of the two slots may carry its context."""
        return {scope[1] for scope, _ in self._active.values()
                if scope and scope[0] in {"run", "dispatch"}}

    def resume(self, scope: Scope) -> None:
        """Offer one owner again after its prerequisite or durable state advances."""
        self._completed.post(scope)

    def _eligible(self, key: Offer) -> bool:
        # A waiting report holds only identity. Retained reports must still
        # be able to publish and release their memory credits.
        return key[2] != "preparation_report_hydration" or self._report_capacity()

    def _heads(self) -> tuple[Offer, ...]:
        if len(self._active) >= 2:
            return ()
        heads: dict[str, Offer] = {}
        for key, waiter in self._waiting.items():
            if waiter.kind not in heads and self._eligible(key):
                heads[waiter.kind] = key
                if len(heads) == 3:
                    break
        forward = [heads[kind] for kind in ("handoff", "other") if kind in heads]
        if len(forward) == 2 and self._waiting[forward[0]].kind == self._last_forward:
            forward.reverse()
        settlement = heads.get("settlement")
        if settlement is None:
            return tuple(forward[:2 - len(self._active)])
        if not forward:
            return (settlement,)
        if not self._active:
            return settlement, forward[0]
        _, occupied = next(iter(self._active.values()))
        return (forward[0],) if occupied == "settlement" else (settlement,)

    def _make_room(self, key: Offer, kind: str, producer: str | None) -> bool:
        # A full window from one class or prolific run must still admit its
        # competitors. The durable scan rediscovers displaced identity hints.
        if self._eligible(key):
            blocked = next((k for k in reversed(self._waiting) if not self._eligible(k)), None)
            if blocked is not None:
                self._withdraw(blocked)
                return True
        counts = Counter(w.kind for w in self._waiting.values())
        largest = max(counts, key=counts.__getitem__)
        if counts[largest] > counts[kind] + 1:
            donor_kind = largest
        elif producer is not None:
            donor_kind = "settlement"
        else:
            return False
        if donor_kind == "settlement":
            runs = Counter(w.producer for w in self._waiting.values() if w.producer is not None)
            if not runs:
                return False
            busiest = max(runs, key=runs.__getitem__)
            if producer is not None and runs[busiest] <= runs[producer] + 1:
                return False
            donor = next(k for k in reversed(self._waiting) if self._waiting[k].producer == busiest)
        else:
            donor = next(k for k in reversed(self._waiting) if self._waiting[k].kind == donor_kind)
        self._withdraw(donor)
        return True

    def ready_scopes(self) -> tuple[Scope, ...]:
        """Resume runnable capacity waiters and owners of newly finished IO."""
        self.reap()
        return tuple(dict.fromkeys((*[key[0] for key in self._heads()], *self._completed.take())))

    def submit(
        self, operation_id: str, action: str, function: Callable[..., _T], *args: Any,
        child_admission_id: str | None = None, settlement_run: str | None = None,
    ) -> Future[_T] | None:
        self.reap()
        if self._closed:
            return None
        scope, seen, handoff = self._offering or ((), None, False)
        key = (scope, operation_id, action)
        if seen is not None:
            seen.add(key)
        elif len(self._active) >= 2:
            return None
        kind = "settlement" if settlement_run is not None else "handoff" if handoff else "other"
        previous = self._waiting.get(key)
        if previous is None:
            if len(self._waiting) >= 256 and (not scope or not self._make_room(key, kind, settlement_run)):
                return None
            self._waiting[key] = _Waiter(_stamp(), kind, settlement_run)
        elif (previous.kind, previous.producer) != (kind, settlement_run):
            # A fast child can finish in the turn that links it to its parent.
            self._waiting[key] = _Waiter(previous.queued, kind, settlement_run)
        if key not in self._heads():
            if not scope:
                del self._waiting[key]
            return None

        waiter = self._waiting.pop(key)
        if waiter.kind == "settlement":
            # FIFO claims within each producer, one turn per waiting producer.
            for peer in tuple(k for k, w in self._waiting.items() if w.producer == waiter.producer):
                self._waiting[peer] = self._waiting.pop(peer)
        else:
            self._last_forward = waiter.kind
        future = self._workers.submit(
            copy_context().run, _run, operation_id, action, function, args, waiter.queued, _stamp(),
            child_admission_id, settlement_run,
        )
        self._active[future] = scope, waiter.kind
        future.add_done_callback(lambda _: self.resume(scope) if scope else self._wake())
        if self._heads():
            self._wake()
        return future

    def reap(self) -> None:
        self._active = {future: owner for future, owner in self._active.items() if not future.done()}

    def running(self) -> bool:
        self.reap()
        return bool(self._active)

    def close(self) -> None:
        self._closed = True
        self._waiting.clear()
        self._workers.shutdown(wait=False, cancel_futures=True)


def _run(
    operation_id: str, action: str, function: Callable[..., _T], args: tuple[Any, ...],
    queued: Stamp, dispatched: Stamp, child_admission_id: str | None, settlement_run: str | None,
) -> _T:
    from ._phase_timing import reported_phases

    started = monotonic()
    waiting_ns = round((started - queued[1]) * 1_000_000_000)
    with reported_phases(action, operation_id=operation_id, started_monotonic=queued[1],
                         always_report=(child_admission_id is not None and action in {
                             "preparation_report_hydration", "preparation_target_publication",
                             "preparation_annotation_initialization", "preparation_target_admission",
                         })) as timings:
        if settlement_run is not None:
            timings.related["producer_run_uri"] = settlement_run
        if child_admission_id is not None:
            timings.related["child_admission_id"] = child_admission_id
        timings.spans.append({
            "action": "bulk_capacity_wait", "started_at": queued[0],
            "elapsed_nanoseconds": waiting_ns, "outcome": "complete",
        })
        timings.spans.append({
            "action": "bulk_worker_dispatch", "started_at": dispatched[0],
            "elapsed_nanoseconds": round((started - dispatched[1]) * 1_000_000_000), "outcome": "complete",
        })
        return function(*args)
