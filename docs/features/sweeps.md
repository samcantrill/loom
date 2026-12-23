# Deterministic sweeps

`loom.pipeline.sweep` expands manual or grid specifications into ordered ordinary
runs. Trial identity, parameter values, provider identity, authored spec and
provenance remain in `sweep.json`, `trials.json` and `sweep-spec.json`. Planning
performs no preparation, service startup or execution. `write_sweep_plan` writes
those artifacts and rejects incompatible existing plans.

## Trial specification

A manual specification preserves authored trial order:

```json
{
  "schema_version": 2,
  "mode": "manual",
  "sweep_id": "comparison",
  "run_uri_root": "file:///absolute/protected/runs",
  "trials": [
    {"name": "first", "overrides": {"pipeline.name": "first"}},
    {"name": "second", "overrides": {"pipeline.name": "second"}}
  ]
}
```

For grid expansion, replace `mode` with `grid` and `trials` with a `grid` mapping
from override paths to lists of values. Axis order and value order are authored
order; the rightmost axis varies fastest. Canonical trial IDs are `trial-0001`,
`trial-0002`, and so on. `max_generated_trials` bounds expansion before dispatch.
Provider trial IDs, override expressions and trial metadata remain in the plan;
no metric ranking or automatic scientific selection is performed.

New specifications default to version 2. A sweep ID identifies one execution
in a protected run store. Use a fresh ID for an independent experiment and
`sweep_name` for a reusable description. The generated spec includes
`axis_order` for grids and `override_order` for each manual trial. Loom checks
the ordered overrides against the proposal before execution. Use the same
order for overrides of a parent and its child.

Logical IDs stay local to a sweep. Physical run names in version 2 use
`s-<SHA-256 of the UTF-8 sweep ID>-<trial ID>` beneath the protected
root. Version 1 preserves the recorded bare trial names for replay. Give
legacy sweeps separate roots. For a version 1 spec previously sorted on
write, use the original authored ordering and verify against both
manifests before replay.

## Run and inspect

```sh
loom sweep plan sweep.json --sweep-dir sweep-state
loom sweep run sweep.json --config pipeline.yaml --deployment deployment.json \
  --sweep-dir sweep-state
loom sweep status sweep-state --deployment deployment.json
loom sweep collect sweep-state
```

Config and overlay paths are relative to the deployment's selected project
source, whose closure must include them. Preparation uses the exact selected
source and preparation profile, including an explicitly configured local policy;
portable preparation remains the default. Stages must be importable project
objects and parameters must be serializable. Each planned trial URI must equal
the selected protected run-store root plus its planned run name. Conflicting roots fail
preparation; the adapter never silently relocates existing experiments.

The run CLI supports ordered `--overlay` and `--set` inputs, then applies the
trial's overrides. Preparation, composition, selectors, reuse, resource and
reliability policies retain their native owners. A failed trial does not prevent
later trials from being selected. A stage's explicit early-stop signal is
reported as `early_stopped` and counts toward successful aggregate completion;
ordinary cancellation remains `cancelled`.

A waiting sweep defaults to one outstanding trial. Use `--max-in-flight 2`
or `run_sweep(..., max_in_flight=2)` to let B reach admission while A runs.
The window counts retained requests with uncertain replies and accepted
nonterminal trials. Selection reserves each slot under the manifest lock.
Each send and each observation runs after releasing that lock. A terminal
admission frees its slot while the caller continues to collect the native
per-role cleanup result. Concurrent invocations reuse the same trial identities.

With a wider waiting window, `--timeout` bounds the invocation. The deployment's
observation limit starts after the initial submissions. Trials use independent
status reads. A later terminal receipt can free its slot while an earlier
request is outstanding. Closing the observer lets each pending read release
its client when the exchange returns. A deadline, interruption
or blocked admission detaches the observer. The manifest preserves each accepted
operation and each intent awaiting confirmation. Explicitly run the same sweep
to resume. The status field `metadata.submission_state` on each trial distinguishes
`unselected`, `intent_retained`, `uncertain`, `accepted` and `rejected`.
A saved intent without an acceptance receipt may have been sent before the
caller stopped. Only the execution entry point can send that request again.

`--no-wait` submits selected trials without waiting for their workers. Its
timeout and the default single-trial waiting timeout apply to each native call.
Closing a caller preserves accepted work and leaves later unselected trials
available for an explicit resume. Explicit
cancellation uses the native operation reference. Status without a deployment
reads retained observations and available local run projections; supply the same
deployment to refresh operations. Collection reopens the retained native deployment for a read of committed
artifact facts, including reused outputs, without submitting work or requiring a
legacy artifact index. It selects no best trial and reads no artifact payloads.

## Python

