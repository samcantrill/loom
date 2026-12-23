"""First-party deterministic grid sweep provider."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from math import prod

from loom.serialization import PlainData

from .providers import SweepProviderContext, SweepProviderIdentity, TrialProposal
from .spec import GridSweepSpec, _integer_range


class GridSweepProposalProvider:
    """Finite provider that expands a trusted grid spec in authored order."""

    def __init__(self, spec: GridSweepSpec) -> None:
        self.spec = spec
        self._axes: tuple[tuple[Sequence[PlainData], int], ...] = tuple(
            _integer_range(v, name) if isinstance(v, Mapping) else (v, len(v))
            for name, v in spec.grid.items()
        )
        self._count = prod(count for _, count in self._axes)

    @property
    def identity(self) -> SweepProviderIdentity:
        return SweepProviderIdentity(
            provider_name="grid",
            provider_type="loom.grid",
            version="1",
            metadata={
                "mode": "grid",
                "axis_order": list(self.spec.grid),
            },
        )

    def __len__(self) -> int:
        return self._count

    def proposal_at(self, index: int) -> TrialProposal:
        """Return one proposal by zero-based position without visiting its prefix."""
        if type(index) is not int or not 0 <= index < self._count:
            raise IndexError(index)
        values = []
        position = index
        for axis, count in reversed(self._axes):
            position, offset = divmod(position, count)
            values.append(axis[offset])
        return TrialProposal(
            provider_trial_id=f"grid-{index + 1:04d}",
            trial_index=index,
            overrides=dict(zip(self.spec.grid, reversed(values), strict=True)),
            metadata={"mode": "grid", "axis_order": list(self.spec.grid)},
        )

    _proposal_at = proposal_at

    def proposals(self, context: SweepProviderContext) -> tuple[TrialProposal, ...]:
        return tuple(self.proposal_at(i) for i in range(self._count))


__all__ = [
    "GridSweepProposalProvider",
]
