"""Offline geometry checks for a vehicle's fixed parts and rolling assemblies."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

import numpy as np
import trimesh

from ...validation import validate_geometry
from .motion import WheelRig
from .template import has_rig, is_hub, prepare_wheels


@dataclass(frozen=True, slots=True)
class WheelAudit:
    """Metres in the vehicle frame, with steering about +Z in radians.

    Positive lower bounds certify separation from the fixed triangles. A
    nonpositive bound needs closer inspection. Box margins exclude the ground,
    which is reported separately for the supplied poses.
    """

    hub: str
    parts: tuple[str, ...]
    hub_drift_m: float
    min_contact_z_m: float
    max_contact_z_m: float
    max_abs_steer_rad: float
    limit_rad: float
    sampled_box_margin_m: float
    box_margin_m: float
    straight_lower_bound_m: float
    sweep_lower_bound_m: float
    limiting_fixed_part: str


@dataclass(frozen=True, slots=True)
class VehicleAudit:
    """Part membership and clearance against the scaled, ground-centred box."""

    fixed_parts: tuple[str, ...]
    fixed_box_margin_m: float
    limiting_fixed_part: str
    samples: int
    wheels: tuple[WheelAudit, ...]


def _parts(template, rig, scale):
    fixed, rolling = {}, {name: {} for name in rig.local}
    seen, supported = set(), set()
    parents = template.graph.transforms.parents
    for parent, node, edge in template.graph.to_edgelist():
        info = (edge.get("metadata") or {}).get("tactics", {})
        if parents.get(parent) in rolling:
            raise ValueError(f"Expected a direct wheel part at {node}")
        if is_hub(info) and (node not in rolling or "geometry" in edge):
            raise ValueError(f"Invalid wheel anchor at {node}")
        if "geometry" not in edge:
            if parent in rolling:
                raise ValueError(f"Expected a direct wheel part at {node}")
            continue
        key = info.get("part_id", node)
        if not isinstance(key, str) or not key or key in seen:
            raise ValueError(f"Missing or duplicate part ID at {node}")
        seen.add(key)
        if (info.get("semantic") == "wheel") != (parent in rolling):
            raise ValueError(f"Invalid wheel membership for {key}")
        mesh = template.geometry[edge["geometry"]]
        if parent in rolling:
            if info.get("material_role") != "rim":
                supported.add(parent)
            local, _ = template.graph.get(frame_to=node, frame_from=parent)
            rolling[parent][key] = trimesh.transform_points(
                mesh.vertices[mesh.referenced_vertices], local
            )
        else:
            points = trimesh.transform_points(mesh.vertices, template.graph[node][0]) * scale
            fixed[key] = points[mesh.faces]
    if not fixed:
        raise ValueError("Expected fixed vehicle geometry")
    for hub in rolling:
        # A combined wheel can have a single mesh. A bare rim cannot support it.
        if hub not in supported:
            raise ValueError(f"Missing tyre or complete wheel for {hub}")
    return fixed, rolling


def _reach(a, b, limit):
    """Maximum of a cos(t) + b sin(t) on [0, limit] for nonnegative b."""
    angle = np.minimum(np.arctan2(b, a), limit)
    return a * np.cos(angle) + b * np.sin(angle)


def _clearance(triangles, assemblies, limit):
    """Bound all roll phases and both steering directions without sampling angles."""
    low, high = triangles.min(axis=1), triangles.max(axis=1)
    # A triangle may cross the wheel even if all three vertices miss it.
    # Bound its radial distance using its XZ rectangle, and its distance
    # to the hub using the nearest point on the triangle itself.
    radial = np.linalg.norm(np.maximum(np.maximum(low, -high), 0)[:, [0, 2]], axis=1)
    nearest = trimesh.triangles.closest_point(triangles, np.zeros_like(low))
    distance = np.linalg.norm(nearest, axis=1)
    straight = np.full(len(low), np.inf)
    sweep = straight.copy()
    for points in assemblies:
        # Each component has its own cylinder and sphere. Make the end caps
        # asymmetric so an outboard rim never expands the tyre inwards.
        r = np.linalg.norm(points[:, [0, 2]], axis=1)
        y = points[:, 1]
        sphere_gap = distance - np.hypot(r, y).max()
        for angle, bound in ((0, straight), (limit, sweep)):
            radius = _reach(r, np.abs(y), angle).max()
            gap = np.maximum.reduce(
                (
                    radial - radius,
                    low[:, 1] - _reach(y, r, angle).max(),
                    -high[:, 1] - _reach(-y, r, angle).max(),
                    sphere_gap,
                )
            )
            np.minimum(bound, gap, out=bound)
    return straight, sweep


def _sample_bounds(vertices, matrices, size):
    """Measure ground support and lateral, length and roof margins in bounded batches."""
    low, high = size * [-0.5, -0.5, 0], size * [0.5, 0.5, 1]
    min_z, max_z, margin = np.inf, -np.inf, np.inf
    for start in range(0, len(matrices), 64):
        batch = matrices[start : start + 64, :3]
        xyz = batch[:, :, :3] @ vertices.T + batch[:, :, 3:]
        ground = xyz[:, 2].min(axis=1)
        min_z, max_z = min(min_z, ground.min()), max(max_z, ground.max())
        margin = min(
            margin,
            (high - xyz.max(axis=(0, 2))).min(),
            (xyz[:, :2].min(axis=(0, 2)) - low[:2]).min(),
        )
    return float(min_z), float(max_z), float(margin)


def _measure(hub, parts, matrices, center, limit, scale, size, triangles, fixed_ids):
    sizing = scale[[2, 1, 2]]
    rotations = matrices[:, :3, :3] / sizing
    steer = np.abs(np.arctan2(-rotations[:, 0, 1], rotations[:, 1, 1]))
    if (
        not np.isfinite(matrices).all()
        or not np.allclose(matrices[:, 3], (0, 0, 0, 1))
        or not np.allclose(rotations.transpose(0, 2, 1) @ rotations, np.eye(3), atol=1e-6)
        or np.any(np.linalg.det(rotations) <= 0)
        or not np.allclose(rotations[:, 2, 1], 0, atol=1e-6)
        or steer.max() > limit + 1e-6
    ):
        raise ValueError(f"Invalid scaled wheel transform or steering at {hub}")
    drift = np.linalg.norm(matrices[:, :3, 3] - center, axis=1).max()
    vertices = np.vstack(list(parts.values()))
    min_z, max_z, sampled_margin = _sample_bounds(vertices, matrices, size)

    scaled = [points * sizing for points in parts.values()]
    points = vertices * sizing
    r = np.linalg.norm(points[:, [0, 2]], axis=1)
    y = points[:, 1]
    box = min(
        size[0] / 2 - abs(center[0]) - _reach(r, np.abs(y), limit).max(),
        size[1] / 2 - center[1] - _reach(y, r, limit).max(),
        size[1] / 2 + center[1] - _reach(-y, r, limit).max(),
        size[2] - center[2] - r.max(),
    )
    straight, sweep = _clearance(triangles - center, scaled, limit)
    closest = int(sweep.argmin())
    return WheelAudit(
        hub=hub,
        parts=tuple(parts),
        hub_drift_m=float(drift),
        min_contact_z_m=min_z,
        max_contact_z_m=max_z,
        sampled_box_margin_m=sampled_margin,
        max_abs_steer_rad=float(steer.max()),
        limit_rad=float(limit),
        box_margin_m=float(box - drift),
        straight_lower_bound_m=float(straight.min() - drift),
        sweep_lower_bound_m=float(sweep[closest] - drift),
        limiting_fixed_part=str(fixed_ids[closest]),
    )


def audit_vehicle(
    template: trimesh.Scene,
    *,
    scale: tuple[float, float, float] = (1.0, 1.0, 1.0),
    hub_transforms: Iterable[Mapping[str, np.ndarray]] | None = None,
) -> VehicleAudit:
    """Inspect an imported vehicle without changing it or its admission status.

    Scale follows the vehicle axes (forward, left, up). Optional samples map
    each hub name to its scaled 4x4 transform relative to the vehicle root,
    including translation in metres. By default measure the rest pose.
    The swept bounds always cover full roll and the template steering limits.
    """
    scale = np.asarray(scale, dtype=float)
    dimensions = np.asarray(template.metadata.get("tactics", {}).get("dimensions_m"), dtype=float)
    for value in (scale, dimensions):
        if value.shape != (3,) or not np.isfinite(value).all() or np.any(value <= 0):
            raise ValueError("Expected positive vehicle dimensions and scale")
    size = scale * dimensions
    if not has_rig(template):
        raise ValueError("Expected an explicit steering limit for a vehicle with wheels")
    validate_geometry(template)
    prepared = prepare_wheels(template)
    rig = WheelRig(prepared)
    if not rig.local or not np.isfinite(rig.limit) or rig.limit < 0:
        raise ValueError("Expected a vehicle with wheel anchors and a steering limit")
    fixed, rolling = _parts(prepared, rig, scale)
    samples = [rig._advance(scale, (), None)[0]] if hub_transforms is None else list(hub_transforms)
    if not samples or any(
        not isinstance(sample, Mapping) or sample.keys() != rig.local.keys() for sample in samples
    ):
        raise ValueError("Expected a transform for every wheel in each sample")
    triangles = np.concatenate(list(fixed.values()))
    ids = np.repeat(list(fixed), [len(t) for t in fixed.values()])
    low, high = size * [-0.5, -0.5, 0], size * [0.5, 0.5, 1]
    margins = {
        name: min((t.min(axis=(0, 1)) - low).min(), (high - t.max(axis=(0, 1))).min())
        for name, t in fixed.items()
    }
    limiting = min(margins, key=margins.get)
    wheels = []
    for i, hub in enumerate(rig.local):
        matrices = np.asarray([sample[hub] for sample in samples], dtype=float)
        if matrices.shape != (len(samples), 4, 4):
            raise ValueError(f"Invalid wheel transform shape at {hub}")
        wheels.append(
            _measure(
                hub,
                rolling[hub],
                matrices,
                rig.centers[i] * scale,
                0 if rig.fixed[i] else rig.limit,
                scale,
                size,
                triangles,
                ids,
            )
        )
    return VehicleAudit(
        tuple(fixed), float(margins[limiting]), limiting, len(samples), tuple(wheels)
    )
