"""Estimate wheel rotation from recorded planar motion."""

from __future__ import annotations

from bisect import bisect_left
from copy import deepcopy
from math import atan2, isfinite
from typing import TYPE_CHECKING

import numpy as np
import trimesh

if TYPE_CHECKING:
    from tactics2d.participant.element import ParticipantBase
    from tactics2d.participant.trajectory import State


def prepare_wheels(template: trimesh.Scene) -> trimesh.Scene:
    """Keep disconnected body panels out of single-mesh rolling assemblies.

    The registry preserves the original GLB. Only split a wheel with a clear
    radial outlier and a detached minority of faces outside the tyre envelope.
    Keep the source part ID on the wheel and share both pieces' PBR material.
    """
    result = template
    edges = template.graph.to_edgelist()
    for base, hub, pivot in edges:
        wheel = pivot.get("metadata", {}).get("tactics", {})
        if "radius_m" not in wheel:
            continue
        parts = [e for e in edges if e[0] == hub]
        if len(parts) != 1:
            continue
        _, node, part = parts[0]
        name = part["geometry"]
        mesh = template.geometry[name]
        local = np.array(part["matrix"])
        points = trimesh.transform_points(mesh.vertices, local)
        radial = np.linalg.norm(points[:, [0, 2]], axis=1)
        radius = wheel["radius_m"]
        if radial.max() < 1.25 * radius:
            continue
        # Allow 10% for imprecise nominal radii. Never cut a continuous surface,
        # including across UV seams where the same point has multiple indices.
        fixed = radial[mesh.faces].max(axis=1) > 1.1 * radius
        if not 0 < fixed.mean() < 0.1:
            continue
        _, ids = np.unique(points.round(6), axis=0, return_inverse=True)
        labels = ids.reshape(-1)[mesh.faces]
        if np.intersect1d(labels[fixed], labels[~fixed]).size:
            continue

        if result is template:
            result = trimesh.Scene(graph=template.graph.copy(), metadata=template.metadata)
            result.geometry.update(template.geometry)
        rolling, panel = mesh.submesh([~fixed, fixed], copy_material=False)
        panel_id = f"{node}_body"
        result.geometry[panel_id] = panel
        original_pose = template.graph[node][0]
        data = deepcopy(part["metadata"])
        data["tactics"].update(part_id=panel_id, semantic="vehicle")
        result.graph.update(
            frame_from=base,
            frame_to=panel_id,
            geometry=panel_id,
            matrix=original_pose,
            metadata=data,
        )

        # Fit the rotation axis once. The furthest tread vertex determines
        # ground support for every roll phase, without vertical bobbing.
        tread = points[mesh.faces[~fixed].ravel()][:, [0, 2]]
        center = (tread.min(axis=0) + tread.max(axis=0)) / 2
        support = float(np.linalg.norm(tread - center, axis=1).max())
        anchor = np.array(pivot["matrix"])
        anchor[0, 3] += center[0]
        anchor[2, 3] = support
        local[[0, 2], 3] -= center
        data = deepcopy(pivot["metadata"])
        data["tactics"]["radius_m"] = support
        result.graph.update(frame_from=base, frame_to=hub, matrix=anchor, metadata=data)
        rolling_id = f"{node}_rolling"
        result.geometry[rolling_id] = rolling
        result.graph.update(
            frame_from=hub,
            frame_to=node,
            geometry=rolling_id,
            matrix=local,
            metadata=deepcopy(part["metadata"]),
        )
    if result is not template:
        for unused in result.geometry.keys() - result.graph.geometry_nodes.keys():
            del result.geometry[unused]
    return result


def heading_rad(state: State) -> float | None:
    """Read yaw in radians from +X, using travel direction if needed."""
    yaw = getattr(state, "heading", None)
    if yaw is not None and isfinite(yaw):
        return yaw
    velocity = getattr(state, "velocity", None)
    if velocity is None:
        velocity = getattr(state, "vx", None), getattr(state, "vy", None)
    vx, vy = velocity
    if vx is None or vy is None or not (isfinite(vx) and isfinite(vy)) or not (vx or vy):
        return None
    return atan2(vy, vx)


def _past_poses(participant, state):
    trajectory = getattr(participant, "trajectory", None)
    if not trajectory:
        return []
    end = bisect_left(trajectory.frames, state.frame)
    poses = []
    for i in range(end, -1, -1):
        sample = state if i == end else participant.get_state(trajectory.frames[i])
        yaw = heading_rad(sample)
        if yaw is None or any(v is None or not isfinite(v) for v in sample.location):
            break
        poses.append((*sample.location, yaw))
    return poses[::-1]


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
    participant: ParticipantBase,
    state: State,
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
    for _, node, edge in template.graph.to_edgelist():
        info = edge.get("metadata", {}).get("tactics", {})
        if "radius_m" in info:
            wheels[node] = info
    if not wheels:
        return {}
    poses = _past_poses(participant, state)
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
