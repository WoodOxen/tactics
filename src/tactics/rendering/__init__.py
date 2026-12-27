"""Rendering boundary. Concrete backends own their graphics resources."""

from typing import Protocol, TypeVar

from tactics.scene import SceneFrame

View = TypeVar("View", contravariant=True)
Image = TypeVar("Image", covariant=True)


class Renderer(Protocol[View, Image]):
    """Project a scene using a backend-specific calibrated view."""

    def render(self, scene: SceneFrame, view: View) -> Image:
        """Render one view without modifying the scene or traffic clock."""
        ...


__all__ = ["Renderer"]
