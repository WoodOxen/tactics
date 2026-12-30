"""Assemble 3D frames using geometry cached for one scene."""

from __future__ import annotations

from dataclasses import dataclass, replace
from math import isfinite
from numbers import Real
from types import MappingProxyType
from typing import TYPE_CHECKING

import numpy as np

from . import graph, lod
from .labels import _instance_id, _semantic_name

if TYPE_CHECKING:
    import trimesh
    from shapely import STRtree

    from tactics.assets.objects.binding import BoundTemplate

    from .scene import Scene, SceneFrame


def participant_node(participant_id: int | str) -> str:
    """Return the participant root for mounting a sensor by native Tactics2D ID."""
    return _instance_id("participants", participant_id)


def placement_node(placement_id: str) -> str:
    """Return the scene graph root and sensor instance key for a static placement."""
    return _instance_id("static", placement_id)


def _add_tint(scene, tints, root, template):
    palette = getattr(scene.assets, "tint_palette", ())
    if palette:
        from tactics.assets.material import _palette_colors

        colors = _palette_colors(template, palette, root, scene.episode_id, scene._seed)
        if colors:
            tints[root] = colors


@dataclass(frozen=True, slots=True)
class GeometryChanges:
    """Changes since this Scene's last successful 3D sample, by instance node.

    Revisions are local to one Scene and count geometry versions, not time steps.
    The first version includes the entire static layer. Dynamic roots appear in
    added, updated or removed. A change to a participant's selected mesh is
    an update, even at rest. lod_changed identifies static replacements only.
    """

    revision: int
    static_revision: int
    added: tuple[str, ...]
    updated: tuple[str, ...]
    removed: tuple[str, ...]
    lod_changed: tuple[str, ...]


