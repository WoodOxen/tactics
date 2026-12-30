"""Share read-only Trimesh graph records between independent 3D snapshots."""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from copy import deepcopy
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

import numpy as np

if TYPE_CHECKING:
    import trimesh

    from .assembly import GeometryChanges


@dataclass(frozen=True, slots=True, eq=False)
class _Snapshot:
    """Provenance of an assembled graph, independent of which frames still hold it."""

    changes: GeometryChanges
    previous: GeometryChanges | None
    lod_roots: tuple[str, ...]
    corners: np.ndarray | None
    dynamic_roots: tuple[str, ...]


def _snapshot(world: trimesh.Scene | None) -> _Snapshot | None:
    """Copies and ordinary Trimesh scenes have no trusted incremental history."""
    return getattr(world, "_tactics_snapshot", None)


def geometry_nodes(
    world: trimesh.Scene,
) -> Iterator[tuple[str, trimesh.Trimesh, Mapping[str, Any]]]:
    """Yield node name, local mesh and part metadata in scene graph order.

    Templates and assembled scenes can share a mesh across several nodes.
    Treat meshes and metadata as read-only. Use world.graph[node][0] for the
    transform from local metres to the scene's reference frame.
    """
    graph = world.graph.transforms
    for (_, node), edge in graph.edge_data.items():
        data = graph.node_data[node]
        if "geometry" in data:
            info = (edge.get("metadata") or {}).get("tactics", {})
            yield node, world.geometry[data["geometry"]], MappingProxyType(info)


def _mesh_poses(world, previous=None):
    """Resolve current mesh references and reuse unchanged world transforms.

    Only pass poses from the direct predecessor. A change of static detail
    replaces the mesh reference without changing the placement transform.
    """
    graph = world.graph
    if previous is None:
        for node in graph.nodes_geometry:
            pose, name = graph[node]
            yield node, world.geometry[name], pose
        return

    changes = _snapshot(world).changes
    moved = set(changes.added).union(changes.updated)
    forest = graph.transforms
    for node in graph.nodes_geometry:
        name = forest.node_data[node]["geometry"]
        pose = previous.get(node)
        if moved:
            edge = forest.edge_data[forest.parents[node], node]
            if edge["metadata"]["tactics"]["instance_id"] in moved:
                pose = None
        if pose is None:
            pose = graph[node][0]
        yield node, world.geometry[name], pose


def _publish(world, previous, changes, lod_roots, corners, instances):
    """Keep provenance local to the read-only graph, outside exported metadata."""
    if world is previous:
        return world
    # A static graph can become current again after a seek or the last exit.
    # Its first publication must keep its original predecessor.
    if _snapshot(world) is not None:
        world = _compose(world, ())
    parent = _snapshot(previous)
    world._tactics_snapshot = _Snapshot(
        changes, parent.changes if parent else None, lod_roots, corners, tuple(instances)
    )
    return world


@dataclass(frozen=True, slots=True, eq=False)
class Instance:
    """The topology and meshes of one participant, plus its current local transforms."""

    layout: tuple
    pose: tuple
    source: trimesh.Scene
    edges: dict
    level: int = 0

    def _root_matrix(self, root: str) -> np.ndarray:
        return self.edges["participants", root]["matrix"]

    def _reposition(self, root: str, pose: tuple, matrix: np.ndarray, overrides: dict) -> Instance:
        """Replace only changed edges, including parts moving at a stationary root."""
        changes = {("participants", root): matrix} if pose != self.pose else {}
        for child, local in overrides.items():
            node = f"{root}/{child}"
            edge = (self.source.graph.transforms.parents[node], node)
            if not np.array_equal(local, self.edges[edge]["matrix"]):
                changes[edge] = local
        if not changes:
            return self
        edges = self.edges.copy()
        for edge, local in changes.items():
            edges[edge] = dict(edges[edge], matrix=local)
        return replace(self, pose=pose, edges=edges)

    def _select(self, root, level, master, template):
        """Keep current root and part transforms when swapping dynamic meshes."""
        selected = _select_meshes(self.source, [(root, level, master, template)], self.edges)
        return replace(
            self, source=selected, edges=selected.graph.transforms.edge_data, level=level
        )


