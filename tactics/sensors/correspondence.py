"""Reproject labelled camera samples without a renderer or a motion buffer."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import IntEnum
from math import isfinite

import numpy as np

from tactics.scenes import SceneFrame
from tactics.scenes.labels import _ARTICULATED_CODES
from tactics.scenes.pose import _instance_motion

from .camera import CameraObservation


class Visibility(IntEnum):
    """One outcome per source pixel. Only OCCLUDED proves a nearer, distinct instance."""

    BACKGROUND = 0
    MOTION_UNAVAILABLE = 1
    CLIPPED = 2
    OUTSIDE = 3
    MISSING = 4
    BOUNDARY = 5
    DEPTH_MISMATCH = 6
    INSTANCE_MISMATCH = 7
    SEMANTIC_MISMATCH = 8
    OCCLUDED = 9
    MATCHED = 10


def _taps(pixels):
    """Indices and weights of contributing centres. Exact centres use no neighbours."""
    xy = pixels - 0.5
    low = np.floor(xy).astype(np.intp)
    high = np.ceil(xy).astype(np.intp)
    u, v = low.T
    right, bottom = high.T
    dx, dy = (xy - low).T
    return (
        np.stack((v, v, bottom, bottom), axis=1),
        np.stack((u, right, u, right), axis=1),
        np.stack(((1 - dx) * (1 - dy), dx * (1 - dy), (1 - dx) * dy, dx * dy), axis=1),
    )


def _blocks(mask):
    # Bound temporary point and four-tap arrays even for full-resolution cameras.
    indices = np.flatnonzero(mask)
    for start in range(0, len(indices), 65536):
        yield np.unravel_index(indices[start : start + 65536], mask.shape)


@dataclass(frozen=True, slots=True, eq=False)
class SurfaceCorrespondence:
    """Read-only results on the source pixel grid.

    target_px holds (right, down) coordinates from the target's top-left edge.
    depth_error_m is projected minus sampled target axial depth in metres.
    Undefined coordinates and errors are NaN. Compare status with Visibility.
    """

    status: np.ndarray
    target_px: np.ndarray
    depth_error_m: np.ndarray
    _source: tuple = field(repr=False)
    _target: tuple = field(repr=False)

    def reciprocal(self, reverse: SurfaceCorrespondence) -> np.ndarray:
        """Require all reverse taps to match and return within half a source pixel."""
        if self._source != reverse._target or self._target != reverse._source:
            raise ValueError("Expected correspondence for the reverse pair of views")
        keep = np.zeros(self.status.shape, bool)
        for y, x in _blocks(self.status == Visibility.MATCHED):
            v, u, weights = _taps(self.target_px[y, x])
            valid = (reverse.status[v, u] == Visibility.MATCHED).all(axis=1)
            back = np.einsum("ij,ijk->ik", weights, reverse.target_px[v, u])
            keep[y, x] = valid & (np.hypot(back[:, 0] - x - 0.5, back[:, 1] - y - 0.5) <= 0.5)
        keep.setflags(write=False)
        return keep


def _offsets(view, u, v, depth):
    """Unproject continuous pixels to world displacements from the eye."""
    rays = np.stack((u * (2 / view.width) - 1, 1 - v * (2 / view.height), np.ones_like(u)), axis=-1)
    return (rays @ view._world_from_xyw().T) * depth[..., None]


def _project(source, target, y, x, moves):
    """Use the same clip transforms as rendering, including off-axis intrinsics."""
    from trimesh import transform_points

    a, b = source.view, target.view
    points = _offsets(a, x + 0.5, y + 0.5, source.depth_m[y, x]) + a.pose[:3, 3]
    if moves:
        owners = source.instance[y, x]
        for code, transform in moves.items():
            selected = owners == code
            if selected.any():
                points[selected] = transform_points(points[selected], transform)

    clip = b.clip_from_world()[[0, 1, 3]]
    projected = (points - b.pose[:3, 3]) @ clip[:, :3].T
    return projected[:, :2], projected[:, 2]


def _continuous(target, u, v, depths, pixels, sample, tolerance):
    # A single label can span a gap (e.g. opposite sides of a window).
    # The interpolated point must lie near every contributing tangent plane.
    points = _offsets(target.view, u + 0.5, v + 0.5, depths)
    centre = _offsets(target.view, *pixels.T, sample)
    distances = np.einsum("ijk,ijk->ij", target.normals[v, u], points - centre[:, None])
    return (np.abs(distances) <= tolerance[:, None]).all(axis=1)


def _compare(target, pixels, z, owners, classes, tolerance_m, relative_tolerance):
    v, u, weights = _taps(pixels)
    depths = target.depth_m[v, u].astype(float)
    ids = target.instance[v, u]
    labels = target.semantic[v, u]
    valid = (
        (depths >= target.view.near_m) & (depths <= target.view.far_m) & (ids != 0) & (labels != 0)
    )
    # Interpolate inverse axial depth only on a single labelled surface.
    # It varies affinely on a projected plane, even under a grazing view.
    uniform = (
        valid.all(axis=1) & (ids == ids[:, :1]).all(axis=1) & (labels == labels[:, :1]).all(axis=1)
    )
    sampled = np.full(len(z), np.nan)
    sampled[uniform] = 1 / (weights[uniform] / depths[uniform]).sum(axis=1)
    check = uniform & (weights[:, 0] < 1)
    if target.normals is not None and check.any():
        uniform[check] = _continuous(
            target,
            u[check],
            v[check],
            depths[check],
            pixels[check],
            sampled[check],
            tolerance_m + relative_tolerance * sampled[check],
        )
        sampled[~uniform] = np.nan
    error = z - sampled
    tolerance = tolerance_m + relative_tolerance * z
    same = ids[:, 0] == owners
    close = np.abs(error) <= tolerance
    status = np.full(len(z), Visibility.BOUNDARY, np.uint8)
    status[~valid.any(axis=1)] = Visibility.MISSING
    status[uniform & ~close] = Visibility.DEPTH_MISMATCH
    status[close & ~same] = Visibility.INSTANCE_MISMATCH
    status[close & same & (labels[:, 0] != classes)] = Visibility.SEMANTIC_MISMATCH
    status[close & same & (labels[:, 0] == classes)] = Visibility.MATCHED
    # Same-instance depth changes and silhouettes are ambiguous without part geometry.
    nearer = (depths < (z - tolerance)[:, None]).all(axis=1)
    status[uniform & ~same & nearer] = Visibility.OCCLUDED
    return status, error


def _key(observation):
    return (
        observation.sensor_id,
        observation.timestamp_ms,
        observation.depth_m.shape,
        observation.view.clip_from_world().tobytes(),
    )


def match_surfaces(
    source: CameraObservation,
    target: CameraObservation,
    *,
    frames: tuple[SceneFrame, SceneFrame] | None = None,
    tolerance_m: float = 0.02,
    relative_tolerance: float = 0.001,
) -> SurfaceCorrespondence:
    """Find source surfaces in another calibrated camera of the same episode.

    A match requires consistent instance, semantic and axial depth at the
    projected position. The tolerance in metres is tolerance_m plus
    relative_tolerance times projected depth. Reverse the inputs to find
    newly revealed pixels on the target grid via Visibility.OCCLUDED.

    Across timestamps, map and static instances stay in world coordinates.
    Pass both 3D frames in observation order to transport participant bodies.
    Unknown motion, missing participants and independently moving wheels
    remain MOTION_UNAVAILABLE. Same-time views need no live scene.
    """
    if any(not isfinite(t) or t < 0 for t in (tolerance_m, relative_tolerance)):
        raise ValueError("Depth tolerances must be finite and non-negative")
    for image in (source, target):
        if image.semantic is None or image.instance is None:
            raise ValueError("Surface correspondence requires semantic and instance channels")
    for code in source.instance_catalog.keys() & target.instance_catalog.keys():
        if source.instance_catalog[code] != target.instance_catalog[code]:
            raise ValueError(f"Conflicting camera instance keys for ID {code}")
    if frames is not None and (
        len(frames) != 2
        or any(
            frame.scene_3d is None or frame.timestamp_ms != image.timestamp_ms
            for frame, image in zip(frames, (source, target))
        )
    ):
        raise ValueError("Expected 3D frames at the source and target timestamps")

    depth = source.depth_m
    status = np.full(depth.shape, Visibility.BACKGROUND, np.uint8)
    pixels = np.full((*depth.shape, 2), np.nan)
    errors = np.full(depth.shape, np.nan)
    valid = np.isfinite(depth) & (depth > 0) & (source.instance != 0) & (source.semantic != 0)
    moves = {}
    if source.timestamp_ms != target.timestamp_ms:
        fixed, moves = _instance_motion(source.instance_catalog, frames)
        status[valid] = Visibility.MOTION_UNAVAILABLE
        movable = np.isin(source.instance, list(moves)) & ~np.isin(
            source.semantic, _ARTICULATED_CODES
        )
        valid &= movable | np.isin(source.instance, fixed)

    a, b = source.view, target.view
    size = np.array([b.width, b.height])
    status[valid] = Visibility.CLIPPED
    valid &= (depth >= a.near_m) & (depth <= a.far_m)
    for y, x in _blocks(valid):
        xy, z = _project(source, target, y, x, moves)
        front = (z >= b.near_m) & (z <= b.far_m)
        y, x, z = y[front], x[front], z[front]
        uv = (xy[front] / z[:, None] * [0.5, -0.5] + 0.5) * size
        # Roundoff must not introduce a tap on the opposite side of an edge.
        centre = np.rint(uv - 0.5) + 0.5
        uv = np.where(np.abs(uv - centre) < 1e-7, centre, uv)
        pixels[y, x] = uv
        inside = ((uv >= 0) & (uv < size)).all(axis=1)
        status[y, x] = np.where(inside, Visibility.BOUNDARY, Visibility.OUTSIDE)
        supported = ((uv >= 0.5) & (uv <= size - 0.5)).all(axis=1)
        y, x, z = y[supported], x[supported], z[supported]
        status[y, x], errors[y, x] = _compare(
            target,
            uv[supported],
            z,
            source.instance[y, x],
            source.semantic[y, x],
            tolerance_m,
            relative_tolerance,
        )

    for data in status, pixels, errors:
        data.setflags(write=False)
    return SurfaceCorrespondence(status, pixels, errors, _key(source), _key(target))
