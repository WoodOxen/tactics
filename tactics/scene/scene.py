"""Sample Tactics2D and optionally assemble a shared 3D frame."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from math import isfinite
from numbers import Real
from operator import index
from types import MappingProxyType
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import numpy as np

from .environment import Environment

if TYPE_CHECKING:
    import trimesh
    from shapely import STRtree
    from tactics2d.map.element import Map
    from tactics2d.participant.element import ParticipantBase
    from tactics2d.participant.trajectory import State

    from tactics.asset import AssetRegistry


@dataclass(frozen=True, slots=True)
class StaticAssetPlacement:
    """Place a visual asset by its ground centre in map metres, yaw CCW from +X."""

    placement_id: str
    asset: str
    position_m: tuple[float, float]
    yaw_rad: float = 0.0
    minimum_road_clearance_m: float = 0.5


@dataclass(frozen=True, slots=True)
class SceneFrame:
    """Shared sensor inputs at one source timestamp in milliseconds.

    The map, participants and states are borrowed from Tactics2D. Treat them
    as read-only. Asset keys cover only active IDs and may be unknown.
    scene_3d, when requested, has independent transforms in map metres (+Z up)
    and shares read-only geometry, UVs and materials with other frames.
    """

    timestamp_ms: int
    participant_states: tuple[tuple[ParticipantBase, State], ...]
    asset_keys: Mapping[Any, str | None]
    environment: Environment
    map_: Map | None
    scene_3d: trimesh.Scene | None = None


class Scene:
    """Bind assets once per native ID. Use a new scene for each map or episode."""

    def __init__(
        self,
        assets: AssetRegistry | None = None,
        *,
        episode_id: str = "default",
        seed: int = 0,
        map_: Map | None = None,
        placements: Sequence[StaticAssetPlacement] = (),
    ) -> None:
        self._assets = assets
        self._episode_id = episode_id
        self._seed = seed
        self._map = map_
        self._bindings: dict[Any, str | None] = {}
        self._placements = tuple(placements)
        if self._placements and assets is None:
            raise ValueError("Static placements require an asset registry")
        self._static_3d: trimesh.Scene | None = None
        self._placement_index: STRtree | None = None
        self._fallback_meshes: dict[tuple, trimesh.Trimesh] = {}
        self._rigs: dict[str, trimesh.Scene] = {}
        self.frame: SceneFrame | None = None

    @property
    def timestamp_ms(self) -> int | None:
        return self.frame.timestamp_ms if self.frame is not None else None

    @property
    def participant_states(self) -> tuple[tuple[ParticipantBase, State], ...]:
        return self.frame.participant_states if self.frame is not None else ()

    def update(
        self,
        participants: Mapping[Any, ParticipantBase],
        timestamp_ms: int,
        environment: Environment = Environment(),
        *,
        build_3d: bool = False,
    ) -> SceneFrame:
        """Read one instant in milliseconds without advancing Tactics2D.

        Pairs follow the input mapping order. Missing states are skipped.
        For map-space geometry use participant.get_pose(timestamp_ms).
        Set build_3d=True to load bound templates and build geometry once for
        all views. The default only resolves keys and needs no geometry files.
        """
        if isinstance(timestamp_ms, bool):
            raise TypeError("timestamp_ms must be an integer")
        timestamp_ms = index(timestamp_ms)

        active = []
        for participant_id, participant in participants.items():
            if participant.id_ != participant_id:
                raise ValueError(f"Participant ID does not match mapping key {participant_id!r}")
            if not participant.is_active(timestamp_ms):
                continue
            state = participant.get_state(timestamp_ms)
            if state.frame != timestamp_ms:
                raise ValueError(f"Participant {participant_id!r} returned a mismatched timestamp")
            active.append((participant, state))

        # Publish bindings only after the entire frame has been sampled and resolved.
        keys: dict[Any, str | None] = {}
        for participant, _ in active:
            pid = participant.id_
            if self._assets is None:
                keys[pid] = None
            elif pid in self._bindings:
                keys[pid] = self._bindings[pid]
            else:
                keys[pid] = self._assets.resolve(self._episode_id, participant, self._seed)

        scene_3d = None
        if build_3d:
            try:
                scene_3d = self._assemble_3d(active, keys)
            except ModuleNotFoundError as error:
                if error.name in {"trimesh", "shapely", "mapbox_earcut"}:
                    raise ImportError("Install tactics[scene] to build 3D scenes") from error
                if error.name == "tactics2d":
                    raise ImportError(
                        "Static placements require Tactics2D on the import path"
                    ) from error
                raise
        frame = SceneFrame(
            timestamp_ms=timestamp_ms,
            participant_states=tuple(active),
            asset_keys=MappingProxyType(keys),
            environment=environment,
            map_=self._map,
            scene_3d=scene_3d,
        )
        if self._assets is not None:
            self._bindings.update(keys)
        self.frame = frame
        return frame

    def _build_static(self) -> None:
        import trimesh
        from shapely import STRtree, union_all

        from .geometry import map_surfaces

        static = trimesh.Scene()
        for group in ("map", "static", "participants"):
            static.graph.update(frame_to=group)
        roads = []
        counts = Counter()
        if self._map is not None:
            for kind, source, semantic, polygon, mesh in map_surfaces(self._map):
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
                if self._placements and semantic == "road":
                    roads.append(polygon)

        footprints = []
        if self._placements:
            from tactics2d.geometry.spatial import oriented_box

            road = union_all(roads)
            for placement in self._placements:
                root = _instance_id("static", placement.placement_id)
                if not placement.placement_id or root in static.graph.nodes:
                    raise ValueError(f"Empty or duplicate placement ID: {placement.placement_id!r}")
                pose = _pose(placement.position_m, placement.yaw_rad)
                template = self._assets.load(placement.asset)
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

    def _assemble_3d(self, active, keys) -> trimesh.Scene:
        import trimesh

        from .geometry import participant_mesh
        from .wheels import heading_rad, prepare_wheels, wheel_rotations

        if self._static_3d is None:
            self._build_static()

        # Scene.copy() duplicates all meshes and textures. Only copy the graph.
        result = trimesh.Scene(graph=self._static_3d.graph.copy())
        result.geometry.update(self._static_3d.geometry)
        result.metadata["tactics"] = {"episode_id": self._episode_id}
        for actor, state in active:
            pid = actor.id_
            root = _instance_id("participants", pid)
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
                    placement = self._placements[hits.min()]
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

            if key not in self._rigs:
                self._rigs[key] = prepare_wheels(self._assets.load(key))
            template = self._rigs[key]
            nominal = template.metadata["tactics"]["dimensions_m"]
            scale = tuple(
                1.0 if value is None else value / size
                for value, size in zip(dimensions, nominal, strict=True)
            )
            if not all(isfinite(s) and s > 0 for s in scale):
                raise ValueError(f"Invalid dimensions for {root}")
            rotations = wheel_rotations(actor, state, template, scale=scale)
            _place_template(result, root, pose, template, pid, scale, rotations)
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


def _place_template(scene, root, pose, template, pid=None, scale=(1.0, 1.0, 1.0), rotations=None):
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
        if rotations and child in rotations:
            # Scale hub positions with the body. Keep wheel cross-sections circular.
            local[:3, 3] *= scale
            local = local @ rotations[child] @ np.diag((scale[2], scale[1], scale[2], 1.0))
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
