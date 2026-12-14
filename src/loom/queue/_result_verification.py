"""Bounded execution of complete producer settlement operations."""
from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import Future
import logging
from typing import Any

from ._bulk_operations import BulkOperations


_LOGGER = logging.getLogger(__name__)


class ResultVerifications:
    """One physical worker owns a claim from the first byte check through commit."""

    def __init__(self, wake: Callable[[], None], *,
                 report_capacity: Callable[[], bool] = lambda: True,
                 reuse_context_capacity: Callable[[], bool] = lambda: True) -> None:
        self.bulk = BulkOperations(wake, report_capacity=report_capacity,
                                   reuse_context_capacity=reuse_context_capacity)
        self._pending: dict[str, Future[None]] = {}

    def submit(self, identity: str, run_uri: str, settle: Callable[..., None], *args: Any) -> None:
        self.reap()
        if identity in self._pending:
            return
        future = self.bulk.submit(identity, "action_result_settlement", settle, *args,
                                  settlement_run=run_uri)
        if future is not None:
            self._pending[identity] = future

    def reap(self) -> None:
        for identity, future in tuple(self._pending.items()):
            if future.done():
                del self._pending[identity]
                try:
                    future.result()
                except Exception:
                    # One worker fault must not be attributed to the next run
                    # that offers work. Its durable claim is still discoverable.
                    _LOGGER.exception("Producer settlement failed for %.80s", identity)

    def running(self) -> bool:
        return self.bulk.running()

    def close(self) -> None:
        self.bulk.close()
