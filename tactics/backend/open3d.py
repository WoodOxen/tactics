# Copyright (C) 2026, Tactics2D Authors. Released under the GNU GPLv3.
# SPDX-License-Identifier: GPL-3.0-or-later

"""Open3D ray queries and point-cloud export with optional dependencies."""

from __future__ import annotations

from collections.abc import Hashable, Mapping
from types import MappingProxyType
from typing import TYPE_CHECKING
from weakref import ref

import numpy as np

from .raycasting import RayHits, RayPart

if TYPE_CHECKING:
    import open3d as o3d
    import trimesh


def point_cloud(
    points_m: np.ndarray, intensities: np.ndarray, ray_indices: np.ndarray
) -> o3d.t.geometry.PointCloud:
    """Export N world points in metres, intensities and source grid (row, column) pairs."""
    try:
        import open3d as o3d
    except ImportError as exc:
        raise ImportError("Install tactics[raycasting] for Open3D point clouds") from exc

    tensor = o3d.core.Tensor.from_numpy
    cloud = o3d.t.geometry.PointCloud(tensor(points_m))
    cloud.point.intensities = tensor(intensities[:, None])
    cloud.point.ray_indices = tensor(ray_indices.astype(np.int32, copy=False))
    return cloud


class Open3DRaycaster:
    """Share one frame's acceleration structure across sensors.

    Use trace() for self-contained sensor results. For low-level cast()
    queries, nodes[geometry_id] identifies the placed Trimesh node and
    metadata[geometry_id] gives its tactics fields. Resolve these before
    update() replaces the frame-local IDs.
    """

    def __init__(self) -> None:
        try:
            import open3d as o3d
        except ImportError as exc:
            raise ImportError("Install tactics[raycasting] to use Open3DRaycaster") from exc

        self._o3d = o3d
        self._scene = None
        self._source = None
        self.nodes: Mapping[int, Hashable] = MappingProxyType({})
        self.metadata: Mapping[int, Mapping[str, object]] = MappingProxyType({})

    def prepare(self, scene_3d: trimesh.Scene) -> None:
        """Reuse a read-only frame across sensors. Call update after in-place edits."""
        if scene_3d is None or self._source is None or self._source() is not scene_3d:
            self.update(scene_3d)

    def trace(
        self,
        scene_3d: trimesh.Scene,
        origins_m: np.ndarray,
        directions: np.ndarray,
        max_distance_m: float = np.inf,
    ) -> RayHits:
        """Return world-space hits and a compact part table bound to this query."""
        self.prepare(scene_3d)
        hits = self.cast(origins_m, directions, max_distance_m)
        ids, indices = np.unique(hits["geometry_ids"], return_inverse=True)
        parts = []
        for geometry_id in ids:
            if geometry_id == self._scene.INVALID_ID:
                parts.append(RayPart())
                continue
            info = self.metadata[geometry_id]
            parts.append(
                RayPart(
                    instance_id=info.get("instance_id", ""),
                    part_id=info.get("part_id", ""),
                    semantic=info.get("semantic", "unknown"),
                    material_role=info.get("material_role"),
                )
            )
        distance = hits["t_hit"]
        return RayHits(
            distance, hits["primitive_normals"], indices.reshape(distance.shape), tuple(parts)
        )

    def update(self, scene_3d: trimesh.Scene) -> None:
        """Build a snapshot of frame.scene_3d in world coordinates (metres)."""
        import trimesh

        if scene_3d is None:
            raise ValueError("Request a 3D frame with Scene.update(..., build_3d=True)")
        if not isinstance(scene_3d, trimesh.Scene):
            raise TypeError("scene_3d must be a trimesh.Scene")

        scene = self._o3d.t.geometry.RaycastingScene()
        tensor = self._o3d.core.Tensor.from_numpy
        nodes = {}
        metadata = {}
        # A shared mesh can be placed many times, even within the same instance.
        # The incoming edge carries the part label, the graph gives its world pose.
        for _, node, edge in scene_3d.graph.to_edgelist():
            if "geometry" not in edge:
                continue
            pose, key = scene_3d.graph[node]
            mesh = scene_3d.geometry[key]
            if (
                not isinstance(mesh, trimesh.Trimesh)
                or not len(mesh.faces)
                or mesh.faces.shape[1:] != (3,)
            ):
                raise ValueError(f"Node {node!r} requires a non-empty triangle mesh")
            if mesh.faces.min() < 0 or mesh.faces.max() >= len(mesh.vertices):
                raise ValueError(f"Invalid triangle indices at node {node!r}")
            world = trimesh.transform_points(mesh.vertices, pose)
            vertices = np.ascontiguousarray(world, dtype=np.float32)
            if not np.isfinite(vertices).all():
                raise ValueError(f"Non-finite world vertices at node {node!r}")
            faces = np.ascontiguousarray(mesh.faces, dtype=np.uint32)
            geometry_id = scene.add_triangles(tensor(vertices), tensor(faces))
            nodes[geometry_id] = node
            info = (edge.get("metadata") or {}).get("tactics", {})
            metadata[geometry_id] = MappingProxyType(dict(info))

        self._scene = scene
        self._source = ref(scene_3d)
        self.nodes = MappingProxyType(nodes)
        self.metadata = MappingProxyType(metadata)

    def _rays(self, origins_m, directions, max_distance_m):
        if self._scene is None:
            raise RuntimeError("Call update(scene_3d) before querying rays")
        origins = np.asarray(origins_m, dtype=np.float32)
        vectors = np.asarray(directions, dtype=np.float64)
        if origins.ndim < 2 or origins.shape[-1] != 3 or vectors.shape != origins.shape:
            raise ValueError("Ray origins and directions must have matching (..., 3) shapes")
        if not np.isfinite(origins).all() or not np.isfinite(vectors).all():
            raise ValueError("Ray origins and directions must be finite")
        if not max_distance_m > 0:
            raise ValueError("Maximum ray distance must be positive")
        lengths = np.linalg.norm(vectors, axis=-1, keepdims=True)
        if (lengths == 0).any() or not np.isfinite(lengths).all():
            raise ValueError("Ray directions must have finite non-zero length")
        rays = np.empty((*origins.shape[:-1], 6), dtype=np.float32)
        rays[..., :3] = origins
        rays[..., 3:] = vectors / lengths
        return self._o3d.core.Tensor.from_numpy(rays)

    def cast(
        self,
        origins_m: np.ndarray,
        directions: np.ndarray,
        max_distance_m: float = np.inf,
    ) -> dict[str, np.ndarray]:
        """Get nearest hits for world rays shaped (N, 3) or (..., N, 3).

        Return read-only NumPy arrays with Open3D keys. t_hit is in metres,
        primitive_ids index local mesh faces, primitive_uvs are barycentric
        coordinates and primitive_normals are world face normals. Misses have
        infinite distance, uint32 INVALID_ID for both IDs and NaN vectors.
        """
        rays = self._rays(origins_m, directions, max_distance_m)
        result = self._scene.cast_rays(rays)
        hits = {key: value.numpy() for key, value in result.items()}
        distance = hits["t_hit"]
        miss = ~np.isfinite(distance) | (distance > max_distance_m)
        distance[miss] = np.inf
        for key in ("geometry_ids", "primitive_ids"):
            hits[key][miss] = self._scene.INVALID_ID
        for key in ("primitive_uvs", "primitive_normals"):
            hits[key][miss] = np.nan
        for array in hits.values():
            array.setflags(write=False)
        return hits

    def occluded(
        self,
        origins_m: np.ndarray,
        directions: np.ndarray,
        max_distance_m: float = np.inf,
    ) -> np.ndarray:
        """Test world rays up to the given range in metres, preserving grid shape."""
        rays = self._rays(origins_m, directions, max_distance_m)
        return self._scene.test_occlusions(rays, tfar=max_distance_m).numpy()
