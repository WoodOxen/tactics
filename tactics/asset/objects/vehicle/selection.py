"""Select admitted models and supply visual defaults without changing traffic."""

from __future__ import annotations

import hashlib
import math
from collections.abc import Mapping
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from tactics2d.participant.element import ParticipantBase


def is_vehicle(manifest: dict) -> bool:
    """Recognise both current and older vehicle packs with explicitly declared parts."""
    return (
        manifest.get("usage") == "dynamic-vehicle"
        or manifest["target_asset_id"].startswith("vehicle/")
        or bool(manifest.get("wheel_anchors"))
    )


def permits_vehicle(
    key: str, manifest: dict, report: dict, binding: tuple[str, object] | None = None
) -> bool:
    """Check a specific binding, or eligibility for automatic selection without one."""
    scope = report.get("scope", {})
    if (
        not key.startswith("vehicle/dynamic/")
        or not manifest.get("wheel_anchors")
        or manifest.get("usage", "dynamic-vehicle") != "dynamic-vehicle"
        or not isinstance(scope, dict)
    ):
        return False

    ids = scope.get("compatible_instance_ids", scope.get("default_instances"))
    episodes = scope.get("episodes")
    episode = scope.get("episode")
    if ids is not None and not isinstance(ids, list):
        raise ValueError(f"Invalid admission ID list: {key}")
    if episodes is not None and (
        not isinstance(episodes, dict) or not all(isinstance(v, list) for v in episodes.values())
    ):
        raise ValueError(f"Invalid episode admission list: {key}")
    if binding is None:
        return ids is None and episodes is None and episode is None
    # Only the admission records store IDs as strings. Scene bindings keep native IDs.
    requested, pid = binding
    return (
        (ids is None or str(pid) in ids)
        and (episode is None or requested == episode)
        and (episodes is None or str(pid) in episodes.get(requested, ()))
    )


def select(
    candidates: Mapping[str, dict], episode_id: str, participant: ParticipantBase, seed: int
) -> str | None:
    """Rank eligible vehicles by measured dimensions and a deterministic tie break."""
    pid = participant.id_
    kind = getattr(participant, "type_", None)
    dimensions = (getattr(participant, "length", None), getattr(participant, "width", None))
    scores = []
    for key, manifest in candidates.items():
        if kind not in (manifest["target_asset_id"].split("/")[-1], key.split("/")[-1]):
            continue
        error = sum(
            (actual / nominal - 1) ** 2
            for actual, nominal in zip(dimensions, manifest["bbox"])
            if actual is not None and math.isfinite(actual) and actual > 0
        )
        tie = hashlib.sha256(f"{seed}:{episode_id}:{pid!r}:{key}".encode()).digest()
        scores.append((error, tie, key))
    return min(scores)[2] if scores else None


_TALL = {"truck", "bus", "trailer", "truck_bus"}
_CARS = {"vehicle", "car", "sedan", "van", "suv", "sports_coupe", "pickup", "minivan"}


def _is_car(kind: str) -> bool:
    return kind in _CARS or kind.endswith("_car")


def _is_vehicle_type(kind: str) -> bool:
    """Classify a road vehicle without widening catalogue matching rules."""
    return kind in _TALL or _is_car(kind) or kind in {"motorcycle", "moped"}


def default_dimensions(kind: str | None) -> tuple[float, float, float] | None:
    """Supply visual dimensions in metres only for four-wheeled vehicles."""
    kind = (kind or "").lower()
    if kind in _TALL:
        return 4.5, 1.9, 3.0
    if _is_car(kind):
        return 4.5, 1.9, 1.5
    return None
