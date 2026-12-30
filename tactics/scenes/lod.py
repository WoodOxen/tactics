"""Choose one mesh level per placed or moving instance for a synchronized capture."""

from __future__ import annotations

from collections.abc import Iterable
from copy import copy
from dataclasses import dataclass, field

import numpy as np

# First-return depth is sensitive to small silhouette changes. Protect surfaces
# spanning even a few beams, well before they would fill a large image region.
_PIXELS = (128, 64)
_BEAMS = (16, 8)


def available_level(available: tuple[int, ...], requested: int) -> int:
    """Prefer a finer mesh when the requested level was not prepared."""
    return max(level for level in available if level <= requested)


@dataclass(frozen=True, slots=True, eq=False)
class Projection:
    """World metres to homogeneous clip space and the sensor size in pixels."""

    clip: np.ndarray
    width: int
    height: int

    def extent(self, corners: np.ndarray) -> np.ndarray:
        # Reject only boxes wholly outside one half-space. Clamping to the visible
        # image would drop detail as an object crosses the edge of the frame.
        xyz = corners @ self.clip[:, :3].T + self.clip[:, 3]
        w = xyz[..., 3:]
        outside = ((xyz[..., :3] > w).all(axis=1) | (xyz[..., :3] < -w).all(axis=1)).any(axis=1)
        near = (xyz[..., 2] <= -w[..., 0]).any(axis=1)
        size = np.full(len(corners), np.inf)
        size[outside] = 0
        valid = ~(outside | near)
        ndc = xyz[valid, :, :2] / w[valid]
        size[valid] = (np.ptp(ndc, axis=1) * (self.width / 2, self.height / 2)).max(axis=1)
        return size


@dataclass(frozen=True, slots=True, eq=False)
class BeamGrid:
    """Prepare angular spacing once, retaining the actual firing order on the sensor."""

    pose: np.ndarray
    azimuth_rad: np.ndarray
    elevation_rad: np.ndarray
    max_range_m: float
    _axes: tuple | None = field(init=False, repr=False, default=None)

    def __post_init__(self) -> None:
        el = np.unique(self.elevation_rad)
        if np.max(np.abs(el)) <= np.pi / 2:
            az = np.unique(self.azimuth_rad % (2 * np.pi))
            wrapped = np.r_[az[-1] - 2 * np.pi, az, az[0] + 2 * np.pi]
            az_step = np.diff(wrapped).min() if len(az) > 1 else 0
            el_step = np.diff(el).min() if len(el) > 1 else 0
            object.__setattr__(self, "_axes", (wrapped, el, az_step, el_step))

    def _at_pose(self, pose):
        # A mount changes the pose only. Keep the immutable angular calibration.
        view = copy(self)
        object.__setattr__(view, "pose", pose)
        return view

    def extent(self, corners: np.ndarray) -> np.ndarray:
        center = corners.mean(axis=1)
        radius = np.linalg.norm(corners[:, 0] - center, axis=1)
        local = (center - self.pose[:3, 3]) @ self.pose[:3, :3]
        distance = np.linalg.norm(local, axis=1)
        horizontal = np.linalg.norm(local[:, :2], axis=1)
        size = np.full(len(corners), np.inf)
        outside = distance - radius > self.max_range_m
        if self._axes is not None:
            wrapped, el, az_step, el_step = self._axes
            # Test the bounding sphere against the actual scan, including the
            # azimuth seam. No sensor-by-instance array of individual rays is needed.
            bearing = np.arctan2(local[:, 1], local[:, 0]) % (2 * np.pi)
            elevation = np.arctan2(local[:, 2], horizontal)
            az_radius = _half_angle(radius, horizontal)
            el_radius = _half_angle(radius, distance)
            outside |= _gap(bearing, wrapped) > az_radius
            outside |= _gap(elevation, el) > el_radius
            # A single row or column has no two-dimensional resolution. Keep
            # the master wherever it could change the beam's first hit.
            if az_step > 0 and el_step > 0:
                size = 2 * np.maximum(az_radius / az_step, el_radius / el_step)
                size[distance <= radius] = np.inf
        size[outside] = 0
        return size


def _half_angle(radius, distance):
    angle = np.full(len(radius), np.pi)
    valid = distance > radius
    angle[valid] = np.arcsin(radius[valid] / distance[valid])
    return angle


def _gap(angles, grid):
    """Angular distance to the nearest beam along a sorted axis."""
    i = np.searchsorted(grid, angles)
    left = grid[np.maximum(0, i - 1)]
    right = grid[np.minimum(i, len(grid) - 1)]
    return np.minimum(np.abs(angles - left), np.abs(angles - right))


def select_levels(corners: np.ndarray, views: Iterable[Projection | BeamGrid]) -> np.ndarray:
    """Reduce all views to one request per world-space box of eight corners.

    No history is consulted, so random access and replay order give the same result.
    No calibrated views means the scene must retain its original geometry.
    """
    levels = None
    for view in views:
        size = view.extent(corners)
        full, medium = _PIXELS if isinstance(view, Projection) else _BEAMS
        requested = np.select([size < medium, size < full], [2, 1], default=0)
        levels = requested if levels is None else np.minimum(levels, requested)
    return np.zeros(len(corners), dtype=int) if levels is None else levels
