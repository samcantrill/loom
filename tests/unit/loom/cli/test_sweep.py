"""Unit tests for ``loom sweep`` CLI helpers."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from loom.artifacts import ArtifactRef
from loom.cli.main import main
from loom.pipeline.status import RunStatus, RunStatusRecord
from loom.pipeline.stores import LocalRunStore, path_to_run_uri


pytestmark = pytest.mark.unit


def test_sweep_plan_command_writes_manifests_and_json(tmp_path: Path) -> None:
    spec = _write_spec(tmp_path)
    sweep_dir = tmp_path / "sweep"
    stdout = io.StringIO()
    stderr = io.StringIO()

    exit_code = main(
        [
            "sweep",
            "plan",
            str(spec),
            "--sweep-dir",
            str(sweep_dir),
            "--format",
            "json",
        ],
        stdout=stdout,
        stderr=stderr,
    )

    assert exit_code == 0
    assert stderr.getvalue() == ""
    payload = json.loads(stdout.getvalue())
    assert payload["schema_version"] == "loom.cli.sweep.plan.v1"
    assert payload["result"]["sweep_id"] == "cli-sweep"
    assert payload["result"]["trial_count"] == 2
    assert (sweep_dir / "sweep.json").exists()
    assert (sweep_dir / "trials.json").exists()


def test_sweep_status_and_collect_commands_read_existing_plan(
    tmp_path: Path,
) -> None:
    spec = _write_spec(tmp_path)
    sweep_dir = tmp_path / "sweep"
    assert main(["sweep", "plan", str(spec), "--sweep-dir", str(sweep_dir)]) == 0
    run_uri = path_to_run_uri(tmp_path / "runs" / "trial-0001")
    store = LocalRunStore(tmp_path / "runs")
    store.create_run(run_uri)
    from loom.pipeline.stores.sqlite_authority import SQLitePerRunAuthorityStore
    authority = SQLitePerRunAuthorityStore()
    authority.create_run(run_uri)
    authority.transition_run(run_uri, from_status=RunStatus.CREATED, to_status=RunStatus.RUNNING)
    authority.transition_run(run_uri, from_status=RunStatus.RUNNING, to_status=RunStatus.SUCCEEDED)
    store.write_run_status(
        run_uri,
        RunStatusRecord(
            run_uri=run_uri,
            status=RunStatus.FAILED,
            created_at="2026-05-14T00:00:00Z",
            updated_at="2026-05-14T00:00:01Z",
        ),
    )
    store.write_artifact_index(
        run_uri,
        {
            "build.out": ArtifactRef(
                artifact_id="build/out",
                uri=f"{run_uri}/artifacts/build/out.json",
                artifact_type="json",
            )
        },
    )

    status_stdout = io.StringIO()
    assert (
        main(
            ["sweep", "status", str(sweep_dir), "--format", "json"],
            stdout=status_stdout,
            stderr=io.StringIO(),
        )
        == 0
    )
    status_payload = json.loads(status_stdout.getvalue())
    assert status_payload["result"]["counts"]["succeeded"] == 1
    assert status_payload["result"]["counts"]["pending"] == 1

    collect_stdout = io.StringIO()
    assert (
        main(
            [
                "sweep",
                "collect",
                str(sweep_dir),
                "--include-unsupported-extraction",
                "--format",
                "json",
            ],
            stdout=collect_stdout,
            stderr=io.StringIO(),
        )
        == 0
    )
    collect_payload = json.loads(collect_stdout.getvalue())
    assert collect_payload["schema_version"] == "loom.cli.sweep.collect.v1"
    assert collect_payload["result"]["artifact_count"] == 1
    assert (
        collect_payload["result"]["trials"][0]["extraction_result"]["status"]
        == "unsupported"
    )


def test_removed_queue_selector_is_rejected(tmp_path: Path) -> None:
    stderr = io.StringIO()
    assert (
        main(
            [
                "sweep",
                "run",
                str(_write_spec(tmp_path)),
                "--config",
                "pipeline.yaml",
                "--sweep-dir",
                str(tmp_path / "state"),
                "--deployment",
                "deployment.json",
                "--queue-config",
                "queue.json",
            ],
            stderr=stderr,
        )
        != 0
    )
    assert "unrecognized arguments" in stderr.getvalue()


def _write_spec(tmp_path: Path) -> Path:
    spec = tmp_path / "sweep.json"
    payload = {
        "schema_version": 1,
        "mode": "manual",
        "sweep_id": "cli-sweep",
        "run_uri_root": path_to_run_uri(tmp_path / "runs"),
        "trials": [
            {"overrides": {"pipeline.name": "demo-a"}},
            {"overrides": {"pipeline.name": "demo-b"}},
        ],
    }
    spec.write_text(json.dumps(payload), encoding="utf-8")
    return spec


def _write_pipeline_config(tmp_path: Path) -> Path:
    config = tmp_path / "pipeline.json"
    payload = {
        "pipeline": {
            "name": "demo",
            "stages": [
                {
                    "name": "build",
                    "factory": {
                        "_target_": "tests.support.pipeline_execution_stages.JsonProducerStage"
                    },
                    "config": {"value": 1},
                    "outputs": {
                        "data": {
                            "artifact_type": "json",
                            "codec_key": "json.v1",
                        }
                    },
                }
            ],
        }
    }
    config.write_text(json.dumps(payload), encoding="utf-8")
    return config


def test_sweep_stopped_run_without_authority_is_unavailable(tmp_path: Path) -> None:
    from loom.cli.sweep import build_sweep_status_result
    from loom.cli.errors import CliError

    spec = _write_spec(tmp_path)
    sweep_dir = tmp_path / "sweep"
    assert main(["sweep", "plan", str(spec), "--sweep-dir", str(sweep_dir)]) == 0
    run_uri = path_to_run_uri(tmp_path / "runs" / "trial-0001")
    LocalRunStore(tmp_path / "runs").create_run(run_uri)
    with pytest.raises(CliError, match="authority"):
        build_sweep_status_result(sweep_dir)


def test_sweep_run_passes_waiting_window_to_dispatcher(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from loom import deployment
    from loom.pipeline import sweep
    from loom.queue.preparation import PreparationSource

    monkeypatch.setattr(deployment, "load_deployment", lambda _: SimpleNamespace(
        source=PreparationSource("shared", "project", ".", (".",)), preparation_profile="local",
    ))
    calls = []
    def dispatch(plan, **kwargs):
        calls.append((kwargs["wait"], kwargs["max_in_flight"]))
        return sweep.build_sweep_status(plan)
    monkeypatch.setattr(sweep, "run_sweep", dispatch)
    args = ["sweep", "run", str(_write_spec(tmp_path)), "--deployment", "selection.json",
            "--config", "pipeline.yaml", "--sweep-dir", str(tmp_path / "sweep"), "--max-in-flight", "2"]
    assert main(args, stdout=io.StringIO(), stderr=io.StringIO()) == 0
    assert calls == [(True, 2)]


def test_indexed_cli_bound_summary_and_streamed_selection(tmp_path, monkeypatch):
    import loom
    from loom import deployment
    from tests.unit.loom.pipeline.sweep.test_native_dispatch import _outcome, _template
    from types import SimpleNamespace

    spec = tmp_path / "spec.json"
    spec.write_text(json.dumps({
        "mode": "grid", "sweep_id": "large", "max_generated_trials": 1000000,
        "grid": {"position": {"range": {"stop": 1000000}}},
    }))
    positions = tmp_path / "selected"
    positions.write_text("17\n64\n999999\n")
    root = str(tmp_path / "state")
    source = [str(spec), "--sweep-dir", root, "--positions", str(positions)]

    def invoke(action, *options):
        out = io.StringIO()
        assert main(
            ["sweep", action, "--indexed", "--format", "json", *options],
            stdout=out, stderr=io.StringIO(),
        ) == 0
        return [json.loads(line)["result"] for line in out.getvalue().splitlines()]

    summary, = invoke("plan", *source)
    assert summary["pending_count"] == 3 and summary["unselected_count"] == 999997
    assert "trials" not in summary
    assert not (tmp_path / "state/trials.json").exists()
    monkeypatch.setattr(loom, "run", lambda request, **kw: _outcome(request))
    monkeypatch.setattr(deployment, "load_deployment", lambda path: SimpleNamespace(
        source=_template().preparation.source, preparation_profile="local",
    ))
    complete, = invoke("run", *source, "--config", "pipeline.yaml", "--deployment", "selection.json")
    assert complete["succeeded_count"] == 3
    assert invoke("status", root) == [complete]
    header, *results = invoke("collect", root)
    assert header == complete
    assert [row["position"] for row in results] == [17,64,999999]
    assert all(r["revision"] == header["revision"] for r in results)
