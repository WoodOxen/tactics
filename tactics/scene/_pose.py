# Copyright (C) 2026, Tactics2D Authors. Released under the GNU GPLv3.
# SPDX-License-Identifier: GPL-3.0-or-later

"""Rigid transforms for sensor mounts and resolved camera views."""

import numpy as np
from numpy.typing import ArrayLike


def rigid_pose(value: ArrayLike) -> np.ndarray:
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
