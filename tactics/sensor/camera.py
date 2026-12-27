"""Camera measurements with custom views or calibrated pinhole projection."""

from dataclasses import dataclass, field, replace
from typing import Generic, TypeVar

import numpy as np

from tactics.backend import Renderer, RenderResult, RenderView
from tactics.scene import SceneFrame

from .base import SensorMount

View = TypeVar("View")
Image = TypeVar("Image")


@dataclass(frozen=True, slots=True)
class Camera(Generic[View, Image]):
    """Pair a caller-defined view and renderer. Preserve the renderer's result."""

    view: View
    renderer: Renderer[View, Image]

    def capture(self, scene: SceneFrame) -> Image:
        return self.renderer.render(scene, self.view)


@dataclass(frozen=True, slots=True, eq=False)
class CameraObservation(RenderResult):
    """Read-only RGB and axial depth with the calibration used for this frame."""

    sensor_id: str
    timestamp_ms: int
    view: RenderView

    def __post_init__(self) -> None:
        RenderResult.__post_init__(self)
        if self.depth_m.shape != (self.view.height, self.view.width):
            raise ValueError("Rendered image size does not match the camera calibration")


@dataclass(frozen=True, slots=True, eq=False, kw_only=True)
class PinholeCamera(SensorMount):
    """Capture RGB and optical-axis depth using a fixed pinhole calibration.

    Width, height, focal lengths and principal point are in pixels.
    Pixel centres start at (0.5, 0.5) from the top left. The principal
    point defaults to the image centre. Clipping distances are in metres.
    """

    renderer: Renderer[RenderView, RenderResult]
    width: int
    height: int
    fx_px: float
    fy_px: float
    cx_px: float | None = None
    cy_px: float | None = None
    near_m: float = 0.1
    far_m: float = 200.0
    _view: RenderView = field(init=False, repr=False)

    def __post_init__(self) -> None:
        SensorMount.__post_init__(self)
        view = RenderView(
            width=self.width,
            height=self.height,
            fx_px=self.fx_px,
            fy_px=self.fy_px,
            cx_px=self.width / 2 if self.cx_px is None else self.cx_px,
            cy_px=self.height / 2 if self.cy_px is None else self.cy_px,
            pose=np.asarray(self.pose),
            near_m=self.near_m,
            far_m=self.far_m,
        )
        object.__setattr__(self, "cx_px", view.cx_px)
        object.__setattr__(self, "cy_px", view.cy_px)
        object.__setattr__(self, "_view", view)

    def capture(self, scene: SceneFrame) -> CameraObservation:
        """Resolve the mount at the source time and render a single view."""
        view = self._view
        if self.parent_node is not None:
            view = replace(view, pose=self.world_pose(scene))
        result = self.renderer.render(scene, view)
        return CameraObservation(
            rgb=result.rgb,
            depth_m=result.depth_m,
            sensor_id=self.sensor_id,
            timestamp_ms=scene.timestamp_ms,
            view=view,
        )