class SceneAssembler:
    """Keep the master layout, selected static layer and latest 3D snapshot only."""

    def __init__(self) -> None:
        self._master: trimesh.Scene | None = None
        self._static: trimesh.Scene | None = None
        self._levels: tuple[int, ...] = ()
        self._instances: dict[str, graph.Instance] = {}
        self._world: trimesh.Scene | None = None
        self._revision = self._static_revision = 0
        self._placement_index: STRtree | None = None
        self._fallback_meshes: dict[tuple, trimesh.Trimesh] = {}
        self._models: dict[str, BoundTemplate] = {}
        self._part_boxes: dict[tuple, np.ndarray] = {}
        self._progress = {}
        self._variants: list[tuple[str, str, tuple[int, ...]]] = []
        self._lod_roots: tuple[str, ...] = ()
        self._corners: np.ndarray | None = None
        self._tints = {}

    def _build_static(self, scene: Scene) -> None:
        import trimesh
        from shapely import STRtree, union_all

        from .surfaces import _add_map

        static = trimesh.Scene(metadata={"tactics": {"episode_id": scene.episode_id}})
        for group in ("map", "static", "participants"):
            static.graph.update(frame_to=group)
        roads = _add_map(static, scene.map_) if scene.map_ is not None else []

        footprints, variants, boxes = [], [], []
        tints = {}
        if scene.placements:
            from tactics2d.geometry.spatial import oriented_box

            road = union_all(roads)
            for placement in scene.placements:
                root = placement_node(placement.placement_id)
                pose = _pose(placement.position_m, placement.yaw_rad)
                template = scene.assets.load(placement.asset)
                length, width, _ = template.metadata["tactics"]["dimensions_m"]
                footprint = oriented_box(*placement.position_m, placement.yaw_rad, length, width)
                clearance = placement.minimum_road_clearance_m
                if roads and (footprint.intersects(road) or footprint.distance(road) < clearance):
                    raise ValueError(f"{root} is too close to a road")
                footprints.append(footprint)
                graph._place_template(static, root, pose, template)
                _add_tint(scene, tints, root, template)
                levels = template.metadata["tactics"].get("available_lods", (0,))
                if len(levels) > 1:
                    # The master bounds enclose every variant, in the same local axes.
                    corners = trimesh.bounds.corners(template.bounds)
                    boxes.append(trimesh.transform_points(corners, pose))
                    variants.append((root, placement.asset, levels))

            index = STRtree(footprints)
            # Keep each pair once, excluding self hits. Report the first placement
            # that intersects an earlier one, regardless of spatial query order.
            i, j = index.query(footprints, predicate="intersects")
            conflicts = i[i > j]
            if conflicts.size:
                root = placement_node(scene.placements[conflicts.min()].placement_id)
                raise ValueError(f"{root} overlaps another placement")
            self._placement_index = index
        self._variants = variants
        self._lod_roots = tuple(root for root, _, _ in variants)
        self._corners = np.asarray(boxes) if boxes else None
        self._levels = (0,) * len(variants)
        self._master = self._static = static
        self._tints = tints

    def _select_static(self, scene, levels):
        """Replace only changed placements, retaining the fixed broad-phase bounds."""
        if levels == self._levels:
            return self._static, ()

        changed = [
            (root, key, level)
            for (root, key, _), level, old in zip(self._variants, levels, self._levels, strict=True)
            if level != old
        ]
        roots = tuple(root for root, _, _ in changed)
        if not any(levels):
            return self._master, roots

        replacements = (
            (root, level, scene.assets.load(key), scene.assets.load(key, lod=level))
            for root, key, level in changed
        )
        return graph._select_meshes(self._static, replacements), roots

    def _moving_corners(self, root, instance):
        """Bound the scaled master and its independently posed parts, never the last LOD."""
        import trimesh

        key, scale, parts = instance.layout
        template = self._models[key].template
        bounds = template.bounds * scale
        if parts:
            # Pose overrides such as steering can extend past the scaled resting box.
            if (key, parts) not in self._part_boxes:
                self._part_boxes[key, parts] = np.array(
                    [trimesh.bounds.corners(template.subscene(node).bounds) for node in parts]
                )
            poses = np.array([instance.edges[root, f"{root}/{node}"]["matrix"] for node in parts])
            corners = self._part_boxes[key, parts] @ poses[:, :3, :3].transpose(0, 2, 1)
            corners += poses[:, None, :3, 3]
            bounds[0] = np.minimum(bounds[0], corners.min(axis=(0, 1)))
            bounds[1] = np.maximum(bounds[1], corners.max(axis=(0, 1)))
        return trimesh.transform_points(trimesh.bounds.corners(bounds), instance._root_matrix(root))

    def _select_levels(self, scene, frame, world, instances, resolve_views):
        """Resolve mounts at current poses, then select static and moving meshes together."""
        moving = []
        for root, instance in instances.items():
            key = instance.layout[0]
            if key is not None:
                levels = self._models[key].template.metadata["tactics"].get("available_lods", (0,))
                if len(levels) > 1:
                    moving.append((root, key, levels))

        if not (moving or self._variants):
            return (), False
        views = resolve_views(replace(frame, scene_3d=world)) if resolve_views is not None else ()
        variants = self._variants + moving
        if views:
            boxes = self._corners
            if moving:
                current = np.array(
                    [self._moving_corners(root, instances[root]) for root, _, _ in moving]
                )
                boxes = current if boxes is None else np.concatenate((boxes, current))
            levels = tuple(
                lod.available_level(available, level)
                for (_, _, available), level in zip(
                    variants, lod.select_levels(boxes, views), strict=True
                )
            )
        else:
            levels = (0,) * len(variants)

        count = len(self._variants)
        changed = False
        for (root, key, _), level in zip(moving, levels[count:], strict=True):
            instance = instances[root]
            if level != instance.level:
                master = self._models[key].template
                template = scene.assets.load(key, lod=level) if level else master
                instances[root] = instance._select(root, level, master, template)
                changed = True
        return levels[:count], changed

    def _instance(self, scene, root, participant, state, key, progress):
        """Track part motion separately, even at a repeated root pose."""
        import trimesh

        from tactics.assets.objects.binding import bind_dynamic

        from .geometry import participant_mesh
        from .pose import _heading_rad, _part_transforms

        shape = getattr(participant, "geometry", None)
        dimensions = tuple(getattr(participant, a, None) for a in ("length", "width", "height"))
        yaw = _heading_rad(state)
        if yaw is None:
            if not isinstance(shape, Real) and (shape is not None or dimensions[0] is not None):
                raise ValueError(f"Missing heading for {root}")
            yaw = 0.0
        pose = (*state.location, yaw)
        previous = self._instances.get(root)
        moved = previous is None or previous.pose != pose
        matrix = _pose(pose[:2], yaw) if moved else previous._root_matrix(root)
        if self._placement_index is not None:
            footprint = _traffic_footprint(participant, state, matrix)
            hits = self._placement_index.query(footprint, predicate="intersects")
            if hits.size:
                placement = scene.placements[hits.min()]
                raise ValueError(f"Placement {placement.placement_id} overlaps {root}")

        overrides = {}
        if key is None:
            kind = getattr(participant, "type_", None) or type(participant).__name__.lower()
            semantic = _semantic_name(kind)
            # Equal semantic classes can still have different inferred heights.
            mesh_key = (shape, dimensions, kind)
            layout = (None, mesh_key, semantic)
        else:
            if key not in self._models:
                self._models[key] = bind_dynamic(scene.assets.load(key))
            model = self._models[key]
            scale = model.scale_for(dimensions)
            if not all(isfinite(s) and s > 0 for s in scale):
                raise ValueError(f"Invalid dimensions for {root}")
            if model.transforms is not None:
                overrides, progress[root] = _part_transforms(
                    model, scale, participant, state, pose, self._progress.get(root)
                )
            layout = (key, scale, tuple(overrides))

        if previous is not None and previous.layout == layout:
            return previous._reposition(root, pose, matrix, overrides)

        source = trimesh.Scene(base_frame="participants")
        if key is None:
            if mesh_key not in self._fallback_meshes:
                self._fallback_meshes[mesh_key] = participant_mesh(participant)
            info = dict(
                instance_id=root,
                source_2d_id=participant.id_,
                asset_key=None,
                part_id="body",
                semantic=semantic,
                source_semantic=kind,
            )
            source.add_geometry(
                self._fallback_meshes[mesh_key],
                node_name=root,
                geom_name=root,
                transform=matrix,
                metadata={"tactics": info},
            )
        else:
            graph._place_template(
                source, root, matrix, model.template, participant.id_, scale, overrides
            )
        return graph.Instance(layout, pose, source, source.graph.transforms.edge_data)

    def build(self, scene: Scene, frame: SceneFrame, resolve_views=None) -> SceneFrame:
        """Publish a new geometry version only after all poses and levels succeed."""
        if self._master is None:
            self._build_static(scene)

        previous = self._instances
        instances = {}
        progress = {}
        tints = self._tints.copy()
        for participant, state in frame.participant_states:
            root = participant_node(participant.id_)
            key = frame.asset_keys[participant.id_]
            instances[root] = self._instance(scene, root, participant, state, key, progress)
            if key is not None and root not in previous:
                _add_tint(scene, tints, root, self._models[key].template)

        added = tuple(root for root in instances if root not in previous)
        removed = tuple(root for root in previous if root not in instances)
        # Preserve source order even when the same IDs arrive in a different order.
        world = self._world
        if world is None or tuple(instances.items()) != tuple(previous.items()):
            world = graph._compose(self._static, instances.values()) if instances else self._static
        levels, reselected = self._select_levels(scene, frame, world, instances, resolve_views)
        static, changed = self._select_static(scene, levels)
        if changed or reselected:
            world = graph._compose(static, instances.values()) if instances else static

        updated = tuple(
            root for root in instances if root in previous and instances[root] is not previous[root]
        )
        revision = self._revision + int(world is not self._world)
        static_revision = self._static_revision + int(self._world is None or bool(changed))
        changes = GeometryChanges(revision, static_revision, added, updated, removed, changed)
        world = graph._publish(
            world, self._world, changes, self._lod_roots, self._corners, instances
        )
        result = replace(frame, scene_3d=world, geometry_changes=changes)
        if tints:
            for root in removed:
                tints.pop(root, None)
            result = replace(
                result,
                _appearance=MappingProxyType(tints),
                palette_instances=frozenset(tints),
            )
        self._tints = tints
        self._world, self._instances = world, instances
        self._progress = progress
        self._static, self._levels = static, levels
        self._revision, self._static_revision = revision, static_revision
        return result


def _pose(xy, yaw):
    from trimesh.transformations import rotation_matrix

    if not all(v is not None and isfinite(v) for v in (*xy, yaw)):
        raise ValueError("Expected finite map coordinates and yaw")
    pose = rotation_matrix(yaw, (0, 0, 1))
    pose[:2, 3] = xy
    return pose


def _traffic_footprint(participant, state, pose):
    from shapely import LinearRing, Point, Polygon
    from shapely.affinity import affine_transform

    local = getattr(participant, "geometry", None)
    if local is None:
        return Point(state.location)
    # Tactics2D's get_pose uses the recorded yaw. If only velocity was
    # available, use the same inferred transform as the 3D instance.
    if not isinstance(local, Real) and (state.heading is None or not isfinite(state.heading)):
        matrix = (*pose[:2, :2].ravel(), *pose[:2, 3])
        return affine_transform(Polygon(local), matrix)
    shape = participant.get_pose(state.frame)
    if isinstance(shape, tuple):
        center, radius = shape
        return Point(center).buffer(radius)
    return Polygon(shape) if isinstance(shape, LinearRing) else shape
