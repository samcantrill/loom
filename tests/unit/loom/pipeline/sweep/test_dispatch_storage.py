"""The dispatch journal is local evidence, never permission to retry a lost operation."""

from contextlib import closing
import json
import os
import sqlite3
import subprocess
import sys

import pytest

import loom
from loom.pipeline.sweep import (
    SweepProtocolError,
    plan_sweep,
    read_sweep_plan,
    run_sweep,
    write_sweep_plan,
)
from loom.serialization import thaw_plain_data
from tests.unit.loom.pipeline.sweep.test_native_dispatch import (
    _outcome,
    _plan,
    _records,
    _template,
)


def _run(path, plan=None, **kwargs):
    return run_sweep(
        plan or _plan(),
        request_template=_template(),
        deployment="selection.json",
        sweep_dir=path,
        **kwargs,
    )


def test_process_death_after_reservation_before_send(tmp_path, monkeypatch):
    script = """
import os, sys, loom
from tests.unit.loom.pipeline.sweep.test_dispatch_storage import _run
loom.run = lambda *args, **kwargs: os._exit(27)
_run(sys.argv[1])
"""
    result = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path)],
        env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
    )
    assert result.returncode == 27
    retained = _records(tmp_path)
    assert tuple(retained) == ("trial-0001",)
    header = (tmp_path / "sweep.json").read_bytes()
    sent = []

    def send(request, **kwargs):
        sent.append(request.to_dict())
        return _outcome(request)

    monkeypatch.setattr(loom, "run", send)
    assert _run(tmp_path).status.value == "succeeded"
    assert sent[0] == thaw_plain_data(retained["trial-0001"]["request"])
    assert len(sent) == 2
    assert (tmp_path / "sweep.json").read_bytes() == header
    assert "native_runs" not in json.loads(header)["metadata"]
    assert len(_records(tmp_path)) == 2


@pytest.mark.parametrize("damage", ("lost", "wrong", "row", "body", "index", "header"))
def test_damaged_dispatch_cannot_create_new_requests(tmp_path, monkeypatch, damage):
    monkeypatch.setattr(loom, "run", lambda req, **kw: _outcome(req))
    _run(tmp_path)
    monkeypatch.setattr(loom, "run", lambda *a, **kw: pytest.fail("resubmitted"))
    db = tmp_path / "dispatch.sqlite"
    if damage == "lost":
        db.unlink()
    elif damage == "header":
        (tmp_path / "sweep.json").unlink()
    else:
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute(
                {
                    "wrong": "UPDATE identity SET sweep='other'",
                    "row": "DELETE FROM dispatch WHERE position=0",
                    "body": "UPDATE dispatch SET body='{}'",
                    "index": "UPDATE dispatch SET busy=1",
                }[damage]
            )
    assert read_sweep_plan(tmp_path).diagnostics
    with pytest.raises(SweepProtocolError, match="incompatible"):
        _run(tmp_path)
    if damage == "lost":
        assert not db.exists()


def test_v1_keeps_original_placement_and_inline_records(tmp_path, monkeypatch):
    plan = plan_sweep(
        {"mode": "grid", "sweep_id": "old", "schema_version": 1, "grid": {"a": [1]}},
        run_uri_root="file:///runs",
    )
    write_sweep_plan(plan, tmp_path)
    monkeypatch.setattr(loom, "run", lambda req, **kw: _outcome(req))
    _run(tmp_path, plan)
    assert not (tmp_path / "dispatch.sqlite").exists()
    before = json.loads((tmp_path / "sweep.json").read_bytes())["metadata"][
        "native_runs"
    ]
    assert before["trial-0001"]["request"]["preparation"]["run_name"] == "trial-0001"
    _run(tmp_path, plan)
    assert thaw_plain_data(_records(tmp_path)) == before


def test_fail_fast_serial_preserves_unsent_slots(tmp_path, monkeypatch):
    def fail(request, **kwargs):
        return _outcome(request, "FAILED")

    monkeypatch.setattr(loom, "run", fail)
    _run(tmp_path, stop_on_failure=True)
    assert list(_records(tmp_path)) == ["trial-0001"]
    for params in ({"max_in_flight": 2}, {"wait": False}):
        with pytest.raises(SweepProtocolError, match="serial"):
            _run(tmp_path, stop_on_failure=True, **params)


def test_rollback_interrupted_update_and_reopen(tmp_path, monkeypatch):
    from loom.pipeline.sweep import plan_sweep_from_file

    monkeypatch.setattr(loom, "run", lambda req, **kw: _outcome(req))
    _run(tmp_path)
    old = _records(tmp_path)
    script = """
import os, sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.execute("PRAGMA cache_size=1")
db.execute("BEGIN IMMEDIATE")
db.execute("UPDATE dispatch SET body=zeroblob(65536)")
os._exit(19)
"""
    assert (
        subprocess.run(
            [sys.executable, "-c", script, str(tmp_path / "dispatch.sqlite")]
        ).returncode
        == 19
    )
    _run(tmp_path)
    assert _records(tmp_path) == old
    root = tmp_path / "another"
    original = plan_sweep(
        {"sweep_id": "x", "mode": "grid", "grid": {"z": [0, 1], "a": [2, 3]}},
        run_uri_root="file:///external",
    )
    paths = write_sweep_plan(original, root)
    assert plan_sweep_from_file(paths.authored_spec_path).trials == original.trials
