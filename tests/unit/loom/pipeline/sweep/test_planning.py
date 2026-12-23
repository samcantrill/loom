"""Unit tests for deterministic sweep planning."""

from __future__ import annotations

from pathlib import Path

import pytest

from loom.pipeline.sweep import (
    DEFAULT_MAX_GENERATED_TRIALS,
    GridSweepSpec,
    ManualSweepSpec,
    ManualTrialSpec,
    SweepManifestError,
    SweepProtocolError,
    build_trial_id,
    build_trial_run_uri,
    check_existing_sweep_plan,
    parse_sweep_spec,
    plan_sweep,
    read_sweep_manifest,
    read_sweep_plan,
    read_trials_manifest,
    trial_override_expressions,
    write_sweep_plan,
)


def test_grid_plan_is_deterministic_and_writes_manifests(tmp_path: Path) -> None:
    spec = GridSweepSpec(
        schema_version=1,
        sweep_id="sweep-grid",
        sweep_name="grid",
        run_uri_root="file:///tmp/loom/sweeps/sweep-grid",
        grid={
            "pipeline.lr": [0.1, 0.01],
            "pipeline.seed": [1, 2],
        },
        metadata={"owner": "unit"},
    )

    first = plan_sweep(spec, created_at="2026-05-14T00:00:00Z")
    second = plan_sweep(spec, created_at="2026-05-14T00:00:00Z")

    assert [trial.to_dict() for trial in first.trials] == [
        trial.to_dict() for trial in second.trials
    ]
    assert [trial.trial_id for trial in first.trials] == [
        "trial-0001",
        "trial-0002",
        "trial-0003",
        "trial-0004",
    ]
    assert [trial.proposal_overrides for trial in first.trials] == [
        {"pipeline.lr": 0.1, "pipeline.seed": 1},
        {"pipeline.lr": 0.1, "pipeline.seed": 2},
        {"pipeline.lr": 0.01, "pipeline.seed": 1},
        {"pipeline.lr": 0.01, "pipeline.seed": 2},
    ]
    assert first.trials[0].run_uri == "file:///tmp/loom/sweeps/sweep-grid/trial-0001"
    assert first.trials[0].provider_trial_id == "grid-0001"
    assert first.trials[0].metadata["override_expressions"] == (
        "pipeline.lr=0.1",
        "pipeline.seed=1",
    )

    paths = write_sweep_plan(first, tmp_path)

    assert read_sweep_manifest(paths.sweep_manifest_path) == first.sweep_manifest
    assert (
        read_trials_manifest(paths.trials_manifest_path, sweep_id="sweep-grid")
        == first.trials_manifest
    )
    assert paths.authored_spec_path.read_text(encoding="utf-8")
    readback = read_sweep_plan(tmp_path)
    assert readback.compatible
    assert readback.sweep_manifest == first.sweep_manifest
    assert readback.trials_manifest == first.trials_manifest


def test_manual_plan_preserves_names_external_ids_and_metadata() -> None:
    spec = ManualSweepSpec(
        sweep_id="sweep-manual",
        run_uri_root="file:///tmp/loom/sweeps/manual",
        trials=(
            ManualTrialSpec(
                name="baseline",
                provider_trial_id="external-17",
                overrides={"pipeline.variant": "baseline"},
                metadata={"source": "external-generator"},
            ),
            ManualTrialSpec(
                name="ablated",
                overrides={"pipeline.variant": "ablated", "pipeline.enabled": False},
            ),
        ),
    )

    plan = plan_sweep(spec, created_at="2026-05-14T00:00:00Z")

    assert [trial.trial_id for trial in plan.trials] == ["trial-0001", "trial-0002"]
    assert plan.trials[0].provider_trial_id == "external-17"
    assert plan.trials[0].metadata["trial_name"] == "baseline"
    assert plan.trials[0].metadata["source"] == "external-generator"
    assert plan.trials[1].provider_trial_id == "manual-0002"
    assert plan.trials[1].metadata["trial_name"] == "ablated"
    assert plan.trials[1].proposal_overrides == {
        "pipeline.variant": "ablated",
        "pipeline.enabled": False,
    }