```python
from loom.coordinator import RunRequest
from loom.deployment import load_deployment
from loom.queue.preparation import PrepareRunRequest
from loom.pipeline.sweep import plan_sweep_from_file, run_sweep

selection = load_deployment("deployment.json")
plan = plan_sweep_from_file("sweep.json")
template = RunRequest(PrepareRunRequest(
    "template", "template", selection.source, "pipeline.yaml",
    selection.preparation_profile,
    run_options={"selectors": {"only": ["train"]}},
), "template")
summary = run_sweep(plan, request_template=template,
                    deployment="deployment.json", sweep_dir="sweep-state")
```

Templates require native `mode="exact"`; reconciled submissions are rejected
before sweep state is written or work is sent because they derive their target
instead of using the sweep's planned trial URI. Their retry policy is never
silently replaced. Template operation, admission and run-name identifiers are
replaced per trial.
The exact native request and deployment reference are committed before transmission.
New v2 plans use `dispatch.sqlite` alongside immutable `sweep.json` and `trials.json`.
SQLite updates one trial at a time and indexes outstanding slots. The coordinator
remains authoritative for execution. `read_sweep_plan` and `read_sweep_manifest`
project these records into `metadata.native_runs` for existing consumers.
V1 plans retain inline JSON and their original run names.

Use a local filesystem supporting durable SQLite transactions and file locks for
the sweep directory. Keep the directory together and stop writers before copying.
Missing, mismatched or damaged state blocks dispatch. Restore the full directory
and reconcile with the coordinator before resuming. A fresh directory loses the
retained operation IDs. Scientific artifact storage can be remote.

`run_sweep(..., stop_on_failure=True)` stops issuing work after an unsuccessful
trial. This requires `wait=True` and `max_in_flight=1`. The default continues
independent trials. Run `uv run python -m tools.benchmark_sweep 32 64 128` from
a development checkout to compare persistence with immediate simulated replies.
The reported size is the final footprint, excluding transient journals.
Responses retain operation/admission references and separate cleanup evidence.
Replaying the same sweep reuses the exact IDs even if the acceptance response
was lost. Changed invocation intent conflicts; a failed admission is observed
without requesting another attempt. Rewriting a compatible plan preserves these
references. The coordinator owns readiness, placement, workers and finalization.

`observe_sweep(plan, client=client, sweep_dir=...)` refreshes only selected native
operations. A request saved before transmission may have no native operation yet;
status keeps its retained uncertainty or dispatch failure and continues refreshing
later trials. It does not submit the missing request. Missing previously accepted
work, a missing admission after finding its operation, and other coordinator
errors still propagate. `cancel_sweep_trial(sweep_dir, trial_id, client=client)` delegates to
native run cancellation and returns its independent control operation.
`retry_sweep_trial(..., retry_failed_revision=revision, client=client)` durably
retains and submits explicit failed-revision authorization through the native
capability. This is available only for authorities supporting that capability;
ordinary replay and observer reconnect never infer it. Retrying the same revision
uses the native replay contract and does not create another experiment.

The old direct runner, whole-run queue dispatcher, factory callbacks,
`--queue-config` and `--queue-name` inputs have been removed. Use serializable
project configuration and native deployment selection.

The complete synthetic example is
[deterministic-sweep](../../examples/experiments/deterministic-sweep/README.md):

```sh
uv run --extra config python examples/experiments/deterministic-sweep/run_sweep.py
```

Bayesian optimization, domain-specific metrics and a separate sweep scheduler
are outside this module's scope.

### Integer ranges

A v2 grid axis accepts a nonempty list or a compact integer range. For
example, `{"seed":{"range":{"start":0,"stop":100,"step":2}}}` proposes
the 50 even integers from 0 to 98. Only `stop` is required. `start` defaults
to 0 and `step` to 1. Descending ranges require a negative step. Booleans,
floats, empty ranges, unknown fields and zero steps are invalid.

The Cartesian product size is checked against `max_generated_trials`
(default 100) before expansion. The authored representation stays compact.
The eager ordered trial manifest still materializes all planned trials.
A list of objects such as different shard revisions remains an explicit list.

## Indexed planning and serial execution

Use `plan_sweep_indexed` to open a finite grid without generating any trial
records. It applies the same guard and rejects counts above the signed SQLite
integer limit. The definition digest starts with `indexed-v1:` and covers the
ordered axes or manual overrides, provider version, rendering, cardinality and
placement. Keep the eager manifest readers for existing sweep directories.

```python
from loom.pipeline.sweep import (
    GridSweepSpec, Selection, create_dispatch, plan_sweep_indexed, read_dispatch,
)

spec = GridSweepSpec(
    sweep_id="run-42",
    grid={"seed": {"range": {"stop": 1_000_000}}},
    max_generated_trials=1_000_000,
    run_uri_root="file:///private/runs",
)
indexed = plan_sweep_indexed(spec)
chosen = Selection.from_positions([17, 64], count=indexed.count)
assert [trial.trial_id for trial in indexed.iter_trials(chosen)] == [
    "trial-0018", "trial-0065",
]
session = create_dispatch(indexed, selection=chosen, directory="run-42")
assert session.summary().selected_count == 2
# Use an exact native template and the matching protected run root.
summary = session.run(request_template=template, deployment="deployment.json")
for row in session.iter_results(revision=summary.revision):
    print(row.position, row.run_uri, row.state)
```

