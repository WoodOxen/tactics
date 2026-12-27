"""Only a simulation may advance traffic in response to a policy action."""

from typing import Protocol, TypeVar

from tactics.state import WorldState2D

Action = TypeVar("Action", contravariant=True)


class Simulation(Protocol[Action]):
    """The implementation owns the clock and commits one step per action."""

    def reset(self) -> WorldState2D:
        """Return frame zero of a new episode."""
        ...

    def step(self, ego_action: Action, dt_s: float) -> WorldState2D:
        """Apply an action for dt_s seconds and return the committed world."""
        ...
