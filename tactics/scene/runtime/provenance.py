"""Freeze traffic values at acquisition. Fingerprint the read-only geometry at export."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict
from math import isfinite
from numbers import Integral, Real
from typing import NamedTuple

import numpy as np


class _Source(NamedTuple):
    episode_id: str | None
    seed: int | None
    map_name: str | None
    states: tuple
    bindings: tuple


def _digest(value):
    """SHA-256 of compact JSON with sorted object keys and preserved sequence order."""
    data = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def _number(value):
    return float(value) if isinstance(value, Real) and isfinite(value) else None


def _pair(state, name, x, y):
    pair = getattr(state, name, None)
    if isinstance(pair, (tuple, list, np.ndarray)) and len(pair) == 2:
        return _number(pair[0]), _number(pair[1])
    return _number(getattr(state, x, None)), _number(getattr(state, y, None))


def _snapshot(scene, frame):
    """Copy only current values, never a participant, trajectory or mutable state."""
    states, bindings = [], []
    for actor, state in frame.participant_states:
        pid = actor.id_
        if isinstance(pid, Integral) and not isinstance(pid, bool):
            pid = int(pid)
        elif isinstance(pid, str):
            pid = str(pid)
        bindings.append((pid, frame.asset_keys.get(pid)))
        kind = getattr(actor, "type_", None)
        states.append(
            (
                pid,
                kind if isinstance(kind, str) else None,
                _number(getattr(actor, "length", None)),
                _number(getattr(actor, "width", None)),
                _number(getattr(actor, "height", None)),
                _pair(state, "location", "x", "y"),
                _number(getattr(state, "heading", None)),
                _pair(state, "velocity", "vx", "vy"),
                _pair(state, "acceleration", "ax", "ay"),
                _number(getattr(state, "yaw_rate", None)),
                _number(getattr(state, "slip_angle", None)),
            )
        )
    episode = getattr(scene, "episode_id", None)
    if scene is None and frame.scene_3d is not None:
        episode = frame.scene_3d.metadata.get("tactics", {}).get("episode_id")
    seed = getattr(scene, "_seed", None)
    name = getattr(frame.map_, "name", None)
    return _Source(
        episode if isinstance(episode, str) else None,
        int(seed) if isinstance(seed, Integral) else None,
        name if isinstance(name, str) else None,
        tuple(states),
        tuple(bindings),
    )


def _geometry(world):
    """Use verified pack/GLB revisions, including the selected sidecar geometry keys."""
    assets, surfaces, meshes = [], [], []
    if world is None:
        return assets, None, None
    for (parent, node), edge in world.graph.transforms.edge_data.items():
        info = (edge.get("metadata") or {}).get("tactics", {})
        if parent == "map":
            surfaces.append((node, info.get("semantic")))
        elif parent in ("static", "participants") and "revision" in info:
            asset = dict(
                instance_id=node,
                asset_key=info["asset_key"],
                revision=info["revision"],
                lod=info.get("lod", 0),
            )
            assets.append(asset)
            if parent == "static":
                meshes.append((node, edge["matrix"].tolist()))
    for name, mesh in world.geometry.items():
        if name.startswith("asset/"):
            # Bound meshes already identify the content without a source path.
            meshes.append(name)
            continue
        # Map surfaces and fallback bodies have no source manifest.
        digest = hashlib.sha256()
        digest.update(np.ascontiguousarray(mesh.vertices, dtype="<f8"))
        digest.update(np.ascontiguousarray(mesh.faces, dtype="<i8"))
        target = surfaces if name.startswith("map/") else meshes
        target.append((name, len(mesh.vertices), len(mesh.faces), digest.hexdigest()))
    return assets, surfaces, meshes


def _provenance(frame, snapshot):
    """Describe the measured traffic and active assets without serializing native objects."""
    source = snapshot if snapshot is not None else _snapshot(None, frame)
    if any(type(pid) not in (int, str) for pid, _ in source.bindings):
        raise ValueError("Participant ID must be an integer or a string")
    assets, surfaces, meshes = _geometry(frame.scene_3d)
    participants = [dict(id=pid, asset_key=key) for pid, key in source.bindings]
    environment = {
        key: value.item() if isinstance(value, np.generic) else value
        for key, value in asdict(frame.environment).items()
    }
    asset_state = (participants, assets, meshes)
    if frame.appearance:
        asset_state += ({key: dict(parts) for key, parts in frame.appearance.items()},)
    return dict(
        episode_id=source.episode_id,
        seed=source.seed,
        participants=participants,
        assets=assets,
        world_sha256=_digest(
            (source.episode_id, source.map_name, int(frame.timestamp_ms), source.states, surfaces)
        ),
        environment_sha256=_digest(environment),
        assets_sha256=_digest(asset_state),
    )
