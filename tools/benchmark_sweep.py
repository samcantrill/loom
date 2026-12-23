"""Time real local sweep persistence with immediate, synthetic native responses."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch

from loom.pipeline.sweep import plan_sweep, run_sweep, write_sweep_plan
from tests.unit.loom.pipeline.sweep.test_native_dispatch import _outcome, _template


def measure(size: int, version: int) -> dict:
    with TemporaryDirectory() as directory:
        root = Path(directory)
        start = perf_counter()
        plan = plan_sweep(
            {
                "mode": "grid",
                "schema_version": version,
                "sweep_id": "benchmark",
                "grid": {"x": list(range(size))},
                "max_generated_trials": size,
            },
            run_uri_root="file:///runs",
        )
        planned = perf_counter() - start
        write_sweep_plan(plan, root)
        with patch("loom.run", side_effect=lambda req, **kw: _outcome(req)) as run:
            start = perf_counter()
            result = run_sweep(
                plan,
                request_template=_template(),
                deployment="selection.json",
                sweep_dir=root,
            )
            elapsed = perf_counter() - start
            assert run.call_count == size and result.status.value == "succeeded"
        return {
            "trials": size,
            "version": version,
            "planning_s": round(planned, 4),
            "dispatch_s": round(elapsed, 4),
            "final_bytes": sum(p.stat().st_size for p in root.iterdir()),
        }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sizes", nargs="*", type=int, default=[16, 32, 64])
    for size in parser.parse_args().sizes:
        for version in (1, 2):
            print(json.dumps(measure(size, version)), flush=True)
