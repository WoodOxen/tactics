"""Random access to the observed states of a single episode."""

from collections.abc import Iterable, Iterator
from dataclasses import dataclass

from tactics.state import WorldState2D


@dataclass(frozen=True, slots=True, init=False)
class Replay:
    """An in-memory clip. Repeated reads never advance a simulation clock."""

    _frames: tuple[WorldState2D, ...]

    def __init__(self, frames: Iterable[WorldState2D]):
        sequence = tuple(frames)
        if not sequence:
            raise ValueError("A replay needs at least one frame")
        first = sequence[0]
        for i, world in enumerate(sequence):
            if not isinstance(world, WorldState2D):
                raise TypeError("Expected WorldState2D frames")
            if world.frame_index != i:
                raise ValueError("Frame indices must be consecutive and start at zero")
            if i == 0 and world.simulation_time_s != 0:
                raise ValueError("The first frame must start at zero seconds")
            if i and world.simulation_time_s <= sequence[i - 1].simulation_time_s:
                raise ValueError("Episode times must be strictly increasing")
            if (
                world.episode_id != first.episode_id
                or world.seed != first.seed
                or world.ego_id != first.ego_id
                or world.map != first.map
            ):
                raise ValueError("A replay must keep the same episode, seed, ego and map")
        object.__setattr__(self, "_frames", sequence)

    def __len__(self) -> int:
        return len(self._frames)

    def __iter__(self) -> Iterator[WorldState2D]:
        return iter(self._frames)

    def sample(self, frame_index: int) -> WorldState2D:
        """Fetch an exact frame without interpolation or negative indexing."""
        if type(frame_index) is not int:
            raise TypeError("frame_index must be an integer")
        if not 0 <= frame_index < len(self):
            raise IndexError(frame_index)
        return self._frames[frame_index]
