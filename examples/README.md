# Loom Examples

These examples show supported `loom` behavior through small, domain-neutral
projects. Project code owns concrete stages and recipes; `loom` owns artifact
records, local execution, provenance snapshots, and same-run resume decisions.

Examples are organized by user goal. Root Loom groups focus on runtime
workflows that consume authored config through the external `weave` dependency.
Each group has its own README with the runnable examples and what each one
demonstrates. Storage keeps extension contracts separate from individual
provider concepts.

## Reading project settings

The [local example](execution/local/run_pipeline.py) reads the pipeline through
Weave's read-only view. From the repository root you can inspect the same graph
without running any stages.

```python
from weave import compose_config

composed = compose_config("examples/execution/local/pipeline.yaml")
cfg = composed.cfg
print(cfg.pipeline.name)
print([stage.name for stage in cfg.pipeline.stages])
```

Pass the full `composed` object to `prepare_managed_run` so Loom can retain
the recipe and its provenance. See [configuration](../docs/features/config.md)
for the plain-data and reporting interfaces.

## CLI Workflows

| Group | Primary user-facing workflows |
| --- | --- |
| [Execution](execution/README.md) | Runtime-profile runs, subprocess execution, Docker container execution, offline-first import, and SLURM dry-run/live command flows. |
| [Experiments](experiments/README.md) | Deterministic manual sweep planning, execution, status, and collection. |
| [Extensions](extensions/README.md) | Observe-only event sinks, including direct registration and an opt-in Discord webhook package. |
| [Operations](operations/README.md) | Authority lifecycle, diagnostics, run catalog comparison, bundle portability, candidate-only cleanup, and live SLURM job commands. |
| [Storage](storage/README.md) | Fake backend capability/operation evidence and explicit checksum-verified local materialization. |

## Public Python API Workflows

| Group | Primary public Python surfaces |
| --- | --- |
| [Execution](execution/README.md) | Native run lifecycle and reuse planning and `RunOptions` construction and validation. |
| [Operations](operations/README.md) | Captured-log execution setup and authority-backed resource coordination APIs. |
| [Storage](storage/README.md) | Backend registry contracts and explicit local artifact materialization. |

Internal demos stay in-repo for regression coverage, but the primary catalog
excludes support-only workflows that rely on service fixtures or synthetic
state seeding.

Run smoke examples from the repository root with the commands listed in each
group README.

Set `LOOM_EXAMPLE_OUTPUT_ROOT=/tmp/loom-examples` to redirect generated
example outputs. Execution and operations examples also accept
`LOOM_EXAMPLE_RUN_ROOT` for run directories.

## Validation Tiers

- `smoke`: fast runnable examples covered by the docs/example smoke harness.
- `full`: runnable examples that are useful but broader than the smoke path;
  these use named integration or e2e evidence, often in the config-extra
  optional-dependency test leg.
- `manual`: illustrative examples that cannot run in the default environment and
  must document why in their manifest.

## Manifest Inventory Contract

Each `example.yaml` manifest includes these docs-owned catalog fields:

- `public_surfaces`: one or more public surfaces demonstrated by the example.
- `owner_docs`: one or more repo-relative docs that own the example contract
  (group README and feature-coverage docs where applicable).
- `owner_stages`: one or more owning roadmap stages (`v0`, `v1`, ...).
- `validation_path`: required path-style evidence pointer for what proves the example.
- `validation_command`: preferred pytest command for smoke coverage. Smoke
  examples keep this command even when `validation_path` points at stronger
  representative integration or e2e evidence.
- `prerequisites` / `manual_rationale`: required for manual or illustrative
  examples to explain why default execution cannot run.

V6/v7 SLURM and submitted-operation example coverage is tracked in
[`docs/features/slurm-example-coverage.md`](../docs/features/slurm-example-coverage.md).
V10 user-facing authority workflow coverage is tracked in
[`docs/features/authority-example-coverage.md`](../docs/features/authority-example-coverage.md).
V17 container executor coverage is tracked in
[`docs/features/container-example-coverage.md`](../docs/features/container-example-coverage.md).

Runnable examples stay local and synthetic. Manual SLURM examples document the
real-cluster commands and shared-filesystem assumptions but are not executed by
default validation. Future roadmap examples should be added under the user-goal
group they teach, for example `experiments/` for sweeps.
