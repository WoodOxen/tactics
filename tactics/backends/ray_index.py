"""Build and reuse world-space Open3D indices for read-only scene snapshots."""

from __future__ import annotations

from collections.abc import Hashable
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING

import numpy as np

from tactics.scenes.graph import geometry_nodes

if TYPE_CHECKING:
    import open3d as o3d

    from tactics.scenes import GeometryChanges

# Below this many variable placements a second Open3D query and grouping
# can cost more than dispatching the rays to all instances directly.
_MIN_BOUNDS_INSTANCES = 32


@dataclass(frozen=True, slots=True)
class _Partition:
    scene: o3d.t.geometry.RaycastingScene
    nodes: tuple
    metadata: tuple


def _build_partition(world, entries):
    import open3d as o3d
    import trimesh

    scene = o3d.t.geometry.RaycastingScene()
    tensor = o3d.core.Tensor.from_numpy
    nodes = []
    metadata = []
    for node, info in entries:
        pose, key = world.graph[node]
        mesh = world.geometry[key]
        if (
            not isinstance(mesh, trimesh.Trimesh)
            or not len(mesh.faces)
            or mesh.faces.shape[1:] != (3,)
        ):
            raise ValueError(f"Node {node!r} requires a non-empty triangle mesh")
        if mesh.faces.min() < 0 or mesh.faces.max() >= len(mesh.vertices):
            raise ValueError(f"Invalid triangle indices at node {node!r}")
        vertices = np.ascontiguousarray(
            trimesh.transform_points(mesh.vertices, pose), dtype=np.float32
        )
        if not np.isfinite(vertices).all():
            raise ValueError(f"Non-finite world vertices at node {node!r}")
        faces = np.ascontiguousarray(mesh.faces, dtype=np.uint32)
        geometry_id = scene.add_triangles(tensor(vertices), tensor(faces))
        if geometry_id != len(nodes):
            raise RuntimeError("Expected consecutive Open3D geometry IDs")
        nodes.append(node)
        metadata.append(MappingProxyType(dict(info)))
    return _Partition(scene, tuple(nodes), tuple(metadata))


def _groups(world, snapshot):
    """Keep graph order as the global ID order, even for interleaved layers."""
    variable = set(snapshot.lod_roots).union(snapshot.dynamic_roots) if snapshot else ()
    groups = {}
    ids = {}
    # Use incoming edges for part labels, including repeated uses of one mesh.
    for node, _, info in geometry_nodes(world):
        key = None
        if snapshot:
            root = info.get("instance_id")
            # Coplanar map surfaces can have different reflectances. Separate
            # fixed labels so an exact tie can be resolved in graph order.
            key = root if root in variable else (info.get("semantic"), info.get("material_role"))
        ids[node] = len(ids)
        groups.setdefault(key, []).append((node, info))
    return groups or {None: []}, ids


@dataclass(frozen=True, slots=True)
class _Bounds:
    scene: o3d.t.geometry.RaycastingScene
    roots: tuple[str, ...]
    origin_limit_m: float


def _bounds_scene(corners, roots):
    """Use one persistent Open3D scene of conservative boxes for large layouts."""
    import open3d as o3d
    import trimesh

    scene = o3d.t.geometry.RaycastingScene()
    box = trimesh.creation.box()
    tensor = o3d.core.Tensor.from_numpy
    faces = tensor(np.ascontiguousarray(box.faces, dtype=np.uint32))
    # Master bounds enclose all LODs. Cover float32 rounding in both box
    # coordinates and ray origins, with at least 1 cm for small layouts.
    margin = 32 * np.finfo(np.float32).eps
    limit = max(0.01 / margin, np.abs(corners).max())
    low = corners.min(axis=1) - limit * margin
    high = corners.max(axis=1) + limit * margin
    vertices = np.where(box.vertices > 0, high[:, None], low[:, None]).astype(np.float32)
    for points in vertices:
        scene.add_triangles(tensor(points), faces)
    return _Bounds(scene, roots, limit)


