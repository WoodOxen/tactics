"""Optional RGB inference. Training and model export live outside the simulator."""

from typing import Literal, Protocol, TypeVar

from tactics.scenes import SceneFrame

Image = TypeVar("Image")


class RgbEnhancer(Protocol[Image]):
    """Inference plugins declare whether they require future information."""

    @property
    def temporal_scope(self) -> Literal["causal", "offline"]:
        """Only causal models may feed an interactive policy."""
        ...

    def enhance(self, image: Image, scene: SceneFrame) -> Image:
        """Return a separate image, retaining the original sensor measurement."""
        ...


__all__ = ["RgbEnhancer"]
