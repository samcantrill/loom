"""Sparse serial admission, retention, recovery and consistent projections."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
import sqlite3
from threading import Event

import pytest

import loom
from loom.pipeline.sweep import (
    GridSweepSpec,
    Selection,
    SweepManifestError,
    SweepProtocolError,
    TrialProposal,
    create_dispatch,
    plan_sweep_indexed,
    read_dispatch,
)
from tests.unit.loom.pipeline.sweep.test_native_dispatch import _outcome, _template


def _plan(renderer=None, digest="frozen"):
    return plan_sweep_indexed(
        GridSweepSpec(
            "native",
            {"position": {"range": {"stop": 1000000}}},
            max_generated_trials=None,
        ),
        proposal_at=renderer,
        provider_digest=digest if renderer is not None else None,
    )


def _session(root, positions=(17, 64, 999999), *, plan=None, generation=None):
    return create_dispatch(
        plan or _plan(),
        directory=root,
        generation=generation,
        selection=Selection.from_positions(positions, count=1000000),
    )


def _run(session, **kwargs):
    return session.run(
        request_template=_template(), deployment="selection.json", **kwargs
    )


def test_empty_is_not_omitted_and_untouched_has_no_rows(tmp_path, monkeypatch):
    monkeypatch.setattr(loom, "run", lambda *a, **kw: pytest.fail("unsolicited work"))
    session = _session(tmp_path / "empty", ())
    assert _run(session).unselected_count == 1000000
    assert not list(session.iter_status())
    all_trials = create_dispatch(_plan(), directory=tmp_path / "all")
    assert all_trials.summary().pending_count == 1000000
    assert [r.position for r in all_trials.iter_status(after_position=999997)] == [
        999998,
        999999,
    ]
    with closing(sqlite3.connect(tmp_path / "all" / "dispatch.sqlite")) as db:
        assert db.execute("SELECT COUNT(*) FROM dispatch").fetchone() == (0,)
    with pytest.raises(SweepProtocolError, match="single serial"):
        _run(all_trials, max_in_flight=2)


def test_sparse_exact_recovery_renders_only_new_work(tmp_path, monkeypatch):
    rendered = []
    sent = []
    root = tmp_path / "selected"

    def render(position):
        rendered.append(position)
        return TrialProposal(
            trial_index=position,
            overrides={"pipeline.name": f"attempt-{len(rendered)}"},
        )

    def send(request, **kw):
        sent.append(request)
        # An independent reader can see the exact request before transmission.
        row = list(read_dispatch(root).iter_results())[-1]
        assert row.request == request and row.state == "UNCERTAIN"
        if len(sent) == 2:
            raise ConnectionError("lost")
        return _outcome(request)

    monkeypatch.setattr(loom, "run", send)
    dispatch = _session(root, plan=_plan(render))
    summary = _run(dispatch)
    assert (
        summary.succeeded_count,
        summary.uncertain_count,
        summary.pending_count,
    ) == (1, 1, 1)
    assert rendered == [17, 64]
    resumed = _session(root, plan=_plan(render), generation=dispatch.generation)
    assert _run(resumed).succeeded_count == 3
    assert _run(resumed).succeeded_count == 3
    assert len(sent) == 4 and sent[1] == sent[2]
    assert rendered == [17, 64, 999999]
    assert [r.trial_id for r in resumed.iter_results()] == [
        "trial-0018",
        "trial-0065",
        "trial-1000000",
    ]
    assert [r.position for r in resumed.iter_status(after_position=17, limit=1)] == [64]
    with pytest.raises(SweepManifestError, match="changed during export"):
        list(resumed.iter_results(revision=summary.revision))
    assert read_dispatch(root).summary() == resumed.summary()
    with pytest.raises(SweepProtocolError, match="trusted plan"):
        _run(read_dispatch(root))


@pytest.mark.parametrize(
    "damage",
    [
        "row",
        "checksum",
        "state",
        "identity",
        "db",
        "rollback",
        "selection",
        "witness",
        "header",
    ],
)
def test_state_loss_blocks_new_intent_and_replay(tmp_path, monkeypatch, damage):
    root = tmp_path / "dispatch"
    path = root / "dispatch.sqlite"
    session = _session(root)
    old = path.read_bytes()
    monkeypatch.setattr(loom, "run", lambda request, **kw: _outcome(request))
    assert _run(session).succeeded_count == 3
    monkeypatch.setattr(
        loom, "run", lambda *a, **kw: pytest.fail("new work after state loss")
    )
    if damage in ("row", "checksum", "state", "identity"):
        with closing(sqlite3.connect(path)) as db, db:
            db.execute(
                {
                    "row": "DELETE FROM dispatch WHERE ordinal=1",
                    "checksum": "UPDATE dispatch SET checksum='broken' WHERE ordinal=2",
                    "state": "UPDATE dispatch SET state='PENDING' WHERE ordinal=1",
                    "identity": "UPDATE progress SET identity='other'",
                }[damage]
            )
    elif damage == "rollback":
        path.write_bytes(old)
    elif damage == "selection":
        (root / "positions.bin").write_bytes(b"")
    elif damage == "header":
        (root / "indexed.json").unlink()
    elif damage == "witness":
        (tmp_path / ".dispatch.witness").unlink()
    else:
        path.unlink()
    with pytest.raises(SweepManifestError):
        _session(root, generation=session.generation)
    with pytest.raises(SweepManifestError):
        _run(session)
    if damage == "db":
        assert not path.exists()


def test_wrong_binding_or_definition_never_hides_pending_work(tmp_path, monkeypatch):
    def interrupt(*a, **k):
        raise KeyboardInterrupt

    monkeypatch.setattr(loom, "run", interrupt)
    root = tmp_path / "data"
    session = _session(root)
    with pytest.raises(KeyboardInterrupt):
        _run(session)
    (first,) = session.iter_results()
    with pytest.raises(SweepManifestError):
        _session(root, (64, 999999))
    with pytest.raises(SweepManifestError):
        _session(root, generation="other")
    with pytest.raises(SweepManifestError):
        _session(root, plan=_plan(lambda i: None))
    with pytest.raises(SweepProtocolError, match="conflicts"):
        session.run(request_template=_template(), deployment="other")
    template = _template()
    with pytest.raises(SweepProtocolError, match="conflicts"):
        session.run(
            request_template=replace(
                template,
                preparation=replace(template.preparation, overrides=("new=1",)),
            ),
            deployment="selection.json",
        )
    sent = []

    def send(request, **kw):
        sent.append(request)
        return _outcome(request)

    monkeypatch.setattr(loom, "run", send)
    assert _run(session).succeeded_count == 3
    assert sent[0] == first.request


def test_single_controller_and_concurrent_readers(tmp_path, monkeypatch):
    root = tmp_path / "concurrent"
    first = _session(root)
    second = _session(root)
    entered, release = Event(), Event()
    sent = []

    def send(request, **kw):
        sent.append(request)
        entered.set()
        assert release.wait(10)
        return _outcome(request)

    monkeypatch.setattr(loom, "run", send)
    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(_run, first)
        try:
            assert entered.wait(10)
            b = pool.submit(_run, second)
            assert read_dispatch(root).summary().uncertain_count == 1
        finally:
            release.set()
        assert (
            a.result(timeout=10).succeeded_count
            == b.result(timeout=10).succeeded_count
            == 3
        )
    assert len(sent) == 3


@pytest.mark.parametrize("failure", ["FAILED", "CANCELLED"])
def test_terminal_unsuccessful_never_retried(tmp_path, monkeypatch, failure):
    session = _session(tmp_path / "s")
    monkeypatch.setattr(loom, "run", lambda request, **kw: _outcome(request, failure))
    assert _run(session).failed_count == 1
    monkeypatch.setattr(loom, "run", lambda *a, **kw: pytest.fail("implicit retry"))
    assert _run(session).pending_count == 2
    (row,) = session.iter_results()
    assert row.state == failure


def test_unsettled_cleanup_and_wrong_physical_run(tmp_path, monkeypatch):
    session = _session(tmp_path / "s")

    def blocked(request, **kw):
        result = _outcome(request)
        result.cleanup = {"coordinator": {"state": "cleanup-blocked"}}
        return result

    monkeypatch.setattr(loom, "run", blocked)
    assert _run(session).uncertain_count == 1

    def conflict(request, **kw):
        result = _outcome(request)
        result.observation.to_dict()["admission"]["run_uri"] = "file:///other"
        return result

    monkeypatch.setattr(loom, "run", conflict)
    with pytest.raises(SweepProtocolError, match="conflicts"):
        _run(session)
    assert session.summary().pending_count == 2
    monkeypatch.setattr(loom, "run", lambda request, **kw: _outcome(request))
    assert _run(session).succeeded_count == 3


@pytest.mark.parametrize(
    "scenario",
    [
        "missing-before-send",
        "missing-accepted",
        "other-operation",
        "missing-admission",
        "changed-owner",
        "reconnect",
        "changed-reconnect",
    ],
)
def test_recovery_only_authorizes_original_absent_unaccepted_operation(
    monkeypatch, scenario
):
    from types import SimpleNamespace
    from loom import _run
    from loom.coordinator import CoordinatorClientError

    request = _template()
    owner, op = "original", request.preparation.operation_id
    deployment = SimpleNamespace(
        source=request.preparation.source,
        preparation_profile="local",
        startup_seconds=5,
        wait_seconds=None,
    )
    notified, starts, attachments, reads = [], [], [], []
    snapshot = SimpleNamespace(
        operation=SimpleNamespace(state="applied"), admission=None
    )

    def observe(operation_id, *, expected_coordinator_id, wait=True, **kwargs):
        assert expected_coordinator_id == owner and operation_id == op
        reads.append(operation_id)
        if scenario.endswith("reconnect"):
            if wait and len(attachments) == 1:
                raise CoordinatorClientError(
                    "unavailable", boundary="coordinator", operation="operation"
                )
            return snapshot
        if wait:
            return snapshot
        raise CoordinatorClientError(
            "not_found",
            boundary="coordinator",
            operation="admission" if scenario == "missing-admission" else "operation",
            ids={
                "operation_id": "different"
                if scenario == "other-operation"
                else operation_id
            },
        )

    def attach(*args, expected_coordinator_id, **kwargs):
        assert expected_coordinator_id == owner
        attachments.append(expected_coordinator_id)
        changed = scenario == "changed-owner" or (
            scenario == "changed-reconnect" and len(attachments) > 1
        )
        return SimpleNamespace(
            connection_id="replacement" if changed else owner,
            roles={},
            client=SimpleNamespace(observe_run=observe, close=lambda: None),
            release=lambda deadline: None,
        )

    def start(available, original, *, expected_coordinator_id, **kwargs):
        assert expected_coordinator_id == owner and original is request
        starts.append(original)
        return snapshot

    monkeypatch.setattr(_run, "load_deployment", lambda path: deployment)
    monkeypatch.setattr(_run, "ensure_available", attach)
    monkeypatch.setattr(_run, "_start_exact", start)
    monkeypatch.setattr(_run, "_run_outcome", lambda *a, **kw: snapshot)

    def invoke():
        return loom.run(
            request,
            deployment="selection.json",
            expected_coordinator_id=owner,
            _on_owner=notified.append,
            _recover_accepted=scenario
            in ("missing-accepted", "reconnect", "changed-reconnect"),
        )

    if scenario in ("missing-before-send", "reconnect"):
        assert invoke() is snapshot
    else:
        with pytest.raises(CoordinatorClientError):
            invoke()
    assert notified == ([] if scenario == "changed-owner" else [owner])
    assert starts == ([request] if scenario == "missing-before-send" else [])
    if scenario == "changed-owner":
        assert not reads
    if scenario.endswith("reconnect"):
        assert len(attachments) == 2
        assert len(reads) == (3 if scenario == "reconnect" else 2)


def test_previous_valid_row_cannot_replace_newer_uncertain_evidence(
    tmp_path, monkeypatch
):
    session = _session(tmp_path / "s")
    database = tmp_path / "s/dispatch.sqlite"

    def observe(request, **kwargs):
        return _outcome(request, "WAITING")

    monkeypatch.setattr(loom, "run", observe)
    assert _run(session).uncertain_count == 1
    with closing(sqlite3.connect(database)) as db:
        previous = db.execute("SELECT * FROM dispatch").fetchone()
    monkeypatch.setattr(loom, "run", lambda req, **kw: _outcome(req, "ACTIVE"))
    assert _run(session).uncertain_count == 1
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("REPLACE INTO dispatch VALUES (?,?,?,?,?)", previous)
    with pytest.raises(SweepManifestError, match="disagree"):
        _run(session)


def test_stale_admission_revision_and_missing_cleanup_block_new_work(
    tmp_path, monkeypatch
):
    session = _session(tmp_path / "s")
    observed = []
    replies = iter([("ACTIVE", 7), ("SUCCEEDED", 6), ("SUCCEEDED", 8)])

    def send(request, **kwargs):
        kwargs["_on_owner"]("owner")
        observed.append(request)
        state, revision = next(replies)
        result = _outcome(request, state)
        data = result.observation.to_dict()
        data["connection"] = {"coordinator_id": "owner"}
        data["admission"].update(revision=revision, coordinator_id="owner")
        return result

    monkeypatch.setattr(loom, "run", send)
    for _ in range(3):
        assert _run(session).uncertain_count == 1
    assert observed == [observed[0]] * 3
    (row,) = session.iter_results()
    assert row.observation and row.observation["admission"]["revision"] == 8


def test_interrupted_witness_publication_recovers_before_send(tmp_path, monkeypatch):
    from loom.pipeline.sweep import _indexed_state

    root = tmp_path / "s"
    session = _session(root)
    publish = _indexed_state._publish
    sent = []

    def interrupt(*args):
        raise KeyboardInterrupt

    def send(request, **kwargs):
        sent.append(request)
        return _outcome(request)

    monkeypatch.setattr(loom, "run", send)
    monkeypatch.setattr(_indexed_state, "_publish", interrupt)
    with pytest.raises(KeyboardInterrupt):
        _run(session)
    assert not sent
    (saved,) = session.iter_results()
    monkeypatch.setattr(_indexed_state, "_publish", publish)
    assert _run(_session(root, generation=session.generation)).succeeded_count == 3
    assert sent[0] == saved.request
