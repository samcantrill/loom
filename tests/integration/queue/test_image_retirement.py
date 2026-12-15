"""Offline retirement uses the real coordinator schema, locks and pin namespace."""

from dataclasses import replace
import hashlib
import json
from pathlib import Path
import sqlite3

import pytest

from loom.pipeline.cleanup.preparation_pins import (
    preparation_path_is_retained,
    retain_preparation_path,
)
from loom.queue import image_retirement
from loom.queue.errors import QueueConflictError, QueueServiceError
from loom.queue.local_daemon import LocalDaemon, _acquire_lock
from tests.integration.queue.test_local_daemon_production import (
    _daemon_config,
    _owner_ids,
)

pytestmark = pytest.mark.integration


def _owner(path: Path, root: Path, digest: str):
    path.mkdir()
    config = replace(
        _daemon_config(path),
        shared_roots={
            "images": {
                "host_path": str(root),
                "access": "ro",
                "container_path": None,
                "qualification": {"kind": "input_directory"},
            }
        },
    )
    LocalDaemon.initialize(config)
    identity, _ = _owner_ids(config)
    request = {
        "execution": {
            "image": {
                "sha256": digest,
                "location": {
                    "root_id": "images",
                    "path": digest + "/image.sif",
                },
            }
        }
    }
    with sqlite3.connect(config.control_database) as conn:
        conn.execute(
            "INSERT INTO preparation_operations(operation_id,principal_id,kind,queue_item_id,"
            "intent_digest,request_json,selected_json,child_name,state,result_json) "
            "VALUES('op','owner','run','job','intent',?,'{}','child','applied','{}')",
            (json.dumps(request),),
        )
        conn.execute(
            "INSERT INTO managed_admissions(admission_id,queue_item_id,coordinator_id,run_uri,"
            "intent_digest,execution_owner,state,accepted_at,authority_operation_id,revision,"
            "run_priority,enqueue_sequence) VALUES('admission','job',?,'file:///run','intent',"
            "'managed-stage','SUCCEEDED','now','op',7,1,1)",
            (identity,),
        )
    retain_preparation_path(root / digest, coordinator_id=identity, operation_id="op")
    return config, dict(
        coordinator_id=identity,
        operation_id="op",
        state="applied",
        intent_digest="intent",
        admission_id="admission",
        revision=7,
        admission_state="SUCCEEDED",
    )


