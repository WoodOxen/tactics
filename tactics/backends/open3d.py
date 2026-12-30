# Copyright (C) 2026, Tactics2D Authors. Released under the GNU GPLv3.
# SPDX-License-Identifier: GPL-3.0-or-later

"""Open3D ray queries and point-cloud export with optional dependencies."""

from __future__ import annotations

from collections.abc import Hashable, Mapping
from types import MappingProxyType
from typing import TYPE_CHECKING
from weakref import ref

import numpy as np

from tactics.scenes.graph import _snapshot

from .ray_index import RayIndexStats, _build_index, _candidates
from .raycasting import RayHits, RayPart

if TYPE_CHECKING:
    import open3d as o3d
    import trimesh


# One normalized ray grid and five static hit arrays, at most 3.5 MiB.
_MAX_CACHED_RAYS = 65536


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
    """Share persistent Open3D indices across frames and sensors.

    Use trace() for self-contained sensor results. For low-level cast()
    queries, nodes[geometry_id] identifies the placed Trimesh node and
    metadata[geometry_id] gives its tactics fields. Resolve these before
    switching frames, since IDs are local to the current frame.
    """

    def __init__(self) -> None:
        try:
            import open3d as o3d
        except ImportError as exc:
            raise ImportError("Install tactics[raycasting] to use Open3DRaycaster") from exc

        self._o3d = o3d
        self._index = None
        self._index_stats = RayIndexStats(0)
        self._static_query = None
        self._source = None
        self.nodes: Mapping[int, Hashable] = MappingProxyType({})
        self.metadata: Mapping[int, Mapping[str, object]] = MappingProxyType({})

    @property
    def index_stats(self) -> RayIndexStats:
        """Report the last successful prepare or update, including prepare inside trace.

        A repeated preparation of the same snapshot reports zero rebuilds.
        Low-level cast and occluded queries leave these statistics unchanged.
        """
        return self._index_stats

    def prepare(self, scene_3d: trimesh.Scene) -> None:
        """Reuse a read-only frame across sensors. Call update after in-place edits."""
        if scene_3d is not None and self._source is not None and self._source() is scene_3d:
            self._index_stats = RayIndexStats(len(self._index.partitions))
            return
        snapshot = _snapshot(scene_3d)
        if snapshot is None:
            self.update(scene_3d)
        else:
            self._publish(scene_3d, _build_index(scene_3d, snapshot, self._index))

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
            if geometry_id == self._o3d.t.geometry.RaycastingScene.INVALID_ID:
                parts.append(RayPart())
                continue
            info = self.metadata[geometry_id]
            parts.append(
                RayPart(
                    instance_id=info.get("instance_id", ""),
                    part_id=info.get("part_id", ""),
                    semantic=info.get("semantic", "unknown"),
                    material_role=info.get("material_role"),
                    source_semantic=info.get("source_semantic"),
                )
            )
        distance = hits["t_hit"]
        return RayHits(
            distance, hits["primitive_normals"], indices.reshape(distance.shape), tuple(parts)
        )

    def update(self, scene_3d: trimesh.Scene) -> None:
        """Force a full rebuild, including after edits to caller-owned geometry."""
        self._publish(scene_3d, _build_index(scene_3d, _snapshot(scene_3d), force=True))

    def _publish(self, world, index):
        # The same box index proves continuity of the layout. Static nodes
        # precede all participants in every Tactics graph, keeping their IDs.
        if self._static_query is not None and (
            self._index.bounds is not index.bounds or index.version.lod_changed
        ):
            self._static_query = None
        self._source = ref(world)
        self._index = index
        self._index_stats = index.stats
        self.nodes = index.nodes
        self.metadata = index.metadata

    def _rays(self, origins_m, directions, max_distance_m):
        if self._index is None:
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
        if len(self._index.partitions) == 1:
            part = next(iter(self._index.partitions.values()))
            hits = {key: value.numpy() for key, value in part.scene.cast_rays(rays).items()}
        else:
            hits = self._nearest(rays)
        distance = hits["t_hit"]
        miss = ~np.isfinite(distance) | (distance > max_distance_m)
        distance[miss] = np.inf
        for key in ("geometry_ids", "primitive_ids"):
            hits[key][miss] = self._o3d.t.geometry.RaycastingScene.INVALID_ID
        for key in ("primitive_uvs", "primitive_normals"):
            hits[key][miss] = np.nan
        for array in hits.values():
            array.setflags(write=False)
        return hits

    def _nearest(self, rays):
        """Merge complete hits, breaking inter-partition ties by graph order."""
        index = self._index
        grid = tuple(rays.shape[:-1])
        tensor = self._o3d.core.Tensor.from_numpy
        raw = rays.numpy().reshape(-1, 6)
        flat = tensor(raw)
        count = len(raw)
        # A fixed roadside scanner can share static intersections even as
        # traffic moves. Never cache dynamic returns, clipping or measurements.
        cacheable = index.bounds is not None and 0 < count <= _MAX_CACHED_RAYS
        cached = self._static_query
        if (
            cacheable
            and cached is not None
            and np.array_equal(cached[0].view(np.uint32), raw.view(np.uint32))
        ):
            hits = {key: array.copy() for key, array in cached[1].items()}
        else:
            hits = {
                "t_hit": np.full(count, np.inf, np.float32),
                "geometry_ids": np.full(
                    count, self._o3d.t.geometry.RaycastingScene.INVALID_ID, np.uint32
                ),
                "primitive_ids": np.empty(count, np.uint32),
                "primitive_uvs": np.empty((count, 2), np.float32),
                "primitive_normals": np.empty((count, 3), np.float32),
            }
            candidates = _candidates(index.bounds, flat) if index.bounds and count else {}
            self._merge(hits, flat, index.static_keys, candidates)
            if cacheable:
                self._static_query = raw, {key: array.copy() for key, array in hits.items()}

        self._merge(hits, flat, index.dynamic_keys, {})
        return {key: array.reshape(*grid, *array.shape[1:]) for key, array in hits.items()}

    def _merge(self, hits, rays, keys, candidates):
        distance = hits["t_hit"]
        geometry = hits["geometry_ids"]
        raw = rays.numpy()
        tensor = self._o3d.core.Tensor.from_numpy
        for key in keys:
            part = self._index.partitions[key]
            subset = candidates.get(key)
            if subset is not None and not subset.size:
                continue
            result = part.scene.cast_rays(rays if subset is None else tensor(raw[subset]))
            depth = result["t_hit"].numpy()
            local = np.flatnonzero(np.isfinite(depth))
            if not local.size:
                continue
            target = local if subset is None else subset[local]
            ids = self._index.ids[key][result["geometry_ids"].numpy()[local]]
            old = distance[target]
            nearer = (depth[local] < old) | ((depth[local] == old) & (ids < geometry[target]))
            if not nearer.any():
                continue
            target, local = target[nearer], local[nearer]
            distance[target] = depth[local]
            geometry[target] = ids[nearer]
            for name in ("primitive_ids", "primitive_uvs", "primitive_normals"):
                hits[name][target] = result[name].numpy()[local]

    def occluded(
        self,
        origins_m: np.ndarray,
        directions: np.ndarray,
        max_distance_m: float = np.inf,
    ) -> np.ndarray:
        """Test world rays up to the given range in metres, preserving grid shape."""
        rays = self._rays(origins_m, directions, max_distance_m)
        blocked = np.zeros(rays.shape[:-1], dtype=bool)
        for part in self._index.partitions.values():
            blocked |= part.scene.test_occlusions(rays, tfar=max_distance_m).numpy()
            if blocked.all():
                break
        return blocked
