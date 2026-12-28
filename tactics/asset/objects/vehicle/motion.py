"""Derive local hub transforms from planar poses, independently of the scene clock."""

from collections.abc import Iterable
from dataclasses import dataclass
from math import cos, remainder, sin, tau

import numpy as np
import trimesh

from .template import is_hub


@dataclass(frozen=True, slots=True)
class _Motion:
    pose: tuple[float, float, float]
    intervals: tuple
    steer: np.ndarray
    travel: np.ndarray


class WheelRig:
    """Read the fixed hub layout once. Each instance owns its motion separately."""

    def __init__(self, template: trimesh.Scene) -> None:
        graph = template.graph
        hubs = {}
        for parent, node, edge in graph.to_edgelist():
            info = (edge.get("metadata") or {}).get("tactics", {})
            if parent == graph.base_frame and is_hub(info):
                hubs[node] = info
        self.local = {node: graph[node][0] for node in hubs}
        self.centers = np.array([m[:3, 3] for m in self.local.values()])
        self.radii = np.array([h["radius_m"] for h in hubs.values()])
        self.fixed = np.array([not h["steer"] for h in hubs.values()])
        self.limit = template.metadata.get("tactics", {}).get("maximum_steering_rad", 0)

    def _rotations(self, scale, poses, previous=None):
        if not self.local:
            return {}, None
        x, y, _ = (self.centers * scale).T
        rear_x = x[self.fixed].mean() if self.fixed.any() else 0.0
        steer = travel = np.zeros(len(x))
        intervals = ()
        last = None
        if previous is not None:
            last, intervals = previous.pose, previous.intervals
            steer, travel = previous.steer, previous.travel

        for pose in poses:
            if last is None:
                last = pose
                continue
            # Recover signed arc displacement in the body frame.
            turn = remainder(pose[2] - last[2], tau)
            mid = last[2] + turn / 2
            c, s = cos(mid), sin(mid)
            chord = sin(turn / 2) / (turn / 2) if turn else 1.0
            dx, dy = (pose[0] - last[0]) / chord, (pose[1] - last[1]) / chord
            forward = dx * c + dy * s
            lateral = dy * c - dx * s
            # Hold the last reliable steering through stops and tracking jitter.
            intervals = (*intervals[-3:], (forward, turn))
            distance = sum(d for d, _ in intervals)
            if abs(distance) > 0.02 and forward:
                k = sum(a for _, a in intervals) / distance
                steer = np.clip(np.arctan2(k * (x - rear_x), 1 - k * y), -self.limit, self.limit)
                steer[self.fixed] = 0.0
            travel = travel + (
                np.cos(steer) * (forward - turn * y) + np.sin(steer) * (lateral + turn * x)
            )
            last = pose

        roll = travel / (self.radii * scale[2])
        rotations = {
            node: trimesh.transformations.euler_matrix(angle, spin, 0.0, axes="rzyx")
            for node, angle, spin in zip(self.local, steer, roll)
        }
        return rotations, _Motion(last, intervals, steer, travel) if last is not None else None

    def _advance(self, scale, poses, previous):
        """Scale hub positions with the body while keeping tyres circular."""
        rotations, progress = self._rotations(scale, poses, previous)
        sizing = np.diag((scale[2], scale[1], scale[2], 1.0))
        result = {}
        for node, rotation in rotations.items():
            local = self.local[node].copy()
            local[:3, 3] *= scale
            result[node] = local @ rotation @ sizing
        return result, progress


def wheel_rotations(
    poses: Iterable[tuple[float, float, float]],
    template: trimesh.Scene,
    *,
    scale: tuple[float, float, float] = (1.0, 1.0, 1.0),
) -> dict[str, np.ndarray]:
    """Rotate local hubs from chronological (x metres, y metres, yaw radians) samples."""
    return WheelRig(template)._rotations(scale, poses)[0]


def local_transforms(
    template: trimesh.Scene,
    scale: tuple[float, float, float],
    poses: Iterable[tuple[float, float, float]],
) -> dict[str, np.ndarray]:
    """Compute local transforms from the complete available pose history."""
    return WheelRig(template)._advance(scale, poses, None)[0]
