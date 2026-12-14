import pytest

from loom.pipeline._project_contract_cache import WorkerContractCache
from loom.queue.errors import QueueConflictError


def test_projection_cache_reloads_evicted_or_oversized_evidence():
    cache = WorkerContractCache(max_entries=1, max_bytes=32)
    calls = []

    def load(key, value):
        def checked():
            calls.append(key)
            return {"value": value}
        return cache.load(key, lambda: key, checked)

    assert load("one", 1) == load("one", 1)
    assert calls == ["one"]
    load("two", 2)
    load("one", 1)
    assert calls == ["one", "two", "one"]
    load("large", "x" * 64)
    load("large", "x" * 64)
    assert calls[-2:] == ["large", "large"]


def test_changed_evidence_during_validation_is_not_cached():
    cache = WorkerContractCache()
    version = [1]

    def changing_loader():
        version[0] = 2
        return {"value": "obsolete"}

    with pytest.raises(QueueConflictError, match="changed while loading"):
        cache.load("run", lambda: version[0], changing_loader)
    assert cache.load("run", lambda: version[0], lambda: {"value": "current"}) == {"value": "current"}


def test_concurrent_stages_share_validation_and_receive_independent_projections():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    cache = WorkerContractCache()
    loading, checked, release = Event(), Event(), Event()
    loads = []

    def load_report():
        loads.append(1)
        loading.set()
        assert release.wait(10)
        return {"stages": ["predict", "score"]}

    def check_second():
        checked.set()
        return "same evidence"

    with ThreadPoolExecutor(max_workers=3) as pool:
        first = pool.submit(cache.load, "run", lambda: "same evidence", load_report)
        assert loading.wait(5)
        second = pool.submit(cache.load, "run", check_second, load_report)
        try:
            assert checked.wait(5)
            unrelated = pool.submit(cache.load, "peer", lambda: "peer evidence", lambda: {"peer": True})
            assert unrelated.result(timeout=5) == {"peer": True}
        finally:
            release.set()
        a, b = first.result(timeout=5), second.result(timeout=5)
    assert loads == [1]
    assert a == b
    a["stages"].pop()
    assert b["stages"] == ["predict", "score"]


def test_waiting_stage_rechecks_evidence_after_owner_validation_fails():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    cache = WorkerContractCache()
    version = [1]
    loading, checked, release = Event(), Event(), Event()

    def load_old():
        loading.set()
        assert release.wait(10)
        version[0] = 2
        return {"version": 1}

    def check_second():
        checked.set()
        return version[0]

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(cache.load, "run", lambda: version[0], load_old)
        assert loading.wait(5)
        second = pool.submit(cache.load, "run", check_second, lambda: {"version": version[0]})
        try:
            assert checked.wait(5)
        finally:
            release.set()
        with pytest.raises(QueueConflictError, match="changed while loading"):
            first.result(timeout=5)
        assert second.result(timeout=5) == {"version": 2}
