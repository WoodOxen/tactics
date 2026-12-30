"""Shared sensor contract and fixed or parent-relative mounting geometry."""

from dataclasses import dataclass
from typing import ClassVar, Protocol, TypeVar

import numpy as np
from numpy.typing import ArrayLike

from tactics.scenes import SceneFrame
from tactics.scenes.pose import _rigid_pose

Observation = TypeVar("Observation", covariant=True)


class Sensor(Protocol[Observation]):
    """Measure a committed scene without advancing its traffic clock."""

    def capture(self, scene: SceneFrame) -> Observation:
        """Return one observation using the sensor's own calibration."""
        ...


@dataclass(frozen=True, slots=True, eq=False, kw_only=True)
class SensorMount:
    """A sensor frame with +X forward, +Y left and +Z up.

    The rigid 4x4 pose maps sensor coordinates to the parent node, or to
    the world if no parent is given. Translation is in metres.
    """

    requires_3d: ClassVar[bool] = True
    sensor_id: str
    pose: ArrayLike
    parent_node: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.sensor_id, str) or not self.sensor_id.strip():
            raise ValueError("A sensor requires a non-empty sensor ID")
        object.__setattr__(self, "pose", _rigid_pose(self.pose))

    def world_pose(self, scene: SceneFrame) -> np.ndarray:
        """Resolve the sensor-to-world transform using only this frame."""
        if self.parent_node is None:
            return np.asarray(self.pose)
        world = scene.scene_3d
        if world is None:
            raise ValueError("Request a 3D frame with Scene.update(..., build_3d=True)")
        if self.parent_node not in world.graph.nodes:
            raise ValueError(f"Sensor parent node {self.parent_node!r} is absent from the frame")
        return _rigid_pose(world.graph[self.parent_node][0] @ self.pose)
