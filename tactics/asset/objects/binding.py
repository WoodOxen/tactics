"""Choose asset-specific behaviour outside the registry and the scene graph."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .vehicle import motion, selection
from .vehicle import template as vehicle_template

if TYPE_CHECKING:
    import numpy as np
    import trimesh
    from tactics2d.participant.element import ParticipantBase

    from ..loader import CatalogEntry


class CatalogBindings:
    """Resolve participant assignments using only the verified catalogue snapshot."""

    def __init__(
        self,
        entries: Mapping[str, CatalogEntry],
        bindings: Mapping[tuple[str, Any], str] | None,
    ) -> None:
        self._bindings = dict(bindings or {})
        self._automatic = {
            key: entry.manifest
            for key, entry in entries.items()
            if selection.permits_vehicle(key, entry.manifest, entry.report)
        }
        for (episode, pid), key in self._bindings.items():
            entry = entries.get(key)
            if entry is None or not selection.permits_vehicle(
                key, entry.manifest, entry.report, (episode, pid)
            ):
                raise ValueError(f"Asset {key} not admitted for {episode}/{pid!r}")

    def resolve(self, episode_id: str, participant: ParticipantBase, seed: int) -> str | None:
        requested = self._bindings.get((episode_id, participant.id_))
        if requested is not None:
            return requested
        return selection.select(self._automatic, episode_id, participant, seed)


def prepare_template(template: trimesh.Scene, entry: CatalogEntry) -> None:
    """Finish the part hierarchy before the template enters the shared cache."""
    if selection.is_vehicle(entry.manifest):
        vehicle_template.prepare(template, entry.manifest, entry.report)


def _object_semantic(kind: str) -> str:
    """Resolve known participant types while preserving arbitrary user labels."""
    name = kind.lower()
    if selection._is_vehicle_type(name):
        return "vehicle"
    if name in {"cyclist", "cycle", "bicycle"}:
        return "bicycle"
    if name in {
        "pedestrian",
        "adult_male",
        "adult_female",
        "children_six_year_old",
        "children_ten_year_old",
    }:
        return "pedestrian"
    return kind


def fallback_dimensions(
    participant: ParticipantBase,
) -> tuple[float | None, float | None, float]:
    """Keep measured dimensions. Unclassified shapes use a metre per missing axis."""
    length = getattr(participant, "length", None)
    width = getattr(participant, "width", None)
    height = getattr(participant, "height", None)
    box = getattr(participant, "geometry", None) is None
    if height is None or (box and (length is None or width is None)):
        # A recorded Vehicle may have neither a subtype nor a measured height.
        kind = getattr(participant, "type_", None) or type(participant).__name__.lower()
        defaults = selection.default_dimensions(kind)
        x, y, z = defaults or (1.0, 1.0, 1.0)
        if box:
            length = x if length is None else length
            width = y if width is None else width
        height = z if height is None else height
    return length, width, height


@dataclass(frozen=True, slots=True)
class BoundTemplate:
    """Share a prepared template and its optional pose evaluator across instances."""

    template: trimesh.Scene
    transforms: Callable[..., tuple[dict[str, np.ndarray], Any]] | None = None

    def local_transforms(
        self, scale: tuple[float, float, float], poses: Iterable[tuple[float, float, float]]
    ) -> dict[str, np.ndarray]:
        """Override only the local matrices affected by part motion."""
        if self.transforms is None:
            return {}
        return self.transforms(scale, poses, None)[0]


def bind_dynamic(template: trimesh.Scene) -> BoundTemplate:
    """Choose the evaluator once per shared dynamic model. Rigid models need no history."""
    if vehicle_template.has_rig(template):
        prepared = vehicle_template.prepare_wheels(template)
        return BoundTemplate(prepared, motion.WheelRig(prepared)._advance)
    return BoundTemplate(template)
