"""Choose asset-specific behaviour outside the registry and the scene graph."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from math import isfinite
from typing import TYPE_CHECKING, Any

from . import people
from .vehicles import motion, selection
from .vehicles import template as vehicle_template

if TYPE_CHECKING:
    import numpy as np
    import trimesh
    from tactics2d.participant.element import ParticipantBase

    from ..loader import CatalogEntry


class CatalogBindings:
    """Resolve participant assignments using only the verified catalog snapshot."""

    def __init__(
        self,
        entries: Mapping[str, CatalogEntry],
        bindings: Mapping[tuple[str, Any], str] | None,
        *,
        auto_bind: bool = True,
        max_scale_error: float | None = None,
    ) -> None:
        if not isinstance(auto_bind, bool):
            raise ValueError("auto_bind must be a boolean")
        if max_scale_error is not None and (
            type(max_scale_error) not in (int, float)
            or not isfinite(max_scale_error)
            or max_scale_error < 0
        ):
            raise ValueError("max_scale_error must be a finite non-negative fraction")
        self._max_scale_error = max_scale_error
        self._bindings = dict(bindings or {})
        self._auto_bind = auto_bind
        self._people = {
            key: entry.manifest
            for key, entry in entries.items()
            if people._permits(entry.manifest, entry.report)
        }
        self._vehicles = {
            key: entry.manifest
            for key, entry in entries.items()
            if selection.permits_vehicle(key, entry.manifest, entry.report)
        }
        for (episode, pid), key in self._bindings.items():
            if key in self._people:
                continue
            entry = entries.get(key)
            if entry is None or not selection.permits_vehicle(
                key, entry.manifest, entry.report, (episode, pid)
            ):
                raise ValueError(f"Asset {key} not admitted for {episode}/{pid!r}")

    def resolve(self, episode_id: str, participant: ParticipantBase, seed: int) -> str | None:
        requested = self._bindings.get((episode_id, participant.id_))
        kind = (getattr(participant, "type_", None) or "").lower()
        target = people._target(kind)
        if requested is not None:
            if requested in self._people:
                matches = self._people[requested]["target_asset_id"] == target
            else:
                matches = people._semantic(kind) is None
            if not matches:
                raise ValueError(f"Asset {requested} not admitted for participant type {kind!r}")
            return requested
        if not self._auto_bind:
            return None
        if target is not None:
            return people._select(
                self._people, target, episode_id, participant, seed, self._max_scale_error
            )
        return selection.select(
            self._vehicles, episode_id, participant, seed, max_scale_error=self._max_scale_error
        )


def prepare_template(template: trimesh.Scene, entry: CatalogEntry) -> None:
    """Finish the part hierarchy before the template enters the shared cache."""
    if selection.is_vehicle(entry.manifest):
        vehicle_template.prepare(template, entry.manifest, entry.report)


def _object_semantic(kind: str) -> str:
    """Resolve known participant types while preserving arbitrary user labels."""
    name = kind.lower()
    if selection._is_vehicle_type(name):
        return "vehicle"
    return people._semantic(name) or kind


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
    uniform_axis: int | None = None

    def scale_for(
        self, dimensions: tuple[float | None, float | None, float | None]
    ) -> tuple[float, float, float]:
        """Fit a visual instance without changing the shared model or traffic geometry."""
        nominal = self.template.metadata["tactics"]["dimensions_m"]
        if self.uniform_axis is not None:
            value = dimensions[self.uniform_axis]
            return (1.0 if value is None else value / nominal[self.uniform_axis],) * 3
        return tuple(
            1.0 if value is None else value / size
            for value, size in zip(dimensions, nominal, strict=True)
        )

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
    target = template.metadata["tactics"].get("target_asset_id")
    return BoundTemplate(template, uniform_axis=people._uniform_axis(target))
