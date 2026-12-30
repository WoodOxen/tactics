# Copyright (C) 2026, Tactics2D Authors. Released under the GNU GPLv3.
# SPDX-License-Identifier: GPL-3.0-or-later

"""World-space ray queries shared by sensors and geometry backends."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol

import numpy as np

if TYPE_CHECKING:
    import trimesh

    from .open3d import Open3DRaycaster as Open3DRaycaster


@dataclass(frozen=True, slots=True)
class RayPart:
    """Identity and surface labels shared by rays hitting one part.

    A fallback body can retain its original subtype in source_semantic for
    explicit material responses, even when multiple subtypes share a class.
    """

    instance_id: str | int = ""
    part_id: str = ""
    semantic: str = "unknown"
    material_role: str | None = None
    source_semantic: str | None = field(default=None, kw_only=True)


@dataclass(frozen=True, slots=True, eq=False)
class RayHits:
    """Read-only nearest hits, with one distance and part index per input ray.

    Distances are in metres and normals are world-space unit vectors. Misses
    have infinite distance, NaN normals and an index pointing to an empty
    RayPart. Indices refer only to this result's table, even after a new trace.
    """

    distance_m: np.ndarray
    normals: np.ndarray
    part_indices: np.ndarray
    parts: tuple[RayPart, ...]

    def __post_init__(self) -> None:
        shape = self.distance_m.shape
        if not shape or self.normals.shape != (*shape, 3) or self.part_indices.shape != shape:
            raise ValueError("Ray distances, normals and part indices must match the ray grid")
        if self.distance_m.dtype.kind != "f" or not np.all(self.distance_m >= 0):
            raise ValueError("Expected non-negative floating-point distances or +inf for misses")
        indices = self.part_indices
        if indices.dtype.kind not in "iu" or (
            indices.size and (indices.min() < 0 or indices.max() >= len(self.parts))
        ):
            raise ValueError("Ray part indices must refer to the result's part table")
        object.__setattr__(self, "parts", tuple(self.parts))
        for name in ("distance_m", "normals", "part_indices"):
            view = getattr(self, name).view()
            view.setflags(write=False)
            object.__setattr__(self, name, view)


class Raycaster(Protocol):
    """Query the geometry of a read-only 3D frame without advancing traffic."""

    def trace(
        self,
        scene_3d: trimesh.Scene,
        origins_m: np.ndarray,
        directions: np.ndarray,
        max_distance_m: float = np.inf,
    ) -> RayHits:
        """Trace matching (..., 3) world origins and directions up to a range in metres."""
        ...


def __getattr__(name: str) -> object:
    # Preserve the original import used by direct ray-query clients.
    if name == "Open3DRaycaster":
        from .open3d import Open3DRaycaster

        return Open3DRaycaster
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
