"""Bind visual assets to an immutable traffic frame before any rendering."""

from dataclasses import dataclass

from tactics.asset import AssetResolver
from tactics.environment import Environment
from tactics.math import local_to_world
from tactics.state import AgentState2D, WorldState2D


@dataclass(frozen=True, slots=True)
class Instance:
    """A visible candidate. Its traffic state remains the original measurement."""

    agent: AgentState2D
    asset_key: str | None

    @property
    def polygon_m(self) -> tuple[tuple[float, float], ...] | None:
        """Map-space footprint. Disks and unknown shapes have no polygon."""
        a = self.agent
        if a.footprint_m is None:
            return None
        return local_to_world(a.footprint_m, a.position_m, a.yaw_rad)


@dataclass(frozen=True, slots=True)
class SceneFrame:
    """Scene inputs shared by all sensors at a single time."""

    world: WorldState2D
    environment: Environment
    instances: tuple[Instance, ...]


class SceneBuilder:
    """Prepare instances in the order of the present agents, without advancing time."""

    def __init__(self, assets: AssetResolver | None = None):
        self._assets = assets

    def update(self, world: WorldState2D, environment: Environment = Environment()) -> SceneFrame:
        instances = []
        for agent in world.agents:
            key = None
            if self._assets is not None:
                key = self._assets.resolve(
                    world.episode_id, agent.agent_id, agent.semantic, world.seed
                )
            instances.append(Instance(agent, key))
        return SceneFrame(world, environment, tuple(instances))


__all__ = ["Instance", "SceneBuilder", "SceneFrame"]
