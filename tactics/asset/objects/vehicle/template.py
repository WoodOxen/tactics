"""Assemble the fixed wheel hierarchy of a vehicle template."""

import math
from copy import deepcopy

import numpy as np
import trimesh


def group_wheels(scene: trimesh.Scene, anchors: list[dict], *, max_steer_deg: float) -> float:
    """Mount wheel parts on local metre-scale pivots and return the steering limit in radians.

    The vehicle frame has +X forward, +Y left and +Z up. Reparenting preserves
    each part's resting pose. The scene is modified in place during import.
    """
    steering = math.radians(max_steer_deg)
    if not math.isfinite(steering) or steering < 0:
        raise ValueError(f"Invalid steering limit: {max_steer_deg}")

    pivots = {}
    for anchor in anchors:
        name = anchor["name"]
        center = np.asarray(anchor["center_m"], dtype=float)
        sizes = (anchor["radius_m"], anchor["width_m"])
        if (
            not isinstance(name, str)
            or not name
            or name in pivots
            or name in scene.graph.nodes
            or center.shape != (3,)
            or not np.isfinite(center).all()
            or not all(math.isfinite(x) and x > 0 for x in sizes)
            or not isinstance(anchor["steer"], bool)
        ):
            raise ValueError(f"Invalid wheel anchor: {name}")
        info = {k: anchor[k] for k in ("radius_m", "width_m", "steer")}
        pivots[name] = center, info

    # Resolve every prefix before editing the graph. A tyre and rim may share a hub.
    parts = []
    unused = set(pivots)
    for _, node, edge in scene.graph.to_edgelist():
        metadata = edge.get("metadata") or {}
        part = metadata.get("tactics", {})
        if part.get("semantic") != "wheel":
            continue
        matches = [name for name in pivots if part["name"].startswith(name + "_")]
        if len(matches) != 1:
            raise ValueError(f"Ambiguous or missing wheel anchor for {part['name']}")
        wheel = matches[0]
        parts.append((wheel, node, metadata))
        unused.discard(wheel)
    if unused:
        raise ValueError(f"Wheel anchors without parts: {sorted(unused)}")

    for name, (center, info) in pivots.items():
        scene.graph.update(frame_to=name, translation=center, metadata={"tactics": info})
    for wheel, node, metadata in parts:
        local, geometry = scene.graph.get(frame_to=node, frame_from=wheel)
        scene.graph.update(
            frame_from=wheel, frame_to=node, matrix=local, geometry=geometry, metadata=metadata
        )
    return steering


def prepare(template: trimesh.Scene, manifest: dict, report: dict) -> None:
    """Group declared parts before publishing a shared catalogue template."""
    if anchors := manifest.get("wheel_anchors"):
        template.metadata["tactics"]["maximum_steering_rad"] = group_wheels(
            template, anchors, max_steer_deg=report["geometry"]["max_steer_deg"]
        )


def has_rig(template: trimesh.Scene) -> bool:
    """Grouped templates carry an explicit steering limit, including zero."""
    return "maximum_steering_rad" in template.metadata["tactics"]


def is_hub(info: dict) -> bool:
    """Only wheel pivots have both dimensions and a steering flag."""
    return "radius_m" in info and "steer" in info


def prepare_wheels(template: trimesh.Scene) -> trimesh.Scene:
    """Keep disconnected body panels out of single-mesh rolling assemblies.

    The registry preserves the original GLB. Only split a wheel with a clear
    radial outlier and a detached minority of faces outside the tyre envelope.
    Keep the source part ID on the wheel and share both pieces' PBR material.
    """
    result = template
    edges = template.graph.to_edgelist()
    for base, hub, pivot in edges:
        wheel = (pivot.get("metadata") or {}).get("tactics", {})
        if base != template.graph.base_frame or not is_hub(wheel):
            continue
        parts = [e for e in edges if e[0] == hub]
        if len(parts) != 1 or "geometry" not in parts[0][2]:
            continue
        _, node, part = parts[0]
        name = part["geometry"]
        mesh = template.geometry[name]
        local = np.array(part["matrix"])
        points = trimesh.transform_points(mesh.vertices, local)
        radial = np.linalg.norm(points[:, [0, 2]], axis=1)
        radius = wheel["radius_m"]
        if radial.max() < 1.25 * radius:
            continue
        # Allow 10% for imprecise nominal radii. Never cut a continuous surface,
        # including across UV seams where the same point has multiple indices.
        fixed = radial[mesh.faces].max(axis=1) > 1.1 * radius
        if not 0 < fixed.mean() < 0.1:
            continue
        _, ids = np.unique(points.round(6), axis=0, return_inverse=True)
        labels = ids.reshape(-1)[mesh.faces]
        if np.intersect1d(labels[fixed], labels[~fixed]).size:
            continue

        if result is template:
            result = trimesh.Scene(graph=template.graph.copy(), metadata=template.metadata)
            result.geometry.update(template.geometry)
        rolling, panel = mesh.submesh([~fixed, fixed], copy_material=False)
        panel_id = f"{node}_body"
        result.geometry[panel_id] = panel
        original_pose = template.graph[node][0]
        data = deepcopy(part["metadata"])
        data["tactics"].update(part_id=panel_id, semantic="vehicle")
        result.graph.update(
            frame_from=base,
            frame_to=panel_id,
            geometry=panel_id,
            matrix=original_pose,
            metadata=data,
        )

        # Fit the rotation axis once. The furthest tread vertex determines
        # ground support for every roll phase, without vertical bobbing.
        tread = points[mesh.faces[~fixed].ravel()][:, [0, 2]]
        center = (tread.min(axis=0) + tread.max(axis=0)) / 2
        support = float(np.linalg.norm(tread - center, axis=1).max())
        anchor = np.array(pivot["matrix"])
        anchor[0, 3] += center[0]
        anchor[2, 3] = support
        local[[0, 2], 3] -= center
        data = deepcopy(pivot["metadata"])
        data["tactics"]["radius_m"] = support
        result.graph.update(frame_from=base, frame_to=hub, matrix=anchor, metadata=data)
        rolling_id = f"{node}_rolling"
        result.geometry[rolling_id] = rolling
        result.graph.update(
            frame_from=hub,
            frame_to=node,
            geometry=rolling_id,
            matrix=local,
            metadata=deepcopy(part["metadata"]),
        )
    if result is not template:
        for unused in result.geometry.keys() - result.graph.geometry_nodes.keys():
            del result.geometry[unused]
    return result
