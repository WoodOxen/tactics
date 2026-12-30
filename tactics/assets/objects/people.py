"""Match rigid adult and rider templates without fitting a pose to a collision shape."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from tactics2d.participant.element import ParticipantBase


_ADULT = "pedestrians/adults"
_RIDER = "bicycles/cyclists"
_TARGETS = {
    "pedestrian": _ADULT,
    "adult_male": _ADULT,
    "adult_female": _ADULT,
    "bicycle": _RIDER,
    "cycle": _RIDER,
    "cyclist": _RIDER,
}
_SEMANTICS = {_ADULT: "pedestrian", _RIDER: "bicycle"}


def _target(kind: str) -> str | None:
    return _TARGETS.get(kind)


def _semantic(kind: str) -> str | None:
    if kind in {"children_six_year_old", "children_ten_year_old"}:
        return "pedestrian"
    return _SEMANTICS.get(_target(kind))


def _permits(manifest: dict, report: dict) -> bool:
    """Only unrestricted person packs can drive a participant, even by explicit ID."""
    target = manifest.get("target_asset_id")
    return (
        manifest.get("usage") == "dynamic-person"
        and report.get("scope") == {"usage": "dynamic-person"}
        and isinstance(target, str)
        and target in _SEMANTICS
        and not manifest.get("wheel_anchors")
        and {part.get("semantic") for part in manifest.get("parts", ())} == {_SEMANTICS[target]}
        and not any(role.get("instance_tint") for role in manifest.get("materials", {}).values())
    )


def _uniform_axis(target: str | None) -> int | None:
    """Fit height for adults and overall length for complete rider models."""
    return {_ADULT: 2, _RIDER: 0}.get(target)


def _select(
    candidates: Mapping[str, dict],
    target: str,
    episode_id: str,
    participant: ParticipantBase,
    seed: int,
    max_scale_error: float | None,
) -> str | None:
    # A pedestrian's footprint describes collision clearance, not the pose or stride.
    axes = (2,) if target == _ADULT else (0, 1, 2)
    dimensions = tuple(getattr(participant, name, None) for name in ("length", "width", "height"))
    choices = []
    for key, manifest in candidates.items():
        if manifest["target_asset_id"] != target:
            continue
        if max_scale_error is not None and any(
            abs(dimensions[axis] / manifest["bbox"][axis] - 1) > max_scale_error + 1e-12
            for axis in axes
            if dimensions[axis] is not None
        ):
            continue
        # Equally eligible poses should vary even if every track has the same height.
        model = key.rsplit("/", 1)[-1]
        identity = f"{seed}:{episode_id}:{participant.id_!r}:{target}/{model}"
        choices.append((hashlib.sha256(identity.encode()).digest(), key))
    return min(choices)[1] if choices else None