def test_shared_offline_retirement_is_recoverable_and_fences_replay(
    tmp_path, monkeypatch
):
    root = tmp_path / "images"
    digest = hashlib.sha256(b"test").hexdigest()
    image = root / digest / "image.sif"
    image.parent.mkdir(parents=True)
    image.write_bytes(b"test")
    image.chmod(0o444)
    source = tmp_path / "source" / digest
    source.mkdir(parents=True)
    one, first = _owner(tmp_path / "a", root, digest)
    two, second = _owner(tmp_path / "b", root, digest)
    retain_preparation_path(
        source, coordinator_id=first["coordinator_id"], operation_id="op"
    )
    owners = {first["coordinator_id"]: one, second["coordinator_id"]: two}
    plan = "a" * 64
    with (
        _acquire_lock(one.coordinator_root),
        pytest.raises(QueueServiceError, match="locked"),
    ):
        with image_retirement.image_maintenance(root, owners):
            pytest.fail("active owner")
    with image_retirement.image_maintenance(
        root, {first["coordinator_id"]: one}
    ) as session:
        with pytest.raises(QueueConflictError, match="unresolved"):
            session.retire(digest, operations=[first], no_replay_plan_sha256=plan)
    with image_retirement.image_maintenance(root, owners) as session:
        with pytest.raises(QueueConflictError, match="revision"):
            session.retire(
                digest,
                operations=[first, {**second, "revision": 6}],
                no_replay_plan_sha256=plan,
            )
        with sqlite3.connect(two.control_database) as db:
            db.execute("UPDATE managed_admissions SET state='WAITING'")
        with pytest.raises(QueueConflictError, match="unsettled"):
            session.retire(
                digest, operations=[first, second], no_replay_plan_sha256=plan
            )
        with sqlite3.connect(two.control_database) as db:
            db.execute("UPDATE managed_admissions SET state='SUCCEEDED'")
        with monkeypatch.context() as patch:

            def interrupted(*args, **kwargs):
                raise InterruptedError

            patch.setattr(image_retirement, "_release_image_pin", interrupted)
            with pytest.raises(InterruptedError):
                session.retire(
                    digest, operations=[first, second], no_replay_plan_sha256=plan
                )
    assert preparation_path_is_retained(image)
    for config in owners.values():
        with sqlite3.connect(config.control_database) as db:
            with pytest.raises(QueueConflictError, match="retired"):
                image_retirement.require_replayable(db, "op")
            image_retirement.require_replayable(db, "new-op")
            assert db.execute("SELECT state FROM managed_admissions").fetchone() == (
                "SUCCEEDED",
            )
    with image_retirement.image_maintenance(root, owners) as session:
        decisions = session.retire(
            digest, operations=[first, second], no_replay_plan_sha256=plan
        )
        assert (
            session.retire(
                digest,
                operations=[first, second],
                no_replay_plan_sha256=plan,
                check_only=True,
            )
            == decisions
        )
    assert not preparation_path_is_retained(image)
    assert preparation_path_is_retained(source)
    assert image.read_bytes() == b"test"
    with pytest.raises(QueueServiceError, match="session"):
        session.retire(digest, operations=[first, second], no_replay_plan_sha256=plan)


@pytest.mark.parametrize("failed", [True, False])
def test_terminal_child_requires_assignment_release_and_explicit_failure_abandonment(
    tmp_path, failed
):
    root = tmp_path / "images"
    digest = hashlib.sha256(b"test").hexdigest()
    image = root / digest / "image.sif"
    image.parent.mkdir(parents=True)
    image.write_bytes(b"test")
    image.chmod(0o444)
    config, op = _owner(tmp_path / "owner", root, digest)
    state = "failed" if failed else "applied"
    op.update(state=state, admission_id=None, admission_state=None, revision=None)
    with sqlite3.connect(config.control_database) as db:
        db.execute(
            "UPDATE preparation_operations SET kind='prepare_run', queue_item_id=NULL,"
            "child_admission_id='admission', selected_json=?, state=?",
            (json.dumps({} if failed else {"action_verification": {}}), state),
        )
        db.execute(
            "UPDATE managed_admissions SET state=?",
            ("FAILED" if failed else "SUCCEEDED",),
        )
        db.execute(
            "INSERT INTO recovery_operations VALUES('id','operator','{}','hash','time','pending',NULL,'{}')"
        )
    with image_retirement.image_maintenance(
        root, {op["coordinator_id"]: config}
    ) as session:

        def retire(abandon=False):
            return session.retire(
                digest,
                operations=[op],
                abandon_failed=abandon,
                no_replay_plan_sha256="c" * 64,
            )

        with pytest.raises(QueueConflictError, match="recovery"):
            retire(failed)
        with sqlite3.connect(config.control_database) as db:
            db.execute("UPDATE recovery_operations SET state='superseded'")
        with sqlite3.connect(config.execution_database) as db:
            db.execute(
                "INSERT INTO coordinator_assignments(assignment_id,identity_json,run_uri,stage_work_id,state,receipt_json) VALUES('id','{}','file:///run','work','logical_released','{}')"
            )
        with pytest.raises(QueueConflictError, match="resident assignment"):
            retire(failed)
        with sqlite3.connect(config.execution_database) as db:
            db.execute("UPDATE coordinator_assignments SET state='released'")
        if failed:
            with pytest.raises(QueueConflictError, match="recoverable"):
                retire()
        assert preparation_path_is_retained(image)
        assert retire(failed)[0]["operation"] == op
        assert not preparation_path_is_retained(image)
