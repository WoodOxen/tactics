"""Partition coplanar map features once for all sensors in a 3D scene."""

from collections import Counter, defaultdict

import numpy as np
import shapely
import trimesh

from .geometry import _surface_mesh, map_polygons
from .labels import _instance_id, _semantic_name

# Visibility conventions only within one elevation, from ground fill to kerb.
# Unspecified classes and ties between different top classes remain conflicts.
_LAYERS = (
    {"vegetation", "freespace", "traffic_island"},
    {"road"},
    {"walkway"},
    {"bicycle_lane", "bus_lane", "parking"},
    {"crosswalk"},
    {"road_border"},
    {"marking"},
    {"curbstone"},
)


def _visible_class(classes):
    # Preserve exact labels (including custom reflectance overrides) when
    # contributors already agree. Resolve aliases before comparing layers.
    if len(classes) > 1:
        classes = {_semantic_name(label) for label in classes}
    if len(classes) == 1:
        return next(iter(classes))
    if classes.difference(*_LAYERS):
        return None
    for layer in reversed(_LAYERS):
        visible = classes & layer
        if visible:
            return next(iter(visible)) if len(visible) == 1 else None


def _interior_points(cells):
    points = shapely.point_on_surface(cells)
    # GEOS can return a vertex when the scan line of a thin or concave cell
    # coincides with its boundary. Use the largest interior triangle instead.
    for i in np.flatnonzero(~shapely.contains(cells, points)):
        xy, faces = trimesh.creation.triangulate_polygon(cells[i], engine="earcut")
        if len(faces):
            triangles = shapely.polygons(xy[faces])
            points[i] = triangles[shapely.area(triangles).argmax()].centroid
        if not cells[i].contains(points[i]):
            raise ValueError(f"No interior point for map cell at {cells[i].bounds}")
    return points


def _partition(level):
    """Yield disjoint polygons and the complete set of features covering each interior."""
    keys, polygons = zip(*level)
    shapes = np.asarray(polygons)
    tree = shapely.STRtree(shapes)
    i, j = tree.query(shapes, predicate="intersects")
    distinct = i < j
    i, j = i[distinct], j[distinct]
    # A two-dimensional interior intersection includes containment and duplicates,
    # unlike overlaps(). Adjacent features sharing only an edge stay untouched.
    overlap = shapely.relate_pattern(shapes[i], shapes[j], "2********")
    active = np.union1d(i[overlap], j[overlap])
    for i in np.setdiff1d(np.arange(len(level)), active):
        yield (keys[i],), shapes[i]
    if not len(active):
        return

    # Node all overlapping rings together so triple overlaps, holes and shared
    # edges are represented by a single subdivision, independent of input order.
    rings = shapely.union_all(shapely.boundary(shapes[active]))
    cells = shapely.get_parts(shapely.polygonize(shapely.get_parts(rings)))
    # A long sliver a few coordinate ULPs wide can pass the triangle area
    # test yet have no representable interior point. For thin strips 2A/P
    # approximates the width. Bound it locally without snapping the map.
    ulp = np.spacing(np.abs(shapely.bounds(cells)).max(axis=1))
    threshold = np.maximum(trimesh.constants.tol.zero, 16 * ulp * shapely.length(cells))
    cells = cells[2 * shapely.area(cells) > threshold]
    cell_ids, sources = shapely.STRtree(shapes[active]).query(
        _interior_points(cells), predicate="within"
    )
    owners = defaultdict(set)
    for cell, source in zip(cell_ids, sources, strict=True):
        owners[cell].add(keys[active[source]])
    # Cells with no covering feature are holes or gaps between features.
    for cell in sorted(owners, key=lambda i: cells[i].bounds):
        yield tuple(sorted(owners[cell])), cells[cell]


def _add_map(world, map_):
    """Install visible map meshes and return the full source roads for placement clearance."""
    roads, sources, levels = [], {}, defaultdict(list)
    for kind, key, semantic, polygon, z_m in map_polygons(map_):
        name = _instance_id(kind, key)
        sources[name] = kind, key, semantic
        levels[z_m].append((name, polygon))
        if semantic == "road":
            roads.append(polygon)

    counts = Counter()
    conflicts = {}
    for z_m, level in sorted(levels.items()):
        level.sort(key=lambda item: item[0])
        for keys, polygon in _partition(level):
            members = tuple(sources[key] for key in keys)
            index = counts[keys]
            counts[keys] += 1
            if len(keys) == 1:
                instance, part = f"map/{keys[0]}", str(index)
            else:
                # + and @ are escaped in source IDs. Disconnected overlaps of
                # the same sources receive distinct instances in spatial order.
                instance, part = f"map/surface/{'+'.join(keys)}@{index}", "0"
            semantic = _visible_class({s[2] for s in members})
            if semantic is None:
                conflicts[instance] = members
                semantic = "unknown"
            node = f"{instance}/{part}"
            info = dict(
                instance_id=instance,
                part_id=part,
                semantic=semantic,
                source_2d_id=members[0][1] if len(keys) == 1 else None,
                source_2d_ids=tuple((kind, key) for kind, key, _ in members),
                source_semantics=tuple(s[2] for s in members),
            )
            world.add_geometry(
                _surface_mesh(polygon, z_m, semantic, instance),
                node_name=node,
                geom_name=node,
                parent_node_name="map",
                metadata={"tactics": info},
            )
    world.metadata["tactics"]["map_conflicts"] = conflicts
    return roads
