"""Load static GLBs and catalog packs as shared Trimesh templates."""

from __future__ import annotations

import hashlib
import json
import math
import struct
from copy import deepcopy
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from zipfile import BadZipFile

import numpy as np
import trimesh
from PIL import Image

from .material import bind_materials
from .validation import (
    read_admission,
    read_verified,
    validate_geometry,
    validate_lod_arrays,
    validate_lod_records,
)


@dataclass(frozen=True, slots=True)
class CatalogEntry:
    """A manifest snapshot. Geometry and texture files are still unopened."""

    directory: Path
    manifest: dict
    report: dict
    revision: str


def read_catalog(path: str | Path) -> dict[str, CatalogEntry]:
    """Index the catalog and its verified admission reports."""
    path = Path(path).resolve()
    catalog = json.loads(path.read_bytes())
    if not isinstance(catalog.get("assets"), dict):
        raise ValueError(f"Expected a 3D catalog with an 'assets' mapping: {path}")
    entries = {}
    for key, relative in catalog["assets"].items():
        directory = (path.parent / relative).resolve()
        if not directory.is_relative_to(path.parent):
            raise ValueError(f"Asset outside catalog: {key}")
        manifest_path = (directory / "manifest.json").resolve()
        if not manifest_path.is_relative_to(directory):
            raise ValueError(f"Manifest outside asset directory: {key}")
        data = manifest_path.read_bytes()
        manifest = json.loads(data)
        report = read_admission(directory, key, manifest)
        entries[key] = CatalogEntry(directory, manifest, report, hashlib.sha256(data).hexdigest())
    return entries


def read_lods(
    path: Path, source_sha256: str, entry: CatalogEntry | None = None
) -> dict[int, tuple[Path, dict]]:
    """Index optional, source-bound mesh replacements without opening their arrays."""
    if entry is not None and "lods" in entry.manifest:
        return validate_lod_records(entry.directory, entry.manifest["lods"])
    sidecar = path.with_suffix(".lod.json").resolve()
    root = entry.directory if entry is not None else path.parent.resolve()
    if not sidecar.is_relative_to(root):
        raise ValueError(f"LOD sidecar outside {root}: {sidecar}")
    if not sidecar.exists():
        return {}
    doc = json.loads(sidecar.read_bytes())
    if not isinstance(doc, dict) or doc.get("source_sha256") != source_sha256:
        raise ValueError(f"LOD source checksum mismatch: {sidecar}")
    return validate_lod_records(sidecar.parent, doc.get("lods"))


def load_lod(base: trimesh.Scene, level: int, directory: Path, record: dict) -> trimesh.Scene:
    """Replace only reduced primitives in their original local coordinate frames."""
    data = read_verified(directory, record)
    scene = trimesh.Scene(graph=base.graph.copy(), metadata=deepcopy(base.metadata))
    scene.metadata["tactics"].update(lod=level, lod_sha256=record["sha256"])
    scene.geometry.update(base.geometry)
    try:
        arrays = np.load(BytesIO(data), allow_pickle=False)
        if not isinstance(arrays, np.lib.npyio.NpzFile):
            raise ValueError("Expected a NumPy archive")
        with arrays:
            unused = set(arrays.files)
            if not unused or len(unused) != len(arrays.files):
                raise ValueError("Empty or duplicate array names")
            for i, (name, mesh) in enumerate(base.geometry.items()):
                if f"v{i}" not in unused:
                    continue
                keys = "vfn" if getattr(mesh.visual, "uv", None) is None else "vfnu"
                part = {k: arrays[f"{k}{i}"] for k in keys}
                unused.difference_update(f"{k}{i}" for k in keys)
                validate_lod_arrays(mesh, part)
                visual = None
                if mesh.visual.kind == "texture":
                    visual = trimesh.visual.TextureVisuals(
                        uv=part.get("u"), material=mesh.visual.material
                    )
                scene.geometry[name] = trimesh.Trimesh(
                    vertices=part["v"],
                    faces=part["f"],
                    vertex_normals=part["n"],
                    visual=visual,
                    metadata=deepcopy(mesh.metadata),
                    process=False,
                )
            if unused:
                raise ValueError(f"Unexpected arrays: {sorted(unused)}")
        validate_geometry(scene)
    except (ValueError, KeyError, EOFError, BadZipFile) as exc:
        raise ValueError(f"Invalid LOD {level} in {directory / record['path']}: {exc}") from exc
    return scene


def _decode(stream: BytesIO, *, require_uv: bool = False) -> trimesh.Scene:
    scene = trimesh.load_scene(stream, file_type="glb", process=False, merge_primitives=False)
    validate_geometry(scene, require_uv=require_uv)
    return scene