def _compose(static: trimesh.Scene, instances: Iterable[Instance]) -> trimesh.Scene:
    """Populate fresh Trimesh indices, sharing unchanged graph records read-only.

    SceneGraph.copy deep-copies every transform and metadata dictionary. Build
    the three forest indices together before any cached graph lookup instead.
    Replacing whole records keeps prior graphs and their caches independent.
    """
    import trimesh

    world = trimesh.Scene(base_frame=static.graph.base_frame, metadata=static.metadata)
    graph = world.graph.transforms
    base = static.graph.transforms
    graph.parents.update(base.parents)
    graph.node_data.update(base.node_data)
    graph.edge_data.update(base.edge_data)
    world.geometry.update(static.geometry)
    for instance in instances:
        nodes = instance.source.graph.transforms
        graph.parents.update(nodes.parents)
        graph.node_data.update(nodes.node_data)
        graph.edge_data.update(instance.edges)
        world.geometry.update(instance.source.geometry)
    return world


def _select_meshes(
    current: trimesh.Scene,
    replacements: Iterable[tuple[str, int, trimesh.Scene, trimesh.Scene]],
    edges: dict | None = None,
) -> trimesh.Scene:
    """Replace only mesh references, retaining poses and the master part hierarchy."""
    selected = _compose(current, ())
    graph = selected.graph.transforms
    if edges is not None:
        graph.edge_data.update(edges)
    for root, level, master, template in replacements:
        parent = graph.parents[root]
        original = graph.edge_data[parent, root]
        info = original["metadata"]["tactics"].copy()
        if level:
            info["lod"] = level
        else:
            info.pop("lod", None)
        graph.edge_data[parent, root] = dict(original, metadata={"tactics": info})

        for child in master.graph.nodes_geometry:
            node = f"{root}/{child}"
            edge = (graph.parents[node], node)
            name = master.graph[child][1]
            base = master.geometry[name]
            # Binding can split a source mesh into moving and fixed parts. Retain
            # those derived parts when a sidecar only knows the unsplit mesh.
            mesh = template.geometry.get(name, base)
            variant = f"asset/{info['revision']}/{name}"
            if level and mesh is not base:
                digest = template.metadata["tactics"]["lod_sha256"]
                variant = f"asset/{info['revision']}:lod{level}-{digest}/{name}"
            if graph.node_data[node]["geometry"] != variant:
                graph.edge_data[edge] = dict(graph.edge_data[edge], geometry=variant)
                graph.node_data[node] = dict(graph.node_data[node], geometry=variant)
                selected.geometry[variant] = mesh

    # Derive membership and iteration order from the selected nodes, independent of seeks.
    meshes = selected.geometry
    selected.geometry = type(meshes)(
        (key, meshes[key])
        for key in dict.fromkeys(d["geometry"] for d in graph.node_data.values() if "geometry" in d)
    )
    return selected


def _place_template(
    scene, root, pose, template, pid=None, scale=(1.0, 1.0, 1.0), overrides=None
) -> None:
    """Mount a centred, ground-level template without editing any shared node."""
    spec = template.metadata["tactics"]
    info = dict(
        instance_id=root,
        source_2d_id=pid,
        asset_key=spec["key"],
        revision=spec["revision"],
        scale=scale,
    )
    scene.graph.update(
        frame_from=root.partition("/")[0], frame_to=root, matrix=pose, metadata={"tactics": info}
    )
    base = template.graph.base_frame
    sizing = np.diag((*scale, 1.0))
    for parent, child, edge in template.graph.to_edgelist():
        local = np.asarray(edge["matrix"])
        if overrides and child in overrides:
            local = overrides[child]
        elif parent == base:
            local = sizing @ local
        edge["matrix"] = local
        if "geometry" in edge:
            name = edge["geometry"]
            key = f"asset/{spec['revision']}/{name}"
            scene.geometry[key] = template.geometry[name]
            edge["geometry"] = key
        edge["metadata"] = deepcopy(edge.get("metadata", {}))
        edge["metadata"].setdefault("tactics", {})["instance_id"] = root
        scene.graph.update(
            frame_from=root if parent == base else f"{root}/{parent}",
            frame_to=f"{root}/{child}",
            **edge,
        )