def test_trial_guard_defaults_to_one_hundred_and_allows_explicit_override() -> None:
    values = list(range(DEFAULT_MAX_GENERATED_TRIALS + 1))
    guarded = GridSweepSpec(
        sweep_id="too-large",
        grid={"pipeline.seed": values},
    )

    with pytest.raises(SweepProtocolError, match="generated trial count 101"):
        plan_sweep(guarded)

    explicit = GridSweepSpec(
        sweep_id="allowed-large",
        grid={"pipeline.seed": values},
        max_generated_trials=DEFAULT_MAX_GENERATED_TRIALS + 1,
    )
    plan = plan_sweep(explicit)

    assert len(plan.trials) == DEFAULT_MAX_GENERATED_TRIALS + 1
    assert plan.trials[-1].trial_id == "trial-0101"


def test_parse_sweep_spec_normalizes_grid_and_manual_payloads() -> None:
    grid = parse_sweep_spec(
        {
            "schema_version": 1,
            "mode": "grid",
            "sweep_id": "grid",
            "grid": {"pipeline.x": [1, 2]},
        }
    )
    manual = parse_sweep_spec(
        {
            "schema_version": 1,
            "mode": "manual",
            "sweep_id": "manual",
            "trials": [{"overrides": {"pipeline.x": 1}}],
        }
    )

    assert isinstance(grid, GridSweepSpec)
    assert isinstance(manual, ManualSweepSpec)


def test_spec_from_dict_wraps_unsupported_modes() -> None:
    with pytest.raises(SweepProtocolError, match="unsupported sweep mode"):
        GridSweepSpec.from_dict(
            {
                "schema_version": 1,
                "mode": "adaptive",
                "sweep_id": "bad-mode",
                "grid": {"pipeline.x": [1]},
            }
        )


def test_override_paths_use_existing_override_parser() -> None:
    with pytest.raises(SweepProtocolError, match="invalid override path"):
        GridSweepSpec(sweep_id="bad", grid={"pipeline..value": [1]})

    assert trial_override_expressions({"pipeline.name": "abc"}) == (
        'pipeline.name="abc"',
    )


def test_trial_id_and_run_uri_helpers_validate_inputs() -> None:
    assert build_trial_id(0) == "trial-0001"
    assert build_trial_run_uri("file:///tmp/sweep/", "trial-0001") == (
        "file:///tmp/sweep/trial-0001"
    )

    with pytest.raises(SweepProtocolError):
        build_trial_id(-1)
    with pytest.raises(SweepProtocolError):
        build_trial_run_uri("", "trial-0001")


def test_write_sweep_plan_rejects_incompatible_existing_plan(tmp_path: Path) -> None:
    first = plan_sweep(
        GridSweepSpec(
            sweep_id="sweep",
            run_uri_root="file:///tmp/sweep",
            grid={"pipeline.x": [1]},
        ),
        created_at="2026-05-14T00:00:00Z",
    )
    write_sweep_plan(first, tmp_path)

    changed = plan_sweep(
        GridSweepSpec(
            sweep_id="sweep",
            run_uri_root="file:///tmp/sweep",
            grid={"pipeline.x": [1, 2]},
        ),
        created_at="2026-05-14T00:00:00Z",
    )

    check = check_existing_sweep_plan(tmp_path, expected_plan=changed)
    assert not check.compatible
    assert {diagnostic.code for diagnostic in check.diagnostics} == {
        "trial_count_mismatch",
        "trial_plan_mismatch",
    }
    with pytest.raises(SweepManifestError, match="trial_plan_mismatch"):
        write_sweep_plan(changed, tmp_path)


