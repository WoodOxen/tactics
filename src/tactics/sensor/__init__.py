"""Sensor interfaces. A camera can use an injected renderer without a GPU import."""

from dataclasses import dataclass
from typing import Generic, Protocol, TypeVar

from tactics.rendering import Renderer
from tactics.scene import SceneFrame

View = TypeVar("View")
Image = TypeVar("Image")
Observation = TypeVar("Observation", covariant=True)


class Sensor(Protocol[Observation]):
    """Cameras and ranging sensors read the same immutable scene."""

    def capture(self, scene: SceneFrame) -> Observation:
        """Measure this frame using the sensor's own calibration."""
        ...


@dataclass(frozen=True, slots=True)
class Camera(Generic[View, Image]):
    """Pair a view with a renderer. The caller supplies both."""

    view: View
    renderer: Renderer[View, Image]

    def capture(self, scene: SceneFrame) -> Image:
        return self.renderer.render(scene, self.view)


__all__ = ["Camera", "Sensor"]