def load_glb(
    path: str | Path, *, up_axis: str = "Y", metres_per_unit: float = 1.0
) -> trimesh.Scene:
    """Load a self-contained GLB as a static, ground-centred template in metres.

    The default glTF +Y up maps to +Z up with +X unchanged. Use up_axis="Z"
    for files already in the simulation axes. The bounding box is centred on
    X and Y with its lowest point at Z=0. Mesh data and local poses are preserved.
    """
    if up_axis not in ("Y", "Z"):
        raise ValueError("Expected up_axis='Y' or 'Z'")
    if not math.isfinite(metres_per_unit) or metres_per_unit <= 0:
        raise ValueError("Expected a positive finite metres_per_unit")
    path = Path(path)
    data = path.read_bytes()
    try:
        scene = _decode(BytesIO(data))
    except (ValueError, IndexError, struct.error) as exc:
        raise ValueError(f"Invalid GLB {path}: {exc}") from exc

    # Insert one parent for the coordinate conversion. A single mesh may be
    # placed by several nodes, each with its own stable identity and extras.
    base = scene.graph.base_frame
    edges = scene.graph.to_edgelist()
    for _, node, edge in edges:
        if "geometry" in edge:
            part = edge.setdefault("metadata", {}).setdefault("tactics", {})
            part.setdefault("name", node)
            part.setdefault("semantic", "static")
            part["part_id"] = node
    root = trimesh.util.unique_name("asset", scene.graph.nodes)
    graph = trimesh.scene.transforms.SceneGraph(base_frame=root)
    graph.from_edgelist(edges)
    transform = trimesh.transformations.scale_matrix(metres_per_unit)
    if up_axis == "Y":
        transform = trimesh.transformations.rotation_matrix(math.pi / 2, [1, 0, 0]) @ transform
    graph.update(frame_to=base, matrix=transform)
    scene.graph = graph
    bounds = scene.bounds
    if not np.isfinite(bounds).all() or not np.isfinite(scene.extents).all():
        raise ValueError(f"Invalid dimensions in metres: {path}")
    offset = -bounds.mean(axis=0)
    offset[2] = -bounds[0, 2]
    graph.update(
        frame_to=base, matrix=trimesh.transformations.translation_matrix(offset) @ transform
    )

    revision = hashlib.sha256(data)
    source_sha256 = revision.hexdigest()
    revision.update(f"{up_axis}:{float(metres_per_unit)}".encode())
    scene.metadata["tactics"] = dict(
        key=path.stem,
        asset_id=path.stem,
        source=str(path),
        source_sha256=source_sha256,
        revision=revision.hexdigest(),
        dimensions_m=(bounds[1] - bounds[0]).tolist(),
    )
    return scene


def load_pack(key: str, entry: CatalogEntry, images: dict[str, Image.Image]) -> trimesh.Scene:
    """Load a verified, already metre-scale Z-up pack without reorienting it."""
    manifest, report = entry.manifest, entry.report
    data = read_verified(entry.directory, manifest["geometry"])
    stream = _pack_stream(data, manifest["parts"])
    scene = _decode(stream, require_uv=True)
    if len(scene.geometry) != len(manifest["parts"]) or set(scene.graph.geometry_nodes) != set(
        scene.geometry
    ):
        raise ValueError("Expected every mesh to be placed in the active GLB scene")
    bind_materials(scene, entry.directory, manifest, images)
    info = {
        "key": key,
        "asset_id": manifest.get("id", manifest["target_asset_id"]),
        "revision": entry.revision,
        "source_sha256": manifest["geometry"]["sha256"],
        "target_asset_id": manifest["target_asset_id"],
        "dimensions_m": manifest["bbox"],
        "source": manifest.get("source", manifest.get("generator")),
        "admission": manifest["admission"],
        "scope": report.get("scope"),
    }
    scene.metadata["tactics"] = deepcopy(info)
    return scene


def _pack_stream(data: bytes, parts: list[dict]) -> BytesIO:
    """Adapt only the GLB JSON. Trimesh decodes buffers, UVs and the node hierarchy."""
    if len(data) < 20:
        raise ValueError("Incomplete GLB header")
    magic, version, size, length, kind = struct.unpack_from("<4sIII4s", data)
    if (magic, version, size, kind) != (b"glTF", 2, len(data), b"JSON"):
        raise ValueError("Expected a GLB 2.0 asset")
    doc = json.loads(data[20 : 20 + length])
    materials = doc.setdefault("materials", [])
    placeholder = len(materials)
    # Frozen manifests follow mesh order. Display names can repeat across material roles.
    for i, (mesh, part) in enumerate(zip(doc["meshes"], parts, strict=True)):
        if mesh.get("name") != part["name"] or len(mesh["primitives"]) != 1:
            raise ValueError(f"Expected one primitive for manifest part {i} ({part['name']})")
        mesh["name"] = f"part_{i}"
        primitive = mesh["primitives"][0]
        source = mesh.setdefault("extras", {}).setdefault("tactics", {})
        source["material_index"] = primitive.get("material")
        if "material" not in primitive:
            # Trimesh needs a material reference to import TEXCOORD_0.
            if len(materials) == placeholder:
                materials.append({})
            primitive["material"] = placeholder
        extensions = materials[primitive["material"]].get("extensions")
        if extensions:
            source["material_extensions"] = extensions

    for i, node in enumerate(doc["nodes"]):
        node["name"] = f"node_{i}"
        if "mesh" in node:
            part = parts[node["mesh"]]
            node.setdefault("extras", {}).setdefault("tactics", {}).update(
                {
                    "part_id": node["name"],
                    "name": part["name"],
                    "semantic": part["semantic"],
                    "material_role": part["material_role"],
                }
            )

    header = json.dumps(doc).encode()
    header += b" " * (-len(header) % 4)
    size += len(header) - length
    stream = BytesIO()
    stream.write(struct.pack("<4sIII4s", magic, version, size, len(header), kind))
    stream.write(header)
    stream.write(memoryview(data)[20 + length :])
    stream.seek(0)
    return stream
