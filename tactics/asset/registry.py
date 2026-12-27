"""Select admitted visual templates and load their local, metre-scale geometry."""

from __future__ import annotations

import hashlib
import json
import math
import struct
from collections.abc import Mapping
from copy import deepcopy
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING, Any

import numpy as np
import trimesh
from PIL import Image
from trimesh.visual.material import PBRMaterial

if TYPE_CHECKING:
    from tactics2d.participant.element import ParticipantBase


def _verified(directory: Path, record: dict) -> bytes:
    path = (directory / record["path"]).resolve()
    if not path.is_relative_to(directory):
        raise ValueError(f"Asset file outside {directory}: {path}")
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != record["sha256"]:
        raise ValueError(f"Asset checksum mismatch: {path}")
    return data


def _load_geometry(data: bytes, parts: list[dict]) -> trimesh.Scene:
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
    scene = trimesh.load_scene(stream, file_type="glb", process=False, merge_primitives=False)
    if (
        not parts
        or len(scene.geometry) != len(parts)
        or set(scene.graph.geometry_nodes) != set(scene.geometry)
    ):
        raise ValueError("Expected every mesh to be placed in the active GLB scene")
    for name, mesh in scene.geometry.items():
        if (
            not isinstance(mesh, trimesh.Trimesh)
            or mesh.is_empty
            or not np.isfinite(mesh.vertices).all()
        ):
            raise ValueError(f"Invalid triangle geometry for {name}")
        uv = getattr(mesh.visual, "uv", None)
        if uv is None or uv.shape != (len(mesh.vertices), 2) or not np.isfinite(uv).all():
            raise ValueError(f"Missing or invalid UVs for {name}")
    return scene


def _group_wheels(scene: trimesh.Scene, anchors: list[dict]) -> None:
    """Place wheel pivots in vehicle coordinates without moving the resting meshes."""
    pivots = set()
    for anchor in anchors:
        name = anchor["name"]
        center = np.asarray(anchor["center_m"], dtype=float)
        sizes = (anchor["radius_m"], anchor["width_m"])
        if (
            not name
            or name in scene.graph.nodes
            or center.shape != (3,)
            or not np.isfinite(center).all()
            or not all(math.isfinite(x) and x > 0 for x in sizes)
            or not isinstance(anchor["steer"], bool)
        ):
            raise ValueError(f"Invalid wheel anchor: {name}")
        pivots.add(name)
        info = {k: anchor[k] for k in ("radius_m", "width_m", "steer")}
        scene.graph.update(frame_to=name, translation=center, metadata={"tactics": info})

    used = set()
    for _, node, edge in scene.graph.to_edgelist():
        metadata = edge.get("metadata", {})
        part = metadata.get("tactics", {})
        if part.get("semantic") != "wheel":
            continue
        # The frozen packs identify wheel parts by the anchor prefix, including split rims.
        matches = [name for name in pivots if part["name"].startswith(name + "_")]
        if len(matches) != 1:
            raise ValueError(f"Ambiguous or missing wheel anchor for {part['name']}")
        wheel = matches[0]
        local, geometry = scene.graph.get(frame_to=node, frame_from=wheel)
        scene.graph.update(
            frame_from=wheel, frame_to=node, matrix=local, geometry=geometry, metadata=metadata
        )
        used.add(wheel)
    if used != pivots:
        raise ValueError(f"Wheel anchors without parts: {sorted(pivots - used)}")


