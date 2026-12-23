"""Probe compact definitions, final-page lookup and optional serial recovery.

Only synthetic observations are used. Place TMPDIR on an isolated local
filesystem when measuring SQLite and witness costs.
"""

from __future__ import annotations

import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from time import perf_counter
import tracemalloc
from unittest.mock import patch

from loom.pipeline.sweep import (
    GridSweepProposalProvider,
    GridSweepSpec,
    Selection,
    create_dispatch,
    plan_sweep_indexed,
)


def _rss_kib() -> int | None:
    status = Path("/proc/self/status")
    if status.exists():
        for line in status.read_text().splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1])
    return None


def _spec(size: int) -> GridSweepSpec:
    return GridSweepSpec(
        "benchmark", {"k": {"range": {"stop": size}}}, max_generated_trials=size
    )


def measure(size: int) -> dict:
    generated = 0
    original = GridSweepProposalProvider.proposal_at

    def visit(provider, position):
        nonlocal generated
        generated += 1
        return original(provider, position)

    with (
        TemporaryDirectory() as d,
        patch.object(GridSweepProposalProvider, "proposal_at", visit),
    ):
        root = Path(d) / "state"
        rss_start = _rss_kib()
        tracemalloc.start()
        start = perf_counter()
        plan = plan_sweep_indexed(_spec(size))
        session = create_dispatch(plan, directory=root)
        opening = perf_counter() - start
        with closing(sqlite3.connect(root / "dispatch.sqlite")) as db:
            rows = db.execute("SELECT count(*) FROM dispatch").fetchone()[0]
        assert generated == rows == 0 and session.summary().pending_count == size
        opening_peak = tracemalloc.get_traced_memory()[1]
        tracemalloc.reset_peak()
        page = Selection.from_positions(range(size - 64, size), count=size)
        records = tuple(plan.iter_trials(page))
        assert [record.trial_index for record in records] == list(page.positions())
        assert generated == 64
        page_peak = tracemalloc.get_traced_memory()[1]
        tracemalloc.stop()
        return {
            "positions": size,
            "opening_proposals": 0,
            "opening_rows": rows,
            "opening_s": round(opening, 6),
            "opening_peak_bytes": opening_peak,
            "last_page_proposals": generated,
            "page_peak_bytes": page_peak,
            "rss_before_kib": rss_start,
            "rss_after_kib": _rss_kib(),
            "disk_bytes": sum(
                f.stat().st_size for f in Path(d).rglob("*") if f.is_file()
            ),
        }


def recover(size: int) -> dict:
    from tests.unit.loom.pipeline.sweep.test_native_dispatch import _outcome, _template

    sends = 0
    lost = None

    def observe(request, **kwargs):
        nonlocal sends, lost
        sends += 1
        if sends == size:
            lost = request
            raise ConnectionError("synthetic lost reply")
        if sends > size:
            assert request == lost
        return _outcome(request)

    template = _template()
    with TemporaryDirectory() as d, patch("loom.run", observe):
        root = Path(d) / "state"
        plan = plan_sweep_indexed(_spec(size))
        session = create_dispatch(plan, directory=root)
        summary = session.run(request_template=template, deployment="selection.json")
        assert summary.succeeded_count == size - 1 and summary.uncertain_count == 1
        start = perf_counter()
        resumed = create_dispatch(plan, directory=root, generation=session.generation)
        result = resumed.run(request_template=template, deployment="selection.json")
        elapsed = perf_counter() - start
        assert result.succeeded_count == size and sends == size + 1
        assert sum(1 for _ in resumed.iter_results()) == size
        return {
            "settled": size - 1,
            "uncertain": 1,
            "recovered_original": sends - size,
            "recovery_s": round(elapsed, 4),
            "rss_kib": _rss_kib(),
            "disk_bytes": sum(
                f.stat().st_size for f in Path(d).rglob("*") if f.is_file()
            ),
        }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--recover", type=int, metavar="COUNT")
    args = parser.parse_args()
    for size in (4096, 1000000):
        print(json.dumps(measure(size)), flush=True)
    if args.recover:
        print(json.dumps(recover(args.recover)), flush=True)
