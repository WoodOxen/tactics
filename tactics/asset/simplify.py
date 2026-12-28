"""Prepare lower-detail mesh data offline, in the original GLB's local frames."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Sequence
from copy import deepcopy
from ctypes import c_float, c_size_t
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import trimesh

from .loader import load_glb
from .validation import has_vertex_colors, validate_geometry, validate_lod_arrays


def simplify(mesh: trimesh.Trimesh, ratio: float) -> trimesh.Trimesh:
    """Reduce a single material primitive to a target fraction of its triangles.

    The result references a subset of the original positions, normals and UVs.
    Tiny, coloured, multi-material or irreducible primitives reuse the input object.
    """
    if not 0 < ratio <= 1:
        raise ValueError("Expected a triangle ratio in (0, 1]")
    if (
        ratio == 1
        or len(mesh.faces) < 32
        or has_vertex_colors(mesh)
        or getattr(mesh.visual, "face_materials", None) is not None
        or mesh.vertex_attributes
        or mesh.face_attributes
    ):
        return mesh
    try:
        import meshoptimizer
    except ImportError as exc:
        raise ImportError("Install tactics[simplify] to prepare lower-detail meshes") from exc

    validate_geometry(trimesh.Scene(mesh))
    vertices = np.ascontiguousarray(mesh.vertices, dtype=np.float32)
    normals = mesh.vertex_normals
    uv = getattr(mesh.visual, "uv", None)
    attributes = normals if uv is None else np.column_stack((normals, uv))
    attributes = np.ascontiguousarray(attributes, dtype=np.float32)
    if not np.isfinite(vertices).all() or not np.isfinite(attributes).all():
        raise ValueError("Mesh attributes must be finite in single precision")

    # Anchor the local extrema, including the bottom of a ground-mounted mesh.
    locks = np.zeros(len(vertices), dtype=np.uint8)
    locks[vertices.argmin(axis=0)] = 1
    locks[vertices.argmax(axis=0)] = 1
    indices = np.ascontiguousarray(mesh.faces.ravel(), dtype=np.uint32)
    result = np.empty_like(indices)
    # Limit normalized error to 1% at the default medium ratio and 2.5% at far.
    goal = max(12, int(ratio * len(mesh.faces)))
    request = goal
    for _ in range(2):
        # meshoptimizer 0.2.30a0 does not declare ctypes argtypes for this function.
        # Pass size_t and float explicitly, especially for arguments on the stack.
        size = meshoptimizer.simplify_with_attributes(
            result,
            indices,
            vertices,
            attributes,
            np.full(attributes.shape[1], 0.25, dtype=np.float32),
            index_count=c_size_t(len(indices)),
            vertex_count=c_size_t(len(vertices)),
            vertex_positions_stride=c_size_t(vertices.strides[0]),
            vertex_attributes_stride=c_size_t(attributes.strides[0]),
            attribute_count=c_size_t(attributes.shape[1]),
            vertex_lock=locks,
            target_index_count=c_size_t(3 * request),
            target_error=c_float(min(0.025, 0.0025 / ratio)),
        )
        if not 0 < size < len(indices):
            return mesh
        faces = result[:size].reshape(-1, 3)
        faces = faces[trimesh.triangles.nondegenerate(vertices[faces], height=0.0)]
        if len(faces) >= goal * 0.85:
            break
        # UV seams can leave coincident vertices with distinct indices.
        # Retry from the original mesh, budgeting for zero-area triangles.
        request = goal + (size // 3 - len(faces))
        if request >= len(mesh.faces):
            return mesh
    else:
        return mesh
    kept, remap = np.unique(faces.ravel(), return_inverse=True)
    visual = None
    if mesh.visual.kind == "texture":
        visual = trimesh.visual.TextureVisuals(
            uv=None if uv is None else uv[kept], material=mesh.visual.material
        )
    return trimesh.Trimesh(
        vertices=mesh.vertices[kept],
        faces=remap.reshape(-1, 3),
        vertex_normals=normals[kept],
        visual=visual,
        metadata=deepcopy(mesh.metadata),
        process=False,
    )


def write_lods(
    path: str | Path,
    *,
    template: trimesh.Scene | None = None,
    ratios: Sequence[float] = (0.25, 0.1),
    reducer: Callable[[trimesh.Trimesh, float], trimesh.Trimesh] = simplify,
) -> Path:
    """Write a GLB's sibling .lod.json and changed geometry for each level.

    For a catalog pack, pass its original registry template to preserve part order.
    The reducer receives one read-only base mesh and the target triangle fraction.
    All coordinates remain relative to the original graph, even for shared meshes.
    Reload the asset registry after preparing the files.
    """
    path = Path(path)
    if len(ratios) == 0:
        raise ValueError("Expected at least one triangle ratio")
    previous = 1.0
    for ratio in ratios:
        if not 0 < ratio < previous:
            raise ValueError("Expected decreasing triangle ratios between zero and one")
        previous = ratio
    if template is None:
        template = load_glb(path)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    info = template.metadata.get("tactics", {})
    if info.get("source_sha256") != digest or info.get("lod", 0) != 0:
        raise ValueError(f"Template does not match the original source GLB: {path}")

    sidecar = path.with_suffix(".lod.json")
    levels = {}
    with TemporaryDirectory(dir=path.parent) as temp:
        staging = Path(temp)
        arrays = {}
        for level, ratio in enumerate(ratios, 1):
            for i, mesh in enumerate(template.geometry.values()):
                reduced = reducer(mesh, ratio)
                # Keep the last accepted reduction if a coarser one fell back.
                if reduced is mesh or len(reduced.faces) >= len(mesh.faces):
                    continue
                if f"f{i}" in arrays and len(reduced.faces) > len(arrays[f"f{i}"]):
                    continue
                has_uv = getattr(mesh.visual, "uv", None) is not None
                validate_geometry(trimesh.Scene(reduced), require_uv=has_uv)
                part = dict(
                    v=np.asarray(reduced.vertices, dtype="f4"),
                    f=np.asarray(reduced.faces, dtype="i4"),
                    n=np.asarray(reduced.vertex_normals, dtype="f4"),
                )
                if has_uv:
                    part["u"] = np.asarray(reduced.visual.uv, dtype="f4")
                validate_lod_arrays(mesh, part)
                arrays.update({f"{k}{i}": value for k, value in part.items()})
            if arrays:
                data = staging / f"{path.stem}.lod{level}.npz"
                np.savez_compressed(data, **arrays)
                levels[str(level)] = dict(
                    path=data.name, sha256=hashlib.sha256(data.read_bytes()).hexdigest()
                )
        for data in staging.iterdir():
            data.replace(path.parent / data.name)
        record = {"source_sha256": digest, "lods": levels}
        (staging / sidecar.name).write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
        (staging / sidecar.name).replace(sidecar)
    return sidecar
