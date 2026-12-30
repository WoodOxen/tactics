"""Build map surfaces and local participant geometry in metres."""

from __future__ import annotations

from collections.abc import Iterator
from numbers import Real
from typing import TYPE_CHECKING, Any

import numpy as np
import trimesh
from trimesh.visual import TextureVisuals
from trimesh.visual.material import PBRMaterial

from tactics.assets.objects.binding import fallback_dimensions

if TYPE_CHECKING:
    from shapely import LineString, Polygon
    from tactics2d.map.element import Map
    from tactics2d.participant.element import ParticipantBase


_COLORS = {
    "road": (46, 48, 51),
    "marking": (224, 219, 184),
    "crosswalk": (209, 209, 199),
    "walkway": (107, 102, 97),
    "vegetation": (94, 128, 79),
    "participant": (46, 87, 158),
}


def _visual(semantic, uv):
    color = _COLORS.get(semantic, (122, 122, 122))
    material = PBRMaterial(
        name=semantic, baseColorFactor=(*color, 255), metallicFactor=0, roughnessFactor=0.9
    )
    return TextureVisuals(uv=uv, material=material)


def _polygons(geometry):
    # make_valid may return disconnected polygons together with collapsed edges.
    if geometry.geom_type == "Polygon":
        if not geometry.is_empty:
            yield geometry
    elif geometry.geom_type in {"GeometryCollection", "MultiPolygon"}:
        for part in geometry.geoms:
            yield from _polygons(part)


def _features(map_):
    from shapely import Polygon

    for kind, elements in (("lane", map_.lanes), ("area", map_.areas)):
        for key, element in elements.items():
            if element.geometry is None:
                continue
            semantic = element.subtype or ("road" if kind == "lane" else "unknown")
            if semantic in {
                "highway",
                "bus_lane",
                "exit",
                "intersection",
                "drivable_area",
                "lane_connector",
            }:
                semantic = "road"
            z_m = 0.012 if semantic == "crosswalk" else 0.0
            yield kind, key, semantic, Polygon(element.geometry), z_m

    for key, kind, stroke, width_m, z_m in roadline_strokes(map_):
        semantic = kind if kind in {"curbstone", "road_border"} else "marking"
        ribbon = stroke.buffer(width_m / 2, cap_style="flat", join_style="mitre")
        yield "roadline", key, semantic, ribbon, z_m


def roadline_strokes(map_: Map) -> Iterator[tuple[Any, str, LineString, float, float]]:
    """Yield visible roadline ID, type, centreline, width and elevation in map metres.

    Dashes follow the source polyline for 2 m with 2 m gaps. Skip virtual
    boundaries and traffic signs, which have no painted line in the scene.
    """
    try:
        from shapely.ops import substring
    except ModuleNotFoundError as error:
        raise ImportError("Install tactics[scene] to read roadline strokes") from error

    for key, line in map_.roadlines.items():
        if line.type_ in {"virtual", "traffic_sign"}:
            continue
        path = line.geometry
        width_m = 0.24 if line.type_ == "line_thick" else 0.12
        if line.width is not None:
            width_m = float(line.width)
        z_m = 0.012 if line.height is None else float(line.height)
        if not np.isfinite([width_m, z_m]).all() or width_m <= 0 or path.length <= 0:
            raise ValueError(f"Invalid roadline dimensions or path for {key!r}")
        if line.subtype == "dashed":
            for d in np.arange(0, path.length, 4.0):
                yield key, line.type_, substring(path, d, d + 2.0), width_m, z_m
        else:
            yield key, line.type_, path, width_m, z_m


def map_polygons(map_: Map) -> Iterator[tuple[str, Any, str, Polygon, float]]:
    """Yield source polygons before visible-surface partitioning or triangulation.

    Each item contains kind, native ID, semantic, XY polygon and elevation in
    map metres. Repairs preserve holes and yield disconnected parts separately
    without changing the source map.
    """
    try:
        from shapely import make_valid
    except ModuleNotFoundError as error:
        raise ImportError("Install tactics[scene] to read map polygons") from error

    for kind, key, semantic, shape, z_m in _features(map_):
        parts = list(_polygons(shape if shape.is_valid else make_valid(shape)))
        if not parts:
            raise ValueError(f"No usable surface for {kind} {key!r}")
        for polygon in parts:
            yield kind, key, semantic, polygon, z_m


def _surface_mesh(polygon, z_m, semantic, source):
    xy, faces = trimesh.creation.triangulate_polygon(polygon, engine="earcut")
    vertices = np.column_stack((xy, np.full(len(xy), z_m)))
    mesh = trimesh.Trimesh(vertices, faces, process=False, visual=_visual(semantic, xy))
    # Nearly collinear buffer joins can leave triangles with zero normals.
    mesh.update_faces(mesh.face_normals[:, 2] != 0)
    mesh.remove_unreferenced_vertices()
    if mesh.is_empty:
        raise ValueError(f"No usable triangles for {source}")
    return mesh


def map_surfaces(map_: Map) -> Iterator[tuple[str, Any, str, Polygon, trimesh.Trimesh]]:
    """Yield each source feature before visible-surface partitioning.

    Return kind, native ID, semantic, XY polygon and world mesh. UVs repeat
    every metre in world XY. The source Tactics2D map remains unchanged.
    """
    for kind, key, semantic, polygon, z_m in map_polygons(map_):
        mesh = _surface_mesh(polygon, z_m, semantic, f"{kind} {key!r}")
        yield kind, key, semantic, polygon, mesh


def participant_mesh(participant: ParticipantBase) -> trimesh.Trimesh:
    """Extrude a local footprint from z=0 with +x forward and +z up."""
    shape = getattr(participant, "geometry", None)
    length_m, width_m, height_m = fallback_dimensions(participant)
    if not np.isfinite(height_m) or height_m <= 0:
        raise ValueError(f"Invalid height for participant {participant.id_!r}")

    if isinstance(shape, Real):
        if not np.isfinite(shape) or shape <= 0:
            raise ValueError(f"Invalid radius for participant {participant.id_!r}")
        mesh = trimesh.creation.cylinder(radius=shape, height=height_m)
        mesh.apply_translation([0, 0, height_m / 2])
    elif shape is None:
        size = (length_m, width_m)
        if not np.isfinite(size).all() or min(size) <= 0:
            raise ValueError(f"Invalid dimensions for participant {participant.id_!r}")
        mesh = trimesh.creation.box(extents=(*size, height_m))
        mesh.apply_translation([0, 0, height_m / 2])
    else:
        from shapely import Polygon

        footprint = Polygon(shape)
        if footprint.is_empty or not footprint.is_valid:
            raise ValueError(f"Invalid footprint for participant {participant.id_!r}")
        mesh = trimesh.creation.extrude_polygon(footprint, height_m, engine="earcut")
    mesh.visual = _visual("participant", mesh.vertices[:, :2])
    return mesh