@pytest.mark.parametrize(
    "spec",
    [
        {"mode": "grid", "grid": {"z": [1, 2], "a": [3, 4]}},
        {
            "mode": "manual",
            "trials": [{"overrides": {"model.size": 2, "model": {"size": 3}}}],
        },
    ],
)
def test_explicit_order_survives_sorted_spec_and_trials(tmp_path, spec):
    import json
    from loom.pipeline.sweep import plan_sweep_from_file

    data = {"sweep_id": "ordered", **spec}
    original = plan_sweep(data)
    paths = write_sweep_plan(original, tmp_path)
    path = paths.authored_spec_path
    path.write_text(json.dumps(json.loads(path.read_text()), sort_keys=True))
    replay = plan_sweep_from_file(path)
    assert replay.trials == original.trials
    assert check_existing_sweep_plan(tmp_path, expected_plan=replay).compatible
    restored = read_trials_manifest(paths.trials_manifest_path)
    for a, b in zip(original.trials, restored.trials, strict=True):
        assert list(a.proposal_overrides) == list(b.proposal_overrides)
        assert (
            trial_override_expressions(b.proposal_overrides)
            == a.metadata["override_expressions"]
        )


def test_order_is_validated(tmp_path):
    import json

    spec = {"mode": "grid", "grid": {"z": [1, 2], "a": [3, 4]}, "sweep_id": "ordered"}
    with pytest.raises(SweepProtocolError, match="axis_order"):
        plan_sweep(dict(spec, axis_order=["z", "z"]))
    with pytest.raises(SweepProtocolError, match="reserved"):
        plan_sweep(
            ManualSweepSpec(
                "ordered",
                [ManualTrialSpec({"x": 1}, metadata={"override_expressions": []})],
            )
        )
    path = write_sweep_plan(plan_sweep(spec), tmp_path).trials_manifest_path
    payload = json.loads(path.read_text())
    payload["trials"][0]["metadata"]["override_expressions"].reverse()
    path.write_text(json.dumps(payload))
    assert not read_sweep_plan(tmp_path).compatible


def test_physical_placement_and_legacy_replay():
    def first(name, version):
        return plan_sweep(
            GridSweepSpec(name, {"x": [1]}, schema_version=version),
            run_uri_root="file:///runs",
        ).trials[0]

    one, two = first("first", 2), first("second", 2)
    assert one.trial_id == two.trial_id == "trial-0001"
    assert one.run_uri != two.run_uri
    assert one.run_uri == first("first", 2).run_uri
    assert first("first", 1).run_uri == "file:///runs/trial-0001"


@pytest.mark.parametrize(
    "bounds",
    [
        {"stop": True},
        {"stop": 1.5},
        {"start": 1},
        {"stop": 0},
        {"stop": 4, "step": -1},
        {"stop": 4, "step": 0},
        {"stop": 2, "extra": 1},
        {"stop": "10"},
    ],
)
def test_strict_ranges(bounds):
    with pytest.raises(SweepProtocolError):
        plan_sweep(
            {"mode": "grid", "sweep_id": "range", "grid": {"seed": {"range": bounds}}}
        )


def test_cardinality_guard_before_allocation():
    with pytest.raises(SweepProtocolError, match="exceeds max_generated_trials"):
        plan_sweep(
            {
                "mode": "grid",
                "sweep_id": "large",
                "grid": {
                    "a": {"range": {"stop": 10**24}},
                    "b": {"range": {"stop": 10**24}},
                },
            }
        )


def test_ranges_equivalent_to_explicit_lists(tmp_path):
    from loom.pipeline.sweep import plan_sweep_from_file

    def make(seeds):
        return plan_sweep(
            {
                "mode": "grid",
                "sweep_id": "mixed",
                "grid": {"seed": seeds, "axis": ["001", None, {"x": True}]},
            }
        )

    declared = {"range": {"start": 9, "stop": 0, "step": -2}}
    compact = make(declared)
    assert compact.trials == make([9, 7, 5, 3, 1]).trials
    paths = write_sweep_plan(compact, tmp_path)
    assert plan_sweep_from_file(paths.authored_spec_path).trials == compact.trials
    assert compact.authored_spec["grid"] == {
        "seed": declared,
        "axis": ("001", None, {"x": True}),
    }