class AssetRegistry:
    """Index a frozen catalog and share one read-only Trimesh scene per asset.

    Bindings map (episode ID, native participant ID) to dynamic catalog keys.
    The catalog's assets map points to directories with manifest.json. Indexing
    reads the manifests and admission reports. GLBs and PNGs load on first use.
    Construct a new registry when switching catalogs or updating a manifest.
    """

    def __init__(
        self,
        catalog_path: str | Path,
        *,
        bindings: Mapping[tuple[str, Any], str] | None = None,
    ) -> None:
        path = Path(catalog_path).resolve()
        catalog = json.loads(path.read_bytes())
        if not isinstance(catalog.get("assets"), dict):
            raise ValueError(f"Expected a 3D catalog with an 'assets' mapping: {path}")
        self._bindings = dict(bindings or {})
        self._scenes: dict[str, trimesh.Scene] = {}
        self._images: dict[str, Image.Image] = {}
        self._entries: dict[str, tuple[Path, dict, dict, str]] = {}
        self._dynamic: dict[str, list[str] | None] = {}
        for key, relative in catalog["assets"].items():
            directory = (path.parent / relative).resolve()
            if not directory.is_relative_to(path.parent):
                raise ValueError(f"Asset outside catalog: {key}")
            data = (directory / "manifest.json").read_bytes()
            manifest = json.loads(data)
            report = json.loads(_verified(directory, manifest["admission"]))
            if manifest["runtime_admitted"] is not True or report["runtime_admitted"] is not True:
                raise ValueError(f"Asset not admitted: {key}")
            approved = report.get("geometry", {}).get("geometry_sha256")
            if approved is not None and approved != manifest["geometry"]["sha256"]:
                raise ValueError(f"Geometry differs from admission report: {key}")
            bounds = manifest["bbox"]
            if len(bounds) != 3 or not all(math.isfinite(x) and x > 0 for x in bounds):
                raise ValueError(f"Invalid asset dimensions in metres: {key}")
            # The manifest covers geometry, maps, anchors and the admission report.
            self._entries[key] = (directory, manifest, report, hashlib.sha256(data).hexdigest())
            scope = report.get("scope", {})
            if (
                key.startswith("vehicle/dynamic/")
                and manifest.get("wheel_anchors")
                and manifest.get("usage", "dynamic-vehicle") == "dynamic-vehicle"
                and isinstance(scope, dict)
            ):
                allowed = scope.get("compatible_instance_ids", scope.get("default_instances"))
                if allowed is not None and not isinstance(allowed, list):
                    raise ValueError(f"Invalid admission ID list: {key}")
                self._dynamic[key] = allowed

        for (episode, pid), key in self._bindings.items():
            # Only the legacy admission lists store IDs as strings. Bindings keep native IDs.
            allowed = self._dynamic.get(key, [])
            if allowed is not None and str(pid) not in allowed:
                raise ValueError(f"Asset {key} not admitted for {episode}/{pid!r}")

    def resolve(self, episode_id: str, participant: ParticipantBase, seed: int) -> str | None:
        """Prefer an episode binding, then match class and known length/width in metres.

        Restricted assets always require an explicit binding. The seed breaks ties.
        """
        pid = participant.id_
        requested = self._bindings.get((episode_id, pid))
        if requested is not None:
            return requested
        kind = getattr(participant, "type_", None)
        dimensions = (getattr(participant, "length", None), getattr(participant, "width", None))
        candidates = []
        for key, allowed in self._dynamic.items():
            if allowed is not None:
                continue
            _, manifest, _, _ = self._entries[key]
            if kind not in (manifest["target_asset_id"].split("/")[-1], key.split("/")[-1]):
                continue
            error = sum(
                (actual / nominal - 1) ** 2
                for actual, nominal in zip(dimensions, manifest["bbox"])
                if actual is not None and math.isfinite(actual) and actual > 0
            )
            tie = hashlib.sha256(f"{seed}:{episode_id}:{pid!r}:{key}".encode()).digest()
            candidates.append((error, tie, key))
        return min(candidates)[2] if candidates else None

    def load(self, key: str) -> trimesh.Scene:
        """Return a shared template in local metres. Keep instance poses outside this graph.

        Read template metadata from scene.metadata["tactics"]. Each part's incoming
        edge holds its ID, semantic and material role under metadata["tactics"].
        Wheel frames translate to the hub in metres. Steering limits are radians.
        """
        if key in self._scenes:
            return self._scenes[key]
        directory, manifest, report, revision = self._entries[key]
        scene = _load_geometry(_verified(directory, manifest["geometry"]), manifest["parts"])
        self._bind_materials(directory, manifest, scene)
        info = {
            "key": key,
            "asset_id": manifest.get("id", manifest["target_asset_id"]),
            "revision": revision,
            "target_asset_id": manifest["target_asset_id"],
            "dimensions_m": manifest["bbox"],
            "source": manifest.get("source", manifest.get("generator")),
            "admission": manifest["admission"],
            "scope": report.get("scope"),
        }
        if anchors := manifest.get("wheel_anchors"):
            _group_wheels(scene, anchors)
            steering = math.radians(report["geometry"]["max_steer_deg"])
            if not math.isfinite(steering) or steering < 0:
                raise ValueError(f"Invalid steering limit: {key}")
            info["maximum_steering_rad"] = steering
        scene.metadata["tactics"] = deepcopy(info)
        self._scenes[key] = scene
        return scene

    def _bind_materials(self, directory: Path, manifest: dict, scene: trimesh.Scene) -> None:
        # Verify each file once per template, even when two paths have identical content.
        verified = set()

        def texture(record: dict) -> Image.Image:
            digest = record["sha256"]
            identity = (record["path"], digest)
            if identity not in verified:
                data = _verified(directory, record)
                if digest not in self._images:
                    with Image.open(BytesIO(data)) as image:
                        self._images[digest] = image.copy()
                verified.add(identity)
            return self._images[digest]

        materials = {}
        for i, part in enumerate(manifest["parts"]):
            mesh = scene.geometry[f"part_{i}"]
            role = part["material_role"]
            spec = manifest["materials"][role]
            info = mesh.metadata["tactics"]
            info.update({k: spec[k] for k in ("instance_tint", "smooth_uv_seams") if k in spec})
            # One catalog role may cover distinct glass, lamp and opaque source materials.
            identity = (role, info["material_index"])
            if identity in materials:
                mesh.visual.material = materials[identity]
                continue
            maps = spec["maps"]
            embedded = mesh.visual.material
            alpha = 255 if embedded.baseColorFactor is None else int(embedded.baseColorFactor[3])
            orm = texture(maps["orm"])
            mesh.visual.material = PBRMaterial(
                name=role,
                baseColorFactor=[255, 255, 255, alpha],
                baseColorTexture=texture(maps["base_color"]),
                normalTexture=texture(maps["normal"]),
                metallicRoughnessTexture=orm,
                occlusionTexture=orm,
                metallicFactor=spec["metallic"],
                roughnessFactor=spec["roughness"],
                doubleSided=embedded.doubleSided,
                alphaMode=embedded.alphaMode,
                alphaCutoff=embedded.alphaCutoff,
                emissiveFactor=embedded.emissiveFactor,
                emissiveTexture=embedded.emissiveTexture,
            )
            materials[identity] = mesh.visual.material
