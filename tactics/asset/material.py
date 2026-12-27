"""Bind catalog textures and PBR parameters to a newly loaded template."""

from io import BytesIO
from pathlib import Path

import trimesh
from PIL import Image
from trimesh.visual.material import PBRMaterial

from .validation import read_verified


def bind_materials(
    scene: trimesh.Scene, directory: Path, manifest: dict, images: dict[str, Image.Image]
) -> None:
    """Share decoded images across templates and material instances within this scene."""
    verified = set()

    def texture(record: dict) -> Image.Image:
        # Verify each file once per template, even when two paths claim the same content.
        digest = record["sha256"]
        identity = (record["path"], digest)
        if identity not in verified:
            data = read_verified(directory, record)
            if digest not in images:
                with Image.open(BytesIO(data)) as image:
                    images[digest] = image.copy()
            verified.add(identity)
        return images[digest]

    materials = {}
    for i, part in enumerate(manifest["parts"]):
        mesh = scene.geometry[f"part_{i}"]
        role = part["material_role"]
        spec = manifest["materials"][role]
        info = mesh.metadata["tactics"]
        info.update({k: spec[k] for k in ("instance_tint", "smooth_uv_seams") if k in spec})
        # One catalog role may cover distinct glass, lamp and opaque source materials.
        identity = (role, info["material_index"])
        if identity not in materials:
            maps = spec["maps"]
            embedded = mesh.visual.material
            alpha = 255 if embedded.baseColorFactor is None else int(embedded.baseColorFactor[3])
            orm = texture(maps["orm"])
            materials[identity] = PBRMaterial(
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
        mesh.visual.material = materials[identity]
