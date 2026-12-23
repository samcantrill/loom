"""Immutable execution selections ordered by original sweep position."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from hashlib import sha256
from os import pread
from struct import Struct
from tempfile import TemporaryFile
from typing import BinaryIO

from .errors import SweepProtocolError

_MAX_COUNT = (1 << 63) - 1
_POSITION = Struct(">Q")
_PAGE = 4096


def _check_count(count: int) -> None:
    if type(count) is not int or not 0 <= count <= _MAX_COUNT:
        raise SweepProtocolError("count must fit a non-negative SQLite integer")


@dataclass(frozen=True, slots=True)
class Selection:
    """A compact arithmetic progression or a private, disk-backed ordinal index.

    Use the constructors below. The selected count is distinct from the size of
    the parent grid. Even an irregular selection supports direct ordinal access.
    """

    size: int
    count: int
    digest: str
    _range: range | None
    _file: BinaryIO | None = field(repr=False, compare=False)

    @classmethod
    def all(cls, count: int) -> Selection:
        """Select the complete definition, with constant opening cost."""
        _check_count(count)
        return cls._progression(count, range(count))

    @classmethod
    def _progression(cls, size: int, values: range) -> Selection:
        # Canonicalize equivalent progressions, including singletons and empties.
        n = len(values)
        first = values[0] if n else 0
        step = values.step if n > 1 else 1
        digest = sha256(f"range-v1:{size}:{first}:{n}:{step}".encode()).hexdigest()
        return cls(size, n, digest, range(first, first + n * step, step), None)

    @classmethod
    def from_positions(cls, positions: Iterable[int], *, count: int) -> Selection:
        """Freeze strictly increasing global positions in one bounded pass."""
        _check_count(count)
        if isinstance(positions, range):
            if positions and (
                positions[0] < 0 or positions[-1] >= count or positions.step < 0
            ):
                raise SweepProtocolError("invalid position range")
            return cls._progression(count, positions)
        digest = sha256(f"positions-v1:{count}:".encode())
        file = TemporaryFile()
        n, previous, first, step = 0, -1, 0, 1
        regular = True
        try:
            for position in positions:
                if type(position) is not int or not previous < position < count:
                    raise SweepProtocolError(
                        "positions must be increasing, distinct and in range"
                    )
                if n == 0:
                    first = position
                elif n == 1:
                    step = position - previous
                elif position - previous != step:
                    regular = False
                encoded = _POSITION.pack(position)
                file.write(encoded)
                digest.update(encoded)
                previous = position
                n += 1
            if regular:
                file.close()
                return cls._progression(count, range(first, first + n * step, step))
            file.flush()
            return cls(count, n, digest.hexdigest(), None, file)
        except BaseException:
            file.close()
            raise

    @classmethod
    def from_intervals(
        cls, intervals: Iterable[tuple[int, int]], *, count: int
    ) -> Selection:
        """Select ordered disjoint half-open intervals."""

        def positions() -> Iterator[int]:
            end = 0
            for start, stop in intervals:
                if (
                    type(start) is not int
                    or type(stop) is not int
                    or not end <= start <= stop <= count
                ):
                    raise SweepProtocolError("invalid selection interval")
                yield from range(start, stop)
                end = stop

        return cls.from_positions(positions(), count=count)

    @classmethod
    def from_masks(cls, masks: Iterable[tuple[int, int]], *, count: int) -> Selection:
        """Each pair grants positions base+i for the set bits i in its mask."""

        def positions() -> Iterator[int]:
            for base, bits in masks:
                if (
                    type(base) is not int
                    or type(bits) is not int
                    or not 0 <= base <= count
                    or bits < 0
                ):
                    raise SweepProtocolError("invalid selection mask")
                while bits:
                    bit = bits & -bits
                    yield base + bit.bit_length() - 1
                    bits ^= bit

        return cls.from_positions(positions(), count=count)

    @classmethod
    def _read_positions(cls, source: BinaryIO, *, count: int) -> Selection:
        def positions() -> Iterator[int]:
            while block := source.read(_PAGE * _POSITION.size):
                if len(block) % _POSITION.size:
                    raise SweepProtocolError("truncated indexed selection")
                for (position,) in _POSITION.iter_unpack(block):
                    yield position

        return cls.from_positions(positions(), count=count)

    def stride(self, rank: int, workers: int) -> Selection:
        """Assign every workers-th selected ordinal, starting at rank."""
        if type(rank) is not int or type(workers) is not int or not 0 <= rank < workers:
            raise SweepProtocolError("invalid worker assignment")
        if self._range is not None:
            return self._progression(self.size, self._range[rank::workers])
        return self.from_positions(
            (self.position_at(i) for i in range(rank, self.count, workers)),
            count=self.size,
        )

    def _blocks(self, start: int = 0) -> Iterator[bytes]:
        assert self._file is not None
        for i in range(start, self.count, _PAGE):
            size = min(_PAGE, self.count - i) * _POSITION.size
            data = pread(self._file.fileno(), size, i * _POSITION.size)
            if len(data) != size:
                raise SweepProtocolError("truncated position index")
            yield data

    def position_at(self, ordinal: int) -> int:
        if type(ordinal) is not int or not 0 <= ordinal < self.count:
            raise IndexError(ordinal)
        if self._range is not None:
            return self._range[ordinal]
        assert self._file is not None
        return _POSITION.unpack(
            pread(self._file.fileno(), _POSITION.size, ordinal * _POSITION.size)
        )[0]

    def positions(self, count: int | None = None, *, start: int = 0) -> Iterator[int]:
        """Iterate in numeric order, optionally checking the parent definition size."""
        if count is not None and (type(count) is not int or count != self.size):
            raise SweepProtocolError("selection does not match plan size")
        if type(start) is not int or not 0 <= start <= self.count:
            raise IndexError(start)
        if self._range is not None:
            yield from self._range[start:]
        else:
            for block in self._blocks(start):
                for (position,) in _POSITION.iter_unpack(block):
                    yield position

    def _after(self, position: int) -> int:
        """Locate a global keyset cursor without reading its prefix."""
        lo, hi = 0, self.count
        while lo < hi:
            mid = (lo + hi) // 2
            if self.position_at(mid) <= position:
                lo = mid + 1
            else:
                hi = mid
        return lo


__all__ = ["Selection"]
