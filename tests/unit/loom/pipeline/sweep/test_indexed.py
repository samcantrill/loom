"""Position identity, bounded lookup and immutable execution scope."""

from __future__ import annotations


import pytest

from loom.pipeline.sweep import (
    GridSweepProposalProvider,
    GridSweepSpec,
    Selection,
    SweepProtocolError,
    TrialProposal,
    plan_sweep,
    plan_sweep_indexed,
)


@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize(
    "fields",
    [
        {"mode": "grid", "grid": {"z": [{"x": True}, [3]], "a": [8, 1]}},
        {
            "mode": "manual",
            "trials": [
                {"overrides": {"parent": {"a": 1}, "parent.a": 2}, "name": "demo"},
                {"overrides": {"z": 3, "a": [4]}, "provider_trial_id": "run"},
            ],
        },
    ],
)
def test_indexed_preserves_eager_records_and_distinguishes_order(version, fields):
    raw = {**fields, "schema_version": version, "sweep_id": "check"}
    indexed = plan_sweep_indexed(raw)
    eager = plan_sweep(raw)
    assert tuple(indexed.iter_trials()) == eager.trials
    assert [indexed.run_uri_at(i) for i in range(indexed.count)] == [
        trial.run_uri for trial in eager.trials
    ]
    assert indexed.definition_digest.startswith("indexed-v1:")
    if fields["mode"] == "grid":
        other = {**raw, "grid": dict(reversed(fields["grid"].items()))}
    else:
        first, second = fields["trials"]
        other = {
            **raw,
            "trials": [
                {**first, "overrides": dict(reversed(first["overrides"].items()))},
                second,
            ],
        }
    assert plan_sweep_indexed(other).definition_digest != indexed.definition_digest
    assert (
        plan_sweep_indexed(raw, run_uri_root="file:///alternate").definition_digest
        != indexed.definition_digest
    )


def test_end_page_does_not_expand_prefix_or_bypass_guard(monkeypatch):
    visited = []
    proposer = GridSweepProposalProvider.proposal_at

    def record(provider, position):
        visited.append(position)
        return proposer(provider, position)

    monkeypatch.setattr(GridSweepProposalProvider, "proposal_at", record)
    axes = {
        "z": [{"sub": [1, 3]}, "foo"],
        "a": {"range": {"start": 500000, "stop": 0, "step": -1}},
    }
    with pytest.raises(SweepProtocolError, match="max_generated_trials"):
        plan_sweep_indexed(GridSweepSpec("s", axes))
    with pytest.raises(SweepProtocolError, match="SQLite"):
        plan_sweep_indexed(
            GridSweepSpec(
                "s", {"x": {"range": {"stop": 2**63}}}, max_generated_trials=None
            )
        )
    plan = plan_sweep_indexed(GridSweepSpec("s", axes, max_generated_trials=None))
    assert not visited
    assert plan.count == 1_000_000
    for position in (-1, True, 1.0, plan.count):
        with pytest.raises(IndexError):
            plan.trial_at(position)  # type: ignore[arg-type]
    page = list(
        plan.iter_trials(
            Selection.from_positions(
                range(plan.count - 64, plan.count), count=plan.count
            )
        )
    )
    assert visited == list(range(999936, 1000000))
    assert page[-1].trial_id == "trial-1000000"
    assert page[-1].metadata["override_expressions"] == ('z="foo"', "a=1")


def test_selection_validation_and_striding():
    selected = Selection.from_masks([(0, 0b1011), (7, 0b1)], count=8)
    assert list(selected.positions()) == [0, 1, 3, 7]
    assert selected == Selection.from_intervals([(0, 2), (3, 4), (7, 8)], count=8)
    for workers in (1, 2, 5, 7):
        groups = [
            list(selected.stride(rank, workers).positions()) for rank in range(workers)
        ]
        for rank, group in enumerate(groups):
            assert group == [0, 1, 3, 7][rank::workers]
    alternate = Selection.from_positions(
        (i for i in range(0, 1000000, 2)), count=1000000
    )
    assert alternate == Selection.all(1000000).stride(0, 2)
    assert alternate.position_at(499999) == 999998
    with pytest.raises(SweepProtocolError, match="size"):
        list(selected.positions(10))
    for invalid in ([False], [-1], [2, 1], [2, 2], [8]):
        with pytest.raises(SweepProtocolError):
            Selection.from_positions(invalid, count=8)
    with pytest.raises(SweepProtocolError):
        Selection.from_intervals([(1, 3), (2, 4)], count=8)
    with pytest.raises(SweepProtocolError):
        selected.stride(1, 1)


def test_adapter_must_bind_digest_original_position_and_valid_paths():
    spec = GridSweepSpec("s", {"x": [4, 5]})

    def render(position: int) -> TrialProposal:
        return TrialProposal(trial_index=0, overrides={"x": True})

    with pytest.raises(SweepProtocolError, match="provider_digest"):
        plan_sweep_indexed(spec, proposal_at=render)
    plan = plan_sweep_indexed(spec, proposal_at=render, provider_digest="v1")
    with pytest.raises(SweepProtocolError, match="original position"):
        plan.trial_at(1)

    def invalid(i: int) -> TrialProposal:
        return TrialProposal(trial_index=i, overrides={"=bad": 2})

    with pytest.raises(SweepProtocolError, match="invalid override"):
        plan_sweep_indexed(spec, proposal_at=invalid, provider_digest="v1").trial_at(0)
