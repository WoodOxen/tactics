"""Assemble 3D frames using geometry cached for one scene."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from copy import deepcopy
from math import isfinite
from numbers import Real
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import numpy as np

if TYPE_CHECKING:
    import trimesh
    from shapely import STRtree
    from tactics2d.participant.element import ParticipantBase
    from tactics2d.participant.trajectory import State

    from tactics.asset.objects.binding import BoundTemplate

    from .scene import Scene


def participant_node(participant_id: int | str) -> str:
    """Return the participant root for mounting a sensor by native Tactics2D ID."""
    return _instance_id("participants", participant_id)


class SceneAssembler:
    """Reuse static geometry, fallback meshes and bound models across frames of one scene."""

    def __init__(self) -> None:
        self._static_3d: trimesh.Scene | None = None
        self._placement_index: STRtree | None = None
        self._fallback_meshes: dict[tuple, trimesh.Trimesh] = {}
        self._models: dict[str, BoundTemplate] = {}

    def _build_static(self, scene: Scene) -> None:
        import trimesh
        from shapely import STRtree, union_all

        from .geometry import map_surfaces

        static = trimesh.Scene()
        for group in ("map", "static", "participants"):
            static.graph.update(frame_to=group)
        roads = []
        counts = Counter()
        if scene.map_ is not None:
            for kind, source, semantic, polygon, mesh in map_surfaces(scene.map_):
                instance = _instance_id(f"map/{kind}", source)
                part = str(counts[instance])
                counts[instance] += 1
                node = f"{instance}/{part}"
                info = dict(
                    instance_id=instance, part_id=part, source_2d_id=source, semantic=semantic
                )
                static.add_geometry(
                    mesh,
                    node_name=node,
                    geom_name=node,
                    parent_node_name="map",
                    metadata={"tactics": info},
                )
                if scene.placements and semantic == "road":
                    roads.append(polygon)

        footprints = []
        if scene.placements:
            from tactics2d.geometry.spatial import oriented_box

            road = union_all(roads)
            for placement in scene.placements:
                root = _instance_id("static", placement.placement_id)
                if not placement.placement_id or root in static.graph.nodes:
                    raise ValueError(f"Empty or duplicate placement ID: {placement.placement_id!r}")
                pose = _pose(placement.position_m, placement.yaw_rad)
                template = scene.assets.load(placement.asset)
                length, width, _ = template.metadata["tactics"]["dimensions_m"]
                footprint = oriented_box(*placement.position_m, placement.yaw_rad, length, width)
                clearance = placement.minimum_road_clearance_m
                if not isfinite(clearance) or clearance < 0:
                    raise ValueError(f"Invalid road clearance for {root}")
                if roads and (footprint.intersects(road) or footprint.distance(road) < clearance):
                    raise ValueError(f"{root} is too close to a road")
                if any(footprint.intersects(other) for other in footprints):
                    raise ValueError(f"{root} overlaps another placement")
                footprints.append(footprint)
                _place_template(static, root, pose, template)

        self._placement_index = STRtree(footprints) if footprints else None
        self._static_3d = static

    def build(
        self,
        scene: Scene,
        active: Sequence[tuple[ParticipantBase, State]],
        keys: Mapping[Any, str | None],
    ) -> trimesh.Scene:
        import trimesh

        from tactics.asset.objects.binding import bind_dynamic

        from ._pose import heading_rad, past_poses
        from .geometry import participant_mesh

        if self._static_3d is None:
            self._build_static(scene)

        # Scene.copy() duplicates all meshes and textures. Only copy the graph.
        result = trimesh.Scene(graph=self._static_3d.graph.copy())
        result.geometry.update(self._static_3d.geometry)
        result.metadata["tactics"] = {"episode_id": scene.episode_id}
        for actor, state in active:
            pid = actor.id_
            root = participant_node(pid)
            shape = getattr(actor, "geometry", None)
            dimensions = tuple(getattr(actor, a, None) for a in ("length", "width", "height"))
            yaw = heading_rad(state)
            if yaw is None:
                if not isinstance(shape, Real) and (shape is not None or dimensions[0] is not None):
                    raise ValueError(f"Missing heading for {root}")
                yaw = 0.0
            pose = _pose(state.location, yaw)
            if self._placement_index is not None:
                footprint = _traffic_footprint(actor, state, pose)
                hits = self._placement_index.query(footprint, predicate="intersects")
                if hits.size:
                    placement = scene.placements[hits.min()]
                    raise ValueError(f"Placement {placement.placement_id} overlaps {root}")

            key = keys[pid]
            if key is None:
                kind = getattr(actor, "type_", None)
                mesh_key = (shape, dimensions, kind)
                if mesh_key not in self._fallback_meshes:
                    self._fallback_meshes[mesh_key] = participant_mesh(actor)
                info = dict(
                    instance_id=root,
                    source_2d_id=pid,
                    asset_key=None,
                    part_id="body",
                    semantic=kind or type(actor).__name__.lower(),
                )
                result.add_geometry(
                    self._fallback_meshes[mesh_key],
                    node_name=root,
                    geom_name=root,
                    parent_node_name="participants",
                    transform=pose,
                    metadata={"tactics": info},
                )
                continue

            if key not in self._models:
                self._models[key] = bind_dynamic(scene.assets.load(key))
            model = self._models[key]
            template = model.template
            nominal = template.metadata["tactics"]["dimensions_m"]
            scale = tuple(
                1.0 if value is None else value / size
                for value, size in zip(dimensions, nominal, strict=True)
            )
            if not all(isfinite(s) and s > 0 for s in scale):
                raise ValueError(f"Invalid dimensions for {root}")
            overrides = model.local_transforms(scale, past_poses(actor, state))
            _place_template(result, root, pose, template, pid, scale, overrides)
        return result


def _instance_id(group, source):
    # Keep integer 8 distinct from string "8", even in a string-only scene graph.
    return f"{group}/{type(source).__name__}:{quote(str(source), safe='')}"


def _pose(xy, yaw):
    from trimesh.transformations import rotation_matrix

    if not all(v is not None and isfinite(v) for v in (*xy, yaw)):
        raise ValueError("Expected finite map coordinates and yaw")
    pose = rotation_matrix(yaw, (0, 0, 1))
    pose[:2, 3] = xy
    return pose


def _traffic_footprint(actor, state, pose):
    from shapely import LinearRing, Point, Polygon
    from shapely.affinity import affine_transform

    local = getattr(actor, "geometry", None)
    if local is None:
        return Point(state.location)
    # Tactics2D's get_pose uses the recorded yaw. If only velocity was
    # available, use the same inferred transform as the 3D instance.
    if not isinstance(local, Real) and (state.heading is None or not isfinite(state.heading)):
        matrix = (*pose[:2, :2].ravel(), *pose[:2, 3])
        return affine_transform(Polygon(local), matrix)
    shape = actor.get_pose(state.frame)
    if isinstance(shape, tuple):
        center, radius = shape
        return Point(center).buffer(radius)
    return Polygon(shape) if isinstance(shape, LinearRing) else shape


def _place_template(scene, root, pose, template, pid=None, scale=(1.0, 1.0, 1.0), overrides=None):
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
