from dataclasses import replace
from threading import Event, get_ident

import pytest

from loom.pipeline.executors.slurm.commands import FakeSlurmCommandRunner
from loom.pipeline.executors.slurm.ready_stage import ReadyStageState
from loom.queue._agent_slurm import AgentSlurmJobs
from tests.unit.loom.queue.test_agent_slurm import _profile, _task
from tests.unit.loom.queue.test_agent_slurm_storage import drive_until


@pytest.mark.parametrize("uncertain", [False, True])
def test_peer_can_submit_after_return_before_original_task_is_revisited(tmp_path, monkeypatch, uncertain):
    runner = FakeSlurmCommandRunner(scripted_results={"sbatch": [TimeoutError()]} if uncertain else {})
    profile = replace(_profile(runner, tmp_path, retention_bytes=4 * 65 * 1024**2), max_outstanding=3)
    AgentSlurmJobs.initialize(tmp_path)
    agent = AgentSlurmJobs(tmp_path, (profile,), asynchronous_preparation=True)
    first, peer = _task(profile), _task(profile, key="2")
    entered, release, returned = Event(), Event(), Event()
    calls, journal_threads = [], []
    sbatch = runner.sbatch
    persist = agent.journal._record_outcome
    owner = get_ident()

    def submit(script, **kwargs):
        calls.append(script.name)
        if script.name == "assignment-1.sh":
            entered.set()
            assert release.wait(10)
            try:
                return sbatch(script, **kwargs)
            finally:
                returned.set()
        assert returned.is_set()
        return sbatch(script, **kwargs)

    def record(*args, **kwargs):
        journal_threads.append(get_ident())
        return persist(*args, **kwargs)

    monkeypatch.setattr(runner, "sbatch", submit)
    monkeypatch.setattr(agent.journal, "_record_outcome", record)
    barriers = set()
    def acknowledge(value):
        if value["submission"]["state"] == "submitting":
            barriers.add(value["assignment"]["assignment_id"])
        return {"sequence": value["sequence"], "cancel_requested": False}

    try:
        drive_until(lambda: agent.step(first, acknowledge), entered.is_set)
        drive_until(lambda: agent.step(peer, acknowledge), lambda: "assignment-2" in barriers)
        assert agent.journal.read("operation-2").state is ReadyStageState.INTENT
        assert calls == ["assignment-1.sh"]
        release.set()
        assert returned.wait(3)
        drive_until(lambda: agent.step(peer, acknowledge),
                    lambda: agent.journal.read("operation-2").job_id is not None, seconds=2)
        original = agent.journal.read("operation-1")
        assert original.state is (ReadyStageState.UNKNOWN if uncertain else ReadyStageState.ACCEPTED)
        assert (original.job_id is None) == uncertain
        assert journal_threads and set(journal_threads) == {owner}
        agent.step(first, acknowledge)
        assert calls == ["assignment-1.sh", "assignment-2.sh"]
    finally:
        release.set()
        agent.close()
