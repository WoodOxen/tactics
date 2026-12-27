"""Camera rendering interface for backends that own their graphics resources."""

from dataclasses import dataclass
from math import isfinite
from operator import index
from typing import Protocol, TypeVar

import numpy as np

from tactics.scene import SceneFrame
from tactics.scene._pose import rigid_pose

View = TypeVar("View", contravariant=True)
Image = TypeVar("Image", covariant=True)


class Renderer(Protocol[View, Image]):
    """Project a scene using a backend-specific calibrated view."""

    def render(self, scene: SceneFrame, view: View) -> Image:
        """Render one view without modifying the scene or traffic clock."""
        ...


@dataclass(frozen=True, slots=True, eq=False)
class RenderView:
    """Resolved pinhole projection for one frame.

    The rigid pose maps +X forward, +Y left and +Z up into the world in metres.
    Focal lengths and the principal point are in pixels from the top left
    image boundary. The first pixel centre is (0.5, 0.5).
    """

    width: int
    height: int
    fx_px: float
    fy_px: float
    cx_px: float
    cy_px: float
    pose: np.ndarray
    near_m: float
    far_m: float

    def __post_init__(self) -> None:
        for name in ("width", "height"):
            size = getattr(self, name)
            if isinstance(size, bool) or index(size) <= 0:
                raise ValueError("Image dimensions must be positive integers")
            object.__setattr__(self, name, index(size))
        if not all(isfinite(f) and f > 0 for f in (self.fx_px, self.fy_px)):
            raise ValueError("Focal lengths must be finite and positive")
        if not isfinite(self.cx_px) or not isfinite(self.cy_px):
            raise ValueError("Principal point must be finite")
        if not 0 < self.near_m < self.far_m or not isfinite(self.far_m):
            raise ValueError("Invalid camera clipping distances")
        object.__setattr__(self, "pose", rigid_pose(self.pose))


@dataclass(frozen=True, slots=True, eq=False)
class RenderResult:
    """RGB bytes and optical-axis depth in metres, top row first (+inf for background)."""

    rgb: np.ndarray
    depth_m: np.ndarray

    def __post_init__(self) -> None:
        if self.depth_m.ndim != 2 or self.rgb.shape != (*self.depth_m.shape, 3):
            raise ValueError("RGB and depth must share a two-dimensional pixel grid")
        if self.rgb.dtype != np.uint8 or self.depth_m.dtype.kind != "f":
            raise ValueError("Expected uint8 RGB and floating-point depth")
        for name in ("rgb", "depth_m"):
            array = getattr(self, name).view()
            array.setflags(write=False)
            object.__setattr__(self, name, array)
