# Copyright (C) 2026, Tactics2D Authors. Released under the GNU GPLv3.
# SPDX-License-Identifier: GPL-3.0-or-later

"""Read planar traffic poses and validate rigid sensor transforms."""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Iterator
from dataclasses import dataclass
from math import atan2, isfinite
from typing import TYPE_CHECKING

import numpy as np
from numpy.typing import ArrayLike

if TYPE_CHECKING:
    from tactics2d.participant.element import ParticipantBase
    from tactics2d.participant.trajectory import State


def _rigid_pose(value: ArrayLike) -> np.ndarray:
    """Own a read-only 4x4 transform with translation in metres."""
    from trimesh.transformations import is_rigid

    pose = np.array(value, dtype=float, copy=True)
    # Allow rotations rounded to float32, but keep the tighter bound on
    # perspective terms. Trimesh also accepts reflections and ignores translation.
    if (
        not np.isfinite(pose).all()
        or not is_rigid(pose, epsilon=1e-6)
        or np.any(np.abs(pose[3, :3]) > 1e-8)
        or np.linalg.det(pose[:3, :3]) <= 0
    ):
        raise ValueError("Sensor pose must be a rigid 4x4 transform")
    pose.setflags(write=False)
    return pose


def _heading_rad(state: State) -> float | None:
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


def _instance_motion(catalog, frames):
    """Resolve fixed instances and rigid world-to-world motion between two snapshots."""
    from trimesh.transformations import inverse_matrix

    fixed, moves = [], {}
    if frames is not None:
        before, after = (frame.scene_3d for frame in frames)
        episodes = [
            world.metadata.get("tactics", {}).get("episode_id") for world in (before, after)
        ]
        if episodes[0] != episodes[1]:
            raise ValueError("Surface correspondence requires frames from one episode")
    for code, node in catalog.items():
        if node.startswith(("map/", "static/")):
            fixed.append(code)
        elif frames is not None and node.startswith("participants/"):
            if node in before.graph.nodes and node in after.graph.nodes:
                moves[code] = after.graph[node][0] @ inverse_matrix(before.graph[node][0])
    return fixed, moves


def _past_poses(participant: ParticipantBase, state: State) -> Iterator[tuple[float, float, float]]:
    """Yield the available pose history through the requested time in chronological order."""
    trajectory = getattr(participant, "trajectory", None)
    if not trajectory:
        return
    end = bisect_left(trajectory.frames, state.frame)
    poses = []
    for i in range(end, -1, -1):
        sample = state if i == end else participant.get_state(trajectory.frames[i])
        yaw = _heading_rad(sample)
        if yaw is None or any(v is None or not isfinite(v) for v in sample.location):
            break
        poses.append((*sample.location, yaw))
    yield from reversed(poses)


@dataclass(frozen=True, slots=True, eq=False)
class _Progress:
    """Motion of one instance at the last successfully assembled source sample."""

    frames: list[int]
    index: int
    stamp: int
    pose: tuple
    scale: tuple
    model: object
    motion: object


def _part_transforms(model, scale, participant, state, pose, previous):
    """Reuse only an adjacent sample on the same trajectory, rig and scale."""
    frames = getattr(getattr(participant, "trajectory", None), "frames", ())
    i = bisect_left(frames, state.frame)
    poses, prior = _past_poses(participant, state), None
    if (
        previous is not None
        and previous.model is model
        and previous.scale == scale
        and previous.frames is frames
        and i == previous.index + 1
        and frames[i - 1] == previous.stamp
    ):
        # A caller may have corrected the previous sample in place.
        last = participant.get_state(previous.stamp)
        if (*last.location, _heading_rad(last)) == previous.pose:
            poses, prior = (pose,), previous.motion
    overrides, motion = model.transforms(scale, poses, prior)
    return overrides, _Progress(frames, i, state.frame, pose, scale, model, motion)
