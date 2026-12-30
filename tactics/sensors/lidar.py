# Copyright (C) 2026, Tactics2D Authors. Released under the GNU GPLv3.
# SPDX-License-Identifier: GPL-3.0-or-later

"""Instantaneous, single-return LiDAR on a shared 3D frame."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from math import isfinite
from operator import index
from types import MappingProxyType
from typing import TYPE_CHECKING

import numpy as np
from numpy.typing import ArrayLike

from tactics.backends import Raycaster
from tactics.scenes import SceneFrame
from tactics.scenes.labels import _semantic_name
from tactics.scenes.lod import BeamGrid

from .base import SensorMount

if TYPE_CHECKING:
    import open3d as o3d


_REFLECTANCE = {
    "road": 0.35,
    "marking": 0.70,
    "vehicle": 0.55,
    "building": 0.45,
    "vegetation": 0.30,
    "unknown": 0.40,
}


@dataclass(frozen=True, slots=True, eq=False)
class LidarScan:
    """Read-only arrays indexed by elevation row and azimuth column.

    Points are in world metres. Geometric hits include surfaces within the
    maximum range even when a return is too close or too weak. Undetected
    beams have infinite range, NaN points and empty labels. Intensities retain
    the normalized signal before thresholding, including weak returns.
    """

    sensor_id: str
    timestamp_ms: int
    points_m: np.ndarray
    ranges_m: np.ndarray
    intensities: np.ndarray
    geometric_hits: np.ndarray
    detected: np.ndarray
    semantic: np.ndarray
    instance: np.ndarray
    part_id: np.ndarray

    def __post_init__(self) -> None:
        shape = self.ranges_m.shape
        if len(shape) != 2 or self.points_m.shape != (*shape, 3):
            raise ValueError("LiDAR points must match the two-dimensional firing grid")
        for name in (
            "ranges_m",
            "intensities",
            "geometric_hits",
            "detected",
            "semantic",
            "instance",
            "part_id",
            "points_m",
        ):
            array = getattr(self, name)
            if name != "points_m" and array.shape != shape:
                raise ValueError(f"{name} must match the firing grid")
            view = array.view()
            view.setflags(write=False)
            object.__setattr__(self, name, view)

    def to_point_cloud(self) -> o3d.t.geometry.PointCloud:
        """Export detected world points with intensities and (row, column) indices."""
        from tactics.backends.open3d import point_cloud

        return point_cloud(
            self.points_m[self.detected],
            self.intensities[self.detected],
            np.argwhere(self.detected),
        )


@dataclass(frozen=True, slots=True, eq=False, kw_only=True)
class Lidar(SensorMount):
    """Sample a grid of beams at one source timestamp.

    The rigid 4x4 pose maps sensor coordinates (+X forward, +Y left, +Z up)
    into the world or the specified parent node, with translation in metres.
    Azimuth rotates from +X towards +Y and elevation is positive upwards.
    Reflectance and the intensity threshold are dimensionless in [0, 1].
    """

    backend: Raycaster
    azimuth_rad: ArrayLike
    elevation_rad: ArrayLike
    min_range_m: float = 0.5
    max_range_m: float = 120.0
    intensity_threshold: float = 0.05
    range_noise_std_m: float = 0.0
    intensity_noise_std: float = 0.0
    seed: int = 0
    semantic_reflectance: Mapping[str, float] = field(default_factory=lambda: _REFLECTANCE.copy())
    material_reflectance: Mapping[str, float] = field(default_factory=dict)
    _directions: np.ndarray = field(init=False, repr=False)
    _grid: BeamGrid = field(init=False, repr=False)

    def __post_init__(self) -> None:
        SensorMount.__post_init__(self)
        if not 0 <= self.min_range_m < self.max_range_m or not isfinite(self.max_range_m):
            raise ValueError("Invalid LiDAR range limits")
        if not 0 <= self.intensity_threshold <= 1:
            raise ValueError("Intensity threshold must be in [0, 1]")
        if not all(
            isfinite(x) and x >= 0 for x in (self.range_noise_std_m, self.intensity_noise_std)
        ):
            raise ValueError("LiDAR noise must be finite and non-negative")
        if index(self.seed) < 0:
            raise ValueError("Seed must be non-negative")
        if "unknown" not in self.semantic_reflectance:
            raise ValueError("Semantic reflectance requires an unknown fallback")
        for name in ("semantic_reflectance", "material_reflectance"):
            table = dict(getattr(self, name))
            if not all(0 <= value <= 1 for value in table.values()):
                raise ValueError("LiDAR reflectance must be in [0, 1]")
            object.__setattr__(self, name, MappingProxyType(table))

        for name in ("azimuth_rad", "elevation_rad"):
            angles = np.array(getattr(self, name), dtype=float, copy=True)
            if angles.ndim != 1 or not angles.size or not np.isfinite(angles).all():
                raise ValueError(f"{name} must be a non-empty vector of finite angles")
            angles.setflags(write=False)
            object.__setattr__(self, name, angles)

        azimuth = self.azimuth_rad
        elevation = self.elevation_rad[:, None]
        local = np.empty((len(elevation), len(azimuth), 3))
        local[..., 0] = np.cos(elevation) * np.cos(azimuth)
        local[..., 1] = np.cos(elevation) * np.sin(azimuth)
        local[..., 2] = np.sin(elevation)
        local.setflags(write=False)
        object.__setattr__(self, "_directions", local)
        grid = BeamGrid(self.pose, self.azimuth_rad, self.elevation_rad, self.max_range_m)
        object.__setattr__(self, "_grid", grid)

    def _prepare_view(self, scene):
        if type(self) is Lidar and self.parent_node is None:
            return self._grid, None
        pose = self.world_pose(scene)
        return self._grid._at_pose(pose), pose if type(self) is Lidar else None

    def rays_at(self, scene: SceneFrame) -> tuple[np.ndarray, np.ndarray]:
        """Return world origins in metres and unit directions without tracing.

        Both read-only arrays have shape (elevation rows, azimuth columns, 3).
        Apply max_range_m when querying a raycaster directly.
        """
        return self._rays_at(self.world_pose(scene))

    def _rays_at(self, pose):
        directions = self._directions @ pose[:3, :3].T
        directions.setflags(write=False)
        return np.broadcast_to(pose[:3, 3], directions.shape), directions

    def capture(self, scene: SceneFrame) -> LidarScan:
        """Measure a 3D frame without advancing traffic or changing its geometry."""
        return self._capture_at(scene, self.world_pose(scene))

    def _capture_at(self, scene, pose):
        world = scene.scene_3d
        if world is None:
            raise ValueError("Request a 3D frame with Scene.update(..., build_3d=True)")
        origins, directions = self._rays_at(pose)
        hits = self.backend.trace(world, origins, directions, self.max_range_m)
        if hits.distance_m.shape != directions.shape[:-1]:
            raise ValueError("Ray hits must match the LiDAR firing grid")
        ranges = hits.distance_m.copy()
        geometric = np.isfinite(ranges) & (ranges <= self.max_range_m)
        in_range = geometric & (ranges >= self.min_range_m)

        reflectance = self.semantic_reflectance
        semantics = [_semantic_name(part.semantic) for part in hits.parts]
        coefficients = np.array(
            [
                self.material_reflectance.get(
                    part.material_role,
                    reflectance.get(
                        part.source_semantic or part.semantic,
                        reflectance.get(name, reflectance["unknown"]),
                    ),
                )
                for part, name in zip(hits.parts, semantics, strict=True)
            ]
        )
        cosine = np.abs(np.einsum("...i,...i->...", hits.normals, directions))
        fog = scene.environment.fog_extinction_per_m
        intensity = np.zeros_like(ranges)
        intensity[in_range] = (
            coefficients[hits.part_indices[in_range]]
            * cosine[in_range]
            * np.exp(-2 * fog * ranges[in_range])
        )

        # A fresh stream per sensor and timestamp keeps repeated and out-of-order reads stable.
        if self.intensity_noise_std or self.range_noise_std_m:
            stamp = int(scene.timestamp_ms) % (1 << 64)
            rng = np.random.default_rng([self.seed, stamp, *self.sensor_id.encode()])
            intensity[in_range] += rng.normal(0, self.intensity_noise_std, ranges.shape)[in_range]
        np.clip(intensity, 0, 1, out=intensity)
        detected = in_range & (intensity >= self.intensity_threshold)
        if self.range_noise_std_m:
            ranges[detected] += rng.normal(0, self.range_noise_std_m, detected.sum())
            detected &= (ranges >= self.min_range_m) & (ranges <= self.max_range_m)
        ranges[~detected] = np.inf
        points = np.full(directions.shape, np.nan)
        points[detected] = pose[:3, 3] + directions[detected] * ranges[detected, None]

        def _labels(names):
            values = np.asarray(names, dtype=str)[hits.part_indices]
            values[~detected] = ""
            return values

        return LidarScan(
            sensor_id=self.sensor_id,
            timestamp_ms=scene.timestamp_ms,
            points_m=points,
            ranges_m=ranges,
            intensities=intensity,
            geometric_hits=geometric,
            detected=detected,
            semantic=_labels(semantics),
            instance=_labels([part.instance_id for part in hits.parts]),
            part_id=_labels([part.part_id for part in hits.parts]),
        )
