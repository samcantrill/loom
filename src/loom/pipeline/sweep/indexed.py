"""Indexed planning for immutable finite sweep definitions."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from hashlib import sha256

from loom.serialization import stable_json_dumps

from .errors import SweepProtocolError
from .grid import GridSweepProposalProvider
from .manual import ManualSweepProposalProvider
from .providers import SweepProviderIdentity, TrialProposal
from .runner import (
    _canonical_trial,
    _default_run_uri_root,
    _enforce_trial_guard,
    _physical_run_name,
    build_trial_id,
    build_trial_run_uri,
)
from .selection import Selection, _check_count
from .spec import GridSweepSpec, SweepSpec, _validate_override_paths, parse_sweep_spec
from .trials import SweepTrialRecord


@dataclass(frozen=True, slots=True)
class IndexedPlan:
    """A versioned definition and one trusted in-process proposal provider."""

    count: int
    sweep_id: str
    run_uri_root: str
    provider: SweepProviderIdentity
    _qualified: bool
    _definition: str = field(repr=False)
    _proposal: Callable[[int], TrialProposal] = field(repr=False, compare=False)

    @property
    def definition_digest(self) -> str:
        """Digest of the compact definition, distinct from eager fingerprints."""
        return "indexed-v1:" + sha256(self._definition.encode()).hexdigest()

    def run_uri_at(self, position: int) -> str:
        """Compute placement without rendering a binding or resolving settings."""
        if type(position) is not int or not 0 <= position < self.count:
            raise IndexError(position)
        name = build_trial_id(position)
        if self._qualified:
            name = _physical_run_name(self.sweep_id, name)
        return build_trial_run_uri(self.run_uri_root, name)

    def trial_at(self, position: int) -> SweepTrialRecord:
        if type(position) is not int or not 0 <= position < self.count:
            raise IndexError(position)
        proposal = self._proposal(position)
        if not isinstance(proposal, TrialProposal) or proposal.trial_index != position:
            raise SweepProtocolError("expected a proposal for the original position")
        _validate_override_paths(proposal.overrides)
        return _canonical_trial(
            position,
            proposal,
            sweep_id=self.sweep_id,
            qualified=self._qualified,
            run_uri_root=self.run_uri_root,
            provider=self.provider,
        )

    def iter_trials(
        self, selection: Selection | None = None
    ) -> Iterator[SweepTrialRecord]:
        positions = (
            range(self.count) if selection is None else selection.positions(self.count)
        )
        for position in positions:
            yield self.trial_at(position)


def plan_sweep_indexed(
    spec: SweepSpec | Mapping[str, object],
    *,
    run_uri_root: str | None = None,
    proposal_at: Callable[[int], TrialProposal] | None = None,
    provider_digest: str | None = None,
) -> IndexedPlan:
    """Validate bounds and freeze placement without expanding the grid.

    An adapter may supply a trusted renderer for pinned manual bindings. The
    caller owns its immutable input and rendering version, named together by
    provider_digest. No code is ever loaded from a persisted definition.
    """
    parsed = parse_sweep_spec(spec)
    if isinstance(parsed, GridSweepSpec):
        provider = GridSweepProposalProvider(parsed)
        count = provider._count
    else:
        provider = ManualSweepProposalProvider(parsed)
        count = len(provider)
    _enforce_trial_guard(count, parsed.max_generated_trials)
    _check_count(count)
    root = (
        run_uri_root
        if run_uri_root is not None
        else parsed.run_uri_root or _default_run_uri_root(parsed)
    )
    if not isinstance(root, str) or not root:
        raise SweepProtocolError("run_uri_root must be a non-empty string")
    if proposal_at is None and provider_digest is None:
        identity = provider.identity
        proposal_at = provider.proposal_at
    elif callable(proposal_at) and isinstance(provider_digest, str) and provider_digest:
        identity = SweepProviderIdentity(
            "indexed", "loom.indexed.adapter", "1", {"provider_digest": provider_digest}
        )
    else:
        raise SweepProtocolError("a proposal_at adapter requires a provider_digest")

    # Include order explicitly even when a v1 authored spec omitted the field.
    # The normalized payload is sufficient to reconstruct built-in providers.
    authored = parsed.to_dict()
    if isinstance(parsed, GridSweepSpec):
        authored["axis_order"] = list(parsed.grid)
    else:
        authored["trials"] = [
            {**trial.to_dict(), "override_order": list(trial.overrides)}
            for trial in parsed.trials
        ]
    qualified = parsed.schema_version >= 2
    definition = stable_json_dumps(
        {
            "schema": "loom.indexed.v1",
            "spec": authored,
            "count": count,
            "provider": identity.to_dict(),
            "run_uri_root": root,
            "placement": "qualified-v1" if qualified else "local-v1",
            "expressions": "ordered-json-v1",
        }
    )
    return IndexedPlan(
        count,
        parsed.sweep_id,
        root,
        identity,
        qualified,
        definition,
        proposal_at,
    )


__all__ = ["IndexedPlan", "plan_sweep_indexed"]
