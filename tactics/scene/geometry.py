"""Build map surfaces and local participant geometry in metres."""

from __future__ import annotations

from collections.abc import Iterator
from numbers import Real
from typing import TYPE_CHECKING, Any

import numpy as np
import trimesh
from shapely import Polygon, make_valid
from shapely.ops import substring
from trimesh.visual import TextureVisuals
from trimesh.visual.material import PBRMaterial

if TYPE_CHECKING:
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
    if isinstance(geometry, Polygon):
        if not geometry.is_empty:
            yield geometry
    elif geometry.geom_type in {"GeometryCollection", "MultiPolygon"}:
        for part in geometry.geoms:
            yield from _polygons(part)


def _features(map_):
    for kind, elements in (("lane", map_.lanes), ("area", map_.areas)):
        for key, element in elements.items():
            if element.geometry is None:
                continue
            semantic = element.subtype or ("road" if kind == "lane" else "unknown")
            if semantic in {"highway", "bus_lane", "exit", "intersection", "drivable_area"}:
                semantic = "road"
            z_m = 0.012 if semantic == "crosswalk" else 0.0
            yield kind, key, semantic, Polygon(element.geometry), z_m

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
        semantic = line.type_ if line.type_ in {"curbstone", "road_border"} else "marking"
        # Match the Tactics2D replay convention of 2 m strokes and 2 m gaps.
        strokes = (path,)
        if line.subtype == "dashed":
            strokes = (substring(path, d, d + 2.0) for d in np.arange(0, path.length, 4.0))
        for stroke in strokes:
            ribbon = stroke.buffer(width_m / 2, cap_style="flat", join_style="mitre")
            yield "roadline", key, semantic, ribbon, z_m


def map_surfaces(map_: Map) -> Iterator[tuple[str, Any, str, Polygon, trimesh.Trimesh]]:
    """Yield kind, native ID, semantic, XY polygon and world mesh for each surface.

    UVs repeat every metre in world XY. Split invalid boundaries for display only,
    retaining all polygonal parts and holes without editing the Tactics2D map.
    """
    for kind, key, semantic, shape, z_m in _features(map_):
        parts = list(_polygons(shape if shape.is_valid else make_valid(shape)))
        if not parts:
            raise ValueError(f"No usable surface for {kind} {key!r}")
        for polygon in parts:
            xy, faces = trimesh.creation.triangulate_polygon(polygon, engine="earcut")
            vertices = np.column_stack((xy, np.full(len(xy), z_m)))
            mesh = trimesh.Trimesh(vertices, faces, process=False, visual=_visual(semantic, xy))
            # Nearly collinear buffer joins can leave triangles with zero normals.
            mesh.update_faces(mesh.face_normals[:, 2] != 0)
            mesh.remove_unreferenced_vertices()
            if mesh.is_empty:
                raise ValueError(f"No usable triangles for {kind} {key!r}")
            yield kind, key, semantic, polygon, mesh


def participant_mesh(participant: ParticipantBase) -> trimesh.Trimesh:
    """Extrude a local footprint from z=0 with +x forward and +z up.

    Missing height uses 1.5 m, or 3 m for trucks and buses. Missing car
    dimensions use 4.5 by 1.9 m. These visual defaults never update the source.
    """
    shape = getattr(participant, "geometry", None)
    height_m = getattr(participant, "height", None)
    if height_m is None:
        height_m = 3.0 if getattr(participant, "type_", None) in {"truck", "bus"} else 1.5
    if not np.isfinite(height_m) or height_m <= 0:
        raise ValueError(f"Invalid height for participant {participant.id_!r}")

    if isinstance(shape, Real):
        if not np.isfinite(shape) or shape <= 0:
            raise ValueError(f"Invalid radius for participant {participant.id_!r}")
        mesh = trimesh.creation.cylinder(radius=shape, height=height_m)
        mesh.apply_translation([0, 0, height_m / 2])
    elif shape is None:
        length_m = getattr(participant, "length", None)
        width_m = getattr(participant, "width", None)
        size = (4.5 if length_m is None else length_m, 1.9 if width_m is None else width_m)
        if not np.isfinite(size).all() or min(size) <= 0:
            raise ValueError(f"Invalid dimensions for participant {participant.id_!r}")
        mesh = trimesh.creation.box(extents=(*size, height_m))
        mesh.apply_translation([0, 0, height_m / 2])
    else:
        footprint = Polygon(shape)
        if footprint.is_empty or not footprint.is_valid:
            raise ValueError(f"Invalid footprint for participant {participant.id_!r}")
        mesh = trimesh.creation.extrude_polygon(footprint, height_m, engine="earcut")
    mesh.visual = _visual("participant", mesh.vertices[:, :2])
    return mesh
