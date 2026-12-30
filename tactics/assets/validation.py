"""Integrity, admission and geometry checks shared by asset importers."""

from __future__ import annotations

import hashlib
import json
import math
import re
from pathlib import Path

import numpy as np
import trimesh


def read_verified(directory: Path, record: dict) -> bytes:
    """Read a file inside a resolved asset directory and check its manifest digest."""
    path = (directory / record["path"]).resolve()
    if not path.is_relative_to(directory):
        raise ValueError(f"Asset file outside {directory}: {path}")
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != record["sha256"]:
        raise ValueError(f"Asset checksum mismatch: {path}")
    return data


def read_admission(directory: Path, key: str, manifest: dict) -> dict:
    """Validate a catalog entry without loading its GLB or any textures."""
    report = json.loads(read_verified(directory, manifest["admission"]))
    if manifest["runtime_admitted"] is not True or report["runtime_admitted"] is not True:
        raise ValueError(f"Asset not admitted: {key}")
    approved = report.get("geometry", {}).get("geometry_sha256")
    if approved is not None and approved != manifest["geometry"]["sha256"]:
        raise ValueError(f"Geometry differs from admission report: {key}")
    bounds = manifest["bbox"]
    if len(bounds) != 3 or not all(math.isfinite(x) and x > 0 for x in bounds):
        raise ValueError(f"Invalid asset dimensions in metres: {key}")
    return report


def validate_lod_records(directory: Path, records: dict) -> dict[int, tuple[Path, dict]]:
    """Check level identities and paths while keeping mesh files lazy."""
    if not isinstance(records, dict):
        raise ValueError(f"Expected a lods mapping in {directory}")
    levels = {}
    for level, record in records.items():
        if (
            not re.fullmatch(r"[1-9][0-9]*", level)
            or not isinstance(record, dict)
            or not isinstance(record.get("sha256"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", record["sha256"])
            or not isinstance(record.get("path"), str)
            or not record["path"]
        ):
            raise ValueError(f"Invalid LOD record {level!r} in {directory}")
        path = Path(record["path"])
        if path.is_absolute() or not (directory / path).resolve().is_relative_to(directory):
            raise ValueError(f"LOD file outside {directory}: {path}")
        levels[int(level)] = directory, record
    return levels


def has_vertex_colors(mesh: trimesh.Trimesh) -> bool:
    """Include GLB COLOR_0 imported alongside texture coordinates."""
    return mesh.visual.kind in ("vertex", "face") or "color" in getattr(
        mesh.visual, "vertex_attributes", {}
    )


def validate_lod_arrays(mesh: trimesh.Trimesh, part: dict[str, np.ndarray]) -> None:
    """Check raw values before Trimesh casts indices or triangulates quads."""
    vertices, faces = part["v"], part["f"]
    if has_vertex_colors(mesh):
        raise ValueError("Keep primitives with vertex or face colors at original detail")
    if (
        faces.dtype.kind not in "iu"
        or faces.ndim != 2
        or faces.shape[1] != 3
        or not 0 < len(faces) <= len(mesh.faces)
        or vertices.ndim != 2
        or faces.min() < 0
        or faces.max() >= len(vertices)
    ):
        raise ValueError("Invalid reduced triangle indices")
    for name in part.keys() - {"f"}:
        values = part[name]
        if (
            values.dtype.kind != "f"
            or values.shape != (len(vertices), 2 if name == "u" else 3)
            or not np.isfinite(values).all()
        ):
            raise ValueError(f"Invalid reduced vertex attribute {name!r}")

    # Culling and placement use base bounds. Allow float32 round-off at their edges.
    bounds = mesh.bounds
    tolerance = np.maximum(1.0, np.abs(bounds)) * np.finfo(np.float32).eps
    if np.any(vertices < bounds[0] - tolerance[0]) or np.any(vertices > bounds[1] + tolerance[1]):
        raise ValueError("Reduced vertices outside original mesh bounds")


def validate_geometry(scene: trimesh.Scene, *, require_uv: bool = False) -> None:
    """Check triangle meshes and node transforms before publishing a template."""
    if not scene.graph.nodes_geometry:
        raise ValueError("Expected a non-empty triangle scene")
    for node in scene.graph.nodes_geometry:
        pose, _ = scene.graph[node]
        if not np.isfinite(pose).all():
            raise ValueError(f"Non-finite transform at node {node!r}")
    for name, mesh in scene.geometry.items():
        if (
            not isinstance(mesh, trimesh.Trimesh)
            or mesh.is_empty
            or not len(mesh.faces)
            or mesh.faces.shape[1:] != (3,)
            or mesh.faces.min() < 0
            or mesh.faces.max() >= len(mesh.vertices)
            or not np.isfinite(mesh.vertices).all()
        ):
            raise ValueError(f"Invalid triangle geometry for {name}")
        if not mesh.nondegenerate_faces(height=0.0).all():
            raise ValueError(f"Degenerate triangle in {name}")
        uv = getattr(mesh.visual, "uv", None)
        material = getattr(mesh.visual, "material", None)
        if uv is None and not require_uv and getattr(material, "baseColorTexture", None) is None:
            continue
        if uv is None or uv.shape != (len(mesh.vertices), 2) or not np.isfinite(uv).all():
            raise ValueError(f"Missing or invalid UVs for {name}")
