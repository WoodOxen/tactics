"""Bind shared PBR materials and resolve per-instance color overrides."""

from collections.abc import Mapping, Set
from io import BytesIO
from numbers import Integral, Real
from pathlib import Path
from types import MappingProxyType

import numpy as np
import trimesh
from PIL import Image
from trimesh.visual.material import PBRMaterial

from tactics.checksums import json_sha256

from .validation import read_verified


def _palette(colors):
    if not isinstance(colors, (tuple, list)):
        raise ValueError("tint_palette requires an array of 8-bit sRGB colors")
    for rgb in colors:
        if (
            not isinstance(rgb, (tuple, list))
            or len(rgb) != 3
            or any(
                not isinstance(c, Integral) or isinstance(c, bool) or not 0 <= c <= 255 for c in rgb
            )
        ):
            raise ValueError("tint_palette requires three integers in [0, 255] per color")
    return tuple(tuple(map(int, rgb)) for rgb in colors)


def _tintable(mesh):
    return mesh.metadata.get("tactics", {}).get("instance_tint") is True


def _palette_colors(template, palette, root, episode, seed):
    """Derive a stable base color from the typed root, independently of motion and LOD."""
    parts = [
        f"{root}/{node}"
        for node, data in template.graph.transforms.node_data.items()
        if "geometry" in data and _tintable(template.geometry[data["geometry"]])
    ]
    if not parts:
        return None
    digest = json_sha256((int(seed), episode, root))
    rgb = palette[int(digest, 16) % len(palette)]
    tint = tuple(trimesh.visual.color.srgb_to_linear(np.asarray(rgb, dtype=np.uint8)).tolist())
    return MappingProxyType(dict.fromkeys(parts, (tint, (0.0, 0.0, 0.0))))


def _linear_rgb(value, name, maximum):
    if isinstance(value, (str, bytes, Mapping, Set)):
        raise ValueError(f"{name} requires ordered linear RGB values")
    try:
        r, g, b = value
    except (TypeError, ValueError) as error:
        raise ValueError(f"{name} requires three linear RGB values") from error
    for channel in (r, g, b):
        if (
            isinstance(channel, bool)
            or not isinstance(channel, Real)
            or not 0 <= channel <= maximum
        ):
            raise ValueError(f"Invalid {name} channel")
    return float(r), float(g), float(b)


def _instance_colors(parts, instance_id, tint, emission):
    """Resolve role names once and never edit the template, mesh or material."""
    if tint is not None:
        tint = _linear_rgb(tint, "tint", 1.0)
    if emission is None:
        emission = {}
    if not isinstance(emission, Mapping) or any(
        not isinstance(role, str) or not role.strip() for role in emission
    ):
        raise ValueError("Expected emission by material role")
    emitted = {
        role: _linear_rgb(value, "emission", np.finfo("f4").max) for role, value in emission.items()
    }

    colors, roles = {}, set()
    found = tinted = False
    for node, mesh, role in parts:
        found = True
        roles.add(role)
        gain = tint if _tintable(mesh) else None
        if gain is not None or role in emitted:
            tinted |= gain is not None
            colors[node] = (gain or (1.0, 1.0, 1.0), emitted.get(role, (0.0, 0.0, 0.0)))
    if not found:
        raise ValueError(f"No geometry for instance {instance_id!r}")
    if tint is not None and not tinted:
        raise ValueError(f"Instance {instance_id!r} has no material with instance_tint")
    if missing := emitted.keys() - roles:
        raise ValueError(f"Unknown material roles for {instance_id!r}: {sorted(missing)}")
    return MappingProxyType(colors)


def bind_materials(
    scene: trimesh.Scene, directory: Path, manifest: dict, images: dict[str, Image.Image]
) -> None:
    """Share decoded images across templates and material instances within this scene."""
    verified = set()

    def _load_texture(record: dict) -> Image.Image:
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
            orm = _load_texture(maps["orm"])
            materials[identity] = PBRMaterial(
                name=role,
                baseColorFactor=[255, 255, 255, alpha],
                baseColorTexture=_load_texture(maps["base_color"]),
                normalTexture=_load_texture(maps["normal"]),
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
