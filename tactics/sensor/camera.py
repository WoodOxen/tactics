"""Camera measurements with custom views or calibrated pinhole projection."""

from dataclasses import dataclass, field, replace
from typing import Generic, TypeVar

import numpy as np

from tactics.backend import Renderer, RenderResult, RenderView
from tactics.backend.renderer import _supports_batch
from tactics.scene import SceneFrame
from tactics.scene.lod import Projection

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
    """Read-only camera channels with the calibration used for this frame."""

    sensor_id: str
    timestamp_ms: int
    view: RenderView

    def __post_init__(self) -> None:
        RenderResult.__post_init__(self)
        if self.depth_m.shape != (self.view.height, self.view.width):
            raise ValueError("Rendered image size does not match the camera calibration")
        if self.motion_from_ms is not None and self.motion_from_ms >= self.timestamp_ms:
            raise ValueError("Motion reference must precede the observation")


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

    def view_at(self, scene: SceneFrame) -> RenderView:
        """Resolve the calibrated world view without rendering or advancing traffic."""
        if self.parent_node is None:
            return self._view
        return replace(self._view, pose=self.world_pose(scene))

    def capture(
        self, scene: SceneFrame, *, previous: CameraObservation | None = None
    ) -> CameraObservation:
        """Render a view, optionally matching it to an earlier live measurement."""
        view = self.view_at(scene)
        if previous is not None:
            if previous.sensor_id != self.sensor_id or previous._motion is None:
                raise ValueError("Expected a live reference from the same camera")
            view = self._reference_view(view, previous._motion, scene.timestamp_ms)
        return self._capture_at(scene, view)

    def _reference_view(self, view, reference, stamp):
        if reference.timestamp_ms >= stamp or reference.surface.shape[:2] != (
            self.height,
            self.width,
        ):
            raise ValueError("Expected an earlier reference on the same pixel grid")
        return replace(view, _previous=reference)

    def _prepare_view(self, scene):
        view = self.view_at(scene)
        request = Projection(view.clip_from_world(), view.width, view.height)
        return request, view if type(self) is PinholeCamera else None

    def _batch_key(self):
        if type(self) is PinholeCamera and _supports_batch(self.renderer):
            return id(self.renderer)
        return None

    def _capture_at(self, scene, view):
        return self._observation(scene, view, self.renderer.render(scene, view))

    def _capture_batch(self, scene, cameras, resolved):
        views = tuple(resolved.get(c.sensor_id) or c.view_at(scene) for c in cameras)
        results = self.renderer.render_many(scene, views)
        if len(results) != len(views):
            raise ValueError("render_many must return one result per camera view")
        return {
            c.sensor_id: c._observation(scene, view, result)
            for c, view, result in zip(cameras, views, results, strict=True)
        }

    def _observation(
        self, scene: SceneFrame, view: RenderView, result: RenderResult
    ) -> CameraObservation:
        truth = {}
        if isinstance(result, RenderResult) and result.normals is not None:
            truth = dict(
                normals=result.normals,
                semantic=result.semantic,
                instance=result.instance,
                motion_px=result.motion_px,
                motion_from_ms=result.motion_from_ms,
                instance_catalog=result.instance_catalog,
                _motion=result._motion,
            )
        return CameraObservation(
            rgb=result.rgb,
            depth_m=result.depth_m,
            sensor_id=self.sensor_id,
            timestamp_ms=scene.timestamp_ms,
            view=replace(view, _previous=None) if view._previous is not None else view,
            **truth,
        )