Positions are zero-based. `Selection.all(count)` is the default. An explicit
empty selection sends nothing. `Selection.from_intervals([(10, 20)], count=n)`
uses half-open intervals. `Selection.from_masks([(10, 5)], count=n)` selects
10 and 12. Supply increasing, distinct positions. `chosen.stride(rank, workers)`
assigns selected **ordinals** to a worker and preserves their original positions.
Users of separate worker assignments must fence prior workers before changing
the assignment. A running dispatch keeps its original selection throughout.

Regular progressions use constant space. Irregular positions stream into a
private fixed-width disk index with direct lookup by ordinal. The dispatch
directory retains the irregular index as `positions.bin`. No rows are inserted
for pending or excluded positions. `iter_status(after_position=17, limit=64)`
includes selected pending positions. `iter_results()` streams reservations only,
including uncertain and failed results. A revision change between pages fails
the export. Restart from a fresh summary for a consistent export. Each page
releases its transaction before returning results to the consumer.

### Manual bindings

A manual list uses memory proportional to the authored settings. Projects that
already keep verified pages can provide a trusted in-process renderer to
`plan_sweep_indexed(spec, proposal_at=render, provider_digest=digest)`. The
spec supplies the position count and placement. The renderer replaces the
built-in proposal for that position. It must return a `TrialProposal` with
`trial_index=position` and valid ordered overrides. Bind the digest to the
immutable input and rendering version. Check the page hash, original position
and inputs when rendering. Loom never imports a callable from saved artifacts.

The serial dispatcher renders only new reservations. Recovery uses the exact
saved request even when the calling process has changed. Use
`indexed.run_uri_at(position)` to check placement without invoking a renderer.
Unselected positions carry no success claim. The consuming project verifies
scientific output pins and coverage, including reusable outputs.

### Recovery and storage

Indexed dispatch supports one active native operation. For the existing
multi-operation window use the eager API. One controller at a time holds the
local sweep lock. `read_dispatch("run-42")` inspects the last committed
projection without a controller or a live coordinator. Keep this state on
qualified local storage with file locks, durable atomic replacement and SQLite
rollback journals. Use separate directories for eager and indexed formats.

The indexed header, versioned as `loom.indexed.dispatch.v1`, binds a generation,
definition and selection. The SQLite cursor advances in the same transaction as
the retained request. Loom checks the deployment, template and coordinator
owner, observes a retained operation before sending, and allows a resend only
for the original exact intent if that operation was never known accepted and
the coordinator reports that exact operation missing. Uncertainty, including
incomplete cleanup, blocks further reservations. Settled admissions with
matching evidence require no further coordinator call. A failed or cancelled
admission stops the default run. Setting `stop_on_failure=False` permits later
independent work. Replay never authorizes failed admission retry. For eligible
failed work explicitly plan a new sweep ID and generation. A controller
interrupt leaves any reservation available for reconciliation.

Store `session.generation`, `indexed.definition_digest` and
`chosen.digest` independently before the first run. Pass the recorded
`generation=` on resume to require existing state. The progress witness defaults
to a sibling file named `.run-42.witness` in this example. Pass `witness=` to
both creation and inspection to use another local path outside the dispatch
directory. Retain it independently of any restore of that directory. An older
database, lost row, missing witness or changed selection blocks dispatch.
Cold recovery scans the reserved rows with bounded memory. A simultaneous
rollback of the database **and** its independent witness cannot be detected
locally. After such a restore reconcile against execution authority before
allowing submissions.

### Indexed CLI

The opt-in commands use a file with one increasing global position per line.
Pass the same selection at planning and execution. Omit the file in both
commands to select all positions.

```sh
printf '17\n64\n' > positions.txt
loom sweep plan spec.json --indexed --positions positions.txt --sweep-dir run-42
loom sweep run spec.json --indexed --positions positions.txt --sweep-dir run-42 \
  --config pipeline.yaml --deployment deployment.json
loom sweep status run-42 --indexed --format json
loom sweep collect run-42 --indexed --format json > results.jsonl
```

Indexed status emits a summary. Indexed collection emits that summary followed
by one JSON line per reservation with its original position, run URI, state,
observation and cleanup. Check the command's exit status before using the
output. Indexed collection exports retained evidence and leaves artifact
validation to the consuming project.

Run `uv run python -m tools.benchmark_indexed_sweep` to check opening costs
and the last 64 proposals for two grid sizes. Add `--recover 10000` for a
synthetic 9,999-success prefix and one lost reply. The probe uses temporary
local storage and synthetic responses. It reports Python allocation peaks,
Linux process RSS samples and file sizes separately.
