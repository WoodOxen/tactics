"""Derive local hub transforms from planar poses, independently of the scene clock."""

from collections.abc import Iterable

import numpy as np
import trimesh

from .template import is_hub


def _curvature(yaw, forward):
    # Estimate over up to four preceding intervals. Hold the last reliable
    # steering angle through stops and centimetre-scale tracking jitter.
    end = np.arange(1, len(yaw))
    start = np.maximum(0, end - 4)
    distance = np.r_[0.0, np.cumsum(forward)]
    travel = distance[end] - distance[start]
    moving = (np.abs(travel) > 0.02) & (forward != 0)
    curvature = np.zeros_like(yaw)
    curvature[end[moving]] = (yaw[end[moving]] - yaw[start[moving]]) / travel[moving]
    return curvature[np.maximum.accumulate(np.where(moving, end, 0))]


def wheel_rotations(
    poses: Iterable[tuple[float, float, float]],
    template: trimesh.Scene,
    *,
    scale: tuple[float, float, float] = (1.0, 1.0, 1.0),
) -> dict[str, np.ndarray]:
    """Return rotations about local hubs at the source time in milliseconds.

    The template uses metres with +X forward, +Y left and +Z up. Scale the
    wheel spacing and radius by the instance dimensions. The first available
    pose has zero roll and steering. No future poses or prior calls are used.
    """
    wheels = {}
    for parent, node, edge in template.graph.to_edgelist():
        info = edge.get("metadata", {}).get("tactics", {})
        if parent == template.graph.base_frame and is_hub(info):
            wheels[node] = info
    if not wheels:
        return {}
    poses = list(poses)
    if len(poses) < 2:
        return {name: np.eye(4) for name in wheels}

    # Recover the signed arc displacement in the body frame for each interval.
    px, py, heading = np.asarray(poses, dtype=float).T
    yaw = np.unwrap(heading)
    turn = np.diff(yaw)
    mid = yaw[:-1] + turn / 2
    chord = np.sinc(turn / (2 * np.pi))
    dx, dy = np.diff(px) / chord, np.diff(py) / chord
    forward = dx * np.cos(mid) + dy * np.sin(mid)
    lateral = dy * np.cos(mid) - dx * np.sin(mid)

    centers = np.array([template.graph[name][0][:3, 3] for name in wheels]) * scale
    x, y = centers[:, :2].T
    steerable = np.array([wheel["steer"] for wheel in wheels.values()])
    rear_x = x[~steerable].mean() if not steerable.all() else 0.0
    k = _curvature(yaw, forward)[:, None]
    steer = np.arctan2(k * (x - rear_x), 1 - k * y)
    steer[:, ~steerable] = 0.0
    limit = template.metadata["tactics"]["maximum_steering_rad"]
    steer = np.clip(steer, -limit, limit)

    # Project each hub's signed travel onto its own rolling direction.
    hub_x = forward[:, None] - turn[:, None] * y
    hub_y = lateral[:, None] + turn[:, None] * x
    travel = np.cos(steer) * hub_x + np.sin(steer) * hub_y
    radii = np.array([wheel["radius_m"] for wheel in wheels.values()]) * scale[2]
    roll = travel.sum(axis=0) / radii
    return {
        name: trimesh.transformations.euler_matrix(angle, spin, 0.0, axes="rzyx")
        for name, angle, spin in zip(wheels, steer[-1], roll)
    }


def local_transforms(
    template: trimesh.Scene,
    scale: tuple[float, float, float],
    poses: Iterable[tuple[float, float, float]],
) -> dict[str, np.ndarray]:
    """Scale hub positions with the body while keeping tyre cross-sections circular."""
    sizing = np.diag((scale[2], scale[1], scale[2], 1.0))
    result = {}
    for node, rotation in wheel_rotations(poses, template, scale=scale).items():
        local = template.graph[node][0].copy()
        local[:3, 3] *= scale
        result[node] = local @ rotation @ sizing
    return result