def _candidates(bounds, rays):
    """Include entry and exit hits, even beyond range for rays starting inside."""
    if np.abs(rays.numpy()[:, :3]).max() > bounds.origin_limit_m:
        # A distant origin can round a grazing ray past a padded box.
        return {}
    contacts = bounds.scene.list_intersections(rays)
    count = rays.shape[0]
    # Sort and deduplicate (box, ray) pairs together. A line through a box
    # usually has two contacts, but each partition should see the ray once.
    pairs = contacts["geometry_ids"].numpy().astype(np.uint64) * count
    pairs += contacts["ray_ids"].numpy()
    pairs = np.unique(pairs)
    cuts = np.searchsorted(pairs, np.arange(1, len(bounds.roots), dtype=np.uint64) * count)
    return dict(zip(bounds.roots, np.split((pairs % count).astype(np.intp), cuts), strict=True))


@dataclass(frozen=True, slots=True)
class RayIndexStats:
    """Work performed to prepare the current Open3D ray index.

    Counts include fixed geometry partitions. Only individually indexed
    participants and static placements appear in rebuilt_instances.
    """

    partition_count: int
    rebuilt_count: int = 0
    rebuilt_instances: tuple[str, ...] = ()
    bounds_rebuilt: bool = False


@dataclass(frozen=True, slots=True)
class _RayIndex:
    version: GeometryChanges | None
    partitions: dict[Hashable, _Partition]
    ids: dict[Hashable, np.ndarray]
    nodes: MappingProxyType
    metadata: MappingProxyType
    bounds: _Bounds | None
    static_keys: tuple[Hashable, ...]
    dynamic_keys: tuple[str, ...]
    stats: RayIndexStats


def _build_index(world, snapshot, previous=None, *, force=False):
    """Stage an entire replacement table before publishing any of its indices."""
    import trimesh

    if world is None:
        raise ValueError("Request a 3D frame with Scene.update(..., build_3d=True)")
    if not isinstance(world, trimesh.Scene):
        raise TypeError("scene_3d must be a trimesh.Scene")

    # An explicit update may follow in-place edits. Ignore cached bounds and
    # never use the edited geometry as a baseline for later deltas.
    version = snapshot.changes if snapshot and not force else None
    roots = snapshot.lod_roots if snapshot else ()
    reusable = {}
    dirty = set()
    bounds = None
    bounds_rebuilt = False
    # Revision numbers and episode IDs alone can match across unrelated scenes.
    if (
        version
        and previous
        and snapshot.previous is not None
        and snapshot.previous is previous.version
    ):
        reusable = previous.partitions
        bounds = previous.bounds
        dirty.update(version.added)
        dirty.update(version.updated)
        dirty.update(version.lod_changed)
    elif version and len(roots) >= _MIN_BOUNDS_INSTANCES:
        bounds = _bounds_scene(snapshot.corners, roots)
        bounds_rebuilt = True

    partitions = {}
    rebuilt = []
    groups, order = _groups(world, snapshot)
    ids = {}
    nodes = dict(enumerate(order))
    metadata = {}
    # Iterating the current layout drops departed participants and updates the ID
    # mapping even when the caller only changed the participant order.
    for key, entries in groups.items():
        if key in reusable and key not in dirty:
            part = reusable[key]
        else:
            part = _build_partition(world, entries)
            rebuilt.append(key)
        partitions[key] = part
        local = [order[node] for node in part.nodes]
        ids[key] = np.asarray(local, dtype=np.uint32)
        metadata.update(zip(local, part.metadata, strict=True))
    dynamic = frozenset(snapshot.dynamic_roots) if snapshot else frozenset()
    return _RayIndex(
        version,
        partitions,
        ids,
        MappingProxyType(nodes),
        MappingProxyType(metadata),
        bounds,
        tuple(k for k in partitions if k not in dynamic),
        tuple(k for k in partitions if k in dynamic),
        RayIndexStats(
            partition_count=len(partitions),
            rebuilt_count=len(rebuilt),
            rebuilt_instances=tuple(k for k in rebuilt if isinstance(k, str)),
            bounds_rebuilt=bounds_rebuilt,
        ),
    )
