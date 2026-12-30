"""Select admitted models and supply visual defaults without changing traffic."""

from __future__ import annotations

import hashlib
import math
from collections.abc import Mapping
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from tactics2d.participant.element import ParticipantBase


# Catalog categories are plural. Traffic, dimensions and sensor labels use native types.
_CARS = {
    "vehicles": "vehicle",
    "cars": "car",
    "sedans": "sedan",
    "vans": "van",
    "suvs": "suv",
    "sports_coupes": "sports_coupe",
    "pickups": "pickup",
    "minivans": "minivan",
}
_TALL = {
    "trucks": "truck",
    "buses": "bus",
    "trailers": "trailer",
    "truck_buses": "truck_bus",
    "construction_vehicles": "construction",
}
_TYPES = {**_CARS, **_TALL, "motorcycles": "motorcycle", "mopeds": "moped"}


def vehicle_type(target_asset_id: str) -> str | None:
    """Map a declared vehicle category to a Tactics2D participant type, or None.

    The input is a two-part target such as vehicles/buses, independent of the
    catalog key. Passenger subtypes such as medium_cars retain their qualifier.
    """
    if not isinstance(target_asset_id, str):
        return None
    category, _, name = target_asset_id.partition("/")
    if category != "vehicles" or "/" in name:
        return None
    if name.endswith("_cars") and name != "_cars":
        return name.removesuffix("_cars") + "_car"
    return _TYPES.get(name)


def is_vehicle(manifest: dict) -> bool:
    """Identify a vehicle by its declared class, independently of the catalog key."""
    return vehicle_type(manifest.get("target_asset_id", "")) is not None


def permits_vehicle(
    key: str, manifest: dict, report: dict, binding: tuple[str, object] | None = None
) -> bool:
    """Check a specific binding, or eligibility for automatic selection without one."""
    scope = report.get("scope", {})
    if (
        not is_vehicle(manifest)
        or not manifest.get("wheel_anchors")
        or manifest.get("usage") != "dynamic-vehicle"
        or not isinstance(scope, dict)
    ):
        return False

    ids = scope.get("compatible_instance_ids", scope.get("default_instances"))
    if "max_auto_height_m" in manifest:
        limit = manifest["max_auto_height_m"]
        if (
            type(limit) not in (int, float)
            or not math.isfinite(limit)
            or limit < manifest["bbox"][2]
        ):
            raise ValueError(f"Invalid automatic height limit: {key}")
    episodes = scope.get("episodes")
    episode = scope.get("episode")
    if ids is not None and not isinstance(ids, list):
        raise ValueError(f"Invalid admission ID list: {key}")
    if episodes is not None and (
        not isinstance(episodes, dict) or not all(isinstance(v, list) for v in episodes.values())
    ):
        raise ValueError(f"Invalid episode admission list: {key}")
    if binding is None:
        return not scope.get("pilot_only") and ids is None and episodes is None and episode is None
    # Only the admission records store IDs as strings. Scene bindings keep native IDs.
    requested, pid = binding
    return (
        (ids is None or str(pid) in ids)
        and (episode is None or requested == episode)
        and (episodes is None or str(pid) in episodes.get(requested, ()))
    )


def select(
    candidates: Mapping[str, dict],
    episode_id: str,
    participant: ParticipantBase,
    seed: int,
    *,
    max_scale_error: float | None = None,
) -> str | None:
    """Rank eligible vehicles by measured dimensions and a deterministic tie break."""
    pid = participant.id_
    kind = getattr(participant, "type_", None) or ""
    dimensions = tuple(getattr(participant, axis, None) for axis in ("length", "width", "height"))
    scores = []
    for key, manifest in candidates.items():
        target = vehicle_type(manifest["target_asset_id"])
        exact = kind == target
        if not exact and not (target == "car" and _is_car(kind)):
            continue
        height = dimensions[2]
        if height is not None and height > manifest.get("max_auto_height_m", math.inf):
            continue
        errors = [
            abs(actual / nominal - 1)
            for actual, nominal in zip(dimensions, manifest["bbox"])
            if actual is not None and math.isfinite(actual) and actual > 0
        ]
        if max_scale_error is not None and any(e > max_scale_error + 1e-12 for e in errors):
            continue
        error = sum(e * e for e in errors)
        # A catalog reorganization must preserve the choice between distinct models.
        model = key.rsplit("/", 1)[-1]
        identity = f"{seed}:{episode_id}:{pid!r}:vehicle/{target}/{model}"
        tie = hashlib.sha256(identity.encode()).digest()
        scores.append((not exact, error, tie, key))
    return min(scores)[-1] if scores else None


def _is_car(kind: str) -> bool:
    return kind in _CARS.values() or kind.endswith("_car")


def _is_vehicle_type(kind: str) -> bool:
    """Classify a road vehicle without widening catalog matching rules."""
    return kind in _TYPES.values() or kind.endswith("_car")


def default_dimensions(kind: str | None) -> tuple[float, float, float] | None:
    """Supply visual dimensions in metres only for four-wheeled vehicles."""
    kind = (kind or "").lower()
    if kind in _TALL.values():
        return 4.5, 1.9, 3.0
    if _is_car(kind):
        return 4.5, 1.9, 1.5
    return None
