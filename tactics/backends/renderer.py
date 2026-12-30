"""Camera rendering interface for backends that own their graphics resources."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from math import isfinite
from operator import index
from types import MappingProxyType
from typing import Protocol, TypeVar

import numpy as np

from tactics.scenes import SceneFrame
from tactics.scenes.pose import _rigid_pose

View = TypeVar("View", contravariant=True)
Image = TypeVar("Image", covariant=True)

_DEFAULT_NEAR_M = 0.1
_DEFAULT_FAR_M = 200.0

# Trimesh's frustum uses right, up, forward. Sensors use forward, left, up.
_FRUSTUM_FROM_SENSOR = np.array(
    [[0, -1, 0, 0], [0, 0, 1, 0], [1, 0, 0, 0], [0, 0, 0, 1]], dtype=float
)


class Renderer(Protocol[View, Image]):
    """Project a scene using a backend-specific calibrated view.

    A renderer may also implement render_many(scene, views) to return one
    result per view in input order. Single-view implementations remain valid.
    """

    def render(self, scene: SceneFrame, view: View) -> Image:
        """Render one view without modifying the scene or traffic clock."""
        ...


def _supports_batch(renderer):
    # A wrapper or subclass may customize render alone. Do not silently
    # bypass its processing through a batch method inherited from a base.
    for owner in (renderer, *type(renderer).__mro__):
        attrs = getattr(owner, "__dict__", {})
        if "render_many" in attrs:
            return callable(renderer.render_many)
        if "render" in attrs:
            return False
    return False


@dataclass(frozen=True, slots=True, eq=False)
class _MotionFrame:
    """One view's visibility and clip transforms. Never retain a previous frame chain."""

    timestamp_ms: int
    surface: np.ndarray
    nodes: Mapping[tuple, int]
    matrices: np.ndarray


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
    cx_px: float | None
    cy_px: float | None
    pose: np.ndarray
    near_m: float = _DEFAULT_NEAR_M
    far_m: float = _DEFAULT_FAR_M
    _previous: _MotionFrame | None = field(default=None, kw_only=True, repr=False)
    _clip: np.ndarray = field(init=False, repr=False)

    def __post_init__(self) -> None:
        for name in ("width", "height"):
            size = getattr(self, name)
            if isinstance(size, bool) or index(size) <= 0:
                raise ValueError("Image dimensions must be positive integers")
            object.__setattr__(self, name, index(size))
        if not all(isfinite(f) and f > 0 for f in (self.fx_px, self.fy_px)):
            raise ValueError("Focal lengths must be finite and positive")
        if self.cx_px is None:
            object.__setattr__(self, "cx_px", self.width / 2)
        if self.cy_px is None:
            object.__setattr__(self, "cy_px", self.height / 2)
        if not isfinite(self.cx_px) or not isfinite(self.cy_px):
            raise ValueError("Principal point must be finite")
        if not 0 < self.near_m < self.far_m or not isfinite(self.far_m):
            raise ValueError("Invalid camera clipping distances")
        object.__setattr__(self, "pose", _rigid_pose(self.pose))
        clip = self._projection()
        clip.setflags(write=False)
        object.__setattr__(self, "_clip", clip)

    def clip_from_world(self) -> np.ndarray:
        """Map world points in metres to homogeneous clip coordinates with w = sensor X."""
        return self._clip

    def _world_from_xyw(self) -> np.ndarray:
        """Recover displacement from the eye using clip X, Y and axial depth."""
        return np.linalg.inv(self._clip[[0, 1, 3], :3])

    def _projection(self) -> np.ndarray:
        from trimesh.transformations import clip_matrix

        # Map image edges to the near plane, with pixel rows increasing down.
        dx = self.near_m / self.fx_px
        dy = self.near_m / self.fy_px
        projection = clip_matrix(
            left=-self.cx_px * dx,
            right=(self.width - self.cx_px) * dx,
            bottom=(self.cy_px - self.height) * dy,
            top=self.cy_px * dy,
            near=self.near_m,
            far=self.far_m,
            perspective=True,
        )
        # Trimesh gives w = -Z. Flip all four coordinates to keep w positive
        # in front of the camera while preserving the projected image and depth.
        return -projection @ _FRUSTUM_FROM_SENSOR @ np.linalg.inv(self.pose)


@dataclass(frozen=True, slots=True, eq=False)
class RenderResult:
    """RGB bytes and axial depth in metres, top row first (+inf for background).

    Full renders also contain world-space geometric normals, semantic and instance
    codes, and current minus previous pixel positions (+right, +down). Both motion
    components are NaN for invalid correspondences. motion_from_ms is the source
    time of the reference image. RGB/depth-only renderers can omit all four maps.
    """

    rgb: np.ndarray
    depth_m: np.ndarray
    normals: np.ndarray | None = field(default=None, kw_only=True)
    semantic: np.ndarray | None = field(default=None, kw_only=True)
    instance: np.ndarray | None = field(default=None, kw_only=True)
    motion_px: np.ndarray | None = field(default=None, kw_only=True)
    motion_from_ms: int | None = field(default=None, kw_only=True)
    instance_catalog: Mapping[int, str] = field(default_factory=dict, kw_only=True)
    _motion: _MotionFrame | None = field(default=None, kw_only=True, repr=False)

    def __post_init__(self) -> None:
        if self.depth_m.ndim != 2 or self.rgb.shape != (*self.depth_m.shape, 3):
            raise ValueError("RGB and depth must share a two-dimensional pixel grid")
        if self.rgb.dtype != np.uint8 or self.depth_m.dtype.kind != "f":
            raise ValueError("Expected uint8 RGB and floating-point depth")
        object.__setattr__(self, "instance_catalog", MappingProxyType(dict(self.instance_catalog)))
        truth = {
            "normals": (np.float32, (3,)),
            "semantic": (np.uint16, ()),
            "instance": (np.uint32, ()),
            "motion_px": (np.float32, (2,)),
        }
        if any(getattr(self, name) is not None for name in truth):
            for name, (dtype, tail) in truth.items():
                array = getattr(self, name)
                if (
                    not isinstance(array, np.ndarray)
                    or array.dtype != dtype
                    or array.shape != self.depth_m.shape + tail
                ):
                    raise ValueError(f"Invalid {name} channel for camera grid")
        elif self.motion_from_ms is not None or self.instance_catalog:
            raise ValueError("Camera labels and motion require all four truth channels")
        for name in ("rgb", "depth_m", *truth):
            if getattr(self, name) is None:
                continue
            array = getattr(self, name).view()
            array.setflags(write=False)
            object.__setattr__(self, name, array)
